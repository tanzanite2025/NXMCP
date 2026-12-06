"""Precision CAD helpers for NX 2312 live takeover and offline DXF geometry inspection."""
import math
import os
import shutil
import tempfile
from collections import Counter

import safety_guard

try:
    import NXOpen
    import NXOpen.Display
    import NXOpen.Gateway
    import NXOpen.UF
    _HAS_NX = True
except ImportError:
    _HAS_NX = False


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


def json_safe(obj):
    """Recursively coerce values into JSON-serializable primitives."""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, dict):
        return {str(k): json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [json_safe(v) for v in obj]
    if hasattr(obj, "X") and hasattr(obj, "Y") and hasattr(obj, "Z"):
        return [float(obj.X), float(obj.Y), float(obj.Z)]
    return str(obj)


def read_dxf_curves(dxf_path, stitch_tol=0.05):
    """Read LINE, ARC, CIRCLE entities from ASCII DXF with true radii and stitched contour loops."""
    if not os.path.exists(dxf_path):
        raise FileNotFoundError(f"[CRITICAL] DXF file not found: {dxf_path}")
    with open(dxf_path, "r", encoding="ascii", errors="replace") as f:
        raw_lines = [line.strip() for line in f]
    if len(raw_lines) % 2 != 0:
        raise ValueError(f"[CRITICAL] Invalid DXF code/value pair count in {dxf_path}")

    groups = [(int(raw_lines[i]), raw_lines[i + 1]) for i in range(0, len(raw_lines), 2)]
    in_entities = False
    entities = []
    cur = None
    idx = 0
    while idx < len(groups):
        code, val = groups[idx]
        if code == 0 and val == "SECTION" and idx + 1 < len(groups) and groups[idx + 1] == (2, "ENTITIES"):
            in_entities = True
            idx += 2
            continue
        if in_entities and code == 0 and val == "ENDSEC":
            if cur is not None:
                entities.append(cur)
            break
        if in_entities and code == 0:
            if cur is not None:
                entities.append(cur)
            cur = {"type": val, "v": {}}
            idx += 1
            continue
        if in_entities and cur is not None:
            cur["v"][code] = val
        idx += 1

    if not in_entities:
        raise ValueError(f"[CRITICAL] DXF contains no ENTITIES section: {dxf_path}")

    parsed = []
    xs, ys = [], []

    for rec in entities:
        etype = rec["type"]
        v = rec["v"]
        if etype == "LINE":
            p1 = [float(v.get(10, 0.0)), float(v.get(20, 0.0))]
            p2 = [float(v.get(11, 0.0)), float(v.get(21, 0.0))]
            xs.extend([p1[0], p2[0]])
            ys.extend([p1[1], p2[1]])
            parsed.append({"type": "LINE", "start": p1, "end": p2, "length": math.hypot(p2[0] - p1[0], p2[1] - p1[1])})
        elif etype == "ARC":
            cx, cy = float(v.get(10, 0.0)), float(v.get(20, 0.0))
            r = float(v.get(40, 0.0))
            a0 = float(v.get(50, 0.0))
            a1 = float(v.get(51, 0.0))
            p1 = [cx + r * math.cos(math.radians(a0)), cy + r * math.sin(math.radians(a0))]
            p2 = [cx + r * math.cos(math.radians(a1)), cy + r * math.sin(math.radians(a1))]
            xs.extend([cx - r, cx + r])
            ys.extend([cy - r, cy + r])
            parsed.append({
                "type": "ARC",
                "center": [cx, cy],
                "radius": r,
                "start_deg": a0,
                "end_deg": a1,
                "start": p1,
                "end": p2,
            })
        elif etype == "CIRCLE":
            cx, cy = float(v.get(10, 0.0)), float(v.get(20, 0.0))
            r = float(v.get(40, 0.0))
            xs.extend([cx - r, cx + r])
            ys.extend([cy - r, cy + r])
            parsed.append({"type": "CIRCLE", "center": [cx, cy], "radius": r, "diameter": 2.0 * r})

    # Build connected curve components for LINE/ARC segments
    open_segs = [e for e in parsed if e["type"] in ("LINE", "ARC")]
    used = [False] * len(open_segs)
    loops = []

    def _dist(a, b):
        return math.hypot(a[0] - b[0], a[1] - b[1])

    for i in range(len(open_segs)):
        if used[i]:
            continue
        used[i] = True
        chain = [open_segs[i]]
        changed = True
        while changed:
            changed = False
            head_pt = chain[0]["start"]
            tail_pt = chain[-1]["end"]
            for j in range(len(open_segs)):
                if used[j]:
                    continue
                seg = open_segs[j]
                if _dist(tail_pt, seg["start"]) <= stitch_tol:
                    used[j] = True
                    chain.append(seg)
                    changed = True
                    break
                if _dist(tail_pt, seg["end"]) <= stitch_tol:
                    used[j] = True
                    rev = dict(seg)
                    rev["start"], rev["end"] = seg["end"], seg["start"]
                    rev["reversed"] = True
                    chain.append(rev)
                    changed = True
                    break
                if _dist(head_pt, seg["end"]) <= stitch_tol:
                    used[j] = True
                    chain.insert(0, seg)
                    changed = True
                    break
                if _dist(head_pt, seg["start"]) <= stitch_tol:
                    used[j] = True
                    rev = dict(seg)
                    rev["start"], rev["end"] = seg["end"], seg["start"]
                    rev["reversed"] = True
                    chain.insert(0, rev)
                    changed = True
                    break
        is_closed = _dist(chain[0]["start"], chain[-1]["end"]) <= stitch_tol
        loops.append({
            "segment_count": len(chain),
            "closed": is_closed,
            "start": chain[0]["start"],
            "end": chain[-1]["end"],
            "segments": chain,
        })

    bbox = [min(xs), min(ys), max(xs), max(ys)] if xs else None
    return {
        "dxf_path": os.path.abspath(dxf_path),
        "counts": dict(Counter(e["type"] for e in parsed)),
        "bbox_2d": bbox,
        "circles": [e for e in parsed if e["type"] == "CIRCLE"],
        "stitched_components": loops,
    }


def _require_nx():
    if not _HAS_NX:
        raise RuntimeError("[CRITICAL] NXOpen runtime is unavailable outside Siemens NX process.")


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
    """Lightweight assembly traversal returning total component count, depth, and level-1 direct children without dumping full tree."""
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
    _require_nx()
    work = session.Parts.Work
    disp = session.Parts.Display
    all_parts = list(session.Parts)

    modified_parts = []
    prioritized_parts = []
    other_parts = []
    partially_loaded_count = 0

    for p in all_parts:
        full_path = ""
        try:
            full_path = p.FullPath
        except Exception:
            pass
        is_work = work is not None and p.Tag == work.Tag
        is_disp = disp is not None and p.Tag == disp.Tag
        is_mod = bool(getattr(p, "IsModified", False))
        is_loaded = bool(getattr(p, "IsFullyLoaded", True))
        if not is_loaded:
            partially_loaded_count += 1

        include_body_cnt = is_loaded and (not summary_only or is_work or is_disp or is_mod)
        entry = {
            "leaf": p.Leaf,
            "full_path": full_path,
            "is_work": is_work,
            "is_display": is_disp,
            "is_modified": is_mod,
            "is_fully_loaded": is_loaded,
            "body_count": len(list(p.Bodies)) if include_body_cnt else None,
        }
        if is_mod:
            modified_parts.append({"leaf": p.Leaf, "full_path": full_path, "is_work": is_work})
        if is_mod or is_work or is_disp:
            prioritized_parts.append(entry)
        else:
            other_parts.append(entry)

    p_lim = max(1, int(parts_limit))
    ordered_parts = prioritized_parts + other_parts
    loaded_parts_out = ordered_parts[:p_lim]
    loaded_parts_truncated = len(ordered_parts) > len(loaded_parts_out)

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
    expr_truncated = len(matched_exprs) > len(expr_out)

    root_for_overview = None
    if disp is not None and disp.ComponentAssembly.RootComponent is not None:
        root_for_overview = disp.ComponentAssembly.RootComponent
    elif work is not None and work.ComponentAssembly.RootComponent is not None:
        root_for_overview = work.ComponentAssembly.RootComponent

    assembly_overview = _assembly_quick_stats(root_for_overview) if root_for_overview is not None else None
    assembly_tree = None
    if not summary_only and root_for_overview is not None:
        assembly_tree = _serialize_component(root_for_overview, max_depth=max(0, int(tree_depth)))

    return {
        "ugii_base_dir": session.GetEnvironmentVariableValue("UGII_BASE_DIR"),
        "ugii_lang": session.GetEnvironmentVariableValue("UGII_LANG"),
        "summary_only": bool(summary_only),
        "work_part": work.Leaf if work is not None else None,
        "display_part": disp.Leaf if disp is not None else None,
        "loaded_part_count": len(all_parts),
        "partially_loaded_part_count": partially_loaded_count,
        "modified_parts_count": len(modified_parts),
        "modified_parts": modified_parts,
        "loaded_parts_truncated": loaded_parts_truncated,
        "loaded_parts": loaded_parts_out,
        "work_expression_total": len(all_expressions),
        "work_expression_matched_count": len(matched_exprs),
        "work_expressions_truncated": expr_truncated,
        "work_expressions": expr_out,
        "assembly_overview": assembly_overview,
        "assembly_tree": assembly_tree,
    }


def _get_assembly_root(session):
    """Resolve assembly root from DisplayPart first (so child WorkPart edits still see full tree), falling back to WorkPart."""
    disp = session.Parts.Display
    work = session.Parts.Work
    if disp is not None and disp.ComponentAssembly.RootComponent is not None:
        return disp.ComponentAssembly.RootComponent, disp
    if work is not None and work.ComponentAssembly.RootComponent is not None:
        return work.ComponentAssembly.RootComponent, work
    return None, (disp or work)


def _walk_occurrences(start_comp, start_path=None, start_parent="", max_depth=16):
    """Depth-first walk generating unique occurrence_path strings (disambiguating duplicate sibling names with #1/#2)."""
    if start_comp is None:
        return []
    root_path = start_path if start_path is not None else start_comp.Name
    results = [(start_comp, root_path, 0, start_parent)]
    stack = [(start_comp, root_path, 0)]
    while stack:
        comp, cur_path, d = stack.pop()
        if d >= max_depth:
            continue
        children = list(comp.GetChildren())
        name_counts = Counter(ch.Name for ch in children)
        seen_counts = Counter()
        child_items = []
        for ch in children:
            nm = ch.Name
            seen_counts[nm] += 1
            seg = f"{nm}#{seen_counts[nm]}" if name_counts[nm] > 1 else nm
            cpath = f"{cur_path}/{seg}" if cur_path else seg
            child_items.append((ch, cpath, d + 1, cur_path))
        results.extend(child_items)
        for ch, cpath, cd, _ in reversed(child_items):
            stack.append((ch, cpath, cd))
    return results


def _component_own_body_items(comp):
    """Return [(body_or_occ_obj, tag)] for direct solid/sheet bodies owned by comp.Prototype.OwningPart."""
    proto = comp.Prototype.OwningPart
    items = []
    for b in proto.Bodies:
        occ = comp.FindOccurrence(b)
        obj = occ if occ is not None else b
        items.append((obj, obj.Tag))
    return items, proto


def _component_union_bbox(uf, comp):
    """Compute world AABB [xmin, ymin, zmin, xmax, ymax, zmax] over a component's bodies and loaded descendants."""
    mins = [float("inf"), float("inf"), float("inf")]
    maxs = [float("-inf"), float("-inf"), float("-inf")]
    stack = [comp]
    found_any = False
    while stack:
        cur = stack.pop()
        proto = cur.Prototype.OwningPart
        if bool(getattr(proto, "IsFullyLoaded", True)):
            for b in proto.Bodies:
                occ = cur.FindOccurrence(b)
                tag = occ.Tag if occ is not None else b.Tag
                bb = uf.ModlGeneral.AskBoundingBox(tag)
                found_any = True
                for i in range(3):
                    if bb[i] < mins[i]:
                        mins[i] = float(bb[i])
                    if bb[i + 3] > maxs[i]:
                        maxs[i] = float(bb[i + 3])
        for ch in cur.GetChildren():
            stack.append(ch)
    if not found_any:
        return None
    return [round(mins[0], 4), round(mins[1], 4), round(mins[2], 4), round(maxs[0], 4), round(maxs[1], 4), round(maxs[2], 4)]


def _boxes_intersect(a, b):
    return not (
        a[3] < b[0] or a[0] > b[3]
        or a[4] < b[1] or a[1] > b[4]
        or a[5] < b[2] or a[2] > b[5]
    )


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
    _require_nx()
    root_comp, owning = _get_assembly_root(session)
    if root_comp is None:
        raise RuntimeError(
            f"[CRITICAL] Active session has no Assembly RootComponent (Display/Work={getattr(owning, 'Leaf', None)})."
        )

    all_nodes = _walk_occurrences(root_comp, max_depth=32)
    start_node = all_nodes[0]
    if parent_path:
        target_p = str(parent_path).strip().lower()
        found = [n for n in all_nodes if n[1].lower() == target_p]
        if not found:
            raise ValueError(f"[CRITICAL] parent_path not found in assembly tree: {parent_path}")
        start_node = found[0]

    search_depth = int(depth) if depth is not None else (16 if (keyword or bbox_region) and not parent_path else 1)
    sub_nodes = _walk_occurrences(
        start_node[0],
        start_path=start_node[1],
        start_parent=start_node[3],
        max_depth=max(0, search_depth),
    )
    # Exclude the start node itself when drilling into children via parent_path or default L1 listing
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
        full_path = proto.FullPath
        is_loaded = bool(getattr(proto, "IsFullyLoaded", True))

        if kw:
            haystack = f"{comp.Name} {disp_name} {leaf} {full_path} {occ_path}".lower()
            if kw not in haystack:
                continue

        comp_bb = None
        if region_box is not None:
            if not is_loaded:
                unloaded_skipped += 1
                continue
            if len(list(proto.Bodies)) == 0:
                continue
            comp_bb = _component_union_bbox(uf, comp)
            if comp_bb is None or not _boxes_intersect(comp_bb, region_box):
                continue
        elif include_bbox and is_loaded:
            comp_bb = _component_union_bbox(uf, comp)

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


def _resolve_component_by_query(session, component_query):
    """Resolve component by exact occurrence_path or Name across DisplayPart->WorkPart tree; report ambiguous duplicates."""
    root_comp, owning = _get_assembly_root(session)
    if root_comp is None:
        raise RuntimeError(
            f"[CRITICAL] Active session has no Assembly RootComponent (Display/Work={getattr(owning, 'Leaf', None)})."
        )
    all_nodes = _walk_occurrences(root_comp, max_depth=32)
    q_low = str(component_query).strip().lower()

    # 1. Exact occurrence_path match (e.g. 'SUB_NEAR/BOLT#2')
    exact_path = [n for n in all_nodes if n[1].lower() == q_low]
    if exact_path:
        return exact_path[0][0], exact_path[0][1], []

    # 2. Match by component Name (warn if duplicate names exist)
    by_name = [n for n in all_nodes if n[0].Name.lower() == q_low]
    if not by_name:
        raise ValueError(f"[CRITICAL] Component or occurrence_path not found in assembly tree: {component_query}")
    ambiguous = [n[1] for n in by_name] if len(by_name) > 1 else []
    return by_name[0][0], by_name[0][1], ambiguous


def _ensure_part_fully_loaded(part_obj, auto_load_fully=True):
    """Ensure a single target part is fully loaded via LoadThisPartFully() without loading unrelated children."""
    was_loaded = bool(getattr(part_obj, "IsFullyLoaded", True))
    if was_loaded:
        return False
    if not auto_load_fully:
        raise RuntimeError(
            f"[CRITICAL] Target part '{part_obj.Leaf}' is only Partially Loaded in NX. "
            "Pass auto_load_fully=True to load this single part on demand."
        )
    ls = part_obj.LoadThisPartFully()
    if ls is not None and hasattr(ls, "Dispose"):
        ls.Dispose()
    if not bool(getattr(part_obj, "IsFullyLoaded", True)):
        raise RuntimeError(f"[CRITICAL] Failed to fully load part '{part_obj.Leaf}' via LoadThisPartFully().")
    return True


def _get_target_bodies(session, component_name=None, part_leaf=None, auto_load_fully=True):
    work = session.Parts.Work
    disp = session.Parts.Display
    if work is None and disp is None:
        raise RuntimeError("[CRITICAL] No active WorkPart or DisplayPart in NX session.")
    if component_name:
        comp, occ_path, ambiguous = _resolve_component_by_query(session, component_name)
        proto = comp.Prototype.OwningPart
        loaded_on_demand = _ensure_part_fully_loaded(proto, auto_load_fully=auto_load_fully)
        items, _ = _component_own_body_items(comp)
        return occ_path, items, proto, ambiguous, loaded_on_demand

    target_part = work or disp
    if part_leaf:
        matched = [p for p in session.Parts if p.Leaf.lower() == part_leaf.lower()]
        if not matched:
            raise ValueError(f"[CRITICAL] Loaded part not found: {part_leaf}")
        target_part = matched[0]
    loaded_on_demand = _ensure_part_fully_loaded(target_part, auto_load_fully=auto_load_fully)
    return target_part.Leaf, [(b, b.Tag) for b in target_part.Bodies], target_part, [], loaded_on_demand


def _aabb_min_distance(a, b):
    dx = max(0.0, a[0] - b[3], b[0] - a[3])
    dy = max(0.0, a[1] - b[4], b[1] - a[4])
    dz = max(0.0, a[2] - b[5], b[2] - a[5])
    return math.sqrt(dx * dx + dy * dy + dz * dz)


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
    bodies_out = []
    all_aabbs = []
    overall_mins = [float("inf"), float("inf"), float("inf")]
    overall_maxs = [float("-inf"), float("-inf"), float("-inf")]

    lim_b = max(1, int(max_bodies))
    lim_f = max(1, int(max_faces_per_body))

    for idx, (body_obj, btag) in enumerate(body_items):
        btype = uf.Modeling.AskBodyType(btag)
        is_solid = (btype == NXOpen.UF.UFConstants.UF_MODL_SOLID_BODY)
        if is_solid:
            solids += 1
        else:
            sheets += 1
        bbox = [float(x) for x in uf.ModlGeneral.AskBoundingBox(btag)]
        all_aabbs.append(bbox)
        for ax in range(3):
            if bbox[ax] < overall_mins[ax]:
                overall_mins[ax] = bbox[ax]
            if bbox[ax + 3] > overall_maxs[ax]:
                overall_maxs[ax] = bbox[ax + 3]

        if idx >= lim_b:
            continue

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
                if ftype in (16, 17, 18, 19):  # Cylinder / Cone / Sphere / Torus radius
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

    overall_bbox = (
        [round(overall_mins[0], 4), round(overall_mins[1], 4), round(overall_mins[2], 4),
         round(overall_maxs[0], 4), round(overall_maxs[1], 4), round(overall_maxs[2], 4)]
        if body_items else None
    )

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
    _require_nx()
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

        # Exact AABB lower-bound branch-and-bound pruning across all bodies
        pairs = []
        for ia, (_, ta) in enumerate(items_a):
            ba = aabbs_a[ia]
            for ib, (_, tb) in enumerate(items_b):
                d_box = _aabb_min_distance(ba, aabbs_b[ib])
                pairs.append((d_box, ia, ta, ib, tb))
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


def set_fine_display(session, part_leaf=None, shaded_tol=0.02, adv_vis_tol=0.02):
    """Refine NX display facet chord tolerance so circular geometry never renders jagged/polygonal."""
    _require_nx()
    work = session.Parts.Work
    if work is None:
        raise RuntimeError("[CRITICAL] No active WorkPart to refine facets on.")
    targets = [work]
    if part_leaf:
        matched = [p for p in session.Parts if p.Leaf.lower() == part_leaf.lower()]
        if not matched:
            raise ValueError(f"[CRITICAL] Loaded part not found: {part_leaf}")
        targets = matched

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
    """Resolve isolated component queries (names or occurrence_paths) and return all kept body tags plus blankable objects."""
    root_comp, _ = _get_assembly_root(session)
    if root_comp is None:
        raise RuntimeError("[CRITICAL] isolate_components requires an active assembly in DisplayPart/WorkPart.")

    all_nodes = _walk_occurrences(root_comp, max_depth=32)
    keep_paths = set()
    resolved_queries = []
    for q in isolate_components:
        comp, occ_path, _ = _resolve_component_by_query(session, q)
        resolved_queries.append(occ_path)
        for sub_comp, sub_path, _, _ in _walk_occurrences(comp, start_path=occ_path, max_depth=32):
            keep_paths.add(sub_path)

    to_blank = []
    for comp, occ_path, _, _ in all_nodes:
        if occ_path in keep_paths:
            continue
        proto = comp.Prototype.OwningPart
        if not bool(getattr(proto, "IsFullyLoaded", True)):
            continue
        for b in proto.Bodies:
            occ = comp.FindOccurrence(b)
            obj = occ if occ is not None else b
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
    """Orient active NX graphics viewport and export PNG screenshot using ImageExportBuilder (with optional auto-restored isolation)."""
    _require_nx()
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

        wv = disp.ModelingViews.WorkView
        if rendering_style:
            style_enum = getattr(NXOpen.View.RenderingStyleType, rendering_style, None)
            if style_enum is None:
                raise ValueError(f"[CRITICAL] Unknown rendering_style: {rendering_style}")
            wv.RenderingStyle = style_enum

        if view_name:
            canned = getattr(NXOpen.View.Canned, view_name, None)
            if canned is None:
                raise ValueError(
                    f"[CRITICAL] Unknown canned view '{view_name}'. Valid: Top, Front, Right, Left, Back, Bottom, Isometric, Trimetric"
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
    cp = comp.Prototype.OwningPart
    for b in cp.Bodies:
        occ = comp.FindOccurrence(b)
        tb = occ if occ is not None else b
        out_list.append((tb.Tag, int(b.Color)))
    for ch in comp.GetChildren():
        _collect_occ_body_colors(ch, out_list)


def import_step_flat(session, uf, step_path, out_prt_path, allow_overwrite=False):
    """Import AP203/AP214/AP242 STEP and flatten via Parasolid .x_t into one self-contained .prt preserving colors."""
    _require_nx()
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
        st_out.Dispose()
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


def revolve_closed_profile_uf(session, uf, profile_segments, axis_origin=(0.0, 0.0, 0.0), axis_dir=(0.0, 0.0, 1.0), limit_deg=("0", "360")):
    """Build closed lines/arcs and revolve via UF.Modl.CreateRevolved (bypasses NX 2312 RevolveBuilder crash)."""
    _require_nx()
    work = session.Parts.Work
    if work is None:
        raise RuntimeError("[CRITICAL] No active WorkPart for revolve_closed_profile_uf.")
    curve_tags = []
    for seg in profile_segments:
        stype = seg["type"].upper()
        if stype == "LINE":
            p1 = seg["start"]
            p2 = seg["end"]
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
    null_sign = None
    for attr in dir(signs_enum):
        if attr.lower() == "nullsign":
            null_sign = getattr(signs_enum, attr)
            break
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


def _check_part_save_status(save_status):
    """Fail loudly if NXOpen.PartSaveStatus reported any unsaved parts or errors."""
    if save_status is None:
        return
    try:
        n_unsaved = int(getattr(save_status, "NumberUnsavedParts", 0))
        if n_unsaved > 0:
            details = []
            for i in range(n_unsaved):
                part_ref = save_status.GetPart(i)
                part_label = getattr(part_ref, "Leaf", str(part_ref))
                code = save_status.GetStatus(i)
                hint = " (disk .prt modified externally since NX loaded it)" if str(code) == "3855022" else ""
                details.append(f"{part_label} (status={code}{hint})")
            raise RuntimeError("[CRITICAL] NX failed to save part(s): " + "; ".join(details))
    finally:
        save_status.Dispose()


def safe_save(
    session,
    save_work_only=True,
    create_backup=True,
    save_modified_children=False,
    allow_overwrite_manual_disk_edits=False,
):
    """Backup existing on-disk .prt files into _nxmcp_backups/ before saving active NX changes.

    When save_work_only=True and save_modified_children=False, saves ONLY the WorkPart
    with SaveComponents.FalseValue so modified child components are never silently overwritten without backup.
    Refuses with [CRITICAL] if any target file has HAND_EDITED_ON_DISK unless allow_overwrite_manual_disk_edits=True.
    """
    _require_nx()
    work = session.Parts.Work
    if work is None:
        raise RuntimeError("[CRITICAL] No active WorkPart to save.")

    def _norm(p_obj):
        try:
            fp = p_obj.FullPath
        except Exception:
            fp = ""
        return os.path.normcase(os.path.abspath(fp)) if fp else ""

    work_norm = _norm(work)
    all_parts = list(session.Parts)

    if save_work_only and not save_modified_children:
        targets = [work]
        untouched_modified = [
            {"leaf": getattr(p, "Leaf", str(p)), "full_path": _norm(p)}
            for p in all_parts
            if _norm(p) != work_norm and bool(getattr(p, "IsModified", False))
        ]
    else:
        modified_children = [
            p for p in all_parts if _norm(p) != work_norm and bool(getattr(p, "IsModified", False))
        ]
        targets = modified_children + ([work] if (save_work_only or bool(getattr(work, "IsModified", False))) else [])
        untouched_modified = []

    target_entries = []
    for p in targets:
        full_path = ""
        try:
            full_path = p.FullPath
        except Exception:
            pass
        if not full_path:
            raise RuntimeError(f"[CRITICAL] Part '{p.Leaf}' has never been saved to a path; call SaveAs explicitly.")
        target_entries.append((p, os.path.abspath(full_path)))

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
        _check_part_save_status(st)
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
    _require_nx()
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
        # ensure_safe_part_write already verified allow_overwrite=True and created backup
        os.remove(abs_out)
    st = part.SaveAs(abs_out)
    _check_part_save_status(st)
    safety_guard.record_manifest_write(abs_out, source_action="safe_save_as")
    return {
        "saved_as": abs_out,
        "backup_path": write_info["backup_path"],
        "manual_status": write_info.get("manual_status"),
    }


def _extract_mark_id(mark_obj):
    return int(mark_obj.Id) if hasattr(mark_obj, "Id") else int(mark_obj)


def _ordered_visible_undo_marks(session):
    """Return visible undo marks ordered newest-first using GetNewestUndoMark as anchor."""
    raw_marks = list(session.GetAllVisibleUndoMarks() or [])
    if not raw_marks:
        return []
    newest_raw = session.GetNewestUndoMark(NXOpen.Session.MarkVisibility.Visible)
    newest_id = _extract_mark_id(newest_raw) if newest_raw is not None else None

    if len(raw_marks) >= 2 and newest_id is not None:
        first_id = _extract_mark_id(raw_marks[0])
        last_id = _extract_mark_id(raw_marks[-1])
        if last_id == newest_id and first_id != newest_id:
            raw_marks = list(reversed(raw_marks))

    out = []
    for idx, mid in enumerate(raw_marks):
        mark_int = _extract_mark_id(mid)
        name = session.GetUndoMarkName(mark_int) or ""
        out.append(
            {
                "index_from_newest": idx,
                "mark_id": mark_int,
                "name": name,
                "is_nxmcp": name.startswith("NXMCP:"),
            }
        )
    return out


def list_undo_marks(session):
    """Inspect current NX visible Undo marks from newest to oldest."""
    _require_nx()
    marks = _ordered_visible_undo_marks(session)
    return {
        "count": len(marks),
        "marks": [
            {
                "index_from_newest": m["index_from_newest"],
                "mark_id": m["mark_id"],
                "name": m["name"],
                "is_nxmcp": m["is_nxmcp"],
            }
            for m in marks
        ],
    }


def undo_steps(session, steps=1, allow_undo_user_marks=False):
    """Undo N visible NX marks (Redo-compatible via UndoLastNVisibleMarks), blocking accidental undo of manual user steps."""
    _require_nx()
    n = int(steps)
    if n < 1:
        raise ValueError("[CRITICAL] undo steps must be >= 1")

    marks = _ordered_visible_undo_marks(session)
    if len(marks) < n:
        raise RuntimeError(
            f"[CRITICAL] Requested undo of {n} step(s), but only {len(marks)} visible undo mark(s) exist."
        )

    to_undo = marks[:n]
    if not allow_undo_user_marks:
        user_marks = [m["name"] for m in to_undo if not m["is_nxmcp"]]
        if user_marks:
            raise RuntimeError(
                "[CRITICAL] Refusing to cross/undo manual NX user step(s): "
                + ", ".join(repr(x) for x in user_marks)
                + ". Pass allow_undo_user_marks=True only if the user explicitly requested undoing their own steps."
            )

    marks_recycled = False
    undo_unavailable = False
    res = session.UndoLastNVisibleMarks(n)
    if isinstance(res, tuple):
        if len(res) >= 2:
            marks_recycled = bool(res[0])
            undo_unavailable = bool(res[1])
        elif len(res) == 1:
            marks_recycled = bool(res[0])
    if undo_unavailable:
        raise RuntimeError("[CRITICAL] NX UndoLastNVisibleMarks reported undoUnavailable=True (undo locked by NX).")

    after = list_undo_marks(session)
    return {
        "undone_count": n,
        "undone_marks": [m["name"] for m in to_undo],
        "marks_recycled": marks_recycled,
        "remaining_marks_count": after["count"],
        "remaining_marks": after["marks"],
    }


def redo_steps(session, steps=1):
    """Redo N undone visible marks in NX using Session.Redo()."""
    _require_nx()
    n = int(steps)
    if n < 1:
        raise ValueError("[CRITICAL] redo steps must be >= 1")

    before = list_undo_marks(session)
    before_names = [m["name"] for m in before["marks"]]
    for step_idx in range(n):
        count_pre = len(_ordered_visible_undo_marks(session))
        session.Redo()
        count_post = len(_ordered_visible_undo_marks(session))
        if count_post <= count_pre:
            raise RuntimeError(
                f"[CRITICAL] Nothing left to Redo at step {step_idx + 1}/{n}. "
                "Note: only marks undone via UndoLastNVisibleMarks with EnableRedo(True) are redoable."
            )

    after = list_undo_marks(session)
    after_names = [m["name"] for m in after["marks"]]
    return {
        "redone_count": n,
        "before_count": len(before_names),
        "after_count": len(after_names),
        "marks": after["marks"],
    }
