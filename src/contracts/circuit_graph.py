"""统一工程图模型契约（UnifiedCircuitGraph 及子实体）。"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any

from pydantic import Field, field_validator, model_validator

from .common import (
    BBoxMil,
    ContractModel,
    DiagnosticItem,
    DocumentRef,
    EvidenceItem,
    Point2DMil,
    ProjectIdentity,
    ScopedObjectRef,
    VersionedContractModel,
)
from .enums import (
    BoardSide,
    ContactState,
    DataSource,
    DocType,
    EndpointMatchState,
    EvidenceSource,
    NetClass,
)


class ComponentEntity(ContractModel):
    """物理实体器件（已排除图框、网络端口、电源符号等非物理图元）。"""

    unique_id: str = Field(min_length=1)
    designator: str = Field(min_length=1)
    value: str | None = None
    device_uuid: str | None = None
    symbol_uuid: str | None = None
    footprint_uuid: str | None = None
    schematic_doc_uuids: list[str] = Field(default_factory=list)
    pcb_primitive_id: str | None = None
    attributes: dict[str, str] = Field(default_factory=dict)
    is_multipart: bool = False
    multipart_write_supported: bool = True
    library_verified: bool = True


class SubPartEntity(ContractModel):
    """多单元器件子单元记录（支持物理件 ↔ 子单元 1:N 映射）。"""

    sub_part_key: str = Field(min_length=1)
    component_unique_id: str = Field(min_length=1)
    doc_uuid: str = Field(min_length=1)
    primitive_id: str = Field(min_length=1)
    part_index: str = Field(min_length=1)
    pin_keys: list[str] = Field(default_factory=list)
    write_supported: bool = False


class PinEntity(ContractModel):
    """原理图引脚实体（作用域键：'{doc_uuid}::{component_uid}::{pin_id}'）。"""

    pin_key: str = Field(min_length=1)
    doc_uuid: str = Field(min_length=1)
    component_unique_id: str = Field(min_length=1)
    pin_id: str = Field(min_length=1)
    pin_number: str | None = None
    pin_name: str | None = None
    electrical_type: str | None = None
    contact_state: ContactState = ContactState.NOT_LOCATED
    archive_net: str | None = None
    live_net: str | None = None
    resolved_net: str | None = None
    net_conflict: bool = False
    geometry_conflict: bool = False
    location_mil: Point2DMil | None = None
    location_source: DataSource | None = None


class PadEntity(ContractModel):
    """PCB 焊盘实体（支持与原理图引脚 1:N 或同号焊盘表达，禁止覆盖猜配）。"""

    pad_key: str = Field(min_length=1)
    doc_uuid: str = Field(min_length=1)
    component_unique_id: str = Field(min_length=1)
    pad_id: str = Field(min_length=1)
    pad_number: str | None = None
    pcb_net: str | None = None
    matched_pin_keys: list[str] = Field(default_factory=list)
    match_state: EndpointMatchState = EndpointMatchState.MISSING_EVIDENCE


class NetEntity(ContractModel):
    """网络实体（显式区分空网、缺失、冲突与已核实连接；高扇出不得单判电源/地）。"""

    net_key: str = Field(min_length=1)
    net_name: str
    is_explicit_empty: bool = False
    net_class: NetClass = NetClass.UNKNOWN
    net_class_evidence: list[EvidenceItem] = Field(default_factory=list)
    pin_keys: list[str] = Field(default_factory=list)
    pad_keys: list[str] = Field(default_factory=list)
    has_conflict: bool = False
    has_missing_evidence: bool = False
    power_symbol_names: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_net_class_evidence(self) -> NetEntity:
        if self.net_class in (NetClass.POWER, NetClass.GROUND):
            non_fanout_sources = {
                item.source
                for item in self.net_class_evidence
                if item.source != EvidenceSource.HIGH_FANOUT
            }
            if not non_fanout_sources:
                raise ValueError(
                    "高扇出不得单独判定网络为 POWER/GROUND，必须具备引脚/属性/电源符号或网络语义证据"
                )
        return self


class LocalWireBranch(ContractModel):
    """合并同名网前的原理图局部导线分支。"""

    branch_key: str = Field(min_length=1)
    page_doc_uuid: str = Field(min_length=1)
    wire_id: str = Field(min_length=1)
    line_group_id: str = Field(min_length=1)
    connected_pin_keys: list[str] = Field(default_factory=list)
    explicit_net_name: str | None = None
    bbox_mil: BBoxMil | None = None


class PcbPlacement(ContractModel):
    """PCB 封装位姿（原点绝对坐标，单位 mil，保留角度正负号）。"""

    component_unique_id: str = Field(min_length=1)
    doc_uuid: str = Field(min_length=1)
    primitive_id: str = Field(min_length=1)
    x_mil: float
    y_mil: float
    side: BoardSide
    angle_deg: float
    locked: bool | None = None
    routed: bool | None = None
    bbox_mil: BBoxMil | None = None
    source: DataSource = DataSource.ARCHIVE

    @field_validator("x_mil", "y_mil", "angle_deg")
    @classmethod
    def _validate_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("PCB 坐标与角度必须为有限浮点数")
        return value


class PcbRoutingPrimitive(ContractModel):
    """可选的 PCB 局部走线/过孔图元（受限走线恢复时逐图元核对网络、层与几何）。"""

    primitive_id: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    net_name: str | None = None
    layer: str = Field(min_length=1)
    width_mil: float | None = Field(default=None, gt=0.0)
    points_mil: list[Point2DMil] = Field(default_factory=list)


class PcbRoutingSummary(ContractModel):
    """PCB 布线统计与板框概要。"""

    host_pcb_doc_uuid: str | None = None
    track_count: int = Field(default=0, ge=0)
    via_count: int = Field(default=0, ge=0)
    board_outline_mil: list[Point2DMil] = Field(default_factory=list)
    outline_verified: bool = False
    unrouted_ratsnest_count: int | None = Field(default=None, ge=0)


class IdentityMappingRecord(ContractModel):
    """跨文档身份映射记录（原理图实例 ↔ 物理件 unique_id ↔ PCB 图元 ↔ 库引用）。"""

    component_unique_id: str | None = None
    schematic_ref: ScopedObjectRef | None = None
    pcb_ref: ScopedObjectRef | None = None
    device_uuid: str | None = None
    footprint_uuid: str | None = None
    matched: bool = False
    issues: list[str] = Field(default_factory=list)


class SourceConflict(ContractModel):
    """多来源数据冲突记录（只留证，不静默择一）。"""

    field_group: str = Field(min_length=1)
    target: ScopedObjectRef | None = None
    archive_value: Any = None
    live_value: Any = None
    description: str = Field(min_length=1)


class DataProvenance(ContractModel):
    """图数据溯源信息。"""

    archive_sha256: str = Field(min_length=1)
    capture_scope: str = Field(min_length=1)
    field_sources: dict[str, DataSource] = Field(default_factory=dict)
    source_conflicts: list[SourceConflict] = Field(default_factory=list)


class CoverageReport(ContractModel):
    """采集覆盖率、电气一致性统计与既有差异留证。"""

    entities_total: int = Field(ge=0)
    entities_matched: int = Field(ge=0)
    identities_unresolved: int = Field(ge=0)
    pins_excluded: int = Field(default=0, ge=0)
    pads_excluded: int = Field(default=0, ge=0)
    electrical_state_counts: dict[EndpointMatchState, int] = Field(default_factory=dict)
    preexisting_issues: list[DiagnosticItem] = Field(default_factory=list)
    missing_items: list[DiagnosticItem] = Field(default_factory=list)
    warnings: list[DiagnosticItem] = Field(default_factory=list)


class UnifiedCircuitGraph(VersionedContractModel):
    """统一工程图模型（核心契约 3.1）。"""

    graph_digest: str = Field(min_length=1)
    captured_at: datetime
    project: ProjectIdentity
    documents: list[DocumentRef]
    components: dict[str, ComponentEntity] = Field(default_factory=dict)
    sub_parts: dict[str, SubPartEntity] = Field(default_factory=dict)
    pins: dict[str, PinEntity] = Field(default_factory=dict)
    pads: dict[str, PadEntity] = Field(default_factory=dict)
    nets: dict[str, NetEntity] = Field(default_factory=dict)
    local_wires: dict[str, LocalWireBranch] = Field(default_factory=dict)
    pcb_placements: dict[str, PcbPlacement] = Field(default_factory=dict)
    pcb_routing_summary: PcbRoutingSummary = Field(default_factory=PcbRoutingSummary)
    pcb_routing_primitives: list[PcbRoutingPrimitive] | None = None
    cross_doc_identity: list[IdentityMappingRecord] = Field(default_factory=list)
    provenance: DataProvenance
    coverage: CoverageReport

    @model_validator(mode="after")
    def _validate_document_scope(self) -> UnifiedCircuitGraph:
        seen_docs: dict[str, DocumentRef] = {}
        for doc in self.documents:
            if doc.project_uuid != self.project.project_uuid:
                raise ValueError(
                    f"文档 {doc.doc_uuid} 所属工程 {doc.project_uuid} 与宿主工程 "
                    f"{self.project.project_uuid} 不一致"
                )
            if doc.doc_uuid in seen_docs:
                raise ValueError(f"文档 UUID 重复: {doc.doc_uuid}")
            seen_docs[doc.doc_uuid] = doc

        primary_pcb = self.project.primary_pcb_doc_uuid
        if primary_pcb is not None:
            host_doc = seen_docs.get(primary_pcb)
            if host_doc is None:
                raise ValueError(f"primary_pcb_doc_uuid {primary_pcb} 不在 documents 列表中")
            if host_doc.doc_type != DocType.HOST_PCB:
                raise ValueError(
                    f"primary_pcb_doc_uuid {primary_pcb} 必须为 HOST_PCB，当前为 {host_doc.doc_type}"
                )
        return self
