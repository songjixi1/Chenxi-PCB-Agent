"""模块独立拓扑子图、多枢纽耦合路径追踪与歧义器件 8 要素可解释分析（跨界仅出纯数据结构）。"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import asdict, dataclass
from typing import Any

import networkx as nx  # type: ignore[import-untyped]

from contracts import (
    AmbiguityReasonCode,
    AmbiguousComponent,
    EndpointMatchState,
    ModuleCandidate,
    ModulePartitionResult,
    NetClass,
    ResolutionStatus,
    UnifiedCircuitGraph,
)

from .net_classifier import classify_nets


@dataclass(frozen=True, slots=True)
class SubgraphNode:
    """独立拓扑子图中的单个物理器件节点。"""

    unique_id: str
    designator: str
    value: str | None
    device_uuid: str | None
    footprint_uuid: str | None
    role_in_module: str
    pin_count: int
    schematic_pages: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SubgraphEdge:
    """独立拓扑子图中的器件连接边（来源为私有信号网或同页局部导线）。"""

    source_uid: str
    source_designator: str
    target_uid: str
    target_designator: str
    net_name: str
    via: str  # "INTERNAL_SIGNAL" | "LOCAL_POWER_WIRE"


@dataclass(frozen=True, slots=True)
class ModuleSubgraph:
    """单个功能模块实例的独立拓扑子图（不含 NetworkX 对象）。"""

    module_id: str
    name: str
    family_id: str | None
    module_role: str
    anchor_component_ids: tuple[str, ...]
    anchor_designators: tuple[str, ...]
    nodes: tuple[SubgraphNode, ...]
    edges: tuple[SubgraphEdge, ...]
    internal_nets: tuple[str, ...]
    boundary_nets: tuple[str, ...]
    power_boundary_nets: tuple[str, ...]
    signal_boundary_nets: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ModuleFamilySummary:
    """重复功能模块族与其下属独立实例列表。"""

    family_id: str
    instance_count: int
    instances: tuple[ModuleSubgraph, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class AnchorCouplingPath:
    """同一模块族两个实例锚点之间在原始信号图中的耦合路径证据。"""

    left_module_id: str
    left_anchor_designator: str
    right_module_id: str
    right_anchor_designator: str
    via_hub_designators: tuple[str, ...]
    via_hub_uids: tuple[str, ...]
    path_steps: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FamilyCouplingTrace:
    """模块族跨实例耦合根因追踪报告（区分私有器件、共享枢纽与公共电源）。"""

    family_id: str
    instance_module_ids: tuple[str, ...]
    anchor_designators: tuple[str, ...]
    coupling_hubs: tuple[dict[str, Any], ...]
    shared_power_nets: tuple[str, ...]
    sample_anchor_paths: tuple[AnchorCouplingPath, ...]
    channel_private_component_ids: dict[str, list[str]]
    shared_hub_component_ids: tuple[str, ...]
    common_power_component_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class PinNetEvidence:
    """歧义器件的逐引脚网络与接触证据。"""

    pin_key: str
    pin_number: str | None
    pin_name: str | None
    resolved_net: str | None
    net_class: str
    contact_state: str
    net_conflict: bool


@dataclass(frozen=True, slots=True)
class LocalWireRelation:
    """歧义器件参与的局部导线分支及其直连邻居归属。"""

    branch_key: str
    page_name: str
    explicit_net_name: str | None
    neighbor_details: tuple[dict[str, Any], ...]


@dataclass(frozen=True, slots=True)
class CandidateModuleEvidence:
    """单个候选模块的匹配与 PCB 空间距离证据。"""

    module_id: str
    name: str
    family_id: str | None
    module_role: str
    anchor_designators: tuple[str, ...]
    shared_nets: tuple[str, ...]
    pcb_min_distance_mil: float | None


@dataclass(frozen=True, slots=True)
class AmbiguityAnalysisItem:
    """单个歧义器件的 8 要素可解释专项分析记录。"""

    # 1. 器件身份
    component_unique_id: str
    designator: str
    value: str | None
    device_uuid: str | None
    footprint_uuid: str | None
    schematic_pages: tuple[str, ...]
    # 2. 原理图连接证据
    schematic_connection_evidence: tuple[str, ...]
    has_preexisting_net_conflict: bool
    # 3. 引脚网络
    pin_nets: tuple[PinNetEvidence, ...]
    # 4. 局部导线关系
    local_wire_relations: tuple[LocalWireRelation, ...]
    # 5. 所属模块候选
    candidate_modules: tuple[CandidateModuleEvidence, ...]
    # 6. 与其他候选模块的冲突原因
    reason_code: str
    conflict_reasons: tuple[str, ...]
    # 7. 推荐处理方式
    recommended_action: str  # "RESOLVED_BY_USER" | "DEFERRED_TO_SHARED" | "MANUAL_INVESTIGATION"
    recommended_module_id: str | None
    recommendation_summary: str
    # 8. 置信度及其依据
    confidence: float
    confidence_basis: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_checklist_dict(self) -> dict[str, Any]:
        """兼容 build_confirmation_checklist 字段并补充完整 8 要素可解释明细。"""
        return {
            "component_unique_id": self.component_unique_id,
            "designator": self.designator,
            "value": self.value,
            "device_uuid": self.device_uuid,
            "footprint_uuid": self.footprint_uuid,
            "schematic_pages": list(self.schematic_pages),
            "reason_code": self.reason_code,
            "candidate_module_ids": [c.module_id for c in self.candidate_modules],
            "candidate_modules": [asdict(c) for c in self.candidate_modules],
            "recommended_module_id": self.recommended_module_id,
            "recommended_action": self.recommended_action,
            "recommendation_summary": self.recommendation_summary,
            "confidence": self.confidence,
            "confidence_basis": list(self.confidence_basis),
            "schematic_connection_evidence": list(self.schematic_connection_evidence),
            "has_preexisting_net_conflict": self.has_preexisting_net_conflict,
            "pin_nets": [asdict(p) for p in self.pin_nets],
            "local_wire_relations": [asdict(w) for w in self.local_wire_relations],
            "conflicting_signals": list(self.conflict_reasons),
            "allowed_decisions": [
                ResolutionStatus.RESOLVED_BY_USER.value,
                ResolutionStatus.DEFERRED_TO_SHARED.value,
            ],
        }


def _doc_name_map(graph: UnifiedCircuitGraph) -> dict[str, str]:
    return {doc.doc_uuid: doc.doc_name for doc in graph.documents}


def _pcb_distance(graph: UnifiedCircuitGraph, uid_a: str, uid_b: str) -> float | None:
    pa = graph.pcb_placements.get(uid_a)
    pb = graph.pcb_placements.get(uid_b)
    if pa is None or pb is None:
        return None
    return round(math.hypot(pa.x_mil - pb.x_mil, pa.y_mil - pb.y_mil), 2)


def _min_distance_to_members(
    graph: UnifiedCircuitGraph,
    uid: str,
    members: list[str] | set[str],
) -> float | None:
    dists = [d for m in members if (d := _pcb_distance(graph, uid, m)) is not None]
    return min(dists) if dists else None


def extract_module_subgraphs(
    graph: UnifiedCircuitGraph,
    partition: ModulePartitionResult,
) -> tuple[list[ModuleSubgraph], list[ModuleFamilySummary]]:
    """导出全部功能模块的独立拓扑子图，并按 family_id 聚合模块族与实例结构。"""
    doc_names = _doc_name_map(graph)
    net_classes = classify_nets(graph)
    pin_counts: dict[str, int] = defaultdict(int)
    for pin in graph.pins.values():
        pin_counts[pin.component_unique_id] += 1

    net_comps: dict[str, set[str]] = {}
    for nkey, net in graph.nets.items():
        net_comps[nkey] = {
            graph.pins[pk].component_unique_id
            for pk in net.pin_keys
            if pk in graph.pins and graph.pins[pk].component_unique_id in graph.components
        }

    subgraphs: list[ModuleSubgraph] = []
    by_family: dict[str, list[ModuleSubgraph]] = defaultdict(list)

    for mod in partition.modules:
        mset = set(mod.member_component_ids)
        nodes = tuple(
            SubgraphNode(
                unique_id=uid,
                designator=graph.components[uid].designator,
                value=graph.components[uid].value,
                device_uuid=graph.components[uid].device_uuid,
                footprint_uuid=graph.components[uid].footprint_uuid,
                role_in_module=mod.member_roles.get(uid, "外围协同器件"),
                pin_count=pin_counts.get(uid, 0),
                schematic_pages=tuple(
                    doc_names.get(du, du) for du in graph.components[uid].schematic_doc_uuids
                ),
            )
            for uid in sorted(
                mod.member_component_ids, key=lambda u: graph.components[u].designator
            )
            if uid in graph.components
        )

        edge_seen: set[tuple[str, str, str, str]] = set()
        edges: list[SubgraphEdge] = []
        # 1. 模块内部私有信号网边。
        for nkey in sorted(mod.internal_nets):
            net_name = graph.nets[nkey].net_name if nkey in graph.nets else nkey
            in_comps = sorted(net_comps.get(nkey, set()) & mset)
            for i, u in enumerate(in_comps):
                for v in in_comps[i + 1 :]:
                    ekey = (u, v, net_name, "INTERNAL_SIGNAL")
                    if ekey not in edge_seen:
                        edge_seen.add(ekey)
                        edges.append(
                            SubgraphEdge(
                                source_uid=u,
                                source_designator=graph.components[u].designator,
                                target_uid=v,
                                target_designator=graph.components[v].designator,
                                net_name=net_name,
                                via="INTERNAL_SIGNAL",
                            )
                        )

        # 2. 同页局部非地电源导线边（解释通道去耦电容附着路径）。
        for br in graph.local_wires.values():
            br_uids = sorted(
                {
                    graph.pins[pk].component_unique_id
                    for pk in br.connected_pin_keys
                    if pk in graph.pins and graph.pins[pk].component_unique_id in mset
                }
            )
            if len(br_uids) < 2:
                continue
            bnet = br.explicit_net_name or ""
            if bnet and bnet in net_classes and net_classes[bnet].net_class == NetClass.POWER:
                for i, u in enumerate(br_uids):
                    for v in br_uids[i + 1 :]:
                        ekey = (u, v, bnet, "LOCAL_POWER_WIRE")
                        if ekey not in edge_seen:
                            edge_seen.add(ekey)
                            edges.append(
                                SubgraphEdge(
                                    source_uid=u,
                                    source_designator=graph.components[u].designator,
                                    target_uid=v,
                                    target_designator=graph.components[v].designator,
                                    net_name=bnet,
                                    via="LOCAL_POWER_WIRE",
                                )
                            )

        power_boundary = tuple(
            sorted(
                nk
                for nk in mod.boundary_nets
                if nk in net_classes and net_classes[nk].is_power_or_ground
            )
        )
        signal_boundary = tuple(
            sorted(
                nk
                for nk in mod.boundary_nets
                if nk not in net_classes or not net_classes[nk].is_power_or_ground
            )
        )

        sg = ModuleSubgraph(
            module_id=mod.module_id,
            name=mod.name,
            family_id=mod.family_id,
            module_role=mod.module_role.value,
            anchor_component_ids=tuple(mod.anchor_component_ids),
            anchor_designators=tuple(
                graph.components[u].designator
                for u in mod.anchor_component_ids
                if u in graph.components
            ),
            nodes=nodes,
            edges=tuple(edges),
            internal_nets=tuple(mod.internal_nets),
            boundary_nets=tuple(mod.boundary_nets),
            power_boundary_nets=power_boundary,
            signal_boundary_nets=signal_boundary,
        )
        subgraphs.append(sg)
        if mod.family_id is not None:
            by_family[mod.family_id].append(sg)

    families = [
        ModuleFamilySummary(
            family_id=fid,
            instance_count=len(items),
            instances=tuple(items),
        )
        for fid, items in sorted(by_family.items())
    ]
    return subgraphs, families


def trace_family_coupling_paths(
    graph: UnifiedCircuitGraph,
    partition: ModulePartitionResult,
    *,
    family_id: str | None = None,
) -> list[FamilyCouplingTrace]:
    """追踪重复模块族各实例锚点之间的耦合枢纽、信号路径与公共电源域，客观还原合并根因。"""
    net_classes = classify_nets(graph)
    doc_names = _doc_name_map(graph)

    # 构建未剥离共享枢纽前的完整非电源/地信号连通图，用于追踪跨通道耦合路径。
    full_sig = nx.Graph()
    for uid in graph.components:
        full_sig.add_node(uid)
    for nkey, ncls in net_classes.items():
        if ncls.is_power_or_ground:
            continue
        net = graph.nets[nkey]
        uids = sorted(
            {
                graph.pins[pk].component_unique_id
                for pk in net.pin_keys
                if pk in graph.pins and graph.pins[pk].component_unique_id in graph.components
            }
        )
        for i, u in enumerate(uids):
            for v in uids[i + 1 :]:
                if full_sig.has_edge(u, v):
                    full_sig.edges[u, v]["nets"].add(net.net_name or nkey)
                else:
                    full_sig.add_edge(u, v, nets={net.net_name or nkey})

    by_family: dict[str, list[ModuleCandidate]] = defaultdict(list)
    for mod in partition.modules:
        if mod.family_id is not None and (family_id is None or mod.family_id == family_id):
            by_family[mod.family_id].append(mod)

    shared_set = set(partition.shared_component_ids)
    # 识别公共电源模块器件（ModuleRole.SHARED_POWER / PROTECTION + 共享电源器件）。
    common_power_uids: set[str] = set()
    for mod in partition.modules:
        if mod.module_role.value in ("SHARED_POWER", "PROTECTION"):
            common_power_uids.update(mod.member_component_ids)
    for uid in shared_set:
        comp = graph.components.get(uid)
        if comp is not None:
            comp_nets = {
                p.resolved_net
                for p in graph.pins.values()
                if p.component_unique_id == uid and p.resolved_net
            }
            if comp_nets and all(
                nk in net_classes and net_classes[nk].is_power_or_ground for nk in comp_nets
            ):
                common_power_uids.add(uid)

    traces: list[FamilyCouplingTrace] = []
    for fid, mods in sorted(by_family.items()):
        if len(mods) < 2:
            continue
        family_member_to_mod: dict[str, str] = {
            uid: mod.module_id for mod in mods for uid in mod.member_component_ids
        }
        # 找出与 >=2 个同族实例存在信号边直接相连的跨通道共享枢纽。
        hub_touched_mods: dict[str, set[str]] = defaultdict(set)
        hub_coupling_nets: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))

        for hub_uid in sorted(graph.components.keys()):
            if hub_uid in family_member_to_mod:
                continue
            for nbr in full_sig.neighbors(hub_uid):
                if nbr in family_member_to_mod:
                    tmid = family_member_to_mod[nbr]
                    hub_touched_mods[hub_uid].add(tmid)
                    hub_coupling_nets[hub_uid][tmid].extend(
                        sorted(full_sig.edges[hub_uid, nbr]["nets"])
                    )

        coupling_hubs_info: list[dict[str, Any]] = []
        coupling_hub_uids: list[str] = []
        for hub_uid, touched in sorted(
            hub_touched_mods.items(),
            key=lambda kv: (-len(kv[1]), graph.components[kv[0]].designator),
        ):
            if len(touched) < 2:
                continue
            coupling_hub_uids.append(hub_uid)
            comp = graph.components[hub_uid]
            coupling_hubs_info.append(
                {
                    "unique_id": hub_uid,
                    "designator": comp.designator,
                    "value": comp.value,
                    "schematic_pages": [doc_names.get(d, d) for d in comp.schematic_doc_uuids],
                    "connected_instance_count": len(touched),
                    "connected_module_ids": sorted(touched),
                    "coupling_nets_by_module": {
                        mid: sorted(set(nets))
                        for mid, nets in sorted(hub_coupling_nets[hub_uid].items())
                    },
                    "in_shared_component_ids": hub_uid in shared_set,
                }
            )

        # 追踪所有同族实例锚点对之间的代表性耦合路径（逐一遮蔽主枢纽，展现双连通并行耦合路径）。
        sample_paths: list[AnchorCouplingPath] = []
        anchors = [
            (mod.module_id, mod.anchor_component_ids[0]) for mod in mods if mod.anchor_component_ids
        ]
        # 同时展示全信号图最短路径和移去首要枢纽后的次级耦合路径。
        search_graphs: list[tuple[str, nx.Graph]] = [("全信号图", full_sig)]
        if coupling_hub_uids:
            g_no_primary = full_sig.copy()
            g_no_primary.remove_node(coupling_hub_uids[0])
            search_graphs.append(
                (
                    f"移去首要枢纽({graph.components[coupling_hub_uids[0]].designator})后",
                    g_no_primary,
                )
            )

        seen_path_sigs: set[tuple[str, str, tuple[str, ...]]] = set()
        for _, g_ref in search_graphs:
            for i, (mid_a, anc_a) in enumerate(anchors):
                for mid_b, anc_b in anchors[i + 1 :]:
                    if (
                        anc_a not in g_ref
                        or anc_b not in g_ref
                        or not nx.has_path(g_ref, anc_a, anc_b)
                    ):
                        continue
                    path = nx.shortest_path(g_ref, anc_a, anc_b)
                    via_uids = tuple(u for u in path[1:-1] if u not in family_member_to_mod)
                    psig = (mid_a, mid_b, via_uids)
                    if psig in seen_path_sigs:
                        continue
                    seen_path_sigs.add(psig)
                    steps = []
                    for x, y in zip(path, path[1:], strict=False):
                        enets = "/".join(sorted(g_ref.edges[x, y]["nets"])[:3])
                        steps.append(
                            f"{graph.components[x].designator} --[{enets}]--> {graph.components[y].designator}"
                        )
                    sample_paths.append(
                        AnchorCouplingPath(
                            left_module_id=mid_a,
                            left_anchor_designator=graph.components[anc_a].designator,
                            right_module_id=mid_b,
                            right_anchor_designator=graph.components[anc_b].designator,
                            via_hub_designators=tuple(
                                graph.components[u].designator for u in via_uids
                            ),
                            via_hub_uids=via_uids,
                            path_steps=tuple(steps),
                        )
                    )

        # 统计各实例共同连接的公共电源/地网络。
        power_net_sets = [
            {
                nk
                for nk in mod.boundary_nets
                if nk in net_classes and net_classes[nk].is_power_or_ground
            }
            for mod in mods
        ]
        shared_power = tuple(sorted(set.intersection(*power_net_sets))) if power_net_sets else ()

        traces.append(
            FamilyCouplingTrace(
                family_id=fid,
                instance_module_ids=tuple(mod.module_id for mod in mods),
                anchor_designators=tuple(
                    graph.components[mod.anchor_component_ids[0]].designator
                    for mod in mods
                    if mod.anchor_component_ids
                ),
                coupling_hubs=tuple(coupling_hubs_info),
                shared_power_nets=shared_power,
                sample_anchor_paths=tuple(sample_paths),
                channel_private_component_ids={
                    mod.module_id: list(mod.member_component_ids) for mod in mods
                },
                shared_hub_component_ids=tuple(sorted(shared_set - common_power_uids)),
                common_power_component_ids=tuple(sorted(common_power_uids)),
            )
        )
    return traces


def analyze_ambiguous_components(
    graph: UnifiedCircuitGraph,
    partition: ModulePartitionResult,
    *,
    component_unique_ids: list[str] | None = None,
    use_placement: bool = True,
) -> list[AmbiguityAnalysisItem]:
    """为待人工确认（或指定清单）器件生成满足 8 要素要求的可解释歧义分析。"""
    if len({(p.x_mil, p.y_mil) for p in graph.pcb_placements.values()}) != len(
        graph.pcb_placements
    ):
        use_placement = False
    doc_names = _doc_name_map(graph)
    net_classes = classify_nets(graph)
    mod_by_id: dict[str, ModuleCandidate] = {m.module_id: m for m in partition.modules}
    uid_to_owner: dict[str, str] = {}
    for mod in partition.modules:
        for uid in mod.member_component_ids:
            uid_to_owner[uid] = f"模块 {mod.module_id} ({mod.name})"
    for uid in partition.shared_component_ids:
        uid_to_owner[uid] = "共享保护器件 (SHARED)"
    for uid in partition.unassigned_component_ids:
        uid_to_owner[uid] = "未分配器件 (UNASSIGNED)"
    for amb in partition.ambiguous_components:
        uid_to_owner[amb.component_unique_id] = f"待确认歧义 ({amb.reason_code.value})"

    amb_by_uid: dict[str, AmbiguousComponent] = {
        a.component_unique_id: a for a in partition.ambiguous_components
    }
    target_uids = (
        list(component_unique_ids)
        if component_unique_ids is not None
        else [a.component_unique_id for a in partition.ambiguous_components]
    )

    pins_by_comp: dict[str, list[Any]] = defaultdict(list)
    for pin in graph.pins.values():
        pins_by_comp[pin.component_unique_id].append(pin)

    conflict_pads_by_comp: dict[str, list[Any]] = defaultdict(list)
    for pad in graph.pads.values():
        if pad.match_state == EndpointMatchState.CONFLICT:
            conflict_pads_by_comp[pad.component_unique_id].append(pad)

    net_comps: dict[str, set[str]] = {}
    for nkey, net in graph.nets.items():
        net_comps[nkey] = {
            graph.pins[pk].component_unique_id
            for pk in net.pin_keys
            if pk in graph.pins and graph.pins[pk].component_unique_id in graph.components
        }

    shared_set = set(partition.shared_component_ids)
    results: list[AmbiguityAnalysisItem] = []

    for uid in target_uids:
        comp = graph.components.get(uid)
        if comp is None:
            continue
        amb_record = amb_by_uid.get(uid)
        pages = tuple(doc_names.get(d, d) for d in comp.schematic_doc_uuids)

        # 3. 逐引脚网络证据。
        comp_pins = sorted(
            pins_by_comp.get(uid, []),
            key=lambda p: (p.pin_number or "", p.pin_id),
        )
        pin_evidences: list[PinNetEvidence] = []
        connected_nets: set[str] = set()
        has_conflict = False
        for pin in comp_pins:
            rnet = pin.resolved_net
            if rnet:
                connected_nets.add(rnet)
            ncls_label = (
                net_classes[rnet].net_class.value
                if rnet and rnet in net_classes
                else ("EMPTY" if not rnet else NetClass.UNKNOWN.value)
            )
            if pin.net_conflict:
                has_conflict = True
            pin_evidences.append(
                PinNetEvidence(
                    pin_key=pin.pin_key,
                    pin_number=pin.pin_number,
                    pin_name=pin.pin_name,
                    resolved_net=rnet,
                    net_class=ncls_label,
                    contact_state=pin.contact_state.value,
                    net_conflict=pin.net_conflict,
                )
            )

        # 4. 局部导线关系。
        wire_relations: list[LocalWireRelation] = []
        wire_shared_hubs: set[str] = set()
        wire_mod_hits: set[str] = set()
        for br in sorted(graph.local_wires.values(), key=lambda b: b.branch_key):
            br_uids = {
                graph.pins[pk].component_unique_id
                for pk in br.connected_pin_keys
                if pk in graph.pins and graph.pins[pk].component_unique_id in graph.components
            }
            if uid not in br_uids or len(br_uids) < 2:
                continue
            nbr_details = []
            for other in sorted(br_uids - {uid}, key=lambda x: graph.components[x].designator):
                owner = uid_to_owner.get(other, "未知")
                if other in shared_set:
                    wire_shared_hubs.add(other)
                for mid, mod in mod_by_id.items():
                    if other in mod.member_component_ids:
                        wire_mod_hits.add(mid)
                nbr_details.append(
                    {
                        "unique_id": other,
                        "designator": graph.components[other].designator,
                        "owner": owner,
                    }
                )
            wire_relations.append(
                LocalWireRelation(
                    branch_key=br.branch_key,
                    page_name=doc_names.get(br.page_doc_uuid, br.page_doc_uuid),
                    explicit_net_name=br.explicit_net_name,
                    neighbor_details=tuple(nbr_details),
                )
            )

        # 2. 原理图连接证据。
        sig_nets = sorted(
            nk
            for nk in connected_nets
            if nk in net_classes and not net_classes[nk].is_power_or_ground
        )
        pwr_nets = sorted(
            nk for nk in connected_nets if nk in net_classes and net_classes[nk].is_power_or_ground
        )
        sch_evidences: list[str] = [
            f"位于原理图页 {list(pages)}，共 {len(comp_pins)} 个引脚",
            f"连接电源/地网络: {pwr_nets if pwr_nets else '无'}；连接信号网络: {sig_nets if sig_nets else '无'}",
        ]
        if sig_nets:
            sig_nbrs = sorted(
                {
                    graph.components[other].designator
                    for nk in sig_nets
                    for other in net_comps.get(nk, set())
                    if other != uid and other in graph.components
                }
            )
            sch_evidences.append(f"信号网络拓扑直连邻居: {sig_nbrs[:12]}")
        pad_conflicts = conflict_pads_by_comp.get(uid, [])
        if pad_conflicts:
            has_conflict = True
        if has_conflict:
            conflict_pins = [p.pin_number or p.pin_id for p in comp_pins if p.net_conflict]
            conflict_pad_desc = [
                f"焊盘 {pad.pad_number or pad.pad_id}(PCB网={pad.pcb_net!r})"
                for pad in pad_conflicts
            ]
            sch_evidences.append(
                f"警告：存在既有电气网络冲突（引脚冲突={conflict_pins}, "
                f"原理图-PCB 焊盘冲突={conflict_pad_desc}），严禁自动静默修复"
            )
        if not wire_relations:
            sch_evidences.append("未在同页局部导线分支 (LocalWireBranch) 中与其他实体器件直接共线")

        # 5. 所属模块候选及 PCB 距离。
        cand_mids = list(amb_record.candidate_module_ids) if amb_record is not None else []
        if not cand_mids and wire_mod_hits:
            cand_mids = sorted(wire_mod_hits)
        cand_evidences: list[CandidateModuleEvidence] = []
        for mid in cand_mids:
            cand_mod = mod_by_id.get(mid)
            if cand_mod is None:
                continue
            shared_nets = tuple(sorted(connected_nets & set(cand_mod.boundary_nets)))
            dist = (
                _min_distance_to_members(graph, uid, cand_mod.member_component_ids)
                if use_placement
                else None
            )
            cand_evidences.append(
                CandidateModuleEvidence(
                    module_id=cand_mod.module_id,
                    name=cand_mod.name,
                    family_id=cand_mod.family_id,
                    module_role=cand_mod.module_role.value,
                    anchor_designators=tuple(
                        graph.components[a].designator
                        for a in cand_mod.anchor_component_ids
                        if a in graph.components
                    ),
                    shared_nets=shared_nets,
                    pcb_min_distance_mil=dist,
                )
            )

        # 6/7/8. 冲突原因、推荐处理方式与置信度依据。
        reason_code = (
            amb_record.reason_code.value
            if amb_record is not None
            else (
                "RESOLVED_NON_AMBIGUOUS"
                if uid not in amb_by_uid
                else AmbiguityReasonCode.INSUFFICIENT_EVIDENCE.value
            )
        )
        conflict_reasons = (
            [sig.summary for sig in amb_record.conflicting_signals]
            if amb_record is not None
            else [f"当前分区已归属至：{uid_to_owner.get(uid, '未知')}"]
        )

        shared_dist = (
            _min_distance_to_members(graph, uid, shared_set)
            if use_placement and shared_set
            else None
        )
        recommended_mid = amb_record.recommended_module_id if amb_record is not None else None
        confidence_basis: list[str] = []

        if has_conflict:
            rec_action = "MANUAL_INVESTIGATION"
            rec_summary = (
                "存在既有原理图-PCB 电气冲突，须由工程师先核对原图差异后再决定归属"
                "（默认可暂按 DEFERRED_TO_SHARED 保护不移动）"
            )
            confidence = 0.25
            confidence_basis.append("存在既有引脚网络冲突，降低自动推荐置信度并禁止静默修复")
        elif (
            amb_record is not None
            and amb_record.reason_code == AmbiguityReasonCode.SCH_PCB_CONFLICT
        ):
            rec_action = ResolutionStatus.RESOLVED_BY_USER.value
            rec_summary = (
                f"推荐优先按原理图局部导线归属至 {recommended_mid}，"
                "但需工程师确认原 PCB 上就近布局意图是否需要随通道迁移"
            )
            confidence = 0.62
            confidence_basis.append("原理图同页局部电源导线具备明确排他指向 (+0.35)")
            confidence_basis.append(
                "PCB 物理距离显著偏向另一同类通道，存在真实 SCH/PCB 冲突 (-0.25)"
            )
        elif (
            amb_record is not None
            and amb_record.reason_code == AmbiguityReasonCode.MULTI_MODULE_BRIDGE
        ):
            rec_action = ResolutionStatus.DEFERRED_TO_SHARED.value
            rec_summary = (
                "器件在信号拓扑上桥接多个独立模块，推荐裁定为共享器件 (DEFERRED_TO_SHARED) 保持不动"
            )
            confidence = 0.72
            confidence_basis.append(f"信号拓扑直接桥接 {len(cand_evidences)} 个功能模块")
        elif wire_shared_hubs and not wire_mod_hits:
            hub_des = [graph.components[h].designator for h in sorted(wire_shared_hubs)]
            rec_action = ResolutionStatus.DEFERRED_TO_SHARED.value
            rec_summary = (
                f"局部导线直接服务于共享核心器件 {hub_des}，"
                "强烈建议裁定为共享器件 (DEFERRED_TO_SHARED)"
            )
            confidence = 0.85
            confidence_basis.append(f"同页局部导线直连共享核心 {hub_des}")
            if shared_dist is not None:
                confidence_basis.append(f"PCB 距共享核心约 {shared_dist:.1f} mil")
        elif recommended_mid is not None:
            rec_action = ResolutionStatus.RESOLVED_BY_USER.value
            rec_summary = (
                f"仅挂共享电源/地支路且无排他局部导线，PCB 物理空间最接近 {recommended_mid}，"
                "建议工程师核对就近去耦意图后决定归入该模块或 DEFERRED_TO_SHARED"
            )
            confidence = 0.48
            confidence_basis.append(
                "缺少排他性信号或同页局部导线证据，仅依赖 PCB 空间邻近，置信度保守低于 0.5"
            )
        else:
            rec_action = ResolutionStatus.DEFERRED_TO_SHARED.value
            rec_summary = (
                "无排他性功能模块导线证据，建议裁定为公共/共享电源器件 (DEFERRED_TO_SHARED)"
            )
            confidence = 0.70
            confidence_basis.append("仅挂接全局电源/地网络且未局部直连任何单一功能模块")
            if shared_dist is not None:
                confidence_basis.append(f"PCB 距共享电源/主控核心约 {shared_dist:.1f} mil")

        results.append(
            AmbiguityAnalysisItem(
                component_unique_id=uid,
                designator=comp.designator,
                value=comp.value,
                device_uuid=comp.device_uuid,
                footprint_uuid=comp.footprint_uuid,
                schematic_pages=pages,
                schematic_connection_evidence=tuple(sch_evidences),
                has_preexisting_net_conflict=has_conflict,
                pin_nets=tuple(pin_evidences),
                local_wire_relations=tuple(wire_relations),
                candidate_modules=tuple(cand_evidences),
                reason_code=reason_code,
                conflict_reasons=tuple(conflict_reasons),
                recommended_action=rec_action,
                recommended_module_id=recommended_mid,
                recommendation_summary=rec_summary,
                confidence=confidence,
                confidence_basis=tuple(confidence_basis),
            )
        )

    return results
