"""Read-only L0/L1/L2 Siemens NX session, assembly funnel query, and precision geometry inspection tools."""
from collections import Counter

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


def get_session_state(
    session,
    uf,
    summary_only=True,
    tree_depth=1,
    expr_filter=None,
    expr_limit=80,
    parts_limit=100,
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

    return {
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


def _get_target_bodies(session, component_name=None, part_leaf=None, auto_load_fully=True):
    work = session.Parts.Work
    disp = session.Parts.Display
    if work is None and disp is None:
        raise RuntimeError("[CRITICAL] No active WorkPart or DisplayPart in NX session.")
    if component_name:
        comp, occ_path, ambiguous = nx_context.resolve_component_by_query(session, component_name)
        proto = comp.Prototype.OwningPart
        loaded_on_demand = nx_context.ensure_part_fully_loaded(proto, auto_load_fully=auto_load_fully)
        items = [(obj, obj.Tag) for obj, _ in nx_context.iter_component_bodies(comp)]
        return occ_path, items, proto, ambiguous, loaded_on_demand

    target_part = nx_context.find_open_part_by_leaf(session, part_leaf) if part_leaf else (work or disp)
    loaded_on_demand = nx_context.ensure_part_fully_loaded(target_part, auto_load_fully=auto_load_fully)
    return target_part.Leaf, [(b, b.Tag) for b in target_part.Bodies], target_part, [], loaded_on_demand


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

        bodies_out.append({
            "index": idx,
            "kind": "solid" if is_solid else f"sheet_or_{btype}",
            "bbox_min_max": [round(x, 4) for x in bbox],
            "size_xyz": dims,
            "face_count": len(faces),
            "edge_count": len(edges),
            "faces_truncated": faces_truncated,
            "face_types": dict(face_summary),
            "analytic_radii_mm": sorted(cylindrical_radii)[:25],
        })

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
