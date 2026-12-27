"""AI Circuit Planner：确定性需求解析、资产检索、兼容性裁决与结构化 DesignPlan。

LLM 仅作为可选的语义建议来源；所有关键电气裁决、风险标记与未完成事项由确定性
内核生成，并完整保留输入/输出审计记录。
"""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from contracts import canonical_digest

from . import device_terms
from .compat import evaluate_asset
from .library import AssetLibrary
from .llm import LLMError, LLMProvider, extract_json_object, provider_from_env
from .models import (
    AssetCategory,
    AssetMatch,
    AssetSelection,
    CircuitAsset,
    CompatibilityReport,
    CompatibilityVerdict,
    ControllerRequirement,
    DesignGap,
    DesignPlan,
    DesignRequirement,
    FunctionNode,
    InterfaceMapping,
    LLMAuditRecord,
    MappingStatus,
    ModificationItem,
    ModuleReusePlan,
    NotImplementedItem,
    PlanStatus,
    ProjectFormat,
    QualityLevel,
    Relation,
    RequirementItem,
    ReuseStatus,
)

_CN_DIGITS = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}
_QUALITY_RANK = {
    QualityLevel.UNVERIFIED: 0,
    QualityLevel.PARSED: 1,
    QualityLevel.REVIEWED: 2,
    QualityLevel.ELECTRICALLY_VERIFIED: 3,
    QualityLevel.BOARD_TESTED: 4,
}
_VERDICT_RANK = {
    CompatibilityVerdict.COMPATIBLE: 0,
    CompatibilityVerdict.UNKNOWN: 1,
    CompatibilityVerdict.NEEDS_REVIEW: 2,
    CompatibilityVerdict.INCOMPATIBLE: 3,
}
_MOTOR_TERMS = (
    "电机驱动",
    "电机控制",
    "四路电机",
    "四轮驱动",
    "四路驱动",
    "驱动电机",
    "无刷",
    "步进",
    "foc",
)
_POWER_TERMS = ("电源管理", "电源", "供电", "dc-dc", "dcdc", "buck", "ldo", "降压", "稳压")
_COMM_TERMS = ("通信", "通讯", "串口", "总线")
_ACQUISITION_TERMS = ("采集", "监测", "采样", "测量", "传感")
_PROTECTION_TERMS = ("保护", "过流", "过压", "反接", "esd", "tvs", "浪涌")
_ANALOG_TERMS = ("运放", "模拟", "滤波", "信号调理", "比较器")
_SPECIAL_KEYWORDS = (
    "隔离",
    "宽压",
    "低功耗",
    "防反接",
    "热插拔",
    "工业级",
    "车规",
    "冗余",
)
_CATEGORY_ALIASES = {
    AssetCategory.MCU: device_terms.MCU_ALIASES,
    AssetCategory.POWER: ("电源", "供电", "降压", "buck", "ldo", "稳压", "dc-dc"),
    AssetCategory.MOTOR_DRIVER: ("电机", "电机驱动", "电机控制", "四轮", "步进", "h桥", "驱动"),
    AssetCategory.COMMUNICATION: (
        "rs485",
        "通信",
        "通讯",
        "串口",
        "can",
        "usb",
        "uart",
        "i2c",
        "spi",
    ),
    AssetCategory.SIGNAL_ACQUISITION: ("采集", "监测", "采样", "测量", "电压", "电流", "传感"),
    AssetCategory.PROTECTION: ("保护", "过流", "过压", "反接", "esd", "tvs", "浪涌"),
    AssetCategory.ANALOG: ("运放", "模拟", "滤波", "信号调理", "比较器"),
    AssetCategory.LOGIC: ("逻辑", "缓冲", "反相", "电平转换"),
}


class LLMSuggestionRequirement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    category: str
    quantity: int = Field(default=1, ge=1)
    description: str
    required: bool = True
    key_params: dict[str, str] = Field(default_factory=dict)


class LLMSuggestionController(BaseModel):
    model_config = ConfigDict(extra="forbid")
    family: str | None = None
    part: str | None = None
    manufacturer: str | None = None
    required_features: list[str] = Field(default_factory=list)


class LLMRequirementSuggestion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    main_controller: LLMSuggestionController | None = None
    requirements: list[LLMSuggestionRequirement] = Field(default_factory=list)
    power_requirements: list[str] = Field(default_factory=list)
    electrical_params: dict[str, str] = Field(default_factory=dict)
    mechanical_constraints: list[str] = Field(default_factory=list)
    special_requirements: list[str] = Field(default_factory=list)
    unknowns: list[str] = Field(default_factory=list)


@dataclass(slots=True)
class _EvaluatedCandidate:
    asset: CircuitAsset
    match: AssetMatch
    report: CompatibilityReport


@dataclass(slots=True)
class _ItemOutcome:
    item: RequirementItem
    evaluations: list[_EvaluatedCandidate]
    selected: list[tuple[AssetSelection, _EvaluatedCandidate]]
    gap: DesignGap | None
    function_status: str


def _cn_number(token: str) -> int | None:
    token = token.strip()
    if token.isdigit():
        try:
            return int(token)
        except ValueError:
            return None
    if not token:
        return None
    if token in _CN_DIGITS:
        return _CN_DIGITS[token]
    if token.startswith("十"):
        rest = token[1:]
        return 10 + (_CN_DIGITS.get(rest, 0) if rest else 0)
    if "十" in token:
        left, right = token.split("十", 1)
        tens = _CN_DIGITS.get(left, 1) if left else 1
        ones = _CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    return None


def _category_from_text(value: str) -> AssetCategory | None:
    normalized = value.strip().lower()
    try:
        return AssetCategory(normalized)
    except ValueError:
        for category, aliases in _CATEGORY_ALIASES.items():
            if any(alias in normalized for alias in aliases):
                return category
    return None


def _span_for(text: str, terms: tuple[str, ...]) -> tuple[int, int] | None:
    lowered = text.lower()
    for term in terms:
        index = lowered.find(term.lower())
        if index >= 0:
            return index, index + len(term)
    return None


def _extract_motor_quantity(text: str) -> int:
    lowered = text.lower()
    for match in re.finditer(r"([一二两三四五六七八九十\d]+)\s*(?:路|轮|通道|轴|个)", text):
        window = lowered[max(0, match.start() - 12) : min(len(lowered), match.end() + 18)]
        if any(term in window for term in ("电机", "驱动", "轮", "轴", "通道")):
            value = _cn_number(match.group(1))
            if value and value > 0:
                return value
    for match in re.finditer(r"([一二两三四五六七八九十\d]+)\s*电机", text):
        value = _cn_number(match.group(1))
        if value and value > 0:
            return value
    return 1


def _extract_protocols(text: str) -> list[str]:
    found: list[tuple[int, str]] = []
    patterns = (
        ("RS485", r"rs-?485"),
        ("RS232", r"rs-?232"),
        ("CAN", r"(?<![a-z])can(?:-?fd)?(?![a-z])"),
        ("USB", r"(?<![a-z])usb(?![a-z])"),
        ("UART", r"(?<![a-z])uart(?![a-z])|串口"),
        ("I2C", r"(?<![a-z])i2c(?![a-z])"),
        ("SPI", r"(?<![a-z])spi(?![a-z])"),
    )
    lowered = text.lower()
    for protocol, pattern in patterns:
        match = re.search(pattern, lowered)
        if match:
            found.append((match.start(), protocol))
    found.sort()
    result: list[str] = []
    for _position, protocol in found:
        if protocol not in result:
            result.append(protocol)
    return result


def _extract_measurements(text: str) -> list[str]:
    lowered = text.lower()
    result: list[str] = []
    if re.search(
        r"电压.*(?:采集|监测|采样|测量)|(?:采集|监测|采样|测量).*电压|voltage.?sense", lowered
    ):
        result.append("voltage")
    if re.search(
        r"电流.*(?:采集|监测|采样|测量|检测)|(?:采集|监测|采样|测量|检测).*电流|current.?sense",
        lowered,
    ):
        result.append("current")
    if re.search(
        r"温度.*(?:采集|监测|采样|测量|检测)|(?:采集|监测|采样|测量|检测).*温度|温度传感器|ntc",
        lowered,
    ):
        result.append("temperature")
    return result


def _voltage_token(token: str) -> str | None:
    raw = token.strip().upper().replace("V", " ", 1)
    pieces = raw.split()
    if not pieces:
        return None
    head = pieces[0].replace("_", ".")
    try:
        if "." in head:
            return str(float(head))
        if len(pieces) > 1 and pieces[1]:
            # 3V3 / 1V8
            return str(float(f"{head}.{pieces[1]}"))
        return str(float(head))
    except ValueError:
        return None


def _extract_supply_voltage(text: str) -> str | None:
    patterns = (
        r"(\d+(?:\.\d+)?)\s*V\s*(?:转|输入|供电|母线|电池|电源)",
        r"(?:输入|供电|母线|电池|电源)\s*(?:为|是|：|:)?\s*(\d+(?:\.\d+)?)\s*V",
        r"(\d+)\s*V\s*(\d+)\s*(?:转|输入|供电)",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.I)
        if match:
            if match.lastindex and match.lastindex >= 2 and match.group(2):
                return str(float(f"{match.group(1)}.{match.group(2)}"))
            return match.group(1)
    return None


def _extract_current(text: str) -> str | None:
    match = re.search(r"(\d+(?:\.\d+)?)\s*(m?A)\b", text, re.I)
    if not match:
        return None
    value = float(match.group(1))
    if match.group(2).lower() == "ma":
        value /= 1000.0
    return f"{value:g}"


def _extract_output_rails(text: str) -> list[str]:
    rails: list[str] = []

    def add_tokens(segment: str) -> None:
        for token in re.findall(r"(\d+(?:\.\d+)?\s*V(?:\d+)?|\d+V\d+)", segment, re.I):
            value = _voltage_token(token)
            if value and value not in rails:
                rails.append(value)

    patterns = (
        r"(?:输出|提供|生成|产生|转为|转成|转)\s*([^，。；;\n]{0,40})",
        r"(\d+(?:\.\d+)?)\s*V\s*(?:电源轨|供电轨|电源输出|输出)",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, text, re.I):
            segment = match.group(1) if match.lastindex else match.group(0)
            add_tokens(segment)
    # “5V 和 3.3V 电源轨”这类多轨短语：取“电源轨”之前最后一个分隔段中的全部电压。
    for match in re.finditer(r"([^，。；;\n]{0,80}?)(?:电源轨|供电轨|电源输出)", text, re.I):
        prefix = match.group(1)
        segment = re.split(r"[，。；;、\n]", prefix)[-1]
        add_tokens(segment)
    return rails


def _extract_mechanical(text: str) -> list[str]:
    result: list[str] = []
    for match in re.finditer(r"\d+(?:\.\d+)?\s*(?:mm)?\s*[x×*]\s*\d+(?:\.\d+)?\s*mm", text, re.I):
        result.append(match.group(0))
    for keyword in ("板框", "安装孔", "限高", "接口位置"):
        if keyword in text:
            result.append(keyword)
    return list(dict.fromkeys(result))


def _extract_main_controller(
    text: str,
) -> tuple[ControllerRequirement | None, tuple[int, int] | None]:
    match = device_terms.CONTROLLER_PATTERN.search(text)
    part = match.group(1).upper() if match else None
    span = match.span() if match else None
    has_controller_term = any(
        term in text.lower() for term in ("主控", "单片机", "mcu", "控制器", "处理器")
    )
    if not part and not has_controller_term:
        return None, None
    family = None
    if part:
        for prefix in device_terms.CONTROLLER_FAMILIES:
            if part.startswith(prefix):
                family = prefix
                break
    features: list[str] = []
    lowered = text.lower()
    for feature, pattern in (
        ("CAN", r"(?<![a-z])can(?:-?fd)?(?![a-z])"),
        ("USB", r"(?<![a-z])usb(?![a-z])"),
        ("UART", r"(?<![a-z])uart(?![a-z])|串口|rs-?485"),
        ("I2C", r"(?<![a-z])i2c(?![a-z])|sda|scl"),
        ("SPI", r"(?<![a-z])spi(?![a-z])"),
        ("ADC", r"电压.*(?:采集|监测)|电流.*(?:采集|监测)|adc|采样"),
    ):
        if re.search(pattern, lowered):
            features.append(feature)
    controller = ControllerRequirement(
        family=family,
        part=part,
        manufacturer=None,
        required_features=features,
        source="deterministic",
        confidence=0.8 if part else 0.45,
    )
    return controller, span


def _target_board_name(text: str) -> str | None:
    match = re.search(
        r"(?:设计|做|生成|打造|规划)(?:一块|一个|一款)?\s*"
        r"([^，。；;\n]{2,60}?(?:控制板|驱动板|主板|电路板|开发板))",
        text,
    )
    if match:
        return match.group(1).strip()
    return None


def _dedupe(values: list[str]) -> list[str]:
    return list(dict.fromkeys(value for value in values if value.strip()))


def parse_requirement(
    raw_text: str,
    *,
    llm_provider: LLMProvider | None = None,
    llm_requested: bool = False,
) -> tuple[DesignRequirement, list[LLMAuditRecord]]:
    """确定性解析自然语言需求；可选使用 LLM 建议，但所有采用值须可追溯到原文。"""
    raw = raw_text.strip()
    if not raw:
        raise ValueError("设计需求文本不能为空")
    lowered = raw.lower()
    audits: list[LLMAuditRecord] = []
    requirement_items: list[RequirementItem] = []
    unknowns: list[str] = []
    parser_notes = ["使用确定性关键词与数值模式解析；未识别参数不猜测"]
    supply_voltage = _extract_supply_voltage(raw)
    current = _extract_current(raw)
    output_rails = _extract_output_rails(raw)
    electrical_params: dict[str, str] = {}
    if supply_voltage:
        electrical_params["supply_voltage_v"] = supply_voltage
    if current:
        electrical_params["max_current_a"] = current
    controller, controller_span = _extract_main_controller(raw)

    # 主控
    if controller is not None:
        if controller.part:
            controller_desc = f"主控：{controller.part}"
        elif controller.family:
            controller_desc = f"主控系列：{controller.family}"
        else:
            controller_desc = "主控（具体型号未明确）"
        requirement_items.append(
            RequirementItem(
                category=AssetCategory.MCU,
                quantity=1,
                description=controller_desc,
                required=True,
                key_params={
                    "part": controller.part or "",
                    "family": controller.family or "",
                },
                source_span=controller_span,
                confidence=controller.confidence,
            )
        )
        if not controller.part:
            unknowns.append("主控具体型号、封装与资源余量未明确")
    # 电机
    if any(term in lowered for term in _MOTOR_TERMS):
        quantity = _extract_motor_quantity(raw)
        motor_params: dict[str, str] = {}
        if supply_voltage:
            motor_params["supply_voltage_v"] = supply_voltage
        if current:
            motor_params["current_a"] = current
        requirement_items.append(
            RequirementItem(
                category=AssetCategory.MOTOR_DRIVER,
                quantity=max(quantity, 1),
                description=f"{quantity} 路电机驱动" if quantity > 1 else "电机驱动",
                required=True,
                key_params=motor_params,
                source_span=_span_for(raw, _MOTOR_TERMS),
                confidence=0.75 if supply_voltage and current else 0.6,
            )
        )
        if not supply_voltage or not current:
            unknowns.append("电机供电电压、每路输出电流、峰值电流与电机类型未完全明确")
    # 通信
    protocols = _extract_protocols(raw)
    if protocols:
        for protocol in protocols:
            requirement_items.append(
                RequirementItem(
                    category=AssetCategory.COMMUNICATION,
                    quantity=1,
                    description=f"{protocol} 通信",
                    required=True,
                    key_params={"protocol": protocol},
                    source_span=_span_for(raw, (protocol,)),
                    confidence=0.8,
                )
            )
            if protocol in ("RS485", "CAN"):
                unknowns.append(f"{protocol} 的隔离等级、终端匹配、共模范围、速率与接口电平未明确")
    elif any(term in lowered for term in _COMM_TERMS):
        requirement_items.append(
            RequirementItem(
                category=AssetCategory.COMMUNICATION,
                quantity=1,
                description="通信接口（协议未明确）",
                required=True,
                key_params={},
                source_span=_span_for(raw, _COMM_TERMS),
                confidence=0.4,
            )
        )
        unknowns.append("通信协议、接口电平与速率未明确")
    # 信号采集
    measurements = _extract_measurements(raw)
    if measurements:
        for measurement in measurements:
            label = {"voltage": "电压采集", "current": "电流采集", "temperature": "温度采集"}[
                measurement
            ]
            requirement_items.append(
                RequirementItem(
                    category=AssetCategory.SIGNAL_ACQUISITION,
                    quantity=1,
                    description=label,
                    required=True,
                    key_params={"measurement": measurement},
                    source_span=_span_for(raw, (label, measurement, "采集", "监测", "采样")),
                    confidence=0.7,
                )
            )
            unknowns.append(f"{label}的量程、精度、采样率与隔离要求未明确")
    elif any(term in lowered for term in _ACQUISITION_TERMS):
        requirement_items.append(
            RequirementItem(
                category=AssetCategory.SIGNAL_ACQUISITION,
                quantity=1,
                description="信号采集（对象未明确）",
                required=True,
                key_params={},
                source_span=_span_for(raw, _ACQUISITION_TERMS),
                confidence=0.4,
            )
        )
        unknowns.append("采集对象（电压/电流/温度等）、量程与精度未明确")
    # 电源
    power_requirements: list[str] = []
    if any(term in lowered for term in _POWER_TERMS) or output_rails:
        if supply_voltage:
            power_requirements.append(f"输入 {supply_voltage}V")
        if output_rails:
            for rail in output_rails:
                rail_params: dict[str, str] = {"output_voltage_v": rail}
                if supply_voltage:
                    rail_params["input_voltage_v"] = supply_voltage
                if current:
                    rail_params["current_a"] = current
                requirement_items.append(
                    RequirementItem(
                        category=AssetCategory.POWER,
                        quantity=1,
                        description=f"{rail}V 电源轨",
                        required=True,
                        key_params=rail_params,
                        source_span=_span_for(raw, (f"{rail}V", "转")),
                        confidence=0.75,
                    )
                )
                power_requirements.append(f"输出 {rail}V")
            unknowns.append("各电源轨的最大负载电流、纹波、瞬态与效率要求未明确")
        else:
            power_params: dict[str, str] = {}
            if supply_voltage:
                power_params["input_voltage_v"] = supply_voltage
            if current:
                power_params["current_a"] = current
            requirement_items.append(
                RequirementItem(
                    category=AssetCategory.POWER,
                    quantity=1,
                    description="电源管理（输入/输出轨未明确）",
                    required=True,
                    key_params=power_params,
                    source_span=_span_for(raw, _POWER_TERMS),
                    confidence=0.55,
                )
            )
            power_requirements.append("电源管理（输入/输出轨未明确）")
            unknowns.append("电源输入范围、输出轨数量与电压、电流预算未明确")
    # 保护
    if any(term in lowered for term in _PROTECTION_TERMS):
        requirement_items.append(
            RequirementItem(
                category=AssetCategory.PROTECTION,
                quantity=1,
                description="输入/接口保护电路",
                required=True,
                key_params={},
                source_span=_span_for(raw, _PROTECTION_TERMS),
                confidence=0.55,
            )
        )
        unknowns.append("保护阈值、动作时间、钳位电压与测试标准未明确")
    # 模拟
    if any(term in lowered for term in _ANALOG_TERMS):
        requirement_items.append(
            RequirementItem(
                category=AssetCategory.ANALOG,
                quantity=1,
                description="模拟信号调理/运放电路",
                required=True,
                key_params={},
                source_span=_span_for(raw, _ANALOG_TERMS),
                confidence=0.5,
            )
        )
    mechanical = _extract_mechanical(raw)
    if not mechanical:
        unknowns.append("目标板框尺寸、安装孔、限高与接口位置未提供")
    special = [keyword for keyword in _SPECIAL_KEYWORDS if keyword in raw]
    if special:
        unknowns.append("特殊要求（" + "、".join(special) + "）的具体指标与验证方法未明确")
    requirement = DesignRequirement(
        raw_text=raw,
        target_board_name=_target_board_name(raw),
        main_controller=controller,
        requirements=requirement_items,
        power_requirements=power_requirements,
        electrical_params=electrical_params,
        mechanical_constraints=mechanical,
        special_requirements=special,
        unknowns=_dedupe(unknowns),
        keywords=sorted(
            {term for term in (*_MOTOR_TERMS, *_POWER_TERMS, *_PROTECTION_TERMS) if term in lowered}
        ),
        parser="deterministic",
        parser_notes=parser_notes,
        confidence=0.65
        + (0.1 if controller and controller.part else 0.0)
        + (0.05 if requirement_items else 0.0)
        - (0.05 if unknowns else 0.0),
    )
    requirement = requirement.model_copy(
        update={"confidence": max(0.3, min(0.95, requirement.confidence))}
    )
    if llm_provider is not None:
        requirement, audits = _apply_llm_requirement(requirement, llm_provider, raw)
    elif llm_requested:
        audits.append(
            LLMAuditRecord(
                audit_id=uuid.uuid4().hex,
                provider="unavailable",
                model="none",
                purpose="design_requirement",
                prompt="",
                raw_response="",
                parsed={},
                accepted=False,
                fallback=True,
                notes=[
                    "未配置 EDA_AGENT_LLM_API_KEY / EDA_AGENT_LLM_MODEL，已自动回退为确定性解析"
                ],
            )
        )
    return requirement, audits


def _grounded(value: str, raw: str) -> bool:
    cleaned = value.strip()
    if not cleaned:
        return False
    return cleaned.lower() in raw.lower()


def _apply_llm_requirement(
    requirement: DesignRequirement,
    provider: LLMProvider,
    raw: str,
) -> tuple[DesignRequirement, list[LLMAuditRecord]]:
    system_prompt = (
        "你是硬件设计需求分析助手。只输出一个 JSON 对象，不要输出解释文字。"
        "严禁编造原始需求没有给出的器件型号、电压、电流、协议、数量或机械尺寸；"
        "无法确定的字段省略，并把缺口写入 unknowns。"
    )
    user_prompt = (
        "请把下面的硬件设计需求解析为 JSON，字段：main_controller(可含 family/part/manufacturer/"
        "required_features)，requirements(数组，元素为 category/quantity/description/required/"
        "key_params)，power_requirements(字符串数组)，electrical_params(字符串字典)，"
        "mechanical_constraints(字符串数组)，special_requirements(字符串数组)，unknowns(字符串数组)。"
        "category 使用 mcu/power/motor_driver/communication/signal_acquisition/protection/analog/logic/other。\n"
        f"原始需求：{raw}\n"
        f"确定性解析（仅作参考）：{requirement.model_dump_json()}"
    )
    audit = LLMAuditRecord(
        audit_id=uuid.uuid4().hex,
        provider=provider.provider_name,
        model=provider.model,
        purpose="design_requirement",
        prompt=system_prompt + "\n\n" + user_prompt,
        raw_response="",
        parsed={},
        accepted=False,
        fallback=False,
        notes=[],
    )
    try:
        completion = provider.complete(
            purpose="design_requirement", system=system_prompt, user=user_prompt
        )
    except LLMError as exc:
        audit = audit.model_copy(
            update={
                "raw_response": "",
                "fallback": True,
                "notes": [f"LLM 调用失败，已回退确定性解析：{exc}"],
            }
        )
        return requirement, [audit]
    audit = audit.model_copy(
        update={
            "raw_response": completion.text,
            "provider": completion.provider,
            "model": completion.model,
        }
    )
    try:
        parsed_json = extract_json_object(completion.text)
        suggestion = LLMRequirementSuggestion.model_validate(parsed_json)
    except (ValueError, ValidationError) as exc:
        audit = audit.model_copy(
            update={
                "parsed": {},
                "accepted": False,
                "fallback": True,
                "notes": [f"LLM 输出未通过 JSON/Schema 校验，已回退：{type(exc).__name__}"],
            }
        )
        return requirement, [audit]
    merged, adopted = _merge_llm_suggestion(requirement, suggestion, raw)
    audit = audit.model_copy(
        update={
            "parsed": suggestion.model_dump(mode="json"),
            "accepted": True,
            "notes": [f"通过 Schema 校验；原文 grounding 后采纳 {adopted} 项建议"],
        }
    )
    return merged, [audit]


def _merge_llm_suggestion(
    requirement: DesignRequirement,
    suggestion: LLMRequirementSuggestion,
    raw: str,
) -> tuple[DesignRequirement, int]:
    adopted = 0
    notes = list(requirement.parser_notes)
    controller = requirement.main_controller
    if suggestion.main_controller is not None:
        suggested = suggestion.main_controller
        if controller is None:
            part = suggested.part.strip() if suggested.part else None
            family = suggested.family.strip() if suggested.family else None
            if (part and _grounded(part, raw)) or (family and _grounded(family, raw) and not part):
                controller = ControllerRequirement(
                    family=family,
                    part=part if part and _grounded(part, raw) else None,
                    manufacturer=suggested.manufacturer,
                    required_features=[
                        feature
                        for feature in suggested.required_features
                        if _grounded(feature, raw)
                    ],
                    source="llm_grounded",
                    confidence=0.6,
                )
                adopted += 1
        else:
            merged_features = list(controller.required_features)
            for feature in suggested.required_features:
                if _grounded(feature, raw) and feature not in merged_features:
                    merged_features.append(feature)
                    adopted += 1
            if merged_features != controller.required_features:
                controller = controller.model_copy(update={"required_features": merged_features})
    items = list(requirement.requirements)
    existing_categories = {item.category for item in items}
    for suggested_item in suggestion.requirements:
        category = _category_from_text(suggested_item.category)
        if category is None or category in existing_categories:
            continue
        if not any(
            alias in raw.lower() for alias in _CATEGORY_ALIASES.get(category, (category.value,))
        ):
            continue
        key_params = {
            key: value
            for key, value in suggested_item.key_params.items()
            if _grounded(str(value), raw)
        }
        quantity = suggested_item.quantity
        if quantity > 1 and str(quantity) not in raw:
            quantity = 1
        items.append(
            RequirementItem(
                category=category,
                quantity=quantity,
                description=suggested_item.description.strip() or f"{category.value} 需求",
                required=suggested_item.required,
                key_params=key_params,
                confidence=0.55,
            )
        )
        existing_categories.add(category)
        adopted += 1
    electrical = dict(requirement.electrical_params)
    for key, value in suggestion.electrical_params.items():
        if key not in electrical and _grounded(str(value), raw):
            electrical[key] = str(value)
            adopted += 1
    mechanical = list(requirement.mechanical_constraints)
    for value in suggestion.mechanical_constraints:
        if _grounded(value, raw) and value not in mechanical:
            mechanical.append(value)
            adopted += 1
    special = list(requirement.special_requirements)
    for value in suggestion.special_requirements:
        if _grounded(value, raw) and value not in special:
            special.append(value)
            adopted += 1
    unknowns = list(requirement.unknowns)
    for value in suggestion.unknowns:
        if value.strip() and value not in unknowns:
            unknowns.append(value.strip())
            adopted += 1
    if adopted:
        notes.append(
            f"LLM 建议经原文 grounding 后采纳 {adopted} 项；关键电气门禁仍由确定性规则裁决"
        )
    merged = requirement.model_copy(
        update={
            "main_controller": controller,
            "requirements": items,
            "electrical_params": electrical,
            "mechanical_constraints": _dedupe(mechanical),
            "special_requirements": _dedupe(special),
            "unknowns": _dedupe(unknowns),
            "parser": "deterministic+llm" if adopted else requirement.parser,
            "parser_notes": notes,
        }
    )
    return merged, adopted


# ---------------------------------------------------------------------------
# 资产检索、兼容性、选择与 DesignPlan 组装
# ---------------------------------------------------------------------------


def _quality_rank(asset: CircuitAsset) -> int:
    return _QUALITY_RANK.get(asset.quality_level, 0)


def _source_recency(asset: CircuitAsset) -> int:
    """同分候选的稳定排序依据：本地源文件修改时间（不是质量/成熟度判断）。"""
    try:
        return Path(asset.provenance.source_path).stat().st_mtime_ns
    except OSError:
        return 0


def _asset_part_label(asset: CircuitAsset) -> str:
    if isinstance(asset.electrical_params.get("part"), str):
        return str(asset.electrical_params["part"])
    for component in asset.components:
        if component.role in ("anchor", "mcu", "motor_driver", "power_ic", "communication_ic"):
            return component.mpn or component.part_name or component.designator
    return (
        asset.components[0].mpn or asset.components[0].part_name or asset.name
        if asset.components
        else asset.name
    )


def _query_for_item(requirement: DesignRequirement, item: RequirementItem) -> str:
    pieces = [item.description, " ".join(item.key_params.values())]
    if item.category == AssetCategory.MCU and requirement.main_controller:
        controller = requirement.main_controller
        pieces.extend([controller.part or "", controller.family or ""])
    return " ".join(piece for piece in pieces if piece).strip()


def _report_failure_reason(report: CompatibilityReport) -> str:
    blocking = [
        check for check in report.checks if check.verdict == CompatibilityVerdict.INCOMPATIBLE
    ]
    if blocking:
        return "；".join(f"{check.kind}：{check.detail}" for check in blocking[:3])
    return report.summary


def _power_stage_value(asset: CircuitAsset, key: str) -> float | None:
    value = asset.electrical_params.get(key)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _power_chain(viable: list[_EvaluatedCandidate]) -> list[_EvaluatedCandidate] | None:
    """在同一历史工程内寻找基于输入/输出网络电压的可连接电源链，仅供人工确认。"""
    if len(viable) < 2:
        return None
    by_project: dict[str, list[_EvaluatedCandidate]] = {}
    for evaluation in viable:
        by_project.setdefault(evaluation.asset.source_project, []).append(evaluation)
    best_chain: list[_EvaluatedCandidate] | None = None
    best_score = -1.0
    for group in by_project.values():
        nodes: list[tuple[_EvaluatedCandidate, float, float]] = []
        for evaluation in group:
            input_voltage = _power_stage_value(evaluation.asset, "input_voltage_v")
            output_voltage = _power_stage_value(evaluation.asset, "output_voltage_v")
            if (
                input_voltage is not None
                and output_voltage is not None
                and output_voltage < input_voltage - 0.05
            ):
                nodes.append((evaluation, input_voltage, output_voltage))
        if len(nodes) < 2:
            continue

        def walk(
            current: tuple[_EvaluatedCandidate, float, float],
            path: list[_EvaluatedCandidate],
            used: set[str],
            pool: list[tuple[_EvaluatedCandidate, float, float]],
        ) -> None:
            nonlocal best_chain, best_score
            if len(path) >= 2:
                score = (
                    len(path) * 10.0
                    + sum(_quality_rank(item.asset) for item in path)
                    + sum(item.asset.confidence for item in path)
                    + max(_source_recency(item.asset) for item in path) / 1e20
                )
                if score > best_score:
                    best_score = score
                    best_chain = list(path)
            if len(path) >= 4:
                return
            _evaluation, _input_voltage, output_voltage = current
            for candidate in pool:
                candidate_eval, candidate_input, _candidate_output = candidate
                if candidate_eval.asset.asset_id in used:
                    continue
                if abs(output_voltage - candidate_input) <= 0.1:
                    used.add(candidate_eval.asset.asset_id)
                    walk(candidate, [*path, candidate_eval], used, pool)
                    used.remove(candidate_eval.asset.asset_id)

        for node in nodes:
            walk(node, [node[0]], {node[0].asset.asset_id}, nodes)
    return best_chain


def _select_assets(
    item: RequirementItem,
    evaluations: list[_EvaluatedCandidate],
    *,
    already_selected: set[str],
) -> list[tuple[AssetSelection, _EvaluatedCandidate]]:
    viable = [
        evaluation
        for evaluation in evaluations
        if evaluation.report.overall_verdict != CompatibilityVerdict.INCOMPATIBLE
        and evaluation.asset.asset_id not in already_selected
    ]
    if not viable:
        return []
    viable.sort(
        key=lambda evaluation: (
            _VERDICT_RANK[evaluation.report.overall_verdict],
            -evaluation.match.score,
            -_quality_rank(evaluation.asset),
            -evaluation.asset.confidence,
            -_source_recency(evaluation.asset),
            evaluation.asset.asset_id,
        )
    )
    best = viable[0]
    quantity = item.quantity
    selections: list[tuple[AssetSelection, _EvaluatedCandidate]] = []
    if item.category == AssetCategory.POWER and not item.key_params.get("output_voltage_v"):
        chain = _power_chain(viable)
        if chain is not None:
            input_voltage = _power_stage_value(chain[0].asset, "input_voltage_v")
            stages = " → ".join(
                f"{_power_stage_value(evaluation.asset, 'output_voltage_v')}V"
                for evaluation in chain
            )
            description = (
                f"历史电源树组合：{input_voltage}V → {stages}；"
                "输入电压、各轨负载电流、上电时序与保护需人工确认"
            )
            for evaluation in chain:
                selection = _evaluate_selection(evaluation, quantity=1, alternatives=viable)
                selection = selection.model_copy(
                    update={
                        "role": "power_stage",
                        "reasons": [description, *selection.reasons],
                        "required_modifications": [
                            *selection.required_modifications,
                            description,
                        ],
                    }
                )
                selections.append((selection, evaluation))
            return selections
    if quantity > 1:
        family_key = (
            best.asset.source_project,
            best.asset.subcategory,
            _asset_part_label(best.asset),
        )
        family = [
            evaluation
            for evaluation in viable
            if (
                evaluation.asset.source_project,
                evaluation.asset.subcategory,
                _asset_part_label(evaluation.asset),
            )
            == family_key
        ]
        chosen = family[:quantity]
        if len(chosen) >= quantity:
            for evaluation in chosen:
                selections.append(
                    (_evaluate_selection(evaluation, quantity=1, alternatives=viable), evaluation)
                )
            return selections
        # 同构历史实例不足时，复用一个通道资产并明确标注多实例。
        selection = _evaluate_selection(best, quantity=quantity, alternatives=viable)
        selection = selection.model_copy(
            update={
                "required_modifications": [
                    *selection.required_modifications,
                    f"单通道/单实例资产不足 {quantity} 个同构历史实例，需实例化 {quantity} 次；"
                    "所有非电源端口必须按实例命名空间重命名并验证零串扰",
                ]
            }
        )
        selections.append((selection, best))
        return selections
    selections.append((_evaluate_selection(best, quantity=1, alternatives=viable), best))
    return selections


def _evaluate_selection(
    evaluation: _EvaluatedCandidate,
    *,
    quantity: int,
    alternatives: list[_EvaluatedCandidate],
) -> AssetSelection:
    asset = evaluation.asset
    report = evaluation.report
    reasons = [
        f"检索得分 {evaluation.match.score}；兼容性裁决 {report.overall_verdict.value}",
        *evaluation.match.reasons[:3],
        *[
            f"兼容性：{check.detail}"
            for check in report.checks
            if check.verdict == CompatibilityVerdict.COMPATIBLE
        ][:2],
    ]
    capabilities = [
        layername
        for layername, available in (
            ("schematic", asset.reuse.schematic),
            ("placement", asset.reuse.placement),
            ("routed", asset.reuse.routed),
        )
        if available
    ]
    return AssetSelection(
        asset_id=asset.asset_id,
        name=asset.name,
        category=asset.category,
        quantity=quantity,
        role="functional",
        reasons=reasons,
        alternatives=[
            alt.asset.asset_id
            for alt in alternatives
            if alt.asset.asset_id != asset.asset_id
            and alt.report.overall_verdict != CompatibilityVerdict.INCOMPATIBLE
        ][:6],
        source_project=asset.source_project,
        source_sha256=asset.source_sha256,
        quality_level=asset.quality_level,
        compatibility_verdict=report.overall_verdict,
        existing_capabilities=capabilities,
    )


def _modification_for_check(asset: CircuitAsset, check: Any) -> ModificationItem | None:
    mapping = {
        "EVIDENCE_GRADE": (
            "人工审核并补充验证证据（结构解析不等同于电气验证）",
            "REVIEW",
            "HIGH",
        ),
        "POWER_BUDGET": ("补充负载电流、效率、瞬态与温升数据，复算系统电源预算", "ANALYZE", "HIGH"),
        "PIN_CONFLICT": ("建立目标工程网络—引脚分配并逐引脚检查 MCU 冲突", "VERIFY", "HIGH"),
        "INTERFACE_MAPPING": (
            "在目标工程逐端口建立接口映射并复核网络名、方向与多实例命名空间",
            "VERIFY",
            "HIGH",
        ),
        "MECHANICAL_FIT": (
            "将历史 PCB 相对布局映射到目标板框并检查安装孔、限高与接口位置",
            "VERIFY",
            "MEDIUM",
        ),
        "PROTECTION_THRESHOLD": (
            "复核保护器件钳位电压、响应时间、浪涌等级与熔断特性",
            "VERIFY",
            "HIGH",
        ),
        "OUTPUT_VOLTAGE": ("确认目标输出轨电压与反馈分压/固定输出设置", "VERIFY", "HIGH"),
        "SUPPLY_VOLTAGE": ("补充并核对目标输入电压与历史电源端口范围", "VERIFY", "HIGH"),
        "CURRENT_CAPABILITY": ("补充并核对额定/峰值电流与温升降额", "VERIFY", "HIGH"),
        "PROTOCOL": ("确认通信协议、接口电平、隔离与终端匹配", "VERIFY", "HIGH"),
        "MEASUREMENT_KIND": ("确认采集对象、量程、精度与采样率", "VERIFY", "MEDIUM"),
        "MCU_FORM_FACTOR": (
            "确认以开发板复用还是重新设计最小系统，并核对体积与引脚",
            "REVIEW",
            "HIGH",
        ),
        "MCU_FEATURE": ("核对主控外设资源与引脚复用，缺失则更换主控或外扩", "VERIFY", "HIGH"),
        "PROTECTION": ("复核保护要求与验证标准", "VERIFY", "MEDIUM"),
    }
    if check.kind not in mapping:
        return None
    description, action, severity = mapping[check.kind]
    return ModificationItem(
        target=asset.name,
        description=description,
        reason=f"{check.kind}：{check.detail}",
        action=action,
        severity=severity,
        status="REQUIRED" if check.verdict == CompatibilityVerdict.INCOMPATIBLE else "NEEDS_REVIEW",
    )


def _module_reuse_plan(asset: CircuitAsset, plan_id: str, library: AssetLibrary) -> ModuleReusePlan:
    source_supported = asset.provenance.source_format in (
        ProjectFormat.EPRO2_ARCHIVE,
        ProjectFormat.EPRO2_BACKUP_ZIP,
    )
    status = (
        ReuseStatus.REQUIRES_USER_CONFIRMATION
        if source_supported and asset.reuse.schematic
        else ReuseStatus.NOT_IMPLEMENTED
    )
    anchor = None
    if asset.pcb_reference.anchor_uid:
        matches = [
            component.designator
            for component in asset.components
            if component.unique_id == asset.pcb_reference.anchor_uid
        ]
        anchor = matches[0] if matches else None
    designators = sorted(component.designator for component in asset.components)
    operations: list[dict[str, Any]] = [
        {
            "operation": "CBB_EXTRACT_ARCHIVE",
            "engine": "eda_agent.eda_adapter.cbb_archive.extract_native_cbb_from_epro2",
            "source_epro2": asset.provenance.source_path,
            "cbb_name": asset.name,
            "component_designators": designators,
            "anchor_designator": anchor,
            "status": "READY_FOR_MANUAL_EXTRACTION"
            if status == ReuseStatus.REQUIRES_USER_CONFIRMATION
            else "NOT_IMPLEMENTED",
        },
        {
            "operation": "CBB_INSTANTIATE",
            "engine": "safe_executor + eda_adapter.cbb_live",
            "target_project": "独立目标工程副本（尚未创建）",
            "status": "NOT_IMPLEMENTED",
            "reason": "本轮未获得真实目标工程与人工授权，不执行 EDA 写入；需经 SafeExecutor 预检与真实人工审批",
        },
    ]
    commands = [
        f"eda-agent history extract {asset.asset_id} --library {library.root} --output <独立输出目录>"
    ]
    return ModuleReusePlan(
        reuse_plan_id=f"reuse-{plan_id}-{asset.asset_id}",
        asset_id=asset.asset_id,
        source_project_path=asset.provenance.source_path,
        source_sha256=asset.source_sha256,
        member_designators=designators,
        anchor_designator=anchor,
        status=status,
        schematic_status=(
            ReuseStatus.REQUIRES_VERIFICATION
            if asset.reuse.schematic
            else ReuseStatus.NOT_IMPLEMENTED
        ),
        placement_status=(
            ReuseStatus.REQUIRES_VERIFICATION
            if asset.reuse.placement
            else ReuseStatus.NOT_IMPLEMENTED
        ),
        routed_status=ReuseStatus.NOT_IMPLEMENTED,
        commands=commands,
        operations=operations,
        not_implemented=[
            NotImplementedItem(
                item="目标工程实例化与原理图/PCB 写入",
                reason="本轮只交付可审计设计规划、资产检索与离线提取准备；真实 EDA 写入需目标工作副本、人工审批与 SafeExecutor",
                required_interface="SafeExecutor + eda_adapter.cbb_live / CBB 实例化执行接口",
            ),
            NotImplementedItem(
                item="通用 Routed Asset 局部走线复用",
                reason="本轮明确不实现通用 Routed Asset；仅保留资产模型扩展位",
                required_interface="受限局部走线恢复与独立 DRC 读回接口",
            ),
        ],
        notes=[
            "历史资产仅结构解析；提取/复用前需工程师确认来源工程、成员 UID、模块边界与质量等级",
            "CBB 提取为离线只读裁切，不修改源工程；目标工程写入需独立授权",
        ],
    )


def _interface_mappings(
    item: RequirementItem,
    selections: list[tuple[AssetSelection, _EvaluatedCandidate]],
) -> list[InterfaceMapping]:
    mappings: list[InterfaceMapping] = []
    for selection, evaluation in selections:
        asset = evaluation.asset
        multiple = selection.quantity > 1
        for port in asset.external_ports:
            status = (
                MappingStatus.PROPOSED
                if port.category.value in ("power", "ground") and not multiple
                else MappingStatus.NEEDS_REVIEW
            )
            notes = [
                "源工程网络名原样保留为建议目标网络名；目标工程须重新核对",
                "多实例非电源端口必须按实例命名空间重命名"
                if multiple
                else "单实例复用仍需确认目标网络命名与层级",
            ]
            mappings.append(
                InterfaceMapping(
                    asset_id=asset.asset_id,
                    port_name=port.net_name,
                    target_net_name=port.net_name,
                    direction=port.direction,
                    status=status,
                    notes=notes,
                )
            )
    return mappings


def _relations(
    selections: list[tuple[AssetSelection, _EvaluatedCandidate]],
) -> tuple[list[Relation], list[Relation]]:
    power_relations: list[Relation] = []
    signal_relations: list[Relation] = []
    port_map: dict[str, list[tuple[str, Any]]] = {}
    for _selection, evaluation in selections:
        asset = evaluation.asset
        for port in asset.external_ports:
            if port.category.value in ("power", "ground"):
                power_relations.append(
                    Relation(
                        kind="POWER" if port.category.value == "power" else "GROUND",
                        from_asset=asset.asset_id,
                        from_port=port.net_name,
                        target=port.net_name,
                        description=(
                            f"{asset.name} 的 {port.net_name} 接入目标公共"
                            f"{'电源' if port.category.value == 'power' else '地'}网络；合并前需人工确认"
                        ),
                        status="NEEDS_REVIEW",
                    )
                )
            else:
                port_map.setdefault(port.net_name, []).append((asset.asset_id, port))
    for net_name, entries in sorted(port_map.items()):
        if len(entries) == 1:
            asset_id, _port = entries[0]
            signal_relations.append(
                Relation(
                    kind="SIGNAL",
                    from_asset=asset_id,
                    from_port=net_name,
                    target=net_name,
                    description=f"{asset_id} 的信号端口 {net_name} 待连接到目标网络",
                    status="NEEDS_REVIEW",
                )
            )
        else:
            first_asset, first_port = entries[0]
            for other_asset, other_port in entries[1:]:
                signal_relations.append(
                    Relation(
                        kind="BUS" if first_port.category.value == "bus" else "SIGNAL",
                        from_asset=first_asset,
                        from_port=net_name,
                        to_asset=other_asset,
                        to_port=other_port.net_name,
                        target=net_name,
                        description=f"历史资产共享网络名 {net_name}，拟连接 {first_asset} 与 {other_asset}；需核验电气方向与驱动冲突",
                        status="NEEDS_REVIEW",
                    )
                )
    return power_relations, signal_relations


def _plan_id(requirement: DesignRequirement, library: AssetLibrary) -> str:
    seed = f"{requirement.raw_text}|{library.manifest_digest()}"
    return "plan-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def build_design_plan(
    requirement: DesignRequirement,
    library: AssetLibrary,
    *,
    llm_audit: list[LLMAuditRecord] | None = None,
) -> DesignPlan:
    """检索历史资产、逐项做确定性兼容性裁决并生成 DesignPlan（不写 EDA）。"""
    requirement = requirement.model_copy(deep=True)
    if requirement.main_controller is not None and not any(
        item.category == AssetCategory.MCU for item in requirement.requirements
    ):
        requirement = requirement.model_copy(
            update={
                "requirements": [
                    RequirementItem(
                        category=AssetCategory.MCU,
                        quantity=1,
                        description="主控：" + (requirement.main_controller.part or "型号未明确"),
                        required=True,
                        key_params={
                            "part": requirement.main_controller.part or "",
                            "family": requirement.main_controller.family or "",
                        },
                    ),
                    *requirement.requirements,
                ]
            }
        )
    plan_id = _plan_id(requirement, library)
    assets = library.list_assets()
    by_id = {asset.asset_id: asset for asset in assets}
    outcomes: list[_ItemOutcome] = []
    all_selections: list[tuple[AssetSelection, _EvaluatedCandidate]] = []
    selected_ids: set[str] = set()
    comparisons: list[Any] = []
    compatibility_reports: list[CompatibilityReport] = []
    seen_report_ids: set[str] = set()
    for item in requirement.requirements:
        query = _query_for_item(requirement, item)
        result = library.search(query, category=item.category, limit=30)
        if not result.matches:
            result = library.search("", category=item.category, limit=30)
        evaluations: list[_EvaluatedCandidate] = []
        for match in result.matches[:12]:
            asset = by_id.get(match.asset_id)
            if asset is None:
                asset = library.get_asset(match.asset_id)
                by_id[asset.asset_id] = asset
            report = evaluate_asset(asset, requirement, item)
            if report.report_id not in seen_report_ids:
                compatibility_reports.append(report)
                seen_report_ids.add(report.report_id)
            evaluations.append(_EvaluatedCandidate(asset=asset, match=match, report=report))
            comparisons.append(
                {
                    "requirement": item.description,
                    "category": item.category.value,
                    "asset_id": asset.asset_id,
                    "asset_name": asset.name,
                    "applicability": report.overall_verdict.value,
                    "score": match.score,
                    "notes": [
                        report.summary,
                        *(
                            [f"阻断：{_report_failure_reason(report)}"]
                            if report.overall_verdict == CompatibilityVerdict.INCOMPATIBLE
                            else []
                        ),
                    ],
                }
            )
        selections = _select_assets(item, evaluations, already_selected=selected_ids)
        gap: DesignGap | None = None
        status = "NO_HISTORICAL_ASSET"
        if selections:
            status = "SELECTED_NEEDS_REVIEW"
            if all(
                evaluation.report.overall_verdict == CompatibilityVerdict.COMPATIBLE
                for _selection, evaluation in selections
            ):
                status = "COVERED"
            for selection, evaluation in selections:
                selected_ids.add(evaluation.asset.asset_id)
                all_selections.append((selection, evaluation))
        else:
            viable = [
                evaluation
                for evaluation in evaluations
                if evaluation.report.overall_verdict != CompatibilityVerdict.INCOMPATIBLE
            ]
            if viable:
                reason = "历史库存在可检索资产，但当前分项无可选资产（可能已被前序需求占用）"
                status = "NO_AVAILABLE_ASSET"
            elif evaluations:
                best_reason = _report_failure_reason(evaluations[0].report)
                reason = "历史库候选均不兼容：" + best_reason
                status = "NO_COMPATIBLE_ASSET"
            else:
                reason = "历史资产库中未检索到该功能类别的资产"
            if (
                item.category == AssetCategory.SIGNAL_ACQUISITION
                and item.key_params.get("measurement") == "current"
            ):
                embedded = [
                    selection.name
                    for selection, evaluation in all_selections
                    if evaluation.asset.electrical_params.get("sense_nets")
                    or "current_sense" in evaluation.asset.tags
                ]
                if embedded:
                    reason += (
                        "；已选资产 "
                        + "、".join(embedded[:4])
                        + " 内嵌电流采样网络/端口，可作为候选，但尚未作为独立采集链路验证"
                    )
            gap = DesignGap(
                category=item.category,
                quantity_needed=item.quantity,
                description=f"{item.description}（数量需求 {item.quantity}）",
                reason=reason,
                suggested_action="REDESIGN_OR_ACQUIRE_NEW_ASSET",
            )
        outcomes.append(
            _ItemOutcome(
                item=item,
                evaluations=evaluations,
                selected=selections,
                gap=gap,
                function_status=status,
            )
        )
    modifications: list[ModificationItem] = []
    seen_mod: set[tuple[str, str, str]] = set()
    for _selection, evaluation in all_selections:
        asset = evaluation.asset
        for check in evaluation.report.checks:
            if check.verdict not in (
                CompatibilityVerdict.UNKNOWN,
                CompatibilityVerdict.NEEDS_REVIEW,
                CompatibilityVerdict.INCOMPATIBLE,
            ):
                continue
            modification = _modification_for_check(asset, check)
            if modification is None:
                continue
            key = (modification.target, modification.description, modification.reason)
            if key in seen_mod:
                continue
            seen_mod.add(key)
            modifications.append(modification)
    for selection, _evaluation in all_selections:
        for note in selection.required_modifications:
            key = (selection.name, note, "组合/多实例复用规划")
            if key in seen_mod:
                continue
            seen_mod.add(key)
            modifications.append(
                ModificationItem(
                    target=selection.name,
                    description=note,
                    reason="多实例复用/电源树组合需要在目标工程复核",
                    action="VERIFY",
                    severity="HIGH",
                    status="REQUIRED",
                )
            )
    function_nodes: list[FunctionNode] = []
    for outcome in outcomes:
        covered = [selection.asset_id for selection, _eval in outcome.selected]
        notes = []
        if outcome.gap is not None:
            notes.append(outcome.gap.reason)
        if outcome.selected:
            notes.extend(
                f"{selection.name} ×{selection.quantity}，来源 {selection.source_project}"
                for selection, _eval in outcome.selected
            )
        function_nodes.append(
            FunctionNode(
                name=outcome.item.description,
                category=outcome.item.category,
                quantity=outcome.item.quantity,
                required=outcome.item.required,
                status=outcome.function_status,
                covered_by_asset_ids=covered,
                notes=notes,
            )
        )
    root = FunctionNode(
        name=requirement.target_board_name or "目标电路板（未命名）",
        category=AssetCategory.OTHER,
        quantity=1,
        required=True,
        status="DRAFT",
        notes=["功能树由需求解析、历史资产检索与确定性兼容性裁决生成；尚待工程师确认"],
        children=function_nodes,
    )
    power_relations, signal_relations = _relations(all_selections)
    mappings: list[InterfaceMapping] = []
    for outcome in outcomes:
        mappings.extend(_interface_mappings(outcome.item, outcome.selected))
    gaps = [outcome.gap for outcome in outcomes if outcome.gap is not None]
    redesign_items = list(gaps)
    reuse_plans = [
        _module_reuse_plan(evaluation.asset, plan_id, library)
        for _selection, evaluation in all_selections
    ]
    reuse_by_asset = {plan.asset_id: plan.reuse_plan_id for plan in reuse_plans}
    selected_assets = [
        selection.model_copy(update={"reuse_plan_id": reuse_by_asset.get(selection.asset_id)})
        for selection, _evaluation in all_selections
    ]
    risks: list[str] = []
    for gap in gaps:
        risks.append(f"历史资产无法覆盖「{gap.description}」：{gap.reason}")
    for selection, evaluation in all_selections:
        if selection.compatibility_verdict != CompatibilityVerdict.COMPATIBLE:
            risks.append(
                f"{selection.name} 兼容性为 {selection.compatibility_verdict.value}：{evaluation.report.summary}"
            )
        risks.extend(evaluation.asset.known_issues[:3])
    if not all_selections:
        risks.append("历史资产库未产生任何可用选择；必须补充历史样本或重新设计全部功能")
    unknown_information = list(requirement.unknowns) + [
        "历史资产的电气验证与板级测试状态未完成",
        "目标工程的引脚分配、网络名、封装与板框尚未建立",
        "系统电源预算、热设计与信号完整性未复算",
    ]
    acceptance = [
        "所有选中资产必须经工程师确认来源工程、模块边界、成员 UID 与质量等级",
        "目标工程若后续创建，必须使用独立副本；禁止直接修改历史源工程",
        "目标工程须完成模块接口网络、全部焊盘映射与电源/地合并核对，模块间不得出现意外短接",
        "保存、关闭、独立重开后必须验证模块身份、网络连接、封装与 PCB 初始布局",
        "本 DesignPlan 的 PROPOSED/NEEDS_REVIEW 项未关闭前，不得进入真实 EDA 写入",
    ]
    for gap in gaps:
        acceptance.append(f"补齐未覆盖功能：{gap.description}")
    not_implemented = [
        NotImplementedItem(
            item="真实 EDA 新工程生成与模块实例化",
            reason="当前环境未获目标工程与真实人工审批，且历史归档的引脚/身份覆盖不足以安全执行写入",
            required_interface="SafeExecutor 预检/审批/执行 + eda_adapter CBB/工程执行接口",
        ),
        NotImplementedItem(
            item="PCB 初始布局的自动适配与避让",
            reason="历史 Placement Asset 仅提供相对位姿；尚未在目标板框内验证碰撞、丝印与工艺净距",
            required_interface="目标板框几何、封装 bbox、pcb_organizer 硬约束与 SafeExecutor 写回",
        ),
        NotImplementedItem(
            item="通用 Routed Asset 局部走线复用",
            reason="本轮明确不实现通用 Routed Asset",
            required_interface="受限局部走线恢复、网络/层/几何逐图元验证与独立 DRC 读回",
        ),
    ]
    notes = [
        "仅生成设计规划，不执行真实 EDA 写入；状态为待用户确认",
        "同分候选按本地源文件修改时间优先（仅作排序，不代表质量或成熟度）",
    ]
    notes.extend(library.load_errors[:5])
    draft = DesignPlan(
        plan_id=plan_id,
        status=PlanStatus.AWAITING_USER_CONFIRMATION,
        requirement=requirement,
        functional_tree=[root],
        selected_assets=selected_assets,
        comparisons=[_comparison_row(item) for item in comparisons],
        compatibility_reports=compatibility_reports,
        interface_mappings=mappings,
        power_relations=power_relations,
        signal_relations=signal_relations,
        modifications_required=modifications,
        redesign_items=redesign_items,
        unresolved_risks=_dedupe(risks),
        acceptance_criteria=_dedupe(acceptance),
        unknown_information=_dedupe(unknown_information),
        not_implemented=not_implemented,
        reuse_plans=reuse_plans,
        llm_audit=list(llm_audit or []),
        library_digest=library.manifest_digest(),
        notes=notes,
    )
    return draft.model_copy(update={"plan_digest": canonical_digest(draft)})


def _comparison_row(row: dict[str, Any]) -> Any:
    from .models import ComparisonRow

    return ComparisonRow.model_validate(row)


def plan_design(
    text: str,
    library: AssetLibrary,
    *,
    use_llm: bool = False,
    llm_provider: LLMProvider | None = None,
) -> DesignPlan:
    """便捷入口：解析需求并生成设计规划。"""
    provider = llm_provider
    if provider is None and use_llm:
        provider = provider_from_env()
    requirement, audits = parse_requirement(
        text,
        llm_provider=provider,
        llm_requested=use_llm,
    )
    return build_design_plan(requirement, library, llm_audit=audits)


def render_plan_markdown(plan: DesignPlan) -> str:
    """生成可人工审查的中文 Markdown 摘要。"""
    lines: list[str] = []
    lines.append("# AI 电路设计规划（待人工确认）")
    lines.append("")
    lines.append(f"- 计划 ID：`{plan.plan_id}`")
    lines.append(f"- 状态：`{plan.status.value}`")
    lines.append(f"- 目标板：{plan.requirement.target_board_name or '未命名'}")
    lines.append(f"- 原始需求：{plan.requirement.raw_text}")
    lines.append("")
    lines.append("## 1. 需求解析")
    if plan.requirement.main_controller:
        controller = plan.requirement.main_controller
        lines.append(f"- 主控：{controller.part or controller.family or '未明确'}")
    for item in plan.requirement.requirements:
        lines.append(f"- {item.category.value}：{item.description}（数量 {item.quantity}）")
    for unknown in plan.requirement.unknowns:
        lines.append(f"- 未知：{unknown}")
    lines.append("")
    lines.append("## 2. 选用资产")
    if plan.selected_assets:
        for selection in plan.selected_assets:
            lines.append(
                f"- **{selection.name}**（`{selection.asset_id}`）×{selection.quantity}，"
                f"{selection.category.value}，质量 {selection.quality_level.value}，"
                f"兼容性 {selection.compatibility_verdict.value}"
            )
            for reason in selection.reasons[:3]:
                lines.append(f"  - {reason}")
            for modification_note in selection.required_modifications:
                lines.append(f"  - 修改要求：{modification_note}")
    else:
        lines.append("- 无可选历史资产。")
    lines.append("")
    lines.append("## 3. 模块比较与兼容性")
    for row in plan.comparisons:
        lines.append(
            f"- 需求「{row.requirement}」 → {row.asset_name or '无'}（`{row.asset_id or '-'}`）："
            f"{row.applicability.value}；得分 {row.score}"
        )
    lines.append("")
    lines.append("## 4. 尚未满足、必须重新设计/补充的部分")
    if plan.redesign_items:
        for gap in plan.redesign_items:
            lines.append(
                f"- {gap.category.value}：{gap.description}；原因：{gap.reason}；建议：{gap.suggested_action}"
            )
    else:
        lines.append("- 无功能缺口（仍需关闭验证与检查项）。")
    lines.append("")
    lines.append("## 5. 必须修改与未解决风险")
    for mod_item in plan.modifications_required:
        lines.append(f"- [{mod_item.action}] {mod_item.target}：{mod_item.description}")
    for risk in plan.unresolved_risks:
        lines.append(f"- 风险：{risk}")
    lines.append("")
    lines.append("## 6. 验收要求")
    for criterion in plan.acceptance_criteria:
        lines.append(f"- {criterion}")
    lines.append("")
    lines.append("## 7. 明确未实现部分")
    for not_item in plan.not_implemented:
        lines.append(f"- {not_item.item}：{not_item.reason}")
    lines.append("")
    lines.append("## 8. 可执行复用计划")
    for reuse in plan.reuse_plans:
        lines.append(
            f"- {reuse.reuse_plan_id}：`{reuse.asset_id}`，状态 {reuse.status.value}，"
            f"成员 {', '.join(reuse.member_designators)}"
        )
        for command in reuse.commands:
            lines.append(f"  - `{command}`")
    lines.append("")
    lines.append(
        "> 本文件仅为设计规划，未执行真实 EDA 写入；所有 PROPOSED/NEEDS_REVIEW 项须经工程师确认。"
    )
    return "\n".join(lines) + "\n"
