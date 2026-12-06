"""Offline precision DXF curve reader: extracts LINE, ARC, CIRCLE entities and stitched contour loops."""
import math
import os
from collections import Counter


def _extract_dxf_entities(dxf_path):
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
    return entities


def _parse_dxf_records(entities):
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
    return parsed, xs, ys


def _reversed_segment(seg):
    rev = dict(seg)
    rev["start"], rev["end"] = seg["end"], seg["start"]
    rev["reversed"] = True
    return rev


def _stitch_open_segments(open_segs, stitch_tol):
    def _dist(a, b):
        return math.hypot(a[0] - b[0], a[1] - b[1])

    used = [False] * len(open_segs)
    loops = []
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
            for j, seg in enumerate(open_segs):
                if used[j]:
                    continue
                if _dist(tail_pt, seg["start"]) <= stitch_tol:
                    used[j] = True
                    chain.append(seg)
                    changed = True
                    break
                if _dist(tail_pt, seg["end"]) <= stitch_tol:
                    used[j] = True
                    chain.append(_reversed_segment(seg))
                    changed = True
                    break
                if _dist(head_pt, seg["end"]) <= stitch_tol:
                    used[j] = True
                    chain.insert(0, seg)
                    changed = True
                    break
                if _dist(head_pt, seg["start"]) <= stitch_tol:
                    used[j] = True
                    chain.insert(0, _reversed_segment(seg))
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
    return loops


def read_dxf_curves(dxf_path, stitch_tol=0.05):
    """Read LINE, ARC, CIRCLE entities from ASCII DXF with true radii and stitched contour loops."""
    entities = _extract_dxf_entities(dxf_path)
    parsed, xs, ys = _parse_dxf_records(entities)
    open_segs = [e for e in parsed if e["type"] in ("LINE", "ARC")]
    loops = _stitch_open_segments(open_segs, stitch_tol)
    bbox = [min(xs), min(ys), max(xs), max(ys)] if xs else None
    return {
        "dxf_path": os.path.abspath(dxf_path),
        "counts": dict(Counter(e["type"] for e in parsed)),
        "bbox_2d": bbox,
        "circles": [e for e in parsed if e["type"] == "CIRCLE"],
        "stitched_components": loops,
    }
