"""通用网络电气语义分类器（严格遵守去过拟合红线：高扇出不得单独判为电源/地）。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from contracts import (
    EvidenceItem,
    EvidenceSource,
    NetClass,
    NetEntity,
    UnifiedCircuitGraph,
)

# 明确属于控制/使能/状态/反馈/通信信号的后缀（即使带电压或电源前缀，也绝不按名称误判为电源/地）。
_SIGNAL_SUFFIX_PATTERN: re.Pattern[str] = re.compile(
    r"(?:^|_)(?:EN|ENABLE|DIS|DISABLE|PG|PGOOD|GOOD|OK|FAULT|ERR|ERROR|DET|DETECT|"
    r"SENSE|SNS|MON|MONITOR|CTRL|CTL|CMD|SW|FB|SEL|RST|RESET|INT|IRQ|TX|RX|SCL|SDA|CLK|PWM|CS|SS|ALERT|STAT|STATUS)(?:$|_|\d)",
    re.I,
)

# 仅作为显式语义证据匹配的电源/地命名模式（不依赖序号，也不因高扇出推断）。
# 注意：COM 仅在精确等于 COM 或 COM_GND 时判为参考地，避免误判串口 COM_TX/COM_RX。
_GROUND_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"^(?:[ADPHESC]?GND|GNDA|GNDD|GNDP|GND_ISO|VSS|AVSS|DVSS|PVSS|EARTH|FGND|ISO_?GND|PRI_GND|SEC_GND|HOT_GND|COLD_GND|COM_GND)(?:$|[_+-]|\d)",
        re.I,
    ),
    re.compile(r"^COM$", re.I),
)
_POWER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"^(?:VCC|VDD|AVDD|DVDD|PVDD|AVCC|DVCC|VBAT|VBUS|VIN|VOUT|VSYS|VMOT|VM|VPWR|VISO|V3P3|V5P0|"
        r"ISO_?\d+(?:V\d*|\.\d+V)?|PWR_?\d+(?:V\d*|\.\d+V)?|"
        r"[+-]?\d+(?:\.\d+)?V(?:\d+)?)(?:$|[_+-])",
        re.I,
    ),
    re.compile(r"^(?:VCC|VDD|AVDD|DVDD|PVDD|AVCC|DVCC)\d+(?:V\d*)?(?:$|[_+-])", re.I),
)
_POWER_PIN_TYPES: frozenset[str] = frozenset(
    {"POWER", "POWER_IN", "POWER_OUT", "PWR", "VCC", "VDD"}
)
_GROUND_PIN_TYPES: frozenset[str] = frozenset({"GROUND", "GND", "VSS"})


@dataclass(frozen=True, slots=True)
class NetClassification:
    """单条网络的确定性语义分类结果（模块内部使用，不跨模块暴露）。"""

    net_key: str
    net_class: NetClass
    evidence: tuple[EvidenceItem, ...]
    fanout: int

    @property
    def is_power_or_ground(self) -> bool:
        return self.net_class in (NetClass.POWER, NetClass.GROUND)


def _match_any(patterns: tuple[re.Pattern[str], ...], text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if _SIGNAL_SUFFIX_PATTERN.search(stripped):
        return False
    return any(p.match(stripped) for p in patterns)


def _classify_single_net(graph: UnifiedCircuitGraph, net: NetEntity) -> NetClassification:
    evidence: list[EvidenceItem] = [
        item for item in net.net_class_evidence if item.source != EvidenceSource.HIGH_FANOUT
    ]
    fanout = len(
        {graph.pins[pkey].component_unique_id for pkey in net.pin_keys if pkey in graph.pins}
    )

    power_votes = 0
    ground_votes = 0

    # 1. 保留图中已带有效非高扇出证据的电源/地标注。
    if evidence:
        if net.net_class == NetClass.GROUND:
            ground_votes += 2
        elif net.net_class == NetClass.POWER:
            power_votes += 2

    # 2. 电源符号语义证据（来自原理图电源符号，已与物理实体分离）。
    for sym_name in net.power_symbol_names:
        if _match_any(_GROUND_PATTERNS, sym_name):
            ground_votes += 3
            evidence.append(
                EvidenceItem(
                    source=EvidenceSource.POWER_SYMBOL,
                    summary=f"连接参考地电源符号 {sym_name}",
                )
            )
        elif _match_any(_POWER_PATTERNS, sym_name) or sym_name.strip().startswith(("+", "-")):
            power_votes += 3
            evidence.append(
                EvidenceItem(
                    source=EvidenceSource.POWER_SYMBOL,
                    summary=f"连接供电电源符号 {sym_name}",
                )
            )

    # 3. 引脚电气类型证据。
    for pkey in net.pin_keys:
        pin = graph.pins.get(pkey)
        if pin is None or not pin.electrical_type:
            continue
        etype = pin.electrical_type.strip().upper()
        if etype in _GROUND_PIN_TYPES:
            ground_votes += 2
            evidence.append(
                EvidenceItem(
                    source=EvidenceSource.PIN_FUNCTION,
                    summary=f"引脚 {pin.pin_key} 电气类型为 {etype}",
                )
            )
        elif etype in _POWER_PIN_TYPES:
            # 功率输出也可能驱动局部开关节点或负载。保留脚类型，另需供电证据才判电源轨。
            if etype != "POWER_OUT":
                power_votes += 2
            evidence.append(
                EvidenceItem(
                    source=EvidenceSource.PIN_FUNCTION,
                    summary=f"引脚 {pin.pin_key} 电气类型为 {etype}",
                )
            )

    # 4. 明确网络名称语义（独立于高扇出与序号）。
    if not net.is_explicit_empty and net.net_name:
        if _match_any(_GROUND_PATTERNS, net.net_name):
            ground_votes += 2
            evidence.append(
                EvidenceItem(
                    source=EvidenceSource.NET_SEMANTIC,
                    summary=f"网络名 {net.net_name} 具备明确参考地语义",
                )
            )
        elif _match_any(_POWER_PATTERNS, net.net_name):
            power_votes += 2
            evidence.append(
                EvidenceItem(
                    source=EvidenceSource.NET_SEMANTIC,
                    summary=f"网络名 {net.net_name} 具备明确供电语义",
                )
            )

    # 高扇出仅作信息留痕，绝不增加电源或地投票。
    if ground_votes > 0 and ground_votes >= power_votes:
        return NetClassification(net.net_key, NetClass.GROUND, tuple(evidence), fanout)
    if power_votes > 0:
        return NetClassification(net.net_key, NetClass.POWER, tuple(evidence), fanout)

    # 无电源/地语义证据时：有局部导线或连接关系则判 SIGNAL，否则 UNKNOWN（即使高扇出也绝不判电源/地）。
    if net.net_class == NetClass.SIGNAL or (not net.is_explicit_empty and fanout >= 2):
        if not evidence:
            evidence.append(
                EvidenceItem(
                    source=EvidenceSource.TOPOLOGY,
                    summary=f"无电源/地语义证据，按信号网络处理（连接 {fanout} 个器件）",
                )
            )
        return NetClassification(net.net_key, NetClass.SIGNAL, tuple(evidence), fanout)

    return NetClassification(net.net_key, NetClass.UNKNOWN, tuple(evidence), fanout)


def classify_nets(graph: UnifiedCircuitGraph) -> dict[str, NetClassification]:
    """对统一工程图内全部网络执行确定性电气分类。"""
    return {
        net_key: _classify_single_net(graph, net) for net_key, net in sorted(graph.nets.items())
    }


def net_classes_for_preview(graph: UnifiedCircuitGraph) -> dict[str, NetClass]:
    """只传递契约枚举，不将内部分数、图对象或候选线索交给初排。"""
    return {k: v.net_class for k, v in classify_nets(graph).items()}
