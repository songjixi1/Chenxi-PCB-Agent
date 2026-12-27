"""核实明确指定的独立工作工程，首次登记和回执续写共用现场保护。"""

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

from . import human_signer, lab_approval
from . import stage1_ledger as ledger

Row = dict[str, Any]


def _refresh_layout(
    path: Path,
    source: Path,
    layout: Row,
    receipt: Row,
    ref: Row,
    index: Path,
    *,
    relayout: bool = False,
) -> Row:
    """同一已登记主板重新取证。保留图页编辑和原有丝印，禁止借机替换主板。"""
    from .historical_source import read_layout_board

    if index != path or not index.is_absolute() or layout.get("continuation"):
        raise ValueError("现场重取仅允许回执登记的同一路径及普通布局")
    previous = Path(receipt["receipt_file"]).with_name("reopened.epro2")
    if not previous.resolve(strict=True).is_relative_to(ledger.ROOT / ".work/evidence"):
        raise ValueError("上次验收归档来源不合规")
    old, fresh, disk = (read_layout_board(f) for f in (previous, source, path))
    if (
        old["archive_sha256"] != receipt["reopened_archive_sha256"]
        or fresh["archive_sha256"] != layout["archive_sha256"]
        or any(b["pcb_doc_uuid"] != ref["pcb_doc_uuid"] for b in (old, fresh, disk))
    ):
        raise ValueError("上次验收、现场归档或主板身份不一致")
    for key in ("outline", "outline_verified", "routing_summary", "nets", "board_strings"):
        if not old[key] == fresh[key] == disk[key]:
            raise ValueError(f"主板字段变化，不能仅续写布局，字段 {key}")
    if fresh["components"] != disk["components"]:
        raise ValueError("分文件与重新导出的现场器件不一致")

    def components(board: Row) -> Row:
        items = {
            p["uid"]: {k: v for k, v in p.items() if k != "silkscreen"} for p in board["components"]
        }
        if not items or len(items) != len(board["components"]):
            raise ValueError("器件身份不唯一")
        return items

    changes = {}
    if relayout:
        from .layout_rebase import verify_relayout

        changes["relayout"] = verify_relayout(previous, source, old, fresh, layout)
    elif components(old) != components(fresh):
        raise ValueError("历史器件、接网、封装、锁定或位姿有变化")
    return dict(
        prior_archive_sha256=old["archive_sha256"],
        folder_sha256=disk["archive_sha256"],
        expected_sha256=receipt["verification"]["endpoints"]["expected_sha256"],
        **changes,
    )


def resolve_workspace(
    key: str,
    source: Path,
    layout: Row,
    slug: str,
    name: str,
    *,
    refresh_index: Path | None = None,
    relayout: bool = False,
) -> tuple[Path, Row]:
    """路径、账号和设计身份全部来自台账，调用方只提交上次回执编号。"""
    journal = ledger.ExecutionJournal(readonly=True)
    state = journal.inspect(key)
    if state["frozen"] or state["state"] not in ledger.ACCEPTED:
        raise ValueError("工作工程未验收或已冻结")
    history = state["history"]
    approved = history["reserved"]
    ref = history["bound"]
    receipt = history[state["state"]]["receipt"]
    project = ledger.target(ref["project_uuid"])
    path = Path(ref["local_project_path"])
    is_copy = path.parent.parent.parent.name == "copy_projects"
    designated = approved["baseline"].get("writeback", {}).get("designated")
    if designated:
        designated_parent(path)
        current = project_fingerprint(path, designated=True)
        if any(
            current[k] != approved["baseline"]["writeback"]["disk"][k] for k in ("folder", "slot")
        ):
            raise ValueError("指定工作工程目录已更换")
    else:
        lab_approval.local_parent(path, copy=is_copy, occupied=True)
    continuation = layout.get("continuation", {})
    if (
        approved["domain"] not in (human_signer.DOMAIN, lab_approval.MODEL_DOMAIN)
        or not (ledger.local_layout(approved) or approved.get("standalone"))
        or ref["local_mode"] not in ("OFFLINE", "HALF_OFFLINE")
        or path.parent.parent.name != slug
        or path.stem != name
        or ref["friendly_name"] != name
        or source.is_relative_to(path.parent if designated else path.parent.parent)
        or (
            refresh_index is None and receipt["reopened_archive_sha256"] != layout["archive_sha256"]
        )
        or (refresh_index is not None and (not designated or not ledger.local_layout(approved)))
        or ref["pcb_doc_uuid"] != layout["pcb_doc_uuid"]
        or (state["state"] == ledger.SYNC_DONE) != bool(continuation)
        or (continuation and continuation["receipt_id"] != key)
    ):
        raise ValueError("工作工程与上次验收的归档、阶段或目标不一致")
    reconciled = journal.require_latest(key, project)
    if relayout and refresh_index is None:
        raise ValueError("重排必须重新读取现场")
    refresh = (
        {}
        if refresh_index is None
        else _refresh_layout(path, source, layout, receipt, ref, refresh_index, relayout=relayout)
    )
    return path, dict(
        **refresh,
        **({"reconciled_before_write": reconciled} if reconciled else {}),
        **({"designated": designated} if designated else {}),
        receipt_id=key,
        project_uuid=project,
        account_uuid=ref["account_uuid"],
        mode=ref["local_mode"],
        copy=is_copy,
        disk=project_fingerprint(path, designated=bool(designated)),
    )


def designated_parent(path: Path, *, local_root: Path | None = None) -> os.stat_result:
    """限定独立目录和规范路径。目录位置本身不授予任何写权限。"""
    root = local_root or lab_approval._PROJECT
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
            in {"..", ".git", "evidence", "execution", "lab_projects", "copy_projects", "temp"}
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
    designated_parent(path)
    if not path.is_relative_to(lab_approval._PROJECT) and not any(
        Path(r) == path.parent.parent for r in environment["roots"]
    ):
        raise ValueError("指定目标不在当前客户端已登记的本地根目录")


def observe_workspace(
    path: Path, environment: Row, current: SchematicSnapshot, *, include_drc: bool = False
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


def check_available(doc: Row) -> None:
    """首次可在空台账上准备，无需预先创建或改动台账。"""
    if ledger.DB.exists() or ledger.DB.with_suffix(".initialized").exists():
        ledger.ExecutionJournal(readonly=True).check_pending(doc)
    elif not ledger.first_writeback(doc):
        raise ValueError("缺少工作工程历史台账")
