"""只用实接管脚还原分立半桥和差分电流取样。不由网名或位号解释功能。"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Any

from .sense_taps import _shunt

Row = dict[str, Any]
Edges = dict[str, list[tuple[str, str]]]
# 取样放大器有 +INA、IN1+、1IN+ 等标法，按同一器件上的通道字母或序号配对。
_INPUT = re.compile(r"([+-])IN([A-Z]?\d*)|IN([A-Z]?\d*)([+-])|([A-Z]?\d*)IN([+-])")
_OUTPUT = re.compile(r"OUT([A-Z]?\d*)|([A-Z]?\d*)OUT")
_RESISTOR = re.compile(
    r"(?:[1-9]\d*(?:\.\d+)?|0?\.\d*[1-9]\d*)\s*(?:[kKmMµμ]?(?:Ω|[rR]|[Oo]hms?)|[kK])(?:\s|$)"
)
_CAPACITOR = re.compile(r"\d+(?:\.\d+)?\s*[pnuµμm]?F(?:\s|$)", re.I)
_MOS = {"D": "D", "DRAIN": "D", "G": "G", "GATE": "G", "S": "S", "SOURCE": "S"}


def _functions(part: Row, names: Row | None) -> dict[str, list[str]]:
    ref = part["ref"]
    labels: dict[str, list[str]] = defaultdict(list)
    logical: dict[str, str] = {}
    for pad in part["pads"]:
        if pad.get("net_conflict"):
            return {}
        number, net = str(pad.get("pin") or ""), str(pad.get("net") or "")
        if not number:
            if net:
                return {}
            continue
        if number in logical:
            if logical[number] != net:
                return {}
            continue
        logical[number] = net
        if not net:
            continue
        # 图板核对过的脚优先，缺脚不可改用另一套标签猜测。
        label = names.get(f"{ref}.{number}") if names is not None else pad.get("name")
        label = str(label or "").upper().strip().replace("−", "-")
        if label:
            labels[_MOS.get(label, label)].append(net)
    return labels


def _amplifiers(ref: str, labels: dict[str, list[str]]) -> list[Row]:
    groups: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for label, nets in labels.items():
        if m := _INPUT.fullmatch(label):
            channel = m[2] or m[3] or m[5] or ""
            groups[channel][m[1] or m[4] or m[6]].extend(nets)
        elif m := _OUTPUT.fullmatch(label):
            groups[m[1] or m[2] or ""]["out"].extend(nets)
    return [
        dict(amplifier=ref, channel=key, plus=g["+"][0], minus=g["-"][0], output_net=g["out"][0])
        for key, g in groups.items()
        if all(len(g.get(k, [])) == 1 for k in ("+", "-", "out"))
        and len({g["+"][0], g["-"][0], g["out"][0]}) == 3
    ]


def _matches(edges: Edges, a: str, b: str) -> list[str]:
    return [pin for peer, pin in edges.get(a, []) if peer == b]


def _sense(
    leg: Row,
    shunt: dict[str, str],
    amps: list[Row],
    resistors: Edges,
    filtered: set[str],
    reserved: set[str],
) -> list[Row]:
    candidates = []
    plus, minus = leg["shunt_net"], leg["ground"]
    for amp in amps:
        # 必须同时具备分流器两端、对应正负输入及同通道输出的负反馈。
        if {amp["plus"], amp["minus"], amp["output_net"]} & reserved:
            continue
        a = _matches(resistors, plus, amp["plus"])
        b = _matches(resistors, minus, amp["minus"])
        feedback = _matches(resistors, amp["minus"], amp["output_net"])
        if not (len(a) == len(b) == len(feedback) == 1):
            continue
        rc = [
            n
            for n, _ in resistors[amp["output_net"]]
            if n in filtered and n not in reserved | {amp["plus"], amp["minus"]}
        ]
        candidates.append(
            dict(
                **amp,
                phase_net=leg["phase_net"],
                shunt=leg["shunt"],
                positive=dict(net=plus, source=shunt[plus], target=a[0]),
                negative=dict(net=minus, source=shunt[minus], target=b[0]),
                filter_net=rc[0] if len(rc) == 1 else None,
            )
        )
    return candidates


def bridge_paths(pcb: Row, power: Row) -> Row:
    """识别供电域内 D→S 串接、低端分流回地的半桥。正负线均只给出应连接的端点。"""
    parts = pcb.get("components", [])
    counts = Counter(c.get("ref") for c in parts)
    domains = {
        (d["net"], d["ground"])
        for d in power.get("domains", [])
        if d.get("net") and d.get("ground")
    }
    rails = {rail for rail, _ in domains}
    grounds = {g for _, g in domains}
    mos: dict[str, dict[str, str]] = {}
    shunts: dict[str, list[tuple[str, dict[str, str]]]] = defaultdict(list)
    resistors: Edges = defaultdict(list)
    filters: set[str] = set()
    amps: list[Row] = []
    for c in parts:
        ref, pads = c.get("ref"), c.get("pads", [])
        if not ref or counts[ref] != 1 or len(pads) < 2 or any(p.get("net_conflict") for p in pads):
            continue
        if len(pads) > 2:
            labels = _functions(c, power.get("pin_names"))
            if all(len(set(labels.get(k, []))) == 1 for k in "DGS"):
                found = {k: labels[k][0] for k in "DGS"}
                if len(set(found.values())) == 3:
                    mos[ref] = found
            amps.extend(_amplifiers(ref, labels))
            continue
        a, b = (p.get("net") for p in pads)
        if (
            not a
            or not b
            or a == b
            or not all(p.get("pin") for p in pads)
            or pads[0]["pin"] == pads[1]["pin"]
        ):
            continue
        pins = {p["net"]: f"{ref}.{p['pin']}" for p in pads}
        value = str(c.get("value") or "").strip()
        if _shunt(value):
            for node, gnd in ((a, b), (b, a)):
                if gnd in grounds and node not in rails | grounds:
                    shunts[node].append((ref, pins))
        elif _RESISTOR.match(value):
            resistors[a].append((b, pins[a]))
            resistors[b].append((a, pins[b]))
        elif _CAPACITOR.match(value):
            if b in grounds:
                filters.add(a)
            if a in grounds:
                filters.add(b)
    terminals: dict[str, list[str]] = defaultdict(list)
    for pad in pcb.get("standalone_pads", []):
        if pad.get("net") and pad.get("id"):
            terminals[pad["net"]].append(str(pad["id"]))
    legs: list[Row] = []
    warnings: list[str] = []
    unresolved: set[str] = set()
    for low, bottom in sorted(mos.items()):
        phase, sense = bottom["D"], bottom["S"]
        if phase in rails | grounds or sense not in shunts:
            continue
        upper = [
            (ref, t["D"])
            for ref, t in mos.items()
            if t["S"] == phase and t["D"] in rails and t["G"] != bottom["G"]
        ]
        if not upper:
            continue
        if len(upper) != 1 or len(shunts[sense]) != 1:
            warnings.append(f"{phase} 桥臂或分流器存在并联分支，须人工核对")
            unresolved.update(n for _, pins in shunts[sense] for n in pins)
            continue
        high, rail = upper[0]
        shunt, endpoints = shunts[sense][0]
        ground = next(k for k in endpoints if k != sense)
        if (rail, ground) not in domains:
            warnings.append(f"{phase} 的 {rail} 与 {ground} 供电域不匹配")
            unresolved.update(endpoints)
            continue
        legs.append(
            dict(
                phase_net=phase,
                shunt_net=sense,
                ground=ground,
                rail=rail,
                high=high,
                low=low,
                shunt=shunt,
                standalone_pads=sorted(terminals.get(phase, [])),
            )
        )
    pairs: list[Row] = []
    reserved = rails | grounds | {leg[k] for leg in legs for k in ("phase_net", "shunt_net")}
    for leg in sorted(legs, key=lambda item: item["phase_net"]):
        sense = leg["shunt_net"]
        possible = _sense(leg, shunts[sense][0][1], amps, resistors, filters, reserved)
        if len(possible) != 1 or any(
            other is not leg
            and (other["shunt_net"] == sense or other["phase_net"] == leg["phase_net"])
            for other in legs
        ):
            warnings.append(f"{leg['phase_net']} 的 {leg['shunt']} 无唯一差分取样路径，须逐端核对")
            continue
        pairs.extend(possible)
    # 两路共用同一放大器通道或取样电阻端不视为两组独立取样。
    used = Counter(pair[pol]["target"] for pair in pairs for pol in ("positive", "negative"))
    unique = []
    for pair in pairs:
        if any(used[pair[pol]["target"]] != 1 for pol in ("positive", "negative")):
            warnings.append(f"{pair['phase_net']} 取样端与其他桥臂共用，须核对")
        else:
            unique.append(pair)
    identified = {p["phase_net"] for p in unique}
    for leg in legs:
        if leg["phase_net"] not in identified:
            unresolved.update((leg["shunt_net"], leg["ground"]))
    return dict(
        bridge_legs=legs,
        kelvin_pairs=unique,
        bridge_warnings=warnings,
        blocked_pour_nets=sorted(unresolved),
    )
