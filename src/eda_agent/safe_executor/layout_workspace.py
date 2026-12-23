"""本地 Skill 使用的工程校验与布局支持。"""

from __future__ import annotations

import json
import os
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from eda_agent.eda_adapter.batch_move import LiveBoardSnapshot
    from eda_agent.eda_adapter.schematic import SchematicSnapshot

from eda_agent.eda_adapter.batch_local import project_fingerprint
from eda_agent.eda_adapter.cbb_live import _document_signature
from eda_agent.eda_adapter.offline import _unique
from eda_agent.eda_adapter.schematic import inspect_export

from . import lab_approval

Row = dict[str, Any]


def designated_parent(path: Path, *, local_root: Path | None = None) -> os.stat_result:
    """限定独立目录和规范路径。目录位置本身不授予任何写权限。"""
    if local_root is None:
        raise ValueError("必须指定本地工程目录")
    root = local_root
    if local_root is not None and path.parent.parent != local_root:
        raise ValueError("工作工程的上级目录与本次选择不一致")
    if not path.is_relative_to(root):
        root = Path.home() / "Documents" / "LCEDA-Pro" / "projects"
        if path.parent.parent != root:
            raise ValueError("指定目标不在工作区或本机默认工程根目录")
    if (
        not path.is_absolute()
        or not path.is_relative_to(root)
        or path.parent == root
        or path.resolve(strict=True) != path
        or path.name != path.parent.name + ".eprj3"
        or any(
            s.casefold()
            in {
                "..",
                ".git",
                "evidence",
                "execution",
                "lab_projects",
                "copy_projects",
                "temp",
            }
            or ":" in s
            for s in path.relative_to(root).parts
        )
    ):
        raise ValueError("首次登记仅限工作区内独立测试或工作工程，禁止接管保留目录")
    for directory in path.parents:
        lab_approval._directory(directory)
    return lab_approval._directory(path.parent.parent)


def check_local_root(path: Path, environment: Row) -> None:
    if "skill_home" in environment:
        base = path.parent.parent
        home = Path(environment["skill_home"])
        if str(base) not in environment["roots"] and base.parent != home / "boards":
            raise ValueError("仅允许已登记目录下的工作工程或本次新建的独立工程")
        designated_parent(path, local_root=base)
        return
    raise ValueError("缺少本地 Skill 上下文")


def observe_workspace(
    path: Path,
    environment: Row,
    current: SchematicSnapshot,
    *,
    include_drc: bool = False,
) -> LiveBoardSnapshot:
    from .batch_local_executor import _backend
    from .historical_source import _meta, host_pcbs

    check_local_root(path, environment)
    (pcb,) = host_pcbs(current.documents)
    board = _meta(pcb)["board"]
    owners = [o for o in current.owners if o.board == board]
    (schematic,) = {o.schematic for o in owners}
    if not schematic:
        raise ValueError("缺少唯一宿主原理图身份")
    backend = _backend()
    if "skill_home" in environment:
        from eda_agent.eda_adapter.batch_local import LocalBatchBackend

        backend = LocalBatchBackend(backend._client, Path(environment["skill_home"]))
    return backend.read_designated(
        path,
        environment,
        board=board,
        schematic=schematic,
        pcb=pcb.uuid,
        pages=tuple(sorted(o.page for o in owners)),
        source=current.archive_sha256,
        **({"include_drc": True} if include_drc else {}),
    )


def first_workspace(
    path: Path, source: Path, layout: Row, slug: str, name: str, environment: Row
) -> Row:
    """只读准备独立授权。归档须与当前分文件设计相同，不能按名称绑定。"""
    from .historical_source import folder_snapshot

    check_local_root(path, environment)
    if (
        path.parent.parent.name != slug
        or path.stem != name
        or layout.get("continuation")
        or source.is_relative_to(path.parent)
        or source.suffix.lower() != ".epro2"
        or environment["mode"] not in ("OFFLINE", "HALF_OFFLINE")
    ):
        raise ValueError("首次原位目标、模式或来源不合规")
    disk = project_fingerprint(path, designated=True)
    data = json.loads(path.read_text("utf-8-sig"), object_pairs_hook=_unique)
    if (
        data.get("name") != name
        or data.get("format") != "folder"
        or not environment["offline_principal"]
        and data.get("owner_uuid") != environment["account_uuid"]
    ):
        raise ValueError("工作工程名称、格式或账号不匹配")
    current = folder_snapshot(path)
    snapshot = inspect_export(source.read_bytes(), max_bytes=64 << 20)
    # 分文件格式的板元数据可仅存于清单。只允许唯一宿主，无嵌套定义板。
    boards = [d for d in snapshot.documents if d.kind == "BOARD"]
    if (
        len(boards) != 1
        or set(data["profile"]["boards"]) != {boards[0].uuid}
        or len(data["profile"]["pcbs"]) != 1
        or layout["pcb_doc_uuid"] not in data["profile"]["pcbs"]
        or snapshot.archive_sha256 != layout["archive_sha256"]
    ):
        raise ValueError("工作工程与来源主板身份不符")
    has_board = any(c.kind == "BOARD" for c in current.documents)
    expected = tuple(d for d in snapshot.documents if d.kind != "BOARD" or has_board)
    if _document_signature(current.documents) != _document_signature(expected):
        # 分文件与原生归档的图页 Y 轴、占位记录和删除历史可能不同。
        # 不删字段或容差比较，独立重开同一现场并逐文档对比两份原生导出。
        if has_board:
            raise ValueError("现场文档与只读归档不一致")
        online = observe_workspace(path, environment, current)
        live = inspect_export(online.archive_bytes or b"", max_bytes=64 << 20)
        if _document_signature(live.documents) != _document_signature(snapshot.documents):
            raise ValueError("现场文档与只读归档不一致")
    if disk != project_fingerprint(path, designated=True):
        raise ValueError("现场文档与只读归档不一致或磁盘变化")
    return dict(
        designated=True,
        project_uuid=sha256(str(path.parent).encode()).hexdigest(),
        account_uuid=environment["account_uuid"],
        mode=environment["mode"],
        copy=False,
        disk=disk,
        folder_sha256=current.archive_sha256,
    )
