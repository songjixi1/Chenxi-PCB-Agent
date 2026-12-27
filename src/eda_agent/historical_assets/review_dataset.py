"""黄金历史资产验证集：自动化审计 + 待人工审核清单。

本模块只读取资产库和只读历史归档，生成人工审查材料：
- 不修改资产、不提升质量等级、不代表已通过人工审核；
- 每个资产保留 9 项审核清单的人工决策空位；
- 输出 Markdown 与机器可读 JSON。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .asset_contract import AssetContract, build_asset_contract, summarize_contract
from .library import AssetLibrary
from .models import CircuitAsset, utc_now
from .project_parser import MinedProject, parse_project_path
from .storage import atomic_write_json, atomic_write_text

_CONNECTOR_TAGS = ("连接器", "端子", "排针", "排母", "插座", "接线端子")


@dataclass(frozen=True, slots=True)
class ReviewDatasetResult:
    """一次验证集生成结果。"""

    markdown_path: Path
    json_path: Path
    asset_ids: tuple[str, ...]
    dataset: dict[str, Any]


def _source_fingerprint(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _check(
    check_id: str,
    status: str,
    detail: str,
) -> dict[str, Any]:
    return {"check_id": check_id, "status": status, "detail": detail}


def _audit_asset(
    asset: CircuitAsset,
    contract: AssetContract,
    parsed: MinedProject | None,
    source_sha_actual: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    checks: list[dict[str, Any]] = []
    checklist: list[dict[str, Any]] = []

    source_ok = source_sha_actual == asset.source_sha256
    checks.append(
        _check(
            "SOURCE_SHA256",
            "PASS" if source_ok else "FAIL",
            (
                "源文件 SHA-256 与资产溯源一致"
                if source_ok
                else f"源文件 SHA-256 不一致：资产 {asset.source_sha256}，实际 {source_sha_actual}"
            ),
        )
    )

    if parsed is None:
        checks.append(_check("SOURCE_PARSE", "UNKNOWN", "规则档案无法解析，不能独立核对成员/网络"))
        for item in (
            "模块边界是否正确",
            "成员 UID 是否完整",
            "内部网络是否正确",
            "外部接口是否完整",
            "是否存在遗漏器件",
            "是否存在不应该包含的器件",
            "参数是否有证据",
            "是否存在已知问题",
            "是否适合跨工程复用",
        ):
            checklist.append(
                {
                    "item": item,
                    "automated_status": "UNKNOWN",
                    "automated_detail": "源归档无法解析，无法自动化核对",
                    "human_decision": None,
                    "human_note": None,
                }
            )
        return checks, checklist, ["源归档无法解析，必须先人工核对格式与完整性"]

    components = {component.unique_id: component for component in parsed.components}
    missing = [uid for uid in asset.member_uids if uid not in components]
    member_nets: set[str] = set()
    designator_mismatch: list[str] = []
    for uid in asset.member_uids:
        component = components.get(uid)
        if component is None:
            continue
        member_nets |= {pad.net for pad in component.pads if pad.net}
        asset_component = next(
            (item for item in asset.components if item.unique_id == uid),
            None,
        )
        if asset_component is not None and asset_component.designator != component.designator:
            designator_mismatch.append(
                f"{uid}: 资产 {asset_component.designator} / 源 {component.designator}"
            )
    recorded_nets = set(asset.internal_nets) | {port.net_name for port in asset.external_ports}
    missing_nets = sorted(member_nets - recorded_nets)
    extra_nets = sorted(recorded_nets - member_nets)

    checks.append(
        _check(
            "MEMBER_UID_COMPLETE",
            "PASS" if not missing else "FAIL",
            f"成员 UID {len(asset.member_uids)} 个；缺失 {len(missing)} 个：{missing[:8]}",
        )
    )
    checks.append(
        _check(
            "MEMBER_DESIGNATOR_CONSISTENT",
            "PASS" if not designator_mismatch else "FAIL",
            "成员位号与源归档一致"
            if not designator_mismatch
            else "；".join(designator_mismatch[:8]),
        )
    )
    checks.append(
        _check(
            "MEMBER_COUNT_CONSISTENT",
            "PASS" if len(asset.components) == len(asset.member_uids) and not missing else "FAIL",
            (
                f"资产成员 {len(asset.member_uids)} 个，源归档共 {len(components)} 个器件；"
                f"不在本模块内的源器件 {len(components) - len(asset.member_uids)} 个为边界或共享器件"
            ),
        )
    )
    checks.append(
        _check(
            "NETWORK_SET_COMPLETE",
            "PASS" if not missing_nets and not extra_nets else "FAIL",
            (
                "内部网络 + 外部端口集合与成员焊盘网络集合一致"
                if not missing_nets and not extra_nets
                else f"遗漏网络 {missing_nets[:8]}；资产多记网络 {extra_nets[:8]}"
            ),
        )
    )
    pin_statuses = {port.pin_mapping_status.value for port in contract.ports}
    pin_ok = pin_statuses <= {"KNOWN"}
    checks.append(
        _check(
            "PIN_MAPPING_COMPLETE",
            "PASS" if pin_ok else "UNKNOWN",
            f"端口引脚映射状态集合：{sorted(pin_statuses)}；端口数 {len(contract.ports)}",
        )
    )
    evidence_missing = [port.name for port in contract.ports if not port.source_evidence]
    checks.append(
        _check(
            "PORT_EVIDENCE_PRESENT",
            "PASS" if not evidence_missing else "FAIL",
            (
                "全部端口均携带来源证据"
                if not evidence_missing
                else f"{len(evidence_missing)} 个端口缺少证据：{evidence_missing[:8]}"
            ),
        )
    )
    connectors = [
        component.designator
        for component in asset.components
        if any(tag in " ".join(component.device_tags).lower() for tag in _CONNECTOR_TAGS)
    ]
    checks.append(
        _check(
            "CONNECTOR_BOUNDARY",
            "PASS" if not connectors else "NEEDS_REVIEW",
            "成员中未发现连接器默认入模块"
            if not connectors
            else f"成员包含连接器候选：{connectors}",
        )
    )
    unknown_count = len(contract.unknown_fields)
    partial_count = sum(
        1
        for port in contract.ports
        if port.voltage_range.status.value == "PARTIAL"
        or port.current_range.status.value == "PARTIAL"
        or port.protocol_status.value == "PARTIAL"
    )
    checks.append(
        _check(
            "PARAMETER_EVIDENCE",
            "PASS" if unknown_count == 0 and partial_count == 0 else "UNKNOWN",
            f"UNKNOWN/PARTIAL 字段 {unknown_count} 个；PARTIAL 端口证据 {partial_count} 个；"
            "未知参数不自动放行",
        )
    )
    checks.append(
        _check(
            "KNOWN_ISSUES",
            "PASS" if not asset.known_issues else "NEEDS_REVIEW",
            "无已知问题" if not asset.known_issues else "；".join(asset.known_issues[:5]),
        )
    )

    boundary_external: dict[str, int] = {}
    for port in asset.external_ports:
        boundary_external[port.net_name] = port.connected_external_components
    boundary_components = sorted({name for name, count in boundary_external.items() if count > 0})
    checks.append(
        _check(
            "BOUNDARY_CONNECTIVITY",
            "NEEDS_REVIEW" if boundary_components else "PASS",
            (
                f"存在 {len(boundary_components)} 条连接模块外部器件的边界网络，"
                "需确认外部器件是否应纳入或明确排除：" + "、".join(boundary_components[:8])
                if boundary_components
                else "未发现需要在模块边界外考虑的连通网络"
            ),
        )
    )

    # 9 项人工审核清单：automated 只给建议，human_decision 必须由真实工程师填写。
    missing_detail = "；".join(
        [
            f"成员缺失 {len(missing)}" if missing else "成员 UID 全在源归档中",
            f"网络差异 {len(missing_nets) + len(extra_nets)}"
            if (missing_nets or extra_nets)
            else "网络集合一致",
            f"引脚映射缺口 {len([s for s in pin_statuses if s != 'KNOWN'])}"
            if not pin_ok
            else "引脚映射完整",
        ]
    )
    checklist.extend(
        [
            {
                "item": "模块边界是否正确",
                "automated_status": "NEEDS_REVIEW",
                "automated_detail": (
                    f"源边界连通 {'、'.join(boundary_components[:8]) or '无'}；"
                    "请人工判断外部器件是否属于最小可复用功能单元"
                ),
                "human_decision": None,
                "human_note": None,
            },
            {
                "item": "成员 UID 是否完整",
                "automated_status": "PASS" if not missing else "FAIL",
                "automated_detail": missing_detail,
                "human_decision": None,
                "human_note": None,
            },
            {
                "item": "内部网络是否正确",
                "automated_status": "PASS" if not missing_nets and not extra_nets else "FAIL",
                "automated_detail": (
                    f"内部网络 {len(asset.internal_nets)} 条；外部端口 {len(asset.external_ports)} 个"
                    + (
                        f"；差异：{missing_nets or extra_nets}"
                        if (missing_nets or extra_nets)
                        else ""
                    )
                ),
                "human_decision": None,
                "human_note": None,
            },
            {
                "item": "外部接口是否完整",
                "automated_status": "UNKNOWN" if unknown_count or not pin_ok else "PASS",
                "automated_detail": (
                    f"端口 {len(contract.ports)} 个，UNKNOWN/PARTIAL 字段 {unknown_count} 个；"
                    "未知参数不自动放行"
                ),
                "human_decision": None,
                "human_note": None,
            },
            {
                "item": "是否存在遗漏器件",
                "automated_status": "NEEDS_REVIEW" if boundary_components else "PASS",
                "automated_detail": (
                    "边界网络存在外部器件，需人工确认是否存在应纳入模块的去耦/保护/采样器件"
                    if boundary_components
                    else "未发现直接遗漏器件；共享电源网络器件仍需人工核定"
                ),
                "human_decision": None,
                "human_note": None,
            },
            {
                "item": "是否存在不应该包含的器件",
                "automated_status": "NEEDS_REVIEW",
                "automated_detail": (
                    f"成员位号：{', '.join(sorted(c.designator for c in asset.components))}；"
                    "请人工确认无连接器/无关支撑器件或跨模块桥接器件"
                ),
                "human_decision": None,
                "human_note": None,
            },
            {
                "item": "参数是否有证据",
                "automated_status": "UNKNOWN" if unknown_count or partial_count else "PASS",
                "automated_detail": (
                    f"契约证据：UNKNOWN/PARTIAL 字段 {unknown_count} 个；PARTIAL 端口 {partial_count} 个；"
                    "质量等级不因契约生成而变化"
                ),
                "human_decision": None,
                "human_note": None,
            },
            {
                "item": "是否存在已知问题",
                "automated_status": "NEEDS_REVIEW" if asset.known_issues else "PASS",
                "automated_detail": "；".join(asset.known_issues[:5])
                if asset.known_issues
                else "无已知问题",
                "human_decision": None,
                "human_note": None,
            },
            {
                "item": "是否适合跨工程复用",
                "automated_status": "NEEDS_REVIEW",
                "automated_detail": (
                    f"质量等级 {asset.quality_level.value}/{asset.validation_status.value}，"
                    "未达到 REVIEWED；是否可跨工程复用必须由工程师确认并给出电气/板级证据"
                ),
                "human_decision": None,
                "human_note": None,
            },
        ]
    )
    return checks, checklist, sorted(set(contract.limitations + asset.known_issues))


def _review_questions(asset: CircuitAsset, contract: AssetContract) -> list[str]:
    questions = [
        "请核对模块成员位号与源工程中该功能电路的实际边界，确认没有遗漏或混入其他模块器件。",
        "请核对每个外部端口的方向、电气类型、电压/电流范围与协议是否有归档证据；UNKNOWN 项不得默认放行。",
        "请核对内部私有网络是否完整、是否存在跨模块共享网络被误纳入或本应共享的电源/地/信号被误隔离。",
        "请核对模块是否适合跨工程复用：是否需要重新设计接口、参数、保护、采样或电源预算。",
    ]
    category = asset.category
    if category.value == "power":
        questions.append(
            "请复核输出电压设定/反馈分压、最大输出电流、输入电压范围、电感/续流/滤波电容选型与上电时序。"
        )
    elif category.value == "mcu":
        questions.append(
            "请复核最小系统是否包含复位、时钟、启动、去耦与调试接口；开发板不得等同于可复用最小系统。"
        )
    elif category.value == "motor_driver":
        questions.append(
            "请复核驱动电流/峰值电流、PWM 控制逻辑电平、VREF 参考、电流采样网络与散热；多通道复用必须验证零串扰。"
        )
    elif category.value == "protection":
        questions.append(
            "请复核 TVS 钳位电压、保险丝/自恢复熔断特性、浪涌等级、输入开关与实际保护阈值。"
        )
    elif category.value == "logic":
        questions.append(
            "请确认逻辑器件本体是否已包含必要的外围网络，是否适合作为可复用模块而不是裸器件候选。"
        )
    elif category.value == "analog":
        questions.append("请复核供电范围、输入共模/输出摆幅、增益/带宽、偏置与反馈网络证据。")
    if any("开发板" in issue for issue in asset.known_issues):
        questions.append(
            "资产为开发板：请确认目标设计是否允许使用整块开发板，还是必须拆出裸芯片最小系统。"
        )
    if any("输出网络" in issue for issue in asset.known_issues):
        questions.append("存在输出网络识别问题：请核对契约中的输出端口角色与输出电压设定。")
    if "boost" in (contract.topology or "") and asset.subcategory == "buck":
        questions.append(
            "器件库拓扑证据与资产子类不一致：请确认这是升压还是降压模块，修正资产分类后再复用。"
        )
    return questions


def _representative_ids(library: AssetLibrary) -> list[str]:
    """按类别轮选当前库的资产，同类按稳定标识排序，最多十项。"""
    groups: dict[str, list[str]] = {}
    for item in sorted(library.list_assets(), key=lambda a: a.asset_id):
        groups.setdefault(item.category.value, []).append(item.asset_id)
    ranked = sorted(
        (index, category, asset_id)
        for category, ids in groups.items()
        for index, asset_id in enumerate(ids)
    )
    return [asset_id for _, _, asset_id in ranked[:10]]


def build_review_dataset(
    library: AssetLibrary,
    *,
    asset_ids: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """构建指定资产或当前库代表性样本的自动化审计与人工审核清单。"""
    wanted = list(asset_ids) if asset_ids is not None else _representative_ids(library)
    parsed_cache: dict[str, MinedProject | None] = {}
    source_sha_cache: dict[str, str | None] = {}
    assets_payload: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    for asset_id in wanted:
        try:
            asset = library.get_asset(asset_id)
        except Exception as exc:  # noqa: BLE001
            skipped.append({"asset_id": asset_id, "reason": f"{type(exc).__name__}: {exc}"})
            continue
        contract = build_asset_contract(asset)
        source_path = Path(asset.provenance.source_path)
        key = str(source_path)
        if key not in parsed_cache:
            try:
                parsed_cache[key] = parse_project_path(source_path)
            except Exception:  # noqa: BLE001
                parsed_cache[key] = None
            source_sha_cache[key] = _source_fingerprint(source_path)
        parsed = parsed_cache[key]
        checks, checklist, limitations = _audit_asset(
            asset,
            contract,
            parsed,
            source_sha_cache.get(key),
        )
        port_rows = [
            {
                "port_id": port.port_id,
                "name": port.name,
                "role": port.role.value,
                "role_status": port.role_status.value,
                "direction": port.direction.value,
                "electrical_type": port.electrical_type.value,
                "voltage_status": port.voltage_range.status.value,
                "voltage_values": {
                    "min": port.voltage_range.min_value,
                    "max": port.voltage_range.max_value,
                    "nominal": port.voltage_range.nominal_value,
                    "basis": port.voltage_range.basis.value,
                },
                "current_status": port.current_range.status.value,
                "protocol": port.protocol,
                "protocol_status": port.protocol_status.value,
                "protocol_basis": port.protocol_basis.value,
                "pin_mapping_status": port.pin_mapping_status.value,
                "pin_mapping_count": len(port.pin_mapping),
                "evidence_count": len(port.source_evidence),
            }
            for port in contract.ports
        ]
        assets_payload.append(
            {
                "asset_id": asset.asset_id,
                "name": asset.name,
                "category": asset.category.value,
                "subcategory": asset.subcategory,
                "source_project": asset.source_project,
                "source_project_name": asset.source_project_name,
                "source_sha256": asset.source_sha256,
                "source_format": asset.provenance.source_format.value,
                "revision": asset.revision,
                "content_digest": asset.content_digest,
                "quality_level": asset.quality_level.value,
                "validation_status": asset.validation_status.value,
                "review_status": "PENDING_HUMAN_REVIEW",
                "members": [
                    {
                        "unique_id": component.unique_id,
                        "designator": component.designator,
                        "value": component.value,
                        "mpn": component.mpn,
                        "part_name": component.part_name,
                        "role": component.role,
                        "device_tags": list(component.device_tags),
                    }
                    for component in asset.components
                ],
                "member_uids": list(asset.member_uids),
                "internal_nets": list(asset.internal_nets),
                "external_port_names": [port.net_name for port in asset.external_ports],
                "known_issues": list(asset.known_issues),
                "limitations": limitations,
                "contract_summary": summarize_contract(contract),
                "contract_ports": port_rows,
                "unknown_fields": list(contract.unknown_fields),
                "audit_checks": checks,
                "review_checklist": checklist,
                "review_questions": _review_questions(asset, contract),
                "review_decision": None,
                "reviewer": None,
                "review_note": None,
                "review_evidence": [],
            }
        )
    payload: dict[str, Any] = {
        "schema": "historical_asset_review_dataset_v1",
        "generated_at": utc_now().isoformat(),
        "library_manifest_digest": library.manifest_digest(),
        "review_status": "PENDING_HUMAN_REVIEW",
        "human_review_performed": False,
        "quality_levels_changed": False,
        "asset_count": len(assets_payload),
        "assets": assets_payload,
        "skipped": skipped,
        "instruction": (
            "本文件仅包含自动化审计结果与待人工填写的审核清单。"
            "所有资产的 quality_level 与 validation_status 均未改变；"
            "必须由真实工程师填写 reviewer、decision、note 与 evidence 后，"
            "再通过 history review 执行人工审核。"
        ),
    }
    return payload


def render_review_dataset_markdown(dataset: dict[str, Any]) -> str:
    """将审核验证集渲染为中文 Markdown。"""
    lines: list[str] = []
    lines.append("# 历史资产黄金验证集（待人工审核）")
    lines.append("")
    lines.append(f"- schema：`{dataset.get('schema')}`")
    lines.append(f"- 生成时间：{dataset.get('generated_at')}")
    lines.append(f"- 资产数量：{dataset.get('asset_count')}")
    lines.append(f"- 人工审核状态：`{dataset.get('review_status')}`")
    lines.append(f"- 是否已执行人工审核：**{dataset.get('human_review_performed')}**")
    lines.append(f"- 是否改变质量等级：**{dataset.get('quality_levels_changed')}**")
    lines.append("")
    lines.append("> 重要：以下自动化结论只是审核辅助材料，不等于工程师审核。")
    lines.append("> 未完成真实人工 `history review` 前，资产质量等级保持原始 PARSED/UNVERIFIED。")
    lines.append("")
    lines.append("## 1. 验证集总览")
    lines.append("")
    lines.append("| 资产 | 类别 | 来源工程 | 质量 | 成员数 | 端口数 | UNKNOWN 字段 | 人工状态 |")
    lines.append("|---|---|---|---|---:|---:|---:|---|")
    for asset in dataset.get("assets", []):
        summary = asset.get("contract_summary", {})
        lines.append(
            f"| {asset['name']}（`{asset['asset_id']}`） | {asset['category']}/{asset['subcategory']} | "
            f"{asset['source_project_name']} | {asset['quality_level']}/{asset['validation_status']} | "
            f"{len(asset.get('member_uids', []))} | {summary.get('port_count', 0)} | "
            f"{summary.get('unknown_field_count', 0)} | PENDING_HUMAN_REVIEW |"
        )
    lines.append("")
    lines.append("## 2. 来源与资产分布")
    categories: dict[str, int] = {}
    projects: dict[str, int] = {}
    qualities: dict[str, int] = {}
    for asset in dataset.get("assets", []):
        categories[asset["category"]] = categories.get(asset["category"], 0) + 1
        projects[asset["source_project_name"]] = projects.get(asset["source_project_name"], 0) + 1
        qualities[asset["quality_level"]] = qualities.get(asset["quality_level"], 0) + 1
    lines.append(f"- 类别分布：{categories}")
    lines.append(f"- 来源工程分布：{projects}")
    lines.append(f"- 质量等级分布：{qualities}")
    lines.append("")
    for asset in dataset.get("assets", []):
        lines.append(f"## 3.{dataset['assets'].index(asset) + 1} {asset['name']}")
        lines.append("")
        lines.append(f"- 资产 ID：`{asset['asset_id']}`")
        lines.append(f"- 类别：{asset['category']} / {asset['subcategory']}")
        lines.append(f"- 来源工程：{asset['source_project_name']}（`{asset['source_project']}`）")
        lines.append(f"- 来源 SHA-256：`{asset['source_sha256']}`")
        lines.append(f"- 来源格式：`{asset['source_format']}`；修订版本：{asset['revision']}")
        lines.append(
            f"- 当前质量：**{asset['quality_level']} / {asset['validation_status']}**（未改变）"
        )
        lines.append(f"- 成员：{', '.join(asset['member_uids'])}")
        lines.append("")
        lines.append("### 成员器件")
        lines.append("")
        lines.append("| 位号 | UID | 型号/器件 | 角色 |")
        lines.append("|---|---|---|---|")
        for member in asset.get("members", []):
            label = member.get("part_name") or member.get("mpn") or member.get("value") or ""
            lines.append(
                f"| {member['designator']} | `{member['unique_id']}` | {label} | {member['role']} |"
            )
        lines.append("")
        lines.append("### 模块接口")
        lines.append("")
        lines.append("| 端口 | 角色 | 方向 | 电气类型 | 电压 | 电流 | 协议 | 引脚映射 |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for port in asset.get("contract_ports", []):
            voltage = port["voltage_values"]
            voltage_text = (
                f"{port['voltage_status']} "
                f"{voltage.get('min')}~{voltage.get('max')}（nom={voltage.get('nominal')}）"
            )
            lines.append(
                f"| {port['name']} | {port['role']}({port['role_status']}) | {port['direction']} | "
                f"{port['electrical_type']} | {voltage_text} | {port['current_status']} | "
                f"{port['protocol']}({port['protocol_status']}) | "
                f"{port['pin_mapping_status']}({port['pin_mapping_count']}) |"
            )
        lines.append("")
        lines.append("### 自动化审计检查")
        lines.append("")
        lines.append("| 检查 | 结果 | 证据/说明 |")
        lines.append("|---|---|---|")
        for check in asset.get("audit_checks", []):
            lines.append(
                f"| {check['check_id']} | {check['status']} | {str(check['detail']).replace('|', '/')} |"
            )
        lines.append("")
        lines.append("### 人工审核清单（待填写）")
        lines.append("")
        lines.append("| # | 审核项 | 自动化建议 | 自动化依据 | 人工决定 | 人工说明 |")
        lines.append("|---:|---|---|---|---|---|")
        for index, item in enumerate(asset.get("review_checklist", []), start=1):
            lines.append(
                f"| {index} | {item['item']} | {item['automated_status']} | "
                f"{str(item['automated_detail']).replace('|', '/')} | （待工程师填写） | （待工程师填写） |"
            )
        lines.append("")
        lines.append("### 需要工程师回答的问题")
        lines.append("")
        for question in asset.get("review_questions", []):
            lines.append(f"- {question}")
        lines.append("")
        lines.append("### 已知问题与限制")
        lines.append("")
        for issue in asset.get("limitations", []):
            lines.append(f"- {issue}")
        lines.append("")
        lines.append("### 人工审核记录")
        lines.append("")
        lines.append("- 审核人：待填写（禁止 AI/Agent 标识）")
        lines.append("- 决定：待填写（REVIEWED / ELECTRICALLY_VERIFIED / BOARD_TESTED / REJECTED）")
        lines.append("- 说明：待填写")
        lines.append("- 证据引用：待填写")
        lines.append("")
    if dataset.get("skipped"):
        lines.append("## 4. 跳过资产")
        for row in dataset["skipped"]:
            lines.append(f"- `{row['asset_id']}`：{row['reason']}")
        lines.append("")
    lines.append("## 5. 使用说明")
    lines.append("")
    lines.append(dataset.get("instruction", ""))
    lines.append("")
    return "\n".join(lines) + "\n"


def write_review_dataset(
    library: AssetLibrary,
    *,
    output_md: Path,
    output_json: Path,
    asset_ids: tuple[str, ...] | None = None,
) -> ReviewDatasetResult:
    """生成并写入 Markdown 与 JSON 验证集。"""
    dataset = build_review_dataset(library, asset_ids=asset_ids)
    output_json.parent.mkdir(parents=True, exist_ok=True)
    output_md.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(output_json, dataset)
    atomic_write_text(output_md, render_review_dataset_markdown(dataset))
    return ReviewDatasetResult(
        markdown_path=output_md,
        json_path=output_json,
        asset_ids=tuple(str(asset["asset_id"]) for asset in dataset.get("assets", [])),
        dataset=dataset,
    )
