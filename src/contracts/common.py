"""公共契约基类、顶层版本常量及基础身份/证据/诊断模型。"""

from __future__ import annotations

import math
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .enums import (
    DiagnosticSeverity,
    DocType,
    EvidenceSource,
    ProjectRole,
    RunMode,
)

# 公共契约版本（当前于 shared/contract-v1 草案评审，待三方批准后冻结为正式 v1.0.0）。
SCHEMA_VERSION = "1.0.0"

# PCB 几何比对默认精度（mil）。
GEOMETRY_TOLERANCE_MIL = 0.0001


class ContractModel(BaseModel):
    """全部契约模型基类：不可变、禁止未声明的越权字段。"""

    model_config = ConfigDict(extra="forbid", frozen=True, validate_default=True)


class VersionedContractModel(ContractModel):
    """全部独立序列化顶层契约基类，强制携带非空 schema_version。"""

    schema_version: str = Field(default=SCHEMA_VERSION, min_length=1)


class ProjectIdentity(ContractModel):
    """工程级强身份绑定。"""

    project_uuid: str = Field(min_length=1)
    project_name: str = Field(min_length=1)
    project_role: ProjectRole
    run_mode: RunMode
    client_version: str = Field(min_length=1)
    board_uuid: str | None = None
    primary_pcb_doc_uuid: str | None = None


class DocumentRef(ContractModel):
    """文档级强身份绑定，严格区分宿主主 PCB 与 CBB 定义板。"""

    project_uuid: str = Field(min_length=1)
    board_uuid: str | None = None
    doc_uuid: str = Field(min_length=1)
    doc_type: DocType
    doc_name: str = Field(min_length=1)
    doc_version: str = Field(min_length=1)


class ScopedObjectRef(ContractModel):
    """跨文档对象唯一作用域锚点：(project_uuid, doc_uuid, object_type, local_id)。"""

    project_uuid: str = Field(min_length=1)
    doc_uuid: str = Field(min_length=1)
    object_type: str = Field(min_length=1)
    local_id: str = Field(min_length=1)


class Point2DMil(ContractModel):
    """二维绝对坐标（单位：mil）。"""

    x_mil: float
    y_mil: float

    @field_validator("x_mil", "y_mil")
    @classmethod
    def _validate_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("坐标值必须为有限浮点数")
        return value


class BBoxMil(ContractModel):
    """二维包围盒（单位：mil），显式标注来源与可信状态。"""

    min_x_mil: float
    min_y_mil: float
    max_x_mil: float
    max_y_mil: float
    source: str = Field(min_length=1)
    verified: bool = False

    @field_validator("min_x_mil", "min_y_mil", "max_x_mil", "max_y_mil")
    @classmethod
    def _validate_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("包围盒坐标必须为有限浮点数")
        return value

    @model_validator(mode="after")
    def _validate_order(self) -> BBoxMil:
        if self.min_x_mil > self.max_x_mil or self.min_y_mil > self.max_y_mil:
            raise ValueError("包围盒最小值不得大于最大值")
        return self


class EvidenceItem(ContractModel):
    """结构化可追溯证据条目。"""

    source: EvidenceSource
    summary: str = Field(min_length=1)
    weight: float = Field(default=1.0, ge=0.0, le=1.0)
    details: dict[str, Any] = Field(default_factory=dict)


class DiagnosticItem(ContractModel):
    """标准化诊断与告警条目。"""

    code: str = Field(min_length=1)
    message: str = Field(min_length=1)
    severity: DiagnosticSeverity = DiagnosticSeverity.ERROR
    target: ScopedObjectRef | None = None
    details: dict[str, Any] = Field(default_factory=dict)
