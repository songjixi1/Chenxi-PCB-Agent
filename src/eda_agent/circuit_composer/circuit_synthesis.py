"""T2 通用缺失电路自主设计：参数计算、最坏工况核验、子电路蓝图与图板回读核查。

零型号/阻值硬编码：
- 按实际输入电压范围、ADC 参考电压、允许输入上限、容差、静态功耗、源阻抗与采样时间计算；
- 缺少数据手册参数或额定值时明确标 UNKNOWN 与缺失项，严禁猜测；
- 通用支持任意双端无源件、多引脚器件与外部端口，核查重号、漏接、同名异义与意外合网；
- 独立区分“原理图漏接/误接”“图板未同步”与“PCB 尚未布线（正常未连铜）”。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from contracts import ComponentEntity
from eda_agent.eco_planner.electrical import (
    ComponentOperatingCondition,
    evaluate_electrical_margin,
    parse_engineering_value,
)

Row = dict[str, Any]

# 标准 IEC 60063 E24 / E96 阻值基准系数（不含固定答案，纯标准系列表）。
_E24_MANTISSAS: tuple[float, ...] = (
    1.0,
    1.1,
    1.2,
    1.3,
    1.5,
    1.6,
    1.8,
    2.0,
    2.2,
    2.4,
    2.7,
    3.0,
    3.3,
    3.6,
    3.9,
    4.3,
    4.7,
    5.1,
    5.6,
    6.2,
    6.8,
    7.5,
    8.2,
    9.1,
)
_E96_MANTISSAS: tuple[float, ...] = (
    1.00,
    1.02,
    1.05,
    1.07,
    1.10,
    1.13,
    1.15,
    1.18,
    1.21,
    1.24,
    1.27,
    1.30,
    1.33,
    1.37,
    1.40,
    1.43,
    1.47,
    1.50,
    1.54,
    1.58,
    1.62,
    1.65,
    1.69,
    1.74,
    1.78,
    1.82,
    1.87,
    1.91,
    1.96,
    2.00,
    2.05,
    2.10,
    2.15,
    2.21,
    2.26,
    2.32,
    2.37,
    2.43,
    2.49,
    2.55,
    2.61,
    2.67,
    2.74,
    2.80,
    2.87,
    2.94,
    3.01,
    3.09,
    3.16,
    3.24,
    3.32,
    3.40,
    3.48,
    3.57,
    3.65,
    3.74,
    3.83,
    3.92,
    4.02,
    4.12,
    4.22,
    4.32,
    4.42,
    4.53,
    4.64,
    4.75,
    4.87,
    4.99,
    5.11,
    5.23,
    5.36,
    5.49,
    5.62,
    5.76,
    5.90,
    6.04,
    6.19,
    6.34,
    6.49,
    6.65,
    6.81,
    6.98,
    7.15,
    7.32,
    7.50,
    7.68,
    7.87,
    8.06,
    8.25,
    8.45,
    8.66,
    8.87,
    9.09,
    9.31,
    9.53,
    9.76,
)


def format_resistance(ohm: float) -> str:
    """将欧姆值格式化为常见工程标称字符串（如 33k、10k、4.7k、100R）。"""
    if ohm >= 1e6:
        val = ohm / 1e6
        return f"{val:g}M"
    if ohm >= 1e3:
        val = ohm / 1e3
        return f"{val:g}k"
    return f"{ohm:g}R"


def _standard_resistors(series: str, min_ohm: float, max_ohm: float) -> list[float]:
    mantissas = _E96_MANTISSAS if series.upper() == "E96" else _E24_MANTISSAS
    values: list[float] = []
    for exp in range(0, 7):
        scale = 10.0**exp
        for m in mantissas:
            val = round(m * scale, 6)
            if min_ohm <= val <= max_ohm:
                values.append(val)
    return values


def _dummy_component(designator: str, value: str) -> ComponentEntity:
    return ComponentEntity(
        unique_id=f"synth-{designator}",
        designator=designator,
        value=value,
        attributes={},
    )


@dataclass(frozen=True, slots=True)
class DividerMetrics:
    r_top_ohm: float
    r_bottom_ohm: float
    ratio_nom: float
    v_adc_nom_at_vmax_v: float
    v_adc_worst_max_v: float
    v_adc_worst_min_at_vmax_v: float
    v_adc_at_vmin_v: float | None
    quiescent_current_ua_max: float
    power_top_mw_max: float
    power_bottom_mw_max: float
    source_impedance_ohm: float


def _evaluate_divider_pair(
    *,
    vin_max_v: float,
    vin_min_v: float | None,
    r_top_ohm: float,
    r_bottom_ohm: float,
    tol: float,
) -> DividerMetrics:
    total = r_top_ohm + r_bottom_ohm
    ratio_nom = r_bottom_ohm / total
    v_nom = vin_max_v * ratio_nom
    # 最坏上界：上臂取最小 (1 - tol)，下臂取最大 (1 + tol)
    r_top_min = r_top_ohm * (1.0 - tol)
    r_bot_max = r_bottom_ohm * (1.0 + tol)
    v_worst_max = vin_max_v * r_bot_max / (r_top_min + r_bot_max)
    # 最坏下界：上臂取最大 (1 + tol)，下臂取最小 (1 - tol)
    r_top_max = r_top_ohm * (1.0 + tol)
    r_bot_min = r_bottom_ohm * (1.0 - tol)
    v_worst_min = vin_max_v * r_bot_min / (r_top_max + r_bot_min)
    v_at_vmin = (vin_min_v * ratio_nom) if vin_min_v is not None else None
    # 最大静态电流与功耗均按最坏低阻 (1 - tol) 评估
    i_max_a = vin_max_v / (total * (1.0 - tol))
    v_top_max = vin_max_v * r_top_max / (r_top_max + r_bot_min)
    p_top_w = (v_top_max * v_top_max) / r_top_max
    p_bot_w = (v_worst_max * v_worst_max) / r_bot_max
    r_eq = (r_top_ohm * r_bottom_ohm) / total
    return DividerMetrics(
        r_top_ohm=r_top_ohm,
        r_bottom_ohm=r_bottom_ohm,
        ratio_nom=ratio_nom,
        v_adc_nom_at_vmax_v=v_nom,
        v_adc_worst_max_v=v_worst_max,
        v_adc_worst_min_at_vmax_v=v_worst_min,
        v_adc_at_vmin_v=v_at_vmin,
        quiescent_current_ua_max=i_max_a * 1e6,
        power_top_mw_max=p_top_w * 1e3,
        power_bottom_mw_max=p_bot_w * 1e3,
        source_impedance_ohm=r_eq,
    )


def design_voltage_divider(spec: Row) -> Row:
    """通用电阻分压与 ADC 采样前端计算及最坏工况校验（禁止硬编码固定阻值）。"""
    vin_max_v = float(spec["vin_max_v"])
    raw_vref = spec.get("adc_vref_v", spec.get("vref_v"))
    if raw_vref is None:
        raise ValueError("缺少 ADC 参考电压参数 adc_vref_v（或 vref_v）")
    adc_vref_v = float(raw_vref)
    raw_v_max = spec.get("adc_max_input_v")
    if raw_v_max is None:
        raw_v_max = spec.get("v_adc_max_v")
    adc_max_input_v = float(raw_v_max) if raw_v_max is not None else adc_vref_v
    if vin_max_v <= 0 or adc_vref_v <= 0 or adc_max_input_v <= 0:
        raise ValueError("输入电压、ADC 参考电压和最大允许输入电压必须为正数")

    vin_min_v = float(spec["vin_min_v"]) if spec.get("vin_min_v") is not None else None
    vin_nom_v = float(spec["vin_nom_v"]) if spec.get("vin_nom_v") is not None else None
    raw_tol = spec.get("resistor_tolerance_pct")
    if raw_tol is None:
        raw_tol = spec.get("tolerance_pct")
    tol_pct = float(raw_tol) if raw_tol is not None else 1.0
    if not (0.0 <= tol_pct < 25.0):
        raise ValueError("电阻容差百分比超出合理范围 [0, 25)")
    tol = tol_pct / 100.0
    series = str(spec.get("resistor_series") or "E24").upper()
    if series not in ("E24", "E96"):
        raise ValueError("仅支持标准 E24 或 E96 电阻系列")

    target_headroom_ratio = float(spec.get("target_headroom_ratio", 0.90))
    if not (0.3 <= target_headroom_ratio <= 0.99):
        raise ValueError("目标满量程利用系数须在 [0.3, 0.99] 范围内")
    v_limit_v = min(adc_vref_v, adc_max_input_v)
    v_target_v = v_limit_v * target_headroom_ratio

    max_iq_ua = (
        float(spec["max_quiescent_current_ua"])
        if spec.get("max_quiescent_current_ua") is not None
        else None
    )
    max_req_ohm = (
        float(spec["max_source_impedance_ohm"])
        if spec.get("max_source_impedance_ohm") is not None
        else None
    )
    rated_power_w = (
        float(spec["rated_power_w"])
        if spec.get("rated_power_w") is not None
        else (
            float(spec["r_package_power_mw"]) / 1000.0
            if spec.get("r_package_power_mw") is not None
            else None
        )
    )
    raw_csh = spec.get("adc_sample_cap_pf", spec.get("adc_csh_pf"))
    sample_cap_pf = float(raw_csh) if raw_csh is not None else None
    raw_rin = spec.get("adc_switch_ohm")
    if raw_rin is None:
        raw_rin = spec.get("adc_rin_ohm")
    sample_switch_ohm = float(raw_rin) if raw_rin is not None else 0.0
    raw_bits = spec.get("adc_resolution_bits", spec.get("adc_bits"))
    adc_bits = int(raw_bits) if raw_bits is not None else None
    sample_time_ns = (
        float(spec["sample_time_ns"]) if spec.get("sample_time_ns") is not None else None
    )
    filter_cap_str = str(spec.get("filter_cap_value") or "").strip()
    filter_cap_rated_v = (
        float(spec["filter_cap_rated_v"]) if spec.get("filter_cap_rated_v") is not None else None
    )

    explicit_top = spec.get("r_top_ohm")
    explicit_bot = spec.get("r_bottom_ohm")
    selected: DividerMetrics | None = None
    candidates_checked = 0

    if explicit_top is not None or explicit_bot is not None:
        if explicit_top is None or explicit_bot is None:
            raise ValueError("显式指定分压电阻时须同时给出 r_top_ohm 和 r_bottom_ohm")
        rt, rb = float(explicit_top), float(explicit_bot)
        if rt <= 0 or rb <= 0:
            raise ValueError("电阻阻值必须为正数")
        selected = _evaluate_divider_pair(
            vin_max_v=vin_max_v,
            vin_min_v=vin_min_v,
            r_top_ohm=rt,
            r_bottom_ohm=rb,
            tol=tol,
        )
        candidates_checked = 1
    else:
        r_min = float(spec.get("min_resistor_ohm", 1_000.0))
        r_max = float(spec.get("max_resistor_ohm", 1_000_000.0))
        pool = _standard_resistors(series, r_min, r_max)
        best_score: tuple[float, float, float] | None = None
        for rb in pool:
            for rt in pool:
                candidates_checked += 1
                m = _evaluate_divider_pair(
                    vin_max_v=vin_max_v,
                    vin_min_v=vin_min_v,
                    r_top_ohm=rt,
                    r_bottom_ohm=rb,
                    tol=tol,
                )
                if m.v_adc_worst_max_v > v_limit_v:
                    continue
                if max_iq_ua is not None and m.quiescent_current_ua_max > max_iq_ua:
                    continue
                if max_req_ohm is not None and m.source_impedance_ohm > max_req_ohm:
                    continue
                # 目标：在满足上限、静态电流与源阻抗硬约束下，贴近目标动态范围并兼顾低源阻与低功耗
                v_err = abs(m.v_adc_nom_at_vmax_v - v_target_v) / v_limit_v
                imp_term = m.source_impedance_ohm / (max_req_ohm or 10_000.0)
                iq_term = m.quiescent_current_ua_max / (max_iq_ua or 500.0)
                score = (v_err, 0.25 * imp_term + 0.25 * iq_term, rt + rb)
                if best_score is None or score < best_score:
                    best_score = score
                    selected = m

    if selected is None:
        return dict(
            ok=False,
            passed=False,
            formula="Vadc = Vin * R_bottom / (R_top + R_bottom)",
            candidates_checked=candidates_checked,
            blockers=[
                "在给定电压上限、容差、最大静态电流与最大等效源阻抗下未找到满足全部硬约束的标准阻值组合，"
                "请考虑提高允许静态电流、加采样保持电容/运放缓冲或放宽电阻系列至 E96"
            ],
            unknowns=[],
        )

    blockers: list[str] = []
    warnings: list[str] = []
    unknowns: list[str] = []

    if selected.v_adc_worst_max_v > v_limit_v:
        blockers.append(
            f"最坏上界 Vadc_max={selected.v_adc_worst_max_v:.4f} V 超出允许输入上限 {v_limit_v:.4f} V"
        )
    elif selected.v_adc_worst_max_v > v_limit_v * 0.98:
        warnings.append(
            f"最坏上界 Vadc_max={selected.v_adc_worst_max_v:.4f} V 紧贴上限 {v_limit_v:.4f} V，几乎无参考电压误差余量"
        )

    if max_iq_ua is not None and selected.quiescent_current_ua_max > max_iq_ua:
        blockers.append(
            f"最大静态电流 {selected.quiescent_current_ua_max:.2f} uA 超出预算 {max_iq_ua:.2f} uA"
        )
    if max_req_ohm is not None and selected.source_impedance_ohm > max_req_ohm:
        blockers.append(
            f"等效源阻抗 {selected.source_impedance_ohm:.1f} Ohm 超出 ADC 要求 {max_req_ohm:.1f} Ohm"
        )

    # 复用 eco_planner/electrical.py 核对上下臂电阻功率裕量（缺额定功率严标 UNKNOWN）。
    top_val_str = format_resistance(selected.r_top_ohm)
    bot_val_str = format_resistance(selected.r_bottom_ohm)
    v_top_drop = vin_max_v - selected.v_adc_worst_min_at_vmax_v
    top_margin = evaluate_electrical_margin(
        _dummy_component(str(spec.get("r_top_designator") or "R_TOP"), top_val_str),
        before_value=top_val_str,
        after_value=top_val_str,
        condition=ComponentOperatingCondition(
            operating_voltage_v=v_top_drop,
            rated_power_w=rated_power_w,
        ),
    )
    bot_margin = evaluate_electrical_margin(
        _dummy_component(str(spec.get("r_bottom_designator") or "R_BOT"), bot_val_str),
        before_value=bot_val_str,
        after_value=bot_val_str,
        condition=ComponentOperatingCondition(
            operating_voltage_v=selected.v_adc_worst_max_v,
            rated_power_w=rated_power_w,
        ),
    )
    for m_check in (top_margin, bot_margin):
        if m_check.status.value == "FAIL":
            blockers.append(m_check.summary)
        elif m_check.status.value == "WARN":
            warnings.append(m_check.summary)
        elif m_check.status.value == "UNKNOWN":
            unknowns.append(m_check.summary)

    # 采样时间与等效 RC 建立核验
    sampling_check: Row = dict(status="UNKNOWN")
    if sample_cap_pf is not None and adc_bits is not None:
        r_total_sample = selected.source_impedance_ohm + sample_switch_ohm
        tau_ns = r_total_sample * (sample_cap_pf * 1e-12) * 1e9
        # 1/2 LSB 建立时间：t_settle = (N + 1) * ln(2) * tau
        req_settle_ns = (adc_bits + 1) * math.log(2.0) * tau_ns
        sampling_check = dict(
            status="CALCULATED",
            adc_sample_cap_pf=sample_cap_pf,
            adc_switch_ohm=sample_switch_ohm,
            adc_resolution_bits=adc_bits,
            tau_ns=round(tau_ns, 3),
            required_half_lsb_settling_ns=round(req_settle_ns, 3),
            configured_sample_time_ns=sample_time_ns,
        )
        if sample_time_ns is not None:
            if sample_time_ns < req_settle_ns:
                sampling_check["status"] = "FAIL"
                blockers.append(
                    f"ADC 采样时间 {sample_time_ns:.1f} ns 小于 0.5 LSB 建立时间 {req_settle_ns:.1f} ns"
                )
            else:
                sampling_check["status"] = "PASS"
                sampling_check["margin_ratio"] = round(sample_time_ns / req_settle_ns, 3)
        else:
            unknowns.append(
                "未提供实际配置的 ADC 采样时间 sample_time_ns，请确认软件配置大于所需建立时间"
            )
    else:
        missing_adc = []
        if sample_cap_pf is None:
            missing_adc.append("adc_sample_cap_pf")
        if adc_bits is None:
            missing_adc.append("adc_resolution_bits")
        sampling_check = dict(
            status="UNKNOWN",
            missing_parameters=missing_adc,
            note="缺少原厂 ADC 采样保持电容或分辨率参数，未能验证单次采样建立时间",
        )
        unknowns.append(f"缺少 ADC 采样参数 ({', '.join(missing_adc)})，采样时间核验标 UNKNOWN")

    # 可选滤波/储能电容核验
    filter_cap_check: Row | None = None
    if filter_cap_str:
        parsed_c = parse_engineering_value(filter_cap_str)
        if parsed_c.kind != "CAPACITANCE" or not parsed_c.base_value:
            raise ValueError(f"滤波电容标称值无效：{filter_cap_str}")
        fc_hz = 1.0 / (2.0 * math.pi * selected.source_impedance_ohm * parsed_c.base_value)
        cap_margin = evaluate_electrical_margin(
            _dummy_component(str(spec.get("filter_cap_designator") or "C_FILT"), filter_cap_str),
            before_value=filter_cap_str,
            after_value=filter_cap_str,
            condition=ComponentOperatingCondition(
                operating_voltage_v=selected.v_adc_worst_max_v,
                rated_voltage_v=filter_cap_rated_v,
            ),
        )
        if cap_margin.status.value == "FAIL":
            blockers.append(cap_margin.summary)
        elif cap_margin.status.value == "WARN":
            warnings.append(cap_margin.summary)
        elif cap_margin.status.value == "UNKNOWN":
            unknowns.append(cap_margin.summary)
        filter_cap_check = dict(
            value=filter_cap_str,
            capacitance_f=parsed_c.base_value,
            cutoff_hz=round(fc_hz, 3),
            voltage_margin_status=cap_margin.status.value,
            voltage_margin_summary=cap_margin.summary,
        )

    return dict(
        ok=True,
        passed=not blockers,
        formula="Vadc = Vin * R_bottom / (R_top + R_bottom)",
        worst_case_upper_formula="Vadc_max = Vin_max * (R_bottom*(1+tol)) / (R_top*(1-tol) + R_bottom*(1+tol))",
        inputs=dict(
            vin_max_v=vin_max_v,
            vin_nom_v=vin_nom_v,
            vin_min_v=vin_min_v,
            adc_vref_v=adc_vref_v,
            adc_max_input_v=adc_max_input_v,
            resistor_tolerance_pct=tol_pct,
            resistor_series=series,
            max_quiescent_current_ua=max_iq_ua,
            max_source_impedance_ohm=max_req_ohm,
            rated_power_w=rated_power_w,
            datasheet_source=spec.get("datasheet_source") or "待补充原厂手册出处与页码",
        ),
        selection=dict(
            r_top_ohm=selected.r_top_ohm,
            r_top_value=top_val_str,
            r_bottom_ohm=selected.r_bottom_ohm,
            r_bottom_value=bot_val_str,
            ratio_nominal=round(selected.ratio_nom, 6),
        ),
        results=dict(
            v_adc_nominal_at_vmax_v=round(selected.v_adc_nom_at_vmax_v, 4),
            v_adc_worst_max_v=round(selected.v_adc_worst_max_v, 4),
            v_adc_worst_min_at_vmax_v=round(selected.v_adc_worst_min_at_vmax_v, 4),
            v_adc_at_vmin_v=round(selected.v_adc_at_vmin_v, 4)
            if selected.v_adc_at_vmin_v is not None
            else None,
            headroom_below_limit_v=round(v_limit_v - selected.v_adc_worst_max_v, 4),
            quiescent_current_ua_max=round(selected.quiescent_current_ua_max, 3),
            power_top_mw_max=round(selected.power_top_mw_max, 4),
            power_bottom_mw_max=round(selected.power_bottom_mw_max, 4),
            source_impedance_ohm=round(selected.source_impedance_ohm, 2),
        ),
        electrical_margins=dict(
            r_top=dict(status=top_margin.status.value, summary=top_margin.summary),
            r_bottom=dict(status=bot_margin.status.value, summary=bot_margin.summary),
        ),
        sampling_check=sampling_check,
        filter_cap_check=filter_cap_check,
        candidates_checked=candidates_checked,
        blockers=blockers,
        warnings=warnings,
        unknowns=unknowns,
    )


def allowed_host_names(spec: Row) -> set[str]:
    """仅接受显式网名数组，避免把字符串逐字符解释为授权。"""
    allowed = spec.get("allowed_host_nets", [])
    if not isinstance(allowed, list) or any(
        not isinstance(n, str) or not n or n != n.strip() for n in allowed
    ):
        raise ValueError("allowed_host_nets 须为非空网名组成的数组")
    return set(allowed)


def build_subcircuit_blueprint(
    spec: Row,
    *,
    host_components: dict[str, Row] | None = None,
    host_nets: dict[str, list[str]] | None = None,
    origin_x: float | None = None,
    origin_y: float | None = None,
) -> Row:
    """构建通用新建子电路的原理图落图与接网蓝图，执行重号、漏接、同名异义与接口冲突预检。"""
    name = str(spec.get("name") or "新增子电路").strip()
    raw_parts = spec.get("components")
    if not isinstance(raw_parts, list) or not raw_parts:
        raise ValueError("子电路蓝图须提供非空 components 列表")

    host_comp_map = host_components or {}
    host_names = set(host_nets or {})
    host_pins: dict[tuple[str, str], str] = {}
    for des, host_part in host_comp_map.items():
        for pin, existing in (host_part.get("pin_nets") or {}).items():
            host_pins[des, str(pin)] = str(existing or "")
            if existing:
                host_names.add(str(existing))
    for host_net, endpoints in (host_nets or {}).items():
        for endpoint in endpoints:
            ref, _, number = endpoint.rpartition(".")
            if ref and number and host_pins.setdefault((ref, number), host_net) != host_net:
                raise ValueError(f"宿主引脚 {endpoint} 的网络基线冲突")
    host_keys = {n.casefold() for n in host_names}
    host_refs = host_comp_map.keys() | {ref for ref, _ in host_pins}
    if len(host_keys) != len(host_names):
        raise ValueError("宿主存在仅大小写不同的网络，不能确定对应关系")
    allowed = allowed_host_names(spec)
    allowed_shared_nets = {n.casefold() for n in allowed}
    private_nets = {str(n).casefold() for n in (spec.get("private_nets") or [])}
    external_ports = set(str(n) for n in (spec.get("external_ports") or []))

    designator_conflicts: list[str] = []
    net_conflicts: list[str] = []
    wiring_issues: list[str] = []
    missing_materials: list[str] = []
    # 仅填补缺省坐标，不能把已有绝对坐标或平移过的历史图页再次偏移。
    ox = float(spec.get("origin_x", 200 if origin_x is None else origin_x))
    oy = float(spec.get("origin_y", 200 if origin_y is None else origin_y))
    seen_designators: set[str] = set()
    normalized_parts: list[Row] = []
    expected_pin_nets: dict[str, dict[str, str]] = {}
    net_endpoints: dict[str, list[str]] = {}
    reuse_owners: dict[str, set[str]] = {}
    isolated: set[str] = set()

    for idx, part in enumerate(raw_parts):
        if not isinstance(part, dict):
            raise ValueError("components 每项须为对象")
        des = str(part.get("designator") or "").strip()
        if not des:
            raise ValueError(f"第 {idx + 1} 个器件缺少位号 designator")
        if des.casefold() in seen_designators:
            designator_conflicts.append(f"蓝图内部重复位号：{des}")
        seen_designators.add(des.casefold())
        if des in host_refs:
            designator_conflicts.append(f"位号 {des} 与现有宿主工程器件重号")

        pins = part.get("pins")
        if not isinstance(pins, dict) or not pins:
            wiring_issues.append(f"器件 {des} 缺少引脚网络定义 pins")
            pins = {}
        clean_pins: dict[str, str] = {}
        reuse_run = part.get("reuse_run")
        shared_ports = {n.casefold() for n in part.get("shared_ports", [])}
        for pnum, pnet in pins.items():
            net_str = str(pnet or "").strip()
            pnum_str = str(pnum).strip()
            if not net_str:
                wiring_issues.append(f"器件 {des}.{pnum_str} 未指定目标网络（漏接）")
                continue
            clean_pins[pnum_str] = net_str
            net_endpoints.setdefault(net_str, []).append(f"{des}.{pnum_str}")
            if reuse_run:
                net_key = net_str.casefold()
                reuse_owners.setdefault(net_key, set()).add(reuse_run)
                if net_key not in shared_ports:
                    isolated.add(net_key)

        expected_pin_nets[des] = clean_pins
        supplier = str(part.get("supplier_part") or "").strip()
        mpn = str(part.get("mpn") or "").strip()
        library = str(part.get("library_uuid") or "").strip()
        device = str(part.get("device_name") or "").strip()
        if not (supplier or mpn or (library and device)):
            missing_materials.append(des)
            wiring_issues.append(
                f"器件 {des} 缺少物料，须提供 supplier_part、mpn 或完整的 library_uuid 和 device_name"
            )
        x = float(part.get("x_10mil", ox + idx * 160))
        y = float(part.get("y_10mil", oy))
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError(f"器件 {des} 原理图坐标无效")
        normalized_parts.append(
            dict(
                designator=des,
                value=str(part.get("value") or ""),
                mpn=mpn,
                supplier_part=supplier,
                package=str(part.get("package") or ""),
                device_uuid=str(part.get("device_uuid") or ""),
                library_uuid=library,
                device_name=device,
                role=str(part.get("role") or ""),
                x_10mil=x,
                y_10mil=y,
                rotation=int(part.get("rotation", 0)),
                mirror=bool(part.get("mirror", False)),
                pins=clean_pins,
            )
        )

    # 多条复用记录合成时，某一路的显式授权不能代替其余各路授权。
    for net_key in sorted(isolated):
        if len(reuse_owners[net_key]) > 1:
            net_conflicts.append(f"不同复用记录的网络 {net_key} 未逐路声明共享")

    # 校验宿主端连接目标（如主控 ADC 引脚、电池电源端、地）
    host_targets: list[Row] = []
    for raw_link in spec.get("host_pin_links") or []:
        if not isinstance(raw_link, dict):
            continue
        h_des = str(raw_link.get("designator") or "").strip()
        h_pin = str(raw_link.get("pin") or "").strip()
        h_net = str(raw_link.get("net") or "").strip()
        if not (h_des and h_pin and h_net):
            wiring_issues.append(f"宿主引脚连接声明不完整：{raw_link}")
            continue
        if h_des in {p["designator"] for p in normalized_parts}:
            wiring_issues.append(f"宿主位号 {h_des} 不能与新增器件重名")
            continue
        if h_pin in expected_pin_nets.setdefault(h_des, {}):
            wiring_issues.append(f"重复指定宿主引脚 {h_des}.{h_pin}")
            continue
        expected_pin_nets[h_des][h_pin] = h_net
        net_endpoints.setdefault(h_net, []).append(f"{h_des}.{h_pin}")
        if host_comp_map:
            comp = host_comp_map.get(h_des)
            if comp is None:
                wiring_issues.append(f"宿主器件 {h_des} 在当前工程中不存在")
            else:
                comp_pins = comp.get("pin_nets") or {}
                if comp_pins and h_pin not in comp_pins:
                    wiring_issues.append(f"宿主器件 {h_des} 不存在引脚 {h_pin}")
        current = host_pins.get((h_des, h_pin))
        if current and current.casefold() != h_net.casefold():
            net_conflicts.append(
                f"宿主引脚 {h_des}.{h_pin} 当前已接网络 {current}，与目标网络 {h_net} 冲突"
            )
        page_hint = {k: str(raw_link[k]) for k in ("page_uuid", "page_name") if raw_link.get(k)}
        host_targets.append(dict(designator=h_des, pin=h_pin, net=h_net, **page_hint))

    # 宿主基线只参与重开核验，不计入新增端点或待绘制的引脚。
    for (des, pin), existing in host_pins.items():
        expected_pin_nets.setdefault(des, {}).setdefault(pin, existing)

    wire_names = {
        str(w.get("net") or "").strip()
        for w in spec.get("preserved_wires") or []
        if isinstance(w, dict)
    }
    for net in sorted(net_endpoints.keys() | (wire_names - {""})):
        key = net.casefold()
        if key not in host_keys:
            continue
        if key in private_nets:
            net_conflicts.append(f"私有网络 {net} 与宿主已有网络同名，存在意外合网风险")
        elif key not in allowed_shared_nets:
            net_conflicts.append(
                f"新建网络 {net} 与宿主已有网络同名但未在 allowed_host_nets 中声明共享（同名异义/意外合网风险）"
            )
    for net, endpoints in sorted(net_endpoints.items()):
        if (
            len(endpoints) < 2
            and net.casefold() not in allowed_shared_nets
            and net not in external_ports
        ):
            wiring_issues.append(f"网络 {net} 仅有一个端点 {endpoints}，可能存在漏接")

    # 检查同蓝图内任意两颗器件是否坐标完全重合/过近（防止引脚导线在嘉立创中物理叠加串网）
    for i, a in enumerate(normalized_parts):
        for b in normalized_parts[i + 1 :]:
            if math.hypot(a["x_10mil"] - b["x_10mil"], a["y_10mil"] - b["y_10mil"]) < 20.0:
                wiring_issues.append(
                    f"器件 {a['designator']} 与 {b['designator']} 原理图坐标重合或过近"
                    f"（({a['x_10mil']},{a['y_10mil']}) vs ({b['x_10mil']},{b['y_10mil']})），"
                    "可能导致引脚引线物理叠接串网，请拉开至少 60 (10mil)"
                )

    raw_preserved_wires: list[Row] = []
    for w in spec.get("preserved_wires") or []:
        if not isinstance(w, dict) or not isinstance(w.get("line"), list):
            wiring_issues.append("历史导线缺少坐标")
            continue
        net = str(w.get("net") or "").strip()
        line = [float(v) for v in w["line"]]
        if len(line) < 4 or len(line) % 2 or not all(map(math.isfinite, line)):
            wiring_issues.append("历史导线坐标无效")
            continue
        for start in range(0, len(line) - 2, 2):
            raw_preserved_wires.append(
                dict(line=line[start : start + 4], net=net, channel=str(w.get("channel") or ""))
            )
    blockers = designator_conflicts + net_conflicts + wiring_issues
    return dict(
        # 仅缺料的预览仍可供个人收藏，落图始终要求 validated。
        ok=not net_conflicts,
        validated=not blockers,
        name=name,
        components=normalized_parts,
        preserved_wires=raw_preserved_wires,
        host_pin_links=host_targets,
        allowed_host_nets=sorted(allowed),
        private_nets=sorted(spec.get("private_nets") or []),
        external_ports=sorted(external_ports),
        expected_pin_nets=expected_pin_nets,
        expected_net_endpoints=net_endpoints,
        designator_conflicts=designator_conflicts,
        net_conflicts=net_conflicts,
        wiring_issues=wiring_issues,
        missing_material_bindings=missing_materials,
        blockers=blockers,
    )


def verify_synthesized_readback(
    expected_pin_nets: dict[str, dict[str, str]],
    *,
    actual_schematic_pins: dict[tuple[str, str], dict[str, Any]],
    actual_pcb_pins: dict[tuple[str, str], str] | None = None,
    pcb_unrouted_nets: list[str] | None = None,
) -> Row:
    """独立核对原理图落图接网与同步后 PCB 焊盘网络，严格区分原理图漏接与 PCB 未布线。"""
    schematic_missing: list[Row] = []
    schematic_mismatch: list[Row] = []
    unexpected_merges: list[Row] = []
    pcb_sync_mismatch: list[Row] = []
    case_normalizations: list[Row] = []

    expected_by_net: dict[str, set[tuple[str, str]]] = {}
    actual_net_to_expected_nets: dict[str, set[str]] = {}

    for des, pins in sorted(expected_pin_nets.items()):
        for pin_num, exp_net in sorted(pins.items()):
            key = (des, str(pin_num))
            exp_cf = exp_net.casefold()
            expected_by_net.setdefault(exp_cf, set()).add(key)
            sch_info = actual_schematic_pins.get(key)
            if not sch_info or (exp_net and not sch_info.get("touched")):
                schematic_missing.append(
                    dict(
                        designator=des,
                        pin=str(pin_num),
                        expected_net=exp_net,
                        issue="SCHEMATIC_UNCONNECTED",
                    )
                )
            elif not exp_net:
                if sch_info.get("touched") or sch_info.get("nets"):
                    schematic_mismatch.append(
                        dict(
                            designator=des,
                            pin=str(pin_num),
                            expected_net="",
                            issue="UNEXPECTED_CONNECTION",
                        )
                    )
            else:
                actual_nets = [str(n) for n in (sch_info.get("nets") or []) if str(n)]
                actual_cfs = {n.casefold() for n in actual_nets}
                if actual_cfs != {exp_cf}:
                    schematic_mismatch.append(
                        dict(
                            designator=des,
                            pin=str(pin_num),
                            expected_net=exp_net,
                            actual_nets=actual_nets,
                            issue="SCHEMATIC_NET_MISMATCH",
                        )
                    )
                elif exp_net not in actual_nets:
                    case_normalizations.append(
                        dict(
                            designator=des,
                            pin=str(pin_num),
                            expected_net=exp_net,
                            actual_nets=actual_nets,
                            scope="schematic",
                        )
                    )
                for anet in actual_nets:
                    actual_net_to_expected_nets.setdefault(anet.casefold(), set()).add(exp_cf)

            if actual_pcb_pins is not None:
                pcb_net = actual_pcb_pins.get(key)
                if pcb_net is None:
                    pcb_sync_mismatch.append(
                        dict(
                            designator=des,
                            pin=str(pin_num),
                            expected_net=exp_net,
                            issue="PCB_PAD_MISSING",
                        )
                    )
                elif pcb_net.casefold() != exp_cf:
                    pcb_sync_mismatch.append(
                        dict(
                            designator=des,
                            pin=str(pin_num),
                            expected_net=exp_net,
                            actual_pcb_net=pcb_net,
                            issue="PCB_NET_MISMATCH",
                        )
                    )
                elif pcb_net != exp_net:
                    case_normalizations.append(
                        dict(
                            designator=des,
                            pin=str(pin_num),
                            expected_net=exp_net,
                            actual_pcb_net=pcb_net,
                            scope="pcb",
                        )
                    )

    # 未列入蓝图或宿主基线的端点不得接入已核验网络。
    expected_keys = {k for endpoints in expected_by_net.values() for k in endpoints}
    for key, info in actual_schematic_pins.items():
        if key not in expected_keys:
            for name in info.get("nets") or []:
                if str(name).casefold() in expected_by_net:
                    unexpected_merges.append(
                        dict(actual_net=name, endpoint=key, issue="UNEXPECTED_NET_MERGE")
                    )
    for key, name in (actual_pcb_pins or {}).items():
        if key not in expected_keys and name and name.casefold() in expected_by_net:
            pcb_sync_mismatch.append(
                dict(endpoint=key, actual_pcb_net=name, issue="UNEXPECTED_NET_MERGE")
            )

    for actual_net, exp_set in sorted(actual_net_to_expected_nets.items()):
        if len(exp_set) > 1:
            unexpected_merges.append(
                dict(
                    actual_net=actual_net,
                    merged_expected_nets=sorted(exp_set),
                    issue="UNEXPECTED_NET_MERGE",
                )
            )

    schematic_ok = not schematic_missing and not schematic_mismatch and not unexpected_merges
    pcb_sync_ok = actual_pcb_pins is not None and not pcb_sync_mismatch
    unrouted = sorted(set(pcb_unrouted_nets or []))
    return dict(
        ok=schematic_ok and (actual_pcb_pins is None or pcb_sync_ok),
        schematic_wiring_passed=schematic_ok,
        pcb_sync_passed=pcb_sync_ok if actual_pcb_pins is not None else None,
        pcb_routing_status="UNROUTED_ONLY"
        if (pcb_sync_ok and unrouted)
        else ("ROUTED_OR_EMPTY" if pcb_sync_ok else "NOT_VERIFIED"),
        pcb_unrouted_nets=unrouted,
        schematic_missing=schematic_missing,
        schematic_mismatch=schematic_mismatch,
        unexpected_merges=unexpected_merges,
        pcb_sync_mismatch=pcb_sync_mismatch,
        case_normalizations=case_normalizations,
        distinction_note="PCB 未布线（飞线/未连铜）仅表示尚未走线，与原理图漏接/图板未同步严格分开判定",
    )
