"""AST and runtime file-I/O safety sandbox for nx_exec_python user code."""
import ast
import builtins
import os
import tempfile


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

_BLOCKED_GETATTR_NAMES = (
    set(_BLOCKED_ATTR_CALLS.keys())
    | set(_BLOCKED_OS_ATTRS.keys())
    | set(_BLOCKED_SHUTIL_ATTRS.keys())
)


def is_temp_path(path_obj):
    abs_target = os.path.normcase(os.path.abspath(os.fspath(path_obj)))
    tmp_root = os.path.normcase(os.path.abspath(tempfile.gettempdir())).rstrip("\\/") + os.sep
    return abs_target.startswith(tmp_root)


def guarded_open(file, mode="r", *args, **kwargs):
    """Runtime guard inside nx_exec_python blocking raw write-mode open() on .prt files outside %TEMP%."""
    mode_str = str(mode or "r")
    is_write = any(ch in mode_str for ch in ("w", "a", "x", "+"))
    if is_write and isinstance(file, (str, os.PathLike)):
        path_str = os.fspath(file)
        if path_str.lower().endswith((".prt", ".x_t")) and not is_temp_path(path_str):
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


def build_exec_namespace(nx_open_mod, session, uf, nxp_mod, safety_guard_mod, args):
    """Construct sandboxed globals dictionary for nx_exec_python execution."""
    guarded_builtins = dict(vars(builtins))
    guarded_builtins["open"] = guarded_open
    return {
        "__builtins__": guarded_builtins,
        "NXOpen": nx_open_mod,
        "session": session,
        "theSession": session,
        "uf": uf,
        "theUfSession": uf,
        "nxp": nxp_mod,
        "safety_guard": safety_guard_mod,
        "args": args or {},
        "result": None,
    }
