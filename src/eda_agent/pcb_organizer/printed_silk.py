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
            raise ValueError("含弧区域尚不支持")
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
        boxes = {
            d: box(
                *(
                    v * 0.0254
                    for v in silkscreen_world_bbox(
                        s["text"],
                        s["x"],
                        s["y"],
                        s["angle"],
                        s["font_size"],
                        s["stroke_width"],
                        s["origin"],
                    )
                )
            )
            for d, s in expected.items()
        }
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
        candidates = {k: g.bounds for k, g in boxes.items()}
        for p in letters:
            geom = shape(p)
            x, y = geom.centroid.coords[0]

            def distance(d: str, x: float = x, y: float = y, candidates: Row = candidates) -> float:
                a, b, c, e = candidates[d]
                return math.hypot(max(a - x, 0, x - c), max(b - y, 0, y - e))

            owner = min(candidates, key=distance)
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
        result["sides"][silk] = dict(
            graphics_contacts=contact,
            visible=len(expected),
            paths=len(letters),
            defects=defects,
            mask_graphics_area_mm2=art.intersection(windows).area,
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
    result["clear"] = all(not any(s["defects"].values()) for s in result["sides"].values())
    return result
