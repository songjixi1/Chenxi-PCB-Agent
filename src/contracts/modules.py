"""功能模块识别与分区契约（ModuleCandidate / AmbiguousComponent / ModulePartitionResult）。"""

from __future__ import annotations

from typing import Any

from pydantic import Field, model_validator

from .common import ContractModel, EvidenceItem, VersionedContractModel
from .enums import AmbiguityReasonCode, ModuleRole, ResolutionStatus


class ModuleCandidate(VersionedContractModel):
    """功能模块候选（核心契约 3.2）。"""

    module_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    module_role: ModuleRole
    family_id: str | None = None
    anchor_component_ids: list[str] = Field(default_factory=list)
    member_component_ids: list[str] = Field(default_factory=list)
    member_roles: dict[str, str] = Field(default_factory=dict)
    internal_nets: list[str] = Field(default_factory=list)
    boundary_nets: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[EvidenceItem] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_members_unique(self) -> ModuleCandidate:
        if len(set(self.member_component_ids)) != len(self.member_component_ids):
            raise ValueError(f"模块 {self.module_id} 的 member_component_ids 存在重复器件")
        member_set = set(self.member_component_ids)
        unknown_anchors = set(self.anchor_component_ids) - member_set
        if unknown_anchors:
            raise ValueError(
                f"模块 {self.module_id} 存在不属于成员集合的锚点: {sorted(unknown_anchors)}"
            )
        return self


class AmbiguousComponent(VersionedContractModel):
    """待人工确认或已裁定留痕的归属歧义器件（核心契约 3.3）。"""

    component_unique_id: str = Field(min_length=1)
    designator: str = Field(min_length=1)
    reason_code: AmbiguityReasonCode
    candidate_module_ids: list[str] = Field(default_factory=list)
    conflicting_signals: list[EvidenceItem] = Field(default_factory=list)
    recommended_module_id: str | None = None
    resolution_status: ResolutionStatus = ResolutionStatus.PENDING
    resolved_module_id: str | None = None
    resolution_record: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _validate_resolution(self) -> AmbiguousComponent:
        if (
            self.resolution_status == ResolutionStatus.RESOLVED_BY_USER
            and not self.resolved_module_id
        ):
            raise ValueError("状态为 RESOLVED_BY_USER 时必须提供 resolved_module_id")
        if (
            self.resolution_status == ResolutionStatus.PENDING
            and self.resolved_module_id is not None
        ):
            raise ValueError("状态为 PENDING 时不得预设 resolved_module_id")
        return self


class PartitionCoverageCheck(ContractModel):
    """模块分区覆盖守恒校验记录（防止“同数错集”）。"""

    all_physical_component_ids: list[str]
    exclusive_count: int = Field(ge=0)
    shared_count: int = Field(ge=0)
    ambiguous_count: int = Field(ge=0)
    unassigned_count: int = Field(ge=0)
    is_disjoint_and_complete: bool = True


class ModulePartitionResult(VersionedContractModel):
    """模块划分总结果（核心契约 3.4），强守四集合两两互斥且并集严格等于全集。"""

    partition_digest: str = Field(min_length=1)
    graph_digest: str = Field(min_length=1)
    modules: list[ModuleCandidate] = Field(default_factory=list)
    shared_component_ids: list[str] = Field(default_factory=list)
    ambiguous_components: list[AmbiguousComponent] = Field(default_factory=list)
    resolved_ambiguity_history: list[AmbiguousComponent] = Field(default_factory=list)
    unassigned_component_ids: list[str] = Field(default_factory=list)
    coverage_check: PartitionCoverageCheck
    requires_user_confirmation: bool

    @model_validator(mode="after")
    def _validate_partition_invariants(self) -> ModulePartitionResult:
        # 1. 模块 ID 唯一，且模块间明确归属两两互斥。
        seen_module_ids: set[str] = set()
        exclusive_set: set[str] = set()
        for mod in self.modules:
            if mod.module_id in seen_module_ids:
                raise ValueError(f"模块 ID 重复: {mod.module_id}")
            seen_module_ids.add(mod.module_id)
            overlap = exclusive_set & set(mod.member_component_ids)
            if overlap:
                raise ValueError(f"多个模块存在重叠归属器件: {sorted(overlap)}")
            exclusive_set.update(mod.member_component_ids)

        # 2. 待裁定集合必须全部为 PENDING；历史留痕不得包含 PENDING。
        pending_ids: list[str] = []
        for item in self.ambiguous_components:
            if item.resolution_status != ResolutionStatus.PENDING:
                raise ValueError(
                    f"ambiguous_components 中的 {item.component_unique_id} 状态必须为 PENDING"
                )
            pending_ids.append(item.component_unique_id)
        for hist in self.resolved_ambiguity_history:
            if hist.resolution_status == ResolutionStatus.PENDING:
                raise ValueError(
                    f"resolved_ambiguity_history 中的 {hist.component_unique_id} 不得为 PENDING"
                )

        if len(set(self.shared_component_ids)) != len(self.shared_component_ids):
            raise ValueError("shared_component_ids 存在重复器件")
        if len(set(pending_ids)) != len(pending_ids):
            raise ValueError("ambiguous_components 存在重复器件")
        if len(set(self.unassigned_component_ids)) != len(self.unassigned_component_ids):
            raise ValueError("unassigned_component_ids 存在重复器件")

        shared_set = set(self.shared_component_ids)
        ambiguous_set = set(pending_ids)
        unassigned_set = set(self.unassigned_component_ids)

        # 3. 四有效集合两两互斥。
        buckets = (
            ("exclusive", exclusive_set),
            ("shared", shared_set),
            ("ambiguous", ambiguous_set),
            ("unassigned", unassigned_set),
        )
        for idx, (left_name, left_set) in enumerate(buckets):
            for right_name, right_set in buckets[idx + 1 :]:
                cross = left_set & right_set
                if cross:
                    raise ValueError(
                        f"分区集合 {left_name} 与 {right_name} 存在重叠器件: {sorted(cross)}"
                    )

        # 4. 四集合并集必须严格等于物理实体全集。
        expected_universe = set(self.coverage_check.all_physical_component_ids)
        if len(expected_universe) != len(self.coverage_check.all_physical_component_ids):
            raise ValueError("coverage_check.all_physical_component_ids 存在重复器件")

        actual_union = exclusive_set | shared_set | ambiguous_set | unassigned_set
        if actual_union != expected_universe:
            missing = sorted(expected_universe - actual_union)
            extra = sorted(actual_union - expected_universe)
            raise ValueError(f"分区集合并集与物理实体全集不一致: missing={missing}, extra={extra}")

        if (
            self.coverage_check.exclusive_count != len(exclusive_set)
            or self.coverage_check.shared_count != len(shared_set)
            or self.coverage_check.ambiguous_count != len(ambiguous_set)
            or self.coverage_check.unassigned_count != len(unassigned_set)
            or not self.coverage_check.is_disjoint_and_complete
        ):
            raise ValueError("coverage_check 计数或状态与实际四集合不一致")

        # 5. 只要存在未裁定歧义，强制要求人工确认。
        if ambiguous_set and not self.requires_user_confirmation:
            raise ValueError("存在未裁定歧义器件时 requires_user_confirmation 必须为 True")

        return self
