"""统一执行层协议（SafeExecutorProtocol 5 接口）与纯函数差异协议（GraphDiffProtocol）。"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from pydantic import Field

from .circuit_graph import UnifiedCircuitGraph
from .common import ContractModel
from .diff import GraphDiffReport
from .enums import DiffPurpose
from .execution import ApprovalRecord, ExecutionReceipt, PreflightReport
from .operations import VerificationExpectation
from .plans import CompensationPlan, ExecutionPlan


class GraphLoadOptions(ContractModel):
    """加载统一工程图的可选控制参数。"""

    include_live_supplement: bool = True
    include_routing_primitives: bool = False
    expected_board_uuid: str | None = None
    expected_primary_pcb_doc_uuid: str | None = None
    max_archive_bytes: int = Field(default=64 * 1024 * 1024, gt=0)


@runtime_checkable
class SafeExecutorProtocol(Protocol):
    """唯一安全执行通道协议（5 个核心接口）。"""

    def load_circuit_graph(
        self,
        project_ref: str,
        options: GraphLoadOptions | None = None,
    ) -> UnifiedCircuitGraph:
        """归档优先 + 实时补充加载统一电路图，附带来源、覆盖率与缺失项。"""
        ...

    def preflight_check(self, plan: ExecutionPlan) -> PreflightReport:
        """纯只读预检：身份、版本、覆盖度、白名单校验与独立重算规范计划哈希。"""
        ...

    def execute_plan(
        self,
        plan: ExecutionPlan,
        approval: ApprovalRecord,
    ) -> ExecutionReceipt:
        """执行完整安全状态机：审批占有 → 基线复核 → 备份 → 副本验证绑定 → 受控执行 → 读回判定。"""
        ...

    def reconcile(self, receipt_id: str) -> ExecutionReceipt:
        """只读对账（针对 TIMEOUT_UNKNOWN / 断连 / 断点恢复），严禁自动重试或补偿。"""
        ...

    def compensate(
        self,
        compensation_plan: CompensationPlan,
        approval: ApprovalRecord,
    ) -> ExecutionReceipt:
        """经独立二次审批，仅对已对账 APPLIED 且在实测白名单内未漂移的逆序操作执行补偿并复验。"""
        ...


@runtime_checkable
class GraphDiffProtocol(Protocol):
    """独立纯函数差异计算协议（graph_diff 主责，仅输出客观差异事实，严禁判定执行成功）。"""

    def diff(
        self,
        left: UnifiedCircuitGraph,
        right: UnifiedCircuitGraph,
        purpose: DiffPurpose,
        expectations: list[VerificationExpectation] | None = None,
    ) -> GraphDiffReport:
        """计算双侧工程图客观差异；purpose == EXECUTION_READBACK 时 expectations 必填非空。"""
        ...
