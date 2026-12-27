"""PCB 模块分区包围盒与原点绝对坐标规划实现（单位：mil，默认保持板面与旋转角度）。"""

from __future__ import annotations

import math
from dataclasses import dataclass

from contracts import (
    GEOMETRY_TOLERANCE_MIL,
    BBoxMil,
    ComponentMoveSpec,
    DocType,
    ExpectedFieldCheck,
    ModuleCandidate,
    ModulePartitionResult,
    OperationType,
    PcbMoveComponentPayload,
    PCBOrganizePlan,
    PcbPlacement,
    PcbZoneSpec,
    ReversibilityCandidate,
    RiskLevel,
    ScopedObjectRef,
    TypedOperation,
    UnifiedCircuitGraph,
    VerificationExpectation,
    canonical_digest,
)

# 未知封装尺寸时的默认保守占位半径（单位 mil，显式标为 verified=False）。
_FALLBACK_HALF_WIDTH_MIL = 60.0
_FALLBACK_HALF_HEIGHT_MIL = 50.0


@dataclass(frozen=True, slots=True)
class OrganizeOptions:
    """PCB 分区规划参数配置。"""

    plan_id: str | None = None
    target_module_ids: tuple[str, ...] | None = None
    board_margin_mil: float = 100.0
    zone_gap_mil: float = 80.0
    component_pitch_x_mil: float = 180.0
    component_pitch_y_mil: float = 160.0
    reject_verified_collision: bool = True


def _validate_options(cfg: OrganizeOptions) -> None:
    for name, value, strict_pos in (
        ("board_margin_mil", cfg.board_margin_mil, False),
        ("zone_gap_mil", cfg.zone_gap_mil, False),
        ("component_pitch_x_mil", cfg.component_pitch_x_mil, True),
        ("component_pitch_y_mil", cfg.component_pitch_y_mil, True),
    ):
        if not math.isfinite(value) or (value <= 0 if strict_pos else value < 0):
            raise ValueError(f"非法规划参数 {name}={value!r}")


def _boxes_overlap(a: BBoxMil, b: BBoxMil) -> bool:
    sep_x = a.max_x_mil <= b.min_x_mil or b.max_x_mil <= a.min_x_mil
    sep_y = a.max_y_mil <= b.min_y_mil or b.max_y_mil <= a.min_y_mil
    return not (sep_x or sep_y)


def _check_placement_geometry(
    *,
    placements: list[ComponentMoveSpec],
    graph: UnifiedCircuitGraph,
    untouched: set[str],
    board_bounds: tuple[float, float, float, float],
    outline_verified: bool,
    warnings: list[str],
    reject_verified_collision: bool,
) -> None:
    """确定性核查目标包围盒之间、与保护集静止器件及与板框的几何碰撞/越界。"""
    min_x, min_y, max_x, max_y = board_bounds

    # 1. 目标器件相互碰撞检测。
    for i, pa in enumerate(placements):
        ba = pa.estimated_bbox_mil
        if ba is None:
            continue
        if (
            ba.min_x_mil < min_x
            or ba.max_x_mil > max_x
            or ba.min_y_mil < min_y
            or ba.max_y_mil > max_y
        ):
            msg = f"器件 {pa.designator} ({pa.component_unique_id}) 目标包围盒越出板框范围"
            if outline_verified and ba.verified and reject_verified_collision:
                raise ValueError(f"GEOMETRY_OUT_OF_BOUNDS: {msg}")
            warnings.append(f"{msg}（需工程师复核）")

        for pb in placements[i + 1 :]:
            bb = pb.estimated_bbox_mil
            if bb is None or pa.target_side != pb.target_side:
                continue
            if _boxes_overlap(ba, bb):
                msg = (
                    f"目标移动器件 {pa.designator} 与 {pb.designator} 在 {pa.target_side.value} 面"
                    "包围盒发生重叠碰撞"
                )
                if ba.verified and bb.verified and reject_verified_collision:
                    raise ValueError(f"GEOMETRY_COLLISION: {msg}")
                warnings.append(f"{msg}（估算尺寸未核实，需工程师复核）")

    # 2. 目标器件与保护集静止器件碰撞检测。
    for uid in sorted(untouched):
        uplace = graph.pcb_placements.get(uid)
        if uplace is None or uplace.bbox_mil is None:
            continue
        ubox = uplace.bbox_mil
        udes = graph.components[uid].designator if uid in graph.components else uid
        for mv in placements:
            mbox = mv.estimated_bbox_mil
            if mbox is None or mv.target_side != uplace.side:
                continue
            if _boxes_overlap(mbox, ubox):
                msg = (
                    f"目标移动器件 {mv.designator} 与保护集静止器件 {udes} ({uid}) "
                    f"在 {mv.target_side.value} 面包围盒发生重叠碰撞"
                )
                if mbox.verified and ubox.verified and reject_verified_collision:
                    raise ValueError(f"GEOMETRY_COLLISION: {msg}")
                warnings.append(f"{msg}（估算尺寸未核实，需工程师复核）")


def _round_mil(value: float) -> float:
    return round(value, 4)


def _compute_board_bounds(
    graph: UnifiedCircuitGraph,
    warnings: list[str],
) -> tuple[float, float, float, float, bool]:
    outline = graph.pcb_routing_summary.board_outline_mil
    if outline and len(outline) >= 3:
        min_x = min(pt.x_mil for pt in outline)
        max_x = max(pt.x_mil for pt in outline)
        min_y = min(pt.y_mil for pt in outline)
        max_y = max(pt.y_mil for pt in outline)
        verified = graph.pcb_routing_summary.outline_verified
        if not verified:
            warnings.append("板框轮廓 outline_verified=False，规划坐标须经工程师复核机械边界。")
        return min_x, min_y, max_x, max_y, verified

    if graph.pcb_placements:
        xs = [p.x_mil for p in graph.pcb_placements.values()]
        ys = [p.y_mil for p in graph.pcb_placements.values()]
        warnings.append("缺少已核实板框轮廓，暂按现有封装坐标外扩推算规划区域，不可宣称无碰撞。")
        return min(xs) - 200.0, min(ys) - 200.0, max(xs) + 600.0, max(ys) + 600.0, False

    warnings.append("缺少板框与现有封装坐标，退回默认参考区域，严禁直接执行。")
    return 0.0, 0.0, 2000.0, 1500.0, False


def _estimate_shifted_bbox(
    placement: PcbPlacement,
    target_x_mil: float,
    target_y_mil: float,
    warnings: list[str],
    designator: str,
) -> BBoxMil:
    if placement.bbox_mil is not None:
        dx = target_x_mil - placement.x_mil
        dy = target_y_mil - placement.y_mil
        return BBoxMil(
            min_x_mil=_round_mil(placement.bbox_mil.min_x_mil + dx),
            min_y_mil=_round_mil(placement.bbox_mil.min_y_mil + dy),
            max_x_mil=_round_mil(placement.bbox_mil.max_x_mil + dx),
            max_y_mil=_round_mil(placement.bbox_mil.max_y_mil + dy),
            source=placement.bbox_mil.source,
            verified=placement.bbox_mil.verified,
        )
    warnings.append(
        f"器件 {designator} ({placement.component_unique_id}) 缺少实测封装包围盒，采用默认估算尺寸（未核实碰撞）。"
    )
    return BBoxMil(
        min_x_mil=_round_mil(target_x_mil - _FALLBACK_HALF_WIDTH_MIL),
        min_y_mil=_round_mil(target_y_mil - _FALLBACK_HALF_HEIGHT_MIL),
        max_x_mil=_round_mil(target_x_mil + _FALLBACK_HALF_WIDTH_MIL),
        max_y_mil=_round_mil(target_y_mil + _FALLBACK_HALF_HEIGHT_MIL),
        source="DEFAULT_FALLBACK_ESTIMATE",
        verified=False,
    )


def _zones_disjoint(zones: list[PcbZoneSpec]) -> bool:
    for i, za in enumerate(zones):
        ba = za.bbox_mil
        for zb in zones[i + 1 :]:
            bb = zb.bbox_mil
            sep_x = ba.max_x_mil <= bb.min_x_mil or bb.max_x_mil <= ba.min_x_mil
            sep_y = ba.max_y_mil <= bb.min_y_mil or bb.max_y_mil <= ba.min_y_mil
            if not (sep_x or sep_y):
                return False
    return True


def _select_movable_modules(
    partition: ModulePartitionResult,
    target_module_ids: tuple[str, ...] | None,
) -> list[ModuleCandidate]:
    if target_module_ids is None:
        return list(partition.modules)
    by_id = {m.module_id: m for m in partition.modules}
    missing = [mid for mid in target_module_ids if mid not in by_id]
    if missing:
        raise KeyError(f"指定的模块 ID 不存在: {missing}")
    return [by_id[mid] for mid in target_module_ids]


def build_pcb_organize_plan(
    graph: UnifiedCircuitGraph,
    partition: ModulePartitionResult,
    *,
    options: OrganizeOptions | None = None,
) -> PCBOrganizePlan:
    """根据已裁定模块分区生成 PCBOrganizePlan（纯函数规划，不触碰 EDA）。"""
    cfg = options or OrganizeOptions()
    _validate_options(cfg)

    # 1. 基线与裁定门控检查。
    if partition.graph_digest != graph.graph_digest:
        raise ValueError(
            "ModulePartitionResult.graph_digest 与 UnifiedCircuitGraph.graph_digest 不一致"
        )
    if partition.requires_user_confirmation or partition.ambiguous_components:
        raise ValueError("存在未人工裁定的歧义器件，禁止生成 PCB 分区整理执行计划")

    primary_pcb_uuid = graph.project.primary_pcb_doc_uuid
    if not primary_pcb_uuid:
        raise ValueError("工程缺少 primary_pcb_doc_uuid，无法规划 PCB 整理")
    host_doc = next((d for d in graph.documents if d.doc_uuid == primary_pcb_uuid), None)
    if host_doc is None or host_doc.doc_type != DocType.HOST_PCB:
        raise ValueError("目标 PCB 文档缺失或不是 HOST_PCB，严禁指向 CBB 定义板")

    selected_modules = _select_movable_modules(partition, cfg.target_module_ids)
    selected_mod_ids = {m.module_id for m in selected_modules}

    warnings: list[str] = []
    untouched: set[str] = set(partition.shared_component_ids) | set(
        partition.unassigned_component_ids
    )
    for mod in partition.modules:
        if mod.module_id not in selected_mod_ids:
            untouched.update(mod.member_component_ids)

    # 2. 逐器件检查可移动性（锁定/已布线/状态未知/多单元不支持/缺失位姿一律保护不动）。
    movable_by_module: list[tuple[ModuleCandidate, list[str]]] = []
    for mod in selected_modules:
        movable_uids: list[str] = []
        # 锚点器件排在分区前位，其余按 unique_id 确定性排序。
        anchors = set(mod.anchor_component_ids)
        ordered_members = sorted(
            mod.member_component_ids, key=lambda u: (0 if u in anchors else 1, u)
        )
        for uid in ordered_members:
            comp = graph.components.get(uid)
            place = graph.pcb_placements.get(uid)
            if comp is None or place is None:
                untouched.add(uid)
                warnings.append(f"器件 {uid} 缺少 PCB 位姿记录，已纳入保护集不移动。")
                continue
            if comp.is_multipart and not comp.multipart_write_supported:
                untouched.add(uid)
                warnings.append(
                    f"多单元器件 {comp.designator} ({uid}) 写支持未证实，已纳入保护集。"
                )
                continue
            if place.locked is not False:
                untouched.add(uid)
                reason = "已锁定" if place.locked is True else "锁定状态未知"
                warnings.append(f"器件 {comp.designator} ({uid}) {reason}，已纳入保护集不移动。")
                continue
            if place.routed is not False:
                untouched.add(uid)
                reason = "已存在走线" if place.routed is True else "布线状态未知"
                warnings.append(f"器件 {comp.designator} ({uid}) {reason}，已纳入保护集不移动。")
                continue
            movable_uids.append(uid)
        if movable_uids:
            movable_by_module.append((mod, movable_uids))

    # 3. 计算板框可用区域并划分互不相交的模块分区包围盒。
    min_x, min_y, max_x, max_y, outline_verified = _compute_board_bounds(graph, warnings)
    usable_min_x = min_x + cfg.board_margin_mil
    usable_max_x = max_x - cfg.board_margin_mil
    usable_min_y = min_y + cfg.board_margin_mil
    usable_max_y = max_y - cfg.board_margin_mil
    if usable_max_x <= usable_min_x or usable_max_y <= usable_min_y:
        raise ValueError("板框减去边距后可用布局区域为空，请调整 board_margin_mil")

    zones: list[PcbZoneSpec] = []
    placements: list[ComponentMoveSpec] = []
    operations: list[TypedOperation] = []

    n_zones = len(movable_by_module)
    if n_zones > 0:
        cols = math.ceil(math.sqrt(n_zones))
        rows = math.ceil(n_zones / cols)
        total_w = usable_max_x - usable_min_x
        total_h = usable_max_y - usable_min_y
        cell_w = (total_w - cfg.zone_gap_mil * (cols - 1)) / cols
        cell_h = (total_h - cfg.zone_gap_mil * (rows - 1)) / rows
        if cell_w <= 0 or cell_h <= 0:
            raise ValueError("板框空间不足以容纳互不相交的模块分区，请减小 zone_gap_mil")

        for idx, (mod, uids) in enumerate(movable_by_module):
            row = idx // cols
            col = idx % cols
            zx1 = _round_mil(usable_min_x + col * (cell_w + cfg.zone_gap_mil))
            zy1 = _round_mil(usable_min_y + row * (cell_h + cfg.zone_gap_mil))
            zx2 = _round_mil(zx1 + cell_w)
            zy2 = _round_mil(zy1 + cell_h)
            zones.append(
                PcbZoneSpec(
                    zone_id=f"zone-{mod.module_id}",
                    module_id=mod.module_id,
                    name=f"{mod.name} 分区",
                    bbox_mil=BBoxMil(
                        min_x_mil=zx1,
                        min_y_mil=zy1,
                        max_x_mil=zx2,
                        max_y_mil=zy2,
                        source="ORGANIZER_GRID",
                        verified=outline_verified,
                    ),
                    component_ids=list(uids),
                )
            )

            # 在当前分区内均匀网格排布每个可移动器件的原点绝对坐标（mil）。
            sub_cols = max(1, math.ceil(math.sqrt(len(uids))))
            sub_rows = max(1, math.ceil(len(uids) / sub_cols))
            step_x = min(cfg.component_pitch_x_mil, cell_w / (sub_cols + 1))
            step_y = min(cfg.component_pitch_y_mil, cell_h / (sub_rows + 1))
            start_x = zx1 + (cell_w - step_x * (sub_cols - 1)) / 2.0
            start_y = zy1 + (cell_h - step_y * (sub_rows - 1)) / 2.0

            for c_idx, uid in enumerate(uids):
                comp = graph.components[uid]
                place = graph.pcb_placements[uid]
                c_row = c_idx // sub_cols
                c_col = c_idx % sub_cols
                tx = _round_mil(start_x + c_col * step_x)
                ty = _round_mil(start_y + c_row * step_y)
                # 零位移器件无需生成冗余写操作，直接纳入保护集。
                if (
                    abs(tx - place.x_mil) <= GEOMETRY_TOLERANCE_MIL
                    and abs(ty - place.y_mil) <= GEOMETRY_TOLERANCE_MIL
                ):
                    untouched.add(uid)
                    continue
                est_bbox = _estimate_shifted_bbox(place, tx, ty, warnings, comp.designator)

                placements.append(
                    ComponentMoveSpec(
                        component_unique_id=uid,
                        designator=comp.designator,
                        before_x_mil=place.x_mil,
                        before_y_mil=place.y_mil,
                        before_side=place.side,
                        before_angle_deg=place.angle_deg,
                        target_x_mil=tx,
                        target_y_mil=ty,
                        target_side=place.side,
                        target_angle_deg=place.angle_deg,
                        estimated_bbox_mil=est_bbox,
                    )
                )

                scope_ref = ScopedObjectRef(
                    project_uuid=graph.project.project_uuid,
                    doc_uuid=host_doc.doc_uuid,
                    object_type="PCB_FOOTPRINT",
                    local_id=place.primitive_id,
                )
                op_id = f"op-move-{uid}"
                idem_seed = canonical_digest(
                    {
                        "graph": graph.graph_digest,
                        "partition": partition.partition_digest,
                        "op_id": op_id,
                        "x": tx,
                        "y": ty,
                    }
                )
                operations.append(
                    TypedOperation(
                        op_id=op_id,
                        op_type=OperationType.PCB_MOVE_COMPONENT,
                        target_scope_key=scope_ref,
                        expected_doc_version=host_doc.doc_version,
                        target_identity={
                            "unique_id": uid,
                            "primitive_id": place.primitive_id,
                            "footprint_uuid": comp.footprint_uuid or "",
                            "designator": comp.designator,
                        },
                        payload=PcbMoveComponentPayload(
                            component_unique_id=uid,
                            target_x_mil=tx,
                            target_y_mil=ty,
                            target_side=place.side,
                            target_angle_deg=place.angle_deg,
                        ),
                        preconditions=["NOT_LOCKED", "NOT_ROUTED", "INSIDE_BOARD_OUTLINE"],
                        verification_expectation=VerificationExpectation(
                            target_scope_key=scope_ref,
                            checks=[
                                ExpectedFieldCheck(
                                    field_name="x_mil",
                                    expected_value=tx,
                                    tolerance_mil=GEOMETRY_TOLERANCE_MIL,
                                ),
                                ExpectedFieldCheck(
                                    field_name="y_mil",
                                    expected_value=ty,
                                    tolerance_mil=GEOMETRY_TOLERANCE_MIL,
                                ),
                                ExpectedFieldCheck(
                                    field_name="side",
                                    expected_value=place.side.value,
                                    is_identity_or_net=True,
                                ),
                                ExpectedFieldCheck(
                                    field_name="angle_deg",
                                    expected_value=place.angle_deg,
                                    tolerance_mil=GEOMETRY_TOLERANCE_MIL,
                                ),
                            ],
                            description=f"核验 {comp.designator} 移动到 ({tx}, {ty}) mil 且板面与角度不变",
                        ),
                        risk_level=RiskLevel.LOW,
                        reversibility_candidate=ReversibilityCandidate.CANDIDATE_REVERSIBLE,
                        expected_before_state={
                            "x_mil": place.x_mil,
                            "y_mil": place.y_mil,
                            "side": place.side.value,
                            "angle_deg": place.angle_deg,
                        },
                        idempotency_key=f"idem-{idem_seed[:16]}",
                    )
                )

    if not _zones_disjoint(zones):
        raise ValueError("内部错误：生成的模块分区包围盒存在重叠")

    _check_placement_geometry(
        placements=placements,
        graph=graph,
        untouched=untouched,
        board_bounds=(min_x, min_y, max_x, max_y),
        outline_verified=outline_verified,
        warnings=warnings,
        reject_verified_collision=cfg.reject_verified_collision,
    )

    plan_id = cfg.plan_id or f"plan-org-{partition.partition_digest[:12]}"
    draft = PCBOrganizePlan(
        plan_id=plan_id,
        plan_hash="placeholder",
        project=graph.project,
        target_pcb_doc=host_doc,
        source_graph_digest=graph.graph_digest,
        source_partition_digest=partition.partition_digest,
        zones=zones,
        placements=placements,
        untouched_component_ids=sorted(untouched),
        warnings=warnings,
        operations=operations,
    )
    return draft.model_copy(update={"plan_hash": canonical_digest(draft)})
