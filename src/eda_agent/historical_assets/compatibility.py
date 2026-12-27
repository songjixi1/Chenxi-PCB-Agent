"""跨模块确定性兼容性引擎。

核心约束：
- 任意 UNKNOWN/PARTIAL 参数都不得被自动转换为 COMPATIBLE；
- 模块 Pair 的总体裁决若包含 UNKNOWN/NEEDS_REVIEW/INCOMPATIBLE 检查，绝不返回 COMPATIBLE；
- 质量等级、网络隔离、UID 冲突、网络映射与电源预算均输出明确规则编号与证据说明。
"""

from __future__ import annotations

import hashlib
from typing import Any

from .asset_contract import (
    AssetContract,
    ContractElectricalType,
    ContractPort,
    ContractPortRole,
    ElectricalRange,
    ParameterStatus,
)
from .composition_models import (
    CompositionDisposition,
    InterfaceBinding,
    ModuleCompatibilityReport,
    ModuleInstance,
    NetworkMapping,
    PortLink,
    UidConflict,
)
from .models import (
    CheckSource,
    CompatibilityCheck,
    CompatibilityVerdict,
    DesignRequirement,
    QualityLevel,
)


def _check_id(seed: str) -> str:
    return "chk-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:14]


def _add_check(
    checks: list[CompatibilityCheck],
    *,
    kind: str,
    requirement: str,
    verdict: CompatibilityVerdict,
    detail: str,
    rule_id: str,
    asset_id: str | None = None,
    blocking: bool | None = None,
) -> None:
    checks.append(
        CompatibilityCheck(
            check_id=_check_id(f"{rule_id}|{asset_id}|{requirement}|{detail}"),
            kind=kind,
            requirement=requirement,
            asset_id=asset_id,
            verdict=verdict,
            detail=detail,
            rule_id=rule_id,
            source=CheckSource.DETERMINISTIC,
            evidence=[],
            blocking=(
                verdict is CompatibilityVerdict.INCOMPATIBLE if blocking is None else blocking
            ),
        )
    )


def _combine(checks: list[CompatibilityCheck]) -> CompatibilityVerdict:
    verdicts = {check.verdict for check in checks}
    for verdict in (
        CompatibilityVerdict.INCOMPATIBLE,
        CompatibilityVerdict.NEEDS_REVIEW,
        CompatibilityVerdict.UNKNOWN,
    ):
        if verdict in verdicts:
            return verdict
    return CompatibilityVerdict.COMPATIBLE


def _range_bounds(
    electrical: ElectricalRange,
) -> tuple[ParameterStatus, float | None, float | None]:
    return electrical.status, electrical.min_value, electrical.max_value


def _compare_source_to_sink(
    source: ElectricalRange,
    sink: ElectricalRange,
    *,
    source_external_voltage: float | None = None,
) -> tuple[CompatibilityVerdict, str]:
    """比较电源/信号源输出范围与接收端允许输入范围。"""
    source_min: float | None
    source_max: float | None
    if source_external_voltage is not None:
        source_status = ParameterStatus.KNOWN
        source_min = source_external_voltage
        source_max = source_external_voltage
    else:
        source_status, source_min, source_max = _range_bounds(source)
    sink_status, sink_min, sink_max = _range_bounds(sink)

    if sink_status is ParameterStatus.UNKNOWN and sink.nominal_value is None:
        return (
            CompatibilityVerdict.UNKNOWN,
            "接收端缺少可核实的输入范围/逻辑电平证据，不能判定电压兼容",
        )
    if source_status is ParameterStatus.UNKNOWN and source_external_voltage is None:
        return (
            CompatibilityVerdict.UNKNOWN,
            "源端缺少可核实的输出电压证据，不能判定电压兼容",
        )

    # 先检查已知边界是否发生确定冲突。
    if sink_max is not None and source_min is not None and source_min > sink_max + 1e-9:
        return (
            CompatibilityVerdict.INCOMPATIBLE,
            f"源端最小电压 {source_min}V 超过接收端上限 {sink_max}V",
        )
    if sink_min is not None and source_max is not None and source_max < sink_min - 1e-9:
        return (
            CompatibilityVerdict.INCOMPATIBLE,
            f"源端最大电压 {source_max}V 低于接收端下限 {sink_min}V",
        )

    if (
        source_min is not None
        and source_max is not None
        and sink_min is not None
        and sink_max is not None
        and source_status is ParameterStatus.KNOWN
        and sink_status is ParameterStatus.KNOWN
    ):
        if source_min >= sink_min - 1e-9 and source_max <= sink_max + 1e-9:
            return (
                CompatibilityVerdict.COMPATIBLE,
                f"源端 {source_min}~{source_max}V 完全位于接收端允许范围 {sink_min}~{sink_max}V",
            )
        return (
            CompatibilityVerdict.INCOMPATIBLE,
            f"源端 {source_min}~{source_max}V 未完全落在接收端允许范围 {sink_min}~{sink_max}V",
        )

    return (
        CompatibilityVerdict.UNKNOWN,
        (
            f"范围证据不完整：源端 {source_min}~{source_max}V（{source_status.value}），"
            f"接收端 {sink_min}~{sink_max}V（{sink_status.value}）；仅已知边界未冲突"
        ),
    )


def evaluate_power_link(
    source_contract: AssetContract | None,
    source_port: ContractPort | None,
    sink_contract: AssetContract,
    sink_port: ContractPort,
    *,
    source_instance: str | None,
    sink_instance: str,
    target_net_name: str,
    external_supply_voltage: float | None = None,
    required_load_current_a: float | None = None,
) -> list[CompatibilityCheck]:
    """确定性检查电源/外部供电到模块输入端的兼容性。"""
    checks: list[CompatibilityCheck] = []
    asset_id = sink_contract.asset_id

    # 角色检查
    sink_role_ok = sink_port.role in (
        ContractPortRole.POWER_INPUT,
        ContractPortRole.POWER_REFERENCE,
    )
    if external_supply_voltage is None:
        if source_port is None:
            _add_check(
                checks,
                kind="POWER_ROLE",
                requirement="电源连接必须有明确的源端输出端口",
                verdict=CompatibilityVerdict.INCOMPATIBLE,
                detail=f"目标网络 {target_net_name} 缺少源端端口",
                rule_id="R-COMP-POWER-ROLE-001",
                asset_id=asset_id,
            )
        else:
            source_role_ok = source_port.role is ContractPortRole.POWER_OUTPUT
            if source_port.role_status is not ParameterStatus.KNOWN:
                _add_check(
                    checks,
                    kind="POWER_ROLE",
                    requirement="源端必须证明为电源输出",
                    verdict=CompatibilityVerdict.NEEDS_REVIEW,
                    detail=(
                        f"实例 {source_instance} 端口 {source_port.name} 的电源输出角色"
                        f"证据状态为 {source_port.role_status.value}"
                    ),
                    rule_id="R-COMP-POWER-ROLE-002",
                    asset_id=asset_id,
                )
            elif not source_role_ok:
                _add_check(
                    checks,
                    kind="POWER_ROLE",
                    requirement="源端必须证明为电源输出",
                    verdict=CompatibilityVerdict.INCOMPATIBLE,
                    detail=(
                        f"实例 {source_instance} 端口 {source_port.name} 角色为 "
                        f"{source_port.role.value}，不是 POWER_OUTPUT"
                    ),
                    rule_id="R-COMP-POWER-ROLE-003",
                    asset_id=asset_id,
                )
            else:
                _add_check(
                    checks,
                    kind="POWER_ROLE",
                    requirement="源端必须证明为电源输出",
                    verdict=CompatibilityVerdict.COMPATIBLE,
                    detail=(f"实例 {source_instance} 端口 {source_port.name} 为有证据的电源输出"),
                    rule_id="R-COMP-POWER-ROLE-004",
                    asset_id=asset_id,
                )

    if sink_port.role_status is not ParameterStatus.KNOWN:
        _add_check(
            checks,
            kind="POWER_SINK_ROLE",
            requirement="接收端必须证明为电源输入",
            verdict=CompatibilityVerdict.NEEDS_REVIEW,
            detail=(
                f"实例 {sink_instance} 端口 {sink_port.name} 的电源输入角色证据状态为 "
                f"{sink_port.role_status.value}"
            ),
            rule_id="R-COMP-POWER-SINK-ROLE-001",
            asset_id=asset_id,
        )
    elif not sink_role_ok:
        _add_check(
            checks,
            kind="POWER_SINK_ROLE",
            requirement="接收端必须证明为电源输入",
            verdict=CompatibilityVerdict.INCOMPATIBLE,
            detail=(
                f"实例 {sink_instance} 端口 {sink_port.name} 角色为 "
                f"{sink_port.role.value}，不是 POWER_INPUT/POWER_REFERENCE"
            ),
            rule_id="R-COMP-POWER-SINK-ROLE-002",
            asset_id=asset_id,
        )
    else:
        _add_check(
            checks,
            kind="POWER_SINK_ROLE",
            requirement="接收端必须证明为电源输入",
            verdict=CompatibilityVerdict.COMPATIBLE,
            detail=f"实例 {sink_instance} 端口 {sink_port.name} 为有证据的电源输入",
            rule_id="R-COMP-POWER-SINK-ROLE-003",
            asset_id=asset_id,
        )

    # 电压检查
    voltage_verdict, voltage_detail = _compare_source_to_sink(
        source_port.voltage_range if source_port is not None else ElectricalRange(),
        sink_port.voltage_range,
        source_external_voltage=external_supply_voltage,
    )
    _add_check(
        checks,
        kind="POWER_VOLTAGE",
        requirement=f"目标网络 {target_net_name} 的电压必须被证明兼容",
        verdict=voltage_verdict,
        detail=voltage_detail,
        rule_id="R-COMP-POWER-VOLTAGE-001",
        asset_id=asset_id,
    )

    # 电流/电源预算检查
    if required_load_current_a is None:
        _add_check(
            checks,
            kind="POWER_CURRENT",
            requirement="电源预算必须逐负载复算",
            verdict=CompatibilityVerdict.UNKNOWN,
            detail="缺少该输入端要求的负载电流及瞬态/效率数据，不能判定电流预算通过",
            rule_id="R-COMP-POWER-CURRENT-001",
            asset_id=asset_id,
        )
    elif source_port is not None and source_port.current_range.status is ParameterStatus.UNKNOWN:
        _add_check(
            checks,
            kind="POWER_CURRENT",
            requirement=f"电源输出必须覆盖 {required_load_current_a}A 负载",
            verdict=CompatibilityVerdict.UNKNOWN,
            detail="接收端给出了负载电流，但源端缺少可核实的最大输出电流证据",
            rule_id="R-COMP-POWER-CURRENT-002",
            asset_id=asset_id,
        )
    elif source_port is not None and source_port.current_range.max_value is not None:
        max_current = source_port.current_range.max_value
        if max_current + 1e-9 >= required_load_current_a:
            _add_check(
                checks,
                kind="POWER_CURRENT",
                requirement=f"电源输出必须覆盖 {required_load_current_a}A 负载",
                verdict=CompatibilityVerdict.COMPATIBLE,
                detail=(
                    f"需求负载电流 {required_load_current_a}A，源端标称最大输出 {max_current}A"
                ),
                rule_id="R-COMP-POWER-CURRENT-003",
                asset_id=asset_id,
            )
        else:
            _add_check(
                checks,
                kind="POWER_CURRENT",
                requirement=f"电源输出必须覆盖 {required_load_current_a}A 负载",
                verdict=CompatibilityVerdict.INCOMPATIBLE,
                detail=(f"需求负载电流 {required_load_current_a}A 超过源端最大输出 {max_current}A"),
                rule_id="R-COMP-POWER-CURRENT-004",
                asset_id=asset_id,
            )
    else:
        _add_check(
            checks,
            kind="POWER_CURRENT",
            requirement=f"电源输出必须覆盖 {required_load_current_a}A 负载",
            verdict=CompatibilityVerdict.UNKNOWN,
            detail="缺少可核实的源端电流能力证据",
            rule_id="R-COMP-POWER-CURRENT-005",
            asset_id=asset_id,
        )
    return checks


_SIGNAL_GROUPS: dict[ContractElectricalType, str] = {
    ContractElectricalType.DIGITAL: "DIGITAL",
    ContractElectricalType.COMMUNICATION: "DIGITAL",
    ContractElectricalType.CLOCK: "DIGITAL",
    ContractElectricalType.RESET: "DIGITAL",
    ContractElectricalType.ANALOG: "ANALOG",
    ContractElectricalType.MOTOR: "MOTOR",
    ContractElectricalType.POWER: "POWER",
    ContractElectricalType.GROUND: "GROUND",
    ContractElectricalType.UNKNOWN: "UNKNOWN",
}


def evaluate_signal_link(
    source_contract: AssetContract,
    source_port: ContractPort,
    sink_contract: AssetContract,
    sink_port: ContractPort,
    *,
    target_net_name: str,
) -> list[CompatibilityCheck]:
    """确定性检查信号方向、类型、协议、逻辑电平与驱动能力。"""
    checks: list[CompatibilityCheck] = []
    asset_id = sink_contract.asset_id

    # 1. 方向
    source_ok = source_port.direction.value in ("OUT", "BIDIR")
    sink_ok = sink_port.direction.value in ("IN", "BIDIR")
    if source_port.direction.value == "UNKNOWN" or sink_port.direction.value == "UNKNOWN":
        _add_check(
            checks,
            kind="SIGNAL_DIRECTION",
            requirement=f"目标网络 {target_net_name} 的源/汇方向必须明确",
            verdict=CompatibilityVerdict.UNKNOWN,
            detail=(
                f"源端口方向 {source_port.direction.value}，汇端口方向 "
                f"{sink_port.direction.value}；方向证据不足"
            ),
            rule_id="R-COMP-SIGNAL-DIR-001",
            asset_id=asset_id,
        )
    elif source_ok and sink_ok:
        _add_check(
            checks,
            kind="SIGNAL_DIRECTION",
            requirement=f"目标网络 {target_net_name} 的源/汇方向必须兼容",
            verdict=CompatibilityVerdict.COMPATIBLE,
            detail=(
                f"源端口 {source_port.name} 方向 {source_port.direction.value}，"
                f"汇端口 {sink_port.name} 方向 {sink_port.direction.value}，方向兼容"
            ),
            rule_id="R-COMP-SIGNAL-DIR-002",
            asset_id=asset_id,
        )
    else:
        _add_check(
            checks,
            kind="SIGNAL_DIRECTION",
            requirement=f"目标网络 {target_net_name} 的源/汇方向必须兼容",
            verdict=CompatibilityVerdict.INCOMPATIBLE,
            detail=(
                f"源端口方向 {source_port.direction.value}、汇端口方向 "
                f"{sink_port.direction.value} 不构成源到汇连接"
            ),
            rule_id="R-COMP-SIGNAL-DIR-003",
            asset_id=asset_id,
        )

    # 2. 信号类型
    source_group = _SIGNAL_GROUPS.get(source_port.electrical_type, "UNKNOWN")
    sink_group = _SIGNAL_GROUPS.get(sink_port.electrical_type, "UNKNOWN")
    if source_group == "UNKNOWN" or sink_group == "UNKNOWN":
        _add_check(
            checks,
            kind="SIGNAL_TYPE",
            requirement=f"目标网络 {target_net_name} 的信号类型必须明确",
            verdict=CompatibilityVerdict.UNKNOWN,
            detail=(
                f"源端口类型 {source_port.electrical_type.value}，汇端口类型 "
                f"{sink_port.electrical_type.value}；至少一侧未识别"
            ),
            rule_id="R-COMP-SIGNAL-TYPE-001",
            asset_id=asset_id,
        )
    elif source_group == sink_group:
        _add_check(
            checks,
            kind="SIGNAL_TYPE",
            requirement=f"目标网络 {target_net_name} 的信号类型必须兼容",
            verdict=CompatibilityVerdict.COMPATIBLE,
            detail=(
                f"源端口类型 {source_port.electrical_type.value} 与汇端口类型 "
                f"{sink_port.electrical_type.value} 属于同一信号域"
            ),
            rule_id="R-COMP-SIGNAL-TYPE-002",
            asset_id=asset_id,
        )
    else:
        _add_check(
            checks,
            kind="SIGNAL_TYPE",
            requirement=f"目标网络 {target_net_name} 的信号类型必须兼容",
            verdict=CompatibilityVerdict.INCOMPATIBLE,
            detail=(
                f"源端口类型 {source_port.electrical_type.value} 与汇端口类型 "
                f"{sink_port.electrical_type.value} 不同信号域"
            ),
            rule_id="R-COMP-SIGNAL-TYPE-003",
            asset_id=asset_id,
        )

    # 3. 协议
    if source_port.protocol or sink_port.protocol:
        source_protocol = (source_port.protocol or "").upper()
        sink_protocol = (sink_port.protocol or "").upper()
        if source_port.protocol_status is not ParameterStatus.KNOWN or (
            sink_port.protocol_status is not ParameterStatus.KNOWN
        ):
            _add_check(
                checks,
                kind="SIGNAL_PROTOCOL",
                requirement=f"目标网络 {target_net_name} 的通信协议必须可核实",
                verdict=CompatibilityVerdict.UNKNOWN,
                detail=(
                    f"协议证据不足：源端 {source_port.protocol or '无'} "
                    f"({source_port.protocol_status.value})，汇端 {sink_port.protocol or '无'} "
                    f"({sink_port.protocol_status.value})"
                ),
                rule_id="R-COMP-SIGNAL-PROTOCOL-001",
                asset_id=asset_id,
            )
        elif source_protocol == sink_protocol:
            _add_check(
                checks,
                kind="SIGNAL_PROTOCOL",
                requirement=f"目标网络 {target_net_name} 的通信协议必须一致",
                verdict=CompatibilityVerdict.COMPATIBLE,
                detail=f"源/汇端协议均为有证据的 {source_protocol}",
                rule_id="R-COMP-SIGNAL-PROTOCOL-002",
                asset_id=asset_id,
            )
        else:
            _add_check(
                checks,
                kind="SIGNAL_PROTOCOL",
                requirement=f"目标网络 {target_net_name} 的通信协议必须一致",
                verdict=CompatibilityVerdict.INCOMPATIBLE,
                detail=f"源端协议 {source_protocol} 与汇端协议 {sink_protocol} 不一致",
                rule_id="R-COMP-SIGNAL-PROTOCOL-003",
                asset_id=asset_id,
            )

    # 4. 逻辑电平/信号电压
    voltage_verdict, voltage_detail = _compare_source_to_sink(
        source_port.voltage_range,
        sink_port.voltage_range,
    )
    _add_check(
        checks,
        kind="SIGNAL_LEVEL",
        requirement=f"目标网络 {target_net_name} 的逻辑电平必须被证明兼容",
        verdict=voltage_verdict,
        detail=voltage_detail,
        rule_id="R-COMP-SIGNAL-LEVEL-001",
        asset_id=asset_id,
    )

    # 5. 驱动能力
    if (
        source_port.current_range.status is ParameterStatus.KNOWN
        and sink_port.current_range.status is ParameterStatus.KNOWN
        and source_port.current_range.max_value is not None
        and sink_port.current_range.max_value is not None
    ):
        if source_port.current_range.max_value + 1e-9 >= sink_port.current_range.max_value:
            drive_verdict = CompatibilityVerdict.COMPATIBLE
            drive_detail = (
                f"源端驱动能力 {source_port.current_range.max_value}A，"
                f"汇端需求 {sink_port.current_range.max_value}A"
            )
        else:
            drive_verdict = CompatibilityVerdict.INCOMPATIBLE
            drive_detail = (
                f"源端驱动能力 {source_port.current_range.max_value}A 小于"
                f"汇端需求 {sink_port.current_range.max_value}A"
            )
    else:
        drive_verdict = CompatibilityVerdict.UNKNOWN
        drive_detail = "缺少源端驱动能力或汇端输入电流需求证据，不能判定驱动能力"
    _add_check(
        checks,
        kind="DRIVE_CAPABILITY",
        requirement=f"目标网络 {target_net_name} 的驱动能力必须可核实",
        verdict=drive_verdict,
        detail=drive_detail,
        rule_id="R-COMP-SIGNAL-DRIVE-001",
        asset_id=asset_id,
    )

    # 6. 引脚复用/目标分配
    _add_check(
        checks,
        kind="PIN_CAPABILITY",
        requirement=f"目标网络 {target_net_name} 的引脚复用与能力必须按目标工程校验",
        verdict=CompatibilityVerdict.UNKNOWN,
        detail=(
            "尚未建立目标工程的引脚—网络分配、复用功能与冲突检查；"
            "历史引脚名称不足以证明目标引脚能力"
        ),
        rule_id="R-COMP-SIGNAL-PIN-001",
        asset_id=asset_id,
    )
    return checks


def _quality_rank(quality: QualityLevel) -> int:
    return {
        QualityLevel.UNVERIFIED: 0,
        QualityLevel.PARSED: 1,
        QualityLevel.REVIEWED: 2,
        QualityLevel.ELECTRICALLY_VERIFIED: 3,
        QualityLevel.BOARD_TESTED: 4,
    }[quality]


def _evidence_grade_check(
    check_list: list[CompatibilityCheck],
    contract_a: AssetContract,
    contract_b: AssetContract,
) -> None:
    grade_ok = _quality_rank(contract_a.quality_level) >= _quality_rank(
        QualityLevel.ELECTRICALLY_VERIFIED
    ) and _quality_rank(contract_b.quality_level) >= _quality_rank(
        QualityLevel.ELECTRICALLY_VERIFIED
    )
    _add_check(
        check_list,
        kind="EVIDENCE_GRADE",
        requirement="模块组合的电气兼容结论必须有电气验证级证据",
        verdict=CompatibilityVerdict.COMPATIBLE if grade_ok else CompatibilityVerdict.NEEDS_REVIEW,
        detail=(
            "两个模块均达到电气验证等级"
            if grade_ok
            else (
                f"模块质量等级为 {contract_a.quality_level.value} / "
                f"{contract_b.quality_level.value}，未达到电气验证；只能给出待审兼容性"
            )
        ),
        rule_id="R-COMP-EVIDENCE-GRADE-001",
        asset_id=contract_b.asset_id,
    )


def build_pair_report(
    *,
    instance_a: str,
    instance_b: str,
    contract_a: AssetContract,
    contract_b: AssetContract,
    checks: list[CompatibilityCheck],
) -> ModuleCompatibilityReport:
    merged = list(checks)
    _evidence_grade_check(merged, contract_a, contract_b)
    overall = _combine(merged)
    blocking = [check for check in merged if check.verdict is CompatibilityVerdict.INCOMPATIBLE]
    pending = [
        check
        for check in merged
        if check.verdict in (CompatibilityVerdict.UNKNOWN, CompatibilityVerdict.NEEDS_REVIEW)
    ]
    if blocking:
        summary = f"存在 {len(blocking)} 项阻断性不兼容；总体裁决 {overall.value}"
    elif pending:
        summary = (
            f"无阻断性不兼容，但存在 {len(pending)} 项 UNKNOWN/待审检查；总体裁决 {overall.value}"
        )
    else:
        summary = f"全部确定性检查通过；总体裁决 {overall.value}"
    report_id = (
        "pair-"
        + hashlib.sha256(
            f"{instance_a}|{instance_b}|{contract_a.asset_id}|{contract_b.asset_id}".encode()
        ).hexdigest()[:16]
    )
    return ModuleCompatibilityReport(
        report_id=report_id,
        instance_a=instance_a,
        instance_b=instance_b,
        asset_a=contract_a.asset_id,
        asset_b=contract_b.asset_id,
        overall_verdict=overall,
        checks=merged,
        summary=summary,
    )


def _check_network_isolation(
    checks: list[CompatibilityCheck],
    contracts_by_instance: dict[str, AssetContract],
    links: list[PortLink],
    bindings: list[InterfaceBinding],
) -> None:
    violations: list[str] = []
    for instance_id, contract in contracts_by_instance.items():
        private = set(contract.internal_nets)
        for port_name in private:
            for link in links:
                if (link.source_instance == instance_id and link.source_port == port_name) or (
                    link.target_instance == instance_id and link.target_port == port_name
                ):
                    violations.append(f"实例 {instance_id} 的内部网络 {port_name} 被放入目标连接")
            for binding in bindings:
                if binding.instance_id == instance_id and binding.port_name == port_name:
                    violations.append(f"实例 {instance_id} 的内部网络 {port_name} 出现在接口绑定")
    if violations:
        _add_check(
            checks,
            kind="NETWORK_ISOLATION",
            requirement="模块内部私有网络必须保持实例内隔离",
            verdict=CompatibilityVerdict.INCOMPATIBLE,
            detail="；".join(sorted(set(violations))[:5]),
            rule_id="R-COMP-NET-ISOLATION-001",
        )
    else:
        _add_check(
            checks,
            kind="NETWORK_ISOLATION",
            requirement="模块内部私有网络必须保持实例内隔离",
            verdict=CompatibilityVerdict.COMPATIBLE,
            detail="全部内部私有网络均未进入目标网络映射，未发现跨实例私有网合并",
            rule_id="R-COMP-NET-ISOLATION-002",
        )


def _check_power_graph(
    checks: list[CompatibilityCheck],
    links: list[PortLink],
) -> None:
    sources_by_net: dict[str, set[tuple[str, str]]] = {}
    edges: dict[str, set[str]] = {}
    for link in links:
        if link.kind != "POWER":
            continue
        if link.source_instance and link.source_port:
            sources_by_net.setdefault(link.target_net_name, set()).add(
                (link.source_instance, link.source_port)
            )
        if link.source_instance and link.target_instance:
            edges.setdefault(link.source_instance, set()).add(link.target_instance)
    multi = {net: len(sources) for net, sources in sources_by_net.items() if len(sources) > 1}
    if multi:
        _add_check(
            checks,
            kind="MULTIPLE_POWER_SOURCES",
            requirement="同一目标电源网络不得未经证明并联多个电源输出",
            verdict=CompatibilityVerdict.NEEDS_REVIEW,
            detail=(
                "以下目标网络存在多个电源输出源，需要人工确认并联/ORing/均流策略："
                + "、".join(f"{net}({count})" for net, count in sorted(multi.items()))
            ),
            rule_id="R-COMP-POWER-MULTI-001",
        )
    else:
        _add_check(
            checks,
            kind="MULTIPLE_POWER_SOURCES",
            requirement="同一目标电源网络不得未经证明并联多个电源输出",
            verdict=CompatibilityVerdict.COMPATIBLE,
            detail="每个目标电源网络至多有一个已识别电源输出源",
            rule_id="R-COMP-POWER-MULTI-002",
        )

    # 检测电源树有向环（含多级 LDO/Buck 反馈回路）
    visiting: set[str] = set()
    visited: set[str] = set()
    cycle_found = False

    def visit(node: str, stack: list[str]) -> None:
        nonlocal cycle_found
        if node in visited or cycle_found:
            return
        if node in visiting:
            cycle_found = True
            return
        visiting.add(node)
        for nxt in edges.get(node, set()):
            if nxt in visiting or nxt in stack:
                cycle_found = True
                return
            visit(nxt, [*stack, nxt])
        visiting.remove(node)
        visited.add(node)

    for node in list(edges):
        visit(node, [node])
    _add_check(
        checks,
        kind="POWER_TREE_ACYCLIC",
        requirement="电源树必须为无环有向关系",
        verdict=CompatibilityVerdict.INCOMPATIBLE
        if cycle_found
        else CompatibilityVerdict.COMPATIBLE,
        detail="检测到电源树有向环" if cycle_found else "电源树未检测到有向环",
        rule_id="R-COMP-POWER-ACYCLIC-001",
    )


def _check_signal_contention(
    checks: list[CompatibilityCheck],
    links: list[PortLink],
    contracts_by_instance: dict[str, AssetContract],
) -> None:
    sources_by_net: dict[str, list[tuple[str, str]]] = {}
    for link in links:
        if link.kind != "SIGNAL" or not link.source_instance or not link.source_port:
            continue
        contract = contracts_by_instance.get(link.source_instance)
        if contract is None:
            continue
        port = next((p for p in contract.ports if p.name == link.source_port), None)
        if port is None or port.direction.value != "OUT":
            continue
        sources_by_net.setdefault(link.target_net_name, []).append(
            (link.source_instance, link.source_port)
        )
    conflicts = {net: sources for net, sources in sources_by_net.items() if len(sources) > 1}
    if conflicts:
        _add_check(
            checks,
            kind="SIGNAL_CONTENTION",
            requirement="同一目标信号网络不得存在多个推挽输出源",
            verdict=CompatibilityVerdict.INCOMPATIBLE,
            detail="；".join(
                f"{net}: {len(sources)} 个输出源" for net, sources in sorted(conflicts.items())
            ),
            rule_id="R-COMP-SIGNAL-CONTENTION-001",
        )
    else:
        _add_check(
            checks,
            kind="SIGNAL_CONTENTION",
            requirement="同一目标信号网络不得存在多个推挽输出源",
            verdict=CompatibilityVerdict.COMPATIBLE,
            detail="未发现多个推挽信号输出源被自动合并到同一目标网络",
            rule_id="R-COMP-SIGNAL-CONTENTION-002",
        )


def evaluate_system_checks(
    *,
    modules: list[ModuleInstance],
    contracts_by_instance: dict[str, AssetContract],
    links: list[PortLink],
    bindings: list[InterfaceBinding],
    uid_conflicts: list[UidConflict],
    requirement: DesignRequirement,
    network_mappings: list[NetworkMapping] | None = None,
) -> list[CompatibilityCheck]:
    """组合系统级确定性检查（非单个模块 Pair）。"""
    checks: list[CompatibilityCheck] = []

    # 项目名称可重复、可改名。保持与组合来源清单相同的身份口径。
    unique_sources = {module.source_project for module in modules if module.source_project}
    source_labels = sorted(
        {
            f"{module.source_project_name}（{module.source_project}）"
            for module in modules
            if module.source_project
        }
    )
    _add_check(
        checks,
        kind="CROSS_PROJECT_SOURCE",
        requirement="组合方案必须至少引用两个独立历史工程来源",
        verdict=(
            CompatibilityVerdict.COMPATIBLE
            if len(unique_sources) >= 2
            else CompatibilityVerdict.NEEDS_REVIEW
        ),
        detail=f"来源工程数 {len(unique_sources)}，涉及 {'、'.join(source_labels)}",
        rule_id="R-COMP-SOURCE-DIVERSITY-001",
    )

    traceability_bad = [
        module.instance_id
        for module in modules
        if not (
            module.asset_id
            and module.source_project
            and module.source_sha256
            and module.member_uids
            and module.contract_id
            and module.contract_digest
        )
    ]
    _add_check(
        checks,
        kind="EVIDENCE_TRACEABILITY",
        requirement="每个模块必须 100% 可追溯到来源工程、SHA-256、成员 UID 与契约",
        verdict=(
            CompatibilityVerdict.COMPATIBLE
            if not traceability_bad
            else CompatibilityVerdict.INCOMPATIBLE
        ),
        detail=(
            "全部模块均具备来源工程、SHA-256、成员 UID 与契约"
            if not traceability_bad
            else "以下实例缺少来源/成员/契约证据：" + "、".join(traceability_bad)
        ),
        rule_id="R-COMP-TRACEABILITY-001",
    )

    grade_bad = [
        module.instance_id
        for module in modules
        if _quality_rank(module.quality_level) < _quality_rank(QualityLevel.ELECTRICALLY_VERIFIED)
    ]
    _add_check(
        checks,
        kind="ASSET_EVIDENCE_GRADE",
        requirement="历史资产未完成电气验证前不得给出组合级 COMPATIBLE",
        verdict=CompatibilityVerdict.NEEDS_REVIEW if grade_bad else CompatibilityVerdict.COMPATIBLE,
        detail=(
            "全部模块达到电气验证级"
            if not grade_bad
            else f"{len(grade_bad)} 个模块仍为 PARSED/UNVERIFIED/REVIEWED，组合结果保持待审"
        ),
        rule_id="R-COMP-ASSET-GRADE-001",
    )

    unknown_count = sum(len(contract.unknown_fields) for contract in contracts_by_instance.values())
    _add_check(
        checks,
        kind="UNKNOWN_PARAMETER_GATE",
        requirement="未知参数不得被自动放行",
        verdict=CompatibilityVerdict.NEEDS_REVIEW
        if unknown_count
        else CompatibilityVerdict.COMPATIBLE,
        detail=(
            f"存在 {unknown_count} 个 UNKNOWN/PARTIAL 字段；确定性引擎未将其转换为 PASS"
            if unknown_count
            else "未发现 UNKNOWN/PARTIAL 参数缺口"
        ),
        rule_id="R-COMP-UNKNOWN-GATE-001",
    )

    ground_missing = []
    for module in modules:
        contract = contracts_by_instance.get(module.instance_id)
        if contract is None:
            continue
        has_power = any(
            port.role in (ContractPortRole.POWER_INPUT, ContractPortRole.POWER_OUTPUT)
            for port in contract.ports
        )
        has_ground = any(port.role is ContractPortRole.GROUND for port in contract.ports)
        ground_binding = any(
            binding.instance_id == module.instance_id
            and binding.disposition is CompositionDisposition.SHARED_GROUND
            for binding in bindings
        )
        if has_power and (not has_ground or not ground_binding):
            ground_missing.append(module.instance_id)
    _add_check(
        checks,
        kind="COMMON_GROUND",
        requirement="所有供电模块必须具有共同参考地",
        verdict=(
            CompatibilityVerdict.COMPATIBLE
            if not ground_missing
            else CompatibilityVerdict.NEEDS_REVIEW
        ),
        detail=(
            "所有供电模块均具有 GND 端口并映射到共同地网络"
            if not ground_missing
            else "以下模块缺少可证明的共地连接：" + "、".join(ground_missing)
        ),
        rule_id="R-COMP-GROUND-001",
    )

    unresolved_uid = [conflict for conflict in uid_conflicts if not conflict.resolved]
    _add_check(
        checks,
        kind="UID_CONFLICT",
        requirement="跨工程重复 UID 必须有确定性作用域/处理策略",
        verdict=(
            CompatibilityVerdict.COMPATIBLE
            if not unresolved_uid
            else CompatibilityVerdict.INCOMPATIBLE
        ),
        detail=(
            f"发现 {len(uid_conflicts)} 组跨工程 UID 重名，均已按实例作用域隔离"
            if uid_conflicts and not unresolved_uid
            else ("无跨工程 UID 重名" if not uid_conflicts else "存在未处理 UID 冲突")
        ),
        rule_id="R-COMP-UID-CONFLICT-001",
    )

    _check_network_isolation(checks, contracts_by_instance, links, bindings)

    pin_mapping_gaps = []
    for contract in contracts_by_instance.values():
        for port in contract.ports:
            if port.pin_mapping_status is not ParameterStatus.KNOWN:
                pin_mapping_gaps.append(f"{contract.asset_id}:{port.name}")
    _add_check(
        checks,
        kind="PIN_MAPPING_COMPLETENESS",
        requirement="模块外部接口必须有完整可复核的引脚映射",
        verdict=(
            CompatibilityVerdict.COMPATIBLE
            if not pin_mapping_gaps
            else CompatibilityVerdict.UNKNOWN
        ),
        detail=(
            "所有已选模块端口的引脚—网络映射均完整"
            if not pin_mapping_gaps
            else f"{len(pin_mapping_gaps)} 个端口的引脚映射不完整（UNKNOWN/PARTIAL）"
        ),
        rule_id="R-COMP-PIN-MAPPING-001",
    )

    proposed = [
        binding for binding in bindings if binding.status is not CompatibilityVerdict.COMPATIBLE
    ]
    _add_check(
        checks,
        kind="INTERFACE_MAPPING",
        requirement="所有接口映射在写入目标工程前必须人工确认",
        verdict=CompatibilityVerdict.NEEDS_REVIEW if proposed else CompatibilityVerdict.COMPATIBLE,
        detail=(
            f"{len(proposed)} 个接口绑定仍为 NEEDS_REVIEW/UNKNOWN/INCOMPATIBLE，不能视为最终网表"
            if proposed
            else "全部接口绑定均已通过确定性检查并仍需人工确认"
        ),
        rule_id="R-COMP-INTERFACE-MAPPING-001",
    )

    _add_check(
        checks,
        kind="POWER_BUDGET",
        requirement="系统电源预算必须逐轨逐负载复算",
        verdict=CompatibilityVerdict.UNKNOWN,
        detail="缺少各轨完整负载电流、效率、瞬态、温升与降额数据，电源预算不得自动判通过",
        rule_id="R-COMP-POWER-BUDGET-001",
    )

    if requirement.mechanical_constraints:
        _add_check(
            checks,
            kind="MECHANICAL_FIT",
            requirement="机械约束：" + "；".join(requirement.mechanical_constraints),
            verdict=CompatibilityVerdict.NEEDS_REVIEW,
            detail="尚未建立目标板框、安装孔、限高和接口位置，历史相对布局不能证明机械适配",
            rule_id="R-COMP-MECH-001",
        )

    _check_power_graph(checks, links)
    _check_signal_contention(checks, links, contracts_by_instance)
    return checks


def combine_verdicts(
    reports: list[ModuleCompatibilityReport], checks: list[CompatibilityCheck]
) -> CompatibilityVerdict:
    """组合总体裁决：任一不兼容则整体不兼容，缺证保持待审/未知。"""
    verdicts = {report.overall_verdict for report in reports}
    verdicts.update(check.verdict for check in checks)
    for verdict in (
        CompatibilityVerdict.INCOMPATIBLE,
        CompatibilityVerdict.NEEDS_REVIEW,
        CompatibilityVerdict.UNKNOWN,
    ):
        if verdict in verdicts:
            return verdict
    return CompatibilityVerdict.COMPATIBLE


def summarize_verdict(checks: list[CompatibilityCheck]) -> dict[str, Any]:
    counts = {verdict.value: 0 for verdict in CompatibilityVerdict}
    for check in checks:
        counts[check.verdict.value] += 1
    return counts
