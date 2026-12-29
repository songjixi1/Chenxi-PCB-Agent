"""历史工程只读解析：归档/文件夹格式识别、宽容记录解码与派生连通图。

这里严格区分：
- 原始 `.epro2` / epro2 备份 `.zip`：复用既有只读归档解码器，再派生 PCB 焊盘网表图；
- `.eprj3` 文件夹：仅做清单级解析，不假设与归档具有相同文档集合；
- `.eprj2`（SQLite 旧版）与其它格式：显式标记为不支持，绝不假装已解析。

整个模块只读源文件，不调用 EDA、不写归档、不写个人库。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import contracts as c
from eda_agent.safe_executor.historical_source import (
    MAX_ARCHIVE_BYTES,
    BoardRead,
    Document,
    SchematicSnapshot,
    _eprj3_documents,
    _first_editor_version,
    _historical_snapshot,
    _meta,
    _read_archive_documents,
    _read_project2,
    folder_snapshot,
    historical_bindings,
    historical_board,
    host_pcbs,
    local_index_ids,
    project_endpoints,
    read_layout_board,
    verified_outline,
)
from eda_agent.safe_executor.historical_source import looks_like_epro2_zip as looks_like_epro2_zip

from .models import (
    ProjectFormat,
    ProjectIndex,
    ProjectParseStatus,
)

MAX_PROJECT_FILES = 20000


@dataclass(frozen=True, slots=True)
class MinedPad:
    """PCB 焊盘及其焊盘网络（来自归档 PAD_NET 记录）。"""

    pad_id: str
    number: str
    net: str


@dataclass(frozen=True, slots=True)
class MinedPin:
    """原理图符号引脚定义（编号、名称、电气类型）。"""

    number: str | None
    name: str | None
    pin_type: str | None


@dataclass(frozen=True, slots=True)
class MinedPlacement:
    """PCB 器件位姿。"""

    doc_uuid: str
    primitive_id: str
    x_mil: float
    y_mil: float
    angle_deg: float
    side: str
    locked: bool | None


@dataclass(frozen=True, slots=True)
class MinedComponent:
    """合并原理图属性、器件库元数据与 PCB 焊盘网表后的器件视图。"""

    unique_id: str
    designator: str
    value: str | None
    mpn: str | None
    part_name: str | None
    device_uuid: str | None
    symbol_uuid: str | None
    footprint_uuid: str | None
    device_tags: tuple[str, ...]
    device_attributes: dict[str, Any]
    attributes: dict[str, str]
    pads: tuple[MinedPad, ...]
    pins: tuple[MinedPin, ...]
    placement: MinedPlacement | None
    pcb_primitive_id: str
    schematic_refs: tuple[tuple[str, str], ...]
    footprint_verified: bool
    library_verified: bool
    description: str = ""
    uid_from_pcb_primitive_fallback: bool = False

    def nets(self) -> set[str]:
        return {pad.net for pad in self.pads if pad.net}

    def pin_name_by_number(self) -> dict[str, str]:
        result: dict[str, str] = {}
        for pin in self.pins:
            if pin.number and pin.name and pin.number not in result:
                result[pin.number] = pin.name
        return result

    def pin_type_by_number(self) -> dict[str, str]:
        result: dict[str, str] = {}
        for pin in self.pins:
            if pin.number and pin.pin_type and pin.number not in result:
                result[pin.number] = pin.pin_type
        return result

    def semantic_text(self) -> str:
        """汇总器件库标签、料号、值与说明，供确定性语义证据使用。"""
        parts = [
            self.value or "",
            self.mpn or "",
            self.part_name or "",
            self.description,
            " ".join(self.device_tags),
            " ".join(
                f"{key}:{value}"
                for key, value in self.device_attributes.items()
                if isinstance(value, (str, int, float))
            ),
        ]
        return " ".join(parts).lower()


@dataclass(frozen=True, slots=True)
class SchematicPageInfo:
    """原理图页元信息。"""

    page_uuid: str
    title: str
    schematic_uuid: str | None
    board_uuid: str | None


@dataclass(frozen=True, slots=True)
class ParseDiagnostics:
    """归档宽容解码统计；任何跳过都必须留痕。"""

    format: ProjectFormat
    documents: int = 0
    sheets: int = 0
    delete_markers_skipped: int = 0
    malformed_records_skipped: int = 0
    editor_version: str | None = None
    project2_title: str | None = None
    warnings: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class MinedProject:
    """历史工程解析结果（只读内存模型，不修改源工程）。"""

    project_id: str
    name: str
    path: str
    format: ProjectFormat
    sha256: str
    content_sha256: str
    size_bytes: int
    modified_ns: int
    project_uuid: str | None
    editor_version: str | None
    schematic_count: int
    pcb_count: int
    footprint_count: int
    component_count: int
    net_count: int
    design_digest: str | None
    parse_status: ProjectParseStatus
    components: tuple[MinedComponent, ...]
    nets: dict[str, tuple[tuple[str, str, str], ...]]
    pages: tuple[SchematicPageInfo, ...]
    schematic_doc_uuids: tuple[str, ...]
    board_uuid: str | None
    pcb_doc_uuid: str | None
    pcb_doc_name: str | None
    pcb_doc_version: str | None
    graph: c.UnifiedCircuitGraph | None
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    diagnostics: ParseDiagnostics | None = None
    extras: dict[str, Any] = field(default_factory=dict)

    def component_by_uid(self) -> dict[str, MinedComponent]:
        return {component.unique_id: component for component in self.components}


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def project_id_for_path(path: str | Path) -> str:
    """工程身份的本地稳定键：以绝对路径而不是内容摘要标识，便于增量更新同一工程。"""
    resolved = str(Path(path).resolve())
    return "proj-" + hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]


def _schematic_id_for_page(snapshot: SchematicSnapshot, page: str) -> str | None:
    for owner in snapshot.owners:
        if owner.page == page:
            return owner.schematic
    return None


def _board_id_for_page(snapshot: SchematicSnapshot, page: str) -> str | None:
    for owner in snapshot.owners:
        if owner.page == page:
            return owner.board
    return None


def _page_infos(snapshot: SchematicSnapshot) -> tuple[SchematicPageInfo, ...]:
    result: list[SchematicPageInfo] = []
    for sheet in snapshot.sheets:
        page = sheet.document.uuid
        meta = _meta(sheet.document)
        title = meta.get("title")
        result.append(
            SchematicPageInfo(
                page_uuid=page,
                title=title if isinstance(title, str) and title else page,
                schematic_uuid=_schematic_id_for_page(snapshot, page),
                board_uuid=_board_id_for_page(snapshot, page),
            )
        )
    return tuple(result)


def _device_meta(documents: tuple[Document, ...]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for document in documents:
        if document.kind != "DEVICE":
            continue
        meta = _meta(document)
        result[document.uuid] = meta
    return result


def _clean_attributes(instance_attributes: tuple[Any, ...]) -> tuple[dict[str, str], list[str]]:
    values: dict[str, str] = {}
    warnings: list[str] = []
    for atom in instance_attributes:
        key = atom.data.get("key")
        value = atom.data.get("value")
        if not isinstance(key, str) or not key.strip():
            continue
        if not isinstance(value, str):
            continue
        if key in values and values[key] != value:
            warnings.append(f"原理图属性 {key} 在实例内出现冲突值")
            continue
        values[key] = value
    return values, warnings


def _select_pcb(documents: tuple[Document, ...]) -> Document | None:
    pcbs = host_pcbs(documents)
    if not pcbs:
        return None
    return max(pcbs, key=lambda document: (len(document.records), document.uuid))


def _graph_from_board(
    *,
    board: dict[str, Any],
    snapshot: SchematicSnapshot,
    pages: tuple[SchematicPageInfo, ...],
    pcb_doc: Document | None,
    project_name: str,
    editor_version: str | None,
    project_id: str,
    warnings: list[str],
    layout_contacts: bool = False,
) -> c.UnifiedCircuitGraph:
    """把 PCB 焊盘网表投影为可被既有模块引擎消费的派生图，显式标记未验证。"""
    pcb_uuid = board.get("pcb_doc_uuid") or (pcb_doc.uuid if pcb_doc else "")
    if not isinstance(pcb_uuid, str) or not pcb_uuid:
        raise ValueError("缺少 PCB 文档 UUID")
    pcb_meta = _meta(pcb_doc) if pcb_doc is not None else {}
    board_uuid = str(pcb_meta.get("board") or "board")
    project_uuid = f"hist-{board.get('archive_sha256', '')[:16]}"

    documents = [
        c.DocumentRef(
            project_uuid=project_uuid,
            board_uuid=board_uuid,
            doc_uuid=page.page_uuid,
            doc_type=c.DocType.SCHEMATIC_PAGE,
            doc_name=page.title,
            doc_version="derived",
        )
        for page in pages
    ]
    documents.append(
        c.DocumentRef(
            project_uuid=project_uuid,
            board_uuid=board_uuid,
            doc_uuid=pcb_uuid,
            doc_type=c.DocType.HOST_PCB,
            doc_name=str(pcb_meta.get("title") or "PCB"),
            doc_version="derived",
        )
    )

    components: dict[str, c.ComponentEntity] = {}
    placements: dict[str, c.PcbPlacement] = {}
    if not pcb_doc or pcb_doc.uuid != pcb_uuid:
        raise ValueError("派生图与选定的主 PCB 文档不一致")
    evidence = project_endpoints(
        snapshot,
        board,
        pcb_doc,
        board_uuid,
        project_id,
        warnings,
        layout_contacts=layout_contacts,
    )
    local_wires = evidence.branches
    for component in board.get("components", []):
        uid = str(component.get("uid") or component.get("pid") or "")
        if not uid:
            continue
        if uid in components:
            raise ValueError(f"板内器件身份重复：{uid}")
        components[uid] = c.ComponentEntity(
            schematic_doc_uuids=sorted(evidence.pages.get(uid, ())),
            unique_id=uid,
            designator=str(component.get("des") or uid),
            value=component.get("val") or component.get("mpn") or None,
            device_uuid=None,
            footprint_uuid=component.get("fp_uuid") or None,
            pcb_primitive_id=str(component.get("pid") or uid),
            attributes={
                "historical.value": str(component.get("val") or ""),
                "historical.mpn": str(component.get("mpn") or ""),
                "historical.device_name": str(component.get("dev_name") or ""),
            },
            library_verified=bool(component.get("fp_verified")),
        )
        if component.get("side") in ("Top", "Bottom"):
            placements[uid] = c.PcbPlacement(
                component_unique_id=uid,
                doc_uuid=pcb_uuid,
                primitive_id=str(component.get("pid") or uid),
                x_mil=float(component.get("x", 0.0)),
                y_mil=float(component.get("y", 0.0)),
                side=c.BoardSide(component["side"]),
                angle_deg=float(component.get("ang", 0.0)),
                locked=component.get("locked"),
            )
    identity = c.ProjectIdentity(
        project_uuid=project_uuid,
        project_name=project_name,
        project_role=c.ProjectRole.SOURCE_READONLY,
        run_mode=c.RunMode.OFFLINE,
        client_version=editor_version or "offline-archive",
        board_uuid=board_uuid,
        primary_pcb_doc_uuid=pcb_uuid,
    )
    graph = c.UnifiedCircuitGraph(
        graph_digest="pending",
        captured_at=datetime.now(UTC),
        project=identity,
        documents=documents,
        components=components,
        pins=evidence.pins,
        pads=evidence.pads,
        pcb_placements=placements,
        nets=evidence.nets,
        local_wires=local_wires,
        provenance=c.DataProvenance(
            archive_sha256=str(board.get("archive_sha256") or ""),
            capture_scope="历史工程离线归档：PCB 焊盘网表派生图，未经真机身份/引脚接触核实",
            field_sources={
                "components": c.DataSource.ARCHIVE,
                "pins.resolved_net": c.DataSource.DERIVED,
                "pins.archive_net": c.DataSource.ARCHIVE,
                "pads.pcb_net": c.DataSource.ARCHIVE,
                "pcb_placements": c.DataSource.ARCHIVE,
                **({"local_wires": c.DataSource.DERIVED} if local_wires else {}),
            },
        ),
        coverage=c.CoverageReport(
            electrical_state_counts=evidence.counts,
            preexisting_issues=evidence.issues,
            entities_total=len(components),
            entities_matched=0,
            identities_unresolved=len(components),
            missing_items=[
                c.DiagnosticItem(
                    code="HISTORICAL_DERIVED_GRAPH",
                    message="历史挖掘派生图未执行原理图—PCB 真机身份消歧与引脚接触核验",
                )
            ],
            warnings=[
                c.DiagnosticItem(
                    code="HISTORICAL_PCB_PAD_NET_DERIVED",
                    message="网络连通性来自 PCB 焊盘网表；不得用于写操作或电气签核",
                ),
                *(
                    [
                        c.DiagnosticItem(
                            code="HISTORICAL_LOCAL_WIRES_DERIVED",
                            message=(
                                "局部导线来自归档原理图几何/接触判定，仅用于只读模块边界分析；"
                                "未执行实时引脚读回或真实电气签核"
                            ),
                        )
                    ]
                    if local_wires
                    else []
                ),
            ],
        ),
    )
    return graph.model_copy(update={"graph_digest": c.canonical_digest(graph)})


def parse_epro2_payload(
    payload: bytes,
    *,
    path: str,
    name_hint: str | None = None,
    max_bytes: int = MAX_ARCHIVE_BYTES,
    modified_ns: int = 0,
    layout_contacts: bool = False,
) -> MinedProject:
    """解析 `.epro2` 或 epro2 备份 `.zip` 字节流，返回只读派生物。"""
    content_sha = sha256_bytes(payload)
    errors: list[str] = []
    warnings: list[str] = []
    stream, documents, delete_markers, malformed = _read_archive_documents(
        payload, max_bytes=max_bytes
    )
    project2 = _read_project2(payload)
    project2_title = project2.get("title") if isinstance(project2.get("title"), str) else None
    project_name = project2_title or name_hint or Path(path).stem
    editor_version = _first_editor_version(documents)
    if delete_markers or malformed:
        warnings.append(
            f"历史归档宽容解码跳过 DELETE_DOC {delete_markers} 条、缺少有效 id 的记录 {malformed} 条"
        )
    snapshot = _historical_snapshot(stream, documents, warnings)

    board: dict[str, Any] | None = None
    graph: c.UnifiedCircuitGraph | None = None
    try:
        board = historical_board(
            snapshot,
            archive_sha256=content_sha,
            project_name=project_name,
        )
    except ValueError as exc:
        errors.append(f"PCB 板级提取失败：{exc}")
        board = None
        warnings.append("仅完成文档级解析，未得到可用板级连通图")

    schematic_components, binding_warnings = _collect_schematic_data(snapshot)
    device_meta = _device_meta(documents)
    components: list[MinedComponent] = []
    nets: dict[str, tuple[tuple[str, str, str], ...]] = {}
    if board is not None:
        components = _merge_components(
            board=board,
            schematic_components=schematic_components,
            device_meta=device_meta,
            snapshot=snapshot,
            warnings=warnings,
        )
        nets = _collect_nets(components)
        pages = _page_infos(snapshot)
        try:
            graph = _graph_from_board(
                board=board,
                snapshot=snapshot,
                pages=pages,
                pcb_doc=_select_pcb(documents),
                project_name=project_name,
                editor_version=editor_version,
                project_id=project_id_for_path(path),
                warnings=warnings,
                layout_contacts=layout_contacts,
            )
        except ValueError as exc:
            errors.append(f"派生连通图构造失败：{exc}")
            graph = None
    else:
        pages = _page_infos(snapshot)
        # 仅保留统计信息；不把缺少板级提取的工程标记为可挖掘。
    for warning in binding_warnings:
        warnings.append(warning)

    pcb_document = _select_pcb(documents)
    pcb_meta = _meta(pcb_document) if pcb_document is not None else {}
    stats_components = len(components)
    stats_nets = len(nets)
    if board is not None and not stats_components:
        stats_components = int(board.get("component_count") or 0)
    if board is not None and not stats_nets:
        stats_nets = int(board.get("net_count") or 0)
    parse_status = (
        ProjectParseStatus.PARTIAL
        if (errors or delete_markers or malformed)
        else (ProjectParseStatus.OK)
    )
    if graph is None:
        parse_status = ProjectParseStatus.PARTIAL
    diagnostics = ParseDiagnostics(
        format=ProjectFormat.EPRO2_ARCHIVE,
        documents=len(documents),
        sheets=len(snapshot.sheets),
        delete_markers_skipped=delete_markers,
        malformed_records_skipped=malformed,
        editor_version=editor_version,
        project2_title=project2_title,
        warnings=tuple(warnings),
    )
    return MinedProject(
        project_id=project_id_for_path(path),
        name=project_name,
        path=path,
        format=ProjectFormat.EPRO2_ARCHIVE,
        sha256=content_sha,
        content_sha256=content_sha,
        size_bytes=len(payload),
        modified_ns=modified_ns,
        project_uuid=None,
        editor_version=editor_version,
        schematic_count=len(snapshot.sheets),
        pcb_count=sum(1 for document in documents if document.kind == "PCB"),
        footprint_count=sum(1 for document in documents if document.kind == "FOOTPRINT"),
        component_count=stats_components,
        net_count=stats_nets,
        design_digest=snapshot.design_digest,
        parse_status=parse_status,
        components=tuple(components),
        nets=nets,
        pages=pages,
        schematic_doc_uuids=tuple(
            sorted({owner.schematic for owner in snapshot.owners if owner.schematic is not None})
        ),
        board_uuid=pcb_meta.get("board") if isinstance(pcb_meta.get("board"), str) else None,
        pcb_doc_uuid=str(board.get("pcb_doc_uuid"))
        if board and board.get("pcb_doc_uuid")
        else None,
        pcb_doc_name=pcb_meta.get("title") if isinstance(pcb_meta.get("title"), str) else None,
        pcb_doc_version=pcb_document.version if pcb_document is not None else None,
        graph=graph,
        errors=tuple(errors),
        warnings=tuple(warnings),
        diagnostics=diagnostics,
        extras={
            "project2": project2,
            "pcb_doc_uuid": board.get("pcb_doc_uuid") if board else None,
            "outline": board.get("outline") if board else None,
            "host_pcb_count": len(host_pcbs(documents)),
            "host_pcb": pcb_meta.get("parent") == "" and not project2.get("cbb_project"),
            "skipped_sheets": sum(d.kind == "SCH_PAGE" for d in documents) - len(snapshot.sheets),
            "outline_verified": bool(
                board and not project2.get("cbb_project") and verified_outline(snapshot, board)
            ),
            "routing_summary": board.get("routing_summary") if board else None,
            "verified_footprint_components": board.get("verified_footprint_components")
            if board
            else 0,
        },
    )


def _collect_schematic_data(
    snapshot: SchematicSnapshot,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    # CBB 定义页常与宿主复用局部 UID。先按主板所有权筛页，再绑定引脚和合并属性。
    hosts = host_pcbs(snapshot.documents)
    if len(hosts) == 1 and (board_id := _meta(hosts[0]).get("board")):
        pages = {owner.page for owner in snapshot.owners if owner.board == board_id}
        snapshot = replace(
            snapshot,
            sheets=tuple(sheet for sheet in snapshot.sheets if sheet.document.uuid in pages),
        )
    attributes_by_uid: dict[str, dict[str, str]] = defaultdict(dict)
    refs_by_uid: dict[str, list[tuple[str, str]]] = defaultdict(list)
    pins_by_uid: dict[str, list[MinedPin]] = defaultdict(list)
    symbol_by_uid: dict[str, str] = {}
    part_ids_by_uid: dict[str, str] = {}
    warnings: list[str] = []
    for sheet in snapshot.sheets:
        for instance in sheet.instances:
            if not instance.uid:
                continue
            uid = instance.uid
            attrs, attr_warnings = _clean_attributes(instance.attributes)
            warnings.extend(attr_warnings)
            attributes_by_uid[uid].update(attrs)
            refs_by_uid[uid].append((sheet.document.uuid, instance.source.local_id))
            symbol = attrs.get("Symbol")
            if symbol:
                symbol_by_uid[uid] = symbol
            if instance.part:
                part_ids_by_uid[uid] = instance.part
    try:
        bindings = historical_bindings(snapshot)
    except ValueError as exc:
        warnings.append(f"符号引脚绑定失败，已降级为无引脚名称：{exc}")
        bindings = ()
    for binding in bindings:
        instance = binding.instance
        if not instance.uid:
            continue
        for pin in binding.pins:
            pins_by_uid[instance.uid].append(MinedPin(pin.number, pin.name, pin.pin_type))
    result: dict[str, dict[str, Any]] = {}
    for uid, attrs in attributes_by_uid.items():
        result[uid] = {
            "attributes": attrs,
            "refs": refs_by_uid[uid],
            "pins": pins_by_uid[uid],
            "symbol": symbol_by_uid.get(uid),
            "part": part_ids_by_uid.get(uid),
        }
    return result, warnings


def _stringify(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return str(value)


def _merge_components(
    *,
    board: dict[str, Any],
    schematic_components: dict[str, dict[str, Any]],
    device_meta: dict[str, dict[str, Any]],
    snapshot: SchematicSnapshot,
    warnings: list[str],
) -> list[MinedComponent]:
    result: list[MinedComponent] = []
    for raw in board.get("components", []):
        uid = str(raw.get("uid") or raw.get("pid") or "")
        if not uid:
            warnings.append("板级器件缺少 UID，已跳过")
            continue
        designator = str(raw.get("des") or uid)
        pid = str(raw.get("pid") or uid)
        sch = schematic_components.get(uid, {})
        sch_attrs = dict(sch.get("attributes") or {})
        refs = tuple((str(page), str(primitive)) for page, primitive in sch.get("refs") or [])
        device_uuid = sch_attrs.get("Device")
        meta = device_meta.get(device_uuid) if isinstance(device_uuid, str) else None
        meta_attributes = dict(meta.get("attributes") or {}) if meta else {}
        tags_raw = meta.get("tags") if meta else []
        device_tags = (
            tuple(str(tag) for tag in tags_raw if isinstance(tag, str) and tag.strip())
            if isinstance(tags_raw, list)
            else ()
        )
        merged: dict[str, str] = {}
        for key, value in meta_attributes.items():
            if isinstance(value, (str, int, float, bool)):
                merged[str(key)] = _stringify(value)
        for key, value in sch_attrs.items():
            if value:
                merged[key] = value
        for key in (
            "Value",
            "Manufacturer Part",
            "LCSC Part Name",
            "Supplier Part",
            "Supplier Footprint",
            "Manufacturer",
            "Datasheet",
            "Description",
        ):
            if key not in merged or not merged[key]:
                fallback = {
                    "Value": raw.get("val"),
                    "Manufacturer Part": raw.get("mpn"),
                    "LCSC Part Name": raw.get("dev_name"),
                }.get(key)
                if fallback:
                    merged[key] = str(fallback)
        value = raw.get("val") or merged.get("Value") or None
        mpn = raw.get("mpn") or merged.get("Manufacturer Part") or raw.get("dev_name") or None
        part_name = (
            merged.get("LCSC Part Name")
            or merged.get("Manufacturer Part")
            or raw.get("dev_name")
            or None
        )
        description = str(merged.get("Description") or "")
        footprint_uuid = raw.get("fp_uuid") or merged.get("Footprint") or None
        pins: list[MinedPin] = []
        seen_pins: set[tuple[str | None, str | None, str | None]] = set()
        for pin in sch.get("pins") or []:
            key = (pin.number, pin.name, pin.pin_type)
            if key in seen_pins:
                continue
            seen_pins.add(key)
            pins.append(pin)
        pads = tuple(
            MinedPad(
                pad_id=str(pad.get("id") or ""),
                number=str(pad.get("num") or ""),
                net=str(pad.get("net") or ""),
            )
            for pad in raw.get("pads", [])
            if str(pad.get("id") or "")
        )
        placement = None
        if raw.get("side") in ("Top", "Bottom"):
            placement = MinedPlacement(
                doc_uuid=str(board.get("pcb_doc_uuid") or ""),
                primitive_id=pid,
                x_mil=float(raw.get("x", 0.0)),
                y_mil=float(raw.get("y", 0.0)),
                angle_deg=float(raw.get("ang", 0.0)),
                side=str(raw["side"]),
                locked=raw.get("locked") if isinstance(raw.get("locked"), bool) else None,
            )
        result.append(
            MinedComponent(
                unique_id=uid,
                designator=designator,
                value=str(value) if value else None,
                mpn=str(mpn) if mpn else None,
                part_name=str(part_name) if part_name else None,
                device_uuid=device_uuid if isinstance(device_uuid, str) else None,
                symbol_uuid=str(sch["symbol"]) if sch.get("symbol") else None,
                footprint_uuid=str(footprint_uuid) if footprint_uuid else None,
                device_tags=device_tags,
                device_attributes=meta_attributes,
                attributes=merged,
                pads=pads,
                pins=tuple(sorted(pins, key=lambda p: (p.number or "", p.name or ""))),
                placement=placement,
                pcb_primitive_id=pid,
                schematic_refs=refs,
                footprint_verified=bool(raw.get("fp_verified")),
                library_verified=bool(raw.get("fp_verified")) and meta is not None,
                description=description,
                uid_from_pcb_primitive_fallback=uid == pid,
            )
        )
    return result


def _collect_nets(
    components: list[MinedComponent],
) -> dict[str, tuple[tuple[str, str, str], ...]]:
    net_pins: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for component in components:
        for pad in component.pads:
            if pad.net:
                net_pins[pad.net].append((component.unique_id, pad.pad_id, pad.number))
    return {name: tuple(sorted(values)) for name, values in sorted(net_pins.items())}


def _folder_digest(files: list[Path], root: Path) -> str:
    digest = hashlib.sha256()
    for file in sorted(files, key=lambda item: item.as_posix()):
        relative = file.relative_to(root).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(file.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def parse_eprj3_folder(
    manifest_path: Path,
    *,
    max_files: int = MAX_PROJECT_FILES,
) -> MinedProject:
    """解析 `.eprj3` 文件夹工程的清单级信息（文件目录与 `.epro2` 不同）。"""
    folder = manifest_path.parent
    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes.decode("utf-8-sig"))
    if not isinstance(manifest, dict):
        raise ValueError("eprj3 清单不是 JSON 对象")
    files: list[Path] = []
    for path in sorted(folder.rglob("*")):
        if len(files) >= max_files:
            break
        if path.is_file() and path.suffix.lower() in (
            ".esch2",
            ".epcb2",
            ".epan2",
            ".eprj3",
            ".ecfg",
        ):
            files.append(path)
    content_sha = _folder_digest(files, folder)
    name_value = manifest.get("name")
    name = name_value if isinstance(name_value, str) else manifest_path.stem
    profile_value = manifest.get("profile")
    profile: dict[str, Any] = profile_value if isinstance(profile_value, dict) else {}
    sheets_value = profile.get("sheets")
    sheets: dict[str, Any] = sheets_value if isinstance(sheets_value, dict) else {}
    pcbs_value = profile.get("pcbs")
    pcbs: dict[str, Any] = pcbs_value if isinstance(pcbs_value, dict) else {}
    documents = _eprj3_documents(folder, files)
    pcb_docs = [document for document in documents if document.kind == "PCB"]
    component_count = sum(
        1 for document in pcb_docs for record in document.records if record.kind == "COMPONENT"
    )
    net_names: set[str] = set()
    for document in pcb_docs:
        for record in document.records:
            if record.kind == "PAD_NET":
                net = record.data.get("padNet")
                if isinstance(net, str) and net:
                    net_names.add(net)
    warnings = [
        "eprj3 目录摘要仅完成清单级解析，初排会另行核实分文件文档。写回请使用导出的 .epro2 快照",
    ]
    diagnostics = ParseDiagnostics(
        format=ProjectFormat.EPRJ3_FOLDER,
        documents=len(documents),
        sheets=len(sheets),
        warnings=tuple(warnings),
        notes=("manifest 提供 boards/schematics/sheets/pcbs 元数据；未把缺失文档当作空网表",),
    )
    return MinedProject(
        project_id=project_id_for_path(manifest_path),
        name=name,
        path=str(manifest_path),
        format=ProjectFormat.EPRJ3_FOLDER,
        sha256=sha256_bytes(manifest_bytes),
        content_sha256=content_sha,
        size_bytes=sum(path.stat().st_size for path in files),
        modified_ns=manifest_path.stat().st_mtime_ns,
        project_uuid=manifest.get("uuid") if isinstance(manifest.get("uuid"), str) else None,
        editor_version=None,
        schematic_count=len(sheets),
        pcb_count=len(pcbs),
        footprint_count=0,
        component_count=component_count,
        net_count=len(net_names),
        design_digest=None,
        parse_status=ProjectParseStatus.PARTIAL,
        components=(),
        nets={},
        pages=(),
        schematic_doc_uuids=(),
        board_uuid=None,
        pcb_doc_uuid=pcb_docs[0].uuid if len(pcb_docs) == 1 else None,
        pcb_doc_name=None,
        pcb_doc_version=None,
        graph=None,
        warnings=tuple(warnings),
        diagnostics=diagnostics,
        extras={
            "manifest": manifest,
            "files": [str(file.relative_to(folder)) for file in files],
            "index_ids": local_index_ids(manifest_path),
        },
    )


def parse_eprj2_sqlite(path: Path) -> MinedProject:
    """旧版 `.eprj2` SQLite 仅识别格式，不把未知表结构猜测为电路连接。"""
    payload = path.read_bytes()
    content_sha = sha256_bytes(payload)
    details: dict[str, Any] = {}
    try:
        con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        try:
            tables = [
                row[0]
                for row in con.execute(
                    "select name from sqlite_master where type='table' order by name"
                ).fetchall()
            ]
            details["tables"] = tables[:60]
        finally:
            con.close()
    except sqlite3.Error as exc:
        details["sqlite_error"] = str(exc)
    warning = "旧版 eprj2 SQLite 格式已识别但未实现电路解析；不得从表名猜测器件与网络"
    diagnostics = ParseDiagnostics(
        format=ProjectFormat.EPRJ2_SQLITE,
        warnings=(warning,),
        notes=("如需挖掘，建议先在嘉立创 EDA 中导出 .epro2",),
    )
    return MinedProject(
        project_id=project_id_for_path(path),
        name=path.stem,
        path=str(path),
        format=ProjectFormat.EPRJ2_SQLITE,
        sha256=content_sha,
        content_sha256=content_sha,
        size_bytes=len(payload),
        modified_ns=path.stat().st_mtime_ns,
        project_uuid=None,
        editor_version=None,
        schematic_count=0,
        pcb_count=0,
        footprint_count=0,
        component_count=0,
        net_count=0,
        design_digest=None,
        parse_status=ProjectParseStatus.UNSUPPORTED,
        components=(),
        nets={},
        pages=(),
        schematic_doc_uuids=(),
        board_uuid=None,
        pcb_doc_uuid=None,
        pcb_doc_name=None,
        pcb_doc_version=None,
        graph=None,
        warnings=(warning,),
        diagnostics=diagnostics,
        extras={"sqlite": details},
    )


def detect_project_candidate(path: Path) -> ProjectFormat | None:
    """按路径后缀与容器特征识别候选格式。"""
    suffix = path.suffix.lower()
    if suffix == ".epro2":
        return ProjectFormat.EPRO2_ARCHIVE
    if suffix == ".eprj3":
        return ProjectFormat.EPRJ3_FOLDER
    if suffix == ".eprj2":
        return ProjectFormat.EPRJ2_SQLITE
    if suffix == ".zip":
        return ProjectFormat.EPRO2_BACKUP_ZIP if looks_like_epro2_zip(path) else None
    if suffix in (".eproj", ".epro"):
        return ProjectFormat.EPROJ_LEGACY
    return None


def folder_layout(
    path: Path, *, layout_contacts: bool = False
) -> tuple[dict[str, Any], c.UnifiedCircuitGraph]:
    snapshot = folder_snapshot(path)
    board = historical_board(
        snapshot, archive_sha256=snapshot.archive_sha256, project_name=path.stem
    )
    board["outline_verified"] = verified_outline(snapshot, board)
    graph = _graph_from_board(
        board=board,
        snapshot=snapshot,
        pages=_page_infos(snapshot),
        pcb_doc=_select_pcb(snapshot.documents),
        project_name=path.stem,
        editor_version=_first_editor_version(snapshot.documents),
        project_id=project_id_for_path(path),
        warnings=[],
        layout_contacts=layout_contacts,
    )
    return board, graph


def folder_members(path: Path, board: dict[str, Any]) -> tuple[MinedComponent, ...]:
    """分文件工程也按归档的图板身份合并器件，拒绝两次读取间的漂移。"""
    snapshot = folder_snapshot(path)
    if snapshot.archive_sha256 != board["archive_sha256"]:
        raise ValueError("读取电路完整性证据时本地工程已改变")
    components, warnings = _collect_schematic_data(snapshot)
    return tuple(
        _merge_components(
            board=board,
            schematic_components=components,
            device_meta=_device_meta(snapshot.documents),
            snapshot=snapshot,
            warnings=warnings,
        )
    )


def layout_silk_points(
    path: Path, footprints: set[str], baseline: str
) -> dict[str, list[tuple[float, float]]]:
    """按布局板的同一归档身份展开指定封装丝印。"""
    from eda_agent.safe_executor.historical_source import read_footprint_silk_points

    return read_footprint_silk_points(path, footprints, baseline)


def read_layout_primitives(
    path: Path,
) -> tuple[dict[str, Any], Iterator[tuple[str, dict[str, Any], bool]]]:
    """返回同一快照的布局与原始图元流，第三项标明图元是否属于实际使用的封装。"""
    return layout_primitives(BoardRead(path))


def layout_primitives(
    source: BoardRead,
) -> tuple[dict[str, Any], Iterator[tuple[str, dict[str, Any], bool]]]:
    snap = source.snapshot
    board: dict[str, Any] = dict(
        source.board, outline_verified=verified_outline(snap, source.board)
    )
    host = next(d for d in snap.documents if d.uuid == board["pcb_doc_uuid"] and d.kind == "PCB")
    footprints = {c["fp_uuid"] for c in board["components"]}
    records = (
        (
            item.kind,
            dict(item.data, _record_id=item.local_id)
            if doc is host and item.kind in {"LAYER", "LAYER_PHYS", "POURED", "LAYER_FILL"}
            else dict(item.data, _fp_id=doc.uuid, _record_id=item.local_id)
            if doc is not host and item.kind in {"FILL", "PAD"}
            else dict(item.data),
            doc is not host,
        )
        for doc in snap.documents
        if doc is host or (doc.kind == "FOOTPRINT" and doc.uuid in footprints)
        for item in doc.records
    )
    return board, records


def parse_layout_board(path: Path) -> dict[str, Any]:
    """布局硬约束检查不使用宽容解析生成的残缺几何。"""
    from eda_agent.pcb_organizer.generic_board import _orient_bottom

    if path.suffix.lower() == ".eprj3":
        board = folder_layout(path)[0]
    elif detect_project_candidate(path) in (
        ProjectFormat.EPRO2_ARCHIVE,
        ProjectFormat.EPRO2_BACKUP_ZIP,
    ):
        board = read_layout_board(path)
    else:
        raise ValueError("布局检查需要只读 .epro2 归档、完整 .eprj3 或含工程的备份 .zip")
    for part in board["components"]:
        if part["layer"] == 2:
            _orient_bottom(part)
    return board


def parse_project_path(
    path: Path,
    *,
    format_hint: ProjectFormat | None = None,
    max_bytes: int = MAX_ARCHIVE_BYTES,
    layout_contacts: bool = False,
) -> MinedProject:
    """按已识别格式解析工程路径。解析失败由调用方记录，不在此吞掉。"""
    detected = format_hint or detect_project_candidate(path)
    if detected is None:
        raise ValueError("未识别的工程格式")
    if detected in (ProjectFormat.EPRO2_ARCHIVE, ProjectFormat.EPRO2_BACKUP_ZIP):
        payload = path.read_bytes()
        parsed = parse_epro2_payload(
            payload,
            path=str(path),
            modified_ns=path.stat().st_mtime_ns,
            max_bytes=max_bytes,
            layout_contacts=layout_contacts,
        )
        return _with_format(parsed, detected)
    if detected == ProjectFormat.EPRJ3_FOLDER:
        return parse_eprj3_folder(path)
    if detected == ProjectFormat.EPRJ2_SQLITE:
        return parse_eprj2_sqlite(path)
    raise ValueError(f"暂不支持的工程格式：{detected.value}")


def _with_format(project: MinedProject, fmt: ProjectFormat) -> MinedProject:
    return replace(project, format=fmt)


def project_index_from_mined(project: MinedProject) -> ProjectIndex:
    """把内存解析结果转为可持久化的扫描索引。"""

    return ProjectIndex(
        project_id=project.project_id,
        name=project.name,
        path=project.path,
        format=project.format,
        sha256=project.sha256,
        content_sha256=project.content_sha256,
        size_bytes=project.size_bytes,
        modified_ns=project.modified_ns,
        project_uuid=project.project_uuid,
        editor_version=project.editor_version,
        schematic_count=project.schematic_count,
        pcb_count=project.pcb_count,
        footprint_count=project.footprint_count,
        component_count=project.component_count,
        net_count=project.net_count,
        design_digest=project.design_digest,
        parse_status=project.parse_status,
        errors=list(project.errors),
        warnings=list(project.warnings),
        parse_diagnostics={
            "diagnostics": asdict(project.diagnostics) if project.diagnostics else {},
            "extras": project.extras,
        },
        scanned_at=datetime.now(UTC),
    )
