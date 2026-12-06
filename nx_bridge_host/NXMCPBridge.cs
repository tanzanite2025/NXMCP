using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using NXOpen;

namespace NXMCP
{
    public partial class BridgeHost
    {
        private static readonly object _syncLock = new object();
        private static bool _started = false;
        private static int _port = 18312;
        private static string _runnerPyPath = "";
        private static TcpListener _listener = null;
        private static Thread _acceptThread = null;
        private static System.Windows.Forms.Timer _uiTimer = null;
        private static long _tickCount = 0;
        private static int _uiThreadId = 0;

        private sealed class PendingJob
        {
            public Dictionary<string, object> Request;
            public ManualResetEventSlim Done = new ManualResetEventSlim(false);
            public string ResponseJson;
        }

        private static readonly ConcurrentQueue<PendingJob> _queue = new ConcurrentQueue<PendingJob>();

        public static int Startup()
        {
            string baseDir = Path.GetDirectoryName(typeof(BridgeHost).Assembly.Location);
            string candidate = Path.Combine(baseDir, "nx_python_runner.py");
            if (!File.Exists(candidate))
            {
                candidate = Path.GetFullPath(Path.Combine(baseDir, "..", "..", "nx_python_runner.py"));
            }
            if (!File.Exists(candidate))
            {
                throw new FileNotFoundException("[CRITICAL] Cannot locate nx_python_runner.py relative to " + baseDir);
            }
            StartBridgeWithConfig(candidate, ResolvePort());
            return 0;
        }

        public static int StartBridge(string[] args)
        {
            string baseDir = Path.GetDirectoryName(typeof(BridgeHost).Assembly.Location);
            string runner = (args != null && args.Length > 0 && !string.IsNullOrEmpty(args[0]))
                ? args[0]
                : Path.Combine(baseDir, "nx_python_runner.py");
            int port = ResolvePort();
            if (args != null && args.Length > 1)
            {
                int parsed;
                if (int.TryParse(args[1], out parsed) && parsed > 0) port = parsed;
            }
            StartBridgeWithConfig(runner, port);
            return 0;
        }

        public static int StopBridge(string[] args)
        {
            lock (_syncLock)
            {
                _started = false;
                if (_uiTimer != null)
                {
                    _uiTimer.Stop();
                    _uiTimer.Dispose();
                    _uiTimer = null;
                }
                if (_listener != null)
                {
                    try { _listener.Stop(); } catch { }
                    _listener = null;
                }
                ClearUndoHistory();
            }
            return 0;
        }

        public static int GetUnloadOption(string dummy)
        {
            return (int)Session.LibraryUnloadOption.AtTermination;
        }

        private static int ResolvePort()
        {
            string envPort = Environment.GetEnvironmentVariable("NXMCP_PORT");
            int parsed;
            if (!string.IsNullOrEmpty(envPort) && int.TryParse(envPort, out parsed) && parsed > 0)
            {
                return parsed;
            }
            return 18312;
        }

        private static void StartBridgeWithConfig(string runnerPyPath, int port)
        {
            lock (_syncLock)
            {
                _runnerPyPath = Path.GetFullPath(runnerPyPath);
                if (!File.Exists(_runnerPyPath))
                {
                    throw new FileNotFoundException("[CRITICAL] Runner script missing: " + _runnerPyPath);
                }
                if (_started)
                {
                    return;
                }
                _port = port;
                _uiThreadId = Thread.CurrentThread.ManagedThreadId;

                _listener = new TcpListener(IPAddress.Loopback, _port);
                _listener.Start();

                _uiTimer = new System.Windows.Forms.Timer();
                _uiTimer.Interval = 35;
                _uiTimer.Tick += OnUiTimerTick;
                _uiTimer.Start();

                _started = true;
                _acceptThread = new Thread(AcceptLoop);
                _acceptThread.IsBackground = true;
                _acceptThread.Name = "NXMCP_TcpAccept";
                _acceptThread.Start();
            }
        }

        private static void AcceptLoop()
        {
            while (_started && _listener != null)
            {
                try
                {
                    TcpClient client = _listener.AcceptTcpClient();
                    Thread worker = new Thread(() => HandleClient(client));
                    worker.IsBackground = true;
                    worker.Start();
                }
                catch (SocketException)
                {
                    if (!_started) break;
                }
                catch (ObjectDisposedException)
                {
                    break;
                }
            }
        }

        private static void HandleClient(TcpClient client)
        {
            JavaScriptSerializer serializer = new JavaScriptSerializer();
            serializer.MaxJsonLength = 64 * 1024 * 1024;
            try
            {
                using (client)
                using (NetworkStream stream = client.GetStream())
                {
                    stream.ReadTimeout = 120000;
                    stream.WriteTimeout = 120000;
                    byte[] lenBuf = ReadExact(stream, 4);
                    if (lenBuf == null) return;
                    int msgLen = IPAddress.NetworkToHostOrder(BitConverter.ToInt32(lenBuf, 0));
                    if (msgLen <= 0 || msgLen > 32 * 1024 * 1024)
                    {
                        throw new InvalidDataException("[CRITICAL] Invalid NXMCP frame size: " + msgLen);
                    }
                    byte[] bodyBytes = ReadExact(stream, msgLen);
                    if (bodyBytes == null)
                    {
                        throw new EndOfStreamException("[CRITICAL] Truncated NXMCP request frame");
                    }

                    string reqText = Encoding.UTF8.GetString(bodyBytes);
                    Dictionary<string, object> req = serializer.Deserialize<Dictionary<string, object>>(reqText);
                    string action = req.ContainsKey("action") && req["action"] != null ? req["action"].ToString() : "";

                    string respJson;
                    if (action == "ping")
                    {
                        Dictionary<string, object> pong = new Dictionary<string, object>();
                        pong["ok"] = true;
                        pong["bridge"] = "NXMCP.BridgeHost";
                        pong["port"] = _port;
                        pong["pid"] = System.Diagnostics.Process.GetCurrentProcess().Id;
                        pong["ui_thread_id"] = _uiThreadId;
                        pong["ticks"] = Interlocked.Read(ref _tickCount);
                        pong["queue_depth"] = _queue.Count;
                        pong["runner_path"] = _runnerPyPath;
                        respJson = serializer.Serialize(pong);
                    }
                    else
                    {
                        int timeoutMs = 90000;
                        if (req.ContainsKey("timeout_ms") && req["timeout_ms"] != null)
                        {
                            int parsedTimeout;
                            if (int.TryParse(req["timeout_ms"].ToString(), out parsedTimeout) && parsedTimeout > 0)
                            {
                                timeoutMs = parsedTimeout;
                            }
                        }
                        int ioTimeoutMs = Math.Max(120000, timeoutMs + 30000);
                        stream.ReadTimeout = ioTimeoutMs;
                        stream.WriteTimeout = ioTimeoutMs;

                        PendingJob job = new PendingJob();
                        job.Request = req;
                        _queue.Enqueue(job);
                        if (!job.Done.Wait(timeoutMs))
                        {
                            Dictionary<string, object> timeoutErr = new Dictionary<string, object>();
                            timeoutErr["ok"] = false;
                            timeoutErr["error"] = "[CRITICAL] Timed out waiting for NX main UI thread execution (timeout_ms=" + timeoutMs + ", ticks=" + Interlocked.Read(ref _tickCount) + "). Make sure NX GUI is idle and not blocked in a modal dialog.";
                            respJson = serializer.Serialize(timeoutErr);
                        }
                        else
                        {
                            respJson = job.ResponseJson;
                        }
                    }

                    byte[] respBytes = Encoding.UTF8.GetBytes(respJson);
                    byte[] outLen = BitConverter.GetBytes(IPAddress.HostToNetworkOrder(respBytes.Length));
                    stream.Write(outLen, 0, 4);
                    stream.Write(respBytes, 0, respBytes.Length);
                    stream.Flush();
                }
            }
            catch (Exception ex)
            {
                try { using (client) { } } catch { }
                Console.Error.WriteLine("[NXMCP] Client handler error: " + ex);
            }
        }

        private static byte[] ReadExact(NetworkStream stream, int count)
        {
            byte[] buf = new byte[count];
            int offset = 0;
            while (offset < count)
            {
                int read = stream.Read(buf, offset, count - offset);
                if (read == 0)
                {
                    if (offset == 0) return null;
                    throw new EndOfStreamException("[CRITICAL] Incomplete socket read");
                }
                offset += read;
            }
            return buf;
        }

        private static void OnUiTimerTick(object sender, EventArgs e)
        {
            Interlocked.Increment(ref _tickCount);
            PendingJob job;
            if (!_queue.TryDequeue(out job))
            {
                return;
            }
            _uiTimer.Stop();
            try
            {
                job.ResponseJson = ExecuteOnMainThread(job.Request);
            }
            catch (Exception ex)
            {
                JavaScriptSerializer serializer = new JavaScriptSerializer();
                Dictionary<string, object> err = new Dictionary<string, object>();
                err["ok"] = false;
                err["error"] = "[CRITICAL] Main thread dispatch exception: " + ex.ToString();
                job.ResponseJson = serializer.Serialize(err);
            }
            finally
            {
                job.Done.Set();
                if (_started && _uiTimer != null)
                {
                    _uiTimer.Start();
                }
            }
        }

        private static string ExecuteOnMainThread(Dictionary<string, object> req)
        {
            JavaScriptSerializer serializer = new JavaScriptSerializer();
            serializer.MaxJsonLength = 64 * 1024 * 1024;
            Session session = Session.GetSession();

            string action = req.ContainsKey("action") && req["action"] != null ? req["action"].ToString() : "";
            if (action == "list_undo_marks" || action == "undo_steps" || action == "redo_steps")
            {
                return HandleUndoRedoAction(session, action, req, serializer);
            }

            string tmpDir = Path.Combine(Path.GetTempPath(), "nxmcp_jobs");
            Directory.CreateDirectory(tmpDir);
            string jobId = Guid.NewGuid().ToString("N");
            string reqFile = Path.Combine(tmpDir, "req_" + jobId + ".json");
            string resFile = Path.Combine(tmpDir, "res_" + jobId + ".json");

            Session.UndoMarkId markId = default(Session.UndoMarkId);
            bool undoSet = false;
            bool rollbackOnError = true;
            if (req.ContainsKey("rollback_on_error") && req["rollback_on_error"] is bool)
            {
                rollbackOnError = (bool)req["rollback_on_error"];
            }

            try
            {
                bool useUndo = true;
                if (req.ContainsKey("undo") && req["undo"] is bool)
                {
                    useUndo = (bool)req["undo"];
                }
                string cleanReqJson = serializer.Serialize(req);
                string label = req.ContainsKey("label") && req["label"] != null ? req["label"].ToString() : "NXMCP Action";
                int prevTopMarkId = -1;
                string dispPath = "";
                string dispLeaf = "";
                string workPath = "";
                string workLeaf = "";
                if (useUndo)
                {
                    PruneStaleHistory(session);
                    prevTopMarkId = GetNewestVisibleMarkId(session);
                    BasePart dp = session.Parts.Display;
                    if (dp != null)
                    {
                        dispLeaf = dp.Leaf ?? "";
                        try { dispPath = dp.FullPath ?? ""; } catch { dispPath = ""; }
                    }
                    BasePart wp = session.Parts.Work;
                    if (wp != null)
                    {
                        workLeaf = wp.Leaf ?? "";
                        try { workPath = wp.FullPath ?? ""; } catch { workPath = ""; }
                    }
                    session.EnableRedo(true);
                    markId = session.SetUndoMark(Session.MarkVisibility.Visible, "NXMCP: " + label);
                    undoSet = true;
                }

                req["result_file"] = resFile;
                File.WriteAllText(reqFile, serializer.Serialize(req), Encoding.UTF8);

                session.ExecuteWithStringArguments(_runnerPyPath, "nxmcp_run_entry", new string[] { reqFile });

                if (!File.Exists(resFile))
                {
                    throw new FileNotFoundException("[CRITICAL] Python runner exited without writing result file: " + resFile);
                }

                string resText = File.ReadAllText(resFile, Encoding.UTF8);
                Dictionary<string, object> parsed = null;
                try { parsed = serializer.Deserialize<Dictionary<string, object>>(resText); } catch { parsed = null; }

                if (parsed != null && parsed.ContainsKey("ok") && parsed["ok"] is bool && !(bool)parsed["ok"])
                {
                    if (undoSet && rollbackOnError)
                    {
                        string rbErr;
                        bool rbOk = TryRollbackMark(session, markId, out rbErr);
                        parsed["rolled_back"] = rbOk;
                        if (rbOk)
                        {
                            parsed["rolled_back_mark"] = "NXMCP: " + label;
                        }
                        else
                        {
                            parsed["rollback_error"] = "[CRITICAL] Rollback after failure failed: " + rbErr;
                        }
                        return serializer.Serialize(parsed);
                    }
                    return resText;
                }

                if (useUndo)
                {
                    RecordExecutionEntry(markId, label, cleanReqJson, dispPath, dispLeaf, workPath, workLeaf, prevTopMarkId);
                }
                return resText;
            }
            catch (Exception ex)
            {
                if (undoSet && rollbackOnError)
                {
                    string rbErr;
                    bool rbOk = TryRollbackMark(session, markId, out rbErr);
                    string rbStatus = rbOk ? "rolled_back=true" : ("rollback_error=" + rbErr);
                    throw new InvalidOperationException("[CRITICAL] Main thread execution failed (" + rbStatus + "): " + ex.Message, ex);
                }
                throw;
            }
            finally
            {
                try { if (File.Exists(reqFile)) File.Delete(reqFile); } catch { }
                try { if (File.Exists(resFile)) File.Delete(resFile); } catch { }
            }
        }
    }
}
