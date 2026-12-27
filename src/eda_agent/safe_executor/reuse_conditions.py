"""按独立记录的工况筛查复用冲突，不把检索词、拓扑或历史备注当成额定证明。"""

from __future__ import annotations

import math
import re

from .local_skill import Row

_TARGETS = {
    "voltage_max_v": ("最高电压", "V"),
    "current_peak_a": ("峰值/堵转电流", "A"),
}
_SEPARATOR = re.compile(r"(?<!\s)\s*[,，、;；/]\s*|(?<=[VvAa])\s+")
# 英文 max 与数值须有分隔符，以免把 MAX 开头、A 结尾的料号识别成电流。
_UPPER = r"max(?=[\s:：=])|上限|最大|不超过|≤|<="
_NUMBER = r"[0-9]+(?:\.[0-9]+)?"
_LIMIT = re.compile(
    rf"(?:(?:{_UPPER}|最高电压|电压上限|最大电压)\s*(?:[:：=]\s*)?)?(?P<V>{_NUMBER})\s*V"
    rf"|(?:(?:{_UPPER}|峰值电流|电流上限|最大电流)\s*(?:[:：=]\s*)?)?(?P<A>{_NUMBER})\s*A",
    re.IGNORECASE,
)


def _recorded_limits(conditions: list[str]) -> dict[str, set[float]]:
    """只认整条均为独立工况的记录，如「5V / 1A」。不截取型号、量程端点或某一路。"""
    limits: dict[str, set[float]] = {"V": set(), "A": set()}
    for condition in conditions:
        readings: list[tuple[str, float]] = []
        for token in _SEPARATOR.split(condition.strip()):
            match = _LIMIT.fullmatch(token)
            if not match or not match.lastgroup:
                break
            unit = match.lastgroup
            value = float(match[unit])
            if not math.isfinite(value) or value <= 0:
                break
            readings.append((unit, value))
        else:
            for unit, value in readings:
                limits[unit].add(value)
    return limits


def evaluate_conditions(
    candidate_text: str,
    recorded_conditions: list[str],
    required: Row | None,
    *,
    has_topology_proof: bool,
) -> tuple[str, list[str], list[str]]:
    """检索文本可能含网名及料号，仅从独立工况记录判断冲突。"""
    if required is None or required == {}:
        if has_topology_proof:
            return (
                "PARTIAL_ADJUST",
                ["缺少本次目标工况输入，须核对原厂手册与实际供电/负载后再确认复用"],
                ["未提供本次工况上限"],
            )
        return "REFERENCE_ONLY", ["缺少逐脚拓扑与工况核验，仅作参考"], ["未提供本次工况"]

    reasons: list[str] = []
    gaps: list[str] = []
    limits = _recorded_limits(recorded_conditions)
    incompatible = False
    if _TARGETS.keys().isdisjoint(required):
        gaps.append("未提供可核对的目标最高电压或峰值电流")
    for key, (label, unit) in _TARGETS.items():
        if key not in required:
            continue
        target = required[key]
        if (
            isinstance(target, bool)
            or not isinstance(target, (float, int))
            or target <= 0
            or (isinstance(target, float) and not math.isfinite(target))
        ):
            gaps.append(f"目标{label}须为有限正数（{unit}）")
            continue
        values = limits[unit]
        if not values:
            gaps.append(f"历史记录缺少可独立比较的{label}，须核对 {target} {unit} 对应的端口及上限")
            continue
        if len(values) != 1:
            gaps.append(f"历史记录有多个{label}值，须核对 {target} {unit} 对应的端口及上限")
            continue
        (value,) = values
        if target > value:
            incompatible = True
            reasons.append(f"目标{label} {target} {unit} 超出历史记录 {value:g} {unit}")
        else:
            reasons.append(f"目标{label} {target} {unit} 未超出历史记录 {value:g} {unit}")

    needs_adjust = required.get("require_recalculation") is True
    if needs_adjust:
        reasons.append("需按本次工况重算外围参数")
    if incompatible:
        return "INCOMPATIBLE", reasons, gaps
    if not has_topology_proof:
        return "REFERENCE_ONLY", reasons + ["缺少逐脚拓扑证明，仅作参考"], gaps
    if gaps:
        return "INSUFFICIENT_EVIDENCE", reasons, gaps
    gaps.append("历史工况与逐脚拓扑无法证明额定能力，须按原厂手册核对实际供电、负载及散热")
    return "PARTIAL_ADJUST" if needs_adjust else "INSUFFICIENT_EVIDENCE", reasons, gaps
