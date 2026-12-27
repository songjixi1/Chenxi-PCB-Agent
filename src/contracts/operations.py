"""原子类型化操作指令（TypedOperation）与 LLM 结构化建议（AISuggestion）契约。"""

from __future__ import annotations

import math
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator, model_validator

from .common import (
    GEOMETRY_TOLERANCE_MIL,
    ContractModel,
    Point2DMil,
    ScopedObjectRef,
    VersionedContractModel,
)
from .enums import (
    AISuggestionKind,
    BoardSide,
    OperationType,
    ReversibilityCandidate,
    RiskLevel,
)

# 默认绝对不可逆操作类型（草案 3.6），业务层不得标为 CANDIDATE_REVERSIBLE。
ALWAYS_IRREVERSIBLE_OPS: frozenset[OperationType] = frozenset(
    {
        OperationType.CBB_EXTRACT_ARCHIVE,
        OperationType.CBB_WRITE_PERSONAL_LIB,
        OperationType.CBB_INSTANTIATE,
        OperationType.PCB_RESTORE_LOCAL_ROUTING,
        OperationType.ECO_REMOVE_COMPONENTS,
        OperationType.ECO_CLEANUP_LOCAL_WIRES,
        OperationType.SCH_PCB_SYNC,
    }
)


class PcbMoveComponentPayload(ContractModel):
    """PCB 封装绝对坐标移动载荷（mil，默认保持板面与旋转角度）。"""

    op_type: Literal[OperationType.PCB_MOVE_COMPONENT] = OperationType.PCB_MOVE_COMPONENT
    component_unique_id: str = Field(min_length=1)
    target_x_mil: float
    target_y_mil: float
    target_side: BoardSide
    target_angle_deg: float

    @field_validator("target_x_mil", "target_y_mil", "target_angle_deg")
    @classmethod
    def _validate_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("移动目标坐标与角度必须为有限浮点数")
        return value


class SchUpdateComponentAttrPayload(ContractModel):
    """原理图器件非结构性属性更新载荷。"""

    op_type: Literal[OperationType.SCH_UPDATE_COMPONENT_ATTR] = (
        OperationType.SCH_UPDATE_COMPONENT_ATTR
    )
    component_unique_id: str = Field(min_length=1)
    attr_key: str = Field(min_length=1)
    new_value: str | None = None


class CbbExtractArchivePayload(ContractModel):
    """声明式 CBB 离线归档裁切与格式校验载荷。"""

    op_type: Literal[OperationType.CBB_EXTRACT_ARCHIVE] = OperationType.CBB_EXTRACT_ARCHIVE
    source_module_id: str = Field(min_length=1)
    extracted_component_ids: list[str] = Field(min_length=1)
    manifest_digest: str = Field(min_length=1)


class CbbWritePersonalLibPayload(ContractModel):
    """个人库 CBB 资产落库载荷（必须附带独立个人库授权）。"""

    op_type: Literal[OperationType.CBB_WRITE_PERSONAL_LIB] = OperationType.CBB_WRITE_PERSONAL_LIB
    target_library: str = Field(min_length=1)
    asset_name: str = Field(min_length=1)
    asset_digest: str = Field(min_length=1)


class CbbInstantiatePayload(ContractModel):
    """在接收工程宿主主 PCB / 原理图页实例化 CBB 载荷。"""

    op_type: Literal[OperationType.CBB_INSTANTIATE] = OperationType.CBB_INSTANTIATE
    cbb_asset_ref_id: str = Field(min_length=1)
    instance_namespace: str = Field(min_length=1)
    target_page_doc_uuid: str = Field(min_length=1)
    origin_offset_mil: Point2DMil
    rotation_deg: float = 0.0
    net_bindings: dict[str, str] = Field(default_factory=dict)

    @field_validator("rotation_deg")
    @classmethod
    def _validate_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("旋转角度必须为有限浮点数")
        return value


class PcbRestoreLocalRoutingPayload(ContractModel):
    """受限私有闭合网络局部走线恢复载荷（默认关闭）。"""

    op_type: Literal[OperationType.PCB_RESTORE_LOCAL_ROUTING] = (
        OperationType.PCB_RESTORE_LOCAL_ROUTING
    )
    instance_namespace: str = Field(min_length=1)
    whitelist_nets: list[str] = Field(min_length=1)
    primitive_count: int = Field(ge=1)


class EcoRemoveComponentsPayload(ContractModel):
    """ECO 移除已裁定模块器件载荷。"""

    op_type: Literal[OperationType.ECO_REMOVE_COMPONENTS] = OperationType.ECO_REMOVE_COMPONENTS
    module_ids: list[str] = Field(min_length=1)
    component_unique_ids: list[str] = Field(min_length=1)


class EcoUpdateComponentValuePayload(ContractModel):
    """ECO 器件参数值改版载荷。"""

    op_type: Literal[OperationType.ECO_UPDATE_COMPONENT_VALUE] = (
        OperationType.ECO_UPDATE_COMPONENT_VALUE
    )
    component_unique_id: str = Field(min_length=1)
    before_value: str = Field(min_length=1)
    after_value: str = Field(min_length=1)


class EcoCleanupLocalWiresPayload(ContractModel):
    """ECO 清理已确认孤立局部导线载荷。"""

    op_type: Literal[OperationType.ECO_CLEANUP_LOCAL_WIRES] = OperationType.ECO_CLEANUP_LOCAL_WIRES
    wire_branch_keys: list[str] = Field(min_length=1)


class SchPcbSyncPayload(ContractModel):
    """原理图至宿主主 PCB 同步载荷。"""

    op_type: Literal[OperationType.SCH_PCB_SYNC] = OperationType.SCH_PCB_SYNC
    source_schematic_doc_uuids: list[str] = Field(min_length=1)
    target_host_pcb_doc_uuid: str = Field(min_length=1)


TypedOpPayload = Annotated[
    PcbMoveComponentPayload
    | SchUpdateComponentAttrPayload
    | CbbExtractArchivePayload
    | CbbWritePersonalLibPayload
    | CbbInstantiatePayload
    | PcbRestoreLocalRoutingPayload
    | EcoRemoveComponentsPayload
    | EcoUpdateComponentValuePayload
    | EcoCleanupLocalWiresPayload
    | SchPcbSyncPayload,
    Field(discriminator="op_type"),
]


class ExpectedFieldCheck(ContractModel):
    """单字段写后读回预期断言。"""

    field_name: str = Field(min_length=1)
    expected_value: Any
    tolerance_mil: float | None = Field(default=None, ge=0.0)
    is_identity_or_net: bool = False

    @model_validator(mode="after")
    def _forbid_identity_tolerance(self) -> ExpectedFieldCheck:
        if self.is_identity_or_net and self.tolerance_mil not in (None, 0.0):
            raise ValueError("禁止对身份或网络断言使用数值容差")
        return self


class VerificationExpectation(ContractModel):
    """写后读回必须逐项满足的预期值与精度要求（必填非空）。"""

    target_scope_key: ScopedObjectRef
    checks: list[ExpectedFieldCheck] = Field(min_length=1)
    geometry_tolerance_mil: float = Field(default=GEOMETRY_TOLERANCE_MIL, gt=0.0)
    description: str = Field(default="")


class TypedOperation(VersionedContractModel):
    """原子类型化操作指令（核心契约 3.6）。"""

    op_id: str = Field(min_length=1)
    op_type: OperationType
    target_scope_key: ScopedObjectRef
    expected_doc_version: str | None = None
    target_identity: dict[str, str] = Field(default_factory=dict)
    payload: TypedOpPayload
    preconditions: list[str] = Field(default_factory=list)
    verification_expectation: VerificationExpectation
    risk_level: RiskLevel
    reversibility_candidate: ReversibilityCandidate
    expected_before_state: dict[str, Any] | None = None
    idempotency_key: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_operation_consistency(self) -> TypedOperation:
        if self.payload.op_type != self.op_type:
            raise ValueError(
                f"操作 {self.op_id} 的 op_type ({self.op_type}) 与 payload.op_type "
                f"({self.payload.op_type}) 不一致"
            )
        if (
            self.op_type in ALWAYS_IRREVERSIBLE_OPS
            and self.reversibility_candidate != ReversibilityCandidate.IRREVERSIBLE
        ):
            raise ValueError(f"操作类型 {self.op_type} 属于默认不可逆清单，禁止标为可逆候选")
        return self


class AISuggestion(VersionedContractModel):
    """LLM 结构化建议（核心契约 3.13），严禁直接转为 TypedOperation。"""

    suggestion_id: str = Field(min_length=1)
    kind: AISuggestionKind
    model_ref: str = Field(min_length=1)
    input_digest: str = Field(min_length=1)
    payload: dict[str, Any]
    schema_valid: bool
    deterministic_checks: list[str] = Field(default_factory=list)
    accepted: bool = False

    @model_validator(mode="after")
    def _reject_invalid_acceptance(self) -> AISuggestion:
        if not self.schema_valid and self.accepted:
            raise ValueError("schema_valid 为 False 的 AI 建议必须丢弃，禁止标记为 accepted")
        return self
