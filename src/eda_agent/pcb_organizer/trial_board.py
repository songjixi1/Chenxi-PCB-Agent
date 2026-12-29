"""将无布线的双面归档投影为离线试布输入。只构造新对象，坐标从 mil 转为 mm。"""

from __future__ import annotations

import math
from typing import Any

from shapely.affinity import rotate, scale, translate  # type: ignore[import-untyped]
from shapely.geometry import LineString, Point, Polygon, box  # type: ignore[import-untyped]

from .generic_board import copper_layers, layout_geometry, rot_pt

Row = dict[str, Any]
Pose = tuple[float, float, float]
_MM = 0.0254
_ARC_SEGMENTS = 32
_SIDES = ("Top", "Bottom")
_RULES = ("width", "clearance", "via_d", "via_drill")
_NET_FIELDS = frozenset(k + "_mil" for k in _RULES)


def _number(v: Any, name: str, *, positive: bool = False) -> float:
    if (
        isinstance(v, bool)
        or not isinstance(v, (int, float))
        or not math.isfinite(v)
        or (positive and v <= 0)
    ):
        raise ValueError(f"{name} 数值无效")
    return float(v)


def _mm(v: Any, name: str) -> float:
    return _number(v, name, positive=True) * _MM


def _net_rule(rules: Row) -> Row:
    out: Row = {k: _mm(rules.get(k + "_mil"), k) for k in _RULES}
    if out["via_d"] <= out["via_drill"]:
        raise ValueError("过孔直径必须大于钻孔直径")
    out["class"] = "/".join(str(out[k]) for k in _RULES)
    return out


def _overrides(rules: Row) -> dict[str, Row]:
    entries = rules.get("net_rules", {})
    if not isinstance(entries, dict):
        raise ValueError("逐网规则需要以精确网名为键")
    out: dict[str, Row] = {}
    for name, fields in entries.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(fields, dict):
            raise ValueError("逐网规则的网名或参数无效")
        if fields.keys() - _NET_FIELDS:
            raise ValueError(f"{name} 含不支持的逐网规则字段")
        out[name] = _net_rule({**rules, **fields})
    return out


def _outline(board: Row) -> Polygon:
    if board.get("outline_verified") is not True:
        raise ValueError("板框未经核实，不能试布")
    spec = board.get("outline")
    if not isinstance(spec, dict):
        raise ValueError("缺少板框")
    points = spec.get("polygon_mil")
    if not points:
        if spec.get("kind", "RECTANGLE") not in ("RECTANGLE", "ROUNDED_RECTANGLE"):
            raise ValueError("缺少板框轮廓")
        x, y, r, t = (_number(spec.get(k), "板框") for k in ("min_x", "min_y", "max_x", "max_y"))
        radius = _number(spec.get("corner_radius_mil", 0), "圆角")
        if radius < 0 or min(r - x, t - y) <= 0 or radius * 2 > min(r - x, t - y):
            raise ValueError("板框尺寸无效")
        if spec.get("kind") == "ROUNDED_RECTANGLE" and not radius:
            raise ValueError("圆角板框缺少半径")
        geom = box(x + radius, y + radius, r - radius, t - radius)
        if radius:
            geom = geom.buffer(radius, quad_segs=32)
        points = geom.exterior.coords
    # 上游外环取并集，再减去 outline_holes 的并集，不能靠反向环扣孔。
    try:
        poly = Polygon(points, spec.get("holes_mil", ()))
    except (ValueError, TypeError, IndexError) as exc:
        raise ValueError("板框或板内开槽顶点无效") from exc
    if not poly.is_valid or poly.is_empty or not math.isfinite(poly.area):
        raise ValueError("板框或板内开槽无效")
    return scale(poly, _MM, _MM, origin=(0, 0))


def _copper(pad: Row, angle: float, at: list[float]) -> Polygon:
    w = _mm(pad.get("copper_w", pad.get("w")), "焊盘宽")
    h = _mm(pad.get("copper_h", pad.get("h")), "焊盘高")
    kind = pad.get("shape")
    return pad_outline(kind, w, h, angle, *at)


def pad_outline(kind: str | None, w: float, h: float, angle: float, x: float, y: float) -> Polygon:
    """共用未投影铜形。宽、高、中心用同一单位，角度含器件和焊盘的旋转。"""
    if kind == "RECT":
        geom = box(-w / 2, -h / 2, w / 2, h / 2)
    elif kind in ("ROUND", "ELLIPSE", "CIRCLE"):
        geom = scale(Point(0, 0).buffer(1, quad_segs=_ARC_SEGMENTS), w / 2, h / 2, origin=(0, 0))
    elif kind == "OVAL":
        d = min(w, h)
        dx, dy = (w - d) / 2, (h - d) / 2
        axis = LineString([(-dx, -dy), (dx, dy)]) if dx or dy else Point(0, 0)
        geom = axis.buffer(d / 2, quad_segs=_ARC_SEGMENTS)
    else:
        raise ValueError(f"试布暂不支持焊盘形状 {kind}")
    return translate(rotate(geom, angle, origin=(0, 0)), x, y)


def _pose(part: Row, poses: dict[str, Pose]) -> Pose:
    ref = part["des"]
    base = (part["x"], part["y"], part["ang"])
    pose = poses.get(ref, base)
    if not isinstance(pose, (list, tuple)) or len(pose) != 3:
        raise ValueError(f"{ref} 需要绝对位置和角度")
    x, y, a = (_number(v, ref) for v in pose)
    if part.get("locked") and ((x, y) != base[:2] or (a - base[2]) % 360):
        raise ValueError(f"锁定器件 {ref} 不能移动或旋转")
    return x, y, a


def _feature(out: Row, part: Row, pad: Row, pose: Pose, *, mechanical: bool) -> None:
    x, y, a = pose
    ref = part["des"]
    dx, dy = rot_pt(_number(pad.get("x"), ref), _number(pad.get("y"), ref), a)
    at = [(x + dx) * _MM, (y + dy) * _MM]
    hw = _number(pad.get("hole_w", 0), "钻孔宽")
    hh = _number(pad.get("hole_h", 0), "钻孔高")
    if pad.get("hole_type", "") not in ("", "ROUND", "CIRCLE", "ELLIPSE", "SLOT", "OVAL"):
        raise ValueError(f"{ref} 钻孔形状不受支持")
    if min(hw, hh) < 0 or (
        not max(hw, hh) and (mechanical or pad.get("through_hole") or pad.get("layer_id") == 12)
    ):
        raise ValueError(f"{ref} 钻孔尺寸无效")
    # 未提供原始槽几何的旧输入继续用外接圆，已核实的槽孔同时保留精确长圆形。
    drill_r = max(hw, hh) * _MM / 2
    net = pad.get("net") or ""
    if not isinstance(net, str):
        raise ValueError(f"{ref} 焊盘网名无效")
    if mechanical or (drill_r and not net):
        out["holes"].append({"ref": ref, "at": at, "r": drill_r})
        if mechanical:
            return
    if pad.get("layer_id", 1) not in (1, 2, 12):
        raise ValueError(f"{ref} 焊盘层不受支持")
    layers = copper_layers(part, pad)
    if not set(layers).issubset(_SIDES) or len(layers) != (2 if drill_r else 1):
        raise ValueError(f"{ref} 焊盘层无效")
    if drill_r:
        layers = out["layers"]
    angle = (a + _number(pad.get("pad_angle", 0), "焊盘角度")) % 360
    if ring := pad.get("trial_polygon"):
        copper = translate(
            rotate(scale(Polygon(ring), _MM, _MM, origin=(0, 0)), a, origin=(0, 0)),
            x * _MM,
            y * _MM,
        )
    else:
        copper = _copper(pad, angle, at)
    item: Row = {
        "ref": ref,
        "num": str(pad.get("num", "")),
        "net": net,
        "at": at,
        "shapes": {layer: [list(copper.exterior.coords)] for layer in layers},
    }
    if slot := pad.get("trial_slot"):
        ox, oy, rotation = slot
        sx, sy = rot_pt(ox, oy, angle)
        center = [at[0] + sx * _MM, at[1] + sy * _MM]
        hole = _copper(dict(shape="OVAL", w=hw, h=hh), angle + rotation, center)
        if not copper.covers(hole):
            raise ValueError(f"{ref} 槽孔超出焊盘，请核对孔偏移与旋转")
        item["drill_shape"] = list(hole.exterior.coords)
        drill_r += math.hypot(ox, oy) * _MM
    if drill_r:
        item["drill_r"] = drill_r
    out["pads"].append(item)


def build_board(board: Row, poses: dict[str, Pose], rules: Row) -> Row:
    """在实读位姿上叠加稀疏目标。调用方还须从原始归档核实铜层和未解析图元。"""
    summary = board.get("routing_summary", {})
    if (
        not isinstance(summary, dict)
        or any(summary.values())
        or any(
            board.get(k)
            for k in (
                "tracks",
                "lines",
                "arcs",
                "vias",
                "pours",
                "copper_keepouts",
                "copper_shapes",
                "keepouts",
                "rule_regions",
                "rule_areas",
                "reserved_zones",
                "zones",
                "holes",
            )
        )
    ):
        raise ValueError("试布不支持已有铜、规则区或未归属的板级钻孔")
    poly = _outline(board)
    default = _net_rule(rules)
    by_name = _overrides(rules)
    stack = list(board.get("copper_stack", _SIDES))
    if stack not in (list(_SIDES), ["Top", "Inner1", "Inner2", "Bottom"]):
        raise ValueError("试布仅支持已核实的双层或四层板")
    out: Row = {
        "layers": stack,
        "nets": {},
        "pads": [],
        "holes": [],
        "tracks": [],
        "vias": [],
        "copper_shapes": [],
        "pours": [],
        "keepouts": [],
        "outline": [list(poly.exterior.coords)],
        "outline_holes": [list(r.coords) for r in poly.interiors],
        "rules": {
            "min_track": default["width"],
            "min_clearance": default["clearance"],
            "edge_clearance": _mm(rules.get("edge_mil"), "板边间距"),
            "hole_clearance": _mm(rules.get("hole_clearance_mil"), "孔铜间距"),
            "hole_to_hole": _mm(rules.get("hole_to_hole_mil"), "孔间距"),
        },
    }
    parts = layout_geometry(board)["components"]
    refs = {c["des"] for c in parts}
    if (
        len(refs) != len(parts)
        or not all(isinstance(s, str) and s.strip() for s in refs)
        or not refs
        or poses.keys() - refs
    ):
        raise ValueError("试布位号为空、重复或目标含未知器件")
    for part in parts:
        if part["des"] in board.get("fixed_overhang", []) and part["des"] in poses:
            raise ValueError("原位本体外伸器件需保持固定")
        if part.get("side") not in _SIDES or part.get("fp_verified") is False:
            raise ValueError(f"{part['des']} 板面或封装未核实")
        pose = _pose(part, poses)
        for p in part["pads"]:
            _feature(out, part, p, pose, mechanical=False)
        for hole in part.get("holes", []):
            _feature(out, part, hole, pose, mechanical=True)
    for net in sorted({p["net"] for p in out["pads"] if p["net"]}):
        rule = by_name.get(net, default).copy()
        out["nets"][net] = rule
        for key, field in (("min_track", "width"), ("min_clearance", "clearance")):
            out["rules"][key] = min(out["rules"][key], rule[field])
    if not out["nets"]:
        raise ValueError("没有可试布网络")
    for keep in board.get("trial_keepouts", []):
        net = keep.get("source_net", "")
        clearance = by_name.get(net, default)["clearance"] if keep["tracks"] else 0
        out["keepouts"].append(dict(keep, clearance=clearance))
    if board.get("trial_notes"):
        out.update(trial_notes=board["trial_notes"], fixed_overhang=board["fixed_overhang"])
    return out
