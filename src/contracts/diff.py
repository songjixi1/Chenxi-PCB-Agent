"""客观差异报告契约（GraphDiffReport，核心契约 3.11，严禁包含执行成败判定字段）。"""

from __future__ import annotations

from typing import Any

from pydantic import Field, model_validator

from .common import (
    ContractModel,
    DiagnosticItem,
    ScopedObjectRef,
    VersionedContractModel,
)
from .enums import DataSource, DiffPurpose


class ObjectAlignmentRecord(ContractModel):
    """按作用域锚定的双侧对象对齐记录（绝不假设副本 ID 自动保留）。"""

    left_ref: ScopedObjectRef | None = None
    right_ref: ScopedObjectRef | None = None
    alignment_basis: str = Field(min_length=1)
    id_preserved: bool | None = None
    verified: bool = False


class ClassifiedChange(ContractModel):
    """客观分类变化条目（预期变化或非预期变化）。"""

    change_kind: str = Field(min_length=1)
    operation_id: str | None = None
    target_ref: ScopedObjectRef | None = None
    field_name: str = Field(min_length=1)
    left_value: Any = None
    right_value: Any = None
    expected_value: Any = None
    tolerance_mil: float | None = Field(default=None, ge=0.0)
    source: DataSource | None = None
    comparable: bool = True
    notes: str = ""


class MissingItem(ContractModel):
    """任一侧关键数据缺失记录。"""

    side: str = Field(pattern="^(LEFT|RIGHT|BOTH)$")
    category: str = Field(min_length=1)
    target_ref: ScopedObjectRef | None = None
    description: str = Field(min_length=1)


class IncomparableItem(ContractModel):
    """因覆盖不足或映射缺失导致无法比较的条目。"""

    category: str = Field(min_length=1)
    target_ref: ScopedObjectRef | None = None
    reason: str = Field(min_length=1)


class RoutingPrimitiveDiff(ContractModel):
    """局部走线/过孔逐图元客观差异。"""

    primitive_id: str = Field(min_length=1)
    change_type: str = Field(min_length=1)
    net_name: str | None = None
    layer: str | None = None
    geometry_delta_mil: float | None = None
    details: str = ""


class ExpectationCheck(ContractModel):
    """逐项预期 vs 实测客观比对结果。"""

    operation_id: str = Field(min_length=1)
    target_ref: ScopedObjectRef
    field_name: str = Field(min_length=1)
    expected_value: Any
    actual_value: Any
    tolerance_mil: float | None = None
    comparable: bool = True
    matches: bool | None = None
    reason: str = ""


class RuleCheckComparison(ContractModel):
    """同覆盖范围下 ERC / DRC 规则检查四类对比。"""

    coverage_scope: str = Field(min_length=1)
    new_violations: list[DiagnosticItem] = Field(default_factory=list)
    persisted_violations: list[DiagnosticItem] = Field(default_factory=list)
    resolved_violations: list[DiagnosticItem] = Field(default_factory=list)
    unknown_violations: list[DiagnosticItem] = Field(default_factory=list)


class GraphDiffReport(VersionedContractModel):
    """工程客观差异报告（核心契约 3.11）。仅输出客观差异事实，严禁自行判定执行成功。"""

    diff_id: str = Field(min_length=1)
    purpose: DiffPurpose
    left_graph_digest: str = Field(min_length=1)
    right_graph_digest: str = Field(min_length=1)
    identity_alignment: list[ObjectAlignmentRecord] = Field(default_factory=list)
    expected_changes: list[ClassifiedChange] = Field(default_factory=list)
    unexpected_changes: list[ClassifiedChange] = Field(default_factory=list)
    preexisting_issues: list[DiagnosticItem] = Field(default_factory=list)
    new_issues: list[DiagnosticItem] = Field(default_factory=list)
    missing_data_items: list[MissingItem] = Field(default_factory=list)
    incomparable_items: list[IncomparableItem] = Field(default_factory=list)
    routing_primitive_diffs: list[RoutingPrimitiveDiff] = Field(default_factory=list)
    expected_vs_actual: list[ExpectationCheck] | None = None
    erc_drc_comparison: RuleCheckComparison | None = None

    @model_validator(mode="after")
    def _validate_readback_expectations(self) -> GraphDiffReport:
        if self.purpose == DiffPurpose.EXECUTION_READBACK:
            if not self.expected_vs_actual:
                raise ValueError("purpose 为 EXECUTION_READBACK 时 expected_vs_actual 必填且非空")
        return self
