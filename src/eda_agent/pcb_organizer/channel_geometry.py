"""在已冻结的物理端点之间试算同面直连。只检查给定几何，不生成走线。"""

from collections.abc import Mapping
from math import dist
from typing import Any, NamedTuple

from . import generic_board as geo
from .board_outline import BoardOutlineSpec, _edges, _inside, box_inside_outline, from_outline
from .power_paths import (
    MIL_MM,
    Box,
    Key,
    Path,
    Point,
    Pose,
    Row,
    _between,
    _box_gap,
    _distance,
    _number,
    _pad_key,
)

_SIDES = ("Top", "Bottom")
_EPS = 1e-8  # mil


class _Unverified(ValueError):
    """可直接带回报告的几何缺证原因。"""


class _Feature(NamedTuple):
    key: Key
    net: str
    layers: tuple[str, ...]
    box: Box
    drill: bool = False
    circular: bool = False
    plated_net: str = ""
    copper: tuple[float, float, str, float] | None = None
    capsule: tuple[Point, Point, float] | None = None

    @property
    def center(self) -> Point:
        x, y, r, t = self.box
        return (x + r) / 2, (y + t) / 2


class _Channel(NamedTuple):
    path: Path
    a: Point
    b: Point
    layers: tuple[str, ...]


def _valid(box: Box) -> bool:
    x, y, r, t = box
    return all(map(_number, box)) and x < r and y < t


def _features(board: Row, poses: Mapping[str, Pose]) -> tuple[dict[Key, _Feature], list[_Feature]]:
    pads: dict[Key, _Feature] = {}
    holes: dict[Key, _Feature] = {}
    seen: set[str] = set()
    for part in geo.layout_geometry(board)["components"]:
        d = part["des"]
        at = poses.get(d)
        if not at or len(at) != 3 or not all(map(_number, at)):
            raise _Unverified(f"{d} 缺少有效位姿")
        if d in seen or part.get("fp_verified") is False or part.get("has_geometry") is False:
            raise _Unverified(f"{d} 封装几何或身份未核实")
        seen.add(d)
        copper = part["pads"]
        for i, pad in enumerate([*copper, *part.get("holes", [])]):
            hw, hh = pad.get("hole_w", 0), pad.get("hole_h", 0)
            if (
                not all(_number(v) for v in (pad["x"], pad["y"], pad.get("pad_angle", 0), hw, hh))
                or min(hw, hh) < 0
            ):
                raise _Unverified(f"{d} 焊盘位置或钻孔尺寸无效")
            if i < len(copper):
                key = _pad_key(part, i)
                w, h = (pad.get("copper_" + axis, pad.get(axis)) for axis in ("w", "h"))
                # 预览接口会为缺尺寸的焊盘补默认值，通道核验不能采用这个估计。
                if not _number(w) or not _number(h) or min(w, h) <= 0:
                    raise _Unverified(f"{key} 缺少焊盘尺寸")
                box = geo.pad_world_bbox(pad, *at)
                layers = geo.copper_layers(part, pad)
                if (
                    key in pads
                    or not _valid(box)
                    or not layers
                    or any(s not in _SIDES for s in layers)
                    or ("copper_layers" in pad and not pad["copper_layers"])
                    or (
                        not pad.get("copper_layers")
                        and len(layers) == 1
                        and (part.get("side") not in _SIDES or pad.get("layer_id", 1) not in (1, 2))
                    )
                ):
                    raise _Unverified(f"{key} 焊盘身份、铜层或外框无效")
                shape = str(pad.get("shape") or "RECT").upper()
                angle = at[2] + pad.get("pad_angle", 0)
                capsule = None
                if shape == "OVAL":
                    radius = min(w, h) / 2
                    dx, dy = geo.rot_pt(w / 2 - radius, h / 2 - radius, angle)
                    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
                    capsule = ((cx - dx, cy - dy), (cx + dx, cy + dy), radius)
                pads[key] = _Feature(
                    key,
                    pad.get("net") or "",
                    layers,
                    box,
                    circular=shape in ("ELLIPSE", "CIRCLE", "ROUND") and abs(w - h) < _EPS,
                    copper=(w, h, shape, angle),
                    capsule=capsule,
                )
            else:
                key = d, str(pad.get("id") or f"#孔{i - len(copper)}")
            if hw or hh or i >= len(copper):
                hole = geo.hole_world_bbox(pad, *at)
                if not _valid(hole) or key in holes or (i >= len(copper) and key in pads):
                    raise _Unverified(f"{key} 钻孔身份或尺寸无效")
                plated = i < len(copper) and pad.get("through_hole") and len(pads[key].layers) == 2
                holes[key] = _Feature(
                    key,
                    "",
                    _SIDES,
                    hole,
                    True,
                    pad.get("hole_type") == "ROUND" and abs(hw - hh) < _EPS,
                    pads[key].net if plated else "",
                )
    return pads, [*pads.values(), *holes.values()]


def _limits(board: Row) -> tuple[BoardOutlineSpec, list[Box]]:
    spec = from_outline(board["outline"])
    x, y, r, t = spec.bounds
    if (
        board.get("outline_verified", True) is not True
        or not _valid(spec.bounds)
        or not _number(spec.area_mil2)
        or spec.area_mil2 <= 0
        or not _number(spec.corner_radius_mil)
        or (spec.kind == "ROUNDED_RECTANGLE" and not spec.corner_radius_mil)
        or not 0 <= 2 * spec.corner_radius_mil <= min(r - x, t - y) + 1e-4
    ):
        raise _Unverified("缺少有效板框")
    if spec.irregular:
        for ring in (spec.polygon_mil, *spec.holes_mil):
            if len(ring) < 3 or not all(_number(u) and _number(v) for u, v in ring):
                raise _Unverified("板框或挖空轮廓不完整")
    keepouts: list[Box] = []
    for name in ("prohibited_regions", "keepouts", "copper_keepouts"):
        for item in board.get(name, ()):
            if hasattr(item, "model_dump"):
                item = item.model_dump()
            if isinstance(item, Mapping):
                if item.get("verified") is not True:
                    raise _Unverified("禁布区未核实")
                item = [item[k + "_mil"] for k in ("min_x", "min_y", "max_x", "max_y")]
            if not _valid(item):
                raise _Unverified("禁布区外框无效")
            keepouts.append(item)
    return spec, keepouts


def _within(a: Point, b: Point, spec: BoardOutlineSpec, margin: float) -> bool:
    if not spec.irregular:
        # 矩形和圆角矩形为凸集，内缩后两端在内即可。
        return all(box_inside_outline((*p, *p), spec, margin) for p in (a, b))
    # 起点在有效板面且整段与所有轮廓保持净距，才能排除中途穿越凹边或孔槽。
    for ring in (spec.polygon_mil, *spec.holes_mil):
        if _inside(a, ring) != (ring is spec.polygon_mil):
            return False
        if any(_between(a, b, u, v) < margin - _EPS for u, v in _edges(ring)):
            return False
    return True


def _unknown(reason: str, span: float | None = None) -> Row:
    return dict(
        status="UNKNOWN",
        span_mm=span,
        obstacles=[],
        conflicts=[],
        layer=None,
        boundary_risk=None,
        keepout_risk=None,
        reason=reason,
    )


def geometry_context(board: Row, poses: Mapping[str, Pose]) -> Row:
    """公开只读几何上下文，供直连与局部探针共用同一套端点/板框证据。"""
    outline, keepouts = _limits(board)
    pads, features = _features(board, poses)
    return {"outline": outline, "keepouts": keepouts, "pads": pads, "features": features}


def _probe_distance(feature: Any, a: Point, b: Point) -> float:
    if capsule := getattr(feature, "capsule", None):
        p, q, radius = capsule
        return float(_between(a, b, p, q) - radius)
    if getattr(feature, "circular", False):
        return float(_distance(feature.center, a, b) - (feature.box[2] - feature.box[0]) / 2)
    return _box_gap(a, b, feature.box)


def _required(context: Row, feature: Any, radius: float, hole_radius: float, half: float) -> float:
    if not getattr(feature, "drill", False):
        return radius
    # 仅在试探本次同网镀孔端点且没有显式孔边规则时，允许铜接环，仍不得侵入钻孔。
    if feature.key in context.get("terminal_rings", ()) and feature.plated_net == context.get(
        "terminal_net"
    ):
        return half
    return hole_radius


def segment_blockers(
    context: Row,
    a: Point,
    b: Point,
    *,
    net: str,
    layer: str,
    width_mil: float,
    gap_mil: float,
    hole_gap_mil: float | None = None,
    edge_margin_mil: float | None = None,
    keepout_margin_mil: float | None = None,
) -> list[Key]:
    """返回一段直线/折线边的保守阻挡。

    圆、长圆和临时线段按实际半径检查，其余异网铜、孔和禁布区按包围盒保守判断。
    同网铜允许进入，包围盒相交不等于确定封死。
    """
    if (
        not all(map(_number, (a[0], a[1], b[0], b[1], width_mil, gap_mil)))
        or width_mil <= 0
        or gap_mil < 0
    ):
        raise _Unverified("线段或试算规则无效")
    radius = width_mil / 2 + gap_mil
    hole_radius = width_mil / 2 + (gap_mil if hole_gap_mil is None else hole_gap_mil)
    edge = radius if edge_margin_mil is None else edge_margin_mil
    keep = radius if keepout_margin_mil is None else keepout_margin_mil
    if min(hole_radius, edge, keep) < 0:
        raise _Unverified("孔边、板边或禁布余量为负")
    blockers: list[Key] = []
    extent = max(radius, hole_radius)
    left, right = min(a[0], b[0]) - extent, max(a[0], b[0]) + extent
    bottom, top = min(a[1], b[1]) - extent, max(a[1], b[1]) + extent
    for feature in context["features"]:
        x, y, r, t = feature.box
        if x > right or r < left or y > top or t < bottom:
            continue
        if layer not in feature.layers or feature.net == net:
            continue
        required = _required(context, feature, radius, hole_radius, width_mil / 2)
        if _probe_distance(feature, a, b) < required - _EPS:
            blockers.append(feature.key)
    for index, box in enumerate(context["keepouts"]):
        if _box_gap(a, b, box) < keep - _EPS:
            blockers.append(("禁布区", str(index)))
    if not _within(a, b, context["outline"], edge):
        blockers.append(("板框", ""))
    return blockers


def segment_min_margin(
    context: Row,
    a: Point,
    b: Point,
    *,
    net: str,
    layer: str,
    width_mil: float,
    gap_mil: float,
    hole_gap_mil: float | None = None,
) -> float | None:
    """一段边的铜/孔最小剩余净距（mil）。不替代板边和禁布区的非负检查。"""
    radius = width_mil / 2 + gap_mil
    hole_radius = width_mil / 2 + (gap_mil if hole_gap_mil is None else hole_gap_mil)
    values = []
    for feature in context["features"]:
        if layer not in feature.layers or feature.net == net:
            continue
        required = _required(context, feature, radius, hole_radius, width_mil / 2)
        values.append(_probe_distance(feature, a, b) - required)
    return min(values) if values else None


def review_geometry(
    board: Row, poses: Mapping[str, Pose], paths: tuple[Path, ...], *, simultaneous: bool = True
) -> dict[str, Row]:
    """板坐标用 mil，宽度、净距和输出跨度用毫米。仅试算直线及给定的禁布区。

    先放置仅有一个共同面的通道，再按路径标识稳定选面。争用每对计算一次，
    在双方记录对方标识。无冲突只说明本次直连试算未发现阻挡。
    """
    if len({p.role for p in paths}) != len(paths):
        raise ValueError("通道标识重复")
    if not paths:
        return {}
    try:
        outline, keepouts = _limits(board)
        pads, features = _features(board, poses)
    except _Unverified as exc:
        return {p.role: _unknown(str(exc)) for p in paths}
    except (KeyError, IndexError, ValueError, TypeError, AttributeError, ArithmeticError):
        return {p.role: _unknown("板框、禁布区、焊盘或钻孔几何缺失或无效") for p in paths}

    rows: dict[str, Row] = {}
    channels = []
    for p in paths:
        start, end = pads.get(p.start), pads.get(p.end)
        if not start or not end or not p.net.strip() or start.net != p.net or end.net != p.net:
            rows[p.role] = _unknown("物理端点缺失或网络与冻结计划不符")
            continue
        a, b = start.center, end.center
        span = dist(a, b) * MIL_MM
        layers = tuple(s for s in _SIDES if s in start.layers and s in end.layers)
        if not layers:
            rows[p.role] = _unknown("端点无共同铜层，需另核换层方案", span)
        elif not _number(span) or span <= 0:
            rows[p.role] = _unknown("端点重合或跨度无效")
        elif not _number(p.width_mm) or not _number(p.gap_mm) or p.width_mm <= 0 or p.gap_mm < 0:
            rows[p.role] = _unknown("缺少有效试算线宽或净距", span)
        else:
            channels.append(_Channel(p, a, b, layers))

    placed: list[_Channel] = []
    for channel in sorted(channels, key=lambda c: (len(c.layers), c.path.role)):
        p, a, b, layers = channel
        radius = (p.width_mm / 2 + p.gap_mm) / MIL_MM
        blocked: dict[str, set[Key]] = {s: set() for s in layers}
        conflicts: dict[str, list[str]] = {s: [] for s in layers}
        left, right = min(a[0], b[0]) - radius, max(a[0], b[0]) + radius
        low, high = min(a[1], b[1]) - radius, max(a[1], b[1]) + radius
        for feature in features:
            key, net, sides, box = feature.key, feature.net, feature.layers, feature.box
            if net == p.net or key in (p.start, p.end):
                continue
            if box[2] < left or box[0] > right or box[3] < low or box[1] > high:
                continue
            if _box_gap(a, b, box) < radius - _EPS:
                for side in sides:
                    if side in blocked:
                        blocked[side].add(key)
        for q, u, v, _ in placed if simultaneous else ():
            side = rows[q.role]["layer"]
            if q.net == p.net or side not in conflicts:
                continue
            gap = ((p.width_mm + q.width_mm) / 2 + max(p.gap_mm, q.gap_mm)) / MIL_MM
            if (
                max(u[0], v[0]) < min(a[0], b[0]) - gap
                or min(u[0], v[0]) > max(a[0], b[0]) + gap
                or max(u[1], v[1]) < min(a[1], b[1]) - gap
                or min(u[1], v[1]) > max(a[1], b[1]) + gap
            ):
                continue
            if _between(a, b, u, v) < gap - _EPS:
                conflicts[side].append(q.role)

        layer = min(layers, key=lambda s: (len(blocked[s]) + len(conflicts[s]), len(conflicts[s])))
        for other in conflicts[layer]:
            rows[other]["conflicts"].append(p.role)
        rows[p.role] = dict(
            span_mm=dist(a, b) * MIL_MM,
            layer=layer,
            obstacles=[list(k) for k in sorted(blocked[layer])],
            conflicts=conflicts[layer],
            boundary_risk=not _within(a, b, outline, radius),
            keepout_risk=any(_box_gap(a, b, box) < radius - _EPS for box in keepouts),
        )
        placed.append(channel)

    for channel in placed:
        row = rows[channel.path.role]
        row["conflicts"].sort()
        issues = []
        if row["obstacles"]:
            issues.append("焊盘或钻孔阻挡")
        if row["boundary_risk"]:
            issues.append("超出板框或侵入挖空净距")
        if row["keepout_risk"]:
            issues.append("侵入禁布区净距")
        if row["conflicts"]:
            issues.append("与异网通道交叉或净距不足")
        row.update(
            status="RISK" if issues else "CLEAR", reason="、".join(issues) or "直连试算未见阻挡"
        )
    return rows
