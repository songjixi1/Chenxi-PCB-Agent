"""只读 ECO 变更单。右侧是内存中的拟议状态，不能用作执行计划或重开读回证据。"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from contracts import (
    ComponentEntity,
    DiffPurpose,
    EcoImpactReport,
    ModulePartitionResult,
    UnifiedCircuitGraph,
    canonical_digest,
)
from eda_agent.circuit_graph.source_guard import source_conflicts
from eda_agent.eco_planner.additions import AddComponent
from eda_agent.graph_diff import diff
from eda_agent.material_values import value_key
from eda_agent.module_engine import verify_partition_conservation

from .electrical import evaluate_electrical_margin
from .intent_parser import _resolve_component_token, parse_eco_intent, unparsed_intent_fragments
from .planner import EcoPlanningOptions, build_eco_plan

_Edits = tuple[tuple[str, str, str], ...]
_MODEL_EDIT = re.compile(
    r"(?:将|把)?\s*([a-zA-Z0-9_-]+)\s*的?型号\s*从\s*([a-zA-Z0-9_./+-]+)"
    r"\s*(?:更换为|换为|改为|替换为)\s*([a-zA-Z0-9_./+-]+)"
)


@dataclass(frozen=True, eq=False)
class _Material:
    value: str | None
    model: str | None
    model_basis: str | None
    footprint_uuid: str | None
    supplier_part: str | None
    supplier: str | None
    manufacturer: str | None

    def _key(self) -> tuple[object, ...]:
        return (
            value_key(self.value),
            self.model,
            self.model_basis,
            self.footprint_uuid,
            self.supplier_part,
            self.supplier,
            self.manufacturer,
        )

    def __hash__(self) -> int:
        return hash(self._key())

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Material) and self._key() == other._key()


def _material(component: ComponentEntity) -> _Material:
    def identity(model: str | None, basis: str | None) -> _Material:
        attrs = component.attributes
        return _Material(
            component.value,
            model,
            basis,
            component.footprint_uuid,
            attrs.get("Supplier Part", "").strip() or None,
            attrs.get("Supplier", "").strip() or None,
            attrs.get("Manufacturer", "").strip() or None,
        )

    for key in ("Manufacturer Part", "historical.mpn", "MPN"):
        model = component.attributes.get(key, "").strip()
        if model:
            return identity(model, key)
    basis = "device_uuid" if component.device_uuid else None
    return identity(component.device_uuid, basis)


def _quantities(before: int, after: int) -> dict[str, int]:
    return {"before_quantity": before, "after_quantity": after, "quantity_delta": after - before}


def _bom_diff(
    before: dict[str, ComponentEntity], after: dict[str, ComponentEntity]
) -> dict[str, Any]:
    """按物理 UID 只计一次；另按物料分组，覆盖改值转入已有物料和同数量换位。"""
    rows: dict[str, list[dict[str, Any]]] = {"added": [], "removed": [], "changed": []}
    left: dict[_Material, list[str]] = defaultdict(list)
    right: dict[_Material, list[str]] = defaultdict(list)
    for uid in sorted(before.keys() | after.keys()):
        old = _material(before[uid]) if uid in before else None
        new = _material(after[uid]) if uid in after else None
        if old:
            left[old].append(uid)
        if new:
            right[new].append(uid)
        if old == new:
            continue
        category = "added" if not old else "removed" if not new else "changed"
        rows[category].append(
            {
                "component_unique_id": uid,
                "designator": (before[uid] if old else after[uid]).designator,
                "before": asdict(old) if old else None,
                "after": asdict(new) if new else None,
                **_quantities(int(old is not None), int(new is not None)),
            }
        )
    rows["materials"] = [
        {
            **asdict(item),
            "before_designators": sorted(before[uid].designator for uid in left[item]),
            "after_designators": sorted(after[uid].designator for uid in right[item]),
            **_quantities(len(left[item]), len(right[item])),
        }
        for item in (left | right)
        if left[item] != right[item]
    ]
    return {**rows, **_quantities(len(before), len(after))}


def _replace_models(graph: UnifiedCircuitGraph, edits: _Edits) -> dict[str, ComponentEntity]:
    replacements = {}
    for target, before, after in edits:
        uid = _resolve_component_token(target, graph)
        if not uid:
            raise ValueError(f"换型目标不存在或身份不唯一：{target}")
        component = graph.components[uid]
        material = _material(component)
        key = material.model_basis
        if (
            not key
            or not before.strip()
            or not after.strip()
            or material.model != before
            or before == after
            or uid in replacements
        ):
            raise ValueError(f"型号缺失、已漂移、重复或未变化：{target}")
        # 替件的引脚、器件库与封装兼容性未核实，只投影用户提出的物料字段。
        updates: dict[str, Any] = {"library_verified": False}
        if key == "device_uuid":
            updates["device_uuid"] = after
        else:
            updates["attributes"] = {**component.attributes, key: after}
            if component.value == before and not (
                component.attributes.get("Value") or component.attributes.get("historical.value")
            ):
                # 归档投影在无 Value 时会用型号作为展示值。
                updates["value"] = after
        replacements[uid] = component.model_copy(update=updates)
    return replacements


def _project(
    graph: UnifiedCircuitGraph, components: dict[str, ComponentEntity], removed: set[str]
) -> UnifiedCircuitGraph:
    """保留网络和布线，裁掉被移除器件的端点。悬空线与走线清理另行评审。"""
    pin_keys = {k for k, p in graph.pins.items() if p.component_unique_id in removed}
    pad_keys = {k for k, p in graph.pads.items() if p.component_unique_id in removed}
    projected = graph.model_copy(
        update={
            "components": components,
            "pins": {k: p for k, p in graph.pins.items() if k not in pin_keys},
            "pads": {k: p for k, p in graph.pads.items() if k not in pad_keys},
            "nets": {
                k: n.model_copy(
                    update={
                        "pin_keys": [pk for pk in n.pin_keys if pk not in pin_keys],
                        "pad_keys": [pk for pk in n.pad_keys if pk not in pad_keys],
                    }
                )
                for k, n in graph.nets.items()
            },
            "pcb_placements": {
                k: p
                for k, p in graph.pcb_placements.items()
                if p.component_unique_id not in removed
            },
            "sub_parts": {
                k: s for k, s in graph.sub_parts.items() if s.component_unique_id not in removed
            },
            "local_wires": {
                k: w.model_copy(
                    update={
                        "connected_pin_keys": [
                            pk for pk in w.connected_pin_keys if pk not in pin_keys
                        ]
                    }
                )
                for k, w in graph.local_wires.items()
            },
            "cross_doc_identity": [
                i for i in graph.cross_doc_identity if i.component_unique_id not in removed
            ],
        }
    )
    return projected.model_copy(update={"graph_digest": canonical_digest(projected)})


def _net_effects(
    graph: UnifiedCircuitGraph, projected: UnifiedCircuitGraph, targets: set[str]
) -> list[dict[str, Any]]:
    effects = []
    for key, net in sorted(graph.nets.items()):
        if net.is_explicit_empty:
            continue
        owners = {graph.pins[k].component_unique_id for k in net.pin_keys if k in graph.pins}
        owners.update(graph.pads[k].component_unique_id for k in net.pad_keys if k in graph.pads)
        if not owners & targets:
            continue
        retained = projected.nets[key]
        effects.append(
            {
                "net_key": key,
                "name": net.net_name,
                "target_component_ids": sorted(owners & targets),
                "protected_component_ids": sorted(owners - targets),
                "removed_pin_keys": sorted(set(net.pin_keys) - set(retained.pin_keys)),
                "removed_pad_keys": sorted(set(net.pad_keys) - set(retained.pad_keys)),
                "retained_pin_keys": sorted(retained.pin_keys),
                "retained_pad_keys": sorted(retained.pad_keys),
            }
        )
    return effects


def _estimate_cut(graph: UnifiedCircuitGraph, effects: list[dict[str, Any]]) -> dict[str, Any]:
    """缺证时不宣称覆盖完整。图、板分开数端点，避免同一物理连接被计两次。"""
    internal, boundary, uncertain = [], [], []
    single_pins, single_pads = [], []
    for effect in effects:
        if not (effect["removed_pin_keys"] or effect["removed_pad_keys"]):
            continue
        key = effect["net_key"]
        net = graph.nets[key]
        pins, pads = effect["retained_pin_keys"], effect["retained_pad_keys"]
        if (
            net.has_conflict
            or any(pk not in graph.pins for pk in pins)
            or any(pk not in graph.pads for pk in pads)
            or len(set(pins)) != len(pins)
            or len(set(pads)) != len(pads)
        ):
            uncertain.append(key)
        elif not pins and not pads:
            internal.append(key)
        else:
            boundary.append(key)
            if effect["removed_pin_keys"] and len(pins) == 1:
                single_pins.extend(pins)
            if effect["removed_pad_keys"] and len(pads) == 1:
                single_pads.extend(pads)
    return {
        "topology_basis": "ESTIMATE_ONLY",
        "topology_note": "仅按已知端点估算。单端残留需逐侧核查，空列表不能证明无风险。",
        "internal_nets": internal,
        "cascaded_boundary_nets": boundary,
        "dangling_pin_keys": sorted(single_pins),
        "dangling_pad_keys": sorted(single_pads),
        "unclassified_nets": uncertain,
    }


def _proposed_operations(
    graph: UnifiedCircuitGraph, bom: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """从同一份逐件明细生成两侧审阅清单，不生成可执行指令。"""
    schematic = []
    pcb = []
    for row in [*bom["removed"], *bom["changed"]]:
        component = graph.components[row["component_unique_id"]]
        before, after = row["before"], row["after"]
        if after is None:
            sch_action, pcb_action = "REMOVE_COMPONENT", "REMOVE_FOOTPRINT"
        elif before["model"] != after["model"]:
            sch_action, pcb_action = "REPLACE_MODEL", "REVIEW_FOOTPRINT"
        else:
            sch_action, pcb_action = "UPDATE_VALUE", "VERIFY_VALUE_SYNC"
        schematic.append(
            {
                **row,
                "document_uuids": component.schematic_doc_uuids,
                "action": sch_action,
            }
        )
        pcb.append(
            {
                "component_unique_id": component.unique_id,
                "designator": component.designator,
                "document_uuid": graph.project.primary_pcb_doc_uuid,
                "primitive_id": component.pcb_primitive_id,
                "action": pcb_action,
            }
        )
    return schematic, pcb


def _addition_record(
    source: Path,
    graph: UnifiedCircuitGraph,
    partition: ModulePartitionResult,
    intent: str,
    additions: list[AddComponent],
) -> dict[str, Any]:
    from .additions import analyze_additions

    bridge, rows, parts, impact = analyze_additions(source, graph, additions)
    proposed = dict(graph.components)
    affected = []
    for row, part in zip(rows, parts, strict=True):
        target = row["target_designator"]
        uid = "proposed:" + target
        if uid in proposed:
            raise ValueError("补件规划身份冲突")
        pair = row["value_override"]
        proposed[uid] = ComponentEntity(
            unique_id=uid,
            designator=target,
            footprint_uuid=part["footprint_uuid"],
            value=pair[1] if pair else part["value"],
            library_verified=False,
            device_uuid=None if pair else part["device_uuid"],
            attributes={"Manufacturer Part": part["mpn"]} if not pair and part["mpn"] else {},
        )
        affected.append(dict(component_unique_id=uid, designator=target))
    return dict(
        status="ANALYSIS_ONLY",
        basis="仅按显式补件声明估算，未写入或重开。",
        intent=intent,
        project_uuid=graph.project.project_uuid,
        partition_digest=partition.partition_digest,
        add_components=rows,
        cbb_input=bridge,
        impact_analysis=impact,
        affected_components=affected,
        protected_components=[
            dict(component_unique_id=uid, designator=graph.components[uid].designator)
            for uid in sorted(graph.components)
        ],
        schematic_operations=[dict(**a, action="ADD_COMPONENT") for a in affected],
        pcb_operations=[dict(**a, action="ADD_FOOTPRINT") for a in affected],
        bom_diff=_bom_diff(graph.components, proposed),
        blocking_reasons=[],
        risks=[
            "旧件全部保护。位号和脚网须经增量预检和重开实读，改值件须重新选型。",
            "供电方向、极性、额定参数、布线及整板电气适用性待核实。",
        ],
        preexisting_issues=[i.model_dump(mode="json") for i in graph.coverage.preexisting_issues],
    )


def build_change_record(
    graph: UnifiedCircuitGraph,
    partition: ModulePartitionResult,
    intent: str,
    *,
    remove_modules: tuple[str, ...] | None = None,
    value_edits: _Edits | None = None,
    source: Path | None = None,
    add_components: list[AddComponent] | None = None,
    model_edits: _Edits = (),
) -> dict[str, Any]:
    """合并规划器的裁剪及改值分析与换型候选；所有输出均只供工程师审阅。"""
    if (
        graph.graph_digest != canonical_digest(graph)
        or partition.graph_digest != graph.graph_digest
        or partition.partition_digest != canonical_digest(partition)
        or not verify_partition_conservation(partition, graph)["passed"]
        or graph.coverage.entities_total != len(graph.components)
        or any(uid != c.unique_id for uid, c in graph.components.items())
    ):
        raise ValueError("基线图或模块分区摘要、物理器件集合不一致")
    if add_components is not None:
        if not source or not add_components or remove_modules or value_edits or model_edits:
            raise ValueError("单件补入须绑定宿主归档并独立成单，不可夹带删除、换型或旧件改值")
        return _addition_record(source, graph, partition, intent, add_components)
    # 先隔离明确的换型语句，避免把型号当作电气参数。
    models = _replace_models(graph, model_edits or tuple(_MODEL_EDIT.findall(intent)))
    parsed = parse_eco_intent(
        _MODEL_EDIT.sub("换型", intent),
        graph,
        partition,
        explicit_remove_modules=remove_modules,
        explicit_value_edits=value_edits,
    )
    if parsed.unresolved_mentions:
        raise ValueError("、".join(parsed.unresolved_mentions))
    exclusive = {uid for m in partition.modules for uid in m.member_component_ids}
    removed = {
        uid
        for m in partition.modules
        if m.module_id in parsed.remove_module_ids
        for uid in m.member_component_ids
    }
    values = {e.component_unique_id for e in parsed.value_edits}
    edited = models.keys() | values
    targets = removed | edited
    if not targets or edited - exclusive or edited & removed:
        raise ValueError("改版目标为空、共享、待裁定、未归属或与裁剪冲突")
    components = {uid: c for uid, c in graph.components.items() if uid not in removed}
    components.update(models)
    for edit in parsed.value_edits:
        uid = edit.component_unique_id
        baseline = graph.components[uid]
        observed = (baseline.value or "").strip()
        if observed in (
            baseline.attributes.get("Manufacturer Part"),
            baseline.attributes.get("historical.mpn"),
        ) and not (baseline.attributes.get("Value") or baseline.attributes.get("historical.value")):
            raise ValueError(f"{edit.designator} 缺少原值，不能把型号当作电气参数")
        if (
            not observed
            or not edit.after_value
            or observed != edit.before_value
            or observed == edit.after_value
        ):
            raise ValueError(f"原值已漂移或未变化：{edit.designator}")
        attributes = dict(components[uid].attributes)
        for key in ("Value", "historical.value"):
            if key in attributes:
                attributes[key] = edit.after_value
        components[uid] = components[uid].model_copy(
            update={"value": edit.after_value, "attributes": attributes}
        )

    blocks = []
    if partition.requires_user_confirmation:
        blocks.append("分区仍需裁定，所有器件保持保护。")
    if (
        graph.coverage.identities_unresolved
        or graph.coverage.entities_matched != len(graph.components)
        or graph.coverage.missing_items
        or any(n.has_missing_evidence for n in graph.nets.values())
    ):
        blocks.append("工程身份或连接证据不足，只能估算已知器件的物料变化。")
    conflicts = source_conflicts(graph, targets)
    if conflicts:
        blocks.append("目标范围存在既有电气冲突。")
    review = None
    if (removed or values) and not blocks:
        review = build_eco_plan(
            graph,
            partition,
            intent,
            options=EcoPlanningOptions(
                explicit_remove_modules=parsed.remove_module_ids,
                explicit_value_edits=tuple(
                    (e.component_unique_id, e.before_value, e.after_value)
                    for e in parsed.value_edits
                ),
            ),
        )
    margins = (
        review.margin_checks
        if review
        else tuple(
            evaluate_electrical_margin(
                graph.components[e.component_unique_id],
                before_value=e.before_value,
                after_value=e.after_value,
            )
            for e in parsed.value_edits
        )
    )
    projected = _project(graph, components, removed)
    facts = diff(graph, projected, DiffPurpose.CROSS_VERSION)
    impact = (review.plan.impact_analysis if review else EcoImpactReport()).model_dump(mode="json")
    effects = _net_effects(graph, projected, targets)
    if blocks:
        impact.update(_estimate_cut(graph, effects))
    else:
        impact["topology_basis"] = "ANALYSIS_ONLY"
    protected = graph.components.keys() - targets if not blocks else set(graph.components)
    impact.update(
        {
            "direct_component_ids": sorted(targets),
            "removed_component_ids": sorted(removed),
            "protected_component_ids": sorted(protected),
            "protected_shared_resources": sorted(partition.shared_component_ids),
            "affected_nets": effects,
        }
    )
    risks = list(blocks)
    fragments = unparsed_intent_fragments(
        intent if model_edits else _MODEL_EDIT.sub("", intent),
        explicit_remove=remove_modules is not None,
        explicit_values=value_edits is not None,
    )
    if fragments:
        risks.append("部分原文未参与自动解析，请核对显式参数和剩余片段，勿推定已覆盖全部要求。")
    risks.extend(m.summary for m in margins if m.status != "PASS")
    if removed:
        risks.append("复核内部网、跨模块边界、孤立端点与残余铜线，未假设自动清线。")
    if models:
        risks.append("替件仅作物料候选，须独立核验引脚、符号、封装及电气兼容性。")
    if any(
        not graph.components[uid].schematic_doc_uuids or not graph.components[uid].pcb_primitive_id
        for uid in targets
    ):
        risks.append("部分目标缺少图页或 PCB 图元身份，须重新核验映射。")
    bom = _bom_diff(graph.components, components)
    schematic, pcb = _proposed_operations(graph, bom)

    def refs(ids: set[str]) -> list[dict[str, str]]:
        return [
            {"component_unique_id": uid, "designator": graph.components[uid].designator}
            for uid in sorted(ids)
        ]

    return {
        "status": "BLOCKED" if blocks else "ANALYSIS_ONLY",
        "basis": "拟议变更投影，未执行、未重开验证，仅用于评审。",
        "project_uuid": graph.project.project_uuid,
        "partition_digest": partition.partition_digest,
        "intent": intent,
        "unparsed_fragments": fragments,
        "remove_modules": list(parsed.remove_module_ids),
        "affected_components": refs(targets),
        "protected_components": refs(protected),
        "impact_analysis": impact,
        "schematic_operations": schematic,
        "pcb_operations": pcb,
        "bom_diff": bom,
        "risks": risks,
        "blocking_reasons": blocks,
        "blocking_ambiguities": [a.component_unique_id for a in partition.ambiguous_components],
        "margin_checks": [asdict(m) for m in margins],
        "acceptance_checks": list(review.acceptance_checks) if review else [],
        "preexisting_issues": [i.model_dump(mode="json") for i in facts.preexisting_issues],
        "source_conflicts": list(conflicts),
        # 无写操作和读回预期，仅输出跨版本投影的客观字段，不作执行成败分类。
        "graph_diff": {
            **facts.model_dump(
                mode="json",
                include={
                    "diff_id",
                    "purpose",
                    "left_graph_digest",
                    "right_graph_digest",
                    "new_issues",
                    "missing_data_items",
                    "incomparable_items",
                },
            ),
            "changes": [
                change.model_dump(
                    mode="json", include={"target_ref", "field_name", "left_value", "right_value"}
                )
                for change in facts.expected_changes + facts.unexpected_changes
            ],
        },
    }
