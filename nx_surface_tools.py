"""High-density freeform surface, sewing, thickening, shelling, draft, and mirror operations for NXMCP."""
import math

import nx_building_blocks
import nx_context
import nx_read_tools

try:
    import NXOpen
    import NXOpen.Features
    import NXOpen.GeometricUtilities
    import NXOpen.UF
except ImportError:
    NXOpen = None


def _resolve_body_by_index(work, body_index=0):
    bodies = list(work.Bodies)
    if not bodies:
        raise RuntimeError(f"[CRITICAL] Part '{work.Leaf}' contains zero bodies.")
    idx = int(body_index)
    if idx < 0 or idx >= len(bodies):
        raise IndexError(f"[CRITICAL] body_index {idx} out of range [0, {len(bodies) - 1}] in '{work.Leaf}'.")
    return bodies[idx]


def _resolve_bodies_by_indices(work, body_indices=None):
    bodies = list(work.Bodies)
    if not bodies:
        raise RuntimeError(f"[CRITICAL] Part '{work.Leaf}' contains zero bodies.")
    if body_indices is None:
        return bodies
    out = []
    for raw_i in body_indices:
        idx = int(raw_i)
        if idx < 0 or idx >= len(bodies):
            raise IndexError(f"[CRITICAL] body_index {idx} out of range [0, {len(bodies) - 1}] in '{work.Leaf}'.")
        out.append(bodies[idx])
    if not out:
        raise ValueError("[CRITICAL] body_indices cannot be empty.")
    return out


def _select_body_faces(uf, body, face_selector):
    """Select faces on a body semantically or by explicit index list. Fails loudly if empty."""
    faces = list(body.GetFaces())
    if not faces:
        raise RuntimeError("[CRITICAL] Target body contains zero faces.")

    if isinstance(face_selector, (list, tuple)):
        if not face_selector:
            raise ValueError("[CRITICAL] face_selector index list cannot be empty.")
        picked = []
        for raw_idx in face_selector:
            idx = int(raw_idx)
            if idx < 0 or idx >= len(faces):
                raise IndexError(f"[CRITICAL] face index {idx} out of range [0, {len(faces) - 1}].")
            picked.append(faces[idx])
        return picked

    sel = str(face_selector or "all").strip().lower()
    if sel == "all":
        return faces

    infos = []
    for idx, fc in enumerate(faces):
        ftag = fc.Tag
        fdata = uf.Modeling.AskFaceData(ftag)
        ftype = int(fdata[0])
        uv = uf.Modeling.AskFaceUvMinmax(ftag)
        uv_mid = [(float(uv[0]) + float(uv[1])) * 0.5, (float(uv[2]) + float(uv[3])) * 0.5]
        pr = uf.Modeling.AskFaceProps(ftag, uv_mid)
        bbox = [float(x) for x in uf.ModlGeneral.AskBoundingBox(ftag)]
        area_approx = max(
            (bbox[3] - bbox[0]) * (bbox[4] - bbox[1]),
            (bbox[3] - bbox[0]) * (bbox[5] - bbox[2]),
            (bbox[4] - bbox[1]) * (bbox[5] - bbox[2]),
        )
        infos.append({
            "face": fc,
            "idx": idx,
            "ftype": ftype,
            "center": [float(pr[0][0]), float(pr[0][1]), float(pr[0][2])],
            "normal": [float(pr[5][0]), float(pr[5][1]), float(pr[5][2])],
            "area_approx": area_approx,
        })

    if sel == "planar":
        picked = [x["face"] for x in infos if x["ftype"] == 22]
    elif sel == "bsurface":
        picked = [x["face"] for x in infos if x["ftype"] == 43]
    elif sel == "top_planar":
        up = [x for x in infos if x["ftype"] == 22 and x["normal"][2] > 0.99]
        if up:
            max_z = max(x["center"][2] for x in up)
            picked = [x["face"] for x in up if abs(x["center"][2] - max_z) <= 1e-3]
        else:
            picked = []
    elif sel == "bottom_planar":
        dn = [x for x in infos if x["ftype"] == 22 and x["normal"][2] < -0.99]
        if dn:
            min_z = min(x["center"][2] for x in dn)
            picked = [x["face"] for x in dn if abs(x["center"][2] - min_z) <= 1e-3]
        else:
            picked = []
    elif sel == "vertical_planar":
        picked = [x["face"] for x in infos if x["ftype"] == 22 and abs(x["normal"][2]) <= 0.05]
    elif sel == "side_walls":
        picked = [x["face"] for x in infos if abs(x["normal"][2]) < 0.7]
    elif sel == "largest_planar":
        planars = [x for x in infos if x["ftype"] == 22]
        if planars:
            planars.sort(key=lambda x: x["area_approx"], reverse=True)
            picked = [planars[0]["face"]]
        else:
            picked = []
    else:
        raise ValueError(
            f"[CRITICAL] Unknown face_selector '{face_selector}'. "
            "Valid: all, planar, bsurface, top_planar, bottom_planar, vertical_planar, side_walls, largest_planar, or [idx...]."
        )

    if not picked:
        raise RuntimeError(f"[CRITICAL] face_selector '{face_selector}' matched zero faces on target body.")
    return picked


def _orthonormal_basis(normal_vec):
    """Build deterministic unit (vx, vy, vz) right-handed basis given normal axis."""
    vz = nx_building_blocks._resolve_axis_vec(normal_vec)
    ref = (1.0, 0.0, 0.0) if abs(vz[0]) < 0.9 else (0.0, 1.0, 0.0)
    # vx = normalize(ref x vz)
    cx = ref[1] * vz[2] - ref[2] * vz[1]
    cy = ref[2] * vz[0] - ref[0] * vz[2]
    cz = ref[0] * vz[1] - ref[1] * vz[0]
    n_c = math.sqrt(cx * cx + cy * cy + cz * cz)
    vx = (cx / n_c, cy / n_c, cz / n_c)
    vy = (
        vz[1] * vx[2] - vz[2] * vx[1],
        vz[2] * vx[0] - vz[0] * vx[2],
        vz[0] * vx[1] - vz[1] * vx[0],
    )
    return (
        NXOpen.Vector3d(vx[0], vx[1], vx[2]),
        NXOpen.Vector3d(vy[0], vy[1], vy[2]),
        vx,
        vy,
    )


def _create_profile_curves(work, spec):
    """Create wire curves directly from a parametric section/guide dictionary."""
    if not isinstance(spec, dict) or "type" not in spec:
        raise ValueError(f"[CRITICAL] Curve section spec must be a dict with 'type', got: {spec}")
    ctype = str(spec["type"]).strip().lower()

    if ctype in ("circle", "arc"):
        center = spec.get("center", [0.0, 0.0, 0.0])
        if len(center) != 3:
            raise ValueError(f"[CRITICAL] '{ctype}' requires 3D 'center', got: {center}")
        radius = float(spec.get("radius", 0.0))
        if radius <= 0.0:
            raise ValueError(f"[CRITICAL] '{ctype}' radius must be > 0, got: {radius}")
        nx_vx, nx_vy, vx, _ = _orthonormal_basis(spec.get("normal", "Z"))
        c_pt = NXOpen.Point3d(float(center[0]), float(center[1]), float(center[2]))
        if ctype == "circle":
            start_rad = 0.0
            end_rad = 2.0 * math.pi
        else:
            start_rad = math.radians(float(spec.get("start_deg", 0.0)))
            end_rad = math.radians(float(spec.get("end_deg", 180.0)))
            if abs(end_rad - start_rad) <= 1e-9:
                raise ValueError("[CRITICAL] arc end_deg must differ from start_deg.")
        arc = work.Curves.CreateArc(c_pt, nx_vx, nx_vy, radius, start_rad, end_rad)
        anchor = NXOpen.Point3d(
            float(center[0]) + vx[0] * radius * math.cos(start_rad),
            float(center[1]) + vx[1] * radius * math.cos(start_rad),
            float(center[2]) + vx[2] * radius * math.cos(start_rad),
        )
        return [arc], anchor

    if ctype == "line":
        p1 = spec["start"]
        p2 = spec["end"]
        ln = work.Curves.CreateLine(
            NXOpen.Point3d(float(p1[0]), float(p1[1]), float(p1[2])),
            NXOpen.Point3d(float(p2[0]), float(p2[1]), float(p2[2])),
        )
        return [ln], NXOpen.Point3d(float(p1[0]), float(p1[1]), float(p1[2]))

    if ctype == "rect":
        origin = spec.get("origin", [0.0, 0.0, 0.0])
        w = float(spec["width"])
        h = float(spec["height"])
        if w <= 0.0 or h <= 0.0:
            raise ValueError(f"[CRITICAL] rect width/height must be > 0, got {w} x {h}")
        plane = str(spec.get("plane", "XY")).strip().upper()
        ox, oy, oz = float(origin[0]), float(origin[1]), float(origin[2])
        if plane == "XY":
            pts = [[ox, oy, oz], [ox + w, oy, oz], [ox + w, oy + h, oz], [ox, oy + h, oz]]
        elif plane == "XZ":
            pts = [[ox, oy, oz], [ox + w, oy, oz], [ox + w, oy, oz + h], [ox, oy, oz + h]]
        elif plane == "YZ":
            pts = [[ox, oy, oz], [ox, oy + w, oz], [ox, oy + w, oz + h], [ox, oy, oz + h]]
        else:
            raise ValueError(f"[CRITICAL] rect plane must be XY, XZ, or YZ, got: {plane}")
        lines = []
        for i in range(4):
            a = pts[i]
            b = pts[(i + 1) % 4]
            lines.append(work.Curves.CreateLine(NXOpen.Point3d(*a), NXOpen.Point3d(*b)))
        return lines, NXOpen.Point3d(*pts[0])

    if ctype == "polyline":
        pts = spec.get("points", [])
        if len(pts) < 2:
            raise ValueError("[CRITICAL] polyline requires at least 2 points.")
        closed = bool(spec.get("closed", False))
        lines = []
        limit = len(pts) if closed else len(pts) - 1
        for i in range(limit):
            a = pts[i]
            b = pts[(i + 1) % len(pts)]
            lines.append(
                work.Curves.CreateLine(
                    NXOpen.Point3d(float(a[0]), float(a[1]), float(a[2])),
                    NXOpen.Point3d(float(b[0]), float(b[1]), float(b[2])),
                )
            )
        p0 = pts[0]
        return lines, NXOpen.Point3d(float(p0[0]), float(p0[1]), float(p0[2]))

    raise ValueError(
        f"[CRITICAL] Unsupported curve type '{ctype}'. Supported: circle, arc, line, rect, polyline."
    )


def _add_section_from_spec(work, spec, tolerance=0.001):
    curves, anchor = _create_profile_curves(work, spec)
    sec = work.Sections.CreateSection(float(tolerance), float(tolerance), 0.5)
    rule = work.ScRuleFactory.CreateRuleCurveDumb(curves)
    sec.AddToSection(
        [rule],
        curves[0],
        NXOpen.NXObject.Null,
        NXOpen.NXObject.Null,
        anchor,
        NXOpen.Section.Mode.Create,
        False,
    )
    return sec


def _op_through_curves(work, params):
    sections = params.get("sections") or []
    if len(sections) < 2:
        raise ValueError("[CRITICAL] through_curves requires at least 2 sections.")
    pref = str(params.get("body_preference", "solid")).strip().lower()
    if pref not in ("solid", "sheet"):
        raise ValueError(f"[CRITICAL] body_preference must be 'solid' or 'sheet', got: {pref}")
    patch_type = str(params.get("patch_type", "multiple")).strip().lower()
    closed_in_v = bool(params.get("closed_in_v", False))
    tol = float(params.get("tolerance", 0.001))

    before_tags = {b.Tag for b in work.Bodies}
    tc = work.Features.CreateThroughCurvesBuilder(None)
    try:
        for sec_spec in sections:
            tc.SectionsList.Append(_add_section_from_spec(work, sec_spec, tolerance=tol))
        tc.BodyPreference = (
            NXOpen.Features.ThroughCurvesBuilder.BodyPreferenceTypes.Solid
            if pref == "solid"
            else NXOpen.Features.ThroughCurvesBuilder.BodyPreferenceTypes.Sheet
        )
        if patch_type == "single":
            tc.PatchType = NXOpen.Features.ThroughCurvesBuilder.PatchTypes.Single
        elif patch_type == "match_string":
            tc.PatchType = NXOpen.Features.ThroughCurvesBuilder.PatchTypes.MatchString
        else:
            tc.PatchType = NXOpen.Features.ThroughCurvesBuilder.PatchTypes.Multiple
        tc.ClosedInV = closed_in_v
        tc.PositionTolerance = tol
        tc.Commit()
    finally:
        tc.Destroy()

    created = [b for b in work.Bodies if b.Tag not in before_tags]
    if not created:
        raise RuntimeError("[CRITICAL] ThroughCurvesBuilder committed without producing any body.")
    return created[0], f"ThroughCurves ({len(sections)} sections)"


def _op_swept(work, params):
    sections = params.get("sections") or []
    guides = params.get("guides") or []
    if not sections:
        raise ValueError("[CRITICAL] swept requires at least 1 section in 'sections'.")
    if not guides:
        raise ValueError("[CRITICAL] swept requires at least 1 guide curve in 'guides'.")
    tol = float(params.get("tolerance", 0.01))
    sec_loc = str(params.get("section_location", "anywhere")).strip().lower()
    interp = str(params.get("interpolation", "cubic")).strip().lower()

    before_tags = {b.Tag for b in work.Bodies}
    sw = work.Features.CreateSweptBuilder(None)
    try:
        for sec_spec in sections:
            sw.SectionList.Append(_add_section_from_spec(work, sec_spec, tolerance=tol))
        for guide_spec in guides:
            sw.GuideList.Append(_add_section_from_spec(work, guide_spec, tolerance=tol))
        sw.G0Tolerance = tol
        if sec_loc in ("ends", "ends_of_guides"):
            sw.SectionLocation = NXOpen.Features.SweptBuilder.SectionLocationTypes.EndsOfGuides
        else:
            sw.SectionLocation = NXOpen.Features.SweptBuilder.SectionLocationTypes.AnywhereAlongGuides
        if interp == "linear":
            sw.InterpolationOption = NXOpen.Features.SweptBuilder.InterpolationOptions.Linear
        elif interp == "blend":
            sw.InterpolationOption = NXOpen.Features.SweptBuilder.InterpolationOptions.Blend
        else:
            sw.InterpolationOption = NXOpen.Features.SweptBuilder.InterpolationOptions.Cubic
        sw.Commit()
    finally:
        sw.Destroy()

    created = [b for b in work.Bodies if b.Tag not in before_tags]
    if not created:
        raise RuntimeError("[CRITICAL] SweptBuilder committed without producing any body.")
    return created[0], f"Swept ({len(sections)} section(s), {len(guides)} guide(s))"


def _op_offset_surface(uf, work, params):
    body = _resolve_body_by_index(work, params.get("body_index", 0))
    face_selector = params.get("face_selector", "all")
    faces = _select_body_faces(uf, body, face_selector)
    offset_dist = float(params.get("offset_distance", params.get("thickness", 2.0)))
    flip = bool(params.get("flip", False))
    tol = float(params.get("tolerance", 0.01))

    before_tags = {b.Tag for b in work.Bodies}
    ob = work.Features.CreateOffsetSurfaceBuilder(None)
    try:
        coll = work.ScCollectors.CreateCollector()
        coll.ReplaceRules([work.ScRuleFactory.CreateRuleFaceDumb(faces)], False)
        fset = work.FaceSetOffsets.CreateFaceSet(str(offset_dist), coll, flip, 0)
        ob.AddFaceSets([fset])
        ob.Tolerance = tol
        ob.Commit()
    finally:
        ob.Destroy()

    created = [b for b in work.Bodies if b.Tag not in before_tags]
    if not created:
        raise RuntimeError("[CRITICAL] OffsetSurfaceBuilder committed without producing any offset sheet body.")
    return created[0], f"OffsetSurface ({len(faces)} faces by {offset_dist} mm)"


def _op_sew(work, params):
    body_indices = params.get("body_indices")
    bodies = _resolve_bodies_by_indices(work, body_indices)
    if len(bodies) < 2:
        raise ValueError(f"[CRITICAL] sew requires at least 2 target/tool bodies, got {len(bodies)}.")
    target_body = bodies[0]
    tool_bodies = bodies[1:]

    sew_type = str(params.get("sew_type", "solid")).strip().lower()
    tol = float(params.get("tolerance", 0.0254))
    expect_solid = bool(params.get("expect_solid", sew_type == "solid"))
    keep_target = bool(params.get("keep_target", False))
    keep_tool = bool(params.get("keep_tool", False))

    sb = work.Features.CreateSewBuilder(None)
    unsewn_count = 0
    try:
        # Sheet-body sewing mode uses TargetBodiesCollector + ToolBodiesCollector;
        # BodyPreference.Solid promotes watertight sewn sheets into a Solid body.
        sb.Type = NXOpen.Features.SewBuilder.Types.Sheet
        sb.BodyPreference = (
            NXOpen.Features.SewBuilder.BodyPreferenceTypes.Solid
            if sew_type == "solid" or expect_solid
            else NXOpen.Features.SewBuilder.BodyPreferenceTypes.Sheet
        )
        sb.Tolerance = tol
        sb.KeepTarget = keep_target
        sb.KeepTool = keep_tool

        sb.TargetBodiesCollector.ReplaceRules([work.ScRuleFactory.CreateRuleBodyDumb([target_body])], False)
        sb.ToolBodiesCollector.ReplaceRules([work.ScRuleFactory.CreateRuleBodyDumb(tool_bodies)], False)
        sb.Commit()
        unsewn = sb.GetUnsewnBodies()
        unsewn_count = len(unsewn) if unsewn is not None else 0
    finally:
        sb.Destroy()

    # After Sew without KeepTarget, target_body remains the sewn body in work.Bodies
    result_body = target_body if target_body in list(work.Bodies) else list(work.Bodies)[-1]
    if expect_solid and not result_body.IsSolidBody:
        raise RuntimeError(
            f"[CRITICAL] Sew committed with expect_solid=True but resulted in a Sheet body "
            f"(unsewn_bodies={unsewn_count}). Check gaps with nx_inspect_surface_quality."
        )
    return result_body, f"Sew ({len(bodies)} bodies -> {'Solid' if result_body.IsSolidBody else 'Sheet'}, unsewn={unsewn_count})"


def _op_thicken(uf, work, params):
    body = _resolve_body_by_index(work, params.get("body_index", 0))
    face_selector = params.get("face_selector", "all")
    faces = _select_body_faces(uf, body, face_selector)
    first_off = float(params.get("first_offset", params.get("thickness", 2.0)))
    second_off = float(params.get("second_offset", 0.0))
    reverse = bool(params.get("reverse_direction", False))
    tol = float(params.get("tolerance", 0.01))
    boolean_op = str(params.get("boolean_op", "create")).strip().lower()

    before_tags = {b.Tag for b in work.Bodies}
    tb = work.Features.CreateThickenBuilder(None)
    try:
        tb.FaceCollector.ReplaceRules([work.ScRuleFactory.CreateRuleFaceDumb(faces)], False)
        tb.FirstOffset.RightHandSide = str(first_off)
        tb.SecondOffset.RightHandSide = str(second_off)
        tb.ReverseDirection = reverse
        tb.Tolerance = tol
        if boolean_op == "create":
            tb.BooleanOperation.Type = NXOpen.GeometricUtilities.BooleanOperation.BooleanType.Create
        else:
            op_map = {
                "unite": NXOpen.GeometricUtilities.BooleanOperation.BooleanType.Unite,
                "subtract": NXOpen.GeometricUtilities.BooleanOperation.BooleanType.Subtract,
                "intersect": NXOpen.GeometricUtilities.BooleanOperation.BooleanType.Intersect,
            }
            if boolean_op not in op_map:
                raise ValueError(f"[CRITICAL] Unsupported thicken boolean_op '{boolean_op}'.")
            tb.BooleanOperation.Type = op_map[boolean_op]
            target_idx = int(params.get("target_body_index", 0))
            tb.BooleanOperation.SetTargetBodies([_resolve_body_by_index(work, target_idx)])
        tb.Commit()
    finally:
        tb.Destroy()

    created = [b for b in work.Bodies if b.Tag not in before_tags]
    focus = created[0] if created else list(work.Bodies)[0]
    return focus, f"Thicken ({len(faces)} faces, {first_off}/{second_off} mm)"


def _op_shell(uf, work, params):
    body = _resolve_body_by_index(work, params.get("body_index", 0))
    if not body.IsSolidBody:
        raise RuntimeError("[CRITICAL] shell requires a solid body.")
    thickness = float(params.get("thickness", 2.0))
    if thickness <= 0.0:
        raise ValueError(f"[CRITICAL] shell thickness must be > 0, got: {thickness}")
    # NX ShellBuilder.DefaultThicknessFlip=True hollows inward (preserving outer dims); False expands outward.
    if "flip_direction" in params and params["flip_direction"] is not None:
        flip = bool(params["flip_direction"])
    else:
        flip = bool(params.get("inward", True))
    tol = float(params.get("tolerance", 0.01))
    remove_sel = params.get("remove_faces", "top_planar")

    removed_faces = []
    if remove_sel not in (None, "none", ""):
        removed_faces = _select_body_faces(uf, body, remove_sel)

    sh = work.Features.CreateShellBuilder(None)
    try:
        sh.Body = body
        sh.SetDefaultThickness(str(thickness))
        sh.DefaultThicknessFlip = flip
        sh.Tolerance = tol
        coll = work.ScCollectors.CreateCollector()
        if removed_faces:
            coll.ReplaceRules([work.ScRuleFactory.CreateRuleFaceDumb(removed_faces)], False)
        sh.RemovedFacesCollector = coll
        sh.Commit()
    finally:
        sh.Destroy()

    return body, f"Shell (thickness={thickness} mm, removed={len(removed_faces)} face(s), flip={flip})"


def _op_draft(uf, work, params):
    body = _resolve_body_by_index(work, params.get("body_index", 0))
    if "angle_deg" not in params:
        raise ValueError("[CRITICAL] draft requires 'angle_deg'.")
    angle_deg = float(params["angle_deg"])
    pull_vec = nx_building_blocks._resolve_axis_vec(params.get("pull_direction", "Z"))
    stat_sel = params.get("stationary_face_selector", "bottom_planar")
    face_sel = params.get("face_selector", "vertical_planar")
    method = str(params.get("method", "isocline")).strip().lower()

    stat_faces = _select_body_faces(uf, body, stat_sel)
    draft_faces = _select_body_faces(uf, body, face_sel)

    db = work.Features.CreateDraftBuilder(None)
    try:
        db.TypeOfDraft = NXOpen.Features.DraftBuilder.Type.Face
        db.DraftIsoclineOrTruedraft = (
            NXOpen.Features.DraftBuilder.Method.TrueDraft
            if method == "truedraft"
            else NXOpen.Features.DraftBuilder.Method.Isocline
        )
        db.DraftReferencesMethod = NXOpen.Features.DraftBuilder.DraftReferencesMethods.StationaryFace
        db.Direction = work.Directions.CreateDirection(
            NXOpen.Point3d(0.0, 0.0, 0.0),
            NXOpen.Vector3d(float(pull_vec[0]), float(pull_vec[1]), float(pull_vec[2])),
            NXOpen.SmartObject.UpdateOption.WithinModeling,
        )
        db.DistanceTolerance = float(params.get("distance_tolerance", 0.01))
        db.AngleTolerance = float(params.get("angle_tolerance", 0.5))
        db.StationaryReference.ReplaceRules([work.ScRuleFactory.CreateRuleFaceDumb(stat_faces)], False)

        f_coll = work.ScCollectors.CreateCollector()
        f_coll.ReplaceRules([work.ScRuleFactory.CreateRuleFaceDumb(draft_faces)], False)
        eset = work.CreateExpressionCollectorSet(f_coll, str(angle_deg), "Angle", 0)
        db.FaceSetAngleExpressionList.Append(eset)
        db.Commit()
    finally:
        db.Destroy()

    return body, f"Draft ({len(draft_faces)} faces by {angle_deg} deg)"


def _resolve_mirror_plane(params):
    plane_spec = params.get("plane", "YZ")
    offset = float(params.get("plane_offset", 0.0))
    if isinstance(plane_spec, dict):
        orig = plane_spec.get("origin", [0.0, 0.0, 0.0])
        if len(orig) != 3:
            raise ValueError(f"[CRITICAL] mirror plane origin must have 3 coords, got: {orig}")
        nv = nx_building_blocks._resolve_axis_vec(plane_spec.get("normal", "X"))
        return (
            (float(orig[0]) + nv[0] * offset, float(orig[1]) + nv[1] * offset, float(orig[2]) + nv[2] * offset),
            nv,
        )
    key = str(plane_spec).strip().upper()
    presets = {
        "YZ": ((offset, 0.0, 0.0), (1.0, 0.0, 0.0)),
        "XZ": ((0.0, offset, 0.0), (0.0, 1.0, 0.0)),
        "XY": ((0.0, 0.0, offset), (0.0, 0.0, 1.0)),
    }
    if key not in presets:
        raise ValueError(f"[CRITICAL] Unknown mirror plane '{plane_spec}'. Use XY, XZ, YZ, or {{origin, normal}}.")
    return presets[key]


def _op_mirror_body(work, params):
    body = _resolve_body_by_index(work, params.get("body_index", 0))
    origin, normal = _resolve_mirror_plane(params)
    associative = bool(params.get("associative", True))
    unite = bool(params.get("unite", False))

    before_tags = {b.Tag for b in work.Bodies}
    pt_obj = work.Points.CreatePoint(NXOpen.Point3d(float(origin[0]), float(origin[1]), float(origin[2])))
    dir_obj = work.Directions.CreateDirection(
        NXOpen.Point3d(float(origin[0]), float(origin[1]), float(origin[2])),
        NXOpen.Vector3d(float(normal[0]), float(normal[1]), float(normal[2])),
        NXOpen.SmartObject.UpdateOption.WithinModeling,
    )
    dpb = work.Features.CreateDatumPlaneBuilder(None)
    try:
        dpb.SetPointAndDirection(pt_obj, dir_obj)
        dp_feat = dpb.CommitFeature()
    finally:
        dpb.Destroy()

    mb = work.Features.CreateMirrorBodyBuilder(None)
    try:
        mb.ParentPartType = NXOpen.Features.MirrorBodyBuilder.ParentPart.WorkPart
        mb.Associative = associative
        mb.Plane.Value = dp_feat.DatumPlane
        mb.MirrorBodyCollector.ReplaceRules([work.ScRuleFactory.CreateRuleBodyDumb([body])], False)
        mb.Commit()
    finally:
        mb.Destroy()

    created = [b for b in work.Bodies if b.Tag not in before_tags]
    if not created:
        raise RuntimeError("[CRITICAL] MirrorBodyBuilder committed without producing a mirrored body.")
    mirrored = created[0]
    if unite:
        nx_building_blocks._apply_boolean_bodies(work, body, [mirrored], "unite")
        return body, f"MirrorBody + Unite (origin={origin}, normal={normal})"
    return mirrored, f"MirrorBody (origin={origin}, normal={normal})"


def surface_and_shell_op(
    session,
    uf,
    operation,
    params=None,
):
    """Unified high-density surface modeling, sewing/thickening, shelling, drafting, and body mirroring tool."""
    nx_context.require_nx()
    work = session.Parts.Work
    if work is None:
        raise RuntimeError("[CRITICAL] No active WorkPart for nx_surface_and_shell_op.")

    op = str(operation or "").strip().lower()
    p = dict(params or {})

    if op == "through_curves":
        focus_body, summary = _op_through_curves(work, p)
    elif op == "swept":
        focus_body, summary = _op_swept(work, p)
    elif op == "offset_surface":
        focus_body, summary = _op_offset_surface(uf, work, p)
    elif op == "sew":
        focus_body, summary = _op_sew(work, p)
    elif op == "thicken":
        focus_body, summary = _op_thicken(uf, work, p)
    elif op == "shell":
        focus_body, summary = _op_shell(uf, work, p)
    elif op == "draft":
        focus_body, summary = _op_draft(uf, work, p)
    elif op == "mirror_body":
        focus_body, summary = _op_mirror_body(work, p)
    else:
        raise ValueError(
            f"[CRITICAL] Unknown surface_and_shell_op '{operation}'. "
            "Supported: through_curves, swept, offset_surface, sew, thicken, shell, draft, mirror_body."
        )

    all_bodies = list(work.Bodies)
    focus_idx = all_bodies.index(focus_body) if focus_body in all_bodies else 0
    geom = nx_building_blocks._verify_work_bodies(session, uf, work, focus_body=focus_body)
    qual = nx_read_tools._inspect_body_surface_quality(
        uf,
        body_idx=focus_idx,
        body_obj=focus_body,
        btag=focus_body.Tag,
        include_mass_props=True,
    )
    return {
        "operation": op,
        "summary": summary,
        "focus_body_index": focus_idx,
        "verification": geom,
        "surface_quality": qual,
    }
