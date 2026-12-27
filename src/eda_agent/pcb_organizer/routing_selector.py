"""T4 可布线性驱动的候选淘汰、成组同条件试探与取舍对比。

核心纪律：
1. 先按硬约束（越界、碰撞、固定件、预留区）淘汰违规候选，不用单一总分掩盖硬问题；
2. 对基线与有实质差异的少量候选，按完全相同的端点、线宽、间距、层和预算运行 `probe_group`；
3. 明确列出具体阻挡件、改善的优先连接，以及同步受损的旁路/次要连接（如去耦/采样绕行增大）；
4. 严格区分 DIRECT_CLEAR / FOUND / WINDOW_NOT_FOUND / BUDGET_EXCEEDED / NEEDS_LAYER_CHANGE /
   GEOMETRY_MISSING，绝不把飞线缩短、DRC 未连接数减少或搜索超时当成可布线性改善。
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import generic_board as geo
from .mechanical_3d import MechanicalLimits
from .power_paths import Path as RoutePath
from .power_paths import _pad_key
from .reserved_zones import check_reserved_zones
from .routing_probe import PROBE_OPTIONS, probe_group
from .routing_review import inferred_risks, placement_review, regressions

Row = dict[str, Any]
_ROUTABLE_STATUSES = frozenset({"DIRECT_CLEAR", "FOUND"})


def _resolve_pair_request(board: Row, query: str) -> Row:
    tokens = query.split(":")
    if len(tokens) != 2:
        raise ValueError(f"焊盘对格式须为 位号.脚号:位号.脚号，收到：{query}")
    parts = {str(p["des"]): p for p in board.get("components", [])}
    ends: list[list[str]] = []
    net_name = ""
    for token in tokens:
        des, pin = token.rsplit(".", 1)
        part = parts.get(des)
        pads = (
            [p for p in part.get("pads", []) if str(p.get("num")) == pin or str(p.get("id")) == pin]
            if part
            else []
        )
        if len(pads) != 1:
            raise ValueError(f"焊盘对端点 {token} 无法唯一映射到物理焊盘")
        pad = pads[0]
        net = str(pad.get("net") or "")
        if not net or net_name and net != net_name:
            raise ValueError(f"优先连接 {query} 缺少同网实接证据")
        net_name = net
        ends.append(list(_pad_key(parts[des], parts[des]["pads"].index(pad))))
    if ends[0] == ends[1]:
        raise ValueError(f"优先连接 {query} 不能重复同一焊盘")
    return dict(key=query, net=net_name, start=ends[0], end=ends[1])


def projection_paths(
    board: Row, pairs: list[str], width_mm: float, gap_mm: float
) -> tuple[RoutePath, ...]:
    return tuple(
        RoutePath(r["key"], tuple(r["start"]), tuple(r["end"]), r["net"], width_mm, gap_mm)
        for r in (_resolve_pair_request(board, q) for q in pairs)
    )


def _pose_tuples(poses: Mapping[str, Any]) -> dict[str, tuple[float, float, float]]:
    return {str(d): (float(v[0]), float(v[1]), float(v[2])) for d, v in poses.items()}


def _extract_group_metrics(group_result: Row) -> Row:
    singles: list[Row] = list(group_result.get("single") or [])
    order_rows: list[Row] = list(group_result.get("orders") or [])
    all_steps: list[Row] = [
        step for row in order_rows for step in (row.get("steps") or []) if isinstance(step, dict)
    ]

    def _count_ok(rows: list[Row]) -> int:
        return sum(1 for r in rows if str(r.get("status")) in _ROUTABLE_STATUSES)

    def _total_length_mm(rows: list[Row]) -> float | None:
        lengths = [
            float(r["length_mil"]) * 0.0254
            for r in rows
            if isinstance(r.get("length_mil"), (int, float))
        ]
        return round(sum(lengths), 3) if len(lengths) == len(rows) and rows else None

    statuses = {str(r.get("key")): str(r.get("status")) for r in singles}
    blockers = sorted(
        {
            str(b[0]) if isinstance(b, (list, tuple)) and b else str(b)
            for r in (*singles, *all_steps)
            for b in (r.get("blockers") or [])
            if b
        }
    )
    budget_hit = any(str(r.get("status")) == "BUDGET_EXCEEDED" for r in (*singles, *all_steps))
    placed_counts = [int(row.get("placed") or 0) for row in order_rows]
    best_group_ok = max(placed_counts) if placed_counts else 0
    orders = [
        dict(
            order=r["order"],
            placed=r["placed"],
            length_mm=_total_length_mm(r["steps"]),
            lengths_mm={s["key"]: _total_length_mm([s]) for s in r["steps"] if s["placed"]},
            failed=[s["key"] for s in r["steps"] if not s["placed"]],
            statuses={s["key"]: s["status"] for s in r["steps"]},
        )
        for r in order_rows
    ]
    complete = [o["length_mm"] for o in orders if o["length_mm"] is not None]
    unknown = {"BUDGET_EXCEEDED", "NO_ACCESS_SAMPLE", "GEOMETRY_MISSING", "NEEDS_LAYER_CHANGE"}
    return dict(
        status=group_result.get("status"),
        orders=orders,
        uncertain=not orders
        or not singles
        or group_result.get("status") == "GROUP_UNKNOWN"
        or any(r.get("status") in unknown for r in (*singles, *all_steps)),
        direct_obstacles={
            r["key"]: r.get("direct_blockers") or r.get("blockers") or [] for r in singles
        },
        group_worst_ok_count=min(placed_counts, default=0),
        group_worst_length_mm=max(complete)
        if complete and len(complete) == len(orders) and min(placed_counts) == len(singles)
        else None,
        single_ok_count=_count_ok(singles),
        single_total=len(singles),
        group_best_ok_count=best_group_ok,
        group_all_found=bool(singles) and min(placed_counts, default=0) == len(singles),
        order_sensitive=group_result.get("order_sensitive"),
        single_length_mm=_total_length_mm(singles),
        order_placed_counts=placed_counts,
        statuses=statuses,
        blockers=blockers,
        budget_exceeded=budget_hit,
    )


def _measure_secondary_pairs(
    board: Row, poses: Mapping[str, Any], pairs: list[str]
) -> dict[str, Row]:
    if not pairs:
        return {}
    rows = geo.measure_pad_distances(board, _pose_tuples(poses), pairs)
    return {
        str(r["query"]): dict(
            query=r["query"],
            center_distance_mm=round(float(r["center_distance_mm"]), 4),
        )
        for r in rows
    }


def _check_hard_constraints(
    board: Row,
    base_poses: Mapping[str, Any],
    cand_poses: Mapping[str, Any],
    *,
    fixed: set[str],
    reserved_zones: list[Row] | None,
    moved_targets: set[str] | None = None,
    audit_out: Row | None = None,
) -> list[str]:
    parts = {str(p["des"]): p for p in board.get("components", [])}
    violations: list[str] = []
    for des in sorted(fixed):
        if (
            des in cand_poses
            and des in base_poses
            and list(cand_poses[des]) != list(base_poses[des])
        ):
            violations.append(f"固定/锁定器件 {des} 被移动")
    for des, part in parts.items():
        if part.get("locked") and list(cand_poses.get(des, [])) != list(base_poses.get(des, [])):
            violations.append(f"锁定器件 {des} 被移动")
    moved_board = dict(
        board,
        components=[
            dict(
                p, x=cand_poses[p["des"]][0], y=cand_poses[p["des"]][1], ang=cand_poses[p["des"]][2]
            )
            for p in board["components"]
        ],
    )
    audit = geo.audit_physical_layout(moved_board, metadata_only=True, parallel_advisory=True)
    if audit_out is not None:
        audit_out.update(audit)
    if audit.get("outline_verified") is False:
        violations.append("未核实板框，无法确认板边净距")
    if moved_targets and len(moved_targets) < len(parts):
        t_oob = [d for d in audit.get("oob_components", []) if d in moved_targets]
        if t_oob:
            violations.append(f"目标件超出板框：{', '.join(t_oob[:6])}")

        def _hits(item: Any) -> bool:
            if not isinstance(item, dict):
                return True
            vals = {
                str(item.get(k) or "")
                for k in (
                    "a",
                    "b",
                    "des",
                    "des_a",
                    "des_b",
                    "pad_des",
                    "body_des",
                    "th_des",
                    "other_des",
                )
            }
            return bool(vals & moved_targets)

        if any(_hits(x) for x in audit.get("body_overlaps", [])):
            violations.append("目标件封装本体重叠")
        if any(_hits(x) for x in audit.get("cross_side_th_details", [])):
            violations.append("目标件跨面通孔干涉")
        if any(_hits(x) for x in audit.get("pad_overlaps", [])):
            violations.append("目标件焊盘重叠或净距不足")
        if any(_hits(x) for x in audit.get("pad_body_overlaps", [])):
            violations.append("目标件焊盘压覆本体或净距不足")
    else:
        violations.extend(str(r) for r in (audit.get("hard_failure_reasons") or []))
    if reserved_zones:
        z_rep = check_reserved_zones(board, cand_poses, reserved_zones, fixed_designators=fixed)
        if not z_rep["passed"]:
            hit_names = sorted(
                {h["designator"] for h in (*z_rep["fixed_conflicts"], *z_rep["movable_conflicts"])}
            )
            violations.append(f"侵犯预留区域：{', '.join(hit_names)}")
    return violations


def _priority_trial(
    board: Row,
    poses: Row,
    pairs: list[Row],
    priority: list[str],
    res: float,
    zones: list[Row] | None,
) -> Row:
    """仅在请求双层试算时复用已有内存路由器。单层试探无法证明换层次数。"""
    if not pairs:
        return dict(status="NOT_REQUESTED", vias=None, by_pair={})
    if not math.isfinite(res) or res <= 0:
        raise ValueError("试算网格 trial_res_mil 须为有限正数")
    from .real_routing_trial import RealBoardTrialRouter

    router = RealBoardTrialRouter(board, _pose_tuples(poses), res_mil=res, reserved_zones=zones)
    # 试布请求可以多于优先对。按端点核对每条支路，反向描述同一对仍是同一条。
    requested: dict[frozenset[str], str] = {}
    expected_net = {}
    for pair in pairs:
        ends = [f"{pair[k][0]}.{pair[k][1]}" for k in ("start", "end")]
        key = frozenset(ends)
        if key in requested:
            raise ValueError("双层试算焊盘对重复，无法唯一核对换层次数")
        requested[key] = ":".join(ends)
        nets = {router.pad_by_key.get(tuple(pair[k]), {}).get("net") for k in ("start", "end")}
        expected_net[key] = next(iter(nets)) if len(nets) == 1 else None
    trial = router.negotiated_congestion_trial(pairs)
    verified = (
        trial["status"] == "JOINT_CLEAR"
        and trial["converged"]
        and trial.get("order_sensitive") is not None
    )
    measured: dict[frozenset[str], Row] = {}
    for route in trial["routes"]:
        key = frozenset((route.get("start"), route.get("end")))
        vias, length = route.get("via_count"), route.get("length_mm")
        if (
            not route.get("routed")
            or key not in requested
            or key in measured
            or not route.get("net")
            or expected_net[key] != route["net"]
            or type(vias) is not int
            or vias < 0
            or type(length) not in (int, float)
            or not math.isfinite(length)
            or length < 0
        ):
            verified = False
            continue
        measured[key] = dict(net=route["net"], vias=vias, length_mm=length)
    matched = {
        q: measured[frozenset(q.split(":"))]["vias"]
        for q in priority
        if frozenset(q.split(":")) in measured
    }
    missing = [q for q in priority if q not in matched]
    missing.extend(q for k, q in requested.items() if k not in measured and q not in missing)
    valid = verified and not missing
    branches = {name: measured[k] for k, name in requested.items()} if valid else {}
    return dict(
        status=trial["status"] if valid or trial["status"] != "JOINT_CLEAR" else "UNKNOWN",
        vias=sum(matched.values()) if valid else None,
        by_pair=matched if valid else {},
        hotspots=trial["congestion_hotspots"][:3],
        missing=missing,
        branches=branches,
        length_sum_mm=round(sum(r["length_mm"] for r in branches.values()), 3) if valid else None,
        via_sum=sum(r["vias"] for r in branches.values()) if valid else None,
    )


def _branch_impact(base: Row, candidate: Row, res: float, costs: list[str]) -> Row | None:
    """同条件比较所有已试支路。共用的同网线段可能重复计长，不据此推断实际铜长。"""
    before = base["priority_trial"].get("branches")
    after = candidate["priority_trial"].get("branches")
    if not before or not after:
        return None
    # 沿用单层加长提示尺度，粗网格至少留一格余量，避免对微小离散误差排序。
    tolerance = max(0.2, res * 0.0254)
    by_net: dict[str, float] = {}
    changes = []
    for key, old in before.items():
        new = after[key]
        net = old["net"]
        delta = round(new["length_mm"] - old["length_mm"], 3)
        by_net[net] = round(by_net.get(net, 0.0) + delta, 3)
        if delta > tolerance or new["vias"] > old["vias"]:
            changes.append(
                dict(
                    pair=key,
                    net=net,
                    length_mm=[old["length_mm"], new["length_mm"]],
                    vias=[old["vias"], new["vias"]],
                    delta_mm=delta,
                    added_vias=max(0, new["vias"] - old["vias"]),
                )
            )
    changes.sort(key=lambda r: (-r["added_vias"], -r["delta_mm"], r["pair"]))
    if changes:
        worst = changes[0]
        costs.append(
            f"双层试布 {len(changes)} 条支路有代价，{worst['net']} {worst['pair']} "
            f"{worst['length_mm'][0]} → {worst['length_mm'][1]} mm，"
            f"换层 {worst['vias'][0]} → {worst['vias'][1]}"
        )
    growing = {net: mm for net, mm in by_net.items() if mm > tolerance}
    if growing:
        longest = max(growing, key=lambda n: growing[n])
        costs.append(f"{longest} 已测支路长度合计增加 {growing[longest]} mm")
    return dict(
        pairs_checked=len(before),
        tolerance_mm=tolerance,
        regressions=changes,
        net_delta_mm=by_net,
        added_vias=sum(r["added_vias"] for r in changes),
        worst_extra_mm=max([0.0, *growing.values(), *(r["delta_mm"] for r in changes)]),
    )


def _routing_costs(base: Row, candidate: Row, gains: list[str], costs: list[str]) -> bool:
    """相同端点逐对比较，避免总长更短却掩盖某条优先连接的退化。"""
    a, b = base["priority_trial"], candidate["priority_trial"]
    fewer = False
    if a["vias"] is not None and b["vias"] is not None:
        for key, old in a["by_pair"].items():
            new = b["by_pair"][key]
            if new != old:
                (gains if new < old else costs).append(f"优先连接 {key} 换层 {old} → {new}")
        fewer = b["vias"] < a["vias"] and all(b["by_pair"][q] <= n for q, n in a["by_pair"].items())
    for before, after in zip(base["orders"], candidate["orders"], strict=True):
        for key, old in before["lengths_mm"].items():
            length = after["lengths_mm"].get(key)
            if length is not None and old is not None and length - old > 0.2:
                costs.append(f"{after['order']} 优先连接 {key} 试算加长 {length - old:.2f} mm")
    return fewer


def evaluate_routing_candidates(
    board: Row,
    base_poses: Mapping[str, Any],
    candidates: list[Row],
    *,
    priority_pairs: list[str],
    secondary_pairs: list[str] | None = None,
    fixed: set[str] | None = None,
    reserved_zones: list[Row] | None = None,
    probe_options: Row | None = None,
    svg_dir: Path | None = None,
    priority_plan: Row | None = None,
    raw_board: Row | None = None,
    mechanical_limits: Row | None = None,
    trial_route_pairs: list[Row] | None = None,
    trial_res_mil: float = 5.0,
    base_congestion: Row | None = None,
) -> Row:
    """在完全相同的端点、规则、层和预算条件下，先淘汰硬违规，再以成组可布线性与旁路代价选稿。"""
    if not priority_pairs:
        raise ValueError("可布线性选稿须指定至少一对优先连接 priority_pairs")

    fixed_set = set(fixed or ())
    sec_pairs = list(secondary_pairs or [])
    raw_opts = dict(probe_options or {})
    opts = {k: v for k, v in raw_opts.items() if k in PROBE_OPTIONS}
    opts.setdefault(
        "rule_source",
        "user" if ("width_mm" in opts or "gap_mm" in opts) else "legacy_default",
    )

    priority_reqs = [_resolve_pair_request(board, q) for q in priority_pairs]
    base_full = {
        str(p["des"]): list(base_poses.get(p["des"], [p["x"], p["y"], p["ang"]]))
        for p in board["components"]
    }
    limits = MechanicalLimits.model_validate(mechanical_limits or {})
    manuals = (priority_plan or {}).get("manuals", [])
    base_silk = geo.audit_silkscreen_state(
        board,
        _pose_tuples(base_full),
        geo._project_coupled_silkscreen(board, _pose_tuples(base_full)),
    )
    base_review = placement_review(
        board, base_full, raw_board=raw_board, limits=limits, manuals=manuals, silk=base_silk
    )
    probe_board = board
    if reserved_zones:
        from .reserved_zones import resolve_reserved_zone

        copper_boxes = [
            (z if z.get("box_mil") else resolve_reserved_zone(board, z))["box_mil"]
            for z in reserved_zones
            if z.get("purpose") == "copper_keepout"
        ]
        # 单面禁铜区在这里保守按双面避让，不冒充换层复核。
        probe_board = dict(
            board, copper_keepouts=list(board.get("copper_keepouts") or []) + copper_boxes
        )
    base_group = probe_group(probe_board, base_full, priority_reqs, **opts)
    base_metrics = _extract_group_metrics(base_group)

    def add_evidence(metrics: Row, at: Row, congestion: Row | None) -> None:
        trial = _priority_trial(
            board,
            at,
            trial_route_pairs or [],
            priority_pairs,
            trial_res_mil,
            reserved_zones,
        )
        metrics["priority_trial"] = trial
        metrics["congestion"] = congestion
        if trial_route_pairs and trial["vias"] is None:
            metrics["uncertain"] = True

    add_evidence(base_metrics, base_full, base_congestion)
    base_secondary = _measure_secondary_pairs(board, base_full, sec_pairs)
    base_hpwl = geo.compute_generic_hpwl(board, _pose_tuples(base_full))[0]

    eliminated: list[Row] = []
    evaluated: list[Row] = []
    seen_signatures: set[str] = set()

    for idx, cand in enumerate(candidates, 1):
        label = str(cand.get("label") or f"cand-{idx}")
        delta_poses = cand.get("poses") or {}
        cand_full = {**base_full, **{str(d): list(v) for d, v in delta_poses.items()}}
        sig = str(sorted((d, tuple(round(float(x), 2) for x in v)) for d, v in delta_poses.items()))
        if sig in seen_signatures:
            continue
        seen_signatures.add(sig)

        audit: Row = {}
        hard_violations = _check_hard_constraints(
            board,
            base_full,
            cand_full,
            fixed=fixed_set,
            reserved_zones=reserved_zones,
            moved_targets=set(str(d) for d in delta_poses),
            audit_out=audit,
        )
        review = {}
        if not hard_violations:
            review = placement_review(
                board,
                cand_full,
                raw_board=raw_board,
                limits=limits,
                manuals=manuals,
                silk=audit["silkscreen_audit"],
                baseline=base_review,
                moved={d for d in delta_poses if cand_full[d] != base_full[d]},
            )
            hard_violations.extend(regressions(base_review, review))
        if hard_violations:
            eliminated.append(
                dict(
                    label=label,
                    poses=delta_poses,
                    eliminated_reasons=hard_violations,
                    review=review,
                )
            )
            continue

        cand_group = (
            base_group
            if cand_full == base_full
            else probe_group(probe_board, cand_full, priority_reqs, **opts)
        )
        cand_metrics = _extract_group_metrics(cand_group)
        add_evidence(cand_metrics, cand_full, cand.get("congestion"))
        cand_secondary = _measure_secondary_pairs(board, cand_full, sec_pairs)
        cand_hpwl = geo.compute_generic_hpwl(board, _pose_tuples(cand_full))[0]

        # 严格比对同条件改善与受损旁路（预算耗尽不计为改善！）
        improvements: list[str] = []
        degradations = inferred_risks(base_review, review)
        review["new_electrical_risks"] = list(degradations)
        decisive = not base_metrics["uncertain"] and not cand_metrics["uncertain"]
        if not decisive:
            degradations.append("基线或候选存在超时、换层缺证、联合拥堵或端点缺证，仅作待核试算")
        fewer_vias = decisive and _routing_costs(
            base_metrics, cand_metrics, improvements, degradations
        )
        impact = _branch_impact(base_metrics, cand_metrics, trial_res_mil, degradations)
        hot = cand_metrics.get("congestion")
        if base_congestion and hot and hot["cell_mil"] == base_congestion["cell_mil"]:
            previous = {tuple(x) for x in base_congestion["hotspots"]}
            added = [p for p in hot["hotspots"] if tuple(p) not in previous]
            if added:
                degradations.append(f"局部拥堵估算新增 {len(added)} 个热点格，位置 {added[:3]}")
            elif hot["hotspots"] and hot.get("peak", 0) > base_congestion.get("peak", 0):
                degradations.append(f"局部拥堵估算峰值升高到 {hot['peak']}")
        elif base_congestion or hot:
            degradations.append("缺少同网格的局部拥堵对照")
        for key, name in (
            ("group_worst_ok_count", "较差顺序可通数"),
            ("group_best_ok_count", "较好顺序可通数"),
            ("single_ok_count", "单线可通数"),
        ):
            before, after = base_metrics[key], cand_metrics[key]
            if decisive and before != after:
                notes = improvements if after > before else degradations
                notes.append(f"{name} {before} → {after}，共 {len(priority_pairs)} 条")
        removed_blockers = sorted(set(base_metrics["blockers"]) - set(cand_metrics["blockers"]))
        added_blockers = sorted(set(cand_metrics["blockers"]) - set(base_metrics["blockers"]))
        if added_blockers:
            degradations.append(f"新增路径阻挡物：{', '.join(added_blockers)}")
        base_length = base_metrics["group_worst_length_mm"]
        cand_length = cand_metrics["group_worst_length_mm"]
        shorter = False
        if decisive and base_length is not None and cand_length is not None:
            dl = round(cand_length - base_length, 3)
            shorter = dl < -0.5
            if dl < -0.2:
                improvements.append(f"成组较长顺序总路径缩短 {abs(dl):.2f} mm")
            elif dl > 0.2:
                degradations.append(f"成组较长顺序总路径增加 {dl:.2f} mm")
        # 相同成功总数可能隐藏一条原本可通的关键线退化。
        lost = [
            q
            for a, b in zip(base_metrics["orders"], cand_metrics["orders"], strict=True)
            for q in b["failed"]
            if q not in a["failed"]
        ]
        lost.extend(
            q
            for q, status in base_metrics["statuses"].items()
            if status in _ROUTABLE_STATUSES
            and cand_metrics["statuses"].get(q) not in _ROUTABLE_STATUSES
        )
        if lost:
            degradations.append("原可通顺序新增失败：" + "、".join(sorted(set(lost))))

        secondary_deltas: list[Row] = []
        for q in sec_pairs:
            b_dist = base_secondary[q]["center_distance_mm"]
            c_dist = cand_secondary[q]["center_distance_mm"]
            delta_mm = round(c_dist - b_dist, 4)
            state = (
                "degraded" if delta_mm > 0.1 else ("improved" if delta_mm < -0.1 else "unchanged")
            )
            secondary_deltas.append(
                dict(query=q, before_mm=b_dist, after_mm=c_dist, delta_mm=delta_mm, status=state)
            )
            if state == "degraded":
                degradations.append(
                    f"旁路/次要连接 {q} 焊盘间距增大 +{delta_mm:.2f} mm ({b_dist:.2f} -> {c_dist:.2f} mm)"
                )

        genuine_gain = (
            decisive
            and not lost
            and cand_metrics["single_ok_count"] >= base_metrics["single_ok_count"]
            and (
                cand_metrics["group_worst_ok_count"] > base_metrics["group_worst_ok_count"]
                or cand_metrics["group_best_ok_count"] > base_metrics["group_best_ok_count"]
                or fewer_vias
                or shorter
            )
        )

        svg_path = None
        if svg_dir is not None and genuine_gain:
            from .routing_svg import render_routing_svg

            svg_path = render_routing_svg(
                board,
                cand_full,
                svg_dir / f"routing-{label}.svg",
                probes=cand_group.get("single") or [],
            )

        if improvements:
            explanation = f"优先连接 {len(priority_pairs)} 对，" + "，".join(improvements)
            if impact:
                explanation += f"｜同条件双层试布核对 {impact['pairs_checked']} 对"
            if not secondary_deltas:
                explanation += "｜未检查次要连接的独立中心距"
            elif not any(row["status"] == "degraded" for row in secondary_deltas):
                explanation += (
                    f"｜已测 {len(secondary_deltas)} 对次要连接，中心距增量均不超过 0.1 mm"
                )
        else:
            explanation = "相对基线无明确可布线性改善"
        if degradations:
            explanation += "｜需复核 " + "，".join(degradations)
        evaluated.append(
            dict(
                label=label,
                poses=delta_poses,
                genuine_routing_improvement=genuine_gain,
                metrics=cand_metrics,
                review=review,
                branch_impact=impact,
                secondary_impact=secondary_deltas,
                hpwl_mil=round(float(cand_hpwl), 2),
                hpwl_delta_mil=round(float(cand_hpwl - base_hpwl), 2),
                improvements=improvements,
                degradations=degradations,
                removed_blockers=removed_blockers,
                added_blockers=added_blockers,
                routing_svg=svg_path,
                decision_explanation=explanation,
            )
        )

    # 不能用单线捷径抵消成组失败，也不拿未知结果与可通结果等价排序。
    evaluated.sort(
        key=lambda row: (
            not row["genuine_routing_improvement"],
            row["metrics"]["uncertain"],
            -row["metrics"]["group_worst_ok_count"],
            -row["metrics"]["group_best_ok_count"],
            -row["metrics"]["single_ok_count"],
            len(row["review"]["new_electrical_risks"]),
            bool(row["degradations"]),
            row["metrics"]["priority_trial"]["vias"] is None,
            row["metrics"]["priority_trial"]["vias"],
            (row["branch_impact"] or {}).get("added_vias", 0),
            (row["branch_impact"] or {}).get("worst_extra_mm", 0.0),
            sum(max(0, r["delta_mm"]) for r in row["secondary_impact"]),
            row["metrics"]["group_worst_length_mm"]
            if row["metrics"]["group_worst_length_mm"] is not None
            else 1e9,
        )
    )
    recommended = (
        evaluated[0] if (evaluated and evaluated[0]["genuine_routing_improvement"]) else None
    )
    baseline_svg = None
    if svg_dir is not None:
        from .routing_svg import render_routing_svg

        baseline_svg = render_routing_svg(
            board,
            base_full,
            svg_dir / "routing-baseline.svg",
            probes=base_group.get("single") or [],
        )
    return dict(
        ok=True,
        trial_only=True,
        label="试算，未布线",
        same_condition_contract=dict(
            priority_pairs=priority_pairs,
            secondary_pairs=sec_pairs,
            probe_options=opts,
            trial_route_pairs=trial_route_pairs,
            trial_res_mil=trial_res_mil if trial_route_pairs else None,
            note="基线与所有候选均使用完全相同的端点、规则线宽/间距、层和搜索预算",
        ),
        priority_plan=priority_plan,
        baseline=dict(
            metrics=base_metrics,
            review=base_review,
            secondary=base_secondary,
            hpwl_mil=round(float(base_hpwl), 2),
            routing_svg=baseline_svg,
        ),
        recommended=recommended,
        candidates=evaluated,
        eliminated=eliminated,
        summary=(
            f"选中 {recommended['label']}：{recommended['decision_explanation']}"
            if recommended
            else "所有可行候选中未发现超过基线的实质可布线性改善（已单列预算耗尽/不可达状态）"
        ),
    )
