"""局部切面容量与需求的一级粗估。只读分析，不占用真实通道或生成铜。"""

from __future__ import annotations

import math
from collections import Counter
from typing import Any

from . import routing_analysis
from .channel_geometry import geometry_context
from .power_paths import MIL_MM

Row = dict[str, Any]
_KEY = tuple[str, str]


def _intervals(values: list[tuple[float, float]]) -> list[tuple[float, float]]:
    if not values:
        return []
    ordered = sorted(values)
    merged = [list(ordered[0])]
    for a, b in ordered[1:]:
        if a <= merged[-1][1] + 1e-8:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(a, b) for a, b in merged]


def _free(
    span: tuple[float, float], blocked: list[tuple[float, float]]
) -> list[tuple[float, float]]:
    lo, hi = span
    result = []
    cursor = lo
    for a, b in _intervals(blocked):
        if b <= lo or a >= hi:
            continue
        a, b = max(a, lo), min(b, hi)
        if a > cursor:
            result.append((cursor, a))
        cursor = max(cursor, b)
    if cursor < hi:
        result.append((cursor, hi))
    return result


def _capacity(free: list[tuple[float, float]], width: float, gap: float) -> int:
    return sum(
        max(0, math.floor(((b - a) + gap) / (width + gap)))
        for a, b in free
        if width > 0 and width + gap > 0
    )


def _crossing(
    a: tuple[float, float],
    b: tuple[float, float],
    vertical: bool,
    coordinate: float,
    span: tuple[float, float],
) -> float | None:
    (x0, y0), (x1, y1) = a, b
    if vertical:
        if not ((x0 < coordinate < x1) or (x1 < coordinate < x0)):
            return None
        t = (coordinate - x0) / (x1 - x0)
        y = y0 + (y1 - y0) * t
        if span[0] < y < span[1]:
            return y
        return None
    if not ((y0 < coordinate < y1) or (y1 < coordinate < y0)):
        return None
    t = (coordinate - y0) / (y1 - y0)
    x = x0 + (x1 - x0) * t
    return x if span[0] < x < span[1] else None


def _cut(
    context: Row,
    corridors: list[Row],
    *,
    vertical: bool,
    coordinate: float,
    layer: str,
    width_mil: float,
    gap_mil: float,
    edge_margin_mil: float,
    keepout_margin_mil: float,
) -> Row:
    spec = context["outline"]
    x0, y0, x1, y1 = spec.bounds
    if vertical:
        span = (y0 + edge_margin_mil, y1 - edge_margin_mil)
    else:
        span = (x0 + edge_margin_mil, x1 - edge_margin_mil)
    if span[1] <= span[0]:
        return dict(
            status="UNKNOWN",
            orientation="vertical" if vertical else "horizontal",
            coordinate_mil=coordinate,
            layer=layer,
            reason="切面落在线框内缩外",
        )
    blocked: list[tuple[float, float]] = []
    for feature in context["features"]:
        if layer not in feature.layers:
            continue
        bx0, by0, bx1, by1 = feature.box
        if vertical:
            if bx0 - gap_mil <= coordinate <= bx1 + gap_mil:
                blocked.append((by0 - gap_mil, by1 + gap_mil))
        elif by0 - gap_mil <= coordinate <= by1 + gap_mil:
            blocked.append((bx0 - gap_mil, bx1 + gap_mil))
    for keepout in context["keepouts"]:
        bx0, by0, bx1, by1 = keepout
        if vertical:
            if bx0 - keepout_margin_mil <= coordinate <= bx1 + keepout_margin_mil:
                blocked.append((by0 - keepout_margin_mil, by1 + keepout_margin_mil))
        elif by0 - keepout_margin_mil <= coordinate <= by1 + keepout_margin_mil:
            blocked.append((bx0 - keepout_margin_mil, bx1 + keepout_margin_mil))
    free = _free(span, blocked)
    capacity = _capacity(free, width_mil, gap_mil)
    crossing = []
    for corridor in corridors:
        if corridor.get("layer") != layer:
            continue
        start, end = (
            context["pads"].get(tuple(corridor["start"])),
            context["pads"].get(tuple(corridor["end"])),
        )
        if not start or not end:
            continue
        if _crossing(start.center, end.center, vertical, coordinate, span) is None:
            continue
        crossing.append(corridor)
    nets = sorted({str(c.get("net")) for c in crossing if c.get("net")})
    components = sorted(
        {
            str(endpoint[0])
            for c in crossing
            for endpoint in (c.get("start"), c.get("end"))
            if isinstance(endpoint, (list, tuple)) and endpoint
        }
    )
    demand = len(crossing)
    if capacity == 0:
        status = "ZERO_CAPACITY"
    elif demand > capacity:
        status = "OVERLOADED"
    elif demand == capacity and demand:
        status = "TIGHT"
    else:
        status = "AVAILABLE"
    return {
        "status": status,
        "orientation": "vertical" if vertical else "horizontal",
        "coordinate_mil": round(coordinate, 4),
        "layer": layer,
        "span_mil": [round(v, 4) for v in span],
        "width_mil": round(width_mil, 4),
        "gap_mil": round(gap_mil, 4),
        "free_intervals_mil": [[round(a, 4), round(b, 4)] for a, b in free],
        "capacity": capacity,
        "demand": demand,
        "competition": nets,
        "track_nets": [str(c.get("net")) for c in crossing],
        "nets": nets,
        "requests": [
            {
                "key": str(c.get("role") or f"crossing-{index}"),
                "net": str(c.get("net") or ""),
                "start": list(c.get("start") or []),
                "end": list(c.get("end") or []),
            }
            for index, c in enumerate(crossing)
        ],
        "components": components,
        "obstacles": len(blocked),
        "source": "corridor_tree",
        "approximation": "axis_aligned_bbox_cut_projection",
        "note": "一级粗估；capacity 为等宽线在扣除两侧净距后的连续区间估算，不代表实际布通率。",
    }


def _cut_positions(plan: Row, corridors: list[Row], context: Row, limit: int) -> list[Row]:
    rows: list[Row] = []
    priorities = [row for row in routing_analysis.priorities(plan) if row.get("rank") is not None]
    priorities.sort(key=lambda row: row["rank"])
    for row in priorities[:limit]:
        endpoints = row.get("endpoints")
        if not isinstance(endpoints, list) or len(endpoints) != 2:
            continue
        pads = [context["pads"].get(tuple(point)) for point in endpoints]
        if any(pad is None for pad in pads):
            continue
        x = (pads[0].center[0] + pads[1].center[0]) / 2
        y = (pads[0].center[1] + pads[1].center[1]) / 2
        rows.extend(
            [
                dict(vertical=True, coordinate=x, source="priority_midpoint"),
                dict(vertical=False, coordinate=y, source="priority_midpoint"),
            ]
        )
    # 只用已有通道树和热点摘要；没有热点时不为凑数制造假热点。
    congestion = plan.get("metrics", {}).get("congestion", {}) or {}
    hotspots = congestion.get("hotspot_cells", [])
    cell_mil = congestion.get("cell_mil")
    outline_x, outline_y = context["outline"].bounds[:2]
    for hotspot in hotspots[:limit]:
        if not isinstance(hotspot, dict) or not cell_mil:
            continue
        if not all(k in hotspot for k in ("gx", "gy")):
            continue
        x = outline_x + (float(hotspot["gx"]) + 0.5) * float(cell_mil)
        y = outline_y + (float(hotspot["gy"]) + 0.5) * float(cell_mil)
        rows.extend(
            [
                dict(vertical=True, coordinate=x, source="congestion_hotspot"),
                dict(vertical=False, coordinate=y, source="congestion_hotspot"),
            ]
        )
    return [row for row in rows if row.get("coordinate") is not None][: limit * 2]


def analyze(
    board: Row,
    poses: Any,
    plan: Row,
    *,
    cuts: list[Row] | None = None,
    limit: int = 6,
    order_probe: bool = False,
    order_limit: int = 2,
    order_budget: int = 20000,
    order_time_s: float = 2.0,
) -> Row:
    """按优先清单生成少量横纵切面的一级容量/需求粗估。"""
    try:
        context = geometry_context(board, poses)
    except Exception as exc:
        return {
            "status": "UNKNOWN",
            "reason": str(exc),
            "approximation": "axis_aligned_bbox_cut_projection",
            "approximation_note": "几何缺失，未给出容量；不能写成零风险。",
        }
    paths = plan.get("metrics", {}).get("board_channels", {}).get("paths", [])
    if not paths:
        return {
            "status": "INCOMPLETE",
            "reason": "缺少已选通道清单",
            "approximation": "axis_aligned_bbox_cut_projection",
        }
    width_mm = next((p.get("width_mm") for p in paths if p.get("width_mm")), None)
    gap_mm = next((p.get("gap_mm") for p in paths if p.get("gap_mm") is not None), None)
    if width_mm is None or gap_mm is None:
        return {
            "status": "UNKNOWN",
            "reason": "缺少试算线宽或间距",
            "approximation": "axis_aligned_bbox_cut_projection",
        }
    width_mil, gap_mil = float(width_mm) / MIL_MM, float(gap_mm) / MIL_MM
    edge_margin_mil = width_mil / 2 + gap_mil
    keepout_margin_mil = edge_margin_mil
    corridors = plan.get("metrics", {}).get("board_channels", {}).get("corridors", [])
    positions = cuts or _cut_positions(plan, corridors, context, limit)
    results = []
    seen = set()
    for row in positions:
        vertical = bool(row.get("vertical", True))
        coordinate = float(row["coordinate"])
        key = (vertical, round(coordinate, 3))
        if key in seen:
            continue
        seen.add(key)
        for layer in ("Top", "Bottom"):
            results.append(
                _cut(
                    context,
                    corridors,
                    vertical=vertical,
                    coordinate=coordinate,
                    layer=layer,
                    width_mil=width_mil,
                    gap_mil=gap_mil,
                    edge_margin_mil=edge_margin_mil,
                    keepout_margin_mil=keepout_margin_mil,
                )
            )
    counts = Counter(row["status"] for row in results)
    worst = max(
        results,
        key=lambda row: (row.get("demand", 0) - row.get("capacity", 0), row.get("demand", 0)),
        default=None,
    )
    return {
        "status": "COMPLETE" if results else "INCOMPLETE",
        "approximation": "axis_aligned_bbox_cut_projection",
        "approximation_note": "一级粗估：包围盒投影+等宽线容量，不是实际布通率或载流签核。",
        "source": "corridor_tree",
        "width_mm": width_mm,
        "gap_mm": gap_mm,
        "width_assumption": "使用通道清单试算线宽/间距；未按网络电流或制造规则推算",
        "plane_continuity": plan.get("metrics", {})
        .get("board_channels", {})
        .get("summary", {})
        .get("return_continuity", "UNKNOWN"),
        "summary": {
            "cuts": len(results),
            "overloaded": counts["OVERLOADED"],
            "zero_capacity": counts["ZERO_CAPACITY"],
            "tight": counts["TIGHT"],
            "available": counts["AVAILABLE"],
            "unknown": counts["UNKNOWN"],
        },
        "worst": worst,
        "cuts": results,
        "order_test": _order_test(worst, width_mil, gap_mil) if worst else None,
        "probe_order_test": _probe_order(
            board,
            poses,
            worst,
            width_mm=width_mm,
            gap_mm=gap_mm,
            order_limit=order_limit,
            budget=order_budget,
            time_s=order_time_s,
            enabled=order_probe,
        ),
        "note": "单层切面容量不能相加成全板容量；供电平面未确认时不代表回流连续。",
    }


def _probe_order_brief(result: Row | None) -> Row | None:
    if not result:
        return None
    return {
        "status": result.get("status"),
        "reason": result.get("reason"),
        "order_sensitive": result.get("order_sensitive"),
        "single_all_found": result.get("single_all_found"),
        "single_success_count": result.get("single_success_count"),
        "request_count": result.get("request_count"),
        "simultaneous": result.get("simultaneous"),
        "reserved_sequential": result.get("reserved_sequential"),
        "budget": result.get("budget"),
        "time_budget_s": result.get("time_budget_s"),
        "single": [
            {
                key: item.get(key)
                for key in (
                    "key",
                    "net",
                    "width_mm",
                    "gap_mm",
                    "status",
                    "best_layer",
                    "length_mil",
                    "min_margin_mil",
                )
            }
            for item in result.get("single", [])
        ],
        "orders": [
            {
                "order": order.get("order"),
                "placed": order.get("placed"),
                "failed": order.get("failed"),
                "steps": [
                    {
                        key: step.get(key)
                        for key in (
                            "key",
                            "net",
                            "width_mm",
                            "gap_mm",
                            "status",
                            "best_layer",
                            "length_mil",
                            "min_margin_mil",
                            "budget_kind",
                            "placed",
                        )
                    }
                    for step in order.get("steps", [])
                ],
            }
            for order in result.get("orders", [])
        ],
        "note": result.get("note"),
        "elapsed_seconds": result.get("elapsed_seconds"),
    }


def _probe_order(
    board: Row,
    poses: Any,
    worst: Row | None,
    *,
    width_mm: float,
    gap_mm: float,
    order_limit: int,
    budget: int,
    time_s: float,
    enabled: bool,
) -> Row:
    if not enabled:
        return {"status": "NOT_RUN", "reason": "切面顺序探针未启用"}
    requests = (worst or {}).get("requests") or []
    if worst is None or len(requests) < 2:
        return {"status": "NOT_ENOUGH_REQUESTS", "reason": "最拥挤切面没有至少两条可比较连接"}
    from .routing_probe import probe_group

    return probe_group(
        board,
        poses,
        requests[: max(0, int(order_limit))],
        width_mm=width_mm,
        gap_mm=gap_mm,
        layers=(str(worst.get("layer") or "Top"),),
        budget=budget,
        time_budget_s=time_s,
    )


def brief(result: Row) -> Row:
    payload: Row = {
        key: result.get(key)
        for key in (
            "status",
            "reason",
            "approximation",
            "approximation_note",
            "source",
            "width_mm",
            "gap_mm",
            "width_assumption",
            "plane_continuity",
            "summary",
            "worst",
            "order_test",
            "note",
        )
        if key in result
    }
    if "probe_order_test" in result:
        payload["probe_order_test"] = _probe_order_brief(result.get("probe_order_test"))
    return payload


def _order_test(worst: Row | None, width: float, gap: float) -> Row | None:
    if not worst or worst.get("status") in ("AVAILABLE", "UNKNOWN"):
        return None
    nets = list(worst.get("track_nets") or worst.get("competition", []))
    free = worst.get("free_intervals_mil", [])

    def place(order: list[str]) -> int:
        remaining = [list(item) for item in free]
        placed = 0
        for _ in order:
            for interval in remaining:
                if interval[1] - interval[0] + gap >= width + gap:
                    interval[0] += width + gap
                    placed += 1
                    break
        return placed

    forward, reverse = place(nets), place(list(reversed(nets)))
    return {
        "status": "ORDER_SENSITIVE" if forward != reverse else "ORDER_STABLE",
        "net_count": len(nets),
        "forward_placed": forward,
        "reverse_placed": reverse,
        "note": "只模拟等宽线占用；结束立即释放，不是实际布线或布通率。",
    }
