using System;
using System.Collections.Generic;
using System.IO;
using System.Web.Script.Serialization;
using NXOpen;

namespace NXMCP
{
    public partial class BridgeHost
    {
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

        private static void ClearUndoHistory()
        {
            _historyStack.Clear();
            _redoStack.Clear();
        }

        private static bool TryRollbackMark(Session session, Session.UndoMarkId markId, out string rollbackError)
        {
            rollbackError = null;
            try
            {
                session.UndoToMark(markId, null);
                session.DeleteUndoMark(markId, null);
                return true;
            }
            catch (Exception rbEx)
            {
                rollbackError = rbEx.ToString();
                return false;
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

        private static void RecordExecutionEntry(
            Session.UndoMarkId markId,
            string label,
            string cleanReqJson,
            string dispPath,
            string dispLeaf,
            string workPath,
            string workLeaf,
            int prevTopMarkId
        )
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

                for (int i = 0; i < undoneMarkIds.Count; i++)
                {
                    int targetId = undoneMarkIds[i];
                    for (int h = _historyStack.Count - 1; h >= 0; h--)
                    {
                        if ((int)_historyStack[h].MarkId == targetId)
                        {
                            UndoHistoryEntry entry = _historyStack[h];
                            _historyStack.RemoveAt(h);
                            _redoStack.Push(entry);
                            break;
                        }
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
    }
}
