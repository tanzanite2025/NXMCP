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
    public class BridgeHost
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

        private sealed class UndoHistoryEntry
        {
            public Session.UndoMarkId MarkId;
            public string MarkName;
            public string RequestJson;
            public string DisplayPartPath;
            public string DisplayPartLeaf;
            public string WorkPartPath;
            public string WorkPartLeaf;
            public int ExpectedPostUndoTopMarkId;
        }

        private static readonly List<UndoHistoryEntry> _historyStack = new List<UndoHistoryEntry>();
        private static readonly Stack<UndoHistoryEntry> _redoStack = new Stack<UndoHistoryEntry>();
        private static bool _isReplayingRedo = false;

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
            // Allow DLL inside ugii_user_dir/startup/ to locate nx_python_runner.py in nx_bridge_host/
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
                _historyStack.Clear();
                _redoStack.Clear();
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
                        PendingJob job = new PendingJob();
                        job.Request = req;
                        _queue.Enqueue(job);
                        int timeoutMs = 90000;
                        if (req.ContainsKey("timeout_ms") && req["timeout_ms"] != null)
                        {
                            int parsedTimeout;
                            if (int.TryParse(req["timeout_ms"].ToString(), out parsedTimeout) && parsedTimeout > 0)
                            {
                                timeoutMs = parsedTimeout;
                            }
                        }
                        if (!job.Done.Wait(timeoutMs))
                        {
                            Dictionary<string, object> timeoutErr = new Dictionary<string, object>();
                            timeoutErr["ok"] = false;
                            timeoutErr["error"] = "[CRITICAL] Timed out waiting for NX main UI thread execution (ticks=" + Interlocked.Read(ref _tickCount) + "). Make sure NX GUI is idle and not blocked in a modal dialog.";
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
                try
                {
                    using (client) { }
                }
                catch { }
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
                if (read <= 0)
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

        private static List<Dictionary<string, object>> GetOrderedVisibleUndoMarks(Session session)
        {
            Session.UndoMarkData[] raw = session.GetAllVisibleUndoMarks();
            List<Session.UndoMarkData> list = new List<Session.UndoMarkData>(raw ?? new Session.UndoMarkData[0]);
            if (list.Count >= 2)
            {
                Session.UndoMarkId newest = session.GetNewestUndoMark(Session.MarkVisibility.Visible);
                if (list[list.Count - 1].Id.Equals(newest) && !list[0].Id.Equals(newest))
                {
                    list.Reverse();
                }
            }
            List<Dictionary<string, object>> outList = new List<Dictionary<string, object>>();
            for (int i = 0; i < list.Count; i++)
            {
                Session.UndoMarkId mid = list[i].Id;
                string name = session.GetUndoMarkName(mid) ?? "";
                outList.Add(new Dictionary<string, object>
                {
                    { "index_from_newest", i },
                    { "mark_id", (int)mid },
                    { "name", name },
                    { "is_nxmcp", name.StartsWith("NXMCP:") }
                });
            }
            return outList;
        }

        private static int GetNewestVisibleMarkId(Session session)
        {
            List<Dictionary<string, object>> marks = GetOrderedVisibleUndoMarks(session);
            return marks.Count > 0 ? (int)marks[0]["mark_id"] : -1;
        }

        private static void PruneStaleHistory(Session session)
        {
            List<Dictionary<string, object>> marks = GetOrderedVisibleUndoMarks(session);
            HashSet<int> liveIds = new HashSet<int>();
            for (int i = 0; i < marks.Count; i++)
            {
                liveIds.Add((int)marks[i]["mark_id"]);
            }
            for (int h = _historyStack.Count - 1; h >= 0; h--)
            {
                if (!liveIds.Contains((int)_historyStack[h].MarkId))
                {
                    _historyStack.RemoveAt(h);
                }
            }
        }

        private static BasePart FindLoadedPart(Session session, string fullPath, string leaf)
        {
            foreach (BasePart p in session.Parts)
            {
                string pPath = "";
                try { pPath = p.FullPath ?? ""; } catch { pPath = ""; }
                if (!string.IsNullOrEmpty(fullPath) && !string.IsNullOrEmpty(pPath) &&
                    string.Equals(Path.GetFullPath(pPath), Path.GetFullPath(fullPath), StringComparison.OrdinalIgnoreCase))
                {
                    return p;
                }
            }
            if (!string.IsNullOrEmpty(leaf))
            {
                foreach (BasePart p in session.Parts)
                {
                    if (string.Equals(p.Leaf, leaf, StringComparison.OrdinalIgnoreCase))
                    {
                        return p;
                    }
                }
            }
            return null;
        }

        private static Dictionary<string, object> GetWorkBodyStats(Session session)
        {
            BasePart work = session.Parts.Work;
            int totalBodies = 0;
            int solidCount = 0;
            if (work != null && work is Part)
            {
                Part p = (Part)work;
                Body[] bodies = p.Bodies.ToArray();
                totalBodies = bodies.Length;
                for (int i = 0; i < bodies.Length; i++)
                {
                    if (bodies[i].IsSolidBody) solidCount++;
                }
            }
            return new Dictionary<string, object>
            {
                { "work_part", work != null ? work.Leaf : null },
                { "work_body_count", totalBodies },
                { "work_solid_count", solidCount }
            };
        }

        private static string HandleUndoRedoAction(Session session, string action, Dictionary<string, object> req, JavaScriptSerializer serializer)
        {
            Dictionary<string, object> paramDict = null;
            if (req.ContainsKey("params") && req["params"] is Dictionary<string, object>)
            {
                paramDict = (Dictionary<string, object>)req["params"];
            }
            if (paramDict == null) paramDict = new Dictionary<string, object>();

            if (action == "list_undo_marks")
            {
                List<Dictionary<string, object>> marks = GetOrderedVisibleUndoMarks(session);
                Dictionary<string, object> data = GetWorkBodyStats(session);
                data["count"] = marks.Count;
                data["marks"] = marks;
                return serializer.Serialize(new Dictionary<string, object> { { "ok", true }, { "data", data } });
            }

            if (action == "undo_steps")
            {
                PruneStaleHistory(session);
                int steps = 1;
                if (paramDict.ContainsKey("steps")) steps = Convert.ToInt32(paramDict["steps"]);
                if (steps < 1) throw new ArgumentException("[CRITICAL] undo steps must be >= 1");

                bool allowUserMarks = false;
                if (paramDict.ContainsKey("allow_undo_user_marks") && paramDict["allow_undo_user_marks"] is bool)
                {
                    allowUserMarks = (bool)paramDict["allow_undo_user_marks"];
                }

                List<Dictionary<string, object>> marks = GetOrderedVisibleUndoMarks(session);
                if (marks.Count < steps)
                {
                    throw new InvalidOperationException(
                        "[CRITICAL] Requested undo of " + steps + " step(s), but only " + marks.Count + " visible undo mark(s) exist.");
                }

                List<int> undoneMarkIds = new List<int>();
                List<string> undoneNames = new List<string>();
                List<string> userConflicts = new List<string>();
                for (int i = 0; i < steps; i++)
                {
                    undoneMarkIds.Add((int)marks[i]["mark_id"]);
                    string name = (string)marks[i]["name"];
                    undoneNames.Add(name);
                    if (!(bool)marks[i]["is_nxmcp"]) userConflicts.Add(name);
                }

                if (!allowUserMarks && userConflicts.Count > 0)
                {
                    throw new InvalidOperationException(
                        "[CRITICAL] Refusing to cross/undo manual NX user step(s): " + string.Join(", ", userConflicts.ToArray()) +
                        ". Pass allow_undo_user_marks=True only if the user explicitly requested undoing their own steps.");
                }

                bool marksRecycled = false;
                bool undoUnavailable = false;
                session.UndoLastNVisibleMarks(steps, out marksRecycled, out undoUnavailable);
                if (undoUnavailable)
                {
                    throw new InvalidOperationException("[CRITICAL] NX UndoLastNVisibleMarks reported undoUnavailable=True (undo locked by NX).");
                }

                // Move matching undone NXMCP requests onto _redoStack (newest-undone last so Pop replays in forward order)
                for (int i = 0; i < undoneMarkIds.Count; i++)
                {
                    int targetId = undoneMarkIds[i];
                    int foundIdx = -1;
                    for (int h = _historyStack.Count - 1; h >= 0; h--)
                    {
                        if ((int)_historyStack[h].MarkId == targetId)
                        {
                            foundIdx = h;
                            break;
                        }
                    }
                    if (foundIdx >= 0)
                    {
                        UndoHistoryEntry entry = _historyStack[foundIdx];
                        _historyStack.RemoveAt(foundIdx);
                        _redoStack.Push(entry);
                    }
                }

                List<Dictionary<string, object>> afterMarks = GetOrderedVisibleUndoMarks(session);
                Dictionary<string, object> data = GetWorkBodyStats(session);
                data["undone_count"] = steps;
                data["undone_marks"] = undoneNames;
                data["marks_recycled"] = marksRecycled;
                data["redo_stack_count"] = _redoStack.Count;
                data["remaining_marks_count"] = afterMarks.Count;
                data["remaining_marks"] = afterMarks;
                return serializer.Serialize(new Dictionary<string, object> { { "ok", true }, { "data", data } });
            }

            if (action == "redo_steps")
            {
                PruneStaleHistory(session);
                int steps = 1;
                if (paramDict.ContainsKey("steps")) steps = Convert.ToInt32(paramDict["steps"]);
                if (steps < 1) throw new ArgumentException("[CRITICAL] redo steps must be >= 1");

                List<string> redoneLabels = new List<string>();
                List<string> switchedWorkParts = new List<string>();
                if (_redoStack.Count >= steps)
                {
                    _isReplayingRedo = true;
                    try
                    {
                        for (int i = 0; i < steps; i++)
                        {
                            UndoHistoryEntry topEntry = _redoStack.Peek();
                            int currentTopId = GetNewestVisibleMarkId(session);
                            if (currentTopId != topEntry.ExpectedPostUndoTopMarkId)
                            {
                                _redoStack.Clear();
                                throw new InvalidOperationException(
                                    "[CRITICAL] Cannot redo '" + topEntry.MarkName +
                                    "': NX Undo timeline changed externally in GUI since it was undone (expected top mark id " +
                                    topEntry.ExpectedPostUndoTopMarkId + ", found " + currentTopId + "). Stale redo stack cleared.");
                            }

                            UndoHistoryEntry entry = _redoStack.Pop();
                            if (!string.IsNullOrEmpty(entry.DisplayPartLeaf))
                            {
                                BasePart curDisp = session.Parts.Display;
                                BasePart targetDisp = FindLoadedPart(session, entry.DisplayPartPath, entry.DisplayPartLeaf);
                                if (targetDisp == null)
                                {
                                    throw new InvalidOperationException(
                                        "[CRITICAL] Cannot redo '" + entry.MarkName + "': original DisplayPart '" +
                                        entry.DisplayPartLeaf + "' is no longer loaded in NX session.");
                                }
                                if (curDisp != targetDisp)
                                {
                                    PartLoadStatus pls;
                                    session.Parts.SetDisplay(targetDisp, false, false, out pls);
                                    if (pls != null) pls.Dispose();
                                }
                            }
                            if (!string.IsNullOrEmpty(entry.WorkPartLeaf))
                            {
                                BasePart curWork = session.Parts.Work;
                                BasePart targetWork = FindLoadedPart(session, entry.WorkPartPath, entry.WorkPartLeaf);
                                if (targetWork == null)
                                {
                                    throw new InvalidOperationException(
                                        "[CRITICAL] Cannot redo '" + entry.MarkName + "': original WorkPart '" +
                                        entry.WorkPartLeaf + "' is no longer loaded in NX session.");
                                }
                                if (curWork != targetWork)
                                {
                                    session.Parts.SetWork(targetWork);
                                    switchedWorkParts.Add(targetWork.Leaf);
                                }
                            }

                            Dictionary<string, object> replayReq = serializer.Deserialize<Dictionary<string, object>>(entry.RequestJson);
                            string replayJson = ExecuteOnMainThread(replayReq);
                            Dictionary<string, object> replayResp = serializer.Deserialize<Dictionary<string, object>>(replayJson);
                            if (replayResp == null || !replayResp.ContainsKey("ok") || !(replayResp["ok"] is bool) || !(bool)replayResp["ok"])
                            {
                                throw new InvalidOperationException("[CRITICAL] Replay redo failed for '" + entry.MarkName + "': " + replayJson);
                            }
                            redoneLabels.Add(entry.MarkName);
                        }
                    }
                    finally
                    {
                        _isReplayingRedo = false;
                    }
                }
                else if (_redoStack.Count == 0)
                {
                    for (int i = 0; i < steps; i++)
                    {
                        session.Redo();
                    }
                }
                else
                {
                    throw new InvalidOperationException(
                        "[CRITICAL] Requested redo of " + steps + " step(s), but only " + _redoStack.Count + " redoable NXMCP step(s) remain.");
                }

                List<Dictionary<string, object>> afterMarks = GetOrderedVisibleUndoMarks(session);
                Dictionary<string, object> data = GetWorkBodyStats(session);
                data["redone_count"] = steps;
                data["redone_marks"] = redoneLabels;
                data["switched_work_parts"] = switchedWorkParts;
                data["redo_stack_count"] = _redoStack.Count;
                data["after_count"] = afterMarks.Count;
                data["marks"] = afterMarks;
                return serializer.Serialize(new Dictionary<string, object> { { "ok", true }, { "data", data } });
            }

            throw new ArgumentException("[CRITICAL] Unsupported native undo/redo action: " + action);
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
                try
                {
                    parsed = serializer.Deserialize<Dictionary<string, object>>(resText);
                }
                catch
                {
                    parsed = null;
                }
                if (parsed != null && parsed.ContainsKey("ok") && parsed["ok"] is bool && !(bool)parsed["ok"])
                {
                    if (undoSet && rollbackOnError)
                    {
                        try
                        {
                            session.UndoToMark(markId, null);
                            session.DeleteUndoMark(markId, null);
                            parsed["rolled_back"] = true;
                            parsed["rolled_back_mark"] = "NXMCP: " + label;
                        }
                        catch (Exception rbEx)
                        {
                            parsed["rolled_back"] = false;
                            parsed["rollback_error"] = "[CRITICAL] Rollback after failure failed: " + rbEx.ToString();
                        }
                        return serializer.Serialize(parsed);
                    }
                    return resText;
                }
                if (useUndo)
                {
                    if (!_isReplayingRedo)
                    {
                        _redoStack.Clear();
                    }
                    _historyStack.Add(new UndoHistoryEntry
                    {
                        MarkId = markId,
                        MarkName = "NXMCP: " + label,
                        RequestJson = cleanReqJson,
                        DisplayPartPath = dispPath,
                        DisplayPartLeaf = dispLeaf,
                        WorkPartPath = workPath,
                        WorkPartLeaf = workLeaf,
                        ExpectedPostUndoTopMarkId = prevTopMarkId
                    });
                    if (_historyStack.Count > 200)
                    {
                        _historyStack.RemoveAt(0);
                    }
                }
                return resText;
            }
            catch (Exception ex)
            {
                if (undoSet && rollbackOnError)
                {
                    string rbStatus = "rolled_back=true";
                    try
                    {
                        session.UndoToMark(markId, null);
                        session.DeleteUndoMark(markId, null);
                    }
                    catch (Exception rbEx)
                    {
                        rbStatus = "rollback_error=" + rbEx.Message;
                    }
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
