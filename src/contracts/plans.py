"""三类核心业务计划（PCBOrganizePlan / CBBReusePlan / ECOPlan）、端口分类与补偿计划契约。"""

from __future__ import annotations

import math

from pydantic import Field, field_validator, model_validator

from .common import (
    BBoxMil,
    ContractModel,
    DocumentRef,
    Point2DMil,
    ProjectIdentity,
    VersionedContractModel,
)
from .enums import (
    BoardSide,
    CbbReuseMode,
    DocType,
    EcoItemExecutionMode,
    PortCategory,
    PortDirection,
)
from .modules import AmbiguousComponent
from .operations import AISuggestion, TypedOperation


class PortClassification(VersionedContractModel):
    """CBB 对外端口四类分类与命名空间规则（核心契约 3.5）。"""

    net_name: str = Field(min_length=1)
    category: PortCategory
    direction: PortDirection = PortDirection.UNKNOWN
    connected_internal_pins: list[str] = Field(default_factory=list)
    connected_external_components: list[str] = Field(default_factory=list)
    explicit_wire_net_required: bool = True
    namespace_template: str | None = None
    target_domain_mapping: str | None = None
    allow_auto_merge: bool = False
    user_confirmed: bool = False
    notes: str = ""

    @model_validator(mode="after")
    def _enforce_auto_merge_policy(self) -> PortClassification:
        if self.category in (
            PortCategory.ISOLATED_DOMAIN,
            PortCategory.INSTANCE_PORT,
            PortCategory.USER_SPECIFIED,
        ):
            if self.allow_auto_merge:
                raise ValueError(
                    f"端口 {self.net_name} 属于 {self.category}，强制要求 allow_auto_merge=False"
                )
        if self.category == PortCategory.GLOBAL_POWER and self.allow_auto_merge:
            if not self.user_confirmed or not self.target_domain_mapping:
                raise ValueError(
                    f"GLOBAL_POWER 端口 {self.net_name} 开启跨实例合并时必须已人工确认并指定 target_domain_mapping"
                )
        return self


class PcbZoneSpec(ContractModel):
    """PCB 模块分区包围盒规格。"""

    zone_id: str = Field(min_length=1)
    module_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    bbox_mil: BBoxMil
    component_ids: list[str] = Field(default_factory=list)


class ComponentMoveSpec(ContractModel):
    """单器件 PCB 分区移动目标规格（原点绝对 mil，默认保持原板面与旋转角度）。"""

    component_unique_id: str = Field(min_length=1)
    designator: str = Field(min_length=1)
    before_x_mil: float
    before_y_mil: float
    before_side: BoardSide
    before_angle_deg: float
    target_x_mil: float
    target_y_mil: float
    target_side: BoardSide
    target_angle_deg: float
    estimated_bbox_mil: BBoxMil | None = None

    @field_validator(
        "before_x_mil",
        "before_y_mil",
        "before_angle_deg",
        "target_x_mil",
        "target_y_mil",
        "target_angle_deg",
    )
    @classmethod
    def _validate_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("坐标与角度必须为有限浮点数")
        return value


class PCBOrganizePlan(VersionedContractModel):
    """PCB 分区整理计划（核心契约 3.7）。"""

    plan_id: str = Field(min_length=1)
    plan_hash: str = Field(min_length=1)
    project: ProjectIdentity
    target_pcb_doc: DocumentRef
    source_graph_digest: str = Field(min_length=1)
    source_partition_digest: str = Field(min_length=1)
    zones: list[PcbZoneSpec] = Field(default_factory=list)
    placements: list[ComponentMoveSpec] = Field(default_factory=list)
    untouched_component_ids: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    operations: list[TypedOperation] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_host_and_protection(self) -> PCBOrganizePlan:
        if self.target_pcb_doc.project_uuid != self.project.project_uuid:
            raise ValueError("target_pcb_doc 所属工程与 project 不一致")
        if self.target_pcb_doc.doc_type != DocType.HOST_PCB:
            raise ValueError("PCBOrganizePlan 的目标文档必须为 HOST_PCB，严禁指向 CBB 定义板")
        untouched = set(self.untouched_component_ids)
        moved = {item.component_unique_id for item in self.placements}
        overlap = untouched & moved
        if overlap:
            raise ValueError(f"移动计划触碰了保护集 untouched_component_ids: {sorted(overlap)}")
        return self


class CbbAssetRef(ContractModel):
    """已有 CBB 资产可核实引用。"""

    asset_id: str = Field(min_length=1)
    asset_name: str = Field(min_length=1)
    source_kind: str = Field(min_length=1)
    content_sha256: str = Field(min_length=1)
    library_name: str | None = None


class PersonalLibWriteSpec(ContractModel):
    """个人库落库声明（须独立二次授权并披露影响）。"""

    account_label: str = Field(min_length=1)
    library_name: str = Field(min_length=1)
    asset_name: str = Field(min_length=1)
    asset_digest: str = Field(min_length=1)
    impact_disclosure: str = Field(min_length=1)


class CbbManifestSpec(ContractModel):
    """cbb_engine 输出的声明式归档裁切与边界网名改写规范（交由 eda_adapter 加工）。"""

    manifest_id: str = Field(min_length=1)
    source_module_id: str = Field(min_length=1)
    included_component_ids: list[str] = Field(min_length=1)
    included_wire_branch_keys: list[str] = Field(default_factory=list)
    explicit_boundary_wire_nets: dict[str, str] = Field(default_factory=dict)
    relative_layout_anchor_mil: Point2DMil | None = None
    preserve_local_routing_nets: list[str] = Field(default_factory=list)


class CbbInstanceSpec(ContractModel):
    """CBB 多实例放置与命名空间隔离规格。"""

    instance_id: str = Field(min_length=1)
    namespace: str = Field(min_length=1)
    target_schematic_doc_uuid: str = Field(min_length=1)
    origin_offset_mil: Point2DMil
    rotation_deg: float = 0.0
    port_net_mappings: dict[str, str] = Field(default_factory=dict)

    @field_validator("rotation_deg")
    @classmethod
    def _validate_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("实例旋转角度必须为有限浮点数")
        return value


class CBBReusePlan(VersionedContractModel):
    """历史模块提取与原生 CBB 复用计划（核心契约 3.8），强制校验三模式条件必填。"""

    plan_id: str = Field(min_length=1)
    plan_hash: str = Field(min_length=1)
    mode: CbbReuseMode
    source_project: ProjectIdentity | None = None
    source_module_id: str | None = None
    source_partition_digest: str | None = None
    existing_cbb_asset_ref: CbbAssetRef | None = None
    target_project: ProjectIdentity | None = None
    target_schematic_doc: DocumentRef | None = None
    target_pcb_doc: DocumentRef | None = None
    personal_lib_write_spec: PersonalLibWriteSpec | None = None
    extracted_component_ids: list[str] = Field(default_factory=list)
    ports: list[PortClassification]
    cbb_manifest_spec: CbbManifestSpec | None = None
    instances: list[CbbInstanceSpec] = Field(default_factory=list)
    restore_pcb_layout: bool = True
    restore_local_routing: bool = False
    local_routing_whitelist_nets: list[str] = Field(default_factory=list)
    safety_checks: list[str] = Field(default_factory=list)
    operations: list[TypedOperation] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_three_modes(self) -> CBBReusePlan:
        need_source = self.mode in (CbbReuseMode.EXTRACT_ONLY, CbbReuseMode.EXTRACT_AND_REUSE)
        need_target = self.mode in (
            CbbReuseMode.INSTANTIATE_EXISTING,
            CbbReuseMode.EXTRACT_AND_REUSE,
        )

        if need_source:
            if (
                self.source_project is None
                or not self.source_module_id
                or not self.source_partition_digest
                or not self.extracted_component_ids
                or self.cbb_manifest_spec is None
            ):
                raise ValueError(
                    f"模式 {self.mode} 必须提供 source_project、source_module_id、"
                    "source_partition_digest、非空 extracted_component_ids 与 cbb_manifest_spec"
                )

        if self.mode == CbbReuseMode.INSTANTIATE_EXISTING and self.existing_cbb_asset_ref is None:
            raise ValueError("INSTANTIATE_EXISTING 模式必须提供可核实的 existing_cbb_asset_ref")

        if need_target:
            if (
                self.target_project is None
                or self.target_schematic_doc is None
                or self.target_pcb_doc is None
                or len(self.instances) < 1
            ):
                raise ValueError(
                    f"模式 {self.mode} 必须提供 target_project、target_schematic_doc、"
                    "target_pcb_doc 及至少 1 个 instances"
                )

        if self.target_pcb_doc is not None:
            if self.target_pcb_doc.doc_type != DocType.HOST_PCB:
                raise ValueError("target_pcb_doc 必须为 HOST_PCB，严禁指向 CBB 定义板")
            if (
                self.target_project is not None
                and self.target_pcb_doc.project_uuid != self.target_project.project_uuid
            ):
                raise ValueError("target_pcb_doc 所属工程与 target_project 不一致")

        if self.target_schematic_doc is not None:
            if self.target_schematic_doc.doc_type != DocType.SCHEMATIC_PAGE:
                raise ValueError("target_schematic_doc 必须为 SCHEMATIC_PAGE")
            if (
                self.target_project is not None
                and self.target_schematic_doc.project_uuid != self.target_project.project_uuid
            ):
                raise ValueError("target_schematic_doc 所属工程与 target_project 不一致")

        # 多实例命名空间必须唯一。
        namespaces = [inst.namespace for inst in self.instances]
        if len(set(namespaces)) != len(namespaces):
            raise ValueError("CBB 多实例 namespace 存在重复")

        # 受限走线恢复默认关闭，开启时必须指定白名单网络。
        if self.restore_local_routing and not self.local_routing_whitelist_nets:
            raise ValueError(
                "开启 restore_local_routing 时必须显式提供 local_routing_whitelist_nets"
            )

        return self


class EcoChangeItem(ContractModel):
    """经确定性校验的 ECO 变更项。"""

    change_id: str = Field(min_length=1)
    action: str = Field(min_length=1)
    target_ids: list[str] = Field(default_factory=list)
    execution_mode: EcoItemExecutionMode = EcoItemExecutionMode.ANALYSIS_ONLY
    operation_ids: list[str] = Field(default_factory=list)
    rationale: str = ""

    @model_validator(mode="after")
    def _validate_analysis_only(self) -> EcoChangeItem:
        if self.execution_mode == EcoItemExecutionMode.ANALYSIS_ONLY and self.operation_ids:
            raise ValueError(
                f"变更项 {self.change_id} 为 ANALYSIS_ONLY，禁止绑定可执行 operation_ids"
            )
        return self


class EcoImpactReport(ContractModel):
    """ECO 确定性影响范围分析报告。"""

    direct_component_ids: list[str] = Field(default_factory=list)
    removed_component_ids: list[str] = Field(default_factory=list)
    protected_component_ids: list[str] = Field(default_factory=list)
    protected_shared_resources: list[str] = Field(default_factory=list)
    internal_nets: list[str] = Field(default_factory=list)
    cascaded_boundary_nets: list[str] = Field(default_factory=list)
    dangling_pin_keys: list[str] = Field(default_factory=list)


class ECOPlan(VersionedContractModel):
    """AI 辅助工程改版计划（核心契约 3.9）。"""

    plan_id: str = Field(min_length=1)
    plan_hash: str = Field(min_length=1)
    project: ProjectIdentity
    source_graph_digest: str = Field(min_length=1)
    source_partition_digest: str = Field(min_length=1)
    user_intent: str = Field(min_length=1)
    intent_suggestions: list[AISuggestion] = Field(default_factory=list)
    change_items: list[EcoChangeItem] = Field(default_factory=list)
    impact_analysis: EcoImpactReport
    preserved_constraints: list[str] = Field(default_factory=list)
    blocking_ambiguities: list[AmbiguousComponent] = Field(default_factory=list)
    operations: list[TypedOperation] = Field(default_factory=list)


class CompensationPlan(VersionedContractModel):
    """独立补偿计划（配套顶层，须经独立人工二次审批，严禁递归补偿）。"""

    compensation_plan_id: str = Field(min_length=1)
    plan_hash: str = Field(min_length=1)
    origin_receipt_id: str = Field(min_length=1)
    copy_project_uuid: str = Field(min_length=1)
    current_doc_versions: dict[str, str] = Field(min_length=1)
    reverse_operations: list[TypedOperation] = Field(min_length=1)
    protected_targets: list[str] = Field(default_factory=list)


ExecutionPlan = PCBOrganizePlan | CBBReusePlan | ECOPlan
