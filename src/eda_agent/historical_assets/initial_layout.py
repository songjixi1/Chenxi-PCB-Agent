"""由历史资产组合计划派生只读的离线 PCB 初始布局。

本模块只读取历史归档与资产库，不调用真实 EDA、不写回源工程，也不生成
审批令牌或 ``TypedOperation``。输入是既有的 ``CompositionPlan``，输出是
可交给布局优化器的 ``LayoutBundle``：

- 目标板采用组合计划给出的唯一电路板框与模块锚点；
- 器件相对位姿来自资产中记录的 Placement Asset；
- 几何来自历史源归档的通用板提取结果；
- 网络遵循组合计划的共享白名单与重命名，其余网络按实例作用域隔离；
- 布局证据会明确标注为派生初始布局，不能冒充真实已布线工程。

该模块位于历史资产包，沿用既有离线归档读取路径；所有操作均为只读，
不导入任何写入接口，也不属于真实 EDA 写入通道。
"""

from __future__ import annotations

import hashlib
import math
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import contracts as c
from eda_agent.historical_assets.composition_models import (
    CompositionCbbInstanceSpec,
    CompositionPlan,
)
from eda_agent.historical_assets.library import AssetLibrary
from eda_agent.historical_assets.models import CircuitAsset
from eda_agent.pcb_organizer.constraints import LayoutEvidence
from eda_agent.pcb_organizer.generic_board import pad_world_bbox, world_bbox
from eda_agent.pcb_organizer.layout_board import build_unrouted_layout_graph_from_board
from eda_agent.pcb_organizer.layout_bundle import LayoutBundle
from eda_agent.safe_executor.historical_source import read_historical_board

# 与 Phase 3 / Phase 4 已验证的真实工程约束保持一致，不因派生板而放宽。
PAD_CLEARANCE_MIL = 5.988
COMPONENT_CLEARANCE_MIL = 19.685
EDGE_CLEARANCE_MIL = 11.804
THROUGH_HOLE_CLEARANCE_MIL = 11.804


@dataclass(frozen=True, slots=True)
class InitialLayoutResult:
    """组合计划派生的只读初始布局及来源证明。"""

    bundle: LayoutBundle
    source_proofs: tuple[dict[str, Any], ...]
    target_uid_by_instance: dict[str, dict[str, str]]
    target_uid_by_designator: dict[str, str]
    net_by_instance: dict[str, dict[str, str]]
    notes: tuple[str, ...]


def _rotation(dx: float, dy: float, angle_deg: float) -> tuple[float, float]:
    rad = math.radians(angle_deg)
    return (
        dx * math.cos(rad) - dy * math.sin(rad),
        dx * math.sin(rad) + dy * math.cos(rad),
    )


def _scoped_uid(instance_id: str, source_uid: str) -> str:
    return f"{instance_id}::{source_uid}"


def _target_designators(plan: CompositionPlan) -> dict[str, dict[str, str]]:
    """按源位号生成目标位号；仅在整个组合出现重名时追加实例序号。"""
    source_rows: list[tuple[str, str, str]] = []
    for index, spec in enumerate(
        plan.execution_spec.cbb_instances if plan.execution_spec else [], 1
    ):
        for designator in spec.component_designators:
            source_rows.append((spec.instance_id, designator, str(index)))
    counts = Counter(designator for _, designator, _ in source_rows)
    return {
        instance_id: {
            designator: (f"{designator}_{index}" if counts[designator] > 1 else designator)
            for sid, designator, index in source_rows
            if sid == instance_id
        }
        for instance_id, _, _ in source_rows
    }


def _translate_net(net: str, spec: CompositionCbbInstanceSpec) -> str:
    if not net:
        return ""
    renamed = spec.net_renames.get(net)
    if renamed:
        return renamed
    if net in spec.shared_nets:
        return net
    # 未列入共享/重命名的网络必须按 CBB 实例作用域隔离，绝不跨实例误合并。
    return f"{spec.instance_id}::{net}"


def _source_boards(
    plan: CompositionPlan,
    library: AssetLibrary,
) -> tuple[
    dict[str, CircuitAsset],
    dict[Path, dict[str, Any]],
    list[dict[str, Any]],
]:
    assets: dict[str, CircuitAsset] = {}
    boards: dict[Path, dict[str, Any]] = {}
    proofs: list[dict[str, Any]] = []
    if plan.execution_spec is None:
        raise ValueError("组合计划缺少 execution_spec，无法派生初始布局")
    for instance in plan.execution_spec.cbb_instances:
        module = next((m for m in plan.modules if m.instance_id == instance.instance_id), None)
        if module is None:
            raise ValueError(f"组合执行规格引用了不存在的实例：{instance.instance_id}")
        asset = library.get_asset(module.asset_id)
        assets[instance.instance_id] = asset
        source_path = Path(asset.provenance.source_path)
        if not source_path.is_file():
            raise ValueError(f"历史源归档不存在：{source_path}")
        source_board = boards.get(source_path)
        if source_board is None:
            source_board = read_historical_board(
                source_path,
                project_uuid=asset.source_project,
                project_name=asset.source_project_name,
            )
            boards[source_path] = source_board
        if str(source_board.get("archive_sha256") or "") != asset.source_sha256:
            raise ValueError(
                f"历史源归档 SHA-256 与资产记录不一致：{asset.asset_id}（{source_path}）"
            )
        proofs.append(
            {
                "instance_id": instance.instance_id,
                "asset_id": asset.asset_id,
                "asset_name": asset.name,
                "source_project": asset.source_project,
                "source_project_name": asset.source_project_name,
                "source_archive": str(source_path),
                "source_sha256": asset.source_sha256,
                "member_uids": list(module.member_uids),
                "member_designators": list(module.member_designators),
            }
        )
    return assets, boards, proofs


def _target_components(
    plan: CompositionPlan,
    assets: dict[str, CircuitAsset],
    boards: dict[Path, dict[str, Any]],
    designators: dict[str, dict[str, str]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]], dict[str, dict[str, str]]]:
    components: list[dict[str, Any]] = []
    uid_maps: dict[str, dict[str, str]] = {}
    net_maps: dict[str, dict[str, str]] = {}
    if plan.execution_spec is None:
        raise ValueError("组合计划缺少 execution_spec，无法派生初始布局")
    for spec in plan.execution_spec.cbb_instances:
        asset = assets[spec.instance_id]
        source_board = boards[Path(asset.provenance.source_path)]
        source_components = {str(comp["uid"]): comp for comp in source_board["components"]}
        placement_by_uid = {p.unique_id: p for p in asset.pcb_reference.placements}
        anchor = asset.pcb_reference.anchor_uid
        if anchor is None:
            raise ValueError(f"资产缺少 Placement Asset 锚点：{asset.asset_id}")
        anchor_placement = placement_by_uid.get(anchor)
        if anchor_placement is None:
            raise ValueError(f"资产锚点不在 PCB 位姿记录中：{asset.asset_id}")
        net_by_uid: dict[str, str] = {}
        for uid in asset.member_uids:
            comp = source_components.get(uid)
            if comp is None:
                raise ValueError(f"资产 {asset.asset_id} 的成员 {uid} 不在历史源归档 PCB 中")
            placement = placement_by_uid.get(uid)
            if placement is None:
                raise ValueError(f"资产 {asset.asset_id} 的成员 {uid} 缺少历史位姿")
            if str(comp.get("side") or "Top") != "Top":
                raise ValueError("派生初始布局暂不支持底层器件，需先完成镜像核验")
            target_uid = _scoped_uid(spec.instance_id, uid)
            target_pid = hashlib.sha256(
                f"{plan.composition_id}|{spec.instance_id}|{comp['pid']}".encode()
            ).hexdigest()[:16]
            target_designator = designators.get(spec.instance_id, {}).get(
                str(placement.designator), str(comp.get("des") or uid)
            )
            target_x = round(float(spec.pcb_anchor_x_mil + placement.relative_x_mil), 4)
            target_y = round(float(spec.pcb_anchor_y_mil + placement.relative_y_mil), 4)
            target_angle = float(placement.angle_deg)
            pads = []
            for pad in comp.get("pads") or []:
                source_net = str(pad.get("net") or "")
                translated = _translate_net(source_net, spec)
                net_by_uid[source_net] = translated
                pads.append({**pad, "net": translated})
            pin_nets = {
                str(key): _translate_net(str(value), spec)
                for key, value in (comp.get("pin_nets") or {}).items()
            }
            source_silk = comp.get("silkscreen")
            if isinstance(source_silk, dict):
                silk_dx = float(source_silk.get("local_dx", 0.0) or 0.0)
                silk_dy = float(source_silk.get("local_dy", 0.0) or 0.0)
                silk_x, silk_y = _rotation(silk_dx, silk_dy, target_angle)
                silkscreen: dict[str, Any] | None = {
                    **source_silk,
                    "attr_id": f"{target_pid}-designator",
                    "parent_pid": target_pid,
                    "text": target_designator,
                    "x": round(target_x + silk_x, 4),
                    "y": round(target_y + silk_y, 4),
                }
            else:
                silkscreen = None
            components.append(
                {
                    **comp,
                    "pid": target_pid,
                    "uid": target_uid,
                    "des": target_designator,
                    "x": target_x,
                    "y": target_y,
                    "ang": target_angle,
                    "side": "Top",
                    "layer": 1,
                    "locked": bool(placement.locked) if placement.locked is not None else False,
                    "pads": pads,
                    "pin_nets": pin_nets,
                    "silkscreen": silkscreen,
                }
            )
            uid_maps.setdefault(spec.instance_id, {})[uid] = target_uid
        net_maps[spec.instance_id] = net_by_uid
    return components, uid_maps, net_maps


def _build_partition(
    plan: CompositionPlan,
    graph: c.UnifiedCircuitGraph,
    uid_maps: dict[str, dict[str, str]],
) -> c.ModulePartitionResult:
    modules: list[c.ModuleCandidate] = []
    target_by_designator = {comp.designator: uid for uid, comp in graph.components.items()}
    for module in plan.modules:
        members = [uid_maps[module.instance_id][uid] for uid in module.member_uids]
        anchor_uid = target_by_designator.get(module.anchor_designator or "") or uid_maps[
            module.instance_id
        ].get(module.member_uids[0])
        member_set = set(members)
        internal_nets: list[str] = []
        boundary_nets: list[str] = []
        for net_key, net in graph.nets.items():
            touched_uids = {
                graph.pins[pin_key].component_unique_id
                for pin_key in net.pin_keys
                if pin_key in graph.pins
            }
            if not touched_uids & member_set:
                continue
            if touched_uids <= member_set:
                internal_nets.append(net_key)
            else:
                boundary_nets.append(net_key)
        modules.append(
            c.ModuleCandidate(
                module_id=module.instance_id,
                name=module.asset_name,
                module_role=c.ModuleRole.FUNCTIONAL_CHANNEL,
                family_id=module.asset_id,
                anchor_component_ids=[anchor_uid] if anchor_uid else [],
                member_component_ids=members,
                member_roles={
                    uid: ("anchor" if uid == anchor_uid else "historical_member") for uid in members
                },
                internal_nets=sorted(internal_nets),
                boundary_nets=sorted(boundary_nets),
                confidence=0.8,
                evidence=[
                    c.EvidenceItem(
                        source=c.EvidenceSource.TOPOLOGY,
                        summary=(
                            f"由 CompositionPlan {plan.composition_id} 的实例 "
                            f"{module.instance_id} 绑定历史资产成员"
                        ),
                        weight=0.8,
                        details={
                            "asset_id": module.asset_id,
                            "source_project": module.source_project_name,
                            "source_sha256": module.source_sha256,
                        },
                    )
                ],
            )
        )
    all_uids = sorted(graph.components)
    exclusive = {uid for module in modules for uid in module.member_component_ids}
    draft = c.ModulePartitionResult(
        partition_digest="placeholder",
        graph_digest=graph.graph_digest,
        modules=modules,
        shared_component_ids=[],
        ambiguous_components=[],
        resolved_ambiguity_history=[],
        unassigned_component_ids=[],
        coverage_check=c.PartitionCoverageCheck(
            all_physical_component_ids=all_uids,
            exclusive_count=len(exclusive),
            shared_count=0,
            ambiguous_count=0,
            unassigned_count=0,
            is_disjoint_and_complete=len(exclusive) == len(all_uids),
        ),
        requires_user_confirmation=False,
    )
    return draft.model_copy(update={"partition_digest": c.canonical_digest(draft)})


def _board_geometry_bounds(
    graph: c.UnifiedCircuitGraph,
    board: dict[str, Any],
) -> tuple[dict[str, c.BBoxMil], dict[str, c.BBoxMil]]:
    """只读计算本体/焊盘的绝对包围盒，避免引入任何执行器通道。"""
    pad_keys = {(pad.component_unique_id, pad.pad_id): key for key, pad in graph.pads.items()}
    bodies: dict[str, c.BBoxMil] = {}
    pads: dict[str, c.BBoxMil] = {}
    for comp in board["components"]:
        uid = str(comp["uid"])
        x, y, angle = float(comp["x"]), float(comp["y"]), float(comp["ang"])
        body = comp.get("body_bbox") or comp["bbox"]
        left, bottom, right, top = world_bbox(body, x, y, angle)
        bodies[uid] = c.BBoxMil(
            min_x_mil=left,
            min_y_mil=bottom,
            max_x_mil=right,
            max_y_mil=top,
            source=str(comp.get("body_bbox_source") or "COMPONENT_SHAPE"),
            verified=True,
        )
        for pad in comp["pads"]:
            key = pad_keys.get((uid, str(pad["id"])))
            if key is None:
                raise ValueError("派生板焊盘无法绑定到布局统一图")
            left, bottom, right, top = pad_world_bbox(pad, x, y, angle)
            pads[key] = c.BBoxMil(
                min_x_mil=left,
                min_y_mil=bottom,
                max_x_mil=right,
                max_y_mil=top,
                source="BOARD.pad.bbox",
                verified=True,
            )
    return bodies, pads


def _board_full_bounds(
    graph: c.UnifiedCircuitGraph,
    board: dict[str, Any],
) -> dict[str, c.BBoxMil]:
    result: dict[str, c.BBoxMil] = {}
    for comp in board["components"]:
        uid = str(comp["uid"])
        x, y, angle = float(comp["x"]), float(comp["y"]), float(comp["ang"])
        left, bottom, right, top = world_bbox(comp["bbox"], x, y, angle)
        result[uid] = c.BBoxMil(
            min_x_mil=left,
            min_y_mil=bottom,
            max_x_mil=right,
            max_y_mil=top,
            source="BOARD.bbox",
            verified=True,
        )
    return result


def _source_digest(plan: CompositionPlan, proofs: list[dict[str, Any]]) -> str:
    seed = "|".join(
        [
            plan.composition_id,
            *(f"{row['instance_id']}:{row['asset_id']}:{row['source_sha256']}" for row in proofs),
        ]
    )
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def build_initial_layout(
    plan: CompositionPlan,
    library: AssetLibrary,
) -> InitialLayoutResult:
    """由真实历史资产组合派生只读 PCB 初始布局。"""
    if plan.status.value == "REJECTED":
        raise ValueError("组合计划已被拒绝，不能派生初始布局")
    if plan.execution_spec is None:
        raise ValueError("组合计划缺少 execution_spec，无法派生初始布局")
    assets, boards, proofs = _source_boards(plan, library)
    designators = _target_designators(plan)
    components, uid_maps, net_maps = _target_components(plan, assets, boards, designators)
    if not components:
        raise ValueError("组合计划没有可派生的历史器件")
    width = plan.execution_spec.board_width_mil
    height = plan.execution_spec.board_height_mil
    if width is None or height is None or width <= 0 or height <= 0:
        xs = [float(comp["x"]) for comp in components]
        ys = [float(comp["y"]) for comp in components]
        width = max(xs) + 300.0
        height = max(ys) + 300.0
    for comp in components:
        left, bottom, right, top = comp["bbox"]
        x, y, angle = float(comp["x"]), float(comp["y"]), float(comp["ang"])
        rad = math.radians(angle)
        corners = [
            (left, bottom),
            (right, bottom),
            (right, top),
            (left, top),
        ]
        world = [
            (
                x + cx * math.cos(rad) - cy * math.sin(rad),
                y + cx * math.sin(rad) + cy * math.cos(rad),
            )
            for cx, cy in corners
        ]
        if (
            min(px for px, _ in world) < -1e-6
            or max(px for px, _ in world) > width + 1e-6
            or min(py for _, py in world) < -1e-6
            or max(py for _, py in world) > height + 1e-6
        ):
            raise ValueError(f"器件 {comp['des']} 的初始位姿超出组合计划板框，不能生成初始布局")
    source_digest = _source_digest(plan, proofs)
    project_uuid = f"derived-composition-{plan.composition_id}"
    pcb_doc_uuid = f"derived-pcb-{plan.composition_id}"
    board: dict[str, Any] = {
        "schema": "derived_initial_layout_v1",
        "project_uuid": project_uuid,
        "project_name": f"组合初始布局-{plan.composition_id}",
        "pcb_doc_uuid": pcb_doc_uuid,
        "archive_sha256": source_digest,
        "outline": {
            "min_x": 0.0,
            "min_y": 0.0,
            "max_x": round(float(width), 4),
            "max_y": round(float(height), 4),
            "width_mil": round(float(width), 4),
            "height_mil": round(float(height), 4),
        },
        "component_count": len(components),
        "components": components,
        "routing_summary": {"lines": 0, "arcs": 0, "vias": 0, "pours": 0},
        "source_proofs": proofs,
    }
    power_nets = [
        mapping.target_net_name
        for mapping in plan.network_mappings
        if mapping.role in ("POWER", "GROUND")
    ]
    graph = build_unrouted_layout_graph_from_board(
        board,
        power_symbols={name: (name,) for name in sorted(set(power_nets))},
        board_uuid=f"derived-board-{plan.composition_id}",
    )
    graph = graph.model_copy(
        update={
            "provenance": graph.provenance.model_copy(
                update={
                    "capture_scope": (
                        f"{graph.provenance.capture_scope};"
                        f"INITIAL_LAYOUT_FROM_COMPOSITION={plan.composition_id};"
                        f"source_instances={len(plan.modules)};"
                        "source_archives_verified=true"
                    )
                }
            )
        }
    )
    graph = graph.model_copy(update={"graph_digest": c.canonical_digest(graph)})
    partition = _build_partition(plan, graph, uid_maps)
    body_bounds, pad_bounds = _board_geometry_bounds(graph, board)
    full_bounds = _board_full_bounds(graph, board)
    evidence = LayoutEvidence(
        graph_digest=graph.graph_digest,
        clearance_mil=PAD_CLEARANCE_MIL,
        pad_bounds=pad_bounds,
        through_hole={uid: False for uid in graph.components},
        interface={uid: False for uid in graph.components},
        keepouts=(),
        obstacles=(),
        copper_present=False,
        body_bounds=body_bounds,
        full_bounds=full_bounds,
        courtyard_bounds={},
        projection_failures={},
        parsed_regions=(),
        footprint_verified={
            uid: bool(comp.get("fp_verified", False))
            for uid, comp in ((str(comp["uid"]), comp) for comp in board["components"])
        },
        component_clearance_mil=COMPONENT_CLEARANCE_MIL,
        edge_clearance_mil=EDGE_CLEARANCE_MIL,
        through_hole_clearance_mil=THROUGH_HOLE_CLEARANCE_MIL,
        copper_keepouts=(),
        baseline_policy="preserve",
        side_aware=True,
    )
    notes = (
        "初始布局为组合计划派生的离线规划板，不是真实 EDA 工程；",
        "所有器件均为历史资产 Placement Asset 的平移复用，未执行布线；",
        "布局证据将目标器件统一按顶层贴片处理，未进行通孔/底层镜像独立核验；",
        "派生规划板未纳入真实机械/禁布障碍物证据，接口状态按非接口处理，不代表真实工艺与结构核验；",
        "source_archives_verified=true 表示读取时源 SHA-256 与资产记录一致。",
    )
    return InitialLayoutResult(
        bundle=LayoutBundle(
            graph=graph,
            board=board,
            evidence=evidence,
            partition=partition,
        ),
        source_proofs=tuple(proofs),
        target_uid_by_instance=uid_maps,
        target_uid_by_designator={
            comp.designator: comp.unique_id for comp in graph.components.values()
        },
        net_by_instance=net_maps,
        notes=notes,
    )
