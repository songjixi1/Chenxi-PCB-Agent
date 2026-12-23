"""跨工程电路组合规划的强类型模型。

本模块只描述组合规划、接口契约、兼容性裁决与待审批执行规格；不执行任何 EDA 写入。
真实执行仍由 SafeExecutor 的 CBB 执行器在人工审批后完成。
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import Field, model_validator

from contracts import ContractModel, VersionedContractModel

from .asset_contract import AssetContract
from .models import (
    AssetCategory,
    ComparisonRow,
    CompatibilityCheck,
    CompatibilityVerdict,
    DesignGap,
    DesignPlan,
    DesignRequirement,
    LLMAuditRecord,
    ModificationItem,
    NotImplementedItem,
    OwnershipBinding,
    PlanStatus,
    QualityLevel,
    Relation,
    ValidationStatus,
    utc_now,
)


class CompositionDisposition(StrEnum):
    """端口在目标组合中的处置方式。"""

    SHARED_POWER = "SHARED_POWER"
    SHARED_GROUND = "SHARED_GROUND"
    SIGNAL_LINK = "SIGNAL_LINK"
    EXTERNAL_INTERFACE = "EXTERNAL_INTERFACE"
    INTERNAL = "INTERNAL"
    UNRESOLVED = "UNRESOLVED"
    UNUSED = "UNUSED"


class ModuleInstance(ContractModel):
    """被选入组合方案的单个历史模块实例。"""

    instance_id: str = Field(min_length=1)
    asset_id: str = Field(min_length=1)
    asset_name: str = Field(min_length=1)
    category: AssetCategory
    role: str = Field(min_length=1)
    instance_index: int = Field(default=1, ge=1)
    reused_instance: bool = False
    source_project: str = Field(min_length=1)
    source_project_name: str = Field(min_length=1)
    source_path: str = Field(min_length=1)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    ownership: OwnershipBinding | None = None
    asset_revision: int = Field(ge=1)
    asset_content_digest: str = Field(min_length=1)
    quality_level: QualityLevel
    validation_status: ValidationStatus
    contract_id: str = Field(min_length=1)
    contract_digest: str = Field(min_length=1)
    member_uids: list[str] = Field(default_factory=list)
    member_designators: list[str] = Field(default_factory=list)
    anchor_designator: str | None = None
    reasons: list[str] = Field(default_factory=list)
    requirements_covered: list[str] = Field(default_factory=list)
    required_modifications: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class SourceProjectRef(ContractModel):
    """组合方案实际引用的来源工程。"""

    project_id: str = Field(min_length=1)
    project_name: str = Field(min_length=1)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    asset_ids: list[str] = Field(default_factory=list)
    instance_ids: list[str] = Field(default_factory=list)
    count: int = Field(default=0, ge=0)


class InterfaceBinding(ContractModel):
    """每个模块端口的接口映射与处置结果。"""

    binding_id: str = Field(min_length=1)
    instance_id: str = Field(min_length=1)
    asset_id: str = Field(min_length=1)
    port_name: str = Field(min_length=1)
    port_role: str = Field(min_length=1)
    target_net_name: str | None = None
    disposition: CompositionDisposition
    status: CompatibilityVerdict = CompatibilityVerdict.NEEDS_REVIEW
    link_ids: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class PortLink(ContractModel):
    """有向端口连接提案：外部输入、模块间电源/地/信号或外部接口。"""

    link_id: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    target_net_name: str = Field(min_length=1)
    source_instance: str | None = None
    source_port: str | None = None
    source_asset_id: str | None = None
    target_instance: str | None = None
    target_port: str | None = None
    target_asset_id: str | None = None
    external_supply: bool = False
    external_load: bool = False
    source_voltage_v: float | None = None
    verdict: CompatibilityVerdict = CompatibilityVerdict.NEEDS_REVIEW
    basis: str = Field(min_length=1)
    checks: list[CompatibilityCheck] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class NetworkMapping(ContractModel):
    """目标网络到来源端口的映射汇总。"""

    target_net_name: str = Field(min_length=1)
    role: str = Field(min_length=1)
    port_refs: list[str] = Field(default_factory=list)
    status: CompatibilityVerdict = CompatibilityVerdict.NEEDS_REVIEW
    notes: list[str] = Field(default_factory=list)


class ModuleCompatibilityReport(ContractModel):
    """两个模块实例之间的确定性兼容性报告。"""

    report_id: str = Field(min_length=1)
    instance_a: str = Field(min_length=1)
    instance_b: str = Field(min_length=1)
    asset_a: str = Field(min_length=1)
    asset_b: str = Field(min_length=1)
    overall_verdict: CompatibilityVerdict
    checks: list[CompatibilityCheck] = Field(default_factory=list)
    summary: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate(self) -> ModuleCompatibilityReport:
        if self.overall_verdict is CompatibilityVerdict.COMPATIBLE and any(
            check.verdict is not CompatibilityVerdict.COMPATIBLE for check in self.checks
        ):
            raise ValueError("存在非 COMPATIBLE 检查时不得给出 COMPATIBLE 总体裁决")
        return self


class UidMapping(ContractModel):
    """实例作用域下的来源 UID 映射策略。"""

    instance_id: str = Field(min_length=1)
    asset_id: str = Field(min_length=1)
    source_project: str = Field(min_length=1)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_unique_id: str = Field(min_length=1)
    source_designator: str = Field(min_length=1)
    target_scope: str = Field(min_length=1)
    target_reference: str = Field(min_length=1)
    resolution: str = "SCOPED_BY_INSTANCE"
    notes: list[str] = Field(default_factory=list)


class UidConflict(ContractModel):
    """跨工程 UID 重名冲突及确定性处理结果。"""

    source_unique_id: str = Field(min_length=1)
    instances: list[str] = Field(default_factory=list)
    resolution: str = Field(min_length=1)
    resolved: bool
    note: str = ""


class DesignatorConflict(ContractModel):
    """跨模块位号重名及执行器命名空间处理策略。"""

    designator: str = Field(min_length=1)
    instances: list[str] = Field(default_factory=list)
    resolution: str = "CBB_INSTANTIATION_RENAMES"
    resolved: bool = True
    note: str = ""


class CompositionCbbInstanceSpec(ContractModel):
    """待审批的 CBB 实例化规格（离线提取准备，不是已执行写入）。"""

    instance_id: str = Field(min_length=1)
    asset_id: str = Field(min_length=1)
    cbb_name: str = Field(min_length=1)
    source_archive_path: str = Field(min_length=1)
    source_archive_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    component_designators: list[str] = Field(default_factory=list)
    anchor_designator: str | None = None
    net_renames: dict[str, str] = Field(default_factory=dict)
    shared_nets: list[str] = Field(default_factory=list)
    schematic_x_10mil: float
    schematic_y_10mil: float
    pcb_anchor_x_mil: float
    pcb_anchor_y_mil: float
    notes: list[str] = Field(default_factory=list)


class CompositionExecutionSpec(ContractModel):
    """组合方案的执行前置规格；状态诚实标记为待人工审批。"""

    execution_plan_id: str = Field(min_length=1)
    status: str = "NOT_EXECUTED_AWAITING_HUMAN_APPROVAL"
    cbb_instances: list[CompositionCbbInstanceSpec] = Field(default_factory=list)
    board_width_mil: float | None = None
    board_height_mil: float | None = None
    notes: list[str] = Field(default_factory=list)


class CompositionPlan(VersionedContractModel):
    """AI Circuit Composition Planner 输出的跨工程组合方案。"""

    composition_id: str = Field(min_length=1)
    status: PlanStatus = PlanStatus.AWAITING_USER_CONFIRMATION
    requirement: DesignRequirement
    design_plan: DesignPlan
    comparisons: list[ComparisonRow] = Field(default_factory=list)
    modules: list[ModuleInstance] = Field(default_factory=list)
    source_projects: list[SourceProjectRef] = Field(default_factory=list)
    cross_project: bool = False
    cross_project_source_count: int = Field(default=0, ge=0)
    contracts: list[AssetContract] = Field(default_factory=list)
    interface_bindings: list[InterfaceBinding] = Field(default_factory=list)
    port_links: list[PortLink] = Field(default_factory=list)
    network_mappings: list[NetworkMapping] = Field(default_factory=list)
    power_tree: list[Relation] = Field(default_factory=list)
    signal_tree: list[Relation] = Field(default_factory=list)
    compatibility_reports: list[ModuleCompatibilityReport] = Field(default_factory=list)
    compatibility_checks: list[CompatibilityCheck] = Field(default_factory=list)
    overall_verdict: CompatibilityVerdict = CompatibilityVerdict.NEEDS_REVIEW
    uid_mappings: list[UidMapping] = Field(default_factory=list)
    uid_conflicts: list[UidConflict] = Field(default_factory=list)
    designator_conflicts: list[DesignatorConflict] = Field(default_factory=list)
    modifications_required: list[ModificationItem] = Field(default_factory=list)
    redesign_items: list[DesignGap] = Field(default_factory=list)
    unresolved_risks: list[str] = Field(default_factory=list)
    unknown_information: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    execution_preconditions: list[str] = Field(default_factory=list)
    not_implemented: list[NotImplementedItem] = Field(default_factory=list)
    execution_spec: CompositionExecutionSpec | None = None
    llm_audit: list[LLMAuditRecord] = Field(default_factory=list)
    library_digest: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    plan_digest: str = "pending"
    notes: list[str] = Field(default_factory=list)
    power_chain_instance_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate(self) -> CompositionPlan:
        instance_ids = {module.instance_id for module in self.modules}
        if len(instance_ids) != len(self.modules):
            raise ValueError("组合模块 instance_id 不得重复")
        for binding in self.interface_bindings:
            if binding.instance_id not in instance_ids:
                raise ValueError(f"接口绑定引用了未知实例 {binding.instance_id}")
        for link in self.port_links:
            if link.source_instance and link.source_instance not in instance_ids:
                raise ValueError(f"端口连接引用了未知源实例 {link.source_instance}")
            if link.target_instance and link.target_instance not in instance_ids:
                raise ValueError(f"端口连接引用了未知目标实例 {link.target_instance}")
        if self.overall_verdict is CompatibilityVerdict.COMPATIBLE and any(
            check.verdict is not CompatibilityVerdict.COMPATIBLE
            for check in self.compatibility_checks
        ):
            raise ValueError("存在非 COMPATIBLE 检查时不得给出 COMPATIBLE 总体裁决")
        return self
