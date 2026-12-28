"""按原理图功能脚与同版 PCB 实接焊盘追踪供电域。支路仅是端点对照。"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, NamedTuple

from eda_agent.eda_adapter.schematic_router import is_ground_net, is_power_net
from eda_agent.pcb_organizer.generic_board import _is_two_pin_capacitor
from eda_agent.safe_executor.connector_groups import _connector
from eda_agent.safe_executor.return_review import _archive_edges, _endpoints, _leg

Row = dict[str, Any]
_POWER = re.compile(r"(?:[ADP]?V(?:CC|DD)|V(?:IN|BAT|BUS|M|SYS))\d*$")
_SWITCH = re.compile(r"(?:PH|SW|LX|PHASE)\d*$")
_INPUT = re.compile(r"(?:^|[_\W])(?:IN|INPUT|HOST|电源输入)(?:[_\W]|$)", re.I)


class _Feed(NamedTuple):
    pad: Row
    owner: str
    reason: str
    switch: Row | None = None


def _pins(
    board: Row, views: list[Row], warnings: list[str]
) -> tuple[dict[str, Row], list[Row], list[Row]]:
    """只用位号、脚号和网络相符的符号脚，未标网的原理图沿用 PCB 网。"""
    counts = Counter(c.get("des") for c in board.get("components", []))
    parts = {
        c["des"]: c for c in board.get("components", []) if c.get("des") and counts[c["des"]] == 1
    }
    if len(parts) != sum(counts.values()):
        warnings.append("跳过位号重复或缺失的器件")
    schematic: dict[str, list[Row]] = defaultdict(list)
    for view in views:
        if view.get("id") == "pcb":
            continue
        for comp in view.get("components", []):
            for pin in comp.get("pads", []):
                schematic[f"{comp.get('ref')}.{pin.get('pin')}"].append(pin)
    geometry = _endpoints(
        dict(components=list(parts.values()), standalone_pads=board.get("standalone_pads", []))
    )
    points: dict[str, list[Row]] = defaultdict(list)
    for endpoint in geometry:
        points[endpoint["pin"]].append(endpoint)
    pads = []
    for ref, comp in parts.items():
        by_number: dict[str, list[Row]] = defaultdict(list)
        for raw in comp.get("pads", []):
            by_number[str(raw.get("num") or "")].append(raw)
        for num, physical in by_number.items():
            nets = {p.get("net") for p in physical}
            ids = {p.get("id") for p in physical}
            key = f"{ref}.{num}"
            if (
                len(nets) > 1
                or any(p.get("net_conflict") for p in physical)
                or (len(physical) > 1 and (len(ids) != len(physical) or not all(ids)))
            ):
                warnings.append(f"{key} 同脚铜盘异网或身份不完整，跳过该脚")
                continue
            net = next(iter(nets))
            if not net or not num:
                continue
            symbol = schematic[key]
            names = {str(p.get("name") or "").strip().upper() for p in symbol}
            stale = any(
                p.get("connected") is False or (p.get("net") and p["net"].upper() != net.upper())
                for p in symbol
            )
            if stale or len(names) > 1:
                warnings.append(f"{key} 重号或图板网络不一致，跳过该脚")
                continue
            pads.append(
                dict(
                    points[key][0] if points[key] else {},
                    physical=points[key],
                    des=ref,
                    num=num,
                    net=net,
                    pin=key,
                    name=next(iter(names), ""),
                )
            )
    return parts, pads, geometry


def _converters(
    parts: dict[str, Row], by_ref: dict[str, list[Row]], warnings: list[str]
) -> dict[str, list[_Feed]]:
    result: dict[str, list[_Feed]] = defaultdict(list)
    for ref, pins in by_ref.items():
        vin = {p["net"] for p in pins if re.fullmatch(r"VIN\d*", p["name"])}
        if not vin:
            continue
        upstream = "、".join(sorted(vin))
        outputs = set()
        for pin in pins:
            net = pin["net"]
            if net in vin or is_ground_net(net):
                continue
            if re.fullmatch(r"VOUT\d*", pin["name"]) and net not in outputs:
                outputs.add(net)
                result[net].append(
                    _Feed(pin, ref, f"{upstream} 经 {ref} 转换，{pin['pin']} 的 VOUT 接 {net}")
                )
            if not _SWITCH.fullmatch(pin["name"]):
                continue
            found = False
            for coil, ends in by_ref.items():
                meta = str(parts[coil].get("val") or "")
                if len(ends) != 2 or not re.search(r"\d\s*[npµμum]?H\b|电感", meta, re.I):
                    continue
                a, b = ends if ends[0]["net"] == net else ends[::-1]
                if a["net"] != net or b["net"] == net or is_ground_net(b["net"]) or b["net"] in vin:
                    continue
                found = True
                reason = (
                    f"{upstream} 经 {ref}，{pin['pin']} 的 {pin['name']} 通过 {net} 接 {a['pin']}，"
                    f"电感另一端 {b['pin']} 接 {b['net']}"
                )
                result[b["net"]].append(_Feed(b, ref, reason, pin))
            if not found:
                warnings.append(f"{pin['pin']} 的 {net} 未核实串接电感及输出网")
    return result


def _branches(
    feed: _Feed,
    ret: str,
    loads: list[Row],
    by_ref: dict[str, list[Row]],
    pads: list[Row],
    graphs: dict[str, Any],
) -> list[Row]:
    def nearest(ref: str, net: str, origin: Row) -> Row | None:
        return min(
            (dict(p, **point) for p in by_ref[ref] if p["net"] == net for point in p["physical"]),
            key=lambda p: (not is_ground_net(p["name"]), math.dist(p["xy"], origin["xy"])),
            default=None,
        )

    start = feed.pad
    if "xy" not in start:
        return []
    end = nearest(feed.owner, ret, start)
    result = []
    for load in loads:
        ref = load["ref"]
        if ref in (feed.owner, start["des"]):
            continue
        target = nearest(ref, start["net"], start)
        if not target:
            continue
        back = nearest(ref, ret, target)
        legs = [_leg(start, target, pads, graphs)]
        returning = []
        if back and end:
            returning = [back["pin"], end["pin"]]
            legs.append(_leg(back, end, pads, graphs))
        facts = []
        for name, leg in zip(("供电", "回流"), legs, strict=False):
            if leg["trace_status"] == "TRACE_CHAIN":
                facts.append(f"{name}明线 {leg['line_length_mm']} mm")
            elif leg["trace_status"] == "COPPER_CHAIN":
                facts.append(f"{name}归档同网铜形相连")
            else:
                facts.append(f"{name}直距 {leg['distance_mm']} mm，明线未证实")
        if not returning:
            facts.append("缺少同域直接回流端点")
        obstacles = sorted({p for leg in legs for p in leg.get("projection_obstacles", [])})
        result.append(
            dict(
                supply=[start["pin"], target["pin"]],
                returning=returning,
                evidence="，".join(facts),
                obstacles=obstacles,
            )
        )
    return result


def power_review(board: Row, source: Path, views: list[Row]) -> Row:
    """实读几何仅用于基线复核。独立输出不并域，不跨接不同参考地。"""
    warnings: list[str] = []
    parts, pads, geometry = _pins(board, views, warnings)
    by_ref: dict[str, list[Row]] = defaultdict(list)
    by_net: dict[str, list[Row]] = defaultdict(list)
    for pad in pads:
        by_ref[pad["des"]].append(pad)
        by_net[pad["net"]].append(pad)
    ports = {ref for ref, comp in parts.items() if _connector(comp)}
    returns = {p["net"] for p in pads if is_ground_net(p["name"])}
    if any("xy" not in p for p in pads):
        warnings.append("部分焊盘缺少几何信息，未评估对应支路")
    converters = _converters(parts, by_ref, warnings)
    chips = {feed.owner for feeds in converters.values() for feed in feeds}
    supplies = {p["net"] for p in pads if _POWER.fullmatch(p["name"])}
    for ref in ports:
        pins = by_ref[ref]
        if len(pins) == 2 and any(is_ground_net(p["net"]) for p in pins):
            supplies.update(p["net"] for p in pins if is_power_net(p["net"]))
    rails = {n for n in supplies | converters.keys() if n not in returns and not is_ground_net(n)}
    graphs: dict[str, Any] = {}
    if rails and any(board.get("routing_summary", {}).values()):
        try:
            graphs, _ = _archive_edges(
                board, source, rails | returns | {n for n in by_net if is_ground_net(n)}
            )
        except (ValueError, OSError, KeyError, TypeError, IndexError):
            warnings.append("原始归档铜线证据不足，仅对照焊盘端点")
    domains = []
    assigned: set[str] = set()
    for rail in sorted(rails, key=lambda n: (n in converters, n)):
        pins = by_net[rail]
        refs = sorted({p["des"] for p in pins})
        feeds = converters.get(rail, [])
        sources = {f.pad["des"] for f in feeds}
        controls = {f.owner for f in feeds}
        terminals = [ref for ref in refs if ref in ports]
        if not feeds:
            marked = [r for r in terminals if _INPUT.search(str(parts[r].get("val") or ""))]
            candidates = marked or [
                r
                for r in terminals
                if not re.search(
                    r"(?:^|[_\W])(?:OUT|OUTPUT|电源输出)(?:[_\W]|$)",
                    str(parts[r].get("val") or ""),
                    re.I,
                )
            ]
            if len(candidates) == 1:
                ref = candidates[0]
                src = next(p for p in pins if p["des"] == ref)
                sources.add(ref)
                feeds = [_Feed(src, ref, f"{src['pin']} 为外部供电候选，方向待核")]
        functions = [p for p in pins if _POWER.fullmatch(p["name"])]
        reasons = [f.reason for f in feeds]
        if functions:
            reasons.append("实接 " + "、".join(f"{p['pin']} {p['name']}" for p in functions[:4]))
        if len(feeds) != 1:
            warnings.append(f"{rail} 来源未唯一确定，未推断供电方向")
        # 功能脚与外接口限定参考地。不同域的地不能凭名称接在一起。
        grounds = {
            p["net"]
            for ref in set(terminals) | controls | {p["des"] for p in functions}
            for p in by_ref[ref]
            if p["net"] in returns or is_ground_net(p["net"])
        }
        ret = next(iter(grounds)) if len(grounds) == 1 else ""
        if not ret:
            warnings.append(f"{rail} 无唯一参考地，无法确认回流")
        members = []
        for ref in refs:
            direct = [p for p in pins if p["des"] == ref]
            if ref in controls:
                role = "转换输出"
            elif ref in sources:
                role = "输出电感" if ref not in ports else "供电接口候选"
            elif ref in ports:
                role = "供电接口"
            elif ref in chips and any(p["name"].startswith("VIN") for p in direct):
                role = "转换输入"
            elif any(p in functions for p in direct):
                role = "负载供电脚"
            elif _is_two_pin_capacitor(parts[ref]) and any(p["net"] == ret for p in by_ref[ref]):
                role = "并联电容"
            elif any(p["name"] == "VREF" for p in direct):
                role = "参考电压"
            else:
                role = "同网支路"
            members.append(dict(ref=ref, role=role, pins=sorted(p["num"] for p in direct)))
        for feed in feeds:
            if feed.switch:
                members.append(dict(ref=feed.owner, role="转换开关脚", pins=[feed.switch["num"]]))
        assigned.update(m["ref"] for m in members)
        branches = (
            _branches(feeds[0], ret, members, by_ref, geometry, graphs) if len(feeds) == 1 else []
        )
        domain = dict(
            net=rail,
            ground=ret,
            reason="。".join(reasons) or "双脚接口实接供电与地网",
            members=members,
            branches=branches,
        )
        if len(feeds) == 1 and feeds[0].switch:
            domain["switch_net"] = feeds[0].switch["net"]
        domains.append(domain)
    for ref, pins in by_ref.items():
        if len(pins) == 2 and {p["name"] for p in pins} in ({"A", "K"}, {"+", "-"}):
            positive, negative = sorted(pins, key=lambda p: p["name"] not in ("A", "+"))
            if positive["net"] != negative["net"] and {positive["net"], negative["net"]} <= rails:
                warnings.append(
                    f"{ref} 跨接 {positive['net']} 与 {negative['net']}，需核对方向及可能的并供路径"
                )
        outputs = [p for p in pins if p["name"] in {"OUT1", "OUT2"}]
        if len(outputs) != 2 or not any(p["name"] == "VM" for p in pins):
            continue
        for port in sorted(ports):
            pair = [p for p in by_ref[port] if p["net"] in {o["net"] for o in outputs}]
            if len({p["net"] for p in pair}) == 2:
                warnings.append(
                    f"{ref} 至 {port} 的 {'、'.join(p['net'] for p in pair)} 为桥式负载候选，两线互为路径，接口地不可当作电机回线"
                )
    if domains:
        warnings.append(
            "按基线焊盘中心复核。异网焊盘投影仅提示占道，直距不证明布通，未核实地平面连续性与载流能力"
        )
    else:
        warnings.append("缺少可核实的供电脚或接口配对，未确认电源域")
    names = {p["pin"]: p["name"] for p in pads if p["name"] and p["name"] != p["num"].upper()}
    return dict(
        domains=domains,
        unknown=sorted(parts.keys() - assigned),
        warnings=warnings,
        pin_names=names,
        multi_pads={
            p["pin"]: [
                dict(id=point["key"][1], xy=point["xy"])
                for point in p["physical"]
                if point.get("key")
            ]
            for p in pads
            if len(p["physical"]) > 1
        },
    )
