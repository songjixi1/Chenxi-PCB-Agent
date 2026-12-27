"""自然语言布局需求到确定性只读布局参数的解析。

解析器只采纳可由当前统一图或显式命令行选项 ground 的值，不调用外部模型，
不猜造器件型号、网络名或数值。无法确定的可选参数保留安全默认值，并在
``notes`` 中说明。所有输出都只是搜索参数，不产生写入授权。
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any

import contracts as c

_INTERFACE_PRIORITY = (
    "接口优先",
    "优先接口",
    "缩短接口",
    "接口网络优先",
    "接口网络不退化",
    "接口路径",
)
_PROTECT_ALL = (
    "所有网络",
    "全部网络",
    "不能牺牲",
    "不牺牲其他网络",
    "不得变差",
    "不退化",
    "不恶化",
)
_MAX_SHIFT_PATTERNS = (
    re.compile(
        r"(?:最多|最大|不超过|位移上限|最大位移|只允许移动)[^\d]{0,8}(\d+(?:\.\d+)?)\s*(?:mil|密耳)",
        re.IGNORECASE,
    ),
    re.compile(r"(\d+(?:\.\d+)?)\s*(?:mil|密耳)[^\d]{0,8}(?:以内|内|上限)", re.IGNORECASE),
)


@dataclass(frozen=True)
class LayoutRequest:
    """一次布局计划请求的确定性参数与解析说明。"""

    requirement: str
    anchor_value: str | None
    interface_weight: float
    max_shift_mil: float
    protect_all_signal_nets: bool
    notes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _anchor_values(graph: c.UnifiedCircuitGraph) -> tuple[str, ...]:
    values = {
        str(item.value).strip()
        for item in graph.components.values()
        if item.value is not None and len(str(item.value).strip()) >= 4
    }
    return tuple(sorted(values, key=lambda value: (-len(value), value)))


def parse_layout_request(
    requirement: str,
    graph: c.UnifiedCircuitGraph,
    *,
    anchor_value: str | None = None,
    interface_weight: float | None = None,
    max_shift_mil: float | None = None,
    protect_all_signal_nets: bool | None = None,
) -> LayoutRequest:
    text = requirement.strip()
    if not text:
        raise ValueError("自然语言布局需求不能为空")
    notes: list[str] = []
    values = _anchor_values(graph)
    explicit_anchor = anchor_value.strip() if anchor_value and anchor_value.strip() else None
    resolved_anchor = explicit_anchor
    if resolved_anchor is not None:
        if resolved_anchor not in {str(item.value) for item in graph.components.values()}:
            raise ValueError(f"锚点器件值不在当前统一图：{resolved_anchor}")
        notes.append(f"使用显式锚点器件值 {resolved_anchor}")
    else:
        mentioned = [value for value in values if value in text]
        if len(mentioned) == 1:
            resolved_anchor = mentioned[0]
            notes.append(f"需求文本命中唯一器件值 {resolved_anchor}，作为分组锚点")
        elif len(mentioned) > 1:
            notes.append(f"需求文本命中多个器件值 {mentioned}，未自动选择锚点")
        else:
            token_matches: set[str] = set()
            for token in set(re.findall(r"[A-Za-z][A-Za-z0-9._/-]{4,}", text)):
                probe = token.upper()
                candidates = {
                    value
                    for value in values
                    if value.upper().startswith(probe) or probe in value.upper()
                }
                if len(candidates) == 1:
                    token_matches.update(candidates)
            if len(token_matches) == 1:
                resolved_anchor = next(iter(token_matches))
                notes.append(f"需求文本的器件型号片段唯一命中 {resolved_anchor}，作为分组锚点")
            elif len(token_matches) > 1:
                notes.append(
                    f"需求文本命中多个器件型号片段 {sorted(token_matches)}，未自动选择锚点"
                )
            else:
                notes.append("需求文本未命中可核实器件值，使用默认父分区")
    resolved_weight = 1.0
    if interface_weight is not None:
        resolved_weight = float(interface_weight)
        notes.append(f"使用显式接口网络权重 {resolved_weight}")
    elif any(token in text for token in _INTERFACE_PRIORITY):
        resolved_weight = 2.0
        notes.append("需求强调接口网络，接口网络权重设为 2.0")
    else:
        notes.append("使用默认接口网络权重 1.0")
    if resolved_weight < 0:
        raise ValueError("接口网络权重不得为负")
    resolved_shift = 150.0
    if max_shift_mil is not None:
        resolved_shift = float(max_shift_mil)
        notes.append(f"使用显式最大位移 {resolved_shift:g} mil")
    else:
        for pattern in _MAX_SHIFT_PATTERNS:
            match = pattern.search(text)
            if match is not None:
                resolved_shift = float(match.group(1))
                notes.append(f"需求文本解析最大位移 {resolved_shift:g} mil")
                break
        else:
            notes.append("需求文本未解析到位移上限，使用默认 150 mil")
    if resolved_shift <= 0:
        raise ValueError("最大位移必须为正")
    resolved_protect = True
    if protect_all_signal_nets is not None:
        resolved_protect = bool(protect_all_signal_nets)
        notes.append(
            "显式保护全部可靠非公共信号网络"
            if resolved_protect
            else "显式关闭全网络保护（仅供受控实验）"
        )
    elif any(token in text for token in _PROTECT_ALL):
        resolved_protect = True
        notes.append("需求要求不得牺牲其他网络，启用全信号网络保护")
    else:
        notes.append("默认保护全部可靠非公共信号网络，避免单网局部恶化")
    notes.append("仅生成只读候选布局计划；不产生 TypedOperation、审批或真实 PCB 写入")
    return LayoutRequest(
        requirement=text,
        anchor_value=resolved_anchor,
        interface_weight=resolved_weight,
        max_shift_mil=resolved_shift,
        protect_all_signal_nets=resolved_protect,
        notes=tuple(notes),
    )
