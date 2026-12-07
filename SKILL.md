---
name: nxmcp-precision-cad
description: >-
  Rules and precision workflows for operating Siemens NX (NX 2312+) through the live NXMCP server.
  Follow whenever inspecting parts, modifying NX assemblies, converting DXF/STEP, undoing/saving, or running nx_exec_python.
---

# NXMCP Precision CAD Rules & Pitfall Playbook

> **2D Drafting Tasks (On-Demand)**: For 2D drawing inspection, sheet/view setup, dimension checks, or PDF/DXF/DWG export, load [skills/nxmcp-drafting/SKILL.md](skills/nxmcp-drafting/SKILL.md) (or read MCP resource `nxmcp://playbooks/drafting`) instead of guessing drafting rules inline.

## 1. Decision Matrix: Incremental Edit vs. Whole-Model Rebuild (Strict L1 → L4)
Never escalate to a heavier level than needed. Rebuilding an entire directory when a local edit suffices is strictly forbidden.

| Level | When to Use | Required NXMCP Workflow | Strictly Forbidden |
| :--- | :--- | :--- | :--- |
| **L1: Parametric / Dimension Edit (Default First Choice)** | Only dimensions, offsets, hole diameters, or strokes changed and features/expressions exist. | Edit `Expressions` + `Update.DoUpdate` via `nx_exec_python` → `nx_inspect_geometry` → `nx_safe_save`. | Do NOT delete & recreate features; do NOT regenerate `.prt` files. |
| **L2: Single-Part Feature Edit** | Modifying geometry, ribs, holes, or brackets in 1 or a few specific `.prt` files. | Check `nx_get_session_state` → switch `WorkPart` to that single `.prt` → edit with `undo=True` → inspect/screenshot → `nx_safe_save(save_work_only=True)`. | Do NOT touch unrelated `.prt` files; do NOT run whole-assembly build scripts. |
| **L3: Assembly Positioning / Component Swap** | Rotating/moving components (e.g. 45° pose), suppressing or swapping standard parts (`MGN12`, motors). | Edit positioning/components in the top assembly only → `nx_safe_save(save_work_only=True)` (`SaveComponents.FalseValue`). | Do NOT re-export or overwrite child component `.prt` files. |
| **L4: Full-Assembly / Multi-Part Rebuild (Locked Gate)** | ONLY when ① building a new parametric assembly in an empty folder, OR ② user explicitly approves a full structural rebuild. | **MUST** run `nx_preflight_rebuild(target_dir)` first → if `blocked=True` (`protected_locked`, unsaved `IsModified` parts, `HAND_EDITED_ON_DISK`, or existing `.prt`s), STOP and obtain explicit user approval after full snapshot. | Never call raw `SaveAs` / `Parts.CloseAll` / `.Close` / `.prt` deletion, and NEVER bypass `NXMCP` via standalone terminal `run_journal.exe` scripts to overwrite `.prt` folders. |

---

## 2. Large-Assembly Funnel Read Protocol (Mandatory for 100+ Part Models: L0 → L1 → L2 → L3)
Never dump an entire multi-hundred-part assembly tree or inspect all bodies blindly. Always narrow scope down like a funnel:
1. **L0 Overview**: Start with `nx_get_session_state(summary_only=True)` (default). It returns total node counts, level-1 subassemblies, FULL unsaved `modified_parts`, and optional `expr_filter` without flooding context.
2. **L1 Targeted Drill-Down**: Use `nx_query_assembly(...)` to locate the 2~5 components relevant to the task:
   - Browse one level at a time via `parent_path="..."`;
   - Search by `keyword="..."`;
   - Find spatial neighbors via `bbox_region=[xmin, ymin, zmin, xmax, ymax, zmax]`.
   - Always use the returned unambiguous **`occurrence_path`** (e.g. `SUB_NEAR/BOLT#2`) when duplicate standard parts exist.
3. **L2 Local Inspection & Isolated View**:
   - Call `nx_inspect_geometry(component_name=<occurrence_path>, target_component_name=..., include_faces=False)` first (`auto_load_fully=True` loads ONLY the target part via `LoadThisPartFully()`; AABB branch-and-bound prunes distant bodies automatically). Pass `include_features=True` (or `nx_get_session_state(include_features=True)`) to inspect Feature↔Expression↔Body lineage before L1 edits, or `include_drawings=True` to read 2D sheets, views, dimensions, and notes.
   - For freeform B-Surfaces, open sheet diagnostics, CNC min-radius checks, draft-angle undercut scanning, or exact volume/mass/centroid queries, call `nx_inspect_surface_quality(...)`.
   - In crowded assemblies, pass `isolate_components=[...]` to `nx_capture_view` so outer housings are temporarily hidden for visual inspection and cleanly restored afterward.
4. **L3 Single-Part Write**: Switch `WorkPart` to the targeted single part, edit with `undo=True`, and save only that part via `nx_safe_save(save_work_only=True)`.

---

## 3. Save, Undo ("上一步"), Redo ("下一步") & Backup Recovery Rules
1. **Inspect First**: Always call `nx_get_session_state` before touching any part. Notice any part with `is_modified: true` (the user may have unsaved manual GUI edits in progress!).
2. **Atomic Undo / Redo**:
   - All geometry edits via `nx_exec_python` automatically set an `NXMCP:` Undo mark, snapshot `DisplayPart + WorkPart + UndoMark` anchors, and auto-roll back via `UndoToMark` if the script throws an exception.
   - `nx_list_undo_marks`, `nx_undo`, and `nx_redo` run natively on the main thread: `nx_redo` automatically restores the step's original `DisplayPart/WorkPart` (unless NX Undo timeline changed externally in GUI since undo, in which case it rejects stale replay instead of corrupting the wrong state), and falls back to `Session.Redo()` for manual marks.
   - `nx_undo` blocks crossing manual NX user marks by default (`allow_undo_user_marks=False`)—never override that without explicit user instruction.
3. **Safe Save, Directory Lock & Recovery**:
   - `nx_safe_save(save_work_only=True)` uses `SaveComponents.FalseValue` so modified child `.prt` files are never silently overwritten without `_nxmcp_backups/` snapshots, and refuses `HAND_EDITED_ON_DISK` files unless `allow_overwrite_manual_disk_edits=True`.
   - Use `nx_set_directory_lock(target_dir, locked=True, note=...)` to protect critical project folders (inherited by subdirectories).
   - Use `nx_list_backups(path)` + `nx_restore_backup(backup_path, target_prt_path, confirm_restore=True, reopen_in_nx=True)` to recover prior saved versions and reload open parts via `BasePart.Reopen`.
4. **No Multi-Version Clutter**: Never scatter `v1 / v2 / v3 / fixed` `.prt` files across the user's project root. Keep intermediate debug files or screenshots in temporary folders unless delivering them.

---

## 4. Semantic High-Precision Building Blocks (Prefer Over Raw Scripting)
Use these high-density semantic tools (`verify_level="compact"` by default, supporting `body_name` tagging and `target_body="last_created"|<name>` addressing) BEFORE writing raw `nx_exec_python` scripts — each executes atomically with Undo/Rollback and returns live verified dimensions:
1. **`nx_batch_ops`**: Execute an ordered sequence of `create_primitive` / `extrude_profile` / `drill_holes` / `modify_features` / `surface_and_shell_op` (`shell`, `draft`, `mirror_body`, `sew`, `thicken`, etc.) in **1 round-trip** under 1 atomic `UndoMark`.
2. **`nx_create_primitive`**: Create `block`, `cylinder`, hollow `tube` (`outer_diameter` + `inner_diameter`), `cone`, or UF `revolve_profile` in 1 call, with optional `unite`/`subtract` and `coplanar_overlap_mm`.
3. **`nx_extrude_profile`**: Extrude/cut closed `LINE/ARC/CIRCLE` segments (directly compatible with `nx_dxf_read_curves` output — never discretize arcs) on `XY/XZ/YZ`/custom planes with automatic `through_all`.
4. **`nx_drill_holes`**: Batch-drill through/blind/counterbored holes from `points`, rectangular `grid`, or circular `bolt_circle` PCD patterns in 1 boolean.
5. **`nx_modify_features`**: Semantic `edge_chamfer` / `edge_blend` using geometric selectors (`all_top_edges`, `all_bottom_edges`, `vertical_edges`, `circular_edges` + `radius_range`, `bbox_edges` — never guess Edge Tags), batch `edit_expressions` + `DoUpdate`, or multi-body `boolean`.
6. **`nx_place_or_move_component`**: Add standard parts or translate & rotate components around an arbitrary `rotate_pivot`, optionally verifying `check_clearance_with` in the same call.
7. **`nx_surface_and_shell_op`**: Unified freeform surface & process feature tool supporting `through_curves`, `swept`, `offset_surface`, `sew` (watertight sheet-to-solid with `TargetBodiesCollector`), `thicken`, `shell` (semantic face removal & inward/outward wall thickness), `draft` (taper angle along pull direction), and `mirror_body`.
8. **`nx_export_cad`**: Safely export WorkPart bodies to `STEP` (AP203/AP214/AP242 B-Rep), `Parasolid (.x_t)`, or `STL` (binary/ASCII), or 2D Drafting sheets to `PDF`, `DXF`, or `DWG` with overwrite/lock protection.

---

## 5. Precision CAD & NX 2312 API Rules
1. **No API Guessing**: Call `nx_lookup_api` first whenever unsure of a class, method signature, enum name, or `NXOpen.UF` return tuple in the installed NX version. Note: in NX Python, C# `UFModl` members are split across `uf.Modeling` (`AskFaceData`, `AskBodyType`, `AskMinimumDist`), `uf.ModlGeneral` (`AskBoundingBox`, `AskBoundingBoxExact`), and `uf.Modl` (`CreateRevolved`, `BooleanBody`), and `FeatureSigns` is `NXOpen.UF.ModlFeatureSigns`.
2. **Revolve Crashes in NX 2312**: Avoid `RevolveBuilder` on complex closed loops (known native memory crash). Use `nxp.revolve_closed_profile_uf(...)` (`UF.Modl.CreateRevolved` + `UF.Curve.CreateLine/CreateArcThru3pts`) instead.
3. **True Curves & Fine Display**: Never approximate circles/arcs with polygon chords. Preserve true `ARC/CIRCLE` geometry (`nx_dxf_read_curves` + `nx_inspect_geometry` checking `analytic_radii_mm`) and run `nx_set_fine_display` (`0.02 mm`) so circles do not display faceted.
4. **Boolean Coplanar Pitfall**: Two touching cylinders/blocks stacked face-to-face often fail `BooleanType.Unite` in NXOpen. Overlap internal joints cleanly (e.g. `1 mm` embedded overlap) while keeping exact external envelope heights.
5. **STEP Flattening**: External STEP assemblies (AP203/AP214/AP242) must use `nx_import_step_flat` (Parasolid `.x_t` flattening with color preservation) so `SaveAs` never drops component bodies.

---

## 6. Verification Loop ("See & Measure Before Claiming Done")
After creating or modifying geometry:
1. Call `nx_inspect_geometry` to verify `solid_count >= 1`, `sheet_count == 0`, exact bounding box / `size_xyz`, `analytic_radii_mm`, and `minimum_distance_mm` / `clash` against mating components.
2. Call `nx_capture_view` on the open NX window (`Front` / `Right` / `Trimetric`), inspect the exported PNG, and verify visual alignment against user arrows/annotations before reporting completion.
