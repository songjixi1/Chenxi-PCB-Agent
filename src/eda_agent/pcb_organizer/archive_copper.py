"""从原生归档提取正片走线和填充轮廓，单位 mil，保持与试布输入隔离。"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable
from typing import Any

import shapely as sh  # type: ignore[import-untyped]

from .board_outline import _path, _sweep

Row = dict[str, Any]
_ERRORS = (KeyError, ValueError, TypeError, IndexError, ArithmeticError, sh.errors.GEOSException)


def number(value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("坐标或尺寸无效")
    return float(value)


def line_points(data: Row, arc: bool) -> list[tuple[float, float]]:
    first, last = [(number(data[k + "X"]), number(data[k + "Y"])) for k in ("start", "end")]
    if arc:
        angle = number(data.get("angle", data.get("arcAngle", data.get("sweepAngle"))))
        return [first, *_sweep(first, last, angle)]
    return [first, last]


def _area(paths: Any, scale: float) -> Any:
    if not isinstance(paths, list) or not paths:
        raise ValueError("缺少有效填充路径")
    if not isinstance(paths[0], list):
        paths = [paths]
    rings = [[(x * scale, y * scale) for x, y in _path(p).points] for p in paths]
    shape = sh.Polygon(rings[0], rings[1:])
    if not shape.is_valid:
        # 允许相切的镂空轮廓，不允许通过清理自交凭空增加或减少面积。
        cleaned = sh.make_valid(shape)
        if not math.isclose(cleaned.area, shape.area, rel_tol=1e-8, abs_tol=1e-6):
            raise ValueError("自交填充面积不确定")
        shape = cleaned
    if shape.is_empty or not shape.area:
        raise ValueError("空填充路径")
    return shape


def _polygons(shape: Any) -> Iterable[Any]:
    if shape.geom_type == "Polygon":
        yield shape
    elif hasattr(shape, "geoms"):
        for geom in shape.geoms:
            yield from _polygons(geom)


def _children(record: Any, parents: dict[str, Any]) -> tuple[int, str, list[Any]]:
    kind = record.kind
    key = json.loads(record.local_id)
    if not isinstance(key, list) or len(key) != 2 or key[0] != kind:
        raise ValueError("填充记录归属不明")
    if kind == "POURED":
        parent = parents.get(key[1])
        if parent is None:
            raise ValueError("覆铜结果无父边框")
        children = record.data["pourFill"]
        code, net = parent.data["layerId"], parent.data.get("netName")
    else:
        code, net = key[1], record.data.get("netName")
        children = record.data["fill"]
    if not isinstance(children, list) or type(code) is not int:
        raise ValueError("填充结果格式不明")
    if (
        type(record.data.get("layerId", code)) is not int
        or record.data.get("layerId", code) != code
    ):
        raise ValueError("填充结果与所属层冲突")
    return code, str(net or ""), children


def copper_shapes(host: Any, active: set[int], nets: set[str] | None = None) -> Row:
    """解析已存在铜形。仅使用父记录核实的结果，完全忽略待重铺的边框面积。"""
    traces, vias, areas, issues = [], [], [], []
    parents = {r.local_id: r for r in host.records if not r.deleted and r.kind == "POUR"}
    seen = set()
    for row in host.records:
        if row.deleted:
            continue
        data, kind = row.data, row.kind
        code = data.get("layerId")
        net = str(data.get("netName") or "")
        pid = row.local_id
        try:
            if kind in {"POURED", "LAYER_FILL"}:
                code, net, children = _children(row, parents)
                if not children:
                    continue
                if code not in active:
                    raise ValueError("填充层未核实为正片")
                pieces = []
                for child in children:
                    if not isinstance(child, dict):
                        raise ValueError("缺少有效填充图元")
                    layer = child.get("layerId", code)
                    owner = str(child.get("netName") or net)
                    if type(layer) is not int or layer != code or (net and owner != net):
                        raise ValueError("子填充与所属层或网络不符")
                    if nets is not None and owner not in nets:
                        continue
                    if child.get("fill") is not True or child.get("strokeWidth", 0) != 0:
                        raise ValueError("存在非实心或带描边的填充结果")
                    # POURED / LAYER_FILL 的缓存路径按 10 mil 记录，原始 FILL 仍为 mil。
                    area = _area(child["path"], 10.0)
                    for poly in _polygons(area):
                        pieces.append(dict(id=pid, code=code, net=owner, kind=kind, shape=poly))
                areas.extend(pieces)
                if kind == "POURED":
                    seen.add(json.loads(row.local_id)[1])
                continue
            if nets is not None and net not in nets:
                continue
            if kind == "VIA":
                if data.get("viaType") != "NORMAL":
                    raise ValueError("非普通贯穿孔")
                skip = data.get("unusedInnerLayers") or []
                if not isinstance(skip, list) or any(type(n) is not int for n in skip):
                    raise ValueError("过孔避空层不明确")
                d, h = number(data["viaDiameter"]), number(data["holeDiameter"])
                if not d > h > 0:
                    raise ValueError("孔径无效")
                vias.append(
                    dict(
                        id=pid,
                        at=[number(data["centerX"]), number(data["centerY"])],
                        d=d,
                        drill=h,
                        net=net,
                        excluded=skip,
                    )
                )
                continue
            if type(code) is not int or code not in active:
                if (
                    kind in {"LINE", "ARC", "TEARDROP", "FILL"}
                    and type(code) is int
                    and 15 <= code <= 46
                ):
                    raise ValueError("未核实为正片的铜层")
                continue
            if kind in {"LINE", "ARC"}:
                points = line_points(data, kind == "ARC")
                width = number(data["width"])
                if width <= 0:
                    raise ValueError("线宽无效")
                traces.append(dict(id=pid, code=code, net=net, points=points, w=width, kind=kind))
            elif kind in {"FILL", "TEARDROP"}:
                if data.get("fillStyle", "SOLID") != "SOLID":
                    raise ValueError("非实心填充")
                for poly in _polygons(_area(data["path"], 1.0)):
                    areas.append(dict(id=pid, code=code, net=net, kind=kind, shape=poly))
            elif kind in {"POLY", "CIRCLE", "RECT", "STRING", "TEXT"}:
                raise ValueError("未展开为实铜的图形")
        except _ERRORS as exc:
            issues.append(f"{kind} {pid} · {exc}")
    for key, parent in parents.items():
        if key not in seen and (nets is None or parent.data.get("netName") in nets):
            issues.append(f"POUR {key} 未找到可用结果")
    return dict(tracks=traces, vias=vias, areas=areas, issues=issues)
