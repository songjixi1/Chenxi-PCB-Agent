"""只读布局证据包的可校验序列化与加载。

证据包由安全执行器从同一次采集生成，包含统一图、通用板质量几何与
``LayoutEvidence`` 硬约束。CLI 与 Agent 工具只读取该证据包，不接触
``eda_adapter`` 或 ``safe_executor`` 写入接口。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

import contracts as c

from .constraints import LayoutEvidence

LayoutBaselinePolicy = Literal["strict", "preserve"]


class LayoutEvidenceDocument(BaseModel):
    """与 ``LayoutEvidence`` 字段一一对应的可校验 JSON 文档。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["layout_evidence_v1"] = "layout_evidence_v1"
    graph_digest: str
    clearance_mil: float | None = None
    pad_bounds: dict[str, c.BBoxMil] = {}
    through_hole: dict[str, bool] = {}
    interface: dict[str, bool] = {}
    keepouts: tuple[c.BBoxMil, ...] | None = None
    obstacles: tuple[c.BBoxMil, ...] | None = None
    copper_present: bool | None = None
    body_bounds: dict[str, c.BBoxMil] = {}
    full_bounds: dict[str, c.BBoxMil] = {}
    courtyard_bounds: dict[str, c.BBoxMil] = {}
    projection_failures: dict[str, str] = {}
    parsed_regions: tuple[c.BBoxMil, ...] = ()
    footprint_verified: dict[str, bool] = {}
    component_clearance_mil: float | None = None
    edge_clearance_mil: float | None = None
    through_hole_clearance_mil: float | None = None
    copper_keepouts: tuple[c.BBoxMil, ...] = ()
    baseline_policy: LayoutBaselinePolicy = "strict"
    side_aware: bool = False

    @classmethod
    def from_evidence(cls, evidence: LayoutEvidence) -> LayoutEvidenceDocument:
        return cls(
            graph_digest=evidence.graph_digest,
            clearance_mil=evidence.clearance_mil,
            pad_bounds=evidence.pad_bounds,
            through_hole=evidence.through_hole,
            interface=evidence.interface,
            keepouts=evidence.keepouts,
            obstacles=evidence.obstacles,
            copper_present=evidence.copper_present,
            body_bounds=evidence.body_bounds,
            full_bounds=evidence.full_bounds,
            courtyard_bounds=evidence.courtyard_bounds,
            projection_failures=evidence.projection_failures,
            parsed_regions=evidence.parsed_regions,
            footprint_verified=evidence.footprint_verified,
            component_clearance_mil=evidence.component_clearance_mil,
            edge_clearance_mil=evidence.edge_clearance_mil,
            through_hole_clearance_mil=evidence.through_hole_clearance_mil,
            copper_keepouts=evidence.copper_keepouts,
            baseline_policy=evidence.baseline_policy,  # type: ignore[arg-type]
            side_aware=evidence.side_aware,
        )

    def to_evidence(self) -> LayoutEvidence:
        return LayoutEvidence(
            graph_digest=self.graph_digest,
            clearance_mil=self.clearance_mil,
            pad_bounds=dict(self.pad_bounds),
            through_hole=dict(self.through_hole),
            interface=dict(self.interface),
            keepouts=None if self.keepouts is None else tuple(self.keepouts),
            obstacles=None if self.obstacles is None else tuple(self.obstacles),
            copper_present=self.copper_present,
            body_bounds=dict(self.body_bounds),
            full_bounds=dict(self.full_bounds),
            courtyard_bounds=dict(self.courtyard_bounds),
            projection_failures=dict(self.projection_failures),
            parsed_regions=tuple(self.parsed_regions),
            footprint_verified=dict(self.footprint_verified),
            component_clearance_mil=self.component_clearance_mil,
            edge_clearance_mil=self.edge_clearance_mil,
            through_hole_clearance_mil=self.through_hole_clearance_mil,
            copper_keepouts=tuple(self.copper_keepouts),
            baseline_policy=self.baseline_policy,
            side_aware=self.side_aware,
        )


@dataclass(frozen=True)
class LayoutBundle:
    graph: c.UnifiedCircuitGraph
    board: dict[str, Any]
    evidence: LayoutEvidence
    partition: c.ModulePartitionResult | None = None


def load_layout_bundle(directory: Path) -> LayoutBundle:
    graph_path = directory / "graph.json"
    board_path = directory / "board.json"
    evidence_path = directory / "layout_evidence.json"
    if not graph_path.is_file() or not board_path.is_file() or not evidence_path.is_file():
        raise ValueError("布局证据包缺少 graph.json、board.json 或 layout_evidence.json")
    graph = c.UnifiedCircuitGraph.model_validate_json(graph_path.read_text(encoding="utf-8"))
    board = json.loads(board_path.read_text(encoding="utf-8"))
    if not isinstance(board, dict):
        raise ValueError("board.json 顶层必须是对象")
    document = LayoutEvidenceDocument.model_validate_json(evidence_path.read_text(encoding="utf-8"))
    if document.graph_digest != graph.graph_digest:
        raise ValueError("布局证据与统一图摘要不匹配")
    partition: c.ModulePartitionResult | None = None
    partition_path = directory / "partition.json"
    if partition_path.is_file():
        partition = c.ModulePartitionResult.model_validate_json(
            partition_path.read_text(encoding="utf-8")
        )
        if partition.graph_digest != graph.graph_digest:
            raise ValueError("布局分区与统一图摘要不匹配")
    return LayoutBundle(
        graph=graph, board=board, evidence=document.to_evidence(), partition=partition
    )


def write_layout_bundle(
    directory: Path,
    *,
    graph: c.UnifiedCircuitGraph,
    board: dict[str, object],
    evidence: LayoutEvidence,
    partition: c.ModulePartitionResult | None = None,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "graph.json").write_text(graph.model_dump_json(indent=2), encoding="utf-8")
    (directory / "board.json").write_text(
        json.dumps(board, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )
    (directory / "layout_evidence.json").write_text(
        LayoutEvidenceDocument.from_evidence(evidence).model_dump_json(indent=2),
        encoding="utf-8",
    )
    if partition is not None:
        (directory / "partition.json").write_text(
            partition.model_dump_json(indent=2), encoding="utf-8"
        )
    return directory
