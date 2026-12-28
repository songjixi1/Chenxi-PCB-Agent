"""只读大电流路径初审。线段图证明几何路径存在，不能代替载流或完整回流签核。"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from itertools import pairwise
from pathlib import Path
from typing import Any

import networkx as nx  # type: ignore[import-untyped]

from eda_agent.eda_adapter.pcb import read_host_pcb
from eda_agent.eda_adapter.routing import _finite_float, copper_details, inspect_routing
from eda_agent.eda_adapter.schematic_organizer import _load_snapshot
from eda_agent.pcb_organizer.archive_copper import copper_shapes
from eda_agent.pcb_organizer.copper_links import link_copper
from eda_agent.pcb_organizer.generic_board import copper_layers, pad_world_bbox, rot_pt
from eda_agent.pcb_organizer.power_paths import _box_gap
from eda_agent.pcb_organizer.trial_source import copper_profile, stack_names

from .connector_groups import connector_candidates

Row = dict[str, Any]
_MM = 0.0254


def _number(value: object) -> float:
    result = _finite_float(value)
    if result is None:
        raise ValueError("归档缺少有效线宽或坐标")
    return result


def _archive_edges(board: Row, archive: Path, nets: set[str]) -> tuple[dict[str, Any], list[Row]]:
    snapshot = _load_snapshot(archive)
    if board.get("archive_sha256") and snapshot.archive_sha256 != board["archive_sha256"]:
        raise ValueError("归档与布局对应版本不同")
    (doc,) = [
        d for d in snapshot.documents if d.kind == "PCB" and d.uuid == board.get("pcb_doc_uuid")
    ]
    (meta,) = [r.data for r in doc.records if r.kind == "META"]
    host = read_host_pcb(
        snapshot, board=str(meta["board"]), primary_pcb=doc.uuid, expected_version=doc.version or ""
    )
    actual = {r.local_id: r.data for r in doc.records if r.kind == "COMPONENT" and not r.deleted}
    for part in board["components"]:
        raw = actual.get(part.get("pid"))
        if (
            raw is None
            # 与 board_ingest 归档读入时的四位小数精度完全一致。
            or any(round(_number(raw[k]), 4) != part[k] for k in ("x", "y"))
            or round(_number(raw.get("angle", raw.get("rotation", 0))), 4) % 360
            != part["ang"] % 360
            or raw.get("layerId") != part.get("layer")
        ):
            raise ValueError("位姿与归档不符，不能沿用旧铜线")
    evidence = inspect_routing(host)
    profile = copper_profile(
        (r.kind, dict(r.data, _record_id=r.local_id))
        for r in doc.records
        if not r.deleted and r.kind in ("LAYER", "LAYER_PHYS")
    )
    layers = {
        name: code
        for name, (code, role, _) in zip(stack_names(profile), profile, strict=True)
        if role in {"TOP", "SIGNAL", "BOTTOM"}
    }
    shapes = copper_shapes(doc, set(layers.values()), nets)
    graphs = {net: nx.Graph() for net in nets}
    for item in shapes["tracks"]:
        pts, layer = item["points"], item["code"]
        graphs[item["net"]].add_edge(
            (layer, *pts[0]),
            (layer, *pts[-1]),
            length=sum(math.dist(a, b) for a, b in pairwise(pts)),
            width=item["w"],
        )
    for via in shapes["vias"]:
        points = [(code, *via["at"]) for code in layers.values() if code not in via["excluded"]]
        for i, a in enumerate(points):
            for b in points[i + 1 :]:
                graphs[via["net"]].add_edge(a, b, length=0, via=True)
    link_copper(shapes, _endpoints(board), layers, graphs)
    # 双面同坐标有铜还不足以跨层，原生封装必须明确该孔已金属化。
    plated = {
        (fp.uuid, r.local_id)
        for fp in snapshot.documents
        if fp.kind == "FOOTPRINT"
        for r in fp.records
        if not r.deleted and r.kind == "PAD" and r.data.get("plated") is True
    }
    for part in board["components"]:
        for pad in part.get("pads", []):
            net = pad.get("net")
            if (
                net not in graphs
                or not pad.get("through_hole")
                or (part.get("fp_uuid"), pad.get("id")) not in plated
            ):
                continue
            dx, dy = rot_pt(pad["x"], pad["y"], part["ang"])
            xy = part["x"] + dx, part["y"] + dy
            graph = graphs[str(net)]
            if (1, *xy) in graph and (2, *xy) in graph:
                graph.add_edge((1, *xy), (2, *xy), length=0, plated=f"{part['des']}.{pad['num']}")
    # 按原生铺铜父键回查填充记录；没有填充结果的定义不能当作已连通平面。
    details = copper_details(evidence)
    pours = {r.local_id: r for r in evidence.copper if r.kind == "POUR" and not r.deleted}
    counts: dict[str, int] = {}
    for r in evidence.copper:
        if r.kind == "POURED" and not r.deleted:
            item = details[str(r.line)]
            size = item.get("children")
            if item.get("layer") is not None and isinstance(size, int):
                counts[json.loads(r.local_id)[1]] = size
    copper = [
        dict(net=r.data.get("netName"), layer=r.data.get("layerId"), fills=counts.get(key, 0))
        for key, r in pours.items()
        if r.data.get("netName") in nets
    ]
    return graphs, copper


def _endpoints(board: Row) -> list[Row]:
    pads = []
    for p in board.get("components", []):
        if not all(_finite_float(p.get(k)) is not None for k in ("x", "y", "ang")):
            continue
        at = (p["x"], p["y"], p["ang"])
        for pad in p.get("pads", []):
            if pad.get("net_conflict"):
                continue
            if not all(_finite_float(pad.get(k)) is not None for k in ("x", "y")):
                continue
            dx, dy = rot_pt(pad["x"], pad["y"], at[2])
            x, y = at[0] + dx, at[1] + dy
            box = pad_world_bbox(pad, *at) if pad.get("w") and pad.get("h") else None
            radius = (
                min(pad.get("copper_w", pad["w"]), pad.get("copper_h", pad["h"])) / 2
                if box
                and not pad.get("special_copper")
                and pad.get("shape") in {"RECT", "ELLIPSE", "ROUND", "OVAL", "CIRCLE"}
                else 0
            )
            pads.append(
                dict(
                    des=p["des"],
                    pin=f"{p['des']}.{pad.get('num')}",
                    key=(p.get("pid"), pad["id"]) if p.get("pid") and pad.get("id") else None,
                    drill_radius=max(pad.get("hole_w", 0), pad.get("hole_h", 0)) / 2,
                    plated=bool(pad.get("through_hole") and pad.get("plated")),
                    excluded=pad.get("unused_inner_layers", []),
                    net=pad.get("net"),
                    xy=(x, y),
                    box=box,
                    radius=radius,
                    layers=copper_layers(p, pad),
                )
            )
    for terminal in board.get("standalone_pads", []):
        layer = terminal["layer_id"]
        if terminal.get("issue") or layer not in (1, 2, 12):
            continue
        x, y = terminal["x"], terminal["y"]
        r = min(terminal["w"], terminal["h"]) / 2
        pads.append(
            dict(
                des=terminal["pin"],
                pin=terminal["pin"],
                net=terminal["net"],
                key=("", terminal["id"]),
                xy=(x, y),
                radius=r,
                box=(x - r, y - r, x + r, y + r),
                plated=terminal["plated"] and terminal["through"],
                drill_radius=max(terminal.get("hole_w") or 0, terminal.get("hole_h") or 0) / 2,
                layers={1: ("Top",), 2: ("Bottom",), 12: ("Top", "Bottom")}[layer],
            )
        )
    return pads


def _leg(a: Row, b: Row, pads: list[Row], graphs: dict[str, Any]) -> Row:
    net = a["net"]
    report = dict(
        net=net,
        from_pin=a["pin"],
        to_pin=b["pin"],
        distance_mm=round(math.dist(a["xy"], b["xy"]) * _MM, 3),
        trace_status="NOT_PROVEN",
    )
    graph = graphs.get(net)
    islands = graph.graph.get("islands", {}) if graph is not None else {}
    if a.get("key") in islands and islands[a["key"]] == islands.get(b.get("key")):
        report["copper_contact"] = True
        report["trace_status"] = "COPPER_CHAIN"
    if graph is None or not graph:
        if report.get("copper_contact"):
            return report
        report["trace_status"] = "ENDPOINTS_ONLY"
        report["projection_obstacles"] = sorted(
            {
                p["pin"]
                for p in pads
                if p["net"] != net
                and p["box"]
                and set(p["layers"]).intersection(a["layers"], b["layers"])
                and _box_gap(a["xy"], b["xy"], p["box"]) == 0
            }
        )[:5]
        return report

    # 同网外层走线端点须落在焊盘内切圆内，不用铺铜边界补缺线。
    def contacts(pin: Row) -> list[Any]:
        return [
            n
            for n in graph
            if n[0] in (1, 2)
            and ("Top" if n[0] == 1 else "Bottom") in pin["layers"]
            and math.dist(pin["xy"], n[1:]) <= pin["radius"]
        ]

    starts, ends = contacts(a), contacts(b)
    if starts and ends:
        distances, paths = nx.multi_source_dijkstra(graph, starts, weight="length")
        target = min((t for t in ends if t in distances), key=distances.get, default=None)
        if target is not None:
            path = paths[target]
            edges = [graph[u][v] for u, v in pairwise(path)]
            widths = [e["width"] for e in edges if e.get("width")]
            if widths:
                report.update(
                    trace_status="TRACE_CHAIN",
                    line_length_mm=round(distances[target] * _MM, 3),
                    min_line_width_mm=round(min(widths) * _MM, 3),
                    via_count=sum(bool(e.get("via")) for e in edges),
                    plated_pins=[e["plated"] for e in edges if "plated" in e],
                )
    return report


def audit_return_paths(board: Row, archive: Path | None = None) -> Row:
    """筛选由实际连接器拓扑支持的供电与桥式两线负载路径。未知电流不赋予最小宽度。"""
    groups = connector_candidates(board, "", archive or Path("board.epro2"))
    power = [
        c["user_facts"] | dict(rail=c["ports"]["supply"][0], ground=c["ports"]["ground"][0])
        for c in groups
        if c["model_inference"]["category"] == "power_connector"
    ]
    motors = [c for c in groups if c["model_inference"]["category"] == "motor_encoder_connectors"]
    nets = {n for g in power for n in (g["rail"], g["ground"])}
    nets.update(n for group in motors for n in group["ports"]["output"])
    copper: list[Row] = []
    graphs: dict[str, Any] = {}
    warnings: list[str] = []
    if archive and nets:
        try:
            graphs, copper = _archive_edges(board, archive, nets)
        except (ValueError, OSError, KeyError, TypeError, IndexError) as exc:
            warnings.append(f"实铜证据不完整，仅核对端点：{exc}")
    parts: dict[str, dict[str, list[Row]]] = defaultdict(lambda: defaultdict(list))
    pads = _endpoints(board) if nets else []
    for pad in pads:
        if pad["net"] in nets:
            parts[pad["des"]][pad["net"]].append(pad)
    domains, bridges = [], []
    recommendations = []
    for group in motors:
        header = group["user_facts"]["output_header"]
        for load in group["members"]:
            shared = [
                n
                for n in group["ports"]["output"]
                if len(parts[load].get(n, [])) == 1 and len(parts[header].get(n, [])) == 1
            ]
            if len(shared) == 2:
                bridges.append(
                    dict(
                        header=header,
                        load=load,
                        kind="BRIDGE_PAIR_CANDIDATE",
                        legs=[
                            _leg(parts[header][n][0], parts[load][n][0], pads, graphs)
                            for n in shared
                        ],
                    )
                )
            else:
                warnings.append(f"{header} 与 {load} 的两条负载线无法一一对应，未确认电机回路")
    for g in power:
        rail, ret = g["rail"], g["ground"]
        for ref in g["connectors"]:
            if not parts[ref][rail] or not parts[ref][ret]:
                warnings.append(f"{ref} 缺少供电或回流焊盘几何")
                continue
            pos, neg = parts[ref][rail][0], parts[ref][ret][0]
            targets = [d for d in parts if d not in g["connectors"] and parts[d].get(rail)]
            targets.sort(
                key=lambda d: (
                    d not in g["parallel_parts"],
                    not any(b["header"] == d for b in bridges),
                    d,
                )
            )
            branches = []
            for d in targets[:4]:
                # 同一模块多个供电脚时只列最近候选，不声称测得真实电流分配。
                pin = min(parts[d][rail], key=lambda p: math.dist(p["xy"], pos["xy"]))
                ground = min(
                    parts[d].get(ret, []), key=lambda p: math.dist(p["xy"], pin["xy"]), default=None
                )
                positive = _leg(pos, pin, pads, graphs)
                returning = _leg(ground, neg, pads, graphs) if ground else None
                if d in g["parallel_parts"] and positive.get("plated_pins"):
                    recommendations.append(
                        f"{ref} 至 {d} 的 {rail} 明线经 {','.join(positive['plated_pins'])} 跨层，"
                        f"长 {positive['line_length_mm']} mm，直距 {positive['distance_mm']} mm。"
                        "若用于该口浪涌保护，优先缩短钳位支路并核实地端路径。"
                    )
                branches.append(dict(load=d, positive=positive, ground=returning))
            domains.append(
                dict(
                    rail=rail,
                    return_net=ret,
                    input_pins=g["pins"][ref],
                    connector=ref,
                    protection=g["parallel_parts"],
                    direction="UNKNOWN",
                    keying="UNKNOWN",
                    branch_count=len(targets),
                    branches=branches,
                )
            )
    returns = {g["ground"] for g in power}
    plane = any(c["net"] in returns and c["fills"] for c in copper)
    if not nets:
        warnings.append("缺少明确的双脚供电接口或桥式负载配对证据，不按网名猜测完整回路")
    if domains:
        warnings.append(
            "正负脚按实接网列示。输入输出方向、插头视角、防反插及保护效果未知，须核母座、线束和器件手册"
        )
        if any(
            not b["ground"] or b["ground"]["trace_status"] not in ("TRACE_CHAIN", "COPPER_CHAIN")
            for domain in domains
            for b in domain["branches"]
        ):
            warnings.append("部分支路无可追溯的同域回流铜形，需复核实际地铜、跨层孔及分割区")
    if bridges:
        warnings.append(
            "桥式电机两根输出互为负载路径，编码器地不是电机回线；换流、续流状态须按驱动手册确认"
        )
    legs = [
        branch[key]
        for domain in domains
        for branch in domain["branches"]
        for key in ("positive", "ground")
        if branch[key]
    ] + [leg for pair in bridges for leg in pair["legs"]]
    traced = [leg for leg in legs if leg["trace_status"] == "TRACE_CHAIN"]
    contacts = [leg for leg in legs if leg.get("copper_contact")]
    # 一段悬空铜线或一个孤立过孔不能证明两端之间存在明线链。
    if nets and not traced and not contacts:
        warnings.append("未证实端点间明线链。直距与投影仅用于布局评估，不代表实走线或布通")
    ground_traces = [leg for leg in traced if leg["net"] in returns]
    if ground_traces:
        worst = max(ground_traces, key=lambda leg: leg["line_length_mm"] - leg["distance_mm"])
        if worst["line_length_mm"] > worst["distance_mm"]:
            recommendations.append(
                f"{worst['from_pin']} 至 {worst['to_pin']} 的 {worst['net']} 明线长 "
                f"{worst['line_length_mm']} mm，直距 {worst['distance_mm']} mm。"
                "复核地铜并联路径，不能将这条明线视为唯一回流。"
            )
    return dict(
        status="TRACE_EVIDENCE"
        if traced
        else "COPPER_EVIDENCE"
        if contacts
        else "ENDPOINTS_ONLY"
        if nets
        else "NO_ENDPOINTS",
        traced_leg_count=len(traced),
        copper_contact_leg_count=len(contacts),
        evaluated_leg_count=len(legs),
        current_capacity="UNKNOWN",
        reference_plane="FILL_EVIDENCE_ONLY" if plane else "UNKNOWN",
        power_domains=domains,
        bridge_pairs=bridges,
        copper=copper[:12],
        warnings=warnings,
        recommendations=recommendations[:3]
        + [
            "对照峰值、堵转与持续电流、铜厚和温升核窄线、换层过孔与接插件。并联保护靠近接口，缩短正负两端。",
            "成对靠近安排供回路径；核对端点间异网占道、地平面分割与绕行，换层时复查邻近回流通道。",
        ],
        scope="每接口优先展示保护与驱动等前四个分支。距离为焊盘中心直距，投影阻挡为异网焊盘框。明线含正片铜层直线、离散圆弧、普通和金属化孔，长度不含孔深。铜面接触按同网几何重叠核对，未计电流分配。未查明不表示断路。未核实完整回流与载流。",
    )
