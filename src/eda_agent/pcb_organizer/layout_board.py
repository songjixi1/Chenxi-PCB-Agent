"""把通用板级研究包转换为只读布局专用统一图。

该入口只重建物理布局确实需要的事实：器件身份、位姿、焊盘网络、板框与
器件/焊盘几何。它不伪造原理图引脚接触，也不把已布线状态带入派生图。
``provenance.capture_scope`` 会明确标注这是从真实归档派生的无布线布局图，
供布局规划泛化验证使用，不冒充原始布线工程或可写授权。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

import contracts as c

from .generic_board import world_bbox

_DERIVED_CAPTURE_TIME = datetime(2026, 12, 15, tzinfo=UTC)


def _component_attributes(comp: Mapping[str, Any]) -> dict[str, str]:
    attributes: dict[str, str] = {}
    for key, source in (
        ("Designator", "des"),
        ("Manufacturer Part", "mpn"),
        ("3D Model Title", "dev_name"),
        ("Value", "val"),
    ):
        value = comp.get(source)
        if isinstance(value, str) and value.strip():
            attributes[key] = value
    return attributes


def build_unrouted_layout_graph_from_board(
    board: Mapping[str, Any],
    *,
    power_symbols: Mapping[str, Iterable[str]] | None = None,
    board_uuid: str | None = None,
    captured_at: datetime | None = None,
) -> c.UnifiedCircuitGraph:
    """从通用板研究包构建仅用于布局规划的无布线派生图。

    底层器件可能依赖独立焊盘回读，本入口要求调用方先提供已归一化的顶层板；
    发现 Bottom 器件时直接拒绝，避免用未经镜像核验的坐标生成计划。
    """
    project_uuid = str(board.get("project_uuid") or "").strip()
    project_name = str(board.get("project_name") or "").strip()
    pcb_doc = str(board.get("pcb_doc_uuid") or "").strip()
    archive_sha = str(board.get("archive_sha256") or "").strip()
    outline = board.get("outline")
    components_raw = board.get("components")
    if (
        not project_uuid
        or not pcb_doc
        or not archive_sha
        or not isinstance(outline, Mapping)
        or not isinstance(components_raw, list)
        or not components_raw
    ):
        raise ValueError("通用板缺少项目、PCB 文档、归档摘要、板框或器件")
    for comp in components_raw:
        if not isinstance(comp, Mapping) or not str(comp.get("uid") or "").strip():
            raise ValueError("通用板器件身份缺失")
        if str(comp.get("side") or "Top") != "Top":
            raise ValueError("通用板派生布局图要求底层几何已由安全执行器归一化")
    for key in ("min_x", "min_y", "max_x", "max_y"):
        if type(outline.get(key)) not in (int, float):
            raise ValueError("通用板板框无效")
    if float(outline["min_x"]) >= float(outline["max_x"]) or float(outline["min_y"]) >= float(
        outline["max_y"]
    ):
        raise ValueError("通用板板框退化")

    if board.get("outline_verified") is False or outline.get("holes_mil"):
        raise ValueError("派生图需要已核实且无孔洞的单一板框")
    outline_points = [
        (float(outline["min_x"]), float(outline["min_y"])),
        (float(outline["max_x"]), float(outline["min_y"])),
        (float(outline["max_x"]), float(outline["max_y"])),
        (float(outline["min_x"]), float(outline["max_y"])),
    ]
    if outline.get("kind") in ("POLYGON", "CIRCLE", "ROUNDED_RECTANGLE"):
        # 统一图的几何刻度为 0.0001 mil，避免浮点尾差触发精度门禁。
        outline_points = [(round(x, 4), round(y, 4)) for x, y in outline["polygon_mil"]]
    resolved_board_uuid = (
        board_uuid.strip() if isinstance(board_uuid, str) and board_uuid.strip() else ""
    ) or f"{project_uuid}-derived-layout-board"
    project = c.ProjectIdentity(
        project_uuid=project_uuid,
        project_name=project_name or project_uuid,
        project_role=c.ProjectRole.SOURCE_READONLY,
        run_mode=c.RunMode.OFFLINE,
        client_version="4.1.128.eafc08c8",
        board_uuid=resolved_board_uuid,
        primary_pcb_doc_uuid=pcb_doc,
    )
    documents = [
        c.DocumentRef(
            project_uuid=project_uuid,
            board_uuid=project.board_uuid,
            doc_uuid=pcb_doc,
            doc_type=c.DocType.HOST_PCB,
            doc_name="PCB1",
            doc_version="DERIVED_LAYOUT_GRAPH",
        )
    ]
    components: dict[str, c.ComponentEntity] = {}
    placements: dict[str, c.PcbPlacement] = {}
    pins: dict[str, c.PinEntity] = {}
    pads: dict[str, c.PadEntity] = {}
    identities: list[c.IdentityMappingRecord] = []
    net_pins: dict[str, list[str]] = defaultdict(list)
    net_pads: dict[str, list[str]] = defaultdict(list)

    for comp in components_raw:
        uid = str(comp["uid"])
        pid = str(comp.get("pid") or "").strip()
        footprint = str(comp.get("fp_uuid") or "").strip() or None
        if not pid or footprint is None or uid in components:
            raise ValueError("通用板器件缺少 PCB 图元或封装身份")
        x, y, angle = float(comp["x"]), float(comp["y"]), float(comp["ang"])
        left, bottom, right, top = world_bbox(
            comp.get("bbox") or comp.get("body_bbox"), x, y, angle
        )
        components[uid] = c.ComponentEntity(
            unique_id=uid,
            designator=str(comp.get("des") or uid),
            value=str(comp.get("val") or "") or None,
            footprint_uuid=footprint,
            pcb_primitive_id=pid,
            attributes=_component_attributes(comp),
            library_verified=bool(comp.get("fp_verified", False)),
            schematic_doc_uuids=[],
            multipart_write_supported=True,
        )
        placements[uid] = c.PcbPlacement(
            component_unique_id=uid,
            doc_uuid=pcb_doc,
            primitive_id=pid,
            x_mil=x,
            y_mil=y,
            side=c.BoardSide.TOP,
            angle_deg=angle,
            locked=bool(comp.get("locked", False)),
            routed=False,
            bbox_mil=c.BBoxMil(
                min_x_mil=left,
                min_y_mil=bottom,
                max_x_mil=right,
                max_y_mil=top,
                source="BOARD.bbox",
                verified=True,
            ),
            source=c.DataSource.DERIVED,
        )
        for pad in comp.get("pads") or []:
            if not isinstance(pad, Mapping):
                raise ValueError("通用板焊盘记录无效")
            pad_id = str(pad.get("id") or "").strip()
            if not pad_id:
                raise ValueError("通用板焊盘标识缺失")
            key = f"{pcb_doc}::{uid}::{pad_id}"
            net = str(pad.get("net") or "").strip() or None
            number = str(pad.get("num") or "") or None
            if key in pads:
                raise ValueError("通用板焊盘键重复")
            pins[key] = c.PinEntity(
                pin_key=key,
                doc_uuid=pcb_doc,
                component_unique_id=uid,
                pin_id=pad_id,
                pin_number=number,
                pin_name=number,
                contact_state=c.ContactState.NOT_LOCATED,
                archive_net=net,
                resolved_net=net,
            )
            pads[key] = c.PadEntity(
                pad_key=key,
                doc_uuid=pcb_doc,
                component_unique_id=uid,
                pad_id=pad_id,
                pad_number=number,
                pcb_net=net,
                matched_pin_keys=[key],
                match_state=c.EndpointMatchState.MATCHED,
            )
            if net is not None:
                net_pins[net].append(key)
                net_pads[net].append(key)
        identities.append(
            c.IdentityMappingRecord(
                component_unique_id=uid,
                schematic_ref=None,
                pcb_ref=c.ScopedObjectRef(
                    project_uuid=project_uuid,
                    doc_uuid=pcb_doc,
                    object_type="COMPONENT",
                    local_id=pid,
                ),
                device_uuid=None,
                footprint_uuid=footprint,
                matched=True,
                issues=[],
            )
        )
    if not pads:
        raise ValueError("通用板没有任何焊盘")
    net_map = {name: tuple(values) for name, values in (power_symbols or {}).items()}
    nets = {
        name: c.NetEntity(
            net_key=name,
            net_name=name,
            pin_keys=sorted(net_pins[name]),
            pad_keys=sorted(net_pads[name]),
            power_symbol_names=list(net_map.get(name, ())),
        )
        for name in sorted(net_pins)
    }
    graph = c.UnifiedCircuitGraph(
        graph_digest="pending",
        captured_at=captured_at or _DERIVED_CAPTURE_TIME,
        project=project,
        documents=documents,
        components=components,
        pins=pins,
        pads=pads,
        nets=nets,
        local_wires={},
        pcb_placements=placements,
        cross_doc_identity=identities,
        pcb_routing_summary=c.PcbRoutingSummary(
            host_pcb_doc_uuid=pcb_doc,
            track_count=0,
            via_count=0,
            board_outline_mil=[c.Point2DMil(x_mil=x, y_mil=y) for x, y in outline_points],
            outline_verified=True,
        ),
        pcb_routing_primitives=[],
        provenance=c.DataProvenance(
            archive_sha256=archive_sha,
            capture_scope=(
                "DERIVED_UNROUTED_LAYOUT_GRAPH_FROM_GENERIC_BOARD;"
                f"source_routing={board.get('routing_summary')}"
            ),
            field_sources={
                "components": c.DataSource.DERIVED,
                "pcb_placements": c.DataSource.DERIVED,
                "pins": c.DataSource.DERIVED,
                "pads": c.DataSource.DERIVED,
                "nets": c.DataSource.DERIVED,
            },
        ),
        coverage=c.CoverageReport(
            entities_total=len(components),
            entities_matched=len(components),
            identities_unresolved=0,
            electrical_state_counts={
                c.EndpointMatchState.MATCHED: len(pads),
            },
        ),
    )
    return graph.model_copy(update={"graph_digest": c.canonical_digest(graph)})
