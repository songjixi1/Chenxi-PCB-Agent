"""纯 Python 生成内联 PCB 布局前后对比 SVG 图（零外部图形库依赖，完整 XML 转义）。"""

from __future__ import annotations

from html import escape

from contracts import PCBOrganizePlan, UnifiedCircuitGraph


def render_pcb_layout_svg(
    graph: UnifiedCircuitGraph | None,
    plan: PCBOrganizePlan | None = None,
    *,
    width_px: int = 760,
    height_px: int = 440,
) -> str:
    """绘制板框、模块分区包围盒、移动前后位姿与保护集标注的内联 SVG。"""
    xs: list[float] = []
    ys: list[float] = []

    if graph is not None:
        for pt in graph.pcb_routing_summary.board_outline_mil:
            xs.append(pt.x_mil)
            ys.append(pt.y_mil)
        for place in graph.pcb_placements.values():
            xs.append(place.x_mil)
            ys.append(place.y_mil)

    if plan is not None:
        for zone in plan.zones:
            xs.extend([zone.bbox_mil.min_x_mil, zone.bbox_mil.max_x_mil])
            ys.extend([zone.bbox_mil.min_y_mil, zone.bbox_mil.max_y_mil])
        for mv in plan.placements:
            xs.extend([mv.before_x_mil, mv.target_x_mil])
            ys.extend([mv.before_y_mil, mv.target_y_mil])

    if not xs or not ys:
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width_px}" height="120" '
            f'viewBox="0 0 {width_px} 120" role="img" aria-label="无 PCB 几何数据">'
            f'<rect width="100%" height="100%" fill="#f8fafc" stroke="#cbd5e1"/>'
            f'<text x="{width_px // 2}" y="65" text-anchor="middle" fill="#64748b" '
            f'font-size="14">当前报告无可绘制的 PCB 坐标或板框几何数据</text></svg>'
        )

    pad = 40.0
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    span_x = max(max_x - min_x, 100.0)
    span_y = max(max_y - min_y, 100.0)
    scale = min((width_px - 2 * pad) / span_x, (height_px - 2 * pad) / span_y)

    def sx(x_mil: float) -> float:
        return pad + (x_mil - min_x) * scale

    def sy(y_mil: float) -> float:
        # PCB 坐标系 Y 向上，SVG Y 向下。
        return height_px - pad - (y_mil - min_y) * scale

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width_px}" height="{height_px}" '
        f'viewBox="0 0 {width_px} {height_px}" role="img" aria-label="PCB 布局前后对比图">',
        "<defs>"
        '<marker id="move-arrow" viewBox="0 0 10 10" refX="8" refY="5" '
        'markerWidth="6" markerHeight="6" orient="auto-start-reverse">'
        '<path d="M 0 1 L 10 5 L 0 9 z" fill="#2563eb"/>'
        "</marker></defs>",
        '<rect width="100%" height="100%" fill="#f8fafc" stroke="#cbd5e1" rx="6"/>',
    ]

    # 1. 板框轮廓。
    if graph is not None and len(graph.pcb_routing_summary.board_outline_mil) >= 3:
        pts_attr = " ".join(
            f"{sx(pt.x_mil):.1f},{sy(pt.y_mil):.1f}"
            for pt in graph.pcb_routing_summary.board_outline_mil
        )
        parts.append(
            f'<polygon points="{pts_attr}" fill="#ffffff" stroke="#0f172a" stroke-width="2"/>'
        )

    # 2. 模块分区包围盒。
    zone_colors = ("#dbeafe", "#dcfce7", "#fef3c7", "#f3e8ff", "#ffe4e6")
    if plan is not None:
        for idx, zone in enumerate(plan.zones):
            b = zone.bbox_mil
            x1, x2 = sx(b.min_x_mil), sx(b.max_x_mil)
            y_top, y_bot = sy(b.max_y_mil), sy(b.min_y_mil)
            color = zone_colors[idx % len(zone_colors)]
            parts.append(
                f'<rect x="{x1:.1f}" y="{y_top:.1f}" width="{max(x2 - x1, 1.0):.1f}" '
                f'height="{max(y_bot - y_top, 1.0):.1f}" fill="{color}" fill-opacity="0.45" '
                f'stroke="#3b82f6" stroke-dasharray="6,3" stroke-width="1.5" rx="4"/>'
            )
            parts.append(
                f'<text x="{x1 + 6:.1f}" y="{y_top + 16:.1f}" font-size="11" '
                f'fill="#1e3a8a" font-weight="600">{escape(zone.name)}</text>'
            )

    # 3. 保护集/未移动器件。
    moved_uids = {m.component_unique_id for m in plan.placements} if plan is not None else set()
    if graph is not None:
        for uid, place in sorted(graph.pcb_placements.items()):
            if uid in moved_uids:
                continue
            cx, cy = sx(place.x_mil), sy(place.y_mil)
            label = graph.components[uid].designator if uid in graph.components else uid
            parts.append(
                f'<rect x="{cx - 10:.1f}" y="{cy - 8:.1f}" width="20" height="16" '
                f'fill="#94a3b8" stroke="#475569" stroke-width="1" rx="2"/>'
            )
            parts.append(
                f'<text x="{cx:.1f}" y="{cy - 11:.1f}" text-anchor="middle" '
                f'font-size="10" fill="#475569">{escape(label)} (保护)</text>'
            )

    # 4. 移动前后位姿与箭头。
    if plan is not None:
        for mv in plan.placements:
            bx, by = sx(mv.before_x_mil), sy(mv.before_y_mil)
            tx, ty = sx(mv.target_x_mil), sy(mv.target_y_mil)
            parts.append(
                f'<circle cx="{bx:.1f}" cy="{by:.1f}" r="7" fill="#ffffff" '
                f'stroke="#94a3b8" stroke-dasharray="3,2" stroke-width="1.5"/>'
            )
            parts.append(
                f'<line x1="{bx:.1f}" y1="{by:.1f}" x2="{tx:.1f}" y2="{ty:.1f}" '
                f'stroke="#2563eb" stroke-width="1.5" marker-end="url(#move-arrow)"/>'
            )
            parts.append(
                f'<circle cx="{tx:.1f}" cy="{ty:.1f}" r="8" fill="#2563eb" '
                f'stroke="#1d4ed8" stroke-width="1.5"/>'
            )
            parts.append(
                f'<text x="{tx:.1f}" y="{ty - 12:.1f}" text-anchor="middle" '
                f'font-size="11" fill="#0f172a" font-weight="600">{escape(mv.designator)}</text>'
            )

    parts.append("</svg>")
    return "\n".join(parts)
