"""确定性兼容性检查：关键电气门禁不交给 LLM 判 PASS。"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from contracts import EvidenceItem

from .models import (
    AssetCategory,
    CheckSource,
    CircuitAsset,
    CompatibilityCheck,
    CompatibilityReport,
    CompatibilityVerdict,
    DesignRequirement,
    QualityLevel,
    RequirementItem,
)


def _check_id(seed: str) -> str:
    return "chk-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]


def _report_id(requirement: DesignRequirement, item: RequirementItem, asset: CircuitAsset) -> str:
    seed = f"{requirement.raw_text}|{item.description}|{item.category.value}|{asset.asset_id}"
    return "compat-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def _float(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        match = re.search(r"-?\d+(?:\.\d+)?", value)
        if match:
            try:
                return float(match.group(0))
            except ValueError:
                return None
    return None


def _normalize_part(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", value.upper())


def _part_matches(required: str, candidate: str) -> bool:
    normalized_required = _normalize_part(required)
    normalized_candidate = _normalize_part(candidate)
    if not normalized_required or not normalized_candidate:
        return False
    if normalized_required == normalized_candidate:
        return True
    if len(normalized_required) >= 5 and normalized_required in normalized_candidate:
        return True
    return len(normalized_candidate) >= 5 and normalized_candidate in normalized_required


def _asset_search_text(asset: CircuitAsset) -> str:
    parts = [
        asset.name,
        asset.category.value,
        asset.subcategory or "",
        " ".join(asset.tags),
        " ".join(
            f"{component.designator} {component.mpn or ''} {component.part_name or ''} "
            f"{component.value or ''} {' '.join(component.device_tags)}"
            for component in asset.components
        ),
        " ".join(f"{key}:{value}" for key, value in asset.electrical_params.items()),
    ]
    return " ".join(parts).lower()


def _protocol(value: str | None) -> str | None:
    if not value:
        return None
    upper = value.upper().replace("-", "")
    if "RS485" in upper or "485" in upper:
        return "RS485"
    if "RS232" in upper or "232" in upper:
        return "RS232"
    if "CAN" in upper:
        return "CAN"
    if "USB" in upper:
        return "USB"
    if "UART" in upper or "串口" in value:
        return "UART"
    if "I2C" in upper:
        return "I2C"
    if "SPI" in upper:
        return "SPI"
    return upper or None


def _infer_protocol(text: str) -> str | None:
    lowered = text.lower()
    for protocol, pattern in (
        ("RS485", r"rs-?485|485"),
        ("RS232", r"rs-?232|232"),
        ("CAN", r"\bcan\b|canfd|can-fd|can[hl]"),
        ("USB", r"\busb\b"),
        ("UART", r"\buart\b|串口|txd?|rxd?"),
        ("I2C", r"\bi2c\b|sda|scl"),
        ("SPI", r"\bspi\b|mosi|miso|sck"),
    ):
        if re.search(pattern, lowered):
            return protocol
    return None


def _infer_measurement(text: str) -> str | None:
    lowered = text.lower()
    if "电流" in lowered or "current" in lowered:
        return "current"
    if "电压" in lowered or "voltage" in lowered:
        return "voltage"
    if "温度" in lowered or "temperature" in lowered or "ntc" in lowered:
        return "temperature"
    return None


def _quality_rank(quality: QualityLevel) -> int:
    return {
        QualityLevel.UNVERIFIED: 0,
        QualityLevel.PARSED: 1,
        QualityLevel.REVIEWED: 2,
        QualityLevel.ELECTRICALLY_VERIFIED: 3,
        QualityLevel.BOARD_TESTED: 4,
    }[quality]


def _add(
    checks: list[CompatibilityCheck],
    *,
    kind: str,
    requirement: str,
    verdict: CompatibilityVerdict,
    detail: str,
    rule_id: str,
    asset_id: str,
    blocking: bool = False,
    evidence: list[EvidenceItem] | None = None,
) -> None:
    checks.append(
        CompatibilityCheck(
            check_id=_check_id(f"{rule_id}|{requirement}|{asset_id}|{detail}"),
            kind=kind,
            requirement=requirement,
            asset_id=asset_id,
            verdict=verdict,
            detail=detail,
            rule_id=rule_id,
            source=CheckSource.DETERMINISTIC,
            evidence=evidence or [],
            blocking=blocking,
        )
    )


def evaluate_asset(
    asset: CircuitAsset,
    requirement: DesignRequirement,
    item: RequirementItem,
) -> CompatibilityReport:
    """对单个资产与结构化需求条目做确定性兼容性裁决。"""
    checks: list[CompatibilityCheck] = []
    parameters = asset.electrical_params
    # 1. 功能类别必须一致。
    category_ok = asset.category == item.category
    _add(
        checks,
        kind="CATEGORY",
        requirement=item.description,
        verdict=CompatibilityVerdict.COMPATIBLE
        if category_ok
        else CompatibilityVerdict.INCOMPATIBLE,
        detail=(
            f"资产类别 {asset.category.value} 与需求类别 {item.category.value} 一致"
            if category_ok
            else f"资产类别 {asset.category.value} 与需求类别 {item.category.value} 不一致"
        ),
        rule_id="R-CATEGORY-001",
        asset_id=asset.asset_id,
        blocking=not category_ok,
        evidence=asset.evidence[:2],
    )

    # 2. 证据等级：历史资产结构解析通过不等于电气兼容。
    if _quality_rank(asset.quality_level) >= _quality_rank(QualityLevel.ELECTRICALLY_VERIFIED):
        grade_verdict = CompatibilityVerdict.COMPATIBLE
        grade_detail = f"资产质量等级 {asset.quality_level.value} 已达到电气验证级别"
    else:
        grade_verdict = CompatibilityVerdict.UNKNOWN
        grade_detail = (
            f"资产质量等级 {asset.quality_level.value}，未达到电气验证或板级测试等级；"
            "结论不得作为电气签核"
        )
    _add(
        checks,
        kind="EVIDENCE_GRADE",
        requirement="历史资产必须具有足够验证证据",
        verdict=grade_verdict,
        detail=grade_detail,
        rule_id="R-EVIDENCE-001",
        asset_id=asset.asset_id,
        blocking=False,
        evidence=asset.evidence[:2],
    )

    # 3. 主控型号与功能特征。
    if item.category == AssetCategory.MCU and requirement.main_controller is not None:
        controller = requirement.main_controller
        asset_text = _asset_search_text(asset)
        if controller.part:
            candidate_part = str(
                parameters.get("part") or parameters.get("manufacturer_part") or ""
            )
            matched = _part_matches(controller.part, candidate_part) or _part_matches(
                controller.part, asset_text
            )
            _add(
                checks,
                kind="MAIN_CONTROLLER",
                requirement=f"主控型号：{controller.part}",
                verdict=(
                    CompatibilityVerdict.COMPATIBLE
                    if matched
                    else CompatibilityVerdict.INCOMPATIBLE
                ),
                detail=(
                    f"资产主控 {candidate_part or '未知'} 与需求 {controller.part} 匹配"
                    if matched
                    else f"资产主控 {candidate_part or '未知'} 与需求 {controller.part} 不匹配"
                ),
                rule_id="R-MCU-PART-001",
                asset_id=asset.asset_id,
                blocking=not matched,
                evidence=asset.evidence[:2],
            )
        elif controller.family:
            normalized_family = controller.family.lower()
            family_match = normalized_family in asset_text
            _add(
                checks,
                kind="MAIN_CONTROLLER_FAMILY",
                requirement=f"主控系列：{controller.family}",
                verdict=(
                    CompatibilityVerdict.COMPATIBLE
                    if family_match
                    else CompatibilityVerdict.INCOMPATIBLE
                ),
                detail=(
                    f"资产可检索文本包含主控系列 {controller.family}"
                    if family_match
                    else f"资产可检索文本未包含主控系列 {controller.family}"
                ),
                rule_id="R-MCU-FAMILY-001",
                asset_id=asset.asset_id,
                blocking=not family_match,
            )
        if bool(parameters.get("is_development_board")):
            _add(
                checks,
                kind="MCU_FORM_FACTOR",
                requirement="主控形式需为可复用的最小系统或裸芯片方案",
                verdict=CompatibilityVerdict.NEEDS_REVIEW,
                detail="历史资产是带板载外围的 MCU 开发板；不等同于裸芯片最小系统，需人工确认体积/引脚/电源复用方式",
                rule_id="R-MCU-DEVBOARD-001",
                asset_id=asset.asset_id,
            )
        if controller.required_features:
            features = [str(feature).upper() for feature in parameters.get("features") or []]
            for feature in controller.required_features:
                feature_upper = feature.upper()
                if feature_upper in features:
                    verdict = CompatibilityVerdict.COMPATIBLE
                    detail = f"历史主控器件库/引脚证据包含 {feature}"
                else:
                    verdict = CompatibilityVerdict.UNKNOWN
                    detail = f"历史主控证据未识别到 {feature}；可能缺少引脚映射或该型号不支持"
                _add(
                    checks,
                    kind="MCU_FEATURE",
                    requirement=f"主控接口能力：{feature}",
                    verdict=verdict,
                    detail=detail,
                    rule_id="R-MCU-FEATURE-001",
                    asset_id=asset.asset_id,
                )

    # 4. 通信协议。
    if item.category == AssetCategory.COMMUNICATION:
        required_protocol = _protocol(
            item.key_params.get("protocol") or _infer_protocol(item.description)
        )
        asset_protocol = _protocol(
            str(parameters.get("protocol") or asset.subcategory or " ".join(asset.tags))
        )
        if required_protocol and asset_protocol:
            matched = required_protocol == asset_protocol
            if (
                required_protocol == "UART"
                and asset_protocol == "USB"
                and parameters.get("uart_nets")
            ):
                verdict = CompatibilityVerdict.NEEDS_REVIEW
                detail = "历史资产为 USB-UART 桥接，具备 UART 边但不能直接替代 RS485/CAN 收发器"
            else:
                verdict = (
                    CompatibilityVerdict.COMPATIBLE
                    if matched
                    else CompatibilityVerdict.INCOMPATIBLE
                )
                detail = (
                    f"资产协议 {asset_protocol} 与需求 {required_protocol} 一致"
                    if matched
                    else f"资产协议 {asset_protocol} 与需求 {required_protocol} 不一致"
                )
            _add(
                checks,
                kind="PROTOCOL",
                requirement=f"通信协议：{required_protocol}",
                verdict=verdict,
                detail=detail,
                rule_id="R-COMM-PROTOCOL-001",
                asset_id=asset.asset_id,
                blocking=verdict == CompatibilityVerdict.INCOMPATIBLE,
            )
        else:
            _add(
                checks,
                kind="PROTOCOL",
                requirement=f"通信协议：{required_protocol or '未在需求中明确'}",
                verdict=CompatibilityVerdict.UNKNOWN,
                detail="需求或资产缺少可核实的协议证据，不能自动判兼容",
                rule_id="R-COMM-PROTOCOL-001",
                asset_id=asset.asset_id,
            )

    # 5. 电源与电机驱动输入电压/电流。
    required_supply = _float(
        item.key_params.get("supply_voltage_v")
        or item.key_params.get("input_voltage_v")
        or requirement.electrical_params.get("supply_voltage_v")
    )
    required_output = _float(item.key_params.get("output_voltage_v"))
    required_current = _float(
        item.key_params.get("current_a")
        or item.key_params.get("max_current_a")
        or requirement.electrical_params.get("max_current_a")
    )
    if item.category in (AssetCategory.POWER, AssetCategory.MOTOR_DRIVER):
        asset_input = _float(parameters.get("input_voltage_v"))
        asset_range = parameters.get("input_voltage_range_v")
        supply_list = [
            value
            for value in parameters.get("supply_voltages_v") or []
            if isinstance(value, (int, float))
        ]
        if required_supply is not None:
            if item.category == AssetCategory.POWER and asset_input is not None:
                verdict = (
                    CompatibilityVerdict.COMPATIBLE
                    if abs(required_supply - asset_input) <= 0.1
                    else CompatibilityVerdict.INCOMPATIBLE
                )
                detail = f"需求供电 {required_supply}V，历史资产输入网络 {asset_input}V"
            elif (
                item.category == AssetCategory.POWER
                and isinstance(asset_range, list)
                and len(asset_range) == 2
            ):
                low, high = float(asset_range[0]), float(asset_range[1])
                verdict = (
                    CompatibilityVerdict.COMPATIBLE
                    if low <= required_supply <= high
                    else CompatibilityVerdict.INCOMPATIBLE
                )
                detail = f"需求供电 {required_supply}V，历史器件输入范围 {low}~{high}V"
            elif supply_list:
                verdict = (
                    CompatibilityVerdict.COMPATIBLE
                    if any(abs(required_supply - value) <= 0.1 for value in supply_list)
                    else CompatibilityVerdict.INCOMPATIBLE
                )
                detail = f"需求供电 {required_supply}V，历史电源端口电压 {supply_list}"
            else:
                verdict = CompatibilityVerdict.UNKNOWN
                detail = f"需求供电 {required_supply}V，但历史资产缺少可核实的供电电压证据"
            _add(
                checks,
                kind="SUPPLY_VOLTAGE",
                requirement=f"供电电压：{required_supply}V",
                verdict=verdict,
                detail=detail,
                rule_id="R-POWER-SUPPLY-001",
                asset_id=asset.asset_id,
                blocking=verdict == CompatibilityVerdict.INCOMPATIBLE,
            )
    if item.category == AssetCategory.POWER:
        asset_output = _float(parameters.get("output_voltage_v"))
        if required_output is not None and asset_output is not None:
            verdict = (
                CompatibilityVerdict.COMPATIBLE
                if abs(required_output - asset_output) <= 0.1
                else CompatibilityVerdict.INCOMPATIBLE
            )
            detail = f"需求输出电压 {required_output}V，历史资产输出 {asset_output}V"
        elif required_output is not None:
            verdict = CompatibilityVerdict.UNKNOWN
            detail = "历史资产缺少可核实的输出电压设定值"
        else:
            verdict = CompatibilityVerdict.UNKNOWN
            detail = "需求未明确输出电压，无法完成目标电压匹配"
        _add(
            checks,
            kind="OUTPUT_VOLTAGE",
            requirement=f"输出电压：{required_output}V"
            if required_output is not None
            else "输出电压",
            verdict=verdict,
            detail=detail,
            rule_id="R-POWER-OUTPUT-001",
            asset_id=asset.asset_id,
            blocking=verdict == CompatibilityVerdict.INCOMPATIBLE,
        )
    if (
        item.category in (AssetCategory.POWER, AssetCategory.MOTOR_DRIVER)
        and required_current is not None
    ):
        current_key = (
            "output_current_max_a" if item.category == AssetCategory.POWER else "output_current_a"
        )
        asset_current = _float(parameters.get(current_key) or parameters.get("peak_current_a"))
        if asset_current is None:
            verdict = CompatibilityVerdict.UNKNOWN
            detail = "需求给出电流，但历史资产缺少可核实的输出/驱动电流参数"
        elif asset_current + 1e-9 >= required_current:
            verdict = CompatibilityVerdict.COMPATIBLE
            detail = f"需求电流 {required_current}A，历史资产标称电流 {asset_current}A"
        else:
            verdict = CompatibilityVerdict.INCOMPATIBLE
            detail = f"需求电流 {required_current}A 超过历史资产标称电流 {asset_current}A"
        _add(
            checks,
            kind="CURRENT_CAPABILITY",
            requirement=f"电流能力：{required_current}A",
            verdict=verdict,
            detail=detail,
            rule_id="R-POWER-CURRENT-001",
            asset_id=asset.asset_id,
            blocking=verdict == CompatibilityVerdict.INCOMPATIBLE,
        )

    # 6. 信号采集类型。
    if item.category == AssetCategory.SIGNAL_ACQUISITION:
        required_measurement = item.key_params.get("measurement") or _infer_measurement(
            item.description
        )
        asset_measurement = parameters.get("sense_type") or (
            "current"
            if "current" in (asset.subcategory or "") or "current" in " ".join(asset.tags)
            else None
        )
        if asset_measurement == "current_shunt":
            asset_measurement = "current"
        if asset_measurement == "voltage_divider":
            asset_measurement = "voltage"
        if required_measurement and asset_measurement:
            verdict = (
                CompatibilityVerdict.COMPATIBLE
                if required_measurement == asset_measurement
                else CompatibilityVerdict.INCOMPATIBLE
            )
            detail = f"需求采集 {required_measurement}，历史资产采集类型 {asset_measurement}"
        else:
            verdict = CompatibilityVerdict.NEEDS_REVIEW
            detail = "采集类型或量程/精度证据不足，需人工确认"
        _add(
            checks,
            kind="MEASUREMENT_KIND",
            requirement=item.description,
            verdict=verdict,
            detail=detail,
            rule_id="R-SENSE-KIND-001",
            asset_id=asset.asset_id,
            blocking=verdict == CompatibilityVerdict.INCOMPATIBLE,
        )

    # 7. 保护阈值、系统电源预算与引脚映射始终需要额外证据。
    if item.category == AssetCategory.PROTECTION:
        _add(
            checks,
            kind="PROTECTION_THRESHOLD",
            requirement=item.description,
            verdict=CompatibilityVerdict.UNKNOWN,
            detail="历史保护器件的钳位电压、响应时间、浪涌等级与保险丝熔断特性尚未验证",
            rule_id="R-PROTECTION-THRESHOLD-001",
            asset_id=asset.asset_id,
        )
    if item.category in (AssetCategory.POWER, AssetCategory.MOTOR_DRIVER, AssetCategory.MCU):
        _add(
            checks,
            kind="POWER_BUDGET",
            requirement="系统电源预算与负载电流必须可复算",
            verdict=CompatibilityVerdict.UNKNOWN,
            detail="未获得全部负载电流、效率、瞬态与温升数据，不能自动判定电源预算通过",
            rule_id="R-POWER-BUDGET-001",
            asset_id=asset.asset_id,
        )
    if item.category == AssetCategory.MCU:
        _add(
            checks,
            kind="PIN_CONFLICT",
            requirement="MCU 引脚冲突必须依据目标工程引脚分配校验",
            verdict=CompatibilityVerdict.UNKNOWN,
            detail="当前处于设计规划阶段，尚未建立目标工程网络—引脚分配，无法完成引脚冲突检查",
            rule_id="R-MCU-PIN-001",
            asset_id=asset.asset_id,
        )
    if requirement.mechanical_constraints:
        _add(
            checks,
            kind="MECHANICAL_FIT",
            requirement="机械约束：" + "；".join(requirement.mechanical_constraints),
            verdict=CompatibilityVerdict.NEEDS_REVIEW,
            detail="历史资产仅提供 PCB 相对位姿；目标板框、安装孔、限高与接口位置尚未建立，需人工确认",
            rule_id="R-MECH-001",
            asset_id=asset.asset_id,
        )
    _add(
        checks,
        kind="INTERFACE_MAPPING",
        requirement="模块接口映射必须在目标工程中验证",
        verdict=CompatibilityVerdict.NEEDS_REVIEW,
        detail="接口映射仅为 PROPOSED 建议，需在目标工程建立显式网络连接后复核",
        rule_id="R-INTERFACE-MAP-001",
        asset_id=asset.asset_id,
    )

    verdicts = {check.verdict for check in checks}
    if CompatibilityVerdict.INCOMPATIBLE in verdicts:
        overall = CompatibilityVerdict.INCOMPATIBLE
    elif CompatibilityVerdict.NEEDS_REVIEW in verdicts:
        overall = CompatibilityVerdict.NEEDS_REVIEW
    elif CompatibilityVerdict.UNKNOWN in verdicts:
        overall = CompatibilityVerdict.UNKNOWN
    else:
        overall = CompatibilityVerdict.COMPATIBLE
    blocking = [check for check in checks if check.blocking]
    unknown = [
        check
        for check in checks
        if check.verdict in (CompatibilityVerdict.UNKNOWN, CompatibilityVerdict.NEEDS_REVIEW)
    ]
    if blocking:
        summary = f"存在 {len(blocking)} 项阻断性不兼容；整体裁决 {overall.value}"
    elif unknown:
        summary = f"无阻断性不兼容，但存在 {len(unknown)} 项待核实证据；整体裁决 {overall.value}"
    else:
        summary = f"全部确定性检查通过；整体裁决 {overall.value}"
    return CompatibilityReport(
        report_id=_report_id(requirement, item, asset),
        asset_id=asset.asset_id,
        overall_verdict=overall,
        checks=checks,
        summary=summary,
    )


def combination_verdict(reports: list[CompatibilityReport]) -> CompatibilityVerdict:
    """组合方案总体裁决：任一不兼容则整体不兼容，缺证保持未知/待审。"""
    if not reports:
        return CompatibilityVerdict.UNKNOWN
    verdicts = {report.overall_verdict for report in reports}
    for verdict in (
        CompatibilityVerdict.INCOMPATIBLE,
        CompatibilityVerdict.NEEDS_REVIEW,
        CompatibilityVerdict.UNKNOWN,
    ):
        if verdict in verdicts:
            return verdict
    return CompatibilityVerdict.COMPATIBLE


def extract_voltage_params(text: str) -> dict[str, str]:
    """从自然语言中提取明确的电压/电流数值，未知项不猜测。"""
    result: dict[str, str] = {}
    supply = re.search(
        r"(?:供电|输入|电源|母线|电池)?\s*(\d+(?:\.\d+)?)\s*V\s*(?:供电|输入|电源|直流)?",
        text,
        re.I,
    )
    if supply:
        result["supply_voltage_v"] = supply.group(1)
    current = re.search(r"(\d+(?:\.\d+)?)\s*A\b", text, re.I)
    if current:
        result["max_current_a"] = current.group(1)
    return result
