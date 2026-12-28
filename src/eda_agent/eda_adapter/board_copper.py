"""主板图元计数与逻辑脚索引。仅使用活动记录，不把覆铜定义当作已填充面积。"""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from typing import Any

from .records import Atom, Document

Row = dict[str, Any]


def _standalone(row: Atom) -> Row:
    d: Row = dict(row.data)
    pad = d.get("defaultPad")
    hole = d.get("hole")
    if not isinstance(pad, dict):
        pad = {}
    if not isinstance(hole, dict):
        hole = {}
    layer = d.get("layerId")
    result = dict(
        id=row.local_id,
        pin=f"@{row.local_id}",
        number=str(d.get("num") or ""),
        net=str(d.get("netName") or ""),
        layer_id=layer,
        shape=pad.get("padType"),
        through=layer == 12,
        plated=d.get("plated") is True,
        hole_w=hole.get("width"),
        hole_h=hole.get("height"),
    )
    geom = dict(
        x=d.get("centerX"),
        y=d.get("centerY"),
        w=pad.get("width"),
        h=pad.get("height"),
        angle=d.get("padAngle", 0),
    )
    if (
        all(type(n) in (float, int) and math.isfinite(n) for n in geom.values())
        and min(geom["w"], geom["h"]) > 0
        and not d.get("specialPad")
        and not d.get("padOffsetX")
        and not d.get("padOffsetY")
        and pad.get("padType") in {"RECT", "ELLIPSE", "OVAL", "CIRCLE", "ROUND"}
    ):
        result.update(geom)
    else:
        result["issue"] = "独立焊盘铜形或坐标未核实"
    return result


def board_copper(doc: Document) -> tuple[Row, Row, list[Row]]:
    """占用摘要保留原有字段，边框与其结果只数一次。无父结果独立保留，供试布识别。"""
    layers: dict[str, Counter[str]] = defaultdict(Counter)
    totals: Counter[str] = Counter()
    standalone = []
    definitions = set()
    owners = []
    for row in doc.records:
        if row.deleted:
            continue
        kind, layer = row.kind, row.data.get("layerId")
        physical = type(layer) is int and (layer in (1, 2) or 15 <= layer <= 46)
        if kind in {"LINE", "ARC", "FILL", "TEARDROP"} and physical:
            key = kind.lower() + "s"
            layers[str(layer)][key] += 1
            totals[key] += 1
            if layer in (1, 2):
                totals["outer_" + key] += 1
        elif kind == "VIA":
            totals["vias"] += 1
        elif kind == "PAD":
            standalone.append(_standalone(row))
        elif kind == "POUR":
            definitions.add(row.local_id)
            totals["pours"] += 1
            layers[str(layer)]["pours"] += 1
        elif kind == "POURED":
            totals["poured"] += 1
            try:
                key_id = json.loads(row.local_id)
            except (TypeError, ValueError, RecursionError):
                key_id = None
            owner = (
                key_id[1]
                if isinstance(key_id, list) and len(key_id) == 2 and key_id[0] == kind
                else None
            )
            owners.append(owner if isinstance(owner, str) else None)
            pieces = row.data.get("pourFill")
            if isinstance(pieces, list):
                totals["fill_pieces"] += len(pieces)
        elif kind == "LAYER_FILL" and row.data.get("fill"):
            totals["layer_fills"] += 1
        elif kind == "REGION":
            blocked = row.data.get("prohibitType")
            if isinstance(blocked, list) and "COPPER" in blocked:
                totals["no_pour"] += 1
    totals["orphan_poured"] = sum(owner not in definitions for owner in owners)
    totals["standalone_pads"] = len(standalone)
    summary = {k: totals[k] for k in ("lines", "arcs", "vias", "pours")}
    summary["pours"] += totals["orphan_poured"]
    # 仅存在填充铜、内电层结果或泪滴的板同样不能视为空板。
    for k in ("fills", "layer_fills", "teardrops"):
        if totals[k]:
            summary[k] = totals[k]
    counts: Row = {
        k: totals[k]
        for k in (
            "lines",
            "outer_lines",
            "arcs",
            "outer_arcs",
            "vias",
            "pours",
            "poured",
            "orphan_poured",
            "fill_pieces",
            "layer_fills",
            "fills",
            "teardrops",
            "no_pour",
            "standalone_pads",
        )
    }
    counts["by_layer"] = {k: dict(v) for k, v in layers.items()}
    return summary, counts, standalone


def logical_pins(components: list[Row]) -> dict[str, Row]:
    """逻辑脚只归并物理编号可分辨且电网完全一致的铜盘。冲突不取最后一条。"""
    groups: dict[str, list[Row]] = defaultdict(list)
    for part in components:
        for pad in part["pads"]:
            key = f"{part['des']}.{pad['num']}"
            groups[key].append(
                dict(
                    component=part["pid"],
                    id=pad["id"],
                    net=pad["net"],
                    conflict=bool(pad.get("net_conflict")),
                )
            )
    pins = {}
    for key, items in groups.items():
        nets = {p["net"] for p in items}
        conflict = (
            len(nets) != 1
            or len({p["id"] for p in items}) != len(items)
            or len({p["component"] for p in items}) != 1
            or any(p["conflict"] for p in items)
        )
        pins[key] = dict(net="" if conflict else next(iter(nets)), conflict=conflict, pads=items)
    return pins
