"""用候选布局复核同族模块的图板归属。只提议等价外围件的封闭位置交换。"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from typing import Any

import contracts as c
from eda_agent.module_engine import partition_modules
from eda_agent.module_engine.clustering import clearly_nearer
from eda_agent.module_engine.hierarchy import Topology

Row = dict[str, Any]


def review_ownership(graph: c.UnifiedCircuitGraph, poses: Row) -> Row:
    """只更新投影中的位姿，复用分区器的局部导线与同族距离冲突判据。"""
    names = {uid: part.designator for uid, part in graph.components.items()}
    if (
        not names
        or not names.keys() <= graph.pcb_placements.keys()
        or not (set(names.values()) <= poses.keys() and len(set(names.values())) == len(names))
    ):
        return dict(status="UNKNOWN", reason="缺少完整且唯一的图板位姿", conflicts=[])
    placements = {
        u: graph.pcb_placements[u].model_copy(
            update=dict(x_mil=poses[d][0], y_mil=poses[d][1], angle_deg=poses[d][2])
        )
        for u, d in names.items()
    }
    if len({(p.x_mil, p.y_mil) for p in placements.values()}) < len(placements):
        return dict(status="UNKNOWN", reason="存在重合原点，未使用距离判定归属", conflicts=[])
    projected = graph.model_copy(update={"pcb_placements": placements})
    try:
        partition = partition_modules(projected, use_placement=True)
    except ValueError as exc:
        return dict(status="UNKNOWN", reason=f"候选图板分区待核，{exc}", conflicts=[])
    anchors = {
        m.module_id: names[m.anchor_component_ids[0]]
        for m in partition.modules
        if len(m.anchor_component_ids) == 1
    }
    conflicts: list[Row] = []
    ambiguous = []
    for item in partition.ambiguous_components:
        if item.reason_code != c.AmbiguityReasonCode.SCH_PCB_CONFLICT:
            ambiguous.append(item.designator)
            continue
        d = item.designator
        peers = item.candidate_module_ids
        expected = anchors.get(item.recommended_module_id or "")
        row: Row = dict(des=d, expected=expected, candidates=peers, nearest=None)
        if expected and all(k in anchors for k in peers):
            distances = sorted(
                (math.dist(poses[d][:2], poses[anchors[k]][:2]), anchors[k]) for k in peers
            )
            if len(distances) >= 2 and distances[0][1] != expected:
                first, second = distances[:2]
                row.update(
                    expected_mil=round(math.dist(poses[d][:2], poses[expected][:2]), 3),
                    nearest_mil=round(first[0], 3),
                    nearest=first[1] if clearly_nearer(first[0], second[0]) else None,
                )
        conflicts.append(row)
    return dict(
        status="REVIEW" if conflicts else "NO_CONFLICT_DETECTED",
        conflicts=sorted(conflicts, key=lambda r: r["des"]),
        ambiguous=sorted(ambiguous),
    )


def _signature(part: Row) -> str | None:
    """料号、值、封装、局部几何、板面及逐脚网络须同时一致。"""
    pads = part.get("pads", [])
    nets = part.get("pin_nets") or {}
    identity = part.get("part_identity") or {}
    if (
        part.get("locked")
        or part.get("has_through_hole")
        or not part.get("fp_verified")
        or part.get("fp_reference_conflict")
        or part.get("local_mirror_pending")
        or not all(part.get(k) for k in ("mpn", "val", "fp_uuid", "bbox", "layer"))
        or identity.get("Manufacturer Part") != [part["mpn"]]
        or any(len(v) > 1 for v in identity.values())
        or len(pads) != 2
        or len(nets) != 2
        or len(set(nets.values())) != 2
        or {pad.get("num") for pad in pads} != nets.keys()
        or any(not pad.get("net") or pad["net"] != nets[pad["num"]] for pad in pads)
    ):
        return None
    keys = ("mpn", "val", "fp_uuid", "bbox", "body_bbox", "layer", "side", "pin_nets")
    return json.dumps(
        [identity, [part.get(k) for k in keys], sorted(pads, key=lambda p: p["num"])],
        sort_keys=True,
    )


def _cycles(rows: list[Row], protected: set[str]) -> dict[str, str]:
    """每个归属和每个位置均唯一，才接受任意长度的置换环。"""
    owners: dict[str, list[str]] = defaultdict(list)
    slots: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        owners[row["expected"]].append(row["des"])
        slots[row["nearest"]].append(row["des"])
    edges = {ds[0]: slots[a][0] for a, ds in owners.items() if len(ds) == len(slots[a]) == 1}
    result = {}
    seen: set[str] = set()
    for start in edges:
        path = []
        current = start
        while current in edges and current not in seen:
            seen.add(current)
            path.append(current)
            current = edges[current]
        if current == start and len(path) > 1 and protected.isdisjoint(path):
            result.update({d: edges[d] for d in path})
    return result


def propose_exchanges(
    graph: c.UnifiedCircuitGraph,
    parts: Row,
    conflicts: list[Row],
    protected: set[str],
) -> dict[str, str]:
    """不从共享电源猜归属。独立图页分区和唯一局部导线必须共同确认。"""
    topo = Topology(graph, partition_modules(graph, use_placement=False), None)
    groups: dict[tuple[str, str, tuple[str, ...]], list[Row]] = defaultdict(list)
    for row in conflicts:
        d = row["des"]
        if not row["nearest"] or not row["expected"]:
            continue
        part = parts[d]
        uid, anchor = part["uid"], parts[row["expected"]]["uid"]
        if (
            topo.kind[uid] not in {"cap", "res", "ind"}
            or topo.local[uid] != {anchor}
            or not topo.owner.get(uid)
            or topo.owner[uid] != topo.anchors.get(anchor)
            or len(topo.nets[uid]) != 2
            or len(topo.pins[uid]) != 2
            or {p.pin_number: p.archive_net for p in topo.pins[uid]} != part.get("pin_nets")
            or any(graph.nets[k].has_conflict for k in topo.nets[uid])
            or any(pin.net_conflict or pin.geometry_conflict for pin in topo.pins[uid])
        ):
            continue
        signature = _signature(part)
        if signature is not None:
            groups[signature, topo.kind[uid], tuple(sorted(topo.nets[uid]))].append(row)
    return {d: slot for rows in groups.values() for d, slot in _cycles(rows, protected).items()}
