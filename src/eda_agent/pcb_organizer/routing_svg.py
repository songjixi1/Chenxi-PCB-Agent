"""分层可布线性试算图：同坐标叠加障碍、拥堵格、切面和局部探针。

图只展示试算证据，不是实际布线、不是DRC结果，也不生成铜。
"""

from __future__ import annotations

import html
import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import generic_board as geo
from .constraint_graph import component_box
from .power_paths import MIL_MM

Row = dict[str, Any]
Point = tuple[float, float]


def _num(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _probe_result(item: Row) -> Row:
    result = item.get("result")
    return result if isinstance(result, dict) else item


def _probe_layer(item: Row, result: Row) -> str:
    return str(result.get("best_layer") or result.get("layer") or item.get("layer") or "Top")


def _path_points(result: Row) -> list[Point]:
    points = []
    for point in result.get("path") or []:
        if isinstance(point, (list, tuple)) and len(point) >= 2:
            points.append((_num(point[0]), _num(point[1])))
    return points


def _probe_color(status: str) -> str:
    if status == "DIRECT_CLEAR":
        return "#22c55e"
    if status == "FOUND":
        return "#84cc16"
    return "#ef4444"


def _keepouts(board: Row) -> list[tuple[float, float, float, float]]:
    result = []
    for name in ("prohibited_regions", "keepouts", "copper_keepouts"):
        for item in board.get(name, ()) or ():
            if hasattr(item, "model_dump"):
                item = item.model_dump()
            if isinstance(item, Mapping):
                if item.get("verified") is not True:
                    continue
                item = [item.get(k + "_mil") for k in ("min_x", "min_y", "max_x", "max_y")]
            if isinstance(item, (list, tuple)) and len(item) == 4:
                values = (_num(item[0]), _num(item[1]), _num(item[2]), _num(item[3]))
                if values[0] < values[2] and values[1] < values[3]:
                    result.append(values)
    return result


def render_routing_svg(
    board: Row,
    poses: Mapping[str, Any],
    out_svg: Path,
    *,
    probes: list[Row] | None = None,
    congestion_cells: list[Row] | None = None,
    cell_mil: float | None = None,
    capacity: Row | None = None,
    layers: tuple[str, ...] = ("Top", "Bottom"),
    title: str = "可布线性试算",
) -> str:
    """把同次运行的分层障碍、拥堵格、切面与探针画成只读 SVG。"""
    outline = board.get("outline") or {}
    min_x, min_y = _num(outline.get("min_x")), _num(outline.get("min_y"))
    max_x, max_y = _num(outline.get("max_x"), 100.0), _num(outline.get("max_y"), 100.0)
    span_x, span_y = max(max_x - min_x, 100.0), max(max_y - min_y, 100.0)
    panel_w = 1100.0
    pad = 34.0
    gap = 28.0
    header = 72.0
    legend_h = 86.0
    scale = (panel_w - 2 * pad) / span_x
    panel_h = span_y * scale + 2 * pad
    total_w = len(layers) * panel_w + max(0, len(layers) - 1) * gap
    total_h = header + panel_h + legend_h
    parts = {str(p.get("des")): p for p in board.get("components", [])}
    cells = [cell for cell in (congestion_cells or []) if isinstance(cell, dict)]
    probe_rows = [item for item in (probes or []) if isinstance(item, dict)]
    worst = (capacity or {}).get("worst") if isinstance(capacity, dict) else None
    if not isinstance(worst, dict):
        worst = None
    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{int(total_w)}" height="{int(total_h)}" '
        f'viewBox="0 0 {int(total_w)} {int(total_h)}" '
        'style="background:#0b1220;font-family:Consolas,monospace">',
        f'<text x="{int(pad)}" y="26" fill="#f8fafc" font-size="18" font-weight="bold">'
        f"{html.escape(title)} · 试算，未布线</text>",
        f'<text x="{int(pad)}" y="48" fill="#cbd5e1" font-size="11">'
        f"板框 {round(span_x * MIL_MM, 2)} × {round(span_y * MIL_MM, 2)} mm · "
        f"探针 {len(probe_rows)} · 拥堵格 {len(cells)} · 分层同坐标 · 仅只读分析</text>",
    ]
    for index, layer in enumerate(layers):
        offset = index * (panel_w + gap)

        def sx(wx: float, offset: float = offset) -> float:
            return round(offset + pad + (wx - min_x) * scale, 2)

        def sy(wy: float) -> float:
            return round(header + pad + (max_y - wy) * scale, 2)

        lines.append(f'<g id="layer-{html.escape(layer)}" data-layer="{html.escape(layer)}">')
        lines.append(
            f'<text x="{round(offset + pad, 2)}" y="{round(header - 10, 2)}" fill="#e2e8f0" '
            f'font-size="14" font-weight="bold">{html.escape(layer)} 层 · 试算，未布线</text>'
        )
        polygon = outline.get("polygon_mil") or [
            [min_x, min_y],
            [max_x, min_y],
            [max_x, max_y],
            [min_x, max_y],
        ]
        points = " ".join(
            f"{sx(float(x))},{sy(float(y))}" for x, y in polygon if isinstance(x, (int, float))
        )
        lines.append(
            f'<polygon points="{points}" fill="#082f24" stroke="#facc15" stroke-width="1.5"/>'
        )
        for hole in outline.get("holes_mil") or []:
            hole_points = " ".join(
                f"{sx(float(x))},{sy(float(y))}" for x, y in hole if isinstance(x, (int, float))
            )
            if hole_points:
                lines.append(
                    f'<polygon points="{hole_points}" fill="#0b1220" stroke="#facc15" stroke-width="1"/>'
                )
        for des, part in parts.items():
            at = poses.get(des)
            if not at:
                continue
            try:
                bx0, by0, bx1, by1 = component_box(part, at)
            except (KeyError, TypeError, ValueError, IndexError):
                continue
            lines.append(
                f'<rect x="{sx(bx0)}" y="{sy(by1)}" width="{max(2.0, round((bx1 - bx0) * scale, 2))}" '
                f'height="{max(2.0, round((by1 - by0) * scale, 2))}" fill="none" '
                f'stroke="#64748b" stroke-width="0.7" stroke-dasharray="3 2"/>'
            )
            lines.append(
                f'<text x="{sx((bx0 + bx1) / 2)}" y="{sy((by0 + by1) / 2) + 3}" fill="#94a3b8" '
                f'font-size="7" text-anchor="middle">{html.escape(str(des))}</text>'
            )
        for kx0, ky0, kx1, ky1 in _keepouts(board):
            lines.append(
                f'<rect x="{sx(kx0)}" y="{sy(ky1)}" width="{max(1.0, (kx1 - kx0) * scale)}" '
                f'height="{max(1.0, (ky1 - ky0) * scale)}" fill="#f97316" fill-opacity="0.16" '
                f'stroke="#fb923c" stroke-width="0.8" stroke-dasharray="4 2"/>'
            )
        if cells and cell_mil:
            for cell in cells:
                gx, gy = int(_num(cell.get("gx"))), int(_num(cell.get("gy")))
                ratio = max(0.0, _num(cell.get("congestion_ratio")))
                cx0, cy0 = min_x + gx * cell_mil, min_y + gy * cell_mil
                lines.append(
                    f'<rect x="{sx(cx0)}" y="{sy(cy0 + cell_mil)}" '
                    f'width="{max(1.0, cell_mil * scale)}" height="{max(1.0, cell_mil * scale)}" '
                    f'fill="#ef4444" fill-opacity="{round(min(0.72, 0.12 + ratio * 0.6), 3)}"/>'
                )
        for des, part in parts.items():
            at = poses.get(des)
            if not at:
                continue
            for pad_rec in part.get("pads") or []:
                try:
                    if layer not in geo.copper_layers(part, pad_rec):
                        continue
                    bx0, by0, bx1, by1 = geo.pad_world_bbox(pad_rec, *at)
                except (KeyError, TypeError, ValueError, IndexError):
                    continue
                fill = "#dc2626" if layer == "Top" else "#2563eb"
                if pad_rec.get("through_hole") or pad_rec.get("layer_id") in (12, 11):
                    fill = "#eab308"
                lines.append(
                    f'<rect x="{sx(bx0)}" y="{sy(by1)}" width="{max(1.0, (bx1 - bx0) * scale)}" '
                    f'height="{max(1.0, (by1 - by0) * scale)}" fill="{fill}" fill-opacity="0.78"/>'
                )
            for hole in [*part.get("pads", []), *part.get("holes", [])]:
                hw, hh = _num(hole.get("hole_w")), _num(hole.get("hole_h"))
                if not hw and not hh:
                    continue
                try:
                    bx0, by0, bx1, by1 = geo.hole_world_bbox(hole, *at)
                except (KeyError, TypeError, ValueError, IndexError):
                    continue
                lines.append(
                    f'<ellipse cx="{sx((bx0 + bx1) / 2)}" cy="{sy((by0 + by1) / 2)}" '
                    f'rx="{max(0.8, (bx1 - bx0) * scale / 2)}" ry="{max(0.8, (by1 - by0) * scale / 2)}" '
                    f'fill="#0b1220" stroke="#fbbf24" stroke-width="0.6"/>'
                )
        if worst and str(worst.get("layer") or layer) == layer:
            coordinate = _num(worst.get("coordinate_mil"))
            span = worst.get("span_mil") or [min_y, max_y]
            if worst.get("orientation") == "vertical":
                lines.append(
                    f'<line x1="{sx(coordinate)}" y1="{sy(float(span[1]))}" '
                    f'x2="{sx(coordinate)}" y2="{sy(float(span[0]))}" '
                    f'stroke="#facc15" stroke-width="1.3" stroke-dasharray="7 4"/>'
                )
            else:
                lines.append(
                    f'<line x1="{sx(float(span[0]))}" y1="{sy(coordinate)}" '
                    f'x2="{sx(float(span[1]))}" y2="{sy(coordinate)}" '
                    f'stroke="#facc15" stroke-width="1.3" stroke-dasharray="7 4"/>'
                )
            lines.append(
                f'<text x="{sx(coordinate) + 4}" y="{sy(float(span[1])) + 12}" fill="#fde68a" '
                f'font-size="9">最拥挤切面 {worst.get("capacity")}/{worst.get("demand")}</text>'
            )
        for item in probe_rows:
            result = _probe_result(item)
            if _probe_layer(item, result) != layer:
                continue
            path = _path_points(result)
            if not path:
                continue
            status = str(result.get("status") or item.get("status") or "")
            color = _probe_color(status)
            points = " ".join(f"{sx(x)},{sy(y)}" for x, y in path)
            lines.append(
                f'<polyline points="{points}" fill="none" stroke="{color}" stroke-width="1.8" '
                f'stroke-linejoin="round" stroke-linecap="round"/>'
            )
            for point in (path[0], path[-1]):
                lines.append(
                    f'<circle cx="{sx(point[0])}" cy="{sy(point[1])}" r="3.2" fill="#0b1220" '
                    f'stroke="{color}" stroke-width="1.4"/>'
                )
            label = str(item.get("query") or item.get("net") or result.get("net") or "")
            lines.append(
                f'<text x="{sx(path[0][0]) + 5}" y="{sy(path[0][1]) - 4}" fill="{color}" '
                f'font-size="8">{html.escape(label)} · {html.escape(status)}</text>'
            )
        lines.append("</g>")
    legend_y = header + panel_h + 18
    lines.extend(
        [
            f'<text x="{int(pad)}" y="{int(legend_y)}" fill="#fca5a5" font-size="12" font-weight="bold">'
            "试算，未布线：单网同层探针成功不等于多网同时可通；拥堵格为同次双面估算；本体轮廓仅作空间参考。</text>",
            f'<text x="{int(pad)}" y="{int(legend_y + 20)}" fill="#cbd5e1" font-size="10">'
            "红/蓝=Top/Bottom 铜，黄=通孔，橙虚线=禁布，红色透明格=拥堵，黄色虚线=最拥挤切面，绿/红折线=探针路径。</text>",
            f'<text x="{int(pad)}" y="{int(legend_y + 40)}" fill="#94a3b8" font-size="10">'
            "生成自同次运行文件；不生成走线、过孔、铜皮，也不替代 DRC、制造规则或回流签核。</text>",
            "</svg>",
        ]
    )
    out_svg.parent.mkdir(parents=True, exist_ok=True)
    out_svg.write_text("\n".join(lines), encoding="utf-8")
    return str(out_svg.absolute())
