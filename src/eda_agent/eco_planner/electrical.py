"""器件参数规范解析与确定性电气安全裕量计算（缺参数/工况必标 UNKNOWN，严禁 LLM 猜测）。"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from contracts import ComponentEntity

EngineeringKind = Literal["RESISTANCE", "CAPACITANCE", "INDUCTANCE", "UNKNOWN"]


class MarginStatus(StrEnum):
    """电气安全裕量判定状态（缺数据手册/额定值/工况时严格为 UNKNOWN）。"""

    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class ComponentOperatingCondition:
    """显式提供的器件实际工作条件与数据手册额定参数（禁止捏造默认值）。"""

    operating_voltage_v: float | None = None
    operating_current_a: float | None = None
    rated_voltage_v: float | None = None
    rated_power_w: float | None = None
    min_voltage_derating_ratio: float = 0.8
    min_power_derating_ratio: float = 0.7


@dataclass(frozen=True, slots=True)
class ParsedEngineeringValue:
    """器件工程标称值与随值标注的额定电压/功率解析结果。"""

    raw: str
    kind: EngineeringKind
    base_value: float | None
    unit: str
    inline_rated_voltage_v: float | None = None
    inline_rated_power_w: float | None = None


@dataclass(frozen=True, slots=True)
class ElectricalMarginCheck:
    """单器件参数改版的确定性电气安全裕量评估记录。"""

    component_unique_id: str
    designator: str
    before_value: str
    after_value: str
    status: MarginStatus
    value_change_ratio: float | None
    computed_power_w: float | None
    power_utilization: float | None
    voltage_utilization: float | None
    missing_parameters: tuple[str, ...]
    summary: str


_CAP_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(p|n|u|µ|μ|m)?f$", re.I)
_IND_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(n|u|µ|μ|m)?h$", re.I)
_RES_STD_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(m|r|k|meg|M)?(?:ohm|Ω)?$", re.I)
# 注意：中缀表示严格区分小写 m（毫欧 1e-3，如 5m0）与大写 M（兆欧 1e6，如 4M7）。
_RES_INFIX_RE = re.compile(r"^(\d+)([rRkKmM])(\d+)$")
_VOLT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*v\b", re.I)
_POWER_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(m)?w\b", re.I)
_FRAC_POWER_RE = re.compile(r"(\d+)\s*/\s*(\d+)\s*w\b", re.I)


def _extract_inline_ratings(raw: str) -> tuple[str, float | None, float | None]:
    """从诸如 '100nF/50V' 或 '10k 0.25W' 中拆分主标称值与显式额定电压/功率。"""
    rated_v: float | None = None
    rated_w: float | None = None

    v_match = _VOLT_RE.search(raw)
    if v_match:
        rated_v = float(v_match.group(1))

    frac_w = _FRAC_POWER_RE.search(raw)
    if frac_w:
        denom = float(frac_w.group(2))
        if denom > 0:
            rated_w = float(frac_w.group(1)) / denom
    else:
        w_match = _POWER_RE.search(raw)
        if w_match:
            val = float(w_match.group(1))
            rated_w = val * 1e-3 if w_match.group(2) else val

    primary = re.split(r"[\s/,]+", raw.strip())[0] if raw.strip() else ""
    return primary, rated_v, rated_w


def parse_engineering_value(raw: str) -> ParsedEngineeringValue:
    """解析常见阻容感工程参数字符串；无法确定解析时返回 kind='UNKNOWN'。"""
    text = raw.strip()
    if not text:
        return ParsedEngineeringValue(raw=raw, kind="UNKNOWN", base_value=None, unit="")

    primary, rated_v, rated_w = _extract_inline_ratings(text)

    m_cap = _CAP_RE.match(primary)
    if m_cap:
        num = float(m_cap.group(1))
        prefix = (m_cap.group(2) or "").lower()
        scale = {"": 1.0, "m": 1e-3, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "n": 1e-9, "p": 1e-12}[prefix]
        return ParsedEngineeringValue(
            raw=raw,
            kind="CAPACITANCE",
            base_value=num * scale,
            unit="F",
            inline_rated_voltage_v=rated_v,
            inline_rated_power_w=rated_w,
        )

    m_ind = _IND_RE.match(primary)
    if m_ind:
        num = float(m_ind.group(1))
        prefix = (m_ind.group(2) or "").lower()
        scale = {"": 1.0, "m": 1e-3, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "n": 1e-9}[prefix]
        return ParsedEngineeringValue(
            raw=raw,
            kind="INDUCTANCE",
            base_value=num * scale,
            unit="H",
            inline_rated_voltage_v=rated_v,
            inline_rated_power_w=rated_w,
        )

    m_infix = _RES_INFIX_RE.match(primary)
    if m_infix:
        whole, code, frac = m_infix.group(1), m_infix.group(2), m_infix.group(3)
        num = float(f"{whole}.{frac}")
        if code == "m":
            scale = 1e-3
        elif code == "M":
            scale = 1e6
        elif code in ("k", "K"):
            scale = 1e3
        else:
            scale = 1.0
        return ParsedEngineeringValue(
            raw=raw,
            kind="RESISTANCE",
            base_value=num * scale,
            unit="Ohm",
            inline_rated_voltage_v=rated_v,
            inline_rated_power_w=rated_w,
        )

    m_res = _RES_STD_RE.match(primary)
    if m_res and (m_res.group(2) is not None or primary.lower().endswith(("ohm", "ω"))):
        num = float(m_res.group(1))
        code = m_res.group(2) or ""
        if code == "m":
            scale = 1e-3
        elif code in ("M", "meg", "MEG", "Meg"):
            scale = 1e6
        elif code.lower() == "k":
            scale = 1e3
        else:
            scale = 1.0
        return ParsedEngineeringValue(
            raw=raw,
            kind="RESISTANCE",
            base_value=num * scale,
            unit="Ohm",
            inline_rated_voltage_v=rated_v,
            inline_rated_power_w=rated_w,
        )

    return ParsedEngineeringValue(
        raw=raw,
        kind="UNKNOWN",
        base_value=None,
        unit="",
        inline_rated_voltage_v=rated_v,
        inline_rated_power_w=rated_w,
    )


def _attr_float(attrs: dict[str, str], *keys: str) -> float | None:
    for key in keys:
        raw = attrs.get(key)
        if raw is None:
            continue
        cleaned = re.sub(r"[vVaAwWΩ]+$", "", raw.strip())
        try:
            val = float(cleaned)
        except ValueError:
            continue
        if math.isfinite(val) and val > 0:
            return val
    return None


def evaluate_electrical_margin(
    component: ComponentEntity,
    *,
    before_value: str,
    after_value: str,
    condition: ComponentOperatingCondition | None = None,
) -> ElectricalMarginCheck:
    """确定性计算参数改版后的电气安全裕量；缺少工况或额定参数时严格标记 UNKNOWN。"""
    parsed_before = parse_engineering_value(before_value)
    parsed_after = parse_engineering_value(after_value)

    ratio: float | None = None
    if (
        parsed_before.kind == parsed_after.kind
        and parsed_before.base_value is not None
        and parsed_after.base_value is not None
        and parsed_before.base_value > 0
    ):
        ratio = round(parsed_after.base_value / parsed_before.base_value, 4)

    cond = condition or ComponentOperatingCondition()
    for name, value, strict_pos in (
        ("operating_voltage_v", cond.operating_voltage_v, False),
        ("operating_current_a", cond.operating_current_a, False),
        ("rated_voltage_v", cond.rated_voltage_v, True),
        ("rated_power_w", cond.rated_power_w, True),
    ):
        if value is not None and (
            not math.isfinite(value) or (value <= 0 if strict_pos else value < 0)
        ):
            raise ValueError(f"非法电气工况参数 {name}={value!r}")
    attrs = component.attributes
    op_v = (
        cond.operating_voltage_v
        if cond.operating_voltage_v is not None
        else _attr_float(attrs, "OperatingVoltage", "OperatingVoltageV")
    )
    op_i = (
        cond.operating_current_a
        if cond.operating_current_a is not None
        else _attr_float(attrs, "OperatingCurrent", "OperatingCurrentA")
    )
    rated_v = (
        cond.rated_voltage_v
        if cond.rated_voltage_v is not None
        else (
            parsed_after.inline_rated_voltage_v
            if parsed_after.inline_rated_voltage_v is not None
            else _attr_float(attrs, "RatedVoltage", "RatedVoltageV")
        )
    )
    rated_w = (
        cond.rated_power_w
        if cond.rated_power_w is not None
        else (
            parsed_after.inline_rated_power_w
            if parsed_after.inline_rated_power_w is not None
            else _attr_float(attrs, "RatedPower", "RatedPowerW")
        )
    )

    if parsed_after.kind == "UNKNOWN" or parsed_after.base_value is None:
        return ElectricalMarginCheck(
            component_unique_id=component.unique_id,
            designator=component.designator,
            before_value=before_value,
            after_value=after_value,
            status=MarginStatus.UNKNOWN,
            value_change_ratio=ratio,
            computed_power_w=None,
            power_utilization=None,
            voltage_utilization=None,
            missing_parameters=("parsed_engineering_value",),
            summary=f"{component.designator} 目标值 {after_value!r} 无法按标准阻容感解析，电气裕量标记 UNKNOWN",
        )

    if parsed_before.kind != "UNKNOWN" and parsed_before.kind != parsed_after.kind:
        return ElectricalMarginCheck(
            component_unique_id=component.unique_id,
            designator=component.designator,
            before_value=before_value,
            after_value=after_value,
            status=MarginStatus.FAIL,
            value_change_ratio=None,
            computed_power_w=None,
            power_utilization=None,
            voltage_utilization=None,
            missing_parameters=(),
            summary=(
                f"{component.designator} 参数量纲由 {parsed_before.kind} 变为 {parsed_after.kind}，"
                "拒绝跨品类参数替换"
            ),
        )

    # 1. 电阻功率安全裕量计算（P = V^2 / R 或 P = I^2 * R）。
    if parsed_after.kind == "RESISTANCE":
        r_ohm = parsed_after.base_value
        missing: list[str] = []
        if rated_w is None:
            missing.append("rated_power_w")
        if op_v is None and op_i is None:
            missing.append("operating_voltage_or_current")
        if missing:
            return ElectricalMarginCheck(
                component_unique_id=component.unique_id,
                designator=component.designator,
                before_value=before_value,
                after_value=after_value,
                status=MarginStatus.UNKNOWN,
                value_change_ratio=ratio,
                computed_power_w=None,
                power_utilization=None,
                voltage_utilization=None,
                missing_parameters=tuple(missing),
                summary=(
                    f"{component.designator} ({before_value} -> {after_value}) 缺少 {', '.join(missing)}，"
                    "电气功耗裕量标记 UNKNOWN（禁止猜测）"
                ),
            )

        assert rated_w is not None
        if r_ohm == 0.0 and op_v is not None and op_i is None:
            return ElectricalMarginCheck(
                component_unique_id=component.unique_id,
                designator=component.designator,
                before_value=before_value,
                after_value=after_value,
                status=MarginStatus.FAIL,
                value_change_ratio=ratio,
                computed_power_w=None,
                power_utilization=None,
                voltage_utilization=None,
                missing_parameters=(),
                summary=f"{component.designator} 施加电压 {op_v}V 时改为 0R 存在短路过流风险",
            )

        power_candidates: list[float] = []
        if op_v is not None and r_ohm > 0:
            power_candidates.append((op_v * op_v) / r_ohm)
        if op_i is not None:
            power_candidates.append((op_i * op_i) * r_ohm)
        computed_w = round(max(power_candidates), 6)
        util = round(computed_w / rated_w, 4)

        if util > 1.0:
            status = MarginStatus.FAIL
            msg = f"{component.designator} 计算功耗 {computed_w:.4f}W 超出额定 {rated_w:.4f}W (利用率 {util:.0%})"
        elif util > cond.min_power_derating_ratio:
            status = MarginStatus.WARN
            msg = (
                f"{component.designator} 计算功耗 {computed_w:.4f}W 占额定 {rated_w:.4f}W 的 {util:.0%}，"
                f"高于降额阈值 {cond.min_power_derating_ratio:.0%}"
            )
        else:
            status = MarginStatus.PASS
            msg = f"{component.designator} 功耗裕量通过 ({computed_w:.4f}W / {rated_w:.4f}W = {util:.0%})"

        return ElectricalMarginCheck(
            component_unique_id=component.unique_id,
            designator=component.designator,
            before_value=before_value,
            after_value=after_value,
            status=status,
            value_change_ratio=ratio,
            computed_power_w=computed_w,
            power_utilization=util,
            voltage_utilization=None,
            missing_parameters=(),
            summary=msg,
        )

    # 2. 电容耐压安全裕量计算。
    if parsed_after.kind == "CAPACITANCE":
        missing = []
        if rated_v is None:
            missing.append("rated_voltage_v")
        if op_v is None:
            missing.append("operating_voltage_v")
        if missing:
            return ElectricalMarginCheck(
                component_unique_id=component.unique_id,
                designator=component.designator,
                before_value=before_value,
                after_value=after_value,
                status=MarginStatus.UNKNOWN,
                value_change_ratio=ratio,
                computed_power_w=None,
                power_utilization=None,
                voltage_utilization=None,
                missing_parameters=tuple(missing),
                summary=(
                    f"{component.designator} ({before_value} -> {after_value}) 缺少 {', '.join(missing)}，"
                    "电容耐压裕量标记 UNKNOWN（禁止猜测）"
                ),
            )
        assert rated_v is not None and op_v is not None
        v_util = round(op_v / rated_v, 4)
        if v_util > 1.0:
            status = MarginStatus.FAIL
            msg = f"{component.designator} 工作电压 {op_v}V 超出额定耐压 {rated_v}V"
        elif v_util > cond.min_voltage_derating_ratio:
            status = MarginStatus.WARN
            msg = (
                f"{component.designator} 耐压利用率 {v_util:.0%} 高于降额阈值 "
                f"{cond.min_voltage_derating_ratio:.0%}"
            )
        else:
            status = MarginStatus.PASS
            msg = f"{component.designator} 耐压裕量通过 ({op_v}V / {rated_v}V = {v_util:.0%})"
        return ElectricalMarginCheck(
            component_unique_id=component.unique_id,
            designator=component.designator,
            before_value=before_value,
            after_value=after_value,
            status=status,
            value_change_ratio=ratio,
            computed_power_w=None,
            power_utilization=None,
            voltage_utilization=v_util,
            missing_parameters=(),
            summary=msg,
        )

    # 3. 电感等其他器件需要额定饱和电流等数据手册参数，当前缺参数严格标记 UNKNOWN。
    return ElectricalMarginCheck(
        component_unique_id=component.unique_id,
        designator=component.designator,
        before_value=before_value,
        after_value=after_value,
        status=MarginStatus.UNKNOWN,
        value_change_ratio=ratio,
        computed_power_w=None,
        power_utilization=None,
        voltage_utilization=None,
        missing_parameters=("datasheet_saturation_and_rms_current",),
        summary=f"{component.designator} 缺少数据手册额定电流参数，电气安全裕量标记 UNKNOWN",
    )
