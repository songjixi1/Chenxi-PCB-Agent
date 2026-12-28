"""从桥式驱动取样回路提取可能的 ADC 支线末端。只作试布假设，不判定固件复用。"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Any

Row = dict[str, Any]
# A1_0 等是模拟通道复用标记，例如 https://www.ti.com/lit/ds/symlink/mspm0g3507.pdf
# 严格匹配独立功能，排除 ADC_CLK、ADC_OUT、ADC_VREF 以及普通 GPIO。
_ADC = re.compile(r"(?:ADC\d*(?:[_-]?(?:IN[PN]?|CH)?\d+)?|A\d+_\d+|AIN\d+)")
_RES = re.compile(r"(\d+(?:\.\d+)?|\.\d+)\s*(m|µ|μ|u)?(?:Ω|(?i:ohms?)|[rR])")
_DECIMAL = re.compile(r"(\d*)[Rr](\d+)")
_RATING = re.compile(
    r"(?:\s+(?:(?:±|\+/-)?\d+(?:\.\d+)?\s*%|(?:\d+/\d+|\d+(?:\.\d+)?)\s*(?:mW|W)))+$"
)


def _shunt(value: str) -> bool:
    """仅接受有明确单位且不超过 1 Ω 的正值作分流候选，排除短接与兆欧标记。"""
    # 只允许数值后的明确功率、容差。禁止前缀匹配把双阻值或“0Ω 跳线”当分流器。
    text = _RATING.sub("", value.strip())
    if m := _RES.fullmatch(text):
        factor = {None: 1, "m": 1e-3}.get(m[2], 1e-6)
        return 0 < float(m[1]) * factor <= 1
    if m := _DECIMAL.fullmatch(text):
        return 0 < float((m[1] or "0") + "." + m[2]) <= 1
    return False


def sense_taps(pcb: Row, power: Row, settings: Row, widths: list[Row]) -> dict[str, list[str]]:
    """仅给出实接功率网中有独立模拟输入证据的端点，用户指定工况优先。"""
    roles = {
        w["net"]
        for w in widths
        if w.get("role") == "功率路径" and w.get("layer", "outer") == "outer"
    }
    names = power.get("pin_names")
    overrides = settings.get("nets", {})
    domains = power.get("domains", [])
    rails = {d.get("net") for d in domains}
    reserved = rails | {d.get(k) for d in domains for k in ("ground", "switch_net")}
    functions: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    contacts: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    owners: dict[str, set[str]] = defaultdict(set)
    resistors: dict[str, list[tuple[str, str]]] = defaultdict(list)
    parts = pcb.get("components", [])
    refs = Counter(p.get("ref") for p in parts)
    ambiguous: set[str] = set()
    for part in parts:
        ref = part.get("ref")
        pads = part.get("pads", [])
        numbers: dict[str, set[str]] = defaultdict(set)
        for a in pads:
            numbers[str(a.get("pin", ""))].add(str(a.get("net") or ""))
        seen: set[str] = set()
        if not ref or refs[ref] != 1 or any(p.get("net_conflict") for p in pads):
            ambiguous.update(a["net"] for a in pads if a.get("net"))
            continue
        for pad in pads:
            net = pad.get("net")
            if not net:
                continue
            number = str(pad.get("pin", ""))
            if not number or len(numbers[number]) != 1:
                ambiguous.add(net)
                continue
            if number in seen:
                continue
            seen.add(number)
            key = f"{ref}.{number}"
            # 实读时 pin_names 已排除图板不符的脚，不再用封装标签补回。
            raw = names.get(key) if names is not None else pad.get("name")
            label = str(raw or "").strip().upper()
            functions[ref][label].append(net)
            owners[net].add(ref)
            contacts[net].append((ref, key, label))
        if len(pads) == 2 and _shunt(str(part.get("value") or "")):
            a, b = (pad.get("net") for pad in pads)
            if a and b and a != b:
                resistors[a].append((ref, b))
                resistors[b].append((ref, a))

    # 独立相线铜盘是实际负载端，不能把这类分支降为 ADC 细线。
    ambiguous.update(a["net"] for a in pcb.get("standalone_pads", []) if a.get("net"))
    result = {}
    for net in sorted(roles - reserved - ambiguous):
        if {"current_a", "width_mil", "role"}.intersection(overrides.get(net, {})):
            continue
        drivers = [ref for ref, _, label in contacts[net] if label == "ISEN"]
        if len(drivers) != 1 or len(resistors[net]) != 1:
            continue
        driver = drivers[0]
        shunt, ground = resistors[net][0]
        pins = functions[driver]
        if any(len(pins[k]) != 1 for k in ("VM", "ISEN", "OUT1", "OUT2")):
            continue
        vm, out1, out2 = (pins[k][0] for k in ("VM", "OUT1", "OUT2"))
        if not any(d.get("net") == vm and d.get("ground") == ground for d in domains):
            continue
        if pins.get("GND") and set(pins["GND"]) != {ground}:
            continue
        if len({net, vm, ground, out1, out2}) != 5 or {out1, out2} & (reserved | ambiguous):
            continue
        loads = (owners[out1] & owners[out2]) - {driver}
        if not loads:
            continue
        # 任一额外未知用电端、同器件其他脚或共用负载都可能让细支路承担功率电流。
        branch = [
            (ref, key, label)
            for ref, key, label in contacts[net]
            if ref != shunt and label != "ISEN"
        ]
        if branch and all(
            ref not in loads | {driver}
            and any(_ADC.fullmatch(token.strip()) for token in label.split("/"))
            for ref, _, label in branch
        ):
            result[net] = sorted(key for _, key, _ in branch)
    return result
