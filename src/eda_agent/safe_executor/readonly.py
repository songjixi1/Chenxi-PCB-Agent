"""案例 A 的只读协议入口。只接受明确指定的主板，拒绝回执不代表审批占有。"""

from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import contracts as c

from .compensation import _VERIFIED_REVERSIBLE
from .copy_audit import reread
from .inspection import Inspection, read_project
from .pcb_evidence import pcb_evidence
from .pcb_plan import check_source, project_moves, validate_partition


def same_baseline(left: Inspection, right: Inspection) -> bool:
    """设计与全量版本相同时，忽略重复导出的容器差异和警告定位行号。保留原图。"""
    if left.design_digest != right.design_digest or left.versions != right.versions:
        return False

    def facts(graph: c.UnifiedCircuitGraph) -> dict[str, object]:
        data = graph.model_dump(
            exclude={
                "captured_at": True,
                "graph_digest": True,
                "provenance": {"archive_sha256"},
            }
        )
        for warning in data["coverage"]["warnings"]:
            details = warning["details"]
            if isinstance(details.get("lines"), list):
                details["lines"] = len(details["lines"])
        return data

    if facts(left.graph) != facts(right.graph):
        return False
    if not any("pcb_check" in x.evidence.supplement for x in (left, right)):
        return True

    def pcb_facts(data: Inspection) -> dict[str, object]:
        raw = data.evidence.supplement.get("pcb_check")
        if not isinstance(raw, dict):
            raise ValueError("缺少对应的原生检查")
        pcb_evidence(data.graph, raw)
        return {**raw, "drc": {k: v for k, v in raw["drc"].items() if k != "checkedAt"}}

    try:
        return pcb_facts(left) == pcb_facts(right)
    except ValueError:
        return False


class ReadOnlyExecutor:
    """每实例一个分析基线。注册分区仅供只读预检，不能确认归属或授权写入。"""

    def __init__(
        self, *, evidence_dir: Path | None = None, clearance_mil: float | None = None
    ) -> None:
        self._directory = evidence_dir
        self._clearance = clearance_mil
        self._baseline: Inspection | None = None
        self._options: c.GraphLoadOptions | None = None
        self._partition: c.ModulePartitionResult | None = None
        self._rejections: dict[str, c.ExecutionReceipt] = {}

    def load_circuit_graph(
        self, project_ref: str, options: c.GraphLoadOptions | None = None
    ) -> c.UnifiedCircuitGraph:
        self._baseline = self._partition = self._options = None
        if (
            not options
            or not options.expected_board_uuid
            or not options.expected_primary_pcb_doc_uuid
        ):
            raise ValueError("必须明确指定板卡和主 PCB")
        if self._directory is None:
            data = read_project(project_ref, options)
        else:
            data = reread(self._directory)
            if (
                not options.include_live_supplement
                or options.include_routing_primitives
                != (data.graph.pcb_routing_primitives is not None)
                or len(data.evidence.archive) > options.max_archive_bytes
                or len(data.evidence.final_archive or b"") > options.max_archive_bytes
            ):
                raise ValueError("证据包与读取选项不符")
        project = data.graph.project
        if (
            project.project_uuid != project_ref
            or project.project_role != c.ProjectRole.SOURCE_READONLY
            or project.board_uuid != options.expected_board_uuid
            or project.primary_pcb_doc_uuid != options.expected_primary_pcb_doc_uuid
        ):
            raise ValueError("实读身份与指定源工程、板卡或主板不符")
        self._baseline = data
        self._options = options.model_copy(deep=True)
        return data.graph.model_copy(deep=True)

    def register_partition(self, partition: c.ModulePartitionResult) -> None:
        self._partition = None
        if not self._baseline:
            raise ValueError("尚未读取源工程")
        snapshot = partition.model_copy(deep=True)
        validate_partition(self._baseline.graph, snapshot)
        self._partition = snapshot

    def preflight_check(self, plan: c.ExecutionPlan) -> c.PreflightReport:
        plan = plan.model_copy(deep=True)
        digest = c.canonical_digest(plan)
        errors: list[c.DiagnosticItem] = []

        def block(code: str, reason: str) -> None:
            errors.append(c.DiagnosticItem(code=code, message=reason))

        identity = version = coverage = False
        base, part, options = self._baseline, self._partition, self._options
        if plan.plan_hash != digest:
            block("PLAN_HASH_MISMATCH", "源计划摘要不符")
        if not isinstance(plan, c.PCBOrganizePlan):
            block("UNSUPPORTED_PLAN", "只支持案例 A 的只读预检")
        elif not base or not options or not part:
            block("BASELINE_REQUIRED", "需先读取工程并登记对应分区")
        else:
            graph = base.graph
            doc = plan.target_pcb_doc
            identity = (
                plan.project == graph.project
                and doc.doc_type == c.DocType.HOST_PCB
                and doc.doc_uuid == graph.project.primary_pcb_doc_uuid
                and doc.board_uuid == graph.project.board_uuid
                and doc in graph.documents
            )
            version = (
                base.versions.get(doc.doc_uuid) == doc.doc_version
                and plan.source_graph_digest == graph.graph_digest
                and plan.source_partition_digest == part.partition_digest
                and all(op.expected_doc_version == doc.doc_version for op in plan.operations)
            )
            if not identity or not version:
                block("SOURCE_MISMATCH", "主板、分区、源图或文档版本不符")
            cov = graph.coverage
            routing = graph.pcb_routing_summary
            coverage = bool(
                options.include_live_supplement
                and options.include_routing_primitives
                and graph.pcb_routing_primitives is not None
                and cov.entities_matched == cov.entities_total == len(graph.components) > 0
                and not (
                    cov.identities_unresolved
                    or cov.pins_excluded
                    or cov.pads_excluded
                    or cov.missing_items
                )
                and not graph.provenance.source_conflicts
                and routing.outline_verified
                and routing.host_pcb_doc_uuid == doc.doc_uuid
                and all(item.library_verified for item in graph.components.values())
            )
            if not coverage:
                block("INCOMPLETE_EVIDENCE", "库引用、板框、身份或采集覆盖不足")
            if routing.track_count or routing.via_count or graph.pcb_routing_primitives:
                block("ROUTED_BOARD", "首轮实测要求无走线、无过孔")
            if self._clearance is None:
                block("CLEARANCE_REQUIRED", "未指定经核实的最小净距")
            try:
                scope = project_moves(base, part, plan)
                if self._clearance is not None:
                    check_source(
                        base,
                        scope,
                        plan,
                        limit=options.max_archive_bytes,
                        clearance_mil=self._clearance,
                    )
            except ValueError as exc:
                block("MOVE_PRECONDITION", str(exc))
            if self._directory is not None:
                version = False
                block("REPLAY_ONLY", "离线复盘无法证明当前工程版本")
            elif errors:
                version = False
            else:
                try:
                    version = same_baseline(base, read_project(graph.project.project_uuid, options))
                    if not version:
                        block("BASELINE_CHANGED", "复读设计、版本或补充证据变化，须重新规划")
                except (ValueError, OSError) as exc:
                    version = False
                    block("READ_FAILED", f"无法复核基线，已停止：{exc}")
        whitelist = (
            isinstance(plan, c.PCBOrganizePlan) and "PCB_MOVE_COMPONENT" in _VERIFIED_REVERSIBLE
        )
        if not whitelist:
            block("NOT_REVERSIBLE", "无已核实的可逆操作白名单匹配项")
        block("READ_ONLY", "只读入口未绑定可写副本，不受理审批")
        return c.PreflightReport(
            plan_id=plan.plan_id,
            recomputed_plan_hash=digest,
            passed=False,
            identity_ok=identity,
            version_ok=version,
            coverage_ok=coverage,
            whitelist_ok=whitelist,
            blocking_errors=errors,
        )

    def _reject(self, plan_id: str, digest: str, reason: str) -> c.ExecutionReceipt:
        now = datetime.now(UTC)
        receipt = c.ExecutionReceipt(
            receipt_id=uuid4().hex,
            plan_id=plan_id,
            plan_hash=digest,
            phase=c.ExecutionPhase.TERMINATED,
            status=c.ExecutionStatus.REJECTED,
            started_at=now,
            finished_at=now,
            recovery_guidance=reason,
        )
        self._rejections[receipt.receipt_id] = receipt
        return receipt.model_copy(deep=True)

    def execute_plan(self, plan: c.ExecutionPlan, approval: c.ApprovalRecord) -> c.ExecutionReceipt:
        return self._reject(
            plan.plan_id, c.canonical_digest(plan), "只读入口拒绝执行，未占用审批或调用写接口"
        )

    def reconcile(self, receipt_id: str) -> c.ExecutionReceipt:
        if receipt_id not in self._rejections:
            raise ValueError("仅可复查本实例的拒绝回执，未知回执须转原执行器对账")
        return self._rejections[receipt_id].model_copy(deep=True)

    def compensate(
        self, compensation_plan: c.CompensationPlan, approval: c.ApprovalRecord
    ) -> c.ExecutionReceipt:
        return self._reject(
            compensation_plan.compensation_plan_id,
            c.canonical_digest(compensation_plan),
            "只读入口拒绝补偿，未占用审批或调用写接口",
        )
