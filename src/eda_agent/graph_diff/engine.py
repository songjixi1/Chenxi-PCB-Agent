"""客观差异计算纯函数实现（遵循 P0-4：只输出差异事实，执行成败判定权归 SafeExecutor）。"""

from __future__ import annotations

import math
from typing import Any

from contracts import (
    GEOMETRY_TOLERANCE_MIL,
    ClassifiedChange,
    ComponentEntity,
    DiagnosticItem,
    DiagnosticSeverity,
    DiffPurpose,
    DocumentRef,
    EndpointMatchState,
    ExpectationCheck,
    ExpectedFieldCheck,
    GraphDiffReport,
    IncomparableItem,
    MissingItem,
    NetEntity,
    ObjectAlignmentRecord,
    PcbPlacement,
    PcbRoutingPrimitive,
    Point2DMil,
    RoutingPrimitiveDiff,
    ScopedObjectRef,
    UnifiedCircuitGraph,
    VerificationExpectation,
    canonical_digest,
)

# 允许按几何精度容差比较的 PCB 位姿数值字段。
_NUMERIC_PLACEMENT_FIELDS: frozenset[str] = frozenset({"x_mil", "y_mil", "angle_deg"})
_EXACT_PLACEMENT_FIELDS: tuple[str, ...] = ("side", "locked")
_EXACT_COMPONENT_FIELDS: tuple[str, ...] = (
    "designator",
    "value",
    "device_uuid",
    "symbol_uuid",
    "footprint_uuid",
)


def _float_equal(left: float, right: float, tol: float) -> bool:
    return math.isfinite(left) and math.isfinite(right) and abs(left - right) <= tol


def _component_ref(graph: UnifiedCircuitGraph, comp: ComponentEntity) -> ScopedObjectRef:
    doc_uuid = graph.project.primary_pcb_doc_uuid or (
        comp.schematic_doc_uuids[0] if comp.schematic_doc_uuids else "UNSCOPED"
    )
    local_id = comp.pcb_primitive_id or comp.unique_id
    obj_type = "PCB_FOOTPRINT" if comp.pcb_primitive_id else "COMPONENT"
    return ScopedObjectRef(
        project_uuid=graph.project.project_uuid,
        doc_uuid=doc_uuid,
        object_type=obj_type,
        local_id=local_id,
    )


def _placement_ref(graph: UnifiedCircuitGraph, placement: PcbPlacement) -> ScopedObjectRef:
    return ScopedObjectRef(
        project_uuid=graph.project.project_uuid,
        doc_uuid=placement.doc_uuid,
        object_type="PCB_FOOTPRINT",
        local_id=placement.primitive_id,
    )


def _doc_ref(doc: DocumentRef) -> ScopedObjectRef:
    return ScopedObjectRef(
        project_uuid=doc.project_uuid,
        doc_uuid=doc.doc_uuid,
        object_type=f"DOC_{doc.doc_type.value}",
        local_id=doc.doc_uuid,
    )


def _align_documents(
    left: UnifiedCircuitGraph,
    right: UnifiedCircuitGraph,
) -> tuple[list[ObjectAlignmentRecord], dict[str, str]]:
    """按作用域对齐文档（优先精确 doc_uuid，其次同类型唯一 doc_name，不猜配多解）。"""
    alignments: list[ObjectAlignmentRecord] = []
    doc_map: dict[str, str] = {}
    right_by_uuid = {d.doc_uuid: d for d in right.documents}
    right_by_type_name: dict[tuple[str, str], list[DocumentRef]] = {}
    for doc in right.documents:
        right_by_type_name.setdefault((doc.doc_type.value, doc.doc_name), []).append(doc)

    matched_right_uuids: set[str] = set()
    for ldoc in left.documents:
        if ldoc.doc_uuid in right_by_uuid:
            rdoc = right_by_uuid[ldoc.doc_uuid]
            same_type = rdoc.doc_type == ldoc.doc_type
            alignments.append(
                ObjectAlignmentRecord(
                    left_ref=_doc_ref(ldoc),
                    right_ref=_doc_ref(rdoc),
                    alignment_basis="DOC_UUID_EXACT" if same_type else "DOC_UUID_TYPE_MISMATCH",
                    id_preserved=same_type,
                    verified=same_type,
                )
            )
            if same_type:
                doc_map[ldoc.doc_uuid] = rdoc.doc_uuid
                matched_right_uuids.add(rdoc.doc_uuid)
            continue

        candidates = right_by_type_name.get((ldoc.doc_type.value, ldoc.doc_name), [])
        if len(candidates) == 1 and candidates[0].doc_uuid not in matched_right_uuids:
            rdoc = candidates[0]
            alignments.append(
                ObjectAlignmentRecord(
                    left_ref=_doc_ref(ldoc),
                    right_ref=_doc_ref(rdoc),
                    alignment_basis="DOC_TYPE_AND_NAME_REMAPPED",
                    id_preserved=False,
                    verified=True,
                )
            )
            doc_map[ldoc.doc_uuid] = rdoc.doc_uuid
            matched_right_uuids.add(rdoc.doc_uuid)
        else:
            alignments.append(
                ObjectAlignmentRecord(
                    left_ref=_doc_ref(ldoc),
                    right_ref=None,
                    alignment_basis="DOC_MISSING_OR_AMBIGUOUS_RIGHT",
                    id_preserved=False,
                    verified=False,
                )
            )

    for rdoc in right.documents:
        if rdoc.doc_uuid not in matched_right_uuids:
            alignments.append(
                ObjectAlignmentRecord(
                    left_ref=None,
                    right_ref=_doc_ref(rdoc),
                    alignment_basis="DOC_ADDED_RIGHT",
                    id_preserved=False,
                    verified=False,
                )
            )
    return alignments, doc_map


def _align_components(
    left: UnifiedCircuitGraph,
    right: UnifiedCircuitGraph,
    doc_map: dict[str, str],
) -> tuple[list[ObjectAlignmentRecord], dict[str, str], dict[str, bool]]:
    """按物理件 unique_id 对齐器件，并检查库引用与图元 ID 是否保留或重映射。"""
    alignments: list[ObjectAlignmentRecord] = []
    # 记录 (left_local_id -> component_unique_id) 便于期望索引解析。
    prim_to_uid: dict[str, str] = {}
    verified_uids: dict[str, bool] = {}

    for uid, lcomp in sorted(left.components.items()):
        if lcomp.pcb_primitive_id:
            prim_to_uid[lcomp.pcb_primitive_id] = uid
        prim_to_uid[uid] = uid
        rcomp = right.components.get(uid)
        if rcomp is None:
            verified_uids[uid] = False
            alignments.append(
                ObjectAlignmentRecord(
                    left_ref=_component_ref(left, lcomp),
                    right_ref=None,
                    alignment_basis="COMPONENT_MISSING_RIGHT",
                    id_preserved=False,
                    verified=False,
                )
            )
            continue

        if rcomp.pcb_primitive_id:
            prim_to_uid[rcomp.pcb_primitive_id] = uid

        lref = _component_ref(left, lcomp)
        rref = _component_ref(right, rcomp)
        lib_ok = lcomp.library_verified and rcomp.library_verified
        doc_preserved = lref.doc_uuid == rref.doc_uuid
        doc_mapped = doc_map.get(lref.doc_uuid) == rref.doc_uuid
        local_preserved = lref.local_id == rref.local_id
        id_preserved = doc_preserved and local_preserved
        verified = lib_ok and (doc_preserved or doc_mapped)
        verified_uids[uid] = verified
        basis = (
            "UNIQUE_ID_AND_PRIMITIVE_PRESERVED"
            if (verified and id_preserved)
            else "UNIQUE_ID_REMAPPED"
            if verified
            else "UNIQUE_ID_UNVERIFIED_LIB_OR_SCOPE"
        )
        alignments.append(
            ObjectAlignmentRecord(
                left_ref=lref,
                right_ref=rref,
                alignment_basis=basis,
                id_preserved=id_preserved,
                verified=verified,
            )
        )

    for uid, rcomp in sorted(right.components.items()):
        if uid not in left.components:
            if rcomp.pcb_primitive_id:
                prim_to_uid[rcomp.pcb_primitive_id] = uid
            prim_to_uid[uid] = uid
            verified_uids[uid] = rcomp.library_verified
            alignments.append(
                ObjectAlignmentRecord(
                    left_ref=None,
                    right_ref=_component_ref(right, rcomp),
                    alignment_basis="COMPONENT_ADDED_RIGHT",
                    id_preserved=False,
                    verified=False,
                )
            )

    return alignments, prim_to_uid, verified_uids


def _normalize_net_endpoints(
    graph: UnifiedCircuitGraph,
    net: NetEntity,
) -> frozenset[tuple[str, str]]:
    """把网络端点规范化为 (component_unique_id, pin_number_or_id)，消除跨副本 doc_uuid 噪音。"""
    endpoints: set[tuple[str, str]] = set()
    for pkey in net.pin_keys:
        pin = graph.pins.get(pkey)
        if pin is not None:
            endpoints.add((pin.component_unique_id, pin.pin_number or pin.pin_id))
        else:
            endpoints.add(("MISSING_PIN_ENTITY", pkey))
    return frozenset(endpoints)


def _index_expectations(
    expectations: list[VerificationExpectation] | None,
    prim_to_uid: dict[str, str],
) -> tuple[
    dict[tuple[str, str], tuple[str, ExpectedFieldCheck, float]],
    list[tuple[str, VerificationExpectation]],
]:
    """建立按 (目标标识, 字段名) 索引的预期表，供预期变化与非预期变化客观归类。"""
    indexed: dict[tuple[str, str], tuple[str, ExpectedFieldCheck, float]] = {}
    ordered: list[tuple[str, VerificationExpectation]] = []
    if not expectations:
        return indexed, ordered

    for idx, exp in enumerate(expectations, start=1):
        op_id = f"expectation-{idx:03d}"
        ordered.append((op_id, exp))
        local_id = exp.target_scope_key.local_id
        resolved_uid = prim_to_uid.get(local_id, local_id)
        for check in exp.checks:
            tol = (
                check.tolerance_mil
                if check.tolerance_mil is not None
                else exp.geometry_tolerance_mil
            )
            indexed[(resolved_uid, check.field_name)] = (op_id, check, tol)
            indexed[(local_id, check.field_name)] = (op_id, check, tol)
    return indexed, ordered


def _compare_placements(
    left: UnifiedCircuitGraph,
    right: UnifiedCircuitGraph,
    exp_index: dict[tuple[str, str], tuple[str, ExpectedFieldCheck, float]],
    expected_changes: list[ClassifiedChange],
    unexpected_changes: list[ClassifiedChange],
    missing_items: list[MissingItem],
    incomparable_items: list[IncomparableItem],
) -> None:
    """逐器件比对 PCB 位姿，按 0.0001 mil 精度识别预期移动与非目标漂移。"""
    all_uids = sorted(set(left.components.keys()) | set(right.components.keys()))
    for uid in all_uids:
        if uid not in left.components or uid not in right.components:
            continue
        lplace = left.pcb_placements.get(uid)
        rplace = right.pcb_placements.get(uid)
        if lplace is None and rplace is None:
            continue
        if lplace is None or rplace is None:
            side = "LEFT" if lplace is None else "RIGHT"
            ref = (
                _placement_ref(right, rplace)
                if rplace is not None
                else _placement_ref(left, lplace)  # type: ignore[arg-type]
            )
            missing_items.append(
                MissingItem(
                    side=side,
                    category="PCB_PLACEMENT",
                    target_ref=ref,
                    description=f"器件 {uid} 在 {side} 侧缺少 PCB 位姿数据",
                )
            )
            incomparable_items.append(
                IncomparableItem(
                    category="PCB_PLACEMENT",
                    target_ref=ref,
                    reason=f"{side} 侧缺少 PCB 位姿，无法比对坐标/层/角度",
                )
            )
            continue

        rref = _placement_ref(right, rplace)
        # 1. 数值位姿字段（x_mil / y_mil / angle_deg）按 0.0001 mil 容差比对。
        for field in ("x_mil", "y_mil", "angle_deg"):
            lval: float = getattr(lplace, field)
            rval: float = getattr(rplace, field)
            exp_hit = exp_index.get((uid, field)) or exp_index.get((lplace.primitive_id, field))
            tol = exp_hit[2] if exp_hit is not None else GEOMETRY_TOLERANCE_MIL
            if _float_equal(lval, rval, tol):
                continue
            if exp_hit is not None:
                op_id, check, check_tol = exp_hit
                expected_changes.append(
                    ClassifiedChange(
                        change_kind="PCB_PLACEMENT_CHANGE",
                        operation_id=op_id,
                        target_ref=rref,
                        field_name=field,
                        left_value=lval,
                        right_value=rval,
                        expected_value=check.expected_value,
                        tolerance_mil=check_tol,
                        source=rplace.source,
                    )
                )
            else:
                unexpected_changes.append(
                    ClassifiedChange(
                        change_kind="UNEXPECTED_PCB_DRIFT",
                        target_ref=rref,
                        field_name=field,
                        left_value=lval,
                        right_value=rval,
                        tolerance_mil=GEOMETRY_TOLERANCE_MIL,
                        source=rplace.source,
                        notes=f"非目标器件或未预期字段 {uid}.{field} 发生位姿漂移",
                    )
                )

        # 2. 严格离散位姿字段（side / locked），严禁容差。
        for field in _EXACT_PLACEMENT_FIELDS:
            lraw = getattr(lplace, field)
            rraw = getattr(rplace, field)
            lval_cmp = lraw.value if hasattr(lraw, "value") else lraw
            rval_cmp = rraw.value if hasattr(rraw, "value") else rraw
            if lval_cmp == rval_cmp:
                continue
            exp_hit = exp_index.get((uid, field)) or exp_index.get((lplace.primitive_id, field))
            if exp_hit is not None:
                op_id, check, _ = exp_hit
                expected_changes.append(
                    ClassifiedChange(
                        change_kind="PCB_PLACEMENT_CHANGE",
                        operation_id=op_id,
                        target_ref=rref,
                        field_name=field,
                        left_value=lval_cmp,
                        right_value=rval_cmp,
                        expected_value=check.expected_value,
                        source=rplace.source,
                    )
                )
            else:
                unexpected_changes.append(
                    ClassifiedChange(
                        change_kind="UNEXPECTED_PCB_DRIFT",
                        target_ref=rref,
                        field_name=field,
                        left_value=lval_cmp,
                        right_value=rval_cmp,
                        source=rplace.source,
                        notes=f"器件 {uid}.{field} 发生未预期变化",
                    )
                )


def _compare_components(
    left: UnifiedCircuitGraph,
    right: UnifiedCircuitGraph,
    exp_index: dict[tuple[str, str], tuple[str, ExpectedFieldCheck, float]],
    expected_changes: list[ClassifiedChange],
    unexpected_changes: list[ClassifiedChange],
) -> None:
    """比对器件增删与非几何属性变化（含计划外删除与未授权改值）。"""
    for uid, lcomp in sorted(left.components.items()):
        if uid not in right.components:
            lref = _component_ref(left, lcomp)
            exp_hit = exp_index.get((uid, "exists"))
            if exp_hit is not None and exp_hit[1].expected_value is False:
                expected_changes.append(
                    ClassifiedChange(
                        change_kind="COMPONENT_REMOVED",
                        operation_id=exp_hit[0],
                        target_ref=lref,
                        field_name="exists",
                        left_value=True,
                        right_value=False,
                        expected_value=False,
                    )
                )
            else:
                unexpected_changes.append(
                    ClassifiedChange(
                        change_kind="UNEXPECTED_COMPONENT_REMOVED",
                        target_ref=lref,
                        field_name="exists",
                        left_value=True,
                        right_value=False,
                        notes=f"器件 {uid} ({lcomp.designator}) 发生计划外删除",
                    )
                )
            continue

        rcomp = right.components[uid]
        rref = _component_ref(right, rcomp)
        for field in _EXACT_COMPONENT_FIELDS:
            lval = getattr(lcomp, field)
            rval = getattr(rcomp, field)
            if lval == rval:
                continue
            exp_hit = exp_index.get((uid, field))
            if exp_hit is not None:
                expected_changes.append(
                    ClassifiedChange(
                        change_kind="COMPONENT_FIELD_CHANGE",
                        operation_id=exp_hit[0],
                        target_ref=rref,
                        field_name=field,
                        left_value=lval,
                        right_value=rval,
                        expected_value=exp_hit[1].expected_value,
                    )
                )
            else:
                unexpected_changes.append(
                    ClassifiedChange(
                        change_kind="UNEXPECTED_COMPONENT_CHANGE",
                        target_ref=rref,
                        field_name=field,
                        left_value=lval,
                        right_value=rval,
                        notes=f"器件 {uid}.{field} 发生未预期变化",
                    )
                )

        # 自定义属性逐键比对（区分键不存在与空字符串）。
        all_keys = sorted(set(lcomp.attributes.keys()) | set(rcomp.attributes.keys()))
        for key in all_keys:
            l_present = key in lcomp.attributes
            r_present = key in rcomp.attributes
            lval = lcomp.attributes.get(key) if l_present else None
            rval = rcomp.attributes.get(key) if r_present else None
            if l_present == r_present and lval == rval:
                continue
            attr_field = f"attr:{key}"
            exp_hit = exp_index.get((uid, attr_field)) or exp_index.get((uid, key))
            if exp_hit is not None:
                expected_changes.append(
                    ClassifiedChange(
                        change_kind="COMPONENT_ATTR_CHANGE",
                        operation_id=exp_hit[0],
                        target_ref=rref,
                        field_name=attr_field,
                        left_value=lval,
                        right_value=rval,
                        expected_value=exp_hit[1].expected_value,
                    )
                )
            else:
                unexpected_changes.append(
                    ClassifiedChange(
                        change_kind="UNEXPECTED_COMPONENT_ATTR_CHANGE",
                        target_ref=rref,
                        field_name=attr_field,
                        left_value=lval,
                        right_value=rval,
                        notes=f"器件 {uid} 属性 {key} 发生未预期变化",
                    )
                )

    for uid, rcomp in sorted(right.components.items()):
        if uid in left.components:
            continue
        rref = _component_ref(right, rcomp)
        exp_hit = exp_index.get((uid, "exists"))
        if exp_hit is not None and exp_hit[1].expected_value is True:
            expected_changes.append(
                ClassifiedChange(
                    change_kind="COMPONENT_ADDED",
                    operation_id=exp_hit[0],
                    target_ref=rref,
                    field_name="exists",
                    left_value=False,
                    right_value=True,
                    expected_value=True,
                )
            )
        else:
            unexpected_changes.append(
                ClassifiedChange(
                    change_kind="UNEXPECTED_COMPONENT_ADDED",
                    target_ref=rref,
                    field_name="exists",
                    left_value=False,
                    right_value=True,
                    notes=f"器件 {uid} ({rcomp.designator}) 为计划外新增",
                )
            )


def _compare_nets(
    left: UnifiedCircuitGraph,
    right: UnifiedCircuitGraph,
    exp_index: dict[tuple[str, str], tuple[str, ExpectedFieldCheck, float]],
    expected_changes: list[ClassifiedChange],
    unexpected_changes: list[ClassifiedChange],
    missing_items: list[MissingItem],
) -> None:
    """比对网络增删、空网标志与规范化端点连接变化（严禁容差）。"""
    all_net_keys = sorted(set(left.nets.keys()) | set(right.nets.keys()))
    for nkey in all_net_keys:
        lnet = left.nets.get(nkey)
        rnet = right.nets.get(nkey)
        if lnet is not None and lnet.has_missing_evidence:
            missing_items.append(
                MissingItem(
                    side="LEFT",
                    category="NET_EVIDENCE",
                    description=f"左侧网络 {nkey} 存在关键连接证据缺失",
                )
            )
        if rnet is not None and rnet.has_missing_evidence:
            missing_items.append(
                MissingItem(
                    side="RIGHT",
                    category="NET_EVIDENCE",
                    description=f"右侧网络 {nkey} 存在关键连接证据缺失",
                )
            )

        if lnet is None and rnet is not None:
            exp_hit = exp_index.get((nkey, "net_exists"))
            if exp_hit is not None and exp_hit[1].expected_value is True:
                expected_changes.append(
                    ClassifiedChange(
                        change_kind="NET_ADDED",
                        operation_id=exp_hit[0],
                        field_name=f"net:{nkey}",
                        left_value=None,
                        right_value=rnet.net_name,
                        expected_value=True,
                    )
                )
            else:
                unexpected_changes.append(
                    ClassifiedChange(
                        change_kind="UNEXPECTED_NET_CHANGE",
                        field_name=f"net:{nkey}",
                        left_value=None,
                        right_value=rnet.net_name,
                        notes=f"出现计划外新增网络 {nkey}",
                    )
                )
            continue

        if lnet is not None and rnet is None:
            exp_hit = exp_index.get((nkey, "net_exists"))
            if exp_hit is not None and exp_hit[1].expected_value is False:
                expected_changes.append(
                    ClassifiedChange(
                        change_kind="NET_REMOVED",
                        operation_id=exp_hit[0],
                        field_name=f"net:{nkey}",
                        left_value=lnet.net_name,
                        right_value=None,
                        expected_value=False,
                    )
                )
            else:
                unexpected_changes.append(
                    ClassifiedChange(
                        change_kind="UNEXPECTED_NET_CHANGE",
                        field_name=f"net:{nkey}",
                        left_value=lnet.net_name,
                        right_value=None,
                        notes=f"网络 {nkey} 发生计划外消失",
                    )
                )
            continue

        assert lnet is not None and rnet is not None
        l_eps = _normalize_net_endpoints(left, lnet)
        r_eps = _normalize_net_endpoints(right, rnet)
        if (
            lnet.net_name != rnet.net_name
            or lnet.is_explicit_empty != rnet.is_explicit_empty
            or l_eps != r_eps
        ):
            exp_hit = exp_index.get((nkey, "net_endpoints")) or exp_index.get((nkey, "net_name"))
            if exp_hit is not None:
                expected_changes.append(
                    ClassifiedChange(
                        change_kind="NET_CONNECTION_CHANGE",
                        operation_id=exp_hit[0],
                        field_name=f"net:{nkey}",
                        left_value=sorted(l_eps),
                        right_value=sorted(r_eps),
                        expected_value=exp_hit[1].expected_value,
                    )
                )
            else:
                unexpected_changes.append(
                    ClassifiedChange(
                        change_kind="UNEXPECTED_NET_CHANGE",
                        field_name=f"net:{nkey}",
                        left_value={"net_name": lnet.net_name, "endpoints": sorted(l_eps)},
                        right_value={"net_name": rnet.net_name, "endpoints": sorted(r_eps)},
                        notes=f"网络 {nkey} 连接关系或名称发生非预期变化",
                    )
                )


def _max_points_delta(left: list[Point2DMil], right: list[Point2DMil]) -> float | None:
    if len(left) != len(right):
        return None
    if not left:
        return 0.0
    return max(
        max(abs(lp.x_mil - rp.x_mil), abs(lp.y_mil - rp.y_mil))
        for lp, rp in zip(left, right, strict=True)
    )


def _compare_routing_primitives(
    left: UnifiedCircuitGraph,
    right: UnifiedCircuitGraph,
    routing_diffs: list[RoutingPrimitiveDiff],
    missing_items: list[MissingItem],
    incomparable_items: list[IncomparableItem],
) -> None:
    """当计划或图提供走线图元时，逐图元核对网络、层与几何。"""
    if left.pcb_routing_primitives is None and right.pcb_routing_primitives is None:
        return
    if left.pcb_routing_primitives is None or right.pcb_routing_primitives is None:
        side = "LEFT" if left.pcb_routing_primitives is None else "RIGHT"
        missing_items.append(
            MissingItem(
                side=side,
                category="ROUTING_PRIMITIVES",
                description=f"{side} 侧未提供 pcb_routing_primitives，覆盖范围不对等",
            )
        )
        incomparable_items.append(
            IncomparableItem(
                category="ROUTING_PRIMITIVES",
                reason=f"{side} 侧缺少逐图元走线数据，无法进行局部走线核对",
            )
        )
        return

    lmap: dict[str, PcbRoutingPrimitive] = {p.primitive_id: p for p in left.pcb_routing_primitives}
    rmap: dict[str, PcbRoutingPrimitive] = {p.primitive_id: p for p in right.pcb_routing_primitives}
    for pid in sorted(set(lmap.keys()) | set(rmap.keys())):
        lp = lmap.get(pid)
        rp = rmap.get(pid)
        if lp is None and rp is not None:
            routing_diffs.append(
                RoutingPrimitiveDiff(
                    primitive_id=pid,
                    change_type="ADDED",
                    net_name=rp.net_name,
                    layer=rp.layer,
                    details=f"新增走线/过孔图元 {rp.kind}",
                )
            )
        elif lp is not None and rp is None:
            routing_diffs.append(
                RoutingPrimitiveDiff(
                    primitive_id=pid,
                    change_type="REMOVED",
                    net_name=lp.net_name,
                    layer=lp.layer,
                    details=f"删除走线/过孔图元 {lp.kind}",
                )
            )
        else:
            assert lp is not None and rp is not None
            delta = _max_points_delta(lp.points_mil, rp.points_mil)
            width_changed = (lp.width_mil is None) != (rp.width_mil is None) or (
                lp.width_mil is not None
                and rp.width_mil is not None
                and not _float_equal(lp.width_mil, rp.width_mil, GEOMETRY_TOLERANCE_MIL)
            )
            geom_changed = delta is None or delta > GEOMETRY_TOLERANCE_MIL
            if (
                lp.kind != rp.kind
                or lp.net_name != rp.net_name
                or lp.layer != rp.layer
                or width_changed
                or geom_changed
            ):
                routing_diffs.append(
                    RoutingPrimitiveDiff(
                        primitive_id=pid,
                        change_type="MODIFIED",
                        net_name=rp.net_name,
                        layer=rp.layer,
                        geometry_delta_mil=delta,
                        details="走线网络、层、线宽或几何端点发生变化",
                    )
                )


def _compare_issues(
    left: UnifiedCircuitGraph,
    right: UnifiedCircuitGraph,
    preexisting_issues: list[DiagnosticItem],
    new_issues: list[DiagnosticItem],
    unexpected_changes: list[ClassifiedChange],
    missing_items: list[MissingItem],
) -> None:
    """严格分离原工程既有问题与本次新增问题；未经审批消失的既有问题记为非预期变化。"""
    preexisting_issues.extend(left.coverage.preexisting_issues)
    left_pre_keys = {(i.code, i.message) for i in left.coverage.preexisting_issues}
    right_pre_keys = {(i.code, i.message) for i in right.coverage.preexisting_issues}

    for item in left.coverage.preexisting_issues:
        if (item.code, item.message) not in right_pre_keys:
            unexpected_changes.append(
                ClassifiedChange(
                    change_kind="UNAPPROVED_PREEXISTING_CHANGE",
                    target_ref=item.target,
                    field_name=f"preexisting:{item.code}",
                    left_value=item.message,
                    right_value=None,
                    notes="原工程既有问题在右侧消失，需确认是否未经审批被静默修改",
                )
            )

    for item in right.coverage.preexisting_issues:
        if (item.code, item.message) not in left_pre_keys:
            new_issues.append(item)

    # 检测右侧新增的引脚/焊盘电气冲突或未解身份（保留 doc_uuid 防止跨页重号 pin_id 漏报）。
    left_conflict_pins = {
        (p.component_unique_id, p.doc_uuid, p.pin_id)
        for p in left.pins.values()
        if p.net_conflict or p.geometry_conflict
    }
    for pin in right.pins.values():
        if (pin.net_conflict or pin.geometry_conflict) and (
            pin.component_unique_id,
            pin.doc_uuid,
            pin.pin_id,
        ) not in left_conflict_pins:
            new_issues.append(
                DiagnosticItem(
                    code="NEW_PIN_CONFLICT",
                    message=f"引脚 {pin.pin_key} 出现新增网络或几何冲突",
                    severity=DiagnosticSeverity.ERROR,
                )
            )

    left_conflict_pads = {
        (p.component_unique_id, p.pad_id)
        for p in left.pads.values()
        if p.match_state == EndpointMatchState.CONFLICT
    }
    for pad in right.pads.values():
        if (
            pad.match_state == EndpointMatchState.CONFLICT
            and (pad.component_unique_id, pad.pad_id) not in left_conflict_pads
        ):
            new_issues.append(
                DiagnosticItem(
                    code="NEW_PAD_NET_CONFLICT",
                    message=f"焊盘 {pad.pad_key} 出现新增原理图/PCB 网络冲突",
                    severity=DiagnosticSeverity.ERROR,
                )
            )

    if right.coverage.identities_unresolved > left.coverage.identities_unresolved:
        new_issues.append(
            DiagnosticItem(
                code="NEW_UNRESOLVED_IDENTITIES",
                message=(
                    f"未消歧身份数从 {left.coverage.identities_unresolved} "
                    f"增至 {right.coverage.identities_unresolved}"
                ),
                severity=DiagnosticSeverity.ERROR,
            )
        )

    for item in left.coverage.missing_items:
        missing_items.append(
            MissingItem(
                side="LEFT",
                category=item.code,
                target_ref=item.target,
                description=item.message,
            )
        )
    for item in right.coverage.missing_items:
        missing_items.append(
            MissingItem(
                side="RIGHT",
                category=item.code,
                target_ref=item.target,
                description=item.message,
            )
        )


def _read_right_field(
    right: UnifiedCircuitGraph,
    uid: str,
    field_name: str,
) -> tuple[bool, Any, str]:
    """从右侧图读取指定目标字段的实测值；缺失时返回 comparable=False。"""
    if field_name == "exists":
        return True, uid in right.components, ""

    comp = right.components.get(uid)
    if comp is None:
        return False, None, f"右侧图中未找到器件 {uid}"

    if field_name in _NUMERIC_PLACEMENT_FIELDS or field_name in _EXACT_PLACEMENT_FIELDS:
        place = right.pcb_placements.get(uid)
        if place is None:
            return False, None, f"右侧图中缺少器件 {uid} 的 PCB 位姿"
        val = getattr(place, field_name)
        if val is None:
            return False, None, f"右侧图中器件 {uid}.{field_name} 为缺失状态"
        return True, (val.value if hasattr(val, "value") else val), ""

    if field_name in _EXACT_COMPONENT_FIELDS:
        val = getattr(comp, field_name)
        if val is None:
            return False, None, f"右侧图中器件 {uid}.{field_name} 数据缺失"
        return True, val, ""

    if field_name.startswith("attr:"):
        key = field_name[len("attr:") :]
        return True, comp.attributes.get(key), ""

    if field_name in comp.attributes:
        return True, comp.attributes[field_name], ""

    return False, None, f"右侧图中无法解析字段 {field_name}"


def _evaluate_expectations(
    right: UnifiedCircuitGraph,
    ordered_expectations: list[tuple[str, VerificationExpectation]],
    prim_to_uid: dict[str, str],
    verified_uids: dict[str, bool],
    incomparable_items: list[IncomparableItem],
) -> list[ExpectationCheck]:
    """逐项计算客观 expected_vs_actual，不汇总任何成功/失败结论。"""
    results: list[ExpectationCheck] = []
    for op_id, exp in ordered_expectations:
        local_id = exp.target_scope_key.local_id
        uid = prim_to_uid.get(local_id, local_id)
        for check in exp.checks:
            if check.field_name != "exists" and verified_uids.get(uid) is False:
                comparable, actual, reason = (
                    False,
                    None,
                    f"目标器件 {uid} 身份对齐或库引用未核验，禁止判定为可比实测匹配",
                )
            else:
                comparable, actual, reason = _read_right_field(right, uid, check.field_name)
            tol = (
                check.tolerance_mil
                if check.tolerance_mil is not None
                else (
                    None
                    if check.is_identity_or_net
                    else (
                        exp.geometry_tolerance_mil
                        if check.field_name in _NUMERIC_PLACEMENT_FIELDS
                        else None
                    )
                )
            )
            if not comparable:
                incomparable_items.append(
                    IncomparableItem(
                        category="EXPECTATION_CHECK",
                        target_ref=exp.target_scope_key,
                        reason=reason,
                    )
                )
                results.append(
                    ExpectationCheck(
                        operation_id=op_id,
                        target_ref=exp.target_scope_key,
                        field_name=check.field_name,
                        expected_value=check.expected_value,
                        actual_value=None,
                        tolerance_mil=tol,
                        comparable=False,
                        matches=None,
                        reason=reason,
                    )
                )
                continue

            if (
                not check.is_identity_or_net
                and tol is not None
                and isinstance(check.expected_value, (int, float))
                and isinstance(actual, (int, float))
                and not isinstance(check.expected_value, bool)
                and not isinstance(actual, bool)
            ):
                matched = _float_equal(float(check.expected_value), float(actual), tol)
            else:
                matched = actual == check.expected_value

            results.append(
                ExpectationCheck(
                    operation_id=op_id,
                    target_ref=exp.target_scope_key,
                    field_name=check.field_name,
                    expected_value=check.expected_value,
                    actual_value=actual,
                    tolerance_mil=tol,
                    comparable=True,
                    matches=matched,
                    reason="" if matched else "实测值与预期不符",
                )
            )
    return results


def diff(
    left: UnifiedCircuitGraph,
    right: UnifiedCircuitGraph,
    purpose: DiffPurpose,
    expectations: list[VerificationExpectation] | None = None,
) -> GraphDiffReport:
    """计算两份统一工程图的客观差异报告（纯函数，严禁判定执行成功）。"""
    if purpose == DiffPurpose.EXECUTION_READBACK and not expectations:
        raise ValueError("purpose 为 EXECUTION_READBACK 时 expectations 必填且非空")

    doc_alignments, doc_map = _align_documents(left, right)
    comp_alignments, prim_to_uid, verified_uids = _align_components(left, right, doc_map)
    identity_alignment = [*doc_alignments, *comp_alignments]

    exp_index, ordered_expectations = _index_expectations(expectations, prim_to_uid)

    expected_changes: list[ClassifiedChange] = []
    unexpected_changes: list[ClassifiedChange] = []
    preexisting_issues: list[DiagnosticItem] = []
    new_issues: list[DiagnosticItem] = []
    missing_items: list[MissingItem] = []
    incomparable_items: list[IncomparableItem] = []
    routing_diffs: list[RoutingPrimitiveDiff] = []

    _compare_components(left, right, exp_index, expected_changes, unexpected_changes)
    _compare_placements(
        left,
        right,
        exp_index,
        expected_changes,
        unexpected_changes,
        missing_items,
        incomparable_items,
    )
    _compare_nets(left, right, exp_index, expected_changes, unexpected_changes, missing_items)
    _compare_routing_primitives(left, right, routing_diffs, missing_items, incomparable_items)
    _compare_issues(
        left,
        right,
        preexisting_issues,
        new_issues,
        unexpected_changes,
        missing_items,
    )

    expected_vs_actual: list[ExpectationCheck] | None = None
    if ordered_expectations:
        expected_vs_actual = _evaluate_expectations(
            right, ordered_expectations, prim_to_uid, verified_uids, incomparable_items
        )

    digest_seed = canonical_digest(
        {
            "purpose": purpose.value,
            "left": left.graph_digest,
            "right": right.graph_digest,
            "expectations": expectations or [],
        }
    )
    diff_id = f"diff-{purpose.value.lower()}-{digest_seed[:12]}"

    return GraphDiffReport(
        diff_id=diff_id,
        purpose=purpose,
        left_graph_digest=left.graph_digest,
        right_graph_digest=right.graph_digest,
        identity_alignment=identity_alignment,
        expected_changes=expected_changes,
        unexpected_changes=unexpected_changes,
        preexisting_issues=preexisting_issues,
        new_issues=new_issues,
        missing_data_items=missing_items,
        incomparable_items=incomparable_items,
        routing_primitive_diffs=routing_diffs,
        expected_vs_actual=expected_vs_actual,
    )


class GraphDiffEngine:
    """实现 GraphDiffProtocol 的无状态差异计算引擎封装。"""

    def diff(
        self,
        left: UnifiedCircuitGraph,
        right: UnifiedCircuitGraph,
        purpose: DiffPurpose,
        expectations: list[VerificationExpectation] | None = None,
    ) -> GraphDiffReport:
        return diff(left, right, purpose, expectations)
