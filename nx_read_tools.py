"""Read-only L0/L1/L2 Siemens NX session, assembly funnel query, and precision geometry inspection tools."""
from collections import Counter
import math

import nx_context

try:
    import NXOpen
    import NXOpen.UF
except ImportError:
    NXOpen = None


FACE_TYPE_MAP = {
    16: "Cylinder",
    17: "Cone",
    18: "Sphere",
    19: "Torus",
    20: "RevolvedSurface",
    21: "ExtrudedSurface",
    22: "Planar",
    23: "Blend",
    43: "BSurface",
    65: "OffsetSurface",
    66: "ForeignSurface",
}


def _serialize_component(comp, max_depth=8, depth=0):
    pos, ori = comp.GetPosition()
    node = {
        "name": comp.Name,
        "leaf": comp.Prototype.OwningPart.Leaf,
        "full_path": comp.Prototype.OwningPart.FullPath,
        "suppressed": bool(comp.IsSuppressed),
        "position": [round(pos.X, 4), round(pos.Y, 4), round(pos.Z, 4)],
        "orientation_axes": {
            "x": [round(ori.Xx, 6), round(ori.Xy, 6), round(ori.Xz, 6)],
            "y": [round(ori.Yx, 6), round(ori.Yy, 6), round(ori.Yz, 6)],
            "z": [round(ori.Zx, 6), round(ori.Zy, 6), round(ori.Zz, 6)],
        },
        "children": [],
    }
    if depth < max_depth:
        for ch in comp.GetChildren():
            node["children"].append(_serialize_component(ch, max_depth=max_depth, depth=depth + 1))
    return node


def _assembly_quick_stats(root_comp, max_visit=10000):
    """Lightweight assembly traversal returning total component count, depth, and level-1 direct children."""
    if root_comp is None:
        return None
    direct_children = []
    for ch in root_comp.GetChildren():
        proto = ch.Prototype.OwningPart
        direct_children.append({
            "name": ch.Name,
            "display_name": ch.DisplayName,
            "leaf": proto.Leaf,
            "suppressed": bool(ch.IsSuppressed),
            "is_fully_loaded": bool(getattr(proto, "IsFullyLoaded", True)),
            "child_count": len(list(ch.GetChildren())),
        })
    total_nodes = 0
    max_depth_seen = 0
    stack = [(root_comp, 0)]
    truncated_walk = False
    while stack:
        cur, d = stack.pop()
        if total_nodes >= max_visit:
            truncated_walk = True
            break
        total_nodes += 1
        if d > max_depth_seen:
            max_depth_seen = d
        for ch in cur.GetChildren():
            stack.append((ch, d + 1))
    return {
        "root_name": root_comp.Name,
        "root_leaf": root_comp.Prototype.OwningPart.Leaf,
        "total_component_nodes": total_nodes,
        "max_depth_seen": max_depth_seen,
        "walk_truncated": truncated_walk,
        "direct_children_count": len(direct_children),
        "direct_children": direct_children,
    }


def _collect_features_summary(part_obj, feature_filter=None, limit=80):
    """Build Feature <-> Expression & Body lineage table without dumping raw internals."""
    if part_obj is None:
        return {"total": 0, "matched": 0, "truncated": False, "items": []}

    # Pre-index Expression -> OwningFeature tag as fallback for builders not populating GetExpressions()
    expr_by_feat = {}
    for expr in part_obj.Expressions:
        try:
            own_f = expr.GetOwningFeature()
        except Exception:
            own_f = None
        if own_f is not None:
            try:
                val = round(float(expr.Value), 6)
            except Exception:
                val = expr.RightHandSide
            expr_by_feat.setdefault(own_f.Tag, {})[expr.Name] = {
                "name": expr.Name,
                "rhs": expr.RightHandSide,
                "value": val,
            }

    all_items = []
    feats = list(part_obj.Features)
    needle = str(feature_filter).strip().lower() if feature_filter else ""
    for fidx, feat in enumerate(feats):
        if bool(getattr(feat, "IsInternal", False)):
            continue
        fname = getattr(feat, "Name", "") or ""
        ftype = getattr(feat, "FeatureType", "") or ""
        jid = getattr(feat, "JournalIdentifier", "") or ""

        linked_map = dict(expr_by_feat.get(feat.Tag, {}))
        if hasattr(feat, "GetExpressions"):
            for expr in feat.GetExpressions():
                if expr.Name not in linked_map:
                    try:
                        val = round(float(expr.Value), 6)
                    except Exception:
                        val = expr.RightHandSide
                    linked_map[expr.Name] = {
                        "name": expr.Name,
                        "rhs": expr.RightHandSide,
                        "value": val,
                    }

        body_names = []
        if hasattr(feat, "GetBodies"):
            for b in feat.GetBodies():
                bname = getattr(b, "Name", "") or ""
                body_names.append(bname if bname else f"tag:{b.Tag}")

        item = {
            "index": fidx,
            "name": fname,
            "feature_type": ftype,
            "journal_id": jid,
            "suppressed": bool(getattr(feat, "Suppressed", False)),
            "bodies": body_names,
            "expressions": list(linked_map.values()),
        }
        all_items.append(item)

    if needle:
        matched = [
            it
            for it in all_items
            if needle in it["name"].lower()
            or needle in it["feature_type"].lower()
            or needle in it["journal_id"].lower()
            or any(needle in bn.lower() for bn in it["bodies"])
            or any(needle in ex["name"].lower() for ex in it["expressions"])
        ]
    else:
        matched = all_items

    lim = max(1, int(limit))
    out_items = matched[:lim]
    return {
        "total": len(all_items),
        "matched": len(matched),
        "truncated": len(matched) > len(out_items),
        "items": out_items,
    }


def get_session_state(
    session,
    uf,
    summary_only=True,
    tree_depth=1,
    expr_filter=None,
    expr_limit=80,
    parts_limit=100,
    include_features=False,
    feature_filter=None,
    features_limit=80,
):
    """Return L0 lightweight NX session summary (always full IsModified list), filtered expressions, and optional shallow tree."""
    nx_context.require_nx()
    work = session.Parts.Work
    disp = session.Parts.Display
    all_infos = list(nx_context.iter_session_parts(session))

    modified_parts = []
    prioritized_parts = []
    other_parts = []
    partially_loaded_count = 0

    for info in all_infos:
        p = info["part"]
        is_work = work is not None and p.Tag == work.Tag
        is_disp = disp is not None and p.Tag == disp.Tag
        is_mod = info["is_modified"]
        is_loaded = info["is_fully_loaded"]
        if not is_loaded:
            partially_loaded_count += 1

        include_body_cnt = is_loaded and (not summary_only or is_work or is_disp or is_mod)
        entry = {
            "leaf": info["leaf"],
            "full_path": info["full_path"],
            "is_work": is_work,
            "is_display": is_disp,
            "is_modified": is_mod,
            "is_fully_loaded": is_loaded,
            "body_count": len(list(p.Bodies)) if include_body_cnt else None,
        }
        if is_mod:
            modified_parts.append({"leaf": info["leaf"], "full_path": info["full_path"], "is_work": is_work})
        if is_mod or is_work or is_disp:
            prioritized_parts.append(entry)
        else:
            other_parts.append(entry)

    p_lim = max(1, int(parts_limit))
    ordered_parts = prioritized_parts + other_parts
    loaded_parts_out = ordered_parts[:p_lim]

    all_expressions = []
    if work is not None:
        for expr in work.Expressions:
            try:
                val = float(expr.Value)
            except Exception:
                val = expr.RightHandSide
            all_expressions.append({
                "name": expr.Name,
                "rhs": expr.RightHandSide,
                "value": val,
            })

    if expr_filter:
        needle = str(expr_filter).strip().lower()
        matched_exprs = [
            e for e in all_expressions
            if needle in e["name"].lower() or needle in str(e["rhs"]).lower()
        ]
    else:
        matched_exprs = all_expressions

    e_lim = max(1, int(expr_limit))
    expr_out = matched_exprs[:e_lim]
    root_for_overview, _ = nx_context.get_assembly_root(session)
    assembly_overview = _assembly_quick_stats(root_for_overview) if root_for_overview is not None else None
    assembly_tree = (
        _serialize_component(root_for_overview, max_depth=max(0, int(tree_depth)))
        if (not summary_only and root_for_overview is not None)
        else None
    )

    out = {
        "ugii_base_dir": session.GetEnvironmentVariableValue("UGII_BASE_DIR"),
        "ugii_lang": session.GetEnvironmentVariableValue("UGII_LANG"),
        "summary_only": bool(summary_only),
        "work_part": work.Leaf if work is not None else None,
        "display_part": disp.Leaf if disp is not None else None,
        "loaded_part_count": len(all_infos),
        "partially_loaded_part_count": partially_loaded_count,
        "modified_parts_count": len(modified_parts),
        "modified_parts": modified_parts,
        "loaded_parts_truncated": len(ordered_parts) > len(loaded_parts_out),
        "loaded_parts": loaded_parts_out,
        "work_expression_total": len(all_expressions),
        "work_expression_matched_count": len(matched_exprs),
        "work_expressions_truncated": len(matched_exprs) > len(expr_out),
        "work_expressions": expr_out,
        "assembly_overview": assembly_overview,
        "assembly_tree": assembly_tree,
    }
    if include_features and work is not None:
        out["work_features"] = _collect_features_summary(work, feature_filter=feature_filter, limit=features_limit)
    return out


def query_assembly(
    session,
    uf,
    parent_path=None,
    depth=None,
    keyword=None,
    bbox_region=None,
    include_bbox=False,
    include_suppressed=True,
    limit=60,
):
    """L1 assembly drill-down & search: expand 1 level by parent_path, match keyword, or filter by 3D bbox_region."""
    nx_context.require_nx()
    root_comp, owning = nx_context.get_assembly_root(session)
    if root_comp is None:
        raise RuntimeError(
            f"[CRITICAL] Active session has no Assembly RootComponent (Display/Work={getattr(owning, 'Leaf', None)})."
        )

    all_nodes = nx_context.walk_occurrences(root_comp, max_depth=32)
    start_node = all_nodes[0]
    if parent_path:
        target_p = str(parent_path).strip().lower()
        found = [n for n in all_nodes if n[1].lower() == target_p]
        if not found:
            raise ValueError(f"[CRITICAL] parent_path not found in assembly tree: {parent_path}")
        start_node = found[0]

    search_depth = int(depth) if depth is not None else (16 if (keyword or bbox_region) and not parent_path else 1)
    sub_nodes = nx_context.walk_occurrences(
        start_node[0],
        start_path=start_node[1],
        start_parent=start_node[3],
        max_depth=max(0, search_depth),
    )
    candidates = sub_nodes[1:] if len(sub_nodes) > 1 or parent_path or not (keyword or bbox_region) else sub_nodes

    region_box = None
    if bbox_region:
        if len(bbox_region) != 6:
            raise ValueError("[CRITICAL] bbox_region must be [xmin, ymin, zmin, xmax, ymax, zmax]")
        region_box = [float(x) for x in bbox_region]

    kw = str(keyword).strip().lower() if keyword else None
    matched = []
    unloaded_skipped = 0

    for comp, occ_path, rel_depth, p_path in candidates:
        suppressed = bool(comp.IsSuppressed)
        if not include_suppressed and suppressed:
            continue
        proto = comp.Prototype.OwningPart
        leaf = proto.Leaf
        disp_name = comp.DisplayName
        full_path = nx_context.part_full_path(proto)
        is_loaded = bool(getattr(proto, "IsFullyLoaded", True))

        if kw and kw not in f"{comp.Name} {disp_name} {leaf} {full_path} {occ_path}".lower():
            continue

        comp_bb = None
        if region_box is not None:
            if not is_loaded:
                unloaded_skipped += 1
                continue
            if len(list(proto.Bodies)) == 0:
                continue
            comp_bb = nx_context.component_union_bbox(uf, comp)
            if comp_bb is None or not nx_context.boxes_intersect(comp_bb, region_box):
                continue
        elif include_bbox and is_loaded:
            comp_bb = nx_context.component_union_bbox(uf, comp)

        pos, _ = comp.GetPosition()
        item = {
            "occurrence_path": occ_path,
            "parent_path": p_path,
            "name": comp.Name,
            "display_name": disp_name,
            "leaf": leaf,
            "full_path": full_path,
            "relative_depth": rel_depth,
            "suppressed": suppressed,
            "is_fully_loaded": is_loaded,
            "child_count": len(list(comp.GetChildren())),
            "position": [round(pos.X, 4), round(pos.Y, 4), round(pos.Z, 4)],
        }
        if comp_bb is not None:
            item["bbox_min_max"] = comp_bb
        matched.append(item)

    lim = max(1, int(limit))
    out_matches = matched[:lim]
    return {
        "assembly_root": root_comp.Name,
        "query_start_path": start_node[1],
        "search_depth": search_depth,
        "total_matches": len(matched),
        "returned_count": len(out_matches),
        "truncated": len(matched) > len(out_matches),
        "unloaded_skipped_count": unloaded_skipped,
        "matches": out_matches,
    }


def _resolve_target_part(session, component_name=None, part_leaf=None, auto_load_fully=True):
    work = session.Parts.Work
    disp = session.Parts.Display
    if work is None and disp is None:
        raise RuntimeError("[CRITICAL] No active WorkPart or DisplayPart in NX session.")
    if component_name:
        comp, occ_path, ambiguous = nx_context.resolve_component_by_query(session, component_name)
        proto = comp.Prototype.OwningPart
        loaded_on_demand = nx_context.ensure_part_fully_loaded(proto, auto_load_fully=auto_load_fully)
        return occ_path, proto, comp, ambiguous, loaded_on_demand

    target_part = nx_context.find_open_part_by_leaf(session, part_leaf) if part_leaf else (work or disp)
    loaded_on_demand = nx_context.ensure_part_fully_loaded(target_part, auto_load_fully=auto_load_fully)
    return target_part.Leaf, target_part, None, [], loaded_on_demand


def _get_target_bodies(session, component_name=None, part_leaf=None, auto_load_fully=True):
    target_name, part_obj, comp, ambiguous, loaded_on_demand = _resolve_target_part(
        session, component_name=component_name, part_leaf=part_leaf, auto_load_fully=auto_load_fully
    )
    if comp is not None:
        items = [(obj, obj.Tag) for obj, _ in nx_context.iter_component_bodies(comp)]
    else:
        items = [(b, b.Tag) for b in part_obj.Bodies]
    return target_name, items, part_obj, ambiguous, loaded_on_demand


def _inspect_single_target(
    session,
    uf,
    target_name,
    body_items,
    owning_part,
    include_faces=True,
    max_bodies=40,
    max_faces_per_body=400,
    ambiguous_matches=None,
    loaded_on_demand=False,
):
    solids = 0
    sheets = 0
    tags = [btag for _, btag in body_items]
    overall_bbox, all_aabbs = nx_context.merge_aabb(uf, tags)

    lim_b = max(1, int(max_bodies))
    lim_f = max(1, int(max_faces_per_body))
    bodies_out = []

    for idx, (body_obj, btag) in enumerate(body_items):
        btype = uf.Modeling.AskBodyType(btag)
        is_solid = (btype == NXOpen.UF.UFConstants.UF_MODL_SOLID_BODY)
        if is_solid:
            solids += 1
        else:
            sheets += 1
        if idx >= lim_b:
            continue

        bbox = all_aabbs[idx]
        dims = [round(bbox[3] - bbox[0], 4), round(bbox[4] - bbox[1], 4), round(bbox[5] - bbox[2], 4)]
        faces = list(body_obj.GetFaces()) if hasattr(body_obj, "GetFaces") else []
        edges = list(body_obj.GetEdges()) if hasattr(body_obj, "GetEdges") else []

        face_summary = Counter()
        cylindrical_radii = set()
        faces_truncated = False
        if include_faces:
            faces_truncated = len(faces) > lim_f
            for fc in faces[:lim_f]:
                fdata = uf.Modeling.AskFaceData(fc.Tag)
                ftype = fdata[0]
                tname = FACE_TYPE_MAP.get(ftype, f"Type_{ftype}")
                face_summary[tname] += 1
                if ftype in (16, 17, 18, 19):
                    cylindrical_radii.add(round(float(fdata[4]), 4))

        entry_b = {
            "index": idx,
            "kind": "solid" if is_solid else f"sheet_or_{btype}",
            "bbox_min_max": [round(x, 4) for x in bbox],
            "size_xyz": dims,
            "face_count": len(faces),
            "edge_count": len(edges),
            "faces_truncated": faces_truncated,
            "face_types": dict(face_summary),
            "analytic_radii_mm": sorted(cylindrical_radii)[:25],
        }
        bname = getattr(body_obj, "Name", "") or ""
        if bname:
            entry_b["name"] = bname
        bodies_out.append(entry_b)

    out = {
        "target": target_name,
        "owning_part": owning_part.Leaf,
        "is_modified": bool(getattr(owning_part, "IsModified", False)),
        "is_fully_loaded": bool(getattr(owning_part, "IsFullyLoaded", True)),
        "loaded_on_demand": bool(loaded_on_demand),
        "body_count": len(body_items),
        "solid_count": solids,
        "sheet_count": sheets,
        "bodies_truncated": len(body_items) > lim_b,
        "overall_bbox_min_max": overall_bbox,
        "bodies": bodies_out,
    }
    if ambiguous_matches:
        out["ambiguous_matches"] = ambiguous_matches
    return out, all_aabbs


def _index_sheets_and_views(part_obj, uf=None):
    """Build lightweight sheet/view catalog and lookup maps for annotation routing."""
    sheets = list(getattr(part_obj, "DrawingSheets", []))
    sheets_meta = []
    view_tag_map = {}         # view.Tag -> (sheet_name, view_name)
    sheet_view_tag_map = {}   # sh.View.Tag -> sheet_name
    sheet_view_name_map = {}  # sh.View.Name.lower() -> sheet_name
    note_tag_map = {}         # note.Tag -> (sheet_name, view_name or None)
    view_borders = []         # [(sheet_name, view_name, [xmin, ymin, xmax, ymax])]

    for sh in sheets:
        sname = getattr(sh, "Name", "") or ""
        scale_str = None
        if hasattr(sh, "GetScale"):
            num, den = sh.GetScale()
            scale_str = f"{round(float(num), 4):g}:{round(float(den), 4):g}"

        sh_view = getattr(sh, "View", None)
        if sh_view is not None:
            sheet_view_tag_map[sh_view.Tag] = sname
            sv_name = getattr(sh_view, "Name", "") or sname
            if sv_name:
                sheet_view_name_map[sv_name.strip().lower()] = sname
            if sname:
                sheet_view_name_map[sname.strip().lower()] = sname

        views_raw = list(sh.GetDraftingViews()) if hasattr(sh, "GetDraftingViews") else []
        views_meta = []
        for vw in views_raw:
            vname = getattr(vw, "Name", "") or str(vw)
            view_tag_map[vw.Tag] = (sname, vname)
            v_info = {
                "name": vname,
                "type": type(vw).__name__,
            }
            if uf is not None and hasattr(uf, "Draw"):
                _, v_scale = uf.Draw.AskViewScale(vw.Tag)
                v_info["scale"] = round(float(v_scale), 4)
                borders = uf.Draw.AskViewBorders(vw.Tag)
                if borders and len(borders) >= 4:
                    b_xy = [round(float(x), 3) for x in borders[:4]]
                    v_info["borders_xy"] = b_xy
                    view_borders.append((sname, vname, b_xy))
                _, v_note_tags = uf.Draw.AskViewNotes(vw.Tag)
                for ntag in v_note_tags or []:
                    note_tag_map[int(ntag)] = (sname, vname)
            views_meta.append(v_info)

        raw_unit = getattr(sh, "Units", None)
        if raw_unit is None:
            raw_unit = getattr(sh, "Unit", "")
        unit_str = str(raw_unit)
        if "Millimeters" in unit_str or unit_str == "2":
            unit_str = "Millimeters"
        elif "Inches" in unit_str or unit_str == "1":
            unit_str = "Inches"

        raw_proj = str(getattr(sh, "ProjectionAngle", ""))
        if "First" in raw_proj or raw_proj == "1":
            proj_str = "FirstAngle"
        elif "Third" in raw_proj or raw_proj == "2":
            proj_str = "ThirdAngle"
        else:
            proj_str = raw_proj

        sheets_meta.append({
            "name": sname,
            "height_mm": round(float(getattr(sh, "Height", 0.0)), 4),
            "length_mm": round(float(getattr(sh, "Length", 0.0)), 4),
            "scale": scale_str,
            "unit": unit_str,
            "projection_angle": proj_str,
            "is_out_of_date": bool(getattr(sh, "IsOutOfDate", False)),
            "view_count": len(views_meta),
            "views": views_meta,
        })

    return {
        "sheets": sheets_meta,
        "view_tag_map": view_tag_map,
        "sheet_view_tag_map": sheet_view_tag_map,
        "sheet_view_name_map": sheet_view_name_map,
        "note_tag_map": note_tag_map,
        "view_borders": view_borders,
    }


def _resolve_annotation_location(ann, idx_data, uf=None):
    """Map an Annotation (Dimension/Note) to (sheet_name, view_name_or_None, origin_xy)."""
    tag_int = int(ann.Tag)
    origin_xy = None
    if hasattr(ann, "AnnotationOrigin"):
        pt = ann.AnnotationOrigin
        origin_xy = [round(float(pt.X), 3), round(float(pt.Y), 3)]

    if tag_int in idx_data["note_tag_map"]:
        sname, vname = idx_data["note_tag_map"][tag_int]
        return sname, vname, origin_xy

    n_assoc = int(getattr(ann, "NumberOfAssociativities", 0) or 0)
    if n_assoc > 0 and hasattr(ann, "GetAssociativity"):
        for a_idx in range(1, min(3, n_assoc) + 1):
            a_obj = ann.GetAssociativity(a_idx)
            obj_view = getattr(a_obj, "ObjectView", None)
            if obj_view is not None:
                vtag = obj_view.Tag
                if vtag in idx_data["view_tag_map"]:
                    sname, vname = idx_data["view_tag_map"][vtag]
                    return sname, vname, origin_xy
                if vtag in idx_data["sheet_view_tag_map"]:
                    return idx_data["sheet_view_tag_map"][vtag], None, origin_xy

    if hasattr(ann, "GetAssociativeOrigin"):
        assoc, org_pt = ann.GetAssociativeOrigin()
        if origin_xy is None and org_pt is not None:
            origin_xy = [round(float(org_pt.X), 3), round(float(org_pt.Y), 3)]
        assoc_view = getattr(assoc, "View", None)
        if assoc_view is not None:
            vtag = assoc_view.Tag
            if vtag in idx_data["view_tag_map"]:
                sname, vname = idx_data["view_tag_map"][vtag]
                return sname, vname, origin_xy
            if vtag in idx_data["sheet_view_tag_map"]:
                return idx_data["sheet_view_tag_map"][vtag], None, origin_xy

    if uf is not None and hasattr(uf, "View"):
        status, dep_vname = uf.View.AskViewDependentStatus(ann.Tag)
        if status != 0 and dep_vname:
            dep_low = str(dep_vname).strip().lower()
            for _, (sname, vname) in idx_data["view_tag_map"].items():
                if vname.lower() == dep_low:
                    return sname, vname, origin_xy
            if dep_low in idx_data["sheet_view_name_map"]:
                return idx_data["sheet_view_name_map"][dep_low], None, origin_xy

    if origin_xy is not None:
        ox, oy = origin_xy[0], origin_xy[1]
        best = None
        best_area = None
        for sname, vname, bxy in idx_data["view_borders"]:
            if bxy[0] <= ox <= bxy[2] and bxy[1] <= oy <= bxy[3]:
                area = max(0.0, (bxy[2] - bxy[0]) * (bxy[3] - bxy[1]))
                if best is None or area < best_area:
                    best = (sname, vname)
                    best_area = area
        if best is not None:
            return best[0], best[1], origin_xy

    if len(idx_data["sheets"]) == 1:
        return idx_data["sheets"][0]["name"], None, origin_xy
    return None, None, origin_xy


def _collect_drawings_summary(part_obj, limit=80, uf=None, summary_only=True):
    """Collect L0 Drawing sheets & views summary without flooding context with every dimension."""
    if part_obj is None:
        return {"sheet_count": 0, "sheets": [], "dimension_count": 0, "note_count": 0}

    lim = max(1, int(limit))
    idx_data = _index_sheets_and_views(part_obj, uf=uf)
    dims = list(getattr(part_obj, "Dimensions", []))
    notes = list(getattr(part_obj, "Notes", []))
    sheets_all = idx_data["sheets"]
    sheets_out = sheets_all[:lim]
    return {
        "summary_only": True,
        "sheet_count": len(sheets_all),
        "sheets_truncated": len(sheets_all) > lim,
        "sheets": sheets_out,
        "dimension_count": len(dims),
        "note_count": len(notes),
        "next_step_hint": (
            "Call nx_query_drawings(summary_only=False, sheet_name=..., view_name=..., keyword=...) "
            "to drill into specific dimensions or notes."
        ),
    }


def _format_dimension_entry(dim, sname, vname, origin_xy, verify_level):
    main_txt, dual_txt = ([], [])
    if hasattr(dim, "GetDimensionText"):
        res_t = dim.GetDimensionText()
        if isinstance(res_t, (list, tuple)) and len(res_t) >= 2:
            main_txt, dual_txt = list(res_t[0] or []), list(res_t[1] or [])
    comp_val = round(float(getattr(dim, "ComputedSize", 0.0)), 4)
    tol_type = str(getattr(dim, "ToleranceType", ""))
    is_drv = bool(getattr(dim, "IsDriving", False))
    view_label = vname if vname else "sheet_level"
    if verify_level == "compact":
        entry = {
            "sheet": sname,
            "view": view_label,
            "type": type(dim).__name__,
            "computed_size": comp_val,
            "text": main_txt,
        }
        if dual_txt:
            entry["dual_text"] = dual_txt
        if tol_type and tol_type != "0" and "none" not in tol_type.lower():
            entry["tolerance_type"] = tol_type
        if is_drv:
            entry["is_driving"] = True
        return entry, main_txt, dual_txt, comp_val
    return {
        "sheet": sname,
        "view": view_label,
        "journal_id": getattr(dim, "JournalIdentifier", "") or "",
        "type": type(dim).__name__,
        "computed_size": comp_val,
        "main_text": main_txt,
        "dual_text": dual_txt,
        "is_driving": is_drv,
        "is_approximate": bool(getattr(dim, "IsApproximate", False)),
        "tolerance_type": tol_type,
        "origin_xy": origin_xy,
    }, main_txt, dual_txt, comp_val


def query_drawings(
    session,
    uf,
    component_name=None,
    part_leaf=None,
    summary_only=True,
    sheet_name=None,
    view_name=None,
    keyword=None,
    item_kind="all",
    verify_level="compact",
    limit=40,
    auto_load_fully=True,
):
    """L0->L1 Drafting inspection funnel: return sheet/view catalog at L0, or filtered dimensions/notes at L1."""
    nx_context.require_nx()
    if item_kind not in ("all", "dimensions", "notes"):
        raise ValueError(f"[CRITICAL] Invalid item_kind '{item_kind}'; expected 'all', 'dimensions', or 'notes'.")
    if verify_level not in ("compact", "full"):
        raise ValueError(f"[CRITICAL] Invalid verify_level '{verify_level}'; expected 'compact' or 'full'.")

    target_name, part_obj, _, amb, lod = _resolve_target_part(
        session, component_name=component_name, part_leaf=part_leaf, auto_load_fully=auto_load_fully
    )
    idx_data = _index_sheets_and_views(part_obj, uf=uf)
    sheets_all = idx_data["sheets"]
    sheet_names = [s["name"] for s in sheets_all]

    if sheet_name:
        sh_low = str(sheet_name).strip().lower()
        if not any(sn.lower() == sh_low for sn in sheet_names):
            raise RuntimeError(
                f"[CRITICAL] Drawing sheet '{sheet_name}' not found in '{part_obj.Leaf}'. Available sheets: {sheet_names}"
            )
    else:
        sh_low = None

    if view_name:
        vw_low = str(view_name).strip().lower()
        cand_views = []
        for s in sheets_all:
            if sh_low is not None and s["name"].lower() != sh_low:
                continue
            cand_views.extend(v["name"] for v in s["views"])
        if not any(vn.lower() == vw_low for vn in cand_views):
            raise RuntimeError(
                f"[CRITICAL] Drafting view '{view_name}' not found in '{part_obj.Leaf}'. Available views: {cand_views}"
            )
    else:
        vw_low = None

    dims = list(getattr(part_obj, "Dimensions", []))
    notes = list(getattr(part_obj, "Notes", []))
    lim = max(1, int(limit))

    filtered_sheets = (
        [s for s in sheets_all if s["name"].lower() == sh_low] if sh_low is not None else sheets_all
    )
    out = {
        "target": target_name,
        "owning_part": part_obj.Leaf,
        "loaded_on_demand": bool(lod),
        "summary_only": bool(summary_only),
        "sheet_count": len(sheets_all),
        "dimension_count": len(dims),
        "note_count": len(notes),
        "sheets": filtered_sheets[:lim],
        "sheets_truncated": len(filtered_sheets) > lim,
    }
    if amb:
        out["ambiguous_matches"] = amb

    if summary_only:
        out["next_step_hint"] = (
            "Call nx_query_drawings(summary_only=False, sheet_name=..., view_name=..., keyword=...) to inspect details."
        )
        return out

    kw_low = str(keyword).strip().lower() if keyword else None

    if item_kind in ("all", "dimensions"):
        matched_dims = []
        for dim in dims:
            sname, vname, origin_xy = _resolve_annotation_location(dim, idx_data, uf=uf)
            if sh_low is not None and (sname or "").lower() != sh_low:
                continue
            if vw_low is not None and (vname or "").lower() != vw_low:
                continue
            entry, main_txt, dual_txt, comp_val = _format_dimension_entry(
                dim, sname, vname, origin_xy, verify_level=verify_level
            )
            if kw_low is not None:
                hay = " ".join(
                    [str(x) for x in main_txt]
                    + [str(x) for x in dual_txt]
                    + [str(comp_val), type(dim).__name__, getattr(dim, "JournalIdentifier", "") or ""]
                ).lower()
                if kw_low not in hay:
                    continue
            matched_dims.append(entry)
        out["dimensions_matched"] = len(matched_dims)
        out["dimensions_truncated"] = len(matched_dims) > lim
        out["dimensions"] = matched_dims[:lim]

    if item_kind in ("all", "notes"):
        matched_notes = []
        for nt in notes:
            sname, vname, origin_xy = _resolve_annotation_location(nt, idx_data, uf=uf)
            if sh_low is not None and (sname or "").lower() != sh_low:
                continue
            if vw_low is not None and (vname or "").lower() != vw_low:
                continue
            txt = list(nt.GetText()) if hasattr(nt, "GetText") else []
            jid = getattr(nt, "JournalIdentifier", "") or ""
            if kw_low is not None:
                hay = " ".join([str(x) for x in txt] + [jid]).lower()
                if kw_low not in hay:
                    continue
            view_label = vname if vname else "sheet_level"
            n_entry = {"sheet": sname, "view": view_label, "text": txt}
            if verify_level == "full":
                n_entry["journal_id"] = jid
                n_entry["origin_xy"] = origin_xy
            matched_notes.append(n_entry)
        out["notes_matched"] = len(matched_notes)
        out["notes_truncated"] = len(matched_notes) > lim
        out["notes"] = matched_notes[:lim]

    return out


def inspect_geometry(
    session,
    uf,
    component_name=None,
    target_component_name=None,
    part_leaf=None,
    include_faces=True,
    max_bodies=40,
    max_faces_per_body=400,
    auto_load_fully=True,
    include_features=False,
    feature_filter=None,
    features_limit=80,
    include_drawings=False,
    drawings_limit=80,
):
    """L2 precision verification: full body counts, bounded face inspection, partial-load guard, and AABB-pruned AskMinimumDist."""
    nx_context.require_nx()
    name_a, items_a, part_a, amb_a, lod_a = _get_target_bodies(
        session, component_name=component_name, part_leaf=part_leaf, auto_load_fully=auto_load_fully
    )
    prim_dict, aabbs_a = _inspect_single_target(
        session,
        uf,
        name_a,
        items_a,
        part_a,
        include_faces=include_faces,
        max_bodies=max_bodies,
        max_faces_per_body=max_faces_per_body,
        ambiguous_matches=amb_a,
        loaded_on_demand=lod_a,
    )
    report = {"primary": prim_dict}
    if include_features and part_a is not None:
        report["primary"]["features"] = _collect_features_summary(
            part_a, feature_filter=feature_filter, limit=features_limit
        )
    if include_drawings and part_a is not None:
        report["primary"]["drawings"] = _collect_drawings_summary(
            part_a, limit=drawings_limit, uf=uf, summary_only=True
        )

    if target_component_name:
        name_b, items_b, part_b, amb_b, lod_b = _get_target_bodies(
            session, component_name=target_component_name, auto_load_fully=auto_load_fully
        )
        sec_dict, aabbs_b = _inspect_single_target(
            session,
            uf,
            name_b,
            items_b,
            part_b,
            include_faces=False,
            max_bodies=max_bodies,
            max_faces_per_body=max_faces_per_body,
            ambiguous_matches=amb_b,
            loaded_on_demand=lod_b,
        )
        report["secondary"] = sec_dict
        if not items_a or not items_b:
            raise RuntimeError(f"[CRITICAL] Cannot measure clearance: empty bodies in {name_a} or {name_b}")

        pairs = []
        for ia, (_, ta) in enumerate(items_a):
            ba = aabbs_a[ia]
            for ib, (_, tb) in enumerate(items_b):
                pairs.append((nx_context.aabb_min_distance(ba, aabbs_b[ib]), ia, ta, ib, tb))
        pairs.sort(key=lambda x: x[0])

        min_d = None
        best_pair = None
        kernel_calls = 0
        for d_box, ia, ta, ib, tb in pairs:
            if min_d is not None and d_box >= min_d - 1e-6:
                break
            dist, pt1, pt2 = uf.Modeling.AskMinimumDist(ta, tb, 0, [0.0, 0.0, 0.0], 0, [0.0, 0.0, 0.0])
            kernel_calls += 1
            if min_d is None or dist < min_d:
                min_d = dist
                best_pair = {
                    "body_a_index": ia,
                    "body_b_index": ib,
                    "minimum_distance_mm": round(float(dist), 5),
                    "clash": bool(dist <= 0.001),
                    "point_on_a": [round(float(x), 4) for x in pt1],
                    "point_on_b": [round(float(x), 4) for x in pt2],
                }
        report["clearance"] = best_pair
        report["clearance_stats"] = {
            "total_pairs": len(pairs),
            "exact_kernel_calls": kernel_calls,
            "aabb_pruned_pairs": len(pairs) - kernel_calls,
        }

    return report


def _vec_dist(p1, p2):
    dx = float(p1[0]) - float(p2[0])
    dy = float(p1[1]) - float(p2[1])
    dz = float(p1[2]) - float(p2[2])
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def _vec_dot(a, b):
    return float(a[0]) * float(b[0]) + float(a[1]) * float(b[1]) + float(a[2]) * float(b[2])


def _normalize_vec(v):
    norm = math.sqrt(float(v[0]) ** 2 + float(v[1]) ** 2 + float(v[2]) ** 2)
    if norm <= 1e-12:
        raise ValueError(f"[CRITICAL] Zero-length direction vector: {v}")
    return [float(v[0]) / norm, float(v[1]) / norm, float(v[2]) / norm]


def _sample_edge_points(uf, edge_obj, sample_count):
    """Evaluate interior sample points along an edge using uf.Eval; falls back to chord linear interpolation."""
    k = max(2, int(sample_count))
    pts = []
    ev = uf.Eval.Initialize(edge_obj.Tag)
    limits = uf.Eval.AskLimits(ev)
    t0, t1 = float(limits[0]), float(limits[1])
    if abs(t1 - t0) > 1e-12:
        for i in range(k):
            # Avoid degenerate exact endpoints (0.10..0.90), always include exact 0.5 at odd k
            frac = 0.5 if k == 1 else 0.10 + 0.80 * (float(i) / float(k - 1))
            t = t0 + frac * (t1 - t0)
            ev_res = uf.Eval.EvaluateUnitVectors(ev, t)
            p = ev_res[0]
            pts.append([float(p[0]), float(p[1]), float(p[2])])
        return pts

    v1, v2 = edge_obj.GetVertices()
    for i in range(k):
        frac = 0.10 + 0.80 * (float(i) / float(k - 1))
        pts.append([
            v1.X + frac * (v2.X - v1.X),
            v1.Y + frac * (v2.Y - v1.Y),
            v1.Z + frac * (v2.Z - v1.Z),
        ])
    return pts


def _inspect_body_surface_quality(
    uf,
    body_idx,
    body_obj,
    btag,
    edge_sample_count=5,
    pull_vec=None,
    g0_tol_mm=0.01,
    g1_tol_deg=1.0,
    density_kg_m3=7850.0,
    include_mass_props=True,
    max_issues=30,
    max_edges=600,
    max_faces=400,
    ignore_sharp_planar=True,
):
    btype = uf.Modeling.AskBodyType(btag)
    is_solid = (btype == NXOpen.UF.UFConstants.UF_MODL_SOLID_BODY)
    faces = list(body_obj.GetFaces()) if hasattr(body_obj, "GetFaces") else []
    edges = list(body_obj.GetEdges()) if hasattr(body_obj, "GetEdges") else []

    lim_edges = max(1, int(max_edges))
    lim_faces = max(1, int(max_faces))
    lim_issues = max(1, int(max_issues))

    open_edge_count = 0
    non_manifold_edge_count = 0
    open_edge_length_mm = 0.0
    open_edges_sample = []
    non_manifold_edges_sample = []

    max_g0_gap_mm = 0.0
    max_g1_angle_deg = 0.0
    smooth_shared_edges = 0
    intentional_sharp_planar_edges = 0
    kinked_shared_edges = 0
    flipped_normal_edges = []
    g0_g1_issues = []
    eval_errors = []
    face_type_cache = {}

    def _face_type_cached(ftag):
        ft = face_type_cache.get(ftag)
        if ft is None:
            ft = int(uf.Modeling.AskFaceData(ftag)[0])
            face_type_cache[ftag] = ft
        return ft

    for eidx, edge in enumerate(edges[:lim_edges]):
        etag = edge.Tag
        elen = float(edge.GetLength())
        ef_tags = [int(t) for t in uf.Modeling.AskEdgeFaces(etag)]
        nf = len(ef_tags)
        if nf == 1:
            open_edge_count += 1
            open_edge_length_mm += elen
            if len(open_edges_sample) < lim_issues:
                v1, v2 = edge.GetVertices()
                open_edges_sample.append({
                    "edge_index": eidx,
                    "edge_tag": int(etag),
                    "length_mm": round(elen, 4),
                    "start": [round(v1.X, 4), round(v1.Y, 4), round(v1.Z, 4)],
                    "end": [round(v2.X, 4), round(v2.Y, 4), round(v2.Z, 4)],
                    "face_tag": ef_tags[0],
                })
        elif nf > 2:
            non_manifold_edge_count += 1
            if len(non_manifold_edges_sample) < lim_issues:
                non_manifold_edges_sample.append({
                    "edge_index": eidx,
                    "edge_tag": int(etag),
                    "length_mm": round(elen, 4),
                    "connected_face_count": nf,
                })
        elif nf == 2:
            f1_tag, f2_tag = ef_tags[0], ef_tags[1]
            edge_max_gap = 0.0
            edge_max_kink = 0.0
            edge_max_raw_angle = 0.0
            edge_worst_pt = None
            try:
                sample_pts = _sample_edge_points(uf, edge, edge_sample_count)
                for pt in sample_pts:
                    uv1, _ = uf.Modeling.AskFaceParm(f1_tag, pt)
                    uv2, _ = uf.Modeling.AskFaceParm(f2_tag, pt)
                    pr1 = uf.Modeling.AskFaceProps(f1_tag, [float(uv1[0]), float(uv1[1])])
                    pr2 = uf.Modeling.AskFaceProps(f2_tag, [float(uv2[0]), float(uv2[1])])
                    gap = _vec_dist(pr1[0], pr2[0])
                    n1 = pr1[5]
                    n2 = pr2[5]
                    dot = max(-1.0, min(1.0, _vec_dot(n1, n2)))
                    raw_deg = math.degrees(math.acos(dot))
                    kink_deg = math.degrees(math.acos(min(1.0, abs(dot))))
                    if gap >= edge_max_gap:
                        edge_max_gap = gap
                        edge_worst_pt = pt
                    if kink_deg > edge_max_kink:
                        edge_max_kink = kink_deg
                    if raw_deg > edge_max_raw_angle:
                        edge_max_raw_angle = raw_deg
            except Exception as ex:
                if len(eval_errors) < lim_issues:
                    eval_errors.append({"edge_index": eidx, "edge_tag": int(etag), "error": str(ex)})
                continue

            if edge_max_gap > max_g0_gap_mm:
                max_g0_gap_mm = edge_max_gap
            if edge_max_kink > max_g1_angle_deg:
                max_g1_angle_deg = edge_max_kink

            if edge_max_raw_angle > 90.0:
                if len(flipped_normal_edges) < lim_issues:
                    flipped_normal_edges.append({
                        "edge_index": eidx,
                        "edge_tag": int(etag),
                        "raw_normal_angle_deg": round(edge_max_raw_angle, 3),
                        "sample_point": [round(x, 4) for x in edge_worst_pt] if edge_worst_pt else None,
                    })

            if edge_max_gap <= float(g0_tol_mm) and edge_max_kink <= float(g1_tol_deg):
                smooth_shared_edges += 1
            elif (
                ignore_sharp_planar
                and _face_type_cached(f1_tag) in (16, 17, 18, 19, 22)
                and _face_type_cached(f2_tag) in (16, 17, 18, 19, 22)
                and edge_max_gap <= float(g0_tol_mm)
                and edge_max_raw_angle <= 90.0
            ):
                intentional_sharp_planar_edges += 1
            else:
                kinked_shared_edges += 1
                if len(g0_g1_issues) < lim_issues:
                    g0_g1_issues.append({
                        "edge_index": eidx,
                        "edge_tag": int(etag),
                        "g0_gap_mm": round(edge_max_gap, 5),
                        "g1_angle_deg": round(edge_max_kink, 3),
                        "raw_normal_angle_deg": round(edge_max_raw_angle, 3),
                        "sample_point": [round(x, 4) for x in edge_worst_pt] if edge_worst_pt else None,
                    })

    # Face diagnostics: curvature radii, self-intersections, spikes, draft angles
    face_types = Counter()
    min_curv_radius = None
    min_curv_info = None
    self_intersect_faces = []
    spike_faces = []
    bsurface_summary = []

    undercut_faces = []
    zero_draft_faces = []
    positive_draft_count = 0
    bottom_cap_count = 0
    min_positive_draft_deg = None

    for fidx, fc in enumerate(faces[:lim_faces]):
        ftag = fc.Tag
        fdata = uf.Modeling.AskFaceData(ftag)
        ftype = int(fdata[0])
        tname = FACE_TYPE_MAP.get(ftype, f"Type_{ftype}")
        face_types[tname] += 1
        uv_box = uf.Modeling.AskFaceUvMinmax(ftag)
        uv_mid = [(float(uv_box[0]) + float(uv_box[1])) * 0.5, (float(uv_box[2]) + float(uv_box[3])) * 0.5]

        si_status, si_pos = uf.Modeling.AskFaceSelfIntersect(ftag)
        if int(si_status) != 0 and len(self_intersect_faces) < lim_issues:
            self_intersect_faces.append({
                "face_index": fidx,
                "face_tag": int(ftag),
                "face_type": tname,
                "status": int(si_status),
                "position": [round(float(x), 4) for x in si_pos],
            })

        if bool(uf.Modeling.AskFaceSpikes(ftag)) and len(spike_faces) < lim_issues:
            spike_faces.append({"face_index": fidx, "face_tag": int(ftag), "face_type": tname})

        if ftype != 22:  # non-planar
            num_r, radii, pos_flat, _ = uf.Modeling.AskFaceMinRadii(ftag)
            if int(num_r) > 0 and float(radii[0]) > 0.0:
                r_val = float(radii[0])
                r_pos = [round(float(pos_flat[0]), 4), round(float(pos_flat[1]), 4), round(float(pos_flat[2]), 4)]
                if min_curv_radius is None or r_val < min_curv_radius:
                    min_curv_radius = r_val
                    min_curv_info = {
                        "face_index": fidx,
                        "face_tag": int(ftag),
                        "face_type": tname,
                        "min_radius_mm": round(r_val, 4),
                        "position": r_pos,
                    }
                if ftype == 43 and len(bsurface_summary) < lim_issues:
                    bsurface_summary.append({
                        "face_index": fidx,
                        "face_tag": int(ftag),
                        "uv_minmax": [round(float(x), 5) for x in uv_box],
                        "min_radius_mm": round(r_val, 4),
                    })
        if ftype == 43 and min_curv_info is None and len(bsurface_summary) < lim_issues:
            bsurface_summary.append({
                "face_index": fidx,
                "face_tag": int(ftag),
                "uv_minmax": [round(float(x), 5) for x in uv_box],
                "min_radius_mm": None,
            })

        if pull_vec is not None:
            pr = uf.Modeling.AskFaceProps(ftag, uv_mid)
            n = pr[5]
            dot_p = max(-1.0, min(1.0, _vec_dot(n, pull_vec)))
            draft_deg = math.degrees(math.asin(dot_p))
            if draft_deg < -89.9:
                bottom_cap_count += 1
            elif draft_deg < -0.05:
                if len(undercut_faces) < lim_issues:
                    undercut_faces.append({
                        "face_index": fidx,
                        "face_tag": int(ftag),
                        "face_type": tname,
                        "draft_angle_deg": round(draft_deg, 3),
                        "center": [round(float(x), 4) for x in pr[0]],
                    })
            elif abs(draft_deg) <= 0.05:
                if len(zero_draft_faces) < lim_issues:
                    zero_draft_faces.append({
                        "face_index": fidx,
                        "face_tag": int(ftag),
                        "face_type": tname,
                        "draft_angle_deg": round(draft_deg, 3),
                        "center": [round(float(x), 4) for x in pr[0]],
                    })
            else:
                positive_draft_count += 1
                if draft_deg < 89.9 and (min_positive_draft_deg is None or draft_deg < min_positive_draft_deg):
                    min_positive_draft_deg = draft_deg

    mass_props = None
    if include_mass_props and is_solid:
        acc = [0.99] + [0.0] * 10
        mp, _ = uf.Modeling.AskMassProps3d([btag], 1, 1, 3, 1.0, 1, acc)
        area_mm2 = float(mp[0]) * 100.0
        vol_mm3 = float(mp[1]) * 1000.0
        com_mm = [round(float(mp[3]) * 10.0, 4), round(float(mp[4]) * 10.0, 4), round(float(mp[5]) * 10.0, 4)]
        mass_kg = vol_mm3 * 1e-9 * float(density_kg_m3)
        mass_props = {
            "volume_mm3": round(vol_mm3, 4),
            "surface_area_mm2": round(area_mm2, 4),
            "mass_kg": round(mass_kg, 6),
            "density_kg_m3": float(density_kg_m3),
            "centroid_mm": com_mm,
        }

    out = {
        "index": body_idx,
        "kind": "solid" if is_solid else f"sheet_or_{btype}",
        "face_count": len(faces),
        "edge_count": len(edges),
        "faces_truncated": len(faces) > lim_faces,
        "edges_truncated": len(edges) > lim_edges,
        "face_types": dict(face_types),
        "topology": {
            "is_watertight": bool(is_solid and open_edge_count == 0 and non_manifold_edge_count == 0),
            "open_edge_count": open_edge_count,
            "open_edge_total_length_mm": round(open_edge_length_mm, 4),
            "non_manifold_edge_count": non_manifold_edge_count,
            "open_edges_sample": open_edges_sample,
            "non_manifold_edges_sample": non_manifold_edges_sample,
        },
        "continuity": {
            "max_g0_gap_mm": round(max_g0_gap_mm, 5),
            "max_g1_angle_deg": round(max_g1_angle_deg, 3),
            "smooth_shared_edges": smooth_shared_edges,
            "intentional_sharp_planar_edges": intentional_sharp_planar_edges,
            "kinked_shared_edges": kinked_shared_edges,
            "flipped_normal_edge_count": len(flipped_normal_edges),
            "flipped_normal_edges_sample": flipped_normal_edges,
            "g0_g1_issues_sample": g0_g1_issues,
            "sample_errors": eval_errors,
        },
        "surface_defects": {
            "self_intersect_count": len(self_intersect_faces),
            "self_intersect_faces": self_intersect_faces,
            "spike_face_count": len(spike_faces),
            "spike_faces": spike_faces,
            "min_curvature_radius": min_curv_info,
            "bsurface_sample": bsurface_summary,
        },
    }
    bname = getattr(body_obj, "Name", "") or ""
    if bname:
        out["name"] = bname
    if pull_vec is not None:
        out["draft_analysis"] = {
            "pull_direction": [round(x, 5) for x in pull_vec],
            "positive_draft_face_count": positive_draft_count,
            "bottom_cap_face_count": bottom_cap_count,
            "zero_draft_vertical_count": len(zero_draft_faces),
            "undercut_face_count": len(undercut_faces),
            "min_side_draft_deg": round(min_positive_draft_deg, 3) if min_positive_draft_deg is not None else None,
            "zero_draft_faces_sample": zero_draft_faces,
            "undercut_faces_sample": undercut_faces,
        }
    if mass_props is not None:
        out["mass_props"] = mass_props
    return out


def inspect_surface_quality(
    session,
    uf,
    component_name=None,
    part_leaf=None,
    body_indices=None,
    target_bodies=None,
    edge_sample_count=5,
    pull_direction=None,
    g0_tol_mm=0.01,
    g1_tol_deg=1.0,
    density_kg_m3=7850.0,
    include_mass_props=True,
    max_issues=30,
    max_edges=600,
    max_faces=400,
    auto_load_fully=True,
    ignore_sharp_planar=True,
):
    """Deep L3 surface quality, edge continuity (G0/G1), curvature/self-intersection, draft undercut, and 3D mass inspection."""
    nx_context.require_nx()
    target_name, body_items, owning_part, amb, lod = _get_target_bodies(
        session, component_name=component_name, part_leaf=part_leaf, auto_load_fully=auto_load_fully
    )
    if not body_items:
        raise RuntimeError(f"[CRITICAL] No bodies found in target '{target_name}' for surface inspection.")

    body_spec = target_bodies if target_bodies is not None else body_indices
    if body_spec is not None:
        if isinstance(body_spec, (int, str)):
            body_spec = [body_spec]
        selected = []
        for spec in body_spec:
            if isinstance(spec, int) and not isinstance(spec, bool):
                if spec < 0 or spec >= len(body_items):
                    raise IndexError(f"[CRITICAL] body_index {spec} out of range [0, {len(body_items) - 1}] in '{target_name}'.")
                selected.append((spec, body_items[spec][0], body_items[spec][1]))
            else:
                s = str(spec).strip()
                if s.lower() == "last_created":
                    ii = len(body_items) - 1
                    selected.append((ii, body_items[ii][0], body_items[ii][1]))
                else:
                    hits = [(idx, o, t) for idx, (o, t) in enumerate(body_items) if (getattr(o, "Name", "") or "").strip().lower() == s.lower()]
                    if len(hits) == 1:
                        selected.append(hits[0])
                    elif len(hits) > 1:
                        raise RuntimeError(f"[CRITICAL] Ambiguous body name '{s}' in '{target_name}'.")
                    elif s.lstrip("-").isdigit():
                        ii = int(s)
                        if ii < 0 or ii >= len(body_items):
                            raise IndexError(f"[CRITICAL] body_index {ii} out of range [0, {len(body_items) - 1}] in '{target_name}'.")
                        selected.append((ii, body_items[ii][0], body_items[ii][1]))
                    else:
                        raise RuntimeError(f"[CRITICAL] Body '{s}' not found in '{target_name}'.")
    else:
        selected = [(idx, obj, tag) for idx, (obj, tag) in enumerate(body_items)]

    pull_vec = _normalize_vec(pull_direction) if pull_direction is not None else None

    reports = []
    total_open_edges = 0
    total_solids = 0
    total_sheets = 0
    total_vol = 0.0
    total_mass = 0.0
    for bidx, bobj, btag in selected:
        rep = _inspect_body_surface_quality(
            uf,
            body_idx=bidx,
            body_obj=bobj,
            btag=btag,
            edge_sample_count=edge_sample_count,
            pull_vec=pull_vec,
            g0_tol_mm=g0_tol_mm,
            g1_tol_deg=g1_tol_deg,
            density_kg_m3=density_kg_m3,
            include_mass_props=include_mass_props,
            max_issues=max_issues,
            max_edges=max_edges,
            max_faces=max_faces,
            ignore_sharp_planar=ignore_sharp_planar,
        )
        reports.append(rep)
        total_open_edges += rep["topology"]["open_edge_count"]
        if rep["kind"] == "solid":
            total_solids += 1
        else:
            total_sheets += 1
        if "mass_props" in rep:
            total_vol += rep["mass_props"]["volume_mm3"]
            total_mass += rep["mass_props"]["mass_kg"]

    out = {
        "target": target_name,
        "owning_part": owning_part.Leaf,
        "loaded_on_demand": bool(lod),
        "inspected_body_count": len(reports),
        "solid_count": total_solids,
        "sheet_count": total_sheets,
        "total_open_edge_count": total_open_edges,
        "total_volume_mm3": round(total_vol, 4) if include_mass_props and total_solids > 0 else None,
        "total_mass_kg": round(total_mass, 6) if include_mass_props and total_solids > 0 else None,
        "bodies": reports,
    }
    if amb:
        out["ambiguous_matches"] = amb
    return out
