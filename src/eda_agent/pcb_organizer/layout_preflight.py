"""初排前复核同版引文、逐脚图板证据和可验证的外围路径。只生成事实，不修改电路。"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from typing import Any

import contracts as c
from eda_agent.historical_assets.completeness import (
    PeripheralStatus,
    board_power_requirements,
    passive_kind,
)
from eda_agent.historical_assets.project_parser import MinedComponent
from eda_agent.module_engine.manual_review import review_manuals
from eda_agent.module_engine.manual_sources import ManualIndex, identity, load_manuals

from .board_channels import _BRIDGE_OUT, ChannelPlan, plan_board_channels
from .layout_preview import _is_connector_part

Row = dict[str, Any]
_GROUND = {"GND", "PGND", "AGND", "VSS"}
_POWER = {"VIN", "VCC", "VDD", "VM", "VMOT", "PVIN", "AVDD", "VBAT"}
_EXPOSED = {"EP", "POWERPAD"}


def _bridge_errors(
    nets: dict[str, str], branches: dict[str, list[set[str]]], loads: set[str]
) -> list[tuple[str, str]]:
    """仅核对带电机供电脚和成对输出的单桥。跨输出电容不能作为负载或电源旁路。"""
    errors = []
    vm = nets.get("VM") or nets.get("VMOT")
    ground = nets.get("GND") or nets.get("PGND")
    outputs = [n for name, n in nets.items() if _BRIDGE_OUT.fullmatch(name)]
    if not vm or not ground or vm == ground or {vm, ground} not in branches["cap"]:
        errors.append(("BRIDGE_SUPPLY", "电机电源与回流端未分开或缺少跨接两端的旁路电容"))
    if len(set(outputs)) != 2 or any(not n or n in (vm, ground) or n not in loads for n in outputs):
        errors.append(("BRIDGE_OUTPUT", "两路桥输出须分离并有可核实的负载或引出端"))
    if "ISEN" in nets:
        sense = nets["ISEN"]
        if (
            not sense
            or sense in [vm, *outputs]
            or (sense != ground and {sense, ground} not in branches["res"])
        ):
            errors.append(("BRIDGE_SENSE", "检流端缺少到参考地的直接连接或采样电阻"))
    if "VREF" in nets and (not nets["VREF"] or nets["VREF"] in [ground, *outputs]):
        errors.append(("BRIDGE_REFERENCE", "参考脚悬空或与地、桥输出重合"))
    return errors


def check_circuit(
    board: Row,
    graph: c.UnifiedCircuitGraph,
    members: tuple[MinedComponent, ...],
    index: ManualIndex,
    *,
    supply_declarations: list[Row] | None = None,
) -> tuple[Row, Row, ManualIndex, ChannelPlan | None]:
    """不接受上次审查状态。每次从当前主板和冻结引文重新计算，不以网名猜功能。"""
    review, selected = review_manuals(graph, board, index)
    parts = {part["uid"]: part for part in board["components"]}
    mined = {m.unique_id: m for m in members}
    if len(mined) != len(members) or {u: m.designator for u, m in mined.items()} != {
        u: p["des"] for u, p in parts.items()
    }:
        raise ValueError("完整性检查的器件身份与主板不一致")
    sources = {m.key: m for m in selected.records}
    builtin = {m.key: m for m in load_manuals().records}
    groups = {d: group for group in review["groups"] for d in group["designators"]}
    # 同步可能丢失分类标签，仅从匹配的内置同版手册恢复拓扑。相互矛盾时阻断。
    typed = []
    declared: dict[str, str] = {}
    for member in members:
        info = groups[member.designator]
        identity_key = identity(
            [info[k] or "" for k in ("manufacturer", "mpn", "package", "variant")]
        )
        entry = builtin.get(identity_key)
        if (
            entry
            and entry.topology
            and entry == sources.get(identity_key)
            and info["status"] == "CITED"
        ):
            declared[member.unique_id] = entry.topology
            member = replace(member, device_tags=(*member.device_tags, entry.topology))
        typed.append(member)
    power = board_power_requirements(tuple(typed))
    branches: dict[str, list[set[str]]] = defaultdict(list)
    peers: dict[str, set[str]] = defaultdict(set)
    for member in members:
        kind = passive_kind(member)
        if kind and len(member.pads) == len(member.pins) == 2 and len(member.nets()) == 2:
            if {p.number for p in member.pads} == {p.number for p in member.pins}:
                branches[kind].append(member.nets())
        if not kind:
            for net in member.nets():
                peers[net].add(member.unique_id)
    blockers: list[Row] = []
    warnings: list[Row] = []
    cores: list[Row] = []
    unresolved: list[Row] = []
    # 无显式网名的同一条本地导线也不能把不同的 PCB 网络连成一条。
    for wire in sorted(graph.local_wires.values(), key=lambda w: w.branch_key):
        resolved = {graph.pins[k].resolved_net for k in wire.connected_pin_keys} - {None, ""}
        if len(resolved) > 1:
            blockers.append(
                dict(
                    code="WIRE_NET_CONFLICT",
                    message="同一图页线组对应多个板网",
                    branch=wire.branch_key,
                    nets=sorted(resolved),
                    pin_keys=sorted(wire.connected_pin_keys),
                )
            )
    for pad in sorted(graph.pads.values(), key=lambda p: p.pad_key):
        if pad.doc_uuid != board["pcb_doc_uuid"] or not pad.pcb_net:
            continue
        if len(pad.matched_pin_keys) != 1:
            blockers.append(
                dict(
                    code="PAD_MAPPING",
                    uid=pad.component_unique_id,
                    des=parts[pad.component_unique_id]["des"],
                    net=pad.pcb_net,
                    pad=pad.pad_id,
                    message="带网焊盘缺少唯一的原理图引脚映射",
                )
            )
    for item in review["instances"]:
        uid, des, pins = item["uid"], item["des"], item["pins"]
        group = groups[des]
        key = identity([group[k] or "" for k in ("manufacturer", "mpn", "package", "variant")])
        names = {p["name"].upper() for p in pins}
        bridge = (
            bool(names & {"VM", "VMOT"})
            and sum(bool(_BRIDGE_OUT.fullmatch(name)) for name in names) == 2
        )
        connector = _is_connector_part(dict(parts[uid], des=""))
        active = any(
            tag in text.lower()
            for text in (*mined[uid].device_tags, mined[uid].attributes.get("Type", ""))
            for tag in (
                "芯片",
                "稳压器",
                "驱动器",
                "运算放大器",
                "微控制器",
                "传感器",
                "mcu",
                "regulator",
            )
        )
        required = (
            uid in power
            or bridge
            or active
            or key in builtin
            or (
                len(pins) >= 3
                and not connector
                and (
                    group["citations"]
                    or names & _POWER
                    or names & {"PH", "SW", "LX", "BOOT", "FB", "VREF", "VOUT"}
                    or (
                        group["manufacturer"]
                        and group["mpn"]
                        and any(p["name"] and p["name"] != p["number"] for p in pins)
                    )
                )
            )
        )

        def block(
            code: str, message: str, *, uid: str = uid, des: str = des, **details: Any
        ) -> None:
            blockers.append(dict(code=code, uid=uid, des=des, message=message, **details))

        def warn(
            code: str, message: str, *, uid: str = uid, des: str = des, **details: Any
        ) -> None:
            warnings.append(dict(code=code, uid=uid, des=des, message=message, **details))

        nets: dict[str, str] = {}
        for pin in pins:
            pads = pin["pads"]
            contact = graph.pins[pin["pin_key"]].contact_state
            number = pin["number"]
            name = pin["name"].upper()
            values = {p["pcb_net"] or "" for p in pads}
            net = next(iter(values)) if len(values) == 1 else ""
            nets[name] = net
            if (
                pin["status"] == "CONFLICT"
                or len(values) > 1
                or len(pin["net_keys"]) > 1
                or any(p["number"] != number for p in pads)
                or pin["schematic_net"]
                and pin["schematic_net"] != net
                or (not pads and required)
                or any(p["state"] == "AMBIGUOUS" for p in pads)
                or contact == c.ContactState.MULTIPLE_GROUPS
            ):
                block("PIN_NET_CONFLICT", f"{number} 脚图板接网或焊盘映射异常", pin=pin)
            elif name in {"NC", "N/C"} and net and required:
                block("NC_CONNECTED", f"{number} 脚标为不连接却已接网", pin=pin)
            elif required and name in _POWER | _GROUND and not net:
                warn("SUPPLY_OPEN", f"{number} 脚 {name} 未接网", pin=pin)
            elif net and not pin["schematic_net"]:
                unresolved.append(
                    dict(
                        uid=uid,
                        des=des,
                        number=number,
                        pcb_net=net,
                        contact=contact.value,
                        pin_key=pin["pin_key"],
                    )
                )
                if required and contact in (c.ContactState.NO_CONTACT, c.ContactState.NOT_LOCATED):
                    warn("CONTACT_UNVERIFIED", f"{number} 脚带板网但缺少图页接触证据", pin=pin)
        if item["binding"] == "CONFLICT" and not any(
            b.get("uid") == uid and b["code"] == "PIN_NET_CONFLICT" for b in blockers
        ):
            block("PAD_CONFLICT", "图板焊盘绑定冲突")
        if uid in declared and (uid not in power or power[uid][0] != declared[uid]):
            warn("POWER_TOPOLOGY", "手册拓扑与器件类别或引脚证据冲突")
        if not required:
            continue
        record = sources.get(key)
        topology = power[uid][0] if uid in power else "bridge" if bridge else "NOT_EVALUATED"
        core: Row = dict(uid=uid, des=des, topology=topology, pins=pins, mpn=group["mpn"])
        cores.append(core)
        topics = {"pins", "layout"}
        if topology != "NOT_EVALUATED":
            topics.add("application")
        # 镜像必须与随包已核对的同一版原文摘录完全一致，单凭自报摘要不放行。
        refs = record.references if record else []
        hashes = {r.sha256 for r in refs if r.sha256}
        trusted = all(r.source == "manufacturer" for r in refs) or (
            record == builtin.get(key) and len(hashes) == 1 and all(r.sha256 for r in refs)
        )
        missing = sorted(topics.difference(group["subjects"]))
        core["sources"] = [
            dict(
                document=r.document,
                revision=r.revision,
                location=r.location,
                source=r.source,
                subject=r.subject,
                url=r.url,
                sha256=r.sha256,
                finding=r.finding,
            )
            for r in refs
        ]
        if group["status"] != "CITED" or missing or not trusted or len(hashes) > 1 or not pins:
            warn(
                "MANUAL_REQUIRED",
                "同版手册或器件标注待核，按实际封装布局",
                attributes=item["attributes"],
                missing=missing,
                issues=group["issues"]
                + ([] if trusted else ["原厂来源或镜像摘要未核实"])
                + ([] if pins else ["缺少可核对的符号引脚"]),
                mpn=group["mpn"],
            )
        else:
            expected = {n for ref in refs if ref.subject == "pins" for n in ref.pins}
            numbers = [p["number"] for p in pins]
            if not expected.issubset(numbers) or len(set(numbers)) != len(numbers):
                warn("PIN_TABLE", "手册与符号脚号不全或重复")
            for pin in pins:
                name = pin["name"].upper()
                if not pin["expected"] and name in _EXPOSED:
                    continue
                if len(pin["expected"]) != 1 or pin["expected"][0].upper() != name:
                    warn("PIN_FUNCTION", f"{pin['number']} 脚功能与手册不符或缺证", pin=pin)
        grounds = {
            p["resolved_net"] for p in pins if p["name"].upper() in _GROUND and p["resolved_net"]
        }
        if grounds & {p["resolved_net"] for p in pins if p["name"].upper() in _POWER}:
            block("SUPPLY_SHORT", "电源输入与参考地同网")
        if topology in {"bridge", "buck", "ldo"} and any(
            nets[n] not in grounds for n in names & _EXPOSED
        ):
            warn("EXPOSED_PAD", "裸露焊盘与参考地接网关系需核实")
        if names & {"PH", "SW", "LX"} and names & {"FB", "VSENSE", "BOOT"} and uid not in power:
            warn("POWER_TOPOLOGY", "开关电源拓扑缺证，无法核实外围支路")
        if uid in power:
            checks = power[uid][1]
            core["requirements"] = [r.model_dump(mode="json") for r in checks]
            for req in checks:
                if req.blocking and req.status != PeripheralStatus.EVIDENCED_IN_ASSET:
                    warn(
                        req.code.upper(),
                        req.label + "缺失、接网不符或证据不足",
                        evidence=req.evidence,
                        state=req.status.value,
                    )
        if bridge:
            loads = {n for n in mined[uid].nets() if peers[n] - {uid}}
            for code, message in _bridge_errors(nets, branches, loads):
                warn(code, message)

    gaps: list[Row] = []
    channels = None
    if (
        any(n.has_conflict for n in graph.nets.values())
        and not review["summary"]["conflicting_instances"]
    ):
        blockers.append(dict(code="NET_CONFLICT", message="网络存在未定位的图板冲突"))
    if not blockers:
        # 即使重载旧版通道选项，也按当前规则查缺入口，预留板边不能补足电气证据。
        channels = plan_board_channels(
            board, graph, intake=True, supply_declarations=supply_declarations
        )
        gaps = channels.supply_gaps or []
        # 孤立无源网络的名称不能证明供电职责。转换链依赖或主件电源脚才报告缺源风险。
        inputs = {
            p["resolved_net"]
            for core in cores
            for p in core["pins"]
            if p["name"].upper() in _POWER | {"VREF", "IN", "VI", "VS"}
        }
        for gap in gaps:
            if gap["kind"] == "MISSING_SOURCE" and (gap["dependent_rails"] or gap["net"] in inputs):
                warnings.append(dict(code=gap["kind"], net=gap["net"], message=gap["question"]))
    return (
        dict(
            status="BLOCKED" if blockers else "READY",
            source_sha256=board["archive_sha256"],
            index_sha256=selected.digest(),
            cores=cores,
            blockers=blockers,
            warnings=warnings,
            channel_status="UNKNOWN" if channels is None else "COMPUTED",
            supply_gaps=gaps,
            pcb_only_pin_count=len(unresolved),
            unnamed_schematic_pins=unresolved,
            scope="仅核实列明的支路和图板冲突。单侧网、共享外围归属、选型和未覆盖拓扑仍需复核。",
        ),
        review,
        selected,
        channels,
    )


def reasons(report: Row) -> list[str]:
    return [f"{b.get('des', '')} {b['message']}".strip() for b in report["blockers"]]


def writable(report: Row) -> bool:
    """仅接受当前预检生成的无写入阻断报告，签前仍须独立重算。"""
    return (
        report.get("status") == "READY"
        and report.get("blockers") == []
        and report.get("channel_status") == "COMPUTED"
    )
