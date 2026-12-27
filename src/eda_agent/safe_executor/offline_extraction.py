"""离线原生 CBB 提取。每个源只解析一次，整批核验通过后才允许创建输出目录。"""

from __future__ import annotations

import hashlib
from collections import Counter
from pathlib import Path
from typing import Any

import contracts as c
from eda_agent.circuit_graph.source_guard import require_consistent_source
from eda_agent.eda_adapter import cbb_archive
from eda_agent.eda_adapter.schematic import inspect_export
from eda_agent.historical_assets.asset_contract import AssetContract
from eda_agent.historical_assets.models import CircuitAsset, OwnershipBinding, ProjectParseStatus
from eda_agent.historical_assets.module_check import (
    EquivalenceRebindDecision,
    digest,
    evaluate_module,
)
from eda_agent.historical_assets.ownership import load_ownership, read_indexed_source
from eda_agent.historical_assets.project_parser import MinedProject, parse_epro2_payload
from eda_agent.module_engine import partition_modules

from . import standalone
from .asset_recheck import AssetRecheck
from .historical_source import historical_board, read_historical_board


def read_preview_source(
    root: Path, expected: OwnershipBinding, module_id: str
) -> tuple[MinedProject, c.ModulePartitionResult, OwnershipBinding]:
    """预览前重新绑定来源索引与分区版本。"""
    project = read_indexed_source(root, expected.project_id)
    if project.graph is None:
        raise ValueError("缺少预览所需的源图")
    part, binding = load_ownership(
        project, partition_modules(project.graph), root, expected=expected
    )
    return project, part, binding


def archive_sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def extract_generic_board_from_epro2(path: Path) -> dict[str, Any]:
    """重读提取归档，供离线封装和焊盘质量复核。"""
    return read_historical_board(path)


def schematic_pin_connections(path: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """重读提取归档的原理图端点与连线。"""
    return cbb_archive.schematic_pin_connections(path.read_bytes())


def _inspect_prepared_bundle(
    bundle: cbb_archive.ExtractedCbbBundle,
) -> tuple[dict[str, Any], dict[tuple[str, str], dict[str, Any]]]:
    """从内存产物重读 PCB 与原理图接触证据，不创建归档，也不据此签核。"""
    payload = bundle.archive_bytes
    sha = hashlib.sha256(payload).hexdigest()
    if sha != bundle.archive_sha256:
        raise ValueError("待复核的归档字节与裁切摘要不符")
    board = historical_board(
        inspect_export(payload, max_bytes=64 << 20),
        archive_sha256=sha,
        project_name=bundle.cbb_name,
    )
    return board, cbb_archive.schematic_pin_connections(payload)


def _verify_connections(
    bundle: cbb_archive.ExtractedCbbBundle,
    graph: c.UnifiedCircuitGraph,
    members: dict[str, str],
    renames: dict[str, str],
    private: set[str] | None = None,
) -> dict[str, Any]:
    """按焊盘实体、图页线组逐项核对。缺封装证据只允许展示，保留差异原值。"""
    board, schematic = _inspect_prepared_bundle(bundle)
    components = board["components"]
    if len(components) != len(members) or {x["des"]: x["uid"] for x in components} != members:
        raise ValueError("预览产物的 PCB 器件与源归档不一致")
    expected = {
        (x["source_designator"], number): net
        for x in bundle.manifest["members"]
        for number, net in x["expected_pin_nets"].items()
    }
    source_pads = Counter(
        (
            p.component_unique_id,
            p.pad_id,
            p.pad_number,
            renames.get(p.pcb_net, p.pcb_net) if p.pcb_net else p.pcb_net,
        )
        for p in graph.pads.values()
        if p.component_unique_id in members.values()
    )
    actual_pads = Counter(
        (x["uid"], p["id"], p["num"], p["net"]) for x in components for p in x["pads"]
    )
    if not source_pads or source_pads != actual_pads:
        raise ValueError("预览产物的焊盘身份、数量或网络与源板不一致")
    nets = {(x["des"], p["num"], p["net"]) for x in components for p in x["pads"]}
    if (
        nets != {(k[0], k[1], v) for k, v in expected.items()}
        or schematic.keys() != expected.keys()
    ):
        raise ValueError("预览的图页引脚、清单与焊盘网络无法逐项对应")
    rows = standalone.verify_pin_groups(schematic, expected, private)
    fields = ("des", "uid", "fp_instance_uuid", "fp_library_uuid", "fp_reference_conflict")
    return {
        "members": members,
        "pins": rows,
        "counts": dict(Counter(row["kind"] for row in rows)),
        "pad_count": source_pads.total(),
        "unverified_footprints": [
            {k: x[k] for k in fields}
            for x in components
            if not x["fp_verified"] or x["fp_reference_conflict"]
        ],
        "bytes": len(bundle.archive_bytes),
        "sha256": bundle.archive_sha256,
    }


class _Source:
    def __init__(
        self,
        path: Path,
        expected_sha256: str | None,
        library_root: Path | None,
        expected_ownership: OwnershipBinding | None,
        *,
        inspect_current: bool = False,
    ) -> None:
        self.payload = path.read_bytes()
        self.sha256 = hashlib.sha256(self.payload).hexdigest()
        if expected_sha256 is not None and self.sha256 != expected_sha256:
            raise ValueError(f"来源归档 SHA-256 已变化，拒绝提取：{path}")
        project = parse_epro2_payload(self.payload, path=str(path))
        graph = project.graph
        if (
            graph is None
            or project.parse_status != ProjectParseStatus.OK
            or project.pcb_count != 1
            or not project.board_uuid
            or not project.pcb_doc_uuid
            or project.extras.get("project2", {}).get("cbb_project")
            or graph.project.board_uuid != project.board_uuid
            or graph.project.primary_pcb_doc_uuid != project.pcb_doc_uuid
        ):
            raise ValueError("源归档缺少唯一、完整的宿主板身份，禁止提取 CBB")
        if project.sha256 != self.sha256 or graph.provenance.archive_sha256 != self.sha256:
            raise ValueError("解析工程、源图与来源归档 SHA-256 不一致")
        self.project = project
        self.graph = graph
        self.base = partition_modules(graph)
        self.partition = self.base
        self.library_root = library_root
        self.asset_check: AssetRecheck | None = None
        self.expected_ownership = expected_ownership
        self.ownership: OwnershipBinding | None = None
        if library_root is not None:
            self.partition, self.ownership = load_ownership(
                project, self.base, library_root, expected=expected_ownership
            )
            if not inspect_current and expected_ownership is None and self.ownership.revision:
                raise ValueError("库中已有归属裁定，旧资产或计划未绑定版本，请重新挖掘和规划")
        elif expected_ownership is not None:
            raise ValueError("缺少原资产库，无法复核归属裁定版本")

    def recheck_versions(self) -> None:
        # 同批次生成多个实例期间，其他页面可能已提交新裁定。
        if self.library_root is not None:
            load_ownership(self.project, self.base, self.library_root, expected=self.ownership)

        if self.asset_check is not None:
            self.asset_check.recheck()

    def check_members(self, designators: list[str]) -> dict[str, str]:
        selected = set(designators)
        if (
            not selected
            or len(selected) != len(designators)
            or any(not des or des.strip() != des for des in selected)
        ):
            raise ValueError("提取位号不得为空、重复或带首尾空格")
        pages = {page.page_uuid: page.board_uuid for page in self.project.pages}
        members: dict[str, str] = {}
        for component in self.project.components:
            des, uid = component.designator, component.unique_id
            if des not in selected:
                continue
            if (
                des in members
                or component.uid_from_pcb_primitive_fallback
                or not uid.strip()
                or uid not in self.graph.components
                or self.graph.components[uid].designator != des
                or len(component.schematic_refs) != 1
                or pages.get(component.schematic_refs[0][0]) != self.project.board_uuid
            ):
                raise ValueError(f"源器件 {des} 的 UID 或图板归属不唯一")
            members[des] = uid
        if selected != members.keys() or len(set(members.values())) != len(selected):
            raise ValueError("源归档位号与 UID 缺失或无法一一对应")
        return members


def inspect_module_source(
    path: Path, library_root: Path
) -> tuple[
    MinedProject, c.ModulePartitionResult, OwnershipBinding, dict[tuple[str, str], dict[str, Any]]
]:
    """只读核验可获取最新版本。封装必须重新绑定此版本和同一源快照。"""
    origin = _Source(
        path.resolve(strict=True), None, library_root.resolve(), None, inspect_current=True
    )
    if origin.ownership is None:
        raise ValueError("缺少模块归属版本")
    return (
        origin.project,
        origin.partition,
        origin.ownership,
        cbb_archive.schematic_pin_connections(origin.payload),
    )


class OfflineCbbBatch:
    """校验、裁切共用不可变源字节，避免二次按路径打开导致源图和实际裁切对象错配。"""

    def __init__(self, output_dir: Path | None, *, library_root: Path | None = None) -> None:
        self._library_root = library_root.resolve() if library_root else None
        self._output_dir = output_dir.resolve() if output_dir is not None else None
        self._sources: dict[Path, _Source] = {}
        self._archives: dict[Path, bytes] = {}
        self._closed = False

    def prepare(
        self,
        source: Path,
        *,
        archive_path: Path | None,
        cbb_name: str,
        component_designators: list[str],
        anchor_designator: str | None,
        description: str,
        net_renames: dict[str, str] | None = None,
        expected_sha256: str | None = None,
        expected_ownership: OwnershipBinding | None = None,
        expected_members: dict[str, str] | None = None,
        expected_asset: CircuitAsset | None = None,
        expected_contract: AssetContract | None = None,
        expected_board_uuid: str | None = None,
        expected_pcb_doc_uuid: str | None = None,
    ) -> cbb_archive.ExtractedCbbBundle:
        if self._closed:
            raise ValueError("离线提取批次已失败或结束")
        # 任意异常都让整批失效，调用方即使捕获异常也无法继续输出早先暂存的成员。
        self._closed = True
        path = source.resolve(strict=True)
        if (archive_path is None) != (self._output_dir is None):
            raise ValueError("内存预览与文件输出模式不可混用")
        target = None
        if archive_path is not None:
            target = archive_path.resolve()
            if (
                target.parent != self._output_dir
                or target.suffix.lower() != ".epro2"
                or target in self._archives
                or target.exists()
                or archive_path.is_symlink()
            ):
                raise ValueError(f"CBB 输出路径越界、重复或已占用：{target}")
        if path not in self._sources:
            self._sources[path] = _Source(
                path, expected_sha256, self._library_root, expected_ownership
            )
        origin = self._sources[path]
        if origin.expected_ownership != expected_ownership:
            raise ValueError("同一来源的归属版本不一致，拒绝混合提取")
        if expected_sha256 is not None and expected_sha256 != origin.sha256:
            raise ValueError(f"同一来源归档的 SHA-256 不一致：{source}")
        if (
            expected_board_uuid is not None and expected_board_uuid != origin.project.board_uuid
        ) or (
            expected_pcb_doc_uuid is not None
            and expected_pcb_doc_uuid != origin.project.pcb_doc_uuid
        ):
            raise ValueError("资产的源板或宿主 PCB 文档身份与归档不一致")
        members = origin.check_members(component_designators)
        if expected_members is not None and expected_members != members:
            raise ValueError("计划或资产的位号与 UID 映射不匹配源归档")
        require_consistent_source(origin.graph, members.values(), origin.partition)
        verified = None
        if expected_asset is not None or expected_contract is not None:
            if origin.asset_check is None:
                origin.asset_check = AssetRecheck(
                    origin.project, origin.library_root, origin.expected_ownership
                )
            verified = origin.asset_check.check(
                expected_asset, expected_contract, members, anchor_designator
            )
        bundle = cbb_archive.extract_native_cbb_from_epro2(
            path,
            source_payload=origin.payload,
            cbb_name=cbb_name,
            component_designators=component_designators,
            anchor_designator=anchor_designator,
            net_renames=net_renames,
            description=description,
        )
        manifest = bundle.manifest
        if origin.ownership is not None:
            manifest["ownership"] = origin.ownership.model_dump(mode="json")
        if verified is not None:
            manifest["asset_version"] = {
                "asset_id": verified.asset_id,
                "revision": verified.asset_revision,
                "content_digest": verified.asset_content_digest,
                "contract_digest": verified.contract_digest,
            }
        actual = manifest["members"]
        if (
            manifest["source_archive_sha256"] != origin.sha256
            or manifest["source_board_uuid"] != origin.project.board_uuid
            or manifest["source_pcb_doc_uuid"] != origin.project.pcb_doc_uuid
            or hashlib.sha256(bundle.archive_bytes).hexdigest() != bundle.archive_sha256
            or manifest["archive_sha256"] != bundle.archive_sha256
            or len(actual) != len(members)
            or {m["source_designator"]: m["source_unique_id"] for m in actual} != members
        ):
            raise ValueError("裁切产物与核验过的源归档、板或成员 UID 不一致")
        manifest["local_readback"] = _verify_connections(
            bundle, origin.graph, members, net_renames or {}
        )
        if target is None:
            # 内存预览不占用路径，不保存可写出的暂存归档。
            origin.recheck_versions()
            if archive_sha256(path) != origin.sha256:
                raise ValueError("预览期间源归档已变化")
        else:
            self._archives[target] = bundle.archive_bytes
            self._closed = False
        return bundle

    def write_archives(self) -> None:
        if self._output_dir is None or self._closed or not self._archives:
            raise ValueError("离线提取批次已失败、结束或没有已核验的归档")
        self._closed = True
        for path, source in self._sources.items():
            source.recheck_versions()
            if archive_sha256(path) != source.sha256:
                raise ValueError(f"提取期间来源归档 SHA-256 已变化，拒绝输出：{path}")
        for target in self._archives:
            if target.exists() or target.is_symlink() or target.resolve() != target:
                raise ValueError(f"提取期间输出路径已变化或被占用：{target}")
        self._output_dir.mkdir(parents=True, exist_ok=True)
        for path, payload in self._archives.items():
            with path.open("xb") as handle:
                handle.write(payload)


def prepare_partition_bundle(
    project: MinedProject,
    part: c.ModulePartitionResult,
    module_id: str,
    library_root: Path | None,
    binding: OwnershipBinding | None,
) -> cbb_archive.ExtractedCbbBundle:
    """对指定分区做范围检查与原生回读，不落工程文件。"""
    from eda_agent.cbb_engine.planner import build_cbb_reuse_plan, classify_module_ports

    graph = project.graph
    if graph is None:
        raise ValueError("缺少预览所需的源图")
    module = next((m for m in part.modules if m.module_id == module_id), None)
    if module is None:
        raise ValueError("当前分区没有该模块")
    plan = build_cbb_reuse_plan(
        mode=c.CbbReuseMode.EXTRACT_ONLY,
        ports=classify_module_ports(graph, part, module_id),
        source_graph=graph,
        source_partition=part,
        source_module_id=module_id,
    )
    members = {graph.components[u].designator: u for u in plan.extracted_component_ids}
    if set(members.values()) != set(module.member_component_ids):
        raise ValueError("预览成员与原始分区无法一一对应")
    anchor = next(
        (
            graph.components[u].designator
            for u in module.anchor_component_ids
            if u in members.values()
        ),
        None,
    )
    source = Path(project.path)
    batch = OfflineCbbBatch(None, library_root=library_root)
    return batch.prepare(
        source,
        archive_path=None,
        cbb_name=module_id,
        component_designators=list(members),
        anchor_designator=anchor,
        description="仅供离线模块预览",
        expected_ownership=binding,
        expected_sha256=project.sha256,
        expected_members=members,
        expected_board_uuid=project.board_uuid,
        expected_pcb_doc_uuid=project.pcb_doc_uuid,
    )


def pack_standalone_module(
    source: Path,
    *,
    library_root: Path,
    check: dict[str, Any],
    name: str,
    summary: str,
    applicable_conditions: list[str],
    port_aliases: dict[str, str] | None = None,
    revision: int = 1,
    user_validation_note: str | None = None,
) -> dict[str, Any]:
    """绑定来源与裁定重算，核验源线、原生裁切及断源回读后才发布三文件目录。"""
    binding = OwnershipBinding.model_validate(check.get("binding"))
    path = source.resolve(strict=True)
    root = library_root.resolve()
    origin = _Source(path, binding.source_sha256, root, binding)
    if (
        not name.strip()
        or not summary.strip()
        or not isinstance(applicable_conditions, list)
        or any(not isinstance(item, str) or not item.strip() for item in applicable_conditions)
    ):
        raise ValueError("需要母版名称、用途与有效的适用条件列表")
    decisions = [EquivalenceRebindDecision.model_validate(row) for row in check["rebind_decisions"]]
    report = evaluate_module(
        origin.project,
        origin.partition,
        binding,
        cbb_archive.schematic_pin_connections(origin.payload),
        **check["selection"],
        rebind_decisions=decisions,
    )
    if digest(report) != digest(check):
        raise ValueError("模块核验报告已变化，拒绝沿用")
    if blockers := report["extraction_blockers"]:
        raise ValueError("、".join(blockers))
    scope = report["schematic_ownership"]
    ports, private = set(scope["boundary_nets"]), set(scope["private_nets"])
    aliases = dict(port_aliases or {})
    names = [aliases.get(net, net) for net in ports]
    if (
        aliases.keys() - ports
        or any(
            not isinstance(n, str) or not n or n.strip() != n or not n.isprintable() for n in names
        )
        or len(set(names)) != len(names)
        or set(names) & private
    ):
        raise ValueError("端口别名非法、重复、与私网碰撞或超出边界")
    members = report["effective_members"]
    for group in [scope["members"], members]:
        if origin.check_members(list(group)) != group:
            raise ValueError("源图位号与 UID 映射不一致")
    parts = origin.project.component_by_uid()
    rebinds = {parts[d.replaced_uid].designator: parts[d.adopted_uid].designator for d in decisions}
    bundle = cbb_archive.extract_native_cbb_from_epro2(
        path,
        source_payload=origin.payload,
        standalone=True,
        schematic_rebinds=rebinds,
        cbb_name=name,
        component_designators=sorted(members),
        description=summary,
        anchor_designator=report["pcb_spatial_ownership"]["anchor_designator"],
        net_renames=aliases,
        port_nets=ports,
    )
    manifest = bundle.manifest
    if (
        manifest["source_archive_sha256"] != binding.source_sha256
        or manifest["source_board_uuid"] != binding.board_uuid
        or manifest["source_pcb_doc_uuid"] != binding.pcb_doc_uuid
    ):
        raise ValueError("母版来源板或归档身份与核验版本不一致")
    _verify_connections(bundle, origin.graph, members, aliases, private)
    card = standalone.build_card(
        origin.project,
        report,
        bundle,
        summary=summary,
        applicable_conditions=applicable_conditions,
        aliases=aliases,
        revision=revision,
        user_validation_note=user_validation_note,
    )
    card["provenance"]["source_pin_evidence"] = scope["source_pin_evidence"]

    def recheck() -> None:
        origin.recheck_versions()
        if archive_sha256(path) != binding.source_sha256:
            raise ValueError("封装期间来源 SHA-256 已变化")

    standalone.publish(root, card, bundle.archive_bytes, recheck)
    return card


def load_standalone_module(
    root: Path, module_id: str, revision: int | None = None
) -> dict[str, Any]:
    return standalone.load_package(root, module_id, revision)


def list_standalone_modules(root: Path) -> list[dict[str, Any]]:
    return standalone.list_packages(root)


def review_standalone_module(root: Path, card: dict[str, Any]) -> dict[str, Any]:
    """复核实存三件套，调用者传回的卡片不能充当核验证据。"""
    review: dict[str, Any] = {}
    _, verified = standalone.load_master_package(
        root, card["module_id"], card["revision"], review=review
    )
    if verified != card:
        raise ValueError("母版版本或内容已变化，需重新检索")
    return review
