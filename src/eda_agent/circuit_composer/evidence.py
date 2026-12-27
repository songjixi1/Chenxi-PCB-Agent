"""Phase 3 真实 EDA 组合的审批清单、执行证据与独立复验报告。

本模块只读取 CompositionPlan、CBB 计划、离线提取产物、SafeExecutor 回执与重开归档；
不启动 EDA、不创建工程、不执行真实写入。真实写入必须由真实人工审批后经 SafeExecutor 完成。

证据严格区分两种状态：
- ``OFFLINE_EXTRACTION_VERIFIED``：只证明离线 CBB 提取与静态复核；
- ``EDA_REOPENED_VERIFIED``：同时具备真实人工审批、SafeExecutor 执行回执、保存关闭后的
  独立重开归档、主 PCB 器件/网表/位姿复验，以及历史资产 UID 到重开 UID 的完整映射。
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from eda_agent.eda_adapter.board_ingest import extract_generic_board_from_epro2
from eda_agent.eda_adapter.cbb_live import (
    LivePcbComponentState,
    ReceiverBoardSnapshot,
    ReceiverProjectRef,
)
from eda_agent.historical_assets.composition_models import CompositionPlan
from eda_agent.historical_assets.storage import atomic_write_json, atomic_write_text
from eda_agent.safe_executor.cbb_executor import (
    CbbInstantiationPlan,
    match_live_components_to_expected,
    verify_reopened_cbb_snapshot,
)

_REVIEWED_QUALITY_LEVELS = {"REVIEWED", "ELECTRICALLY_VERIFIED", "BOARD_TESTED"}
_APPROVAL_FIELDS = (
    "approval_id",
    "approver",
    "confirmation",
    "plan_digest",
    "issued_at_iso",
    "expires_at_iso",
)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _pin_kind(net: str) -> str:
    if not net:
        return "UNCONNECTED"
    return "PRIVATE_AUTO" if net.startswith("$") else "NAMED"


def receiver_ref_from_receipt(receipt: dict[str, Any]) -> ReceiverProjectRef:
    """从 SafeExecutor 回执重建接收工程身份句柄。"""
    receiver = receipt.get("receiver")
    if not isinstance(receiver, dict):
        raise ValueError("执行回执缺少 receiver 身份信息")
    return ReceiverProjectRef(
        project_uuid=str(receiver["project_uuid"]),
        friendly_name=str(receiver["friendly_name"]),
        board_name=str(receiver["board_name"]),
        schematic_uuid=str(receiver["schematic_uuid"]),
        schematic_name=str(receiver["schematic_name"]),
        page_uuid=str(receiver["page_uuid"]),
        page_name=str(receiver["page_name"]),
        pcb_doc_uuid=str(receiver["pcb_doc_uuid"]),
    )


def components_from_reopened_archive(
    archive_path: Path,
    *,
    target_pcb_uuid: str | None = None,
    project_uuid: str = "",
    project_name: str = "",
) -> tuple[LivePcbComponentState, ...]:
    """从真实重开 `.epro2` 归档独立重建宿主主 PCB 器件快照。

    CBB 归档内同时包含宿主主 PCB 与 CBB 定义板；必须按执行回执的宿主 PCB UUID
    精确选择，禁止用“记录最多的 PCB 文档”猜测，否则会把 CBB 定义板器件混入验收。
    """
    board = extract_generic_board_from_epro2(
        archive_path,
        project_uuid=project_uuid,
        project_name=project_name,
        target_pcb_uuid=target_pcb_uuid,
    )
    components: list[LivePcbComponentState] = []
    for component in board.get("components", []):
        pin_nets = {
            str(pad.get("num")): str(pad.get("net") or "")
            for pad in component.get("pads", [])
            if pad.get("num") is not None
        }
        components.append(
            LivePcbComponentState(
                unique_id=str(component.get("uid") or component.get("pid") or ""),
                primitive_id=str(component.get("pid") or ""),
                designator=str(component.get("des") or ""),
                name=str(
                    component.get("mpn") or component.get("dev_name") or component.get("val") or ""
                ),
                x_mil=float(component.get("x") or 0.0),
                y_mil=float(component.get("y") or 0.0),
                layer_id=int(component.get("layer") or 1),
                angle_deg=float(component.get("ang") or 0.0),
                pin_nets=pin_nets,
            )
        )
    return tuple(components)


def _load_extraction_documents(
    extraction_dir: Path,
    *,
    composition_plan: CompositionPlan,
    cbb_plan: CbbInstantiationPlan,
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    offline_path = extraction_dir / "offline_verification.json"
    audit_path = extraction_dir / "composition_extraction_audit.json"
    if not offline_path.is_file():
        raise FileNotFoundError(f"缺少离线复核文件：{offline_path}")
    if not audit_path.is_file():
        raise FileNotFoundError(f"缺少离线提取审计文件：{audit_path}")
    offline = json.loads(offline_path.read_text(encoding="utf-8"))
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    issues: list[str] = []
    if audit.get("composition_id") != composition_plan.composition_id:
        issues.append("离线提取审计的 composition_id 与组合方案不一致")
    if audit.get("composition_plan_digest") != composition_plan.plan_digest:
        issues.append("离线提取审计的 composition_plan_digest 与组合方案不一致")
    if audit.get("cbb_plan_digest") != cbb_plan.digest():
        issues.append("离线提取审计的 CBB 计划摘要与当前冻结计划不一致")
    if offline.get("cbb_plan_digest") != cbb_plan.digest():
        issues.append("离线复核的 CBB 计划摘要与当前冻结计划不一致")
    if offline.get("instance_count") != len(cbb_plan.instances):
        issues.append("离线复核实例数与冻结 CBB 计划不一致")
    return offline, audit, issues


def _source_archive_checks(composition_plan: CompositionPlan) -> tuple[list[dict[str, Any]], bool]:
    checks: list[dict[str, Any]] = []
    for module in composition_plan.modules:
        path = Path(module.source_path)
        exists = path.is_file()
        actual_sha = _sha256_file(path) if exists else ""
        checks.append(
            {
                "instance_id": module.instance_id,
                "asset_id": module.asset_id,
                "source_project_name": module.source_project_name,
                "source_path": str(path),
                "expected_sha256": module.source_sha256,
                "actual_sha256": actual_sha,
                "exists": exists,
                "unchanged": exists and actual_sha == module.source_sha256,
            }
        )
    return checks, bool(checks) and all(row["unchanged"] for row in checks)


def _build_pad_network_report(
    cbb_plan: CbbInstantiationPlan,
    matched_rows: list[dict[str, Any]],
    independent_verification: dict[str, Any] | None,
) -> dict[str, Any]:
    matched_by_key = {
        (str(row["instance_id"]), str(row["source_designator"])): row for row in matched_rows
    }
    auto_mapping = (
        independent_verification.get("auto_private_net_mapping", {})
        if independent_verification is not None
        else {}
    )
    pad_rows: list[dict[str, Any]] = []
    expected_pin_total = 0
    expected_pin_hits = 0
    extra_pin_count = 0
    extra_connected_pin_count = 0
    pad_issue_count = 0
    for instance in cbb_plan.instances:
        instance_auto = {
            str(key): list(value)
            for key, value in dict(auto_mapping.get(instance.instance_id, {})).items()
        }
        for member in instance.members:
            source_designator = str(member["source_designator"])
            historical_uid = str(member.get("historical_unique_id") or "")
            expected_pins = {
                str(pin): str(net or "")
                for pin, net in dict(member.get("expected_pin_nets") or {}).items()
            }
            row = matched_by_key.get((instance.instance_id, source_designator))
            live_pins = (
                {str(pin): str(net or "") for pin, net in row["live_pin_nets"].items()}
                if row is not None
                else {}
            )
            live_designator = str(row["live_designator"]) if row is not None else ""
            live_uid = str(row["live_unique_id"]) if row is not None else ""
            for pin in sorted(expected_pins):
                expected_net = expected_pins[pin]
                actual_net = live_pins.get(pin, "")
                kind = _pin_kind(expected_net)
                if kind == "UNCONNECTED":
                    status = "MATCH" if not actual_net else "MISMATCH_UNCONNECTED_PIN"
                elif kind == "PRIVATE_AUTO":
                    allowed = instance_auto.get(expected_net, [])
                    status = (
                        "MATCH"
                        if len(allowed) == 1 and actual_net and actual_net == allowed[0]
                        else "MISMATCH_PRIVATE_NET"
                    )
                else:
                    status = "MATCH" if actual_net == expected_net else "MISMATCH_NAMED_NET"
                expected_pin_total += 1
                if status == "MATCH":
                    expected_pin_hits += 1
                else:
                    pad_issue_count += 1
                pad_rows.append(
                    {
                        "instance_id": instance.instance_id,
                        "source_designator": source_designator,
                        "historical_unique_id": historical_uid,
                        "live_designator": live_designator,
                        "live_unique_id": live_uid,
                        "pin": pin,
                        "expected_net": expected_net,
                        "expected_kind": kind,
                        "reopened_net": actual_net,
                        "reopened_kind": _pin_kind(actual_net),
                        "status": status,
                    }
                )
            for pin in sorted(set(live_pins) - set(expected_pins)):
                actual_net = live_pins[pin]
                extra_pin_count += 1
                if actual_net:
                    extra_connected_pin_count += 1
                    pad_issue_count += 1
                    status = "MISMATCH_EXTRA_CONNECTED_PIN"
                else:
                    status = "EXTRA_UNCONNECTED_PIN"
                pad_rows.append(
                    {
                        "instance_id": instance.instance_id,
                        "source_designator": source_designator,
                        "historical_unique_id": historical_uid,
                        "live_designator": live_designator,
                        "live_unique_id": live_uid,
                        "pin": pin,
                        "expected_net": None,
                        "expected_kind": "NOT_DECLARED",
                        "reopened_net": actual_net,
                        "reopened_kind": _pin_kind(actual_net),
                        "status": status,
                    }
                )
    return {
        "rows": pad_rows,
        "expected_pin_total": expected_pin_total,
        "expected_pin_hits": expected_pin_hits,
        "extra_pin_count": extra_pin_count,
        "extra_connected_pin_count": extra_connected_pin_count,
        "pad_issue_count": pad_issue_count,
        "all_expected_pins_match": pad_issue_count == 0,
        "note": (
            "逐焊盘对照基于冻结 CBB 计划中的 expected_pin_nets 与真实重开归档重建的 "
            "live_pin_nets；内部匿名网按实例内一对一映射判定，不假设网络名保持不变。"
        ),
    }


def _build_uid_mapping(
    cbb_plan: CbbInstantiationPlan,
    matched_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    matched_by_key = {
        (str(row["instance_id"]), str(row["source_designator"])): row for row in matched_rows
    }
    pairs: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    seen_historical: dict[tuple[str, str], str] = {}
    seen_reopened: dict[str, str] = {}
    cross_instance_duplicate_uids: dict[str, list[str]] = {}
    expected_total = 0
    for instance in cbb_plan.instances:
        for member in instance.members:
            expected_total += 1
            source_designator = str(member["source_designator"])
            historical_uid = str(member.get("historical_unique_id") or "")
            row = matched_by_key.get((instance.instance_id, source_designator))
            reopened_uid = str(row["live_unique_id"]) if row is not None else ""
            live_designator = str(row["live_designator"]) if row is not None else ""
            if not historical_uid:
                issues.append(
                    {
                        "instance_id": instance.instance_id,
                        "source_designator": source_designator,
                        "issue": "冻结计划缺少 historical_unique_id",
                    }
                )
            if not reopened_uid:
                issues.append(
                    {
                        "instance_id": instance.instance_id,
                        "source_designator": source_designator,
                        "issue": "重开归档中未匹配到该预期成员",
                    }
                )
            if historical_uid:
                uid_key = (instance.instance_id, historical_uid)
                if uid_key in seen_historical:
                    issues.append(
                        {
                            "instance_id": instance.instance_id,
                            "source_designator": source_designator,
                            "historical_unique_id": historical_uid,
                            "issue": "同一实例内历史 UID 被多个预期成员复用",
                        }
                    )
                else:
                    seen_historical[uid_key] = source_designator
                cross_instance_duplicate_uids.setdefault(historical_uid, []).append(
                    instance.instance_id
                )
            if reopened_uid:
                if reopened_uid in seen_reopened:
                    issues.append(
                        {
                            "instance_id": instance.instance_id,
                            "source_designator": source_designator,
                            "reopened_unique_id": reopened_uid,
                            "issue": "重开 UID 被多个成员复用",
                        }
                    )
                else:
                    seen_reopened[reopened_uid] = source_designator
            pairs.append(
                {
                    "instance_id": instance.instance_id,
                    "source_designator": source_designator,
                    "live_designator": live_designator,
                    "historical_unique_id": historical_uid,
                    "reopened_unique_id": reopened_uid,
                    "uid_value_equal": bool(historical_uid) and historical_uid == reopened_uid,
                    "mapped": bool(historical_uid and reopened_uid),
                }
            )
    complete = (
        expected_total > 0
        and len(pairs) == expected_total
        and all(pair["mapped"] for pair in pairs)
        and not issues
    )
    return {
        "rows": pairs,
        "expected_member_count": expected_total,
        "mapped_member_count": sum(1 for pair in pairs if pair["mapped"]),
        "uid_value_equal_count": sum(1 for pair in pairs if pair["uid_value_equal"]),
        "mapping_complete": complete,
        "issues": issues,
        "cross_instance_duplicate_historical_unique_ids": {
            uid: sorted(set(instances))
            for uid, instances in sorted(cross_instance_duplicate_uids.items())
            if len(set(instances)) > 1
        },
        "note": (
            "CBB 实例化后 Unique ID 不保证保留；本报告按实例作用域提供历史资产成员 UID "
            "到重开 UID 的显式一一映射，禁止把“重开 UID 与源 UID 相等”当作前提。"
            "历史 UID 跨实例重复时以实例作用域消歧。"
        ),
    }


def _build_isolation_report(
    composition_plan: CompositionPlan,
    cbb_plan: CbbInstantiationPlan,
    independent_verification: dict[str, Any] | None,
) -> dict[str, Any]:
    if independent_verification is None:
        return {
            "verified": False,
            "private_nets": [],
            "cross_instance_shared_nets": [],
            "auto_private_net_issues": [],
            "cross_instance_leaks": [],
            "note": "没有真实重开验证，无法计算模块内部网络隔离。",
        }
    modules = {module.instance_id: module for module in composition_plan.modules}
    contracts = {contract.asset_id: contract for contract in composition_plan.contracts}
    instance_actual = {
        str(key): set(str(net) for net in value)
        for key, value in dict(independent_verification.get("instance_actual_nets", {})).items()
    }
    shared_by_instance = {
        str(key): set(str(net) for net in value)
        for key, value in dict(independent_verification.get("shared_nets_by_instance", {})).items()
    }
    auto_mapping = {
        str(instance_id): {
            str(expected): list(actual) for expected, actual in dict(mapping).items()
        }
        for instance_id, mapping in dict(
            independent_verification.get("auto_private_net_mapping", {})
        ).items()
    }
    private_rows: list[dict[str, Any]] = []
    for instance in cbb_plan.instances:
        module = modules.get(instance.instance_id)
        contract = contracts.get(module.asset_id) if module is not None else None
        if contract is None:
            continue
        for expected_internal_net in contract.internal_nets:
            if expected_internal_net.startswith("$"):
                actual_nets = auto_mapping.get(instance.instance_id, {}).get(
                    expected_internal_net, []
                )
            else:
                actual_nets = (
                    [expected_internal_net]
                    if expected_internal_net in instance_actual.get(instance.instance_id, set())
                    else []
                )
            isolated = len(actual_nets) == 1 and bool(actual_nets[0])
            if isolated:
                actual_net = actual_nets[0]
                if actual_net in shared_by_instance.get(instance.instance_id, set()):
                    isolated = False
                for other_instance, other_nets in instance_actual.items():
                    if other_instance != instance.instance_id and actual_net in other_nets:
                        isolated = False
            private_rows.append(
                {
                    "instance_id": instance.instance_id,
                    "asset_id": module.asset_id if module is not None else "",
                    "expected_internal_net": expected_internal_net,
                    "reopened_actual_nets": sorted(actual_nets),
                    "isolated": isolated,
                }
            )
    instance_ids = sorted(instance_actual)
    cross_rows: list[dict[str, Any]] = []
    for index, left in enumerate(instance_ids):
        for right in instance_ids[index + 1 :]:
            common = sorted(instance_actual[left] & instance_actual[right])
            allowed = sorted(
                shared_by_instance.get(left, set()) & shared_by_instance.get(right, set())
            )
            unexpected = sorted(set(common) - set(allowed))
            cross_rows.append(
                {
                    "instance_a": left,
                    "instance_b": right,
                    "common_actual_nets": common,
                    "allowed_shared_nets": allowed,
                    "unexpected_common_nets": unexpected,
                }
            )
    auto_issues = list(independent_verification.get("auto_private_net_issues", []))
    leaks = list(independent_verification.get("cross_instance_leaks", []))
    verified = (
        all(row["isolated"] for row in private_rows)
        and all(not row["unexpected_common_nets"] for row in cross_rows)
        and not auto_issues
        and not leaks
    )
    return {
        "verified": verified,
        "private_nets": private_rows,
        "cross_instance_shared_nets": cross_rows,
        "auto_private_net_issues": auto_issues,
        "cross_instance_leaks": leaks,
        "note": (
            "内部私有网必须在实例内闭合、不得进入共享白名单、不得出现在其他实例；"
            "跨实例共同网络必须双方显式声明为共享网络。"
        ),
    }


def build_phase3_evidence(
    *,
    composition_plan: CompositionPlan,
    cbb_plan: CbbInstantiationPlan,
    extraction_dir: Path,
    receipt: dict[str, Any] | None = None,
    reopened_archive_path: Path | None = None,
    reopened_components: tuple[LivePcbComponentState, ...] | None = None,
) -> dict[str, Any]:
    """构建 Phase 3 证据。无 SafeExecutor 回执时只输出离线状态，绝不冒充真实重开。"""
    offline, audit, extraction_issues = _load_extraction_documents(
        extraction_dir,
        composition_plan=composition_plan,
        cbb_plan=cbb_plan,
    )
    source_checks, sources_unchanged = _source_archive_checks(composition_plan)
    source_projects = [
        {
            "project_id": source.project_id,
            "project_name": source.project_name,
            "source_sha256": source.source_sha256,
            "asset_ids": source.asset_ids,
            "instance_ids": source.instance_ids,
            "count": source.count,
        }
        for source in composition_plan.source_projects
    ]
    modules = [
        {
            "instance_id": module.instance_id,
            "asset_id": module.asset_id,
            "asset_name": module.asset_name,
            "source_project_name": module.source_project_name,
            "source_project": module.source_project,
            "source_path": module.source_path,
            "source_sha256": module.source_sha256,
            "quality_level": module.quality_level.value,
            "validation_status": module.validation_status.value,
            "member_uids": module.member_uids,
            "member_designators": module.member_designators,
            "role": module.role,
        }
        for module in composition_plan.modules
    ]
    unreviewed_instances = [
        module.instance_id
        for module in composition_plan.modules
        if module.quality_level.value not in _REVIEWED_QUALITY_LEVELS
    ]
    offline_verified = (
        offline.get("verdict") == "OFFLINE_EXTRACTION_VERIFIED" and not extraction_issues
    )
    asset_review_status = (
        "UNREVIEWED_ASSETS_PRESENT" if unreviewed_instances else "ALL_ASSETS_REVIEWED"
    )
    asset_quality = offline.get("asset_reuse_quality")
    if not isinstance(asset_quality, dict):
        asset_quality = {
            "gate": "asset_reuse_quality_gate_v1",
            "reports": [],
            "decisions": dict(audit.get("asset_quality_decisions") or {}),
            "note": "离线复核文件未包含资产质量门禁报告，需重新执行提取准备",
        }
    evidence: dict[str, Any] = {
        "schema": "phase3_real_eda_composition_evidence_v1",
        "generated_at": datetime.now(UTC).isoformat(),
        "composition": {
            "composition_id": composition_plan.composition_id,
            "plan_digest": composition_plan.plan_digest,
            "requirement": composition_plan.requirement.raw_text,
            "target_board_name": composition_plan.requirement.target_board_name,
            "status": composition_plan.status.value,
            "overall_verdict": composition_plan.overall_verdict.value,
            "cross_project_source_count": composition_plan.cross_project_source_count,
            "source_projects": source_projects,
            "notes": list(composition_plan.notes),
            "modules": modules,
            "asset_review_status": asset_review_status,
            "unreviewed_instance_ids": unreviewed_instances,
            "not_auto_promoted": True,
        },
        "cbb_plan": {
            "plan_id": cbb_plan.plan_id,
            "plan_digest": cbb_plan.digest(),
            "receiver_friendly_name": cbb_plan.receiver_friendly_name,
            "board_width_mil": cbb_plan.board_width_mil,
            "board_height_mil": cbb_plan.board_height_mil,
            "instance_count": len(cbb_plan.instances),
            "instances": [
                {
                    "instance_id": instance.instance_id,
                    "cbb_name": instance.cbb_name,
                    "archive_path": instance.archive_path,
                    "archive_sha256": instance.archive_sha256,
                    "pcb_anchor_x_mil": instance.pcb_anchor_x_mil,
                    "pcb_anchor_y_mil": instance.pcb_anchor_y_mil,
                    "shared_power_nets": list(instance.shared_power_nets),
                    "members": [dict(member) for member in instance.members],
                }
                for instance in cbb_plan.instances
            ],
            "extraction_dir": str(extraction_dir.resolve()),
        },
        "offline_extraction": {
            "verdict": offline.get("verdict"),
            "verified": offline_verified,
            "issues": list(offline.get("issues", [])),
            "extraction_identity_issues": extraction_issues,
            "eda_write_executed": bool(offline.get("eda_write_executed", False)),
            "source_unchanged_after_extraction": bool(
                audit.get("source_unchanged_after_extraction", False)
            ),
        },
        "source_archives": {
            "checks": source_checks,
            "unchanged_now": sources_unchanged,
        },
        "verification_scope": {
            "scope": "COMPOSITION_MECHANICS_ONLY",
            "electrical_validation": "NOT_PERFORMED",
            "asset_review_status": asset_review_status,
            "not_a_production_signoff": True,
        },
        "asset_reuse_quality": asset_quality,
    }
    if receipt is None:
        evidence.update(
            {
                "reopened_archive": None,
                "target_project": None,
                "approval": None,
                "independent_reopened_verification": None,
                "uid_mapping": None,
                "pad_network_comparison": None,
                "module_network_isolation": None,
                "pose_verification": None,
                "status": {
                    "offline_extraction_verified": offline_verified,
                    "eda_reopened_verified": False,
                    "eda_reopened_status": "NOT_EXECUTED",
                    "overall_status": (
                        "OFFLINE_EXTRACTION_VERIFIED"
                        if offline_verified
                        else "OFFLINE_EXTRACTION_FAILED"
                    ),
                    "human_authorization_required": True,
                },
                "note": (
                    "当前仅完成离线 CBB 提取与静态复核；未获得真实人工授权，"
                    "未执行真实 EDA 写入、保存/关闭与独立重开验收。"
                    "OFFLINE_EXTRACTION_VERIFIED 不等于 EDA_REOPENED_VERIFIED。"
                ),
            }
        )
        return evidence

    approval = receipt.get("approval")
    receipt_verification = receipt.get("verification")
    if not isinstance(receipt_verification, dict):
        receipt_verification = {}
    receiver = receiver_ref_from_receipt(receipt)
    archive_exists = bool(reopened_archive_path and reopened_archive_path.is_file())
    archive_sha = (
        _sha256_file(reopened_archive_path) if archive_exists and reopened_archive_path else ""
    )
    receipt_archive_sha = str(receipt.get("reopened_archive_sha256") or "")
    archive_sha_match = archive_exists and archive_sha == receipt_archive_sha
    if reopened_components is None and archive_exists and reopened_archive_path is not None:
        reopened_components = components_from_reopened_archive(
            reopened_archive_path,
            target_pcb_uuid=receiver.pcb_doc_uuid,
            project_uuid=receiver.project_uuid,
            project_name=receiver.friendly_name,
        )
    independent_verification: dict[str, Any] | None = None
    matched_rows: list[dict[str, Any]] = []
    unmatched_expected: list[dict[str, Any]] = []
    if reopened_components is not None:
        independent_verification = verify_reopened_cbb_snapshot(
            cbb_plan,
            ReceiverBoardSnapshot(
                receiver=receiver,
                components=reopened_components,
                pcb_netlist={},
                drc_summary=dict((receipt.get("verification") or {}).get("drc_reopened") or {}),
                archive_bytes=(
                    reopened_archive_path.read_bytes()
                    if archive_exists and reopened_archive_path is not None
                    else None
                ),
            ),
        )
        matched_rows, unmatched_expected = match_live_components_to_expected(
            cbb_plan, reopened_components
        )
    uid_mapping = _build_uid_mapping(cbb_plan, matched_rows)
    pad_network = _build_pad_network_report(cbb_plan, matched_rows, independent_verification)
    isolation = _build_isolation_report(composition_plan, cbb_plan, independent_verification)
    pose_verification = {
        "checked": independent_verification.get("expected_component_count", 0)
        if independent_verification is not None
        else 0,
        "hits": independent_verification.get("pose_hits", 0)
        if independent_verification is not None
        else 0,
        "misses": (
            independent_verification.get("pose_misses", [])
            if independent_verification is not None
            else []
        ),
        "all_match": bool(
            independent_verification is not None
            and independent_verification.get("pose_hits", 0)
            == independent_verification.get("expected_component_count", 0)
            and not independent_verification.get("pose_misses", [])
        ),
    }
    pcb_quality_audit = receipt_verification.get("pcb_quality_audit")
    if not isinstance(pcb_quality_audit, dict):
        pcb_quality_audit = {}
    silk_audit = pcb_quality_audit.get("silkscreen_audit")
    if not isinstance(silk_audit, dict):
        silk_audit = {}
    parallel_audit = pcb_quality_audit.get("parallel_decoupling_check")
    if not isinstance(parallel_audit, dict):
        parallel_audit = {}
    silkscreen_defects = (
        int(silk_audit.get("inverted_count", 0) or 0)
        + int(silk_audit.get("silk_overlap_count", 0) or 0)
        + int(silk_audit.get("pad_overlap_count", 0) or 0)
        + int(silk_audit.get("body_occluded_count", 0) or 0)
        + int(silk_audit.get("oob_count", 0) or 0)
    )
    drc_reopened = receipt_verification.get("drc_reopened")
    if not isinstance(drc_reopened, dict):
        drc_reopened = {}
    drc_analysis = pcb_quality_audit.get("drc_analysis")
    if not isinstance(drc_analysis, dict):
        drc_analysis = {}
    body_overlap_count = int(
        pcb_quality_audit.get(
            "body_overlap_count",
            pcb_quality_audit.get("same_side_overlap_count", 0),
        )
        or 0
    )
    pad_overlap_count = int(pcb_quality_audit.get("pad_overlap_count", 0) or 0)
    pad_body_overlap_count = int(pcb_quality_audit.get("pad_body_overlap_count", 0) or 0)
    physical_layout_clean = bool(pcb_quality_audit) and (
        int(pcb_quality_audit.get("oob_count", 0) or 0) == 0
        and body_overlap_count == 0
        and pad_overlap_count == 0
        and pad_body_overlap_count == 0
        and int(parallel_audit.get("violation_count", 0) or 0) == 0
        and silkscreen_defects == 0
    )
    receipt_verdict = str(receipt.get("verdict") or "")
    independent_verdict = (
        str(independent_verification.get("verdict") or "")
        if independent_verification is not None
        else ""
    )
    eda_reopened_verified = (
        offline_verified
        and receipt_verdict == "COMPLETED_VERIFIED_REOPENED"
        and independent_verdict == "COMPLETED_VERIFIED_REOPENED"
        and archive_sha_match
        and uid_mapping["mapping_complete"]
        and pad_network["all_expected_pins_match"]
        and isolation["verified"]
        and pose_verification["all_match"]
        and sources_unchanged
        and not extraction_issues
    )
    evidence.update(
        {
            "reopened_archive": {
                "path": str(reopened_archive_path.resolve())
                if reopened_archive_path is not None
                else None,
                "exists": archive_exists,
                "sha256": archive_sha,
                "receipt_sha256": receipt_archive_sha,
                "sha256_match": archive_sha_match,
            },
            "target_project": {
                "project_uuid": receiver.project_uuid,
                "friendly_name": receiver.friendly_name,
                "board_name": receiver.board_name,
                "schematic_uuid": receiver.schematic_uuid,
                "schematic_name": receiver.schematic_name,
                "page_uuid": receiver.page_uuid,
                "page_name": receiver.page_name,
                "pcb_doc_uuid": receiver.pcb_doc_uuid,
            },
            "approval": {
                "approval_id": approval.get("approval_id") if isinstance(approval, dict) else None,
                "approver": approval.get("approver") if isinstance(approval, dict) else None,
                "issued_at_iso": (
                    approval.get("issued_at_iso") if isinstance(approval, dict) else None
                ),
                "expires_at_iso": (
                    approval.get("expires_at_iso") if isinstance(approval, dict) else None
                ),
            },
            "safe_executor_verification": {
                "drc_reopened": drc_reopened,
                "pcb_quality_audit": pcb_quality_audit,
            },
            "physical_layout_quality": {
                "oob_count": int(pcb_quality_audit.get("oob_count", 0) or 0),
                "body_overlap_count": body_overlap_count,
                "body_overlaps": list(
                    pcb_quality_audit.get(
                        "body_overlaps",
                        pcb_quality_audit.get("same_side_overlaps", []),
                    )
                ),
                "pad_overlap_count": pad_overlap_count,
                "pad_body_overlap_count": pad_body_overlap_count,
                "envelope_overlap_count": int(
                    pcb_quality_audit.get("envelope_overlap_count", 0) or 0
                ),
                "envelope_overlaps": list(pcb_quality_audit.get("envelope_overlaps", [])),
                "same_side_overlap_count": body_overlap_count,
                "same_side_overlaps": list(pcb_quality_audit.get("body_overlaps", [])),
                "global_min_clearance_mil": pcb_quality_audit.get(
                    "global_min_physical_clearance_mil",
                    pcb_quality_audit.get("global_min_clearance_mil"),
                ),
                "parallel_decoupling_violation_count": int(
                    parallel_audit.get("violation_count", 0) or 0
                ),
                "silkscreen_defect_count": silkscreen_defects,
                "drc_passed": bool(drc_reopened.get("passed", False)),
                "drc_classification": drc_analysis.get("classification")
                or drc_reopened.get("classification"),
                "drc_total_items": drc_reopened.get("total_items"),
                "drc_item_count": drc_reopened.get("violation_count"),
                "drc_net_count": drc_reopened.get("net_count"),
                "drc_root_cause": drc_analysis.get("root_cause") or drc_reopened.get("root_cause"),
                "quality_decision": pcb_quality_audit.get("quality_decision"),
                "production_reuse_allowed": bool(
                    pcb_quality_audit.get("production_reuse_allowed", False)
                ),
                "physical_layout_clean": physical_layout_clean,
                "note": (
                    "物理布局清洁以封装本体、铜焊盘、焊盘压本体、越界、并联去耦和位号丝印为准；"
                    "完整封装包围框相交单列为 envelope_overlap，不直接等同于器件重叠。"
                    "DRC 未通过不等同于物理碰撞；未布线 No Connection 仍禁止生产复用。"
                    "EDA_REOPENED_VERIFIED 不等于物理布局、DRC 或可制造性签核。"
                ),
            },
            "independent_reopened_verification": independent_verification,
            "unmatched_expected_members": unmatched_expected[:20],
            "uid_mapping": uid_mapping,
            "pad_network_comparison": pad_network,
            "module_network_isolation": isolation,
            "pose_verification": pose_verification,
            "status": {
                "offline_extraction_verified": offline_verified,
                "eda_reopened_verified": eda_reopened_verified,
                "eda_reopened_status": (
                    "EDA_REOPENED_VERIFIED" if eda_reopened_verified else "EDA_REOPENED_FAILED"
                ),
                "overall_status": (
                    "EDA_REOPENED_VERIFIED" if eda_reopened_verified else "EDA_REOPENED_FAILED"
                ),
                "safe_executor_receipt_verdict": receipt_verdict,
                "independent_reopened_verdict": independent_verdict,
                "physical_layout_clean": physical_layout_clean,
                "drc_passed": bool(drc_reopened.get("passed", False)),
                "production_reuse_allowed": bool(
                    pcb_quality_audit.get("production_reuse_allowed", False)
                ),
                "human_authorization_required": False,
            },
            "note": (
                "EDA_REOPENED_VERIFIED 仅表示经真实人工审批与 SafeExecutor 执行后，"
                "在保存/关闭并独立重开的主 PCB 上通过了器件、UID 映射、逐焊盘网络、"
                "模块内部网络隔离和位姿核对；不代表历史资产已通过人工电气审核，"
                "也不代表 DRC、布线或可制造性签核。"
            ),
        }
    )
    return evidence


def _compatibility_summary(composition_plan: CompositionPlan) -> dict[str, int]:
    counts = Counter(check.verdict.value for check in composition_plan.compatibility_checks)
    return dict(sorted(counts.items()))


def build_approval_request(
    *,
    composition_plan: CompositionPlan,
    cbb_plan: CbbInstantiationPlan,
    extraction_dir: Path,
) -> dict[str, Any]:
    """生成待真实人工签署的审批清单；不签发、不填写任何审批令牌字段。"""
    offline, audit, extraction_issues = _load_extraction_documents(
        extraction_dir,
        composition_plan=composition_plan,
        cbb_plan=cbb_plan,
    )
    source_checks, sources_unchanged = _source_archive_checks(composition_plan)
    modules = [
        {
            "instance_id": module.instance_id,
            "asset_id": module.asset_id,
            "asset_name": module.asset_name,
            "source_project_name": module.source_project_name,
            "source_sha256": module.source_sha256,
            "source_path": module.source_path,
            "quality_level": module.quality_level.value,
            "validation_status": module.validation_status.value,
            "member_uids": module.member_uids,
            "member_designators": module.member_designators,
            "required_modifications": module.required_modifications,
        }
        for module in composition_plan.modules
    ]
    instances = [
        {
            "instance_id": instance.instance_id,
            "cbb_name": instance.cbb_name,
            "archive_path": instance.archive_path,
            "archive_sha256": instance.archive_sha256,
            "pcb_anchor_x_mil": instance.pcb_anchor_x_mil,
            "pcb_anchor_y_mil": instance.pcb_anchor_y_mil,
            "shared_power_nets": list(instance.shared_power_nets),
            "net_renames": dict(instance.net_renames),
            "members": [
                {
                    "source_designator": member.get("source_designator"),
                    "historical_unique_id": member.get("historical_unique_id"),
                    "mpn": member.get("mpn"),
                }
                for member in instance.members
            ],
        }
        for instance in cbb_plan.instances
    ]
    unreviewed = [
        module["instance_id"]
        for module in modules
        if module["quality_level"] not in _REVIEWED_QUALITY_LEVELS
    ]
    try:
        offline_source_sha = {
            str(path): sha for path, sha in dict(audit.get("source_archive_sha256") or {}).items()
        }
    except Exception:  # noqa: BLE001 - 审批清单对损坏审计保持保守
        offline_source_sha = {}
    return {
        "schema": "phase3_real_eda_composition_approval_request_v1",
        "generated_at": datetime.now(UTC).isoformat(),
        "status": "AWAITING_HUMAN_AUTHORIZATION",
        "human_authorization_required": True,
        "ai_or_agent_approval_prohibited": True,
        "execution_object": {
            "action": "新建独立 EDA 工程 -> 原生 CBB 多实例放置 -> 同步 PCB -> 保存/关闭 -> 独立重开验收",
            "target_project_friendly_name": cbb_plan.receiver_friendly_name,
            "target_project_description": cbb_plan.description,
            "board_width_mil": cbb_plan.board_width_mil,
            "board_height_mil": cbb_plan.board_height_mil,
            "template_epro2": cbb_plan.instances[0].archive_path,
            "template_epro2_sha256": cbb_plan.instances[0].archive_sha256,
            "source_project_write": False,
            "creates_new_project": True,
            "uses_safe_executor": True,
            "cbb_plan_path": str((extraction_dir / "cbb_instantiation_plan.json").resolve()),
            "cbb_plan_digest": cbb_plan.digest(),
            "composition_id": composition_plan.composition_id,
            "composition_plan_digest": composition_plan.plan_digest,
            "extraction_dir": str(extraction_dir.resolve()),
        },
        "composition_notes": list(composition_plan.notes),
        "assets": modules,
        "source_archives": {
            "checks": source_checks,
            "unchanged_now": sources_unchanged,
            "offline_audit_source_sha256": offline_source_sha,
        },
        "cbb_instances": instances,
        "offline_extraction": {
            "verdict": offline.get("verdict"),
            "issues": list(offline.get("issues", [])),
            "extraction_identity_issues": extraction_issues,
            "source_unchanged_after_extraction": bool(
                audit.get("source_unchanged_after_extraction", False)
            ),
            "eda_write_executed": bool(audit.get("eda_write_executed", False)),
        },
        "asset_reuse_quality": offline.get("asset_reuse_quality")
        or {
            "gate": "asset_reuse_quality_gate_v1",
            "decisions": dict(audit.get("asset_quality_decisions") or {}),
            "reports": [],
        },
        "compatibility": {
            "overall_verdict": composition_plan.overall_verdict.value,
            "summary": _compatibility_summary(composition_plan),
            "unresolved_risks": list(composition_plan.unresolved_risks),
            "unknown_information": list(composition_plan.unknown_information),
            "not_implemented": [
                {"item": item.item, "reason": item.reason, "status": item.status}
                for item in composition_plan.not_implemented
            ],
        },
        "asset_review": {
            "status": ("UNREVIEWED_ASSETS_PRESENT" if unreviewed else "ALL_ASSETS_REVIEWED"),
            "unreviewed_instance_ids": unreviewed,
            "quality_levels_are_not_auto_promoted": True,
            "electrical_validation": "NOT_PERFORMED",
        },
        "risks": [
            "被选历史资产当前均未达到 REVIEWED 及以上；本次只验证组合机制与 EDA 重开一致性，不代表电气签核。",
            "组合总体兼容性为 NEEDS_REVIEW；UNKNOWN/NEEDS_REVIEW 项未因执行而关闭。",
            "真实执行会创建一个新的独立 EDA 工程；不会修改历史源工程、main、冻结标签或 contracts/。",
            "真实执行会写入嘉立创 EDA 云端工程；必须使用真实人工审批令牌，AI/Agent 不得代批。",
            "真实重开后仍需核对 UID 映射、逐焊盘网络、内部私有网隔离与位姿；任一失败不得判成功。",
            "资产复用质量门禁只允许实验性复用，不提升资产等级，也不构成电气或生产签核。",
            "当前离线阶段缺少目标工程完整原生 DRC；真实重开后必须补齐逐项 DRC 明细，未通过前禁止生产复用。",
        ],
        "approval_checklist": [
            "确认 CompositionPlan 与 CBB 计划摘要、来源归档 SHA-256 未被篡改。",
            "确认参与组合的模块来源、资产 ID、成员 UID、质量等级和未关闭风险已阅读。",
            "确认目标为新建独立 EDA 工程，不使用历史源工程作为写入目标。",
            "确认真实审批令牌由人类填写并由人类本人签署，AI/Agent 不得代填或伪造审批人。",
            "确认审批令牌绑定当前 cbb_plan_digest，且限时一次性使用。",
            "确认执行后必须保存、关闭并在全新独立会话重开，完成 UID/焊盘网络/隔离/位姿核对。",
            "确认真实重开结果必须与本离线审批清单分开汇报，不得用 OFFLINE_EXTRACTION_VERIFIED 冒充。",
            "确认已阅读 asset_reuse_quality 的逐项裁决与限制；REJECT_REUSE/MANUAL_REVIEW_REQUIRED 不得被审批令牌覆盖。",
        ],
        "approval_token_template": {
            "approval_id": "<由人类填写>",
            "approver": "<由人类填写，禁止 AI/Agent 标识>",
            "confirmation": "CONFIRM",
            "plan_digest": cbb_plan.digest(),
            "issued_at_iso": "<由人类填写 ISO-8601 UTC 时间>",
            "expires_at_iso": "<由人类填写 ISO-8601 UTC 时间>",
            "required_fields": list(_APPROVAL_FIELDS),
        },
        "post_approval_command": (
            "python -m eda_agent.safe_executor.cbb_executor execute "
            f'--plan "{extraction_dir / "cbb_instantiation_plan.json"}" '
            '--approval "<人类签署的审批令牌.json>" '
            '--evidence-dir "<新的独立执行证据目录>"'
        ),
        "note": (
            "本文件是审批申请清单，不是审批令牌；未获真实人工明确授权前禁止执行真实 EDA 写入。"
        ),
    }


def _markdown_table(headers: list[str], rows: list[list[str]]) -> list[str]:
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(row) + " |")
    return lines


def render_phase3_evidence_markdown(evidence: dict[str, Any]) -> str:
    """渲染 Phase 3 证据摘要；完整机器可读字段以 JSON 为准。"""
    status = evidence["status"]
    lines = [
        "# Phase 3 真实 EDA 组合验收证据（自动生成）",
        "",
        f"- 生成时间：`{evidence['generated_at']}`",
        f"- 总体状态：`{status['overall_status']}`",
        f"- 离线提取验证：`{status['offline_extraction_verified']}`",
        f"- 真实 EDA 重开验证：`{status['eda_reopened_verified']}`",
        f"- 证明范围：`{evidence['verification_scope']['scope']}`",
        f"- 资产审核状态：`{evidence['composition']['asset_review_status']}`",
        f"- 电气验证：`{evidence['verification_scope']['electrical_validation']}`",
        f"- 非量产签核：`{evidence['verification_scope']['not_a_production_signoff']}`",
        "",
        "> 注意：`OFFLINE_EXTRACTION_VERIFIED` 只代表离线 CBB 提取与静态复核；"
        "只有同时具备真实人工审批、SafeExecutor 回执和独立重开归档，才可标记 "
        "`EDA_REOPENED_VERIFIED`。本报告不代表历史资产电气审核通过。",
        "",
        "## 1. 组合与来源",
        "",
        f"- 组合 ID：`{evidence['composition']['composition_id']}`",
        f"- 组合计划摘要：`{evidence['composition']['plan_digest']}`",
        f"- CBB 计划 ID：`{evidence['cbb_plan']['plan_id']}`",
        f"- CBB 计划摘要：`{evidence['cbb_plan']['plan_digest']}`",
        f"- 目标工程名称：`{evidence['cbb_plan']['receiver_friendly_name']}`",
        f"- 目标板尺寸：`{evidence['cbb_plan']['board_width_mil']} x "
        f"{evidence['cbb_plan']['board_height_mil']} mil`",
        f"- 来源归档当前未变化：`{evidence['source_archives']['unchanged_now']}`",
        "",
    ]
    asset_rows = [
        [
            str(module["instance_id"]),
            str(module["asset_id"]),
            str(module["asset_name"]),
            str(module["source_project_name"]),
            str(module["quality_level"]),
            str(module["validation_status"]),
        ]
        for module in evidence["composition"]["modules"]
    ]
    lines.extend(
        _markdown_table(
            ["实例", "资产 ID", "资产名", "来源工程", "质量等级", "验证状态"], asset_rows
        )
    )
    lines.extend(["", "## 2. 离线提取结果", ""])
    lines.append(
        f"- 离线 verdict：`{evidence['offline_extraction']['verdict']}`；"
        f"issues={len(evidence['offline_extraction']['issues'])}；"
        f"来源提取后未变化：`{evidence['offline_extraction']['source_unchanged_after_extraction']}`"
    )
    lines.extend(["", "## 3. 真实 EDA 重开结果", ""])
    if evidence["target_project"] is None:
        lines.extend(
            [
                "- 尚未执行真实 EDA 写入。",
                "- 必须先完成真实人工审批，再通过 SafeExecutor 执行并保存/关闭/独立重开。",
            ]
        )
    else:
        target = evidence["target_project"]
        archive = evidence["reopened_archive"]
        lines.extend(
            [
                f"- 目标工程 UUID：`{target['project_uuid']}`",
                f"- 目标工程友好名：`{target['friendly_name']}`",
                f"- 宿主主 PCB UUID：`{target['pcb_doc_uuid']}`",
                f"- 重开归档：`{archive['path']}`",
                f"- 重开归档 SHA-256：`{archive['sha256']}`",
                f"- 与 SafeExecutor 回执 SHA 一致：`{archive['sha256_match']}`",
                f"- SafeExecutor 回执 verdict：`{status['safe_executor_receipt_verdict']}`",
                f"- 独立重开复验 verdict：`{status['independent_reopened_verdict']}`",
            ]
        )
        if isinstance(evidence.get("approval"), dict):
            lines.append(
                f"- 真实人工审批：`{evidence['approval'].get('approval_id')}` / "
                f"`{evidence['approval'].get('approver')}`"
            )
        lines.extend(["", "### 3.1 UID 对照", ""])
        uid_rows = [
            [
                str(row["instance_id"]),
                str(row["source_designator"]),
                str(row["historical_unique_id"]),
                str(row["live_designator"]),
                str(row["reopened_unique_id"]),
                "是" if row["mapped"] else "否",
            ]
            for row in evidence["uid_mapping"]["rows"]
        ]
        lines.extend(
            _markdown_table(
                ["实例", "源位号", "历史资产 UID", "重开位号", "重开 UID", "已映射"], uid_rows
            )
        )
        lines.extend(["", "### 3.2 完整焊盘网络对照", ""])
        pad_rows = [
            [
                str(row["instance_id"]),
                str(row["source_designator"]),
                str(row["pin"]),
                str(row["expected_net"]),
                str(row["reopened_net"]),
                str(row["status"]),
            ]
            for row in evidence["pad_network_comparison"]["rows"]
        ]
        lines.extend(
            _markdown_table(["实例", "位号", "焊盘", "预期网络", "重开网络", "状态"], pad_rows)
        )
        lines.extend(["", "### 3.3 模块内部网络隔离", ""])
        isolation = evidence["module_network_isolation"]
        for row in isolation["private_nets"]:
            lines.append(
                f"- {row['instance_id']} 内部网 `{row['expected_internal_net']}` -> "
                f"`{row['reopened_actual_nets']}`，隔离：`{row['isolated']}`"
            )
        for row in isolation["cross_instance_shared_nets"]:
            lines.append(
                f"- {row['instance_a']} / {row['instance_b']} 共同网络："
                f"`{row['common_actual_nets']}`；允许共享：`{row['allowed_shared_nets']}`；"
                f"意外共享：`{row['unexpected_common_nets']}`"
            )
        lines.extend(["", "### 3.4 位姿", ""])
        pose = evidence["pose_verification"]
        lines.append(
            f"- 核验 {pose['hits']}/{pose['checked']} 个器件位姿，全部匹配：`{pose['all_match']}`"
        )
        lines.extend(["", "### 3.5 物理布局与 DRC 单列披露", ""])
        physical = evidence.get("physical_layout_quality")
        if isinstance(physical, dict):
            lines.extend(
                [
                    f"- 越界器件数：`{physical['oob_count']}`",
                    f"- 同面器件重叠对数：`{physical['same_side_overlap_count']}`",
                    f"- 同面重叠明细：`{physical['same_side_overlaps']}`",
                    f"- 并联去耦违规数：`{physical['parallel_decoupling_violation_count']}`",
                    f"- 丝印缺陷数：`{physical['silkscreen_defect_count']}`",
                    f"- 原生 DRC 通过：`{physical['drc_passed']}`（条目数 "
                    f"`{physical['drc_total_items']}`）",
                    f"- 物理布局清洁：`{physical['physical_layout_clean']}`",
                    f"- 说明：{physical['note']}",
                ]
            )
        lines.extend(["", "### 3.6 结论", ""])
        lines.append(
            "- 真实重开验收结论："
            f"`{status['eda_reopened_status']}`。该结论仅覆盖组合机制与重开一致性，"
            "不覆盖电气性能、DRC、布线、制造或资产人工审核。"
        )
    lines.extend(["", "## 4. 未关闭风险与边界", ""])
    lines.append(f"- 组合总体兼容性：`{evidence['composition']['overall_verdict']}`。")
    lines.append("- 历史资产质量等级未自动提升；结论不得作为电气签核或量产签核。")
    lines.append("- 真实 EDA 写入必须绑定当前 CBB 计划摘要与真实人工审批；AI/Agent 不得代批。")
    lines.append("")
    return "\n".join(lines)


def write_phase3_evidence(
    evidence: dict[str, Any],
    *,
    output_dir: Path,
    stem: str = "phase3_evidence",
) -> tuple[Path, Path]:
    """写出机器可读 JSON 与人工可读 Markdown。"""
    json_path = output_dir / f"{stem}.json"
    markdown_path = output_dir / f"{stem}.md"
    atomic_write_json(json_path, evidence)
    atomic_write_text(markdown_path, render_phase3_evidence_markdown(evidence))
    return json_path, markdown_path


def write_approval_request(
    request: dict[str, Any],
    *,
    output_dir: Path,
    stem: str = "approval_request",
) -> tuple[Path, Path]:
    """写出审批申请清单 JSON 与 Markdown；不签发令牌。"""
    json_path = output_dir / f"{stem}.json"
    markdown_path = output_dir / f"{stem}.md"
    atomic_write_json(json_path, request)
    lines = [
        "# Phase 3 真实 EDA 写入审批清单（待人工授权）",
        "",
        f"- 状态：`{request['status']}`",
        f"- 需要真实人工授权：`{request['human_authorization_required']}`",
        f"- 禁止 AI/Agent 代批：`{request['ai_or_agent_approval_prohibited']}`",
        "",
        "> 本文件不是审批令牌，不会触发真实 EDA 写入。请人工阅读后，"
        "由人类本人填写并签署绑定 CBB 计划摘要的限时一次性审批令牌。",
        "",
        "## 执行对象",
        "",
    ]
    for key, value in request["execution_object"].items():
        lines.append(f"- `{key}`：`{value}`")
    lines.extend(["", "## 参与模块与资产来源", ""])
    asset_rows = [
        [
            str(asset["instance_id"]),
            str(asset["asset_id"]),
            str(asset["asset_name"]),
            str(asset["source_project_name"]),
            str(asset["quality_level"]),
            str(asset["validation_status"]),
        ]
        for asset in request["assets"]
    ]
    lines.extend(
        _markdown_table(
            ["实例", "资产 ID", "资产名", "来源工程", "质量等级", "验证状态"], asset_rows
        )
    )
    lines.extend(["", "## CBB 实例与冻结归档", ""])
    for instance in request["cbb_instances"]:
        lines.append(
            f"- `{instance['instance_id']}` -> `{instance['cbb_name']}`；"
            f"归档 SHA-256 `{instance['archive_sha256']}`；"
            f"锚点 ({instance['pcb_anchor_x_mil']}, {instance['pcb_anchor_y_mil']}) mil；"
            f"共享网络 {instance['shared_power_nets']}"
        )
    lines.extend(["", "## 兼容性与未关闭风险", ""])
    lines.append(
        f"- 总体兼容性：`{request['compatibility']['overall_verdict']}`；"
        f"统计：`{request['compatibility']['summary']}`"
    )
    if request.get("composition_notes"):
        lines.append("- 组合规划备注：" + "；".join(request["composition_notes"]))
    for risk in request["compatibility"]["unresolved_risks"]:
        lines.append(f"- 风险：{risk}")
    for unknown in request["compatibility"]["unknown_information"]:
        lines.append(f"- 未知：{unknown}")
    lines.extend(["", "## 审批检查清单", ""])
    for item in request["approval_checklist"]:
        lines.append(f"- [ ] {item}")
    lines.extend(
        [
            "",
            "## 审批令牌模板（由人类填写）",
            "",
            "```json",
            json.dumps(request["approval_token_template"], ensure_ascii=False, indent=2),
            "```",
            "",
            "## 审批后执行命令",
            "",
            "```powershell",
            request["post_approval_command"],
            "```",
            "",
            f"说明：{request['note']}",
            "",
        ]
    )
    atomic_write_text(markdown_path, "\n".join(lines))
    return json_path, markdown_path
