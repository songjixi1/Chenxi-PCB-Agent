"""按给定端点核对同版归档实铜。只读，不试铺，不从网络名推断功能或极性。"""

from __future__ import annotations

import math
from collections import defaultdict
from itertools import combinations, pairwise
from pathlib import Path
from typing import Any
from zipfile import BadZipFile

import networkx as nx  # type: ignore[import-untyped]
import shapely as sh  # type: ignore[import-untyped]
from shapely.affinity import scale  # type: ignore[import-untyped]

from eda_agent.pcb_organizer.archive_copper import copper_shapes
from eda_agent.pcb_organizer.copper_links import link_copper
from eda_agent.pcb_organizer.trial_board import _copper
from eda_agent.pcb_organizer.trial_source import copper_profile, stack_names
from eda_agent.safe_executor.historical_source import (
    BoardRead,
    host_pcbs,
)
from eda_agent.safe_executor.return_review import _endpoints

Row = dict[str, Any]
_MM = 0.0254
_LIMITS = {"max_length_mm": "length_mm", "max_vias": "via_count", "max_detour": "detour"}
_SCOPE = (
    "只核对指定端点的存档铜连接。极性来自输入，不验证器件行为、保护时序或固件。"
    "长度为可追踪走线中心线及盘内接入段的平面投影，换层不计板厚。"
    "铺铜连通不推算实际电流路径、长度、阻抗、载流能力或共享电流。"
    "不代替原生 DRC、制版核验或实测。"
)


def _links(config: Row) -> list[Row]:
    if not isinstance(config, dict):
        raise ValueError("路径配置须为对象")
    rows = config["links"] if set(config) == {"links"} else [config]
    if not isinstance(rows, list) or not rows:
        raise ValueError("至少指定一对端点")
    result = []
    keys = {"name", "kind", "source", "target", "net", "polarity"}
    for row in rows:
        if not isinstance(row, dict) or set(row) - keys - _LIMITS.keys():
            raise ValueError("路径包含不支持的字段")
        for key in (keys & row.keys()) | {"source", "target"}:
            value = row.get(key)
            if not isinstance(value, str) or not value or value.strip() != value:
                raise ValueError(f"路径需非空的 {key}")
        if row["source"] == row["target"]:
            raise ValueError("路径两端必须不同")
        kind = row.get("kind", "connection")
        if kind not in {"connection", "sense", "protection", "return"}:
            raise ValueError("不支持的路径用途")
        if "polarity" in row and row["polarity"] not in {
            "sense": ("positive", "negative"),
            "protection": ("active_low", "active_high"),
        }.get(kind, ()):
            raise ValueError("取样或保护极性与用途不符")
        for key in _LIMITS.keys() & row.keys():
            x = row[key]
            if (
                type(x) not in (int, float)
                or not math.isfinite(x)
                or x < 0
                or (key == "max_vias" and type(x) is not int)
            ):
                raise ValueError(f"{key} 需要非负有限数，过孔数须为整数")
        result.append({"kind": kind, "name": f"{row['source']} → {row['target']}", **row})
    return result


def _read(archive: BoardRead) -> tuple[Row, list[Row], dict[str, int], Row]:
    if archive.path.suffix.lower() not in {".epro2", ".eprj3"}:
        raise ValueError("需要 .epro2 或 .eprj3 的单一主板")
    snap, board = archive.snapshot, archive.board
    (host,) = host_pcbs(snap.documents)
    profile = copper_profile(
        (r.kind, dict(r.data, _record_id=r.local_id))
        for r in host.records
        if not r.deleted and r.kind in {"LAYER", "LAYER_PHYS"}
    )
    layers = {
        name: code
        for name, (code, role, _) in zip(stack_names(profile), profile, strict=True)
        if role in {"TOP", "SIGNAL", "BOTTOM"}
    }
    shapes = copper_shapes(host, set(layers.values()))
    if len(layers) != len(profile):
        shapes["issues"].append("存在未核实为正片的铜层")
    pads = _endpoints(board)
    # 大分流器常在矩形铜盘角部拉线，单用内切圆会漏报。扩展只取原生支持的单层铜形。
    raw: dict[tuple[str, str], Row] = {
        (d.uuid, r.local_id): dict(r.data)
        for d in snap.documents
        if d.kind == "FOOTPRINT"
        for r in d.records
        if r.kind == "PAD" and not r.deleted
    }
    features = {(c["pid"], p["id"]): (c, p) for c in board["components"] for p in c["pads"]}
    for pad in pads:
        pair = features.get(pad["key"])
        if not pair:
            continue
        part, feature = pair
        item = raw.get((part["fp_uuid"], feature["id"]))
        if not part.get("fp_verified") or not item or item.get("specialPad") or not pad["radius"]:
            pad["radius"] = 0.0
            continue
        # 原生库常含细微偏移。只用向内收缩偏移距离后仍必有铜的区域证明接触。
        offset = math.hypot(item.get("padOffsetX") or 0, item.get("padOffsetY") or 0)
        pad["offset"] = offset
        pad["radius"] = max(0.0, pad["radius"] - offset)
        if not pad["radius"]:
            continue
        if feature.get("through_hole"):
            if not pad["plated"] or item.get("plated") is not True or not pad["drill_radius"]:
                pad["radius"] = 0.0
            continue
        if (item.get("defaultPad") or {}).get("radius") or len(pad["layers"]) != 1:
            continue
        angle = part["ang"] + feature["pad_angle"]
        copper = _copper(feature, angle, [v * _MM for v in pad["xy"]])
        face = scale(copper, 1 / _MM, 1 / _MM, origin=(0, 0))
        pad["face"] = face.buffer(-offset) if offset else face
    identity = dict(archive_sha256=snap.archive_sha256, pcb_doc_uuid=host.uuid)
    return identity, pads, layers, shapes


def _contacts(
    pads: list[Row], layers: dict[str, int], shapes: Row, nets: set[str]
) -> dict[str, Any]:
    """保留每个铜盘的物理身份。实铺结果、线段、焊盘和带孔避空的铜环共同参与。"""
    graphs = {net: nx.Graph() for net in nets}
    areas = list(shapes["areas"])
    for pad in pads:
        if "face" in pad and pad["net"] in nets:
            areas.append(dict(shape=pad["face"], code=layers[pad["layers"][0]], net=pad["net"]))
    link_copper(dict(shapes, areas=areas), pads, layers, graphs)
    # 单独移去填充再核对，区别存在明确导线证据与依赖存档铜面连通。
    filled = {area["net"] for area in shapes["areas"]} & nets
    if filled:
        wires = {net: nx.Graph() for net in filled}
        link_copper(dict(shapes, areas=areas[len(shapes["areas"]) :]), pads, layers, wires)
        for net, graph in wires.items():
            graphs[net].graph["without_fill"] = graph.graph.get("islands", {})
    for trace in shapes["tracks"]:
        if trace["net"] not in graphs:
            continue
        a, b = trace["points"][0], trace["points"][-1]
        code = trace["code"]
        graphs[trace["net"]].add_edge(
            (code, *a),
            (code, *b),
            trace=trace["id"],
            length=sh.LineString(trace["points"]).length,
            width=trace["w"],
        )
    for via in shapes["vias"]:
        if via["net"] not in graphs:
            continue
        codes = [c for c in layers.values() if c not in via["excluded"]]
        for x, y in combinations(codes, 2):
            graphs[via["net"]].add_edge((x, *via["at"]), (y, *via["at"]), via=via["id"], length=0)
    return graphs


def _foreign_contacts(
    pads: list[Row], layers: dict[str, int], shapes: Row, nets: set[str]
) -> list[Row]:
    """按层检查指定网络的异网实铜重合。仅报相交事实，不自动判断是否故意短接。"""
    packs: dict[int, list[tuple[str, str, Any]]] = defaultdict(list)
    for a in shapes["areas"]:
        packs[a["code"]].append((a["net"], a["id"], a["shape"]))
    for t in shapes["tracks"]:
        face = sh.LineString(t["points"]).buffer(t["w"] / 2)
        packs[t["code"]].append((t["net"], t["id"], face))
    for v in shapes["vias"]:
        pt = sh.Point(v["at"])
        ring = pt.buffer(v["d"] / 2).difference(pt.buffer(v["drill"] / 2))
        for code in layers.values():
            if code not in v["excluded"]:
                packs[code].append((v["net"], v["id"], ring))
    for p in pads:
        if not p["radius"]:
            continue
        face = p.get("face")
        if face is None:
            pt = sh.Point(p["xy"])
            face = pt.buffer(p["radius"]).difference(pt.buffer(p["drill_radius"]))
        for name in layers if p["plated"] else p["layers"]:
            if layers[name] not in p.get("excluded", ()):
                packs[layers[name]].append((p["net"], p["pin"], face))
    issues = []
    for layer, pack in packs.items():
        geoms = [shape for _, _, shape in pack]
        tree = sh.STRtree(geoms)
        for i, j in zip(*tree.query(geoms, predicate="intersects"), strict=True):
            if i >= j:
                continue
            n, left, a = pack[i]
            m, right, b = pack[j]
            if n != m and (n in nets or m in nets) and a.intersection(b).area > 1e-6:
                issues.append(
                    dict(
                        issue="FOREIGN_COPPER_CONTACT",
                        layer=layer,
                        nets=[n, m],
                        objects=[left, right],
                    )
                )
    return issues


def _trace(data: Row, start: Row, end: Row, graph: Any, layers: dict[str, int]) -> None:
    """只计已有线和孔，不拿直线距离或穿过铜面的假想线代替实测折线。"""

    def access(pad: Row) -> dict[Any, float]:
        codes = {layers[n] for n in pad["layers"]}
        return {
            node: math.dist(pad["xy"], node[1:])
            for node in graph
            if node[0] in codes
            and (
                pad["face"].covers(sh.Point(node[1:]))
                if "face" in pad
                else math.dist(pad["xy"], node[1:]) <= pad["radius"]
            )
        }

    a, b = access(start), access(end)
    if not a or not b:
        return
    # 虚拟点只用于度量盘内接入段，不参与铜岛判定。
    view = graph.copy()
    for key, contacts in (("a", a), ("b", b)):
        for node, length in contacts.items():
            view.add_edge(key, node, length=length)
    try:
        length, path = nx.single_source_dijkstra(view, "a", "b", weight="length")
    except nx.NetworkXNoPath:
        return
    nodes = path[1:-1]
    edges = [view[x][y] for x, y in pairwise(nodes)]
    widths = [e["width"] for e in edges if "width" in e]
    if not widths:
        return
    via_ids = [e["via"] for e in edges if "via" in e]
    span = math.dist(start["xy"], end["xy"])
    data.update(
        evidence="TRACE_CHAIN",
        length_mm=length * _MM,
        detour=length / span if span else None,
        min_trace_width_mm=min(widths) * _MM,
        layers=list(dict.fromkeys(n[0] for n in nodes)),
        via_count=len(via_ids),
        via_ids=via_ids,
        trace_ids=[e["trace"] for e in edges if "trace" in e],
    )


def _branch(start: Row, end: Row, pads: list[Row], layers: dict[str, int], shapes: Row) -> Row:
    """沿用 kelvin_guard 的切盘回溯，但以归档实线和实铺铜核对，绝不增补试布线。"""
    if "face" not in start or "face" not in end or start["layers"] != end["layers"]:
        return dict(isolated=None, reason="取样端点跨层或焊盘精确铜形不可核实")
    net = start["net"]
    layer = layers[start["layers"][0]]
    source, target = start["face"], end["face"]
    if source.intersects(target):
        return dict(isolated=None, reason="取样端点铜形重叠")
    parts = [target]
    parts.extend(a["shape"] for a in shapes["areas"] if a["net"] == net and a["code"] == layer)
    parts.extend(
        sh.LineString(t["points"]).buffer(t["w"] / 2)
        for t in shapes["tracks"]
        if t["net"] == net and t["code"] == layer
    )
    cut = sh.union_all(parts).difference(source)
    branches = [g for g in sh.get_parts(cut) if g.intersection(target).area > 0]
    if len(branches) != 1 or branches[0].intersection(source.boundary).length <= 0:
        return dict(isolated=None, reason="切去源盘后无法确认取样单独直达")
    branch = branches[0]
    others = []
    for p in pads:
        if p is start or p is end or p["net"] != net or start["layers"][0] not in p["layers"]:
            continue
        other = p.get("face")
        if other is None and p.get("box"):
            other = sh.box(*p["box"])
        if other is None or branch.intersects(other):
            others.append(p["pin"])
    vias = [
        v["id"]
        for v in shapes["vias"]
        if v["net"] == net
        and layer not in v["excluded"]
        and branch.distance(sh.Point(v["at"])) <= v["d"] / 2
    ]
    return dict(
        isolated=not (others or vias),
        area_mm2=branch.area * _MM**2,
        other_contacts=sorted(others),
        via_ids=sorted(vias),
    )


def _check(
    link: Row,
    row: Row,
    index: dict[str, list[Row]],
    pads: list[Row],
    layers: dict[str, int],
    shapes: Row,
    graphs: dict[str, Any],
) -> None:
    a, b = index[link["source"]], index[link["target"]]
    row.update(source_pads=len(a), target_pads=len(b), connected=None)
    if len(a) != 1 or len(b) != 1:
        row["issues"].append(
            "ENDPOINT_AMBIGUOUS" if len(a) > 1 or len(b) > 1 else "ENDPOINT_MISSING"
        )
        return
    start, end = a[0], b[0]
    net = start["net"]
    row.update(
        source_net=net, target_net=end["net"], distance_mm=math.dist(start["xy"], end["xy"]) * _MM
    )
    if not net or net != end["net"] or net != link.get("net", net):
        row["issues"].append("NET_MISMATCH")
        return
    if not start["radius"] or not end["radius"]:
        row["issues"].append("PAD_UNVERIFIED")
        return
    graph = graphs[net]
    islands = graph.graph.get("islands", {})
    island = islands.get(start["key"])
    if island is None or island != islands.get(end["key"]):
        row["issues"].append("COPPER_PATH_NOT_PROVEN")
        return
    without_fill = graph.graph.get("without_fill", islands)
    row.update(
        connected=True,
        evidence="COPPER_CHAIN",
        connected_without_fill=start["key"] in without_fill
        and without_fill[start["key"]] == without_fill.get(end["key"]),
    )
    _trace(row, start, end, graph, layers)
    if row["evidence"] == "COPPER_CHAIN":
        row["unmeasured"] = ["length_mm", "detour", "via_count", "layers"]
    if link["kind"] == "sense":
        branch = _branch(start, end, pads, layers, shapes)
        row["branch"] = branch
        if branch["isolated"] is not True:
            row["issues"].append(
                "SHARED_SENSE_BRANCH" if branch["isolated"] is False else "SENSE_UNVERIFIED"
            )
    for key, metric in _LIMITS.items():
        if key in link:
            if row.get(metric) is None:
                row["issues"].append(metric.upper() + "_UNVERIFIED")
            elif row[metric] > link[key]:
                row["issues"].append(metric.upper() + "_EXCEEDED")


def audit_paths(archive: Path, config: dict[str, Any]) -> dict[str, Any]:
    """只给 source、target 即可查一路。多路用 links；可选 kind、net 和测量上限。"""
    return _audit_paths(BoardRead(archive), config)


def _audit_paths(archive: BoardRead, config: Row) -> Row:
    issues: list[Row] = []
    details: list[Row] = []
    identity: Row = {}
    try:
        links = _links(config)
        identity, pads, layers, shapes = _read(archive)
        index: dict[str, list[Row]] = defaultdict(list)
        for pad in pads:
            index[pad["pin"]].append(pad)
        nets = {
            p["net"]
            for link in links
            for key in ("source", "target")
            for p in index[link[key]]
            if p["net"]
        }
        graphs = _contacts(pads, layers, shapes, nets)
        issues.extend(_foreign_contacts(pads, layers, shapes, nets))
        if shapes["issues"]:
            issues.append(dict(issue="COPPER_INCOMPLETE", reasons=shapes["issues"][:8]))
        for link in links:
            row: Row = dict(link, issues=[])
            _check(link, row, index, pads, layers, shapes, graphs)
            details.append(row)
            issues.extend(dict(issue=code, name=link["name"]) for code in row["issues"])
        for a, b in combinations(details, 2):
            shared = sorted(set(a.get("trace_ids", [])) & set(b.get("trace_ids", [])))
            if shared:
                a.setdefault("shared_traces", []).append(dict(name=b["name"], ids=shared))
                b.setdefault("shared_traces", []).append(dict(name=a["name"], ids=shared))
    except (
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        OSError,
        OverflowError,
        BadZipFile,
        sh.errors.GEOSException,
    ) as exc:
        issues.append(dict(issue="PATH_UNVERIFIED", reason=str(exc)))
    ok = bool(details) and not issues
    return dict(
        ok=ok,
        status="CHECKED" if ok else "REVIEW",
        identity=identity,
        issues=issues,
        details=details,
        scope=_SCOPE,
    )
