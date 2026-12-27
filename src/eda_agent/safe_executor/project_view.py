"""只读预览本地实验工程、工作副本和已验收的指定工程。"""

import stat
from hashlib import sha256
from pathlib import Path
from typing import Any

from eda_agent.eda_adapter import _live_scope
from eda_agent.eda_adapter.client import detect

from . import stage1_ledger
from .lab_approval import _directory


def validated_local_project(source: Path) -> Path:
    """仅接受无链接的受控清单，指定工程须从最近的验收恢复目标。"""
    return _validated_project(source, None)


def _check_reconciliation(path: Path, state: dict[str, Any], receipt_id: str) -> None:
    """仅核对已独立重开的现场，保留拒绝结论，不能用于续写。"""
    from .historical_source import read_layout_board

    if (
        not receipt_id
        or state["receipt_id"] != receipt_id
        or not state["frozen"]
        or state["state"] != "REJECTED"
    ):
        raise ValueError("对账预览仅接受最近已冻结的拒绝回执")
    history = state["history"]
    plan = history["reserved"]
    receipt = history["REJECTED"]["receipt"]
    check = receipt["verification"]
    poses = check.get("pose_evidence") or {}
    if (
        not stage1_ledger.local_layout(plan)
        or receipt["verdict"] != "FAILED_READBACK"
        or receipt["local_project_path"] != str(path)
        or check.get("netlists_unchanged") is not True
        or check.get("netlist_review", {}).get("passed") is not True
        or poses.get("issue_count") != 0
        or poses.get("archive_issue")
        or poses.get("canvas_component_count") != plan["move_count"]
        or poses.get("canvas_silk_count") != plan["silk_count"]
    ):
        raise ValueError("对账预览缺少一致的布局、网表或重开证据")
    archive = Path(receipt["receipt_file"]).with_name("reopened.epro2")
    if (
        not archive.is_relative_to(stage1_ledger.ROOT / ".work/evidence")
        or archive.resolve(strict=True) != archive
    ):
        raise ValueError("对账归档路径异常")
    reopened, current = map(read_layout_board, (archive, path))
    # 归档名、载体摘要和本地分文件重复库的合并诊断不属于主板数据。
    metadata = {"archive_sha256", "project_name", "merged_resources"}
    if (
        reopened["archive_sha256"] != receipt["reopened_archive_sha256"]
        or reopened["pcb_doc_uuid"] != history["bound"]["pcb_doc_uuid"]
        or {k: v for k, v in reopened.items() if k not in metadata}
        != {k: v for k, v in current.items() if k not in metadata}
    ):
        raise ValueError("对账归档摘要或现场主板已改变")


def _validated_project(source: Path, receipt_id: str | None) -> Path:
    root = stage1_ledger.ROOT
    path = source.absolute()
    work = root / ".work"
    if path.suffix.lower() != ".eprj3" or not any(
        path.is_relative_to(work / name) for name in ("lab_projects", "copy_projects")
    ):
        from eda_agent.eda_adapter.batch_local import project_fingerprint

        from .historical_source import _meta, folder_snapshot, host_pcbs
        from .layout_workspace import designated_parent

        if not stage1_ledger.DB.is_file() or not path.is_file():
            raise ValueError("只允许实验、副本或已验收的指定工作工程")
        designated_parent(path)
        uid = sha256(str(path.parent).encode()).hexdigest()
        journal = stage1_ledger.ExecutionJournal(readonly=True)
        state = journal.latest_workspace(uid)
        history = state["history"]
        if receipt_id is None and state["frozen"]:
            raise ValueError("指定工作工程已冻结")
        base = history["reserved"]["baseline"]
        snapshot = folder_snapshot(path)
        (pcb,) = host_pcbs(snapshot.documents)
        disk = project_fingerprint(path, designated=True)
        if (
            not base.get("writeback", {}).get("designated")
            or any(disk[k] != base["writeback"]["disk"][k] for k in ("folder", "slot"))
            or _meta(pcb)["board"] != base["board_uuid"]
            or sorted(o.page for o in snapshot.owners) != base["page_uuids"]
            or {o.schematic for o in snapshot.owners} != {base["schematic_uuid"]}
            or base["local_project_path"] != str(path)
            or pcb.uuid != base["pcb_doc_uuid"]
        ):
            raise ValueError("指定工作工程登记与现场不符")
        if receipt_id is not None:
            _check_reconciliation(path, state, receipt_id)
            journal.require_latest(receipt_id, uid)
            if project_fingerprint(path, designated=True) != disk:
                raise ValueError("对账期间工程已变化")
        return path
    if receipt_id is not None:
        raise ValueError("对账预览仅限指定工作工程")
    try:
        parent = root
        for segment in path.relative_to(root).parts:
            if segment == ".." or ":" in segment:
                raise ValueError("本地工程路径不规范")
            _directory(parent)
            parent /= segment
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or path.resolve(strict=True) != path
        ):
            raise ValueError("只接受无链接的本地工程清单")
    except OSError as exc:
        raise ValueError("本地工程清单不存在或不可访问") from exc
    return path


def open_local_project(source: Path) -> dict[str, str]:
    """不接受自定义工作树、会话、脚本或在线工程标识。"""
    path = validated_local_project(source)
    _live_scope.open_view(detect(), stage1_ledger.ROOT, {}, index=path)
    return {"source": str(path), "message": "已打开原理图和主 PCB，已释放预览会话句柄"}


def open_reconciliation_view(source: Path, receipt_id: str) -> dict[str, str]:
    """只打开匹配指定拒绝回执的独立预览窗口，无保存、解冻或重试操作。"""
    if not receipt_id:
        raise ValueError("对账预览必须指定拒绝回执")
    path = _validated_project(source, receipt_id)
    _live_scope.open_view(detect(), stage1_ledger.ROOT, {}, index=path)
    return {
        "source": str(path),
        "receipt_id": receipt_id,
        "message": "已打开原理图和主 PCB 供只读对账，写入仍冻结",
    }
