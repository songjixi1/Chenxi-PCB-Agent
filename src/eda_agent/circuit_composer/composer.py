"""跨工程组合的离线 CBB 提取与执行计划准备。

本模块只做三件事：
1. 按 CompositionPlan.execution_spec 从只读历史归档提取独立 CBB 归档；
2. 生成与 SafeExecutor CBB 执行器完全兼容的 CbbInstantiationPlan JSON；
3. 对提取归档做独立只读重解析与跨实例网络/身份静态复核。

不启动嘉立创 EDA 会话、不创建真实接收工程、不执行任何真实 EDA 写入。
真实写入必须由真实人工审批后，通过 SafeExecutor 的 CBB 执行器完成。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from contracts import DEFAULT_HASH_EXCLUDED_FIELDS, SCHEMA_VERSION, canonical_digest
from eda_agent.historical_assets.asset_contract import AssetContract
from eda_agent.historical_assets.composition import (
    LLMCompositionSuggestion,
    _build_connectivity,
    _build_execution_spec,
    _build_uid_map,
    _sha,
    _source_project_refs,
)
from eda_agent.historical_assets.composition_models import (
    CompositionCbbInstanceSpec,
    CompositionPlan,
)
from eda_agent.historical_assets.project_parser import parse_project_path
from eda_agent.historical_assets.quality_gate import (
    build_asset_quality_from_board,
    evaluate_asset_reuse_quality,
    summarize_network_integrity,
)
from eda_agent.historical_assets.storage import atomic_write_json
from eda_agent.safe_executor.cbb_executor import CbbInstancePlanItem, CbbInstantiationPlan
from eda_agent.safe_executor.offline_extraction import (
    OfflineCbbBatch,
    archive_sha256,
    extract_generic_board_from_epro2,
    schematic_pin_connections,
)

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True, slots=True)
class CompositionExtractionResult:
    """一次离线组合提取的产物与静态复核结论。"""

    output_dir: Path
    plan_path: Path
    verification_path: Path
    audit_path: Path
    cbb_plan_digest: str
    instance_count: int
    verification_verdict: str


def _safe_name(value: str) -> str:
    cleaned = _SAFE.sub("_", value).strip("_")
    return cleaned or "composition"


def _guard_output_location(output_root: Path, source_paths: list[Path]) -> None:
    root = output_root.resolve()
    for source in source_paths:
        source_dir = source.resolve().parent
        if root == source_dir or source_dir in root.parents or root in source_dir.parents:
            raise ValueError(
                f"拒绝输出到历史源工程目录或其上级/下级目录；请选择独立输出根目录：{root}"
            )


def _validate_plan_digests(plan: CompositionPlan, contracts: dict[str, AssetContract]) -> None:
    """按原生成口径逐层重算摘要，组合摘要不包含嵌套的设计计划摘要。"""
    for contract in contracts.values():
        digest = canonical_digest(
            contract.model_copy(update={"contract_digest": "pending"}),
            exclude_fields=DEFAULT_HASH_EXCLUDED_FIELDS | {"generated_at"},
        )
        identity = _sha(f"{contract.asset_id}|{contract.asset_content_digest}", 16)
        if (
            contract.schema_version != SCHEMA_VERSION
            or contract.contract_id != f"contract-{identity}"
            or contract.contract_digest != digest
        ):
            raise ValueError(f"资产 {contract.asset_id} 的契约版本、标识或摘要不匹配")

    # DesignPlan 绑定的是去重后的入选资产版本，组合 ID 绑定规划时的全库摘要。
    scope = sorted(
        (c.asset_id, c.asset_content_digest, c.asset_revision) for c in contracts.values()
    )
    design = plan.design_plan
    if (
        design.schema_version != SCHEMA_VERSION
        or design.library_digest != _sha(json.dumps(scope, ensure_ascii=False), 64)
        or design.plan_digest
        != canonical_digest(design.model_copy(update={"plan_digest": "pending"}))
    ):
        raise ValueError("设计计划或所选资产版本摘要不匹配")
    if (
        plan.schema_version != SCHEMA_VERSION
        or not plan.library_digest
        or plan.composition_id
        != "composition-" + _sha(f"{plan.requirement.raw_text}|{plan.library_digest}", 16)
        or plan.plan_digest
        != canonical_digest(
            plan, exclude_fields=DEFAULT_HASH_EXCLUDED_FIELDS | {"created_at", "plan_digest"}
        )
    ):
        raise ValueError("组合计划版本、标识或摘要不匹配，请重新规划")


def _validate_plan_bindings(plan: CompositionPlan, contracts: dict[str, AssetContract]) -> None:
    """重放规划器的纯计算，防止修改计划后只更新外层摘要便绕过契约。"""
    sources = _source_project_refs(plan.modules)
    project_count = len({source.project_id for source in sources})
    if (
        plan.source_projects != sources
        or plan.cross_project_source_count != project_count
        or plan.cross_project != (project_count >= 2)
    ):
        raise ValueError("来源工程、版本摘要或实例清单与组合模块不一致")
    if _build_uid_map(plan.modules) != (
        plan.uid_mappings,
        plan.uid_conflicts,
        plan.designator_conflicts,
    ):
        raise ValueError("组合计划的 UID 或位号映射与实例不一致")

    # 只复用已记录的建议输入，端口、共享网及规格仍由确定性规划器重新生成。
    accepted = [audit for audit in plan.llm_audit if audit.accepted]
    if len(accepted) > 1 or any(audit.purpose != "circuit_composition" for audit in accepted):
        raise ValueError("组合计划的接口建议记录不唯一或用途不符")
    suggestion = LLMCompositionSuggestion.model_validate(accepted[0].parsed if accepted else {})
    by_instance = {m.instance_id: contracts[m.asset_id] for m in plan.modules}
    chain = [m.instance_id for m in plan.modules if m.role == "power_stage"]
    bindings, links, networks, power, signal, _, _ = _build_connectivity(
        modules=plan.modules,
        contracts_by_instance=by_instance,
        requirement=plan.requirement,
        chain_instance_ids=chain,
        llm_links=suggestion.port_links,
        prompt=accepted[0].prompt if accepted else "",
    )
    if (
        chain != plan.power_chain_instance_ids
        or bindings != plan.interface_bindings
        or links != plan.port_links
        or networks != plan.network_mappings
        or power != plan.power_tree
        or signal != plan.signal_tree
    ):
        raise ValueError("接口绑定或目标网络与组合契约重算结果不一致")
    if plan.execution_spec != _build_execution_spec(
        composition_id=plan.composition_id,
        modules=plan.modules,
        contracts_by_instance=by_instance,
        bindings=bindings,
    ):
        raise ValueError("CBB 执行规格与组合模块、接口绑定重算结果不一致")


def _validate_specs(
    plan: CompositionPlan,
    *,
    source_shas: dict[Path, str],
) -> dict[str, AssetContract]:
    spec = plan.execution_spec
    if spec is None:
        raise ValueError("CompositionPlan 缺少 execution_spec，不能准备 CBB 执行计划")
    modules = {module.instance_id: module for module in plan.modules}
    spec_ids = [item.instance_id for item in spec.cbb_instances]
    if not spec_ids or len(set(spec_ids)) != len(spec_ids) or len(modules) != len(plan.modules):
        raise ValueError("CBB 实例为空或 instance_id 重复")
    if set(spec_ids) != set(modules):
        raise ValueError("CBB 实例规格与组合模块集合不一致")
    contracts = {contract.asset_id: contract for contract in plan.contracts}
    if len(contracts) != len(plan.contracts) or set(contracts) != {
        m.asset_id for m in plan.modules
    }:
        raise ValueError("资产接口契约重复、缺少或超出所选资产范围")
    for item in spec.cbb_instances:
        module = modules[item.instance_id]
        contract = contracts[module.asset_id]
        if item.asset_id != module.asset_id:
            raise ValueError(f"实例 {item.instance_id} 资产 ID 与模块不一致")
        if item.source_archive_sha256 != module.source_sha256:
            raise ValueError(f"实例 {item.instance_id} 来源 SHA-256 与模块不一致")
        if sorted(item.component_designators) != sorted(module.member_designators):
            raise ValueError(f"实例 {item.instance_id} 成员位号与模块不一致")
        if item.anchor_designator != module.anchor_designator:
            raise ValueError(f"实例 {item.instance_id} 锚点位号与模块不一致")
        if (
            item.source_archive_path != module.source_path
            or module.source_path != contract.source_path
        ):
            raise ValueError(f"实例 {item.instance_id} 的来源路径与 SHA-256 绑定不一致")
        source = Path(item.source_archive_path)
        if not source.is_file():
            raise FileNotFoundError(f"实例 {item.instance_id} 来源归档不存在：{source}")
        resolved = source.resolve()
        if resolved not in source_shas:
            source_shas[resolved] = archive_sha256(resolved)
        if source_shas[resolved] != item.source_archive_sha256:
            raise ValueError(f"来源归档 SHA-256 已变化，拒绝提取：{source}")
        if contract.source_sha256 != item.source_archive_sha256:
            raise ValueError(f"实例 {item.instance_id} 来源 SHA-256 与契约不一致")
        if (
            module.source_project != contract.source_project
            or module.source_project_name != contract.source_project_name
            or module.asset_name != contract.asset_name
            or module.category != contract.category
            or module.quality_level != contract.quality_level
            or module.validation_status != contract.validation_status
            or module.asset_revision != contract.asset_revision
            or module.asset_content_digest != contract.asset_content_digest
            or module.contract_id != contract.contract_id
            or module.contract_digest != contract.contract_digest
        ):
            raise ValueError(f"实例 {item.instance_id} 的资产来源、版本、质量或摘要与契约不一致")
        if module.ownership is not None and (
            module.ownership.project_id != module.source_project
            or module.ownership.source_sha256 != module.source_sha256
        ):
            raise ValueError(f"实例 {item.instance_id} 归属版本与源工程或摘要不一致")
        if (
            not module.member_uids
            or len(set(module.member_uids)) != len(module.member_uids)
            or len(set(module.member_designators)) != len(module.member_designators)
            or len(module.member_designators) != len(module.member_uids)
            or (
                item.anchor_designator is not None
                and item.anchor_designator not in module.member_designators
            )
            or sorted(zip(module.member_designators, module.member_uids, strict=True))
            != sorted((c.designator, c.unique_id) for c in contract.members)
        ):
            raise ValueError(f"实例 {item.instance_id} 位号与 UID 映射不匹配资产契约")
        internal = set(contract.internal_nets)
        bad_renames = sorted(set(item.net_renames) & internal)
        bad_shared = sorted(set(item.shared_nets) & internal)
        if bad_renames or bad_shared:
            raise ValueError(
                f"实例 {item.instance_id} 把内部私有网络放入重命名/共享白名单："
                f"{bad_renames or bad_shared}"
            )
    _validate_plan_digests(plan, contracts)
    _validate_plan_bindings(plan, contracts)
    return contracts


def _build_instance_item(
    *,
    spec_item: CompositionCbbInstanceSpec,
    bundle: Any,
    archive_path: Path,
    historical_uid_by_designator: dict[str, str],
) -> CbbInstancePlanItem:
    members: list[dict[str, Any]] = []
    for member in bundle.manifest.get("members", []):
        member_copy = dict(member)
        designator = str(member_copy.get("source_designator") or "")
        historical_uid = historical_uid_by_designator.get(designator)
        if historical_uid is None:
            raise ValueError(
                f"实例 {spec_item.instance_id} 成员 {designator or '<空>'} "
                "无法映射到历史资产 UID，拒绝生成缺少前后 UID 证据的执行计划"
            )
        member_copy["historical_unique_id"] = historical_uid
        members.append(member_copy)
    return CbbInstancePlanItem(
        instance_id=spec_item.instance_id,
        cbb_name=spec_item.cbb_name,
        archive_path=str(archive_path.resolve()),
        archive_sha256=str(bundle.archive_sha256),
        schematic_x_10mil=spec_item.schematic_x_10mil,
        schematic_y_10mil=spec_item.schematic_y_10mil,
        pcb_anchor_x_mil=spec_item.pcb_anchor_x_mil,
        pcb_anchor_y_mil=spec_item.pcb_anchor_y_mil,
        net_renames=dict(spec_item.net_renames),
        shared_power_nets=tuple(spec_item.shared_nets),
        members=tuple(members),
    )


def prepare_cbb_execution_plan(
    plan: CompositionPlan,
    *,
    output_root: Path,
    library_root: Path | None = None,
    force: bool = False,
) -> CompositionExtractionResult:
    """从只读历史归档提取组合内全部 CBB，生成 SafeExecutor 可消费的执行计划。"""
    # 冻结模型中的列表和字典仍可被调用者修改，整批只消费同一份独立快照。
    plan = plan.model_copy(deep=True)
    if plan.status.value == "REJECTED":
        raise ValueError("CompositionPlan 已被拒绝，不能准备 CBB 执行计划")
    spec = plan.execution_spec
    if spec is None:
        raise ValueError("CompositionPlan 缺少 execution_spec")
    source_shas: dict[Path, str] = {}
    contracts = _validate_specs(plan, source_shas=source_shas)
    source_paths = [Path(item.source_archive_path) for item in spec.cbb_instances]
    _guard_output_location(output_root, source_paths)

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    target = output_root.resolve() / f"composition_{_safe_name(plan.composition_id)}_{stamp}"
    if target.exists() and not force:
        raise ValueError(f"目标提取目录已存在，拒绝覆盖：{target}")
    batch = OfflineCbbBatch(target, library_root=library_root)

    modules = {module.instance_id: module for module in plan.modules}
    manifest_records: list[dict[str, Any]] = []
    manifests: dict[Path, dict[str, Any]] = {}
    plan_items: list[CbbInstancePlanItem] = []
    extraction_rows: list[dict[str, Any]] = []
    for spec_item in spec.cbb_instances:
        module = modules[spec_item.instance_id]
        historical_uid_by_designator = dict(
            zip(module.member_designators, module.member_uids, strict=True)
        )
        source = Path(spec_item.source_archive_path)
        archive_path = target / f"{_safe_name(spec_item.cbb_name)}.epro2"
        bundle = batch.prepare(
            source,
            archive_path=archive_path,
            expected_sha256=spec_item.source_archive_sha256,
            expected_ownership=module.ownership,
            expected_members=historical_uid_by_designator,
            expected_contract=contracts[spec_item.asset_id],
            cbb_name=spec_item.cbb_name,
            component_designators=list(spec_item.component_designators),
            anchor_designator=spec_item.anchor_designator,
            net_renames=dict(spec_item.net_renames),
            description=(
                f"由 CompositionPlan {plan.composition_id} 离线提取；"
                f"instance={spec_item.instance_id}；未执行真实 EDA 写入"
            ),
        )
        manifest_path = target / f"{_safe_name(spec_item.cbb_name)}_manifest.json"
        manifests[manifest_path] = bundle.manifest
        manifest_records.append(
            {
                "instance_id": spec_item.instance_id,
                "asset_id": module.asset_id,
                "cbb_name": spec_item.cbb_name,
                "archive_path": str(archive_path.resolve()),
                "manifest_path": str(manifest_path.resolve()),
                "archive_sha256": bundle.archive_sha256,
                "net_renames": dict(spec_item.net_renames),
                "shared_nets": list(spec_item.shared_nets),
            }
        )
        plan_items.append(
            _build_instance_item(
                spec_item=spec_item,
                bundle=bundle,
                archive_path=archive_path,
                historical_uid_by_designator=historical_uid_by_designator,
            )
        )
        extraction_rows.append(
            {
                "instance_id": spec_item.instance_id,
                "asset_id": module.asset_id,
                "source_archive": str(source),
                "source_sha256": module.source_sha256,
                "ownership": bundle.manifest.get("ownership"),
                "archive_sha256": bundle.archive_sha256,
                "cbb_uuid": bundle.cbb_uuid,
                "members": len(bundle.manifest.get("members", [])),
                "net_renames": dict(spec_item.net_renames),
                "shared_nets": list(spec_item.shared_nets),
            }
        )

    cbb_plan = CbbInstantiationPlan(
        plan_id=f"composition-{plan.composition_id}",
        label=f"跨工程组合 {plan.composition_id}",
        receiver_friendly_name=plan.requirement.target_board_name or "组合目标工程",
        description=(
            f"由 CompositionPlan {plan.composition_id} 生成；"
            f"来源工程 {plan.cross_project_source_count} 个；"
            "当前状态为待真实人工审批，未执行 EDA 写入"
        ),
        instances=tuple(plan_items),
        board_width_mil=spec.board_width_mil,
        board_height_mil=spec.board_height_mil,
    )
    plan_payload = {
        **cbb_plan.canonical_payload(),
        "instances": [
            {**item.canonical_dict(), "archive_path": item.archive_path}
            for item in cbb_plan.instances
        ],
        "plan_digest": cbb_plan.digest(),
        "instance_count": len(cbb_plan.instances),
        "total_expected_components": sum(len(item.members) for item in cbb_plan.instances),
        "source_composition_id": plan.composition_id,
        "source_composition_digest": plan.plan_digest,
        "execution_status": "NOT_EXECUTED_AWAITING_HUMAN_APPROVAL",
    }
    plan_path = target / "cbb_instantiation_plan.json"
    # 迟至全部实例和计划构造完成才落盘，后一个实例被阻断时不留下前面的提取物。
    batch.write_archives()
    source_unchanged = all(archive_sha256(path) == sha for path, sha in source_shas.items())
    if not source_unchanged:
        raise RuntimeError("检测到来源历史归档在提取期间发生变化，已中止生成执行计划")
    for manifest_path, manifest in manifests.items():
        atomic_write_json(manifest_path, manifest)
    atomic_write_json(plan_path, plan_payload)

    verification = verify_extracted_composition(
        plan,
        extraction_dir=target,
        cbb_plan=cbb_plan,
        manifest_records=manifest_records,
        contracts=contracts,
    )

    # 复用前资产质量门禁：真实物理本体/焊盘检查 + 网络完整性 + 质量等级限制。
    # DRC 在该阶段只能标记为“复用后必须在真实工程完成”，不得伪造为已通过。
    verification_rows = {
        str(row.get("instance_id")): row
        for row in verification.get("instances", [])
        if isinstance(row, dict)
    }
    quality_reports: list[dict[str, Any]] = []
    quality_dir = target / "asset_quality_reports"
    quality_dir.mkdir(parents=True, exist_ok=True)
    for spec_item in spec.cbb_instances:
        module = modules[spec_item.instance_id]
        archive_path = target / f"{_safe_name(spec_item.cbb_name)}.epro2"
        board: dict[str, Any] | None = None
        board_error: str | None = None
        try:
            board = extract_generic_board_from_epro2(archive_path)
        except Exception as exc:  # noqa: BLE001 - 缺少可审计几何必须转人工复核
            board_error = f"{type(exc).__name__}: {exc}"
        network_audit = summarize_network_integrity(verification_rows.get(spec_item.instance_id))
        evidence_payload = {
            "cbb_archive_path": str(archive_path.resolve()),
            "cbb_archive_sha256": archive_sha256(archive_path),
            "source_project": module.source_project_name,
            "source_sha256": module.source_sha256,
            "geometry_parse_error": board_error,
            "drc_scope": "POST_PLACEMENT_REQUIRED",
        }
        if board is None:
            report = evaluate_asset_reuse_quality(
                asset_id=module.asset_id,
                asset_name=module.asset_name,
                quality_level=module.quality_level.value,
                validation_status=module.validation_status.value,
                instance_id=spec_item.instance_id,
                geometry_audit=None,
                network_audit=network_audit,
                evidence=evidence_payload,
                require_drc=False,
            )
        else:
            report = build_asset_quality_from_board(
                asset_id=module.asset_id,
                asset_name=module.asset_name,
                quality_level=module.quality_level.value,
                validation_status=module.validation_status.value,
                board=board,
                instance_id=spec_item.instance_id,
                network_audit=network_audit,
                evidence=evidence_payload,
                require_drc=False,
                silkscreen_scope="PRE_PLACEMENT_PENDING",
            )
        report_path = quality_dir / f"{_safe_name(spec_item.instance_id)}.json"
        atomic_write_json(report_path, report)
        report["report_path"] = str(report_path.resolve())
        quality_reports.append(report)
    rejected = [report for report in quality_reports if report.get("decision") == "REJECT_REUSE"]
    verification["asset_reuse_quality"] = {
        "gate": "asset_reuse_quality_gate_v1",
        "reports": quality_reports,
        "decisions": {str(report["instance_id"]): report["decision"] for report in quality_reports},
        "rejected_instances": [str(report["instance_id"]) for report in rejected],
        "production_reuse_allowed": all(
            bool(report.get("production_reuse_allowed")) for report in quality_reports
        )
        and bool(quality_reports),
        "note": (
            "离线阶段只完成封装本体/焊盘/越界/丝印与网络完整性检查；"
            "完整原生 DRC 必须在真实接收工程重开阶段完成，未通过前生产复用保持禁止。"
        ),
    }
    if rejected:
        details = "；".join(
            f"{report['instance_id']}={report['decision']}，"
            f"{[item.get('code') for item in report.get('findings', []) if item.get('blocking')]}"
            for report in rejected
        )
        verification["verdict"] = "OFFLINE_EXTRACTION_REJECTED_BY_ASSET_QUALITY_GATE"
        verification["issues"] = [
            *verification.get("issues", []),
            f"资产复用前质量门禁拒绝复用：{details}",
        ]
        atomic_write_json(target / "offline_verification.json", verification)
        # 删除不可用的执行计划，防止缺陷资产计划被误用。
        plan_path.unlink(missing_ok=True)
        raise ValueError(f"资产复用前质量门禁拒绝复用：{details}")

    verification_path = target / "offline_verification.json"
    atomic_write_json(verification_path, verification)

    audit = {
        "schema": "historical_composition_extraction_audit_v1",
        "composition_id": plan.composition_id,
        "composition_plan_digest": plan.plan_digest,
        "cbb_plan_digest": cbb_plan.digest(),
        "prepared_at": datetime.now(UTC).isoformat(),
        "output_dir": str(target),
        "source_archive_sha256": {str(path): sha for path, sha in sorted(source_shas.items())},
        "source_unchanged_after_extraction": source_unchanged,
        "instance_count": len(plan_items),
        "instances": extraction_rows,
        "asset_quality_decisions": {
            str(report["instance_id"]): report["decision"] for report in quality_reports
        },
        "offline_verification_verdict": verification["verdict"],
        "eda_write_executed": False,
        "note": (
            "离线 CBB 提取与静态复核完成；未启动 EDA、未创建目标工程、未执行真实写入。"
            "真实执行必须使用真实人工审批令牌并通过 SafeExecutor CBB 执行器。"
        ),
    }
    audit_path = target / "composition_extraction_audit.json"
    atomic_write_json(audit_path, audit)
    return CompositionExtractionResult(
        output_dir=target,
        plan_path=plan_path,
        verification_path=verification_path,
        audit_path=audit_path,
        cbb_plan_digest=cbb_plan.digest(),
        instance_count=len(plan_items),
        verification_verdict=str(verification["verdict"]),
    )


def _parse_component_pads(
    parsed: Any,
) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    for component in parsed.components:
        result[component.designator] = {
            pad.number: pad.net for pad in component.pads if pad.number is not None
        }
    return result


def verify_extracted_composition(
    plan: CompositionPlan,
    *,
    extraction_dir: Path,
    cbb_plan: CbbInstantiationPlan,
    manifest_records: list[dict[str, Any]],
    contracts: dict[str, AssetContract],
) -> dict[str, Any]:
    """独立重解析提取归档，静态核验成员身份、引脚网络、接口边界与跨实例隔离。"""
    modules = {module.instance_id: module for module in plan.modules}
    spec_by_instance = {
        item.instance_id: item
        for item in (plan.execution_spec.cbb_instances if plan.execution_spec else [])
    }
    plan_instance_by_id = {instance.instance_id: instance for instance in cbb_plan.instances}
    instance_reports: list[dict[str, Any]] = []
    issues: list[str] = []
    warnings: list[str] = []
    net_sets_by_instance: dict[str, set[str]] = {}
    shared_by_instance: dict[str, set[str]] = {}

    try:
        loaded_plan = CbbInstantiationPlan.from_dict(
            json.loads((extraction_dir / "cbb_instantiation_plan.json").read_text(encoding="utf-8"))
        )
        plan_roundtrip_ok = loaded_plan.digest() == cbb_plan.digest()
    except Exception as exc:  # noqa: BLE001
        plan_roundtrip_ok = False
        issues.append(f"CBB 执行计划无法重新加载：{type(exc).__name__}: {exc}")

    records_by_instance = {record["instance_id"]: record for record in manifest_records}
    for instance_id, module in modules.items():
        record = records_by_instance.get(instance_id)
        spec_item = spec_by_instance.get(instance_id)
        report: dict[str, Any] = {"instance_id": instance_id, "asset_id": module.asset_id}
        if record is None or spec_item is None:
            issues.append(f"实例 {instance_id} 缺少提取记录或规格")
            report["verdict"] = "MISSING"
            instance_reports.append(report)
            continue
        archive_path = Path(record["archive_path"])
        manifest_path = Path(record["manifest_path"])
        report["archive_path"] = str(archive_path)
        report["archive_sha256"] = record["archive_sha256"]
        if not archive_path.is_file():
            issues.append(f"实例 {instance_id} 提取归档不存在：{archive_path}")
            report["verdict"] = "MISSING_ARCHIVE"
            instance_reports.append(report)
            continue
        actual_sha = archive_sha256(archive_path)
        report["archive_sha256_actual"] = actual_sha
        report["archive_sha256_match"] = actual_sha == record["archive_sha256"]
        if actual_sha != record["archive_sha256"]:
            issues.append(f"实例 {instance_id} 提取归档 SHA-256 不匹配")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            issues.append(f"实例 {instance_id} manifest 无法读取：{type(exc).__name__}: {exc}")
            report["verdict"] = "MANIFEST_ERROR"
            instance_reports.append(report)
            continue
        report["manifest_schema"] = manifest.get("schema")
        report["manifest_source_sha_match"] = (
            manifest.get("source_archive_sha256") == module.source_sha256
        )
        if not report["manifest_source_sha_match"]:
            issues.append(f"实例 {instance_id} manifest 来源 SHA 与组合模块不一致")
        report["manifest_net_renames_match"] = manifest.get("net_renames") == spec_item.net_renames
        if not report["manifest_net_renames_match"]:
            issues.append(f"实例 {instance_id} 网络重命名表与执行规格不一致")
        members = manifest.get("members", [])
        report["manifest_member_count"] = len(members)
        if len(members) != len(module.member_uids):
            issues.append(
                f"实例 {instance_id} manifest 成员数 {len(members)} 与模块 "
                f"{len(module.member_uids)} 不一致"
            )
        try:
            parsed = parse_project_path(archive_path)
        except Exception as exc:  # noqa: BLE001
            issues.append(f"实例 {instance_id} 提取归档无法独立解析：{type(exc).__name__}: {exc}")
            report["verdict"] = "PARSE_ERROR"
            instance_reports.append(report)
            continue
        report["parsed_status"] = parsed.parse_status.value
        report["parsed_component_count"] = len(parsed.components)
        report["parsed_nets"] = sorted(parsed.nets)
        if len(parsed.components) != len(module.member_uids):
            issues.append(
                f"实例 {instance_id} 重解析器件数 {len(parsed.components)} 与模块 "
                f"{len(module.member_uids)} 不一致"
            )
        expected_designators = set(module.member_designators)
        actual_designators = {component.designator for component in parsed.components}
        report["designator_match"] = expected_designators == actual_designators
        if expected_designators != actual_designators:
            issues.append(f"实例 {instance_id} 重解析位号集合与模块不一致")
        expected_uid_by_designator = dict(
            zip(module.member_designators, module.member_uids, strict=False)
        )
        actual_uid_by_designator = {
            component.designator: component.unique_id for component in parsed.components
        }
        uid_match = all(
            actual_uid_by_designator.get(designator) == uid
            for designator, uid in expected_uid_by_designator.items()
        )
        report["uid_match"] = uid_match
        if not uid_match:
            issues.append(f"实例 {instance_id} 重解析成员 Unique ID 与历史资产不一致")
        historical_uid_records: list[dict[str, Any]] = []
        historical_uid_ok = True
        plan_instance = plan_instance_by_id.get(instance_id)
        plan_members = (
            [dict(member) for member in plan_instance.members] if plan_instance is not None else []
        )
        if plan_instance is None:
            historical_uid_ok = False
        for member in plan_members:
            designator = str(member["source_designator"])
            declared_uid = str(member.get("historical_unique_id") or "")
            expected_uid = expected_uid_by_designator.get(designator, "")
            historical_uid_records.append(
                {
                    "source_designator": designator,
                    "historical_unique_id": declared_uid,
                    "expected_historical_unique_id": expected_uid,
                    "matches_module_uid": bool(declared_uid) and declared_uid == expected_uid,
                }
            )
            if not declared_uid or declared_uid != expected_uid:
                historical_uid_ok = False
        report["historical_uid_mapping"] = historical_uid_records
        report["historical_uid_match"] = historical_uid_ok
        if not historical_uid_ok:
            issues.append(
                f"实例 {instance_id} 执行计划缺少或错配历史资产 UID，无法建立前后 UID 对照"
            )
        parsed_pads = _parse_component_pads(parsed)
        try:
            schematic_connections = schematic_pin_connections(archive_path)
        except Exception as exc:  # noqa: BLE001 - 原理图无法读取必须判失败
            schematic_connections = {}
            issues.append(
                f"实例 {instance_id} 提取归档原理图无法读取，无法确认真实实例化后的引脚连接："
                f"{type(exc).__name__}: {exc}"
            )
        schematic_pin_rows: list[dict[str, Any]] = []
        schematic_pin_issues: list[dict[str, Any]] = []
        for member in members:
            designator = str(member["source_designator"])
            for pin, expected_net in sorted(
                (str(pin), str(net))
                for pin, net in dict(member.get("expected_pin_nets") or {}).items()
                if str(net)
            ):
                connection = schematic_connections.get((designator, pin), {})
                touched = bool(connection.get("touched", False))
                wire_nets = [str(net) for net in connection.get("nets", [])]
                ok = touched
                # 即使包含预期网名，额外接到另一网也是反证。
                if wire_nets:
                    ok = touched and wire_nets == [expected_net]
                elif not expected_net.startswith("$"):
                    ok = False
                row = {
                    "designator": designator,
                    "pin": pin,
                    "expected_net": expected_net,
                    "touched_wire": touched,
                    "wire_nets": wire_nets,
                    "ok": ok,
                }
                schematic_pin_rows.append(row)
                if not ok:
                    schematic_pin_issues.append(row)
        report["schematic_pin_connections"] = schematic_pin_rows
        report["schematic_pin_connection_issues"] = schematic_pin_issues
        report["schematic_pin_connections_ok"] = not schematic_pin_issues
        if schematic_pin_issues:
            issues.append(
                f"实例 {instance_id} 存在 {len(schematic_pin_issues)} 个原理图引脚悬空/网络标签不一致，"
                "真实 EDA 重同步后可能丢失焊盘网络"
            )
        manifest_net_renames = {
            str(k): str(v) for k, v in dict(manifest.get("net_renames") or {}).items()
        }
        boundary_expected = set()
        contract = contracts.get(module.asset_id)
        if contract is not None:
            for port in contract.ports:
                boundary_expected.add(manifest_net_renames.get(port.name, port.name))
        else:
            warnings.append(f"实例 {instance_id} 缺少契约，无法独立核对边界网络")
        boundary_actual = set(str(net) for net in manifest.get("boundary_nets", []))
        report["boundary_nets_expected"] = sorted(boundary_expected)
        report["boundary_nets_actual"] = sorted(boundary_actual)
        report["boundary_nets_match"] = (
            not boundary_expected or boundary_expected == boundary_actual
        )
        if boundary_expected and boundary_expected != boundary_actual:
            issues.append(f"实例 {instance_id} 边界网络集合与契约端口不一致")
        pin_diffs: list[dict[str, Any]] = []
        member_net_sets: set[str] = set()
        for member in members:
            designator = str(member["source_designator"])
            expected_nets = {
                str(pin): str(net)
                for pin, net in dict(member.get("expected_pin_nets") or {}).items()
                if str(net)
            }
            member_net_sets.update(expected_nets.values())
            actual_nets = parsed_pads.get(designator, {})
            for pin, expected_net in expected_nets.items():
                actual_net = actual_nets.get(pin, "")
                if actual_net != expected_net:
                    pin_diffs.append(
                        {
                            "designator": designator,
                            "pin": pin,
                            "expected_net": expected_net,
                            "actual_net": actual_net,
                        }
                    )
        report["pin_net_diffs"] = pin_diffs[:20]
        report["pin_net_diff_count"] = len(pin_diffs)
        if pin_diffs:
            issues.append(f"实例 {instance_id} 存在 {len(pin_diffs)} 个焊盘网络不一致")
        net_sets_by_instance[instance_id] = member_net_sets
        shared_by_instance[instance_id] = set(spec_item.shared_nets)
        report["member_net_count"] = len(member_net_sets)
        report["shared_nets"] = sorted(shared_by_instance[instance_id])
        report["verdict"] = (
            "OK"
            if not (
                pin_diffs
                or not report["designator_match"]
                or not uid_match
                or not report["historical_uid_match"]
                or not report["schematic_pin_connections_ok"]
                or not report["archive_sha256_match"]
                or not report["manifest_net_renames_match"]
                or not report["boundary_nets_match"]
            )
            else "FAILED"
        )
        instance_reports.append(report)

    cross_instance: list[dict[str, Any]] = []
    instance_ids = sorted(net_sets_by_instance)
    for index, left in enumerate(instance_ids):
        for right in instance_ids[index + 1 :]:
            common = sorted(net_sets_by_instance[left] & net_sets_by_instance[right])
            allowed = shared_by_instance[left] & shared_by_instance[right]
            unexpected = [net for net in common if net not in allowed]
            row = {
                "instance_a": left,
                "instance_b": right,
                "common_nets": common,
                "allowed_shared_nets": sorted(allowed),
                "unexpected_common_nets": unexpected,
            }
            cross_instance.append(row)
            if unexpected:
                issues.append(f"实例 {left}/{right} 存在未列入共享白名单的共同网络：{unexpected}")

    verdict = "OFFLINE_EXTRACTION_VERIFIED" if not issues else "OFFLINE_EXTRACTION_FAILED"
    return {
        "schema": "historical_composition_offline_verification_v1",
        "verdict": verdict,
        "issues": issues,
        "warnings": warnings,
        "plan_roundtrip_ok": plan_roundtrip_ok,
        "cbb_plan_digest": cbb_plan.digest(),
        "instance_count": len(modules),
        "instances": instance_reports,
        "cross_instance_isolation": cross_instance,
        "eda_write_executed": False,
        "note": (
            "本复核基于离线提取归档的独立重解析、manifest 映射和跨实例网络集合静态检查；"
            "不等同于 EDA 客户端保存/关闭/独立重开验收。真实执行必须由 SafeExecutor 完成。"
        ),
    }
