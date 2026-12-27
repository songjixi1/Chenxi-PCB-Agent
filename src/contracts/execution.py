"""审批、预检、副本验证绑定与安全执行回执契约（P0-1 / P0-2 / P0-3 / P0-4）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import Field, model_validator

from .common import (
    ContractModel,
    DiagnosticItem,
    ScopedObjectRef,
    VersionedContractModel,
)
from .enums import (
    ApprovalPurpose,
    CopyDisposalStatus,
    ErrorCode,
    ExecutionPhase,
    ExecutionStatus,
    IdPreservation,
    ReconcileState,
)


class PersonalLibAuth(ContractModel):
    """个人库写入独立授权信息（披露影响，严禁并入普通工程副本审批）。"""

    account_label: str = Field(min_length=1)
    target_library: str = Field(min_length=1)
    asset_name: str = Field(min_length=1)
    asset_digest: str = Field(min_length=1)
    impact_disclosure: str = Field(min_length=1)


class ApprovalRecord(VersionedContractModel):
    """人工审批记录（顶层配套结构，P0-1 强哈希绑定，严禁 AI/外部 Agent 代填）。"""

    approval_id: str = Field(min_length=1)
    purpose: ApprovalPurpose
    plan_id: str = Field(min_length=1)
    plan_hash: str = Field(min_length=1)
    source_project_uuid: str = Field(min_length=1)
    target_scope: dict[str, Any]
    partition_digest: str | None = None
    port_confirmations_digest: str | None = None
    personal_lib_authorization: PersonalLibAuth | None = None
    approver: str = Field(min_length=1)
    approved_at: datetime
    expires_at: datetime
    one_time_nonce: str = Field(min_length=1)
    consumed: bool = False

    @model_validator(mode="after")
    def _validate_approval_rules(self) -> ApprovalRecord:
        if self.expires_at <= self.approved_at:
            raise ValueError("审批 expires_at 必须晚于 approved_at")
        if (
            self.purpose == ApprovalPurpose.PERSONAL_LIB_WRITE
            and self.personal_lib_authorization is None
        ):
            raise ValueError("PERSONAL_LIB_WRITE 审批必须提供 personal_lib_authorization")
        return self


class ApprovalRefSummary(ContractModel):
    """回执内脱敏审批引用摘要（严禁保存 one_time_nonce 或可重用凭证）。"""

    approval_id: str = Field(min_length=1)
    purpose: ApprovalPurpose
    approver: str = Field(min_length=1)
    approved_at: datetime
    target_scope_summary: dict[str, Any] = Field(default_factory=dict)


class OpTargetBinding(ContractModel):
    """单条操作从源作用域到副本实际作用域的唯一对象绑定。"""

    op_id: str = Field(min_length=1)
    source_ref: ScopedObjectRef
    copy_ref: ScopedObjectRef
    mapping_basis: str = Field(min_length=1)


class CopyBindingRecord(VersionedContractModel):
    """副本身份绑定记录（顶层配套结构，P0-1/P0-2：保留原计划不可变哈希，绝不改写）。"""

    binding_id: str = Field(min_length=1)
    source_plan_id: str = Field(min_length=1)
    source_plan_hash: str = Field(min_length=1)
    copy_project_uuid: str = Field(min_length=1)
    copy_doc_versions: dict[str, str]
    op_target_bindings: list[OpTargetBinding] = Field(default_factory=list)


class PreflightReport(VersionedContractModel):
    """只读预检报告（顶层配套结构）。"""

    plan_id: str = Field(min_length=1)
    recomputed_plan_hash: str = Field(min_length=1)
    passed: bool
    identity_ok: bool
    version_ok: bool
    coverage_ok: bool
    whitelist_ok: bool
    blocking_errors: list[DiagnosticItem] = Field(default_factory=list)
    warnings: list[DiagnosticItem] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_pass_flag(self) -> PreflightReport:
        if self.passed and (
            self.blocking_errors
            or not (self.identity_ok and self.version_ok and self.coverage_ok and self.whitelist_ok)
        ):
            raise ValueError("存在阻断项或核心检查未通过时 passed 不得为 True")
        return self


class ScopedIdMapping(ContractModel):
    """副本导入后按对象类别记录的双侧作用域映射与核验依据。"""

    source_ref: ScopedObjectRef
    copy_ref: ScopedObjectRef
    evidence_basis: str = Field(min_length=1)
    verified: bool


class WorkingCopyRecord(VersionedContractModel):
    """工作副本记录（核心契约 3.12，P0-2 副本逐次验证与审计留痕）。"""

    source_project_uuid: str = Field(min_length=1)
    baseline_archive_sha256: str = Field(min_length=1)
    copy_project_uuid: str | None = None
    copy_verification_diff_id: str | None = None
    design_equivalent: bool | None = None
    id_preservation: IdPreservation
    scoped_id_mappings: list[ScopedIdMapping] = Field(default_factory=list)
    copy_doc_versions: dict[str, str] = Field(default_factory=dict)
    disposal_status: CopyDisposalStatus = CopyDisposalStatus.ACTIVE
    verified_at: datetime | None = None

    @model_validator(mode="after")
    def _validate_copy_isolation(self) -> WorkingCopyRecord:
        if (
            self.copy_project_uuid is not None
            and self.copy_project_uuid == self.source_project_uuid
        ):
            raise ValueError(
                "工作副本 copy_project_uuid 严禁与受保护原工程 source_project_uuid 相同"
            )
        return self


class BackupRecord(ContractModel):
    """写前基线归档导出留证。"""

    archive_sha256: str = Field(min_length=1)
    archive_size_bytes: int = Field(gt=0)
    exported_at: datetime
    display_path: str | None = None


class PersonalLibEffectRecord(ContractModel):
    """个人库写入副作用与独立核验记录（与工程副本严格解耦）。"""

    account_label: str = Field(min_length=1)
    library_name: str = Field(min_length=1)
    asset_name: str = Field(min_length=1)
    asset_uid: str | None = None
    expected_digest: str = Field(min_length=1)
    reconcile_state: ReconcileState
    verified: bool
    approval_id: str = Field(min_length=1)
    notes: str = ""


class OpExecutionRecord(ContractModel):
    """单条原子操作执行明细（包含临写前实读 before_state）。"""

    op_id: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    live_before_state: dict[str, Any] | None = None
    cli_exit_code: int | None = None
    inner_ok: bool | None = None
    error_code: ErrorCode | None = None
    duration_ms: int | None = Field(default=None, ge=0)
    readback_match: bool | None = None


class ReconcileRecord(ContractModel):
    """只读对账分项记录（严禁自动重试或盲目补偿）。"""

    target_key: str = Field(min_length=1)
    state: ReconcileState
    may_arrive_late: bool = False
    evidence: str = Field(min_length=1)
    checked_at: datetime


class ExecutorVerdict(ContractModel):
    """SafeExecutor 最终验收判定依据（P0-4，逐条对照七类禁止成功规则）。"""

    outcome: ExecutionStatus
    identity_verified: bool
    mapping_complete: bool
    outcome_known: bool
    evidence_complete: bool
    no_unexpected_changes: bool
    no_new_violations: bool
    all_expectations_matched: bool
    blockers: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _enforce_seven_no_success_rules(self) -> ExecutorVerdict:
        all_ok = (
            self.identity_verified
            and self.mapping_complete
            and self.outcome_known
            and self.evidence_complete
            and self.no_unexpected_changes
            and self.no_new_violations
            and self.all_expectations_matched
            and not self.blockers
        )
        if self.outcome == ExecutionStatus.COMPLETED and not all_ok:
            raise ValueError("存在未满足的验收条件或阻断项时严禁判定为 COMPLETED")
        return self


class StateTransitionEvent(ContractModel):
    """完整异常与状态流转留痕（严禁用终态覆盖历史异常）。"""

    timestamp: datetime
    from_phase: ExecutionPhase | None = None
    to_phase: ExecutionPhase
    status: ExecutionStatus
    error_code: ErrorCode | None = None
    message: str = Field(min_length=1)


class ExecutionReceipt(VersionedContractModel):
    """安全执行与复验回执（核心契约 3.10）。"""

    receipt_id: str = Field(min_length=1)
    plan_id: str = Field(min_length=1)
    plan_hash: str = Field(min_length=1)
    origin_receipt_id: str | None = None
    approval_ref: ApprovalRefSummary | None = None
    phase: ExecutionPhase
    status: ExecutionStatus
    started_at: datetime
    finished_at: datetime | None = None
    backup_artifact: BackupRecord | None = None
    working_copy: WorkingCopyRecord | None = None
    copy_binding: CopyBindingRecord | None = None
    personal_lib_side_effects: list[PersonalLibEffectRecord] = Field(default_factory=list)
    operation_results: list[OpExecutionRecord] = Field(default_factory=list)
    reconciliation_records: list[ReconcileRecord] = Field(default_factory=list)
    compensation_receipt_ref: str | None = None
    diff_report_refs: list[str] = Field(default_factory=list)
    verification_verdict: ExecutorVerdict | None = None
    history_events: list[StateTransitionEvent] = Field(default_factory=list)
    recovery_guidance: str | None = None
    report_html_path: str | None = None

    @model_validator(mode="after")
    def _validate_receipt_invariants(self) -> ExecutionReceipt:
        if self.status == ExecutionStatus.COMPENSATED and not self.origin_receipt_id:
            raise ValueError("状态为 COMPENSATED 时必须通过 origin_receipt_id 关联原失败回执")
        if self.status == ExecutionStatus.COMPLETED:
            if self.verification_verdict is None:
                raise ValueError("状态为 COMPLETED 时必须具备 verification_verdict")
            if self.verification_verdict.outcome != ExecutionStatus.COMPLETED:
                raise ValueError("回执状态 COMPLETED 与 verification_verdict.outcome 不一致")
        return self
