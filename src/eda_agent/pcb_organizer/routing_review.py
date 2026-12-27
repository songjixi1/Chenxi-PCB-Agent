"""按同一实读基线安排局部出线、回流和手册测距。候选之间不改配对或切换归属。"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import contracts as c
from eda_agent.module_engine.manual_review import layout_manual_notes, review_manuals
from eda_agent.module_engine.manual_sources import load_manuals

from . import generic_board as geo
from .board_channels import _BRIDGE_OUT, _PHASE, _REF, _SUPPLY, _SWITCH
from .channel_geometry import review_geometry
from .electrical_layout_audit import audit_electrical_layout
from .mechanical_3d import MechanicalLimits, review_mechanical_3d
from .power_paths import Path

Row = dict[str, Any]


def _manual_support(
    graph: c.UnifiedCircuitGraph, board: Row, at: Row, report: Row, records: list[Row]
) -> list[Row]:
    review, _ = review_manuals(graph, board, load_manuals(entries=records), include_links=True)
    parts = {p["des"]: p for p in board["components"]}
    for item in review["instances"]:
        # 自定义位号不提供器件类型，补查容量单位、元数据和跨网双焊盘。
        if item["kind"] == "other" and geo._is_two_pin_capacitor(dict(parts[item["des"]], des="")):
            item["kind"] = "cap"
    notes = layout_manual_notes(review, report, board, at)
    result = []
    for ref in notes["layout_checks"]:
        des = ref["des"]
        entry = {
            key: ref[key]
            for key in (
                "des",
                "document",
                "revision",
                "url",
                "location",
                "finding",
                "binding",
                "max_distance_mm",
                "pins",
            )
        }
        pairs: list[str] = []
        proximity = ref.get("proximity") or {}
        if candidates := proximity.get("candidates"):
            best = candidates[0]
            pairs = [f"{des}.{x['pin']}:{best['des']}.{x['pad']}" for x in best["distances"]]
            entry["association"] = "同面、同网、同一外围件，两端最远中心距最小的候选，需核实归属"
        elif ref["binding"] == "MATCHED" and not ref.get("near_kind"):
            # 定性旁路要求也跟踪两端，但不推断毫米阈值，不把跨输出电容当成对地旁路。
            anchors = ref["pins"]
            power = [n for n, label in anchors.items() if _SUPPLY.fullmatch(label.upper())]
            returns = [n for n, label in anchors.items() if _REF.fullmatch(label.upper())]
            if len(power) == len(returns) == 1:
                nets = {str(p["num"]): p["net"] for p in parts[des]["pads"]}
                trial = []
                for other in review["instances"]:
                    peer = other["des"]
                    if other["kind"] != "cap" or other["binding"] == "CONFLICT":
                        continue
                    if parts[des]["side"] != parts[peer]["side"]:
                        continue
                    pins = {p["net"]: p["num"] for p in parts[peer]["pads"]}
                    selected = power + returns
                    if len(pins) != 2 or set(pins) != {nets.get(n) for n in selected}:
                        continue
                    queries = [f"{des}.{n}:{peer}.{pins[nets[n]]}" for n in selected]
                    distances = geo.measure_pad_distances(board, at, queries)
                    trial.append(
                        (
                            distances[0]["center_distance_mm"],
                            max(x["center_distance_mm"] for x in distances),
                            queries,
                        )
                    )
                if trial:
                    closest = min(trial)[2]
                    loop = min(trial, key=lambda x: x[1])[2]
                    pairs = list(dict.fromkeys(closest + loop))
                    entry["association"] = (
                        "按电源脚和双端最远距离分别保留最近的同面电容，容量和归属待核"
                    )
        result.append(dict(entry, pairs=pairs))
    return result


def priority_plan(
    board: Row,
    at: Row,
    graph: c.UnifiedCircuitGraph,
    report: Row,
    modules: list[Row],
    targets: set[str],
    *,
    explicit: list[str],
    secondary: list[str],
    limit: int = 3,
    records: list[Row] | None = None,
) -> Row:
    """先确定局部任务，再展开候选。仅在实接焊盘唯一时自动派生试探。"""
    if limit < 1:
        raise ValueError("自动优先连接数量须为正数")
    manuals = _manual_support(graph, board, at, report, records or [])
    scope = targets.copy()
    for module in modules:
        if targets.intersection(module["members"]):
            scope.update(module["members"])
    for ref in manuals:
        if any(q.rsplit(":", 1)[1].rsplit(".", 1)[0] in targets for q in ref["pairs"]):
            scope.add(ref["des"])
    for link in report.get("paths", []):
        if link["kind"] == "critical" and link["end"][0] in targets:
            scope.add(link["start"][0])
    parts = {p["des"]: p for p in board["components"]}
    ports = {d for d, p in parts.items() if geo._is_connector_component(dict(p, des=""))}
    nets: dict[str, list[str]] = defaultdict(list)
    pins: dict[str, list[str]] = defaultdict(list)
    for d, p in parts.items():
        for pad in p["pads"]:
            if pad.get("net") and pad.get("num") is not None:
                pin = f"{d}.{pad['num']}"
                nets[pad["net"]].append(pin)
                pins[pin].append(pad["net"])
    paths: list[Row] = []
    represented: set[str] = set()
    for row in report.get("paths", []):
        a, b = row["pins"]
        if pins[a] != [row["net"]] or pins[b] != [row["net"]]:
            continue
        represented.add(row["net"])
        endpoints = {row["start"][0], row["end"][0]}
        blockers = {x[0] for x in row.get("obstacles", [])}
        basis = str(row.get("basis") or "").upper()
        if row["kind"] == "critical":
            # 桥臂负载与相位续流优先，跨输出滤波和取样保留为受损检查。
            power = (_BRIDGE_OUT.fullmatch(basis) and endpoints & ports) or (
                _PHASE.fullmatch(basis) and row.get("local_return_pairs")
            )
            tier = 0 if power else 1 if _SWITCH.fullmatch(basis) else 2
        else:
            tier = 3 if row["tier"] == "critical_local_loop" else 4
        paths.append(
            dict(
                query=f"{a}:{b}",
                basis=row["basis"],
                net=row["net"],
                tier=tier,
                pin_evidence=row["pin_evidence"],
                blockers=sorted(blockers),
                conflicts=row.get("conflicts", []),
                status=row["status"],
                endpoints=sorted(endpoints),
                related=bool(scope & endpoints or targets & blockers),
                direct=bool(targets & (endpoints | blockers)),
            )
        )
    for ref in manuals:
        for query in ref["pairs"]:
            a, b = query.split(":")
            endpoints = {a.rsplit(".", 1)[0], b.rsplit(".", 1)[0]}
            if len(pins[a]) != 1 or pins[a] != pins[b]:
                continue
            if any(set(row["query"].split(":")) == {a, b} for row in paths):
                continue
            represented.add(pins[a][0])
            paths.append(
                dict(
                    query=query,
                    basis=ref["location"],
                    net=pins[a][0],
                    tier=0 if b.rsplit(".", 1)[0] in targets else 1,
                    pin_evidence=ref["binding"],
                    blockers=[],
                    conflicts=[],
                    status="UNKNOWN",
                    endpoints=sorted(endpoints),
                    related=bool(scope & endpoints),
                    direct=bool(targets & endpoints),
                )
            )
    # 未纳入电源清单的双端连接可作为几何试探，但不自动认定其功能或电气等级。
    for net, ends in sorted(nets.items()):
        if net in represented or len(ends) != 2 or any(len(pins[e]) != 1 for e in ends):
            continue
        endpoints = {e.rsplit(".", 1)[0] for e in ends}
        if len(endpoints) != 2:
            continue
        paths.append(
            dict(
                query=":".join(ends),
                basis="双端同网，功能待核",
                net=net,
                tier=5,
                pin_evidence="PCB_ONLY",
                blockers=[],
                conflicts=[],
                status="UNKNOWN",
                endpoints=sorted(endpoints),
                related=bool(scope & endpoints),
                direct=bool(targets & endpoints),
            )
        )
    paths.sort(
        key=lambda r: (
            r["tier"] if r["tier"] <= 2 else (3 if set(r["endpoints"]) & targets else 4),
            not r["direct"],
            r["tier"],
            r["status"] != "RISK",
            -len(r["blockers"]),
            r["query"],
        )
    )
    local = [r for r in paths if r["related"]]
    primary = list(explicit)
    if not primary:
        # 同网分支会共享铜，先选不同网看竞争，再补同网支路。
        first: dict[str, str] = {}
        for row in local:
            first.setdefault(row["net"], row["query"])
        primary = list(dict.fromkeys([*first.values(), *(r["query"] for r in local)]))[:limit]
    affected = scope | {e.rsplit(".", 1)[0] for q in primary for e in q.split(":")}
    relevant = [r for r in manuals if r["des"] in affected]
    extras = [q for r in relevant for q in r["pairs"]]
    extras.extend(r["query"] for r in local if r["tier"] <= 2)
    # 手册指定的旁路即使也参与出线试算，仍要单列两端测距代价。
    focus = list(dict.fromkeys(secondary + extras))
    overview = []
    for module in modules:
        rows = [r for r in paths if set(r["endpoints"]) & set(module["members"])]
        overview.append(
            dict(
                module_id=module["module_id"],
                count=len(rows),
                priority=rows[:3],
                probed=[r["query"] for r in rows if r["query"] in primary],
            )
        )
    return dict(
        source="显式焊盘对" if explicit else "本次目标及其模块的实接通道",
        modules=overview,
        priority_pairs=primary,
        secondary_pairs=focus,
        manuals=relevant,
        selected_paths=[r for r in paths if r["query"] in primary],
        deferred_count=sum(r["query"] not in primary for r in local),
        scope="仅所列端点做共享通道试算。其余局部关键连接跟踪距离，缺工况或引脚证据时只作几何比较。",
    )


def projection(board: Row, at: Row, paths: tuple[Path, ...]) -> Row:
    """低成本直连投影只用于筛选，包含未纳入供电树的同网焊盘对。"""
    report = review_geometry(board, at, paths)
    rows = list(report.values())
    return dict(
        checked=len(rows),
        risks=sum(r["status"] != "CLEAR" for r in rows),
        blockers=sorted({b[0] for r in rows for b in r.get("obstacles", [])}),
        conflicts=sorted({c for r in rows for c in r.get("conflicts", [])}),
        span_mm=round(sum(r.get("span_mm") or 0 for r in rows), 3),
    )


def _silk_issues(report: Row) -> list[str]:
    issues = [f"丝印越界 {d}" for d in report["oob_items"]]
    issues.extend(f"位号倒置 {r['designator']}" for r in report["inverted_items"])
    issues.extend(f"位号重叠 {r['a']} / {r['b']}" for r in report["silk_overlaps"])
    issues.extend(f"压窗风险 {r['designator']} / {r['pad']}" for r in report["pad_overlaps"])
    issues.extend(
        f"位号遮挡 {r['designator']} / {r['occluded_by']}" for r in report["body_occluded"]
    )
    return sorted(issues)


def placement_review(
    board: Row,
    at: Row,
    *,
    raw_board: Row | None,
    limits: MechanicalLimits | None,
    manuals: list[Row],
    silk: Row,
    baseline: Row | None = None,
    moved: set[str] | None = None,
) -> Row:
    """同基线复核。未知模型不算机械通过，预测位号不替代实印开窗核验。"""
    issues = _silk_issues(silk)
    moves = []
    if baseline and moved and set(issues) - set(baseline["silk_issues"]):
        cleanup = geo.organize_silkscreen(board, at, fixed_labels=set(at) - moved)
        adjusted = _silk_issues(cleanup["after_audit"])
        if len(set(adjusted) - set(baseline["silk_issues"])) < len(
            set(issues) - set(baseline["silk_issues"])
        ):
            issues = adjusted
            moves = [r for r in cleanup["silk_moves"] if r["designator"] in moved]
    mech: Row = dict(evidence_mode="未提供原始模型快照")
    mechanical: list[str] = []
    if raw_board is not None:
        if (raw_board["archive_sha256"], raw_board["pcb_doc_uuid"]) != (
            board["archive_sha256"],
            board["pcb_doc_uuid"],
        ):
            raise ValueError("机械模型快照与主板不一致")
        positioned = [
            dict(p, x=at[p["des"]][0], y=at[p["des"]][1], ang=at[p["des"]][2])
            for p in raw_board["components"]
        ]
        raw = review_mechanical_3d(dict(raw_board, components=positioned), limits=limits)
        mech = {
            k: raw[k]
            for k in (
                "evidence_mode",
                "missing_height_designators",
                "missing_footprint_designators",
                "connector_access",
                "collisions_3d",
                "height_violations",
                "keepout_violations",
            )
        }
        for hit in raw["collisions_3d"]:
            mechanical.append("高度包络干涉 " + " / ".join(hit["designators"]))
        for key in ("height_violations", "keepout_violations"):
            mechanical.extend(f"高度超限 {r['designator']} {r.get('name', '')}" for r in raw[key])
        for port in raw["connector_access"]:
            d = port["designator"]
            mechanical.extend(f"插拔通道 {d} / {r['designator']}" for r in port["blockers"])
            if port.get("crosses_corner"):
                mechanical.append(f"插拔通道跨板角 {d}")
    edges = geo.check_connector_edge_placement(board, at, metadata_only=True)
    mechanical.extend(f"接口贴边风险 {r['designator']}" for r in edges["violations"])
    checks = []
    for ref in manuals:
        rows = geo.measure_pad_distances(board, at, ref["pairs"])
        edge = max((round(r["edge_clearance_mil"] * 0.0254, 4) for r in rows), default=None)
        limit = ref["max_distance_mm"]
        checks.append(
            dict(
                des=ref["des"],
                location=ref["location"],
                max_envelope_gap_mm=edge,
                max_distance_mm=limit,
                measurements=rows,
                binding=ref["binding"],
                exceeds=limit is not None and edge is not None and edge > limit,
                note="按同一器件的两端包络边缘及焊盘中心复核，距离口径与实际布线路径仍待核",
            )
        )
    electrical = audit_electrical_layout(board, at)
    critical = [r for r in electrical["findings"] if r["severity"] == "CRITICAL"]
    return dict(
        silk_issues=issues,
        proposed_label_moves=moves,
        mechanical=mech,
        mechanical_issues=sorted(mechanical),
        connector_edges=edges["checked_connectors"],
        manual_checks=checks,
        electrical_critical=critical,
        scope="位号几何与离线模型初筛，未检验实印图形、实际插拔朝向及缺失模型。电气估算需核实器件用途。",
    )


def regressions(baseline: Row, current: Row) -> list[str]:
    """单列新增问题。已有缺陷不因其他区域未处理而阻止局部改进。"""
    reasons = []
    for name in ("mechanical_issues", "silk_issues"):
        reasons.extend(sorted(set(current[name]) - set(baseline[name])))
    for a, b in zip(baseline["manual_checks"], current["manual_checks"], strict=True):
        if b["exceeds"] and (
            not a["exceeds"] or b["max_envelope_gap_mm"] > a["max_envelope_gap_mm"]
        ):
            reasons.append(f"{b['des']} 旁路包络边距超过手册建议或继续变远，见 {b['location']}")
    return reasons


def inferred_risks(baseline: Row, current: Row) -> list[str]:
    """通用电气估算会依赖器件类别推断，作为择优代价，不能冒充手册硬限制。"""
    keys = ("code", "component", "target", "net")
    old = {tuple(r.get(k) for k in keys) for r in baseline["electrical_critical"]}
    return [
        "电气估算待核：" + r["message"]
        for r in current["electrical_critical"]
        if tuple(r.get(k) for k in keys) not in old
    ]
