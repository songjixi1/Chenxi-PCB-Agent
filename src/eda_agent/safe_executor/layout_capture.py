"""从同一次真实只读采集组装可审计布局证据。

输入只包含统一图、归档快照、工程库焊盘检查、通用板研究包和独立实测的
底层焊盘中心。所有缺证都保持缺证，绝不通过填零来绕过硬约束。这里只读取
内存对象与调用方已持有的采集文件，不启动 EDA，也不写入任何工程。
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

import contracts as c
from eda_agent.eda_adapter.schematic import SchematicSnapshot
from eda_agent.pcb_organizer.constraints import LayoutEvidence
from eda_agent.pcb_organizer.generic_board import (
    check_connector_edge_placement,
    pad_world_bbox,
    world_bbox,
)

from .pcb_evidence import build_layout_evidence


@dataclass(frozen=True)
class PreparedCaptureEvidence:
    evidence: LayoutEvidence
    board: dict[str, Any]
    interface_uids: frozenset[str]
    pad_clearance_mil: float | None
    component_clearance_mil: float | None
    edge_clearance_mil: float | None
    through_hole_clearance_mil: float | None
    notes: tuple[str, ...]


def load_bottom_pad_centers(
    graph: c.UnifiedCircuitGraph, bottom_pads: Mapping[str, list[dict[str, Any]]]
) -> dict[str, dict[str, tuple[float, float]]]:
    """把客户端独立实测的底层焊盘绝对中心绑定到统一图器件。"""
    result: dict[str, dict[str, tuple[float, float]]] = {}
    for uid, place in graph.pcb_placements.items():
        if place.side != c.BoardSide.BOTTOM:
            continue
        rows = bottom_pads.get(place.primitive_id)
        if not isinstance(rows, list) or not rows:
            raise ValueError("底层器件缺少独立实测焊盘中心")
        centers: dict[str, tuple[float, float]] = {}
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("底层焊盘实测记录无效")
            raw_id = str(row.get("id") or "")
            if not raw_id.startswith(place.primitive_id):
                raise ValueError("底层焊盘实测记录作用域不符")
            local = raw_id[len(place.primitive_id) :]
            x, y = row.get("x"), row.get("y")
            if (
                isinstance(x, bool)
                or isinstance(y, bool)
                or not isinstance(x, (int, float))
                or not isinstance(y, (int, float))
            ):
                raise ValueError("底层焊盘实测坐标无效")
            centers[local] = float(x), float(y)
        result[uid] = centers
    return result


def enrich_board_from_graph(
    graph: c.UnifiedCircuitGraph, board: Mapping[str, Any]
) -> dict[str, Any]:
    """用统一图中的器件属性补齐通用板元数据，不改变任何物理几何。"""
    components = []
    for comp in board["components"]:
        uid = str(comp["uid"])
        item = graph.components.get(uid)
        if item is None:
            raise ValueError("通用板含统一图不存在的器件")
        attrs = item.attributes
        mpn = str(attrs.get("Manufacturer Part") or attrs.get("Supplier Part") or "")
        dev_name = str(
            attrs.get("3D Model Title") or attrs.get("LCSC Part Name") or attrs.get("Name") or ""
        )
        updated = dict(comp)
        if not str(updated.get("mpn") or "").strip():
            updated["mpn"] = mpn
        if not str(updated.get("dev_name") or "").strip():
            updated["dev_name"] = dev_name
        if not str(updated.get("val") or "").strip():
            updated["val"] = item.value or ""
        components.append(updated)
    return {**board, "components": components}


def _mirror_y_box(box: list[float]) -> list[float]:
    return [box[0], -box[3], box[2], -box[1]]


def sync_board_geometry_from_pcb_check(
    graph: c.UnifiedCircuitGraph,
    board: Mapping[str, Any],
    pcb_check: Mapping[str, Any],
) -> dict[str, Any]:
    """让质量门禁与布局证据共用同一套客户端核验焊盘与板框本体语义。

    归档解析的焊盘尺寸/旋转在部分实例上与客户端 ``getGeometry`` 不等价；本函数
    只替换可逐焊盘核验的局部几何，不修改器件位姿、网络归属或丝印位置。
    """
    rows = pcb_check.get("footprints")
    if not isinstance(rows, list):
        raise ValueError("pcb_check 缺少库封装几何")
    shapes = {
        str(row["uuid"]): row["result"]
        for row in rows
        if isinstance(row, Mapping) and isinstance(row.get("result"), Mapping)
    }
    graph_pads = {(pad.component_unique_id, pad.pad_id): pad for pad in graph.pads.values()}
    components = []
    for original in board["components"]:
        comp = dict(original)
        uid = str(comp["uid"])
        item = graph.components[uid]
        shape = shapes.get(item.footprint_uuid or "")
        if shape is None or not isinstance(shape.get("pads"), list):
            raise ValueError("组件缺少客户端核验封装几何")
        bottom = comp.get("side") == "Bottom"
        if bottom:
            for field in ("bbox", "body_bbox", "pad_bbox"):
                value = comp.get(field)
                if isinstance(value, list) and len(value) == 4:
                    comp[field] = _mirror_y_box([float(v) for v in value])
        pads = []
        for raw_pad in shape["pads"]:
            if not isinstance(raw_pad, Mapping):
                raise ValueError("pcb_check 焊盘记录无效")
            pad_id = str(raw_pad.get("padId") or "")
            entity = graph_pads.get((uid, pad_id))
            bbox = raw_pad.get("bbox")
            if entity is None or not isinstance(bbox, Mapping):
                raise ValueError("pcb_check 焊盘无法绑定到统一图")
            width = float(bbox["maxX"]) - float(bbox["minX"])
            height = float(bbox["maxY"]) - float(bbox["minY"])
            x = float(raw_pad["x"])
            y = float(raw_pad["y"])
            if width <= 0 or height <= 0:
                raise ValueError("pcb_check 焊盘包围盒无效")
            pads.append(
                {
                    "id": pad_id,
                    "num": str(entity.pad_number or ""),
                    "x": round(x, 4),
                    "y": round(-y if bottom else y, 4),
                    "w": round(width, 4),
                    "h": round(height, 4),
                    "net": entity.pcb_net or "",
                }
            )
        if len(pads) != sum(1 for pad in graph.pads.values() if pad.component_unique_id == uid):
            raise ValueError("pcb_check 焊盘数量与统一图不一致")
        comp["pads"] = pads
        components.append(comp)
    return {**board, "components": components}


def board_geometry_bounds(
    graph: c.UnifiedCircuitGraph,
    board: Mapping[str, Any],
    *,
    pad_source: str = "PCB_CHECK.pad.bbox",
) -> tuple[dict[str, c.BBoxMil], dict[str, c.BBoxMil]]:
    """按质量门禁同一局部几何计算本体与焊盘的绝对包围盒。"""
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
                raise ValueError("通用板焊盘无法绑定到统一图")
            left, bottom, right, top = pad_world_bbox(pad, x, y, angle)
            pads[key] = c.BBoxMil(
                min_x_mil=left,
                min_y_mil=bottom,
                max_x_mil=right,
                max_y_mil=top,
                source=pad_source,
                verified=True,
            )
    return bodies, pads


def board_full_bounds(
    graph: c.UnifiedCircuitGraph, board: Mapping[str, Any]
) -> dict[str, c.BBoxMil]:
    """按通用板完整局部外框与位姿计算绝对 fullBBox。"""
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


def _pcb_document(snapshot: SchematicSnapshot, graph: c.UnifiedCircuitGraph) -> Any:
    for doc in snapshot.documents:
        if doc.kind == "PCB" and doc.uuid == graph.project.primary_pcb_doc_uuid:
            return doc
    raise ValueError("归档缺少与统一图一致的主 PCB 文档")


def archive_clearance_rules(
    snapshot: SchematicSnapshot, graph: c.UnifiedCircuitGraph
) -> tuple[float | None, float | None, tuple[str, ...]]:
    """读取主 PCB 的 SAFE 规则矩阵众数与 OTHER 规则孔净距，保留来源说明。"""
    doc = _pcb_document(snapshot, graph)
    pad_mode: float | None = None
    hole_clearance: float | None = None
    notes: list[str] = []
    for row in doc.records:
        if row.kind != "RULE":
            continue
        local_id = str(row.local_id)
        state = str(row.data.get("ruleState") or "")
        context = row.data.get("ruleContext")
        if not isinstance(context, Mapping) or state != "DEFAULT":
            continue
        if '"SAFE"' in local_id and isinstance(context.get("safeSpacing"), list):
            values: list[float] = []
            for layer in context["safeSpacing"]:
                if not isinstance(layer, Mapping):
                    continue
                content = layer.get("content")
                if not isinstance(content, list):
                    continue
                for matrix_row in content:
                    if not isinstance(matrix_row, list):
                        continue
                    values.extend(
                        float(value)
                        for value in matrix_row
                        if isinstance(value, (int, float))
                        and not isinstance(value, bool)
                        and value > 0
                    )
            if values:
                mode_value, count = Counter(values).most_common(1)[0]
                pad_mode = mode_value
                notes.append(f"归档 SAFE 规则矩阵众数 {mode_value} mil（{count}/{len(values)} 项）")
        if '"OTHER"' in local_id:
            value = context.get("holeClearance")
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                hole_clearance = float(value)
                notes.append(f"归档 OTHER 规则 holeClearance={value} mil")
    return pad_mode, hole_clearance, tuple(notes)


def _mechanical_scope(
    snapshot: SchematicSnapshot,
    graph: c.UnifiedCircuitGraph,
    parsed_regions: tuple[c.BBoxMil, ...],
) -> tuple[
    tuple[c.BBoxMil, ...] | None,
    tuple[c.BBoxMil, ...],
    tuple[c.BBoxMil, ...] | None,
    tuple[str, ...],
]:
    """区分只禁铜的 PROHIBIT 与真正的器件禁布区/机械障碍。"""
    doc = _pcb_document(snapshot, graph)
    regions = [row for row in doc.records if row.kind == "REGION"]
    copper_only = all(
        row.data.get("regionType") == "PROHIBIT"
        and set(row.data.get("prohibitType") or []) == {"COPPER"}
        for row in regions
    )
    if copper_only and len(parsed_regions) == len(regions):
        keepouts: tuple[c.BBoxMil, ...] | None = ()
        copper_keepouts = parsed_regions
    else:
        keepouts = None
        copper_keepouts = ()
    mechanical = [
        row for row in doc.records if row.kind != "LAYER" and row.data.get("layerId") in (14, 47)
    ]
    obstacles: tuple[c.BBoxMil, ...] | None = () if not mechanical else None
    notes = [
        f"归档 REGION {len(regions)} 条，均为 PROHIBIT COPPER"
        if copper_only
        else f"归档 REGION {len(regions)} 条含非禁铜区域，器件禁布区保持未知",
        "归档未见 MECHANICAL/HOLE 层附加图元；机械件由器件封装表达"
        if not mechanical
        else f"归档存在 {len(mechanical)} 条 MECHANICAL/HOLE 层图元，机械保护区保持未知",
    ]
    return keepouts, copper_keepouts, obstacles, tuple(notes)


def prepare_capture_evidence(
    graph: c.UnifiedCircuitGraph,
    *,
    snapshot: SchematicSnapshot,
    pcb_check: Mapping[str, Any],
    board: Mapping[str, Any],
    bottom_pads: Mapping[str, list[dict[str, Any]]],
    pad_clearance_mil: float | None = None,
    component_clearance_mil: float | None = None,
    edge_clearance_mil: float | None = None,
    connector_designators: Iterable[str] | None = None,
) -> PreparedCaptureEvidence:
    if snapshot.archive_sha256 != graph.provenance.archive_sha256:
        raise ValueError("归档摘要与统一图不匹配")
    if str(board.get("archive_sha256") or "") != snapshot.archive_sha256:
        raise ValueError("通用板归档摘要与统一图不一致")
    if str(board.get("pcb_doc_uuid") or "") != graph.project.primary_pcb_doc_uuid:
        raise ValueError("通用板 PCB 文档与统一图不一致")
    enriched = enrich_board_from_graph(graph, board)
    enriched = sync_board_geometry_from_pcb_check(graph, enriched, pcb_check)
    base = build_layout_evidence(
        graph,
        snapshot=snapshot,
        pcb_check=pcb_check,
        bottom_pad_centers=load_bottom_pad_centers(graph, bottom_pads),
    )
    board_bodies, board_pads = board_geometry_bounds(graph, enriched)
    pad_archive, hole_clearance, rule_notes = archive_clearance_rules(snapshot, graph)
    pad = (
        pad_clearance_mil
        if pad_archive is None
        else (pad_archive if pad_clearance_mil is None else max(pad_archive, pad_clearance_mil))
    )
    component = component_clearance_mil if component_clearance_mil is not None else pad
    edge = edge_clearance_mil if edge_clearance_mil is not None else pad
    hole = hole_clearance if hole_clearance is not None else pad
    keepouts, copper_keepouts, obstacles, region_notes = _mechanical_scope(
        snapshot, graph, base.parsed_regions
    )
    base_poses = {
        str(comp["des"]): (float(comp["x"]), float(comp["y"]), float(comp["ang"]))
        for comp in enriched["components"]
    }
    if connector_designators is None:
        detected = check_connector_edge_placement(enriched, base_poses)
        connectors = {str(row["designator"]) for row in detected["checked_connectors"]}
    else:
        connectors = set(connector_designators)
    uid_by_designator = {str(comp["des"]): str(comp["uid"]) for comp in enriched["components"]}
    missing = sorted(connectors - set(uid_by_designator))
    if missing:
        raise ValueError(f"接口标识不在统一图内：{missing}")
    interface_uids = frozenset(uid_by_designator[designator] for designator in connectors)
    interface = {uid: uid in interface_uids for uid in graph.components}
    evidence = replace(
        base,
        clearance_mil=pad,
        keepouts=keepouts,
        obstacles=obstacles,
        copper_keepouts=copper_keepouts,
        interface=interface,
        body_bounds=board_bodies,
        pad_bounds=board_pads,
        component_clearance_mil=component,
        edge_clearance_mil=edge,
        through_hole_clearance_mil=hole,
        baseline_policy="preserve",
        side_aware=True,
    )
    notes = rule_notes + region_notes
    return PreparedCaptureEvidence(
        evidence=evidence,
        board=enriched,
        interface_uids=interface_uids,
        pad_clearance_mil=pad,
        component_clearance_mil=component,
        edge_clearance_mil=edge,
        through_hole_clearance_mil=hole,
        notes=notes,
    )


def prepare_board_evidence(
    graph: c.UnifiedCircuitGraph,
    *,
    snapshot: SchematicSnapshot,
    board: Mapping[str, Any],
    pad_clearance_mil: float | None = None,
    component_clearance_mil: float | None = None,
    edge_clearance_mil: float | None = None,
    connector_designators: Iterable[str] | None = None,
    copper_present: bool = False,
) -> PreparedCaptureEvidence:
    """从不含 pcb_check 的真实归档通用板装配布局证据。

    该入口用于派生无布线布局图（例如盲测电源板）的泛化验证。焊盘几何直接
    取同归档通用板数据，通孔与禁铜区域仍由归档解析得到，绝不把 fullBBox
    冒充 bodyBBox。
    """
    if snapshot.archive_sha256 != graph.provenance.archive_sha256:
        raise ValueError("归档摘要与统一图不匹配")
    if str(board.get("archive_sha256") or "") != snapshot.archive_sha256:
        raise ValueError("通用板归档摘要与统一图不一致")
    if str(board.get("pcb_doc_uuid") or "") != graph.project.primary_pcb_doc_uuid:
        raise ValueError("通用板 PCB 文档与统一图不一致")
    enriched = enrich_board_from_graph(graph, board)
    base = build_layout_evidence(graph, snapshot=snapshot)
    board_bodies, board_pads = board_geometry_bounds(graph, enriched, pad_source="BOARD.pad.bbox")
    board_fulls = board_full_bounds(graph, enriched)
    pad_archive, hole_clearance, rule_notes = archive_clearance_rules(snapshot, graph)
    pad = (
        pad_clearance_mil
        if pad_archive is None
        else (pad_archive if pad_clearance_mil is None else max(pad_archive, pad_clearance_mil))
    )
    component = component_clearance_mil if component_clearance_mil is not None else pad
    edge = edge_clearance_mil if edge_clearance_mil is not None else pad
    hole = hole_clearance if hole_clearance is not None else pad
    keepouts, copper_keepouts, obstacles, region_notes = _mechanical_scope(
        snapshot, graph, base.parsed_regions
    )
    base_poses = {
        str(comp["des"]): (float(comp["x"]), float(comp["y"]), float(comp["ang"]))
        for comp in enriched["components"]
    }
    if connector_designators is None:
        detected = check_connector_edge_placement(enriched, base_poses)
        connectors = {str(row["designator"]) for row in detected["checked_connectors"]}
    else:
        connectors = set(connector_designators)
    uid_by_designator = {str(comp["des"]): str(comp["uid"]) for comp in enriched["components"]}
    missing = sorted(connectors - set(uid_by_designator))
    if missing:
        raise ValueError(f"接口标识不在统一图内：{missing}")
    interface_uids = frozenset(uid_by_designator[designator] for designator in connectors)
    interface = {uid: uid in interface_uids for uid in graph.components}
    footprint_verified = {
        str(comp["uid"]): bool(comp.get("fp_verified", False)) for comp in enriched["components"]
    }
    evidence = replace(
        base,
        clearance_mil=pad,
        keepouts=keepouts,
        obstacles=obstacles,
        copper_keepouts=copper_keepouts,
        copper_present=copper_present,
        interface=interface,
        footprint_verified=footprint_verified,
        body_bounds=board_bodies,
        full_bounds=board_fulls,
        pad_bounds=board_pads,
        component_clearance_mil=component,
        edge_clearance_mil=edge,
        through_hole_clearance_mil=hole,
        baseline_policy="preserve",
        side_aware=True,
    )
    notes = rule_notes + region_notes
    return PreparedCaptureEvidence(
        evidence=evidence,
        board=enriched,
        interface_uids=interface_uids,
        pad_clearance_mil=pad,
        component_clearance_mil=component,
        edge_clearance_mil=edge,
        through_hole_clearance_mil=hole,
        notes=notes,
    )


def load_capture_files(
    root: Any,
) -> tuple[
    c.UnifiedCircuitGraph, SchematicSnapshot, dict[str, Any], dict[str, Any], dict[str, Any]
]:
    """读取约定采集目录；只读，不更改任何输入文件。"""
    from pathlib import Path

    from eda_agent.eda_adapter.board_ingest import extract_generic_board_from_epro2
    from eda_agent.eda_adapter.schematic import inspect_export

    path = Path(root)
    graph = c.UnifiedCircuitGraph.model_validate_json((path / "graph.json").read_bytes())
    raw = (path / "baseline.epro2").read_bytes()
    snapshot = inspect_export(raw, max_bytes=64 << 20)
    capture = json.loads((path / "capture.json").read_text(encoding="utf-8"))
    supplement = capture.get("supplement")
    if not isinstance(supplement, dict) or not isinstance(supplement.get("pcb_check"), dict):
        raise ValueError("采集包缺少 pcb_check")
    pcb_check = supplement["pcb_check"]
    board = extract_generic_board_from_epro2(path / "baseline.epro2")
    bottom_pads = json.loads((path / "bottom_pads.json").read_text(encoding="utf-8"))
    return graph, snapshot, pcb_check, board, bottom_pads
