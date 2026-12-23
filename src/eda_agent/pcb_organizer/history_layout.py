"""仅将本机历史模块转为在板器件的布局草图。匹配报告不参与授权。"""

from __future__ import annotations

import math
from collections import Counter
from pathlib import Path
from typing import Any

import contracts as c
from eda_agent.safe_executor.standalone import layout_templates

from .generic_board import compute_generic_hpwl, compute_ratsnest_crossings, plan_pose
from .history_match import match_layout, place_layout
from .layout_constraints import ConstraintSolver, Poses

Row = dict[str, Any]


def discover(root: Path, board: Row, graph: c.UnifiedCircuitGraph) -> tuple[Row, dict[str, Row]]:
    """只使用本次图板与已验包的最新母版，检索不读历史工程或缓存的匹配结论。"""
    materials = {(p.get("mpn") or "", p.get("val") or "") for p in board["components"]}
    try:
        cards, rejected = layout_templates(root, materials)
    except (OSError, ValueError):
        return {"status": "REVIEW", "reason": "本地母版库不可读取", "matches": []}, {}
    matches: list[Row] = []
    index = {}
    for card in cards:
        module = card["module_id"]
        index[module] = card
        for candidate in match_layout(card, board, graph, allow_separate=True):
            matches.append(
                dict(
                    candidate,
                    module_id=module,
                    revision=card["revision"],
                    name=card["name"],
                    card_digest=card["card_digest"],
                    project_origin=card.get("project_origin"),
                    electrically_verified=card["electrically_verified"],
                )
            )
    owners = Counter(
        d for row in matches if row["status"] == "MATCHED" for d in row["mapping"].values()
    )
    for row in matches:
        if any(owners[d] > 1 for d in row["mapping"].values()):
            row.update(status="REVIEW", reason="同一目标有多个母版或归属候选，保留独立布局")
    status = (
        "MATCHED"
        if any(r["status"] == "MATCHED" for r in matches)
        else ("REVIEW" if matches or rejected else "NO_MATCH")
    )
    return dict(
        status=status,
        source_sha256=board["archive_sha256"],
        mode="LAYOUT_ONLY",
        matches=matches,
        rejected=rejected,
    ), index


def brief(report: Row) -> Row:
    """摘要保留自动采用、局部适配与跳过原因。精确映射和来源摘要留在完整结果。"""
    items = [
        {
            k: r[k]
            for k in (
                "module_id",
                "revision",
                "anchor",
                "status",
                "members",
                "separate",
                "reason",
                "max_shift_mil",
            )
            if k in r
        }
        for r in report["matches"][:12]
    ]
    origins = {
        r["module_id"]: r["project_origin"]["project"]
        for r in report["matches"]
        if r.get("project_origin")
    }
    return dict(
        status=report["status"],
        mode="LAYOUT_ONLY",
        count=len(report["matches"]),
        matches=items,
        rejected_count=len(report.get("rejected", [])),
        **({"projects": origins} if origins else {}),
        **({"reason": report["reason"]} if "reason" in report else {}),
    )


def _fit(
    board: Row,
    options: Row,
    occupied: Poses,
    card: Row,
    match: Row,
    pose: list[float],
    current: Poses | None = None,
) -> dict[str, list[float]] | None:
    """先修复历史间距，再整组避开已确定的器件。只为未给定位姿的核心选择方向。"""
    margin = options.get("board_margin_mil", 25.0)
    gap = options.get("min_clearance_mil", 20.0)
    limit = options.get("max_draft_shift_mil", 100.0)
    advisory = options.get("design_policy") == "advisory"
    solver = ConstraintSolver(board, [], occupied, margin, gap, advisory=advisory)
    anchor = match["anchor"]
    best: Poses | None = None
    best_score = math.inf
    baseline = {**current, **occupied} if current else {}
    if baseline:
        length = max(1.0, compute_generic_hpwl(board, baseline)[0])
        crosses = max(1, compute_ratsnest_crossings(board, baseline)["total_crossings"])
    for rotation in (0, -90, 90, 180):
        group = place_layout(card, match, [pose[0], pose[1], pose[2] + rotation])
        core = group[anchor]
        # 整组平移再落到四位小数网格，接触边界留一格，最终仍按原门限复核。
        local = ConstraintSolver(
            board,
            [],
            {anchor: (core[0], core[1], core[2])},
            margin,
            gap + 0.0001,
            advisory=advisory,
        )
        if local.legalize(group, limit)["blockers"]:
            continue
        moved = (
            solver._nearest(local.placed, occupied, max_shift=limit) if occupied else local.placed
        )
        offsets = set()
        if moved:
            offsets.add((moved[anchor][0] - core[0], moved[anchor][1] - core[1]))
        # 原板局部复用可比较跨模块飞线。仅在容许半径内取样，不逐件打散。
        if baseline:
            offsets.update(
                (i * limit / 4, j * limit / 4)
                for i in range(-4, 5)
                for j in range(-4, 5)
                if i * i + j * j <= 16
            )
        count = 0
        for dx, dy in sorted(offsets, key=lambda p: (math.hypot(*p), p)):
            trial = {d: plan_pose((x + dx, y + dy, a)) for d, (x, y, a) in local.placed.items()}
            if solver._check(trial, occupied):
                continue
            if not baseline:
                best = trial
                break
            whole = {**baseline, **trial}
            score = (
                compute_generic_hpwl(board, whole)[0] / length
                + compute_ratsnest_crossings(board, whole)["total_crossings"] / crosses
            )
            if score < best_score:
                best_score, best = score, trial
            count += 1
            if count == 10:
                break
        if best and not baseline:
            break
    if best:
        match["anchor_shift_mil"] = round(math.dist(best[anchor][:2], pose[:2]), 4)
        return {d: list(at) for d, at in best.items()}
    return None


def generate(
    source: Path, root: Path, options: Row, report: Row, *, history_only: bool = False
) -> Row:
    """复用只产生草图。计划封存展开后的绝对位姿，签前重算不依赖未来的库状态。"""
    from eda_agent.historical_assets.project_parser import parse_layout_board
    from eda_agent.historical_assets.project_reader import read_layout_circuit

    from .initial_layout import generate_initial_layout

    if not (root / "standalone_modules").is_dir():
        if history_only:
            raise ValueError("没有可用母版库，未改排整板")
        return generate_initial_layout(source, **options)
    board = parse_layout_board(source)
    graph, _ = read_layout_circuit(source)
    summary, cards = discover(root, board, graph)
    report.update(summary)

    def solve(settings: Row) -> Row:
        trial = generate_initial_layout(source, **settings)
        if (
            trial["archive_sha256"] != board["archive_sha256"]
            or trial["pcb_doc_uuid"] != board["pcb_doc_uuid"]
        ):
            raise ValueError("历史布局检索期间目标工程或主板已改变")
        return trial

    drafts = dict(options.get("draft_poses") or {})
    fixed = set(options.get("fixed_designators") or ())
    parts = {p["des"]: p for p in board["components"]}
    fixed.update(d for d, p in parts.items() if p.get("locked"))
    if history_only:
        if drafts or any(
            options.get(k)
            for k in ("layout_constraints", "zone_hints", "edge_preferences", "compact_outline")
        ):
            raise ValueError("仅复用布局不接受改排整板的草图或约束")
        eligible = set()
        for match in report["matches"]:
            if match["status"] == "MATCHED":
                group_members = set(match["mapping"].values()) - set(match.get("separate", ()))
                if not group_members & fixed:
                    eligible.update(group_members)
        if not eligible:
            raise ValueError("没有可唯一匹配的可移动模块，未改排整板")
        fixed.update(parts.keys() - eligible)
        options = dict(options, fixed_designators=sorted(fixed))
    occupied: Poses = {d: (p["x"], p["y"], p["ang"]) for d, p in parts.items() if d in fixed}
    current: Poses = (
        {d: (p["x"], p["y"], p["ang"]) for d, p in parts.items()} if history_only else {}
    )
    outline = board["outline"]
    proposed: list[tuple[Row, dict[str, list[float]]]] = []
    fallback = None
    for match in report["matches"]:
        if match["status"] != "MATCHED":
            continue
        anchor = match["anchor"]
        members = set(match["mapping"].values()) - set(match.get("separate", ()))
        match["members"] = sorted(members)
        if members & fixed or (members - {anchor}) & drafts.keys():
            match.update(status="SKIPPED", reason="保留固定件、显式草图或同族展开结果")
            continue
        pose = drafts.get(anchor)
        if pose is None:
            part = parts[anchor]
            if (
                outline["min_x"] <= part["x"] <= outline["max_x"]
                and outline["min_y"] <= part["y"] <= outline["max_y"]
            ):
                pose = [part["x"], part["y"], part["ang"]]
            else:
                # 从全板规划拿落点，绝不沿用历史板的绝对坐标。
                if fallback is None:
                    fallback = solve(options)
                pose = fallback["draft_poses"].get(anchor)
        if not pose:
            match.update(status="REVIEW", reason="没有有效板内锚点，可提供核心的绝对草图")
            continue
        card = cards[match["module_id"]]
        group = place_layout(card, match, list(pose))
        if group.keys() != members or not members <= parts.keys():
            raise ValueError("历史布局位号集合与现有匹配不符")
        if anchor in drafts:
            group[anchor] = drafts[anchor]
            fitted = group
        else:
            fitted = _fit(board, options, occupied, card, match, list(pose), current) or group
            group = place_layout(card, match, fitted[anchor])
        occupied.update({d: (x, y, a) for d, (x, y, a) in fitted.items()})
        drafts.update(fitted)
        proposed.append((match, group))
    if proposed:
        trial = solve(dict(options, draft_poses=drafts, ownership_policy="bounded"))
        if trial["feasible"]:
            if history_only and any(
                list(plan_pose((parts[d]["x"], parts[d]["y"], parts[d]["ang"])))
                != trial["draft_poses"][d]
                for d in fixed
            ):
                raise ValueError("仅复用布局发生范围外移动")
            for match, group in proposed:
                shifts = [
                    math.dist(pose[:2], trial["draft_poses"][d][:2]) for d, pose in group.items()
                ]
                adjusted = max(shifts) > 0.0001 or any(
                    abs(math.remainder(trial["draft_poses"][d][2] - pose[2], 360)) > 0.0001
                    for d, pose in group.items()
                )
                match.update(
                    status="ADAPTED" if adjusted else "REUSED",
                    max_shift_mil=round(max(shifts), 4),
                    requested_poses=group,
                    reason="复用后经整板约束调整" if adjusted else "相对布局已保留",
                )
            report["status"] = "APPLIED_TO_DRAFT"
            return trial
        report["status"] = "FALLBACK"
        report["blockers"] = trial["blocking_reasons"][:6]
        if history_only:
            report["status"] = "NOT_APPLIED"
            for match, _ in proposed:
                match.update(status="SKIPPED", reason="历史草图未通过整板复核，未改排其他器件")
            return trial
        for match, _ in proposed:
            match.update(status="SKIPPED", reason="历史草图未通过整板复核，改用常规布局")
    if history_only:
        raise ValueError("没有可定位的匹配模块，未改排整板")
    return fallback if fallback is not None else solve(options)
