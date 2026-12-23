"""依据模块内引脚和网络给出布局建议。只读推断，不改变分区或验证等级。"""

from __future__ import annotations

import re
from collections import defaultdict
from decimal import Decimal

import contracts as c
from eda_agent.pcb_organizer.board_channels import _BRIDGE_OUT, _PHASE, _SUPPLY
from eda_agent.pcb_organizer.layout_preview import _is_connector_part

from .hierarchy import Row, Topology

_CAP = re.compile(r"(\d*\.?\d+)\s*([pnuµμm]?)f", re.I)
_SCALE = {"p": -12, "n": -9, "u": -6, "μ": -6, "m": -3, "": 0}
_KINDS = {
    "ind": "电感",
    "cap": "电容",
    "res": "电阻",
    "diode": "二极管",
    "connector": "外部接口",
    "passive": "无源件",
}


def _farads(value: str) -> Decimal | None:
    match = _CAP.fullmatch(value.strip())
    if match and len(match[1]) <= 32:
        # 保留十进制有效位，100 nF 和 0.1 µF 必须相等。
        farads = Decimal(f"{match[1]}e{_SCALE[match[2].casefold()]}")
        return farads if farads > 0 else None
    return None


def add_design_notes(t: Topology, modules: list[Row], review: Row | None) -> None:
    """一次建索引。只在同一模块内匹配作用域网络键，显示名只用于输出。"""
    rejected = {
        r["uid"]
        for r in t.resources
        if r["ownership_status"] != "RESOLVED_TOPOLOGY" or r["module_uid"] != t.owner.get(r["uid"])
    }
    rejected.update(r.component_unique_id for r in t.partition.ambiguous_components)
    conflicts = {
        r["uid"] for r in (review or {}).get("instances", []) if r["binding"] == "CONFLICT"
    }
    conflicts.update(
        p.component_unique_id
        for p in t.graph.pads.values()
        if p.match_state == c.EndpointMatchState.CONFLICT
    )
    for k in t.members:
        if t.graph.nets[k].has_conflict:
            conflicts.update(t.members[k])
    for pk in t.ambiguous_pins:
        if pk in t.graph.pins:
            conflicts.add(t.graph.pins[pk].component_unique_id)
    for module in modules:
        anchor = module.get("anchor_uid")
        members = {u for group in module["sub_groups"].values() for u in group}
        evidence = module["function_evidence"]
        if not anchor or anchor not in members:
            evidence["design"] = {
                "pending": sorted(t.graph.components[u].designator for u in members)
            }
            continue
        pending = members & (rejected | conflicts)
        for u in members:
            if any(p.net_conflict or p.geometry_conflict for p in t.pins[u]):
                pending.add(u)
        if anchor in pending:
            evidence["hint"] = "核心归属或接网待核"
            evidence["design"] = {
                "pending": sorted(t.graph.components[u].designator for u in members)
            }
            continue
        labels: dict[str, set[str]] = defaultdict(set)
        for p in t.pins[anchor]:
            if p.pin_name and p.pin_key in t.pin_net:
                labels[p.pin_name.strip().upper()].add(t.pin_net[p.pin_key])
        pins = {name: next(iter(keys)) for name, keys in labels.items() if len(keys) == 1}
        design = _describe(t, anchor, members - pending, pins)
        if pending:
            design["pending"] = sorted(t.graph.components[u].designator for u in pending)
        if hint := design.pop("hint", None):
            evidence["hint"] = hint
        if design:
            evidence["design"] = design


def _describe(t: Topology, anchor: str, members: set[str], pins: dict[str, str]) -> Row:
    """回路按器件端点给出，先处理旁路和换流，再安排采样、反馈及外部口。"""
    names = {u: t.graph.components[u].designator for u in members}
    nets = t.nets
    others = sorted(members - {anchor}, key=names.__getitem__)
    kinds = {u: t.kind[u] for u in members}
    for u in members:
        if kinds[u] == "other" and _is_connector_part(dict(t.parts.get(u, {}), des="")):
            kinds[u] = "connector"
    functions = {u: _KINDS.get(kinds[u], "待核") for u in members}
    priorities: list[Row] = []
    design: Row = {}

    def path(action: str, peers: list[str], keys: set[str]) -> None:
        if peers:
            priorities.append(
                dict(
                    action=action,
                    parts=sorted(names[u] for u in peers),
                    pins={label: t.name(k) for label, k in sorted(pins.items()) if k in keys},
                    nets=sorted(t.name(k) for k in keys),
                )
            )

    def between(kind: str, a: str, b: str) -> list[str]:
        return [u for u in others if kinds[u] == kind and nets[u] == {a, b} and a != b]

    ground = nets[anchor] & t.ground
    outputs = {k for label, k in pins.items() if _BRIDGE_OUT.fullmatch(label)}
    sense = {k for label, k in pins.items() if re.fullmatch(r"ISEN(?:SE)?\d*|SHUNT|CS", label)}
    feeds = {k for label, k in pins.items() if _SUPPLY.fullmatch(label)} - ground
    motor = {k for label, k in pins.items() if label in ("VM", "VMOT", "PVIN")} - ground
    phases = {k for label, k in pins.items() if _PHASE.fullmatch(label)}
    feedback = {k for label, k in pins.items() if label in ("FB", "VFB", "VSENSE", "ADJ")}
    bridge = (
        bool(motor and ground)
        and len(outputs) == 2
        and not outputs & (feeds | ground)
        and bool((sense - outputs - feeds) or {"IN1", "IN2"} <= pins.keys())
    )
    if bridge:
        functions[anchor] = "桥式驱动候选"
    elif (
        {"VIN", "VOUT"} <= pins.keys()
        and pins["VIN"] != pins["VOUT"]
        and ground
        and ({pins["VIN"], pins["VOUT"]} <= feeds)
    ):
        functions[anchor] = "稳压/转换候选"

    for rail in sorted(feeds):
        for g in sorted(ground):
            caps = between("cap", rail, g)
            if not caps:
                continue
            # 同轨上存在直接连到核心的局部线组时，其他电容不参与就近排序。
            local = [u for u in caps if t.local[u] == {anchor}]
            if any(t.local[u] for u in caps):
                for u in set(caps) - set(local):
                    functions[u] = "同轨电容，局部归属待核"
                caps = local
            values = {u: _farads(t.graph.components[u].value or "") for u in caps}
            known = {v for v in values.values() if v is not None}
            smallest, largest = min(known, default=None), max(known, default=None)
            # 只在同一对电源端点上相对比较标称值，不从封装或绝对阈值推断材质、ESR。
            for u in caps:
                functions[u] = "输出滤波候选" if pins.get("VOUT") == rail else "供电旁路候选"
                if len(known) > 1 and pins.get("VOUT") != rail:
                    if values[u] == smallest:
                        functions[u] = "高频旁路候选"
                    elif values[u] == largest:
                        functions[u] = "储能/旁路候选"
            path(
                "缩小输出滤波回路" if pins.get("VOUT") == rail else "旁路贴近供电脚回地",
                caps,
                {rail, g},
            )

    if bridge:
        for s in sorted(sense - outputs - feeds - ground):
            for g in sorted(ground):
                shunts = between("res", s, g)
                for u in shunts:
                    functions[u] = "低侧采样电阻候选"
                path("采样就近回地，避开输出", shunts, {s, g})
        load = []
        for u in others:
            if kinds[u] == "cap" and nets[u] == outputs:
                functions[u] = "输出跨接电容"
                load.append(u)
            if kinds[u] == "connector" and outputs <= nets[u]:
                functions[u] = "桥输出接口"
                load.append(u)
        path("缩短桥输出，远离控制输入", load, outputs)

    for phase in sorted(phases - feeds - ground):
        coils = [
            u
            for u in others
            if kinds[u] == "ind" and phase in nets[u] and len(nets[u]) == 2 and not nets[u] & ground
        ]
        if not coils or not ground or not feeds:
            continue
        functions[anchor] = "开关功率级候选"
        for u in coils:
            functions[u] = "开关节点电感"
        diodes = []
        for g in sorted(ground):
            for u in between("diode", phase, g):
                ends = {(p.pin_name or "").upper(): t.pin_net.get(p.pin_key) for p in t.pins[u]}
                if ends.get("A") == g and ends.get("K", ends.get("C")) == phase:
                    functions[u] = "续流二极管候选"
                    diodes.append(u)
                else:
                    functions[u] = "开关节点二极管，极性待核"
        path("压缩开关节点与换流回路", coils + diodes, {phase} | ground)
        for boot in sorted(
            {v for k, v in pins.items() if k in ("BOOT", "BST", "BS")} - ground - feeds
        ):
            caps = between("cap", boot, phase)
            for u in caps:
                functions[u] = "自举电容"
            path("自举紧靠芯片", caps, {boot, phase})
        for coil in coils:
            out = next(iter(nets[coil] - {phase}))
            if out in feeds:
                continue
            for g in sorted(ground):
                filters = between("cap", out, g)
                for u in filters:
                    functions[u] = "电感后滤波电容"
                if filters:
                    path("缩短电感后滤波回路", [coil, *filters], {phase, out, g})
                for fb in sorted(feedback - {phase, out} - ground - feeds):
                    upper, lower = between("res", out, fb), between("res", fb, g)
                    if upper and lower:
                        for u in upper + lower:
                            functions[u] = "反馈上臂" if u in upper else "反馈下臂"
                        path("分压靠近反馈脚，远离开关节点", upper + lower, {out, fb, g})

    # 仅识别确有两端支路的串联限流、并联滤波和信号偏置。普通网络不假设为按键或复位。
    core_nets = nets[anchor]
    if len(core_nets) == 2 and not priorities:
        ports = [
            u
            for u in others
            if kinds[u] == "connector" and nets[u] & t.ground and len(nets[u] & core_nets) == 1
        ]
        if ports and core_nets & t.power and not ground and kinds[anchor] != "connector":
            functions[anchor] = "供电串联边界候选"
            path("核实入口方向与通断，预留供回通道", ports, core_nets)
            for u in others:
                if (
                    kinds[u] == "diode"
                    and len(nets[u]) == 2
                    and nets[u] & t.ground
                    and (nets[u] & core_nets & t.power)
                ):
                    functions[u] = "电源对地保护候选"
                    path("缩短保护支路回地", [u], nets[u])
        elif {"A", "K"} <= pins.keys() or {"A", "C"} <= pins.keys():
            for k in sorted(core_nets - t.power - t.ground):
                if len(t.members[k]) != 2:
                    continue
                for u in others:
                    if (
                        kinds[u] == "res"
                        and k in nets[u]
                        and len(nets[u]) == 2
                        and nets[u] != core_nets
                    ):
                        functions[anchor] = "二极管串联支路候选"
                        functions[u] = "串联限流候选"
                        path("缩短串联支路", [u], {k})
        elif len(ground) == 1 and not core_nets & t.power:
            signal = next(iter(core_nets - ground))
            filters = between("cap", signal, next(iter(ground)))
            pulls = [
                u
                for u in others
                if kinds[u] == "res"
                and signal in nets[u]
                and len(nets[u]) == 2
                and nets[u] & t.power
            ]
            for u in filters:
                functions[u] = "对地滤波候选"
            for u in pulls:
                functions[u] = "上拉候选"
            if filters or pulls:
                functions[anchor] = "信号对地支路候选"
                path("滤波与偏置靠近信号端", filters + pulls, core_nets)
    if priorities:
        supply_pins = {
            label: t.name(k)
            for label, k in sorted(pins.items())
            if label == "VREF" or _SUPPLY.fullmatch(label)
        }
        if supply_pins:
            design["pins"] = supply_pins
    if functions[anchor].endswith("候选"):
        design["hint"] = functions[anchor]
    if priorities:
        design["priorities"] = priorities
    design["functions"] = {
        names[u]: functions[u]
        for u in sorted(members, key=names.__getitem__)
        if not (u == anchor and "hint" in design)
    }
    return design
