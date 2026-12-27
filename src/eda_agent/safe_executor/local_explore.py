"""只读草案操作。候选只输出位姿，不提交、不自动覆盖。"""

from __future__ import annotations

import html
from pathlib import Path
from typing import Any

from eda_agent.eda_adapter import online_project as projects
from eda_agent.historical_assets.project_parser import parse_layout_board
from eda_agent.pcb_organizer import generic_board as geo

from .local_audit import changes, point
from .local_design import design, measures, poses, record
from .local_skill import Row, get, put


def branch(home: Path, key: str, *, allow_consumed: bool = False) -> Row:
    draft = record(home, key)
    if (draft / "cancelled").exists() or (
        (draft / "consumed.json").exists() and not allow_consumed
    ):
        raise ValueError("此草案已取消或已消费")
    return dict(
        get(draft / "branch.json"),
        audit=get(draft / "audit.json"),
        design=get(draft / "design.json"),
        plan=get(draft / "plan.json") if (draft / "plan.json").exists() else {},
    )


def _branch_board(home: Path, branch: Row) -> Row | None:
    try:
        scan = record(home, branch["scan"])
        return geo.layout_geometry(parse_layout_board(scan / "before/board.epro2"))
    except (OSError, ValueError, KeyError):
        return None


def _compare_priorities(plan: Row, limit: int) -> list[Row]:
    from eda_agent.pcb_organizer import routing_analysis

    rows = [row for row in routing_analysis.priorities(plan) if row.get("rank") is not None]
    return sorted(rows, key=lambda row: row["rank"])[:limit]


def _priority_targets(
    scan: Path,
    board: Row,
    at: Row,
    data: Row,
    parts: dict[str, Row],
    permitted: set[str],
    fixed: set[str],
) -> list[str]:
    """按既有优先清单选取阻挡件作为候选移动对象；不移动受保护端点和固定件。"""
    from eda_agent.historical_assets.project_reader import read_layout_circuit
    from eda_agent.pcb_organizer import routing_analysis
    from eda_agent.pcb_organizer.board_channels import plan_board_channels, review_board_channels

    graph, _ = read_layout_circuit(scan / "before/board.epro2")
    route = plan_board_channels(board, graph, supply_declarations=data.get("supply_declarations"))
    report = review_board_channels(board, at, route)
    plan = {
        "feasible": True,
        "draft_poses": {d: list(v) for d, v in at.items()},
        "metrics": {"board_channels": report},
        "modules": _context_modules(scan, board),
    }
    rank = data.get("priority_rank", 1 if data.get("priority") is True else data.get("priority"))
    rows = [row for row in routing_analysis.priorities(plan) if row.get("rank") is not None]
    rows.sort(key=lambda row: row["rank"])
    selected = next((row for row in rows if row.get("rank") == rank), rows[0] if rows else None)
    if not selected:
        return []
    endpoints = selected.get("endpoints") or []
    protected = {str(point[0]) for point in endpoints if isinstance(point, (list, tuple)) and point}
    limit = int(data.get("blocker_limit", 3))
    candidates = []
    for blocker in (selected.get("resources") or {}).get("obstacles", []):
        if isinstance(blocker, (list, tuple)) and blocker:
            designator = str(blocker[0])
            if (
                designator in protected
                or designator in fixed
                or designator in candidates
                or designator not in permitted
                or designator in data.get("priority_protected", [])
                or parts.get(designator, {}).get("locked")
            ):
                continue
            candidates.append(designator)
            if len(candidates) >= limit:
                break
    return candidates


def _context_modules(scan: Path, board: Row) -> list[Row]:
    context = get(scan / "context.json") if (scan / "context.json").exists() else {}
    by_uid = {part["uid"]: part["des"] for part in board["components"]}
    modules = []
    for module in context.get("modules", []):
        uids = [uid for values in (module.get("sub_groups") or {}).values() for uid in values]
        members = sorted({by_uid[uid] for uid in uids if uid in by_uid})
        if members:
            modules.append(dict(module_id=module.get("module_id"), members=members))
    return modules


def _selected(
    data: Row,
    board: Row,
    scan: Path,
    parts: dict[str, Row],
) -> list[str]:
    targets = data.get("targets") or []
    group = [targets] if isinstance(targets, str) else list(targets)
    modules = data.get("module") or data.get("modules")
    if modules:
        wanted = {modules} if isinstance(modules, str) else set(modules)
        context = get(scan / "context.json") if (scan / "context.json").exists() else {}
        for module in context.get("modules", []):
            if module.get("module_id") in wanted or module.get("anchor_designator") in wanted:
                group.extend(
                    des
                    for des, part in parts.items()
                    if part.get("uid")
                    in {
                        uid
                        for values in (module.get("sub_groups") or {}).values()
                        for uid in values
                    }
                )
    region = data.get("region")
    if isinstance(region, dict):
        x, y = float(region["x_mil"]), float(region["y_mil"])
        radius = float(region["radius_mil"])
        if radius <= 0:
            raise ValueError("区域半径须为正数")
        group.extend(
            des
            for des, part in parts.items()
            if (part["x"] - x) ** 2 + (part["y"] - y) ** 2 <= radius**2
        )
    return list(dict.fromkeys(group))


def _pair_ends(board: Row, query: str) -> tuple[tuple[str, str], tuple[str, str]]:
    tokens = query.split(":")
    if len(tokens) != 2:
        raise ValueError("焊盘对格式须为 位号.脚号:位号.脚号")
    parts = {part["des"]: part for part in board["components"]}
    ends = []
    for token in tokens:
        des, pin = token.rsplit(".", 1)
        part = parts.get(des)
        pads = (
            [pad for pad in part["pads"] if str(pad.get("num")) == pin or str(pad.get("id")) == pin]
            if part
            else []
        )
        if len(pads) != 1:
            raise ValueError(f"焊盘对 {token} 不能唯一对应物理焊盘")
        ends.append((des, str(pads[0].get("id") or pads[0].get("num"))))
    return ends[0], ends[1]


def _routing_probes(board: Row, at: Row, data: Row) -> list[Row]:
    from eda_agent.pcb_organizer.routing_probe import PROBE_OPTIONS, probe

    raw = data.get("routing_probe") or {}
    if raw.get("enabled") is False or not data.get("pairs"):
        return []
    options = {key: value for key, value in raw.items() if key in PROBE_OPTIONS}
    options.setdefault(
        "rule_source", "user" if "width_mm" in options or "gap_mm" in options else "legacy_default"
    )
    parts = {part["des"]: part for part in board["components"]}
    results = []
    for query in data.get("pairs", []):
        start, end = _pair_ends(board, query)
        start_part = parts[start[0]]
        start_pad = next(
            pad for pad in start_part["pads"] if str(pad.get("id") or pad.get("num")) == start[1]
        )
        net = str(start_pad.get("net") or "")
        result = probe(board, at, start, end, net=net, **options)
        results.append({"query": query, **result})
    return results


def _routing_group(board: Row, at: Row, data: Row) -> Row | None:
    flag = data.get("routing_group")
    if flag is not True and not isinstance(flag, dict):
        return None
    raw = data.get("routing_probe") or {}
    if raw.get("enabled") is False or not data.get("pairs"):
        return None
    from eda_agent.pcb_organizer.routing_probe import PROBE_OPTIONS, probe_group

    options = {key: value for key, value in raw.items() if key in PROBE_OPTIONS}
    options.setdefault(
        "rule_source", "user" if "width_mm" in options or "gap_mm" in options else "legacy_default"
    )
    parts = {part["des"]: part for part in board["components"]}
    requests = []
    for query in data.get("pairs", []):
        start, end = _pair_ends(board, query)
        start_part = parts[start[0]]
        start_pad = next(
            pad for pad in start_part["pads"] if str(pad.get("id") or pad.get("num")) == start[1]
        )
        requests.append(
            {
                "key": query,
                "net": str(start_pad.get("net") or ""),
                "start": list(start),
                "end": list(end),
            }
        )
    limit = flag.get("order_limit") if isinstance(flag, dict) else None
    return probe_group(board, at, requests, order_limit=limit, **options)


def highlight(run: Path, board: Row, at: Row, nets: list[str], targets: set[str]) -> None:
    dots = []
    endpoints = []
    for p in board["components"]:
        d = p["des"]
        for q in p["pads"]:
            if (nets and q["net"] in nets) or (not nets and d in targets):
                x, y = point(p, str(q["num"]), at)
                dots.append((x, -y, f"{d}.{q['num']} {q['net']} {p['side']}"))
                endpoints.append(dict(des=d, pin=q["num"], net=q["net"], x=x, y=y, side=p["side"]))
    put(run / "endpoints.json", endpoints)
    if not dots:
        return
    xs, ys, _ = zip(*dots, strict=True)
    left, top = min(xs) - 80, min(ys) - 100
    width = max(xs) - left + 220
    height = max(ys) - top + 70
    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{left} {top} {width} {height}" width="1050">',
        f'<text x="{left + 10}" y="{top + 28}" font-size="13">草案 · 焊盘中心 · mil · {board["archive_sha256"][:12]}</text>',
    ]
    for x, y, label in dots:
        svg.append(
            f'<circle cx="{x}" cy="{y}" r="6" fill="#087c77"/><text x="{x + 10}" y="{y + 4}" font-size="11">{html.escape(label)}</text>'
        )
    (run / "pads.svg").write_text("".join(svg) + "</svg>", "utf8")


def _hotspots(report: Row) -> Row:
    return dict(
        cell_mil=report["cell_mil"],
        peak=round(report["peak_congestion"], 3),
        hotspots=[[r["gx"], r["gy"]] for r in report["hotspot_cells"]],
    )


def _trial_queries(pairs: list[Row]) -> list[str]:
    result = []
    for pair in pairs:
        if not isinstance(pair, dict) or not all(
            isinstance(pair.get(k), (list, tuple)) and len(pair[k]) == 2 for k in ("start", "end")
        ):
            raise ValueError("trial_route_pairs 每项须提供 start、end 两组位号和脚号")
        result.append(":".join(f"{pair[k][0]}.{pair[k][1]}" for k in ("start", "end")))
    return result


def _routing_advice(selection: Row, candidates: list[Row]) -> Row:
    """压缩现有同条件试探结果，不让列表顺序充当选稿依据。"""
    best = selection.get("recommended") or {}
    plan = selection.get("priority_plan") or {}
    probed = [row for row in candidates if row.get("probe_status") == "已试探"]
    baseline = selection["baseline"]["metrics"]
    checked = best or next((r for r in selection["candidates"] if r.get("label")), {})
    after = checked.get("metrics", {})
    before_trial = baseline.get("priority_trial") or {}
    after_trial = after.get("priority_trial") or {}
    impact = checked.get("branch_impact") or {}
    out: Row = dict(
        decision="KEEP_BASELINE",
        summary="未证实有优于基线的候选，保留原布局。",
        priority_pairs=plan.get("priority_pairs")
        or selection.get("same_condition_contract", {}).get("priority_pairs", []),
        comparison=dict(
            candidate=checked.get("label"),
            secondary_pairs_checked=len(checked.get("secondary_impact") or []),
            worst_order_placed=[
                baseline.get("group_worst_ok_count"),
                after.get("group_worst_ok_count"),
            ],
            priority_vias=[before_trial.get("vias"), after_trial.get("vias")],
            priority_vias_by_pair=[before_trial.get("by_pair"), after_trial.get("by_pair")],
            trial_pairs_checked=impact.get("pairs_checked", 0),
            trial_length_sum_mm=[
                before_trial.get("length_sum_mm"),
                after_trial.get("length_sum_mm"),
            ],
            trial_via_sum=[before_trial.get("via_sum"), after_trial.get("via_sum")],
            worst_trial_branch=next(iter(impact.get("regressions", [])), None),
            trial_status=[before_trial.get("status"), after_trial.get("status")],
            missing_trial_pairs=sorted(
                set(before_trial.get("missing", []) + after_trial.get("missing", []))
            ),
            trial_hotspots=[before_trial.get("hotspots"), after_trial.get("hotspots")],
            congestion_peak=[(m.get("congestion") or {}).get("peak") for m in (baseline, after)],
            blockers=checked.get("added_blockers", [])[:4],
            costs=checked.get("degradations", [])[:4],
        ),
        next_check=(
            "按逐脚实接核定动力与回流端点，补齐 trial_route_pairs 做同条件双层试算。未测换层记未知。"
            if before_trial.get("vias") is None or after_trial.get("vias") is None
            else "核对逐对换层、拥堵和旁路。局部缩短不能推断整网改善，多端网另查分支。试算未写铜。"
        ),
        deferred_count=plan.get("deferred_count", 0),
        tested=len(probed),
        trial_only=True,
    )
    if not probed:
        out.update(
            decision="NO_FEASIBLE_PROBE", summary="没有通过硬约束且完成试探的移动稿，保留原布局。"
        )
    elif (
        not best
        or baseline["uncertain"]
        or after.get("uncertain")
        or not any(row["label"] == best["label"] for row in probed)
    ):
        if (
            any(row["metrics"]["uncertain"] for row in selection["candidates"])
            or (selection["baseline"]["metrics"]["uncertain"])
        ):
            out.update(
                decision="INCONCLUSIVE",
                summary="试探缺证、超时或联合拥堵，未证实改善，保留原布局。",
            )
    else:
        costs = best["degradations"]
        out.update(
            decision="REVIEW_TRADEOFF" if costs else "DRAFT_CANDIDATE",
            candidate=best["label"],
            summary=best["decision_explanation"],
            costs=costs,
        )
        if not costs:
            out["poses"] = best["poses"]
    return out


def explore(home: Path, run: Path, action: str, data: Row) -> Row:
    if action == "compare":
        a, b = (branch(home, data[k], allow_consumed=True) for k in ("left", "right"))
        plan_a, plan_b = a.get("plan") or {}, b.get("plan") or {}
        if (
            not plan_a
            or not plan_b
            or plan_a.get("archive_sha256") != plan_b.get("archive_sha256")
            or plan_a.get("pcb_doc_uuid") != plan_b.get("pcb_doc_uuid")
            or a["audit"].get("revision") != b["audit"].get("revision")
        ):
            raise ValueError("不可跨工程、主板或板卡版本比较")
        geometry_a = a["audit"].get("geometry") or {}
        geometry_b = b["audit"].get("geometry") or {}
        from eda_agent.pcb_organizer import routing_analysis

        routing_result = routing_analysis.compare(
            plan_a.get("metrics") or {},
            plan_b.get("metrics") or {},
            before_all_nets=set(geometry_a.get("hpwl_by_net_mil", {})),
            after_all_nets=set(geometry_b.get("hpwl_by_net_mil", {})),
            before_plan=plan_a,
            after_plan=plan_b,
        )
        probe_options = dict(data.get("routing_probe") or {})
        if probe_options.get("enabled") is not False and routing_result.get("status") == "COMPLETE":
            limit = int(probe_options.get("limit", 3))
            budget = int(probe_options.get("budget", 20000))
            probes: dict[str, Row] = {}
            for label, side, plan_side in (("before", a, plan_a), ("after", b, plan_b)):
                board_side = _branch_board(home, side)
                if board_side is None:
                    probes[label] = {
                        "status": "NOT_AVAILABLE",
                        "reason": "缺少同次扫描归档，不能运行局部探针",
                    }
                    continue
                top = _compare_priorities(plan_side, limit)
                results = routing_analysis.probe_priorities(
                    board_side,
                    side["poses"],
                    top,
                    limit=limit,
                    budget=budget,
                    options=probe_options,
                )
                path = run / f"routing-probes-{label}.json"
                put(path, results)
                probes[label] = {
                    "status": "PROBED",
                    "items": routing_analysis.probe_summary(results),
                    "evidence": str(path),
                }
            routing_result["probes"] = probes
            routing_result["detour"] = {
                "status": "PROBED",
                "basis": "固定端点高位连接在两侧分别试探",
                "note": "单网试算，不代表多网同时通过",
                "before": probes.get("before"),
                "after": probes.get("after"),
            }
            before_items = {
                item["query"]: item
                for item in probes.get("before", {}).get("items", [])
                if item.get("query")
            }
            after_items = {
                item["query"]: item
                for item in probes.get("after", {}).get("items", [])
                if item.get("query")
            }
            for key in ("added", "removed", "worsened", "improved", "unknown", "topology_changed"):
                for row in routing_result["fixed_endpoints"].get(key, []):
                    query = ":".join(row.get("pins", []))
                    if query in before_items or query in after_items:
                        row["detour"] = {
                            "before": before_items.get(query),
                            "after": after_items.get(query),
                        }
        else:
            routing_result["probes"] = {
                "status": "NOT_RUN",
                "reason": "比较不完整或路由探针被关闭",
            }
        capacity_options = dict(data.get("routing_capacity") or {})
        if capacity_options.get("enabled", True) is not False:
            from eda_agent.pcb_organizer import routing_capacity

            capacity = {}
            for label, side, plan_side in (("before", a, plan_a), ("after", b, plan_b)):
                board_side = _branch_board(home, side)
                if board_side is None:
                    capacity[label] = {
                        "status": "NOT_AVAILABLE",
                        "reason": "缺少同次扫描归档，不能重建切面容量",
                    }
                    continue
                try:
                    result = routing_capacity.analyze(
                        board_side,
                        side["poses"],
                        plan_side,
                        limit=int(capacity_options.get("limit", 6)),
                        order_probe=bool(capacity_options.get("probe_order", True)),
                        order_limit=int(capacity_options.get("order_limit", 2)),
                        order_budget=int(capacity_options.get("order_budget", 10000)),
                        order_time_s=float(capacity_options.get("order_time_s", 1.0)),
                    )
                except Exception as exc:
                    capacity[label] = {"status": "UNKNOWN", "reason": str(exc)}
                    continue
                path = run / f"routing-capacity-{label}.json"
                put(path, result)
                capacity[label] = routing_capacity.brief(result)
                capacity[label]["evidence"] = str(path)
            routing_result["capacity"] = capacity
        else:
            routing_result["capacity"] = {"status": "NOT_RUN"}
        return dict(
            run=run.name,
            changed={d: [v, b["poses"][d]] for d, v in a["poses"].items() if v != b["poses"][d]},
            findings=changes(a["audit"], b["audit"]),
            metrics=[
                {
                    k: (a if x is a else b)["audit"]["geometry"].get(k)
                    for k in ("hpwl_mil", "signal_crossings", "hard_passed", "min_clearance_mil")
                }
                for x in (a, b)
            ],
            routing=routing_result,
        )
    prev = branch(home, data["base"]) if data.get("base") else {}
    if action == "undo":
        if not prev:
            raise ValueError("请指定要撤销的草案")
        if prev["parent"]:
            branch(home, prev["parent"])
        return dict(run=run.name, base=prev["parent"], scan=prev["scan"], redo=data["base"])
    scan = record(home, prev.get("scan") or data["scan"])
    if not (scan / "disk.json").exists():
        raise ValueError("需要客户端实读的工作副本")
    source = Path(get(scan / "result.json")["source"])
    if projects.folder_files(source.parent) != get(scan / "disk.json"):
        raise ValueError("工程发生变化")
    from .historical_source import read_layout_board

    source_board = read_layout_board(scan / "before/board.epro2", include_3d=True)
    board = geo.layout_geometry(source_board)
    if board["archive_sha256"] != get(scan / "audit.json")["revision"]:
        raise ValueError("归档已变化，不能继续使用旧草案")
    at = prev.get("poses") or poses(board)
    parts = {p["des"]: p for p in board["components"]}
    group = _selected(data, board, scan, parts)
    fixed = set(prev.get("design", {}).get("fixed", [])) | set(data.get("fixed", []))
    reserved_zones = list(prev.get("design", {}).get("reserved_zones", []))
    if data.get("reserved_zones"):
        by_zid = {str(z.get("id") or z.get("name") or i): z for i, z in enumerate(reserved_zones)}
        for j, z in enumerate(data["reserved_zones"]):
            by_zid[str(z.get("id") or z.get("name") or f"new_{j}")] = z
        reserved_zones = list(by_zid.values())

    if data.get("relocate_for_zones") and reserved_zones:
        from eda_agent.pcb_organizer.reserved_zones import (
            render_zones_overlay_svg,
            suggest_minimal_relocation,
        )

        reloc = suggest_minimal_relocation(
            board,
            at,
            reserved_zones,
            fixed_designators=fixed | {d for d, p in parts.items() if p.get("locked")},
        )
        overlay = render_zones_overlay_svg(
            board,
            at,
            reloc.get("poses") or at,
            reloc["report"],
            run / "zones-overlay.svg",
        )
        reloc["zones_overlay_svg"] = overlay
        put(run / "zone-relocation.json", reloc)
        if reloc["status"] == "FIXED_CONFLICT_NEEDS_DECISION":
            return dict(run=run.name, **reloc)
        if data.get("apply_to_draft") and reloc.get("relocated"):
            reloc_poses = {d: info["after"] for d, info in reloc["relocated"].items()}
            if prev:
                return design(
                    home,
                    run,
                    dict(
                        base=data["base"],
                        poses=reloc_poses,
                        fixed=sorted(fixed),
                        reserved_zones=reserved_zones,
                    ),
                )
            return design(
                home,
                run,
                dict(
                    scan=scan.name,
                    poses=reloc_poses,
                    fixed=sorted(fixed),
                    reserved_zones=reserved_zones,
                    pairs=data.get("pairs", []),
                ),
            )
        return dict(run=run.name, **reloc)
    permitted = set(get(scan / "request.json")["arguments"].get("targets") or parts.keys())
    if data.get("priority"):
        group = list(
            dict.fromkeys(
                [*group, *_priority_targets(scan, board, at, data, parts, permitted, fixed)]
            )
        )
    if not group:
        if action == "explore" and data.get("measure_only") and data.get("pairs"):
            highlight(run, board, at, data.get("nets", []), set())
            payload = dict(
                run=run.name,
                endpoints=get(run / "endpoints.json"),
                measurements=measures(board, at, data.get("pairs", [])),
                routing_probes=_routing_probes(board, at, data),
                status="仅测量，不改坐标、不生成草案",
            )
            if data.get("routing_group"):
                payload["routing_group"] = _routing_group(board, at, data)
            return payload
        raise ValueError("未指定可移动件或试图移动固定件")
    if (
        set(group) - permitted
        or (prev and set(group) - set(prev["design"]["members"]))
        or set(group) - parts.keys()
        or fixed & set(group)
        or any(parts[d]["locked"] for d in group)
    ):
        raise ValueError("未指定可移动件或试图移动固定件")
    x, y, _ = at[group[0]]
    angle = data.get("rotate", 0)
    dx, dy = data.get("translate", [0, 0])
    align = data.get("align")
    if angle % 90 or align not in (None, "x", "y"):
        raise ValueError("仅支持直角旋转和 x 或 y 对齐")
    moved = {}
    for d in group:
        u, v, rotation = at[d]
        rx, ry = geo.rot_pt(u - x, v - y, angle)
        moved[d] = [
            x + dx + (0 if align == "x" else rx),
            y + dy + (0 if align == "y" else ry),
            (rotation + angle) % 360,
        ]
    if array := data.get("array"):
        columns = int(array.get("columns", len(group)))
        step_x = float(array.get("dx_mil", 0))
        step_y = float(array.get("dy_mil", 0))
        if columns < 1 or (step_x == 0 and step_y == 0):
            raise ValueError("阵列需要正数列数和至少一个非零步进")
        origin_x, origin_y = moved[group[0]][0], moved[group[0]][1]
        for index, des in enumerate(group):
            column, row = index % columns, index // columns
            moved[des] = [
                origin_x + column * step_x,
                origin_y + row * step_y,
                moved[des][2],
            ]
    search = data.get("search") or {}
    step = search.get("step_mil", data.get("search_mil"))
    if data.get("measure_only"):
        selected = set(group)
        for pair in data.get("pairs", []):
            selected.update(endpoint.rsplit(".", 1)[0] for endpoint in pair.split(":"))
        highlight(run, board, at, data.get("nets", []), selected)
        payload = dict(
            run=run.name,
            endpoints=get(run / "endpoints.json"),
            measurements=measures(board, at, data.get("pairs", [])),
            routing_probes=_routing_probes(board, at, data),
            status="仅测量，不改坐标、不生成草案",
        )
        if data.get("routing_group"):
            payload["routing_group"] = _routing_group(board, at, data)
        return payload
    # 明确要求搜索或成组试探时，即使省略步长也不能退回到直接生成草案。
    trial_queries = _trial_queries(data.get("trial_route_pairs") or [])
    search_requested = bool(
        search
        or data.get("search_sort")
        or data.get("priority")
        or data.get("priority_pairs")
        or data.get("routing_select")
        or trial_queries
    )
    assumed_step = search_requested and "step_mil" not in search and "search_mil" not in data
    if assumed_step:
        step = 10
    if search_requested or "search_mil" in data:
        columns = int(search.get("columns") or data.get("search_columns") or 5)
        rows = int(search.get("rows") or data.get("search_rows") or 5)
        if (
            step is None
            or type(step) not in (int, float)
            or step <= 0
            or not 1 <= columns <= 41
            or not 1 <= rows <= 41
            or columns % 2 != 1
            or rows % 2 != 1
        ):
            raise ValueError("搜索步长须为正数，行列须为 1–41 的奇数")
        from eda_agent.pcb_organizer import routing_analysis, routing_review

        wants_routes = (
            data.get("priority")
            or data.get("priority_pairs")
            or data.get("routing_select")
            or trial_queries
        )
        default_sort = "routing" if wants_routes else "hpwl"
        sort = str(search.get("sort", data.get("search_sort", default_sort)))
        select_routes = sort == "routing" or bool(data.get("routing_select"))
        if select_routes and (
            not data.get("routing", True)
            or (data.get("routing_probe") or {}).get("enabled") is False
        ):
            raise ValueError("按可布线性选稿须开启通道规划和成组试探")
        if sort not in ("hpwl", "clearance", "conflicts", "routing"):
            raise ValueError("排序只支持 hpwl、clearance、conflicts 或 routing")
        rotations = [int(r) % 360 for r in (search.get("rotations") or [0])]
        if any(r % 90 != 0 for r in rotations):
            raise ValueError("搜索旋转角须为 90° 整数倍")
        rotations = list(dict.fromkeys(rotations))
        route_plan = None
        route_error = None
        modules: list[Row] = []
        power_nets: set[str] = set()
        priority: Row = {}
        if data.get("routing", True):
            try:
                from eda_agent.historical_assets.project_reader import read_layout_circuit
                from eda_agent.pcb_organizer.board_channels import (
                    plan_board_channels,
                    review_board_channels,
                )

                graph, _ = read_layout_circuit(scan / "before/board.epro2")
                options = data.get("routing_probe") or {}
                route_plan = plan_board_channels(
                    board,
                    graph,
                    supply_declarations=data.get("supply_declarations"),
                    width_mm=float(options.get("width_mm", 0.4)),
                    gap_mm=float(options.get("gap_mm", 0.15)),
                )
                modules = _context_modules(scan, board)
                power_nets = {str(r.get("net")) for r in route_plan.rails if r.get("net")}
                if select_routes:
                    from eda_agent.pcb_organizer.routing_selector import projection_paths

                    inherited = prev.get("design", {}).get("references") or {}
                    priority = routing_review.priority_plan(
                        board,
                        at,
                        graph,
                        review_board_channels(board, at, route_plan),
                        modules,
                        set(group),
                        explicit=list(
                            data.get("priority_pairs") or trial_queries or data.get("pairs") or []
                        ),
                        secondary=list(data.get("secondary_pairs") or []),
                        limit=int(search.get("pair_limit", 3)),
                        records=inherited.get("records"),
                    )
                    if not priority["priority_pairs"]:
                        raise ValueError("本次局部未找到可唯一定位的连接，请补充同网焊盘对")
                    projected_paths = projection_paths(
                        board, priority["priority_pairs"], route_plan.width_mm, route_plan.gap_mm
                    )
            except Exception as exc:
                if select_routes:
                    raise ValueError(f"无法按可布线性选稿：{exc}") from exc
                route_error = str(exc)
        candidates: list[Row] = []
        congestion_by_label: dict[str, Row] = {}
        for rot_delta in rotations:
            for i in range(-(columns // 2), columns // 2 + 1):
                for j in range(-(rows // 2), rows // 2 + 1):
                    trial = {
                        d: [u + i * step, v + j * step, (a + rot_delta) % 360]
                        for d, (u, v, a) in moved.items()
                    }
                    loc = {**at, **trial}
                    moved_board = dict(
                        board,
                        components=[
                            dict(p, x=loc[d][0], y=loc[d][1], ang=loc[d][2])
                            for d, p in parts.items()
                        ],
                    )
                    report = geo.audit_physical_layout(
                        moved_board, metadata_only=True, parallel_advisory=True
                    )
                    target_set = set(moved.keys())
                    if len(target_set) < len(parts):
                        # 局部增量探索时，只按涉及本次移动目标件的硬冲突淘汰，不被尚未入框的其余整板器件误淘汰
                        conflicts = []
                        t_oob = [d for d in report.get("oob_components", []) if d in target_set]
                        if t_oob:
                            conflicts.append(f"目标件超出板框：{', '.join(t_oob[:6])}")

                        def _hits_target(item: object, targets: set[str] = target_set) -> bool:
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
                            return bool(vals & targets)

                        if any(_hits_target(x) for x in report.get("body_overlaps", [])):
                            conflicts.append("目标件封装本体重叠")
                        if any(_hits_target(x) for x in report.get("cross_side_th_details", [])):
                            conflicts.append("目标件跨面通孔干涉")
                        if any(_hits_target(x) for x in report.get("pad_overlaps", [])):
                            conflicts.append("目标件焊盘重叠或净距不足")
                        if any(_hits_target(x) for x in report.get("pad_body_overlaps", [])):
                            conflicts.append("目标件焊盘压覆本体或净距不足")
                    else:
                        conflicts = list(report["hard_failure_reasons"])
                    if reserved_zones:
                        from eda_agent.pcb_organizer.reserved_zones import check_reserved_zones

                        z_chk = check_reserved_zones(
                            board, loc, reserved_zones, fixed_designators=fixed
                        )
                        if not z_chk["passed"]:
                            conflicts.append("侵犯预留区域")
                    routing: Row | None = None
                    projected: Row = {}
                    if route_plan is not None:
                        try:
                            from eda_agent.pcb_organizer.congestion_compact import (
                                estimate_routing_congestion,
                            )

                            route_report = review_board_channels(moved_board, loc, route_plan)
                            if priority:
                                projected = routing_review.projection(board, loc, projected_paths)
                            congestion = estimate_routing_congestion(
                                moved_board, loc, power_nets=power_nets
                            )
                            if select_routes:
                                congestion_by_label[f"r{rot_delta}_dx{i}_dy{j}"] = _hotspots(
                                    congestion
                                )
                            candidate_plan = {
                                "feasible": True,
                                "draft_poses": {d: list(v) for d, v in loc.items()},
                                "metrics": {
                                    "board_channels": route_report,
                                    "congestion": congestion,
                                    "channel_plan": route_plan.brief(compact=True),
                                },
                                "modules": modules,
                            }
                            routing = routing_analysis.compact(
                                candidate_plan,
                                board=moved_board,
                                pose_state=routing_analysis.pose_state(moved, loc),
                                evidence={"candidate": True},
                            )
                        except Exception as exc:
                            routing = {"status": "UNKNOWN", "reason": str(exc)}
                    elif route_error:
                        routing = {"status": "UNKNOWN", "reason": route_error}
                    candidates.append(
                        dict(
                            label=f"r{rot_delta}_dx{i}_dy{j}",
                            poses=trial,
                            hpwl_mil=geo.compute_generic_hpwl(board, loc)[0],
                            conflicts=conflicts,
                            clearance_mil=report["global_min_physical_clearance_mil"],
                            priority_projection=projected,
                            silk_defects=report["silkscreen_defects"],
                            measurements=measures(board, loc, data.get("pairs", [])),
                            routing=(
                                routing_analysis.brief_routing(routing) if routing else routing
                            ),
                        )
                    )
        routing_selection: Row | None = None
        if select_routes:
            priority_pairs = priority["priority_pairs"]
            from eda_agent.pcb_organizer.routing_selector import evaluate_routing_candidates

            # 先按冻结的同一批优先连接比较投影，避免最短飞线把转向让路的候选挤出试探。
            limit = int(search.get("probe_limit", 6))
            if limit < 1:
                raise ValueError("试探候选数须为正数")
            feasible_cands = [
                c
                for c in candidates
                if not c["conflicts"] and any(list(at[d]) != v for d, v in c["poses"].items())
            ]

            def projection_key(row: Row) -> tuple[Any, ...]:
                projected = row["priority_projection"]
                return (
                    not bool(projected),
                    projected.get("risks", 0),
                    len(projected.get("blockers", [])),
                    len(projected.get("conflicts", [])),
                    row["silk_defects"],
                    projected.get("span_mm", 0),
                    row["hpwl_mil"],
                )

            feasible_cands.sort(key=projection_key)
            directions: dict[str, Row] = {}
            for c in feasible_cands:
                directions.setdefault(c["label"].split("_")[0], c)
            selected_labels = {r["label"] for r in directions.values()}
            shortlist = [
                *directions.values(),
                *(c for c in feasible_cands if c["label"] not in selected_labels),
            ][:limit]
            rejected_cands = [c for c in candidates if c["conflicts"]][:10]
            from eda_agent.pcb_organizer.congestion_compact import estimate_routing_congestion

            base_congestion = next(
                (
                    congestion_by_label[c["label"]]
                    for c in candidates
                    if c["label"] in congestion_by_label
                    and all(list(at[d]) == v for d, v in c["poses"].items())
                ),
                None,
            )
            if not base_congestion and congestion_by_label:
                base_congestion = _hotspots(
                    estimate_routing_congestion(board, at, power_nets=power_nets)
                )
            routing_selection = evaluate_routing_candidates(
                board,
                at,
                [
                    dict(c, congestion=congestion_by_label.get(c["label"]))
                    for c in shortlist + rejected_cands
                ],
                priority_pairs=priority_pairs,
                secondary_pairs=priority["secondary_pairs"],
                priority_plan=priority,
                raw_board=source_board,
                mechanical_limits=data.get("mechanical_limits")
                or prev.get("design", {}).get("mechanical_limits"),
                fixed=fixed,
                reserved_zones=reserved_zones,
                probe_options=data.get("routing_probe"),
                base_congestion=base_congestion,
                trial_route_pairs=data.get("trial_route_pairs"),
                trial_res_mil=float(data.get("trial_res_mil", 5.0)),
                svg_dir=run,
            )
            rejected = {
                r["label"]: r["eliminated_reasons"] for r in routing_selection["eliminated"]
            }
            evaluated = {r["label"] for r in routing_selection["candidates"]}
            for c in candidates:
                if c["label"] in rejected:
                    c["conflicts"] = list(dict.fromkeys(c["conflicts"] + rejected[c["label"]]))
                c["probe_status"] = (
                    "已淘汰"
                    if c["conflicts"]
                    else "已试探"
                    if c["label"] in evaluated
                    else "基线"
                    if all(list(at[d]) == v for d, v in c["poses"].items())
                    else "未试探"
                )
            put(run / "routing-selection.json", routing_selection)
        if sort == "hpwl":
            candidates.sort(key=lambda row: (bool(row["conflicts"]), row["hpwl_mil"]))
        elif sort == "clearance":
            candidates.sort(key=lambda row: (bool(row["conflicts"]), -row["clearance_mil"]))
        elif sort == "conflicts":
            candidates.sort(key=lambda row: len(row["conflicts"]))
        else:
            # routing 排序：无硬冲突优先，再按可布线性改善顺序
            order_map = (
                {c["label"]: idx for idx, c in enumerate(routing_selection["candidates"])}
                if routing_selection
                else {}
            )
            recommended = (routing_selection or {}).get("recommended")
            keep_baseline = not recommended or bool(recommended["degradations"])
            candidates.sort(
                key=lambda row: (
                    bool(row["conflicts"]),
                    keep_baseline and row.get("probe_status") != "基线",
                    order_map.get(row["label"], 9999),
                    row["hpwl_mil"],
                )
            )
        search_out: Row = dict(run=run.name)
        if routing_selection is not None:
            search_out["routing_advice"] = _routing_advice(routing_selection, candidates)
        search_out.update(
            candidates=candidates,
            search=dict(
                step_mil=step,
                step_source="默认搜索网格，不是手册要求或布线规则" if assumed_step else "请求指定",
                columns=columns,
                rows=rows,
                rotations=rotations,
                sort=sort,
                sort_note="排序仅用于浏览候选；routing 模式按同条件成组试探与硬约束淘汰结果排序，不以单一分数掩盖硬问题",
            ),
            status="仅候选，选择后须重新生成草案",
        )
        if routing_selection is not None:
            search_out["routing_selection"] = routing_selection
        return search_out
    selected = set(group)
    for pair in data.get("pairs", prev.get("design", {}).get("pairs", [])):
        selected.update(endpoint.rsplit(".", 1)[0] for endpoint in pair.split(":"))
    highlight(run, board, {**at, **moved}, data.get("nets", []), selected)
    if prev:
        return design(home, run, dict(base=data["base"], poses=moved, fixed=sorted(fixed)))
    return design(
        home,
        run,
        dict(
            scan=scan.name,
            poses=moved,
            fixed=sorted(fixed),
            pairs=data.get("pairs", []),
            **{
                k: data[k]
                for k in ("checks", "critical", "closer", "parameter_examples", "judgments")
                if k in data
            },
        ),
    )
