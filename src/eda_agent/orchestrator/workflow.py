"""轻量流程编排器：串联模块识别、规划、只读预检、受控执行、对账补偿与证据报告。"""

from __future__ import annotations

from pathlib import Path

from contracts import (
    AISuggestion,
    ApprovalPurpose,
    ApprovalRecord,
    CbbAssetRef,
    CbbReuseMode,
    CBBReusePlan,
    CompensationPlan,
    DiffPurpose,
    DocumentRef,
    ExecutionPlan,
    ExecutionReceipt,
    GraphDiffReport,
    GraphLoadOptions,
    ModulePartitionResult,
    PCBOrganizePlan,
    PersonalLibWriteSpec,
    PortClassification,
    PreflightReport,
    ProjectIdentity,
    ResolutionStatus,
    SafeExecutorProtocol,
    UnifiedCircuitGraph,
    VerificationExpectation,
    canonical_digest,
)
from eda_agent.cbb_engine import (
    InstancePlacementRequest,
    build_cbb_reuse_plan,
    classify_module_ports,
)
from eda_agent.eco_planner import EcoPlanningOptions, EcoPlanningResult, build_eco_plan
from eda_agent.graph_diff import diff as compute_graph_diff
from eda_agent.module_engine import apply_ambiguity_resolution, partition_modules
from eda_agent.pcb_organizer import OrganizeOptions, build_pcb_organize_plan
from eda_agent.reports import EvidenceReportInput, ReportArtifacts, write_report_bundle

from .approval_gate import FORBIDDEN_AI_APPROVER_PREFIXES


class WorkflowOrchestrator:
    """无头优先（Headless First）业务流程编排器，唯一写通道为 SafeExecutorProtocol。"""

    def __init__(self, executor: SafeExecutorProtocol) -> None:
        self._executor = executor

    def inspect_project(
        self,
        project_ref: str,
        options: GraphLoadOptions | None = None,
    ) -> UnifiedCircuitGraph:
        """经由安全执行器只读加载统一电路图。"""
        return self._executor.load_circuit_graph(project_ref, options)

    def analyze_modules(
        self,
        graph: UnifiedCircuitGraph,
        *,
        suggestions: list[AISuggestion] | None = None,
    ) -> ModulePartitionResult:
        """执行通用功能模块识别与歧义暴露。"""
        return partition_modules(graph, suggestions=suggestions)

    def resolve_ambiguity(
        self,
        partition: ModulePartitionResult,
        *,
        component_unique_id: str,
        resolution_status: ResolutionStatus,
        resolved_module_id: str | None = None,
        reviewer: str = "lead-engineer",
        note: str = "",
    ) -> ModulePartitionResult:
        """应用工程师人工裁定并保留历史记录。"""
        return apply_ambiguity_resolution(
            partition,
            component_unique_id=component_unique_id,
            resolution_status=resolution_status,
            resolved_module_id=resolved_module_id,
            reviewer=reviewer,
            note=note,
        )

    def plan_pcb_organize(
        self,
        graph: UnifiedCircuitGraph,
        partition: ModulePartitionResult,
        *,
        options: OrganizeOptions | None = None,
    ) -> PCBOrganizePlan:
        """案例 A：生成 PCB 分区整理计划。"""
        return build_pcb_organize_plan(graph, partition, options=options)

    def classify_cbb_ports(
        self,
        graph: UnifiedCircuitGraph,
        partition: ModulePartitionResult,
        module_id: str,
        *,
        user_overrides: dict[str, PortClassification] | None = None,
    ) -> list[PortClassification]:
        """案例 B：识别并分类模块边界端口。"""
        return classify_module_ports(graph, partition, module_id, user_overrides=user_overrides)

    def plan_cbb_reuse(
        self,
        *,
        mode: CbbReuseMode,
        ports: list[PortClassification],
        source_graph: UnifiedCircuitGraph | None = None,
        source_partition: ModulePartitionResult | None = None,
        source_module_id: str | None = None,
        existing_cbb_asset_ref: CbbAssetRef | None = None,
        target_project: ProjectIdentity | None = None,
        target_schematic_doc: DocumentRef | None = None,
        target_pcb_doc: DocumentRef | None = None,
        instance_requests: list[InstancePlacementRequest] | None = None,
        personal_lib_write_spec: PersonalLibWriteSpec | None = None,
        restore_pcb_layout: bool = True,
        restore_local_routing: bool = False,
        local_routing_whitelist_nets: list[str] | None = None,
        plan_id: str | None = None,
    ) -> CBBReusePlan:
        """案例 B：生成三模式 CBB 提取与复用计划。"""
        return build_cbb_reuse_plan(
            mode=mode,
            ports=ports,
            source_graph=source_graph,
            source_partition=source_partition,
            source_module_id=source_module_id,
            existing_cbb_asset_ref=existing_cbb_asset_ref,
            target_project=target_project,
            target_schematic_doc=target_schematic_doc,
            target_pcb_doc=target_pcb_doc,
            instance_requests=instance_requests,
            personal_lib_write_spec=personal_lib_write_spec,
            restore_pcb_layout=restore_pcb_layout,
            restore_local_routing=restore_local_routing,
            local_routing_whitelist_nets=local_routing_whitelist_nets,
            plan_id=plan_id,
        )

    def plan_eco(
        self,
        graph: UnifiedCircuitGraph,
        partition: ModulePartitionResult,
        user_intent: str,
        *,
        suggestions: list[AISuggestion] | None = None,
        options: EcoPlanningOptions | None = None,
    ) -> EcoPlanningResult:
        """案例 C：调用 ECO 规划引擎生成六要素 ECOPlan（只读复用 eco_engine 内核）。"""
        return build_eco_plan(
            graph,
            partition,
            user_intent,
            suggestions=suggestions,
            options=options,
        )

    def compute_diff(
        self,
        left: UnifiedCircuitGraph,
        right: UnifiedCircuitGraph,
        purpose: DiffPurpose,
        *,
        expectations: list[VerificationExpectation] | None = None,
    ) -> GraphDiffReport:
        """调用纯函数差异引擎计算双侧客观差异事实（不作执行成败判定）。"""
        return compute_graph_diff(left, right, purpose, expectations=expectations)

    def preflight(self, plan: ExecutionPlan) -> PreflightReport:
        """调用安全执行器执行纯只读预检。"""
        return self._executor.preflight_check(plan)

    def execute_approved(
        self,
        plan: ExecutionPlan,
        approval: ApprovalRecord,
    ) -> ExecutionReceipt:
        """向安全执行器提交已获人工审批的计划（编排层纵深防御：禁止 AI 审批人、用途越权与哈希不符）。"""
        self._guard_submission_approval(
            approval=approval,
            expected_purpose=ApprovalPurpose.PLAN_EXECUTION,
            expected_plan_id=plan.plan_id,
            recomputed_hash=canonical_digest(plan),
        )
        return self._executor.execute_plan(plan, approval)

    def reconcile(self, receipt_id: str) -> ExecutionReceipt:
        """调用安全执行器对指定回执做纯只读对账。"""
        return self._executor.reconcile(receipt_id)

    def compensate_approved(
        self,
        compensation_plan: CompensationPlan,
        approval: ApprovalRecord,
    ) -> ExecutionReceipt:
        """向安全执行器提交经独立二次审批的补偿计划（编排层纵深防御校验）。"""
        self._guard_submission_approval(
            approval=approval,
            expected_purpose=ApprovalPurpose.COMPENSATION,
            expected_plan_id=compensation_plan.compensation_plan_id,
            recomputed_hash=canonical_digest(compensation_plan),
        )
        return self._executor.compensate(compensation_plan, approval)

    @staticmethod
    def _guard_submission_approval(
        *,
        approval: ApprovalRecord,
        expected_purpose: ApprovalPurpose,
        expected_plan_id: str,
        recomputed_hash: str,
    ) -> None:
        approver_lower = approval.approver.strip().lower()
        if not approver_lower or approver_lower.startswith(FORBIDDEN_AI_APPROVER_PREFIXES):
            raise ValueError(f"编排层纵深拦截：严禁 AI 或外部 Agent ({approval.approver}) 代批")
        if approval.purpose != expected_purpose:
            raise ValueError(
                f"编排层纵深拦截：审批用途不匹配（期望 {expected_purpose.value}，实际 {approval.purpose.value}）"
            )
        if approval.plan_id != expected_plan_id or approval.plan_hash != recomputed_hash:
            raise ValueError("编排层纵深拦截：计划内容与审批绑定哈希不一致，必须重新审批")

    def generate_report(
        self,
        output_dir: Path,
        stem: str,
        report_input: EvidenceReportInput,
    ) -> ReportArtifacts:
        """渲染离线 HTML 与 JSON 证据报告。"""
        return write_report_bundle(output_dir, stem, report_input)
