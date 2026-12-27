"""按提取范围复核源图。归属裁定无权消除图板电气反证。"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

import contracts as c
from eda_agent.module_engine.decision_history import net_members
from eda_agent.module_engine.net_classifier import net_classes_for_preview


@dataclass(frozen=True)
class _Scope:
    members: set[str]
    branches: dict[str, c.LocalWireBranch]
    pins: set[str]
    pads: set[str]
    nets: set[str]
    rails: set[str]
    scoped: bool


def _scope(graph: c.UnifiedCircuitGraph, selected: set[str], *, scoped: bool) -> _Scope:
    """局部封装保留完整直连线组和焊盘映射，同名网的其余端点只用于划定边界。"""
    pins = {k for k, p in graph.pins.items() if p.component_unique_id in selected}
    pads = {k for k, p in graph.pads.items() if p.component_unique_id in selected}
    rails = {
        k
        for k, cls in net_classes_for_preview(graph).items()
        if cls in (c.NetClass.POWER, c.NetClass.GROUND)
    }
    nets = {
        k
        for k, net in graph.nets.items()
        if pins.intersection(net.pin_keys) or pads.intersection(net.pad_keys)
    }
    branches = {
        k: b for k, b in graph.local_wires.items() if pins.intersection(b.connected_pin_keys)
    }
    for branch in branches.values():
        pins.update(branch.connected_pin_keys)
    if not scoped:
        for k in nets - rails:
            net = graph.nets[k]
            if not net.is_explicit_empty:
                pins.update(net.pin_keys)
                pads.update(net.pad_keys)
    for k, pad in graph.pads.items():
        if pins.intersection(pad.matched_pin_keys):
            pads.add(k)
    return _Scope(selected, branches, pins, pads, nets, rails, scoped)


def _remote_endpoint_conflict(graph: c.UnifiedCircuitGraph, cut: _Scope, net: c.NetEntity) -> bool:
    """仅隔离可定位在外部的汇总冲突，无法定位的网络反证仍然阻断。"""
    if not cut.scoped and net.net_key not in cut.rails:
        return False
    return any(
        k not in cut.pins and k in graph.pins and graph.pins[k].net_conflict for k in net.pin_keys
    ) or any(
        k not in cut.pads
        and k in graph.pads
        and graph.pads[k].match_state == c.EndpointMatchState.CONFLICT
        for k in net.pad_keys
    )


def _conflicts(graph: c.UnifiedCircuitGraph, cut: _Scope) -> tuple[str, ...]:
    problems: set[str] = set()
    scope = cut.pins
    names: dict[str, set[str]] = {key: set() for key in scope}
    for key in scope:
        pin = graph.pins.get(key)
        if pin is None:
            problems.add(f"缺失线组端点 {key}")
            continue
        if pin.net_conflict or pin.geometry_conflict:
            problems.add(f"引脚 {key}")
        names[key].update(
            n for n in (pin.archive_net, pin.live_net, pin.resolved_net) if n is not None
        )
    for key, pad in graph.pads.items():
        links = scope.intersection(pad.matched_pin_keys)
        if key not in cut.pads:
            continue
        if pad.match_state in (c.EndpointMatchState.CONFLICT, c.EndpointMatchState.AMBIGUOUS):
            problems.add(f"焊盘 {key}")
        if pad.component_unique_id in cut.members and set(pad.matched_pin_keys) - links:
            problems.add(f"焊盘映射越界 {key}")
        for pk in links:
            if pad.pcb_net is not None:
                names[pk].add(pad.pcb_net)
            pin = graph.pins.get(pk)
            if pin and pin.component_unique_id != pad.component_unique_id:
                problems.add(f"跨器件映射 {pk} ↔ {key}")
            if cut.scoped and pin and pin.pin_number and pad.pad_number != pin.pin_number:
                problems.add(f"脚号映射不一致 {pk} ↔ {key}")
    for pk, nets in names.items():
        if len(nets) > 1:
            problems.add(f"端点 {pk} {sorted(nets)}")
    for key, branch in cut.branches.items():
        connected = {net for pk in branch.connected_pin_keys for net in names[pk]}
        if branch.explicit_net_name:
            connected.add(branch.explicit_net_name)
        if len(connected) > 1:
            problems.add(f"线组 {key} {sorted(connected)}")
    for key in cut.nets:
        net = graph.nets[key]
        if net.has_conflict and not _remote_endpoint_conflict(graph, cut, net):
            problems.add(f"网络 {key}")
        for pk in scope.intersection(net.pin_keys):
            if names[pk] - {net.net_name}:
                problems.add(f"网络 {key} 与引脚 {pk} 不一致")
        for pad_key in cut.pads.intersection(net.pad_keys):
            endpoint = graph.pads.get(pad_key)
            if endpoint and endpoint.pcb_net not in (None, net.net_name):
                problems.add(f"网络 {key} 与焊盘 {pad_key} 不一致")
    relevant = cut.members | scope | cut.pads | cut.branches.keys() | cut.nets
    # 对端若只给器件身份，不能证明反证与当前端口无关。已定位到另一脚则按脚隔离。
    peers = {graph.pins[k].component_unique_id for k in scope if k in graph.pins}
    peers.update(graph.pads[k].component_unique_id for k in cut.pads if k in graph.pads)
    endpoint_keys = graph.pins.keys() | graph.pads.keys() | graph.local_wires.keys()
    known = graph.components.keys() | endpoint_keys | graph.nets.keys()
    for item in graph.coverage.preexisting_issues:
        if item.code not in {
            "PIN_PAD_NET_CONFLICT",
            "SCHEMATIC_PCB_NETLIST_MISMATCH",
            "WIRE_NET_CONFLICT",
            "PIN_NET_CONFLICT",
            "PIN_GEOMETRY_CONFLICT",
        }:
            continue
        refs = {
            item.details.get(k)
            for k in ("pin_key", "pad_key", "uid", "component_unique_id", "branch_key")
            if isinstance(item.details.get(k), str)
        }
        if item.target:
            refs.add(item.target.local_id)
        if not refs and isinstance(item.details.get("net_key"), str):
            refs.add(item.details["net_key"])
        localized = refs & endpoint_keys
        if not refs or refs - known or refs & relevant or (not localized and refs & peers):
            problems.add(f"{item.code} {item.message}")
    for fact in graph.provenance.source_conflicts:
        if (
            not fact.target
            or fact.target.local_id not in known
            or fact.target.local_id in relevant
            or fact.target.local_id in peers
        ):
            problems.add(f"{fact.field_group} {fact.description}")
    return tuple(sorted(problems))


def source_conflicts(
    graph: c.UnifiedCircuitGraph, members: Iterable[str], *, scoped: bool = False
) -> tuple[str, ...]:
    """资产展示和提取复用同一份反证计算，归属状态不会覆盖电气反证。"""
    return _conflicts(graph, _scope(graph, set(members), scoped=scoped))


def _check_partition(graph: c.UnifiedCircuitGraph, partition: c.ModulePartitionResult) -> None:
    if (
        graph.graph_digest != c.canonical_digest(graph)
        or partition.graph_digest != graph.graph_digest
    ):
        raise ValueError("分区结果 graph_digest 与源电路图不一致")
    if partition.partition_digest != c.canonical_digest(partition):
        raise ValueError("分区摘要 partition_digest 与实际分区不一致")
    if (
        graph.coverage.entities_total != len(graph.components)
        or set(partition.coverage_check.all_physical_component_ids) != graph.components.keys()
        or any(k != component.unique_id for k, component in graph.components.items())
    ):
        raise ValueError("分区覆盖与源图物理器件全集不一致")
    if partition.requires_user_confirmation != bool(partition.ambiguous_components):
        raise ValueError("分区待确认标志不具备相应的未裁定范围证据")
    modules = {mod.module_id for mod in partition.modules}
    for item in partition.ambiguous_components:
        if not set(item.candidate_module_ids) <= modules or (
            item.recommended_module_id is not None
            and item.recommended_module_id not in item.candidate_module_ids
        ):
            raise ValueError(f"未裁定器件 {item.component_unique_id} 的候选模块证据不一致")


def _check_resolutions(partition: c.ModulePartitionResult, selected: set[str]) -> None:
    """裁定后不允许旧成员清单把已归共享或已改归其他模块的器件带走。"""
    owners = {uid: m.module_id for m in partition.modules for uid in m.member_component_ids}
    history = partition.resolved_ambiguity_history
    decided = {item.component_unique_id for item in history}
    if len(decided) != len(history):
        raise ValueError("分区中存在重复的裁定记录")
    selected_owners = {owners[uid] for uid in selected - decided if uid in owners}
    for item in history:
        uid = item.component_unique_id
        target = item.resolved_module_id
        record = item.resolution_record or {}
        if (
            record.get("decision") != item.resolution_status
            or record.get("resolved_module_id") != target
            or not str(record.get("reviewer") or "").strip()
        ):
            raise ValueError(f"器件 {uid} 缺少与归属一致的裁定记录")
        if item.resolution_status == c.ResolutionStatus.DEFERRED_TO_SHARED:
            if uid not in partition.shared_component_ids or target is not None:
                raise ValueError(f"器件 {uid} 的共享裁定与分区不一致")
            if uid in selected:
                raise ValueError(f"器件 {uid} 已裁定为共享，禁止作为独占成员提取")
        elif not target or owners.get(uid) != target or target not in item.candidate_module_ids:
            raise ValueError(f"器件 {uid} 的裁定目标与模块归属不一致")
        elif uid in selected and selected_owners != {target}:
            raise ValueError(f"提取范围无法证明器件 {uid} 的裁定归属模块 {target}")


def _check_member_identity(graph: c.UnifiedCircuitGraph, members: set[str]) -> None:
    """离线图无真机身份签核，逐件复核图页、宿主板图元和已有的身份反证。"""
    pages = {
        d.doc_uuid
        for d in graph.documents
        if d.doc_type == c.DocType.SCHEMATIC_PAGE and d.board_uuid == graph.project.board_uuid
    }
    designators = Counter(x.designator for x in graph.components.values())
    primitives = Counter(x.pcb_primitive_id for x in graph.components.values())
    for uid in sorted(members):
        component = graph.components[uid]
        placement = graph.pcb_placements.get(uid)
        if (
            not uid.strip()
            or not component.designator.strip()
            or designators[component.designator] != 1
            or not component.footprint_uuid
            or not component.pcb_primitive_id
            or primitives[component.pcb_primitive_id] != 1
            or len(component.schematic_doc_uuids) != 1
            or component.schematic_doc_uuids[0] not in pages
            or placement is None
            or placement.component_unique_id != uid
            or placement.doc_uuid != graph.project.primary_pcb_doc_uuid
            or placement.primitive_id != component.pcb_primitive_id
        ):
            raise ValueError(f"提取成员 {uid} 图板身份不完整或不唯一")
    for link in graph.cross_doc_identity:
        if link.component_unique_id in members and (not link.matched or link.issues):
            raise ValueError(f"提取成员 {link.component_unique_id} 存在图板身份反证")


def _check_endpoints(graph: c.UnifiedCircuitGraph, cut: _Scope) -> None:
    """复核局部端点的身份和网络索引，不把派生板侧连通性提升为原理图签核。"""
    pin_uses = Counter(pk for net in graph.nets.values() for pk in net.pin_keys)
    pad_uses = Counter(pk for net in graph.nets.values() for pk in net.pad_keys)
    pages = {d.doc_uuid for d in graph.documents if d.doc_type == c.DocType.SCHEMATIC_PAGE}
    for key in sorted(cut.pins):
        pin = graph.pins[key]
        if (
            key != pin.pin_key
            or pin.doc_uuid not in pages
            or pin.component_unique_id not in graph.components
            or (
                cut.scoped
                and pin.doc_uuid
                not in graph.components[pin.component_unique_id].schematic_doc_uuids
            )
            or pin_uses[key] != (0 if pin.resolved_net is None else 1)
            or (
                pin.resolved_net is None
                and (pin.archive_net is not None or pin.live_net is not None)
            )
            or pin.contact_state
            in (c.ContactState.MULTIPLE_GROUPS, c.ContactState.GROUP_INCOMPLETE)
        ):
            raise ValueError(f"提取范围内引脚 {key} 身份或网络证据不完整")
    for key in sorted(cut.pads):
        pad = graph.pads.get(key)
        if (
            pad is None
            or key != pad.pad_key
            or pad.component_unique_id not in graph.components
            or pad.doc_uuid != graph.project.primary_pcb_doc_uuid
            or pad_uses[key] != (0 if pad.pcb_net is None else 1)
            or (
                pad.pcb_net
                and (
                    pad.match_state == c.EndpointMatchState.UNMAPPED
                    or not pad.matched_pin_keys
                    or set(pad.matched_pin_keys) - cut.pins
                )
            )
        ):
            raise ValueError(f"提取范围内焊盘 {key} 身份或网络证据不完整")
    for key, branch in cut.branches.items():
        if key != branch.branch_key or any(
            graph.pins[pk].doc_uuid != branch.page_doc_uuid for pk in branch.connected_pin_keys
        ):
            raise ValueError(f"裁切线组 {key} 缺少同页端点证据")
    for key in sorted(cut.nets):
        net = graph.nets[key]
        if (
            key != net.net_key
            or net.is_explicit_empty != (net.net_name == "")
            or set(net.pin_keys) - graph.pins.keys()
            or set(net.pad_keys) - graph.pads.keys()
        ):
            raise ValueError(f"提取范围内网络 {key} 缺少有效端点证据")
        # 历史图未做真机接触核验，允许保留能追至板侧端点的已知缺项。
        if net.has_missing_evidence and not any(
            graph.pads[k].match_state
            in {
                c.EndpointMatchState.MISSING_EVIDENCE,
                c.EndpointMatchState.UNMAPPED,
                c.EndpointMatchState.AMBIGUOUS,
            }
            for k in net.pad_keys
        ):
            raise ValueError(f"网络 {key} 有无法定位的缺失证据")


def _pending_reasons(
    partition: c.ModulePartitionResult,
    cut: _Scope,
    graph: c.UnifiedCircuitGraph,
    connected: dict[str, set[str]],
) -> dict[str, str]:
    """优先定位实际裁切端点，再看分区候选。每个未决器件保留一个最直接的理由。"""
    pending = {a.component_unique_id for a in partition.ambiguous_components}
    if not pending:
        return {}
    reasons = dict.fromkeys(sorted(pending & cut.members), "提取成员存在未裁定歧义器件")
    for key, branch in sorted(cut.branches.items()):
        for pin_key in branch.connected_pin_keys:
            pin = graph.pins.get(pin_key)
            if pin and pin.component_unique_id in pending:
                reasons.setdefault(pin.component_unique_id, f"裁切线组 {key} 触及未裁定歧义器件")
    if cut.scoped:
        # 同名网的远端或仅凭相似模块加入的候选均不随模块裁切。
        return reasons
    for key in sorted(cut.nets - cut.rails):
        for uid in sorted(pending.intersection(connected.get(key, set()))):
            reasons.setdefault(uid, f"边界信号 {key} 触及未裁定歧义器件")
    # 供电语义不能证明共享。只有另有明确归属或共享的器件同接时才隔离泛候选。
    assigned = set(partition.shared_component_ids)
    assigned.update(uid for m in partition.modules for uid in m.member_component_ids)
    shared_rails: dict[str, set[str]] = {}
    dedicated: set[str] = set()
    for mod in partition.modules:
        members = set(mod.member_component_ids)
        if members & cut.members:
            outside = assigned - members
            rails = cut.rails.intersection(mod.boundary_nets)
            shared_rails[mod.module_id] = {
                key for key in rails if outside.intersection(connected.get(key, set()))
            }
            dedicated.update(rails - shared_rails[mod.module_id])
    for item in partition.ambiguous_components:
        uid = item.component_unique_id
        targets = shared_rails.keys() & set(item.candidate_module_ids)
        if item.recommended_module_id and item.recommended_module_id in shared_rails:
            targets.add(item.recommended_module_id)
        if not targets:
            continue
        # 仅公共电源/地命中候选时，空间推荐也不能证明局部归属。
        # 直接接触和实际信号端点已独立检查，不依赖候选是否齐全。
        directed_wire = any(
            evidence.source == c.EvidenceSource.LOCAL_WIRE
            and isinstance(branch_key := evidence.details.get("branch_key"), str)
            and branch_key in cut.branches
            for evidence in item.conflicting_signals
        )
        touched_rails = {k for k in cut.rails if uid in connected.get(k, set())}
        if (
            not directed_wire
            and item.reason_code == c.AmbiguityReasonCode.SHARED_POWER_BRANCH
            and all(touched_rails & shared_rails[mid] for mid in targets)
            and not touched_rails & dedicated
        ):
            continue
        reasons.setdefault(uid, f"模块 {sorted(targets)}（{item.reason_code}）存在未裁定候选器件")
    return reasons


def relevant_pending(
    graph: c.UnifiedCircuitGraph,
    members: Iterable[str],
    partition: c.ModulePartitionResult,
    *,
    scoped: bool = False,
) -> frozenset[str]:
    """供资产展示局部关联待定项。仅计算关联，不代替来源、范围与电气复核。"""
    if not partition.ambiguous_components:
        return frozenset()
    return frozenset(
        _pending_reasons(
            partition, _scope(graph, set(members), scoped=scoped), graph, net_members(graph)
        )
    )


def _check_boundary(
    graph: c.UnifiedCircuitGraph,
    partition: c.ModulePartitionResult,
    cut: _Scope,
    connected: dict[str, set[str]],
) -> None:
    touched = {k: uids for k, uids in connected.items() if k in cut.nets}
    missing = cut.members - {uid for uids in touched.values() for uid in uids}
    if missing:
        raise ValueError(f"提取成员缺少网络范围证据：{sorted(missing)}")
    for mod in partition.modules:
        members = set(mod.member_component_ids)
        local = members & cut.members
        if not local:
            continue
        internal, boundary = set(mod.internal_nets), set(mod.boundary_nets)
        if (
            len(internal) != len(mod.internal_nets)
            or len(boundary) != len(mod.boundary_nets)
            or (internal | boundary) - graph.nets.keys()
            or any(k in cut.rails or connected[k] - members for k in internal if k in connected)
        ):
            raise ValueError(f"模块 {mod.module_id} 声明的内部或边界网络不符合源图")
        for key, uids in touched.items():
            if not uids.intersection(local):
                continue
            external = key in cut.rails or bool(uids - members)
            if key not in (internal | boundary) or (
                external and (key in internal or key not in boundary)
            ):
                raise ValueError(f"模块 {mod.module_id} 网络 {key} 的边界覆盖证据不完整")


def require_consistent_source(
    graph: c.UnifiedCircuitGraph,
    members: Iterable[str],
    partition: c.ModulePartitionResult | None = None,
    *,
    scoped: bool = False,
    rebound_uids: frozenset[str] = frozenset(),
    single_part: bool = False,
) -> None:
    """先查电气事实，再查归属。换绑两端须经执行器验证，换出前、换入后各检查一次。"""
    ids = list(members)
    selected = set(ids)
    if not selected or len(selected) != len(ids) or not selected.issubset(graph.components):
        raise ValueError("源图缺少提取成员、范围为空或成员重复")
    if not isinstance(graph.coverage, c.CoverageReport):
        raise ValueError("源图缺少物理器件覆盖证据")
    if rebound_uids and (
        not scoped
        or not rebound_uids.issubset(graph.components)
        or len(rebound_uids & selected) != len(rebound_uids - selected)
    ):
        raise ValueError("局部等价换绑必须逐对提供范围内外的器件身份")
    cut = _scope(graph, selected, scoped=scoped)
    conflicts = _conflicts(graph, cut)
    if conflicts:
        raise ValueError("图板证据冲突，禁止提取 CBB：" + "、".join(conflicts))
    if partition is None:
        raise ValueError("缺少来源分区，无法证明提取范围")
    # model_copy 和可变列表都能绕过构造校验。先重验四集合，再与源图逐项比对。
    partition = c.ModulePartitionResult.model_validate(partition.model_dump())
    connected = net_members(graph)
    reasons = _pending_reasons(partition, cut, graph, connected)
    if single_part:
        if not scoped or len(selected) != 1 or rebound_uids:
            raise ValueError("单件选区不得换绑或扩展范围")
        # 单件不认领外围或整条线组。仅共享供电支路的模块归属与单件无关。
        for item in partition.ambiguous_components:
            if item.reason_code == c.AmbiguityReasonCode.SHARED_POWER_BRANCH:
                reasons.pop(item.component_unique_id, None)
    for uid in rebound_uids:
        reasons.pop(uid, None)
    if reasons:
        raise ValueError("、".join(f"{reason} {uid}" for uid, reason in reasons.items()))
    _check_partition(graph, partition)
    _check_resolutions(partition, selected)
    if scoped:
        _check_member_identity(graph, selected)
    _check_endpoints(graph, cut)
    _check_boundary(graph, partition, cut, connected)
