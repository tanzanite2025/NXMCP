"""Shared NX session, Part lookup, Component occurrence walk, and AABB geometry primitives."""
import math
import os
from collections import Counter

try:
    import NXOpen
    import NXOpen.Display
    import NXOpen.Gateway
    import NXOpen.UF
    HAS_NX = True
except ImportError:
    HAS_NX = False


def require_nx():
    """Fail loudly when live NXOpen APIs are called outside an active Siemens NX runtime."""
    if not HAS_NX:
        raise RuntimeError("[CRITICAL] NXOpen runtime is unavailable outside Siemens NX process.")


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


def part_full_path(part_obj):
    """Return normalized absolute FullPath for an NX part, or '' if unsaved."""
    if part_obj is None:
        return ""
    try:
        fp = part_obj.FullPath
    except Exception:
        return ""
    return os.path.abspath(fp) if fp else ""


def iter_session_parts(session):
    """Yield standardized metadata dicts across loaded NX session parts."""
    if session is None:
        return
    for p in session.Parts:
        full = part_full_path(p)
        yield {
            "part": p,
            "leaf": getattr(p, "Leaf", str(p)),
            "full_path": full,
            "norm_path": os.path.normcase(full) if full else "",
            "is_modified": bool(getattr(p, "IsModified", False)),
            "is_fully_loaded": bool(getattr(p, "IsFullyLoaded", True)),
        }


def find_open_part_by_path(session, abs_path):
    """Find an open NX part matching abs_path (case-insensitive on Windows)."""
    if session is None or not abs_path:
        return None
    norm = os.path.normcase(os.path.abspath(abs_path))
    for info in iter_session_parts(session):
        if info["norm_path"] == norm:
            return info["part"]
    return None


def find_open_part_by_leaf(session, part_leaf):
    """Find an open NX part matching part_leaf (case-insensitive)."""
    if session is None or not part_leaf:
        return None
    target = str(part_leaf).lower()
    for info in iter_session_parts(session):
        if info["leaf"].lower() == target:
            return info["part"]
    raise ValueError(f"[CRITICAL] Loaded part not found: {part_leaf}")


def get_assembly_root(session):
    """Resolve assembly root from DisplayPart first (so child WorkPart edits still see full tree), falling back to WorkPart."""
    disp = session.Parts.Display
    work = session.Parts.Work
    if disp is not None and disp.ComponentAssembly.RootComponent is not None:
        return disp.ComponentAssembly.RootComponent, disp
    if work is not None and work.ComponentAssembly.RootComponent is not None:
        return work.ComponentAssembly.RootComponent, work
    return None, (disp or work)


def walk_occurrences(start_comp, start_path=None, start_parent="", max_depth=32):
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


def resolve_component_by_query(session, component_query):
    """Resolve component by exact occurrence_path or Name across DisplayPart->WorkPart tree; report ambiguous duplicates."""
    root_comp, owning = get_assembly_root(session)
    if root_comp is None:
        raise RuntimeError(
            f"[CRITICAL] Active session has no Assembly RootComponent (Display/Work={getattr(owning, 'Leaf', None)})."
        )
    all_nodes = walk_occurrences(root_comp, max_depth=32)
    q_low = str(component_query).strip().lower()

    exact_path = [n for n in all_nodes if n[1].lower() == q_low]
    if exact_path:
        return exact_path[0][0], exact_path[0][1], []

    by_name = [n for n in all_nodes if n[0].Name.lower() == q_low]
    if not by_name:
        raise ValueError(f"[CRITICAL] Component or occurrence_path not found in assembly tree: {component_query}")
    ambiguous = [n[1] for n in by_name] if len(by_name) > 1 else []
    return by_name[0][0], by_name[0][1], ambiguous


def iter_component_bodies(comp):
    """Yield (body_or_occ_obj, proto_body) tuples for comp.Prototype.OwningPart."""
    proto = comp.Prototype.OwningPart
    for b in proto.Bodies:
        occ = comp.FindOccurrence(b)
        yield (occ if occ is not None else b), b


def ensure_part_fully_loaded(part_obj, auto_load_fully=True):
    """Ensure a single target part is fully loaded via LoadThisPartFully() without loading unrelated children."""
    if bool(getattr(part_obj, "IsFullyLoaded", True)):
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


def merge_aabb(uf, tags):
    """Compute union AABB [xmin, ymin, zmin, xmax, ymax, zmax] and per-tag AABBs across NX tags."""
    mins = [float("inf"), float("inf"), float("inf")]
    maxs = [float("-inf"), float("-inf"), float("-inf")]
    per_tag = []
    for tag in tags:
        bb = [float(x) for x in uf.ModlGeneral.AskBoundingBox(tag)]
        per_tag.append(bb)
        for ax in range(3):
            if bb[ax] < mins[ax]:
                mins[ax] = bb[ax]
            if bb[ax + 3] > maxs[ax]:
                maxs[ax] = bb[ax + 3]
    union_box = (
        [round(mins[ax], 4) for ax in range(3)] + [round(maxs[ax], 4) for ax in range(3)]
        if per_tag else None
    )
    return union_box, per_tag


def component_union_bbox(uf, comp):
    """Compute world union AABB over loaded bodies in comp and all loaded descendants."""
    tags = []
    stack = [comp]
    while stack:
        cur = stack.pop()
        proto = cur.Prototype.OwningPart
        if bool(getattr(proto, "IsFullyLoaded", True)):
            for obj, _ in iter_component_bodies(cur):
                tags.append(obj.Tag)
        for ch in cur.GetChildren():
            stack.append(ch)
    union_box, _ = merge_aabb(uf, tags)
    return union_box


def boxes_intersect(a, b):
    return not (
        a[3] < b[0] or a[0] > b[3]
        or a[4] < b[1] or a[1] > b[4]
        or a[5] < b[2] or a[2] > b[5]
    )


def aabb_min_distance(a, b):
    dx = max(0.0, a[0] - b[3], b[0] - a[3])
    dy = max(0.0, a[1] - b[4], b[1] - a[4])
    dz = max(0.0, a[2] - b[5], b[2] - a[5])
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def check_part_save_status(save_status):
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


def tag_created_body(body, body_name=None):
    """Assign a stable logical name to a created/modified Body when body_name is provided."""
    if body is not None and body_name:
        cleaned = str(body_name).strip()
        if cleaned:
            body.SetName(cleaned)


def resolve_target_body(work, target=0):
    """Resolve a single WorkPart Body by index, exact Body.Name, or 'last_created'."""
    if work is None:
        raise RuntimeError("[CRITICAL] No active WorkPart to resolve target body.")
    bodies = list(work.Bodies)
    if not bodies:
        raise RuntimeError(f"[CRITICAL] Part '{work.Leaf}' contains zero bodies.")
    if target is None:
        return bodies[0]
    if isinstance(target, int) and not isinstance(target, bool):
        if target < 0 or target >= len(bodies):
            raise IndexError(f"[CRITICAL] body index {target} out of range [0, {len(bodies) - 1}] in '{work.Leaf}'.")
        return bodies[target]

    s = str(target).strip()
    if not s:
        return bodies[0]
    if s.lower() == "last_created":
        return bodies[-1]

    s_low = s.lower()
    matches = [b for b in bodies if (getattr(b, "Name", "") or "").strip().lower() == s_low]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise RuntimeError(f"[CRITICAL] Ambiguous body name '{s}' matched {len(matches)} bodies in '{work.Leaf}'.")

    if s.lstrip("-").isdigit():
        idx = int(s)
        if 0 <= idx < len(bodies):
            return bodies[idx]
        raise IndexError(f"[CRITICAL] body index {idx} out of range [0, {len(bodies) - 1}] in '{work.Leaf}'.")

    avail = [f"{i}:{(getattr(b, 'Name', '') or '<unnamed>')}" for i, b in enumerate(bodies[:15])]
    raise RuntimeError(f"[CRITICAL] Target body '{s}' not found in '{work.Leaf}'. Available: {avail}")


def resolve_target_bodies(work, targets=None):
    """Resolve a list of Body indices/names/'last_created' in WorkPart (or all bodies if None)."""
    bodies = list(work.Bodies)
    if not bodies:
        raise RuntimeError(f"[CRITICAL] Part '{work.Leaf}' contains zero bodies.")
    if targets is None:
        return bodies
    if isinstance(targets, (int, str)):
        targets = [targets]
    out = [resolve_target_body(work, t) for t in targets]
    if not out:
        raise ValueError("[CRITICAL] target bodies list cannot be empty.")
    return out
