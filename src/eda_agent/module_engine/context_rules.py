"""Scoped offline context and numerical checks. No geometry is changed."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from itertools import combinations
from pathlib import Path
from typing import Any

import contracts as c
from eda_agent.pcb_organizer import generic_board as geo

from .hierarchy import Row, Topology
from .manual_review import review_manuals
from .manual_sources import ManualIndex
from .module_design import add_design_notes

Box = tuple[float, float, float, float]
_STATUS = ("PASS", "UNKNOWN", "WARN", "FAIL")


def _result(findings: list[Row]) -> Row:
    status = max((f["status"] for f in findings), key=_STATUS.index, default="UNKNOWN")
    if not findings:
        return dict(status=status, findings=[], reason="无可核验的适用对象，请核对拓扑和器件角色")
    return dict(status=status, findings=findings)


def _issue(
    code: str,
    targets: list[str],
    current: Any,
    target: Any,
    action: str,
    status: str = "FAIL",
    **facts: Any,
) -> Row:
    return dict(
        status=status,
        code=code,
        fix_hint=dict(targets=targets, current=current, target=target, action=action),
        **facts,
    )


def _pose(part: Row) -> tuple[float, float, float]:
    return part["x"], part["y"], part["ang"]


def _ready(part: Row) -> bool:
    return (
        all(
            isinstance(part.get(k), (float, int)) and math.isfinite(part[k])
            for k in ("x", "y", "ang")
        )
        and part.get("fp_verified", True)
        and not part.get("fp_reference_conflict")
    )


def _pad_centers(t: Topology, u: str, key: str) -> list[tuple[float, float]]:
    # Only measure pads linked to this component's scoped pins. A historical
    # snapshot can establish geometric distance without live verification (R4).
    part = t.parts.get(u, {})
    net = t.graph.nets[key]
    if not _ready(part) or not net.net_name or net.has_conflict:
        return []
    pins = [pin for pin in t.pins[u] if pin.pin_key in net.pin_keys]
    if not pins or any(
        pin.net_conflict or pin.geometry_conflict or pin.resolved_net != net.net_name
        for pin in pins
    ):
        return []
    numbers = {pin.pin_number for pin in pins if pin.pin_number}
    x, y, angle = _pose(part)
    centers = []
    for pad in part.get("pads", []):
        if pad.get("net") != net.net_name:
            continue
        if (net.has_missing_evidence or pad.get("num")) and pad.get("num") not in numbers:
            continue
        if not all(
            isinstance(pad.get(k), (float, int)) and math.isfinite(pad[k]) for k in ("x", "y")
        ):
            continue
        dx, dy = geo.rot_pt(pad["x"], pad["y"], angle)
        centers.append((x + dx, y + dy))
    return centers


def _measure(t: Topology, core: str, uid: str, key: str, limits: tuple[int, int]) -> Row:
    net = t.name(key)
    pair = [t.graph.components[k].designator for k in (core, uid)]
    left, right = (_pad_centers(t, k, key) for k in (core, uid))
    if not left or not right:
        return dict(status="UNKNOWN", pair=pair, net=net, reason="需核对同网焊盘及引脚证据")
    distance = min(math.dist(a, b) for a in left for b in right)
    warn, fail = limits
    facts = dict(
        pair=pair, net=net, distance_mil=round(distance, 3), distance_mm=round(distance * 0.0254, 4)
    )
    if distance > warn:
        return _issue(
            "PAD_DISTANCE",
            pair,
            facts["distance_mil"],
            warn,
            f"核对归属后将 {pair[1]} 的 {net} 焊盘移近 {pair[0]} 同网引脚",
            "FAIL" if distance > fail else "WARN",
            unit="mil",
            **facts,
        )
    return dict(status="PASS", **facts)


def _distances(t: Topology, modules: list[Row], scope: set[str]) -> tuple[Row, Row]:
    loop: list[Row] = []
    bypass: list[Row] = []
    resources = {r["uid"]: r for r in t.resources}
    checked = set()
    for m in modules:
        core = m["anchor_uid"]
        groups = m["sub_groups"]
        if not core:
            for rows in (loop, bypass):
                rows.append(dict(status="UNKNOWN", module_id=m["module_id"], reason="缺唯一锚点"))
            continue
        if groups.get("power_loop"):
            for uid in groups["power_loop"] + groups.get("feedback_bias", []):
                for key in sorted((t.nets[core] & t.nets[uid]) - t.power - t.ground):
                    loop.append(_measure(t, core, uid, key, (400, 600)))
        caps = set(groups.get("decoupling", []))
        caps.update(
            u for u, r in resources.items() if r["module_uid"] == m["module_uid"] and t.is_bypass(u)
        )
        for uid in sorted(caps):
            resource = resources.get(uid)
            if resource and resource["module_uid"] != m["module_uid"]:
                continue
            checked.add(uid)
            keys = t.nets[core] & t.nets[uid] & t.power
            if not keys:
                bypass.append(dict(status="UNKNOWN", uid=uid, reason="未找到同供电轨核心引脚"))
            for key in sorted(keys):
                row = _measure(t, core, uid, key, (300, 500))
                if resource:
                    row.update(
                        ownership_status=resource["ownership_status"], module_uid=m["module_uid"]
                    )
                bypass.append(row)
    for uid in sorted(scope - checked):
        if t.is_bypass(uid):
            bypass.append(
                _issue(
                    "OWNERSHIP",
                    [t.graph.components[uid].designator],
                    "AMBIGUOUS_NEEDS_REVIEW",
                    "RESOLVED_TOPOLOGY",
                    "核对局部供电分支及锚点，确认后移近供电引脚",
                    "UNKNOWN",
                )
            )
    cap_ids = {u for u in scope | checked if t.is_bypass(u)}
    caps_geo = [
        dict(p, dev_name="capacitor", mpn="", val="")
        for u, p in t.parts.items()
        if u in cap_ids
        and _ready(p)
        and p.get("bbox")
        and len(p.get("pads", [])) == 2
        and all("x" in pad and "y" in pad for pad in p["pads"])
    ]
    poses = {p["des"]: _pose(p) for p in caps_geo}
    if len(cap_ids) > 1 and len(poses) != len(cap_ids):
        bypass.append(dict(status="UNKNOWN", reason="并联检查缺少唯一位号或完整的双焊盘几何"))
    parallel = geo.check_parallel_decoupling_layout(
        {"components": caps_geo}, poses, metadata_only=True
    )
    for issue in parallel["violations"]:
        bypass.append(
            _issue(
                issue["kind"],
                [issue["a"], issue["b"]],
                issue["polarity_dot"],
                1,
                "同向肩并肩放置，避免交叉和沿极性轴串列",
                gap_mil=issue["gap_mil"],
            )
        )
    return (
        dict(_result(loop), warn_mil=400, fail_mil=600),
        dict(
            _result(bypass),
            warn_mil=300,
            fail_mil=500,
            parallel_pairs=parallel["checked_pair_count"],
        ),
    )


def _geometry(part: Row) -> list[tuple[str, Box]]:
    if not _ready(part):
        return []
    body = part.get("body_bbox") or part.get("bbox")
    boxes = [("body", geo.world_bbox(body, *_pose(part)))] if body else []
    for pad in part.get("pads", []):
        if all(k in pad for k in ("x", "y")) and pad.get("w", 0) > 0 and pad.get("h", 0) > 0:
            boxes.append(("pad", geo.pad_world_bbox(pad, *_pose(part))))
    return boxes


def _physical(t: Topology, scope: set[str]) -> Row:
    rows: list[Row] = []
    boxes = {u: _geometry(t.parts[u]) for u in scope if u in t.parts}
    outline = t.board.get("outline") if t.board.get("outline_verified") else None
    if not outline:
        rows.append(dict(status="UNKNOWN", reason="缺已核实矩形板框"))
    minimum = math.inf
    for u in sorted(scope):
        p = t.parts.get(u, {})
        des = t.graph.components[u].designator
        shapes = boxes.get(u, [])
        if (
            not shapes
            or not p.get("pads")
            or len(shapes) != 1 + len(p["pads"])
            or not p.get("side")
            or shapes[0][0] != "body"
        ):
            rows.append(dict(status="UNKNOWN", des=des, reason="缺器件本体、安装面或焊盘几何"))
        if shapes and outline:
            gap = min(
                min(
                    x - outline["min_x"],
                    y - outline["min_y"],
                    outline["max_x"] - r,
                    outline["max_y"] - b,
                )
                for _, (x, y, r, b) in shapes
            )
            if gap < 0:
                rows.append(
                    _issue(
                        "OUTSIDE",
                        [des],
                        round(gap, 3),
                        0,
                        "向板内移动并复查板框",
                        unit="mil",
                        move_mil=round(-gap, 3),
                    )
                )
            elif t.kind[u] == "connector" and gap > 250:
                rows.append(
                    _issue(
                        "EDGE",
                        [des],
                        round(gap, 3),
                        250,
                        "移近可插拔板边",
                        unit="mil",
                        move_mil=round(gap - 250, 3),
                    )
                )
    for a, b in combinations(sorted(scope), 2):
        if (
            not boxes.get(a)
            or not boxes.get(b)
            or not t.parts[a].get("side")
            or t.parts[a]["side"] != t.parts[b].get("side")
        ):
            continue
        gap, left, right = min(
            (geo.box_gap(x, y), kind, r) for kind, x in boxes[a] for r, y in boxes[b]
        )
        minimum = min(minimum, gap)
        if gap < 20:
            rows.append(
                _issue(
                    "COLLISION" if gap < 0 else "CLEARANCE",
                    [t.parts[a]["des"], t.parts[b]["des"]],
                    round(gap, 3),
                    20,
                    "沿最短分离方向拉开并复查所有本体与焊盘",
                    unit="mil",
                    shapes=[left, right],
                    separate_mil=round(20 - gap, 3),
                )
            )
    if scope and not rows:
        rows.append(dict(status="PASS", checked=len(scope)))
    return dict(
        _result(rows),
        minimum_gap_mil=round(minimum, 3) if math.isfinite(minimum) else None,
        clearance_mil=20,
        connector_max_mil=250,
    )


def _integrity(t: Topology, scope: set[str]) -> Row:
    graph = t.graph
    issues = [
        i.model_dump(mode="json", exclude_none=True)
        for i in graph.coverage.preexisting_issues
        if not isinstance(i.details.get("uid"), str)
        or i.details["uid"] in scope
        or i.details["uid"] not in graph.components
    ]
    for u in sorted(scope):
        part = graph.components[u]
        if not (part.value or "").strip() or (
            t.kind[u] in {"cap", "ind", "res"}
            and not part.attributes.get("historical.value", part.value)
        ):
            issues.append(
                _issue(
                    "MISSING_VALUE", [part.designator], None, "value", "补齐并核对器件参数", "WARN"
                )
            )
        if not part.footprint_uuid or t.parts.get(u, {}).get("fp_verified") is False:
            issues.append(
                _issue(
                    "MISSING_FOOTPRINT",
                    [part.designator],
                    None,
                    "footprint",
                    "核对并补齐封装证据",
                    "WARN",
                )
            )
        if not t.pins[u] or any(
            p.resolved_net is None or p.net_conflict or p.geometry_conflict for p in t.pins[u]
        ):
            issues.append(dict(status="UNKNOWN", des=part.designator, reason="引脚连通缺证或冲突"))
    for key in sorted({k for u in scope for k in t.nets[u]}):
        net = graph.nets[key]
        if net.net_name and len(net.pin_keys) == 1:
            des = graph.components[graph.pins[net.pin_keys[0]].component_unique_id].designator
            issues.append(
                _issue(
                    "SINGLE_PIN",
                    [des],
                    1,
                    2,
                    "核对悬空标签，补连端点或确认有意悬空",
                    "WARN",
                    net=net.net_name,
                )
            )
        if net.has_conflict or net.has_missing_evidence or not net.pin_keys:
            issues.append(
                dict(
                    status="UNKNOWN",
                    net=net.net_name,
                    reason="网络冲突" if net.has_conflict else "缺少完整引脚核验证据",
                )
            )
    for missing in graph.coverage.missing_items:
        issues.append(dict(status="UNKNOWN", code=missing.code, reason=missing.message))
    if graph.coverage.identities_unresolved:
        issues.append(dict(status="UNKNOWN", reason="存在未消歧身份"))
    return dict(
        status=max(
            (i.get("status", "UNKNOWN") for i in issues),
            key=_STATUS.index,
            default="PASS" if scope else "UNKNOWN",
        ),
        preexisting_issues=issues,
    )


def _height_check(t: Topology, scope: set[str], limit: float) -> Row:
    from eda_agent.pcb_organizer.mechanical_3d import _height

    if not math.isfinite(limit) or limit < 0:
        raise ValueError("限高必须为非负有限值")
    rows: list[Row] = []
    for u in sorted(scope):
        p = t.parts.get(u, {})
        if p.get("layer") == 2 or str(p.get("side", "")).lower() == "bottom":
            continue
        height = p.get("height_above_board_mm")
        if height is None:
            height = _height(str(p.get("model_title") or ""))
        des = t.graph.components[u].designator
        if (
            not isinstance(height, (int, float))
            or not math.isfinite(height)
            or height <= 0
            or (p.get("layer") != 1 and str(p.get("side", "")).lower() != "top")
        ):
            rows.append(dict(status="UNKNOWN", des=des, reason="缺顶面或离线高度证据"))
        elif height > limit:
            rows.append(
                _issue("HEIGHT", [des], height, limit, "复核外壳余量并选用较低封装", unit="mm")
            )
        else:
            rows.append(dict(status="PASS", des=des, height_mm=height))
    return dict(_result(rows), max_top_height_mm=limit, basis="MODEL_TITLE_ESTIMATE")


def _evaluate(t: Topology, modules: list[Row], scope: set[str], limit: float | None) -> Row:
    r1, r2 = _distances(t, modules, scope)
    rules = dict(R1=r1, R2=r2, R3=_physical(t, scope), R4=_integrity(t, scope))
    if limit is not None:
        rules["R5"] = _height_check(t, scope, limit)
    return rules


def _select(t: Topology, focus: str | None) -> tuple[list[Row], set[str]]:
    m = t.focus(focus)
    if m is None:
        return t.modules, set(t.graph.components)
    return [m], {u for ids in m["sub_groups"].values() for u in ids}


def evaluate_engineering_rules(
    graph: c.UnifiedCircuitGraph,
    board: Row | None = None,
    *,
    partition: c.ModulePartitionResult | None = None,
    focus_module: str | None = None,
    max_top_height_mm: float | None = None,
) -> Row:
    t = Topology(graph, partition, board)
    return _evaluate(t, *_select(t, focus_module), max_top_height_mm)


def _neighbors(t: Topology, m: Row, hops: int) -> list[Row]:
    by_id = {x["module_uid"]: x for x in t.modules}
    seen = frontier = {m["module_uid"]}
    result = []
    for depth in range(1, hops + 1):
        via: dict[str, set[str]] = defaultdict(set)
        for key in frontier:
            for ports in by_id[key]["boundary_ports"].values():
                for port in ports:
                    for other in port["neighbors"]:
                        if other not in seen:
                            via[other].add(port["net"])
        frontier = set(via)
        seen = seen | frontier
        for key in sorted(frontier):
            summary = {
                k: by_id[key][k]
                for k in ("module_uid", "module_id", "category", "anchor_designator")
            }
            result.append(dict(summary, hop=depth, via=sorted(via[key])))
    return result


def _component(t: Topology, u: str, role: str) -> Row:
    part = t.graph.components[u]
    pose = t.graph.pcb_placements.get(u)
    return dict(
        uid=u,
        des=part.designator,
        value=part.value,
        mpn=part.attributes.get("historical.mpn")
        or part.attributes.get("Manufacturer Part")
        or t.parts.get(u, {}).get("mpn"),
        role=role,
        side=t.parts.get(u, {}).get("side") or (pose.side.value if pose else None),
        pins=[
            [p.pin_number or p.pin_id, p.pin_name, p.resolved_net]
            for p in t.pins[u]
            if p.resolved_net
        ],
    )


def _layout_inputs(board: Row) -> Row:
    """共享相同的局部几何，网络按物理焊盘顺序逐实例保留。"""
    geometries: dict[tuple[Any, ...], int] = {}
    parts: Row = {}
    locked: Row = {}
    for p in sorted(board["components"], key=lambda r: r["des"]):
        pads = p["pads"]
        geometry = (
            p["side"],
            tuple(p["bbox"]),
            tuple(p["body_bbox"]),
            p["fp_verified"],
            tuple((a["num"], a["x"], a["y"], a["w"], a["h"], a["through_hole"]) for a in pads),
        )
        index = geometries.setdefault(geometry, len(geometries))
        parts[p["des"]] = [index, p.get("mpn"), p.get("val"), [a.get("net") for a in pads]]
        if p["locked"]:
            locked[p["des"]] = [p["x"], p["y"], p["ang"]]
    outline = board["outline"]
    return dict(
        pcb_doc_uuid=board["pcb_doc_uuid"],
        bounds_mil=[outline.get(k) for k in ("min_x", "min_y", "max_x", "max_y")],
        outline_verified=board.get("outline_verified", False),
        locked_poses=locked,
        height_review="高度未核实，二维布局不保证安装净空",
        columns="器件[几何索引,型号,值,按焊盘顺序的板网]，几何[板面,外框,本体框,封装已核,焊盘[号,局部X,Y,宽,高,通孔]]，单位 mil",
        geometry=list(geometries),
        parts=parts,
        **(
            {"merged_resources": board["merged_resources"]} if board.get("merged_resources") else {}
        ),
    )


def build_dynamic_context(
    source: str | Path | c.UnifiedCircuitGraph,
    focus_module: str | None = None,
    hop_limit: int = 1,
    include_rules: bool = True,
    *,
    board: Row | None = None,
    partition: c.ModulePartitionResult | None = None,
    max_top_height_mm: float | None = None,
    manual_index: ManualIndex | None = None,
    manual_part: str | None = None,
    manual_pdf_hash: str | None = None,
    functional_tree: bool = False,
    history_library: Path | None = None,
) -> Row:
    if type(hop_limit) is not int or not 0 <= hop_limit <= 2:
        raise ValueError("hop_limit 必须是 0 到 2 的整数")
    if isinstance(source, c.UnifiedCircuitGraph):
        graph = source
    else:
        from eda_agent.historical_assets.project_parser import parse_layout_board
        from eda_agent.historical_assets.project_reader import read_graph

        path = Path(source)
        graph = read_graph(path)
        if board is None and path.suffix.lower() != ".json":
            board = parse_layout_board(path)
            if include_rules and max_top_height_mm is not None and board.get("outline_verified"):
                from eda_agent.circuit_composer.layout import check_3d

                review = check_3d(path, max_top_height_mm=max_top_height_mm)
                if review["source_sha256"] != board["archive_sha256"]:
                    raise ValueError("机械审查期间来源发生变化，请重新加载")
                heights = {
                    r["designator"]: r["height_above_board_mm"] for r in review["components"]
                }
                for part in board["components"]:
                    part["height_above_board_mm"] = heights.get(part["des"])
    t = Topology(graph, partition, board)
    modules, scope = _select(t, focus_module)
    # 模型可直接使用物理位号和功能证据，不需从匿名 UID、历史位置猜测模块。
    # 不将共享件候选重新归入模块，也不把推断写回正式类别。
    for module in modules:
        groups = module["sub_groups"]
        anchor = module.get("anchor_uid")
        roles = {
            role: sorted(graph.components[u].designator for u in members)
            for role, members in groups.items()
        }
        ports = module.get("boundary_ports", {})
        pins = t.pins.get(anchor, []) if anchor else []
        named = {str(pin.pin_name or "").upper() for pin in pins}
        if "power_loop" in roles and named & {"SW", "PH", "LX", "PHASE", "GATE", "DRV"}:
            hint = "开关功率级候选"
        elif {"VIN", "VOUT"} <= named:
            hint = "电源转换候选"
        elif module.get("category") == "INTERFACE":
            hint = "外部接口候选"
        elif "feedback_bias" in roles:
            hint = "含反馈或偏置支路，具体功能待核"
        else:
            hint = "待核实"
        module["function_evidence"] = {
            "hint": hint,
            "anchor_part": _component(t, anchor, "core")["mpn"] if anchor else None,
            "roles": roles,
            "rails": sorted({port["net"] for port in ports.get("POWER", [])}),
            "references": sorted({port["net"] for port in ports.get("GROUND", [])}),
        }
    result: Row = dict(board=t.root(), modules=modules, shared_resources=t.resources)
    if board and focus_module is None and board.get("outline") and board.get("pcb_doc_uuid"):
        result["layout_inputs"] = _layout_inputs(board)
    if manual_index is not None:
        review, selected = review_manuals(
            graph,
            board,
            manual_index,
            scope=scope,
            requested=manual_part,
            pdf_hash=manual_pdf_hash,
            include_links=True,  # 原文入口仅用于查阅，保留旧版布局计划的复核格式。
        )
        result["manual_review"] = review
        result["manual_index"] = selected.model_dump()
    add_design_notes(t, modules, result.get("manual_review"))
    if (
        board
        and not focus_module
        and not manual_part
        and history_library
        and (history_library / "standalone_modules").is_dir()
    ):
        from eda_agent.pcb_organizer.history_layout import discover

        result["history_reuse"] = discover(history_library, board, graph)[0]
    if functional_tree:
        from .functional_tree import build_index

        if focus_module is not None:
            raise ValueError("功能树须从整板构建")
        result["functional_tree"] = build_index(t, result)
    if focus_module is not None:
        m = modules[0]
        keys = {key for u in scope for key in t.nets[u]}
        result["board"].update(
            power_rails=sorted(map(t.name, keys & t.power)),
            ground_nets=sorted(map(t.name, keys & t.ground)),
        )
        result["neighbors"] = _neighbors(t, m, hop_limit)
        if not hop_limit:
            result["modules"] = [dict(m, boundary_ports={})]
        result["shared_resources"] = [
            r for r in t.resources if r["uid"] in scope or r["module_uid"] == m["module_uid"]
        ]
        result["components"] = [
            _component(t, u, role) for role, ids in m["sub_groups"].items() for u in ids
        ]
    if include_rules:
        result["rules"] = _evaluate(t, modules, scope, max_top_height_mm)
    full = len(graph.model_dump_json())
    scoped = len(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    result["context_stats"] = dict(
        full_board_component_count=len(graph.components),
        scoped_component_count=len(scope),
        full_payload_chars=full,
        scoped_payload_chars=scoped,
        reduction_ratio=round(1 - scoped / full, 6),
    )
    return result
