"""仅根据板上接插件、实接网络及同面丝印提出外插驱动的接口候选。"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from eda_agent.eda_adapter.schematic_router import is_ground_net, is_power_net
from eda_agent.pcb_organizer.generic_board import _is_connector_component, rot_pt

Row = dict[str, Any]
Point = tuple[float, float]
_OUTPUT = re.compile(r"(?:(?:MOT(?:OR)?|OUT|O|M)_?[A-Z]?)((?:1|2|P|N|\+|-))(?=_|$)")
_INPUT = re.compile(r"(?:IN|PWM|DIR)_?[A-Z]?([12AB])(?=_|$)")
_ENCODER = re.compile(r"(?:ENC(?:ODER)?|HALL|QEI)_?([AB12])(?=_|$)")


def _pairs(nets: set[str], pattern: re.Pattern[str]) -> set[str]:
    """两条线必须属于同一前后缀，不把不同通道的半对信号拼在一起。"""
    groups: dict[str, dict[str, str]] = defaultdict(dict)
    for net in nets:
        name = net.upper()
        for match in pattern.finditer(name):
            groups[name[: match.start(1)] + "#" + name[match.end(1) :]][match[1]] = net
    return {
        group[key]
        for group in groups.values()
        for pair in ("12", "AB", "PN", "+-")
        if set(pair) <= group.keys()
        for key in pair
    }


def _connector(part: Row) -> bool:
    meta = " ".join(str(part.get(k) or "") for k in ("dev_name", "mpn", "val"))
    return _is_connector_component(part) or bool(
        re.search(r"母|排针|排座|WAFER|HEADER|SOCKET|(?:^|\D)1\s*[*X×]\s*\d+", meta, re.I)
    )


def _pins(part: Row) -> dict[str, str]:
    pins = {str(k): str(v) for k, v in (part.get("pin_nets") or {}).items() if v}
    for pad in part.get("pads") or []:
        if pad.get("net") and pad.get("num") is not None:
            key = str(pad["num"])
            if key in pins and pins[key] != pad["net"]:
                return {}
            pins[key] = str(pad["net"])
    return pins


def _row(part: Row) -> Row | None:
    pads = part.get("pads") or []
    if len(pads) < 3 or not all(p.get("through_hole", part.get("has_through_hole")) for p in pads):
        return None
    if not _connector(part):
        return None
    if any(p.get("x") is None or p.get("y") is None for p in [part, *pads]):
        return None
    # 按实际焊盘轴线投影，无需假设封装原点或针脚编号的方向。
    points = [rot_pt(p["x"], p["y"], part.get("ang", 0)) for p in pads]
    start = max(points, key=lambda p: math.dist(points[0], p))
    end = max(points, key=lambda p: math.dist(start, p))
    length = math.dist(start, end)
    if not length:
        return None
    axis = ((end[0] - start[0]) / length, (end[1] - start[1]) / length)
    pitch = length / (len(points) - 1)
    # 仅为提取排列特征的相对容差，不能用作制造间距或手册限值。
    ordered = sorted(points, key=lambda p: p[0] * axis[0] + p[1] * axis[1])
    if any(
        math.dist(p, (start[0] + i * pitch * axis[0], start[1] + i * pitch * axis[1]))
        > pitch * 0.05
        for i, p in enumerate(ordered)
    ):
        return None
    center = (part["x"] + (start[0] + end[0]) / 2, part["y"] + (start[1] + end[1]) / 2)
    pins = _pins(part)
    nets = set(pins.values())
    return dict(
        part=part,
        des=part["des"],
        pins=pins,
        layer=part.get("layer"),
        count=len(points),
        center=center,
        pitch=pitch,
        axis=axis,
        length=length,
        nets=nets,
        output=_pairs(nets, _OUTPUT),
        control=_pairs(nets, _INPUT),
        encoder=_pairs(nets, _ENCODER),
    )


def _same(a: Row, b: Row) -> bool:
    return (
        a["count"] == b["count"]
        and a["layer"] == b["layer"]
        and abs(a["pitch"] - b["pitch"]) <= a["pitch"] * 0.05
        and any(a["part"].get(k) and a["part"][k] == b["part"].get(k) for k in ("mpn", "fp_uuid"))
    )


def _offset(origin: Row, point: Point) -> Point:
    x, y = point[0] - origin["center"][0], point[1] - origin["center"][1]
    ux, uy = origin["axis"]
    return x * ux + y * uy, y * ux - x * uy


def _paired(a: Row, b: Row, board: Row) -> Row | None:
    if not _same(a, b) or not b["control"] or a is b:
        return None
    u, v = a["axis"], b["axis"]
    shift, span = _offset(a, b["center"])
    pitch = a["pitch"]
    if (
        abs(u[0] * v[1] - u[1] * v[0]) * a["length"] > pitch * 0.1
        or abs(shift) > pitch * 0.35
        or abs(span) < pitch * 0.5
    ):
        return None
    labels = []
    for text in board.get("board_strings") or []:
        label = str(text.get("text") or "").strip()
        if text.get("layer") != {1: 3, 2: 4}.get(a["layer"]) or not label:
            continue
        if "x" not in text or "y" not in text or is_power_net(label) or is_ground_net(label):
            continue
        along, across = _offset(a, (text["x"], text["y"]))
        if 0 < across / span < 1 and abs(along) <= (a["length"] + pitch) / 2:
            labels.append(label)
    return dict(row_spacing_mil=round(abs(span), 3), between_rows=sorted(set(labels)))


def _power_interfaces(board: Row, tokens: list[str], source: Path) -> list[Row]:
    """仅聚合跨同一对原名网络的双脚供电接插件和疑似并联浪涌抑制器件。"""
    rails: dict[tuple[str, str], list[Row]] = defaultdict(list)
    shunts: dict[tuple[str, str], list[Row]] = defaultdict(list)
    for part in board.get("components", []):
        if not part.get("des") or len(part.get("pads", [])) != 2:
            continue
        pins = _pins(part)
        power = [n for n in pins.values() if is_power_net(n)]
        ground = [n for n in pins.values() if is_ground_net(n)]
        if len(pins) != 2 or len(power) != 1 or len(ground) != 1:
            continue
        pair = (power[0], ground[0])
        meta = " ".join(str(part.get(k) or "") for k in ("mpn", "dev_name", "val"))
        if re.search(
            r"TVS|ESD|瞬态抑制|浪涌保护|(?:^|\W)(?:SM[ABC]J|SMF|P[46]KE|1\.5KE)\d", meta, re.I
        ):
            shunts[pair].append(part)
        elif _connector(part):
            rails[pair].append(part)

    result: list[Row] = []
    for (rail, ret), connectors in rails.items():
        parallel = shunts[(rail, ret)]
        parts = connectors + parallel
        refs = [p["des"] for p in parts]
        mpns = sorted({str(p["mpn"]) for p in parts if p.get("mpn")})
        words = [
            "电源接口",
            "供电",
            "电源分区",
            "供电接口",
            "power",
            "supply",
            rail,
            ret,
            *refs,
            *mpns,
        ]
        if parallel:
            words.extend(["电源保护", "保护", "TVS", "浪涌", "静电", "protection"])
        query_terms = [t for t in tokens if any(t in w.casefold() for w in words)]
        if tokens and not query_terms:
            continue
        pin_map = {p["des"]: _pins(p) for p in parts}
        endpoints = {
            net: [f"{ref}.{pin}" for ref in refs for pin, n in pin_map[ref].items() if n == net]
            for net in (rail, ret)
        }
        reasons = [f"{net} 实接 {'、'.join(ids)}" for net, ids in endpoints.items()]
        reasons.append(
            "器件标识和跨轨并联关系提示 TVS 保护，须查手册确认"
            if parallel
            else "未找到可确认的同轨双脚并联保护件，保护能力未知"
        )
        title = rail + (" 供电接口与并联保护候选" if parallel else " 供电接口")
        result.append(
            dict(
                source_project=str(source),
                source_type="EXPLICIT_ARCHIVE"
                if source.suffix.lower() == ".epro2"
                else "EXPLICIT_PROJECT",
                module_id="power_connector:" + ",".join(sorted(refs)),
                title=title,
                anchor=refs[0],
                members=refs,
                core_members=refs,
                inferred_members=[],
                mpns=mpns,
                packages=sorted(
                    {
                        s
                        for p in parts
                        for s in (p.get("part_identity") or {}).get("Supplier Footprint", [])
                    }
                ),
                ports=dict(supply=[rail], ground=[ret]),
                suitability="REFERENCE_ONLY",
                match_basis=query_terms or [title],
                evaluation_reasons=reasons,
                differences=["电源方向、真实电压及电流能力待核，未证实板载转换器和保护能力"],
                user_facts=dict(
                    pins=pin_map,
                    endpoints=endpoints,
                    connectors=[p["des"] for p in connectors],
                    parallel_parts=[p["des"] for p in parallel],
                ),
                model_inference=dict(category="power_connector", hint=title, direction="UNKNOWN"),
                verified_state="connector_reference_only",
            )
        )
    return result


def connector_candidates(board: Row, query: str, source: Path) -> list[Row]:
    """识别外插驱动、编码器和分轨供电接口，均只作为复用线索。"""
    rows = [row for p in board.get("components", []) if p.get("des") and (row := _row(p))]
    outputs = [r for r in rows if r["output"]]
    endpoints = [r for r in outputs if r["encoder"] and any(map(is_ground_net, r["nets"]))]
    tokens = [w.casefold() for w in re.split(r"[\s,，;；/|+]+", query.strip()) if w]
    results: list[Row] = []

    def add(group: list[Row], category: str, title: str, evidence: Row, reasons: list[str]) -> None:
        refs = [row["des"] for row in group]
        parts = [row["part"] for row in group]
        mpns = sorted({str(p["mpn"]) for p in parts if p.get("mpn")})
        nets = set().union(*(r["nets"] for r in group))
        labels = evidence.get("between_rows", [])
        words = [*refs, *mpns, *nets, *labels, title, "motor driver", "电机驱动"]
        words += (
            ["编码器", "encoder"] if category == "motor_encoder_connectors" else ["排母", "socket"]
        )
        haystack = " ".join(words).casefold()
        matches = [t for t in tokens if t in haystack]
        if tokens and not matches:
            return
        ports = {
            key: sorted(set().union(*(r[key] for r in group)))
            for key in ("output", "control", "encoder")
        }
        ports["supply_labels"] = sorted(n for n in nets if is_ground_net(n) or is_power_net(n))
        ports["other"] = sorted(nets - set().union(*ports.values()))
        results.append(
            dict(
                source_project=str(source),
                source_type="EXPLICIT_ARCHIVE"
                if source.suffix.lower() == ".epro2"
                else "EXPLICIT_PROJECT",
                module_id=category + ":" + ",".join(sorted(refs)),
                title=title,
                anchor=refs[0],
                members=refs,
                core_members=refs,
                inferred_members=[],
                mpns=mpns,
                packages=sorted(
                    {
                        s
                        for p in parts
                        for s in (p.get("part_identity") or {}).get("Supplier Footprint", [])
                    }
                ),
                ports=ports,
                suitability="REFERENCE_ONLY",
                match_basis=matches or [title],
                differences=["仅能确认板上连接器，外插模块型号、方向、额定值和工况仍须核实"],
                evaluation_reasons=reasons,
                user_facts=dict(
                    source="历史板焊盘、实接引脚和丝印",
                    pitch_mil=round(group[0]["pitch"], 3),
                    pins={r["des"]: r["pins"] for r in group},
                    **evidence,
                ),
                model_inference=dict(category=category, hint=title, onboard_ic=False),
                verified_state="connector_reference_only",
            )
        )

    # 共用一排输出或控制端的多个候选不可凭距离强行一一配对。
    drivers = [r for r in outputs if not r["encoder"] and any(map(is_ground_net, r["nets"]))]
    neighbours = {
        driver["des"]: [(r, g) for r in rows if (g := _paired(driver, r, board))]
        for driver in drivers
    }
    for output in drivers:
        loads = [
            r
            for r in endpoints
            if r["output"] <= output["output"]
            and sum(r["output"] <= d["output"] for d in drivers) == 1
        ]
        motor_supply = any(
            re.fullmatch(r"V_?M(?:OT(?:OR)?)?\d*|MOT(?:OR)?_?V(?:CC|DD)", n, re.I)
            for n in output["nets"]
        )
        if not loads and not motor_supply:
            continue
        mates = neighbours[output["des"]]
        if (
            len(mates) == 1
            and sum(row is mates[0][0] for options in neighbours.values() for row, _ in options)
            == 1
        ):
            control, geometry = mates[0]
            reasons = [
                f"同规格平行排针，排距 {geometry['row_spacing_mil']} mil",
                f"输出对 {sorted(output['output'])}，控制对 {sorted(control['control'])}",
            ]
            if geometry["between_rows"]:
                reasons.append(
                    f"排间丝印 {geometry['between_rows']} 仅提示外插模块，不作为板载芯片料号"
                )
            if loads:
                reasons.append("与编码器接口共用成对输出 " + "、".join(r["des"] for r in loads))
            add(
                [output, control],
                "driver_socket",
                "电机驱动模块双排插座",
                dict(**geometry, load_connectors=[r["des"] for r in loads]),
                reasons,
            )
        for first in loads:
            group = [r for r in loads if _same(first, r)]
            if not group or first is not group[0]:
                continue
            if any(
                r["output"] & prev["output"] or r["encoder"] & prev["encoder"]
                for i, r in enumerate(group)
                for prev in group[:i]
            ):
                continue
            add(
                group,
                "motor_encoder_connectors",
                "电机与编码器接口组",
                dict(output_header=output["des"]),
                [
                    f"同规格插接件，分别与 {output['des']} 的引脚共用成对电机输出网络",
                    *[
                        f"{r['des']} 输出 {sorted(r['output'])}，编码器 {sorted(r['encoder'])}"
                        for r in group
                    ],
                ],
            )
    return results + _power_interfaces(board, tokens, source)
