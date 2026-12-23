"""CBB 端口四类分类、声明式归档裁切规范与多实例零串扰规划实现。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from contracts import (
    CbbAssetRef,
    CbbExtractArchivePayload,
    CbbInstanceSpec,
    CbbInstantiatePayload,
    CbbManifestSpec,
    CbbReuseMode,
    CBBReusePlan,
    CbbWritePersonalLibPayload,
    DocType,
    DocumentRef,
    ExpectedFieldCheck,
    ModulePartitionResult,
    NetClass,
    OperationType,
    PcbRestoreLocalRoutingPayload,
    PersonalLibWriteSpec,
    Point2DMil,
    PortCategory,
    PortClassification,
    PortDirection,
    ProjectIdentity,
    ProjectRole,
    ReversibilityCandidate,
    RiskLevel,
    ScopedObjectRef,
    TypedOperation,
    UnifiedCircuitGraph,
    VerificationExpectation,
    canonical_digest,
)
from eda_agent.circuit_graph.source_guard import require_consistent_source
from eda_agent.module_engine import classify_nets

_ISOLATED_DOMAIN_PATTERN = re.compile(
    r"(?:^|_)(?:ISO|ISOLATED|AGND|PGND|HV|PE|EARTH|FGND|CHASSIS)(?:$|_|\d)",
    re.I,
)


@dataclass(frozen=True, slots=True)
class InstancePlacementRequest:
    """单个 CBB 复用实例的目标命名空间与放置位姿请求。"""

    namespace: str
    origin_offset_mil: Point2DMil
    rotation_deg: float = 0.0
    explicit_port_mappings: dict[str, str] | None = None


def classify_module_ports(
    graph: UnifiedCircuitGraph,
    partition: ModulePartitionResult,
    module_id: str,
    *,
    user_overrides: dict[str, PortClassification] | None = None,
) -> list[PortClassification]:
    """识别模块边界网络并按四类端口分类（隔离域/实例端口/用户指定强制禁止自动合并）。"""
    if partition.graph_digest != graph.graph_digest:
        raise ValueError("分区结果 graph_digest 与电路图不一致")
    mod = next((m for m in partition.modules if m.module_id == module_id), None)
    if mod is None:
        raise KeyError(f"模块不存在: {module_id}")

    member_set = set(mod.member_component_ids)
    net_classes = classify_nets(graph)
    overrides = user_overrides or {}

    ports: list[PortClassification] = []
    for nkey in sorted(set(mod.boundary_nets)):
        net = graph.nets.get(nkey)
        if net is None or net.is_explicit_empty:
            continue

        if net.net_name in overrides:
            ports.append(overrides[net.net_name])
            continue

        internal_pins: list[str] = []
        external_comps: set[str] = set()
        for pkey in net.pin_keys:
            pin = graph.pins.get(pkey)
            if pin is None:
                continue
            if pin.component_unique_id in member_set:
                internal_pins.append(pkey)
            else:
                external_comps.add(pin.component_unique_id)
        external_comps.update(
            graph.pads[key].component_unique_id
            for key in net.pad_keys
            if key in graph.pads and graph.pads[key].component_unique_id not in member_set
        )

        ncls = net_classes.get(nkey)
        if _ISOLATED_DOMAIN_PATTERN.search(net.net_name):
            category = PortCategory.ISOLATED_DOMAIN
            direction = PortDirection.POWER
            ns_template: str | None = "{ns}_{net}"
            notes = "识别为隔离电源/特殊参考地域，强制 allow_auto_merge=False，禁止跨实例自动合并。"
        elif ncls is not None and ncls.net_class in (NetClass.POWER, NetClass.GROUND):
            category = PortCategory.GLOBAL_POWER
            direction = PortDirection.POWER
            ns_template = None
            notes = "公共电源/地候选，跨实例共享前必须经人工确认并指定 target_domain_mapping。"
        else:
            category = PortCategory.INSTANCE_PORT
            direction = PortDirection.BIDIR
            ns_template = "{ns}_{net}"
            notes = "模块实例专属端口，多实例时按命名空间重写，禁止跨实例合并。"

        ports.append(
            PortClassification(
                net_name=net.net_name,
                category=category,
                direction=direction,
                connected_internal_pins=sorted(internal_pins),
                connected_external_components=sorted(external_comps),
                explicit_wire_net_required=True,
                namespace_template=ns_template,
                target_domain_mapping=None,
                allow_auto_merge=False,
                user_confirmed=False,
                notes=notes,
            )
        )
    return ports


def build_cbb_manifest(
    graph: UnifiedCircuitGraph,
    partition: ModulePartitionResult,
    module_id: str,
    ports: list[PortClassification],
    *,
    restore_local_routing: bool = False,
    local_routing_whitelist_nets: list[str] | None = None,
) -> CbbManifestSpec:
    """生成声明式 CBB 裁切与显式边界网名规范（交由 eda_adapter 经 safe_executor 加工）。"""
    mod = next((m for m in partition.modules if m.module_id == module_id), None)
    if mod is None:
        raise KeyError(f"模块不存在: {module_id}")

    require_consistent_source(graph, mod.member_component_ids, partition)
    port_names = [p.net_name for p in ports]
    if len(set(port_names)) != len(port_names):
        raise ValueError("端口列表中存在重复网络名，禁止静默覆盖端口分类")

    member_set = set(mod.member_component_ids)
    internal_net_set = {
        k
        for k in set(mod.internal_nets) - set(mod.boundary_nets)
        if not graph.nets[k].is_explicit_empty
    }
    port_by_net = {p.net_name: p for p in ports}
    if partition.ambiguous_components:
        # 只有原图可重建的边界才允许在其他区域仍有未决项时局部提取。
        expected = classify_module_ports(graph, partition, module_id)
        if len(expected) != len(ports) or set(port_names) != {port.net_name for port in expected}:
            raise ValueError(f"模块 {module_id} 的提取端口未覆盖实际边界")
        for port in expected:
            actual = port_by_net[port.net_name]
            if (
                not port.connected_internal_pins
                or port.connected_internal_pins != sorted(actual.connected_internal_pins)
                or port.connected_external_components
                != sorted(actual.connected_external_components)
            ):
                raise ValueError(f"端口 {port.net_name} 缺少与原图一致的边界端点证据")

    included_wires: list[str] = []
    explicit_boundary_nets: dict[str, str] = {}
    for branch_key, branch in sorted(graph.local_wires.items()):
        connected_uids = {
            graph.pins[pkey].component_unique_id
            for pkey in branch.connected_pin_keys
            if pkey in graph.pins
        }
        if not (connected_uids & member_set):
            continue
        included_wires.append(branch_key)
        if branch.explicit_net_name and branch.explicit_net_name in port_by_net:
            if port_by_net[branch.explicit_net_name].explicit_wire_net_required:
                explicit_boundary_nets[branch_key] = branch.explicit_net_name

    # 参考布局锚点取模块主锚点器件当前坐标（如有）。
    anchor_pt: Point2DMil | None = None
    for anchor_uid in mod.anchor_component_ids:
        place = graph.pcb_placements.get(anchor_uid)
        if place is not None:
            anchor_pt = Point2DMil(x_mil=place.x_mil, y_mil=place.y_mil)
            break

    preserved_routing: list[str] = []
    if restore_local_routing:
        whitelist = list(local_routing_whitelist_nets or [])
        if not whitelist:
            raise ValueError("开启局部走线恢复时必须提供非空 local_routing_whitelist_nets")
        non_private = [n for n in whitelist if n not in internal_net_set]
        if non_private:
            raise ValueError(
                f"受限局部走线恢复仅允许模块内部私有闭合网络，拒绝非私有网: {non_private}"
            )
        preserved_routing = sorted(set(whitelist))

    manifest_seed = canonical_digest(
        {
            "graph": graph.graph_digest,
            "module_id": module_id,
            "members": sorted(member_set),
            "wires": included_wires,
        }
    )
    return CbbManifestSpec(
        manifest_id=f"manifest-{module_id}-{manifest_seed[:10]}",
        source_module_id=module_id,
        included_component_ids=sorted(member_set),
        included_wire_branch_keys=included_wires,
        explicit_boundary_wire_nets=explicit_boundary_nets,
        relative_layout_anchor_mil=anchor_pt,
        preserve_local_routing_nets=preserved_routing,
    )


def _resolve_instance_mappings(
    ports: list[PortClassification],
    requests: list[InstancePlacementRequest],
    target_schematic_doc_uuid: str,
) -> list[CbbInstanceSpec]:
    """构建多实例端口映射并强制校验双实例零串扰与隔离域互斥。"""
    if not requests:
        raise ValueError("实例化模式必须提供至少 1 个实例放置请求")

    port_names = [p.net_name for p in ports]
    if len(set(port_names)) != len(port_names):
        raise ValueError("端口列表中存在重复网络名，禁止静默覆盖端口分类")

    unconfirmed = [p.net_name for p in ports if not p.user_confirmed]
    if unconfirmed:
        raise ValueError(f"存在未人工确认的端口分类，禁止生成实例化计划: {unconfirmed}")

    specs: list[CbbInstanceSpec] = []
    # 追踪隔离域/实例端口与公共电源域目标网名，严防跨实例串扰、同实例短接及隔离域与主公共域短路。
    isolated_or_instance_owners: dict[str, tuple[str, str]] = {}
    global_or_user_targets: dict[str, tuple[str, str]] = {}
    seen_namespaces: set[str] = set()

    for idx, req in enumerate(requests, start=1):
        ns = req.namespace.strip()
        if not ns:
            raise ValueError("实例命名空间不得为空")
        if ns in seen_namespaces:
            raise ValueError(f"多实例命名空间重复: {ns}")
        seen_namespaces.add(ns)

        custom = req.explicit_port_mappings or {}
        mappings: dict[str, str] = {}
        instance_target_to_port: dict[str, str] = {}
        for port in ports:
            if port.category == PortCategory.GLOBAL_POWER:
                if port.allow_auto_merge:
                    assert port.target_domain_mapping is not None
                    mapped = custom.get(port.net_name, port.target_domain_mapping)
                else:
                    mapped = custom.get(port.net_name, f"{ns}_{port.net_name}")
            elif port.category == PortCategory.USER_SPECIFIED:
                mapped_opt = custom.get(port.net_name) or port.target_domain_mapping
                if not mapped_opt:
                    raise ValueError(f"USER_SPECIFIED 端口 {port.net_name} 缺少显式映射目标")
                mapped = mapped_opt
            else:
                # INSTANCE_PORT 与 ISOLATED_DOMAIN 严格按实例命名空间重写。
                template = port.namespace_template or "{ns}_{net}"
                mapped = custom.get(port.net_name, template.format(ns=ns, net=port.net_name))

            mapped = mapped.strip()
            if not mapped:
                raise ValueError(f"端口 {port.net_name} 在实例 {ns} 中的映射目标网名不得为空")

            # 1. 同实例内禁止两个不同端口映射到同一目标网名（防止端口短接）。
            existing_port = instance_target_to_port.get(mapped)
            if existing_port is not None and existing_port != port.net_name:
                raise ValueError(
                    f"检测到同实例端口短接风险：实例 {ns} 中端口 {existing_port} 与 {port.net_name} "
                    f"映射到同一网名 {mapped}"
                )
            instance_target_to_port[mapped] = port.net_name

            # 2. 隔离域与实例端口严禁跨实例串扰，也严禁与公共电源/用户域共享目标网名。
            if port.category in (PortCategory.INSTANCE_PORT, PortCategory.ISOLATED_DOMAIN):
                if mapped in global_or_user_targets:
                    g_ns, g_port = global_or_user_targets[mapped]
                    raise ValueError(
                        f"检测到隔离域/实例端口与公共域短路风险：端口 {port.net_name} ({port.category}) "
                        f"与实例 {g_ns} 的 {g_port} 共享目标网名 {mapped}"
                    )
                prev_owner = isolated_or_instance_owners.get(mapped)
                if prev_owner is not None:
                    prev_ns, prev_port = prev_owner
                    raise ValueError(
                        f"检测到跨实例串扰风险：端口 {port.net_name} ({port.category}) "
                        f"与实例 {prev_ns} 的 {prev_port} 映射到同一网名 {mapped}"
                    )
                isolated_or_instance_owners[mapped] = (ns, port.net_name)
            else:
                if mapped in isolated_or_instance_owners:
                    iso_ns, iso_port = isolated_or_instance_owners[mapped]
                    raise ValueError(
                        f"检测到公共域侵入隔离域/实例端口风险：端口 {port.net_name} ({port.category}) "
                        f"与实例 {iso_ns} 的 {iso_port} 共享目标网名 {mapped}"
                    )
                global_or_user_targets[mapped] = (ns, port.net_name)

            mappings[port.net_name] = mapped

        specs.append(
            CbbInstanceSpec(
                instance_id=f"inst-{idx:02d}-{ns}",
                namespace=ns,
                target_schematic_doc_uuid=target_schematic_doc_uuid,
                origin_offset_mil=req.origin_offset_mil,
                rotation_deg=req.rotation_deg,
                port_net_mappings=mappings,
            )
        )
    return specs


def build_cbb_reuse_plan(
    *,
    mode: CbbReuseMode,
    ports: list[PortClassification],
    source_graph: UnifiedCircuitGraph | None = None,
    source_partition: ModulePartitionResult | None = None,
    source_module_id: str | None = None,
    existing_cbb_asset_ref: CbbAssetRef | None = None,
    target_project: ProjectIdentity | None = None,
    target_schematic_doc: DocumentRef | None = None,
    target_pcb_doc: DocumentRef | None = None,
    instance_requests: list[InstancePlacementRequest] | None = None,
    personal_lib_write_spec: PersonalLibWriteSpec | None = None,
    restore_pcb_layout: bool = True,
    restore_local_routing: bool = False,
    local_routing_whitelist_nets: list[str] | None = None,
    plan_id: str | None = None,
) -> CBBReusePlan:
    """按三工作模式构造声明式 CBBReusePlan（纯规划，不触碰真实归档、个人库或 CLI）。"""
    need_source = mode in (CbbReuseMode.EXTRACT_ONLY, CbbReuseMode.EXTRACT_AND_REUSE)
    need_target = mode in (CbbReuseMode.INSTANTIATE_EXISTING, CbbReuseMode.EXTRACT_AND_REUSE)

    source_project: ProjectIdentity | None = None
    source_partition_digest: str | None = None
    extracted_component_ids: list[str] = []
    manifest_spec: CbbManifestSpec | None = None
    operations: list[TypedOperation] = []
    safety_checks: list[str] = []

    if need_source:
        if source_graph is None or source_partition is None or not source_module_id:
            raise ValueError(
                f"模式 {mode} 必须提供 source_graph、source_partition 与 source_module_id"
            )
        if source_partition.graph_digest != source_graph.graph_digest:
            raise ValueError("源模块分区 graph_digest 与源电路图不一致")
        if source_graph.project.project_role != ProjectRole.SOURCE_READONLY:
            raise ValueError("历史来源工程角色必须为 SOURCE_READONLY 以确保只读保护")

        source_project = source_graph.project
        source_partition_digest = source_partition.partition_digest
        manifest_spec = build_cbb_manifest(
            source_graph,
            source_partition,
            source_module_id,
            ports,
            restore_local_routing=restore_local_routing,
            local_routing_whitelist_nets=local_routing_whitelist_nets,
        )
        extracted_component_ids = list(manifest_spec.included_component_ids)
        safety_checks.append("SOURCE_PROJECT_READONLY_VERIFIED")
        safety_checks.append("SOURCE_EXTRACTION_SCOPE_VERIFIED")
        safety_checks.append("DECLARATIVE_MANIFEST_GENERATED")

        src_sch_doc = next(
            (d.doc_uuid for d in source_graph.documents if d.doc_type == DocType.SCHEMATIC_PAGE),
            "SCH_ROOT",
        )
        extract_scope = ScopedObjectRef(
            project_uuid=source_project.project_uuid,
            doc_uuid=src_sch_doc,
            object_type="MODULE",
            local_id=source_module_id,
        )
        manifest_digest = canonical_digest(manifest_spec)
        operations.append(
            TypedOperation(
                op_id=f"op-cbb-extract-{source_module_id}",
                op_type=OperationType.CBB_EXTRACT_ARCHIVE,
                target_scope_key=extract_scope,
                payload=CbbExtractArchivePayload(
                    source_module_id=source_module_id,
                    extracted_component_ids=extracted_component_ids,
                    manifest_digest=manifest_digest,
                ),
                preconditions=["SOURCE_ARCHIVE_READONLY", "FORMAT_VALIDATE_REQUIRED"],
                verification_expectation=VerificationExpectation(
                    target_scope_key=extract_scope,
                    checks=[
                        ExpectedFieldCheck(field_name="format_valid", expected_value=True),
                        ExpectedFieldCheck(
                            field_name="manifest_digest",
                            expected_value=manifest_digest,
                            is_identity_or_net=True,
                        ),
                    ],
                    description="校验声明式提取归档通过 format validate 且边界网名完整",
                ),
                risk_level=RiskLevel.LOW,
                reversibility_candidate=ReversibilityCandidate.IRREVERSIBLE,
                idempotency_key=f"idem-extract-{manifest_digest[:16]}",
            )
        )

    if personal_lib_write_spec is not None:
        safety_checks.append("PERSONAL_LIB_REQUIRES_SEPARATE_AUTH")
        lib_owner_proj = (
            source_project.project_uuid
            if source_project is not None
            else (target_project.project_uuid if target_project is not None else "PERSONAL_LIB")
        )
        lib_scope = ScopedObjectRef(
            project_uuid=lib_owner_proj,
            doc_uuid=personal_lib_write_spec.library_name,
            object_type="PERSONAL_LIB_ASSET",
            local_id=personal_lib_write_spec.asset_name,
        )
        operations.append(
            TypedOperation(
                op_id="op-cbb-write-personal-lib",
                op_type=OperationType.CBB_WRITE_PERSONAL_LIB,
                target_scope_key=lib_scope,
                payload=CbbWritePersonalLibPayload(
                    target_library=personal_lib_write_spec.library_name,
                    asset_name=personal_lib_write_spec.asset_name,
                    asset_digest=personal_lib_write_spec.asset_digest,
                ),
                preconditions=["PERSONAL_LIB_SEPARATE_AUTH_APPROVED"],
                verification_expectation=VerificationExpectation(
                    target_scope_key=lib_scope,
                    checks=[
                        ExpectedFieldCheck(
                            field_name="asset_digest",
                            expected_value=personal_lib_write_spec.asset_digest,
                            is_identity_or_net=True,
                        )
                    ],
                    description="独立核验个人库资产写入与摘要匹配",
                ),
                risk_level=RiskLevel.HIGH,
                reversibility_candidate=ReversibilityCandidate.IRREVERSIBLE,
                idempotency_key=f"idem-lib-{personal_lib_write_spec.asset_digest[:16]}",
            )
        )

    instances: list[CbbInstanceSpec] = []
    if need_target:
        if target_project is None or target_schematic_doc is None or target_pcb_doc is None:
            raise ValueError(
                f"模式 {mode} 必须提供 target_project、target_schematic_doc 与 target_pcb_doc"
            )
        if target_pcb_doc.doc_type != DocType.HOST_PCB:
            raise ValueError("target_pcb_doc 必须为 HOST_PCB，严禁指向 CBB 定义板")
        if (
            source_project is not None
            and target_project.project_uuid == source_project.project_uuid
        ):
            raise ValueError("接收工程 UUID 不得与只读历史来源工程相同")
        if mode == CbbReuseMode.INSTANTIATE_EXISTING and existing_cbb_asset_ref is None:
            raise ValueError("INSTANTIATE_EXISTING 模式必须提供可核实 existing_cbb_asset_ref")

        instances = _resolve_instance_mappings(
            ports,
            list(instance_requests or []),
            target_schematic_doc.doc_uuid,
        )
        safety_checks.append("HOST_PCB_STRICTLY_SEPARATED_FROM_CBB_DEF")
        safety_checks.append("MULTI_INSTANCE_ZERO_CROSSTALK_VERIFIED")
        if any(p.category == PortCategory.ISOLATED_DOMAIN for p in ports):
            safety_checks.append("ISOLATED_DOMAIN_NO_AUTO_MERGE_VERIFIED")

        asset_ref_id = (
            existing_cbb_asset_ref.asset_id
            if existing_cbb_asset_ref is not None
            else (manifest_spec.manifest_id if manifest_spec is not None else "cbb-asset")
        )
        for inst in instances:
            inst_scope = ScopedObjectRef(
                project_uuid=target_project.project_uuid,
                doc_uuid=target_pcb_doc.doc_uuid,
                object_type="CBB_INSTANCE",
                local_id=inst.instance_id,
            )
            inst_seed = canonical_digest(inst)
            operations.append(
                TypedOperation(
                    op_id=f"op-cbb-inst-{inst.namespace}",
                    op_type=OperationType.CBB_INSTANTIATE,
                    target_scope_key=inst_scope,
                    expected_doc_version=target_pcb_doc.doc_version,
                    target_identity={
                        "instance_id": inst.instance_id,
                        "namespace": inst.namespace,
                        "host_pcb_doc_uuid": target_pcb_doc.doc_uuid,
                    },
                    payload=CbbInstantiatePayload(
                        cbb_asset_ref_id=asset_ref_id,
                        instance_namespace=inst.namespace,
                        target_page_doc_uuid=target_schematic_doc.doc_uuid,
                        origin_offset_mil=inst.origin_offset_mil,
                        rotation_deg=inst.rotation_deg,
                        net_bindings=dict(inst.port_net_mappings),
                    ),
                    preconditions=["HOST_PCB_VERIFIED", "PORTS_USER_CONFIRMED", "COPY_VERIFIED"],
                    verification_expectation=VerificationExpectation(
                        target_scope_key=inst_scope,
                        checks=[
                            ExpectedFieldCheck(
                                field_name="instance_namespace",
                                expected_value=inst.namespace,
                                is_identity_or_net=True,
                            ),
                            ExpectedFieldCheck(
                                field_name="restore_pcb_layout",
                                expected_value=restore_pcb_layout,
                            ),
                        ],
                        description=f"核验实例 {inst.namespace} 端口隔离与相对位姿恢复",
                    ),
                    risk_level=RiskLevel.HIGH,
                    reversibility_candidate=ReversibilityCandidate.IRREVERSIBLE,
                    idempotency_key=f"idem-inst-{inst_seed[:16]}",
                )
            )

            if restore_local_routing:
                whitelist = sorted(set(local_routing_whitelist_nets or []))
                if not whitelist:
                    raise ValueError(
                        "开启受限局部走线恢复时必须提供非空 local_routing_whitelist_nets"
                    )
                boundary_port_names = {p.net_name for p in ports}
                leaked_ports = [n for n in whitelist if n in boundary_port_names]
                if leaked_ports:
                    raise ValueError(
                        f"受限局部走线恢复白名单严禁包含外部边界或电源端口: {leaked_ports}"
                    )
                if source_graph is None or source_graph.pcb_routing_primitives is None:
                    if (
                        "LOCAL_ROUTING_PRIMITIVES_UNVERIFIED_REQUIRES_NATIVE_DRC"
                        not in safety_checks
                    ):
                        safety_checks.append(
                            "LOCAL_ROUTING_PRIMITIVES_UNVERIFIED_REQUIRES_NATIVE_DRC"
                        )
                matched_prims = (
                    sum(
                        1
                        for prim in source_graph.pcb_routing_primitives
                        if prim.net_name in whitelist
                    )
                    if source_graph is not None and source_graph.pcb_routing_primitives is not None
                    else 0
                )
                route_scope = ScopedObjectRef(
                    project_uuid=target_project.project_uuid,
                    doc_uuid=target_pcb_doc.doc_uuid,
                    object_type="LOCAL_ROUTING_BUNDLE",
                    local_id=inst.instance_id,
                )
                operations.append(
                    TypedOperation(
                        op_id=f"op-cbb-route-{inst.namespace}",
                        op_type=OperationType.PCB_RESTORE_LOCAL_ROUTING,
                        target_scope_key=route_scope,
                        expected_doc_version=target_pcb_doc.doc_version,
                        payload=PcbRestoreLocalRoutingPayload(
                            instance_namespace=inst.namespace,
                            whitelist_nets=whitelist,
                            primitive_count=max(matched_prims, len(whitelist)),
                        ),
                        preconditions=[
                            "PRIVATE_CLOSED_NETS_ONLY",
                            "NO_COPPER_CONFLICT",
                            "NATIVE_DRC_REQUIRED",
                        ],
                        verification_expectation=VerificationExpectation(
                            target_scope_key=route_scope,
                            checks=[
                                ExpectedFieldCheck(
                                    field_name="whitelist_nets",
                                    expected_value=whitelist,
                                    is_identity_or_net=True,
                                )
                            ],
                            description="逐图元核对受限私有闭合网走线网络、层与几何",
                        ),
                        risk_level=RiskLevel.HIGH,
                        reversibility_candidate=ReversibilityCandidate.IRREVERSIBLE,
                        idempotency_key=f"idem-route-{inst_seed[:16]}",
                    )
                )

    final_plan_id = plan_id or f"plan-cbb-{mode.value.lower()}"
    draft = CBBReusePlan(
        plan_id=final_plan_id,
        plan_hash="placeholder",
        mode=mode,
        source_project=source_project,
        source_module_id=source_module_id if need_source else None,
        source_partition_digest=source_partition_digest,
        existing_cbb_asset_ref=existing_cbb_asset_ref,
        target_project=target_project if need_target else None,
        target_schematic_doc=target_schematic_doc if need_target else None,
        target_pcb_doc=target_pcb_doc if need_target else None,
        personal_lib_write_spec=personal_lib_write_spec,
        extracted_component_ids=extracted_component_ids,
        ports=ports,
        cbb_manifest_spec=manifest_spec,
        instances=instances,
        restore_pcb_layout=restore_pcb_layout,
        restore_local_routing=restore_local_routing,
        local_routing_whitelist_nets=sorted(set(local_routing_whitelist_nets or []))
        if restore_local_routing
        else [],
        safety_checks=safety_checks,
        operations=operations,
    )
    return draft.model_copy(update={"plan_hash": canonical_digest(draft)})
