"""把离线快照中的特殊图元绑定到板层和封装实例。仅解读可验证的子集。"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from typing import Any

from shapely.geometry import Point, Polygon, box  # type: ignore[import-untyped]

from .generic_board import inside_outline, physical_features

Row = dict[str, Any]
_MM = 0.0254


def _number(value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("特殊图元坐标或尺寸无效")
    return float(value)


def _key(row: Row, kind: str) -> Any:
    try:
        value = json.loads(row.get("_record_id", ""))
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{kind} 归属标识无效") from exc
    if not isinstance(value, list) or len(value) != 2 or value[0] != kind:
        raise ValueError(f"{kind} 归属标识无效")
    return value[1]


def _polygon(data: Row) -> Polygon:
    # https://prodocs.lceda.cn/cn/format/primitives/reference/t-pcb-single-polygon/
    path = data.get("defaultPad", {}).get("path")
    if not isinstance(path, list) or len(path) < 9 or path[2] != "L" or len(path) % 2 != 1:
        raise ValueError("暂只支持单一闭合直线多边形焊盘")
    coords = list(map(_number, path[:2] + path[3:]))
    points = list(zip(coords[::2], coords[1::2], strict=True))
    if points[0] != points[-1]:
        raise ValueError("多边形焊盘未闭合")
    shape = Polygon(points)
    if not shape.is_valid or shape.area <= 0:
        raise ValueError("多边形焊盘轮廓无效")
    return shape


def _special_pad(data: Row, parts: list[Row]) -> bool:
    hole = data.get("hole") or {}
    polygon = (data.get("defaultPad") or {}).get("padType") == "POLYGON"
    slot = hole.get("holeType") == "SLOT"
    if not (polygon or slot):
        return False
    if data.get("specialPad") or not parts or not data.get("_record_id"):
        raise ValueError("无法关联分层焊盘或特殊焊盘封装")
    # https://prodocs.lceda.cn/cn/format/primitives/footprint/pad/
    ox = _number(data.get("padOffsetX", 0))
    oy = _number(data.get("padOffsetY", 0))
    for part in parts:
        matches = [p for p in part["pads"] if p.get("id") == data["_record_id"]]
        if len(matches) != 1 or matches[0]["num"] != data.get("num"):
            raise ValueError("特殊焊盘与原始引脚未一一匹配")
        p = matches[0]
        sign = -1 if part["side"] == "Bottom" else 1
        if polygon:
            if (
                slot
                or data.get("layerId") not in (1, 2)
                or hole.get("width")
                or hole.get("height")
                or data.get("padAngle") != 0
            ):
                raise ValueError("暂不支持带孔或非零局部角度的多边形焊盘")
            poly = _polygon(data)
            if not poly.covers(Point(p["x"], sign * p["y"])):
                raise ValueError("多边形焊盘原点未被铜形覆盖")
            p["trial_polygon"] = [(x, sign * y) for x, y in poly.exterior.coords]
        else:
            if (
                data.get("layerId") != 12
                or data.get("plated") is not True
                or min(_number(hole.get("width")), _number(hole.get("height"))) <= 0
            ):
                raise ValueError("仅支持导通镀铜槽孔")
            p["trial_slot"] = [ox, sign * oy, sign * _number(data.get("relativeAngle", 0))]
    return True


def _fill_holes(data: Row, parts: list[Row]) -> int:
    # https://prodocs.lceda.cn/cn/format/primitives/footprint/fill/
    paths = data.get("path")
    if (
        not parts
        or not isinstance(paths, list)
        or not paths
        or not data.get("_record_id")
        or data.get("fillStyle") != "SOLID"
        or data.get("netName")
        or data.get("isBridgingCopper")
        or data.get("networkList")
        or data.get("refs")
    ):
        raise ValueError("多层槽孔未定位或含未支持的铜连接")
    for path in paths:
        if not isinstance(path, list) or len(path) != 4 or path[0] != "CIRCLE":
            raise ValueError("封装层 12 的 FILL 暂只支持独立圆孔")
        x, y, r = map(_number, path[1:])
        if r <= 0 or _number(data.get("width")) < 0:
            raise ValueError("多层槽孔半径或轮廓线宽无效")
        for part in parts:
            part.setdefault("holes", []).append(
                dict(
                    id=data["_record_id"],
                    x=x,
                    y=-y if part["side"] == "Bottom" else y,
                    hole_type="ROUND",
                    hole_w=2 * r,
                    hole_h=2 * r,
                )
            )
    return len(paths) * len(parts)


def _keepout(kind: str, data: Row, layer: str) -> Row:
    if kind == "REGION":
        # https://prodocs.lceda.cn/cn/format/primitives/reference/e-prohibit-type/
        paths = data.get("path", [])
        if (
            data.get("regionType") != "PROHIBIT"
            or data.get("prohibitType") != ["COPPER"]
            or not isinstance(paths, list)
            or len(paths) != 1
        ):
            raise ValueError("REGION 未建模的约束区域或复合禁止类型")
        rect = paths[0]
        if not isinstance(rect, list) or len(rect) != 7 or rect[0] != "R" or rect[5:] != [0, 0]:
            raise ValueError("暂只支持矩形禁止覆铜区域")
        x, y, w, h = map(_number, rect[1:5])
        if min(w, h) <= 0:
            raise ValueError("禁止覆铜区域无效")
        geom = box(x * _MM, (y - h) * _MM, (x + w) * _MM, y * _MM)
        return dict(
            layers=[layer],
            polys=[list(geom.exterior.coords)],
            tracks=False,
            vias=False,
            pours=True,
            reason="禁止覆铜",
            clearance=0,
        )
    x, y, width = map(_number, [data.get("startX"), data.get("startY"), data.get("width")])
    if x != _number(data.get("endX")) or y != _number(data.get("endY")) or width <= 0:
        raise ValueError("LINE 试布不接受已有走线")
    # 零长线按圆头直径的外切多边形保守占位，禁止计作连接。
    disc = Point(x * _MM, y * _MM).buffer(width * _MM / 2 / math.cos(math.pi / 128), quad_segs=32)
    return dict(
        layers=[layer],
        polys=[list(disc.exterior.coords)],
        tracks=True,
        vias=True,
        pours=True,
        reason="零长铜线占位",
        source_net=data.get("netName", ""),
        clearance=0,
    )


def project(
    board: Row,
    records: list[tuple[str, Row, bool]],
    layer_names: dict[int, str],
    check: Callable[[str, Row, bool], None],
) -> None:
    """不跨档案猜测覆铜归属。只在没有活动父 POUR 时将孤立结果作为诊断。"""
    parts: dict[str, list[Row]] = {}
    nets = {p["net"] for c in board["components"] for p in c["pads"] if p.get("net")}
    for part in board["components"]:
        parts.setdefault(part["fp_uuid"], []).append(part)
    keep = []
    notes = []
    holes = slots = polygons = 0
    orphan: set[str] = set()
    for kind, data, fp in records:
        if fp:
            group = parts.get(data.get("_fp_id", ""), [])
            if kind == "FILL" and data.get("layerId") == 12:
                holes += _fill_holes(data, group)
                continue
            if kind == "PAD" and _special_pad(data, group):
                if (data.get("hole") or {}).get("holeType") == "SLOT":
                    slots += len(group)
                else:
                    polygons += len(group)
                continue
        elif kind == "POURED":
            # https://prodocs.lceda.cn/cn/format/primitives/pcb/poured/
            parent = _key(data, kind)
            if (
                not isinstance(parent, str)
                or not parent
                or parent in orphan
                or not isinstance(data.get("pourFill"), list)
            ):
                raise ValueError("覆铜结果缺少有效的所属边框标识")
            orphan.add(parent)
            continue
        elif kind == "LAYER_FILL":
            layer = _key(data, kind)
            if type(layer) is not int or layer not in layer_names or data.get("fill") != []:
                raise ValueError("内电层存在有效填充或无明确层序，不能覆盖")
            notes.append(f"内层 {layer} 的 LAYER_FILL 为空")
            continue
        elif kind in {"LINE", "REGION"} and data.get("layerId") in layer_names:
            if kind == "LINE" and (
                not isinstance(data.get("netName"), str) or data["netName"] not in nets
            ):
                raise ValueError("LINE 原有零长铜点网络不明，不能可靠设置避让")
            keep.append(_keepout(kind, data, layer_names[data["layerId"]]))
            continue
        check(kind, data, fp)
    if orphan:
        summary = board["routing_summary"]
        if len(orphan) != summary.get("pours"):
            raise ValueError("悬空覆铜缓存与归档统计不一致")
        board["source_routing_summary"] = summary
        board["routing_summary"] = dict(summary, pours=0)
        notes.append(f"未发现父 POUR，{len(orphan)} 条悬空 POURED 缓存仅在离线试布中排除，原档待核")
    if keep:
        n = sum(k["tracks"] for k in keep)
        notes.append(f"{len(keep) - n} 处禁止覆铜，{n} 个零长铜点按原层避让")
    if holes or slots or polygons:
        notes.append(f"已投影 {holes} 个机械圆孔、{slots} 个镀铜槽孔、{polygons} 个多边形焊盘")
    overhang = []
    for part in board["components"]:
        features = physical_features(part, (part["x"], part["y"], part["ang"]))
        if (
            part.get("body_bbox_source") == "COMPONENT_SHAPE"
            and part["pads"]
            and not inside_outline(features[0].box, board["outline"], 0)
            and all(inside_outline(f.box, board["outline"], 0) for f in features[1:])
        ):
            overhang.append(part["des"])
    if overhang:
        notes.append("保留原位本体外伸，焊盘均在板内，机械待核 " + "、".join(sorted(overhang)))
    board.update(trial_keepouts=keep, trial_notes=notes, fixed_overhang=sorted(overhang))
