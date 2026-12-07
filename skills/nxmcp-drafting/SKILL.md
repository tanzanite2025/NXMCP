---
name: nxmcp-drafting
description: >-
  On-demand rules and low-token workflows for 2D Engineering Drawings (Drafting) in Siemens NX 2312+ via NXMCP.
  Load ONLY when inspecting 2D drawing sheets/views/dimensions/notes, creating 2D drawings, or exporting PDF/DXF/DWG.
---

# NXMCP 2D Drafting Playbook (On-Demand)

Load this playbook ONLY for 2D Drafting tasks so pure 3D modeling sessions pay zero drafting-token cost.
For dedicated 2D sessions, you can launch NXMCP with `--profile drafting` (or `NXMCP_PROFILE=drafting`) while sharing the same live NX Bridge port (`18312`).

## 1. L0 -> L1 Drawing Read Funnel (Never Dump All Entities at Once)
- **Step L0 (Sheet/View Directory)**: Always call `nx_query_drawings(summary_only=True)` first. It skips 3D body scans and returns ONLY sheet names, `A4..A0` dimensions, `FirstAngle`/`ThirdAngle`, view lists (`borders_xy`), and total `dimension_count` / `note_count`.
- **Step L1 (Targeted Drill-Down)**: Call `nx_query_drawings(summary_only=False, sheet_name=..., view_name=..., keyword=..., item_kind="all"|"dimensions"|"notes", verify_level="compact")` to inspect only the relevant sheet/view/keywords. Avoid `verify_level="full"` unless modifying specific `journal_id` annotations.

## 2. Drafting Standards & Sheet Safe Zones
- **Projection Angle**:
  - `FirstAngle` (GB / ISO default in China/Europe): Top view placed **below** Front view; Left view placed **to the right** of Front view.
  - `ThirdAngle` (ANSI / ASME): Top view placed **above** Front view; Right view placed **to the right** of Front view.
  - Always match the target part or company template (`DrawingSheet.ProjectionAngle`) before adding projected views.
- **Standard Metric Sheet Sizes (W x H mm)** & recommended margins:
  - `A4`: `297 x 210` (or portrait `210 x 297`), reserve >= `25 mm` left binding edge, `>= 10 mm` top/right/bottom, plus lower-right title block zone (`~180 x 56 mm` for GB).
  - `A3`: `420 x 297` (default recommendation for most machined plates, brackets, housings).
  - `A2`: `594 x 420` | `A1`: `841 x 594` | `A0`: `1189 x 841`.

## 3. Atomic Drawing Creation (`nx_drafting_ops`) & NX 2312 API Discipline
- **Prefer `nx_drafting_ops` Over Raw Python**: Execute `create_sheet` -> `add_standard_views` / `add_section_view` -> `add_overall_dimensions` -> `add_note` in **1 atomic bridge call** under 1 `UndoMark` (`verify_level="compact"`). Check `layout_warnings` (`VIEW_OUT_OF_SHEET` / `VIEW_OVERLAP`) before calling `nx_capture_view`.
- **Scale Selection**: Pick clean standard scales (`1:1`, `1:2`, `1:5`, `1:10`, `2:1`, `5:1`; `scale="auto"` calculates this automatically) so orthogonal views fit inside ~65% of the sheet drawable area, leaving `>= 25 mm` gap for dimension chains and notes.
- **NX 2312 API Guardrails** (always verify via `nx_lookup_api` before custom `nx_exec_python`):
  - Standard drafting uses `NXOpen.Drawings.DraftingViewCollection` (`CreateBaseViewBuilder`, `CreateProjectedViewBuilder`), `NXOpen.Annotations.DimensionCollection.CreateRapidDimensionBuilder` (`part.Dimensions`), and `AnnotationManager.CreateDraftingNoteBuilder`.
  - **NEVER** call `NXOpen.Features.ShipDesign.DrawingPartBuilder.CreateDrawingSheetBuilder` (requires `nx_ship_basic` license); use Drafting sheet collection (`DrawingSheets.InsertSheet`) instead.
- **Visual Check Before Export**: Call `nx_capture_view(out_png_path=..., view_name="Active", fit=True)` after sheet/view creation or modification to confirm views updated (`IsOutOfDate == False`) and labels do not overlap.

## 4. Safe 2D Export (`nx_export_cad`)
- **PDF**: `nx_export_cad(out_path=..., format="pdf", sheet_names=[...])` uses `PrintPDFBuilder` (`AllowOverwrite` guard + directory lock honored).
- **DXF / DWG**: `nx_export_cad(out_path=..., format="dxf"|"dwg", sheet_names=[...], dxf_export_data="drawing"|"auto")` uses `DxfdwgCreator` (`ExportAs=Cgm` safe mode without brittle `.def` template errors).
- **Save Discipline**: Always save modified `.prt` drawings via `nx_safe_save(save_work_only=True)` (`_nxmcp_backups/` snapshots preserved).
