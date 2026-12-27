"""从已分区的物理实体和已核对的信号端点建立布局组，不回写模块裁定。"""

from collections import defaultdict
from dataclasses import dataclass

import contracts as c


@dataclass(frozen=True)
class Group:
    key: str
    parent: str
    anchor: str
    members: tuple[str, ...]


@dataclass(frozen=True)
class Link:
    key: str
    endpoints: tuple[str, ...]
    resource: bool
    reliable: bool


@dataclass(frozen=True)
class Topology:
    groups: tuple[Group, ...]
    links: tuple[Link, ...]
    owners: dict[str, str]
    protected: dict[str, str]
    external: dict[str, tuple[str, ...]]
    pending: dict[str, tuple[str, ...]]


def _links(graph: c.UnifiedCircuitGraph) -> tuple[Link, ...]:
    links = []
    for key, net in sorted(graph.nets.items()):
        if net.is_explicit_empty:
            continue
        pins = [graph.pins[k] for k in net.pin_keys if k in graph.pins]
        pads = [graph.pads[k] for k in net.pad_keys if k in graph.pads]
        logical = {p.component_unique_id for p in pins}
        physical = {p.component_unique_id for p in pads}
        # 电源符号即足以保护公共资源，不凭扇出或网名序号猜测电源类别。
        resource = bool(net.power_symbol_names) or net.net_class in (
            c.NetClass.POWER,
            c.NetClass.GROUND,
        )
        reliable = (
            bool(net.net_name)
            and not net.has_conflict
            and not net.has_missing_evidence
            and len(pins) == len(net.pin_keys)
            and len(pads) == len(net.pad_keys)
            and logical == physical
            and {pk for pad in pads for pk in pad.matched_pin_keys} == set(net.pin_keys)
            and all(
                pad.matched_pin_keys
                and all(
                    pk in graph.pins
                    and graph.pins[pk].component_unique_id == pad.component_unique_id
                    for pk in pad.matched_pin_keys
                )
                for pad in pads
            )
            and logical <= graph.components.keys()
            and all(
                not p.net_conflict and not p.geometry_conflict and p.resolved_net == net.net_name
                for p in pins
            )
            and all(
                p.match_state == c.EndpointMatchState.MATCHED and p.pcb_net == net.net_name
                for p in pads
            )
        )
        links.append(Link(key, tuple(sorted(logical | physical)), resource, reliable))
    return tuple(links)


def build_topology(
    graph: c.UnifiedCircuitGraph,
    partition: c.ModulePartitionResult,
    anchor_value: str | None,
) -> Topology:
    """默认使用分区。指定型号时只保留同一父模块中独占一个锚点的直接信号邻居。"""
    if (
        partition.graph_digest != graph.graph_digest
        or graph.graph_digest != c.canonical_digest(graph)
        or partition.partition_digest != c.canonical_digest(partition)
        or set(partition.coverage_check.all_physical_component_ids) != graph.components.keys()
    ):
        raise ValueError("分区或图摘要、物理实体全集不一致")
    c.ModulePartitionResult.model_validate(partition.model_dump())
    links = _links(graph)
    owners = {u: m.module_id for m in partition.modules for u in m.member_component_ids}
    protected = {u: "共享器件" for u in partition.shared_component_ids}
    protected.update({a.component_unique_id: "归属歧义" for a in partition.ambiguous_components})
    protected.update({u: "未分配" for u in partition.unassigned_component_ids})
    groups: list[Group] = []
    if anchor_value is None:
        for mod in partition.modules:
            if not mod.anchor_component_ids:
                protected.update({u: "缺少锚点" for u in mod.member_component_ids})
                continue
            groups.append(
                Group(
                    mod.module_id,
                    mod.module_id,
                    min(mod.anchor_component_ids),
                    tuple(sorted(mod.member_component_ids)),
                )
            )
    else:
        anchors = {
            u for u, item in graph.components.items() if item.value == anchor_value and u in owners
        }
        adjacent: dict[str, set[str]] = defaultdict(set)
        for link in links:
            if link.resource or not link.reliable:
                continue
            hits = anchors.intersection(link.endpoints)
            for u in link.endpoints:
                adjacent[u].update(hits)
        members = {a: [a] for a in anchors}
        for u in sorted(owners.keys() - anchors):
            hits = adjacent[u]
            if len(hits) == 1 and owners[u] == owners[min(hits)]:
                members[min(hits)].append(u)
            else:
                protected[u] = "多锚点共用" if len(hits) > 1 else "无排他直连或在目标范围外"
        for a in sorted(anchors):
            groups.append(Group(f"{owners[a]}/{a}", owners[a], a, tuple(members[a])))
    if not groups:
        raise ValueError("没有可核实的目标锚点")
    by_uid = {u: group.key for group in groups for u in group.members}
    external: dict[str, set[str]] = defaultdict(set)
    selected = []
    for link in links:
        touches = {by_uid[u] for u in link.endpoints if u in by_uid}
        if not touches:
            continue
        selected.append(link)
        if not link.resource and link.reliable:
            for u in link.endpoints:
                if u not in by_uid:
                    external[u].update(touches)
    for u, ids in external.items():
        if len(ids) > 1 and u in owners:
            protected[u] = "多组共用信号端点"
    return Topology(
        tuple(sorted(groups, key=lambda m: m.key)),
        tuple(selected),
        owners,
        protected,
        {u: tuple(sorted(ids)) for u, ids in sorted(external.items())},
        {
            a.component_unique_id: tuple(sorted(a.candidate_module_ids))
            for a in partition.ambiguous_components
        },
    )
