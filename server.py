"""NXMCP — High-precision live-takeover & API-grounded MCP Server for Siemens NX.

Transport: standard MCP over stdio (compatible with Antigravity, Codex, Claude Code, Cursor).
Supports tool-surface routing via `--profile` or `NXMCP_PROFILE`: `full` | `3d` | `drafting`.
"""
import json
import os
import socket
import struct
import sys
from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import Field

_ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)

import dxf_reader
import nx_api_index
import nx_precision_lib as nxp
import safety_guard

VALID_PROFILES = ("full", "3d", "drafting")
_DRAFTING_PLAYBOOK_PATH = os.path.join(_ROOT_DIR, "skills", "nxmcp-drafting", "SKILL.md")

BooleanOp = Literal["create", "unite", "subtract", "intersect"]
AxisPreset = Literal["X", "+X", "-X", "Y", "+Y", "-Y", "Z", "+Z", "-Z"]
PlanePreset = Literal["XY", "XZ", "YZ"]

BRIDGE_HOST = os.environ.get("NXMCP_HOST", "127.0.0.1")
BRIDGE_PORT = int(os.environ.get("NXMCP_PORT", "18312"))


def resolve_profile(argv=None, env=None) -> str:
    """Resolve active NXMCP toolset profile from CLI `--profile` or `NXMCP_PROFILE` env var."""
    args = list(sys.argv[1:] if argv is None else argv)
    env_map = os.environ if env is None else env
    raw_profile = None
    i = 0
    while i < len(args):
        tok = str(args[i])
        if tok == "--profile":
            if i + 1 >= len(args):
                raise ValueError("[CRITICAL] Missing profile value after '--profile' (expected: full, 3d, drafting)")
            raw_profile = str(args[i + 1]).strip().lower()
            i += 2
            continue
        if tok.startswith("--profile="):
            raw_profile = tok.split("=", 1)[1].strip().lower()
            if not raw_profile:
                raise ValueError("[CRITICAL] Empty '--profile=' value (expected: full, 3d, drafting)")
        i += 1

    if raw_profile is None:
        env_val = str(env_map.get("NXMCP_PROFILE", "") or "").strip().lower()
        raw_profile = env_val or "full"

    if raw_profile not in VALID_PROFILES:
        raise ValueError(
            f"[CRITICAL] Invalid NXMCP profile '{raw_profile}'. Expected one of: {', '.join(VALID_PROFILES)}"
        )
    return raw_profile


def build_instructions(profile: str) -> str:
    """Build compact protocol instructions tailored to the selected NXMCP tool profile."""
    if profile not in VALID_PROFILES:
        raise ValueError(f"[CRITICAL] Cannot build instructions for unknown profile '{profile}'")

    lines = [
        "NXMCP controls live Siemens NX on the UI main thread with automatic UndoMark & error rollback."
    ]
    if profile in ("3d", "full"):
        lines.extend([
            "1. Large-assembly funnel (L0->L3): Start with nx_get_session_state(summary_only=True); "
            "narrow via nx_query_assembly(parent_path/keyword/bbox_region) -> use occurrence_path -> "
            "nx_inspect_geometry(include_faces=False first); use nx_inspect_surface_quality for BSurface/open-edge/draft/mass.",
            "2. Modeling priority: PREFER semantic tools (nx_batch_ops for multi-step builds, nx_create_primitive, "
            "nx_extrude_profile, nx_drill_holes, nx_modify_features, nx_surface_and_shell_op, nx_place_or_move_component) "
            "over nx_exec_python. Use body_name / target_body='last_created' to avoid index drift. "
            "Call nx_lookup_api before unfamiliar NXOpen/UF code; preserve true ARC/CIRCLE curves.",
            "3. Verify & protect: Check solid/sheet/size/clearance + nx_capture_view before finishing. "
            "Save via nx_safe_save only; run nx_preflight_rebuild before multi-part rebuilds.",
        ])
    if profile == "drafting":
        lines.extend([
            "1. Drafting playbook & funnel: Read resource nxmcp://playbooks/drafting (or skills/nxmcp-drafting/SKILL.md) first; "
            "always start with nx_query_drawings(summary_only=True), then filter by sheet_name/view_name/keyword before reading details.",
            "2. Atomic creation & verification: Prefer nx_drafting_ops for multi-step sheets/views/dimensions/notes under 1 UndoMark; "
            "call nx_lookup_api before unfamiliar NXOpen.Drawings/Annotations code, check layout_warnings + nx_capture_view, "
            "export via nx_export_cad(format='pdf'|'dxf'|'dwg'), and save via nx_safe_save only.",
        ])
    elif profile == "full":
        lines.append(
            "4. 2D Drafting (on-demand): Read resource nxmcp://playbooks/drafting (or skills/nxmcp-drafting/SKILL.md); "
            "use nx_query_drawings(summary_only=True -> filters) and nx_drafting_ops rather than dumping all entities."
        )
    return "\n".join(lines)


def _read_drafting_playbook() -> str:
    if not os.path.isfile(_DRAFTING_PLAYBOOK_PATH):
        raise FileNotFoundError(
            f"[CRITICAL] Missing NXMCP drafting playbook file: {_DRAFTING_PLAYBOOK_PATH}"
        )
    with open(_DRAFTING_PLAYBOOK_PATH, "r", encoding="utf-8") as f:
        return f.read()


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


def _call_inspect_geometry(
    component_name: str = "",
    target_component_name: str = "",
    part_leaf: str = "",
    include_faces: bool = True,
    max_bodies: int = 40,
    max_faces_per_body: int = 400,
    auto_load_fully: bool = True,
    include_features: bool = False,
    feature_filter: str = "",
    include_drawings: bool = False,
) -> str:
    params = {
        "component_name": component_name or None,
        "target_component_name": target_component_name or None,
        "part_leaf": part_leaf or None,
        "include_faces": bool(include_faces),
        "max_bodies": int(max_bodies),
        "max_faces_per_body": int(max_faces_per_body),
        "auto_load_fully": bool(auto_load_fully),
        "include_features": bool(include_features),
        "feature_filter": feature_filter or None,
        "include_drawings": bool(include_drawings),
    }
    return json.dumps(
        _send_bridge_request({"action": "inspect_geometry", "undo": False, "params": params}),
        ensure_ascii=False,
        indent=2,
    )


def _call_export_cad(
    out_path: str,
    format: str = "step",
    body_indices: list[int] | None = None,
    target_bodies: list[int | str] | None = None,
    step_schema: str = "AP214",
    stl_chordal_tol: float = 0.05,
    stl_angular_tol: float = 15.0,
    stl_binary: bool = True,
    sheet_names: list[str] | None = None,
    dxf_export_data: str = "auto",
    allow_overwrite: bool = False,
) -> str:
    params = {
        "out_path": out_path,
        "format": format,
        "body_indices": [int(i) for i in body_indices] if body_indices is not None else None,
        "target_bodies": list(target_bodies) if target_bodies is not None else None,
        "step_schema": step_schema,
        "stl_chordal_tol": float(stl_chordal_tol),
        "stl_angular_tol": float(stl_angular_tol),
        "stl_binary": bool(stl_binary),
        "sheet_names": list(sheet_names) if sheet_names else None,
        "dxf_export_data": dxf_export_data,
        "allow_overwrite": bool(allow_overwrite),
    }
    return json.dumps(
        _send_bridge_request({"action": "export_cad", "undo": False, "params": params}),
        ensure_ascii=False,
        indent=2,
    )


def create_server(profile: str = "full") -> FastMCP:
    """Create a FastMCP instance configured for `full`, `3d`, or `drafting` toolsets."""
    server_obj = FastMCP("NXMCP", instructions=build_instructions(profile))

    # --- On-demand 2D Drafting Playbook Resource (drafting / full only) ---
    if profile in ("drafting", "full"):
        @server_obj.resource(
            "nxmcp://playbooks/drafting",
            name="NXMCP 2D Drafting Playbook",
            description="On-demand rules for 2D sheet/view projection, scale/spacing layout, and PDF/DXF/DWG export.",
            mime_type="text/markdown",
        )
        def drafting_playbook() -> str:
            return _read_drafting_playbook()

    # --- Common Core Tools (all profiles) ---
    @server_obj.tool()
    def nx_ping() -> str:
        """Check connection, main UI thread ticks, and PID of the live Siemens NX bridge."""
        return json.dumps(_send_bridge_request({"action": "ping"}, timeout_sec=5.0), ensure_ascii=False, indent=2)

    @server_obj.tool()
    def nx_get_session_state(
        summary_only: bool = True,
        tree_depth: int = 1,
        expr_filter: str = "",
        expr_limit: int = 80,
        parts_limit: int = 100,
        include_features: Annotated[bool, Field(description="Include Feature<->Expression<->Body lineage table.")] = False,
        feature_filter: str = "",
    ) -> str:
        """L0 session overview: active parts, IsModified list, filtered expressions, and optional feature lineage."""
        params = {
            "summary_only": bool(summary_only),
            "tree_depth": int(tree_depth),
            "expr_filter": expr_filter or None,
            "expr_limit": int(expr_limit),
            "parts_limit": int(parts_limit),
            "include_features": bool(include_features),
            "feature_filter": feature_filter or None,
        }
        return json.dumps(
            _send_bridge_request({"action": "session_state", "undo": False, "params": params}),
            ensure_ascii=False,
            indent=2,
        )

    @server_obj.tool()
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

    @server_obj.tool()
    def nx_capture_view(
        out_png_path: str,
        view_name: Literal["Active", "Top", "Front", "Right", "Left", "Back", "Bottom", "Isometric", "Trimetric"] = (
            "Active" if profile == "drafting" else "Trimetric"
        ),
        fit: bool = True,
        rendering_style: Literal[
            "ShadedWithEdges",
            "Shaded",
            "WireframeWithHiddenEdges",
            "WireframeWithDimHiddenEdges",
            "StaticWireframe",
        ] = "ShadedWithEdges",
        isolate_components: Annotated[
            list[str] | None,
            Field(description="Occurrence paths to isolate during capture, then unblank automatically."),
        ] = None,
    ) -> str:
        """Orient NX viewport and export PNG screenshot (optionally isolating components in crowded assemblies)."""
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

    @server_obj.tool()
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

    @server_obj.tool()
    def nx_list_undo_marks() -> str:
        """List current visible NX Undo marks (newest-first), distinguishing 'NXMCP:' marks from user manual steps."""
        return json.dumps(
            _send_bridge_request({"action": "list_undo_marks", "undo": False}),
            ensure_ascii=False,
            indent=2,
        )

    @server_obj.tool()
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

    @server_obj.tool()
    def nx_redo(steps: int = 1) -> str:
        """Step forward (下一步) by N undone steps: deterministically replays undone NXMCP steps (even after inspecting/capturing) or falls back to native Session.Redo() for manual steps."""
        params = {"steps": int(steps)}
        return json.dumps(
            _send_bridge_request({"action": "redo_steps", "undo": False, "params": params}),
            ensure_ascii=False,
            indent=2,
        )

    @server_obj.tool()
    def nx_list_backups(path: str) -> str:
        """Offline tool: list single-file _nxmcp_backups/ snapshots and full_snapshots/ for a .prt file or directory."""
        return json.dumps(safety_guard.list_backups(path), ensure_ascii=False, indent=2)

    @server_obj.tool()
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

    @server_obj.tool()
    def nx_set_directory_lock(target_dir: str, locked: bool = True, note: str = "") -> str:
        """Offline tool: set or remove .nxmcp_lock.json protection on a project CAD folder to guard against unapproved rebuilds."""
        return json.dumps(
            safety_guard.set_directory_lock(target_dir=target_dir, locked=bool(locked), note=note),
            ensure_ascii=False,
            indent=2,
        )

    @server_obj.tool()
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

    @server_obj.tool()
    def nx_lookup_api(query: str, kind: str = "", limit: int = 12, nx_base_dir: str = "") -> str:
        """Offline lookup of exact NXOpen / NXOpen.UF / NXOpenUI signatures from the installed NX XML docs (zero hallucination)."""
        res = nx_api_index.lookup_api(
            query=query,
            kind=kind or None,
            limit=limit,
            nx_base_dir=nx_base_dir or None,
        )
        return json.dumps(res, ensure_ascii=False, indent=2)

    @server_obj.tool()
    def nx_dxf_read_curves(dxf_path: str, stitch_tol: float = 0.05) -> str:
        """Offline precision DXF curve reader: extracts LINE/ARC/CIRCLE entities, true radii, and stitched closed loops."""
        return json.dumps(dxf_reader.read_dxf_curves(dxf_path, stitch_tol=stitch_tol), ensure_ascii=False, indent=2)

    # --- Profile-Tailored Inspect & Export Tools ---
    if profile == "3d":
        @server_obj.tool()
        def nx_inspect_geometry(
            component_name: str = "",
            target_component_name: str = "",
            part_leaf: str = "",
            include_faces: bool = True,
            max_bodies: int = 40,
            max_faces_per_body: int = 400,
            auto_load_fully: bool = True,
            include_features: bool = False,
            feature_filter: str = "",
        ) -> str:
            """L2 precision geometry verification: solid/sheet counts, radii, clearance, and features."""
            return _call_inspect_geometry(
                component_name=component_name,
                target_component_name=target_component_name,
                part_leaf=part_leaf,
                include_faces=include_faces,
                max_bodies=max_bodies,
                max_faces_per_body=max_faces_per_body,
                auto_load_fully=auto_load_fully,
                include_features=include_features,
                feature_filter=feature_filter,
                include_drawings=False,
            )

        @server_obj.tool()
        def nx_export_cad(
            out_path: str,
            format: Literal["step", "parasolid", "stl"] = "step",
            body_indices: list[int] | None = None,
            target_bodies: list[int | str] | None = None,
            step_schema: Literal["AP203", "AP214", "AP242", "AP242ED2"] = "AP214",
            stl_chordal_tol: float = 0.05,
            stl_angular_tol: float = 15.0,
            stl_binary: bool = True,
            allow_overwrite: bool = False,
        ) -> str:
            """Safely export WorkPart bodies (STEP/Parasolid/STL) with lock/overwrite guard."""
            return _call_export_cad(
                out_path=out_path,
                format=format,
                body_indices=body_indices,
                target_bodies=target_bodies,
                step_schema=step_schema,
                stl_chordal_tol=stl_chordal_tol,
                stl_angular_tol=stl_angular_tol,
                stl_binary=stl_binary,
                allow_overwrite=allow_overwrite,
            )
    elif profile == "drafting":
        @server_obj.tool()
        def nx_inspect_geometry(
            component_name: str = "",
            target_component_name: str = "",
            part_leaf: str = "",
            include_faces: bool = False,
            max_bodies: int = 40,
            max_faces_per_body: int = 400,
            auto_load_fully: bool = True,
            include_features: bool = False,
            feature_filter: str = "",
            include_drawings: Annotated[bool, Field(description="Include 2D Drafting sheets, views, dimensions, and notes.")] = True,
        ) -> str:
            """L2 geometry & 2D drawing verification: part bounds and Drafting sheets/views/dimensions/notes."""
            return _call_inspect_geometry(
                component_name=component_name,
                target_component_name=target_component_name,
                part_leaf=part_leaf,
                include_faces=include_faces,
                max_bodies=max_bodies,
                max_faces_per_body=max_faces_per_body,
                auto_load_fully=auto_load_fully,
                include_features=include_features,
                feature_filter=feature_filter,
                include_drawings=include_drawings,
            )

        @server_obj.tool()
        def nx_export_cad(
            out_path: str,
            format: Literal["pdf", "dxf", "dwg"] = "pdf",
            sheet_names: Annotated[list[str] | None, Field(description="Drafting sheet names for pdf/dxf/dwg export (all sheets if omitted).")] = None,
            dxf_export_data: Literal["auto", "drawing", "modeling"] = "drawing",
            allow_overwrite: bool = False,
        ) -> str:
            """Safely export 2D Drafting sheets (PDF/DXF/DWG) with lock/overwrite guard."""
            return _call_export_cad(
                out_path=out_path,
                format=format,
                sheet_names=sheet_names,
                dxf_export_data=dxf_export_data,
                allow_overwrite=allow_overwrite,
            )
    else:  # full
        @server_obj.tool()
        def nx_inspect_geometry(
            component_name: str = "",
            target_component_name: str = "",
            part_leaf: str = "",
            include_faces: bool = True,
            max_bodies: int = 40,
            max_faces_per_body: int = 400,
            auto_load_fully: bool = True,
            include_features: bool = False,
            feature_filter: str = "",
            include_drawings: Annotated[bool, Field(description="Include 2D Drafting sheets, views, dimensions, and notes.")] = False,
        ) -> str:
            """L2 precision geometry verification: solid/sheet counts, radii, clearance, features, and 2D drawings."""
            return _call_inspect_geometry(
                component_name=component_name,
                target_component_name=target_component_name,
                part_leaf=part_leaf,
                include_faces=include_faces,
                max_bodies=max_bodies,
                max_faces_per_body=max_faces_per_body,
                auto_load_fully=auto_load_fully,
                include_features=include_features,
                feature_filter=feature_filter,
                include_drawings=include_drawings,
            )

        @server_obj.tool()
        def nx_export_cad(
            out_path: str,
            format: Literal["step", "parasolid", "stl", "pdf", "dxf", "dwg"] = "step",
            body_indices: list[int] | None = None,
            target_bodies: list[int | str] | None = None,
            step_schema: Literal["AP203", "AP214", "AP242", "AP242ED2"] = "AP214",
            stl_chordal_tol: float = 0.05,
            stl_angular_tol: float = 15.0,
            stl_binary: bool = True,
            sheet_names: Annotated[list[str] | None, Field(description="Drafting sheet names for pdf/dxf/dwg export (all sheets if omitted).")] = None,
            dxf_export_data: Literal["auto", "drawing", "modeling"] = "auto",
            allow_overwrite: bool = False,
        ) -> str:
            """Safely export WorkPart bodies (STEP/Parasolid/STL) or 2D Drafting sheets (PDF/DXF/DWG) with lock/overwrite guard."""
            return _call_export_cad(
                out_path=out_path,
                format=format,
                body_indices=body_indices,
                target_bodies=target_bodies,
                step_schema=step_schema,
                stl_chordal_tol=stl_chordal_tol,
                stl_angular_tol=stl_angular_tol,
                stl_binary=stl_binary,
                sheet_names=sheet_names,
                dxf_export_data=dxf_export_data,
                allow_overwrite=allow_overwrite,
            )

    # --- 3D Modeling, Assembly & Surface Tools (3d / full only) ---
    if profile in ("3d", "full"):
        @server_obj.tool()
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

        @server_obj.tool()
        def nx_inspect_surface_quality(
            component_name: str = "",
            part_leaf: str = "",
            body_indices: list[int] | None = None,
            target_bodies: Annotated[list[int | str] | None, Field(description="Target body indices, body names, or ['last_created'].")] = None,
            edge_sample_count: int = 5,
            pull_direction: list[float] | None = None,
            g0_tol_mm: float = 0.01,
            g1_tol_deg: float = 1.0,
            density_kg_m3: float = 7850.0,
            include_mass_props: bool = True,
            max_issues: int = 30,
            ignore_sharp_planar: Annotated[bool, Field(description="Ignore expected sharp angles between two planar faces in g0_g1_issues_sample.")] = True,
        ) -> str:
            """Deep L3 surface & physical audit: open/free edges, G0/G1 continuity, min radius, draft undercut, and 3D mass."""
            params = {
                "component_name": component_name or None,
                "part_leaf": part_leaf or None,
                "body_indices": [int(i) for i in body_indices] if body_indices is not None else None,
                "target_bodies": list(target_bodies) if target_bodies is not None else None,
                "edge_sample_count": int(edge_sample_count),
                "pull_direction": [float(x) for x in pull_direction] if pull_direction is not None else None,
                "g0_tol_mm": float(g0_tol_mm),
                "g1_tol_deg": float(g1_tol_deg),
                "density_kg_m3": float(density_kg_m3),
                "include_mass_props": bool(include_mass_props),
                "max_issues": int(max_issues),
                "ignore_sharp_planar": bool(ignore_sharp_planar),
            }
            return json.dumps(
                _send_bridge_request({"action": "inspect_surface_quality", "undo": False, "params": params}),
                ensure_ascii=False,
                indent=2,
            )

        @server_obj.tool()
        def nx_create_primitive(
            shape: Literal["block", "cylinder", "tube", "cone", "revolve_profile"],
            origin: list[float] | None = None,
            axis: AxisPreset | list[float] = "Z",
            size_xyz: Annotated[list[float] | None, Field(description="[X,Y,Z] lengths for block")] = None,
            diameter: float | None = None,
            outer_diameter: Annotated[float | None, Field(description="OD for shape='tube'")] = None,
            inner_diameter: Annotated[float | None, Field(description="ID for shape='tube'")] = None,
            top_diameter: float = 0.0,
            height: float | None = None,
            profile_segments: Annotated[list[dict] | None, Field(description="LINE/ARC loop for shape='revolve_profile'")] = None,
            limit_deg: list[str] | None = None,
            boolean_op: BooleanOp = "create",
            target_body_index: int = 0,
            target_body: int | str | None = None,
            body_name: str = "",
            coplanar_overlap_mm: float = 0.0,
            verify_level: Literal["compact", "full"] = "compact",
        ) -> str:
            """Create primitive or hollow tube/revolve solid with optional boolean, overlap guard, and verification."""
            axis_val = [float(x) for x in axis] if isinstance(axis, (list, tuple)) else axis
            params = {
                "shape": shape,
                "origin": [float(x) for x in origin] if origin else [0.0, 0.0, 0.0],
                "axis": axis_val,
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
                "target_body": target_body,
                "body_name": body_name or None,
                "coplanar_overlap_mm": float(coplanar_overlap_mm),
                "verify_level": verify_level,
            }
            return json.dumps(
                _send_bridge_request({"action": "create_primitive", "undo": True, "label": f"Create {shape}", "params": params}),
                ensure_ascii=False,
                indent=2,
            )

        @server_obj.tool()
        def nx_extrude_profile(
            segments: Annotated[list[dict], Field(description="Closed LINE/ARC/CIRCLE segments (compatible with nx_dxf_read_curves).")],
            plane: PlanePreset = "XY",
            origin: list[float] | None = None,
            direction: Literal["", "X", "+X", "-X", "Y", "+Y", "-Y", "Z", "+Z", "-Z"] | list[float] = "",
            start_mm: float = 0.0,
            end_mm: float = 10.0,
            through_all: bool = False,
            boolean_op: BooleanOp = "create",
            target_body_index: int = 0,
            target_body: int | str | None = None,
            body_name: str = "",
            verify_level: Literal["compact", "full"] = "compact",
        ) -> str:
            """True-curve closed profile extrude/cut block with optional through_all and live verification."""
            dir_val = [float(x) for x in direction] if isinstance(direction, (list, tuple)) else (direction or None)
            params = {
                "segments": segments,
                "plane": plane,
                "origin": [float(x) for x in origin] if origin else None,
                "direction": dir_val,
                "start_mm": float(start_mm),
                "end_mm": float(end_mm),
                "through_all": bool(through_all),
                "boolean_op": boolean_op,
                "target_body_index": int(target_body_index),
                "target_body": target_body,
                "body_name": body_name or None,
                "verify_level": verify_level,
            }
            return json.dumps(
                _send_bridge_request({"action": "extrude_profile", "undo": True, "label": f"Extrude {boolean_op}", "params": params}),
                ensure_ascii=False,
                indent=2,
            )

        @server_obj.tool()
        def nx_drill_holes(
            diameter: float,
            points: list[list[float]] | None = None,
            grid: dict | None = None,
            bolt_circle: dict | None = None,
            axis: AxisPreset | list[float] = "-Z",
            depth: float = 0.0,
            through_all: bool = False,
            counterbore: dict | None = None,
            target_body_index: int = 0,
            target_body: int | str | None = None,
            verify_level: Literal["compact", "full"] = "compact",
        ) -> str:
            """Batch drill/counterbore holes from points, rectangular grid, or circular bolt_circle pattern."""
            axis_val = [float(x) for x in axis] if isinstance(axis, (list, tuple)) else axis
            params = {
                "diameter": float(diameter),
                "points": points,
                "grid": grid,
                "bolt_circle": bolt_circle,
                "axis": axis_val,
                "depth": float(depth),
                "through_all": bool(through_all),
                "counterbore": counterbore,
                "target_body_index": int(target_body_index),
                "target_body": target_body,
                "verify_level": verify_level,
            }
            return json.dumps(
                _send_bridge_request({"action": "drill_holes", "undo": True, "label": "Drill Holes", "params": params}),
                ensure_ascii=False,
                indent=2,
            )

        @server_obj.tool()
        def nx_modify_features(
            action: Literal["edge_chamfer", "edge_blend", "edit_expressions", "boolean"],
            body_index: int = 0,
            edge_selector: Literal[
                "all_top_edges",
                "all_bottom_edges",
                "vertical_edges",
                "circular_edges",
                "bbox_edges",
                "all_edges",
            ] = "all_top_edges",
            value_mm: float | None = None,
            distance2_mm: float | None = None,
            bbox_region: list[float] | None = None,
            radius_range: list[float] | None = None,
            expressions: dict | None = None,
            boolean_op: Literal["unite", "subtract", "intersect"] = "unite",
            target_body_index: int = 0,
            target_body: int | str | None = None,
            tool_body_indices: list[int] | None = None,
            tool_bodies: list[int | str] | None = None,
            body_name: str = "",
            verify_level: Literal["compact", "full"] = "compact",
        ) -> str:
            """Apply semantic edge chamfer/blend, batch expression updates + DoUpdate, or multi-body boolean."""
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
                "target_body": target_body,
                "tool_body_indices": [int(x) for x in tool_body_indices] if tool_body_indices else None,
                "tool_bodies": list(tool_bodies) if tool_bodies is not None else None,
                "body_name": body_name or None,
                "verify_level": verify_level,
            }
            return json.dumps(
                _send_bridge_request({"action": "modify_features", "undo": True, "label": f"Modify {action}", "params": params}),
                ensure_ascii=False,
                indent=2,
            )

        @server_obj.tool()
        def nx_place_or_move_component(
            mode: Literal["add", "move"] = "move",
            component_name: str = "",
            part_path: str = "",
            origin: list[float] | None = None,
            euler_deg: list[float] | None = None,
            reference_set: str = "Entire Part",
            delta_xyz: list[float] | None = None,
            rotate_axis: Literal["", "X", "+X", "-X", "Y", "+Y", "-Y", "Z", "+Z", "-Z"] | list[float] = "",
            rotate_deg: float = 0.0,
            rotate_pivot: list[float] | None = None,
            check_clearance_with: str = "",
        ) -> str:
            """Add child part or translate/rotate existing component around rotate_pivot with optional clearance check."""
            rot_axis_val = (
                [float(x) for x in rotate_axis]
                if isinstance(rotate_axis, (list, tuple))
                else (rotate_axis or None)
            )
            params = {
                "mode": mode,
                "component_name": component_name or None,
                "part_path": part_path or None,
                "origin": [float(x) for x in origin] if origin else [0.0, 0.0, 0.0],
                "euler_deg": [float(x) for x in euler_deg] if euler_deg else [0.0, 0.0, 0.0],
                "reference_set": reference_set,
                "delta_xyz": [float(x) for x in delta_xyz] if delta_xyz else [0.0, 0.0, 0.0],
                "rotate_axis": rot_axis_val,
                "rotate_deg": float(rotate_deg),
                "rotate_pivot": [float(x) for x in rotate_pivot] if rotate_pivot else None,
                "check_clearance_with": check_clearance_with or None,
            }
            return json.dumps(
                _send_bridge_request({"action": "place_or_move_component", "undo": True, "label": f"Component {mode}", "params": params}),
                ensure_ascii=False,
                indent=2,
            )

        @server_obj.tool()
        def nx_surface_and_shell_op(
            operation: Literal[
                "through_curves",
                "swept",
                "offset_surface",
                "sew",
                "thicken",
                "shell",
                "draft",
                "mirror_body",
            ],
            params: Annotated[
                dict | None,
                Field(
                    description="Operation dict: sections/guides/body_preference; body_index/face_selector/offset_distance; body_indices/expect_solid; first_offset; thickness/remove_faces/inward; angle_deg/pull_direction; plane/plane_offset/unite."
                ),
            ] = None,
            verify_level: Literal["compact", "full"] = "compact",
        ) -> str:
            """Freeform surface modeling, sewing sheets to solid, thickening, shelling, draft, and body mirror."""
            payload = {
                "operation": str(operation),
                "params": dict(params or {}),
                "verify_level": verify_level,
            }
            return json.dumps(
                _send_bridge_request({"action": "surface_and_shell_op", "undo": True, "label": f"Surface {operation}", "params": payload}),
                ensure_ascii=False,
                indent=2,
            )

        @server_obj.tool()
        def nx_batch_ops(
            ops: Annotated[
                list[dict],
                Field(
                    description="Ordered steps: [{tool: create_primitive|extrude_profile|drill_holes|modify_features|shell|draft|mirror_body|sew|thicken|through_curves|swept|offset_surface|place_or_move_component, params: {...}}, ...]."
                ),
            ],
            stop_on_error: bool = True,
            verify_level: Literal["compact", "full"] = "compact",
        ) -> str:
            """Execute multiple semantic modeling/process steps in 1 bridge call under 1 atomic UndoMark (auto-rollback on error)."""
            payload = {
                "ops": list(ops),
                "stop_on_error": bool(stop_on_error),
                "verify_level": verify_level,
            }
            return json.dumps(
                _send_bridge_request(
                    {"action": "batch_ops", "undo": True, "label": f"Batch ({len(ops)} ops)", "params": payload},
                    timeout_sec=150.0,
                ),
                ensure_ascii=False,
                indent=2,
            )

        @server_obj.tool()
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

        @server_obj.tool()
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

    # --- 2D Drafting Tools (drafting / full only) ---
    if profile in ("drafting", "full"):
        @server_obj.tool()
        def nx_query_drawings(
            component_name: str = "",
            part_leaf: str = "",
            summary_only: Annotated[bool, Field(description="L0 mode (True): return sheets & views catalog + counts only without dumping dimensions/notes.")] = True,
            sheet_name: str = "",
            view_name: str = "",
            keyword: str = "",
            item_kind: Literal["all", "dimensions", "notes"] = "all",
            verify_level: Literal["compact", "full"] = "compact",
            limit: int = 40,
            auto_load_fully: bool = True,
        ) -> str:
            """L0->L1 2D Drafting funnel: sheet/view catalog (summary_only=True) or filtered dimensions/notes (summary_only=False)."""
            params = {
                "component_name": component_name or None,
                "part_leaf": part_leaf or None,
                "summary_only": bool(summary_only),
                "sheet_name": sheet_name or None,
                "view_name": view_name or None,
                "keyword": keyword or None,
                "item_kind": item_kind,
                "verify_level": verify_level,
                "limit": int(limit),
                "auto_load_fully": bool(auto_load_fully),
            }
            return json.dumps(
                _send_bridge_request({"action": "query_drawings", "undo": False, "params": params}),
                ensure_ascii=False,
                indent=2,
            )

        @server_obj.tool()
        def nx_drafting_ops(
            ops: Annotated[
                list[dict],
                Field(
                    description="Ordered drafting steps: [{op: create_sheet|add_standard_views|add_base_view|add_projected_view|add_section_view|add_overall_dimensions|add_note|update_views, params: {...}}, ...]."
                ),
            ],
            stop_on_error: bool = True,
            verify_level: Literal["compact", "full"] = "compact",
        ) -> str:
            """Execute multiple 2D Drafting sheet/view/dimension/note ops in 1 bridge call under 1 atomic UndoMark with layout audit."""
            payload = {
                "ops": list(ops),
                "stop_on_error": bool(stop_on_error),
                "verify_level": verify_level,
            }
            return json.dumps(
                _send_bridge_request(
                    {"action": "drafting_ops", "undo": True, "label": f"Drafting ({len(ops)} ops)", "params": payload},
                    timeout_sec=150.0,
                ),
                ensure_ascii=False,
                indent=2,
            )

    server_obj._nxmcp_exports = {t.name: t.fn for t in server_obj._tool_manager.list_tools()}
    return server_obj


ACTIVE_PROFILE = resolve_profile()
NXMCP_INSTRUCTIONS = build_instructions(ACTIVE_PROFILE)
mcp = create_server(profile=ACTIVE_PROFILE)
globals().update(mcp._nxmcp_exports)


if __name__ == "__main__":
    mcp.run(transport="stdio")
