"""In-process NX Python dispatcher invoked on the NX main UI thread via Session.Execute."""
import ast
import io
import json
import os
import sys
import traceback
import NXOpen
import NXOpen.UF

_HOST_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_HOST_DIR)
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)
if _HOST_DIR not in sys.path:
    sys.path.insert(0, _HOST_DIR)


_BLOCKED_ATTR_CALLS = {
    "CloseAll": "Use safe single-part operations; mass CloseAll is blocked inside nx_exec_python.",
    "Save": "Direct .Save() bypasses _nxmcp_backups. Use nxp.safe_save(session, ...) or the nx_safe_save tool.",
    "SaveAs": "Direct .SaveAs() bypasses overwrite guards. Use nxp.safe_save_as(part, path, session=session, ...) instead.",
    "SaveAll": "Direct .SaveAll() bypasses _nxmcp_backups. Use nxp.safe_save(session, save_work_only=False) instead.",
    "rmtree": "Direct directory deletion (rmtree) is blocked inside nx_exec_python.",
    "remove": "Direct file deletion (.remove) is blocked inside nx_exec_python; check os.remove usage.",
    "unlink": "Direct file deletion (.unlink) is blocked inside nx_exec_python.",
}

_BLOCKED_DIRECT_NAMES = {
    "remove": "Direct remove() is blocked inside nx_exec_python.",
    "unlink": "Direct unlink() is blocked inside nx_exec_python.",
    "rmtree": "Direct rmtree() is blocked inside nx_exec_python.",
}


def validate_exec_python_ast(code):
    """Fail loudly if nx_exec_python attempts destructive calls bypassing safety_guard."""
    tree = ast.parse(code, filename="<nxmcp_exec_python>", mode="exec")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Attribute) and fn.attr in _BLOCKED_ATTR_CALLS:
                if fn.attr == "remove":
                    # Allow standard list/set .remove(...) only when receiver looks like os.remove
                    if isinstance(fn.value, ast.Name) and fn.value.id in ("os", "posix"):
                        raise RuntimeError(f"[CRITICAL] Blocked unsafe call 'os.{fn.attr}': {_BLOCKED_ATTR_CALLS[fn.attr]}")
                else:
                    raise RuntimeError(f"[CRITICAL] Blocked unsafe call '.{fn.attr}()': {_BLOCKED_ATTR_CALLS[fn.attr]}")
            elif isinstance(fn, ast.Name) and fn.id in _BLOCKED_DIRECT_NAMES:
                raise RuntimeError(f"[CRITICAL] Blocked unsafe call '{fn.id}()': {_BLOCKED_DIRECT_NAMES[fn.id]}")


def _write_json(path, payload):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def nxmcp_run_entry(arg_or_args):
    """Entry point called by NXMCPBridge via NXOpen.Session.Execute / ExecuteWithStringArguments."""
    req_file_path = arg_or_args[0] if isinstance(arg_or_args, (list, tuple)) else arg_or_args
    if not os.path.exists(req_file_path):
        raise FileNotFoundError(f"[CRITICAL] Missing NXMCP request file: {req_file_path}")
    with open(req_file_path, "r", encoding="utf-8-sig") as f:
        req = json.load(f)

    result_file = req.get("result_file")
    if not result_file:
        raise ValueError("[CRITICAL] NXMCP request missing result_file")

    action = req.get("action")
    if not action:
        _write_json(result_file, {"ok": False, "error": "[CRITICAL] Missing action field"})
        return 0

    stdout_buf = io.StringIO()
    old_stdout = sys.stdout
    try:
        import nx_precision_lib as nxp
        import safety_guard

        session = NXOpen.Session.GetSession()
        uf = NXOpen.UF.UFSession.GetUFSession()
        sys.stdout = stdout_buf

        if action == "exec_python":
            code = req.get("code")
            if not code or not isinstance(code, str):
                raise ValueError("[CRITICAL] exec_python requires non-empty string 'code'")
            validate_exec_python_ast(code)
            ns = {
                "NXOpen": NXOpen,
                "session": session,
                "theSession": session,
                "uf": uf,
                "theUfSession": uf,
                "nxp": nxp,
                "safety_guard": safety_guard,
                "args": req.get("args") or {},
                "result": None,
            }
            compiled = compile(code, "<nxmcp_exec_python>", "exec")
            exec(compiled, ns, ns)
            _write_json(
                result_file,
                {
                    "ok": True,
                    "result": nxp.json_safe(ns.get("result")),
                    "stdout": stdout_buf.getvalue(),
                },
            )
            return 0

        params = req.get("params") or {}
        action_table = {
            "session_state": lambda: nxp.get_session_state(session, uf),
            "inspect_geometry": lambda: nxp.inspect_geometry(session, uf, **params),
            "capture_view": lambda: nxp.capture_view(session, uf, **params),
            "set_fine_display": lambda: nxp.set_fine_display(session, **params),
            "import_step_flat": lambda: nxp.import_step_flat(session, uf, **params),
            "safe_save": lambda: nxp.safe_save(session, **params),
            "list_undo_marks": lambda: nxp.list_undo_marks(session),
            "undo_steps": lambda: nxp.undo_steps(session, **params),
            "redo_steps": lambda: nxp.redo_steps(session, **params),
            "list_backups": lambda: safety_guard.list_backups(**params),
            "restore_backup": lambda: safety_guard.restore_backup(session=session, **params),
            "preflight_rebuild": lambda: safety_guard.preflight_rebuild(session=session, **params),
        }
        if action not in action_table:
            raise ValueError(f"[CRITICAL] Unknown NXMCP runner action: {action}")

        data = action_table[action]()
        _write_json(result_file, {"ok": True, "data": data, "stdout": stdout_buf.getvalue()})
        return 0
    except Exception:
        _write_json(
            result_file,
            {
                "ok": False,
                "error": traceback.format_exc(),
                "stdout": stdout_buf.getvalue(),
            },
        )
        return 0
    finally:
        sys.stdout = old_stdout
