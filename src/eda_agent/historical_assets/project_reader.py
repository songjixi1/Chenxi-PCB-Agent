"""工程清单、归档与统一图的只读校验，供 CLI 和初始布局共用。"""

from __future__ import annotations

from pathlib import Path

import contracts as c

from .models import ProjectFormat
from .project_parser import (
    MinedComponent,
    MinedProject,
    detect_project_candidate,
    folder_layout,
    folder_members,
    parse_project_path,
)

_READABLE = {
    ProjectFormat.EPRO2_ARCHIVE,
    ProjectFormat.EPRO2_BACKUP_ZIP,
    ProjectFormat.EPRJ3_FOLDER,
}


def read_project(source: str | Path, *, layout_contacts: bool = False) -> MinedProject:
    """接受归档、备份或本地清单。目录必须唯一指向一个清单。"""
    path = Path(source).resolve(strict=True)
    if path.is_dir():
        manifests = list(path.glob("*.eprj3"))
        if len(manifests) != 1:
            raise ValueError("请指定唯一的 .eprj3 本地清单或 .epro2 归档")
        path = manifests[0]
    fmt = detect_project_candidate(path)
    if fmt not in _READABLE:
        raise ValueError("请提供只读 .epro2、工程备份 .zip 或 .eprj3 本地清单")
    project = parse_project_path(path, format_hint=fmt, layout_contacts=layout_contacts)
    if fmt == ProjectFormat.EPRJ3_FOLDER:
        manifest = project.extras["manifest"]
        if not any(
            isinstance(manifest.get(key), str) and manifest[key].strip() for key in ("name", "uuid")
        ):
            raise ValueError("本地工程清单缺少名称或身份")
    return project


def read_graph(source: str | Path) -> c.UnifiedCircuitGraph:
    """图契约和归档派生图仅用于分析。不可把历史图当作真机核实的图板证据。"""
    path = Path(source)
    if path.suffix.lower() == ".json":
        graph = c.UnifiedCircuitGraph.model_validate_json(path.read_text(encoding="utf-8-sig"))
        if graph.graph_digest != c.canonical_digest(graph):
            raise ValueError("统一电路图摘要与内容不符")
        return graph
    project = read_project(path)
    if project.format == ProjectFormat.EPRJ3_FOLDER and project.pcb_count:
        return folder_layout(Path(project.path))[1]
    return _verified_graph(project)


def read_layout_circuit(
    source: str | Path,
) -> tuple[c.UnifiedCircuitGraph, tuple[MinedComponent, ...]]:
    """同一次归档解析同时提供图和带双端、器件类别的成员。"""
    # 布局专用的浮点端点复核不得改变历史资产归属、原始接触状态和提取判定。
    project = read_project(source, layout_contacts=True)
    if project.format == ProjectFormat.EPRJ3_FOLDER and project.pcb_count:
        board, graph = folder_layout(Path(project.path), layout_contacts=True)
        return graph, folder_members(Path(project.path), board)
    return _verified_graph(project), project.components


def _verified_graph(project: MinedProject) -> c.UnifiedCircuitGraph:
    if project.graph is None:
        raise ValueError("未取得工程连通图，请提供完整归档。" + "；".join(project.errors[:3]))
    if (
        project.errors
        or not project.schematic_count
        or project.extras["skipped_sheets"]
        or (project.diagnostics and project.diagnostics.malformed_records_skipped)
    ):
        raise ValueError("归档缺少完整图页或含损坏记录，请先查看工程摘要并重新提供完整归档")
    if (
        project.extras.get("host_pcb_count", project.pcb_count) != 1
        or not project.extras["host_pcb"]
    ):
        raise ValueError("请提供仅含一块宿主主板的工程归档")
    return project.graph
