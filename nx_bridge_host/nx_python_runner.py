"""In-process NX Python dispatcher invoked on the NX main UI thread via Session.Execute."""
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

import exec_guard

# Compatibility re-exports for offline guard unit tests
_guarded_open = exec_guard.guarded_open
validate_exec_python_ast = exec_guard.validate_exec_python_ast


def _format_actionable_error(exc, tb_str):
    """Trim noisy deep traceback boilerplate and attach a concise NX recovery hint when recognizable."""
    msg = str(exc) or exc.__class__.__name__
    low = msg.lower()
    hint = None
    if "tool and target do not intersect" in low or "unable to perform boolean" in low or "coplanar" in low:
        hint = "Check body overlap/coordinates; for coplanar unite joints try coplanar_overlap_mm=0.5~1.0."
    elif "missing target body" in low:
        hint = "Ensure target body exists (check nx_get_session_state) and Sew Type matches Sheet bodies."
    elif "out of range" in low or "contains zero bodies" in low:
        hint = "Call nx_get_session_state or nx_inspect_geometry to verify active WorkPart and body count."
    elif "has no attribute" in low or "no overload matches" in low:
        hint = "Call nx_lookup_api(query=...) to verify exact NXOpen/UF signatures on this NX version."
    elif "hand_edited_on_disk" in low or "locked directory" in low:
        hint = "Disk file is protected; inspect changes/backups first or explicitly pass allow_overwrite*."
    elif "invalid object state" in low:
        hint = "GUI viewport unavailable (headless run_journal cannot run ImageExportBuilder); use interactive NX window or nx_export_cad(format='pdf')."

    tb_lines = [ln for ln in tb_str.strip().splitlines() if ln.strip()]
    tail = "\n".join(tb_lines[-6:]) if len(tb_lines) > 6 else "\n".join(tb_lines)
    if hint:
        return f"{tail}\n[HINT] {hint}"
    return tail


def _write_json(path, payload):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def nxmcp_run_entry(arg_or_args):
    """Entry point called by NXMCPBridge via NXOpen.Session.ExecuteWithStringArguments."""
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
        import nx_building_blocks
        import nx_context
        import nx_drafting_tools
        import nx_precision_lib as nxp
        import nx_read_tools
        import nx_surface_tools
        import nx_write_tools
        import safety_guard

        session = NXOpen.Session.GetSession()
        uf = NXOpen.UF.UFSession.GetUFSession()
        sys.stdout = stdout_buf

        if action == "exec_python":
            code = req.get("code")
            if not code or not isinstance(code, str):
                raise ValueError("[CRITICAL] exec_python requires non-empty string 'code'")
            exec_guard.validate_exec_python_ast(code)
            ns = exec_guard.build_exec_namespace(NXOpen, session, uf, nxp, safety_guard, req.get("args"))
            compiled = compile(code, "<nxmcp_exec_python>", "exec")
            exec(compiled, ns, ns)
            _write_json(
                result_file,
                {
                    "ok": True,
                    "result": nx_context.json_safe(ns.get("result")),
                    "stdout": stdout_buf.getvalue(),
                },
            )
            return 0

        params = req.get("params") or {}
        action_table = {
            "session_state": lambda: nx_read_tools.get_session_state(session, uf, **params),
            "query_assembly": lambda: nx_read_tools.query_assembly(session, uf, **params),
            "query_drawings": lambda: nx_read_tools.query_drawings(session, uf, **params),
            "drafting_ops": lambda: nx_drafting_tools.drafting_ops(session, uf, **params),
            "inspect_geometry": lambda: nx_read_tools.inspect_geometry(session, uf, **params),
            "inspect_surface_quality": lambda: nx_read_tools.inspect_surface_quality(session, uf, **params),
            "create_primitive": lambda: nx_building_blocks.create_primitive(session, uf, **params),
            "extrude_profile": lambda: nx_building_blocks.extrude_profile(session, uf, **params),
            "drill_holes": lambda: nx_building_blocks.drill_holes(session, uf, **params),
            "modify_features": lambda: nx_building_blocks.modify_features(session, uf, **params),
            "place_or_move_component": lambda: nx_building_blocks.place_or_move_component(session, uf, **params),
            "surface_and_shell_op": lambda: nx_surface_tools.surface_and_shell_op(session, uf, **params),
            "batch_ops": lambda: nx_surface_tools.batch_ops(session, uf, **params),
            "capture_view": lambda: nx_write_tools.capture_view(session, uf, **params),
            "set_fine_display": lambda: nx_write_tools.set_fine_display(session, **params),
            "import_step_flat": lambda: nx_write_tools.import_step_flat(session, uf, **params),
            "safe_save": lambda: nx_write_tools.safe_save(session, **params),
            "export_cad": lambda: nx_write_tools.export_cad(session, uf, **params),
            "list_backups": lambda: safety_guard.list_backups(**params),
            "restore_backup": lambda: safety_guard.restore_backup(session=session, **params),
            "preflight_rebuild": lambda: safety_guard.preflight_rebuild(session=session, **params),
        }
        if action not in action_table:
            raise ValueError(f"[CRITICAL] Unknown NXMCP runner action: {action}")

        data = action_table[action]()
        _write_json(result_file, {"ok": True, "data": data, "stdout": stdout_buf.getvalue()})
        return 0
    except Exception as exc:
        _write_json(
            result_file,
            {
                "ok": False,
                "error": _format_actionable_error(exc, traceback.format_exc()),
                "stdout": stdout_buf.getvalue(),
            },
        )
        return 0
    finally:
        sys.stdout = old_stdout
