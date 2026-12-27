"""只读可布线性摘要与对比。只解释既有通道/拥堵数据，不自动选稿或写板。"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from typing import Any

from . import generic_board as geo

Row = dict[str, Any]


def _pose_summary(poses: Mapping[str, Any] | None, state: str) -> Row:
    if poses is None:
        return {"status": state, "count": None, "sha256": None}
    payload = json.dumps(poses, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return {
        "status": state,
        "count": len(poses),
        "sha256": hashlib.sha256(payload.encode()).hexdigest(),
    }


def pose_state(
    requested: Mapping[str, Any] | None = None,
    solved: Mapping[str, Any] | None = None,
    reopened: Mapping[str, Any] | None = None,
    *,
    effective: str | None = None,
) -> Row:
    """显式区分请求、求解和重开实读位姿，不把失败稿当成有效稿。"""
    return {
        "requested": _pose_summary(
            requested, "PROVIDED" if requested is not None else "NOT_PROVIDED"
        ),
        "solved": _pose_summary(solved, "PROVIDED" if solved is not None else "NOT_AVAILABLE"),
        "reopened": _pose_summary(
            reopened, "PROVIDED" if reopened is not None else "NOT_PERFORMED"
        ),
        "effective": effective or ("solved" if solved is not None else "none"),
    }


_TIER_PRIORITY = {
    "critical_local_loop": "优先保障",
    "power_backbone": "重点兼顾",
    "reference_and_return": "重点兼顾",
}
_STATUS_PRIORITY = {"UNKNOWN": "待核"}


def _net_names(board: Row | None) -> set[str]:
    if not board:
        return set()
    nets: set[str] = set()
    for part in board.get("components", []):
        for net in (part.get("pin_nets") or {}).values():
            if isinstance(net, str) and net.strip():
                nets.add(net)
        for pad in part.get("pads", []):
            net = pad.get("net")
            if isinstance(net, str) and net.strip():
                nets.add(net)
    return nets


def _modules(plan: Row) -> list[Row]:
    return [row for row in plan.get("modules", []) if isinstance(row, dict)]


def _module_ids(plan: Row, designators: tuple[str, ...]) -> list[str]:
    rows = _modules(plan)
    return sorted(
        {
            str(row.get("module_id"))
            for row in rows
            if row.get("module_id") and set(row.get("members", [])) & set(designators)
        }
    )


def _endpoint_modules(plan: Row, path: Row) -> list[str]:
    names = []
    for endpoint in (path.get("start"), path.get("end")):
        if isinstance(endpoint, (list, tuple)) and endpoint:
            names.append(str(endpoint[0]))
    return _module_ids(plan, tuple(names))


def _priority(tier: str, status: str, pin_evidence: object) -> str:
    if status in _STATUS_PRIORITY or pin_evidence not in (None, "MATCHED"):
        return "待核"
    return _TIER_PRIORITY.get(tier, "待核")


def _missing(path: Row) -> list[str]:
    missing = []
    if not path.get("basis"):
        missing.append("保护目的与依据")
    if not path.get("local_return_pairs"):
        missing.append("关联局部回路")
    missing.extend(["适用工况", "失效后果与例外条件", "取舍边界"])
    return missing


def _priority_row(plan: Row, path: Row, *, rank: int | None = None, source: str = "path") -> Row:
    tier = str(path.get("tier") or "")
    status = str(path.get("status") or "UNKNOWN")
    row = {
        "source": source,
        "role": path.get("role"),
        "rank": rank,
        "net": path.get("net"),
        "pins": path.get("pins", []),
        "endpoints": [path.get("start"), path.get("end")],
        "kind": path.get("kind"),
        "tier": tier,
        "tier_label": (
            (
                plan.get("metrics", {})
                .get("board_channels", {})
                .get("summary", {})
                .get("risk_tiers", {})
                or {}
            ).get(tier, {})
            or {}
        ).get("label"),
        "status": status,
        "reason": path.get("reason"),
        "priority": _priority(tier, status, path.get("pin_evidence")),
        "priority_basis": f"既有通道分档 {tier or 'UNKNOWN'}；直连状态 {status}",
        "purpose": (
            (
                plan.get("metrics", {})
                .get("board_channels", {})
                .get("summary", {})
                .get("risk_tiers", {})
                or {}
            ).get(tier, {})
            or {}
        ).get("label"),
        "evidence": {
            "basis": path.get("basis"),
            "pin_evidence": path.get("pin_evidence"),
            "local_return_pairs": path.get("local_return_pairs", []),
        },
        "required": {
            "failure_consequence": None,
            "conditions": None,
            "user_constraints": None,
            "manual_pages": [],
        },
        "missing": _missing(path),
        "resources": {
            "layer": path.get("layer"),
            "span_mm": path.get("span_mm"),
            "width_mm": path.get("width_mm"),
            "gap_mm": path.get("gap_mm"),
            "obstacles": path.get("obstacles", []),
            "conflicts": path.get("conflicts", []),
            "boundary_risk": path.get("boundary_risk"),
            "keepout_risk": path.get("keepout_risk"),
        },
        "hard_constraints": [
            name
            for name, present in (
                ("板边风险", path.get("boundary_risk")),
                ("禁布风险", path.get("keepout_risk")),
                ("引脚证据待核", path.get("pin_evidence") not in (None, "MATCHED")),
            )
            if present
        ],
        "affected_modules": _endpoint_modules(plan, path),
        "tradeoff": "AI 需结合工况和证据判断；本工具不按单一分数选稿",
    }
    return row


def priorities(plan: Row) -> list[Row]:
    """完整连接任务表。路径、通道顺序仅来自原 plan，不重新计算几何。"""
    report = plan.get("metrics", {}).get("board_channels", {})
    paths = report.get("paths", [])
    top = report.get("summary", {}).get("priorities", [])
    top_keys = {
        (row.get("net"), tuple(row.get("pins", [])), row.get("tier"))
        for row in top
        if isinstance(row, dict)
    }
    rows = []
    for path in paths:
        key = (path.get("net"), tuple(path.get("pins", [])), path.get("tier"))
        rank = (
            next(
                (
                    i + 1
                    for i, row in enumerate(top)
                    if isinstance(row, dict)
                    and (row.get("net"), tuple(row.get("pins", [])), row.get("tier")) == key
                ),
                None,
            )
            if key in top_keys
            else None
        )
        rows.append(_priority_row(plan, path, rank=rank))
    for corridor in report.get("corridors", []):
        rows.append(_priority_row(plan, corridor, source="corridor"))
    return rows


def _pad_lookup(
    board: Row, poses: Mapping[str, Any]
) -> dict[
    tuple[str, str], tuple[Row, Row, tuple[float, float, float], tuple[float, float, float, float]]
]:
    lookup = {}
    for part in board.get("components", []):
        at = poses.get(part.get("des"))
        if not at:
            continue
        for pad in part.get("pads", []):
            key = (str(part.get("des")), str(pad.get("id") or pad.get("num")))
            box = geo.pad_world_bbox(pad, *at)
            lookup[key] = (part, pad, (float(at[0]), float(at[1]), float(at[2])), box)
    return lookup


def _facing_point(
    box: tuple[float, float, float, float], target: tuple[float, float]
) -> tuple[float, float]:
    x0, y0, x1, y1 = box
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    dx, dy = target[0] - cx, target[1] - cy
    length = math.hypot(dx, dy)
    if length <= 1e-9:
        return cx, cy
    ux, uy = dx / length, dy / length
    tx = (x1 - x0) / 2 / abs(ux) if abs(ux) > 1e-12 else math.inf
    ty = (y1 - y0) / 2 / abs(uy) if abs(uy) > 1e-12 else math.inf
    t = min(tx, ty)
    return cx + ux * t, cy + uy * t


def _segments_cross(
    a: tuple[float, float], b: tuple[float, float], c: tuple[float, float], d: tuple[float, float]
) -> bool:
    def cross(u: tuple[float, float], v: tuple[float, float]) -> float:
        return u[0] * v[1] - u[1] * v[0]

    ab = (b[0] - a[0], b[1] - a[1])
    cd = (d[0] - c[0], d[1] - c[1])
    denom = cross(ab, cd)
    if abs(denom) <= 1e-12:
        return False
    ac = (c[0] - a[0], c[1] - a[1])
    t = cross(ac, cd) / denom
    u = cross(ac, ab) / denom
    return 1e-9 < t < 1 - 1e-9 and 1e-9 < u < 1 - 1e-9


def _group_order(
    pair: tuple[str, str],
    nets: dict[str, list[Row]],
    board: Row,
    poses: Mapping[str, Any],
    priorities_by_role: dict[str, str],
) -> Row | None:
    lookup = _pad_lookup(board, poses)
    centers = {des: (float(poses[des][0]), float(poses[des][1])) for des in pair if des in poses}
    if len(centers) != 2:
        return None
    ax, ay = centers[pair[1]][0] - centers[pair[0]][0], centers[pair[1]][1] - centers[pair[0]][1]
    axis = math.hypot(ax, ay)
    if axis <= 1e-9:
        return None
    ux, uy = ax / axis, ay / axis
    nx, ny = -uy, ux

    def point_on_side(
        key: tuple[str, str], target: tuple[float, float]
    ) -> tuple[float, float] | None:
        item = lookup.get(key)
        if not item:
            return None
        return _facing_point(item[3], target)

    selected: list[Row] = []
    branch_count = 0
    for net, rows in nets.items():
        usable = []
        for path in rows:
            start, end = path.get("start"), path.get("end")
            if not isinstance(start, (list, tuple)) or not isinstance(end, (list, tuple)):
                continue
            if {str(start[0]), str(end[0])} != set(pair):
                continue
            side = pair[0] if str(start[0]) == pair[0] else pair[1]
            key = (str(start[0]), str(start[1]))
            other = (str(end[0]), str(end[1]))
            if side == pair[1]:
                key, other = other, key
            usable.append((float(path.get("span_mm") or 0), path, key, other))
        if not usable:
            continue
        branch_count += len(usable)
        usable.sort(key=lambda item: item[0], reverse=True)
        _, path, key_a, key_b = usable[0]
        a = point_on_side(key_a, centers[pair[1]])
        b = point_on_side(key_b, centers[pair[0]])
        if a is None or b is None:
            continue
        selected.append(
            {
                "net": net,
                "path": path,
                "a": a,
                "b": b,
                "branch_count": len(usable),
            }
        )
    if len(selected) < 2:
        return None
    selected.sort(key=lambda row: (row["a"][0] * nx + row["a"][1] * ny, row["net"]))
    target_order = sorted(
        selected, key=lambda row: (row["b"][0] * nx + row["b"][1] * ny, row["net"])
    )
    target_rank = {row["net"]: index for index, row in enumerate(target_order)}
    inversions = []
    for i, first in enumerate(selected):
        for second in selected[i + 1 :]:
            if target_rank[first["net"]] > target_rank[second["net"]]:
                inversions.append([first["net"], second["net"]])
    source_a = [row["net"] for row in selected]
    target_b = [row["net"] for row in target_order]
    ties = any(
        abs(
            (selected[i]["a"][0] * nx + selected[i]["a"][1] * ny)
            - (selected[i + 1]["a"][0] * nx + selected[i + 1]["a"][1] * ny)
        )
        <= 1e-6
        for i in range(len(selected) - 1)
    ) or any(
        abs(
            (target_order[i]["b"][0] * nx + target_order[i]["b"][1] * ny)
            - (target_order[i + 1]["b"][0] * nx + target_order[i + 1]["b"][1] * ny)
        )
        <= 1e-6
        for i in range(len(target_order) - 1)
    )
    crossings = []
    for i, first in enumerate(selected):
        for second in selected[i + 1 :]:
            if first["path"].get("layer") != second["path"].get("layer"):
                continue
            if _segments_cross(first["a"], first["b"], second["a"], second["b"]):
                crossings.append([first["net"], second["net"]])
    obstacle_sets = [
        {
            str(blocker[0])
            for blocker in (row["path"].get("obstacles") or [])
            if isinstance(blocker, (list, tuple)) and blocker
        }
        for row in selected
    ]
    obstacle_components = sorted(set().union(*obstacle_sets)) if obstacle_sets else []
    shared_obstacles = sorted(set.intersection(*obstacle_sets)) if len(obstacle_sets) >= 2 else []
    group_roles = {str(row["path"].get("role")) for row in selected if row["path"].get("role")}
    declared_conflicts = sum(
        1
        for row in selected
        for conflict in (row["path"].get("conflicts") or [])
        if str(conflict) in group_roles
    )
    risks = [row for row in selected if row["path"].get("status") == "RISK"]
    unknowns = [row for row in selected if row["path"].get("status") == "UNKNOWN"]
    if not ties and (inversions or crossings):
        status = "ORDER_RISK"
    elif ties:
        status = "ORDER_UNKNOWN"
    elif risks:
        status = "RISK"
    elif unknowns:
        status = "UNKNOWN"
    else:
        status = "CLEAR"
    causes = []
    if inversions:
        causes.append("order_inversion")
    if crossings:
        causes.append("same_layer_crossing")
    if risks:
        causes.append("direct_risk")
    if ties:
        causes.append("projection_tie")
    if pair[0] in obstacle_components:
        causes.append("source_adjacent_pad")
    if pair[1] in obstacle_components:
        causes.append("target_fan_in")
    if any(item not in pair for item in obstacle_components):
        causes.append("intermediate_obstacle")
    if shared_obstacles:
        causes.append("shared_obstacle")
    if declared_conflicts:
        causes.append("declared_group_conflict")
    if unknowns:
        causes.append("path_unknown")
    representative = selected[0]["path"]
    role = str(representative.get("role") or "")
    priority = priorities_by_role.get(role)
    for row in selected:
        candidate = priorities_by_role.get(str(row["path"].get("role") or ""))
        if candidate == "优先保障":
            priority = candidate
            break
    return {
        "pair": list(pair),
        "net_count": len(selected),
        "nets": source_a,
        "branches": branch_count,
        "priority": priority or "待核",
        "status": status,
        "order_a": source_a,
        "order_b": target_b,
        "inversions": len(inversions),
        "inversion_pairs": inversions,
        "ties": ties,
        "order_trusted": not ties,
        "segment_crossings": len(crossings),
        "crossing_pairs": crossings,
        "obstacles": obstacle_components,
        "shared_obstacles": shared_obstacles,
        "declared_group_conflicts": declared_conflicts,
        "causes": causes,
        "layers": sorted(
            {str(row["path"].get("layer")) for row in selected if row["path"].get("layer")}
        ),
        "side_a": [
            {"net": row["net"], "point": [round(row["a"][0], 4), round(row["a"][1], 4)]}
            for row in selected
        ],
        "side_b": [
            {"net": row["net"], "point": [round(row["b"][0], 4), round(row["b"][1], 4)]}
            for row in target_order
        ],
        "source": "corridor_tree",
        "method": "world_transverse_pad_edge_projection",
        "note": "同网络按较长支路代表，其余支路计数；端序是风险信号，不是实际布线或必须换层结论。",
    }


def bundle_orders(
    plan: Row, *, board: Row | None = None, poses: Mapping[str, Any] | None = None, limit: int = 8
) -> Row:
    """成组独立网络的端序/同层交叉风险；按同一世界横向轴投影，不按脚号或本地坐标。"""
    report = (plan.get("metrics") or {}).get("board_channels") or {}
    corridors = report.get("corridors") or []
    if not board:
        return {
            "status": "UNKNOWN",
            "reason": "缺少板几何，无法投影接入点",
            "groups": [],
            "group_count": 0,
        }
    actual_poses = poses or plan.get("draft_poses")
    if not actual_poses:
        return {
            "status": "UNKNOWN",
            "reason": "缺少实际位姿，无法投影接入点",
            "groups": [],
            "group_count": 0,
        }
    priorities_by_role = {
        str(row.get("role")): str(row.get("priority")) for row in priorities(plan)
    }
    by_pair: dict[tuple[str, str], dict[str, list[Row]]] = {}
    for corridor in corridors:
        start, end = corridor.get("start"), corridor.get("end")
        if (
            not isinstance(start, (list, tuple))
            or not isinstance(end, (list, tuple))
            or not start
            or not end
            or not corridor.get("net")
        ):
            continue
        names = sorted((str(start[0]), str(end[0])))
        pair = (names[0], names[1])
        if pair[0] == pair[1]:
            continue
        by_pair.setdefault(pair, {}).setdefault(str(corridor.get("net")), []).append(corridor)
    groups = []
    singletons = 0
    for pair, nets in by_pair.items():
        if len(nets) < 2:
            singletons += 1
            continue
        group = _group_order(pair, nets, board, actual_poses, priorities_by_role)
        if group:
            groups.append(group)
    severity = {"ORDER_RISK": 0, "RISK": 1, "ORDER_UNKNOWN": 2, "UNKNOWN": 3, "CLEAR": 4}
    groups.sort(
        key=lambda row: (
            severity.get(str(row.get("status")), 5),
            -int(row.get("inversions") or 0),
            -int(row.get("segment_crossings") or 0),
            -int(row.get("net_count") or 0),
        )
    )
    return {
        "status": "COMPLETE" if groups else "NO_MULTI_NET_GROUP",
        "method": "world_transverse_pad_edge_projection",
        "source": "corridor_tree",
        "group_count": len(groups),
        "singleton_groups": singletons,
        "corridor_count": len(corridors),
        "groups": groups[: max(0, int(limit))],
        "groups_total": len(groups),
        "note": "按同一对器件分组、同网取较长支路代表；端序逆序和同层线段交叉是风险信号，不是必须换层/不可布通结论。",
    }


def _coverage(report: Row, plan: Row | None, all_nets: set[str] | None) -> Row:
    summary = report.get("summary", {})
    paths = report.get("paths", [])
    covered = {str(row.get("net")) for row in paths if row.get("net")}
    ordinary = sorted((all_nets or set()) - covered)
    modules = _modules(plan or {})
    covered_modules = sorted(
        {module for path in paths for module in _endpoint_modules(plan or {}, path)}
    )
    cross_module = sum(len(_endpoint_modules(plan or {}, path)) > 1 for path in paths)
    unassigned = sum(not _endpoint_modules(plan or {}, path) for path in paths)
    return {
        "path_count": summary.get("path_count"),
        "checked_count": summary.get("checked_count"),
        "clear_count": summary.get("clear_count"),
        "risk_count": summary.get("risk_count"),
        "unknown_count": summary.get("unknown_count"),
        "critical_risk_count": summary.get("critical_risk_count"),
        "by_kind": summary.get("by_kind"),
        "by_rail": summary.get("by_rail"),
        "corridor_count": summary.get("corridor_count"),
        "corridor_risk_count": summary.get("corridor_risk_count"),
        "corridor_unknown_count": summary.get("corridor_unknown_count"),
        "unresolved_count": summary.get("unresolved_count"),
        "unverified_pad_count": summary.get("unverified_pad_count"),
        "unpaired_supply_count": summary.get("unpaired_supply_count"),
        "supply_gaps": len(summary.get("supply_gaps", [])),
        "ordinary_signal_net_count": len(ordinary) if all_nets is not None else None,
        "ordinary_signal_nets": ordinary[:20] if all_nets is not None else None,
        "ordinary_signal_note": (
            "当前 board_channels 只进入 critical/supply/return 路径；"
            "普通信号尚未进入探针，不能视为零风险。"
        ),
        "module_count": len(modules) if plan is not None else None,
        "covered_module_count": len(covered_modules) if plan is not None else None,
        "covered_modules": covered_modules[:30] if plan is not None else None,
        "uncovered_module_count": (
            len({m.get("module_id") for m in modules} - set(covered_modules))
            if plan is not None
            else None
        ),
        "cross_module_path_count": cross_module if plan is not None else None,
        "unassigned_endpoint_path_count": unassigned if plan is not None else None,
    }


def probe_priorities(
    board: Row,
    poses: Mapping[str, Any],
    priorities: list[Row],
    *,
    limit: int = 3,
    budget: int = 20000,
    options: Row | None = None,
) -> list[Row]:
    """按已有优先清单安排有限局部探针；不自动选择布局。"""
    from .routing_probe import PROBE_OPTIONS, probe

    results = []
    for row in priorities[:limit]:
        endpoints = row.get("endpoints")
        net = row.get("net")
        if not isinstance(endpoints, list) or len(endpoints) != 2 or not net:
            continue
        resources = row.get("resources") or {}
        settings = {k: v for k, v in (options or {}).items() if k in PROBE_OPTIONS}
        settings.setdefault("budget", budget)
        settings.setdefault("time_budget_s", 2.0)
        width = float(settings.pop("width_mm", resources.get("width_mm") or 0.4))
        gap = float(settings.pop("gap_mm", resources.get("gap_mm") or 0.15))
        settings.setdefault(
            "rule_source",
            "user"
            if "width_mm" in (options or {}) or "gap_mm" in (options or {})
            else "plan_or_legacy",
        )
        result = probe(
            board,
            poses,
            tuple(endpoints[0]),
            tuple(endpoints[1]),
            net=str(net),
            width_mm=width,
            gap_mm=gap,
            **settings,
        )
        results.append(
            {
                "query": ":".join(row.get("pins", [])),
                "priority": row.get("priority"),
                "tier": row.get("tier"),
                "role": row.get("role"),
                "net": net,
                "pins": row.get("pins"),
                "result": result,
            }
        )
    return results


def probe_summary(results: list[Row]) -> list[Row]:
    rows = []
    for item in results:
        result = item.get("result") or {}
        rows.append(
            {
                "query": item.get("query"),
                "priority": item.get("priority"),
                "tier": item.get("tier"),
                "net": item.get("net"),
                "pins": item.get("pins"),
                "status": result.get("status"),
                "layer": result.get("best_layer"),
                "length_mil": result.get("length_mil"),
                "detour_ratio": result.get("detour_ratio"),
                "turns": result.get("turns"),
                "min_margin_mil": result.get("min_margin_mil"),
                "blockers": result.get("blockers"),
                "center_distance_mm": result.get("center_distance_mm"),
                "edge_clearance_mm": result.get("edge_clearance_mm"),
                "reason": result.get("reason"),
                "budget_kind": result.get("budget_kind"),
                "expanded": result.get("expanded"),
                "elapsed_seconds": result.get("elapsed_seconds"),
            }
        )
    return rows


def compact(
    plan: Row,
    *,
    board: Row | None = None,
    evidence: Row | None = None,
    pose_state: Row | None = None,
    all_nets: set[str] | None = None,
    probes: list[Row] | None = None,
) -> Row:
    """把原 plan.metrics 转为默认可见摘要。失败稿明确 INCOMPLETE。"""
    metrics = plan.get("metrics") or {}
    report = metrics.get("board_channels") or {}
    summary = report.get("summary") or {}
    after = plan.get("after") or {}
    hard_passed = after.get("hard_passed", plan.get("hard_passed"))
    if not plan.get("feasible") or not plan.get("draft_poses") or not report:
        return {
            "status": "INCOMPLETE",
            "reason": plan.get("blocking_reasons") or "未产生有效位姿或通道分析",
            "pose_state": pose_state or {},
            "coverage": {},
            "highest_priority": [],
            "bundle_orders": {
                "status": "NOT_AVAILABLE",
                "reason": "失败稿无有效位姿",
                "groups": [],
            },
            "evidence": evidence or {},
            "probes": probe_summary(probes or []),
            "probes_total": len(probes or []),
            "limitations": [
                "失败稿无有效位姿，未借用前一稿结果",
                "无有效位姿时不能把直连或通道计数当作零风险",
            ],
            "hard_passed": hard_passed,
        }
    if hard_passed is False:
        return {
            "status": "INCOMPLETE",
            "reason": "几何预检未通过，不能作为有效改善基线",
            "pose_state": pose_state or {},
            "coverage": {},
            "highest_priority": [],
            "bundle_orders": {"status": "NOT_AVAILABLE", "reason": "几何预检未通过", "groups": []},
            "evidence": evidence or {},
            "probes": probe_summary(probes or []),
            "probes_total": len(probes or []),
            "limitations": [
                "板外、碰撞或不可写工程不能作为有效改善基线",
                "不得用前一稿或直连计数掩盖本稿几何失败",
            ],
            "hard_passed": False,
        }
    nets = all_nets if all_nets is not None else _net_names(board)
    priorities_rows = priorities(plan)
    top = [row for row in priorities_rows if row.get("rank") is not None][:5]
    congestion = metrics.get("congestion") or {}
    margins = metrics.get("channel_margins_mil") or {}
    margins_values = [v for v in margins.values() if isinstance(v, (int, float))]
    return {
        "status": "COMPLETE",
        "scope": summary.get("scope"),
        "coverage": _coverage(report, plan, nets),
        "risk_tiers": summary.get("risk_tiers", {}),
        "risk_status": summary.get("status"),
        "highest_priority": top,
        "priorities_total": len(priorities_rows),
        "bundle_orders": bundle_orders(
            plan, board=board, poses=plan.get("draft_poses") or {}, limit=8
        ),
        "hotspots": {
            "count": congestion.get("hotspot_count"),
            "peak": congestion.get("peak_congestion"),
            "cell_mil": congestion.get("cell_mil"),
            "cells_file": (evidence or {}).get("congestion_cells"),
            "cells_persisted": bool((evidence or {}).get("congestion_cells")),
        },
        "channel_margins": {
            "count": len(margins_values),
            "min_mil": min(margins_values) if margins_values else None,
        },
        "power_path_score": metrics.get("power_path_score", {}),
        "supply_rails": [
            {
                k: rail.get(k)
                for k in (
                    "net",
                    "direction",
                    "status",
                    "source_kind",
                    "source_basis",
                    "port_evidence",
                    "planned_entry_edge",
                    "missing_evidence",
                )
                if k in rail
            }
            for rail in report.get("rails", [])
        ],
        "channel_plan": metrics.get("channel_plan", {}),
        "pose_state": pose_state or {},
        "evidence": evidence or {},
        "probes": probe_summary(probes or []),
        "probes_total": len(probes or []),
        "limitations": [
            "直连与通道是试算，不等于实际布通、载流或回流连续",
            "当前路径覆盖 critical/supply/return；普通信号未进入探针",
            "未覆盖项、引脚未核项和跨层可行性必须保留为未知",
        ],
    }


def brief_routing(routing: Row) -> Row:
    """默认面向模型的紧凑摘要；完整结构仍在运行目录文件中。"""
    coverage = routing.get("coverage") or {}
    risk_tiers = routing.get("risk_tiers") or {}
    priorities = []
    for item in (routing.get("highest_priority") or [])[:5]:
        resources = item.get("resources") or {}
        priorities.append(
            {
                "role": item.get("role"),
                "net": item.get("net"),
                "pins": item.get("pins"),
                "priority": item.get("priority"),
                "tier": item.get("tier"),
                "status": item.get("status"),
                "reason": (item.get("resources") or {}).get("reason") or item.get("reason"),
                "obstacles": resources.get("obstacles", []),
                "conflicts": resources.get("conflicts", []),
                "missing": item.get("missing", []),
            }
        )
    return {
        "status": routing.get("status"),
        "risk_status": routing.get("risk_status"),
        "scope": routing.get("scope"),
        "coverage": {
            key: coverage.get(key)
            for key in (
                "path_count",
                "checked_count",
                "clear_count",
                "risk_count",
                "unknown_count",
                "critical_risk_count",
                "corridor_count",
                "corridor_risk_count",
                "corridor_unknown_count",
                "unresolved_count",
                "unverified_pad_count",
                "unpaired_supply_count",
                "ordinary_signal_net_count",
                "module_count",
                "covered_module_count",
                "uncovered_module_count",
                "cross_module_path_count",
            )
        },
        "risk_tiers": {
            key: {
                field: value.get(field)
                for field in ("label", "path_count", "risk_count", "corridor_risk_count")
            }
            for key, value in risk_tiers.items()
            if isinstance(value, dict)
        },
        "highest_priority": priorities,
        "priorities_total": routing.get("priorities_total"),
        "bundle_orders": {
            key: value
            for key, value in (routing.get("bundle_orders") or {}).items()
            if key not in ("groups",)
        }
        | {
            "groups": [
                {
                    field: group.get(field)
                    for field in (
                        "pair",
                        "net_count",
                        "nets",
                        "priority",
                        "status",
                        "inversions",
                        "segment_crossings",
                        "order_trusted",
                        "shared_obstacles",
                        "causes",
                    )
                }
                for group in ((routing.get("bundle_orders") or {}).get("groups") or [])[:3]
            ]
        },
        "hotspots": routing.get("hotspots"),
        "capacity": routing.get("capacity"),
        "probes": routing.get("probes"),
        "probes_total": routing.get("probes_total"),
        "pose_state": routing.get("pose_state"),
        "supply_rails": routing.get("supply_rails"),
        "evidence": routing.get("evidence"),
        "limitations": routing.get("limitations", []),
        "probe_error": routing.get("probe_error"),
        "hard_passed": routing.get("hard_passed"),
        "reason": routing.get("reason"),
    }


def _key(path: Row) -> tuple[Any, ...]:
    endpoints = []
    for endpoint in (path.get("start"), path.get("end")):
        endpoints.append(tuple(endpoint) if isinstance(endpoint, (list, tuple)) else endpoint)
    return (path.get("net"), *sorted(endpoints, key=repr))


def _by_key(paths: list[Row]) -> dict[tuple[Any, ...], list[Row]]:
    result: dict[tuple[Any, ...], list[Row]] = {}
    for path in paths:
        result.setdefault(_key(path), []).append(path)
    return result


def _worst(rows: list[Row]) -> str:
    statuses = {str(row.get("status") or "UNKNOWN") for row in rows}
    if "UNKNOWN" in statuses:
        return "UNKNOWN"
    if "RISK" in statuses:
        return "RISK"
    return "CLEAR" if "CLEAR" in statuses else "UNKNOWN"


def _obstacle_count(row: Row) -> int:
    return len(row.get("obstacles", [])) + len(row.get("conflicts", []))


def _entry(
    key: tuple[Any, ...],
    rows: list[Row],
    *,
    other: list[Row] | None = None,
    change: str | None = None,
) -> Row:
    first = rows[0]
    if change is None:
        if other is None:
            change = "added"
        elif not other:
            change = "removed"
        else:
            before, after = _worst(other), _worst(rows)
            if before == after and _obstacle_count(first) == _obstacle_count(other[0]):
                change = "unchanged"
            elif after == "UNKNOWN" or before == "UNKNOWN":
                change = "unknown"
            elif before == "CLEAR" and after == "RISK":
                change = "worsened"
            elif before == "RISK" and after == "CLEAR":
                change = "improved"
            elif _obstacle_count(first) > _obstacle_count(other[0]):
                change = "worsened"
            elif _obstacle_count(first) < _obstacle_count(other[0]):
                change = "improved"
            else:
                change = "unchanged"
    return {
        "change": change,
        "net": first.get("net"),
        "pins": first.get("pins"),
        "endpoints": [first.get("start"), first.get("end")],
        "status": _worst(rows),
        "tier": first.get("tier"),
        "kind": first.get("kind"),
        "obstacles": first.get("obstacles", []),
        "conflicts": first.get("conflicts", []),
        "reachability": {
            "basis": "直连试算",
            "value": {
                "CLEAR": "直连未见阻挡（未证明可布）",
                "RISK": "直连受阻",
                "UNKNOWN": "待核",
            }.get(_worst(rows), "待核"),
        },
        "detour": {"status": "NOT_MEASURED", "reason": "P0 尚未运行局部 A* 探针"},
    }


def _fixed_endpoints(before: list[Row], after: list[Row]) -> Row:
    left, right = _by_key(before), _by_key(after)
    added, removed, worsened, improved, unknown = [], [], [], [], []
    unchanged = 0
    topology = []
    for key in sorted(right.keys() - left.keys(), key=repr):
        added.append(_entry(key, right[key], change="added"))
    for key in sorted(left.keys() - right.keys(), key=repr):
        removed.append(_entry(key, left[key], change="removed"))
    for key in sorted(left.keys() & right.keys(), key=repr):
        row = _entry(key, right[key], other=left[key])
        if row["change"] == "unchanged":
            unchanged += 1
        elif row["change"] == "worsened":
            worsened.append(row)
        elif row["change"] == "improved":
            improved.append(row)
        elif row["change"] == "unknown":
            unknown.append(row)
        if {r.get("role") for r in left[key]} != {r.get("role") for r in right[key]}:
            topology.append(row)
    return {
        "comparable": True,
        "added": added,
        "removed": removed,
        "worsened": worsened,
        "improved": improved,
        "unchanged": unchanged,
        "unknown": unknown,
        "topology_changed": topology,
    }


def compare(
    before: Row,
    after: Row,
    *,
    before_all_nets: set[str] | None = None,
    after_all_nets: set[str] | None = None,
    before_plan: Row | None = None,
    after_plan: Row | None = None,
) -> Row:
    """分栏比较：固定端点与共享树。不同规则/板/覆盖不强行比较。"""
    plan_before = before.get("board_channels") or {}
    plan_after = after.get("board_channels") or {}
    if (
        not plan_before
        or not plan_after
        or not plan_before.get("summary")
        or not plan_after.get("summary")
    ):
        return {
            "status": "INCOMPLETE",
            "comparable": False,
            "reason": "任一侧未产生有效通道清单，不借用旧稿",
        }
    summary_before = plan_before.get("summary") or {}
    summary_after = plan_after.get("summary") or {}
    paths_before, paths_after = plan_before.get("paths", []), plan_after.get("paths", [])
    rules_before = sorted({(p.get("width_mm"), p.get("gap_mm")) for p in paths_before})
    rules_after = sorted({(p.get("width_mm"), p.get("gap_mm")) for p in paths_after})
    same_plan = summary_before.get("plan_digest") == summary_after.get("plan_digest")
    same_rules = rules_before == rules_after and bool(rules_before)
    same_coverage = summary_before.get("path_count") == summary_after.get(
        "path_count"
    ) and summary_before.get("by_kind") == summary_after.get("by_kind")
    same_endpoints = {_key(path) for path in paths_before} == {_key(path) for path in paths_after}
    geometry_before = (
        (before_plan.get("after") or {}).get("hard_passed", before_plan.get("hard_passed"))
        if before_plan is not None
        else None
    )
    geometry_after = (
        (after_plan.get("after") or {}).get("hard_passed", after_plan.get("hard_passed"))
        if after_plan is not None
        else None
    )
    geometry_comparable = geometry_before is not False and geometry_after is not False
    fixed = _fixed_endpoints(paths_before, paths_after)
    fixed["comparable"] = same_rules
    if not same_rules:
        fixed["reason"] = "试算线宽/间距规则变化，固定端点不可直接比较"
    shared = {
        "comparable": bool(same_plan and same_rules),
        "plan_digest_before": summary_before.get("plan_digest"),
        "plan_digest_after": summary_after.get("plan_digest"),
        "reason": None
        if same_plan and same_rules
        else "共享树清单或规则变化，路径序号不可直接比较；请看固定端点分栏",
    }
    if shared["comparable"]:
        from .board_channels import corridor_changes

        try:
            shared["corridors"] = corridor_changes(plan_before, plan_after)
        except (KeyError, ValueError) as exc:
            shared["comparable"] = False
            shared["reason"] = str(exc)
    else:
        shared["corridors"] = None
    return {
        "status": "COMPLETE",
        "comparable": bool(same_rules and same_coverage and same_endpoints and geometry_comparable),
        "not_comparable_reasons": [
            reason
            for reason, present in (
                ("几何预检未通过", not geometry_comparable),
                ("规则变化", not same_rules),
                ("端点变化", not same_endpoints),
                ("覆盖范围变化", not same_coverage),
                ("共享树清单变化", not same_plan),
            )
            if present
        ],
        "geometry": {
            "before": geometry_before,
            "after": geometry_after,
            "comparable": geometry_comparable,
        },
        "fixed_endpoints": fixed,
        "shared_tree": shared,
        "rules": {
            "before": rules_before,
            "after": rules_after,
            "and_similar": same_rules,
        },
        "coverage": {
            "before": _coverage(plan_before, before_plan, before_all_nets),
            "after": _coverage(plan_after, after_plan, after_all_nets),
            "same": same_coverage,
            "same_endpoints": same_endpoints,
        },
        "risk": {
            "before": summary_before.get("risk_tiers", {}),
            "after": summary_after.get("risk_tiers", {}),
        },
        "supply_rails": {
            "before": plan_before.get("rails", []),
            "after": plan_after.get("rails", []),
        },
        "hotspots": {
            "before": before.get("congestion", {}),
            "after": after.get("congestion", {}),
        },
        "detour": {
            "status": "NOT_MEASURED",
            "reason": "P0 尚未运行带预算的局部 A*；不得用中心距代替绕行",
        },
        "note": "单网直连或候选差异不是实际布通；不按单一分数自动选出稿。",
    }
