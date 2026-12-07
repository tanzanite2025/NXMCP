"""High-density semantic CAD building blocks for NXMCP (fewer round-trips, zero tag guessing, built-in verification)."""
import math

import nx_context
import nx_read_tools
import nx_write_tools

try:
    import NXOpen
    import NXOpen.Features
    import NXOpen.GeometricUtilities
    import NXOpen.UF
except ImportError:
    NXOpen = None


def _resolve_axis_vec(axis):
    presets = {
        "X": (1.0, 0.0, 0.0),
        "+X": (1.0, 0.0, 0.0),
        "-X": (-1.0, 0.0, 0.0),
        "Y": (0.0, 1.0, 0.0),
        "+Y": (0.0, 1.0, 0.0),
        "-Y": (0.0, -1.0, 0.0),
        "Z": (0.0, 0.0, 1.0),
        "+Z": (0.0, 0.0, 1.0),
        "-Z": (0.0, 0.0, -1.0),
    }
    if axis is None:
        return (0.0, 0.0, 1.0)
    if isinstance(axis, str):
        key = axis.strip().upper()
        if key not in presets:
            raise ValueError(f"[CRITICAL] Unknown axis preset '{axis}'. Use X/-X/Y/-Y/Z/-Z or [dx,dy,dz].")
        return presets[key]
    if len(axis) != 3:
        raise ValueError(f"[CRITICAL] Vector axis must have 3 floats, got: {axis}")
    vx, vy, vz = float(axis[0]), float(axis[1]), float(axis[2])
    norm = math.sqrt(vx * vx + vy * vy + vz * vz)
    if norm <= 1e-12:
        raise ValueError("[CRITICAL] Zero-length axis vector is invalid.")
    return (vx / norm, vy / norm, vz / norm)


def _offset_point(pt, vec, dist):
    return (float(pt[0]) + vec[0] * dist, float(pt[1]) + vec[1] * dist, float(pt[2]) + vec[2] * dist)


def _make_axis(work, origin, axis_vec):
    pt_obj = work.Points.CreatePoint(NXOpen.Point3d(float(origin[0]), float(origin[1]), float(origin[2])))
    dir_obj = work.Directions.CreateDirection(
        NXOpen.Point3d(float(origin[0]), float(origin[1]), float(origin[2])),
        NXOpen.Vector3d(float(axis_vec[0]), float(axis_vec[1]), float(axis_vec[2])),
        NXOpen.SmartObject.UpdateOption.WithinModeling,
    )
    return work.Axes.CreateAxis(pt_obj, dir_obj, NXOpen.SmartObject.UpdateOption.WithinModeling)


def _apply_boolean_bodies(work, target_body, tool_bodies, boolean_op):
    op_map = {
        "unite": NXOpen.Features.Feature.BooleanType.Unite,
        "subtract": NXOpen.Features.Feature.BooleanType.Subtract,
        "intersect": NXOpen.Features.Feature.BooleanType.Intersect,
    }
    key = str(boolean_op).strip().lower()
    if key not in op_map:
        raise ValueError(f"[CRITICAL] Unsupported boolean_op '{boolean_op}'. Valid: create, unite, subtract, intersect.")
    if not tool_bodies:
        raise ValueError("[CRITICAL] Boolean operation requires at least one tool body.")

    bb = work.Features.CreateBooleanBuilderUsingCollector(None)
    try:
        bb.Operation = op_map[key]
        bb.CopyTargets = False
        bb.CopyTools = False

        t_coll = work.ScCollectors.CreateCollector()
        t_coll.ReplaceRules([work.ScRuleFactory.CreateRuleBodyDumb([target_body])], False)
        bb.TargetBodyCollector = t_coll

        tool_coll = work.ScCollectors.CreateCollector()
        tool_coll.ReplaceRules([work.ScRuleFactory.CreateRuleBodyDumb(list(tool_bodies))], False)
        bb.ToolBodyCollector = tool_coll

        feat = bb.Commit()
        return feat
    finally:
        bb.Destroy()


def _create_cylinder_body(work, origin, axis_vec, diameter, height):
    before_tags = {b.Tag for b in work.Bodies}
    cb = work.Features.CreateCylinderBuilder(None)
    try:
        cb.Type = NXOpen.Features.CylinderBuilder.Types.AxisDiameterAndHeight
        cb.Axis = _make_axis(work, origin, axis_vec)
        cb.Diameter.RightHandSide = str(float(diameter))
        cb.Height.RightHandSide = str(float(height))
        cb.BooleanOption.Type = NXOpen.GeometricUtilities.BooleanOperation.BooleanType.Create
        cb.Commit()
    finally:
        cb.Destroy()
    created = [b for b in work.Bodies if b.Tag not in before_tags]
    if not created:
        raise RuntimeError("[CRITICAL] CylinderBuilder committed without producing a body.")
    return created[0]


def _verify_work_bodies(session, uf, work, focus_body=None, verify_level="compact"):
    lvl = str(verify_level or "compact").strip().lower()
    if lvl not in ("compact", "full"):
        raise ValueError(f"[CRITICAL] verify_level must be 'compact' or 'full', got: {verify_level}")

    all_bodies = list(work.Bodies)
    focus_list = [(focus_body, focus_body.Tag)] if focus_body is not None else [(b, b.Tag) for b in all_bodies]
    summary, _ = nx_read_tools._inspect_single_target(
        session,
        uf,
        work.Leaf,
        focus_list,
        work,
        include_faces=True,
        max_bodies=10,
        max_faces_per_body=200,
    )
    if lvl == "full":
        return {
            "work_part": work.Leaf,
            "total_work_bodies": len(all_bodies),
            "inspected": summary,
        }

    out = {
        "work_part": work.Leaf,
        "total_work_bodies": len(all_bodies),
        "solid_count": sum(1 for b in all_bodies if b.IsSolidBody),
        "sheet_count": sum(1 for b in all_bodies if not b.IsSolidBody),
    }
    bodies_info = summary.get("bodies") or []
    if focus_body is not None and bodies_info:
        b0 = bodies_info[0]
        bidx = all_bodies.index(focus_body) if focus_body in all_bodies else b0["index"]
        out["body"] = {
            "index": bidx,
            "name": getattr(focus_body, "Name", "") or "",
            "kind": b0["kind"],
            "size_xyz": b0["size_xyz"],
            "bbox_min_max": b0["bbox_min_max"],
            "face_count": b0["face_count"],
            "edge_count": b0["edge_count"],
            "face_types": b0["face_types"],
            "analytic_radii_mm": b0["analytic_radii_mm"][:10],
        }
    elif bodies_info:
        out["bodies"] = [
            {
                "index": b["index"],
                "kind": b["kind"],
                "size_xyz": b["size_xyz"],
                "analytic_radii_mm": b["analytic_radii_mm"][:10],
            }
            for b in bodies_info[:5]
        ]
    return out


def create_primitive(
    session,
    uf,
    shape,
    origin=(0.0, 0.0, 0.0),
    axis="Z",
    size_xyz=None,
    diameter=None,
    outer_diameter=None,
    inner_diameter=None,
    top_diameter=0.0,
    height=None,
    profile_segments=None,
    limit_deg=("0", "360"),
    boolean_op="create",
    target_body_index=0,
    target_body=None,
    body_name=None,
    coplanar_overlap_mm=0.0,
    verify_level="compact",
):
    """Unified high-precision primitive builder (block/cylinder/tube/cone/revolve_profile) with boolean & verification."""
    nx_context.require_nx()
    work = session.Parts.Work
    if work is None:
        raise RuntimeError("[CRITICAL] No active WorkPart for create_primitive.")

    shape_key = str(shape).strip().lower()
    bool_key = str(boolean_op or "create").strip().lower()
    pre_bodies = list(work.Bodies)
    tgt_spec = target_body if target_body is not None else target_body_index
    resolved_target = nx_context.resolve_target_body(work, tgt_spec) if bool_key != "create" else None

    pre_tags = {b.Tag for b in pre_bodies}
    axis_vec = _resolve_axis_vec(axis)
    ov = float(coplanar_overlap_mm or 0.0)
    eff_origin = _offset_point(origin, axis_vec, -ov) if (ov > 0.0 and bool_key != "create") else tuple(float(x) for x in origin)

    if shape_key == "block":
        if not size_xyz or len(size_xyz) != 3:
            raise ValueError("[CRITICAL] shape='block' requires size_xyz=[lx, ly, lz].")
        sx, sy, sz = float(size_xyz[0]), float(size_xyz[1]), float(size_xyz[2])
        if ov > 0.0 and bool_key != "create":
            # Add overlap along the specified axis direction so top/end height stays exact
            sx += abs(axis_vec[0]) * ov
            sy += abs(axis_vec[1]) * ov
            sz += abs(axis_vec[2]) * ov
        bf = work.Features.CreateBlockFeatureBuilder(None)
        try:
            bf.SetOriginAndLengths(NXOpen.Point3d(*eff_origin), str(sx), str(sy), str(sz))
            bf.BooleanOption.Type = NXOpen.GeometricUtilities.BooleanOperation.BooleanType.Create
            bf.Commit()
        finally:
            bf.Destroy()

    elif shape_key == "cylinder":
        if diameter is None or height is None:
            raise ValueError("[CRITICAL] shape='cylinder' requires diameter and height.")
        eff_h = float(height) + (ov if (ov > 0.0 and bool_key != "create") else 0.0)
        _create_cylinder_body(work, eff_origin, axis_vec, float(diameter), eff_h)

    elif shape_key == "tube":
        od = outer_diameter if outer_diameter is not None else diameter
        if od is None or inner_diameter is None or height is None:
            raise ValueError("[CRITICAL] shape='tube' requires outer_diameter (or diameter), inner_diameter, and height.")
        od_f, id_f, h_f = float(od), float(inner_diameter), float(height)
        if not (0.0 < id_f < od_f):
            raise ValueError(f"[CRITICAL] Tube requires 0 < inner_diameter < outer_diameter, got inner={id_f}, outer={od_f}.")
        eff_h = h_f + (ov if (ov > 0.0 and bool_key != "create") else 0.0)
        outer_body = _create_cylinder_body(work, eff_origin, axis_vec, od_f, eff_h)
        bore_origin = _offset_point(eff_origin, axis_vec, -1.0)
        inner_tool = _create_cylinder_body(work, bore_origin, axis_vec, id_f, eff_h + 2.0)
        _apply_boolean_bodies(work, outer_body, [inner_tool], "subtract")

    elif shape_key == "cone":
        if diameter is None or height is None:
            raise ValueError("[CRITICAL] shape='cone' requires diameter (base_diameter), height, and optional top_diameter.")
        eff_h = float(height) + (ov if (ov > 0.0 and bool_key != "create") else 0.0)
        cb = work.Features.CreateConeBuilder(None)
        try:
            cb.Type = NXOpen.Features.ConeBuilder.Types.DiametersAndHeight
            cb.Axis = _make_axis(work, eff_origin, axis_vec)
            cb.BaseDiameter.RightHandSide = str(float(diameter))
            cb.TopDiameter.RightHandSide = str(float(top_diameter or 0.0))
            cb.Height.RightHandSide = str(eff_h)
            cb.BooleanOption.Type = NXOpen.GeometricUtilities.BooleanOperation.BooleanType.Create
            cb.Commit()
        finally:
            cb.Destroy()

    elif shape_key == "revolve_profile":
        if not profile_segments:
            raise ValueError("[CRITICAL] shape='revolve_profile' requires profile_segments.")
        nx_write_tools.revolve_closed_profile_uf(
            session, uf, profile_segments, axis_origin=origin, axis_dir=axis_vec, limit_deg=limit_deg
        )

    else:
        raise ValueError(
            f"[CRITICAL] Unsupported primitive shape '{shape}'. Valid: block, cylinder, tube, cone, revolve_profile."
        )

    new_bodies = [b for b in work.Bodies if b.Tag not in pre_tags]
    if not new_bodies:
        raise RuntimeError(f"[CRITICAL] Primitive '{shape_key}' produced zero new bodies.")

    focus_body = new_bodies[0]
    if bool_key != "create":
        _apply_boolean_bodies(work, resolved_target, new_bodies, bool_key)
        focus_body = resolved_target if any(b.Tag == resolved_target.Tag for b in work.Bodies) else None
    nx_context.tag_created_body(focus_body, body_name)

    result = _verify_work_bodies(session, uf, work, focus_body=focus_body, verify_level=verify_level)
    result["shape"] = shape_key
    result["boolean_op"] = bool_key
    return result


def _resolve_plane(plane):
    """Return (origin, x_dir, y_dir, normal) unit vectors for XY/XZ/YZ or custom dict."""
    presets = {
        "XY": ((0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
        "XZ": ((0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 0.0, 1.0), (0.0, -1.0, 0.0)),
        "YZ": ((0.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0), (1.0, 0.0, 0.0)),
    }
    if plane is None:
        return presets["XY"]
    if isinstance(plane, str):
        key = plane.strip().upper()
        if key not in presets:
            raise ValueError(f"[CRITICAL] Unknown plane '{plane}'. Use XY, XZ, YZ, or dict {{origin, normal, x_dir}}.")
        return presets[key]
    if isinstance(plane, dict):
        orig = tuple(float(v) for v in plane.get("origin", (0.0, 0.0, 0.0)))
        nrm = _resolve_axis_vec(plane.get("normal", (0.0, 0.0, 1.0)))
        if "x_dir" in plane and plane["x_dir"] is not None:
            xd = _resolve_axis_vec(plane["x_dir"])
        else:
            ref = (1.0, 0.0, 0.0) if abs(nrm[0]) < 0.9 else (0.0, 1.0, 0.0)
            cx = ref[1] * nrm[2] - ref[2] * nrm[1]
            cy = ref[2] * nrm[0] - ref[0] * nrm[2]
            cz = ref[0] * nrm[1] - ref[1] * nrm[0]
            xd = _resolve_axis_vec((cx, cy, cz))
        yx = nrm[1] * xd[2] - nrm[2] * xd[1]
        yy = nrm[2] * xd[0] - nrm[0] * xd[2]
        yz = nrm[0] * xd[1] - nrm[1] * xd[0]
        yd = _resolve_axis_vec((yx, yy, yz))
        return orig, xd, yd, nrm
    raise ValueError(f"[CRITICAL] Invalid plane specification: {plane}")


def _pt_on_plane(pt, orig, xd, yd):
    if len(pt) == 2:
        u, v = float(pt[0]), float(pt[1])
        return NXOpen.Point3d(
            orig[0] + u * xd[0] + v * yd[0],
            orig[1] + u * xd[1] + v * yd[1],
            orig[2] + u * xd[2] + v * yd[2],
        )
    if len(pt) == 3:
        return NXOpen.Point3d(float(pt[0]), float(pt[1]), float(pt[2]))
    raise ValueError(f"[CRITICAL] Curve point must have 2 or 3 coords, got: {pt}")


def extrude_profile(
    session,
    uf,
    segments,
    plane="XY",
    origin=None,
    direction=None,
    start_mm=0.0,
    end_mm=10.0,
    through_all=False,
    boolean_op="create",
    target_body_index=0,
    target_body=None,
    body_name=None,
    verify_level="compact",
):
    """Build exact LINE/ARC/CIRCLE section on a plane and extrude (create/unite/subtract) with through_all support."""
    nx_context.require_nx()
    work = session.Parts.Work
    if work is None:
        raise RuntimeError("[CRITICAL] No active WorkPart for extrude_profile.")
    if not segments:
        raise ValueError("[CRITICAL] extrude_profile requires non-empty segments list.")

    bool_key = str(boolean_op or "create").strip().lower()
    pre_bodies = list(work.Bodies)
    tgt_spec = target_body if target_body is not None else target_body_index
    resolved_target = nx_context.resolve_target_body(work, tgt_spec) if bool_key != "create" else None

    p_orig, x_dir, y_dir, p_normal = _resolve_plane(plane)
    if origin is not None:
        p_orig = (float(origin[0]), float(origin[1]), float(origin[2]))
    extrude_vec = _resolve_axis_vec(direction) if direction is not None else p_normal

    curves = []
    for seg in segments:
        stype = str(seg.get("type", "")).strip().upper()
        if stype == "LINE":
            c = work.Curves.CreateLine(
                _pt_on_plane(seg["start"], p_orig, x_dir, y_dir),
                _pt_on_plane(seg["end"], p_orig, x_dir, y_dir),
            )
            curves.append(c)
        elif stype == "ARC":
            if "center" in seg and "radius" in seg and ("start_deg" in seg or "start_rad" in seg):
                c3d = _pt_on_plane(seg["center"], p_orig, x_dir, y_dir)
                r = float(seg["radius"])
                a0 = float(seg["start_rad"]) if "start_rad" in seg else math.radians(float(seg["start_deg"]))
                a1 = float(seg["end_rad"]) if "end_rad" in seg else math.radians(float(seg["end_deg"]))
                if a1 <= a0:
                    a1 += 2.0 * math.pi
                c = work.Curves.CreateArc(
                    c3d,
                    NXOpen.Vector3d(x_dir[0], x_dir[1], x_dir[2]),
                    NXOpen.Vector3d(y_dir[0], y_dir[1], y_dir[2]),
                    r,
                    a0,
                    a1,
                )
            elif "p1" in seg and "p2" in seg and "p3" in seg:
                c, _ = work.Curves.CreateArc(
                    _pt_on_plane(seg["p1"], p_orig, x_dir, y_dir),
                    _pt_on_plane(seg["p2"], p_orig, x_dir, y_dir),
                    _pt_on_plane(seg["p3"], p_orig, x_dir, y_dir),
                    False,
                )
            else:
                raise ValueError(f"[CRITICAL] ARC segment must specify either (center,radius,start_deg,end_deg) or (p1,p2,p3): {seg}")
            curves.append(c)
        elif stype == "CIRCLE":
            c3d = _pt_on_plane(seg["center"], p_orig, x_dir, y_dir)
            c = work.Curves.CreateArc(
                c3d,
                NXOpen.Vector3d(x_dir[0], x_dir[1], x_dir[2]),
                NXOpen.Vector3d(y_dir[0], y_dir[1], y_dir[2]),
                float(seg["radius"]),
                0.0,
                2.0 * math.pi,
            )
            curves.append(c)
        else:
            raise ValueError(f"[CRITICAL] Unsupported segment type '{stype}'. Expected LINE, ARC, CIRCLE.")

    eff_start = float(start_mm)
    eff_end = float(end_mm)
    if through_all:
        if target_body is None:
            raise ValueError("[CRITICAL] through_all=True requires boolean_op != 'create' with a valid target_body_index.")
        bb = [float(x) for x in uf.ModlGeneral.AskBoundingBox(target_body.Tag)]
        projs = []
        for cx in (bb[0], bb[3]):
            for cy in (bb[1], bb[4]):
                for cz in (bb[2], bb[5]):
                    dx, dy, dz = cx - p_orig[0], cy - p_orig[1], cz - p_orig[2]
                    projs.append(dx * extrude_vec[0] + dy * extrude_vec[1] + dz * extrude_vec[2])
        eff_start = min(projs) - 2.0
        eff_end = max(projs) + 2.0

    pre_tags = {b.Tag for b in work.Bodies}
    section = work.Sections.CreateSection(0.001, 0.001, 0.5)
    eb = work.Features.CreateExtrudeBuilder(None)
    try:
        section.AllowSelfIntersection(False)
        rule = work.ScRuleFactory.CreateRuleCurveDumb(curves)
        first_pt = getattr(curves[0], "StartPoint", None) or NXOpen.Point3d(*p_orig)
        section.AddToSection([rule], curves[0], None, None, first_pt, NXOpen.Section.Mode.Create, False)
        eb.Section = section
        eb.Direction = work.Directions.CreateDirection(
            NXOpen.Point3d(*p_orig),
            NXOpen.Vector3d(*extrude_vec),
            NXOpen.SmartObject.UpdateOption.WithinModeling,
        )
        eb.Limits.StartExtend.Value.RightHandSide = str(eff_start)
        eb.Limits.EndExtend.Value.RightHandSide = str(eff_end)
        eb.BooleanOperation.Type = NXOpen.GeometricUtilities.BooleanOperation.BooleanType.Create
        eb.Commit()
    finally:
        eb.Destroy()
        section.Destroy()

    new_bodies = [b for b in work.Bodies if b.Tag not in pre_tags]
    if not new_bodies:
        raise RuntimeError("[CRITICAL] ExtrudeBuilder committed without producing a solid/sheet body.")

    focus_body = new_bodies[0]
    if bool_key != "create":
        _apply_boolean_bodies(work, resolved_target, new_bodies, bool_key)
        focus_body = resolved_target if any(b.Tag == resolved_target.Tag for b in work.Bodies) else None
    nx_context.tag_created_body(focus_body, body_name)

    result = _verify_work_bodies(session, uf, work, focus_body=focus_body, verify_level=verify_level)
    result["curve_count"] = len(curves)
    result["extrude_limits_mm"] = [round(eff_start, 4), round(eff_end, 4)]
    result["boolean_op"] = bool_key
    return result


def _expand_hole_centers(points=None, grid=None, bolt_circle=None, axis_vec=(0.0, 0.0, 1.0)):
    centers = []
    if points:
        for pt in points:
            if len(pt) != 3:
                raise ValueError(f"[CRITICAL] Each hole point must be [x, y, z], got: {pt}")
            centers.append((float(pt[0]), float(pt[1]), float(pt[2])))

    if grid:
        orig = grid.get("origin", (0.0, 0.0, 0.0))
        nx_cnt = max(1, int(grid.get("nx", 1)))
        ny_cnt = max(1, int(grid.get("ny", 1)))
        dx = float(grid.get("dx", 0.0))
        dy = float(grid.get("dy", 0.0))
        ux = _resolve_axis_vec(grid.get("u_axis", "X"))
        vy = _resolve_axis_vec(grid.get("v_axis", "Y"))
        for ix in range(nx_cnt):
            for iy in range(ny_cnt):
                centers.append((
                    float(orig[0]) + ix * dx * ux[0] + iy * dy * vy[0],
                    float(orig[1]) + ix * dx * ux[1] + iy * dy * vy[1],
                    float(orig[2]) + ix * dx * ux[2] + iy * dy * vy[2],
                ))

    if bolt_circle:
        c = bolt_circle.get("center", (0.0, 0.0, 0.0))
        r = 0.5 * float(bolt_circle["pcd_diameter"])
        cnt = int(bolt_circle["count"])
        if r <= 0.0 or cnt < 1:
            raise ValueError(f"[CRITICAL] bolt_circle requires positive pcd_diameter and count>=1: {bolt_circle}")
        start_deg = float(bolt_circle.get("start_deg", 0.0))
        plane_spec = bolt_circle.get("plane")
        if plane_spec is None:
            # Default plane orthogonal to axis_vec
            _, xd, yd, _ = _resolve_plane({"origin": c, "normal": axis_vec})
        else:
            _, xd, yd, _ = _resolve_plane(plane_spec)
        for k in range(cnt):
            ang = math.radians(start_deg + (360.0 * k) / cnt)
            ca, sa = math.cos(ang), math.sin(ang)
            centers.append((
                float(c[0]) + r * (ca * xd[0] + sa * yd[0]),
                float(c[1]) + r * (ca * xd[1] + sa * yd[1]),
                float(c[2]) + r * (ca * xd[2] + sa * yd[2]),
            ))

    if not centers:
        raise ValueError("[CRITICAL] drill_holes requires at least one center via points, grid, or bolt_circle.")
    return centers


def drill_holes(
    session,
    uf,
    diameter,
    points=None,
    grid=None,
    bolt_circle=None,
    axis="-Z",
    depth=0.0,
    through_all=False,
    counterbore=None,
    target_body_index=0,
    target_body=None,
    verify_level="compact",
):
    """Batch-drill through/blind/counterbored holes from points, rectangular grid, or bolt-circle PCD."""
    nx_context.require_nx()
    work = session.Parts.Work
    if work is None:
        raise RuntimeError("[CRITICAL] No active WorkPart for drill_holes.")
    tgt_spec = target_body if target_body is not None else target_body_index
    resolved_target = nx_context.resolve_target_body(work, tgt_spec)
    hole_d = float(diameter)
    if hole_d <= 0.0:
        raise ValueError(f"[CRITICAL] Hole diameter must be > 0, got {hole_d}")

    drill_vec = _resolve_axis_vec(axis)
    centers = _expand_hole_centers(points=points, grid=grid, bolt_circle=bolt_circle, axis_vec=drill_vec)

    bb = [float(x) for x in uf.ModlGeneral.AskBoundingBox(resolved_target.Tag)]
    is_through = bool(through_all) or float(depth or 0.0) <= 0.0

    cb_diam = None
    cb_depth = None
    if counterbore:
        cb_diam = float(counterbore["diameter"])
        cb_depth = float(counterbore["depth"])
        if cb_diam <= hole_d or cb_depth <= 0.0:
            raise ValueError(f"[CRITICAL] counterbore requires diameter>{hole_d} and depth>0, got {counterbore}")

    tool_bodies = []
    for pt in centers:
        if is_through:
            projs = []
            for cx in (bb[0], bb[3]):
                for cy in (bb[1], bb[4]):
                    for cz in (bb[2], bb[5]):
                        projs.append(
                            (cx - pt[0]) * drill_vec[0]
                            + (cy - pt[1]) * drill_vec[1]
                            + (cz - pt[2]) * drill_vec[2]
                        )
            s_off = min(projs) - 2.0
            e_off = max(projs) + 2.0
            c_orig = _offset_point(pt, drill_vec, s_off)
            c_len = e_off - s_off
        else:
            c_orig = _offset_point(pt, drill_vec, -1.0)
            c_len = float(depth) + 1.0
        tool_bodies.append(_create_cylinder_body(work, c_orig, drill_vec, hole_d, c_len))

        if cb_diam is not None:
            cb_orig = _offset_point(pt, drill_vec, -1.0)
            tool_bodies.append(_create_cylinder_body(work, cb_orig, drill_vec, cb_diam, cb_depth + 1.0))

    _apply_boolean_bodies(work, resolved_target, tool_bodies, "subtract")
    focus_body = resolved_target if any(b.Tag == resolved_target.Tag for b in work.Bodies) else None
    result = _verify_work_bodies(session, uf, work, focus_body=focus_body, verify_level=verify_level)
    result["hole_count"] = len(centers)
    result["hole_centers"] = [[round(c[0], 4), round(c[1], 4), round(c[2], 4)] for c in centers]
    result["through_all"] = is_through
    return result


def _select_body_edges(uf, body, edge_selector="all_edges", bbox_region=None, radius_range=None, tol=0.05):
    """Select edges semantically on a solid body without brittle internal tag guessing."""
    all_edges = list(body.GetEdges())
    if not all_edges:
        raise RuntimeError("[CRITICAL] Target body has zero edges.")
    body_bb = [float(x) for x in uf.ModlGeneral.AskBoundingBox(body.Tag)]
    sel = str(edge_selector or "all_edges").strip().lower()

    circ_enum = getattr(NXOpen.Edge.EdgeType, "Circular", None)
    lin_enum = getattr(NXOpen.Edge.EdgeType, "Linear", None)

    chosen = []
    for edge in all_edges:
        etype = edge.SolidEdgeType
        v1, v2 = edge.GetVertices()
        z1, z2 = float(v1.Z), float(v2.Z)

        if sel == "all_edges":
            keep = True
        elif sel == "all_top_edges":
            keep = abs(z1 - body_bb[5]) <= tol and abs(z2 - body_bb[5]) <= tol
        elif sel == "all_bottom_edges":
            keep = abs(z1 - body_bb[2]) <= tol and abs(z2 - body_bb[2]) <= tol
        elif sel == "vertical_edges":
            is_lin = (lin_enum is None) or (etype == lin_enum)
            horiz = math.hypot(float(v2.X - v1.X), float(v2.Y - v1.Y))
            dz = abs(z2 - z1)
            keep = is_lin and horiz <= tol and dz > tol
        elif sel == "circular_edges":
            keep = circ_enum is not None and etype == circ_enum
        elif sel == "bbox_edges":
            if not bbox_region or len(bbox_region) != 6:
                raise ValueError("[CRITICAL] edge_selector='bbox_edges' requires bbox_region=[xmin,ymin,zmin,xmax,ymax,zmax].")
            ebb = [float(x) for x in uf.ModlGeneral.AskBoundingBox(edge.Tag)]
            reg = [float(x) for x in bbox_region]
            keep = nx_context.boxes_intersect(ebb, reg)
        else:
            raise ValueError(
                f"[CRITICAL] Unknown edge_selector '{edge_selector}'. "
                "Valid: all_edges, all_top_edges, all_bottom_edges, vertical_edges, circular_edges, bbox_edges."
            )

        if keep and radius_range is not None:
            r_min, r_max = float(radius_range[0]), float(radius_range[1])
            edge_r = None
            if hasattr(edge, "GetFaces"):
                for fc in edge.GetFaces():
                    fdata = uf.Modeling.AskFaceData(fc.Tag)
                    if fdata[0] in (16, 17, 19):
                        edge_r = float(fdata[4])
                        break
            if edge_r is None and circ_enum is not None and etype == circ_enum:
                edge_r = edge.GetLength() / (2.0 * math.pi)
            if edge_r is None or not (r_min - 1e-4 <= edge_r <= r_max + 1e-4):
                keep = False

        if keep:
            chosen.append(edge)

    if not chosen:
        raise ValueError(
            f"[CRITICAL] edge_selector='{edge_selector}' matched 0 edges on target body "
            f"(total body edges={len(all_edges)}, bbox={body_bb})."
        )
    return chosen


def modify_features(
    session,
    uf,
    action,
    body_index=0,
    edge_selector="all_top_edges",
    value_mm=None,
    distance2_mm=None,
    bbox_region=None,
    radius_range=None,
    expressions=None,
    boolean_op="unite",
    target_body_index=0,
    target_body=None,
    tool_body_indices=None,
    tool_bodies=None,
    body_name=None,
    verify_level="compact",
):
    """Semantic modification block: edge_chamfer, edge_blend, edit_expressions (with DoUpdate), or multi-body boolean."""
    nx_context.require_nx()
    work = session.Parts.Work
    if work is None:
        raise RuntimeError("[CRITICAL] No active WorkPart for modify_features.")

    act = str(action).strip().lower()
    if act == "edit_expressions":
        if not expressions or not isinstance(expressions, dict):
            raise ValueError("[CRITICAL] action='edit_expressions' requires non-empty expressions dict {name: value}.")
        expr_map = {e.Name: e for e in work.Expressions}
        changes = {}
        for k, new_val in expressions.items():
            if k not in expr_map:
                raise KeyError(f"[CRITICAL] Expression '{k}' not found in WorkPart '{work.Leaf}'.")
            e = expr_map[k]
            try:
                old_v = float(e.Value)
            except Exception:
                old_v = e.RightHandSide
            old_rhs = e.RightHandSide
            e.RightHandSide = str(new_val)
            changes[k] = {"old_value": old_v, "old_rhs": old_rhs, "new_rhs": str(new_val)}

        mark_id = session.GetNewestUndoMark(NXOpen.Session.MarkVisibility.Visible)
        n_errs = int(session.UpdateManager.DoUpdate(mark_id))
        if n_errs > 0:
            raise RuntimeError(f"[CRITICAL] UpdateManager.DoUpdate reported {n_errs} error(s) after editing expressions.")

        for k in changes:
            e = expr_map[k]
            try:
                changes[k]["new_value"] = float(e.Value)
            except Exception:
                changes[k]["new_value"] = e.RightHandSide

        res = _verify_work_bodies(session, uf, work, verify_level=verify_level)
        res["action"] = act
        res["expression_changes"] = changes
        return res

    bodies = list(work.Bodies)
    if act in ("edge_chamfer", "edge_blend"):
        if value_mm is None or float(value_mm) <= 0.0:
            raise ValueError(f"[CRITICAL] action='{act}' requires positive value_mm.")
        tgt_spec = target_body if target_body is not None else body_index
        body = nx_context.resolve_target_body(work, tgt_spec)
        edges = _select_body_edges(
            uf, body, edge_selector=edge_selector, bbox_region=bbox_region, radius_range=radius_range
        )
        sc = work.ScCollectors.CreateCollector()
        try:
            rule = work.ScRuleFactory.CreateRuleEdgeDumb(edges)
            sc.ReplaceRules([rule], False)
            if act == "edge_blend":
                fb = work.Features.CreateEdgeBlendBuilder(None)
                try:
                    fb.Tolerance = 0.01
                    fb.AddChainset(sc, str(float(value_mm)))
                    fb.Commit()
                finally:
                    fb.Destroy()
            else:
                cb = work.Features.CreateChamferBuilder(None)
                try:
                    if distance2_mm is not None and float(distance2_mm) > 0.0:
                        cb.Option = NXOpen.Features.ChamferBuilder.ChamferOption.TwoOffsets
                        cb.FirstOffset = str(float(value_mm))
                        cb.SecondOffset = str(float(distance2_mm))
                    else:
                        cb.Option = NXOpen.Features.ChamferBuilder.ChamferOption.SymmetricOffsets
                        cb.FirstOffset = str(float(value_mm))
                        cb.SecondOffset = str(float(value_mm))
                    cb.SmartCollector = sc
                    cb.Commit()
                finally:
                    cb.Destroy()
        finally:
            sc.Destroy()

        nx_context.tag_created_body(body, body_name)
        res = _verify_work_bodies(session, uf, work, focus_body=body, verify_level=verify_level)
        res["action"] = act
        res["edge_selector"] = edge_selector
        res["selected_edge_count"] = len(edges)
        return res

    if act == "boolean":
        tools_spec = tool_bodies if tool_bodies is not None else tool_body_indices
        if not tools_spec:
            raise ValueError("[CRITICAL] action='boolean' requires non-empty tool_bodies / tool_body_indices list.")
        tgt_spec = target_body if target_body is not None else target_body_index
        target = nx_context.resolve_target_body(work, tgt_spec)
        tools = [b for b in nx_context.resolve_target_bodies(work, tools_spec) if b.Tag != target.Tag]
        if not tools:
            raise ValueError("[CRITICAL] Tool bodies must differ from target body.")
        _apply_boolean_bodies(work, target, tools, boolean_op)
        focus = target if any(b.Tag == target.Tag for b in work.Bodies) else None
        nx_context.tag_created_body(focus, body_name)
        res = _verify_work_bodies(session, uf, work, focus_body=focus, verify_level=verify_level)
        res["action"] = act
        res["boolean_op"] = boolean_op
        return res

    raise ValueError(
        f"[CRITICAL] Unsupported modify_features action '{action}'. Valid: edge_chamfer, edge_blend, edit_expressions, boolean."
    )


def _rodrigues_matrix(axis_vec, deg):
    """3x3 right-handed rotation matrix rotating around unit axis_vec by deg degrees."""
    ux, uy, uz = axis_vec
    rad = math.radians(float(deg))
    c = math.cos(rad)
    s = math.sin(rad)
    t = 1.0 - c
    return [
        [t * ux * ux + c, t * ux * uy - s * uz, t * ux * uz + s * uy],
        [t * ux * uy + s * uz, t * uy * uy + c, t * uy * uz - s * ux],
        [t * ux * uz - s * uy, t * uy * uz + s * ux, t * uz * uz + c],
    ]


def _mat3_mul(a, b):
    return [
        [sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)]
        for i in range(3)
    ]


def _mat3_vec(m, v):
    return (
        m[0][0] * v[0] + m[0][1] * v[1] + m[0][2] * v[2],
        m[1][0] * v[0] + m[1][1] * v[1] + m[1][2] * v[2],
        m[2][0] * v[0] + m[2][1] * v[1] + m[2][2] * v[2],
    )


def _euler_to_mat3(rx_deg=0.0, ry_deg=0.0, rz_deg=0.0):
    rx = _rodrigues_matrix((1.0, 0.0, 0.0), rx_deg)
    ry = _rodrigues_matrix((0.0, 1.0, 0.0), ry_deg)
    rz = _rodrigues_matrix((0.0, 0.0, 1.0), rz_deg)
    return _mat3_mul(rz, _mat3_mul(ry, rx))


def _to_nx_matrix(m):
    """Store 3x3 basis columns into NXOpen.Matrix3x3 (Xx..Xz is column 0 / X-axis in NX)."""
    nxm = NXOpen.Matrix3x3()
    nxm.Xx, nxm.Xy, nxm.Xz = float(m[0][0]), float(m[1][0]), float(m[2][0])
    nxm.Yx, nxm.Yy, nxm.Yz = float(m[0][1]), float(m[1][1]), float(m[2][1])
    nxm.Zx, nxm.Zy, nxm.Zz = float(m[0][2]), float(m[1][2]), float(m[2][2])
    return nxm


def place_or_move_component(
    session,
    uf,
    mode="move",
    component_name=None,
    part_path=None,
    origin=(0.0, 0.0, 0.0),
    euler_deg=(0.0, 0.0, 0.0),
    reference_set="Entire Part",
    delta_xyz=(0.0, 0.0, 0.0),
    rotate_axis=None,
    rotate_deg=0.0,
    rotate_pivot=None,
    check_clearance_with=None,
):
    """Add a part to Work assembly OR translate/rotate an existing component around an arbitrary pivot, with optional clearance check."""
    nx_context.require_nx()
    mode_key = str(mode).strip().lower()

    if mode_key == "add":
        work = session.Parts.Work
        if work is None:
            raise RuntimeError("[CRITICAL] No active WorkPart assembly for mode='add'.")
        if not part_path or not component_name:
            raise ValueError("[CRITICAL] mode='add' requires part_path and component_name.")
        rx, ry, rz = (float(euler_deg[0]), float(euler_deg[1]), float(euler_deg[2])) if euler_deg else (0.0, 0.0, 0.0)
        mat = _euler_to_mat3(rx, ry, rz)
        nxm = _to_nx_matrix(mat)
        pt = NXOpen.Point3d(float(origin[0]), float(origin[1]), float(origin[2]))
        comp, ls = work.ComponentAssembly.AddComponent(part_path, reference_set, component_name, pt, nxm, -1)
        if ls is not None and hasattr(ls, "Dispose"):
            ls.Dispose()
        occ_path = component_name
        root_comp, _ = nx_context.get_assembly_root(session)
        if root_comp is not None:
            matches = [n for n in nx_context.walk_occurrences(root_comp, max_depth=32) if n[0].Tag == comp.Tag]
            if matches:
                occ_path = matches[0][1]

    elif mode_key == "move":
        if not component_name:
            raise ValueError("[CRITICAL] mode='move' requires component_name or occurrence_path.")
        comp, occ_path, _ = nx_context.resolve_component_by_query(session, component_name)
        direct_owner = comp.DirectOwner
        if direct_owner is None:
            raise RuntimeError(f"[CRITICAL] Component '{occ_path}' has no DirectOwner assembly (cannot move root part).")
        owner_part = direct_owner.OwningPart

        # Express rotation around rotate_pivot (defaults to component's current position)
        comp_pos, _ = comp.GetPosition()
        pivot = (
            (float(rotate_pivot[0]), float(rotate_pivot[1]), float(rotate_pivot[2]))
            if rotate_pivot is not None
            else (float(comp_pos.X), float(comp_pos.Y), float(comp_pos.Z))
        )

        if rotate_axis is not None and abs(float(rotate_deg or 0.0)) > 1e-9:
            u = _resolve_axis_vec(rotate_axis)
            r_mat = _rodrigues_matrix(u, float(rotate_deg))
        else:
            r_mat = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]

        # Pivot formula: p_new = pivot + R * (p_old - pivot) + delta = R * p_old + (pivot - R * pivot + delta)
        r_piv = _mat3_vec(r_mat, pivot)
        dx, dy, dz = float(delta_xyz[0]), float(delta_xyz[1]), float(delta_xyz[2])
        trans = NXOpen.Vector3d(
            pivot[0] - r_piv[0] + dx,
            pivot[1] - r_piv[1] + dy,
            pivot[2] - r_piv[2] + dz,
        )
        nxm = _to_nx_matrix(r_mat)
        owner_part.ComponentAssembly.MoveComponent(comp, trans, nxm)
    else:
        raise ValueError(f"[CRITICAL] Unsupported mode '{mode}'. Valid: add, move.")

    new_pos, _ = comp.GetPosition()
    out = {
        "mode": mode_key,
        "occurrence_path": occ_path,
        "name": comp.Name,
        "new_position": [round(float(new_pos.X), 4), round(float(new_pos.Y), 4), round(float(new_pos.Z), 4)],
    }

    if check_clearance_with:
        insp = nx_read_tools.inspect_geometry(
            session,
            uf,
            component_name=occ_path,
            target_component_name=check_clearance_with,
            include_faces=False,
        )
        out["clearance_check"] = {
            "target": insp["secondary"]["target"],
            "clearance": insp["clearance"],
            "clearance_stats": insp["clearance_stats"],
        }
    return out
