"""物理层归档铜形与局部筛查。坐标为原生 mil，线距与覆盖长度对外报 mm。"""

from __future__ import annotations

import itertools
import math
import re
from collections import defaultdict
from typing import Any

import shapely as sh  # type: ignore[import-untyped]

from eda_agent.eda_adapter.records import Document
from eda_agent.pcb_organizer.archive_copper import copper_shapes

Row = dict[str, Any]
_MM = 0.0254
_GND = re.compile(r"(?:[ADP]?GND|VSS[A-D]?)\d*$")
_FAST = re.compile(r"(?:[HL](?:IN|O|G|OUT)|SW|CLK|PWM|SCK|SCL|PH|LX|\d+[AY])\d*$")
_SENSE = re.compile(r"(?:[+-]IN[A-D]?|IN[A-D]?\d*[-+]|ISEN|VREF|ADC|[A-Z]*FAULT)\d*$")


def _roles(board: Row, power: Row) -> tuple[set[str], set[str], set[str]]:
    """以原理图功能脚与板端实网共同做候选标注，不给未识别的网推断电气功能。"""
    names = power.get("pin_names", {})
    grounds: set[str] = set()
    fast: set[str] = set()
    sense: set[str] = set()
    for part in board.get("components", []):
        for pad in part["pads"]:
            net = pad["net"]
            pin = names.get(f"{part['des']}.{pad['num']}", "")
            if not net or not pin or pad.get("net_conflict"):
                continue
            if _GND.fullmatch(pin) or (pin == "COM" and _GND.fullmatch(net.upper())):
                grounds.add(net)
            if _FAST.fullmatch(pin):
                fast.add(net)
            if _SENSE.fullmatch(pin):
                sense.add(net)
    return grounds, fast - grounds, sense - grounds


def _straight(traces: list[Row]) -> list[Row]:
    """合并同宽、同网、同层的连续共线小段。拐角和分支均截断统计。"""
    groups: dict[tuple[str, int, float], list[Any]] = defaultdict(list)
    for t in traces:
        if t["kind"] == "LINE" and t["net"] and t["points"][0] != t["points"][-1]:
            groups[t["net"], t["code"], t["w"]].append(t["points"])
    result = []
    for (net, code, width), items in groups.items():
        merged = sh.line_merge(sh.MultiLineString(items))
        for line in sh.get_parts(merged):
            xy = line.simplify(0.001).coords
            for a, b in itertools.pairwise(xy):
                d = math.dist(a, b)
                if d > 0:
                    result.append(
                        dict(
                            net=net,
                            code=code,
                            w=width,
                            line=sh.LineString([a, b]),
                            a=a,
                            b=b,
                            u=((b[0] - a[0]) / d, (b[1] - a[1]) / d),
                            length=d,
                        )
                    )
    return result


def _parallel(rows: list[Row], fast: set[str], sensitive: set[str]) -> list[Row]:
    """按中心线投影取连续并行区间。只把几何邻近标作待复核，不能换算干扰量。"""
    if not rows:
        return []
    tree = sh.STRtree([r["line"] for r in rows])
    largest = max(t["w"] for t in rows)
    pairs = []
    for i, t in enumerate(rows):
        if t["length"] * _MM < 0.50:
            continue
        x, y = t["a"]
        vx, vy = t["u"]
        for j in tree.query(
            t["line"], predicate="dwithin", distance=0.6 / _MM + (largest + t["w"]) / 2
        ):
            z = rows[j]
            if j <= i or z["code"] != t["code"] or t["net"] == z["net"]:
                continue
            if abs(vx * z["u"][1] - vy * z["u"][0]) > 0.0001:
                continue
            ends = sorted((px - x) * vx + (py - y) * vy for px, py in (z["a"], z["b"]))
            lo, hi = max(0.0, ends[0]), min(t["length"], ends[1])
            if (hi - lo) * _MM < 0.50:
                continue
            gap = (t["line"].distance(z["line"]) - (t["w"] + z["w"]) / 2) * _MM
            if gap > 0.60:
                continue
            mid = (lo + hi) / 2
            first = [x + mid * vx, y + mid * vy]
            second = list(z["line"].interpolate(z["line"].project(sh.Point(first))).coords[0])
            nets = {t["net"], z["net"]}
            pairs.append(
                dict(
                    kind="parallel",
                    code=t["code"],
                    net=t["net"],
                    other=z["net"],
                    at=first,
                    pins=[first, second],
                    axis=[vx, vy],
                    gap_mm=round(gap, 4),
                    length_mm=round((hi - lo) * _MM, 4),
                    priority=int(bool(nets & fast)) + int(bool(nets & sensitive)),
                )
            )
    return sorted(pairs, key=lambda a: (-a["priority"], -a["length_mm"] / max(0.02, a["gap_mm"])))


def _reference(
    shapes: Row, order: list[int], rows: list[Row], grounds: set[str]
) -> tuple[list[Row], list[Row]]:
    """在信号层相邻的实铺地面逐网检查。不同地禁止拼接为一张连续参考面。"""
    planes: dict[int, dict[str, list[Any]]] = defaultdict(lambda: defaultdict(list))
    for area in shapes["areas"]:
        if area["net"] in grounds and area["kind"] == "POURED":
            planes[area["code"]][area["net"]].append(area["shape"])
    refs = {
        layer: {net: sh.union_all(polys) for net, polys in groups.items()}
        for layer, groups in planes.items()
    }
    adjacent = {
        code: [layer for layer in order if layer in refs and abs(order.index(layer) - i) == 1]
        for i, code in enumerate(order)
    }
    gaps = []
    for item in rows:
        if item["length"] * _MM < 0.40:
            continue
        line = item["line"]
        for layer in adjacent[item["code"]]:
            # 单根线只与实际投影覆盖最广的同一张地面比较。完全不在任何地面上时不猜域。
            candidates = refs[layer]
            lengths = {n: line.intersection(p).length for n, p in candidates.items()}
            chosen = max(lengths, key=lengths.__getitem__)
            if lengths[chosen] == 0:
                continue
            for gap in sh.get_parts(line.difference(candidates[chosen])):
                if gap.length * _MM < 0.40:
                    continue
                point = list(gap.interpolate(0.5, normalized=True).coords[0])
                others = [
                    n
                    for n, p in candidates.items()
                    if n != chosen and gap.intersection(p).length > 0
                ]
                gaps.append(
                    dict(
                        kind="reference",
                        net=item["net"],
                        other=chosen,
                        code=item["code"],
                        reference=layer,
                        crossed=others,
                        at=point,
                        pins=[point],
                        segment=[list(gap.coords[0]), list(gap.coords[-1])],
                        length_mm=round(gap.length * _MM, 4),
                    )
                )
    via_gaps: list[Row] = []
    if len(planes) < 2:
        return gaps, via_gaps
    # 只有相同信号网与过孔在两层均有铜线接触，才判断存在换层。
    tree = sh.STRtree([row["line"] for row in rows])
    width = max((t["w"] for t in rows), default=0.0)
    # 同一地孔与同一层参考面的接触只需核一次，多个信号孔可共享该证据。
    return_vias: dict[str, list[tuple[Row, set[int]]]] = defaultdict(list)
    for via in shapes["vias"]:
        net = via["net"]
        if net in grounds:
            point = sh.Point(via["at"])
            present = {
                layer
                for layer, planes_by_net in refs.items()
                if net in planes_by_net
                and layer not in via["excluded"]
                and planes_by_net[net].distance(point) < via["d"] / 2
            }
            if len(present) >= 2:
                return_vias[net].append((via, present))
    for via in shapes["vias"]:
        if not via["net"] or via["net"] in grounds:
            continue
        point = sh.Point(via["at"])
        contact = {
            rows[i]["code"]
            for i in tree.query(point, predicate="dwithin", distance=(via["d"] + width) / 2)
            if rows[i]["net"] == via["net"]
            and rows[i]["code"] not in via["excluded"]
            and rows[i]["line"].distance(point) < (via["d"] + rows[i]["w"]) / 2
        }
        if len(contact) < 2:
            continue
        for a, b in itertools.combinations(sorted(contact, key=order.index), 2):
            if set(adjacent[a]) & set(adjacent[b]):
                continue
            for ra, rb in itertools.product(adjacent[a], adjacent[b]):
                for net in sorted(refs[ra].keys() & refs[rb].keys()):
                    # 有本孔避让环时以邻近地面为准，缺少共同域不强行给出跨域结论。
                    surfaces = [refs[layer][net] for layer in (ra, rb)]
                    if any(p.distance(point) * _MM > 0.85 for p in surfaces):
                        continue
                    distances = [
                        (math.dist(via["at"], v["at"]) * _MM, v["at"])
                        for v, present in return_vias[net]
                        if {ra, rb} <= present
                    ]
                    nearest, neighbor = min(distances, default=(math.inf, None))
                    if nearest > 1.5:
                        via_gaps.append(
                            dict(
                                kind="via",
                                net=via["net"],
                                code=a,
                                to=b,
                                other=net,
                                reference=ra,
                                reference_to=rb,
                                at=via["at"],
                                pins=[via["at"]],
                                nearest=neighbor,
                                radius_mm=1.5,
                                distance_mm=round(nearest, 3) if math.isfinite(nearest) else None,
                            )
                        )
    return (
        sorted(gaps, key=lambda r: (not r["crossed"], -r["length_mm"])),
        sorted(via_gaps, key=lambda r: -(r["distance_mm"] or math.inf)),
    )


def _drawing(polygon: Any) -> str:
    # 只写数值命令，SVG 坐标反转 Y 一次，保留孔洞。模型计算不使用画布舍入坐标。
    return "".join(
        "M" + " ".join(f"{x:.2f},{-y:.2f}" for x, y in r.coords) + "Z"
        for r in (polygon.exterior, *polygon.interiors)
    )


def archive_copper(host: Document, board: Row, stack: Row, power: Row | None = None) -> Row:
    codes = stack.get("codes", [])
    names = dict(zip(codes, stack.get("layers", []), strict=True))
    roles = dict(zip(codes, stack.get("roles", []), strict=True))
    active = {code for code in names if roles[code] in ("TOP", "SIGNAL", "BOTTOM")}
    pads = [dict(p, layer=names.get(p["layer_id"], "")) for p in board.get("standalone_pads", [])]
    summary = board.get("copper_summary", {})
    result: Row = dict(
        layers=list(names.values()),
        codes=codes,
        pads=pads,
        summary=summary,
        tracks=[],
        fills=[],
        vias=[],
        issues=[],
        risks=[],
        references=[],
    )
    if not active or board.get("pcb_doc_uuid") != host.uuid:
        result["issues"].append("铜层或主板身份不明，未叠加线路")
        return result
    shapes = copper_shapes(host, active)
    issues = shapes["issues"]
    issues.extend(f"层 {code} 极性未支持，未推断实铜" for code in codes if code not in active)
    issues.extend(f"{p['id']} · {p['issue']}" for p in pads if p.get("issue"))
    grounds, fast, sensitive = _roles(board, power or {})
    result["references"] = sorted(grounds)
    probes: dict[str, list[str]] = defaultdict(list)
    for part in board.get("components", []):
        for pad in part["pads"]:
            label = f"{part['des']}.{pad['num']}"
            function = (power or {}).get("pin_names", {}).get(label, "")
            if function and pad["net"] in fast | sensitive and not pad.get("net_conflict"):
                probes[pad["net"]].append(f"{label} {function}")
    result["probe_pins"] = dict(probes)
    if not grounds:
        issues.append("没有核实到接地功能脚，参考面和回流孔待查")
    signals = [t for t in shapes["tracks"] if t["net"] not in grounds]
    straight = _straight(signals)
    parallel = _parallel(straight, fast, sensitive)
    gaps, vias = _reference(shapes, codes, straight, grounds)
    # 各类单独排序，防止大量短并行段淹没跨缝或换层位置。
    key_sites: dict[tuple[Any, ...], list[int]] = defaultdict(list)
    risks: list[Row] = []
    for group in (parallel, gaps, vias):
        for entry in group:
            entry["layer"] = names[entry["code"]]
            if "reference" in entry:
                entry["reference_layer"] = names[entry["reference"]]
                if "reference_to" in entry:
                    entry["reference_to_layer"] = names[entry["reference_to"]]
                    entry["to_layer"] = names[entry["to"]]
                entry["priority"] = 2 if entry["net"] in sensitive else int(entry["net"] in fast)
        group.sort(key=lambda r: -r["priority"])
        for entry in group:
            nets = tuple(sorted((entry["net"], entry["other"])))
            identity = (entry["kind"], entry["code"], entry.get("reference"), entry.get("to"), nets)
            key_sites[identity].append(len(risks))
            risks.append(entry)
    for tr in shapes["tracks"]:
        tr["layer"] = names[tr["code"]]
    for area in shapes["areas"]:
        area["layer"] = names[area["code"]]
        area["path"] = _drawing(area.pop("shape"))
    result.update(
        tracks=shapes["tracks"],
        fills=shapes["areas"],
        vias=shapes["vias"],
        issues=issues,
        risks=risks,
        risk_groups=list(key_sites.values()),
        scope="归档正片几何初筛。连续直线并行至少 0.5 mm 且边距不超过 0.6 mm。相邻地面投影缺口至少 0.4 mm。同域换层地孔筛查半径 1.5 mm。阈值仅用于定位，未检查圆弧并行、磁耦合和真实阻抗。",
    )
    return result
