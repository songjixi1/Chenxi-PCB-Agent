"""用嘉立创实际 Gerber 笔画检查文字、开窗和板边，单位为毫米。"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from gerbonara import GerberFile  # type: ignore[import-untyped]
from gerbonara.utils import approximate_arc  # type: ignore[import-untyped]
from shapely import LineString, Point, Polygon, box, union_all  # type: ignore[import-untyped]
from shapely.affinity import rotate  # type: ignore[import-untyped]
from shapely.ops import polygonize  # type: ignore[import-untyped]

from .generic_board import silkscreen_world_bbox

Row = dict[str, Any]


def primitives(data: str) -> list[Any]:
    if "%MOMM*%" not in data:
        raise ValueError("未确认毫米制图层")
    return [p for obj in GerberFile.from_string(data).objects for p in obj.to_primitives()]


def shape(p: Any, center: bool = False) -> Any:
    t = type(p).__name__
    if t == "Circle":
        return Point(p.x, p.y).buffer(p.r, quad_segs=32)
    if t == "Rectangle":
        rect = box(p.x - p.w / 2, p.y - p.h / 2, p.x + p.w / 2, p.y + p.h / 2)
        return rotate(rect, p.rotation, use_radians=True)
    if t == "ArcPoly":
        if any(p.arc_centers):
            poly_pts: list[tuple[float, float]] = []
            for seg in p.segments:
                (x1, y1), (x2, y2), arc_info = seg
                clockwise, center = arc_info
                if clockwise is None or not isinstance(center, (tuple, list)):
                    poly_pts.append((float(x1), float(y1)))
                else:
                    cx, cy = float(center[0]), float(center[1])
                    arc_pts = list(
                        approximate_arc(
                            cx,
                            cy,
                            float(x1),
                            float(y1),
                            float(x2),
                            float(y2),
                            bool(clockwise),
                            max_error=0.0005,
                            clip_max_error=False,
                        )
                    )
                    if arc_pts:
                        poly_pts.extend(arc_pts[:-1])
            return Polygon(poly_pts).buffer(0)
        return Polygon(p.outline).buffer(0)
    if t not in ("Arc", "Line"):
        raise ValueError("未支持的制版图元")
    pts = (
        [(p.x1, p.y1), (p.x2, p.y2)]
        if t == "Line"
        else list(
            approximate_arc(
                p.cx,
                p.cy,
                p.x1,
                p.y1,
                p.x2,
                p.y2,
                p.clockwise,
                max_error=0.0005,
                clip_max_error=False,
            )
        )
    )
    if t == "Arc":
        pts[0], pts[-1] = (p.x1, p.y1), (p.x2, p.y2)
    line = LineString(pts)
    return line if center else line.buffer(p.width / 2, quad_segs=24)


def merge(items: list[tuple[Any, bool]]) -> Any:
    dark = []
    for g, add in items:
        if add:
            dark.append(g)
        else:
            dark = [union_all(dark).difference(g)]
    return union_all(dark)


def _optional_artwork(layers: dict[str, str], key: str) -> Any:
    """旧导出可能只含文字和阻焊。缺层保留为未知，不推定铜皮或钢网。"""
    if key not in layers:
        return None
    return merge([(shape(p), p.polarity_dark) for p in primitives(layers[key])])


def _regions(geometry: Any) -> list[Row]:
    return [
        dict(bounds=g.bounds, area=g.area)
        for g in getattr(geometry, "geoms", [geometry])
        if g.area > 0
    ]


def _text_bounds(s: Row) -> tuple[float, float, float, float]:
    """文字框仅用于认领笔画，按文字所在丝印层和原生锚点计算，返回毫米。"""
    left, bottom, right, top = silkscreen_world_bbox(
        s["text"], s["x"], s["y"], s["angle"], s["font_size"], s["stroke_width"], s["origin"]
    )
    if s["layer"] == 4:
        # 底面角度从背视方向读。先按该方向旋转，再绕文字锚点翻转 X，保留板坐标及 Y。
        left, right = 2 * s["x"] - right, 2 * s["x"] - left
    return left * 0.0254, bottom * 0.0254, right * 0.0254, top * 0.0254


def printed(layers: dict[str, str], board: Row, out: Path) -> Row:
    edges = [shape(p, True) for p in primitives(layers["GKO"])]
    contours = list(polygonize(edges))
    if not contours:
        raise ValueError("原生板框无法闭合")
    outline = max(contours, key=lambda g: g.area)
    result: Row = dict(unit="mm", arc_error_mm=0.0005, sides={})
    for silk, mask, layer in (("GTO", "GTS", 3), ("GBO", "GBS", 4)):
        windows = merge([(shape(p), p.polarity_dark) for p in primitives(layers[mask])])
        expected = {}
        for p in board["components"]:
            s = p.get("silkscreen")
            if s and s.get("visible") and s["layer"] == layer:
                expected[p["des"]] = s
        for n, s in enumerate(board["board_strings"]):
            if s["layer"] == layer and s["text"]:
                expected["#" + str(n)] = s
        boxes = {d: _text_bounds(s) for d, s in expected.items()}
        letters = primitives(layers["text" + silk])
        strokes = Counter(str(p) for p in letters)
        graphics = []
        for p in primitives(layers[silk]):
            if strokes[str(p)]:
                strokes[str(p)] -= 1
            else:
                graphics.append((shape(p), p.polarity_dark))
        if any(strokes.values()) or (letters and not boxes):
            raise ValueError("原生文字图层无法与完整丝印对应")
        art = merge(graphics)
        groups = defaultdict(list)
        for p in letters:
            geom = shape(p)
            x, y = geom.centroid.coords[0]

            def distance(
                d: str, x: float = x, y: float = y, candidates: Row = boxes
            ) -> tuple[float, float]:
                a, b, c, e = candidates[d]
                gap = math.hypot(max(a - x, 0, x - c), max(b - y, 0, y - e))
                # 长位号的保守框可能罩住相邻短位号。框内同距时按归一化中心距判别，避免按遍历顺序抢笔。
                center = math.hypot(
                    (2 * x - a - c) / max(c - a, 1e-9), (2 * y - b - e) / max(e - b, 1e-9)
                )
                return gap, center

            owner = min(boxes, key=distance)
            groups[owner].append((geom, p.polarity_dark))
        ink = {k: merge(v) for k, v in groups.items()}
        overlaps = [
            [d, e] for d, g in ink.items() for e, h in ink.items() if d < e and g.intersects(h)
        ]
        defects = dict(
            missing=sorted(boxes.keys() - ink.keys()),
            ink_overlap=overlaps,
            mask=[d for d, g in ink.items() if windows.intersects(g)],
            outside=[d for d, g in ink.items() if not outline.covers(g)],
            footprint=[d for d, g in ink.items() if art.intersects(g)],
        )
        from .generic_board import layout_geometry, pad_world_bbox

        # 先求真实制版图形交集。开窗通常大于铜面，钢网也可能缩扩，三项分开计量。
        intersection = art.intersection(windows)
        metal = _optional_artwork(layers, silk[:2] + "L")
        paste = _optional_artwork(layers, silk[:2] + "P")
        exposed = intersection.intersection(metal) if metal is not None else None
        exposed_contacts = []
        contact = []
        for part in layout_geometry(board)["components"]:
            for pad in part["pads"]:
                if not pad.get("through_hole") and part["layer"] != layer - 2:
                    continue
                copper = box(
                    *(v * 0.0254 for v in pad_world_bbox(pad, part["x"], part["y"], part["ang"]))
                )
                area = art.intersection(copper.buffer(0.1)).intersection(windows).area
                if area > 0:
                    contact.append(dict(des=part["des"], pad=pad["num"], area=round(area, 6)))
                    # 焊盘包围盒只用于定位。邻近焊盘的归属可能重叠，禁止直接加和。
                    if exposed is not None and (hit := exposed.intersection(copper).area) > 0:
                        exposed_contacts.append(dict(des=part["des"], pad=pad["num"], area=hit))
        result["sides"][silk] = dict(
            graphics_contacts=contact,
            exposed_copper_area_mm2=exposed.area if exposed is not None else None,
            exposed_copper_contacts=exposed_contacts,
            exposed_copper_intersections=_regions(exposed) if exposed is not None else [],
            paste_graphics_area_mm2=art.intersection(paste).area if paste is not None else None,
            visible=len(expected),
            paths=len(letters),
            defects=defects,
            mask_graphics_area_mm2=intersection.area,
            intersections=_regions(intersection),
            bounds={k: v.bounds for k, v in ink.items()},
        )
        if not ink:
            continue
        x0, y0, x1, y1 = outline.bounds
        view = f"{x0 - 1} {-y1 - 1} {x1 - x0 + 2} {y1 - y0 + 2}"
        svg = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="1800" viewBox="{view}">',
            '<rect x="-10000" y="-10000" width="20000" height="20000" fill="#101a27"/>',
            '<g transform="scale(1,-1)">',
        ]
        for obj, color in [
            (outline, "#124d43"),
            (windows, "#e8b566"),
            (art, "#a8cebf"),
            (union_all(list(ink.values())), "#ffffff"),
        ]:
            svg.append(
                obj.simplify(0.003)
                .svg(fill_color=color)
                .replace('stroke-width="2.0"', 'stroke-width="0"')
                .replace('opacity="0.6"', 'opacity="1"')
            )
        svg.append("</g></svg>")
        (out / (silk + ".svg")).write_text("\n".join(svg), "utf8")
    # 保留原文字核验口径。任一面存在交集即报风险，两面铜层齐全才能确认无交集。
    result["clear"] = all(not any(s["defects"].values()) for s in result["sides"].values())
    areas = [s["exposed_copper_area_mm2"] for s in result["sides"].values()]
    result["exposed_copper_clear"] = (
        False
        if any(area is not None and area > 0 for area in areas)
        else None
        if None in areas
        else True
    )
    result["graphics_scope"] = "非文字丝印与开窗、开窗内铜面、钢网分别求交。焊盘包围盒仅辅助定位。"
    return result
