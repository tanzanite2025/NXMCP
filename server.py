"""NXMCP — High-precision live-takeover & API-grounded MCP Server for Siemens NX.

Transport: standard MCP over stdio (compatible with Antigravity, Codex, Claude Code, Cursor).
"""
import json
import os
import socket
import struct
import sys

from mcp.server.fastmcp import FastMCP

_ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)

import nx_api_index
import nx_precision_lib as nxp
import safety_guard

mcp = FastMCP("NXMCP")

BRIDGE_HOST = os.environ.get("NXMCP_HOST", "127.0.0.1")
BRIDGE_PORT = int(os.environ.get("NXMCP_PORT", "18312"))


def _send_bridge_request(payload, timeout_sec=95.0):
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    frame = struct.pack(">I", len(raw)) + raw
    try:
        with socket.create_connection((BRIDGE_HOST, BRIDGE_PORT), timeout=timeout_sec) as sock:
            sock.settimeout(timeout_sec)
            sock.sendall(frame)
            len_buf = b""
            while len(len_buf) < 4:
                chunk = sock.recv(4 - len(len_buf))
                if not chunk:
                    raise ConnectionError("[CRITICAL] NXMCP bridge closed connection before response header")
                len_buf += chunk
            resp_len = struct.unpack(">I", len_buf)[0]
            body = b""
            while len(body) < resp_len:
                chunk = sock.recv(min(65536, resp_len - len(body)))
                if not chunk:
                    raise ConnectionError("[CRITICAL] NXMCP bridge truncated response body")
                body += chunk
            resp = json.loads(body.decode("utf-8"))
    except OSError as exc:
        starter_py = os.path.join(_ROOT_DIR, "nx_bridge_host", "start_nxmcp_bridge.py")
        raise RuntimeError(
            f"[CRITICAL] Cannot connect to live Siemens NX window at {BRIDGE_HOST}:{BRIDGE_PORT} ({exc}). "
            f"Open Siemens NX via nx_bridge_host\\launch_nx_with_mcp.bat, OR press Alt+F8 in NX and run {starter_py}."
        ) from exc

    if not resp.get("ok"):
        rb = f" (rolled_back={resp.get('rolled_back')})" if "rolled_back" in resp else ""
        raise RuntimeError(f"[CRITICAL] NX bridge execution failed{rb}:\n{resp.get('error', resp)}")
    return resp


@mcp.tool()
def nx_ping() -> str:
    """Check connection, main UI thread ticks, and PID of the live Siemens NX bridge."""
    return json.dumps(_send_bridge_request({"action": "ping"}, timeout_sec=5.0), ensure_ascii=False, indent=2)


@mcp.tool()
def nx_get_session_state() -> str:
    """Inspect active Siemens NX WorkPart, DisplayPart, loaded parts, unsaved IsModified flags, expressions, and assembly tree."""
    return json.dumps(
        _send_bridge_request({"action": "session_state", "undo": False}),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_exec_python(
    code: str,
    undo_label: str = "NXMCP Python",
    undo: bool = True,
    rollback_on_error: bool = True,
    args_json: str = "{}",
    timeout_sec: float = 95.0,
) -> str:
    """Execute precision NXOpen / NXOpen.UF Python code directly inside the live Siemens NX UI main thread.

    Pre-bound variables inside code:
      - NXOpen, session / theSession, uf / theUfSession, nxp (nx_precision_lib), safety_guard
      - args (parsed from args_json), set `result = ...` to return structured data.
    Direct Save/SaveAs/SaveAll/Close/CloseAll and non-temp .prt file writes/deletes are blocked.
    Automatically pushes an NX UndoMark (unless undo=False) and rolls back partial edits on error.
    """
    parsed_args = json.loads(args_json) if args_json.strip() else {}
    return json.dumps(
        _send_bridge_request(
            {
                "action": "exec_python",
                "code": code,
                "args": parsed_args,
                "label": undo_label,
                "undo": bool(undo),
                "rollback_on_error": bool(rollback_on_error),
            },
            timeout_sec=max(1.0, float(timeout_sec)),
        ),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_inspect_geometry(
    component_name: str = "",
    target_component_name: str = "",
    part_leaf: str = "",
    include_faces: bool = True,
) -> str:
    """Measure solid/sheet counts, exact analytic face radii (cylinders/cones/torus), bounding boxes, and exact 3D minimum distance/clash."""
    params = {
        "component_name": component_name or None,
        "target_component_name": target_component_name or None,
        "part_leaf": part_leaf or None,
        "include_faces": include_faces,
    }
    return json.dumps(
        _send_bridge_request({"action": "inspect_geometry", "undo": False, "params": params}),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_capture_view(
    out_png_path: str,
    view_name: str = "Trimetric",
    fit: bool = True,
    rendering_style: str = "ShadedWithEdges",
) -> str:
    """Orient the live NX graphics viewport (Top, Front, Right, Left, Back, Bottom, Isometric, Trimetric) and export a PNG screenshot."""
    params = {
        "out_png_path": out_png_path,
        "view_name": view_name or None,
        "fit": fit,
        "rendering_style": rendering_style or None,
    }
    return json.dumps(
        _send_bridge_request({"action": "capture_view", "undo": False, "params": params}),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_set_fine_display(part_leaf: str = "", shaded_tol: float = 0.02, adv_vis_tol: float = 0.02) -> str:
    """Tighten display facet chord tolerance and regenerate facets so circular profiles never look polygonal."""
    params = {
        "part_leaf": part_leaf or None,
        "shaded_tol": float(shaded_tol),
        "adv_vis_tol": float(adv_vis_tol),
    }
    return json.dumps(
        _send_bridge_request({"action": "set_fine_display", "undo": True, "label": "Refine Facets", "params": params}),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_import_step_flat(
    step_path: str,
    out_prt_path: str,
    allow_overwrite: bool = False,
    timeout_sec: float = 180.0,
) -> str:
    """Import AP203/AP214/AP242 STEP and flatten via Parasolid .x_t into a single .prt with colors & automatic backup guard."""
    params = {
        "step_path": step_path,
        "out_prt_path": out_prt_path,
        "allow_overwrite": bool(allow_overwrite),
    }
    return json.dumps(
        _send_bridge_request(
            {"action": "import_step_flat", "undo": True, "label": "Import STEP Flat", "params": params},
            timeout_sec=max(1.0, float(timeout_sec)),
        ),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_safe_save(
    save_work_only: bool = True,
    create_backup: bool = True,
    save_modified_children: bool = False,
    allow_overwrite_manual_disk_edits: bool = False,
) -> str:
    """Safely save open NX part(s) after snapping _nxmcp_backups/ and recording manifest fingerprints.

    When save_work_only=True and save_modified_children=False, uses SaveComponents.FalseValue.
    Refuses to overwrite HAND_EDITED_ON_DISK parts unless allow_overwrite_manual_disk_edits=True.
    """
    params = {
        "save_work_only": bool(save_work_only),
        "create_backup": bool(create_backup),
        "save_modified_children": bool(save_modified_children),
        "allow_overwrite_manual_disk_edits": bool(allow_overwrite_manual_disk_edits),
    }
    return json.dumps(
        _send_bridge_request({"action": "safe_save", "undo": False, "params": params}),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_list_undo_marks() -> str:
    """List current visible NX Undo marks (newest-first), distinguishing 'NXMCP:' marks from user manual steps."""
    return json.dumps(
        _send_bridge_request({"action": "list_undo_marks", "undo": False}),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_undo(steps: int = 1, allow_undo_user_marks: bool = False) -> str:
    """Step backward (上一步) by N visible Undo marks using UndoLastNVisibleMarks (Redo-capable).

    Refuses to cross non-NXMCP manual user marks unless allow_undo_user_marks=True.
    """
    params = {"steps": int(steps), "allow_undo_user_marks": bool(allow_undo_user_marks)}
    return json.dumps(
        _send_bridge_request({"action": "undo_steps", "undo": False, "params": params}),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_redo(steps: int = 1) -> str:
    """Step forward (下一步) by N undone steps: deterministically replays undone NXMCP steps (even after inspecting/capturing) or falls back to native Session.Redo() for manual steps."""
    params = {"steps": int(steps)}
    return json.dumps(
        _send_bridge_request({"action": "redo_steps", "undo": False, "params": params}),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_list_backups(path: str) -> str:
    """Offline tool: list single-file _nxmcp_backups/ snapshots and full_snapshots/ for a .prt file or directory."""
    return json.dumps(safety_guard.list_backups(path), ensure_ascii=False, indent=2)


@mcp.tool()
def nx_restore_backup(
    backup_path: str,
    target_prt_path: str,
    confirm_restore: bool = False,
    reopen_in_nx: bool = True,
) -> str:
    """Restore a .prt from _nxmcp_backups/ after checking unsaved NX edits, snapping a pre_restore backup, and reopening in NX."""
    params = {
        "backup_path": backup_path,
        "target_prt_path": target_prt_path,
        "confirm_restore": bool(confirm_restore),
        "reopen_in_nx": bool(reopen_in_nx),
    }
    return json.dumps(
        _send_bridge_request({"action": "restore_backup", "undo": False, "params": params}),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_set_directory_lock(target_dir: str, locked: bool = True, note: str = "") -> str:
    """Offline tool: set or remove .nxmcp_lock.json protection on a project CAD folder to guard against unapproved rebuilds."""
    return json.dumps(
        safety_guard.set_directory_lock(target_dir=target_dir, locked=bool(locked), note=note),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_preflight_rebuild(target_dir: str, create_full_snapshot: bool = True, tag: str = "preflight") -> str:
    """Mandatory L4 gate before any multi-part / full-assembly rebuild: checks IsModified, manual disk edits, and snapshots directory."""
    params = {
        "target_dir": target_dir,
        "create_full_snapshot": bool(create_full_snapshot),
        "tag": tag,
    }
    return json.dumps(
        _send_bridge_request({"action": "preflight_rebuild", "undo": False, "params": params}),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_lookup_api(query: str, kind: str = "", limit: int = 12, nx_base_dir: str = "") -> str:
    """Offline lookup of exact NXOpen / NXOpen.UF / NXOpenUI signatures from the installed NX XML docs (zero hallucination)."""
    res = nx_api_index.lookup_api(
        query=query,
        kind=kind or None,
        limit=limit,
        nx_base_dir=nx_base_dir or None,
    )
    return json.dumps(res, ensure_ascii=False, indent=2)


@mcp.tool()
def nx_dxf_read_curves(dxf_path: str, stitch_tol: float = 0.05) -> str:
    """Offline precision DXF curve reader: extracts LINE/ARC/CIRCLE entities, true radii, and stitched closed loops."""
    return json.dumps(nxp.read_dxf_curves(dxf_path, stitch_tol=stitch_tol), ensure_ascii=False, indent=2)


if __name__ == "__main__":
    mcp.run(transport="stdio")
