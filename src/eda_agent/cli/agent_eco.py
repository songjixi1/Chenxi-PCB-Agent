"""ECO 只读入口。只接收设计意图与基线，不接收操作、白名单或审批。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from contracts import ModulePartitionResult
from eda_agent.eco_engine.analysis import analyze_changes
from eda_agent.eco_planner.additions import AddComponent
from eda_agent.module_engine import partition_modules

from .agent_project import read_graph

_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ComponentEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    target: _Text = Field(description="器件 UID 或唯一位号")
    before: _Text = Field(description="基线原值或原型号")
    after: _Text = Field(description="拟定新值或新型号")


class EcoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    source: Path = Field(description="归档或统一电路图 JSON 路径")
    partition_file: Path | None = Field(
        default=None, description="可选分区契约 JSON，省略时自动分区"
    )
    intent: _Text = Field(
        description="改版需求，如移除模块、将位号改为新值、将位号型号从旧型号换为新型号"
    )
    add_components: list[AddComponent] | None = Field(
        None, min_length=1, description="受控单件补入意图，须独立成单"
    )
    remove_modules: list[_Text] | None = Field(default=None, description="显式移除的模块 ID")
    value_edits: list[ComponentEdit] | None = Field(default=None, description="显式改值")
    model_edits: list[ComponentEdit] | None = Field(
        default=None, description="显式换型，优先厂商型号，缺失时用器件库 UUID"
    )


def _read_partition(path: Path) -> ModulePartitionResult:
    """兼容裸契约与 layout partition 输出，保留契约校验和摘要复核。"""
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(data, dict) and data.get("ok") is True:
        for key in ("ok", "capture_scope", "designators"):
            data.pop(key, None)
    return ModulePartitionResult.model_validate(data)


def run_eco(request: EcoRequest) -> dict[str, Any]:
    graph = read_graph(request.source)
    partition = (
        _read_partition(request.partition_file)
        if request.partition_file
        else partition_modules(graph)
    )
    return analyze_changes(
        graph,
        partition,
        request.intent,
        add_components=request.add_components,
        source=request.source,
        remove_modules=tuple(request.remove_modules)
        if request.remove_modules is not None
        else None,
        value_edits=(
            tuple((e.target, e.before, e.after) for e in request.value_edits)
            if request.value_edits is not None
            else None
        ),
        model_edits=tuple((e.target, e.before, e.after) for e in request.model_edits or ()),
    )
