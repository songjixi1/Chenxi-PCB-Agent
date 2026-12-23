"""历史模块的离线 CBB 提取服务：只读源归档，输出到独立新目录。

该服务调用既有离线 CBB 裁切引擎，不启动 EDA 会话、不写个人库、不实例化目标工程。
目标工程实例化仍需真实人工授权、SafeExecutor 预检与执行器验收。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from eda_agent.safe_executor.offline_extraction import (
    OfflineCbbBatch,
    inspect_module_source,
    list_standalone_modules,
    load_standalone_module,
    pack_standalone_module,
    prepare_partition_bundle,
    read_preview_source,
    review_standalone_module,
)

from .models import CircuitAsset, OwnershipBinding, ProjectFormat
from .storage import atomic_write_json

__all__ = [
    "CbbExtractionResult",
    "extract_asset_cbb",
    "inspect_module_source",
    "list_standalone_modules",
    "load_standalone_module",
    "pack_standalone_module",
    "preview_partition_module",
    "review_standalone_module",
]

_SAFE_FILE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True, slots=True)
class CbbExtractionResult:
    archive_path: Path
    manifest_path: Path
    audit_path: Path
    archive_sha256: str
    cbb_uuid: str


def _safe_file_name(value: str) -> str:
    return _SAFE_FILE.sub("_", value).strip("_") or "asset"


def extract_asset_cbb(
    asset: CircuitAsset,
    *,
    output_dir: Path,
    library_root: Path | None = None,
    force: bool = False,
) -> CbbExtractionResult:
    """从历史归档离线提取独立 CBB `.epro2`，写入新的时间戳目录。"""
    if asset.provenance.source_format not in (
        ProjectFormat.EPRO2_ARCHIVE,
        ProjectFormat.EPRO2_BACKUP_ZIP,
    ):
        raise ValueError("该来源格式不能由离线 CBB 引擎直接裁切；需要导出 .epro2 后再试")
    source = Path(asset.provenance.source_path)
    if not source.is_file():
        raise ValueError(f"源工程文件不存在：{source}")
    pcb = asset.pcb_reference
    if asset.source_sha256 != asset.provenance.source_sha256 or (
        pcb.archive_sha256 != asset.source_sha256
    ):
        raise ValueError("资产、溯源记录与 PCB 引用的来源 SHA-256 不一致")
    if not pcb.board_uuid or not pcb.host_pcb_doc_uuid:
        raise ValueError("资产缺少源板或宿主 PCB 文档身份")
    if sorted(asset.member_uids) != sorted(c.unique_id for c in asset.components):
        raise ValueError("资产成员 UID 与器件记录不一致")
    # 资产自身的反证不能被一次新解析覆盖。没有标记也必须由执行器重读源归档。
    for evidence in asset.evidence:
        conflicts = evidence.details.get("source_conflicts")
        if conflicts:
            raise ValueError(f"图板证据冲突，资产含未解决的来源差异：{conflicts}")
    pending = {
        component.unique_id
        for component in asset.components
        if component.attributes.get("historical.ownership")
        in ("PENDING", "CANDIDATE_LOW_CONFIDENCE")
    }
    pending.update(
        str(item.details["component_unique_id"])
        for item in asset.evidence
        if item.details.get("resolution_status") == "PENDING"
        and item.details.get("component_unique_id") in asset.member_uids
    )
    if pending:
        raise ValueError(f"资产成员存在未裁定歧义器件：{sorted(pending)}")
    root = output_dir.resolve()
    source_dir = source.resolve().parent
    if root == source_dir or source_dir in root.parents or root in source_dir.parents:
        raise ValueError("拒绝输出到历史源工程目录或其上级目录；请选择独立输出目录")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    target = root / f"{_safe_file_name(asset.name)}_{stamp}"
    if target.exists() and not force:
        raise ValueError(f"目标目录已存在，拒绝覆盖：{target}（可传 --force）")
    designators = sorted(component.designator for component in asset.components)
    anchor_uid = asset.pcb_reference.anchor_uid
    anchor = next(
        (
            component.designator
            for component in asset.components
            if component.unique_id == anchor_uid
        ),
        None,
    )
    if anchor_uid is not None and anchor is None:
        raise ValueError("资产锚点 UID 不在模块成员中")
    archive_path = target / f"{_safe_file_name(asset.name)}.epro2"
    batch = OfflineCbbBatch(target, library_root=library_root)
    bundle = batch.prepare(
        source,
        archive_path=archive_path,
        expected_sha256=asset.source_sha256,
        expected_asset=asset,
        expected_ownership=asset.provenance.ownership,
        expected_board_uuid=pcb.board_uuid,
        expected_pcb_doc_uuid=pcb.host_pcb_doc_uuid,
        expected_members={c.designator: c.unique_id for c in asset.components},
        cbb_name=asset.name,
        component_designators=designators,
        anchor_designator=anchor,
        description=f"由历史资产 {asset.asset_id} 离线提取；质量等级 {asset.quality_level.value}",
    )
    batch.write_archives()
    manifest_path = target / f"{_safe_file_name(asset.name)}_manifest.json"
    atomic_write_json(manifest_path, bundle.manifest)
    audit_path = target / "extraction_audit.json"
    audit = {
        "asset_id": asset.asset_id,
        "asset_name": asset.name,
        "asset_version": bundle.manifest["asset_version"],
        "source_project": asset.source_project,
        "source_path": str(source),
        "source_sha256": asset.source_sha256,
        "output_archive": str(archive_path),
        "output_archive_sha256": bundle.archive_sha256,
        "cbb_uuid": bundle.cbb_uuid,
        "member_designators": designators,
        "anchor_designator": anchor,
        "quality_level": asset.quality_level.value,
        "validation_status": asset.validation_status.value,
        "offline_extraction": True,
        "ownership": bundle.manifest.get("ownership"),
        "note": "离线 CBB 归档提取完成；未修改源工程、未实例化目标工程、未经电气验证",
    }
    atomic_write_json(audit_path, audit)
    return CbbExtractionResult(
        archive_path=archive_path,
        manifest_path=manifest_path,
        audit_path=audit_path,
        archive_sha256=bundle.archive_sha256,
        cbb_uuid=bundle.cbb_uuid,
    )


def preview_partition_module(
    library_root: Path, project_id: str, module_id: str, expected: OwnershipBinding
) -> dict[str, Any]:
    """从库索引定位来源，拒绝来自页面的自选成员、归档路径或已裁定分区。"""
    if expected.project_id != project_id:
        raise ValueError("预览与归属版本的工程身份不一致")
    project, part, binding = read_preview_source(library_root, expected, module_id)
    bundle = prepare_partition_bundle(project, part, module_id, library_root, binding)
    result = bundle.manifest["local_readback"]
    return {
        "binding": binding.model_dump(mode="json"),
        "module_id": module_id,
        "readback": result,
        "write_authorized": False,
        "electrically_verified": False,
        "scope": "仅验证内存产物与来源的局部映射，未生成工程文件或写许可",
    }
