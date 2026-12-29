"""以同次独立重开的客户端网表为准，避免几何相切被误判为电气连接。"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

Row = dict[str, Any]
Pin = tuple[str, str]


def endpoints(table: Row) -> dict[Pin, str]:
    result: dict[Pin, str] = {}
    for c in table["components"].values():
        ref = c["props"]["Designator"]
        for number, pin in c["pinInfoMap"].items():
            key = (ref, str(number))
            if key in result:
                raise ValueError(f"原生网表位号与引脚重复 {key}")
            result[key] = str(pin.get("net") or "")
    return result


def signatures(pins: dict[Pin, str]) -> dict[Pin, tuple[str, frozenset[Pin]]]:
    groups: dict[str, set[Pin]] = defaultdict(set)
    for key, net in pins.items():
        if net:
            groups[net.upper()].add(key)
    return {
        key: (
            "$" if re.fullmatch(r"\$\d+N\d+", net) else net.upper(),
            frozenset(groups[net.upper()]),
        )
        for key, net in pins.items()
    }


def verify_native(live: Row, *, planned_changes: frozenset[Pin] = frozenset()) -> Row:
    """写前可剔除明确要改网的共有端点；重开验收始终比对全部端点。"""
    sch = live.get("schematic_netlist")
    pcb = live.get("pcb_netlist")
    if not sch or not pcb or not sch.get("components") or not pcb.get("components"):
        return dict(checked=False, passed=False, diffs=[], reason="缺少同次实读双端网表")
    a, b = endpoints(sch), endpoints(pcb)
    sch_count, pcb_count = len(a), len(b)
    for pin in planned_changes & a.keys() & b.keys():
        del a[pin], b[pin]
    x, y = signatures(a), signatures(b)
    diffs = []
    affected = 0
    for k in sorted(a.keys() | b.keys()):
        if x.get(k) == y.get(k):
            continue
        affected += 1
        if k in x and k in y and x[k][0] == y[k][0] and x[k][0] != "$":
            # 同名网络的其他端点差异由实际改网的脚报告，避免重复整条电源轨。
            continue
        diffs.append(dict(designator=k[0], pin=k[1], schematic=a.get(k), pcb=b.get(k)))
    return dict(
        checked=True,
        passed=bool(sch_count and pcb_count) and affected == 0,
        schematic_pins=sch_count,
        pcb_pins=pcb_count,
        affected_pins=affected,
        diffs=diffs,
    )


def after_reopen(run: Path) -> Row:
    from .local_skill import put

    check = verify_native(json.loads((run / "reopened/live.json").read_text("utf-8")))
    put(run / "native-pin-diff.json", check)
    return check
