"""Controlled Siemens NX modeling, viewport isolation/capture, STEP flattening, and safe saving helpers."""
import os
import shutil
import struct
import tempfile

import nx_context
import safety_guard

try:
    import NXOpen
    import NXOpen.Display
    import NXOpen.Gateway
    import NXOpen.UF
except ImportError:
    NXOpen = None


def set_fine_display(session, part_leaf=None, shaded_tol=0.02, adv_vis_tol=0.02):
    """Refine NX display facet chord tolerance so circular geometry never renders jagged/polygonal."""
    nx_context.require_nx()
    work = session.Parts.Work
    if work is None:
        raise RuntimeError("[CRITICAL] No active WorkPart to refine facets on.")
    targets = [nx_context.find_open_part_by_leaf(session, part_leaf)] if part_leaf else [work]

    updated_parts = []
    for p in targets:
        fb = p.CreateFacetSettingsBuilder()
        s_mode = NXOpen.Display.FacetSettingsBuilder.ShadedToleranceSetting.UserDefined
        a_mode = NXOpen.Display.FacetSettingsBuilder.AdvVisToleranceSetting.UserDefined
        fb.ShadedTolerance = s_mode
        fb.SetShadedFaceTol(s_mode, float(shaded_tol))
        fb.SetShadedEdgeTol(s_mode, float(shaded_tol))
        fb.AdvVisTolerance = a_mode
        fb.SetAdvVisFaceTol(a_mode, float(adv_vis_tol))
        fb.SetAdvVisEdgeTol(a_mode, float(adv_vis_tol))
        fb.Commit()
        fb.Destroy()
        p.RegenerateDisplayFacets(True)
        updated_parts.append(p.Leaf)

    try:
        work.ModelingViews.WorkView.Fit()
    except Exception:
        pass
    return {"updated_parts": updated_parts, "shaded_tolerance": float(shaded_tol), "adv_vis_tolerance": float(adv_vis_tol)}


def _collect_isolated_paths_and_keep_tags(session, isolate_components):
    """Resolve isolated component queries (names or occurrence_paths) and return blankable non-target bodies."""
    root_comp, _ = nx_context.get_assembly_root(session)
    if root_comp is None:
        raise RuntimeError("[CRITICAL] isolate_components requires an active assembly in DisplayPart/WorkPart.")

    all_nodes = nx_context.walk_occurrences(root_comp, max_depth=32)
    keep_paths = set()
    resolved_queries = []
    for q in isolate_components:
        comp, occ_path, _ = nx_context.resolve_component_by_query(session, q)
        resolved_queries.append(occ_path)
        for _, sub_path, _, _ in nx_context.walk_occurrences(comp, start_path=occ_path, max_depth=32):
            keep_paths.add(sub_path)

    to_blank = []
    for comp, occ_path, _, _ in all_nodes:
        if occ_path in keep_paths:
            continue
        proto = comp.Prototype.OwningPart
        if not bool(getattr(proto, "IsFullyLoaded", True)):
            continue
        for obj, _ in nx_context.iter_component_bodies(comp):
            if hasattr(obj, "IsBlanked") and not obj.IsBlanked:
                to_blank.append(obj)
    return resolved_queries, to_blank


def capture_view(
    session,
    uf,
    out_png_path,
    view_name=None,
    fit=True,
    rendering_style=None,
    isolate_components=None,
):
    """Orient active NX graphics viewport and export PNG screenshot using ImageExportBuilder (with auto-restored isolation)."""
    nx_context.require_nx()
    disp = session.Parts.Display
    if disp is None:
        raise RuntimeError("[CRITICAL] No active DisplayPart in NX session.")
    out_abs = os.path.abspath(out_png_path)
    os.makedirs(os.path.dirname(out_abs), exist_ok=True)
    if os.path.exists(out_abs):
        os.remove(out_abs)

    resolved_isolated = []
    temp_blanked = []
    if isolate_components:
        resolved_isolated, temp_blanked = _collect_isolated_paths_and_keep_tags(session, isolate_components)

    try:
        if temp_blanked:
            session.DisplayManager.BlankObjects(temp_blanked)

        wv = disp.Views.WorkView
        is_model_view = isinstance(wv, NXOpen.ModelingView)
        if rendering_style and is_model_view:
            style_enum = getattr(NXOpen.View.RenderingStyleType, rendering_style, None)
            if style_enum is None:
                raise ValueError(f"[CRITICAL] Unknown rendering_style: {rendering_style}")
            wv.RenderingStyle = style_enum

        if view_name and str(view_name).strip().lower() != "active":
            if not is_model_view:
                raise RuntimeError(
                    f"[CRITICAL] Active viewport is a 2D Drawing Sheet view; pass view_name='Active' to capture sheet, or switch to Modeling before orienting 3D view '{view_name}'."
                )
            canned = getattr(NXOpen.View.Canned, view_name, None)
            if canned is None:
                raise ValueError(
                    f"[CRITICAL] Unknown canned view '{view_name}'. Valid: Active, Top, Front, Right, Left, Back, Bottom, Isometric, Trimetric"
                )
            scale_adj = NXOpen.View.ScaleAdjustment.Fit if fit else NXOpen.View.ScaleAdjustment.Current
            wv.Orient(canned, scale_adj)
        elif fit:
            wv.Fit()

        ui = NXOpen.UI.GetUI()
        img_builder = ui.CreateImageExportBuilder()
        img_builder.FileFormat = NXOpen.Gateway.ImageExportBuilder.FileFormats.Png
        img_builder.FileName = out_abs
        img_builder.BackgroundOption = NXOpen.Gateway.ImageExportBuilder.BackgroundOptions.Original
        img_builder.EnhanceEdges = True
        img_builder.Commit()
        img_builder.Destroy()

        if not os.path.exists(out_abs):
            raise RuntimeError(f"[CRITICAL] NX ImageExportBuilder finished without writing PNG: {out_abs}")
        return {
            "png_path": out_abs,
            "bytes": os.path.getsize(out_abs),
            "view_name": view_name,
            "fit": fit,
            "isolated_components": resolved_isolated,
            "temporarily_blanked_bodies": len(temp_blanked),
        }
    finally:
        if temp_blanked:
            session.DisplayManager.UnblankObjects(temp_blanked)


def _detect_step_schema(step_path):
    with open(step_path, "r", encoding="utf-8", errors="ignore") as f:
        head = "".join(f.readline() for _ in range(30)).upper()
    if "AP203" in head or "CONFIG_CONTROL_DESIGN" in head:
        return "AP203"
    if "AP242" in head:
        return "AP242"
    return "AP214"


def _collect_occ_body_colors(comp, out_list):
    for obj, proto_b in nx_context.iter_component_bodies(comp):
        out_list.append((obj.Tag, int(proto_b.Color)))
    for ch in comp.GetChildren():
        _collect_occ_body_colors(ch, out_list)


def import_step_flat(session, uf, step_path, out_prt_path, allow_overwrite=False):
    """Import AP203/AP214/AP242 STEP and flatten via Parasolid .x_t into one self-contained .prt preserving colors."""
    nx_context.require_nx()
    if not os.path.exists(step_path):
        raise FileNotFoundError(f"[CRITICAL] STEP file not found: {step_path}")
    write_info = safety_guard.ensure_safe_part_write(
        out_prt_path, session=session, allow_overwrite=allow_overwrite, create_backup=True
    )

    prev_disp = session.Parts.Display
    prev_work = session.Parts.Work
    tmp_dir = tempfile.mkdtemp(prefix="nxmcp_step_")
    try:
        tmp_step = os.path.join(tmp_dir, "src.stp")
        tmp_assy = os.path.join(tmp_dir, "imp.prt")
        tmp_xt = os.path.join(tmp_dir, "flat.x_t")
        shutil.copy2(step_path, tmp_step)

        schema = _detect_step_schema(tmp_step)
        base_dir = session.GetEnvironmentVariableValue("UGII_BASE_DIR")
        imp_work = session.Parts.NewBaseDisplay("_nxmcp_step_tmp", NXOpen.BasePart.Units.Millimeters)
        if schema == "AP203":
            importer = session.DexManager.CreateStep203Importer()
            def_file = os.path.join(base_dir, "STEP203UG", "step203ug.def")
        elif schema == "AP242":
            importer = session.DexManager.CreateStep242Importer()
            def_file = os.path.join(base_dir, "STEP214UG", "step214ug.def")
        else:
            importer = session.DexManager.CreateStep214Importer()
            def_file = os.path.join(base_dir, "STEP214UG", "step214ug.def")

        importer.InputFile = tmp_step
        importer.OutputFile = tmp_assy
        importer.ImportTo = importer.ImportToOption.WorkPart
        importer.FlattenAssembly = False
        importer.FileOpenFlag = False
        importer.SettingsFile = def_file
        importer.Commit()
        importer.Destroy()

        if not os.path.exists(tmp_assy):
            st = imp_work.SaveAs(tmp_assy)
            st.Dispose()
        imp_work.Close(NXOpen.BasePart.CloseWholeTree.TrueValue, NXOpen.BasePart.CloseModified.CloseModified, None)

        assy_part, st = session.Parts.OpenBaseDisplay(tmp_assy)
        st.Dispose()
        ls = session.Parts.EnsurePartsLoadedFully([assy_part], True)
        ls.Dispose()

        tag_colors = []
        root = assy_part.ComponentAssembly.RootComponent
        if root is not None and len(list(root.GetChildren())) > 0:
            _collect_occ_body_colors(root, tag_colors)
        for b in assy_part.Bodies:
            tag_colors.append((b.Tag, int(b.Color)))
        if not tag_colors:
            raise RuntimeError(f"[CRITICAL] Imported STEP produced zero solid/sheet bodies: {step_path}")

        uf.Ps.ExportData([t for t, _ in tag_colors], tmp_xt)
        assy_part.Close(NXOpen.BasePart.CloseWholeTree.TrueValue, NXOpen.BasePart.CloseModified.CloseModified, None)

        flat_part = session.Parts.NewBaseDisplay("_nxmcp_flat_out", NXOpen.BasePart.Units.Millimeters)
        uf.Ps.ImportData(tmp_xt)
        flat_bodies = list(flat_part.Bodies)
        if len(flat_bodies) == len(tag_colors):
            for body, (_, color_idx) in zip(flat_bodies, tag_colors):
                dm = session.DisplayManager.NewDisplayModification()
                dm.ApplyToAllFaces = False
                dm.NewColor = color_idx
                dm.Apply([body])
                dm.Dispose()

        if os.path.exists(out_prt_path):
            os.remove(out_prt_path)
        os.makedirs(os.path.dirname(os.path.abspath(out_prt_path)), exist_ok=True)
        st_out = flat_part.SaveAs(out_prt_path)
        nx_context.check_part_save_status(st_out)
        safety_guard.record_manifest_write(out_prt_path, source_action="import_step_flat")
        flat_part.Close(NXOpen.BasePart.CloseWholeTree.TrueValue, NXOpen.BasePart.CloseModified.CloseModified, None)
        return {
            "step_path": os.path.abspath(step_path),
            "schema": schema,
            "out_prt_path": os.path.abspath(out_prt_path),
            "body_count": len(flat_bodies),
            "backup_path": write_info["backup_path"],
        }
    finally:
        try:
            if prev_disp is not None:
                st_rest = session.Parts.SetDisplay(prev_disp, False, False)
                st_rest.Dispose()
                if prev_work is not None:
                    session.Parts.SetWork(prev_work)
        except Exception:
            pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


def revolve_closed_profile_uf(
    session,
    uf,
    profile_segments,
    axis_origin=(0.0, 0.0, 0.0),
    axis_dir=(0.0, 0.0, 1.0),
    limit_deg=("0", "360"),
):
    """Build closed lines/arcs and revolve via UF.Modl.CreateRevolved (bypasses NX 2312 RevolveBuilder crash)."""
    nx_context.require_nx()
    work = session.Parts.Work
    if work is None:
        raise RuntimeError("[CRITICAL] No active WorkPart for revolve_closed_profile_uf.")
    curve_tags = []
    for seg in profile_segments:
        stype = seg["type"].upper()
        if stype == "LINE":
            p1, p2 = seg["start"], seg["end"]
            line_obj = work.Curves.CreateLine(
                NXOpen.Point3d(float(p1[0]), float(p1[1]), float(p1[2])),
                NXOpen.Point3d(float(p2[0]), float(p2[1]), float(p2[2])),
            )
            curve_tags.append(line_obj.Tag)
        elif stype == "ARC":
            p1, p2, p3 = seg["p1"], seg["p2"], seg["p3"]
            arc_obj, _ = work.Curves.CreateArc(
                NXOpen.Point3d(float(p1[0]), float(p1[1]), float(p1[2])),
                NXOpen.Point3d(float(p2[0]), float(p2[1]), float(p2[2])),
                NXOpen.Point3d(float(p3[0]), float(p3[1]), float(p3[2])),
                False,
            )
            curve_tags.append(arc_obj.Tag)
        else:
            raise ValueError(f"[CRITICAL] Unsupported revolve segment type: {stype}")

    if not curve_tags:
        raise ValueError("[CRITICAL] profile_segments cannot be empty")
    signs_enum = getattr(NXOpen.UF, "ModlFeatureSigns", None) or getattr(NXOpen.UF, "FeatureSigns", None)
    if signs_enum is None:
        raise RuntimeError("[CRITICAL] Neither NXOpen.UF.ModlFeatureSigns nor FeatureSigns found in this NX build.")
    null_sign = next((getattr(signs_enum, a) for a in dir(signs_enum) if a.lower() == "nullsign"), None)
    if null_sign is None:
        raise RuntimeError(f"[CRITICAL] Nullsign member missing on {signs_enum}")
    obj_tags = uf.Modl.CreateRevolved(
        curve_tags,
        [str(limit_deg[0]), str(limit_deg[1])],
        [float(x) for x in axis_origin],
        [float(x) for x in axis_dir],
        null_sign,
    )
    return {"curve_count": len(curve_tags), "created_feature_tags": [int(t) for t in obj_tags]}


def safe_save(
    session,
    save_work_only=True,
    create_backup=True,
    save_modified_children=False,
    allow_overwrite_manual_disk_edits=False,
):
    """Backup existing on-disk .prt files into _nxmcp_backups/ before saving active NX changes."""
    nx_context.require_nx()
    work = session.Parts.Work
    if work is None:
        raise RuntimeError("[CRITICAL] No active WorkPart to save.")

    work_full = nx_context.part_full_path(work)
    work_norm = os.path.normcase(work_full) if work_full else ""
    all_infos = list(nx_context.iter_session_parts(session))

    if save_work_only and not save_modified_children:
        targets = [work]
        untouched_modified = [
            {"leaf": info["leaf"], "full_path": info["norm_path"]}
            for info in all_infos
            if info["norm_path"] != work_norm and info["is_modified"]
        ]
    else:
        modified_children = [
            info["part"] for info in all_infos if info["norm_path"] != work_norm and info["is_modified"]
        ]
        targets = modified_children + ([work] if (save_work_only or bool(getattr(work, "IsModified", False))) else [])
        untouched_modified = []

    target_entries = []
    for p in targets:
        full_path = nx_context.part_full_path(p)
        if not full_path:
            raise RuntimeError(f"[CRITICAL] Part '{p.Leaf}' has never been saved to a path; call SaveAs explicitly.")
        target_entries.append((p, full_path))

    backups = []
    manual_edit_warnings = []
    for p, full_path in target_entries:
        if os.path.exists(full_path):
            scan = safety_guard.inspect_manual_edits(full_path)
            if scan["items"]:
                st_label = scan["items"][0]["status"]
                if st_label == "HAND_EDITED_ON_DISK" and not allow_overwrite_manual_disk_edits:
                    raise RuntimeError(
                        f"[CRITICAL] Refusing to overwrite manually edited disk file '{p.Leaf}' ({full_path}). "
                        "The .prt changed on disk since NXMCP's last save. "
                        "Inspect/backup first or pass allow_overwrite_manual_disk_edits=True intentionally."
                    )
                if st_label in ("HAND_EDITED_ON_DISK", "UNTRACKED_EXISTING"):
                    manual_edit_warnings.append({"part": p.Leaf, "path": full_path, "status": st_label})
    for p, full_path in target_entries:
        if os.path.exists(full_path) and create_backup:
            bpath = safety_guard.snapshot_backup(full_path, tag="save")
            if bpath:
                backups.append({"part": p.Leaf, "backup": bpath})

    saved = []
    for p, full_path in target_entries:
        st = p.Save(
            NXOpen.BasePart.SaveComponents.FalseValue,
            NXOpen.BasePart.CloseAfterSave.FalseValue,
        )
        nx_context.check_part_save_status(st)
        safety_guard.record_manifest_write(full_path, source_action="safe_save")
        saved.append(full_path)

    return {
        "saved": saved,
        "backups": backups,
        "untouched_modified_parts": untouched_modified,
        "manual_edit_warnings": manual_edit_warnings,
    }


def safe_save_as(part, out_prt_path, session=None, allow_overwrite=False, create_backup=True):
    """Safely SaveAs a newly built/modified part after safety_guard checks and _nxmcp_backups snapshotting."""
    nx_context.require_nx()
    if part is None:
        raise ValueError("[CRITICAL] safe_save_as requires a valid NXOpen.BasePart instance")
    write_info = safety_guard.ensure_safe_part_write(
        out_prt_path,
        session=session,
        allow_overwrite=allow_overwrite,
        create_backup=create_backup,
    )
    abs_out = write_info["target"]
    os.makedirs(os.path.dirname(abs_out), exist_ok=True)
    if write_info["existed"]:
        os.remove(abs_out)
    st = part.SaveAs(abs_out)
    nx_context.check_part_save_status(st)
    safety_guard.record_manifest_write(abs_out, source_action="safe_save_as")
    return {
        "saved_as": abs_out,
        "backup_path": write_info["backup_path"],
        "manual_status": write_info.get("manual_status"),
    }


def export_cad(
    session,
    uf,
    out_path,
    format="step",
    body_indices=None,
    target_bodies=None,
    step_schema="AP214",
    stl_chordal_tol=0.05,
    stl_angular_tol=15.0,
    stl_binary=True,
    sheet_names=None,
    dxf_export_data="auto",
    allow_overwrite=False,
):
    """Safely export active WorkPart geometry or 2D drawings to STEP, Parasolid (.x_t), STL, PDF, DXF, or DWG."""
    nx_context.require_nx()
    if not out_path:
        raise ValueError("[CRITICAL] export_cad requires non-empty 'out_path'.")
    work = session.Parts.Work
    if work is None:
        raise RuntimeError("[CRITICAL] No active WorkPart to export.")

    fmt = str(format or "step").strip().lower()
    if fmt not in ("step", "parasolid", "stl", "pdf", "dxf", "dwg"):
        raise ValueError(f"[CRITICAL] Unsupported export format '{format}'. Use: step, parasolid, stl, pdf, dxf, dwg.")

    target_body_objs = []
    if fmt in ("step", "parasolid", "stl"):
        body_spec = target_bodies if target_bodies is not None else body_indices
        target_body_objs = nx_context.resolve_target_bodies(work, body_spec)
    else:
        body_spec = target_bodies if target_bodies is not None else body_indices
        if body_spec is not None:
            target_body_objs = nx_context.resolve_target_bodies(work, body_spec)
        else:
            target_body_objs = list(work.Bodies)

    abs_out = os.path.abspath(out_path)
    out_dir = os.path.dirname(abs_out)
    lock_info = safety_guard.get_directory_lock(out_dir)
    if lock_info["locked"] and not allow_overwrite:
        raise RuntimeError(
            f"[CRITICAL] Refusing to export into locked directory ({lock_info['lock_file']}). "
            "Pass allow_overwrite=True or unlock folder first."
        )

    backup_path = None
    if os.path.exists(abs_out):
        if not allow_overwrite:
            raise FileExistsError(
                f"[CRITICAL] Target export file already exists: {abs_out}. Pass allow_overwrite=True intentionally."
            )
        backup_path = safety_guard.snapshot_backup(abs_out, tag="export")
        os.remove(abs_out)
    os.makedirs(out_dir, exist_ok=True)

    prev_disp = session.Parts.Display
    switched_display = False
    tmp_dir = tempfile.mkdtemp(prefix="nxmcp_exp_")
    try:
        if fmt == "parasolid":
            uf.Ps.ExportData([b.Tag for b in target_body_objs], abs_out)
        elif fmt == "stl":
            solid_tags = [b.Tag for b in target_body_objs if b.IsSolidBody]
            if not solid_tags:
                raise RuntimeError("[CRITICAL] STL export requires at least one solid body.")
            bin_tmp = abs_out if stl_binary else os.path.join(tmp_dir, "tmp_bin.stl")
            fp_bin = uf.Std.OpenBinaryStlFile(bin_tmp, False, "nxmcp_stl")
            try:
                for stag in solid_tags:
                    n_err, _ = uf.Std.PutSolidInStlFile(
                        fp_bin,
                        0,
                        stag,
                        0.0,
                        float(stl_angular_tol),
                        float(stl_chordal_tol),
                    )
                    if int(n_err) > 0:
                        raise RuntimeError(f"[CRITICAL] UFStd.PutSolidInStlFile reported {n_err} errors for tag {stag}.")
            finally:
                uf.Std.CloseStlFile(fp_bin)

            if not stl_binary:
                with open(bin_tmp, "rb") as bf:
                    raw = bf.read()
                if len(raw) < 84:
                    raise RuntimeError(f"[CRITICAL] Binary STL buffer too small ({len(raw)} bytes).")
                tri_count = struct.unpack("<I", raw[80:84])[0]
                with open(abs_out, "w", encoding="utf-8") as af:
                    af.write("solid nxmcp\n")
                    off = 84
                    for _ in range(tri_count):
                        nx_v, ny_v, nz_v, x1, y1, z1, x2, y2, z2, x3, y3, z3 = struct.unpack_from("<12f", raw, off)
                        off += 50
                        af.write(f"  facet normal {nx_v:.6e} {ny_v:.6e} {nz_v:.6e}\n")
                        af.write("    outer loop\n")
                        af.write(f"      vertex {x1:.6e} {y1:.6e} {z1:.6e}\n")
                        af.write(f"      vertex {x2:.6e} {y2:.6e} {z2:.6e}\n")
                        af.write(f"      vertex {x3:.6e} {y3:.6e} {z3:.6e}\n")
                        af.write("    endloop\n")
                        af.write("  endfacet\n")
                    af.write("endsolid nxmcp\n")
        elif fmt == "pdf":
            sheets = list(work.DrawingSheets)
            if not sheets:
                raise RuntimeError(f"[CRITICAL] WorkPart '{work.Leaf}' has no DrawingSheets to export as PDF.")
            if sheet_names:
                want = {str(n).strip().lower() for n in sheet_names}
                selected_sheets = [sh for sh in sheets if (getattr(sh, "Name", "") or "").strip().lower() in want]
                if not selected_sheets:
                    avail = [getattr(sh, "Name", "") for sh in sheets]
                    raise RuntimeError(f"[CRITICAL] sheet_names={sheet_names} matched 0 sheets. Available: {avail}")
            else:
                selected_sheets = sheets

            pb = work.PlotManager.CreatePrintPdfbuilder()
            try:
                pb.SourceBuilder.SetSheets(selected_sheets)
                pb.Filename = abs_out
                pb.Action = NXOpen.PrintPDFBuilder.ActionOption.Native
                pb.Commit()
            finally:
                pb.Destroy()
        elif fmt in ("dxf", "dwg"):
            sheets = list(work.DrawingSheets)
            mode_key = str(dxf_export_data or "auto").strip().lower()
            if mode_key == "auto":
                use_drawing = len(sheets) > 0
            elif mode_key == "drawing":
                if not sheets:
                    raise RuntimeError(f"[CRITICAL] dxf_export_data='drawing' but '{work.Leaf}' has no DrawingSheets.")
                use_drawing = True
            elif mode_key == "modeling":
                use_drawing = False
            else:
                raise ValueError(f"[CRITICAL] Invalid dxf_export_data '{dxf_export_data}'. Use: auto, drawing, modeling.")

            work_disk = nx_context.part_full_path(work)
            use_existing_disk = bool(work_disk and os.path.isfile(work_disk) and not bool(getattr(work, "IsModified", False)))

            if not use_existing_disk and not use_drawing:
                # Stage 3D bodies cleanly via Parasolid -> temporary saved .prt without touching original part
                if not target_body_objs:
                    raise RuntimeError(f"[CRITICAL] WorkPart '{work.Leaf}' contains zero bodies for DXF/DWG modeling export.")
                tmp_xt = os.path.join(tmp_dir, "_dxf_stage.x_t")
                tmp_prt = os.path.join(tmp_dir, "_dxf_stage.prt")
                uf.Ps.ExportData([b.Tag for b in target_body_objs], tmp_xt)
                stage_part = session.Parts.NewBaseDisplay("_nxmcp_dxf_stage", NXOpen.BasePart.Units.Millimeters)
                switched_display = True
                uf.Ps.ImportData(tmp_xt)
                st_sv = stage_part.SaveAs(tmp_prt)
                nx_context.check_part_save_status(st_sv)
                stage_part.Close(
                    NXOpen.BasePart.CloseWholeTree.TrueValue,
                    NXOpen.BasePart.CloseModified.CloseModified,
                    None,
                )
                src_prt_for_dxf = tmp_prt
                use_existing_disk = True
            else:
                src_prt_for_dxf = work_disk

            dc = session.DexManager.CreateDxfdwgCreator()
            try:
                if use_existing_disk and src_prt_for_dxf:
                    dc.ExportFrom = NXOpen.DxfdwgCreator.ExportFromOption.ExistingPart
                    dc.InputFile = src_prt_for_dxf
                else:
                    if prev_disp != work:
                        session.Parts.SetDisplay(work, False, False)
                        switched_display = True
                    dc.ExportFrom = NXOpen.DxfdwgCreator.ExportFromOption.DisplayPart

                dc.OutputFileType = (
                    NXOpen.DxfdwgCreator.OutputFileTypeOption.Dwg
                    if fmt == "dwg"
                    else NXOpen.DxfdwgCreator.OutputFileTypeOption.Dxf
                )
                if use_drawing:
                    dc.ExportData = NXOpen.DxfdwgCreator.ExportDataOption.Drawing
                    dc.ExportAs = NXOpen.DxfdwgCreator.ExportAsOption.Cgm
                    dc.OutputTo = NXOpen.DxfdwgCreator.OutputToOption.Drafting
                    if sheet_names:
                        dc.DrawingList = ",".join(str(n).strip() for n in sheet_names)
                    else:
                        dc.DrawingList = ",".join(getattr(sh, "Name", "") for sh in sheets if getattr(sh, "Name", ""))
                else:
                    dc.ExportData = NXOpen.DxfdwgCreator.ExportDataOption.Modeling
                    dc.ExportAs = NXOpen.DxfdwgCreator.ExportAsOption.Cgm
                    dc.OutputTo = NXOpen.DxfdwgCreator.OutputToOption.Modeling

                dc.LayerMask = "1-256"
                dc.FileSaveFlag = False
                dc.ProcessHoldFlag = True
                dc.OutputFile = abs_out
                dc.Commit()
            finally:
                dc.Destroy()
        else:
            schema_map = {
                "AP203": NXOpen.StepCreator.ExportAsOption.Ap203,
                "AP214": NXOpen.StepCreator.ExportAsOption.Ap214,
                "AP242": NXOpen.StepCreator.ExportAsOption.Ap242,
                "AP242ED2": NXOpen.StepCreator.ExportAsOption.Ap242ED2,
            }
            schema_key = str(step_schema or "AP214").strip().upper()
            if schema_key not in schema_map:
                raise ValueError(f"[CRITICAL] Unsupported step_schema '{step_schema}'. Use: AP203, AP214, AP242, AP242ED2.")

            tmp_xt = os.path.join(tmp_dir, "_step_stage.x_t")
            tmp_prt = os.path.join(tmp_dir, "_step_stage.prt")
            uf.Ps.ExportData([b.Tag for b in target_body_objs], tmp_xt)
            stage_part = session.Parts.NewBaseDisplay("_nxmcp_step_stage", NXOpen.BasePart.Units.Millimeters)
            switched_display = True
            uf.Ps.ImportData(tmp_xt)
            st_sv = stage_part.SaveAs(tmp_prt)
            nx_context.check_part_save_status(st_sv)
            stage_part.Close(
                NXOpen.BasePart.CloseWholeTree.TrueValue,
                NXOpen.BasePart.CloseModified.CloseModified,
                None,
            )

            sc = session.DexManager.CreateStepCreator()
            try:
                sc.ExportFrom = NXOpen.StepCreator.ExportFromOption.ExistingPart
                sc.InputFile = tmp_prt
                sc.ExportAs = schema_map[schema_key]
                sc.LayerMask = "1-256"
                sc.ObjectTypes.Solids = True
                sc.ObjectTypes.Surfaces = True
                sc.ObjectTypes.Curves = True
                sc.FileSaveFlag = False
                sc.ProcessHoldFlag = True
                sc.ExportSelectionBlock.SelectionScope = NXOpen.ObjectSelector.Scope.EntirePart
                sc.OutputFile = abs_out
                sc.Commit()
            finally:
                sc.Destroy()

            step_text = open(abs_out, "r", encoding="utf-8", errors="ignore").read() if os.path.isfile(abs_out) else ""
            if "MANIFOLD_SOLID_BREP" not in step_text and "SHELL_BASED_SURFACE_MODEL" not in step_text:
                raise RuntimeError(
                    f"[CRITICAL] STEP export '{abs_out}' contains no solid/surface B-Rep entities."
                )
    finally:
        if switched_display and prev_disp is not None:
            session.Parts.SetDisplay(prev_disp, False, False)
            session.Parts.SetWork(work)
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if not os.path.isfile(abs_out) or os.path.getsize(abs_out) == 0:
        raise RuntimeError(f"[CRITICAL] Export completed but output file missing or empty: {abs_out}")

    return {
        "format": fmt,
        "out_path": abs_out,
        "size_bytes": os.path.getsize(abs_out),
        "exported_body_count": len(target_body_objs),
        "work_part": work.Leaf,
        "backup_path": backup_path,
    }
