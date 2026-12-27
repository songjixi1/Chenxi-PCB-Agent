"""单模块四维事实与局部裁定。仅在本次提取中换绑，不更改全板分区。"""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import contracts as c
from eda_agent.circuit_graph.source_guard import require_consistent_source, source_conflicts
from eda_agent.module_engine.decision_history import net_members
from eda_agent.module_engine.hierarchy import module_identities, module_uid
from eda_agent.module_engine.net_classifier import net_classes_for_preview

from .models import OwnershipBinding
from .module_review import single_part_review, source_review
from .project_parser import MinedComponent, MinedProject

DEFAULT_NEIGHBOR_MIL = 500.0


class ModuleMaturity(StrEnum):
    """离线核验最多支持封装。实例化与用户验收应各有独立证据。"""

    REFERENCE_CANDIDATE = "REFERENCE_CANDIDATE"
    PACKABLE = "PACKABLE"
    INSTANTIABLE = "INSTANTIABLE"
    USER_VALIDATED = "USER_VALIDATED"


def digest(value: Any) -> str:
    raw = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(raw.encode()).hexdigest()


class EquivalenceRebindDecision(c.ContractModel):
    """复核人自述，绑定本次选区与完整裁定版本，不代表已授权 EDA 写入。"""

    replaced_uid: str
    adopted_uid: str
    reviewer: str
    reason: str
    binding: OwnershipBinding
    scope_digest: str
    status: Literal["REBOUND_BY_SPATIAL_EQUIVALENCE"] = "REBOUND_BY_SPATIAL_EQUIVALENCE"

    @classmethod
    def for_check(
        cls,
        report: dict[str, Any],
        *,
        replaced_uid: str,
        adopted_uid: str,
        reviewer: str,
        reason: str,
    ) -> EquivalenceRebindDecision:
        return cls(
            replaced_uid=replaced_uid,
            adopted_uid=adopted_uid,
            reviewer=reviewer,
            reason=reason,
            binding=report["binding"],
            scope_digest=report["scope_digest"],
        )


def _normalize(value: str | None) -> str:
    # 保留 SI 倍率大小写，不能把毫和兆归一到同一规格。
    return "".join(unicodedata.normalize("NFKC", value or "").split()).replace("μ", "u")


def nonpolar_evidence(
    device_tags: Iterable[str],
    attributes: Mapping[str, str],
    pin_names: Iterable[str | None],
) -> bool:
    """只有明确的无极性证据才允许交换两端。未知类型按有向器件处理。"""
    tags = " ".join(device_tags).lower()
    polarity = attributes.get("Polarity", attributes.get("极性", "")).lower()
    pins = {(name or "").strip().upper() for name in pin_names}
    if (
        polarity in {"polarized", "polar", "有极性", "yes"}
        or pins & {"+", "-", "A", "K", "ANODE", "CATHODE", "POS", "NEG"}
        or re.search(r"钽|电解|有极性|tantalum|electrolytic|diode|二极管", tags)
    ):
        return False
    return polarity in {"nonpolar", "non-polar", "无极性", "no"} or bool(
        re.search(r"无极性|陶瓷电容|瓷片电容|电阻|mlcc|ceramic capacitor|resistor|non-?polar", tags)
    )


def equivalence_signature(part: MinedComponent) -> dict[str, Any] | None:
    """签名需有完整图板端点、一致的封装及足够的规格证据。"""
    pins = {p.number for p in part.pins}
    nets = {pad.number: pad.net for pad in part.pads}
    value, mpn = _normalize(part.value), _normalize(part.mpn)
    if (
        not part.footprint_uuid
        or not part.footprint_verified
        or not part.library_verified
        or any(
            part.attributes.get(key) and _normalize(part.attributes[key]) != actual
            for key, actual in (("Value", value), ("Manufacturer Part", mpn))
        )
        or part.attributes.get("Footprint", part.footprint_uuid) != part.footprint_uuid
        or any(not num.strip() or net != net.strip() for num, net in nets.items())
        or not (value or mpn)
        or part.uid_from_pcb_primitive_fallback
        or len(part.schematic_refs) != 1
        or not pins
        or None in pins
        or "" in pins
        or len(pins) != len(part.pins)
        or pins != nets.keys()
        or any(nets[p.number] != p.net for p in part.pads)
        or not any(nets.values())
    ):
        return None
    unordered = len(pins) == 2 and nonpolar_evidence(
        part.device_tags, part.attributes, (p.name for p in part.pins)
    )
    return {
        "footprint_uuid": part.footprint_uuid,
        "normalized_value_or_mpn": value or mpn,
        "mpn": mpn,
        "pin_count": len(pins),
        "unordered": unordered,
        "pin_net_signature": sorted(nets.values()) if unordered else dict(sorted(nets.items())),
    }


def _select(
    project: MinedProject,
    partition: c.ModulePartitionResult,
    module_id: str | None,
    members: Sequence[str] | None,
    anchor: str | None,
) -> tuple[str, set[str], str]:
    def resolve(ref: str) -> str:
        matches = [x.unique_id for x in project.components if ref in (x.unique_id, x.designator)]
        if not ref or len(matches) != 1:
            raise ValueError(f"成员位号或 UID 不是唯一身份：{ref}")
        return matches[0]

    if module_id is not None:
        ids = module_identities(partition)
        module = next(
            (m for m in partition.modules if module_id in (m.module_id, ids[m.module_id])), None
        )
        if module is None or members is not None:
            raise ValueError("请选择一个有效模块，或单独提交显式成员与锚点")
        module_id = module.module_id
        selected = set(module.member_component_ids)
        if not anchor and len(module.anchor_component_ids) != 1:
            raise ValueError("模块没有唯一核心，请显式指定锚点")
        core = resolve(anchor) if anchor else module.anchor_component_ids[0]
    else:
        if not members or isinstance(members, str) or not anchor:
            raise ValueError("显式提取需要成员集合与核心锚点")
        selected = {resolve(ref) for ref in members}
        if len(members) != len(selected):
            raise ValueError("所选成员重复")
        core = resolve(anchor)
        module_id = "module-" + digest([project.board_uuid, sorted(selected), core])[:16]
    if core not in selected:
        raise ValueError("锚点必须属于所选成员")
    return module_id, selected, core


def spatial_facts(
    project: MinedProject,
    selected: set[str],
    anchor: str,
    threshold: float,
) -> dict[str, Any]:
    parts = project.component_by_uid()
    ref = parts[anchor].placement
    rows: list[dict[str, Any]] = []
    for uid in sorted(selected):
        item = parts[uid]
        loc = item.placement
        if not loc or not ref:
            continue
        dx, dy = loc.x_mil - ref.x_mil, loc.y_mil - ref.y_mil
        distances = [
            math.hypot(loc.x_mil - other.x_mil, loc.y_mil - other.y_mil)
            for key in selected - {uid}
            if (other := parts[key].placement)
        ]
        rows.append(
            dict(
                uid=uid,
                designator=item.designator,
                dx_mil=round(dx, 4),
                dy_mil=round(dy, 4),
                angle_deg=loc.angle_deg,
                side=loc.side,
                distance_to_anchor_mil=math.hypot(dx, dy),
                nearest_member_distance_mil=min(distances, default=None),
            )
        )
    return {
        "anchor_uid": anchor,
        "anchor_designator": parts[anchor].designator,
        "far_threshold_mil": threshold,
        "members": rows,
        "far_member_warnings": [
            row
            for row in rows
            if row["uid"] != anchor
            and row["nearest_member_distance_mil"] is not None
            and row["nearest_member_distance_mil"] > threshold
        ],
    }


def _candidates(
    graph: c.UnifiedCircuitGraph,
    parts: dict[str, MinedComponent],
    selected: set[str],
    space: dict[str, Any],
) -> list[dict[str, Any]]:
    ref = parts[space["anchor_uid"]].placement
    result = []
    if ref is None:
        return []
    for far in space["far_member_warnings"]:
        old = parts[far["uid"]]
        signature = equivalence_signature(old)
        if not signature or source_conflicts(graph, [old.unique_id], scoped=True):
            continue
        for uid in sorted(parts.keys() - selected):
            new = parts[uid]
            loc = new.placement
            if not loc or loc.doc_uuid != ref.doc_uuid:
                continue
            distance = math.hypot(loc.x_mil - ref.x_mil, loc.y_mil - ref.y_mil)
            if (
                distance > space["far_threshold_mil"]
                or equivalence_signature(new) != signature
                or source_conflicts(graph, [uid], scoped=True)
            ):
                continue
            result.append(
                dict(
                    replaced_uid=old.unique_id,
                    adopted_uid=uid,
                    replaced_designator=old.designator,
                    adopted_designator=new.designator,
                    old_distance_mil=far["distance_to_anchor_mil"],
                    new_distance_mil=distance,
                    signature=signature,
                    replaced_pin_nets={p.number: p.net for p in old.pads},
                    adopted_pin_nets={p.number: p.net for p in new.pads},
                )
            )
    return sorted(result, key=lambda row: (row["replaced_uid"], row["new_distance_mil"]))


def _schematic(
    graph: c.UnifiedCircuitGraph, partition: c.ModulePartitionResult, selected: set[str]
) -> dict[str, Any]:
    connected = net_members(graph)
    classes = net_classes_for_preview(graph)
    pending = {x.component_unique_id for x in partition.ambiguous_components}
    pins = {k: p for k, p in graph.pins.items() if p.component_unique_id in selected}
    topology = []
    private: list[str] = []
    boundary: list[str] = []
    for key, uids in sorted(connected.items()):
        if not uids & selected:
            continue
        net = graph.nets[key]
        outside = uids - selected
        local = sorted(pins.keys() & set(net.pin_keys))
        rail = classes[key] in (c.NetClass.POWER, c.NetClass.GROUND)
        external = bool(outside or rail or len(local) < 2)
        (boundary if external else private).append(net.net_name)
        topology.append(
            dict(
                net=net.net_name,
                net_class=classes[key].value,
                boundary=external,
                external_uids=sorted(outside),
                external_pending_uids=sorted(outside & pending),
                pins=local,
            )
        )
    return {
        "members": {graph.components[u].designator: u for u in sorted(selected)},
        "pins": {
            k: dict(
                uid=p.component_unique_id,
                number=p.pin_number,
                name=p.pin_name,
                schematic_net=p.archive_net,
                resolved_net=p.resolved_net,
                contact=p.contact_state.value,
            )
            for k, p in sorted(pins.items())
        },
        "wire_groups": [
            b.model_dump(mode="json")
            for _, b in sorted(graph.local_wires.items())
            if pins.keys() & set(b.connected_pin_keys)
        ],
        "pending_uids": sorted(selected & pending),
        "networks": topology,
        "private_nets": private,
        "boundary_nets": boundary,
    }


def _verify_source_wires(
    source: dict[str, MinedComponent],
    scope: dict[str, Any],
    schematic: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, dict[str, str]]:
    """保留原图证据级别。裁切补写的边界引线不能反向证明源图有网标。"""
    archive_names = {
        (source[p["uid"]].designator, p["number"]): p["schematic_net"]
        for p in scope["pins"].values()
    }
    private = set(scope["private_nets"])
    levels: dict[str, dict[str, str]] = {}
    expected = {
        (des, p.number): p.net for des, uid in scope["members"].items() for p in source[uid].pads
    }
    for key, net in sorted(expected.items()):
        obs = schematic.get(key)
        if obs is None or (obs["nets"] and obs["nets"] != [net]):
            raise ValueError(f"源图引脚 {key} 缺失或网标冲突")
        if not net:
            if obs["touched"]:
                raise ValueError(f"源图引脚 {key} 已接线而焊盘空网")
            kind = "UNCONNECTED"
        elif obs["nets"]:
            kind = "SCHEMATIC_LABEL"
        elif archive_names.get(key) == net:
            kind = "SCHEMATIC_FLAG"
        elif net in private:
            groups = obs["wire_groups"]
            if len(groups) != 1:
                raise ValueError(f"原理图内部网络 {net} 缺少唯一线组")
            peers = {k for k, v in schematic.items() if groups[0] in v["wire_groups"]}
            if len(peers) < 2 or peers != {k for k, v in expected.items() if v == net}:
                raise ValueError(f"原理图内部网络 {net} 与焊盘端点不完整同构")
            kind = "PCB_NAME_WIRE_TOPOLOGY"
        else:
            kind = "PCB_NAME_BOUNDARY_WIRE" if obs["touched"] else "PCB_PAD_DERIVED_STUB"
        levels.setdefault(key[0], {})[key[1]] = kind
    return levels


def evaluate_module(
    project: MinedProject,
    partition: c.ModulePartitionResult,
    binding: OwnershipBinding,
    connections: dict[tuple[str, str], dict[str, Any]],
    *,
    module_id: str | None,
    members: Sequence[str] | None,
    anchor: str | None,
    far_threshold_mil: float,
    rebind_decisions: Sequence[EquivalenceRebindDecision],
) -> dict[str, Any]:
    """仅消费已解析的离线事实。换绑前后的范围分别检查，防止移除冲突件来掩盖反证。"""
    graph = project.graph
    if graph is None or not math.isfinite(far_threshold_mil) or far_threshold_mil <= 0:
        raise ValueError("需要完整源图与有限正数近邻阈值")
    mid, selected, core = _select(project, partition, module_id, members, anchor)
    identity = module_uid([core], selected)
    if module_id is not None:
        module_id = mid
        identity = module_identities(partition)[mid]
    # 按模块查看时，分区表可能尚未纳入原理图直连的错位件。仅纳入同时具有
    # 原理图推荐和本地线组实证的待裁定项，仍由来源守卫阻断未经裁定的提取。
    if module_id is not None:
        direct = set()
        for branch in graph.local_wires.values():
            peers = {graph.pins[k].component_unique_id for k in branch.connected_pin_keys}
            if selected & peers:
                direct.update(peers)
        selected.update(
            item.component_unique_id
            for item in partition.ambiguous_components
            if item.reason_code == c.AmbiguityReasonCode.SCH_PCB_CONFLICT
            and item.recommended_module_id == module_id
            and item.component_unique_id in direct
        )
    parts = project.component_by_uid()
    selection = dict(
        module_id=module_id,
        members=sorted(selected) if members is not None else None,
        anchor=core,
        far_threshold_mil=far_threshold_mil,
    )
    scope_digest = digest(selection)
    space = spatial_facts(project, selected, core, far_threshold_mil)
    candidates = _candidates(graph, parts, selected, space)
    pairs = {(row["replaced_uid"], row["adopted_uid"]) for row in candidates}
    swaps: dict[str, str] = {}
    decisions = []
    for decision in rebind_decisions:
        decision = EquivalenceRebindDecision.model_validate(decision.model_dump())
        old, new = decision.replaced_uid, decision.adopted_uid
        if decision.binding != binding or decision.scope_digest != scope_digest:
            raise ValueError("换绑决策的来源、归属版本或选区已变化")
        if not decision.reviewer.strip() or not decision.reason.strip():
            raise ValueError("换绑需要明确复核人和理由")
        if (old, new) not in pairs or old in swaps or new in swaps.values():
            raise ValueError("换绑不等价、重复、有电气冲突或不满足近邻条件")
        swaps[old] = new
        decisions.append(decision.model_dump(mode="json"))
    effective = (selected - swaps.keys()) | set(swaps.values())
    rebound = frozenset(swaps) | frozenset(swaps.values())
    conflicts = source_conflicts(graph, selected | effective, scoped=True)
    blockers = []
    schematic = _schematic(graph, partition, selected)
    single = (
        single_part_review(parts[core], set(schematic["boundary_nets"]))
        if members is not None and len(selected) == 1
        else None
    )
    if single and not single.complete:
        blockers.append("单件封装未核实或引脚、物理焊盘、端口未一一对应")
    for ids in [selected, effective] if swaps else [selected]:
        try:
            require_consistent_source(
                graph,
                ids,
                partition,
                scoped=True,
                rebound_uids=rebound,
                single_part=single is not None,
            )
        except ValueError as exc:
            if swaps:
                raise
            blockers.append(str(exc))
    for uid in sorted(selected | effective):
        part = parts[uid]
        if (
            part.uid_from_pcb_primitive_fallback
            or len(part.schematic_refs) != 1
            or not part.placement
            or not part.footprint_uuid
            or part.attributes.get("Footprint") != part.footprint_uuid
            or not part.device_uuid
            or not part.symbol_uuid
            or part.attributes.get("Designator") != part.designator
        ):
            blockers.append(f"成员 {uid} 缺少唯一图板身份、封装或位姿")
    wire_errors: list[str] = []
    try:
        schematic["source_pin_evidence"] = _verify_source_wires(parts, schematic, connections)
    except ValueError as exc:
        wire_errors.append(str(exc))
        blockers.extend(wire_errors)
    if swaps and blockers:
        raise ValueError("、".join(blockers))
    if {old for old, _ in pairs} - swaps.keys():
        blockers.append("存在待确认的空间等价换绑候选")
    review = source_review(project, partition, effective, core, swaps, schematic, blockers)
    return {
        "function_completeness": review,
        "module_id": mid,
        "module_uid": identity,
        "selection": selection,
        "scope_digest": scope_digest,
        "binding": binding.model_dump(mode="json"),
        "schematic_ownership": schematic,
        "pcb_spatial_ownership": space,
        "electrical_consistency": {
            "conflicts": list(conflicts),
            "blockers": [*conflicts, *wire_errors],
            "electrically_verified": False,
        },
        "extraction_blockers": blockers,
        "equivalence_candidates": candidates,
        "rebind_decisions": decisions,
        "effective_members": {parts[u].designator: u for u in sorted(effective)},
        "maturity": (
            ModuleMaturity.REFERENCE_CANDIDATE if blockers else ModuleMaturity.PACKABLE
        ).value,
    }


def check_module(
    source: Path,
    *,
    library_root: Path,
    module_id: str | None = None,
    members: Sequence[str] | None = None,
    anchor: str | None = None,
    far_threshold_mil: float = DEFAULT_NEIGHBOR_MIL,
    rebind_decisions: Sequence[EquivalenceRebindDecision] = (),
) -> dict[str, Any]:
    """按分区 ID 或显式位号、UID 与锚点核验，不写库、不自动替换。"""
    from .extraction import inspect_module_source

    return evaluate_module(
        *inspect_module_source(source, library_root),
        module_id=module_id,
        members=members,
        anchor=anchor,
        far_threshold_mil=far_threshold_mil,
        rebind_decisions=rebind_decisions,
    )
