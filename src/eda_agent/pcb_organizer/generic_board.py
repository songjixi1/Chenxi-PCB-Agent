"""M8.5 通用陌生工程解析、布局草案确定性评估与独立自动丝印整理引擎。

架构边界：
- 100% 纯离线标准库实现，零导入 eda_adapter/ 或 safe_executor/，不绑定任何特定芯片型号；
- 直接只读解析任意嘉立创 Pro `.epro2` 归档，提取全部器件、真实焊盘偏移、封装 fullBBox、
  100% 准确焊盘网表、板框轮廓与全部可见位号丝印（Designator ATTR）；
- 提供三大核心能力：
  1. `parse_epro2_board`: 任意陌生工程一键标准化入库；
  2. `evaluate_generic_layout`: 硬约束碰撞/越界检验 + 焊盘级 HPWL 逐网对比 + 美观对齐评分 + 可选正交旋优；
  3. `organize_silkscreen`: 器件旋转与丝印旋转解耦，统一 0°/90° 阅读方向，自动避让焊盘/本体/其他丝印/板框。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import zipfile
from collections import defaultdict
from collections.abc import Iterator
from copy import deepcopy
from itertools import chain, combinations, pairwise
from pathlib import Path
from typing import Any, NamedTuple

from .board_outline import (
    BoardOutlineSpec,
    box_inside_outline,
    edge_direction,
    extract_outline_records,
    from_outline,
    nearest_box_edge,
    unverified_outline,
)
from .board_outline import box_inside_rounded_rect as box_inside_rounded_rect

Box = tuple[float, float, float, float]


def inside_outline(box: Box, outline: dict[str, Any], margin: float) -> bool:
    return box_inside_outline(box, from_outline(outline), margin)


def boundary_detail(
    des: str, box: Box, spec: BoardOutlineSpec, margin: float, *, scope: str = "physical"
) -> dict[str, Any]:
    """仅对已判为不满足的外框解释原因。净距为负表示越出外轮廓。"""
    outside = not box_inside_outline(box, spec, 0)
    gap: float | None
    edge = "outline"
    if spec.irregular:
        # 穿过凹角或孔洞时，线段相交距离为零，不是越界深度。
        gap = None if outside else nearest_box_edge(box, spec, include_holes=True)[0]
    else:
        left, bottom, right, top = spec.bounds
        gx, x_edge = min((box[0] - left, "left"), (right - box[2], "right"))
        gy, y_edge = min((box[1] - bottom, "bottom"), (top - box[3], "top"))
        gap, edge = min((gx, x_edge), (gy, y_edge))
        radius = spec.corner_radius_mil
        if radius > 0 and max(gx, gy) < radius:
            gap = radius - math.hypot(radius - gx, radius - gy)
            edge = "corner"

    label = "封装外框" if scope == "package" else "本体或焊盘/孔"
    desc = f"{des} {label}"
    if gap is None:
        suggestion = f"{desc}触及或超出板框（含内挖孔），核对轮廓并留出 {margin:g} mil"
        shortfall = None
    else:
        gap = round(gap, 6)
        shortfall = round(max(0.0, margin - gap), 6)
        edges = {
            "left": "左",
            "right": "右",
            "top": "上",
            "bottom": "下",
            "corner": "圆角",
            "outline": "轮廓",
        }
        inward = {"left": "右", "right": "左", "top": "下", "bottom": "上"}
        direction = f"向{inward[edge]}调整" if edge in inward else "增加净距"
        status = f"超出板框 {abs(gap):g} mil" if outside else f"板边余量不足，实距 {gap:g} mil"
        suggestion = (
            f"{desc}在{edges[edge]}侧{status}，需留 {margin:g} mil，"
            f"可先{direction} {shortfall:g} mil 再复查"
        )
    return dict(
        designator=des,
        scope=scope,
        reason="outside" if outside else "margin",
        gap_mil=gap,
        required_mil=margin,
        shortfall_mil=shortfall,
        edge=edge,
        suggestion=suggestion,
    )


# ---------------------------------------------------------------------------
# 几何基础原语（嘉立创 Pro 坐标系：Y 轴向上为正，角度逆时针为正，单位 mil）
# ---------------------------------------------------------------------------


def rot_pt(x: float, y: float, ang_deg: float) -> tuple[float, float]:
    rad = math.radians(ang_deg)
    c, s = math.cos(rad), math.sin(rad)
    return (x * c - y * s, x * s + y * c)


def plan_mil(value: float) -> float:
    """新布局的绝对坐标按归档精度落格。禁止用于归档实读、回读或门禁测量值。"""
    if not math.isfinite(value):
        raise ValueError("布局目标坐标必须为有限数")
    return round(value, 4) or 0.0


def plan_pose(at: tuple[float, float, float]) -> tuple[float, float, float]:
    return plan_mil(at[0]), plan_mil(at[1]), norm_angle(at[2]) % 360.0


def norm_angle(deg: float) -> float:
    r = ((float(deg) % 360.0) + 360.0) % 360.0
    return 0.0 if abs(r - 360.0) < 1e-6 else round(r, 4)


def _orient_bottom(part: dict[str, Any]) -> None:
    """封装局部坐标先对 X 轴镜像，再交给按世界角度旋转的几何函数。"""
    if part.get("side") != "Bottom":
        for pad in part["pads"]:
            pad.pop("copper_layers", None)
            pad["copper_layers"] = copper_layers({"side": "Bottom"}, pad)
    part["side"] = "Bottom"
    part["local_mirror_pending"] = False
    _mirror_local_geometry(part)


def _mirror_local_geometry(part: Row) -> None:
    """局部 X 轴反射是自身的逆。历史母版还原也使用此变换，不改库层号。"""
    for key in ("bbox", "body_bbox", "pad_bbox", "courtyard_bbox", "envelope_bbox"):
        if box := part.get(key):
            part[key] = type(box)((box[0], -box[3], box[2], -box[1]))
    for item in (part, *part.get("pads", []), *part.get("holes", [])):
        for key in ("polygon", "outline", "courtyard", "body", "envelope"):
            points = item.get(key)
            if not isinstance(points, (list, tuple)) or not points:
                continue
            if isinstance(points[0], (list, tuple)):
                item[key] = type(points)(type(pt)((pt[0], -pt[1])) for pt in points)
            elif isinstance(points[0], dict):
                item[key] = type(points)(dict(pt, y=-pt["y"]) for pt in points)
            elif len(points) == 4:
                a, b, c, d = points
                item[key] = (a, -d, c, -b) if isinstance(points, tuple) else [a, -d, c, -b]
            elif len(points) >= 6 and all(isinstance(v, (int, float)) for v in points):
                item[key] = type(points)(-v if i % 2 else v for i, v in enumerate(points))
        if item is not part:
            for field in ("y", "ly", "dy", "pad_angle", "hole_angle", "hole_y", "slot_y"):
                if field in item:
                    item[field] = -item[field]
    for key in ("connector_direction", "entry_direction"):
        vector = part.get(key)
        if isinstance(vector, (list, tuple)):
            part[key] = type(vector)((vector[0], -vector[1]))
    entry = part.get("entry_side_at_0deg")
    if entry in ("+y", "-y"):
        part["entry_side_at_0deg"] = "-y" if entry == "+y" else "+y"
        if rotations := part.get("recommended_rotation_by_edge"):
            part["recommended_rotation_by_edge"] = {
                edge: (angle + 180) % 360 for edge, angle in rotations.items()
            }


def apply_component_pose(comp: Row, x: float, y: float, ang: float, layer_id: int) -> Row:
    """返回目标布局实例。封装 x/y 是局部量，世界坐标由目标位姿推导。"""
    if layer_id not in (1, 2):
        raise ValueError("布局器件只能位于顶面或底面")
    part = deepcopy(comp)
    bottom = layer_id == 2
    was_bottom = comp.get("side") == "Bottom" if "side" in comp else comp.get("layer") == 2
    flip = was_bottom != bottom
    # 原始归档的底面实例尚未投影，铜层和位号却已经是板上的实际值。
    projected_bottom = was_bottom and not comp.get("local_mirror_pending")
    if bottom != projected_bottom:
        _mirror_local_geometry(part)
    part.update(
        x=x,
        y=y,
        ang=ang,
        layer=layer_id,
        side="Bottom" if bottom else "Top",
        local_mirror_pending=False,
    )
    # layer_id 是封装库相对层，layer 和 copper_layers 是实例的实际铜层。
    for pad in part.get("pads", []):
        layers = copper_layers(comp, pad)
        if len(layers) == 1:
            actual_bottom = (layers[0] == "Bottom") != flip
            pad["layer"] = 2 if actual_bottom else 1
            layers = ("Bottom" if actual_bottom else "Top",)
        pad["copper_layers"] = layers
    for item in (*part.get("pads", []), *part.get("holes", [])):
        if "lx" in item and "ly" in item:
            item.update(x=item["lx"], y=item["ly"])
        elif "dx" in item and "dy" in item:
            item.update(x=item["dx"], y=item["dy"])
        if "wx" in item or "wy" in item:
            item["wx"], item["wy"], _ = _feature_pose(item, (x, y, ang))
        if "world_angle" in item:
            item["world_angle"] = norm_angle(ang + item.get("pad_angle", 0))
    silk = part.get("silkscreen")
    if silk and "local_dy" in silk:
        if flip:
            silk["local_dy"] = -silk["local_dy"]
            if silk.get("layer") in (3, 4):
                silk["layer"] = 7 - silk["layer"]
        dx, dy = rot_pt(silk["local_dx"], silk["local_dy"], ang)
        old_ang = float(comp.get("ang", 0))
        offset = silk["angle"] + (old_ang if was_bottom else -old_ang)
        angle = norm_angle(offset + (-ang if bottom else ang))
        silk.update(
            x=plan_mil(x + dx),
            y=plan_mil(y + dy),
            angle=angle,
            local_angle_offset=norm_angle(angle - ang),
        )
    return part


def layout_geometry(board: dict[str, Any]) -> dict[str, Any]:
    """归档快照保留封装原坐标，直接审计时按布局入口约定投影一次。"""
    if not any(p.get("local_mirror_pending") for p in board["components"]):
        return board
    components = []
    for p in board["components"]:
        if p.get("local_mirror_pending"):
            p = dict(
                p, pads=[dict(q) for q in p["pads"]], holes=[dict(q) for q in p.get("holes", [])]
            )
            _orient_bottom(p)
        components.append(p)
    return dict(board, components=components)


def world_bbox(
    local_bbox: list[float] | tuple[float, float, float, float],
    x: float,
    y: float,
    ang_deg: float,
) -> tuple[float, float, float, float]:
    corners = (
        rot_pt(local_bbox[0], local_bbox[1], ang_deg),
        rot_pt(local_bbox[0], local_bbox[3], ang_deg),
        rot_pt(local_bbox[2], local_bbox[1], ang_deg),
        rot_pt(local_bbox[2], local_bbox[3], ang_deg),
    )
    xs = [x + px for px, _ in corners]
    ys = [y + py for _, py in corners]
    return (min(xs), min(ys), max(xs), max(ys))


_BOTH = ("Top", "Bottom")
Pose = tuple[float, float, float]
Row = dict[str, Any]


def copper_layers(part: Row, pad: Row) -> tuple[str, ...]:
    if (
        pad.get("through_hole")
        or pad.get("is_through_hole")
        or pad.get("layer_id") in (11, 12, "Multi")
        or pad.get("layer") in (11, 12, "Multi")
        or pad.get("hole_w", 0) > 0
        or pad.get("hole_h", 0) > 0
    ):
        return _BOTH
    if pad.get("copper_layers"):
        return tuple(pad["copper_layers"])
    if pad.get("layer") in (1, 2):
        return ("Bottom" if pad["layer"] == 2 else "Top",)
    side = part.get("side", "Bottom" if part.get("layer") == 2 else "Top")
    bottom = (side == "Bottom") != (pad.get("layer_id") == 2)
    return ("Bottom" if bottom else "Top",)


def _dimensions(pad: Row, drill: bool) -> tuple[float, float, str]:
    if drill:
        w, h = pad.get("hole_w", 0), pad.get("hole_h", 0)
        shape = "ELLIPSE" if pad.get("hole_type") == "ELLIPSE" else "OVAL"
        return w or h, h or w, shape
    return (
        float(pad.get("copper_w") or pad.get("w") or 30),
        float(pad.get("copper_h") or pad.get("h") or 30),
        pad.get("shape", "RECT"),
    )


def _project(w: float, h: float, shape: str, angle: float) -> float:
    """矩形、椭圆和两端半圆的长圆形沿给定方向的投影长度。"""
    if angle % 90 == 0:
        return h if angle % 180 else w
    t = math.radians(angle)
    c, s = abs(math.cos(t)), abs(math.sin(t))
    if shape == "ELLIPSE":
        return math.hypot(w * c, h * s)
    diameter = min(w, h) if shape == "OVAL" else 0.0
    return (w - diameter) * c + (h - diameter) * s + diameter


def _feature_pose(pad: Row, pose: Pose, drill: bool = False) -> Pose:
    cx, cy, ang = pose
    px, py = pad["x"], pad["y"]
    angle = pad.get("pad_angle", 0)
    if drill:
        px = pad.get("hole_x", pad.get("slot_x", px))
        py = pad.get("hole_y", pad.get("slot_y", py))
        angle = pad.get("hole_angle", angle)
    rx, ry = rot_pt(px, py, ang)
    return cx + rx, cy + ry, ang + angle


def _feature_box(center: Pose, dims: tuple[float, float, str]) -> Box:
    x, y, angle = center
    dx = _project(*dims, angle) / 2
    dy = _project(*dims, angle - 90) / 2
    return x - dx, y - dy, x + dx, y + dy


def pad_world_bbox(pad: Row, cx: float, cy: float, comp_ang_deg: float) -> Box:
    return _feature_box(_feature_pose(pad, (cx, cy, comp_ang_deg)), _dimensions(pad, False))


def hole_world_bbox(hole: Row, cx: float, cy: float, comp_ang_deg: float) -> Box:
    return _feature_box(_feature_pose(hole, (cx, cy, comp_ang_deg), True), _dimensions(hole, True))


class _Feature(NamedTuple):
    kind: str
    num: str
    net: str
    layers: tuple[str, ...]
    box: Box
    dims: tuple[float, float, str]
    angle: float


def physical_features(part: Row, pose: Pose) -> list[_Feature]:
    side = part.get("side", "Top")
    body = world_bbox(part.get("body_bbox") or part["bbox"], *pose)
    dims = (body[2] - body[0], body[3] - body[1], "RECT")
    items = [_Feature("body", "", "", (side,), body, dims, 0)]
    pads = part.get("pads", [])
    for index, pad in enumerate([*pads, *part.get("holes", [])]):
        num = str(pad.get("num") or pad.get("id") or "")
        net = str(pad.get("net") or "").strip()
        if index < len(pads):
            center = _feature_pose(pad, pose)
            dims = _dimensions(pad, False)
            items.append(
                _Feature(
                    "pad",
                    num,
                    net,
                    copper_layers(part, pad),
                    _feature_box(center, dims),
                    dims,
                    center[2],
                )
            )
        if pad.get("hole_w") or pad.get("hole_h"):
            dims = _dimensions(pad, True)
            center = _feature_pose(pad, pose, True)
            items.append(
                _Feature("hole", num, net, _BOTH, _feature_box(center, dims), dims, center[2])
            )
    return items


def feature_envelope(features: list[_Feature]) -> Box:
    return (
        min(f.box[0] for f in features),
        min(f.box[1] for f in features),
        max(f.box[2] for f in features),
        max(f.box[3] for f in features),
    )


def _core(f: _Feature) -> tuple[Box, float] | None:
    """正交矩形、圆、长圆都可化为轴对齐矩形/线段/点外扩一个半径。"""
    w, h, shape = f.dims
    if (f.angle % 90 and not (shape in ("ELLIPSE", "OVAL") and w == h)) or (
        shape == "ELLIPSE" and w != h
    ):
        return None
    r = min(w, h) / 2 if shape in ("ELLIPSE", "OVAL") else 0.0
    a, b, c, d = f.box
    return (a + r, b + r, c - r, d - r), r


def _feature_gap(a: _Feature, b: _Feature) -> float:
    ca, cb = _core(a), _core(b)
    if ca and cb:
        return box_gap(ca[0], cb[0]) - ca[1] - cb[1]
    # 凸形外缘有符号距离是所有方向上投影间隙的最大值。沿矩形法线
    # 分段，避免漏过斜焊盘边线；椭圆用自身支撑半径，不以外接框代替。
    dx, dy = ((b.box[k] + b.box[k + 2] - a.box[k] - a.box[k + 2]) / 2 for k in (0, 1))

    def separation(t: float) -> float:
        rad = math.radians(t)
        return (
            dx * math.cos(rad)
            + dy * math.sin(rad)
            - (_project(*a.dims, t - a.angle) + _project(*b.dims, t - b.angle)) / 2
        )

    axes = sorted({0.0, 360.0, *((f.angle + k * 90) % 360 for f in (a, b) for k in range(4))})
    best = max(map(separation, axes))
    for lo, hi in pairwise(axes):
        for _ in range(52):
            u, v = (2 * lo + hi) / 3, (lo + 2 * hi) / 3
            if separation(u) < separation(v):
                lo = u
            else:
                hi = v
        best = max(best, separation((lo + hi) / 2))
    return best


def feature_gaps(
    left: list[_Feature], right: list[_Feature], clearance: float, *, limit: float = math.inf
) -> Iterator[tuple[_Feature, _Feature, float, float]]:
    """只比较共享表面的图元。包围盒仅用于排除远处的候选。"""
    cross = left[0].layers != right[0].layers
    for a in left:
        for b in right:
            if not any(layer in b.layers for layer in a.layers):
                continue
            lower = box_gap(a.box, b.box)
            if lower > limit:
                continue
            required = 0.0
            if cross:
                # 同网也须留装配净距。异网及无网同时满足布局铜距。
                same_net = bool(a.net and a.net == b.net)
                required = 10.0 if same_net else max(10.0, clearance)
            yield a, b, _feature_gap(a, b), required


def cross_side_blocked(left: list[_Feature], right: list[_Feature], clearance: float) -> bool:
    return any(
        gap < required
        for _, _, gap, required in feature_gaps(left, right, clearance, limit=max(10.0, clearance))
    )


def _silk_obstacles(
    comps: dict[str, Row], poses: dict[str, Pose]
) -> dict[str, list[tuple[str, Box]]]:
    obstacles: dict[str, list[tuple[str, Box]]] = defaultdict(list)
    for des, part in comps.items():
        for f in physical_features(part, poses[des])[1:]:
            for side in f.layers:
                label = f"{des}.{f.num}" + (":hole" if f.kind == "hole" else "")
                obstacles[side].append((label, f.box))
    return obstacles


def box_gap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    dx = max(0.0, max(a[0] - b[2], b[0] - a[2]))
    dy = max(0.0, max(a[1] - b[3], b[1] - a[3]))
    if dx > 0.0 or dy > 0.0:
        return math.hypot(dx, dy)
    ox = min(a[2] - b[0], b[2] - a[0])
    oy = min(a[3] - b[1], b[3] - a[1])
    return -min(ox, oy)


def _text_visual_units(text: str) -> float:
    """估算文字在嘉立创矢量字体下的相对宽度（留足保守余量，避免画布实渲染偏宽导致肉眼重叠）。"""
    units = 0.0
    for ch in text:
        if ord(ch) > 127:
            units += 1.25
        elif ch in "1ilI.,":
            units += 0.62
        else:
            units += 0.86
    return max(0.9, units)


def _origin_center_offset(origin: str, w: float, h: float) -> tuple[float, float]:
    """返回从嘉立创文本锚点 (origin) 指向文本矩形中心的局部偏移 (ox, oy)。

    完整支持嘉立创 4.x 9 宫格枚举（CENTER_MIDDLE / LEFT_BOTTOM / LEFT_MIDDLE / LEFT_TOP /
    CENTER_BOTTOM / CENTER_TOP / RIGHT_BOTTOM / RIGHT_MIDDLE / RIGHT_TOP）以及简写 CENTER。
    """
    norm = str(origin or "LEFT_BOTTOM").strip().upper()
    if norm in ("CENTER", "CENTER_MIDDLE", "MIDDLE_CENTER"):
        return (0.0, 0.0)
    parts = set(norm.split("_"))
    if "CENTER" in parts:
        ox = 0.0
    elif "RIGHT" in parts:
        ox = -w / 2.0
    else:  # LEFT 或默认
        ox = w / 2.0

    if "MIDDLE" in parts:
        oy = 0.0
    elif "TOP" in parts:
        oy = -h / 2.0
    else:  # BOTTOM 或默认
        oy = h / 2.0
    return (ox, oy)


class _TextFrame(NamedTuple):
    """同一文字、字号与阅读方向只计算一次锚点和外框，试移时只平移。"""

    dx: float
    dy: float
    box: Box

    def anchor(self, cx: float, cy: float, layer: int) -> tuple[float, float]:
        return plan_mil(cx + self.dx if layer == 4 else cx - self.dx), plan_mil(cy - self.dy)

    def bounds(self, x: float, y: float, layer: int) -> Box:
        left, bottom, right, top = self.box
        a, b = x + left, x + right
        if layer == 4:
            a, b = 2 * x - b, 2 * x - a
        return a, y + bottom, b, y + top


def _text_frame(text: str, angle: float, size: float, stroke: float, origin: str) -> _TextFrame:
    w = _text_visual_units(text) * size + stroke
    h = size * 1.12 + stroke
    ox, oy = _origin_center_offset(origin, w, h)
    lb = (ox - w / 2.0, oy - h / 2.0, ox + w / 2.0, oy + h / 2.0)
    return _TextFrame(*rot_pt(ox, oy, angle), world_bbox(lb, 0, 0, angle))


def silkscreen_world_bbox(
    text: str,
    x: float,
    y: float,
    angle_deg: float,
    font_size: float,
    stroke_width: float = 6.0,
    origin: str = "LEFT_BOTTOM",
    layer: int = 3,
) -> tuple[float, float, float, float]:
    """按锚点和角度估算文字外框。底面从背视方向旋转后，沿锚点反射 X。"""
    return _text_frame(text, angle_deg, font_size, stroke_width, origin).bounds(x, y, layer)


def _anchor_from_center(
    cx: float,
    cy: float,
    text: str,
    angle_deg: float,
    font_size: float,
    stroke_width: float = 6.0,
    origin: str = "LEFT_BOTTOM",
    layer: int = 3,
) -> tuple[float, float]:
    """给定希望的丝印矩形中心点，反算嘉立创 9 宫格 `origin` 对应的精确锚点 (x, y)。"""
    return _text_frame(text, angle_deg, font_size, stroke_width, origin).anchor(cx, cy, layer)


def fixed_text_boxes(board: Row, *, labels: set[str] | None = None) -> list[Row]:
    """板级文字和指定可见位号的估算框。编号与原生 Gerber 文字归因一致。"""
    entries = [(f"#{i}", item) for i, item in enumerate(board.get("board_strings") or [])]
    if labels:
        for comp in board.get("components", []):
            silk = comp.get("silkscreen")
            if comp["des"] in labels and silk and silk.get("visible"):
                entries.append((comp["des"], silk))
    result = []
    for ref, item in entries:
        text = str(item.get("text") or (ref if labels and ref in labels else "")).strip()
        layer = int(item.get("layer") or 3)
        if not text or layer not in (3, 4) or item.get("visible") is False:
            continue
        size = float(item.get("font_size", 40))
        stroke = float(item.get("stroke_width", 6))
        angle = float(item.get("angle", 0))
        bounds = silkscreen_world_bbox(
            text,
            float(item.get("x", 0)),
            float(item.get("y", 0)),
            angle,
            size,
            stroke,
            str(item.get("origin") or "LEFT_BOTTOM"),
            layer,
        )
        result.append(
            dict(
                ref=ref,
                string_id=item.get("id") or item.get("attr_id"),
                text=text,
                layer=layer,
                side="Top" if layer == 3 else "Bottom",
                box=bounds,
                angle=angle if layer == 3 else -angle,
                width_mil=_text_visual_units(text) * size + stroke,
                height_mil=size * 1.12 + stroke,
            )
        )
    return result


def _fixed_text_risks(board: Row, features: dict[str, list[_Feature]]) -> list[Row]:
    """按实际焊盘形状与旋转文字框筛查，不把字框当成笔画或阻焊实测。"""
    guard = 2.0  # 沿用位号与焊盘的预筛间距，不代表制版时的阻焊扩展量。
    hits = []
    for s in fixed_text_boxes(board):
        box = s["box"]
        text = _Feature(
            "text",
            s["ref"],
            "",
            (s["side"],),
            box,
            (s["width_mil"], s["height_mil"], "RECT"),
            s["angle"],
        )
        for des, items in features.items():
            for f in items[1:]:
                if s["side"] not in f.layers or box_gap(box, f.box) >= guard:
                    continue
                gap = _feature_gap(text, f)
                if gap >= guard:
                    continue
                # 各方向为独立选项，只说明离开此字框要移多少，不代表整板可放。
                offsets = sorted(
                    (math.ceil(delta * 10) / 10, direction)
                    for direction, delta in (
                        ("左", f.box[2] - box[0] + guard),
                        ("右", box[2] - f.box[0] + guard),
                        ("下", f.box[3] - box[1] + guard),
                        ("上", box[3] - f.box[1] + guard),
                    )
                )
                name = "焊盘" if f.kind == "pad" else "孔"
                options = "或".join(f"向{d} {n:g}" for n, d in offsets[:2])
                hint = (
                    f"{s['ref']} {s['text']} 可能压到 {des}.{f.num} {name}，"
                    f"仅避让此字框可试{options} mil，另需复查邻件及实际 Gerber"
                )
                hits.append(
                    dict(
                        ref=s["ref"],
                        string_id=s["string_id"],
                        text=s["text"],
                        layer=s["layer"],
                        side=s["side"],
                        designator=des,
                        pad=f.num,
                        feature=f.kind,
                        net=f.net,
                        gap_mil=round(gap, 4),
                        screening_gap_mil=guard,
                        verified=False,
                        suggestion=hint,
                    )
                )
    return sorted(hits, key=lambda hit: hit["gap_mil"])


def fixed_text_risk_delta(before_audit: Row, candidate_audit: Row) -> dict[str, list[Row]]:
    """同一板面、同一独立文字与焊盘或孔逐项对照，不能只抵消总数。"""

    def key(hit: Row) -> tuple[Any, ...]:
        return (
            hit.get("string_id") or hit["ref"],
            hit["text"],
            hit["layer"],
            hit["designator"],
            hit["pad"],
            hit["feature"],
        )

    previous: dict[tuple[Any, ...], list[float]] = defaultdict(list)
    for item in before_audit.get("fixed_text_risks", []):
        previous[key(item)].append(item["gap_mil"])
    for values in previous.values():
        values.sort(reverse=True)
    result: dict[str, list[Row]] = dict(new=[], worsened=[], preexisting=[])
    for item in sorted(candidate_audit.get("fixed_text_risks", []), key=lambda x: x["gap_mil"]):
        matched = previous.get(key(item))
        if not matched:
            result["new"].append(item)
        else:
            gap = matched.pop()
            if item["gap_mil"] < gap:
                result["worsened"].append(dict(item, before_gap_mil=gap))
            else:
                result["preexisting"].append(item)
    return result


# ---------------------------------------------------------------------------
# 1. 通用 `.epro2` 归档解析（零芯片型号硬编码）
# ---------------------------------------------------------------------------


def _iter_jsonl_records(raw_text: str) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for line in raw_text.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            item = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(item, list) and item:
            rows.append(item)
    return rows


def _parse_footprint_text(raw_text: str) -> dict[str, Any]:
    """解析单个 `.efoo` 封装文本，提取精确焊盘偏移与全封装 fullBBox。"""
    xs: list[float] = []
    ys: list[float] = []
    pads: list[dict[str, Any]] = []
    for row in _iter_jsonl_records(raw_text):
        kind = row[0]
        if kind == "PAD" and len(row) >= 13:
            # 嘉立创 .efoo PAD 格式兼容列表与字典
            pad_id = str(row[1])
            pnum = str(row[6] or pad_id)
            px = float(row[7] or 0.0)
            py = float(row[8] or 0.0)
            pad_ang = float(row[9] or 0.0)
            hole = row[10] if len(row) > 10 else None
            dp = row[11] if len(row) > 11 else None
            pw, ph = 30.0, 30.0
            if isinstance(dp, list) and len(dp) >= 3:
                nums = [float(v) for v in dp[1:] if isinstance(v, (int, float))]
                if len(nums) >= 2:
                    pw, ph = nums[0], nums[1]
                elif len(nums) == 1:
                    pw = ph = nums[0]
            elif isinstance(dp, dict):
                pw = float(dp.get("width", 30.0) or 30.0)
                ph = float(dp.get("height", 30.0) or 30.0)
            layer = int(row[5] or 1)
            # 嘉立创 4.x 真实 Gerber GTL 核验：defaultPad 尺寸仅按 padAngle 旋转，不叠加 relativeAngle
            angle = pad_ang
            shape = str(
                dp[0]
                if isinstance(dp, list) and dp
                else dp.get("padType")
                if isinstance(dp, dict)
                else "RECT"
            )
            hw, hh = 0.0, 0.0
            if isinstance(hole, list):
                hnums = [float(v) for v in hole[1:] if isinstance(v, (int, float))]
                if hnums:
                    hw, hh = hnums[0], hnums[-1]
            elif isinstance(hole, dict):
                hw, hh = float(hole.get("width") or 0), float(hole.get("height") or 0)
            pad = dict(
                id=pad_id,
                num=pnum,
                x=px,
                y=py,
                layer_id=layer,
                through_hole=layer == 12 or hw > 0 or hh > 0,
                hole_w=hw,
                hole_h=hh,
                pad_angle=angle,
                shape=shape,
                copper_w=pw,
                copper_h=ph,
            )
            pw, ph = (
                max(_project(*_dimensions(pad, drill), axis) for drill in (False, True))
                for axis in (angle, angle - 90)
            )
            pads.append(dict(pad, w=round(pw, 2), h=round(ph, 2)))
            xs.extend([px - pw / 2.0, px + pw / 2.0])
            ys.extend([py - ph / 2.0, py + ph / 2.0])
        elif kind in ("LINE", "ARC") and len(row) >= 9:
            try:
                sx, sy, ex, ey = float(row[5]), float(row[6]), float(row[7]), float(row[8])
                xs.extend([sx, ex])
                ys.extend([sy, ey])
            except (TypeError, ValueError):
                pass
        elif kind in ("POLY", "FILL", "REGION") and len(row) >= 7:
            path = (
                row[6]
                if isinstance(row[6], list)
                else (row[5] if isinstance(row[5], list) else None)
            )
            if isinstance(path, list):
                if path and path[0] == "R":
                    nums = [float(v) for v in path[1:] if isinstance(v, (int, float))]
                    if len(nums) >= 4:
                        xs.extend([nums[0], nums[0] + nums[2]])
                        ys.extend([nums[1], nums[1] - nums[3]])
                else:
                    nums = [float(v) for v in path if isinstance(v, (int, float))]
                    for i in range(0, len(nums) - 1, 2):
                        xs.append(nums[i])
                        ys.append(nums[i + 1])
    if not xs:
        bbox = [-50.0, -50.0, 50.0, 50.0]
    else:
        bbox = [round(min(xs), 2), round(min(ys), 2), round(max(xs), 2), round(max(ys), 2)]
    return {
        "bbox": bbox,
        "w": round(bbox[2] - bbox[0], 2),
        "h": round(bbox[3] - bbox[1], 2),
        "pads": pads,
    }


def _find_footprint_uuid_by_records(
    fp_geom: dict[str, dict[str, Any]],
    dev_attrs: dict[str, Any],
    dev_name: str,
    comp_attrs: dict[str, Any],
    pad_count: int,
) -> str | None:
    cand = str(dev_attrs.get("Footprint") or comp_attrs.get("Footprint") or "")
    if cand in fp_geom:
        return cand
    # 按封装库内焊盘数量与常见命名特征次级匹配
    if pad_count == 1:
        one_pad = [u for u, g in fp_geom.items() if len(g["pads"]) == 1]
        if len(one_pad) == 1:
            return one_pad[0]
    if "LED" in dev_name.upper() or "0805" in dev_name:
        two_pad = [
            (u, g)
            for u, g in fp_geom.items()
            if len(g["pads"]) == 2 and 120.0 <= g["w"] <= 190.0 and 60.0 <= g["h"] <= 105.0
        ]
        if two_pad:
            return sorted(two_pad, key=lambda kv: abs(kv[1]["w"] - 160.0))[0][0]
    return None


def parse_epro2_board(
    epro2_path: Path,
    *,
    project_uuid: str = "",
    project_name: str = "",
) -> dict[str, Any]:
    """纯离线只读解析任意嘉立创 Pro `.epro2` 归档，生成统一通用板级研究数据包。"""
    raw_bytes = epro2_path.read_bytes()
    archive_sha = hashlib.sha256(raw_bytes).hexdigest()

    with zipfile.ZipFile(epro2_path) as zf:
        names = zf.namelist()
        project_meta: dict[str, Any] = {}
        if "project.json" in names:
            try:
                project_meta = json.loads(zf.read("project.json").decode("utf-8"))
            except Exception:
                project_meta = {}

        dev_info: dict[str, dict[str, Any]] = {}
        fp_geom: dict[str, dict[str, Any]] = {}
        pcb_files: list[str] = []

        for name in names:
            if name.startswith("DEVICE/"):
                u = Path(name).stem
                try:
                    dev_info[u] = json.loads(zf.read(name).decode("utf-8"))
                except Exception:
                    pass
            elif name.startswith("FOOTPRINT/") and name.endswith(".efoo"):
                u = Path(name).stem
                fp_geom[u] = _parse_footprint_text(zf.read(name).decode("utf-8"))
            elif name.startswith("PCB/") and name.endswith(".epcb"):
                pcb_files.append(name)

        if not pcb_files:
            raise ValueError(f"归档 {epro2_path} 中未找到 PCB/*.epcb 文档")
        # 优先选择记录数最多的主 PCB 文档（与 CBB 定义板隔离）
        best_pcb_name = max(pcb_files, key=lambda n: len(zf.read(n)))
        pcb_uuid = Path(best_pcb_name).stem
        pcb_rows = _iter_jsonl_records(zf.read(best_pcb_name).decode("utf-8"))

    # 解析 PCB 内的 COMPONENT、ATTR、PAD_NET、POLY(BOARD_OUTLINE)、LINE/VIA/POUR
    attrs_by_comp: dict[str, dict[str, Any]] = defaultdict(dict)
    designator_attrs: dict[str, dict[str, Any]] = {}
    pad_nets_by_comp: dict[str, dict[str, str]] = defaultdict(dict)
    pad_net_by_local: dict[tuple[str, str], str] = {}
    outline_rows: list[tuple[str, dict[str, Any]]] = []
    routing_counts = {"lines": 0, "arcs": 0, "vias": 0, "pours": 0}
    comp_rows_raw: list[list[Any]] = []

    for row in pcb_rows:
        kind = row[0]
        if kind == "COMPONENT" and len(row) >= 10:
            comp_rows_raw.append(row)
        elif kind == "ATTR" and len(row) >= 10:
            attr_id = str(row[1])
            parent_pid = str(row[4] or "")
            layer_id = int(row[5]) if isinstance(row[5], (int, float)) else 3
            ax = float(row[6] or 0.0)
            ay = float(row[7] or 0.0)
            key = str(row[8] or "")
            val = row[9]
            if parent_pid and key:
                attrs_by_comp[parent_pid][key] = val
            if key == "Designator" and parent_pid:
                val_visible = bool(row[11]) if len(row) > 11 else True
                font_size = (
                    float(row[13] or 45.0)
                    if len(row) > 13 and isinstance(row[13], (int, float))
                    else 45.0
                )
                stroke_w = (
                    float(row[14] or 6.0)
                    if len(row) > 14 and isinstance(row[14], (int, float))
                    else 6.0
                )
                origin = (
                    str(row[17] or "LEFT_BOTTOM") if len(row) > 17 and row[17] else "LEFT_BOTTOM"
                )
                angle = (
                    float(row[18] or 0.0)
                    if len(row) > 18 and isinstance(row[18], (int, float))
                    else 0.0
                )
                designator_attrs[parent_pid] = {
                    "attr_id": attr_id,
                    "parent_pid": parent_pid,
                    "text": str(val or ""),
                    "x": round(ax, 4),
                    "y": round(ay, 4),
                    "angle": round(angle, 4),
                    "layer": layer_id,
                    "visible": val_visible,
                    "font_size": font_size,
                    "stroke_width": stroke_w,
                    "origin": origin,
                }
        elif kind == "PAD_NET" and len(row) >= 6:
            cid = str(row[1])
            pnum = str(row[2])
            plid = str(row[3])
            net = str(row[5] or "")
            pad_nets_by_comp[cid][pnum] = net
            pad_net_by_local[(cid, plid)] = net
        elif kind == "BOARD":
            outline_rows.append((kind, {"path": row[2] if len(row) > 2 else None}))
        elif kind in ("POLY", "LINE", "ARC", "CIRCLE"):
            layer_id = row[4] if len(row) > 4 else 0
            poly_type = row[10] if kind == "POLY" and len(row) > 10 else None
            if layer_id == 11 or poly_type == "BOARD_OUTLINE":
                fields: dict[str, Any] = dict(layerId=layer_id, polyType=poly_type)
                if kind == "POLY":
                    fields["path"] = row[6] if len(row) > 6 else None
                elif kind == "CIRCLE" and len(row) >= 8:
                    fields.update(cx=row[5], cy=row[6], r=row[7])
                elif len(row) >= 9:
                    fields.update(startX=row[5], startY=row[6], endX=row[7], endY=row[8])
                    if kind == "ARC" and len(row) > 9:
                        fields["angle"] = row[9]
                outline_rows.append((kind, fields))
            elif layer_id in (1, 2) and kind in ("LINE", "ARC"):
                routing_counts["lines" if kind == "LINE" else "arcs"] += 1
        elif kind == "VIA":
            routing_counts["vias"] += 1
        elif kind in ("POUR", "POURED"):
            routing_counts["pours"] += 1

    components: list[dict[str, Any]] = []
    for row in comp_rows_raw:
        pid = str(row[1])
        layer_id = int(row[5]) if isinstance(row[5], (int, float)) else 1
        cx = round(float(row[6]), 4)
        cy = round(float(row[7]), 4)
        ang = round(float(row[8]), 4)
        raw_attrs = dict(row[9]) if isinstance(row[9], dict) else {}
        locked = bool(row[10]) if len(row) > 10 else False
        raw_attrs.update(attrs_by_comp.get(pid, {}))

        des = str(raw_attrs.get("Designator") or designator_attrs.get(pid, {}).get("text") or pid)
        uid = str(raw_attrs.get("Unique ID") or pid)
        dev_raw = raw_attrs.get("DeviceName") or ""
        dev_uuid, dev_name = "", ""
        if isinstance(dev_raw, str) and dev_raw.startswith("{"):
            try:
                dj = json.loads(dev_raw)
                dev_uuid = str(dj.get("uuid") or "")
                dev_name = str(dj.get("name") or "")
            except Exception:
                pass
        dev_attrs = dict(dev_info.get(dev_uuid, {}).get("attributes") or {})
        p_nets = dict(pad_nets_by_comp.get(pid, {}))
        fp_uuid = _find_footprint_uuid_by_records(
            fp_geom, dev_attrs, dev_name, raw_attrs, len(p_nets)
        )
        fg = fp_geom.get(
            fp_uuid or "", {"bbox": [-60.0, -60.0, 60.0, 60.0], "w": 120.0, "h": 120.0, "pads": []}
        )

        pads_enriched = []
        for pad in fg["pads"]:
            net = pad_net_by_local.get((pid, pad["id"])) or p_nets.get(pad["num"]) or ""
            layers = copper_layers({"side": "Bottom" if layer_id == 2 else "Top"}, pad)
            pads_enriched.append({**pad, "net": net, "copper_layers": layers})

        silk = designator_attrs.get(pid)
        silk_rel: dict[str, Any] | None = None
        if silk is not None:
            # 计算丝印相对于器件原点的局部偏移（便于器件移动/旋转时准确推演随动丝印位姿）
            dx, dy = silk["x"] - cx, silk["y"] - cy
            lx, ly = rot_pt(dx, dy, -ang)
            silk_rel = {
                **silk,
                "local_dx": round(lx, 4),
                "local_dy": round(ly, 4),
                "local_angle_offset": round(norm_angle(silk["angle"] - ang), 4),
            }

        components.append(
            {
                "pid": pid,
                "uid": uid,
                "des": des,
                "dev_name": dev_name,
                "mpn": str(dev_attrs.get("Manufacturer Part") or dev_name),
                "val": str(dev_attrs.get("Value") or raw_attrs.get("Value") or ""),
                "fp_uuid": fp_uuid or "",
                "fp_verified": fp_uuid in fp_geom,
                "x": cx,
                "y": cy,
                "ang": ang,
                "layer": layer_id,
                "side": "Bottom" if layer_id == 2 else "Top",
                "local_mirror_pending": layer_id == 2,
                "has_through_hole": any(p["through_hole"] for p in pads_enriched),
                "holes": [],
                "locked": locked,
                "bbox": list(fg["bbox"]),
                "w": fg["w"],
                "h": fg["h"],
                "pads": pads_enriched,
                "pin_nets": p_nets,
                "silkscreen": silk_rel,
            }
        )

    try:
        outline = extract_outline_records(outline_rows).as_dict()
    except (ValueError, KeyError, IndexError, TypeError, ArithmeticError):
        outline = unverified_outline()

    net_index: dict[str, list[str]] = defaultdict(list)
    for c in components:
        for pnum, net in c["pin_nets"].items():
            if net:
                net_index[net].append(f"{c['des']}.{pnum}")

    return {
        "schema": "generic_board_v1",
        "project_uuid": project_uuid or str(project_meta.get("uuid") or ""),
        "project_name": project_name or str(project_meta.get("friendlyName") or epro2_path.stem),
        "pcb_doc_uuid": pcb_uuid,
        "archive_sha256": archive_sha,
        "outline": outline,
        "outline_verified": "polygon_mil" in outline,
        "routing_summary": routing_counts,
        "component_count": len(components),
        "footprint_count": len(fp_geom),
        "verified_footprint_components": sum(1 for c in components if c["fp_verified"]),
        "visible_silkscreen_count": sum(
            1 for c in components if c["silkscreen"] and c["silkscreen"]["visible"]
        ),
        "net_count": len(net_index),
        "nets": {k: sorted(v) for k, v in sorted(net_index.items())},
        "components": sorted(components, key=lambda c: c["des"]),
    }


# ---------------------------------------------------------------------------
# 2. 丝印碰撞检测与独立自动丝印整理引擎（器件旋转与丝印阅读方向彻底解耦）
# ---------------------------------------------------------------------------


def _project_coupled_silkscreen(
    board: dict[str, Any],
    poses: dict[str, tuple[float, float, float]],
) -> dict[str, dict[str, Any]]:
    """推演丝印随器件一起平移/旋转后的默认位姿（未做丝印整理前的状态）。"""
    result: dict[str, dict[str, Any]] = {}
    for c in board["components"]:
        silk = c.get("silkscreen")
        if not silk or not silk.get("visible"):
            continue
        des = c["des"]
        cx, cy, ang = poses[des]
        rx, ry = rot_pt(float(silk["local_dx"]), float(silk["local_dy"]), ang)
        wx, wy = plan_mil(cx + rx), plan_mil(cy + ry)
        wang = norm_angle(ang + float(silk["local_angle_offset"]))
        if c.get("side") == "Bottom":
            wang = norm_angle(float(silk["angle"]) + float(c["ang"]) - ang)
        result[des] = {
            "attr_id": silk["attr_id"],
            "parent_pid": c["pid"],
            "designator": des,
            "text": silk["text"] or des,
            "x": wx,
            "y": wy,
            "angle": wang,
            "font_size": float(silk["font_size"]),
            "stroke_width": float(silk["stroke_width"]),
            "origin": silk["origin"],
            "layer": int(silk["layer"]),
        }
    return result


def audit_silkscreen_state(
    board: dict[str, Any],
    poses: dict[str, tuple[float, float, float]],
    silk_poses: dict[str, dict[str, Any]],
    *,
    min_silk_gap_mil: float = 6.0,
    board_margin_mil: float = 8.0,
) -> dict[str, Any]:
    """对全部可见位号丝印进行确定性几何审计：倒置、丝印重叠、压焊盘、本体遮挡、越界。"""
    board = layout_geometry(board)
    outline = board["outline"]
    comps = {c["des"]: c for c in board["components"]}
    body_boxes = {des: world_bbox(c["bbox"], *poses[des]) for des, c in comps.items()}
    all_pads = _silk_obstacles(comps, poses)

    silk_boxes: dict[str, tuple[float, float, float, float]] = {}
    silk_layers: dict[str, int] = {}
    inverted_items: list[dict[str, Any]] = []
    oob_items: list[str] = []
    pad_hits: list[dict[str, Any]] = []
    body_hits: list[dict[str, Any]] = []
    angle_hist: dict[str, int] = defaultdict(int)

    board_str_boxes = fixed_text_boxes(board)

    for des, sp in sorted(silk_poses.items()):
        ang = norm_angle(sp["angle"])
        angle_hist[f"{ang:g}°"] += 1
        # 顶层丝印正向阅读方向应为 0° 或 90°
        if ang not in (0.0, 90.0):
            inverted_items.append({"designator": des, "angle": ang})

        silk_layers[des] = int(sp.get("layer", 3) or 3)
        sb = silkscreen_world_bbox(
            sp["text"],
            sp["x"],
            sp["y"],
            ang,
            sp["font_size"],
            sp["stroke_width"],
            sp["origin"],
            silk_layers[des],
        )
        silk_boxes[des] = sb
        if not inside_outline(sb, outline, board_margin_mil):
            oob_items.append(des)

        side = "Bottom" if silk_layers[des] == 4 else "Top"
        # 既有遮挡不能掩盖同一个位号与新增器件的第二处冲突。通孔铜环和
        # 钻孔都命中时，按同一引脚保留更小的净距，独立孔仍单列。
        pad_by_pin: dict[str, Row] = {}
        for pad_label, pb in all_pads[side]:
            gap = box_gap(sb, pb)
            if gap < 2.0:
                pin = pad_label.removesuffix(":hole")
                if pin not in pad_by_pin:
                    pad_by_pin[pin] = dict(designator=des, pad=pad_label, gap_mil=gap)
                else:
                    pad_by_pin[pin]["gap_mil"] = min(pad_by_pin[pin]["gap_mil"], gap)
        pad_hits.extend(pad_by_pin.values())

        for b_des, bb in body_boxes.items():
            gap = box_gap(sb, bb)
            if str(comps[b_des].get("side", "Top")).strip().lower() == side.lower() and gap < 0.0:
                body_hits.append({"designator": des, "occluded_by": b_des, "gap_mil": gap})

    silk_overlaps: list[dict[str, Any]] = []
    snames = sorted(silk_boxes)
    for i in range(len(snames)):
        for j in range(i + 1, len(snames)):
            if silk_layers[snames[i]] != silk_layers[snames[j]]:
                continue
            g = box_gap(silk_boxes[snames[i]], silk_boxes[snames[j]])
            if g < min_silk_gap_mil:
                silk_overlaps.append({"a": snames[i], "b": snames[j], "gap_mil": round(g, 2)})
    # 同层位号丝印与板级独立 STRING 丝印重叠亦计入丝印重叠缺陷！
    for des in snames:
        s_layer = silk_layers[des]
        sb = silk_boxes[des]
        for string in board_str_boxes:
            if string["layer"] != s_layer:
                continue
            g = box_gap(sb, string["box"])
            if g < min_silk_gap_mil:
                silk_overlaps.append(
                    dict(
                        a=des,
                        b=f"STRING:{string['text']}",
                        gap_mil=round(g, 2),
                        string_id=string["string_id"] or string["ref"],
                        layer=s_layer,
                    )
                )

    return {
        "visible_count": len(silk_poses),
        "angle_distribution": dict(sorted(angle_hist.items())),
        "inverted_count": len(inverted_items),
        "inverted_items": inverted_items,
        "silk_overlap_count": len(silk_overlaps),
        "silk_overlaps": silk_overlaps,
        "pad_overlap_count": len(pad_hits),
        "pad_overlaps": pad_hits,
        "body_occluded_count": len(body_hits),
        "body_occluded": body_hits,
        "oob_count": len(oob_items),
        "oob_items": oob_items,
    }


def _diagonal_silk_sites(cx: float, cy: float) -> Iterator[tuple[float, float, float, float]]:
    """密集模块四边可能都被占用，按搜索半径从近到远补搜对角空位。"""
    for distance in (*range(16, 289, 8), *range(304, 385, 16)):
        step = 4 if distance <= 288 else 8
        for offset in range(0, distance + 1, step):
            for dx, dy in ((distance, offset), (offset, distance)):
                for sx, sy in ((1, 1), (-1, 1), (1, -1), (-1, -1)):
                    for turn in (0.0, 90.0):
                        penalty = distance + offset * 0.3 + (22 if turn else 0)
                        yield cx + dx * sx, cy + dy * sy, turn, penalty


def _nearest_silk_sites(
    cx: float,
    cy: float,
    w: float,
    h: float,
    radius: float,
    outline: Row,
    margin: float,
    obstacles: list[tuple[Box, float]],
) -> Iterator[tuple[float, float]]:
    """按位号半宽、半高外扩障碍，在各边界列求距器件中心最近的可用纵坐标。"""
    xmin = max(outline["min_x"] + w + margin + 0.5, cx - radius)
    xmax = min(outline["max_x"] - w - margin - 0.5, cx + radius)
    ymin = max(outline["min_y"] + h + margin + 0.5, cy - radius)
    ymax = min(outline["max_y"] - h - margin - 0.5, cy + radius)
    if xmin > xmax or ymin > ymax:
        return
    spans = sorted(
        (b - h - g, t + h + g, a - w - g, r + w + g)
        for (a, b, r, t), g in obstacles
        if a - w - g < xmax and r + w + g > xmin and b - h - g < ymax and t + h + g > ymin
    )
    # 留出落格余量。每列按从下到上的顺序合并禁区，最后补上板边。
    eps = 0.05
    xs = {cx, xmin, xmax}
    for _, _, u, v in spans:
        xs.update((u - eps, v + eps))
    spans.append((ymax + eps, ymax + 1, xmin - 1, xmax + 1))
    for x in sorted(xs, key=lambda v: (abs(v - cx), v)):
        if not xmin <= x <= xmax:
            continue
        lo = ymin
        for y0, y1, x0, x1 in spans:
            if x0 < x < x1:
                if lo <= y0 - eps:
                    yield x, max(lo, min(cy, y0 - eps))
                lo = max(lo, y1 + eps)
                if lo > ymax:
                    break


def _tighten_silk(
    board: Row,
    poses: dict[str, Pose],
    silk: dict[str, Row],
    bodies: dict[str, Box],
    placed: dict[str, tuple[int, Box]],
    pads: dict[str, list[tuple[str, Box]]],
    strings: list[tuple[int, Box]],
    fixed: set[str],
    gap: float,
    margin: float,
    shrink: bool,
) -> None:
    """只回收远置位号，既有可行结果作为保底。固定文字、板面和净距保持不变。"""
    outline = board["outline"]
    sides = {p["des"]: str(p.get("side", "Top")).lower() for p in board["components"]}
    distances = {d: box_gap(bodies[d], p[1]) for d, p in placed.items() if d not in fixed}
    order = sorted(
        distances, key=lambda d: (-_text_visual_units(silk[d]["text"]), -distances[d], d)
    )
    for des in order:
        layer, old = placed[des]
        own = bodies[des]
        if distances[des] < 75:
            continue
        sp = silk[des]
        cx, cy = (own[0] + own[2]) / 2, (own[1] + own[3]) / 2
        side = "Bottom" if layer == 4 else "Top"
        obstacles = [(bb, 8.0) for d, bb in bodies.items() if sides[d] == side.lower()]
        obstacles.extend((bb, 12.0) for _, bb in pads[side])
        obstacles.extend(
            (bb, gap + 1)
            for d, (other_layer, bb) in placed.items()
            if other_layer == layer and d != des
        )
        obstacles.extend((bb, gap + 1) for other_layer, bb in strings if other_layer == layer)
        fs, sw = sp["font_size"], sp["stroke_width"]
        sizes = [(fs, sw)]
        if shrink:
            sizes += [(f, s) for f, s in ((32.0, 5.0), (26.0, 4.5), (24.0, 4.0)) if f < fs]
        old_anchor = math.dist(poses[des][:2], (sp["x"], sp["y"]))
        old_center = math.hypot((old[0] + old[2]) / 2 - cx, (old[1] + old[3]) / 2 - cy)
        # 三种距离均须减小。小幅收益优先保留既有位置、字号与水平阅读方向。
        best = old_center + distances[des] + 0.35 * old_anchor - 20
        text, origin = sp["text"], sp["origin"]
        for font, stroke in sizes:
            tw, th = _text_visual_units(text) * font + stroke, font * 1.12 + stroke
            for angle, w, h in ((0.0, tw / 2, th / 2), (90.0, th / 2, tw / 2)):
                frame = _text_frame(text, angle, font, stroke, origin)
                penalty = 3.5 * (fs - font) + (12 if angle else 0)
                sites = _nearest_silk_sites(cx, cy, w, h, old_center, outline, margin, obstacles)
                for x, y in sites:
                    dist = math.hypot(x - cx, y - cy)
                    if dist >= old_center or dist + penalty >= best:
                        continue
                    ax, ay = frame.anchor(x, y, layer)
                    anchor = math.dist(poses[des][:2], (ax, ay))
                    sb = frame.bounds(ax, ay, layer)
                    edge = box_gap(sb, own)
                    cost = dist + edge + 0.35 * anchor + penalty
                    if cost >= best or anchor >= old_anchor or edge >= distances[des]:
                        continue
                    if inside_outline(sb, outline, margin):
                        best = cost
                        silk[des] = dict(
                            sp, x=ax, y=ay, angle=angle, font_size=font, stroke_width=stroke
                        )
                        placed[des] = (layer, sb)


def _silk_site_cost(
    sb: Box,
    penalty: float,
    limit: float,
    *,
    owner: str,
    own: Box,
    min_gap: float,
    pads: list[tuple[str, Box]],
    labels: list[tuple[float, Box]],
    bodies: list[tuple[str, Box]],
    shrinking: bool = False,
) -> float:
    """正文字号和缩字搜索共用障碍计分。代价均非负，达到当前最优值即可停止。"""
    dist = max(0.0, box_gap(sb, own))
    if penalty + dist * 1.2 >= limit:
        return limit
    left, bottom, right, top = sb
    for _, pb in pads:
        if left - pb[2] >= 14 or pb[0] - right >= 14 or bottom - pb[3] >= 14 or pb[1] - top >= 14:
            continue
        gap = box_gap(sb, pb)
        if gap < 8.0:
            penalty += 20000.0 + (8.0 - gap) * 120.0
        elif gap < 14.0:
            penalty += (14.0 - gap) * 12.0
        if penalty >= limit:
            return limit
    for weight, other in labels:
        if (
            left - other[2] >= min_gap
            or other[0] - right >= min_gap
            or bottom - other[3] >= min_gap
            or other[1] - top >= min_gap
        ):
            continue
        gap = box_gap(sb, other)
        if gap < min_gap:
            penalty += weight + (min_gap - gap) * 100.0
            if penalty >= limit:
                return limit
    required = 4.0 if shrinking else max(4.0, min_gap)
    for des, body in bodies:
        if (
            left - body[2] >= required
            or body[0] - right >= required
            or bottom - body[3] >= required
            or body[1] - top >= required
        ):
            continue
        gap = box_gap(sb, body)
        if gap < 4.0:
            penalty += (900.0 if des == owner else 1600.0) + (4.0 - gap) * 15.0
        elif not shrinking and des != owner and gap < min_gap:
            penalty += min_gap - gap
        if penalty >= limit:
            return limit
    return penalty + dist * 1.2


def organize_silkscreen(
    board: dict[str, Any],
    poses: dict[str, tuple[float, float, float]],
    *,
    min_silk_gap_mil: float = 18.0,
    board_margin_mil: float = 14.0,
    fixed_labels: set[str] | None = None,
    allow_font_shrink: bool = False,
) -> dict[str, Any]:
    """独立自动丝印整理：统一阅读方向（仅 0°/90°），自动搜索无冲突紧邻空闲位。"""
    board = layout_geometry(board)
    outline = board["outline"]
    spec = from_outline(outline)
    comps = {c["des"]: c for c in board["components"]}
    before_silk = _project_coupled_silkscreen(board, poses)
    before_audit = audit_silkscreen_state(board, poses, before_silk)

    body_boxes = {des: world_bbox(c["bbox"], *poses[des]) for des, c in comps.items()}
    all_pads = _silk_obstacles(comps, poses)

    # 优先安排大器件和板边器件的丝印，再安排小阻容，减少高密度区互挤
    order = sorted(
        before_silk.keys(),
        key=lambda d: (
            -(body_boxes[d][2] - body_boxes[d][0]) * (body_boxes[d][3] - body_boxes[d][1]),
            d,
        ),
    )

    placed_boxes: dict[str, tuple[int, tuple[float, float, float, float]]] = {}
    after_silk: dict[str, dict[str, Any]] = {}

    # 预加载全部板级独立 STRING 丝印作为同层不可侵犯的固定障碍
    fixed_str_boxes = [(s["layer"], s["box"]) for s in fixed_text_boxes(board)]

    # 局部布局不重排非目标丝印。先放入固定障碍，再为目标件找位置。
    for des in sorted((fixed_labels or set()).intersection(before_silk)):
        sp = before_silk[des]
        placed_boxes[des] = (
            sp["layer"],
            silkscreen_world_bbox(
                sp["text"],
                sp["x"],
                sp["y"],
                sp["angle"],
                sp["font_size"],
                sp["stroke_width"],
                sp["origin"],
                sp["layer"],
            ),
        )
        after_silk[des] = sp
    for des in order:
        if des in after_silk:
            continue
        sp = before_silk[des]
        sp_layer = int(sp.get("layer", 3) or 3)
        bb = body_boxes[des]
        bx0, by0, bx1, by1 = bb
        bcx, bcy = (bx0 + bx1) / 2.0, (by0 + by1) / 2.0
        bw, bh = bx1 - bx0, by1 - by0
        text = sp["text"]
        fs = sp["font_size"]
        sw = sp["stroke_width"]
        orig = sp["origin"]

        # 生成围绕器件四周的候选（仅允许 0° 和 90°，彻底消灭倒置位号！）
        candidates: list[tuple[float, float, float, float]] = []
        # 优先 0°（水平阅读最舒适），其次 90°（适合竖长窄件两侧）
        for ang, ang_pen in ((0.0, 0.0), (90.0, 22.0)):
            tw = _text_visual_units(text) * fs + sw
            th = fs * 1.12 + sw
            rw, rh = (tw, th) if ang == 0.0 else (th, tw)
            for margin in (18.0, 34.0, 54.0, 78.0, 108.0, 145.0, 190.0, 245.0):
                # 1. 上方居中/偏左/偏右
                for dx in (0.0, -bw * 0.3, bw * 0.3, -bw * 0.65, bw * 0.65):
                    candidates.append(
                        (
                            bcx + dx,
                            by1 + margin + rh / 2.0,
                            ang,
                            ang_pen + margin * 0.4 + abs(dx) * 0.15,
                        )
                    )
                # 2. 下方居中/偏左/偏右
                for dx in (0.0, -bw * 0.3, bw * 0.3, -bw * 0.65, bw * 0.65):
                    candidates.append(
                        (
                            bcx + dx,
                            by0 - margin - rh / 2.0,
                            ang,
                            ang_pen + 4.0 + margin * 0.4 + abs(dx) * 0.15,
                        )
                    )
                # 3. 左侧/右侧
                for dy in (0.0, bh * 0.35, -bh * 0.35):
                    candidates.append(
                        (
                            bx0 - margin - rw / 2.0,
                            bcy + dy,
                            ang,
                            ang_pen + 8.0 + margin * 0.4 + abs(dy) * 0.15,
                        )
                    )
                    candidates.append(
                        (
                            bx1 + margin + rw / 2.0,
                            bcy + dy,
                            ang,
                            ang_pen + 8.0 + margin * 0.4 + abs(dy) * 0.15,
                        )
                    )
            # 兜底：若外部极度拥挤，允许中心区但避开焊盘（高惩罚）
            candidates.append((bcx, bcy, ang, ang_pen + 250.0))

        best_choice: tuple[float, float, float, tuple[float, float, float, float]] | None = None
        best_cost = 1e18

        side = "Bottom" if sp_layer == 4 else "Top"
        bodies = [
            (d, b)
            for d, b in body_boxes.items()
            if str(comps[d].get("side", "Top")).strip().lower() == side.lower()
        ]
        # 位号自身移动时，同层旧标签和板级文字的位置、计分权重不变。
        labels = [(15000.0, b) for layer, b in placed_boxes.values() if layer == sp_layer]
        labels.extend((18000.0, b) for layer, b in fixed_str_boxes if layer == sp_layer)
        frames = {angle: _text_frame(text, angle, fs, sw, orig) for angle in (0.0, 90.0)}
        sites = chain(candidates, _diagonal_silk_sites(bcx, bcy))
        for i, (tcx, tcy, ang, base_pen) in enumerate(sites):
            if i == len(candidates) and (
                best_choice is None
                or best_cost < 900
                # 位号与文字或焊盘相撞时，即使不压本体也应继续寻找对角空位。
                or (
                    best_cost < 15000
                    and not any(box_gap(best_choice[3], body) < 0 for _, body in bodies)
                )
            ):
                break
            if i >= len(candidates) and best_cost < max(abs(tcx - bcx), abs(tcy - bcy)):
                break
            if base_pen >= best_cost:
                continue
            frame = frames[ang]
            ax, ay = frame.anchor(tcx, tcy, sp_layer)
            sb = frame.bounds(ax, ay, sp_layer)
            if not box_inside_outline(sb, spec, board_margin_mil):
                base_pen += 50000.0
            cost = _silk_site_cost(
                sb,
                base_pen,
                best_cost,
                owner=des,
                own=bb,
                min_gap=min_silk_gap_mil,
                pads=all_pads[side],
                labels=labels,
                bodies=bodies,
            )
            if cost < best_cost:
                best_cost = cost
                best_choice = (ax, ay, ang, sb)
                if cost < 25.0:
                    break

        assert best_choice is not None
        ax, ay, ang, sb = best_choice
        chosen_fs = fs
        chosen_sw = sw
        # 若默认字号在极密集去耦区仍无法避免遮挡本体/焊盘/丝印，在允许自适应缩字时按嘉立创可清晰印刷下限（32mil/5mil -> 26mil/4.5mil -> 24mil/4mil）自动重搜
        if allow_font_shrink and best_cost >= 900.0:
            shrink_tiers = [(32.0, 5.0), (26.0, 4.5), (24.0, 4.0)]
            for try_fs, try_sw in shrink_tiers:
                if try_fs > fs:
                    continue
                sub_best: tuple[float, float, float, tuple[float, float, float, float]] | None = (
                    None
                )
                sub_cost = best_cost
                sub_cands: list[tuple[float, float, float, float]] = []
                for s_ang, s_ang_pen in ((0.0, 0.0), (90.0, 22.0)):
                    stw = _text_visual_units(text) * try_fs + try_sw
                    sth = try_fs * 1.12 + try_sw
                    srw, srh = (stw, sth) if s_ang == 0.0 else (sth, stw)
                    for margin in (8.0, 16.0, 28.0, 44.0, 66.0, 94.0, 130.0, 175.0, 230.0, 295.0):
                        for dx in (0.0, -bw * 0.4, bw * 0.4, -bw * 0.8, bw * 0.8):
                            sub_cands.append(
                                (
                                    bcx + dx,
                                    by1 + margin + srh / 2.0,
                                    s_ang,
                                    s_ang_pen + margin * 0.4 + abs(dx) * 0.15,
                                )
                            )
                            sub_cands.append(
                                (
                                    bcx + dx,
                                    by0 - margin - srh / 2.0,
                                    s_ang,
                                    s_ang_pen + 4.0 + margin * 0.4 + abs(dx) * 0.15,
                                )
                            )
                        for dy in (0.0, bh * 0.4, -bh * 0.4):
                            sub_cands.append(
                                (
                                    bx0 - margin - srw / 2.0,
                                    bcy + dy,
                                    s_ang,
                                    s_ang_pen + 8.0 + margin * 0.4 + abs(dy) * 0.15,
                                )
                            )
                            sub_cands.append(
                                (
                                    bx1 + margin + srw / 2.0,
                                    bcy + dy,
                                    s_ang,
                                    s_ang_pen + 8.0 + margin * 0.4 + abs(dy) * 0.15,
                                )
                            )
                frames = {a: _text_frame(text, a, try_fs, try_sw, orig) for a in (0.0, 90.0)}
                for idx_s, (tcx, tcy, tang, tpen) in enumerate(
                    chain(sub_cands, _diagonal_silk_sites(bcx, bcy))
                ):
                    if idx_s == len(sub_cands) and sub_best is not None and sub_cost < 900.0:
                        break
                    if idx_s >= len(sub_cands) and sub_cost < max(abs(tcx - bcx), abs(tcy - bcy)):
                        break
                    if tpen >= sub_cost:
                        continue
                    frame = frames[tang]
                    tax, tay = frame.anchor(tcx, tcy, sp_layer)
                    tsb = frame.bounds(tax, tay, sp_layer)
                    if not box_inside_outline(tsb, spec, board_margin_mil):
                        tpen += 50000.0
                    tc = _silk_site_cost(
                        tsb,
                        tpen,
                        sub_cost,
                        owner=des,
                        own=bb,
                        min_gap=min_silk_gap_mil,
                        pads=all_pads[side],
                        labels=labels,
                        bodies=bodies,
                        shrinking=True,
                    )
                    if tc < sub_cost:
                        sub_cost = tc
                        sub_best = (tax, tay, tang, tsb)
                        if tc < 60.0:
                            break
                if sub_best is not None and sub_cost < 900.0:
                    ax, ay, ang, sb = sub_best
                    chosen_fs, chosen_sw = try_fs, try_sw
                    best_cost = sub_cost
                    break
        placed_boxes[des] = (sp_layer, sb)
        after_silk[des] = {
            **sp,
            "x": ax,
            "y": ay,
            "angle": ang,
            "font_size": chosen_fs,
            "stroke_width": chosen_sw,
        }

    _tighten_silk(
        board,
        poses,
        after_silk,
        body_boxes,
        placed_boxes,
        all_pads,
        fixed_str_boxes,
        fixed_labels or set(),
        min_silk_gap_mil,
        board_margin_mil,
        allow_font_shrink,
    )
    after_audit = audit_silkscreen_state(
        board,
        poses,
        after_silk,
        min_silk_gap_mil=min_silk_gap_mil,
        board_margin_mil=board_margin_mil,
    )
    silk_moves = []
    for des, sp in sorted(after_silk.items()):
        if fixed_labels and des in fixed_labels:
            continue
        bsp = before_silk[des]
        silk_moves.append(
            {
                "attr_id": sp["attr_id"],
                "parent_pid": sp["parent_pid"],
                "designator": des,
                "before_x_mil": bsp["x"],
                "before_y_mil": bsp["y"],
                "before_angle_deg": bsp["angle"],
                "target_x_mil": sp["x"],
                "target_y_mil": sp["y"],
                "target_angle_deg": sp["angle"],
                "font_size": sp["font_size"],
                **(
                    {"stroke_width": sp["stroke_width"]}
                    if allow_font_shrink and sp["font_size"] != bsp["font_size"]
                    else {}
                ),
                "origin": sp["origin"],
            }
        )

    return {
        "before_audit": before_audit,
        "after_audit": after_audit,
        "silk_poses": after_silk,
        "silk_moves": silk_moves,
    }


# ---------------------------------------------------------------------------
# 3. 通用布局草案确定性评估、软约束美观评分与可选自动正交旋转
# ---------------------------------------------------------------------------


def compute_generic_hpwl(
    board: dict[str, Any],
    poses: dict[str, tuple[float, float, float]],
) -> tuple[float, dict[str, float]]:
    net_pts: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for c in board["components"]:
        cx, cy, ang = poses[c["des"]]
        for pad in c["pads"]:
            net = pad.get("net")
            if not net:
                continue
            rx, ry = rot_pt(float(pad["x"]), float(pad["y"]), ang)
            net_pts[net].append((cx + rx, cy + ry))
    per_net: dict[str, float] = {}
    total = 0.0
    for net, pts in sorted(net_pts.items()):
        if len(pts) < 2:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        h = (max(xs) - min(xs)) + (max(ys) - min(ys))
        per_net[net] = round(h, 2)
        total += h
    return round(total, 2), per_net


def _compute_soft_aesthetics(
    board: dict[str, Any],
    poses: dict[str, tuple[float, float, float]],
    global_min_gap: float,
) -> dict[str, Any]:
    """计算对齐度、栅格规整度、方向一致性等软约束工程美观评分（不作为硬拒条件）。"""
    xs = [p[0] for p in poses.values()]
    ys = [p[1] for p in poses.values()]
    n = max(1, len(poses))
    # 1. 对齐率：有多少器件与至少 1 个其他器件共享 X 或 Y 对齐线（误差 <= 2 mil）
    aligned = 0
    items = list(poses.values())
    for i, (xi, yi, _) in enumerate(items):
        if any(
            i != j and (abs(xi - xj) <= 2.0 or abs(yi - yj) <= 2.0)
            for j, (xj, yj, _) in enumerate(items)
        ):
            aligned += 1
    alignment_ratio = round(aligned / n, 3)

    # 2. 5 mil 栅格规整度
    on_grid = sum(
        1
        for x, y, _ in items
        if abs(x - round(x / 5.0) * 5.0) <= 0.1 and abs(y - round(y / 5.0) * 5.0) <= 0.1
    )
    grid_ratio = round(on_grid / n, 3)

    # 3. 净距健康度（>= 25 mil 满分）
    clearance_score = round(max(0.0, min(1.0, global_min_gap / 25.0)), 3)

    # 4. 综合美观与规整评分（0~100）
    score = round((alignment_ratio * 40.0 + grid_ratio * 30.0 + clearance_score * 30.0), 1)
    return {
        "alignment_ratio": alignment_ratio,
        "grid_5mil_ratio": grid_ratio,
        "clearance_health": clearance_score,
        "aesthetics_score_100": score,
        "x_span_mil": round(max(xs) - min(xs), 1) if xs else 0.0,
        "y_span_mil": round(max(ys) - min(ys), 1) if ys else 0.0,
    }


def _seg_intersect(
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    p4: tuple[float, float],
) -> bool:
    """判断两条线段是否严格相交（不含共享端点）。"""
    eps = 1e-4
    for a in (p1, p2):
        for b in (p3, p4):
            if abs(a[0] - b[0]) < eps and abs(a[1] - b[1]) < eps:
                return False

    def _orient(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    o1 = _orient(p1, p2, p3)
    o2 = _orient(p1, p2, p4)
    o3 = _orient(p3, p4, p1)
    o4 = _orient(p3, p4, p2)
    return (o1 * o2 < -eps) and (o3 * o4 < -eps)


def compute_ratsnest_crossings(
    board: dict[str, Any],
    poses: dict[str, tuple[float, float, float]],
    *,
    exclude_nets: set[str] | None = None,
) -> dict[str, Any]:
    """按 Prim 最小生成树生成全板焊盘飞线，统计总飞线交叉数及单网交叉分布。"""
    excluded = {n.upper() for n in (exclude_nets or {"GND"})}
    net_pts: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for c in board["components"]:
        cx, cy, ang = poses[c["des"]]
        for pad in c["pads"]:
            net = str(pad.get("net") or "")
            if not net or net.upper() in excluded:
                continue
            rx, ry = rot_pt(float(pad["x"]), float(pad["y"]), ang)
            net_pts[net].append((cx + rx, cy + ry))

    edges: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
    for net, pts in sorted(net_pts.items()):
        if len(pts) < 2:
            continue
        used = [False] * len(pts)
        used[0] = True
        for _ in range(len(pts) - 1):
            best_d = 1e18
            best_u = best_v = -1
            for u in range(len(pts)):
                if not used[u]:
                    continue
                for v in range(len(pts)):
                    if used[v]:
                        continue
                    d = math.hypot(pts[u][0] - pts[v][0], pts[u][1] - pts[v][1])
                    if d < best_d:
                        best_d = d
                        best_u, best_v = u, v
            if best_v >= 0:
                used[best_v] = True
                edges.append((net, pts[best_u], pts[best_v]))

    total_cross = 0
    by_net: dict[str, int] = defaultdict(int)
    same_net_cross: dict[str, int] = defaultdict(int)
    for i in range(len(edges)):
        n1, a1, a2 = edges[i]
        for j in range(i + 1, len(edges)):
            n2, b1, b2 = edges[j]
            if _seg_intersect(a1, a2, b1, b2):
                total_cross += 1
                by_net[n1] += 1
                by_net[n2] += 1
                if n1 == n2:
                    same_net_cross[n1] += 1
    return {
        "excluded_ground_nets": sorted(excluded),
        "total_mst_edges": len(edges),
        "total_crossings": total_cross,
        "crossings_by_net": dict(sorted(by_net.items(), key=lambda kv: (-kv[1], kv[0]))),
        "same_net_crossings": dict(sorted(same_net_cross.items())),
    }


def measure_pad_distances(
    board: dict[str, Any],
    poses: dict[str, tuple[float, float, float]],
    pair_specs: list[str],
) -> list[dict[str, Any]]:
    """计算任意指定关键焊盘对或器件对的精确欧氏中心距与最小边缘距。"""
    comps = {c["des"]: c for c in board["components"]}

    def _resolve_pads(
        token: str,
    ) -> list[tuple[str, float, float, tuple[float, float, float, float]]]:
        t = token.strip()
        if "." in t:
            des, pnum = t.split(".", 1)
            c = comps.get(des)
            if c is None:
                raise ValueError(f"未知器件位号：{des}")
            cx, cy, ang = poses[des]
            matched = []
            for p in c["pads"]:
                if str(p["num"]) == pnum:
                    rx, ry = rot_pt(float(p["x"]), float(p["y"]), ang)
                    matched.append(
                        (f"{des}.{pnum}", cx + rx, cy + ry, pad_world_bbox(p, cx, cy, ang))
                    )
            if not matched:
                raise ValueError(f"器件 {des} 未找到焊盘号 {pnum}")
            return matched
        c = comps.get(t)
        if c is None:
            raise ValueError(f"未知器件位号：{t}")
        cx, cy, ang = poses[t]
        out = []
        for p in c["pads"]:
            rx, ry = rot_pt(float(p["x"]), float(p["y"]), ang)
            out.append((f"{t}.{p['num']}", cx + rx, cy + ry, pad_world_bbox(p, cx, cy, ang)))
        if not out:
            out.append((t, cx, cy, world_bbox(c["bbox"], cx, cy, ang)))
        return out

    rows: list[dict[str, Any]] = []
    for raw in pair_specs:
        if ":" not in raw:
            raise ValueError(f"焊盘对格式应为 A.pin:B.pin 或 A:B，收到：{raw!r}")
        left_s, right_s = raw.split(":", 1)
        left_pads = _resolve_pads(left_s)
        right_pads = _resolve_pads(right_s)
        best_dist = 1e18
        best_edge = 1e18
        best_lbl = ("", "")
        for la, lx, ly, lb in left_pads:
            for rb_lbl, rx, ry, rb in right_pads:
                cd = math.hypot(lx - rx, ly - ry)
                eg = box_gap(lb, rb)
                if cd < best_dist:
                    best_dist = cd
                    best_edge = eg
                    best_lbl = (la, rb_lbl)
        rows.append(
            {
                "query": raw,
                "matched_pair": f"{best_lbl[0]} ↔ {best_lbl[1]}",
                "center_distance_mil": round(best_dist, 2),
                "center_distance_mm": round(best_dist * 0.0254, 3),
                "edge_clearance_mil": round(best_edge, 2),
            }
        )
    return rows


_CONNECTOR_KEYWORDS = (
    "HDR",
    "HEADER",
    "CONN",
    "TERM",
    "KF301",
    "KF128",
    "WJ126",
    "WJ2EDG",
    "XH2.54",
    "PH2.0",
    "GH1.25",
    "SH1.0",
    "ZH1.5",
    "VH3.96",
    "JST",
    "USB",
    "TYPE-C",
    "TYPEC",
    "XT30",
    "XT60",
    "DC-005",
    "DC005",
    "JACK",
    "PLUG",
    "SOCKET",
    "RJ45",
    "FPC",
    "FFC",
    "MOLEX",
    "DUPONT",
    "PINHEADER",
    "WAFER-",
    "TERMINAL",
    "排针",
    "排母",
    "端子",
    "接插件",
    "插座",
    "接口",
)
_NON_CONNECTOR_KEYWORDS = ("XTAL", "CRYSTAL", "OSC", "MHZ", "KHZ", "SCREW", "HOLE", "螺丝")
_CONNECTOR_DES_RE = re.compile(r"^(?:J|CN|CON|JP|H)\d+$", re.IGNORECASE)
_CONNECTOR_META_RE = re.compile(
    r"(?:^|[^A-Z0-9])(?:PZ(?:2\.54|254)[RV]?-\d+-\d+P[A-Z]*|\d+[*X×]0?\d+P|2541W[VR]|X\d{4}W[VR]|SM[DW]?\d+P|B\d+B-[A-Z]{2}|A\d{4}W[VR])(?:[^A-Z0-9]|$)",
    re.IGNORECASE,
)
_CAPACITOR_DES_RE = re.compile(r"^C\d+$", re.IGNORECASE)
_CAPACITOR_KEYWORDS = ("CAP", "UF", "NF", "PF", "MLCC", "电容")
_NON_CAP_KEYWORDS = ("RES", "IND", "LED", "DIODE", "TVS", "SS36", "SMB", "SMA")


def _is_connector_component(comp: dict[str, Any]) -> bool:
    """基于封装/型号关键词与多引脚特征通用识别接插件、排针、接线端子与外部接口。"""
    pads = comp.get("pads") or []
    if len(pads) < 2:
        return False
    des = str(comp.get("des") or "").strip()
    meta = f"{comp.get('dev_name') or ''} {comp.get('mpn') or ''}".upper()
    if any(tok in meta for tok in _NON_CONNECTOR_KEYWORDS):
        return False
    if any(tok in meta for tok in _CONNECTOR_KEYWORDS) or _CONNECTOR_META_RE.search(meta):
        return True
    if _CONNECTOR_DES_RE.match(des) and not any(tok in meta for tok in _NON_CAP_KEYWORDS):
        return True
    return False


def _is_two_pin_capacitor(comp: dict[str, Any]) -> bool:
    """通用识别两焊盘、跨接两条不同网络的电容（去耦/旁路/储能/滤波电容）。"""
    pads = comp.get("pads") or []
    if len(pads) != 2:
        return False
    nets = {str(p.get("net") or "").strip() for p in pads}
    nets.discard("")
    if len(nets) != 2:
        return False
    des = str(comp.get("des") or "").strip()
    meta = f"{comp.get('dev_name') or ''} {comp.get('mpn') or ''} {comp.get('val') or ''}".upper()
    if _is_connector_component(comp):
        return False
    if _CAPACITOR_DES_RE.match(des):
        return True
    if any(tok in meta for tok in _NON_CAP_KEYWORDS):
        return False
    return any(tok in meta for tok in _CAPACITOR_KEYWORDS)


def check_connector_edge_placement(
    board: dict[str, Any],
    poses: dict[str, tuple[float, float, float]],
    *,
    max_edge_distance_mil: float = 250.0,
    connector_designators: set[str] | None = None,
    metadata_only: bool = False,
) -> dict[str, Any]:
    """硬检查：所有接插件/排针/外部接口是否沿板边分布（不得丢在板子腹地）。"""
    outline = board["outline"]
    spec = from_outline(outline)
    explicit = set(connector_designators) if connector_designators is not None else None
    checked: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []

    for comp in sorted(board["components"], key=lambda item: str(item["des"])):
        des = str(comp["des"])
        evidence = {**comp, "des": ""} if metadata_only else comp
        is_conn = (des in explicit) if explicit is not None else _is_connector_component(evidence)
        if not is_conn:
            continue
        bx0, by0, bx1, by1 = world_bbox(comp["bbox"], *poses[des])
        edge_dists = {
            "left": bx0 - float(outline["min_x"]),
            "right": float(outline["max_x"]) - bx1,
            "bottom": by0 - float(outline["min_y"]),
            "top": float(outline["max_y"]) - by1,
        }
        nearest_edge, min_dist = min(edge_dists.items(), key=lambda kv: kv[1])
        if spec.irregular:
            box = bx0, by0, bx1, by1
            min_dist, a, b = nearest_box_edge(box, spec)
            nearest_edge = edge_direction(a, b)
            if not box_inside_outline(box, spec):
                min_dist = -max(min_dist, 0.01)
        row = {
            "designator": des,
            "mpn": str(comp.get("mpn") or comp.get("dev_name") or ""),
            "nearest_edge": nearest_edge,
            "edge_distance_mil": round(min_dist, 2),
            "max_allowed_mil": round(max_edge_distance_mil, 2),
            "passed": -1e-6 <= min_dist <= max_edge_distance_mil + 1e-6,
        }
        checked.append(row)
        if not row["passed"]:
            violations.append(
                {
                    **row,
                    "reason": (
                        f"接插件 {des} 位于板外（{nearest_edge}）"
                        if min_dist < 0
                        else f"接插件 {des} 距最近板边（{nearest_edge}）达 {row['edge_distance_mil']} mil，"
                        f"超过贴边门禁 {row['max_allowed_mil']} mil"
                    ),
                }
            )

    return {
        "checked_count": len(checked),
        "max_allowed_mil": round(max_edge_distance_mil, 2),
        "violation_count": len(violations),
        "passed": len(violations) == 0,
        "checked_connectors": checked,
        "violations": violations,
    }


def check_parallel_decoupling_layout(
    board: dict[str, Any],
    poses: dict[str, tuple[float, float, float]],
    *,
    max_pair_gap_mil: float = 120.0,
    metadata_only: bool = False,
) -> dict[str, Any]:
    """硬检查：相邻同网并联去耦/滤波电容是否同侧肩并肩并排，禁止头顶脚串联或反装交叉。"""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for comp in board["components"]:
        evidence = {**comp, "des": ""} if metadata_only else comp
        if not _is_two_pin_capacitor(evidence):
            continue
        nets = sorted(str(p.get("net") or "").strip() for p in comp["pads"])
        groups[(nets[0], nets[1])].append(comp)

    checked_pairs = 0
    violations: list[dict[str, Any]] = []

    def _pad_world_center(
        comp: dict[str, Any], pose: tuple[float, float, float], target_net: str
    ) -> tuple[float, float]:
        cx, cy, ang = pose
        for pad in comp["pads"]:
            if str(pad.get("net") or "").strip() == target_net:
                return _feature_pose(pad, pose)[:2]
        return (cx, cy)

    for (net_a, net_b), members in sorted(groups.items()):
        if len(members) < 2:
            continue
        members_sorted = sorted(members, key=lambda c: str(c["des"]))
        boxes = {
            str(c["des"]): world_bbox(c["bbox"], *poses[str(c["des"])]) for c in members_sorted
        }

        for i in range(len(members_sorted)):
            ca = members_sorted[i]
            da = str(ca["des"])
            for j in range(i + 1, len(members_sorted)):
                cb = members_sorted[j]
                db = str(cb["des"])
                # 并联排布方向仅约束同面本体，跨面铜/孔由 feature_gaps 独立检查。
                if ca.get("side", "Top") != cb.get("side", "Top"):
                    continue
                gap = box_gap(boxes[da], boxes[db])
                if gap > max_pair_gap_mil:
                    continue
                checked_pairs += 1

                a1 = _pad_world_center(ca, poses[da], net_a)
                a2 = _pad_world_center(ca, poses[da], net_b)
                b1 = _pad_world_center(cb, poses[db], net_a)
                b2 = _pad_world_center(cb, poses[db], net_b)

                # 极性向量：从 net_b 指向 net_a
                vax, vay = a1[0] - a2[0], a1[1] - a2[1]
                vbx, vby = b1[0] - b2[0], b1[1] - b2[1]
                la = math.hypot(vax, vay)
                lb = math.hypot(vbx, vby)
                if la < 1e-3 or lb < 1e-3:
                    continue
                uax, uay = vax / la, vay / la
                ubx, uby = vbx / lb, vby / lb

                oa = ((a1[0] + a2[0]) / 2.0, (a1[1] + a2[1]) / 2.0)
                ob = ((b1[0] + b2[0]) / 2.0, (b1[1] + b2[1]) / 2.0)
                dx, dy = ob[0] - oa[0], ob[1] - oa[1]
                dist_o = math.hypot(dx, dy)
                if dist_o < 1e-3:
                    continue
                ddx, ddy = dx / dist_o, dy / dist_o

                pol_dot = uax * ubx + uay * uby
                align_a = abs(ddx * uax + ddy * uay)
                align_b = abs(ddx * ubx + ddy * uby)
                cross_nets = _seg_intersect(a1, b1, a2, b2)

                issue_kind = ""
                reason = ""
                if align_a > 0.75 and align_b > 0.75:
                    if pol_dot > 0.75:
                        issue_kind = "HEAD_TO_TAIL_BLOCKING"
                        reason = (
                            f"并联电容 {da} 与 {db}（网络 {net_a}/{net_b}）沿极性轴头顶脚串联，"
                            f"异网焊盘夹在同网路径中间造成布线阻断，请改为同向肩并肩并排"
                        )
                    elif pol_dot < -0.75:
                        issue_kind = "END_TO_END_BLOCKING"
                        reason = (
                            f"并联电容 {da} 与 {db}（网络 {net_a}/{net_b}）沿极性轴背靠背串列，"
                            f"外侧同网焊盘被中间异网焊盘阻隔，请改为同向肩并肩并排"
                        )
                elif cross_nets or (align_a < 0.45 and align_b < 0.45 and pol_dot < -0.75):
                    issue_kind = "ANTIPARALLEL_CROSSING"
                    reason = (
                        f"并联电容 {da} 与 {db}（网络 {net_a}/{net_b}）并排极性反装，"
                        f"同网直连呈 X 交叉，请统一旋转至同侧对齐"
                    )

                if issue_kind:
                    violations.append(
                        {
                            "a": da,
                            "b": db,
                            "nets": [net_a, net_b],
                            "gap_mil": round(gap, 2),
                            "kind": issue_kind,
                            "polarity_dot": round(pol_dot, 3),
                            "axis_alignment": round(max(align_a, align_b), 3),
                            "reason": reason,
                        }
                    )

    return {
        "checked_pair_count": checked_pairs,
        "max_pair_gap_mil": round(max_pair_gap_mil, 2),
        "violation_count": len(violations),
        "passed": len(violations) == 0,
        "violations": violations,
    }


def pad_clearance(board: Row, minimum: float) -> float:
    return max(
        minimum,
        float(board.get("min_pad_clearance_mil", 0)),
        float(board.get("design_rule_clearance", 0)),
        10.0,
    )


def audit_physical_layout(
    board: dict[str, Any],
    *,
    board_margin_mil: float = 0.0,
    min_clearance_mil: float = 0.0,
    enforce_parallel_decoupling: bool = True,
    parallel_advisory: bool = False,
    parallel_cap_max_gap_mil: float = 120.0,
    metadata_only: bool = False,
    silk_poses: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """资产复用前的物理质量审计：区分铜焊盘/封装本体与完整封装包围框。

    完整封装包围框包含丝印、装配层和位号标记，且不同器件的最外凸点可能位于不同位置；
    把两个外接矩形相交直接判为“器件重叠”会产生误报。本函数以 ``body_bbox``
    （COMPONENT_SHAPE 层）、共享铜层的焊盘外缘和贯穿钻孔作为硬约束，完整包围框相交仅作为
    ``envelope_overlap`` 诊断披露，绝不替代本体/焊盘碰撞判断。
    """
    board = layout_geometry(board)
    outline = board["outline"]
    comps = {str(c["des"]): c for c in board["components"]}
    poses = {
        str(c["des"]): (
            float(c["x"]),
            float(c["y"]),
            norm_angle(float(c["ang"])),
        )
        for c in board["components"]
    }
    features = {d: physical_features(p, poses[d]) for d, p in comps.items()}
    envelope_boxes = {d: world_bbox(p["bbox"], *poses[d]) for d, p in comps.items()}
    clearance = pad_clearance(board, min_clearance_mil)
    physical_boxes: dict[str, Box] = {}
    fallback_body: list[str] = []
    for des, comp in comps.items():
        if str(comp.get("body_bbox_source") or "COMPONENT_SHAPE") != "COMPONENT_SHAPE":
            fallback_body.append(des)
        physical_boxes[des] = feature_envelope(features[des])

    oob_details = []
    missing = board.get("outline_verified") is False and outline.get("missing") is True
    if not missing:
        spec = from_outline(outline)
        oob_details = [
            boundary_detail(des, box, spec, board_margin_mil)
            for des, box in sorted(physical_boxes.items())
            if not box_inside_outline(box, spec, board_margin_mil)
        ]
    oob = [item["designator"] for item in oob_details]

    body_overlaps: list[dict[str, Any]] = []
    pad_overlaps: list[dict[str, Any]] = []
    pad_body_overlaps: list[dict[str, Any]] = []
    envelope_overlaps: list[dict[str, Any]] = []
    min_gap = 1e9
    min_pair: tuple[str, str] = ("", "")
    cross_hits: list[Row] = []
    for left, right in combinations(sorted(comps), 2):
        cross = features[left][0].layers != features[right][0].layers
        if not cross:
            envelope_gap = box_gap(envelope_boxes[left], envelope_boxes[right])
            if envelope_gap < 0.0:
                envelope_overlaps.append({"a": left, "b": right, "gap_mil": round(envelope_gap, 2)})
        limit = max(min_gap, clearance)
        if box_gap(physical_boxes[left], physical_boxes[right]) > limit:
            continue
        for a, b, gap, required in feature_gaps(
            features[left], features[right], clearance, limit=limit
        ):
            if gap < min_gap:
                min_gap, min_pair = gap, (left, right)
            if gap >= required:
                continue
            first, second = left, right
            if a.kind == "body" and b.kind != "body":
                first, second, a, b = right, left, b, a
            hit: Row = {"a": first, "b": second, "gap_mil": round(gap, 4)}
            if a.kind != "body":
                hit["a_pad"] = a.num
            if b.kind != "body":
                hit["b_pad"] = b.num
            if cross:
                hit.update(
                    a_kind=a.kind,
                    b_kind=b.kind,
                    required_mil=required,
                    layers=sorted(set(a.layers).intersection(b.layers)),
                    same_net=bool(a.net and a.net == b.net),
                    violation="overlap" if gap <= 0 else "clearance",
                )
                cross_hits.append(hit)
            if a.kind == "body":
                body_overlaps.append(hit)
            elif b.kind == "body":
                pad_body_overlaps.append(hit)
            else:
                pad_overlaps.append(hit)

    if silk_poses is None:
        silk_poses = _project_coupled_silkscreen(board, poses)
    silk = audit_silkscreen_state(board, poses, silk_poses)
    parallel: dict[str, Any]
    if enforce_parallel_decoupling:
        parallel = check_parallel_decoupling_layout(
            board,
            poses,
            max_pair_gap_mil=parallel_cap_max_gap_mil,
            metadata_only=metadata_only,
        )
    else:
        parallel = {
            "checked_pair_count": 0,
            "max_pair_gap_mil": round(parallel_cap_max_gap_mil, 2),
            "violation_count": 0,
            "passed": True,
            "violations": [],
        }
    silk_defects = (
        int(silk["inverted_count"])
        + int(silk["silk_overlap_count"])
        + int(silk["pad_overlap_count"])
        + int(silk["body_occluded_count"])
        + int(silk["oob_count"])
    )
    reasons: list[str] = []
    if board.get("outline_verified") is False:
        reasons.append("未核实板框，无法确认板边净距")
    reasons.extend(item["suggestion"] for item in oob_details)
    if body_overlaps:
        reasons.append(f"封装本体重叠：{len(body_overlaps)} 对")
    if cross_hits:
        pairs = sorted({"-".join(sorted((v["a"], v["b"]))) for v in cross_hits})
        reasons.append(
            f"跨面焊盘/钻孔重叠、压覆或净距不足：{len(cross_hits)} 项（{', '.join(pairs[:6])}）"
        )
    if pad_overlaps:
        reasons.append(f"焊盘或钻孔重叠或净距不足：{len(pad_overlaps)} 对")
    if pad_body_overlaps:
        reasons.append(f"焊盘或钻孔压覆其他器件本体或净距不足：{len(pad_body_overlaps)} 对")
    if silk_defects:
        reasons.append(f"位号丝印缺陷：{silk_defects} 项")
    if not parallel_advisory and int(parallel["violation_count"]) > 0:
        reasons.append(f"并联去耦布局违规：{parallel['violation_count']} 对")
    return {
        "hard_passed": not reasons,
        "hard_failure_reasons": reasons,
        "component_count": len(comps),
        "body_geometry_verified": not fallback_body,
        "body_geometry_fallback_designators": sorted(fallback_body),
        "outline_verified": board.get("outline_verified"),
        "oob_count": None if missing else len(oob),
        "oob_components": oob,
        "oob_details": oob_details,
        "body_overlap_count": len(body_overlaps),
        "body_overlaps": body_overlaps,
        "cross_side_th_violations": len(cross_hits),
        "cross_side_th_details": cross_hits,
        "cross_side_th_overlap_count": sum(v["violation"] == "overlap" for v in cross_hits),
        "cross_side_th_clearance_count": sum(v["violation"] == "clearance" for v in cross_hits),
        "pad_overlap_count": len(pad_overlaps),
        "pad_overlaps": pad_overlaps,
        "pad_body_overlap_count": len(pad_body_overlaps),
        "pad_body_overlaps": pad_body_overlaps,
        "envelope_overlap_count": len(envelope_overlaps),
        "envelope_overlaps": envelope_overlaps,
        "min_clearance_mil": 0.0 if min_gap > 1e8 else min_gap,
        "global_min_physical_clearance_mil": 0.0 if min_gap > 1e8 else round(min_gap, 2),
        "global_min_physical_clearance_pair": list(min_pair),
        "silkscreen_audit": silk,
        "silkscreen_defects": silk_defects,
        "fixed_text_risks": _fixed_text_risks(board, features),
        "parallel_decoupling_check": parallel,
    }


def evaluate_generic_layout(
    board: dict[str, Any],
    draft_poses: dict[str, list[float] | tuple[float, float, float]],
    *,
    min_clearance_mil: float = 20.0,
    board_margin_mil: float = 15.0,
    auto_rotate: bool = False,
    preserve_input_precision: bool = False,
    fixed_rotation_designators: set[str] | None = None,
    critical_net_weights: dict[str, float] | None = None,
    run_silkscreen_cleanup: bool = False,
    pin_distance_pairs: list[str] | None = None,
    enforce_connector_edge: bool = True,
    connector_max_edge_dist_mil: float = 250.0,
    connector_designators: set[str] | None = None,
    enforce_parallel_decoupling: bool = True,
    parallel_cap_max_gap_mil: float = 120.0,
    metadata_only: bool = False,
) -> dict[str, Any]:
    """对任意陌生工程的布局草案执行确定性硬约束检查、焊盘级 HPWL 对比、美观评分与丝印整理。"""
    board = layout_geometry(board)
    outline = board["outline"]
    comps = {c["des"]: c for c in board["components"]}
    orig_poses = {
        c["des"]: (float(c["x"]), float(c["y"]), norm_angle(c["ang"])) for c in board["components"]
    }

    # 合并草案（允许局部草案：未提及的器件保留原位）
    poses: dict[str, tuple[float, float, float]] = dict(orig_poses)
    unknown = sorted(set(draft_poses) - set(comps))
    if unknown:
        raise ValueError(f"布局草案包含未知器件位号：{unknown}")
    for des, vec in draft_poses.items():
        if len(vec) not in (2, 3):
            raise ValueError(f"器件 {des} 位姿应为 [x, y] 或 [x, y, angle]")
        ang = norm_angle(vec[2]) if len(vec) == 3 else orig_poses[des][2]
        # 只读草案复核必须用生成器给出的原始位姿。不能先舍入再判断贴边或碰撞。
        x, y = float(vec[0]), float(vec[1])
        poses[des] = (x, y, ang) if preserve_input_precision else (round(x, 4), round(y, 4), ang)

    def _hard_check(
        p_map: dict[str, tuple[float, float, float]],
    ) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]], float, tuple[str, str]]:
        boxes = {d: world_bbox(comps[d]["bbox"], *p_map[d]) for d in comps}
        oob: list[str] = []
        for d, b in sorted(boxes.items()):
            if not inside_outline(b, outline, board_margin_mil):
                oob.append(d)
        overlaps: list[dict[str, Any]] = []
        tight: list[dict[str, Any]] = []
        features = {d: physical_features(p, p_map[d]) for d, p in comps.items()}
        physical = {d: feature_envelope(fs) for d, fs in features.items()}
        minimum = pad_clearance(board, min_clearance_mil)
        min_gap = 1e9
        min_pair = ("", "")
        for left, right in combinations(sorted(boxes), 2):
            g = box_gap(boxes[left], boxes[right])
            if features[left][0].layers != features[right][0].layers:
                if box_gap(physical[left], physical[right]) > max(minimum, min_gap):
                    continue
                for _, _, gap, required in feature_gaps(
                    features[left], features[right], minimum, limit=max(minimum, min_gap)
                ):
                    if gap < min_gap:
                        min_gap, min_pair = gap, (left, right)
                    if gap < required:
                        (overlaps if gap <= 0 else tight).append(
                            dict(a=left, b=right, gap_mil=round(gap, 4), cross_side=True)
                        )
                continue
            if g < min_gap:
                min_gap, min_pair = g, (left, right)
            if g < 0.0:
                overlaps.append({"a": left, "b": right, "gap_mil": round(g, 2)})
            elif g < min_clearance_mil:
                tight.append({"a": left, "b": right, "gap_mil": round(g, 2)})
        return oob, overlaps, tight, (0.0 if min_gap > 1e8 else round(min_gap, 2)), min_pair

    weights = dict(critical_net_weights or {})
    if auto_rotate:
        fixed_rot = set(fixed_rotation_designators or ())
        # 默认保护螺丝孔、多针连接器/排针的既有机械朝向
        for des, c in comps.items():
            if len(c["pads"]) == 0 or "SCREW" in des.upper() or "M3" in c["mpn"].upper():
                fixed_rot.add(des)

        def _w_score(p_map: dict[str, tuple[float, float, float]]) -> float:
            _, pnets = compute_generic_hpwl(board, p_map)
            return sum(v * weights.get(k, 1.0) for k, v in pnets.items())

        for _ in range(2):
            for des in sorted(comps):
                if des in fixed_rot:
                    continue
                cx, cy, cang = poses[des]
                best_sc = _w_score(poses)
                best_ang = cang
                for cand_ang in (0.0, 90.0, 180.0, 270.0):
                    trial = dict(poses)
                    trial[des] = (cx, cy, cand_ang)
                    oob_t, ov_t, ti_t, _, _ = _hard_check(trial)
                    if not oob_t and not ov_t and not ti_t:
                        sc = _w_score(trial)
                        if sc < best_sc - 1.0:
                            best_sc = sc
                            best_ang = cand_ang
                poses[des] = (cx, cy, best_ang)

    oob, overlaps, tight, min_gap, min_pair = _hard_check(poses)
    orig_hpwl, orig_nets = compute_generic_hpwl(board, orig_poses)
    new_hpwl, new_nets = compute_generic_hpwl(board, poses)

    net_deltas: dict[str, dict[str, float]] = {}
    worsened_nets: list[str] = []
    for nk in sorted(set(orig_nets) | set(new_nets)):
        bv = orig_nets.get(nk, 0.0)
        av = new_nets.get(nk, 0.0)
        delta = round(av - bv, 2)
        net_deltas[nk] = {"before": bv, "after": av, "delta": delta}
        if delta > 0.05:
            worsened_nets.append(nk)

    aesthetics = _compute_soft_aesthetics(board, poses, min_gap)
    crossings_before = compute_ratsnest_crossings(board, orig_poses)
    crossings_after = compute_ratsnest_crossings(board, poses)
    coupled_silk = _project_coupled_silkscreen(board, poses)
    coupled_silk_audit = audit_silkscreen_state(board, poses, coupled_silk)

    silk_result: dict[str, Any] | None = None
    if run_silkscreen_cleanup:
        silk_result = organize_silkscreen(board, poses)

    pin_distances = (
        measure_pad_distances(board, poses, pin_distance_pairs) if pin_distance_pairs else []
    )

    connector_edge_check = check_connector_edge_placement(
        board,
        poses,
        max_edge_distance_mil=connector_max_edge_dist_mil,
        connector_designators=connector_designators,
        metadata_only=metadata_only,
    )
    parallel_decoupling_check = check_parallel_decoupling_layout(
        board,
        poses,
        max_pair_gap_mil=parallel_cap_max_gap_mil,
        metadata_only=metadata_only,
    )

    hard_failure_reasons: list[str] = []
    if board.get("outline_verified") is False:
        hard_failure_reasons.append("主板轮廓未核实")
    if oob:
        hard_failure_reasons.append(
            f"器件超出板框或边沿余量：{len(oob)} 件（{', '.join(oob[:6])}）"
        )
    if overlaps:
        hard_failure_reasons.append(f"器件封装重叠：{len(overlaps)} 对")
    if any(v.get("cross_side") for v in tight):
        hard_failure_reasons.append("跨面焊盘或钻孔净距不足")
    if enforce_connector_edge and connector_edge_check["violation_count"] > 0:
        bad_conns = [str(v["designator"]) for v in connector_edge_check["violations"]]
        hard_failure_reasons.append(
            f"接插件未沿板边分布：{len(bad_conns)} 件（{', '.join(bad_conns[:6])}）"
        )
    if enforce_parallel_decoupling and parallel_decoupling_check["violation_count"] > 0:
        bad_pairs = [f"{v['a']}-{v['b']}" for v in parallel_decoupling_check["violations"]]
        hard_failure_reasons.append(
            f"并联电容头顶脚阻挡或反装交叉：{len(bad_pairs)} 对（{', '.join(bad_pairs[:6])}）"
        )

    hard_passed = len(hard_failure_reasons) == 0
    return {
        "hard_passed": hard_passed,
        "hard_failure_reasons": hard_failure_reasons,
        "oob_count": len(oob),
        "oob_components": oob,
        "overlap_count": len(overlaps),
        "overlaps": overlaps,
        "tight_count": len(tight),
        "tight_pairs": tight,
        "global_min_clearance_mil": min_gap,
        "global_min_clearance_pair": list(min_pair),
        "connector_edge_check": connector_edge_check,
        "parallel_decoupling_check": parallel_decoupling_check,
        "hpwl_before_mil": orig_hpwl,
        "hpwl_after_mil": new_hpwl,
        "hpwl_delta_mil": round(new_hpwl - orig_hpwl, 2),
        "hpwl_reduction_pct": round((1.0 - new_hpwl / orig_hpwl) * 100.0, 2)
        if orig_hpwl > 0
        else 0.0,
        "worsened_net_count": len(worsened_nets),
        "worsened_nets": worsened_nets,
        "net_hpwl_comparison": net_deltas,
        "pin_distances": pin_distances,
        "ratsnest_crossings_before": crossings_before,
        "ratsnest_crossings_after": crossings_after,
        "aesthetics": aesthetics,
        "silkscreen_before_cleanup": coupled_silk_audit,
        "silkscreen_cleanup": (
            {
                "after_audit": silk_result["after_audit"],
                "silk_moves_count": len(silk_result["silk_moves"]),
                "silk_moves": silk_result["silk_moves"],
                "silk_poses": silk_result["silk_poses"],
            }
            if silk_result is not None
            else None
        ),
        "final_poses": {des: [p[0], p[1], p[2]] for des, p in sorted(poses.items())},
        "coupled_silk_poses": coupled_silk,
    }


def export_generic_batch_move_plan(
    board: dict[str, Any],
    evaluation: dict[str, Any],
    *,
    plan_id: str,
    label: str,
    scenario_kind: str = "BLIND_SCRATCH_LAYOUT",
    notes: str = "",
) -> dict[str, Any]:
    """将通用布局评估结果导出为供 SafeExecutor 消费的标准化 BatchMovePlan JSON（含规范 SHA-256）。"""
    if not evaluation["hard_passed"]:
        reasons = evaluation.get("hard_failure_reasons") or [
            f"出框 {evaluation['oob_count']}，碰撞 {evaluation['overlap_count']}"
        ]
        raise ValueError(f"布局草案未通过硬约束门禁（{'；'.join(reasons)}），拒绝导出写计划")
    final_poses = evaluation["final_poses"]
    moves: list[dict[str, Any]] = []
    for c in board["components"]:
        des = c["des"]
        tx, ty, ta = final_poses[des]
        bx, by, ba = round(float(c["x"]), 4), round(float(c["y"]), 4), round(float(c["ang"]), 4)
        if (
            abs(tx - bx) <= 1e-4
            and abs(ty - by) <= 1e-4
            and abs(norm_angle(ta) - norm_angle(ba)) <= 1e-4
        ):
            continue
        moves.append(
            {
                "unique_id": c["uid"],
                "primitive_id": c["pid"],
                "designator": des,
                "before_x_mil": bx,
                "before_y_mil": by,
                "before_angle_deg": ba,
                "target_x_mil": round(float(tx), 4),
                "target_y_mil": round(float(ty), 4),
                "target_angle_deg": round(float(ta), 4),
                "reason": label,
            }
        )
    if not moves:
        raise ValueError("所有器件位姿均未变化，无需导出空计划")

    canonical: dict[str, Any] = {
        "plan_id": plan_id,
        "label": label,
        "scenario_kind": scenario_kind,
        "source_project_uuid": board["project_uuid"],
        "source_graph_digest": board["archive_sha256"],
        "moves": moves,
        "notes": notes,
    }
    if evaluation.get("silkscreen_cleanup"):
        canonical["silkscreen_moves"] = [
            {
                "attr_id": str(s["attr_id"]),
                "parent_pid": str(s["parent_pid"]),
                "designator": str(s["designator"]),
                "target_x_mil": round(float(s["target_x_mil"]), 4),
                "target_y_mil": round(float(s["target_y_mil"]), 4),
                "target_angle_deg": round(float(s["target_angle_deg"]), 4),
            }
            for s in evaluation["silkscreen_cleanup"]["silk_moves"]
        ]
    digest = hashlib.sha256(
        json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()
    payload: dict[str, Any] = {
        **canonical,
        "plan_digest": digest,
        "move_count": len(moves),
        "silkscreen_move_count": len(canonical.get("silkscreen_moves", [])),
    }
    return payload
