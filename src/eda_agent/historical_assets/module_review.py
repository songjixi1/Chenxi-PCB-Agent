"""按实际选区复核功能，不把可裁切、规则覆盖、实测合格混为一谈。"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

import contracts as c
from eda_agent.module_engine.hierarchy import module_uid

from .completeness import (
    FunctionCompletenessReport,
    FunctionCompletenessStatus,
    PeripheralRequirement,
    PeripheralStatus,
    passive_kind,
)
from .models import AssetCategory
from .project_parser import MinedComponent, MinedProject

Row = dict[str, Any]


def _bridge(
    core: MinedComponent, others: list[MinedComponent], boundary: set[str]
) -> FunctionCompletenessReport | None:
    """只覆盖有器件库佐证的单全桥、双输入、低侧采样支路。其他接口留待核图。"""
    from .miner import _is_connector, _is_motor_driver

    if not _is_motor_driver(core):
        return None
    channels = str(core.device_attributes.get("Number of H-bridges", "")).strip()
    names = {k: v.strip().upper() for k, v in core.pin_name_by_number().items()}
    labels = set(names.values())
    supplies = {"VM", "VMOT", "PVDD", "PVIN"}
    returns = {"GND", "PGND", "VSS"}
    sense = {"ISEN", "ISENSE", "SENSE"}
    controls = labels & {"IN1", "IN2", "INA", "INB", "PWM", "DIR", "PH"}
    outputs = labels & {"OUT1", "OUT2", "OUTA", "OUTB", "M+", "M-"}
    aux = {"VREF", "EN", "ENABLE", "SLEEP", "NSLEEP", "VDD", "VCC"}
    known = supplies | returns | sense | controls | outputs | aux | {"EP", "NC"}
    if (
        channels != "1"
        or any(_is_motor_driver(p) for p in others)
        or not labels <= known
        or not (labels & supplies and labels & returns and labels & sense)
        or controls not in ({"IN1", "IN2"}, {"INA", "INB"}, {"PWM", "DIR"}, {"PWM", "PH"})
        or outputs not in ({"OUT1", "OUT2"}, {"OUTA", "OUTB"}, {"M+", "M-"})
        or len(names) != len(core.pins)
        or {pad.number for pad in core.pads} != names.keys()
        or any(len({p.net for p in core.pads if p.number == n}) != 1 for n in names)
    ):
        return None

    def nets(group: set[str]) -> set[str]:
        return {pad.net for pad in core.pads if names[pad.number] in group}

    def pair(part: MinedComponent, a: set[str], b: set[str]) -> bool:
        return (
            len(a) == len(b) == 1
            and a.isdisjoint(b)
            and "" not in a | b
            and len(part.pins) == len(part.pads) == 2
            and {pad.number for pad in part.pads} == {pin.number for pin in part.pins}
            and len({pad.number for pad in part.pads}) == 2
            and part.nets() == a | b
        )

    supply, ref, shunt = nets(supplies), nets(returns), nets(sense)
    load, inputs = nets(outputs), nets(controls)
    checks: list[PeripheralRequirement] = []

    def check(code: str, label: str, group: set[str], matches: Iterable[MinedComponent]) -> None:
        hits = sorted(matches, key=lambda p: p.designator)
        members = [p.designator for p in hits]
        terminals = nets(group)
        checks.append(
            PeripheralRequirement(
                code=code,
                label=label,
                member_designators=members,
                status=(
                    PeripheralStatus.EVIDENCED_IN_ASSET
                    if members
                    else PeripheralStatus.MISSING_FROM_ASSET
                ),
                evidence=sorted(
                    f"{core.designator}.{p.number} {names[p.number]}"
                    for p in core.pads
                    if names[p.number] in group
                )
                + sorted(
                    f"{part.designator}[{part.unique_id}].{pad.number}"
                    for part in hits
                    if part is not core
                    for pad in part.pads
                    if pad.net in terminals
                ),
            )
        )

    isolated = [supply, ref, shunt, load, inputs]
    valid = (
        all("" not in group for group in isolated)
        and len(supply) == len(ref) == len(shunt) == 1
        and len(inputs) == len(load) == 2
        and len(set().union(*isolated)) == sum(map(len, isolated))
        and nets({"EP"}) <= ref
        and not nets({"NC"}) - {""}
    )
    check("bridge_pins", "桥臂供电、输出、采样及控制分网", labels, [core] if valid else [])
    exposed = nets(aux) | inputs | supply | ref
    check(
        "interface",
        "供电、参考与控制端口",
        supplies | returns | aux | controls,
        [core]
        if exposed <= boundary
        and "" not in exposed
        and not nets(aux) & (ref | load | shunt | inputs)
        else [],
    )
    check(
        "input_capacitor",
        "电源到参考地的本地电容",
        supplies | returns,
        (p for p in others if pair(p, supply, ref) and passive_kind(p) == "cap"),
    )
    check(
        "current_sense_shunt",
        "采样端到参考地的分流电阻",
        sense | returns,
        (
            p
            for p in others
            if pair(p, shunt, ref)
            and passive_kind(p) == "res"
            and re.search(r"采样电阻|分流器|current sense|shunt", " ".join(p.device_tags), re.I)
        ),
    )
    connectors = [
        p
        for p in others
        if load <= p.nets()
        and (_is_connector(p) or re.search(r"弯插|直插式连接器|排针|排母", p.part_name or ""))
    ]
    check(
        "load_interface",
        "两路输出引出到端口或接插件",
        outputs,
        connectors or ([core] if load <= boundary else []),
    )
    missing = [r.code for r in checks if r.status != PeripheralStatus.EVIDENCED_IN_ASSET]
    return FunctionCompletenessReport(
        asset_id=module_uid([core.unique_id], [core.unique_id, *(p.unique_id for p in others)]),
        asset_name=core.designator,
        category=AssetCategory.MOTOR_DRIVER,
        topology="single_h_bridge",
        rule_version="single_h_bridge_v1",
        status=(
            FunctionCompletenessStatus.INCOMPLETE
            if missing
            else FunctionCompletenessStatus.COMPLETE_EVIDENCED
        ),
        requirements=checks,
        blocking_missing_codes=missing,
        notes=["仅核对单全桥低侧采样支路拓扑。仍须核实电容容量、限流、接口电平与功率条件。"],
    )


def single_part_review(
    part: MinedComponent, boundary: set[str]
) -> FunctionCompletenessReport | None:
    """仅证明单件结构。每个脚号必须唯一对应一个物理焊盘和一个外部端口。"""
    from .miner import _is_connector

    connector = _is_connector(part)
    count = len(part.pins)
    if not connector and count != 2:
        return None
    numbers = {pin.number for pin in part.pins}
    missing = []
    if not part.footprint_verified or not part.footprint_uuid:
        missing.append("unverified_footprint")
    if (
        not count
        or not all(numbers)
        or len(numbers) != count
        or len(part.pads) != count
        or {pad.number for pad in part.pads} != numbers
        or len({p.pad_id for p in part.pads if p.pad_id}) != count
        or len(boundary) != count
        or part.nets() != boundary
    ):
        missing.append("pin_pad_port_mapping")
    return FunctionCompletenessReport(
        asset_id=module_uid([part.unique_id], [part.unique_id]),
        asset_name=part.designator,
        category=AssetCategory.INTERFACE if connector else AssetCategory.OTHER,
        topology="single_component",
        rule_version="single_component_v1",
        status=FunctionCompletenessStatus.INCOMPLETE
        if missing
        else FunctionCompletenessStatus.COMPLETE_EVIDENCED,
        blocking_missing_codes=missing,
        requirements=[
            PeripheralRequirement(
                code="single_component",
                label="封装已核实且引脚、焊盘和端口一一对应",
                status=PeripheralStatus.MISSING_FROM_ASSET
                if missing
                else PeripheralStatus.EVIDENCED_IN_ASSET,
                member_designators=[part.designator],
                evidence=[
                    f"脚 {p.number} 对应焊盘 {p.pad_id}"
                    for p in sorted(part.pads, key=lambda p: p.number)
                ],
            )
        ],
        notes=["只核实单件结构，不证明外围电路完整、极性、供电方向、额定参数或电气适用性。"],
    )


def topology_review(
    project: MinedProject, members: set[str], anchor: str, boundary: set[str]
) -> FunctionCompletenessReport:
    from .completeness import audit_module_function_completeness

    parts = project.component_by_uid()
    if (
        anchor not in members
        or not members <= parts.keys()
        or len(parts) != len(project.components)
    ):
        raise ValueError("功能复核所需的锚点或成员缺失、重复")
    if len(members) == 1 and (single := single_part_review(parts[anchor], boundary)):
        return single
    bridge = _bridge(parts[anchor], [parts[u] for u in sorted(members - {anchor})], boundary)
    return bridge or audit_module_function_completeness(
        project, members, anchor, boundary_nets=boundary
    )


def apply_gaps(report: Row, gaps: list[str]) -> Row:
    """存在来源缺口时，不能仅因脚网齐全就在顶层宣称完整。"""
    status = report.get("topology_status", report["status"])
    result = dict(report, source_gaps=gaps, complete_for_reuse=False, electrically_verified=False)
    if status == FunctionCompletenessStatus.COMPLETE_EVIDENCED:
        if gaps:
            result.update(
                topology_status=status, status=FunctionCompletenessStatus.INCOMPLETE.value
            )
        else:
            result["complete_for_reuse"] = True
    return result


def source_review(
    project: MinedProject,
    partition: c.ModulePartitionResult,
    members: set[str],
    anchor: str,
    swaps: dict[str, str],
    schematic: Row,
    blockers: list[str],
) -> Row:
    """保留裁定后的实际成员，对换绑件沿用已核实的原图槽位。"""
    result = topology_review(project, members, anchor, set(schematic["boundary_nets"]))
    owners = {uid: m.module_id for m in partition.modules for uid in m.member_component_ids}
    owner = owners.get(anchor)
    assigned = {uid for uid, group in owners.items() if group == owner}
    replaced = {new: old for old, new in swaps.items()}
    unresolved = sorted(u for u in members if replaced.get(u, u) not in assigned)
    omitted = sorted(assigned - members - swaps.keys())
    gaps = []
    if blockers:
        gaps.append("source_check")
    if result.topology == "single_component":
        # 单件不要求带出所属功能模块。原分区待定项仍在选区报告中披露。
        unresolved, omitted = [], []
    else:
        if not owner or unresolved:
            gaps.append("ownership")
        if omitted:
            gaps.append("omitted_members")
    if any(
        "PCB_PAD_DERIVED_STUB" in pins.values()
        for pins in schematic.get("source_pin_evidence", {}).values()
    ):
        gaps.append("missing_source_wire")
    report = apply_gaps(result.model_dump(mode="json"), gaps)
    return {
        **report,
        "anchor_uid": anchor,
        "member_uids": sorted(members),
        "ownership_unconfirmed": unresolved,
        "omitted_uids": omitted,
    }


def review_summary(report: Row) -> Row:
    """检索和计划只展开阻断项，完整逐脚依据保留在 check 和 show 中。"""
    keys = (
        "status",
        "topology",
        "rule_version",
        "blocking_missing_codes",
        "source_gaps",
        "complete_for_reuse",
        "electrically_verified",
    )
    return {key: report[key] for key in (*keys, "topology_status") if key in report}
