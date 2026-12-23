"""历史模块归属复核。只持久化本地设计裁定，不产生工程写许可。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from pydantic import Field

import contracts as c
from eda_agent.circuit_graph.source_guard import relevant_pending, require_consistent_source
from eda_agent.module_engine import partition_modules
from eda_agent.module_engine.decision_history import DecisionHistory, DecisionState
from eda_agent.module_engine.secondary_review import reviewed_partition

from .models import OwnershipBinding, ProjectFormat, ProjectParseStatus
from .project_parser import MinedProject, parse_project_path
from .scanner import load_project_index
from .storage import ensure_safe_name


class OwnershipSubmission(c.ContractModel):
    """只接受基线和裁定条目。来源、图、模块成员、结论均由后端重新计算。"""

    expected: OwnershipBinding
    decisions: list[dict[str, Any]] = Field(min_length=1)


def _history(root: Path, project: MinedProject) -> DecisionHistory:
    # 路径由后端确定，客户端不能传入历史数据库位置或任意分区。
    directory = root.resolve() / "ownership"
    path = directory / f"{ensure_safe_name(project.project_id)}-{project.sha256}.sqlite3"
    if directory.resolve() != directory or path.resolve() != path or path.is_symlink():
        raise ValueError("裁定记录必须位于当前库的独立目录")
    return DecisionHistory(path)


def _binding(project: MinedProject, state: DecisionState) -> OwnershipBinding:
    if not project.board_uuid or not project.pcb_doc_uuid:
        raise ValueError("源板或宿主 PCB 缺少身份，不能绑定归属")
    return OwnershipBinding(
        project_id=project.project_id,
        source_sha256=project.sha256,
        board_uuid=project.board_uuid,
        pcb_doc_uuid=project.pcb_doc_uuid,
        graph_digest=state.partition.graph_digest,
        base_partition_digest=state.base_partition_digest,
        partition_digest=state.partition.partition_digest,
        revision=state.revision,
        head_digest=state.head_digest,
    )


def load_ownership(
    project: MinedProject,
    base: c.ModulePartitionResult,
    library_root: Path,
    *,
    expected: OwnershipBinding | None = None,
    report: dict[str, dict[str, Any]] | None = None,
) -> tuple[c.ModulePartitionResult, OwnershipBinding]:
    """从新解析的快照重放。只要调用者绑定过版本，就不允许自动切换新旧版本。"""
    graph = project.graph
    if (
        graph is None
        or graph.provenance.archive_sha256 != project.sha256
        or graph.project.board_uuid != project.board_uuid
        or graph.project.primary_pcb_doc_uuid != project.pcb_doc_uuid
        or graph.graph_digest != base.graph_digest
    ):
        raise ValueError("源图、板身份或原始分区不匹配")
    state = _history(library_root, project).read(
        graph,
        base,
        expected_revision=expected.revision if expected else None,
        expected_head_digest=expected.head_digest if expected else None,
    )
    # 只对重放后的剩余项复核。自动结果不占用人工版本号，原始哈希链保持可重放。
    state = replace(state, partition=reviewed_partition(graph, state.partition, report=report))
    actual = _binding(project, state)
    if expected is not None and expected != actual:
        raise ValueError("归属版本或源图已变化，请重新核对")
    return state.partition, actual


def read_indexed_source(library_root: Path, project_id: str) -> MinedProject:
    """仅按库内工程 ID 定位，禁止同名命中、错板、陈旧索引或宽容解析后直接裁定。"""
    matches = [item for item in load_project_index(library_root) if item.project_id == project_id]
    if len(matches) != 1:
        raise ValueError("需要当前扫描索引中唯一的工程 ID")
    index = matches[0]
    if index.format not in (ProjectFormat.EPRO2_ARCHIVE, ProjectFormat.EPRO2_BACKUP_ZIP):
        raise ValueError("归属复核仅支持具有双侧证据的历史归档")
    project = parse_project_path(Path(index.path), format_hint=index.format)
    if index.sha256 != project.sha256 or project_id != project.project_id:
        raise ValueError("原始归档与工程索引不一致，请重新扫描")
    if (
        project.parse_status != ProjectParseStatus.OK
        or project.pcb_count != 1
        or project.graph is None
        or project.extras.get("project2", {}).get("cbb_project")
    ):
        raise ValueError("归属复核要求单一宿主板和完整解析结果")
    return project


def review_ownership(
    library_root: Path,
    project_id: str,
    *,
    submission: OwnershipSubmission | None = None,
    reviewer: str | None = None,
) -> dict[str, Any]:
    """读取待裁定集合，或按版本追加人工提供的裁定。返回可直接展示的结构化结果。"""
    project = read_indexed_source(library_root, project_id)
    graph = project.graph
    if graph is None:
        raise ValueError("缺少归属复核所需的源图")
    base = partition_modules(graph)
    report: dict[str, dict[str, Any]] = {}
    part, binding = load_ownership(
        project,
        base,
        library_root,
        expected=submission.expected if submission else None,
        report=report,
    )
    if submission is not None:
        if not reviewer or not reviewer.strip():
            raise ValueError("提交归属裁定必须提供复核人")
        pending = {a.component_unique_id for a in part.ambiguous_components}
        if any(
            not isinstance(row.get("component_unique_id"), str)
            or row["component_unique_id"] not in pending
            for row in submission.decisions
        ):
            raise ValueError("裁定器件不在当前待裁定范围内")
        history = _history(library_root, project)
        raw = history.read(
            graph,
            base,
            expected_revision=binding.revision,
            expected_head_digest=binding.head_digest,
        )
        state = history.append(
            graph,
            base,
            expected_revision=binding.revision,
            expected_head_digest=binding.head_digest,
            expected_partition_digest=raw.partition.partition_digest,
            reviewer=reviewer,
            decisions=submission.decisions,
        )
        report.clear()
        effective = replace(state, partition=reviewed_partition(graph, state.partition))
        part, binding = load_ownership(
            project, base, library_root, expected=_binding(project, effective), report=report
        )
    elif reviewer is not None:
        raise ValueError("只读复核不接受复核人参数")
    modules = []
    for module in part.modules:
        reason = None
        try:
            require_consistent_source(graph, module.member_component_ids, part)
        except ValueError as exc:
            reason = str(exc)
        modules.append(
            {
                "module_id": module.module_id,
                "anchors": module.anchor_component_ids,
                "members": module.member_component_ids,
                "internal_nets": module.internal_nets,
                "boundary_nets": module.boundary_nets,
                "source_blocker": reason,
                "pending_ids": sorted(relevant_pending(graph, module.member_component_ids, part)),
            }
        )
    return {
        "binding": binding.model_dump(mode="json"),
        "secondary_review": report,
        "reviewer_verified": False,
        "write_authorized": False,
        "modules": modules,
        "pending": [item.model_dump(mode="json") for item in part.ambiguous_components],
        "resolved": [item.model_dump(mode="json") for item in part.resolved_ambiguity_history],
        "shared": part.shared_component_ids,
        "unassigned": part.unassigned_component_ids,
        "issues": [item.model_dump(mode="json") for item in graph.coverage.preexisting_issues],
        "scope": "仅离线归属复核与局部源范围预检，未授权提取、写入或电气签核",
    }
