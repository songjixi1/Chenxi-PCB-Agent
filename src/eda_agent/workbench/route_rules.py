"""工作台试布的逐网线宽与优先级。结果只供试排，不能证明载流。

IPC-2221 外层空气中走线及内层走线的曲线拟合与单位
https://www.digikey.com/en/resources/conversion-calculators/conversion-calculator-pcb-trace-width
图表边界按 0.5 至 3 oz 铜近似取 17.5 至 105 μm，温升 10 至 100 ℃，外层至多 35 A、内层 17.5 A、400 mil
https://www.cirexx.com/trace-width-calculator/
https://docs.kicad.org/8.0/en/pcb_calculator/pcb_calculator.pdf#page=7
实际热设计还须按成品板和环境评估，并复核压降、过孔、缩颈及邻近热源
https://www.ipc.org/TOC/IPC-2152.pdf
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import Any

from .bridge_paths import bridge_paths
from .sense_taps import sense_taps

Row = dict[str, Any]

# 角色下限是本机试布假设，不代表板厂工艺或芯片规格书要求。
_DEFAULTS = {
    "功率路径": (1, 20),
    "敏感反馈": (2, 8),
    "旁路": (3, 12),
    "电源": (4, 16),
    "地回流": (4, 16),
    "普通信号": (5, 8),
}
_ROLES = {
    "power_path": "功率路径",
    "feedback": "敏感反馈",
    "bypass": "旁路",
    "power": "电源",
    "ground": "地回流",
    "signal": "普通信号",
}
_CAP = re.compile(r"^\s*\d+(?:\.\d+)?\s*[pnuµμm]?F\b", re.I)
_RES = re.compile(r"^\s*\d+(?:\.\d+)?\s*(?:[kmg]?(?:Ω|ohms?|R)|[kmg])\b", re.I)


def _classify(pcb: Row, power: Row, bridges: Row) -> dict[str, tuple[str, str]]:
    """从电源域、功能脚和两端器件实接关系取证。保留网名及大小写，不推断载流值。"""
    names = power.get("pin_names", {})
    parts = pcb.get("components", [])
    owners: dict[str, set[str]] = defaultdict(set)
    caps: dict[str, dict[str, str]] = defaultdict(dict)
    resistors: dict[str, dict[str, str]] = defaultdict(dict)
    functions: dict[str, dict[str, tuple[str, str]]] = defaultdict(dict)
    for part in parts:
        ref, pads = part["ref"], part.get("pads", [])
        for pad in pads:
            net = pad.get("net")
            if not net:
                continue
            owners[net].add(ref)
            pin = f"{ref}.{pad.get('pin', '')}"
            label = str(names.get(pin) or pad.get("name") or "").strip().upper()
            if label:
                functions[ref][label] = (net, pin)
        if len(pads) != 2:
            continue
        a, b = (p.get("net") for p in pads)
        if not a or not b or a == b:
            continue
        value = str(part.get("value") or "")
        if _CAP.match(value):
            caps[a][b] = caps[b][a] = ref
        elif _RES.match(value):
            resistors[a][b] = resistors[b][a] = ref

    for pad in pcb.get("standalone_pads", []):
        if pad.get("net"):
            owners[pad["net"]].add(f"@{pad.get('id', '')}")
    roles = {net: ("普通信号", "无已确认的专用路径，暂按普通信号") for net in owners}
    domains = [d for d in power.get("domains", []) if d.get("net") in owners]
    rails = {d["net"] for d in domains}
    returns = {d["ground"] for d in domains if d.get("ground") in owners}
    switches = {d["switch_net"] for d in domains if d.get("switch_net") in owners}
    dedicated = rails | returns | switches
    for ground in returns:
        references = sorted({d["net"] for d in domains if d.get("ground") == ground})
        roles[ground] = ("地回流", "、".join(references) + " 供电域的参考地")
    for domain in domains:
        net, ground = domain["net"], domain.get("ground")
        members = domain.get("members", [])
        path = [m["ref"] for m in members if m["role"] in {"转换输入", "输出电感"}]
        roles[net] = ("功率路径" if path else "电源", domain.get("reason") or f"{net} 供电域")
        switch = domain.get("switch_net")
        if switch not in switches:
            continue
        roles[switch] = ("功率路径", f"经电感接 {net} 的开关节点")
        for m in members:
            controller = m["ref"]
            if m["role"] != "转换开关脚" or controller not in owners[switch]:
                continue
            # 同一转换器的自举电容跨开关节点，反馈分压器分别连输出和参考地。
            for other, cap in caps[switch].items():
                if controller in owners[other] and other not in dedicated:
                    roles[other] = ("旁路", f"{controller} 经 {cap} 跨接 {switch}，自举候选")
            for other, high in resistors[net].items():
                if (
                    other not in dedicated
                    and controller in owners[other]
                    and ground in resistors[other]
                ):
                    low = resistors[other][ground]
                    roles[other] = ("敏感反馈", f"{controller} 接 {high}/{low} 分压点，反馈候选")

    for ref, pins in functions.items():
        bridge = {"VM", "OUT1", "OUT2"} <= pins.keys() and pins["VM"][0] in rails
        if bridge:
            a, b = pins["OUT1"][0], pins["OUT2"][0]
            bridge = a != b and bool((owners[a] & owners[b]) - {ref})
        for label, (net, pin) in pins.items():
            if net in dedicated:
                continue
            desc = f"{pin} {label}"
            if bridge and label in ("OUT1", "OUT2"):
                roles[net] = ("功率路径", f"{desc}，VM 供电且双输出共接负载端，桥式路径候选")
            elif bridge and label == "ISEN" and returns.intersection(resistors[net]):
                roles[net] = ("功率路径", f"{desc} 经取样电阻回地，兼顾采样与负载电流")
            elif label in ("FB", "VSENSE", "VFB") and roles[net][0] == "普通信号":
                roles[net] = ("敏感反馈", f"{desc} 实接反馈脚")
            elif re.search(r"(?:^|/)(?:ADC\w*|A\d+_\d+)(?:/|$)", label) and (
                rails.intersection(resistors[net]) and returns.intersection(resistors[net])
            ):
                roles[net] = ("敏感反馈", f"{desc} 接电源与地之间的分压点，采样候选")
            elif re.search(r"(?:^|/)(?:VCORE|VCAP\d*|VREF[+-]?)(?:/|$)", label) and (
                returns.intersection(caps[net])
            ):
                roles[net] = ("旁路", f"{desc} 通过电容接参考地")
    for leg in bridges["bridge_legs"]:
        info = f"{leg['high']}/{leg['low']} 分立桥，{leg['rail']} 供电"
        roles[leg["phase_net"]] = ("功率路径", info + "，上管源极与下管漏极相接")
        roles[leg["shunt_net"]] = (
            "功率路径",
            f"{info}，下管经 {leg['shunt']} 回 {leg['ground']}，功率段与取样线须分开",
        )
        roles[leg["rail"]] = ("功率路径", f"{leg['rail']} 给分立桥供电，须按并发工况核算")
    for pair in bridges["kelvin_pairs"]:
        desc = f"{pair['shunt']} 经 {pair['amplifier']} {pair['channel']} 通道差分取样"
        for key in ("plus", "minus", "output_net", "filter_net"):
            if pair[key] and roles[pair[key]][0] == "普通信号":
                roles[pair[key]] = (
                    "敏感反馈",
                    desc + ("，RC 滤波后端，ADC 复用待核" if key == "filter_net" else ""),
                )
    return roles


def _number(data: Row, key: str, lo: float, hi: float) -> float:
    value = data[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not lo <= value <= hi:
        raise ValueError(f"{key} 须为 {lo:g} 至 {hi:g} 之间的数值")
    return float(value)


def _width(net: str, role: str, evidence: str, override: Row, settings: Row, layer: str) -> Row:
    if not isinstance(override, dict) or override.keys() - {
        "role",
        "current_a",
        "width_mil",
        "priority",
    }:
        raise ValueError(f"{net} 的逐网参数无效，仅支持 role、current_a、width_mil 和 priority")
    if "role" in override:
        value = override["role"]
        if not isinstance(value, str) or _ROLES.get(value, value) not in _DEFAULTS:
            raise ValueError(f"{net} 的 role 须为 " + "、".join(_DEFAULTS))
        role, evidence = _ROLES.get(value, value), "用户指定功能"
    priority, floor = _DEFAULTS[role]
    if "priority" in override:
        priority = override["priority"]
        if type(priority) is not int or not 1 <= priority <= 99:
            raise ValueError(f"{net} 的 priority 须为 1 至 99 的整数")
    basis = [evidence, f"{role}试布下限 {floor} mil"]
    width = floor
    if "width_mil" in override:
        limit = _number(override, "width_mil", 8, 400)
        width = max(width, math.ceil(limit))
        basis.append(f"用户下限 {limit:g} mil")
    inner = layer == "L3"
    if layer == "L2":
        basis.append("L2 整面 GND，最小铜宽不能代表地平面载流能力")
    if inner:
        basis.append("L3 电源专线")
    if "current_a" in override:
        current = _number(override, "current_a", 0, 17.5 if inner else 35)
        if not current:
            raise ValueError(f"{net} 的 current_a 必须大于零")
    else:
        current = 0.0
    if current and layer != "L2":
        copper_key = "inner_copper_um" if inner else "copper_um"
        copper = settings.get(copper_key, 17.5 if inner else 35)
        rise = settings.get("rise_c", 10)
        k = 0.024 if inner else 0.048
        area = (current / (k * rise**0.44)) ** (1 / 0.725)
        estimate = math.ceil(area * 25.4 / copper)
        if estimate > 400:
            raise ValueError(f"{net} 初估宽度超过 400 mil，超出曲线适用范围，请单独设计")
        width = max(width, estimate)
        basis.append(
            f"按 {current:g} A、{'假设' if copper_key not in settings else ''}铜厚 {copper:g} μm、"
            f"{'假设' if 'rise_c' not in settings else ''}温升 {rise:g} ℃，"
            f"IPC-2221 {'内层' if inner else '外层'}初估向上取整 {estimate} mil"
        )
    elif current:
        basis.append(f"目标 {current:g} A，需复核回流与缩颈")
    else:
        basis.append("电流未知")
    basis.append("载流待核")
    return dict(
        net=net,
        layer=layer,
        role=role,
        width_mil=width,
        basis="。".join(basis),
        verified=False,
        priority=priority,
    )


def plan_rules(pcb: Row, power: Row, settings: Row) -> Row:
    """逐网取功能、用户、载流初估三者中最大的宽度下限。优先级数字越小越先试布。"""
    if not isinstance(settings, dict) or settings.keys() - {
        "copper_um",
        "inner_copper_um",
        "rise_c",
        "nets",
    }:
        raise ValueError("试布工况仅支持 copper_um、inner_copper_um、rise_c 和 nets")
    for key in ("copper_um", "inner_copper_um"):
        if key in settings:
            _number(settings, key, 17.5, 105)
    if "rise_c" in settings:
        _number(settings, "rise_c", 10, 100)
    overrides = settings.get("nets", {})
    if not isinstance(overrides, dict):
        raise ValueError("nets 须以精确网名为键")
    bridges = bridge_paths(pcb, power)
    roles = _classify(pcb, power, bridges)
    if unknown := overrides.keys() - roles.keys():
        raise ValueError("布线规则包含未知网络 " + "、".join(sorted(map(str, unknown))))
    layers = {net: "outer" for net in roles}
    if pcb.get("copper_stack") == ["Top", "Inner1", "Inner2", "Bottom"]:
        # 电源域才是直流电源身份。不能把所有“功率路径”（如桥臂、开关节点）放到内层。
        rails = {d["net"] for d in power.get("domains", [])}
        grounds = {d.get("ground") for d in power.get("domains", [])}
        for net in roles:
            override = overrides.get(net)
            explicit = override.get("role") if isinstance(override, dict) else None
            dc = net in rails if explicit is None else explicit in ("电源", "power")
            if net == "GND":
                layers[net] = "L2"
            elif net not in grounds and dc:
                layers[net] = "L3"
    widths = [
        _width(net, *roles[net], overrides.get(net, {}), settings, layers[net])
        for net in sorted(roles)
    ]
    widths.sort(key=lambda item: item["priority"])
    taps = sense_taps(pcb, power, settings, widths)
    groups: dict[int, list[str]] = defaultdict(list)
    for row in widths:
        groups[row["priority"]].append(row["net"])
        if pins := taps.get(row["net"]):
            row["basis"] += (
                "。内置 Grid 仅到 "
                + "、".join(pins)
                + " 的 ADC 候选支路用 8 mil，主段保持原宽，固件复用待核"
            )
    return dict(
        **bridges,
        sense_taps=taps,
        net_rules={row["net"]: dict(width_mil=row["width_mil"]) for row in widths},
        widths=widths,
        power_nets=sorted(net for net, layer in layers.items() if layer == "L3"),
        priority_groups=list(groups.values()),
    )
