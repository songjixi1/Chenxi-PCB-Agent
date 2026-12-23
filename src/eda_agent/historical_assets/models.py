"""历史硬件资产智能 MVP 的强类型数据模型。

本模块不修改既有 `contracts/` 冻结契约：复用的公共字段（EvidenceItem、PortDirection 等）
直接从 contracts 导入，新增的历史挖掘与设计规划模型独立维护并带 schema_version。
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import Field, model_validator

from contracts import (
    AmbiguousComponent,
    ContractModel,
    EvidenceItem,
    PortDirection,
    VersionedContractModel,
)

SCHEMA_VERSION = "1.0.0"
EXTRACTOR_NAME = "historical_asset_miner"
EXTRACTOR_VERSION = "0.2.0"


def utc_now() -> datetime:
    """统一返回带时区的 UTC 时间。"""
    return datetime.now(UTC)


class ProjectFormat(StrEnum):
    """可发现且可区分的历史工程载体格式。"""

    EPRO2_ARCHIVE = "epro2_archive"
    EPRO2_BACKUP_ZIP = "epro2_backup_zip"
    EPRJ3_FOLDER = "eprj3_folder"
    EPRJ2_SQLITE = "eprj2_sqlite"
    EPROJ_LEGACY = "eproj_legacy"
    UNKNOWN = "unknown"


class ProjectParseStatus(StrEnum):
    """工程解析状态；失败与不支持均显式留痕，不吞掉问题。"""

    OK = "OK"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"
    UNSUPPORTED = "UNSUPPORTED"
    DUPLICATE = "DUPLICATE"


class AssetCategory(StrEnum):
    """电路资产功能类别。"""

    MCU = "mcu"
    POWER = "power"
    MOTOR_DRIVER = "motor_driver"
    COMMUNICATION = "communication"
    SIGNAL_ACQUISITION = "signal_acquisition"
    PROTECTION = "protection"
    ANALOG = "analog"
    LOGIC = "logic"
    INTERFACE = "interface"
    OTHER = "other"
    UNKNOWN = "unknown"


class QualityLevel(StrEnum):
    """资产质量等级（历史资产默认不高于结构解析等级）。"""

    UNVERIFIED = "UNVERIFIED"
    PARSED = "PARSED"
    REVIEWED = "REVIEWED"
    ELECTRICALLY_VERIFIED = "ELECTRICALLY_VERIFIED"
    BOARD_TESTED = "BOARD_TESTED"


class ValidationStatus(StrEnum):
    """确定性校验状态；未获得证据时严禁宣称已电气验证。"""

    UNVERIFIED = "UNVERIFIED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    REVIEWED = "REVIEWED"
    ELECTRICALLY_VERIFIED = "ELECTRICALLY_VERIFIED"
    BOARD_TESTED = "BOARD_TESTED"


class AssetPortCategory(StrEnum):
    """资产外部端口类别。"""

    POWER = "power"
    GROUND = "ground"
    SIGNAL = "signal"
    BUS = "bus"
    CLOCK = "clock"
    RESET = "reset"
    ANALOG = "analog"
    CONTROL = "control"
    UNKNOWN = "unknown"


class CompatibilityVerdict(StrEnum):
    """兼容性四态；缺证不得自动判 COMPATIBLE。"""

    COMPATIBLE = "COMPATIBLE"
    INCOMPATIBLE = "INCOMPATIBLE"
    UNKNOWN = "UNKNOWN"
    NEEDS_REVIEW = "NEEDS_REVIEW"


class CheckSource(StrEnum):
    """裁决来源：LLM 只可提供建议，关键门禁由确定性规则给出。"""

    DETERMINISTIC = "DETERMINISTIC"
    AI_SUGGESTION = "AI_SUGGESTION"
    HUMAN = "HUMAN"


class PlanStatus(StrEnum):
    """设计计划状态；在人工确认前不得直接写入 EDA 工程。"""

    DRAFT = "DRAFT"
    AWAITING_USER_CONFIRMATION = "AWAITING_USER_CONFIRMATION"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class MappingStatus(StrEnum):
    """接口映射状态。"""

    PROPOSED = "PROPOSED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    CONFLICT = "CONFLICT"


class ReuseStatus(StrEnum):
    """复用能力状态，诚实区分已存在能力与未实现能力。"""

    AVAILABLE = "AVAILABLE"
    REQUIRES_VERIFICATION = "REQUIRES_VERIFICATION"
    REQUIRES_USER_CONFIRMATION = "REQUIRES_USER_CONFIRMATION"
    NOT_IMPLEMENTED = "NOT_IMPLEMENTED"


class ProjectIndex(VersionedContractModel):
    """单个历史工程的身份、格式、统计与解析状态。"""

    project_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    path: str = Field(min_length=1)
    format: ProjectFormat
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=0)
    modified_ns: int = Field(ge=0)
    project_uuid: str | None = None
    editor_version: str | None = None
    schematic_count: int = Field(default=0, ge=0)
    pcb_count: int = Field(default=0, ge=0)
    footprint_count: int = Field(default=0, ge=0)
    component_count: int = Field(default=0, ge=0)
    net_count: int = Field(default=0, ge=0)
    design_digest: str | None = None
    parse_status: ProjectParseStatus
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    parse_diagnostics: dict[str, Any] = Field(default_factory=dict)
    duplicate_of: str | None = None
    duplicate_kind: str | None = None
    scanned_at: datetime = Field(default_factory=utc_now)
    cached: bool = False


class ScanReport(VersionedContractModel):
    """历史工程扫描报告（增量缓存与失败记录均保留）。"""

    started_at: datetime
    finished_at: datetime
    duration_ms: int = Field(ge=0)
    roots: list[str] = Field(default_factory=list)
    excluded_dirs: list[str] = Field(default_factory=list)
    discovered: list[ProjectIndex] = Field(default_factory=list)
    total: int = Field(ge=0)
    parsed: int = Field(ge=0)
    partial: int = Field(ge=0)
    failed: int = Field(ge=0)
    unsupported: int = Field(ge=0)
    cached: int = Field(ge=0)
    duplicates: int = Field(ge=0)
    warnings: list[str] = Field(default_factory=list)


class AssetComponent(ContractModel):
    """资产成员器件的可追溯快照。"""

    unique_id: str = Field(min_length=1)
    designator: str = Field(min_length=1)
    value: str | None = None
    mpn: str | None = None
    part_name: str | None = None
    device_uuid: str | None = None
    footprint_uuid: str | None = None
    role: str = "member"
    pad_count: int = Field(default=0, ge=0)
    pin_names: list[str] = Field(default_factory=list)
    device_tags: list[str] = Field(default_factory=list)
    attributes: dict[str, str] = Field(default_factory=dict)
    schematic_doc_uuids: list[str] = Field(default_factory=list)
    schematic_primitive_ids: list[str] = Field(default_factory=list)
    pcb_primitive_id: str | None = None


class PortPinMapping(ContractModel):
    """端口网络到物理器件引脚的可追溯映射。"""

    unique_id: str = Field(min_length=1)
    designator: str = Field(min_length=1)
    pin_number: str | None = None
    pin_name: str | None = None
    pin_type: str | None = None


class AssetPort(ContractModel):
    """资产对外端口（电源、地、信号、总线、控制等）。"""

    net_name: str = Field(min_length=1)
    category: AssetPortCategory
    direction: PortDirection = PortDirection.UNKNOWN
    protocol: str | None = None
    functions: list[str] = Field(default_factory=list)
    connected_internal_pins: int = Field(default=0, ge=0)
    connected_external_components: int = Field(default=0, ge=0)
    is_shared_power: bool = False
    direction_basis: str = "拓扑与引脚证据"
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    notes: list[str] = Field(default_factory=list)
    pin_mapping: list[PortPinMapping] = Field(default_factory=list)


class ComponentInstanceRef(ContractModel):
    """原理图实例定位引用。"""

    unique_id: str = Field(min_length=1)
    doc_uuid: str = Field(min_length=1)
    primitive_id: str = Field(min_length=1)


class SchematicAssetReference(ContractModel):
    """Schematic Asset 的来源引用。"""

    project_id: str = Field(min_length=1)
    schematic_doc_uuids: list[str] = Field(default_factory=list)
    page_doc_uuids: list[str] = Field(default_factory=list)
    page_names: list[str] = Field(default_factory=list)
    instances: list[ComponentInstanceRef] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class PlacementRecord(ContractModel):
    """PCB 布局资产的单个器件相对位姿。"""

    unique_id: str = Field(min_length=1)
    designator: str = Field(min_length=1)
    x_mil: float
    y_mil: float
    relative_x_mil: float
    relative_y_mil: float
    angle_deg: float
    side: str = Field(min_length=1)
    footprint_uuid: str | None = None
    locked: bool | None = None


class PcbAssetReference(ContractModel):
    """Placement Asset 的来源引用与相对布局。"""

    project_id: str = Field(min_length=1)
    host_pcb_doc_uuid: str | None = None
    board_uuid: str | None = None
    archive_sha256: str | None = None
    anchor_uid: str | None = None
    placements: list[PlacementRecord] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class ReuseCapability(ContractModel):
    """三类复用层次能力声明；不得把未实现能力包装成已支持。"""

    schematic: bool = True
    placement: bool = True
    routed: bool = False
    schematic_status: ReuseStatus = ReuseStatus.REQUIRES_VERIFICATION
    placement_status: ReuseStatus = ReuseStatus.REQUIRES_VERIFICATION
    routed_status: ReuseStatus = ReuseStatus.NOT_IMPLEMENTED
    notes: list[str] = Field(default_factory=list)


class OwnershipBinding(ContractModel):
    """只读快照与归属历史的精确版本。不能用作 EDA 写许可。"""

    project_id: str = Field(min_length=1)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    board_uuid: str = Field(min_length=1)
    pcb_doc_uuid: str = Field(min_length=1)
    graph_digest: str = Field(min_length=1)
    base_partition_digest: str = Field(min_length=1)
    partition_digest: str = Field(min_length=1)
    revision: int = Field(ge=0, strict=True)
    head_digest: str = Field(min_length=1)


class AssetProvenance(ContractModel):
    """资产溯源与解析过程审计信息。"""

    ownership: OwnershipBinding | None = None
    extractor: str = EXTRACTOR_NAME
    extractor_version: str = EXTRACTOR_VERSION
    parser: str = "historical_archive_v1"
    source_format: ProjectFormat
    source_project_id: str = Field(min_length=1)
    source_project_name: str = Field(min_length=1)
    source_path: str = Field(min_length=1)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    design_digest: str | None = None
    discovered_at: datetime = Field(default_factory=utc_now)
    discovery_method: str = "deterministic_topology_plus_device_metadata"
    parse_warnings: list[str] = Field(default_factory=list)


class ReviewRecord(ContractModel):
    """人工审核留痕；禁止 AI/Agent 标识代替工程师。"""

    reviewer: str = Field(min_length=1)
    reviewed_at: datetime = Field(default_factory=utc_now)
    decision: str = Field(min_length=1)
    note: str = ""
    previous_quality: QualityLevel | None = None
    new_quality: QualityLevel | None = None
    evidence: list[str] = Field(default_factory=list)


class CircuitAsset(VersionedContractModel):
    """可持久化、可检索、可追溯的历史电路资产。"""

    asset_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    category: AssetCategory
    subcategory: str | None = None
    source_project: str = Field(min_length=1)
    source_project_name: str = Field(min_length=1)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_design_digest: str | None = None
    member_uids: list[str] = Field(default_factory=list)
    components: list[AssetComponent] = Field(default_factory=list)
    internal_nets: list[str] = Field(default_factory=list)
    external_ports: list[AssetPort] = Field(default_factory=list)
    schematic_reference: SchematicAssetReference
    pcb_reference: PcbAssetReference
    confidence: float = Field(ge=0.0, le=1.0)
    validation_status: ValidationStatus = ValidationStatus.UNVERIFIED
    quality_level: QualityLevel = QualityLevel.UNVERIFIED
    known_issues: list[str] = Field(default_factory=list)
    evidence: list[EvidenceItem] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    electrical_params: dict[str, Any] = Field(default_factory=dict)
    reuse: ReuseCapability = Field(default_factory=ReuseCapability)
    provenance: AssetProvenance
    revision: int = Field(default=1, ge=1)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    content_digest: str = "pending"
    duplicate_suggestions: list[str] = Field(default_factory=list)
    review_history: list[ReviewRecord] = Field(default_factory=list)
    notes: str | None = None

    @model_validator(mode="after")
    def _validate_members(self) -> CircuitAsset:
        if len(set(self.member_uids)) != len(self.member_uids):
            raise ValueError("资产 member_uids 不得重复")
        if self.member_uids and {c.unique_id for c in self.components} != set(self.member_uids):
            raise ValueError("资产 components 必须与 member_uids 一一对应")
        return self


class AssetManifestEntry(ContractModel):
    """资产库清单条目。"""

    asset_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    category: AssetCategory
    source_project: str = Field(min_length=1)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    content_digest: str = Field(min_length=1)
    revision: int = Field(ge=1)
    quality_level: QualityLevel
    validation_status: ValidationStatus
    updated_at: datetime


class AssetManifest(VersionedContractModel):
    """资产库总清单（轻量 JSON 索引）。"""

    manifest_version: int = Field(default=1, ge=1)
    generated_at: datetime = Field(default_factory=utc_now)
    asset_count: int = Field(ge=0)
    assets: list[AssetManifestEntry] = Field(default_factory=list)


class DiscoverySummary(ContractModel):
    """模块发现统计摘要。"""

    categories: dict[str, int] = Field(default_factory=dict)
    candidate_count: int = Field(default=0, ge=0)
    asset_count: int = Field(default=0, ge=0)
    needs_review_count: int = Field(default=0, ge=0)
    ambiguous_components: list[str] = Field(default_factory=list)
    # 显示摘要不承担机器解析。即使没有候选资产，也能按原始分区追溯待裁定项。
    ambiguity_evidence: list[AmbiguousComponent] = Field(default_factory=list)
    resolved_ambiguity_history: list[AmbiguousComponent] = Field(default_factory=list)
    ownership: OwnershipBinding | None = None
    graph_digest: str | None = None
    partition_digest: str | None = None
    unassigned_components: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class MiningReport(VersionedContractModel):
    """单工程模块发现审计报告（不替代资产本身）。"""

    project_id: str = Field(min_length=1)
    project_name: str = Field(min_length=1)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    design_digest: str | None = None
    mined_at: datetime = Field(default_factory=utc_now)
    summary: DiscoverySummary
    assets: list[CircuitAsset] = Field(default_factory=list)
    module_candidates: list[ModuleCandidateSummary] = Field(default_factory=list)


class RequirementItem(ContractModel):
    """结构化功能需求条目。"""

    category: AssetCategory
    quantity: int = Field(default=1, ge=1)
    description: str = Field(min_length=1)
    required: bool = True
    key_params: dict[str, str] = Field(default_factory=dict)
    source_span: tuple[int, int] | None = None
    confidence: float = Field(default=0.7, ge=0.0, le=1.0)


class ControllerRequirement(ContractModel):
    """主控需求。"""

    family: str | None = None
    part: str | None = None
    manufacturer: str | None = None
    required_features: list[str] = Field(default_factory=list)
    source: str = "deterministic"
    confidence: float = Field(default=0.6, ge=0.0, le=1.0)


class DesignRequirement(VersionedContractModel):
    """由自然语言需求解析出的结构化设计输入。"""

    raw_text: str = Field(min_length=1)
    target_board_name: str | None = None
    main_controller: ControllerRequirement | None = None
    requirements: list[RequirementItem] = Field(default_factory=list)
    power_requirements: list[str] = Field(default_factory=list)
    electrical_params: dict[str, str] = Field(default_factory=dict)
    mechanical_constraints: list[str] = Field(default_factory=list)
    special_requirements: list[str] = Field(default_factory=list)
    unknowns: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    parser: str = "deterministic"
    parser_notes: list[str] = Field(default_factory=list)
    confidence: float = Field(default=0.6, ge=0.0, le=1.0)


class CompatibilityCheck(ContractModel):
    """单条兼容性裁决。"""

    check_id: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    requirement: str = Field(min_length=1)
    asset_id: str | None = None
    verdict: CompatibilityVerdict
    detail: str = Field(min_length=1)
    rule_id: str = Field(min_length=1)
    source: CheckSource = CheckSource.DETERMINISTIC
    evidence: list[EvidenceItem] = Field(default_factory=list)
    blocking: bool = False


class CompatibilityReport(VersionedContractModel):
    """单个资产对需求的确定性兼容性报告。"""

    report_id: str = Field(min_length=1)
    asset_id: str = Field(min_length=1)
    overall_verdict: CompatibilityVerdict
    checks: list[CompatibilityCheck] = Field(default_factory=list)
    summary: str = Field(min_length=1)
    generated_at: datetime = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def _validate_overall(self) -> CompatibilityReport:
        verdicts = {c.verdict for c in self.checks}
        if CompatibilityVerdict.INCOMPATIBLE in verdicts and self.overall_verdict == (
            CompatibilityVerdict.COMPATIBLE
        ):
            raise ValueError("存在 INCOMPATIBLE 检查时不得给出 COMPATIBLE 总体裁决")
        if CompatibilityVerdict.UNKNOWN in verdicts and self.overall_verdict == (
            CompatibilityVerdict.COMPATIBLE
        ):
            raise ValueError("存在 UNKNOWN 检查时不得给出 COMPATIBLE 总体裁决")
        return self


class AssetMatch(ContractModel):
    """检索到的候选资产及适用性理由。"""

    asset_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    category: AssetCategory
    score: float = Field(ge=0.0)
    quality_level: QualityLevel
    matched_terms: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    caveats: list[str] = Field(default_factory=list)


class ComparisonRow(ContractModel):
    """需求—候选资产比较表的一行。"""

    requirement: str = Field(min_length=1)
    category: AssetCategory
    asset_id: str | None = None
    asset_name: str | None = None
    applicability: CompatibilityVerdict = CompatibilityVerdict.UNKNOWN
    score: float | None = None
    notes: list[str] = Field(default_factory=list)


class AssetSelection(ContractModel):
    """DesignPlan 中选用的资产与作用。"""

    asset_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    category: AssetCategory
    quantity: int = Field(default=1, ge=1)
    role: str = "functional"
    reasons: list[str] = Field(default_factory=list)
    alternatives: list[str] = Field(default_factory=list)
    source_project: str = Field(min_length=1)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    quality_level: QualityLevel
    compatibility_verdict: CompatibilityVerdict = CompatibilityVerdict.NEEDS_REVIEW
    existing_capabilities: list[str] = Field(default_factory=list)
    required_modifications: list[str] = Field(default_factory=list)
    reuse_plan_id: str | None = None


class InterfaceMapping(ContractModel):
    """资产端口到目标设计的接口映射建议（用户确认前仅为 PROPOSED）。"""

    asset_id: str = Field(min_length=1)
    port_name: str = Field(min_length=1)
    target_net_name: str = Field(min_length=1)
    direction: PortDirection = PortDirection.UNKNOWN
    status: MappingStatus = MappingStatus.NEEDS_REVIEW
    notes: list[str] = Field(default_factory=list)


class Relation(ContractModel):
    """模块之间的电源或信号关系。"""

    kind: str = Field(min_length=1)
    from_asset: str | None = None
    from_port: str | None = None
    to_asset: str | None = None
    to_port: str | None = None
    target: str | None = None
    description: str = Field(min_length=1)
    status: str = Field(default="NEEDS_REVIEW")


class ModificationItem(ContractModel):
    """必须修改或需要进一步审查的事项。"""

    target: str = Field(min_length=1)
    description: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    action: str = "MODIFY"
    severity: str = "MEDIUM"
    status: str = "REQUIRED"


class DesignGap(ContractModel):
    """历史资产无法满足、需要重新设计或新增资产的部分。"""

    category: AssetCategory
    quantity_needed: int = Field(default=1, ge=1)
    description: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    suggested_action: str = "REDESIGN"
    source: str = "deterministic_gap_check"


class FunctionNode(ContractModel):
    """目标电路功能树节点。"""

    name: str = Field(min_length=1)
    category: AssetCategory
    quantity: int = Field(default=1, ge=1)
    required: bool = True
    status: str = Field(default="UNKNOWN")
    covered_by_asset_ids: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    children: list[FunctionNode] = Field(default_factory=list)


class NotImplementedItem(ContractModel):
    """明确未实现的能力及所需接口，禁止伪造进行过验证的交付。"""

    item: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    required_interface: str = Field(min_length=1)
    status: str = "NOT_IMPLEMENTED"


class LLMTokenUsage(ContractModel):
    """单次 LLM 调用的 Token、缓存、费用与调用次数计量。

    未获 API 报告或未配置价格时保持 ``None``，不得用 0 冒充已知值。
    """

    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    cached_input_tokens: int | None = Field(default=None, ge=0)
    reasoning_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)
    call_count: int = Field(default=1, ge=0)
    cost_usd: float | None = Field(default=None, ge=0)
    cost_basis: str = Field(default="UNKNOWN")


class LLMAuditRecord(ContractModel):
    """LLM 输入、输出与确定性裁决边界的审计记录。"""

    audit_id: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    purpose: str = Field(min_length=1)
    prompt: str = ""
    raw_response: str = ""
    parsed: dict[str, Any] = Field(default_factory=dict)
    accepted: bool = False
    fallback: bool = False
    notes: list[str] = Field(default_factory=list)
    usage: LLMTokenUsage | None = None
    latency_ms: int | None = Field(default=None, ge=0)
    created_at: datetime = Field(default_factory=utc_now)


class ModuleReusePlan(VersionedContractModel):
    """面向人工确认的模块复用计划（不自动写入 EDA）。"""

    reuse_plan_id: str = Field(min_length=1)
    asset_id: str = Field(min_length=1)
    source_project_path: str = Field(min_length=1)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    member_designators: list[str] = Field(default_factory=list)
    anchor_designator: str | None = None
    status: ReuseStatus
    schematic_status: ReuseStatus = ReuseStatus.REQUIRES_VERIFICATION
    placement_status: ReuseStatus = ReuseStatus.REQUIRES_VERIFICATION
    routed_status: ReuseStatus = ReuseStatus.NOT_IMPLEMENTED
    commands: list[str] = Field(default_factory=list)
    operations: list[dict[str, Any]] = Field(default_factory=list)
    not_implemented: list[NotImplementedItem] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class DesignPlan(VersionedContractModel):
    """AI Circuit Planner 输出的结构化设计规划闭环。"""

    plan_id: str = Field(min_length=1)
    status: PlanStatus = PlanStatus.AWAITING_USER_CONFIRMATION
    requirement: DesignRequirement
    functional_tree: list[FunctionNode] = Field(default_factory=list)
    selected_assets: list[AssetSelection] = Field(default_factory=list)
    comparisons: list[ComparisonRow] = Field(default_factory=list)
    compatibility_reports: list[CompatibilityReport] = Field(default_factory=list)
    interface_mappings: list[InterfaceMapping] = Field(default_factory=list)
    power_relations: list[Relation] = Field(default_factory=list)
    signal_relations: list[Relation] = Field(default_factory=list)
    modifications_required: list[ModificationItem] = Field(default_factory=list)
    redesign_items: list[DesignGap] = Field(default_factory=list)
    unresolved_risks: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    unknown_information: list[str] = Field(default_factory=list)
    not_implemented: list[NotImplementedItem] = Field(default_factory=list)
    reuse_plans: list[ModuleReusePlan] = Field(default_factory=list)
    llm_audit: list[LLMAuditRecord] = Field(default_factory=list)
    library_digest: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    plan_digest: str = "pending"
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_references(self) -> DesignPlan:
        selected = {s.asset_id for s in self.selected_assets}
        for report in self.compatibility_reports:
            if report.asset_id not in selected and not any(
                c.asset_id == report.asset_id for c in self.comparisons
            ):
                # 兼容性报告可以引用未选中的被拒候选，但必须能在比较表中找到。
                raise ValueError(f"兼容性报告引用了未知资产 {report.asset_id}")
        for mapping in self.interface_mappings:
            if mapping.asset_id not in selected:
                raise ValueError(f"接口映射引用了未选中的资产 {mapping.asset_id}")
        return self


class ModuleCandidateSummary(ContractModel):
    """模块候选的审计摘要（资产本体见 CircuitAsset）。"""

    candidate_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    category: AssetCategory
    member_uids: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)
    validation_status: ValidationStatus
    evidence_summary: list[str] = Field(default_factory=list)
    asset_id: str | None = None


class SearchResult(ContractModel):
    """资产检索结果。"""

    query: str = ""
    category: AssetCategory | None = None
    total: int = Field(ge=0)
    matches: list[AssetMatch] = Field(default_factory=list)


# 前向引用（MiningReport 引用随后定义的 ModuleCandidateSummary）需要显式重建。
MiningReport.model_rebuild()
FunctionNode.model_rebuild()
