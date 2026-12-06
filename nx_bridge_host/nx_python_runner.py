"""In-process NX Python dispatcher invoked on the NX main UI thread via Session.Execute."""
import ast
import builtins
import io
import json
import os
import sys
import tempfile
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
    "Close": "Direct .Close() inside nx_exec_python risks discarding unsaved user edits.",
    "CloseAll": "Use safe single-part operations; mass CloseAll is blocked inside nx_exec_python.",
    "Save": "Direct .Save() bypasses _nxmcp_backups. Use nxp.safe_save(session, ...) or the nx_safe_save tool.",
    "SaveAs": "Direct .SaveAs() bypasses overwrite guards. Use nxp.safe_save_as(part, path, session=session, ...) instead.",
    "SaveAll": "Direct .SaveAll() bypasses _nxmcp_backups. Use nxp.safe_save(session, save_work_only=False) instead.",
    "rmtree": "Direct directory deletion (rmtree) is blocked inside nx_exec_python.",
    "remove": "Direct file deletion (.remove) is blocked inside nx_exec_python; check os.remove usage.",
    "unlink": "Direct file deletion (.unlink) is blocked inside nx_exec_python.",
}

_BLOCKED_OS_ATTRS = {
    "remove": "Direct os.remove() is blocked inside nx_exec_python.",
    "unlink": "Direct os.unlink() is blocked inside nx_exec_python.",
    "rmdir": "Direct os.rmdir() is blocked inside nx_exec_python.",
    "replace": "Direct os.replace() is blocked inside nx_exec_python (prevents overwriting .prt files).",
    "rename": "Direct os.rename() is blocked inside nx_exec_python (prevents overwriting .prt files).",
}

_BLOCKED_SHUTIL_ATTRS = {
    "rmtree": "Direct shutil.rmtree() is blocked inside nx_exec_python.",
    "move": "Direct shutil.move() is blocked inside nx_exec_python.",
    "copy": "Direct shutil.copy() is blocked inside nx_exec_python.",
    "copy2": "Direct shutil.copy2() is blocked inside nx_exec_python.",
    "copyfile": "Direct shutil.copyfile() is blocked inside nx_exec_python.",
}

_BLOCKED_DIRECT_NAMES = {
    "remove": "Direct remove() is blocked inside nx_exec_python.",
    "unlink": "Direct unlink() is blocked inside nx_exec_python.",
    "rmdir": "Direct rmdir() is blocked inside nx_exec_python.",
    "replace": "Direct replace() is blocked inside nx_exec_python.",
    "rename": "Direct rename() is blocked inside nx_exec_python.",
    "rmtree": "Direct rmtree() is blocked inside nx_exec_python.",
    "copy": "Direct copy() is blocked inside nx_exec_python.",
    "copy2": "Direct copy2() is blocked inside nx_exec_python.",
    "copyfile": "Direct copyfile() is blocked inside nx_exec_python.",
    "move": "Direct move() is blocked inside nx_exec_python.",
}

_BLOCKED_GETATTR_NAMES = set(_BLOCKED_ATTR_CALLS.keys()) | set(_BLOCKED_OS_ATTRS.keys()) | set(_BLOCKED_SHUTIL_ATTRS.keys())


def _is_temp_path(path_obj):
    abs_target = os.path.normcase(os.path.abspath(os.fspath(path_obj)))
    tmp_root = os.path.normcase(os.path.abspath(tempfile.gettempdir())).rstrip("\\/") + os.sep
    return abs_target.startswith(tmp_root)


def _guarded_open(file, mode="r", *args, **kwargs):
    """Runtime guard inside nx_exec_python blocking raw write-mode open() on .prt files outside %TEMP%."""
    mode_str = str(mode or "r")
    is_write = any(ch in mode_str for ch in ("w", "a", "x", "+"))
    if is_write and isinstance(file, (str, os.PathLike)):
        path_str = os.fspath(file)
        if path_str.lower().endswith((".prt", ".x_t")) and not _is_temp_path(path_str):
            raise RuntimeError(
                f"[CRITICAL] Blocked direct write-mode open('{path_str}', '{mode_str}') on protected CAD file outside %TEMP%."
            )
    return builtins.open(file, mode, *args, **kwargs)


def validate_exec_python_ast(code):
    """Fail loudly if nx_exec_python attempts destructive or bypass calls bypassing safety_guard."""
    tree = ast.parse(code, filename="<nxmcp_exec_python>", mode="exec")
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod in ("os", "posix", "nt", "shutil", "pathlib"):
                for alias in node.names:
                    if alias.name in _BLOCKED_GETATTR_NAMES:
                        raise RuntimeError(
                            f"[CRITICAL] Blocked unsafe import '{mod}.{alias.name}' inside nx_exec_python."
                        )
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Attribute):
                recv_id = fn.value.id if isinstance(fn.value, ast.Name) else None
                if fn.attr in _BLOCKED_OS_ATTRS and recv_id in ("os", "posix", "nt"):
                    raise RuntimeError(f"[CRITICAL] Blocked unsafe call '{recv_id}.{fn.attr}()': {_BLOCKED_OS_ATTRS[fn.attr]}")
                if fn.attr in _BLOCKED_SHUTIL_ATTRS and recv_id == "shutil":
                    raise RuntimeError(f"[CRITICAL] Blocked unsafe call 'shutil.{fn.attr}()': {_BLOCKED_SHUTIL_ATTRS[fn.attr]}")
                if fn.attr in _BLOCKED_ATTR_CALLS:
                    if fn.attr == "remove":
                        # Allow list.remove(...) while blocking path/os/shutil .remove
                        if recv_id in ("os", "posix", "nt"):
                            raise RuntimeError(f"[CRITICAL] Blocked unsafe call '{recv_id}.remove()': {_BLOCKED_ATTR_CALLS['remove']}")
                    else:
                        raise RuntimeError(f"[CRITICAL] Blocked unsafe call '.{fn.attr}()': {_BLOCKED_ATTR_CALLS[fn.attr]}")
            elif isinstance(fn, ast.Name):
                if fn.id in _BLOCKED_DIRECT_NAMES:
                    raise RuntimeError(f"[CRITICAL] Blocked unsafe call '{fn.id}()': {_BLOCKED_DIRECT_NAMES[fn.id]}")
                if fn.id in ("getattr", "setattr") and len(node.args) >= 2:
                    arg2 = node.args[1]
                    if isinstance(arg2, ast.Constant) and isinstance(arg2.value, str) and arg2.value in _BLOCKED_GETATTR_NAMES:
                        raise RuntimeError(
                            f"[CRITICAL] Blocked reflective access via {fn.id}(..., {arg2.value!r}) inside nx_exec_python."
                        )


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
            guarded_builtins = dict(vars(builtins))
            guarded_builtins["open"] = _guarded_open
            ns = {
                "__builtins__": guarded_builtins,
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
            "session_state": lambda: nxp.get_session_state(session, uf, **params),
            "query_assembly": lambda: nxp.query_assembly(session, uf, **params),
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
