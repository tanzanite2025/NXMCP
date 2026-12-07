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

import dxf_reader
import nx_api_index
import nx_precision_lib as nxp
import safety_guard

mcp = FastMCP("NXMCP")

BRIDGE_HOST = os.environ.get("NXMCP_HOST", "127.0.0.1")
BRIDGE_PORT = int(os.environ.get("NXMCP_PORT", "18312"))


def _send_bridge_request(payload, timeout_sec=95.0):
    wire_payload = dict(payload)
    wire_payload.setdefault("timeout_ms", int(max(1.0, float(timeout_sec)) * 1000))
    raw = json.dumps(wire_payload, ensure_ascii=False).encode("utf-8")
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
def nx_get_session_state(
    summary_only: bool = True,
    tree_depth: int = 1,
    expr_filter: str = "",
    expr_limit: int = 80,
    parts_limit: int = 100,
) -> str:
    """L0 lightweight session overview: active WorkPart/DisplayPart, FULL unsaved IsModified list, filtered expressions, and top assembly stats.

    In large assemblies (hundreds of parts), keep summary_only=True to avoid context bloat, then use nx_query_assembly to drill down.
    """
    params = {
        "summary_only": bool(summary_only),
        "tree_depth": int(tree_depth),
        "expr_filter": expr_filter or None,
        "expr_limit": int(expr_limit),
        "parts_limit": int(parts_limit),
    }
    return json.dumps(
        _send_bridge_request({"action": "session_state", "undo": False, "params": params}),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_query_assembly(
    parent_path: str = "",
    depth: int = 0,
    keyword: str = "",
    bbox_region: list[float] | None = None,
    include_bbox: bool = False,
    include_suppressed: bool = True,
    limit: int = 60,
) -> str:
    """L1 assembly drill-down & search: expand 1 level by parent_path, match keyword across names/paths, or filter leaf parts by 3D bbox_region [xmin, ymin, zmin, xmax, ymax, zmax].

    Returns unambiguous occurrence_path strings (e.g. 'ROOT/SUB/BOLT#2') so duplicate standard parts can be targeted individually.
    Pass depth=0 to auto-choose (1 for hierarchy browse, 16 for keyword/bbox search).
    """
    params = {
        "parent_path": parent_path or None,
        "depth": int(depth) if int(depth) > 0 else None,
        "keyword": keyword or None,
        "bbox_region": [float(x) for x in bbox_region] if bbox_region else None,
        "include_bbox": bool(include_bbox),
        "include_suppressed": bool(include_suppressed),
        "limit": int(limit),
    }
    return json.dumps(
        _send_bridge_request({"action": "query_assembly", "undo": False, "params": params}),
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
    max_bodies: int = 40,
    max_faces_per_body: int = 400,
    auto_load_fully: bool = True,
) -> str:
    """L2 precision geometry verification: full solid/sheet counts, analytic face radii, AABB-pruned 3D clearance, and occurrence_path targeting."""
    params = {
        "component_name": component_name or None,
        "target_component_name": target_component_name or None,
        "part_leaf": part_leaf or None,
        "include_faces": bool(include_faces),
        "max_bodies": int(max_bodies),
        "max_faces_per_body": int(max_faces_per_body),
        "auto_load_fully": bool(auto_load_fully),
    }
    return json.dumps(
        _send_bridge_request({"action": "inspect_geometry", "undo": False, "params": params}),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_inspect_surface_quality(
    component_name: str = "",
    part_leaf: str = "",
    body_indices: list[int] | None = None,
    edge_sample_count: int = 5,
    pull_direction: list[float] | None = None,
    g0_tol_mm: float = 0.01,
    g1_tol_deg: float = 1.0,
    density_kg_m3: float = 7850.0,
    include_mass_props: bool = True,
    max_issues: int = 30,
) -> str:
    """Deep L3 surface & physical audit: open/free boundary edges (why sew fails), cross-edge G0/G1 continuity & flipped normals, min curvature radius, self-intersection/spikes, draft-angle undercut scan, and 3D mass/volume/centroid."""
    params = {
        "component_name": component_name or None,
        "part_leaf": part_leaf or None,
        "body_indices": [int(i) for i in body_indices] if body_indices is not None else None,
        "edge_sample_count": int(edge_sample_count),
        "pull_direction": [float(x) for x in pull_direction] if pull_direction is not None else None,
        "g0_tol_mm": float(g0_tol_mm),
        "g1_tol_deg": float(g1_tol_deg),
        "density_kg_m3": float(density_kg_m3),
        "include_mass_props": bool(include_mass_props),
        "max_issues": int(max_issues),
    }
    return json.dumps(
        _send_bridge_request({"action": "inspect_surface_quality", "undo": False, "params": params}),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_capture_view(
    out_png_path: str,
    view_name: str = "Trimetric",
    fit: bool = True,
    rendering_style: str = "ShadedWithEdges",
    isolate_components: list[str] | None = None,
) -> str:
    """Orient the live NX graphics viewport (Top, Front, Right, Left, Back, Bottom, Isometric, Trimetric) and export a PNG screenshot.

    In large assemblies, pass isolate_components=['SUB/COMP#1', ...] to temporarily hide unrelated bodies for unobstructed local inspection (automatically unblanked afterward).
    """
    params = {
        "out_png_path": out_png_path,
        "view_name": view_name or None,
        "fit": fit,
        "rendering_style": rendering_style or None,
        "isolate_components": list(isolate_components) if isolate_components else None,
    }
    return json.dumps(
        _send_bridge_request({"action": "capture_view", "undo": False, "params": params}),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_create_primitive(
    shape: str,
    origin: list[float] | None = None,
    axis: str = "Z",
    size_xyz: list[float] | None = None,
    diameter: float | None = None,
    outer_diameter: float | None = None,
    inner_diameter: float | None = None,
    top_diameter: float = 0.0,
    height: float | None = None,
    profile_segments: list[dict] | None = None,
    limit_deg: list[str] | None = None,
    boolean_op: str = "create",
    target_body_index: int = 0,
    coplanar_overlap_mm: float = 0.0,
) -> str:
    """Semantic CAD block: build block/cylinder/hollow tube/cone/UF-revolve with optional unite/subtract, coplanar overlap guard, and built-in radius/bbox verification.

    Use shape='tube' (outer_diameter, inner_diameter, height) to create sleeves/rings in 1 call.
    Returns live solid counts, size_xyz, and analytic_radii_mm immediately.
    """
    params = {
        "shape": shape,
        "origin": [float(x) for x in origin] if origin else [0.0, 0.0, 0.0],
        "axis": axis,
        "size_xyz": [float(x) for x in size_xyz] if size_xyz else None,
        "diameter": float(diameter) if diameter is not None else None,
        "outer_diameter": float(outer_diameter) if outer_diameter is not None else None,
        "inner_diameter": float(inner_diameter) if inner_diameter is not None else None,
        "top_diameter": float(top_diameter),
        "height": float(height) if height is not None else None,
        "profile_segments": profile_segments,
        "limit_deg": tuple(limit_deg) if limit_deg else ("0", "360"),
        "boolean_op": boolean_op,
        "target_body_index": int(target_body_index),
        "coplanar_overlap_mm": float(coplanar_overlap_mm),
    }
    return json.dumps(
        _send_bridge_request({"action": "create_primitive", "undo": True, "label": f"Create {shape}", "params": params}),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_extrude_profile(
    segments: list[dict],
    plane: str = "XY",
    origin: list[float] | None = None,
    direction: str = "",
    start_mm: float = 0.0,
    end_mm: float = 10.0,
    through_all: bool = False,
    boolean_op: str = "create",
    target_body_index: int = 0,
) -> str:
    """True-curve closed profile extrude/cut block: accepts exact LINE/ARC/CIRCLE segments (including nx_dxf_read_curves output) with optional through_all cut & live verification."""
    params = {
        "segments": segments,
        "plane": plane,
        "origin": [float(x) for x in origin] if origin else None,
        "direction": direction or None,
        "start_mm": float(start_mm),
        "end_mm": float(end_mm),
        "through_all": bool(through_all),
        "boolean_op": boolean_op,
        "target_body_index": int(target_body_index),
    }
    return json.dumps(
        _send_bridge_request({"action": "extrude_profile", "undo": True, "label": f"Extrude {boolean_op}", "params": params}),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_drill_holes(
    diameter: float,
    points: list[list[float]] | None = None,
    grid: dict | None = None,
    bolt_circle: dict | None = None,
    axis: str = "-Z",
    depth: float = 0.0,
    through_all: bool = False,
    counterbore: dict | None = None,
    target_body_index: int = 0,
) -> str:
    """Batch hole/counterbore drilling block: accepts explicit points, rectangular grid, or circular PCD bolt_circle and verifies hole cylinder radii."""
    params = {
        "diameter": float(diameter),
        "points": points,
        "grid": grid,
        "bolt_circle": bolt_circle,
        "axis": axis,
        "depth": float(depth),
        "through_all": bool(through_all),
        "counterbore": counterbore,
        "target_body_index": int(target_body_index),
    }
    return json.dumps(
        _send_bridge_request({"action": "drill_holes", "undo": True, "label": "Drill Holes", "params": params}),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_modify_features(
    action: str,
    body_index: int = 0,
    edge_selector: str = "all_top_edges",
    value_mm: float | None = None,
    distance2_mm: float | None = None,
    bbox_region: list[float] | None = None,
    radius_range: list[float] | None = None,
    expressions: dict | None = None,
    boolean_op: str = "unite",
    target_body_index: int = 0,
    tool_body_indices: list[int] | None = None,
) -> str:
    """Semantic refinement block: edge_chamfer / edge_blend via geometric edge selectors (all_top_edges, all_bottom_edges, vertical_edges, circular_edges, bbox_edges, all_edges), batch edit_expressions + DoUpdate, or multi-body boolean."""
    params = {
        "action": action,
        "body_index": int(body_index),
        "edge_selector": edge_selector,
        "value_mm": float(value_mm) if value_mm is not None else None,
        "distance2_mm": float(distance2_mm) if distance2_mm is not None else None,
        "bbox_region": [float(x) for x in bbox_region] if bbox_region else None,
        "radius_range": [float(x) for x in radius_range] if radius_range else None,
        "expressions": expressions,
        "boolean_op": boolean_op,
        "target_body_index": int(target_body_index),
        "tool_body_indices": [int(x) for x in tool_body_indices] if tool_body_indices else None,
    }
    return json.dumps(
        _send_bridge_request({"action": "modify_features", "undo": True, "label": f"Modify {action}", "params": params}),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_place_or_move_component(
    mode: str = "move",
    component_name: str = "",
    part_path: str = "",
    origin: list[float] | None = None,
    euler_deg: list[float] | None = None,
    reference_set: str = "Entire Part",
    delta_xyz: list[float] | None = None,
    rotate_axis: str = "",
    rotate_deg: float = 0.0,
    rotate_pivot: list[float] | None = None,
    check_clearance_with: str = "",
) -> str:
    """Assembly placement/positioning block: add a child part OR translate & rotate an existing component/occurrence_path around an arbitrary pivot point, with optional immediate clearance/clash check."""
    params = {
        "mode": mode,
        "component_name": component_name or None,
        "part_path": part_path or None,
        "origin": [float(x) for x in origin] if origin else [0.0, 0.0, 0.0],
        "euler_deg": [float(x) for x in euler_deg] if euler_deg else [0.0, 0.0, 0.0],
        "reference_set": reference_set,
        "delta_xyz": [float(x) for x in delta_xyz] if delta_xyz else [0.0, 0.0, 0.0],
        "rotate_axis": rotate_axis or None,
        "rotate_deg": float(rotate_deg),
        "rotate_pivot": [float(x) for x in rotate_pivot] if rotate_pivot else None,
        "check_clearance_with": check_clearance_with or None,
    }
    return json.dumps(
        _send_bridge_request({"action": "place_or_move_component", "undo": True, "label": f"Component {mode}", "params": params}),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def nx_surface_and_shell_op(
    operation: str,
    params: dict | None = None,
) -> str:
    """High-density freeform surface & process feature tool supporting undoable modeling operations.

    Supported operations:
    - through_curves: params={sections: [{type: circle|arc|rect|line|polyline, ...}, ...], body_preference: solid|sheet, patch_type: multiple|single}
    - swept: params={sections: [...], guides: [...], section_location: anywhere|ends_of_guides, interpolation: cubic|linear|blend}
    - offset_surface: params={body_index: 0, face_selector: all|planar|bsurface|top_planar|..., offset_distance: 2.0, flip: False}
    - sew: params={body_indices: [0, 1, ...], sew_type: solid|sheet, tolerance: 0.0254, expect_solid: True}
    - thicken: params={body_index: 0, face_selector: all|bsurface|[idx...], first_offset: 2.0, second_offset: 0.0, boolean_op: create|unite|subtract}
    - shell: params={body_index: 0, thickness: 2.0, remove_faces: top_planar|bottom_planar|largest_planar|none|[idx...], inward: True}
    - draft: params={body_index: 0, angle_deg: 3.0, pull_direction: "Z", stationary_face_selector: bottom_planar, face_selector: vertical_planar}
    - mirror_body: params={body_index: 0, plane: "XY"|"XZ"|"YZ"|{origin, normal}, plane_offset: 0.0, associative: True, unite: False}
    """
    payload = {
        "operation": str(operation),
        "params": dict(params or {}),
    }
    return json.dumps(
        _send_bridge_request({"action": "surface_and_shell_op", "undo": True, "label": f"Surface {operation}", "params": payload}),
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
def nx_export_cad(
    out_path: str,
    format: str = "step",
    body_indices: list[int] | None = None,
    step_schema: str = "AP214",
    stl_chordal_tol: float = 0.05,
    stl_angular_tol: float = 15.0,
    stl_binary: bool = True,
    allow_overwrite: bool = False,
) -> str:
    """Safely export active NX WorkPart bodies to STEP (AP203/AP214/AP242), Parasolid (.x_t), or STL with overwrite/lock guard."""
    params = {
        "out_path": out_path,
        "format": format,
        "body_indices": [int(i) for i in body_indices] if body_indices is not None else None,
        "step_schema": step_schema,
        "stl_chordal_tol": float(stl_chordal_tol),
        "stl_angular_tol": float(stl_angular_tol),
        "stl_binary": bool(stl_binary),
        "allow_overwrite": bool(allow_overwrite),
    }
    return json.dumps(
        _send_bridge_request({"action": "export_cad", "undo": False, "params": params}),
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
    return json.dumps(dxf_reader.read_dxf_curves(dxf_path, stitch_tol=stitch_tol), ensure_ascii=False, indent=2)


if __name__ == "__main__":
    mcp.run(transport="stdio")
