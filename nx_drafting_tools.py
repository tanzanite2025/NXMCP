"""High-density semantic 2D Drafting operations pipeline (Step D3) for Siemens NX 2312."""
from fractions import Fraction

import nx_context

try:
    import NXOpen
    import NXOpen.Annotations
    import NXOpen.Drawings
    import NXOpen.UF
except ImportError:
    NXOpen = None


SHEET_PRESETS_MM = {
    "A4": (297.0, 210.0),
    "A3": (420.0, 297.0),
    "A2": (594.0, 420.0),
    "A1": (841.0, 594.0),
    "A0": (1189.0, 841.0),
}

STANDARD_SCALES = (10.0, 5.0, 2.0, 1.0, 0.5, 0.4, 0.25, 0.2, 0.1, 0.05, 0.02, 0.01)

VIEW_ALIASES = {
    "TOP": ("top", "俯视", "顶"),
    "FRONT": ("front", "前视", "正视"),
    "RIGHT": ("right", "右视"),
    "LEFT": ("left", "左视"),
    "BACK": ("back", "后视"),
    "BOTTOM": ("bottom", "仰视", "底"),
    "ISOMETRIC": ("isometric", "iso", "等轴测"),
    "TRIMETRIC": ("trimetric", "正等测"),
}


def _ensure_drafting_app(session):
    if getattr(session, "ApplicationName", "") != "UG_APP_DRAFTING":
        session.ApplicationSwitchImmediate("UG_APP_DRAFTING")


def _to_ratio(scale_val):
    s = float(scale_val)
    if s <= 0:
        raise ValueError(f"[CRITICAL] Drawing scale must be positive, got {scale_val}")
    frac = Fraction(s).limit_denominator(100)
    return float(frac.numerator), float(frac.denominator)


def _resolve_modeling_view(work, view_key):
    needle = str(view_key or "").strip().lower()
    if not needle:
        raise ValueError("[CRITICAL] Empty model_view specifier.")
    mviews = list(work.ModelingViews)
    for mv in mviews:
        if (getattr(mv, "Name", "") or "").strip().lower() == needle:
            return mv
    alias_tokens = VIEW_ALIASES.get(needle.upper(), (needle,))
    for mv in mviews:
        mname = (getattr(mv, "Name", "") or "").strip().lower()
        if any(tok in mname for tok in alias_tokens):
            return mv
    avail = [getattr(v, "Name", "") for v in mviews]
    raise RuntimeError(f"[CRITICAL] ModelingView '{view_key}' not found in '{work.Leaf}'. Available: {avail}")


def _resolve_sheet(work, state, sheet_name=None):
    sheets = list(work.DrawingSheets)
    if sheet_name:
        sn_low = str(sheet_name).strip().lower()
        for sh in sheets:
            if (getattr(sh, "Name", "") or "").strip().lower() == sn_low:
                sh.Open()
                state["active_sheet"] = sh
                return sh
        avail = [getattr(s, "Name", "") for s in sheets]
        raise RuntimeError(f"[CRITICAL] DrawingSheet '{sheet_name}' not found. Available: {avail}")
    if state.get("active_sheet") is not None:
        return state["active_sheet"]
    cur = getattr(work.DrawingSheets, "CurrentDrawingSheet", None)
    if cur is not None:
        state["active_sheet"] = cur
        return cur
    if sheets:
        sheets[0].Open()
        state["active_sheet"] = sheets[0]
        return sheets[0]
    raise RuntimeError(f"[CRITICAL] Part '{work.Leaf}' has no DrawingSheets. Run 'create_sheet' first.")


def _resolve_drafting_view(work, state, view_ref=None):
    if view_ref is None or str(view_ref).strip() == "":
        if state.get("last_view") is not None:
            return state["last_view"]
        sh = state.get("active_sheet") or getattr(work.DrawingSheets, "CurrentDrawingSheet", None)
        dvs = list(sh.GetDraftingViews()) if (sh is not None and hasattr(sh, "GetDraftingViews")) else []
        if dvs:
            return dvs[-1]
        raise RuntimeError("[CRITICAL] No drafting view specified and none exist on active sheet.")

    key = str(view_ref).strip().lower()
    if key in state["views_by_alias"]:
        return state["views_by_alias"][key]

    search_sheets = []
    if state.get("active_sheet") is not None:
        search_sheets.append(state["active_sheet"])
    search_sheets.extend(s for s in list(work.DrawingSheets) if s is not state.get("active_sheet"))
    for sh in search_sheets:
        for dv in list(sh.GetDraftingViews()):
            if (getattr(dv, "Name", "") or "").strip().lower() == key:
                return dv
    avail = list(state["views_by_alias"].keys())
    raise RuntimeError(f"[CRITICAL] Drafting view '{view_ref}' not found. Known aliases: {avail}")


def _measure_work_bbox_xyz(work, uf):
    tags = [b.Tag for b in list(work.Bodies)]
    if not tags:
        raise RuntimeError(f"[CRITICAL] WorkPart '{work.Leaf}' contains zero bodies; cannot auto-layout views.")
    overall, _ = nx_context.merge_aabb(uf, tags)
    dx = max(1e-3, overall[3] - overall[0])
    dy = max(1e-3, overall[4] - overall[1])
    dz = max(1e-3, overall[5] - overall[2])
    return overall, (dx, dy, dz)


def _pick_auto_scale(dx, dy, dz, sheet_len, sheet_h, gap_mm=30.0, include_iso=True):
    avail_w = max(40.0, float(sheet_len) - 55.0 - gap_mm)
    avail_h = max(40.0, float(sheet_h) - 50.0 - gap_mm)
    iso_factor = 0.58 if include_iso else 0.0
    for sc in STANDARD_SCALES:
        right_w = max(dy * sc, (dx + dy) * iso_factor * sc)
        need_w = dx * sc + right_w
        need_h = (dz + dy) * sc
        if need_w <= avail_w * 0.88 and need_h <= avail_h * 0.88:
            return sc
    return STANDARD_SCALES[-1]


def _record_view(state, view_obj, alias=None):
    state["last_view"] = view_obj
    vname = (getattr(view_obj, "Name", "") or "").strip().lower()
    if vname:
        state["views_by_alias"][vname] = view_obj
    if alias:
        state["views_by_alias"][str(alias).strip().lower()] = view_obj


def _create_base_view(work, sheet, model_view, origin_xy, scale=None, hidden_lines=None):
    sheet.Open()
    mv = _resolve_modeling_view(work, model_view)
    bvb = work.DraftingViews.CreateBaseViewBuilder(None)
    try:
        bvb.SelectModelView.SelectedView = mv
        if scale is not None:
            num, den = _to_ratio(scale)
            bvb.Scale.ScaleType = NXOpen.Drawings.ViewScaleBuilder.Type.Ratio
            bvb.Scale.Numerator = num
            bvb.Scale.Denominator = den
        if hidden_lines and hasattr(bvb.Style, "ViewStyleHiddenLines"):
            hl = str(hidden_lines).strip().lower()
            if hl in ("hidden", "true"):
                bvb.Style.ViewStyleHiddenLines.HiddenLine = True
            elif hl in ("invisible", "solid", "false"):
                bvb.Style.ViewStyleHiddenLines.HiddenLine = False
        bvb.Placement.Placement.SetValue(
            None, work.Views.WorkView, NXOpen.Point3d(float(origin_xy[0]), float(origin_xy[1]), 0.0)
        )
        return bvb.Commit()
    finally:
        bvb.Destroy()


def _create_projected_view(work, parent_dv, origin_xy):
    pvb = work.DraftingViews.CreateProjectedViewBuilder(None)
    try:
        pvb.Parent.View.Value = parent_dv
        pvb.Placement.Placement.SetValue(
            None, work.Views.WorkView, NXOpen.Point3d(float(origin_xy[0]), float(origin_xy[1]), 0.0)
        )
        return pvb.Commit()
    finally:
        pvb.Destroy()


def _op_create_sheet(session, uf, work, state, params):
    name = str(params.get("sheet_name") or f"SHT{len(list(work.DrawingSheets)) + 1}").strip()
    existing = next((s for s in list(work.DrawingSheets) if (getattr(s, "Name", "") or "").strip().lower() == name.lower()), None)
    if existing is not None:
        if params.get("if_exists", "error") == "open":
            existing.Open()
            state["active_sheet"] = existing
            return {"op": "create_sheet", "sheet": existing.Name, "reused": True}
        raise RuntimeError(f"[CRITICAL] DrawingSheet '{name}' already exists in '{work.Leaf}'.")

    preset_key = str(params.get("size") or "A3").strip().upper()
    if preset_key not in SHEET_PRESETS_MM and (params.get("length_mm") is None or params.get("height_mm") is None):
        raise ValueError(f"[CRITICAL] Unknown sheet size '{preset_key}'. Expected one of {list(SHEET_PRESETS_MM.keys())} or length_mm+height_mm.")

    base_l, base_h = SHEET_PRESETS_MM.get(preset_key, (420.0, 297.0))
    orient = str(params.get("orientation") or "landscape").strip().lower()
    if orient not in ("landscape", "portrait"):
        raise ValueError(f"[CRITICAL] Invalid orientation '{orient}'; expected 'landscape' or 'portrait'.")
    if orient == "portrait" and base_l > base_h:
        base_l, base_h = base_h, base_l

    length_mm = float(params.get("length_mm") if params.get("length_mm") is not None else base_l)
    height_mm = float(params.get("height_mm") if params.get("height_mm") is not None else base_h)

    unit_key = str(params.get("unit") or "mm").strip().lower()
    if unit_key in ("mm", "millimeters"):
        unit_enum = NXOpen.Drawings.DrawingSheet.Unit.Millimeters
    elif unit_key in ("inch", "inches"):
        unit_enum = NXOpen.Drawings.DrawingSheet.Unit.Inches
    else:
        raise ValueError(f"[CRITICAL] Invalid sheet unit '{unit_key}'; expected 'mm' or 'inch'.")

    proj_key = str(params.get("projection_angle") or "first_angle").strip().lower()
    if proj_key in ("first_angle", "first"):
        proj_enum = NXOpen.Drawings.DrawingSheet.ProjectionAngleType.FirstAngle
    elif proj_key in ("third_angle", "third"):
        proj_enum = NXOpen.Drawings.DrawingSheet.ProjectionAngleType.ThirdAngle
    else:
        raise ValueError(f"[CRITICAL] Invalid projection_angle '{proj_key}'; expected 'first_angle' or 'third_angle'.")

    if params.get("numerator") is not None and params.get("denominator") is not None:
        num, den = float(params["numerator"]), float(params["denominator"])
    else:
        num, den = _to_ratio(params.get("scale", 1.0))

    # NXOpen InsertSheet takes (name, unit, height, length, num, den, proj_angle)
    sh = work.DrawingSheets.InsertSheet(name, unit_enum, height_mm, length_mm, num, den, proj_enum)
    sh.Open()
    state["active_sheet"] = sh
    return {
        "op": "create_sheet",
        "sheet": sh.Name,
        "size_mm": [round(length_mm, 2), round(height_mm, 2)],
        "scale": f"{num:g}:{den:g}",
        "projection_angle": "FirstAngle" if proj_key.startswith("first") else "ThirdAngle",
    }


def _op_add_base_view(session, uf, work, state, params):
    sh = _resolve_sheet(work, state, params.get("sheet_name"))
    model_view = params.get("model_view") or "FRONT"
    origin_xy = params.get("origin_xy") or [float(sh.Length) * 0.5, float(sh.Height) * 0.5]
    dv = _create_base_view(
        work,
        sh,
        model_view=model_view,
        origin_xy=origin_xy,
        scale=params.get("scale"),
        hidden_lines=params.get("hidden_lines"),
    )
    _record_view(state, dv, alias=params.get("alias"))
    return {"op": "add_base_view", "view": dv.Name, "model_view": model_view, "origin_xy": [round(float(x), 2) for x in origin_xy[:2]]}


def _op_add_projected_view(session, uf, work, state, params):
    sh = _resolve_sheet(work, state, params.get("sheet_name"))
    sh.Open()
    parent_dv = _resolve_drafting_view(work, state, params.get("parent_view"))
    origin_xy = params.get("origin_xy")
    if origin_xy is None:
        direction = str(params.get("direction") or "right").strip().lower()
        if direction not in ("top", "bottom", "left", "right"):
            raise ValueError(f"[CRITICAL] Invalid projected view direction '{direction}'.")
        b = uf.Draw.AskViewBorders(parent_dv.Tag)
        cx = 0.5 * (b[0] + b[2])
        cy = 0.5 * (b[1] + b[3])
        gap = float(params.get("gap_mm", 45.0))
        if direction == "right":
            origin_xy = [b[2] + gap, cy]
        elif direction == "left":
            origin_xy = [b[0] - gap, cy]
        elif direction == "top":
            origin_xy = [cx, b[3] + gap]
        else:
            origin_xy = [cx, b[1] - gap]
    dv = _create_projected_view(work, parent_dv, origin_xy)
    _record_view(state, dv, alias=params.get("alias"))
    return {"op": "add_projected_view", "view": dv.Name, "parent": parent_dv.Name}


def _op_add_standard_views(session, uf, work, state, params):
    sh = _resolve_sheet(work, state, params.get("sheet_name"))
    sh.Open()
    _, (dx, dy, dz) = _measure_work_bbox_xyz(work, uf)
    sheet_len = float(sh.Length)
    sheet_h = float(sh.Height)

    gap = float(params.get("gap_mm", 30.0))
    include_top = bool(params.get("include_top", True))
    include_side = bool(params.get("include_side", True))
    include_iso = bool(params.get("include_iso", True))
    base_mv = str(params.get("base_model_view") or "FRONT")

    raw_scale = params.get("scale", "auto")
    if raw_scale is None or str(raw_scale).strip().lower() == "auto":
        scale_val = _pick_auto_scale(dx, dy, dz, sheet_len, sheet_h, gap_mm=gap, include_iso=include_iso)
    else:
        scale_val = float(raw_scale)

    # Compute orthogonal 2D footprint dimensions on drawing sheet
    w_base = dx * scale_val
    h_base = dz * scale_val
    w_side = dy * scale_val if include_side else 0.0
    h_top = dy * scale_val if include_top else 0.0
    right_col_w = max(w_side, 0.58 * (dx + dy) * scale_val if include_iso else 0.0)

    # Safe drawable center keeping extra left margin for binding & bottom-right clearance
    left_margin = float(params.get("left_margin_mm", 28.0))
    top_margin = float(params.get("top_margin_mm", 18.0))
    has_right_col = include_side or include_iso
    total_w = w_base + (gap + right_col_w if has_right_col else 0.0)
    total_h = h_base + (gap + h_top if include_top else 0.0)

    avail_w = max(20.0, sheet_len - left_margin - 18.0)
    avail_h = max(20.0, sheet_h - top_margin - 25.0)
    start_x = left_margin + max(0.0, 0.5 * (avail_w - total_w))
    top_y = sheet_h - top_margin - max(0.0, 0.5 * (avail_h - total_h))

    raw_proj = str(getattr(sh, "ProjectionAngle", ""))
    is_third = ("Third" in raw_proj or raw_proj == "2")

    if is_third:
        base_cx = start_x + 0.5 * w_base
        top_cy = top_y - 0.5 * h_top if include_top else top_y
        base_cy = top_y - h_top - gap - 0.5 * h_base if include_top else top_y - 0.5 * h_base
        side_cx = start_x + w_base + gap + 0.5 * w_side
        side_cy = base_cy
    else:
        base_cx = start_x + 0.5 * w_base
        base_cy = top_y - 0.5 * h_base
        top_cy = base_cy - 0.5 * h_base - gap - 0.5 * h_top
        side_cx = start_x + w_base + gap + 0.5 * w_side
        side_cy = base_cy

    created = []
    base_dv = _create_base_view(work, sh, model_view=base_mv, origin_xy=[base_cx, base_cy], scale=scale_val)
    _record_view(state, base_dv, alias="front_base")
    created.append(base_dv.Name)

    top_dv = None
    if include_top:
        top_dv = _create_projected_view(work, base_dv, [base_cx, top_cy])
        _record_view(state, top_dv, alias="top_proj")
        created.append(top_dv.Name)

    side_dv = None
    if include_side:
        side_dv = _create_projected_view(work, base_dv, [side_cx, side_cy])
        _record_view(state, side_dv, alias="side_proj")
        created.append(side_dv.Name)

    work.DraftingViews.UpdateViews(NXOpen.Drawings.DraftingViewCollection.ViewUpdateOption.All, sh)

    if include_iso:
        base_b = uf.Draw.AskViewBorders(base_dv.Tag)
        left_right_edge = base_b[2]
        if top_dv is not None:
            left_right_edge = max(left_right_edge, uf.Draw.AskViewBorders(top_dv.Tag)[2])
        q_xmin = left_right_edge + max(gap, 25.0)
        q_xmax = sheet_len - 18.0
        if is_third:
            side_b = uf.Draw.AskViewBorders(side_dv.Tag) if side_dv is not None else base_b
            q_ymin = side_b[3] + max(gap * 0.7, 18.0)
            q_ymax = sheet_h - 18.0
        else:
            side_b = uf.Draw.AskViewBorders(side_dv.Tag) if side_dv is not None else base_b
            q_ymin = 25.0
            q_ymax = side_b[1] - max(gap * 0.7, 18.0)
        qw = max(30.0, q_xmax - q_xmin)
        qh = max(30.0, q_ymax - q_ymin)
        fit_sc = min(
            scale_val * 0.7,
            0.78 * qw / max(1.0, dx + dy),
            0.78 * qh / max(1.0, 0.6 * (dx + dy) + dz),
        )
        iso_scale = round(max(0.05, fit_sc), 3)
        iso_xy = [0.5 * (q_xmin + q_xmax), 0.5 * (q_ymin + q_ymax)]
        iso_dv = _create_base_view(work, sh, model_view="ISOMETRIC", origin_xy=iso_xy, scale=iso_scale)
        _record_view(state, iso_dv, alias="iso_view")
        created.append(iso_dv.Name)
        work.DraftingViews.UpdateViews(NXOpen.Drawings.DraftingViewCollection.ViewUpdateOption.All, sh)

    sh.View.UpdateDisplay()
    return {
        "op": "add_standard_views",
        "sheet": sh.Name,
        "scale": scale_val,
        "views": created,
    }


def _op_add_section_view(session, uf, work, state, params):
    sh = _resolve_sheet(work, state, params.get("sheet_name"))
    sh.Open()
    parent_dv = _resolve_drafting_view(work, state, params.get("parent_view") or "front_base")
    _, scale_val = uf.Draw.AskViewScale(parent_dv.Tag)
    p_borders = uf.Draw.AskViewBorders(parent_dv.Tag)

    overall, _ = _measure_work_bbox_xyz(work, uf)
    cut_pt_raw = params.get("cut_point")
    if not cut_pt_raw or str(cut_pt_raw).lower() == "center":
        cx = 0.5 * (overall[0] + overall[3])
        cy = 0.5 * (overall[1] + overall[4])
        cz = 0.5 * (overall[2] + overall[5])
    else:
        cx, cy, cz = float(cut_pt_raw[0]), float(cut_pt_raw[1]), float(cut_pt_raw[2])

    direction = str(params.get("direction") or "vertical").strip().lower()
    if direction not in ("vertical", "horizontal"):
        raise ValueError(f"[CRITICAL] Invalid section direction '{direction}'; expected 'vertical' or 'horizontal'.")

    step_dir = [0.0, 1.0, 0.0] if direction == "vertical" else [1.0, 0.0, 0.0]
    arrow_dir = [1.0, 0.0, 0.0] if direction == "vertical" else [0.0, -1.0, 0.0]

    origin_xy = params.get("origin_xy")
    if origin_xy is None:
        off = float(params.get("offset_mm", 45.0))
        if direction == "vertical":
            origin_xy = [p_borders[2] + off, 0.5 * (p_borders[1] + p_borders[3])]
        else:
            origin_xy = [0.5 * (p_borders[0] + p_borders[2]), p_borders[1] - off]

    best_circ = None
    best_lin = None
    for body in list(work.Bodies):
        for ed in body.GetEdges():
            ebb = uf.ModlGeneral.AskBoundingBox(ed.Tag)
            mx, my, mz = 0.5 * (ebb[0] + ebb[3]), 0.5 * (ebb[1] + ebb[4]), 0.5 * (ebb[2] + ebb[5])
            dist2 = (mx - cx) ** 2 + (my - cy) ** 2 + (mz - cz) ** 2
            if ed.SolidEdgeType == NXOpen.Edge.EdgeType.Circular:
                if best_circ is None or dist2 < best_circ[0]:
                    best_circ = (dist2, ed, (mx, my, mz))
            else:
                if best_lin is None or dist2 < best_lin[0]:
                    best_lin = (dist2, ed, (mx, my, mz))

    pick = best_circ or best_lin
    if pick is None:
        raise RuntimeError(f"[CRITICAL] No solid edge found in '{work.Leaf}' to anchor section view.")
    _, anchor_edge, anchor_pt = pick
    uf_drf_cls = type(uf.Drf)
    drf_obj = uf_drf_cls.Object()
    init_ret = uf.Drf.InitObjectStructure(drf_obj)
    if init_ret is not None:
        drf_obj = init_ret
    drf_obj.ObjectTag = anchor_edge.Tag
    drf_obj.ObjectViewTag = parent_dv.Tag
    assoc_enum = type(drf_obj.ObjectAssocType)
    if best_circ is not None and hasattr(assoc_enum, "ArcCenter"):
        drf_obj.ObjectAssocType = assoc_enum.ArcCenter
    elif hasattr(assoc_enum, "EndPoint"):
        drf_obj.ObjectAssocType = assoc_enum.EndPoint
    drf_obj.AssocDwgPos = [float(anchor_pt[0]), float(anchor_pt[1])]

    sx_tag = uf.Draw.CreateSimpleSxview(
        sh.Tag,
        float(scale_val),
        step_dir,
        arrow_dir,
        parent_dv.Tag,
        drf_obj,
        [float(origin_xy[0]), float(origin_xy[1])],
    )
    work.DraftingViews.UpdateViews(NXOpen.Drawings.DraftingViewCollection.ViewUpdateOption.All, sh)
    sx_view = next((v for v in list(sh.GetDraftingViews()) if int(v.Tag) == int(sx_tag)), None)
    if sx_view is not None:
        _record_view(state, sx_view, alias=params.get("alias") or "section_view")
        sx_name = sx_view.Name
    else:
        sx_name = f"tag_{int(sx_tag)}"
    return {"op": "add_section_view", "view": sx_name, "parent": parent_dv.Name, "direction": direction}


def _op_add_note(session, uf, work, state, params):
    sh = _resolve_sheet(work, state, params.get("sheet_name"))
    sh.Open()
    raw_txt = params.get("text")
    if not raw_txt:
        raise ValueError("[CRITICAL] add_note requires non-empty 'text'.")
    lines = [str(x) for x in raw_txt] if isinstance(raw_txt, (list, tuple)) else str(raw_txt).splitlines()
    origin_xy = params.get("origin_xy") or [30.0, 22.0]
    pt = NXOpen.Point3d(float(origin_xy[0]), float(origin_xy[1]), 0.0)

    nb = work.Annotations.CreateDraftingNoteBuilder(None)
    try:
        nb.Text.TextBlock.SetText(lines)
        if params.get("text_size_mm") is not None:
            nb.Style.LetteringStyle.GeneralTextSize = float(params["text_size_mm"])
        target_view_ref = params.get("target_view")
        if target_view_ref:
            dv = _resolve_drafting_view(work, state, target_view_ref)
            assoc = nb.Origin.GetAssociativeOrigin()
            assoc.OriginType = NXOpen.Annotations.AssociativeOriginType.RelativeToView
            assoc.View = dv
            nb.Origin.SetAssociativeOrigin(assoc)
            nb.Origin.Origin.SetValue(None, NXOpen.View.Null, pt)
        else:
            nb.Origin.Origin.SetValue(None, sh.View, pt)
        nb.Commit()
    finally:
        nb.Destroy()
    state["notes_added"] += 1
    return {"op": "add_note", "lines": lines, "origin_xy": [round(float(x), 2) for x in origin_xy[:2]]}


def _find_extreme_linear_edge(work, axis_idx):
    """Find the longest linear solid edge parallel to axis_idx (0=X, 1=Y, 2=Z) at outer positive extremes."""
    best = None
    best_score = None
    for body in list(work.Bodies):
        for ed in body.GetEdges():
            if ed.SolidEdgeType != NXOpen.Edge.EdgeType.Linear:
                continue
            v1, v2 = ed.GetVertices()
            c1 = (float(v1.X), float(v1.Y), float(v1.Z))
            c2 = (float(v2.X), float(v2.Y), float(v2.Z))
            span = abs(c2[axis_idx] - c1[axis_idx])
            other = max(abs(c2[j] - c1[j]) for j in range(3) if j != axis_idx)
            if span < 0.5 or other > 1e-3:
                continue
            ext_sum = sum(0.5 * (c1[j] + c2[j]) for j in range(3) if j != axis_idx)
            score = (round(span, 3), round(ext_sum, 3))
            if best is None or score > best_score:
                best = (ed, v1, v2, span)
                best_score = score
    return best


def _create_linear_rapid_dim(work, dv, ed, v1, v2, method_name, text_xy):
    rdb = work.Dimensions.CreateRapidDimensionBuilder(None)
    try:
        rdb.Origin.Plane.PlaneMethod = NXOpen.Annotations.PlaneBuilder.PlaneMethodType.XyPlane
        m_enum = NXOpen.Annotations.DimensionMeasurementBuilder.MeasurementMethod
        rdb.Measurement.Method = getattr(m_enum, method_name)
        rdb.FirstAssociativity.SetValue(
            NXOpen.InferSnapType.SnapType.Start, ed, dv, v1, None, NXOpen.View.Null, NXOpen.Point3d(0.0, 0.0, 0.0)
        )
        rdb.SecondAssociativity.SetValue(
            NXOpen.InferSnapType.SnapType.End, ed, dv, v2, None, NXOpen.View.Null, NXOpen.Point3d(0.0, 0.0, 0.0)
        )
        rdb.Origin.Origin.SetValue(None, NXOpen.View.Null, NXOpen.Point3d(float(text_xy[0]), float(text_xy[1]), 0.0))
        return rdb.Commit()
    finally:
        rdb.Destroy()


def _op_add_overall_dimensions(session, uf, work, state, params):
    sh = _resolve_sheet(work, state, params.get("sheet_name"))
    sh.Open()
    work.DraftingViews.UpdateViews(NXOpen.Drawings.DraftingViewCollection.ViewUpdateOption.All, sh)

    req_dims = params.get("dims") or ["length", "width", "height"]
    if isinstance(req_dims, str):
        req_dims = ["length", "width", "height"] if req_dims == "auto" else [req_dims]
    offset_mm = float(params.get("offset_mm", 14.0))

    front_dv = state["views_by_alias"].get("front_base")
    top_dv = state["views_by_alias"].get("top_proj")
    side_dv = state["views_by_alias"].get("side_proj")
    if front_dv is None:
        front_dv = _resolve_drafting_view(work, state, params.get("target_view"))

    added = []
    skipped = []
    axis_spec = {
        "length": (0, front_dv, "Horizontal", "top"),
        "height": (2, front_dv, "Vertical", "left"),
        "width": (1, top_dv or side_dv, "Vertical" if top_dv is not None else "Horizontal", "left" if top_dv is not None else "bottom"),
    }
    for key in req_dims:
        k = str(key).strip().lower()
        if k not in axis_spec:
            raise ValueError(f"[CRITICAL] Invalid overall dimension key '{k}'; expected 'length', 'width', or 'height'.")
        axis_idx, dv, method_name, side_pos = axis_spec[k]
        if dv is None:
            skipped.append({"dim": k, "reason": "no_suitable_view"})
            continue
        edge_info = _find_extreme_linear_edge(work, axis_idx)
        if edge_info is None:
            skipped.append({"dim": k, "reason": "no_straight_extreme_edge"})
            continue
        ed, v1, v2, span = edge_info
        b = uf.Draw.AskViewBorders(dv.Tag)
        cx, cy = 0.5 * (b[0] + b[2]), 0.5 * (b[1] + b[3])
        if side_pos == "top":
            txy = [cx, b[3] + offset_mm]
        elif side_pos == "bottom":
            txy = [cx, b[1] - offset_mm]
        elif side_pos == "left":
            txy = [b[0] - offset_mm, cy]
        else:
            txy = [b[2] + offset_mm, cy]
        dim_obj = _create_linear_rapid_dim(work, dv, ed, v1, v2, method_name, txy)
        state["dims_added"] += 1
        added.append({
            "dim": k,
            "view": dv.Name,
            "computed_size": round(float(getattr(dim_obj, "ComputedSize", span)), 4),
        })

    return {"op": "add_overall_dimensions", "added": added, "skipped": skipped}


def _op_update_views(session, uf, work, state, params):
    sh = _resolve_sheet(work, state, params.get("sheet_name"))
    sh.Open()
    work.DraftingViews.UpdateViews(NXOpen.Drawings.DraftingViewCollection.ViewUpdateOption.All, sh)
    sh.View.UpdateDisplay()
    if params.get("fit", True) and hasattr(sh.View, "Fit"):
        sh.View.Fit()
    return {"op": "update_views", "sheet": sh.Name}


_DRAFTING_OP_HANDLERS = {
    "create_sheet": _op_create_sheet,
    "add_base_view": _op_add_base_view,
    "add_projected_view": _op_add_projected_view,
    "add_standard_views": _op_add_standard_views,
    "add_section_view": _op_add_section_view,
    "add_note": _op_add_note,
    "add_overall_dimensions": _op_add_overall_dimensions,
    "update_views": _op_update_views,
}


def _collect_layout_diagnostics(sheet, uf, margin_mm=5.0, min_gap_mm=5.0):
    """Audit active sheet view borders for out-of-sheet clipping and pairwise overlap."""
    sheet_len = float(sheet.Length)
    sheet_h = float(sheet.Height)
    views_info = []
    warnings = []
    boxes = []
    for vw in list(sheet.GetDraftingViews()):
        b = [round(float(x), 3) for x in uf.Draw.AskViewBorders(vw.Tag)[:4]]
        _, sc = uf.Draw.AskViewScale(vw.Tag)
        vname = getattr(vw, "Name", "") or str(vw)
        v_rec = {
            "name": vname,
            "type": type(vw).__name__,
            "scale": round(float(sc), 4),
            "borders_xy": b,
            "out_of_date": bool(getattr(vw, "IsOutOfDate", False)),
        }
        views_info.append(v_rec)
        boxes.append((vname, b))
        if b[0] < margin_mm or b[1] < margin_mm or b[2] > (sheet_len - margin_mm) or b[3] > (sheet_h - margin_mm):
            warnings.append({
                "code": "VIEW_OUT_OF_SHEET",
                "view": vname,
                "borders_xy": b,
                "sheet_size_mm": [round(sheet_len, 2), round(sheet_h, 2)],
            })

    for i in range(len(boxes)):
        na, ba = boxes[i]
        for j in range(i + 1, len(boxes)):
            nb, bb = boxes[j]
            dx_gap = max(ba[0] - bb[2], bb[0] - ba[2], 0.0)
            dy_gap = max(ba[1] - bb[3], bb[1] - ba[3], 0.0)
            if dx_gap == 0.0 and dy_gap == 0.0:
                warnings.append({"code": "VIEW_OVERLAP", "views": [na, nb]})
            elif max(dx_gap, dy_gap) < min_gap_mm:
                warnings.append({"code": "VIEW_TOO_CLOSE", "views": [na, nb], "gap_mm": round(max(dx_gap, dy_gap), 2)})

    return views_info, warnings


def drafting_ops(session, uf, ops, stop_on_error=True, verify_level="compact"):
    """Execute ordered 2D Drafting operations under 1 atomic UndoMark with 2D layout collision diagnostics."""
    nx_context.require_nx()
    if verify_level not in ("compact", "full"):
        raise ValueError(f"[CRITICAL] Invalid verify_level '{verify_level}'; expected 'compact' or 'full'.")
    if not isinstance(ops, (list, tuple)) or not ops:
        raise ValueError("[CRITICAL] drafting_ops requires a non-empty list of operations.")

    work = session.Parts.Work
    if work is None:
        raise RuntimeError("[CRITICAL] No active WorkPart for drafting_ops.")

    _ensure_drafting_app(session)
    state = {
        "active_sheet": getattr(work.DrawingSheets, "CurrentDrawingSheet", None),
        "last_view": None,
        "views_by_alias": {},
        "dims_added": 0,
        "notes_added": 0,
    }

    trace = []
    for idx, step in enumerate(ops):
        if not isinstance(step, dict):
            raise ValueError(f"[CRITICAL] drafting_ops step {idx} must be a dict, got {type(step).__name__}.")
        op_name = str(step.get("op") or step.get("action") or "").strip().lower()
        handler = _DRAFTING_OP_HANDLERS.get(op_name)
        if handler is None:
            raise ValueError(
                f"[CRITICAL] Unknown drafting op '{op_name}' at step {idx}. Valid ops: {list(_DRAFTING_OP_HANDLERS.keys())}"
            )
        params = dict(step.get("params") or {})
        try:
            res = handler(session, uf, work, state, params)
            res["step"] = idx
            trace.append(res)
        except Exception as exc:
            if stop_on_error:
                raise
            trace.append({"step": idx, "op": op_name, "error": str(exc)})

    sh = state.get("active_sheet") or getattr(work.DrawingSheets, "CurrentDrawingSheet", None)
    sheet_summary = None
    views_info = []
    layout_warnings = []
    if sh is not None:
        work.DraftingViews.UpdateViews(NXOpen.Drawings.DraftingViewCollection.ViewUpdateOption.All, sh)
        sh.View.UpdateDisplay()
        if hasattr(sh.View, "Fit"):
            sh.View.Fit()
        num, den = sh.GetScale() if hasattr(sh, "GetScale") else (1.0, 1.0)
        raw_proj = str(getattr(sh, "ProjectionAngle", ""))
        proj_str = "ThirdAngle" if ("Third" in raw_proj or raw_proj == "2") else "FirstAngle"
        sheet_summary = {
            "name": getattr(sh, "Name", "") or "",
            "size_mm": [round(float(sh.Length), 2), round(float(sh.Height), 2)],
            "scale": f"{round(float(num), 4):g}:{round(float(den), 4):g}",
            "projection_angle": proj_str,
        }
        views_info, layout_warnings = _collect_layout_diagnostics(sh, uf)

    out = {
        "part": work.Leaf,
        "ops_executed": len(trace),
        "sheet": sheet_summary,
        "views": views_info,
        "dimensions_added": state["dims_added"],
        "notes_added": state["notes_added"],
        "layout_warnings": layout_warnings,
    }
    if verify_level == "full":
        out["trace"] = trace
    else:
        out["steps_ok"] = [t.get("op") for t in trace if "error" not in t]
        errs = [t for t in trace if "error" in t]
        if errs:
            out["step_errors"] = errs
    return out
