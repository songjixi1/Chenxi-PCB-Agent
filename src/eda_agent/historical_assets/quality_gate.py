"""历史资产复用前质量门禁：几何、完整原生 DRC、网络完整性与质量等级约束。

本模块只给出确定性复用裁决，不执行任何 EDA 写入，也不修改资产质量等级。
关键原则：
- 铜焊盘、封装本体（COMPONENT_SHAPE）碰撞与完整封装包围框相交严格区分；
- 原生 DRC 以 ``checkDetailed`` 的逐项明细为准，不再把顶层分组数量当成违例数量；
- 无走线导致的 ``No Connection`` 会如实保留为 DRC 未通过，并仅在穷尽核对全部
  多焊盘网络后标记为“未布线”限制，绝不把 DRC 改写成通过；
- 资产等级只能由真实工程师审核流程变更，本模块输出 ``quality_level_after`` 永远等于输入。
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from eda_agent.pcb_organizer.generic_board import audit_physical_layout


class ReuseDecision(StrEnum):
    """资产复用裁决。"""

    REJECT_REUSE = "REJECT_REUSE"
    MANUAL_REVIEW_REQUIRED = "MANUAL_REVIEW_REQUIRED"
    EXPERIMENTAL_REUSE_ALLOWED = "EXPERIMENTAL_REUSE_ALLOWED"


class QualityFinding(BaseModel):
    """单条质量发现，保留可追溯证据。"""

    model_config = ConfigDict(extra="forbid")

    code: str
    severity: str = "INFO"
    blocking: bool = False
    message: str
    evidence: dict[str, Any] = Field(default_factory=dict)


class AssetReuseQualityReport(BaseModel):
    """单个资产实例的复用质量报告。"""

    model_config = ConfigDict(extra="forbid")

    report_schema: str = "asset_reuse_quality_report_v1"
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    asset_id: str
    asset_name: str
    instance_id: str | None = None
    quality_level_before: str
    quality_level_after: str
    validation_status: str
    not_promoted: bool = True
    decision: ReuseDecision
    production_reuse_allowed: bool = False
    restrictions: list[str] = Field(default_factory=list)
    findings: list[QualityFinding] = Field(default_factory=list)
    checks: dict[str, Any] = Field(default_factory=dict)
    evidence: dict[str, Any] = Field(default_factory=dict)


def _pad_index(board: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    if not board:
        return result
    for comp in board.get("components", []):
        pid = str(comp.get("pid") or "")
        for pad in comp.get("pads", []):
            pid_local = str(pad.get("id") or "")
            token = pid + pid_local
            if token:
                result[token] = {
                    "component": str(comp.get("des") or ""),
                    "pin": str(pad.get("num") or ""),
                    "net": str(pad.get("net") or ""),
                }
    return result


def _board_net_pads(board: dict[str, Any] | None) -> dict[str, list[tuple[str, str]]]:
    result: dict[str, list[tuple[str, str]]] = defaultdict(list)
    if not board:
        return result
    for comp in board.get("components", []):
        des = str(comp.get("des") or "")
        for pad in comp.get("pads", []):
            net = str(pad.get("net") or "")
            if net:
                result[net].append((des, str(pad.get("num") or "")))
    return result


def analyze_native_drc(
    drc_details: dict[str, Any] | None,
    *,
    board: dict[str, Any] | None,
    routing_summary: dict[str, Any] | None,
    previous_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """解析 ``pcb_Drc.checkDetailed`` 原始明细并给出可解释分类。

    分类只回答“检查是否通过 / 未通过的原因是什么”，不会把未通过改成通过。
    """
    if not isinstance(drc_details, dict) or not drc_details:
        return {
            "classification": "MISSING",
            "complete": False,
            "passed": False,
            "state": None,
            "total_count": None,
            "error_types": [],
            "violations": [],
            "groups": [],
            "root_cause": "未提供完整原生 DRC 明细，禁止判定 DRC 通过",
            "expected_unrouted_no_connection": False,
            "routing_summary": dict(routing_summary or {}),
            "previous_summary": dict(previous_summary or {}),
        }

    violations_raw = drc_details.get("violations")
    groups_raw = drc_details.get("groups")
    total = drc_details.get("totalCount")
    failed_items = drc_details.get("failedItems")
    state = drc_details.get("state")
    complete = (
        state in ("passed", "failed")
        and isinstance(violations_raw, list)
        and type(total) is int
        and total == len(violations_raw)
        and failed_items == 0
        and ((state == "passed") == (len(violations_raw) == 0))
    )
    violations: list[dict[str, Any]] = []
    pad_index = _pad_index(board)
    mapping_missing: list[str] = []
    if isinstance(violations_raw, list):
        for row in violations_raw:
            if not isinstance(row, dict):
                continue
            obj1 = str(row.get("obj1") or "")
            mapped = pad_index.get(obj1)
            item = {
                "rule_name": row.get("ruleName"),
                "error_type": str(row.get("errorType") or ""),
                "layer_ids": list(row.get("layerIds") or []),
                "position": dict(row.get("position") or {}),
                "obj1": obj1,
                "obj1_type": row.get("obj1Type"),
                "global_index": row.get("globalIndex"),
            }
            if mapped is not None:
                item["component"] = mapped["component"]
                item["pin"] = mapped["pin"]
                item["net"] = mapped["net"]
            elif row.get("errorType") == "No Connection":
                mapping_missing.append(obj1)
            violations.append(item)

    error_types = sorted(Counter(str(v["error_type"]) for v in violations))
    routing = {str(k): int(v or 0) for k, v in dict(routing_summary or {}).items()}
    routing_empty = bool(routing) and all(value == 0 for value in routing.values())
    net_pads = _board_net_pads(board)
    multi_pad_pads = {
        (des, pin): net for net, pads in net_pads.items() if len(pads) >= 2 for des, pin in pads
    }
    no_connection_rows = [v for v in violations if v["error_type"] == "No Connection"]
    no_connection_pad_keys = [
        (str(v.get("component")), str(v.get("pin")))
        for v in no_connection_rows
        if v.get("component") and v.get("pin")
    ]
    expected_unrouted = (
        complete
        and state == "failed"
        and error_types == ["No Connection"]
        and routing_empty
        and not mapping_missing
        and bool(multi_pad_pads)
        and len(no_connection_rows) == len(multi_pad_pads)
        and sorted(no_connection_pad_keys) == sorted(multi_pad_pads)
        and all(
            str(v.get("net") or "") in net_pads and len(net_pads[str(v.get("net") or "")]) >= 2
            for v in no_connection_rows
        )
    )
    if not complete:
        classification = "INCOMPLETE"
        root_cause = "原生 DRC 明细缺失、总数不一致或状态未知，禁止判定通过"
    elif state == "passed":
        classification = "PASSED"
        root_cause = "完整原生 DRC 明细为 0 项违例"
    elif expected_unrouted:
        classification = "UNROUTED_ONLY"
        root_cause = (
            f"板内走线/过孔/铺铜均为 0，{len(no_connection_rows)} 个焊盘级 No Connection "
            f"覆盖 {sum(1 for pads in net_pads.values() if len(pads) >= 2)} 个多焊盘网络；"
            "根因是未布线而非封装重叠，DRC 仍未通过，生产复用前必须完成布线与复检"
        )
    else:
        classification = "FAILED_OTHER"
        root_cause = "存在非“未布线”原因的原生 DRC 违例，禁止复用"
    groups = []
    if isinstance(groups_raw, list):
        for row in groups_raw:
            if isinstance(row, dict):
                groups.append(
                    {
                        "name": str(row.get("name") or ""),
                        "count": row.get("count"),
                    }
                )
    return {
        "classification": classification,
        "complete": complete,
        "passed": bool(complete and state == "passed" and not violations),
        "state": state,
        "total_count": total,
        "failed_items": failed_items,
        "error_types": error_types,
        "groups": groups,
        "violations": violations,
        "mapped_pad_count": sum(1 for v in violations if v.get("component")),
        "mapping_missing": mapping_missing,
        "net_count": len({str(v.get("net")) for v in violations if v.get("net")}),
        "nets": sorted({str(v.get("net")) for v in violations if v.get("net")}),
        "multi_pad_net_count": sum(1 for pads in net_pads.values() if len(pads) >= 2),
        "multi_pad_pad_count": len(multi_pad_pads),
        "routing_summary": routing,
        "root_cause": root_cause,
        "expected_unrouted_no_connection": expected_unrouted,
        "previous_summary": dict(previous_summary or {}),
    }


def summarize_network_integrity(instance_report: dict[str, Any] | None) -> dict[str, Any]:
    """从既有离线复核实例报告提取网络完整性事实；缺证不是通过。"""
    if not instance_report:
        return {
            "complete": False,
            "verdict": "MISSING",
            "issues": ["缺少离线网络完整性复核实例报告"],
            "schematic_pin_connections_ok": False,
            "pin_net_diff_count": None,
            "designator_match": False,
            "uid_match": False,
            "historical_uid_match": False,
            "boundary_nets_match": False,
        }
    issues = list(instance_report.get("issues") or [])
    if not issues and instance_report.get("verdict") != "OK":
        issues.append(f"离线复核实例状态为 {instance_report.get('verdict')}")
    return {
        "complete": True,
        "verdict": str(instance_report.get("verdict") or "MISSING"),
        "issues": issues,
        "schematic_pin_connections_ok": bool(instance_report.get("schematic_pin_connections_ok")),
        "schematic_pin_issue_count": len(
            instance_report.get("schematic_pin_connection_issues") or []
        ),
        "pin_net_diff_count": int(instance_report.get("pin_net_diff_count") or 0),
        "designator_match": bool(instance_report.get("designator_match")),
        "uid_match": bool(instance_report.get("uid_match")),
        "historical_uid_match": bool(instance_report.get("historical_uid_match")),
        "boundary_nets_match": bool(instance_report.get("boundary_nets_match")),
        "member_net_count": instance_report.get("member_net_count"),
        "pin_net_diffs": list(instance_report.get("pin_net_diffs") or [])[:20],
    }


def evaluate_asset_reuse_quality(
    *,
    asset_id: str,
    asset_name: str,
    quality_level: str,
    validation_status: str,
    instance_id: str | None = None,
    geometry_audit: dict[str, Any] | None = None,
    drc_details: dict[str, Any] | None = None,
    drc_audit: dict[str, Any] | None = None,
    network_audit: dict[str, Any] | None = None,
    source_integrity: dict[str, Any] | None = None,
    evidence: dict[str, Any] | None = None,
    require_drc: bool = False,
    previous_drc_summary: dict[str, Any] | None = None,
    board: dict[str, Any] | None = None,
    drc_routing_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """计算单实例复用裁决；任何输入都不允许改变资产质量等级。"""
    findings: list[QualityFinding] = []
    restrictions: list[str] = []
    checks: dict[str, Any] = {}

    geometry_ok = False
    geometry_verified = False
    if geometry_audit is None:
        findings.append(
            QualityFinding(
                code="GEOMETRY_EVIDENCE_MISSING",
                severity="HIGH",
                blocking=True,
                message="缺少封装/焊盘/越界/丝印物理质量审计，不能自动复用",
            )
        )
        checks["geometry"] = None
    else:
        geometry_verified = bool(geometry_audit.get("body_geometry_verified"))
        checks["geometry"] = geometry_audit
        if geometry_audit.get("body_geometry_fallback_designators"):
            envelope_overlaps = int(geometry_audit.get("envelope_overlap_count", 0) or 0)
            findings.append(
                QualityFinding(
                    code="GEOMETRY_BODY_FALLBACK",
                    severity="HIGH" if envelope_overlaps else "WARNING",
                    blocking=envelope_overlaps > 0,
                    message=(
                        "存在无法区分封装本体与完整包围框的器件，且其完整包围框与其他器件相交，"
                        "不能证明无本体重叠，必须人工复核"
                        if envelope_overlaps
                        else "封装本体层缺失，但完整包围框与其他器件不相交；按保守包含关系不存在本体重叠"
                    ),
                    evidence={
                        "designators": list(
                            geometry_audit.get("body_geometry_fallback_designators") or []
                        ),
                        "envelope_overlap_count": envelope_overlaps,
                    },
                )
            )
        if geometry_audit.get("oob_count", 0):
            findings.append(
                QualityFinding(
                    code="OUT_OF_BOUNDS",
                    severity="CRITICAL",
                    blocking=True,
                    message=f"存在 {geometry_audit['oob_count']} 个越界器件",
                    evidence={"components": geometry_audit.get("oob_components")},
                )
            )
        if geometry_audit.get("body_overlap_count", 0):
            findings.append(
                QualityFinding(
                    code="COMPONENT_BODY_OVERLAP",
                    severity="CRITICAL",
                    blocking=True,
                    message=f"存在 {geometry_audit['body_overlap_count']} 对真实封装本体重叠",
                    evidence={"pairs": geometry_audit.get("body_overlaps")},
                )
            )
        if geometry_audit.get("pad_overlap_count", 0):
            findings.append(
                QualityFinding(
                    code="COPPER_PAD_OVERLAP",
                    severity="CRITICAL",
                    blocking=True,
                    message=f"存在 {geometry_audit['pad_overlap_count']} 对铜焊盘重叠",
                    evidence={"pairs": geometry_audit.get("pad_overlaps")},
                )
            )
        if geometry_audit.get("pad_body_overlap_count", 0):
            findings.append(
                QualityFinding(
                    code="PAD_BODY_OVERLAP",
                    severity="CRITICAL",
                    blocking=True,
                    message=f"存在 {geometry_audit['pad_body_overlap_count']} 对焊盘压覆其他器件本体",
                    evidence={"pairs": geometry_audit.get("pad_body_overlaps")},
                )
            )
        silk = geometry_audit.get("silkscreen_audit") or {}
        silk_defects = sum(
            int(silk.get(key, 0) or 0)
            for key in (
                "inverted_count",
                "silk_overlap_count",
                "pad_overlap_count",
                "body_occluded_count",
                "oob_count",
            )
        )
        silk_scope = str(geometry_audit.get("silkscreen_audit_scope") or "POST_PLACEMENT")
        if silk_defects and silk_scope == "PRE_PLACEMENT_PENDING":
            findings.append(
                QualityFinding(
                    code="SILKSCREEN_PRE_PLACEMENT_PENDING",
                    severity="WARNING",
                    blocking=False,
                    message=(
                        f"提取归档中原始位号丝印有 {silk_defects} 项待整理；"
                        "SafeExecutor 放置后会执行丝印整理，最终仍以真实重开目标板审计为准"
                    ),
                    evidence=silk,
                )
            )
        elif silk_defects:
            findings.append(
                QualityFinding(
                    code="SILKSCREEN_DEFECT",
                    severity="HIGH",
                    blocking=True,
                    message=f"存在 {silk_defects} 项位号丝印缺陷",
                    evidence=silk,
                )
            )
        parallel = geometry_audit.get("parallel_decoupling_check") or {}
        if int(parallel.get("violation_count", 0) or 0):
            findings.append(
                QualityFinding(
                    code="PARALLEL_DECOUPLING_VIOLATION",
                    severity="HIGH",
                    blocking=True,
                    message=f"存在 {parallel['violation_count']} 对并联去耦布局违规",
                    evidence=parallel,
                )
            )
        min_clearance = float(geometry_audit.get("global_min_physical_clearance_mil", 0.0) or 0.0)
        if 0.0 < min_clearance < 20.0:
            findings.append(
                QualityFinding(
                    code="TIGHT_PHYSICAL_CLEARANCE",
                    severity="WARNING",
                    blocking=False,
                    message=(
                        f"最小物理净距 {min_clearance} mil 低于既有 20 mil 布局净距参考值，"
                        "需工程师确认装配/维修净距"
                    ),
                    evidence={
                        "pair": geometry_audit.get("global_min_physical_clearance_pair"),
                        "min_clearance_mil": min_clearance,
                    },
                )
            )
        # 尚未放入宿主的独立 CBB 只能审查模块内部碰撞。缺板框不能签核主板。
        outline_pending = (
            silk_scope == "PRE_PLACEMENT_PENDING"
            and geometry_audit.get("outline_verified") is False
            and geometry_audit.get("oob_count") is None
        )
        geometry_ok = (
            (outline_pending or geometry_audit.get("outline_verified") is not False)
            and int(geometry_audit.get("oob_count", 0) or 0) == 0
            and int(geometry_audit.get("body_overlap_count", 0) or 0) == 0
            and int(geometry_audit.get("pad_overlap_count", 0) or 0) == 0
            and int(geometry_audit.get("pad_body_overlap_count", 0) or 0) == 0
            and int(parallel.get("violation_count", 0) or 0) == 0
            and (silk_defects == 0 or silk_scope == "PRE_PLACEMENT_PENDING")
        )
        geometry_view = dict(geometry_audit)
        geometry_view["hard_passed"] = geometry_ok and not outline_pending
        if outline_pending:
            geometry_view["outline_audit_scope"] = "POST_PLACEMENT_REQUIRED"
            geometry_verified = False
        if geometry_view["hard_passed"]:
            geometry_view["hard_failure_reasons"] = []
        checks["geometry"] = geometry_view

    # DRC：有原始完整明细时优先解析；否则接受调用方已解析结果。
    if drc_details is not None:
        drc = analyze_native_drc(
            drc_details,
            board=board,
            routing_summary=(
                drc_routing_summary
                if drc_routing_summary is not None
                else (geometry_audit or {}).get("routing_summary")
            ),
            previous_summary=previous_drc_summary,
        )
    elif drc_audit is not None:
        drc = dict(drc_audit)
    else:
        drc = {
            "classification": "MISSING",
            "complete": False,
            "passed": False,
            "root_cause": "未提供完整原生 DRC 明细",
            "expected_unrouted_no_connection": False,
            "violations": [],
            "error_types": [],
            "nets": [],
        }
    checks["drc"] = drc
    drc_class = str(drc.get("classification") or "MISSING")
    if drc_class == "MISSING" and not require_drc:
        findings.append(
            QualityFinding(
                code="DRC_POST_PLACEMENT_REQUIRED",
                severity="HIGH",
                blocking=False,
                message="当前阶段没有目标板完整 DRC；实验性复用后必须在真实接收工程完成布线与完整 DRC 复检",
                evidence={"required_after_reuse": True},
            )
        )
    elif drc_class == "UNROUTED_ONLY":
        findings.append(
            QualityFinding(
                code="DRC_UNROUTED_ONLY",
                severity="HIGH",
                blocking=False,
                message=(
                    f"原生 DRC 未通过：{drc.get('total_count')} 个焊盘级 No Connection，"
                    f"根因为 {drc.get('multi_pad_net_count')} 个多焊盘网络未布线；不是 DRC 通过"
                ),
                evidence={
                    "nets": drc.get("nets"),
                    "routing_summary": drc.get("routing_summary"),
                    "total_count": drc.get("total_count"),
                },
            )
        )
    elif drc_class == "PASSED":
        findings.append(
            QualityFinding(
                code="DRC_PASSED",
                severity="INFO",
                blocking=False,
                message="完整原生 DRC 明细为 0 项违例",
                evidence={"previous_summary": drc.get("previous_summary")},
            )
        )
    elif drc_class == "INCOMPLETE":
        findings.append(
            QualityFinding(
                code="DRC_INCOMPLETE",
                severity="HIGH",
                blocking=True,
                message=str(drc.get("root_cause") or "原生 DRC 明细不完整"),
                evidence={"state": drc.get("state"), "total_count": drc.get("total_count")},
            )
        )
    elif drc_class == "FAILED_OTHER":
        findings.append(
            QualityFinding(
                code="DRC_FAILED",
                severity="CRITICAL",
                blocking=True,
                message=str(drc.get("root_cause") or "存在非未布线原因的 DRC 违例"),
                evidence={
                    "error_types": drc.get("error_types"),
                    "violations": drc.get("violations", [])[:20],
                },
            )
        )

    network_ok = False
    if network_audit is None:
        findings.append(
            QualityFinding(
                code="NETWORK_EVIDENCE_MISSING",
                severity="HIGH",
                blocking=True,
                message="缺少网络完整性/原理图引脚连通复核，不能自动复用",
            )
        )
    else:
        checks["network"] = network_audit
        network_ok = bool(
            network_audit.get("complete")
            and network_audit.get("verdict") == "OK"
            and network_audit.get("schematic_pin_connections_ok")
            and int(network_audit.get("pin_net_diff_count") or 0) == 0
            and network_audit.get("designator_match")
            and network_audit.get("uid_match")
            and network_audit.get("historical_uid_match")
            and network_audit.get("boundary_nets_match")
        )
        if not network_ok:
            findings.append(
                QualityFinding(
                    code="NETWORK_INTEGRITY_FAILED",
                    severity="CRITICAL",
                    blocking=True,
                    message="网络完整性或原理图引脚连通未通过",
                    evidence={"issues": network_audit.get("issues")},
                )
            )

    source_ok = True
    if source_integrity is not None:
        checks["source_integrity"] = source_integrity
        source_ok = bool(source_integrity.get("unchanged", True)) and bool(
            source_integrity.get("sha256_match", True)
        )
        if not source_ok:
            findings.append(
                QualityFinding(
                    code="SOURCE_ARCHIVE_DRIFT",
                    severity="CRITICAL",
                    blocking=True,
                    message="来源归档或源 SHA-256 不一致，拒绝复用",
                    evidence=source_integrity,
                )
            )

    quality_after = quality_level
    checks["quality"] = {
        "quality_level_before": quality_level,
        "quality_level_after": quality_after,
        "validation_status": validation_status,
        "not_promoted": True,
    }
    hard_blocking_codes = {
        "GEOMETRY_EVIDENCE_MISSING",
        "GEOMETRY_BODY_FALLBACK",
        "OUT_OF_BOUNDS",
        "COMPONENT_BODY_OVERLAP",
        "COPPER_PAD_OVERLAP",
        "PAD_BODY_OVERLAP",
        "SILKSCREEN_DEFECT",
        "PARALLEL_DECOUPLING_VIOLATION",
        "DRC_INCOMPLETE",
        "DRC_FAILED",
        "NETWORK_EVIDENCE_MISSING",
        "NETWORK_INTEGRITY_FAILED",
        "SOURCE_ARCHIVE_DRIFT",
    }
    blocking = [f for f in findings if f.blocking and f.code in hard_blocking_codes]
    if blocking:
        decision = ReuseDecision.REJECT_REUSE
    elif validation_status == "NEEDS_REVIEW":
        decision = ReuseDecision.MANUAL_REVIEW_REQUIRED
        findings.append(
            QualityFinding(
                code="ASSET_NEEDS_REVIEW",
                severity="HIGH",
                blocking=True,
                message="资产验证状态为 NEEDS_REVIEW，必须先由真实工程师完成人工复核",
            )
        )
    elif not geometry_ok or geometry_audit is None:
        decision = ReuseDecision.MANUAL_REVIEW_REQUIRED
        if not any(f.code == "GEOMETRY_BODY_FALLBACK" for f in findings):
            findings.append(
                QualityFinding(
                    code="GEOMETRY_NOT_VERIFIED",
                    severity="HIGH",
                    blocking=True,
                    message="几何审计未完全通过但缺少封闭分类，转入人工复核",
                )
            )
    elif require_drc and drc_class != "PASSED":
        decision = ReuseDecision.MANUAL_REVIEW_REQUIRED
        if drc_class == "MISSING":
            findings.append(
                QualityFinding(
                    code="DRC_REQUIRED",
                    severity="HIGH",
                    blocking=True,
                    message="当前阶段要求完整原生 DRC，但证据缺失",
                )
            )
        elif drc_class == "UNROUTED_ONLY":
            findings.append(
                QualityFinding(
                    code="DRC_NOT_PASSED",
                    severity="HIGH",
                    blocking=True,
                    message="完整原生 DRC 仍未通过（未布线），生产复用前必须完成布线并复检",
                )
            )
    else:
        decision = ReuseDecision.EXPERIMENTAL_REUSE_ALLOWED

    if decision is ReuseDecision.REJECT_REUSE:
        restrictions.append(
            "拒绝复用：存在真实几何/网络/DRC/来源漂移阻断项，修复前不得进入 EDA 写入"
        )
    elif decision is ReuseDecision.MANUAL_REVIEW_REQUIRED:
        restrictions.append("冻结复用：必须先由真实工程师人工复核并留下可追溯结论，AI 不得代审")
    else:
        restrictions.append("仅允许实验性复用；禁止作为生产签核、电气验证或板级验证结论")
    restrictions.append(
        f"资产质量等级保持 {quality_after}，本门禁不会自动提升；人工审批不等于电气验证"
    )
    if drc_class in ("UNROUTED_ONLY", "MISSING"):
        restrictions.append(
            "目标工程必须完成全部多焊盘网络的布线，并在真实 EDA 中重新执行完整原生 DRC；"
            "0 项后方可进入生产评审"
        )
    if quality_level in ("UNVERIFIED", "PARSED"):
        restrictions.append("真实 EDA 写入仍须独立人工审批令牌，且审批范围不包含电气签核")
    production_allowed = (
        quality_level in ("ELECTRICALLY_VERIFIED", "BOARD_TESTED")
        and validation_status in ("ELECTRICALLY_VERIFIED", "BOARD_TESTED")
        and geometry_ok
        and geometry_verified
        and network_ok
        and drc_class == "PASSED"
        and not blocking
    )
    if not production_allowed:
        restrictions.append("生产复用保持禁止：缺少电气/板级验证或完整 DRC 通过证据")
    report = AssetReuseQualityReport(
        asset_id=asset_id,
        asset_name=asset_name,
        instance_id=instance_id,
        quality_level_before=quality_level,
        quality_level_after=quality_after,
        validation_status=validation_status,
        decision=decision,
        production_reuse_allowed=production_allowed,
        restrictions=restrictions,
        findings=findings,
        checks=checks,
        evidence=dict(evidence or {}),
    )
    return report.model_dump(mode="json")


def attach_routing_summary(
    geometry_audit: dict[str, Any], routing_summary: dict[str, Any]
) -> dict[str, Any]:
    """把板级走线统计挂到几何审计结果，供 DRC 根因分类使用。"""
    result = dict(geometry_audit)
    result["routing_summary"] = dict(routing_summary)
    return result


def build_asset_quality_from_board(
    *,
    asset_id: str,
    asset_name: str,
    quality_level: str,
    validation_status: str,
    board: dict[str, Any],
    instance_id: str | None = None,
    network_audit: dict[str, Any] | None = None,
    source_integrity: dict[str, Any] | None = None,
    drc_details: dict[str, Any] | None = None,
    previous_drc_summary: dict[str, Any] | None = None,
    evidence: dict[str, Any] | None = None,
    require_drc: bool = False,
    board_margin_mil: float = 0.0,
    silkscreen_scope: str = "POST_PLACEMENT",
) -> dict[str, Any]:
    """从板级解析结果直接生成质量报告（供离线门禁与真实复核脚本复用）。"""
    geometry = attach_routing_summary(
        audit_physical_layout(board, board_margin_mil=board_margin_mil),
        dict(board.get("routing_summary") or {}),
    )
    geometry["silkscreen_audit_scope"] = silkscreen_scope
    return evaluate_asset_reuse_quality(
        asset_id=asset_id,
        asset_name=asset_name,
        quality_level=quality_level,
        validation_status=validation_status,
        instance_id=instance_id,
        geometry_audit=geometry,
        drc_details=drc_details,
        network_audit=network_audit,
        source_integrity=source_integrity,
        evidence=evidence,
        require_drc=require_drc,
        previous_drc_summary=previous_drc_summary,
        board=board,
    )
