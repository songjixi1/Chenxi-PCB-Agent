"""通用功能模块聚类、多枢纽迭代拆解、重复通道检测、歧义降级与人工裁定（内部用 NetworkX，跨界只出契约）。"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from itertools import combinations
from typing import Any

import networkx as nx  # type: ignore[import-untyped]

from contracts import (
    AISuggestion,
    AISuggestionKind,
    AmbiguityReasonCode,
    AmbiguousComponent,
    ComponentEntity,
    EndpointMatchState,
    EvidenceItem,
    EvidenceSource,
    ModuleCandidate,
    ModulePartitionResult,
    ModuleRole,
    NetClass,
    PartitionCoverageCheck,
    ResolutionStatus,
    UnifiedCircuitGraph,
    canonical_digest,
)

from .net_classifier import classify_nets

# 超过该器件数且包含多个多信号活跃器件的非电源/地信号网视为共享控制/时钟总线。
_DEFAULT_SHARED_SIGNAL_FANOUT = 4
_REGULATOR_ROLE_KEYWORDS: tuple[str, ...] = (
    "regulator",
    "ldo",
    "buck",
    "boost",
    "dcdc",
    "dc-dc",
    "power",
    "降压",
    "升压",
    "稳压",
    "电源转换",
)
_CONTROLLER_ROLE_KEYWORDS: tuple[str, ...] = ("mcu", "controller", "cpu", "fpga", "soc")
_SHARED_IO_ROLE_KEYWORDS: tuple[str, ...] = (
    "connector",
    "header",
    "interface",
    "debug",
    "swd",
    "jtag",
    "usb",
    "shared_io",
)
_PROTECTION_ROLE_KEYWORDS: tuple[str, ...] = (
    "protection",
    "tvs",
    "esd",
    "fuse",
    "surge",
    "瞬态抑制",
    "保险丝",
    "smbj",
    "smaj",
)
_SHARED_PERIPHERAL_ROLE_KEYWORDS: tuple[str, ...] = (
    "shared_peripheral",
    "shared",
    "crystal",
    "oscillator",
    "clock_gen",
    "eeprom",
    "watchdog",
)
_FORBIDDEN_REVIEWER_PREFIXES: tuple[str, ...] = (
    "ai-",
    "ai_",
    "agent-",
    "agent_",
    "llm-",
    "bot-",
    "auto-",
    "codex",
    "antigravity",
    "gemini",
    "gpt",
)
# SCH/PCB 物理邻近冲突判定最小距离差（mil）与相对比值。
_SCH_PCB_CONFLICT_DELTA_MIL = 100.0
_SCH_PCB_CONFLICT_RATIO = 0.75


def clearly_nearer(nearest_mil: float, other_mil: float) -> bool:
    """同族归属冲突与候选位置唯一性使用同一显著距离差。"""
    return (
        other_mil - nearest_mil > _SCH_PCB_CONFLICT_DELTA_MIL
        and nearest_mil < other_mil * _SCH_PCB_CONFLICT_RATIO
    )


def _component_nets(graph: UnifiedCircuitGraph) -> dict[str, set[str]]:
    """计算每个物理器件所连接的网络键集合。"""
    comp_nets: dict[str, set[str]] = {uid: set() for uid in graph.components}
    for net_key, net in graph.nets.items():
        for pkey in net.pin_keys:
            pin = graph.pins.get(pkey)
            if pin is not None and pin.component_unique_id in comp_nets:
                comp_nets[pin.component_unique_id].add(net_key)
    return comp_nets


def _net_components(graph: UnifiedCircuitGraph) -> dict[str, set[str]]:
    """计算每条网络所连接的物理器件 unique_id 集合。"""
    result: dict[str, set[str]] = {}
    for net_key, net in graph.nets.items():
        comps = {
            graph.pins[pkey].component_unique_id
            for pkey in net.pin_keys
            if pkey in graph.pins and graph.pins[pkey].component_unique_id in graph.components
        }
        result[net_key] = comps
    return result


def _pin_counts(graph: UnifiedCircuitGraph) -> dict[str, int]:
    counts: dict[str, int] = {uid: 0 for uid in graph.components}
    for pin in graph.pins.values():
        if pin.component_unique_id in counts:
            counts[pin.component_unique_id] += 1
    return counts


def component_kind(
    part: ComponentEntity, names: set[str], geometry: dict[str, Any] | None = None
) -> str:
    # Only generic component classes, engineering units and pin functions.
    meta = " ".join(
        [
            *(
                part.attributes.get(k, "")
                for k in (
                    "type",
                    "role",
                    "Role",
                    "Type",
                    "Category",
                    "historical.device_name",
                    "Footprint",
                    "Package",
                    "LCSC Part Name",
                )
            ),
            str((geometry or {}).get("dev_name") or ""),
            part.value or "",
        ]
    )
    value = (part.value or "").strip()
    if re.search(
        r"(?i)(?:^|[\s_-])(?:conn(?:ector)?|header|pinheader|hdr|socket|terminal|usb|\d+x\d+p)(?:$|[\s_-])|接插件|排针|排母|连接器",
        meta,
    ):
        return "connector"
    for kind, pattern, unit in (
        ("cap", "cap(?:acitor)?|电容", r"[pnuμµm]?f"),
        ("ind", "ind(?:uctor)?|电感", r"[pnuμµm]?h"),
        ("res", "res(?:istor)?|电阻", r"[km]?(?:Ω|ohm)|[rkm]"),
    ):
        if re.fullmatch(rf"(?i)\d*\.?\d+\s*(?:{unit})", value) or re.search(
            rf"(?i)(?:^|[\s_-])(?:{pattern})(?:$|[\s_-])", meta
        ):
            return kind
    if {"A", "K"} <= names or re.search(r"(?i)diode|二极管", meta):
        return "diode"
    if re.search(r"(?i)\bpassive\b|无源", meta):
        return "passive"
    return "other"


def _component_semantic_text(comp: ComponentEntity) -> str:
    """提取与位号无关的器件规格语义文本（仅查显式角色与库型号/描述字段）。"""
    parts = [
        comp.attributes.get("Role", ""),
        comp.attributes.get("LCSC Part Name", ""),
        comp.attributes.get("Description", ""),
        comp.attributes.get("Manufacturer Part", ""),
        comp.value or "",
    ]
    return " ".join(p.strip() for p in parts if p and p.strip()).lower()


def _is_power_source_component(
    graph: UnifiedCircuitGraph,
    comp: ComponentEntity,
) -> bool:
    """依据引脚电气类型与器件属性识别供电/稳压核心器件（严禁依据位号前缀猜测）。"""
    role_val = comp.attributes.get("Role", "").strip().lower()
    if any(kw in role_val for kw in _REGULATOR_ROLE_KEYWORDS):
        return True
    sem_text = _component_semantic_text(comp)
    if any(
        kw in sem_text
        for kw in (
            "regulator",
            "ldo",
            "buck",
            "boost",
            "dcdc",
            "dc-dc",
            "降压",
            "升压",
            "稳压",
            "电源转换",
        )
    ):
        return True
    if "输出电压" in sem_text and "输出电流" in sem_text and "输出类型:固定" in sem_text:
        return True
    for pin in graph.pins.values():
        if pin.component_unique_id == comp.unique_id and pin.electrical_type:
            if pin.electrical_type.strip().upper() == "POWER_OUT":
                return True
    return False


def _is_protection_component(comp: ComponentEntity) -> bool:
    """依据器件显式角色与型号规格识别防护器件（TVS/ESD/保险丝等，不看位号前缀）。"""
    sem_text = _component_semantic_text(comp)
    return any(kw in sem_text for kw in _PROTECTION_ROLE_KEYWORDS)


def _is_shared_peripheral_component(comp: ComponentEntity) -> bool:
    """依据显式器件 Role 属性识别共享外围/接口/保护器件（绝不依据位号前缀猜测）。"""
    role_val = comp.attributes.get("Role", "").strip().lower()
    if not role_val:
        return False
    return any(
        kw in role_val
        for kw in (
            *_SHARED_PERIPHERAL_ROLE_KEYWORDS,
            *_SHARED_IO_ROLE_KEYWORDS,
            *_PROTECTION_ROLE_KEYWORDS,
        )
    )


def _infer_cluster_module_role(
    graph: UnifiedCircuitGraph,
    members: list[str],
    family_id: str | None,
) -> ModuleRole:
    """结合拓扑家族与成员显式属性/引脚电气类型推断模块角色（不看位号前缀）。"""
    if family_id is not None:
        return ModuleRole.FUNCTIONAL_CHANNEL
    if any(_is_power_source_component(graph, graph.components[uid]) for uid in members):
        return ModuleRole.SHARED_POWER
    roles = [graph.components[uid].attributes.get("Role", "").strip().lower() for uid in members]
    if any(any(kw in r for kw in _CONTROLLER_ROLE_KEYWORDS) for r in roles):
        return ModuleRole.SHARED_CONTROL
    if any(
        any(kw in r for kw in _PROTECTION_ROLE_KEYWORDS)
        or _is_protection_component(graph.components[uid])
        for uid, r in zip(members, roles, strict=True)
    ):
        return ModuleRole.PROTECTION
    if any(any(kw in r for kw in _SHARED_IO_ROLE_KEYWORDS) for r in roles):
        return ModuleRole.SHARED_IO
    return ModuleRole.UNCATEGORIZED


def _is_shared_controller(
    graph: UnifiedCircuitGraph,
    comp: ComponentEntity,
    shared_signal_nets: set[str],
    local_signal_nets: list[str],
) -> bool:
    """仅依据显式主控属性，或在 >=2 条共享总线上作为输出驱动源且不从属单一外设模块时判为共享主控。"""
    role_val = comp.attributes.get("Role", "").strip().lower()
    if any(kw in role_val for kw in _CONTROLLER_ROLE_KEYWORDS):
        return True
    if local_signal_nets:
        return False
    driven_buses: set[str] = set()
    for nkey in shared_signal_nets:
        net = graph.nets.get(nkey)
        if net is None:
            continue
        for pkey in net.pin_keys:
            pin = graph.pins.get(pkey)
            if (
                pin is not None
                and pin.component_unique_id == comp.unique_id
                and pin.electrical_type
                and pin.electrical_type.strip().upper() in {"OUTPUT", "CLOCK_OUT", "MASTER"}
            ):
                driven_buses.add(nkey)
    return len(driven_buses) >= 2


def _placement_distance(
    graph: UnifiedCircuitGraph,
    uid_a: str,
    uid_b: str,
) -> float | None:
    pa = graph.pcb_placements.get(uid_a)
    pb = graph.pcb_placements.get(uid_b)
    if pa is None or pb is None:
        return None
    return math.hypot(pa.x_mil - pb.x_mil, pa.y_mil - pb.y_mil)


def _min_distance_to_group(
    graph: UnifiedCircuitGraph,
    uid: str,
    group: set[str],
) -> float | None:
    distances = [d for other in group if (d := _placement_distance(graph, uid, other)) is not None]
    return min(distances) if distances else None


def _module_topology_signature(
    graph: UnifiedCircuitGraph,
    members: list[str],
    signal_graph: nx.Graph,
    internal_nets: list[str],
) -> tuple[Any, ...]:
    """计算与位号/网名序号无关的模块结构签名，用于通用重复通道检测。"""
    node_sigs = sorted(
        (
            graph.components[uid].device_uuid or "",
            graph.components[uid].footprint_uuid or "",
            int(signal_graph.degree(uid)) if uid in signal_graph else 0,
        )
        for uid in members
    )
    return (len(members), len(internal_nets), tuple(node_sigs))


def _piece_structure_signature(
    graph: UnifiedCircuitGraph,
    nodes: list[str],
    sub_graph: nx.Graph,
) -> tuple[Any, ...]:
    """计算子连通分量的结构同构签名（不依赖位号与网名序号）。"""
    return (
        len(nodes),
        tuple(
            sorted(
                (
                    graph.components[uid].device_uuid or "",
                    graph.components[uid].footprint_uuid or "",
                    int(sub_graph.degree(uid)) if uid in sub_graph else 0,
                )
                for uid in nodes
            )
        ),
    )


def _component_has_net_conflict(graph: UnifiedCircuitGraph, uid: str) -> bool:
    """检查器件是否存在既有原理图内部或原理图-PCB 焊盘网络冲突。"""
    if any(pin.net_conflict for pin in graph.pins.values() if pin.component_unique_id == uid):
        return True
    return any(
        pad.match_state == EndpointMatchState.CONFLICT
        for pad in graph.pads.values()
        if pad.component_unique_id == uid
    )


def _apply_llm_labels(
    modules: list[ModuleCandidate],
    suggestions: list[AISuggestion] | None,
) -> list[ModuleCandidate]:
    """仅采纳通过 Schema 校验的 MODULE_LABEL 建议作为展示名，绝不改变拓扑归属。"""
    if not suggestions:
        return modules
    label_by_module: dict[str, tuple[str, str]] = {}
    for item in suggestions:
        if item.kind != AISuggestionKind.MODULE_LABEL or not item.schema_valid:
            continue
        mid = item.payload.get("module_id")
        sname = item.payload.get("suggested_name")
        if isinstance(mid, str) and isinstance(sname, str) and sname.strip():
            label_by_module[mid] = (sname.strip(), item.suggestion_id)

    updated: list[ModuleCandidate] = []
    for mod in modules:
        hit = label_by_module.get(mod.module_id)
        if hit is None:
            updated.append(mod)
            continue
        suggested_name, suggestion_id = hit
        updated.append(
            mod.model_copy(
                update={
                    "name": suggested_name,
                    "evidence": [
                        *mod.evidence,
                        EvidenceItem(
                            source=EvidenceSource.SEMANTIC_LLM,
                            summary=f"LLM 展示标签建议 ({suggestion_id})，未改动拓扑归属",
                            weight=0.2,
                        ),
                    ],
                }
            )
        )
    return updated


def _decompose_multi_hub_bridges(
    graph: UnifiedCircuitGraph,
    signal_graph: nx.Graph,
    pin_counts: dict[str, int],
    is_multi_net_active: dict[str, bool],
) -> tuple[nx.Graph, set[str], dict[str, list[list[str]]]]:
    """迭代拆解共享多通道枢纽与跨模块桥接割点（含双连通并行双枢纽 2-割集兜底）。

    核心电路锚点保护定理：
    - 2-pin 桥接器件拆出 >=2 个多器件子块即判为 MULTI_MODULE_BRIDGE；
    - 多引脚器件 (>=3 pins) 仅当拆出 >=2 个包含多信号活跃核心器件的子块，或拆出 >=2 个
      同构重复子块时，才判定为跨多模块枢纽/桥接；绝不拆散仅挂接多组被动外围子网的模块核心 IC。
    """
    working = signal_graph.copy()
    hub_shared: set[str] = set()
    bridge_ambiguities: dict[str, list[list[str]]] = {}

    def _is_structural_subblock(nodes: list[str]) -> bool:
        return any(is_multi_net_active.get(u, False) for u in nodes)

    def _classify_removed_hub(uid: str, pieces: list[list[str]], rem_graph: nx.Graph) -> None:
        active_pieces = sum(1 for p in pieces if _is_structural_subblock(p))
        sig_counts: dict[tuple[Any, ...], int] = defaultdict(int)
        for p in pieces:
            sig_counts[_piece_structure_signature(graph, p, rem_graph)] += 1
        has_iso = any(cnt >= 2 for cnt in sig_counts.values())
        # 多引脚 (>=8) 且跨接 >=3 个多器件子块（含 >=2 个活跃核心块或同构重复通道）-> 确定性共享枢纽。
        if pin_counts.get(uid, 0) >= 8 and len(pieces) >= 3 and (active_pieces >= 2 or has_iso):
            hub_shared.add(uid)
        else:
            bridge_ambiguities[uid] = pieces

    while True:
        removed_any = False

        # 阶段 A：单节点割点迭代剥离（按分裂活跃子块数与扇出确定性优先剥离主枢纽）。
        for comp_nodes in sorted(
            (sorted(c) for c in nx.connected_components(working) if len(c) >= 5),
            key=lambda items: items[0],
        ):
            sub = working.subgraph(comp_nodes)
            best_cut: str | None = None
            best_score: tuple[int, int, int, str] = (-1, -1, -1, "")
            best_pieces: list[list[str]] = []
            best_rem: nx.Graph | None = None

            for cut_node in sorted(nx.articulation_points(sub)):
                if _is_power_source_component(graph, graph.components[cut_node]):
                    continue
                rem = sub.copy()
                rem.remove_node(cut_node)
                pieces = [sorted(c) for c in nx.connected_components(rem) if len(c) >= 2]
                if len(pieces) < 2:
                    continue
                active_pieces = sum(1 for p in pieces if _is_structural_subblock(p))
                sig_counts: dict[tuple[Any, ...], int] = defaultdict(int)
                for p in pieces:
                    sig_counts[_piece_structure_signature(graph, p, rem)] += 1
                has_isomorphic_pair = any(cnt >= 2 for cnt in sig_counts.values())

                # 电路锚点保护定理：防止拆散仅带多组 2-pin 被动外围子网的 IC（如 Buck 稳压芯片）。
                if (
                    pin_counts.get(cut_node, 0) >= 3
                    and active_pieces < 2
                    and not has_isomorphic_pair
                ):
                    continue

                score = (active_pieces, len(pieces), pin_counts.get(cut_node, 0), cut_node)
                if score > best_score:
                    best_score = score
                    best_cut = cut_node
                    best_pieces = pieces
                    best_rem = rem

            if best_cut is not None and best_rem is not None:
                _classify_removed_hub(best_cut, best_pieces, best_rem)
                working.remove_node(best_cut)
                removed_any = True
                break

        if removed_any:
            continue

        # 阶段 B：并行双枢纽 2-顶点割集兜底（应对两共享枢纽与多重复通道形成双连通环的场景）。
        for comp_nodes in sorted(
            (sorted(c) for c in nx.connected_components(working) if len(c) >= 6),
            key=lambda items: items[0],
        ):
            sub = working.subgraph(comp_nodes)
            # 找出同一连通分量内重复出现的同型号多引脚核心器件（pin_count >= 4）。
            cores_by_model: dict[tuple[str, str], list[str]] = defaultdict(list)
            for uid in comp_nodes:
                comp = graph.components[uid]
                if pin_counts.get(uid, 0) >= 4 and comp.device_uuid and comp.footprint_uuid:
                    cores_by_model[(comp.device_uuid, comp.footprint_uuid)].append(uid)
            repeated_models = {
                model: uids for model, uids in cores_by_model.items() if len(uids) >= 2
            }
            if not repeated_models:
                continue
            repeated_core_uids = {u for uids in repeated_models.values() for u in uids}

            # 候选并行枢纽：非重复核心、非电源转换器、高引脚 (>=6) 且高信号度 (>=3)，限前 8 个防组合爆炸。
            hub_candidates = sorted(
                (
                    u
                    for u in comp_nodes
                    if u not in repeated_core_uids
                    and not _is_power_source_component(graph, graph.components[u])
                    and pin_counts.get(u, 0) >= 6
                    and int(sub.degree(u)) >= 3
                ),
                key=lambda u: (-int(sub.degree(u)), -pin_counts.get(u, 0), u),
            )[:8]
            if len(hub_candidates) < 2:
                continue

            best_pair: tuple[str, str] | None = None
            best_pair_score: tuple[int, int, int] = (-1, -1, -1)
            best_pair_pieces: list[list[str]] = []
            best_pair_rem: nx.Graph | None = None

            for h1, h2 in combinations(hub_candidates, 2):
                rem = sub.copy()
                rem.remove_nodes_from((h1, h2))
                pieces = [sorted(c) for c in nx.connected_components(rem) if len(c) >= 2]
                if len(pieces) < 2:
                    continue
                # 检查是否至少将某一重复型号的多引脚核心器件拆入 >=2 个互不连通的独立多器件子块中。
                separated_core_pieces = 0
                for p in pieces:
                    if set(p) & repeated_core_uids:
                        separated_core_pieces += 1
                if separated_core_pieces < 2:
                    continue
                # 确保两枢纽均为必要（单移其一不能拆开相同数量的核心子块，避免把无辜器件拉进 2-割集）。
                rem1 = sub.copy()
                rem1.remove_node(h1)
                sep1 = sum(
                    1
                    for c in nx.connected_components(rem1)
                    if len(c) >= 2 and (set(c) & repeated_core_uids)
                )
                rem2 = sub.copy()
                rem2.remove_node(h2)
                sep2 = sum(
                    1
                    for c in nx.connected_components(rem2)
                    if len(c) >= 2 and (set(c) & repeated_core_uids)
                )
                if sep1 >= separated_core_pieces or sep2 >= separated_core_pieces:
                    continue
                score_pair = (
                    separated_core_pieces,
                    len(pieces),
                    pin_counts.get(h1, 0) + pin_counts.get(h2, 0),
                )
                if score_pair > best_pair_score:
                    best_pair_score = score_pair
                    best_pair = (h1, h2)
                    best_pair_pieces = pieces
                    best_pair_rem = rem

            if best_pair is not None and best_pair_rem is not None:
                for h_uid in best_pair:
                    _classify_removed_hub(h_uid, best_pair_pieces, best_pair_rem)
                    working.remove_node(h_uid)
                removed_any = True
                break

        if not removed_any:
            break

    return working, hub_shared, bridge_ambiguities


def partition_modules(
    graph: UnifiedCircuitGraph,
    *,
    suggestions: list[AISuggestion] | None = None,
    use_placement: bool = True,
    shared_signal_fanout_threshold: int = _DEFAULT_SHARED_SIGNAL_FANOUT,
) -> ModulePartitionResult:
    """通用功能模块识别：基于网络语义、局部导线、多枢纽迭代拆解与 SCH/PCB 交叉校验，强守四集合守恒。"""
    # 相同原点无法证明设计意图，禁止引入堆叠距离。
    if len({(p.x_mil, p.y_mil) for p in graph.pcb_placements.values()}) != len(
        graph.pcb_placements
    ):
        use_placement = False
    net_classes = classify_nets(graph)
    comp_nets = _component_nets(graph)
    net_comps = _net_components(graph)
    pin_counts = _pin_counts(graph)
    pin_names: dict[str, set[str]] = defaultdict(set)
    pages: dict[str, set[str]] = defaultdict(set)
    for pin in graph.pins.values():
        pin_names[pin.component_unique_id].add((pin.pin_name or "").upper())
        pages[pin.component_unique_id].add(pin.doc_uuid)
    kinds = {u: component_kind(part, pin_names[u]) for u, part in graph.components.items()}
    power = {n for n, cls in net_classes.items() if cls.net_class == NetClass.POWER}
    ground = {n for n, cls in net_classes.items() if cls.net_class == NetClass.GROUND}
    signal_keys = {n for n, cls in net_classes.items() if cls.net_class == NetClass.SIGNAL}
    active = {u for u in graph.components if pin_counts[u] >= 3 and kinds[u] == "other"}
    # G1: retain a supply core even when the signal graph has no edges for it.
    supply_cores = {
        u
        for u in active
        if len(comp_nets[u] & power) >= 2
        and comp_nets[u] & ground
        and not _component_has_net_conflict(graph, u)
    }

    # 多信号活跃器件判定：>=3 个引脚且连接 >=2 条非地网络（区分真实 IC/多路接口与 2-net 按键/被动件）。
    is_multi_net_active: dict[str, bool] = {}
    for uid in graph.components:
        if pin_counts.get(uid, 0) < 3:
            is_multi_net_active[uid] = False
            continue
        non_gnd = [
            nk
            for nk in comp_nets[uid]
            if nk in net_classes and net_classes[nk].net_class != NetClass.GROUND
        ]
        is_multi_net_active[uid] = len(non_gnd) >= 2

    # 1. 识别真正的跨模块共享信号总线：
    #    若某高扇出信号网 N 上各器件关联的“其他非电源信号网”全部汇聚于 N 上同一器件
    #    （例如单颗 Buck 芯片的开关节点 SW 或单颗 MCU 的复位 RC 节点 NRST），则 N 属于单核心局部节点，
    #    不作为跨模块共享总线切断；仅当 N 确实跨接 >=2 个无单点覆盖的独立信号子网时才判共享总线。
    shared_signal_nets: set[str] = set()
    broadcast_threshold = max(shared_signal_fanout_threshold * 2, 8)
    for nkey, ncls in net_classes.items():
        if ncls.is_power_or_ground:
            continue
        comps_on_net = net_comps.get(nkey, set())
        if len(comps_on_net) < shared_signal_fanout_threshold:
            continue
        if len(comps_on_net) >= broadcast_threshold:
            shared_signal_nets.add(nkey)
            continue
        other_sig_nets: set[str] = set()
        for uid in comps_on_net:
            for other_nk in comp_nets[uid]:
                if (
                    other_nk != nkey
                    and other_nk in net_classes
                    and not net_classes[other_nk].is_power_or_ground
                    and not graph.nets[other_nk].is_explicit_empty
                    and len(net_comps.get(other_nk, set())) >= 2
                ):
                    other_sig_nets.add(other_nk)
        if not other_sig_nets:
            continue
        covered_by_single_node = any(other_sig_nets <= comp_nets[uid] for uid in comps_on_net)
        if not covered_by_single_node:
            shared_signal_nets.add(nkey)

    # 2. 识别共享电源核心器件、显式共享主控器件与无独占局部信号的共享外围器件。
    shared_set: set[str] = set()
    for uid, comp in sorted(graph.components.items()):
        nets_of_comp = comp_nets[uid]
        local_signal_nets = [
            nkey
            for nkey in nets_of_comp
            if nkey in net_classes
            and not net_classes[nkey].is_power_or_ground
            and nkey not in shared_signal_nets
        ]
        if uid in supply_cores:
            continue
        if _is_power_source_component(graph, comp) and not local_signal_nets:
            shared_set.add(uid)
        elif _is_shared_controller(graph, comp, shared_signal_nets, local_signal_nets):
            shared_set.add(uid)
        elif _is_shared_peripheral_component(comp) and not local_signal_nets and nets_of_comp:
            shared_set.add(uid)

    # 3. 使用内部 NetworkX 构建局部信号连通图（局部导线优先 + 非全局电源/地/总线信号网）。
    signal_graph: nx.Graph = nx.Graph()
    for uid in graph.components:
        if uid not in shared_set:
            signal_graph.add_node(uid)

    net_keys_by_name: dict[str, list[str]] = defaultdict(list)
    pin_to_net_keys: dict[str, set[str]] = defaultdict(set)
    for nkey, net in graph.nets.items():
        if net.net_name:
            net_keys_by_name[net.net_name].append(nkey)
        for pkey in net.pin_keys:
            pin_to_net_keys[pkey].add(nkey)

    def _branch_net_keys(branch_net_name: str | None, pin_keys: list[str]) -> set[str]:
        candidate_keys: set[str] = set()
        if branch_net_name is not None and branch_net_name.strip():
            if branch_net_name in net_classes:
                candidate_keys.add(branch_net_name)
            candidate_keys.update(net_keys_by_name.get(branch_net_name, []))
        if not candidate_keys:
            for pkey in pin_keys:
                candidate_keys.update(pin_to_net_keys.get(pkey, set()))
        return candidate_keys

    def _wire_branch_is_non_local(branch_net_name: str | None, pin_keys: list[str]) -> bool:
        candidate_keys = _branch_net_keys(branch_net_name, pin_keys)
        if not candidate_keys:
            return False
        return all(
            (nkey in net_classes and net_classes[nkey].is_power_or_ground)
            or nkey in shared_signal_nets
            for nkey in candidate_keys
        )

    def _wire_branch_is_non_ground_power(branch_net_name: str | None, pin_keys: list[str]) -> bool:
        candidate_keys = _branch_net_keys(branch_net_name, pin_keys)
        if not candidate_keys:
            return False
        return all(
            nkey in net_classes and net_classes[nkey].net_class == NetClass.POWER
            for nkey in candidate_keys
        )

    local_branches = [
        b
        for k, b in graph.local_wires.items()
        if k == b.branch_key
        and all(
            i in graph.pins and graph.pins[i].doc_uuid == b.page_doc_uuid
            for i in b.connected_pin_keys
        )
    ]
    local_wire_pairs: set[tuple[str, str]] = set()
    for branch in local_branches:
        if _wire_branch_is_non_local(branch.explicit_net_name, branch.connected_pin_keys):
            continue
        branch_comps = sorted(
            {
                graph.pins[pkey].component_unique_id
                for pkey in branch.connected_pin_keys
                if pkey in graph.pins and graph.pins[pkey].component_unique_id in signal_graph
            }
        )
        for i, u in enumerate(branch_comps):
            for v in branch_comps[i + 1 :]:
                signal_graph.add_edge(
                    u, v, source="LOCAL_WIRE", net=branch.explicit_net_name or branch.branch_key
                )
                local_wire_pairs.add((u, v))

    for nkey, ncls in sorted(net_classes.items()):
        if ncls.is_power_or_ground or nkey in shared_signal_nets:
            continue
        comps = sorted(uid for uid in net_comps.get(nkey, set()) if uid in signal_graph)
        if len(comps) < 2:
            continue
        for i, u in enumerate(comps):
            for v in comps[i + 1 :]:
                if not signal_graph.has_edge(u, v):
                    signal_graph.add_edge(u, v, source="SIGNAL_NET", net=nkey)

    # G2: count independent signal components with the connector removed. Several
    # wires to one module count only once, including on shared buses.
    interfaces: set[str] = set()
    interface_peers: set[str] = set()
    for uid, kind in sorted(kinds.items()):
        if kind != "connector" or _component_has_net_conflict(graph, uid):
            continue
        bus = comp_nets[uid] & signal_keys
        if not bus:
            continue
        peers = set().union(*(net_comps[n] for n in bus)) - {uid}
        pieces = [
            group
            for group in nx.connected_components(signal_graph.subgraph(set(signal_graph) - {uid}))
            if group & peers and (len(group) >= 2 or group & active)
        ]
        if len(pieces) >= 3:
            interfaces.add(uid)
            interface_peers.update(u for group in pieces if len(group) == 1 for u in group)
    signal_graph.remove_nodes_from(interfaces)
    shared_set.difference_update(interfaces)

    # 4. 迭代多枢纽与双连通并行枢纽拆解（遵循电路锚点保护定理）。
    working_graph, hub_shared, bridge_ambiguities = _decompose_multi_hub_bridges(
        graph=graph,
        signal_graph=signal_graph,
        pin_counts=pin_counts,
        is_multi_net_active=is_multi_net_active,
    )
    shared_set.update(hub_shared)
    working_graph.add_nodes_from(sorted(interfaces))

    # 5. 提取大小 >= 2 的核心信号连通分量，并先在核心子图上完成重复通道家族识别。
    standalone = supply_cores | interfaces | interface_peers
    raw_clusters = sorted(
        (
            sorted(c)
            for c in nx.connected_components(working_graph)
            if len(c) >= 2 or c & standalone
        ),
        key=lambda items: items[0],
    )

    exclusive_assigned: set[str] = set()
    cluster_meta: list[tuple[str, list[str], list[str], list[str], tuple[Any, ...]]] = []
    for idx, members in enumerate(raw_clusters, start=1):
        mod_id = f"mod-{idx:03d}"
        member_set = set(members)
        exclusive_assigned.update(member_set)

        internal_nets: list[str] = []
        boundary_nets: list[str] = []
        touched_nets = sorted({n for uid in members for n in comp_nets[uid]})
        for nkey in touched_nets:
            n_comps = net_comps.get(nkey, set())
            if n_comps and n_comps <= member_set and not net_classes[nkey].is_power_or_ground:
                internal_nets.append(nkey)
            else:
                boundary_nets.append(nkey)

        sig = _module_topology_signature(graph, members, working_graph, internal_nets)
        cluster_meta.append((mod_id, members, internal_nets, boundary_nets, sig))

    sig_groups: dict[tuple[Any, ...], list[str]] = defaultdict(list)
    for mod_id, _, _, _, sig in cluster_meta:
        sig_groups[sig].append(mod_id)

    family_by_mod: dict[str, str] = {}
    fam_idx = 0
    for _, mod_ids in sorted(sig_groups.items(), key=lambda item: item[1][0]):
        if len(mod_ids) >= 2:
            fam_idx += 1
            fam_id = f"fam-{fam_idx:03d}"
            for mid in mod_ids:
                family_by_mod[mid] = fam_id

    # 5b. 被剥离共享枢纽的独占信号附属器件（仅经私有信号网连接唯一共享枢纽，不连任何功能模块）-> 随共享枢纽受保护。
    for uid in sorted(graph.components.keys()):
        if uid in exclusive_assigned or uid in shared_set or uid in bridge_ambiguities:
            continue
        local_sigs = [
            nk
            for nk in comp_nets[uid]
            if nk in net_classes
            and not net_classes[nk].is_power_or_ground
            and nk not in shared_signal_nets
        ]
        if not local_sigs:
            continue
        sig_neighbors: set[str] = set()
        for nk in local_sigs:
            sig_neighbors.update(net_comps.get(nk, set()) - {uid})
        if len(sig_neighbors) == 1 and sig_neighbors <= shared_set:
            shared_set.add(uid)

    # 预计算每个核心模块的锚点器件（用于去耦电容 SCH vs PCB 邻近冲突交叉校验）。
    core_anchor_by_mod: dict[str, str] = {
        mod_id: max(
            core_members,
            key=lambda u: (
                int(working_graph.degree(u)),
                pin_counts.get(u, 0),
                u,
            ),
        )
        for mod_id, core_members, _, _, _ in cluster_meta
    }

    # 5c. 同页非地电源局部导线附着 + SCH vs PCB 空间冲突交叉核验（仅针对无既有网络冲突的 2-pin 电源被动件）。
    mod_members_map: dict[str, set[str]] = {
        mod_id: set(members) for mod_id, members, _, _, _ in cluster_meta
    }
    mod_by_uid: dict[str, str] = {
        uid: mod_id for mod_id, members, _, _, _ in cluster_meta for uid in members
    }
    # G3/G4: freeze core membership before making any attachment. A newly
    # attached passive must never become evidence for the next passive.
    anchor_mod = {u: mid for mid, u in core_anchor_by_mod.items()}
    signal_owners = {
        n: {mod_by_uid[u] for u in net_comps[n] if u in mod_by_uid} for n in signal_keys
    }
    wire_anchors: dict[tuple[str, str], set[str]] = defaultdict(set)
    for branch in local_branches:
        keys = {n for pk in branch.connected_pin_keys for n in pin_to_net_keys[pk]}
        if (
            len(keys) != 1
            or not keys <= signal_keys
            or any(len(pin_to_net_keys[pk]) != 1 for pk in branch.connected_pin_keys)
        ):
            continue
        key = next(iter(keys))
        if branch.explicit_net_name and branch.explicit_net_name not in (
            key,
            graph.nets[key].net_name,
        ):
            continue
        peers = {graph.pins[pk].component_unique_id for pk in branch.connected_pin_keys}
        for peer in peers:
            wire_anchors[peer, key].update(anchor_mod[a] for a in peers if a in anchor_mod)

    attachments: dict[str, list[str]] = defaultdict(list)
    attachment_roles: dict[str, str] = {}
    wired: set[str] = set()
    for uid in sorted(graph.components.keys() - exclusive_assigned - shared_set):
        nets = comp_nets[uid]
        if (
            pin_counts[uid] != 2
            or kinds[uid] in {"other", "connector"}
            or len(nets) != 2
            or _component_has_net_conflict(graph, uid)
            or any(graph.nets[n].has_conflict for n in nets)
        ):
            continue
        sigs = nets & signal_keys
        if len(sigs) == 1 and nets & (power | ground):
            key = next(iter(sigs))
            direct = wire_anchors[uid, key]
            targets = direct or signal_owners[key]
            label = "信号偏置外围"
        elif len(sigs) == 2:
            direct = set()
            targets = set.intersection(*(signal_owners[n] for n in sigs))
            label = "双信号反馈外围"
        else:
            continue
        if len(targets) == 1:
            target = next(iter(targets))
            attachments[target].append(uid)
            attachment_roles[uid] = label
            exclusive_assigned.add(uid)
            if direct:
                wired.add(uid)

    # G5: only an active anchor on the capacitor's own sheet and rail is a
    # candidate. An off-sheet occurrence of a multipart IC does not qualify.
    rail_anchors: dict[tuple[str, str], set[str]] = defaultdict(set)
    for rail in power:
        for pk in graph.nets[rail].pin_keys:
            endpoint = graph.pins.get(pk)
            if (
                endpoint
                and endpoint.component_unique_id in active
                and endpoint.component_unique_id in anchor_mod
                # A feedback sample is not a supply pin. Its output filter is
                # a review candidate via the inductor below.
                and (endpoint.pin_name or "").upper() not in {"FB", "SENSE", "VSENSE", "ADJ"}
            ):
                rail_anchors[endpoint.doc_uuid, rail].add(anchor_mod[endpoint.component_unique_id])
    # A converter output can reach a rail through an inductor. Keep this
    # indirect association for review, never use it alone to assign a capacitor.
    indirect_anchors: dict[tuple[str, str], set[str]] = defaultdict(set)
    for u, mid in mod_by_uid.items():
        anchor = core_anchor_by_mod[mid]
        if kinds[u] != "ind" or anchor not in active:
            continue
        if comp_nets[u] & signal_keys & comp_nets[anchor]:
            for page in pages[u] & pages[anchor]:
                for rail in comp_nets[u] & power:
                    indirect_anchors[page, rail].add(mid)
    bypass_candidates: dict[str, set[str]] = {}
    sch_pcb_conflicts: dict[str, tuple[str, str, float, float, list[str]]] = {}
    hub_wire_hints: dict[str, list[str]] = {}

    for uid in sorted(graph.components.keys()):
        if uid in exclusive_assigned or uid in shared_set or uid in bridge_ambiguities:
            continue
        if pin_counts.get(uid, 0) != 2:
            continue
        nets_of_comp = comp_nets[uid]
        if not nets_of_comp or not all(
            nk in net_classes and net_classes[nk].is_power_or_ground for nk in nets_of_comp
        ):
            continue

        direct_supply = set()
        if (
            kinds[uid] == "cap"
            and len(nets_of_comp) == 2
            and nets_of_comp & ground
            and nets_of_comp & power
        ):
            rail = next(iter(nets_of_comp & power))
            direct_supply = {mid for page in pages[uid] for mid in rail_anchors[page, rail]}
            bypass_candidates[uid] = direct_supply | {
                mid for page in pages[uid] for mid in indirect_anchors[page, rail]
            }
        wire_target_mods: set[str] = set()
        wire_target_hubs: set[str] = set()
        matched_wire_keys: list[str] = []
        for branch in local_branches:
            if not _wire_branch_is_non_ground_power(
                branch.explicit_net_name, branch.connected_pin_keys
            ):
                continue
            br_uids = {
                graph.pins[pk].component_unique_id
                for pk in branch.connected_pin_keys
                if pk in graph.pins and graph.pins[pk].component_unique_id in graph.components
            }
            if uid not in br_uids:
                continue
            hit_any = False
            for other in br_uids - {uid}:
                if other in mod_by_uid:
                    wire_target_mods.add(mod_by_uid[other])
                    hit_any = True
                elif other in shared_set:
                    wire_target_hubs.add(other)
                    hit_any = True
            if hit_any:
                matched_wire_keys.append(branch.branch_key)

        if wire_target_hubs and not wire_target_mods:
            hub_wire_hints[uid] = sorted(wire_target_hubs)
            continue

        # 存在既有原理图-PCB 电气冲突的器件绝不自动静默附着。
        if _component_has_net_conflict(graph, uid):
            continue

        if uid in bypass_candidates:
            candidates = bypass_candidates[uid]
            # A verified direct local branch is stronger evidence than a named
            # rail. Without it, multiple same-page anchors remain pending.
            if not wire_target_mods <= candidates or any(
                graph.nets[n].has_conflict for n in nets_of_comp
            ):
                continue
            if not wire_target_mods and not direct_supply:
                continue
            target_mods = wire_target_mods or candidates
        else:
            target_mods = wire_target_mods
        if len(target_mods) == 1 and not wire_target_hubs:
            target_mid = next(iter(target_mods))
            target_fam = family_by_mod.get(target_mid)
            comparable_mids = [
                mid
                for mid, _, _, _, _ in cluster_meta
                if (
                    family_by_mod.get(mid) == target_fam
                    if target_fam is not None
                    else mid == target_mid
                )
            ]
            # 对同族多通道执行 PCB 物理距离交叉核验（优先比对到各通道核心锚点器件的距离）：
            # 若显著更靠近另一同族通道锚点，则暴露 SCH_PCB_CONFLICT，绝不强行分配。
            if uid in bypass_candidates:
                comparable_mids = [mid for mid in comparable_mids if mid in bypass_candidates[uid]]
            if use_placement and len(comparable_mids) >= 2:
                dist_rows: list[tuple[float, str]] = []
                for cmid in comparable_mids:
                    anchor_uid_cm = core_anchor_by_mod.get(cmid)
                    d_cm = (
                        _placement_distance(graph, uid, anchor_uid_cm)
                        if anchor_uid_cm is not None
                        else None
                    )
                    if d_cm is None:
                        d_cm = _min_distance_to_group(graph, uid, mod_members_map[cmid])
                    if d_cm is not None:
                        dist_rows.append((d_cm, cmid))
                dist_rows.sort()
                dist_map = {cmid: d_val for d_val, cmid in dist_rows}
                if dist_rows and dist_rows[0][1] != target_mid and target_mid in dist_map:
                    nearest_dist, nearest_mid = dist_rows[0]
                    wire_dist = dist_map[target_mid]
                    if clearly_nearer(nearest_dist, wire_dist):
                        sch_pcb_conflicts[uid] = (
                            target_mid,
                            nearest_mid,
                            wire_dist,
                            nearest_dist,
                            sorted(matched_wire_keys),
                        )
                        continue

            mod_members_map[target_mid].add(uid)
            exclusive_assigned.add(uid)
            attachments[target_mid].append(uid)
            attachment_roles[uid] = "局部电源去耦外围"
            if wire_target_mods:
                wired.add(uid)

    # 6. 组装最终 ModuleCandidate 列表（保持核心锚点与核心同族 family_id）。
    modules: list[ModuleCandidate] = []
    for mod_id, core_members, internal_nets, boundary_nets, _ in cluster_meta:
        extra_passives = attachments[mod_id]
        all_members = sorted([*core_members, *extra_passives])
        mod_members_map[mod_id] = set(all_members)

        # A formerly external feedback net can become internal after attachment.
        touched = set(boundary_nets) | {n for u in extra_passives for n in comp_nets[u]}
        closed = {n for n in touched & signal_keys if net_comps[n] <= mod_members_map[mod_id]}
        internal_nets = sorted(set(internal_nets) | closed)
        all_boundary = sorted(touched - set(internal_nets))

        anchor_uid = core_anchor_by_mod[mod_id]
        member_roles: dict[str, str] = {}
        for uid in all_members:
            if uid == anchor_uid:
                member_roles[uid] = "核心锚点器件"
            elif uid in extra_passives:
                member_roles[uid] = attachment_roles[uid]
            else:
                member_roles[uid] = "外围协同器件"

        has_local_wire = bool(wired.intersection(extra_passives)) or any(
            (min(u, v), max(u, v)) in local_wire_pairs
            for i, u in enumerate(core_members)
            for v in core_members[i + 1 :]
        )
        evidence_list = [
            EvidenceItem(
                source=EvidenceSource.LOCAL_WIRE if has_local_wire else EvidenceSource.TOPOLOGY,
                summary=(
                    f"通过 {len(internal_nets)} 条私有闭合信号网形成稳定功能聚簇"
                    if internal_nets
                    else "通过局部信号拓扑连通形成功能聚簇"
                ),
            )
        ]
        for uid in extra_passives:
            evidence_list.append(
                EvidenceItem(
                    source=EvidenceSource.LOCAL_WIRE if uid in wired else EvidenceSource.TOPOLOGY,
                    summary=f"{graph.components[uid].designator} {attachment_roles[uid]}："
                    + ("同页局部导线" if uid in wired else "唯一匹配模块"),
                )
            )

        mod_family_id = family_by_mod.get(mod_id)
        role = _infer_cluster_module_role(graph, all_members, mod_family_id)
        if anchor_uid in interfaces:
            role = ModuleRole.SHARED_IO
            evidence_list[0] = EvidenceItem(
                source=EvidenceSource.TOPOLOGY, summary="接插件跨接至少三个独立信号模块"
            )
        elif anchor_uid in supply_cores and len(core_members) == 1:
            role = ModuleRole.SHARED_POWER
            evidence_list[0] = EvidenceItem(
                source=EvidenceSource.TOPOLOGY, summary="多引脚有源锚点跨接多条电源轨和地"
            )
        modules.append(
            ModuleCandidate(
                module_id=mod_id,
                name=f"功能通道 {mod_id}" if mod_family_id else f"功能模块 {mod_id}",
                module_role=role,
                family_id=mod_family_id,
                anchor_component_ids=[anchor_uid],
                member_component_ids=all_members,
                member_roles=member_roles,
                internal_nets=internal_nets,
                boundary_nets=all_boundary,
                confidence=0.92 if has_local_wire else 0.82,
                evidence=evidence_list,
            )
        )

    # 7. 处理剩余未归属器件：区分 SCH/PCB 冲突、多模块桥接、共享电源支路歧义与真正孤立未分配器件。
    ambiguous_components: list[AmbiguousComponent] = []
    unassigned_ids: list[str] = []

    for uid in sorted(graph.components.keys()):
        if uid in exclusive_assigned or uid in shared_set:
            continue
        comp = graph.components[uid]

        # 7a. 原理图局部导线与 PCB 物理邻近冲突（SCH_PCB_CONFLICT）。
        if uid in sch_pcb_conflicts:
            wire_mid, pcb_mid, wire_dist, pcb_dist, wire_keys = sch_pcb_conflicts[uid]
            tfam = family_by_mod.get(wire_mid)
            peer_mids = [
                mod.module_id
                for mod in modules
                if (tfam is not None and mod.family_id == tfam)
                and (uid not in bypass_candidates or mod.module_id in bypass_candidates[uid])
                or mod.module_id in (wire_mid, pcb_mid)
            ]
            ordered_cands = [
                wire_mid,
                pcb_mid,
                *[m for m in peer_mids if m not in (wire_mid, pcb_mid)],
            ]
            ambiguous_components.append(
                AmbiguousComponent(
                    component_unique_id=uid,
                    designator=comp.designator,
                    reason_code=AmbiguityReasonCode.SCH_PCB_CONFLICT,
                    candidate_module_ids=ordered_cands,
                    conflicting_signals=[
                        EvidenceItem(
                            source=EvidenceSource.LOCAL_WIRE,
                            summary=(
                                f"原理图同页局部电源导线 ({wire_keys}) 直接指向模块 {wire_mid}"
                                f"（PCB 距离约 {wire_dist:.1f} mil）"
                            ),
                            weight=0.85,
                        ),
                        EvidenceItem(
                            source=EvidenceSource.PCB_PROXIMITY,
                            summary=(
                                f"PCB 物理位置更靠近同类模块 {pcb_mid}"
                                f"（距离约 {pcb_dist:.1f} mil，比 {wire_mid} 近 {wire_dist - pcb_dist:.1f} mil）"
                            ),
                            weight=0.75,
                        ),
                    ],
                    recommended_module_id=wire_mid,
                    resolution_status=ResolutionStatus.PENDING,
                )
            )
            continue

        # 7b. 多模块信号桥接歧义。
        if uid in bridge_ambiguities:
            candidate_mids = [
                mid
                for mid, mset in sorted(mod_members_map.items())
                if any(signal_graph.has_edge(uid, m) for m in mset)
            ]
            ambiguous_components.append(
                AmbiguousComponent(
                    component_unique_id=uid,
                    designator=comp.designator,
                    reason_code=AmbiguityReasonCode.MULTI_MODULE_BRIDGE,
                    candidate_module_ids=candidate_mids,
                    conflicting_signals=[
                        EvidenceItem(
                            source=EvidenceSource.TOPOLOGY,
                            summary=f"器件 {comp.designator} 在信号拓扑上桥接多个候选模块: {candidate_mids}",
                        )
                    ],
                    recommended_module_id=None,
                    resolution_status=ResolutionStatus.PENDING,
                )
            )
            continue

        nets_of_comp = comp_nets[uid]
        power_nets_of_comp = sorted(
            n for n in nets_of_comp if n in net_classes and net_classes[n].is_power_or_ground
        )
        shared_bus_of_comp = sorted(nets_of_comp & shared_signal_nets)

        # 7c. 仅挂在共享电源/地支路的器件 -> 显式暴露 SHARED_POWER_BRANCH 歧义（不强行分配）。
        if power_nets_of_comp:
            non_gnd_power = [
                n for n in power_nets_of_comp if net_classes[n].net_class == NetClass.POWER
            ]
            match_nets = set(non_gnd_power) if non_gnd_power else set(power_nets_of_comp)
            candidate_mids = [
                mod.module_id for mod in modules if set(mod.boundary_nets) & match_nets
            ]

            if uid in bypass_candidates:
                candidate_mids = sorted(bypass_candidates[uid])
            scored_mods: list[tuple[float, str]] = []
            for mid in candidate_mids:
                dist = (
                    _min_distance_to_group(
                        graph,
                        uid,
                        {core_anchor_by_mod[mid]}
                        if uid in bypass_candidates
                        else mod_members_map[mid],
                    )
                    if use_placement
                    else None
                )
                if dist is not None:
                    scored_mods.append((dist, mid))
            scored_mods.sort()

            shared_dist = (
                _min_distance_to_group(graph, uid, shared_set)
                if use_placement and shared_set
                else None
            )
            signals: list[EvidenceItem] = [
                EvidenceItem(
                    source=EvidenceSource.POWER_SYMBOL,
                    summary=f"仅连接到共享电源/地网络 {power_nets_of_comp}，无排他性功能信号归属",
                )
            ]
            if _component_has_net_conflict(graph, uid):
                signals.append(
                    EvidenceItem(
                        source=EvidenceSource.TOPOLOGY,
                        summary="该器件存在既有原理图-PCB 网络电气冲突，严禁自动归属，须人工核查原设计差异",
                    )
                )
            if uid in hub_wire_hints:
                hub_des = [graph.components[h].designator for h in hub_wire_hints[uid]]
                signals.append(
                    EvidenceItem(
                        source=EvidenceSource.LOCAL_WIRE,
                        summary=(
                            f"同页局部电源导线直接连接共享核心器件 {hub_des}，"
                            "建议人工裁定为共享器件 (DEFERRED_TO_SHARED)"
                        ),
                    )
                )
            if not candidate_mids and modules:
                signals.append(
                    EvidenceItem(
                        source=EvidenceSource.TOPOLOGY,
                        summary="当前电源/地支路未与任何功能模块边界相交，建议人工裁定为共享器件 (DEFERRED_TO_SHARED)",
                    )
                )

            recommended: str | None = None
            if scored_mods:
                nearest_dist, nearest_mid = scored_mods[0]
                signals.append(
                    EvidenceItem(
                        source=EvidenceSource.PCB_PROXIMITY,
                        summary=f"PCB 空间距最近模块 {nearest_mid} 约 {nearest_dist:.1f} mil",
                    )
                )
                if shared_dist is not None:
                    signals.append(
                        EvidenceItem(
                            source=EvidenceSource.PCB_PROXIMITY,
                            summary=f"PCB 空间距共享核心器件约 {shared_dist:.1f} mil",
                        )
                    )
                # 仅在既无共享枢纽局部导线指向、又无既有冲突、且确实更近功能模块时才给出模块推荐。
                if (
                    uid not in bypass_candidates
                    and uid not in hub_wire_hints
                    and not _component_has_net_conflict(graph, uid)
                    and (shared_dist is None or nearest_dist < shared_dist)
                ):
                    recommended = nearest_mid

            ambiguous_components.append(
                AmbiguousComponent(
                    component_unique_id=uid,
                    designator=comp.designator,
                    reason_code=AmbiguityReasonCode.SHARED_POWER_BRANCH,
                    candidate_module_ids=candidate_mids,
                    conflicting_signals=signals,
                    recommended_module_id=recommended,
                    resolution_status=ResolutionStatus.PENDING,
                )
            )
            continue

        # 7d. 仅连接共享信号总线且跨多个模块的器件 -> 降级为歧义待裁定。
        if shared_bus_of_comp and modules:
            bus_candidates = [
                mod.module_id for mod in modules if set(mod.boundary_nets) & set(shared_bus_of_comp)
            ]
            ambiguous_components.append(
                AmbiguousComponent(
                    component_unique_id=uid,
                    designator=comp.designator,
                    reason_code=AmbiguityReasonCode.INSUFFICIENT_EVIDENCE,
                    candidate_module_ids=bus_candidates,
                    conflicting_signals=[
                        EvidenceItem(
                            source=EvidenceSource.TOPOLOGY,
                            summary=f"仅连接共享信号总线 {shared_bus_of_comp}，归属证据不足",
                        )
                    ],
                    recommended_module_id=None,
                    resolution_status=ResolutionStatus.PENDING,
                )
            )
            continue

        # 7e. 既无局部信号连通也无电源/总线证据的孤立器件（如机械安装孔 SCREW1~4）-> unassigned。
        unassigned_ids.append(uid)

    # 8. 可选消费 LLM 展示标签建议（绝不改变拓扑归属集合）。
    modules = _apply_llm_labels(modules, suggestions)

    all_ids = sorted(graph.components.keys())
    shared_sorted = sorted(shared_set)
    unassigned_sorted = sorted(unassigned_ids)
    coverage = PartitionCoverageCheck(
        all_physical_component_ids=all_ids,
        exclusive_count=len(exclusive_assigned),
        shared_count=len(shared_sorted),
        ambiguous_count=len(ambiguous_components),
        unassigned_count=len(unassigned_sorted),
        is_disjoint_and_complete=True,
    )
    draft = ModulePartitionResult(
        partition_digest="placeholder",
        graph_digest=graph.graph_digest,
        modules=modules,
        shared_component_ids=shared_sorted,
        ambiguous_components=ambiguous_components,
        resolved_ambiguity_history=[],
        unassigned_component_ids=unassigned_sorted,
        coverage_check=coverage,
        requires_user_confirmation=bool(ambiguous_components),
    )
    return draft.model_copy(update={"partition_digest": canonical_digest(draft)})


def verify_partition_conservation(
    partition: ModulePartitionResult,
    graph: UnifiedCircuitGraph | None = None,
) -> dict[str, Any]:
    """显式执行分区四集合守恒复核，确保无重复分配、无遗漏、且与源图物理全集一致。"""
    errors: list[str] = []
    module_member_seen: dict[str, list[str]] = defaultdict(list)
    exclusive_set: set[str] = set()
    for mod in partition.modules:
        for uid in mod.member_component_ids:
            module_member_seen[uid].append(mod.module_id)
            exclusive_set.add(uid)
    dup_in_modules = {uid: mids for uid, mids in module_member_seen.items() if len(mids) > 1}
    if dup_in_modules:
        errors.append(f"模块成员重复分配: {dup_in_modules}")

    shared_set = set(partition.shared_component_ids)
    ambiguous_set = {item.component_unique_id for item in partition.ambiguous_components}
    unassigned_set = set(partition.unassigned_component_ids)

    buckets = (
        ("exclusive", exclusive_set),
        ("shared", shared_set),
        ("ambiguous", ambiguous_set),
        ("unassigned", unassigned_set),
    )
    cross_overlaps: dict[str, list[str]] = {}
    for i, (lname, lset) in enumerate(buckets):
        for rname, rset in buckets[i + 1 :]:
            inter = sorted(lset & rset)
            if inter:
                cross_overlaps[f"{lname}&{rname}"] = inter
                errors.append(f"集合 {lname} 与 {rname} 存在重叠: {inter}")

    expected_universe = set(partition.coverage_check.all_physical_component_ids)
    if graph is not None:
        graph_universe = set(graph.components.keys())
        if expected_universe != graph_universe:
            errors.append(
                f"分区记录全集与源图器件全集不一致: "
                f"missing={sorted(graph_universe - expected_universe)}, "
                f"extra={sorted(expected_universe - graph_universe)}"
            )
            expected_universe = graph_universe

    actual_union = exclusive_set | shared_set | ambiguous_set | unassigned_set
    missing_ids = sorted(expected_universe - actual_union)
    extra_ids = sorted(actual_union - expected_universe)
    if missing_ids:
        errors.append(f"存在遗漏器件: {missing_ids}")
    if extra_ids:
        errors.append(f"存在未知多余器件: {extra_ids}")

    # 校验历史裁定器件不再残留在待裁定集合中。
    resolved_ids = {item.component_unique_id for item in partition.resolved_ambiguity_history}
    still_pending = sorted(resolved_ids & ambiguous_set)
    if still_pending:
        errors.append(f"已裁定历史器件仍残留在待裁定列表中: {still_pending}")

    total_count = len(expected_universe)
    sum_count = len(exclusive_set) + len(shared_set) + len(ambiguous_set) + len(unassigned_set)
    if sum_count != total_count:
        errors.append(f"四集合计数之和 ({sum_count}) 与全集总数 ({total_count}) 不等")

    return {
        "passed": not errors,
        "total_components": total_count,
        "exclusive_count": len(exclusive_set),
        "shared_count": len(shared_set),
        "ambiguous_count": len(ambiguous_set),
        "unassigned_count": len(unassigned_set),
        "resolved_history_count": len(partition.resolved_ambiguity_history),
        "missing_component_ids": missing_ids,
        "extra_component_ids": extra_ids,
        "cross_overlaps": cross_overlaps,
        "errors": errors,
    }


def apply_ambiguity_resolution(
    partition: ModulePartitionResult,
    *,
    component_unique_id: str,
    resolution_status: ResolutionStatus,
    resolved_module_id: str | None = None,
    reviewer: str = "lead-engineer",
    note: str = "",
) -> ModulePartitionResult:
    """将工程师对单个歧义器件的人工裁定落盘到分区结果，强制重验四集合守恒并留痕历史。"""
    if resolution_status == ResolutionStatus.PENDING:
        raise ValueError("人工裁定目标状态不得仍为 PENDING")
    cleaned_reviewer = reviewer.strip()
    if not cleaned_reviewer or cleaned_reviewer.lower().startswith(_FORBIDDEN_REVIEWER_PREFIXES):
        raise ValueError(f"严禁空白或 AI/Agent 标识 ({reviewer!r}) 代替人工裁定歧义")

    target_item: AmbiguousComponent | None = None
    remaining_ambiguous: list[AmbiguousComponent] = []
    for item in partition.ambiguous_components:
        if item.component_unique_id == component_unique_id:
            target_item = item
        else:
            remaining_ambiguous.append(item)

    if target_item is None:
        raise KeyError(f"待裁定列表中不存在器件: {component_unique_id}")

    modules = list(partition.modules)
    shared = list(partition.shared_component_ids)

    if resolution_status == ResolutionStatus.RESOLVED_BY_USER:
        if not resolved_module_id:
            raise ValueError("RESOLVED_BY_USER 必须提供有效的 resolved_module_id")
        found_mod = False
        new_modules: list[ModuleCandidate] = []
        for mod in modules:
            if mod.module_id == resolved_module_id:
                found_mod = True
                new_members = sorted([*mod.member_component_ids, component_unique_id])
                new_roles = {**mod.member_roles, component_unique_id: "人工裁定归属器件"}
                new_modules.append(
                    mod.model_copy(
                        update={
                            "member_component_ids": new_members,
                            "member_roles": new_roles,
                        }
                    )
                )
            else:
                new_modules.append(mod)
        if not found_mod:
            raise KeyError(f"目标模块不存在: {resolved_module_id}")
        modules = new_modules
    elif resolution_status == ResolutionStatus.DEFERRED_TO_SHARED:
        shared = sorted([*shared, component_unique_id])
        resolved_module_id = None

    resolved_record = target_item.model_copy(
        update={
            "resolution_status": resolution_status,
            "resolved_module_id": resolved_module_id,
            "resolution_record": {
                "reviewer": cleaned_reviewer,
                "decision": resolution_status.value,
                "resolved_module_id": resolved_module_id,
                "note": note,
            },
        }
    )

    exclusive_count = sum(len(mod.member_component_ids) for mod in modules)
    coverage = PartitionCoverageCheck(
        all_physical_component_ids=list(partition.coverage_check.all_physical_component_ids),
        exclusive_count=exclusive_count,
        shared_count=len(shared),
        ambiguous_count=len(remaining_ambiguous),
        unassigned_count=len(partition.unassigned_component_ids),
        is_disjoint_and_complete=True,
    )
    draft = ModulePartitionResult(
        partition_digest="placeholder",
        graph_digest=partition.graph_digest,
        modules=modules,
        shared_component_ids=shared,
        ambiguous_components=remaining_ambiguous,
        resolved_ambiguity_history=[*partition.resolved_ambiguity_history, resolved_record],
        unassigned_component_ids=list(partition.unassigned_component_ids),
        coverage_check=coverage,
        requires_user_confirmation=bool(remaining_ambiguous),
    )
    final_partition = draft.model_copy(update={"partition_digest": canonical_digest(draft)})
    conservation = verify_partition_conservation(final_partition)
    if not conservation["passed"]:
        raise ValueError(f"人工裁定后集合守恒检查失败: {conservation['errors']}")
    return final_partition


def apply_ambiguity_resolutions(
    partition: ModulePartitionResult,
    decisions: list[dict[str, Any]],
    *,
    reviewer: str = "lead-engineer",
    graph: UnifiedCircuitGraph | None = None,
) -> tuple[ModulePartitionResult, dict[str, Any]]:
    """批量应用工程师人工裁定，并在每次裁定及批次结束后执行完整集合守恒复核。"""
    current = partition
    for entry in decisions:
        uid = str(entry["component_unique_id"])
        status_raw = entry["resolution_status"]
        status = (
            status_raw
            if isinstance(status_raw, ResolutionStatus)
            else ResolutionStatus(str(status_raw))
        )
        resolved_mid = entry.get("resolved_module_id")
        note = str(entry.get("note", ""))
        item_reviewer = str(entry.get("reviewer") or reviewer)
        current = apply_ambiguity_resolution(
            current,
            component_unique_id=uid,
            resolution_status=status,
            resolved_module_id=str(resolved_mid) if resolved_mid is not None else None,
            reviewer=item_reviewer,
            note=note,
        )
    conservation = verify_partition_conservation(current, graph=graph)
    if not conservation["passed"]:
        raise ValueError(f"批量人工裁定后集合守恒复核失败: {conservation['errors']}")
    return current, conservation


def build_confirmation_checklist(
    partition: ModulePartitionResult,
    graph: UnifiedCircuitGraph | None = None,
) -> list[dict[str, Any]]:
    """导出面向工程师审阅的结构化待人工确认清单（仅包含 PENDING 歧义项，绝不自动裁定）。"""
    if graph is not None:
        from .analysis import analyze_ambiguous_components

        detailed = analyze_ambiguous_components(graph, partition)
        return [item.to_checklist_dict() for item in detailed]

    checklist: list[dict[str, Any]] = []
    for item in partition.ambiguous_components:
        checklist.append(
            {
                "component_unique_id": item.component_unique_id,
                "designator": item.designator,
                "reason_code": item.reason_code.value,
                "candidate_module_ids": list(item.candidate_module_ids),
                "recommended_module_id": item.recommended_module_id,
                "conflicting_signals": [sig.summary for sig in item.conflicting_signals],
                "allowed_decisions": [
                    ResolutionStatus.RESOLVED_BY_USER.value,
                    ResolutionStatus.DEFERRED_TO_SHARED.value,
                ],
            }
        )
    return checklist
