"""M10 受控真实 ECO 改版交付执行器（结构裁剪 + 参数修正 + 独立重开全量验收）。

安全红线：
1. 唯一 EDA 通道：仅由本模块调度 `eda_adapter/eco_live.py`；
2. 原工程只读保护：仅作用于新克隆的独立副本（`copy_ref.project_uuid != source_project_uuid`）；
3. 审批哈希绑定（P0-1）：不可变 `EcoDeliveryPlan.digest()` 强绑定源基线哈希、待删清单、参数修改清单；
   拒绝 AI 代批、过期令牌、篡改与重放；
4. 独立新会话重开全量验收（P0-2/P0-4）：
   - 核验原理图与 PCB 双侧待删器件 100% 移除；
   - 核验全部非目标器件 100% 保留、坐标/角度/板面 0 漂移；
   - 核验参数改版器件 `Unique ID` 保持不变且新值在原理图与重开归档中 100% 持久化；
   - 核验受保护功能通道引脚网表 100% 零破坏、已删通道私有网彻底消失；
   - 既有设计问题单列披露，严禁静默修复。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from eda_agent.eda_adapter.client import detect
from eda_agent.eda_adapter.eco_live import (
    EcoCopyRef,
    LiveEcoBackend,
    LiveEcoSnapshot,
)
from eda_agent.eda_adapter.schematic import inspect_export
from eda_agent.safe_executor.batch_move_executor import PROTECTED_SOURCE_UUIDS

from .stage1_execution import Run, archive_file, evidence_folder, execution


@dataclass(frozen=True, slots=True)
class EcoRemoveTarget:
    """单件原理图/PCB 裁剪目标。"""

    designator: str
    unique_id: str
    page_name: str
    with_wires: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "designator": self.designator,
            "unique_id": self.unique_id,
            "page_name": self.page_name,
            "with_wires": self.with_wires,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class EcoUpdateTarget:
    """单件保留身份的参数/业务属性修改目标。"""

    designator: str
    unique_id: str
    page_name: str
    property_updates: dict[str, str]
    expected_before_values: dict[str, str]
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "designator": self.designator,
            "unique_id": self.unique_id,
            "page_name": self.page_name,
            "property_updates": dict(sorted(self.property_updates.items())),
            "expected_before_values": dict(sorted(self.expected_before_values.items())),
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class EcoDeliveryPlan:
    """真实 ECO 改版执行计划（支持结构裁剪与参数值修改组合）。"""

    plan_id: str
    label: str
    source_project_uuid: str
    source_archive_sha256: str
    copy_friendly_name: str
    remove_targets: tuple[EcoRemoveTarget, ...]
    update_targets: tuple[EcoUpdateTarget, ...]
    protected_designators: tuple[str, ...]
    expected_removed_nets: tuple[str, ...]
    baseline_components: tuple[dict[str, Any], ...]
    preexisting_findings_do_not_touch: tuple[str, ...]

    def canonical_payload(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "label": self.label,
            "source_project_uuid": self.source_project_uuid,
            "source_archive_sha256": self.source_archive_sha256,
            "copy_friendly_name": self.copy_friendly_name,
            "remove_targets": [t.to_dict() for t in self.remove_targets],
            "update_targets": [t.to_dict() for t in self.update_targets],
            "protected_designators": list(self.protected_designators),
            "expected_removed_nets": list(self.expected_removed_nets),
            "baseline_components": [dict(c) for c in self.baseline_components],
            "preexisting_findings_do_not_touch": list(self.preexisting_findings_do_not_touch),
        }

    def digest(self) -> str:
        raw = json.dumps(
            self.canonical_payload(), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EcoDeliveryPlan:
        removes = tuple(
            EcoRemoveTarget(
                designator=str(item["designator"]),
                unique_id=str(item["unique_id"]),
                page_name=str(item["page_name"]),
                with_wires=bool(item.get("with_wires", True)),
                reason=str(item.get("reason") or ""),
            )
            for item in data.get("remove_targets") or []
        )
        updates = tuple(
            EcoUpdateTarget(
                designator=str(item["designator"]),
                unique_id=str(item["unique_id"]),
                page_name=str(item["page_name"]),
                property_updates={
                    str(k): str(v) for k, v in dict(item.get("property_updates") or {}).items()
                },
                expected_before_values={
                    str(k): str(v)
                    for k, v in dict(item.get("expected_before_values") or {}).items()
                },
                reason=str(item.get("reason") or ""),
            )
            for item in data.get("update_targets") or []
        )
        plan = cls(
            plan_id=str(data["plan_id"]),
            label=str(data["label"]),
            source_project_uuid=str(data["source_project_uuid"]),
            source_archive_sha256=str(data["source_archive_sha256"]),
            copy_friendly_name=str(data["copy_friendly_name"]),
            remove_targets=removes,
            update_targets=updates,
            protected_designators=tuple(str(x) for x in (data.get("protected_designators") or [])),
            expected_removed_nets=tuple(str(x) for x in (data.get("expected_removed_nets") or [])),
            baseline_components=tuple(dict(c) for c in (data.get("baseline_components") or [])),
            preexisting_findings_do_not_touch=tuple(
                str(x) for x in (data.get("preexisting_findings_do_not_touch") or [])
            ),
        )
        expected_digest = data.get("plan_digest")
        if expected_digest and str(expected_digest) != plan.digest():
            raise ValueError(f"ECO 计划摘要不匹配：声明 {expected_digest}，实际 {plan.digest()}")
        return plan


@dataclass(frozen=True, slots=True)
class EcoHumanApprovalToken:
    """仅用于解读旧数据，不能凭此结构获得写权限。"""

    approval_id: str
    approver: str
    confirmation: str
    plan_digest: str
    issued_at_iso: str
    expires_at_iso: str

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EcoHumanApprovalToken:
        return cls(
            approval_id=str(data["approval_id"]),
            approver=str(data["approver"]),
            confirmation=str(data["confirmation"]),
            plan_digest=str(data["plan_digest"]),
            issued_at_iso=str(data["issued_at_iso"]),
            expires_at_iso=str(data["expires_at_iso"]),
        )


class EcoExecutionBackend(Protocol):
    def clone_eco_copy(self, *, source_project_uuid: str, friendly_name: str) -> EcoCopyRef: ...

    def apply_eco_and_sync_pcb(
        self,
        *,
        copy_ref: EcoCopyRef,
        remove_targets: list[dict[str, Any]],
        update_targets: list[dict[str, Any]],
    ) -> dict[str, Any]: ...

    def reopen_and_verify_snapshot(
        self,
        *,
        copy_ref: EcoCopyRef,
        inspect_sch_designators: list[str],
        include_archive: bool = True,
    ) -> LiveEcoSnapshot: ...


def _f(v: object, default: float = 0.0) -> float:
    if isinstance(v, bool) or v is None:
        return default
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v)
        except ValueError:
            return default
    return default


def _i(v: object, default: int = 0) -> int:
    if isinstance(v, bool) or v is None:
        return default
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str):
        try:
            return int(float(v))
        except ValueError:
            return default
    return default


def _norm_angle(deg: float) -> float:
    r = ((float(deg) % 360.0) + 360.0) % 360.0
    return 0.0 if abs(r - 360.0) < 1e-6 else round(r, 4)


def _angle_diff(a: float, b: float) -> float:
    d = abs(_norm_angle(a) - _norm_angle(b))
    return min(d, 360.0 - d)


def build_offline_eco_plan(
    *,
    source_epro2: Path,
    source_project_uuid: str,
    plan_id: str,
    label: str,
    copy_friendly_name: str,
    remove_designators: list[str],
    property_updates_by_designator: dict[str, dict[str, str]],
    protected_designators: list[str] | None = None,
    expected_removed_nets: list[str] | None = None,
    preexisting_findings_do_not_touch: list[str] | None = None,
    output_path: Path,
) -> dict[str, Any]:
    """纯离线只读解析源 `.epro2`，生成绑定精确 `Unique ID`、原理图页与全板基线的 ECO 计划。"""
    raw = source_epro2.read_bytes()
    src_sha = hashlib.sha256(raw).hexdigest()
    snap = inspect_export(raw, max_bytes=64 * 1024 * 1024)

    # 1. 解析全部原理图页的实体器件归属（Designator -> Unique ID, page_name, Value）
    sch_by_des: dict[str, dict[str, Any]] = {}
    for doc in snap.documents:
        if doc.kind != "SCH_PAGE":
            continue
        meta = next((dict(r.data) for r in doc.records if r.kind == "META"), {})
        page_name = str(meta.get("title") or "")
        attrs: dict[str, dict[str, Any]] = defaultdict(dict)
        for rec in doc.records:
            if rec.kind == "ATTR" and rec.data.get("parentId"):
                attrs[str(rec.data["parentId"])][str(rec.data.get("key") or "")] = rec.data.get(
                    "value"
                )
        for rec in doc.records:
            if rec.kind != "COMPONENT":
                continue
            ca = attrs.get(rec.local_id, {})
            des = str(ca.get("Designator") or "").strip()
            uid = str(ca.get("Unique ID") or "").strip()
            if des and uid:
                if des in sch_by_des or not page_name:
                    raise ValueError("源原理图位号重复或图页缺名")
                sch_by_des[des] = {
                    "designator": des,
                    "unique_id": uid,
                    "page_name": page_name,
                    "value": str(ca.get("Value") or ""),
                    "attrs": {str(k): str(v) for k, v in ca.items() if v is not None},
                }

    # 2. 解析源主 PCB 全量基线器件（精确真实 angle/layerId 与全焊盘网表）
    pcb_docs = [d for d in snap.documents if d.kind == "PCB"]
    if not pcb_docs:
        raise ValueError(f"源归档 {source_epro2} 中未找到 PCB 文档")
    if len(pcb_docs) != 1:
        raise ValueError("源 PCB 非唯一，必须先明确宿主范围")
    src_pcb = pcb_docs[0]
    pcb_attrs: dict[str, dict[str, Any]] = defaultdict(dict)
    pcb_pad_nets: dict[str, dict[str, str]] = defaultdict(dict)
    for rec in src_pcb.records:
        if rec.kind == "ATTR" and rec.data.get("parentId"):
            pcb_attrs[str(rec.data["parentId"])][str(rec.data.get("key") or "")] = rec.data.get(
                "value"
            )
        elif rec.kind == "PAD_NET":
            arr = json.loads(rec.local_id)
            if not isinstance(arr, list) or len(arr) < 3 or arr[0] != "PAD_NET":
                raise ValueError("源 PCB 焊盘标识无效")
            part, pin = arr[1:3]
            net = rec.data.get("padNet")
            if not all(isinstance(v, str) and v.strip() for v in (part, pin)) or not isinstance(
                net, str
            ):
                raise ValueError("源 PCB 焊盘缺少明确端点或网络证据")
            if pcb_pad_nets[part].setdefault(pin, net) != net:
                raise ValueError("源 PCB 同一引脚的焊盘网络冲突")

    baseline_comps: list[dict[str, Any]] = []
    for rec in src_pcb.records:
        if rec.kind != "COMPONENT":
            continue
        pa = pcb_attrs.get(rec.local_id, {})
        raw_inline = rec.data.get("attrs")
        inline_attrs: dict[str, Any] = dict(raw_inline) if isinstance(raw_inline, dict) else {}
        des = str(pa.get("Designator") or inline_attrs.get("Designator") or "").strip()
        uid = str(pa.get("Unique ID") or inline_attrs.get("Unique ID") or "").strip()
        if not des or not uid or sch_by_des.get(des, {}).get("unique_id") != uid:
            raise ValueError("源 PCB 与原理图器件身份缺失或不符")
        raw_ang = rec.data.get("angle") if "angle" in rec.data else rec.data.get("rotation")
        raw_layer = rec.data.get("layerId") if "layerId" in rec.data else rec.data.get("layer")
        baseline_comps.append(
            {
                "designator": des,
                "unique_id": uid,
                "x_mil": round(_f(rec.data.get("x")), 4),
                "y_mil": round(_f(rec.data.get("y")), 4),
                "angle_deg": _norm_angle(_f(raw_ang)),
                "layer_id": _i(raw_layer, 1),
                "pin_nets": dict(sorted(pcb_pad_nets.get(rec.local_id, {}).items())),
            }
        )
    baseline_comps.sort(key=lambda c: str(c["designator"]))

    # 3. 构造并校验裁剪目标与参数更新目标（严禁同时删除和修改同一件）
    rm_set = set(remove_designators)
    up_set = set(property_updates_by_designator)
    overlap_targets = sorted(rm_set & up_set)
    if overlap_targets:
        raise ValueError(f"器件不得同时出现在删除与修改列表中：{overlap_targets}")

    remove_targets: list[EcoRemoveTarget] = []
    for des in remove_designators:
        if des not in sch_by_des:
            raise ValueError(f"待删除器件 {des} 未在源原理图中找到")
        info = sch_by_des[des]
        remove_targets.append(
            EcoRemoveTarget(
                designator=des,
                unique_id=str(info["unique_id"]),
                page_name=str(info["page_name"]),
                # 严禁盲用 with_wires=True 误删与保留器件共享的供电或接地干线
                with_wires=False,
                reason="ECO 结构裁剪：安全移除后排通道核心私有器件（保护共享供电干线不断网）",
            )
        )

    update_targets: list[EcoUpdateTarget] = []
    for des, prop_map in sorted(property_updates_by_designator.items()):
        if des not in sch_by_des:
            raise ValueError(f"待修改属性器件 {des} 未在源原理图中找到")
        info = sch_by_des[des]
        if not prop_map or not prop_map.keys() <= info["attrs"].keys():
            raise ValueError("源原理图缺少待更新属性旧值")
        before_map = {k: str(info["attrs"][k]) for k in sorted(prop_map)}
        update_targets.append(
            EcoUpdateTarget(
                designator=des,
                unique_id=str(info["unique_id"]),
                page_name=str(info["page_name"]),
                property_updates={str(k): str(v) for k, v in prop_map.items()},
                expected_before_values=before_map,
                reason="ECO 参数修正：按器件官方数据手册修正参数值并保持原身份绑定",
            )
        )

    plan = EcoDeliveryPlan(
        plan_id=plan_id,
        label=label,
        source_project_uuid=source_project_uuid,
        source_archive_sha256=src_sha,
        copy_friendly_name=copy_friendly_name,
        remove_targets=tuple(remove_targets),
        update_targets=tuple(update_targets),
        protected_designators=tuple(sorted(set(protected_designators or []))),
        expected_removed_nets=tuple(sorted(set(expected_removed_nets or []))),
        baseline_components=tuple(baseline_comps),
        preexisting_findings_do_not_touch=tuple(preexisting_findings_do_not_touch or []),
    )
    payload = {
        **plan.canonical_payload(),
        "plan_digest": plan.digest(),
        "baseline_component_count": len(baseline_comps),
        "expected_after_component_count": len(baseline_comps) - len(remove_targets),
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"plan_path": str(output_path.resolve()), "plan": payload}


def verify_reopened_eco_snapshot(
    plan: EcoDeliveryPlan,
    reopened: LiveEcoSnapshot,
    *,
    pos_tol_mil: float = 0.5,
    angle_tol_deg: float = 0.5,
) -> dict[str, Any]:
    """在全新独立会话重开后，对 ECO 改版副本执行全量原理图 + 宿主 PCB 确定性验收。"""
    remove_des_set = {t.designator for t in plan.remove_targets}
    remove_uid_set = {t.unique_id for t in plan.remove_targets}
    expected_kept = [
        c for c in plan.baseline_components if str(c["unique_id"]) not in remove_uid_set
    ]
    expected_kept_by_uid = {str(c["unique_id"]): c for c in expected_kept}

    reopened_by_uid = {c.unique_id: c for c in reopened.pcb_components}
    reopened_by_des = {c.designator: c for c in reopened.pcb_components}

    # 先核对原始行和索引基数，避免字典覆盖掩盖身份冲突。
    baseline = {c["unique_id"]: c["designator"] for c in plan.baseline_components}
    targets: tuple[EcoRemoveTarget | EcoUpdateTarget, ...] = (
        *plan.remove_targets,
        *plan.update_targets,
    )
    identity_issues: list[str] = []
    ref = reopened.copy_ref
    if not ref.project_uuid or ref.project_uuid in {
        plan.source_project_uuid,
        *PROTECTED_SOURCE_UUIDS,
    }:
        identity_issues.append("重开工程缺少独立副本身份")
    if (
        not ref.pcb_doc_uuid
        or not ref.schematic_uuid
        or any(
            t.page_name not in ref.page_names or not ref.page_uuid_by_name.get(t.page_name)
            for t in targets
        )
    ):
        identity_issues.append("重开副本缺少主板、原理图或目标图页身份")
    if len(baseline) != len(plan.baseline_components) or len(set(baseline.values())) != len(
        baseline
    ):
        identity_issues.append("基线 UID 或位号重复")
    if not baseline or any(
        not isinstance(v, str) or not v.strip() for pair in baseline.items() for v in pair
    ):
        identity_issues.append("基线缺少器件身份")
    if len({t.unique_id for t in targets}) != len(targets) or any(
        baseline.get(t.unique_id) != t.designator for t in targets
    ):
        identity_issues.append("操作目标重复或与基线身份不符")
    if len(reopened_by_uid) != len(reopened.pcb_components):
        identity_issues.append("重开 PCB 含重复 UID")
    if any(baseline.get(c.unique_id) != c.designator for c in reopened.pcb_components):
        identity_issues.append("重开 PCB 位号与基线 UID 不匹配")
    if not set(plan.protected_designators).issubset(c["designator"] for c in expected_kept):
        identity_issues.append("保护清单未完整包含在保留器件内")

    # 1. 裁剪核验：所有待删器件在原理图与 PCB 双侧均必须彻底消失
    still_in_pcb = [
        t.designator
        for t in plan.remove_targets
        if t.unique_id in reopened_by_uid or t.designator in reopened_by_des
    ]
    still_in_sch = [
        t.designator
        for t in plan.remove_targets
        if t.designator in reopened.sch_components and reopened.sch_components[t.designator].found
    ]

    missing_removal_evidence = []
    for target in plan.remove_targets:
        query = reopened.sch_components.get(target.designator)
        if query is None or query.designator != target.designator or query.found is not False:
            missing_removal_evidence.append(target.designator)

    # 2. 非目标器件完整性与零漂移核验
    missing_kept_uids = sorted(set(expected_kept_by_uid) - set(reopened_by_uid))
    extra_unexpected_uids = sorted(set(reopened_by_uid) - set(expected_kept_by_uid))

    non_target_drifts: list[dict[str, Any]] = []
    for uid, base_c in sorted(expected_kept_by_uid.items()):
        live_c = reopened_by_uid.get(uid)
        if live_c is None:
            continue
        dx = abs(live_c.x_mil - float(base_c["x_mil"]))
        dy = abs(live_c.y_mil - float(base_c["y_mil"]))
        da = _angle_diff(live_c.angle_deg, float(base_c["angle_deg"]))
        layer_ok = live_c.layer_id == int(base_c["layer_id"])
        if dx > pos_tol_mil or dy > pos_tol_mil or da > angle_tol_deg or not layer_ok:
            non_target_drifts.append(
                {
                    "designator": base_c["designator"],
                    "unique_id": uid,
                    "before": [
                        base_c["x_mil"],
                        base_c["y_mil"],
                        base_c["angle_deg"],
                        base_c["layer_id"],
                    ],
                    "reopened": [live_c.x_mil, live_c.y_mil, live_c.angle_deg, live_c.layer_id],
                }
            )

    # 3. 参数修改核验：原理图 Source 中 Unique ID 保留且全部目标属性精确命中新值
    update_hits = 0
    update_misses: list[dict[str, Any]] = []
    for ut in plan.update_targets:
        sch_c = reopened.sch_components.get(ut.designator)
        live_pcb = reopened_by_uid.get(ut.unique_id)
        if sch_c is None or sch_c.found is not True:
            update_misses.append(
                {"designator": ut.designator, "issue": "重开后原理图中未找到该器件"}
            )
            continue
        if sch_c.designator != ut.designator or sch_c.page_name != ut.page_name:
            update_misses.append({"designator": ut.designator, "issue": "原理图位号或图页不符"})
            continue
        if sch_c.unique_id != ut.unique_id:
            update_misses.append(
                {
                    "designator": ut.designator,
                    "issue": f"Unique ID 发生改变：{sch_c.unique_id} != {ut.unique_id}",
                }
            )
            continue
        if live_pcb is None:
            update_misses.append(
                {"designator": ut.designator, "issue": "重开后 PCB 中原 Unique ID 丢失"}
            )
            continue
        bad_keys = []
        for k, expected_val in ut.property_updates.items():
            actual_val = sch_c.properties.get(k)
            if actual_val != expected_val:
                bad_keys.append({"key": k, "expected": expected_val, "actual": actual_val})
        if bad_keys:
            update_misses.append({"designator": ut.designator, "mismatched_properties": bad_keys})
        else:
            update_hits += 1

    # 4. 改值不授权改线。全板共用双向映射，任一匿名网拆分或合并都会破坏双射。
    protected_set = set(plan.protected_designators)
    protected_pin_checked = 0
    protected_pin_hits = 0
    kept_pin_diffs: list[dict[str, Any]] = []
    anonymous_map: dict[str, str] = {}
    reverse_map: dict[str, str] = {}
    anonymous = re.compile(r"\$[0-9]+N[0-9]+")
    for uid, base_c in sorted(expected_kept_by_uid.items()):
        des = str(base_c["designator"])
        live_c = reopened_by_uid.get(uid)
        if live_c is None:
            continue
        pins = base_c.get("pin_nets")
        if not isinstance(pins, dict) or not pins:
            kept_pin_diffs.append({"designator": des, "issue": "缺基线引脚证据"})
            continue
        for pnum in sorted(pins.keys() | live_c.pin_nets.keys()):
            # 空字符串表示明确 NC，缺键或未知值均不能匹配。
            enet = pins.get(pnum)
            anet = live_c.pin_nets.get(pnum)
            matches = False
            if pnum.strip() and isinstance(enet, str) and isinstance(anet, str):
                if anonymous.fullmatch(enet):
                    matches = (
                        anonymous.fullmatch(anet) is not None
                        and anonymous_map.setdefault(enet, anet) == anet
                        and reverse_map.setdefault(anet, enet) == enet
                    )
                else:
                    matches = enet == anet and (not enet or bool(enet.strip()))
            if des in protected_set:
                protected_pin_checked += 1
                protected_pin_hits += int(matches)
            if not matches:
                kept_pin_diffs.append(
                    {"designator": des, "pin": pnum, "expected_net": enet, "actual_net": anet}
                )
    protected_pin_diffs = [d for d in kept_pin_diffs if d["designator"] in protected_set]

    all_reopened_nets = {net for c in reopened.pcb_components for net in c.pin_nets.values() if net}
    remaining_removed_nets = sorted(n for n in plan.expected_removed_nets if n in all_reopened_nets)

    if (
        identity_issues
        or still_in_pcb
        or still_in_sch
        or missing_removal_evidence
        or missing_kept_uids
        or extra_unexpected_uids
    ):
        verdict = "FAILED_COMPONENT_SCOPE_MISMATCH"
    elif non_target_drifts:
        verdict = "FAILED_NON_TARGET_DRIFT"
    elif update_misses:
        verdict = "FAILED_PROPERTY_UPDATE_MISMATCH"
    elif kept_pin_diffs or remaining_removed_nets:
        verdict = "FAILED_NET_INTEGRITY_MISMATCH"
    else:
        verdict = "COMPLETED_VERIFIED_REOPENED"

    return {
        "verdict": verdict,
        "baseline_component_count": len(plan.baseline_components),
        "expected_after_component_count": len(expected_kept),
        "reopened_component_count": len(reopened.pcb_components),
        "removed_target_count": len(remove_des_set),
        "identity_issues": identity_issues,
        "missing_removal_evidence": missing_removal_evidence,
        "kept_pin_diffs": kept_pin_diffs,
        "still_in_pcb": still_in_pcb,
        "still_in_sch": still_in_sch,
        "missing_kept_uids": missing_kept_uids,
        "extra_unexpected_uids": extra_unexpected_uids,
        "non_target_checked": len(expected_kept),
        "non_target_drift_count": len(non_target_drifts),
        "non_target_drifts": non_target_drifts,
        "update_target_count": len(plan.update_targets),
        "update_hits": update_hits,
        "update_misses": update_misses,
        "protected_pin_checked": protected_pin_checked,
        "protected_pin_hits": protected_pin_hits,
        "protected_pin_diffs": protected_pin_diffs,
        "expected_removed_nets": list(plan.expected_removed_nets),
        "remaining_removed_nets": remaining_removed_nets,
        "preexisting_findings_disclosed_untouched": list(plan.preexisting_findings_do_not_touch),
        "drc_reopened": reopened.drc_summary,
    }


def execute_verified_eco_delivery(
    backend: EcoExecutionBackend,
    *,
    plan: EcoDeliveryPlan,
    approval: bytes | EcoHumanApprovalToken,
    evidence_dir: Path,
    existing_copy_uuid: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """受控执行真实 ECO 改版交付（仅新建独立副本 → 原理图裁剪/改参 → 同步 PCB → 独立重开全量验收）。"""
    if existing_copy_uuid is not None:
        raise ValueError("既有副本未经登记或可能是受保护源工程，禁止指定")
    if now is not None:
        raise ValueError("禁止指定执行时间")
    evidence_dir = evidence_folder(evidence_dir)
    with execution("eco", plan, approval) as run:
        return _eco(backend, run, evidence_dir)


def _eco(backend: EcoExecutionBackend, run: Run, evidence_dir: Path) -> dict[str, Any]:
    ts = datetime.now(UTC)
    plan: EcoDeliveryPlan = run.plan
    evidence_dir.mkdir(parents=True, exist_ok=True)
    with run.write(backend, "clone_eco_copy"):
        copy_ref = backend.clone_eco_copy(
            source_project_uuid=plan.source_project_uuid, friendly_name=plan.copy_friendly_name
        )
    run.bind(copy_ref)
    targets: tuple[EcoRemoveTarget | EcoUpdateTarget, ...] = (
        *plan.remove_targets,
        *plan.update_targets,
    )
    inspect_sch = sorted(t.designator for t in targets)
    before = backend.reopen_and_verify_snapshot(
        copy_ref=copy_ref, inspect_sch_designators=inspect_sch, include_archive=True
    )
    run.observe(before, final=False)
    unchanged = replace(plan, remove_targets=(), update_targets=(), expected_removed_nets=())
    if verify_reopened_eco_snapshot(unchanged, before)["verdict"] != "COMPLETED_VERIFIED_REOPENED":
        raise ValueError("ECO 临写前副本与源工程基线不一致")
    for item in targets:
        actual = before.sch_components.get(item.designator)
        if (
            not actual
            or actual.found is not True
            or actual.unique_id != item.unique_id
            or actual.designator != item.designator
            or actual.page_name != item.page_name
        ):
            raise ValueError("ECO 临写目标身份不符")
        if isinstance(item, EcoUpdateTarget) and any(
            actual.properties.get(k) != v for k, v in item.expected_before_values.items()
        ):
            raise ValueError("ECO 临写属性旧值已改变")

    # 2. 在独立副本上执行原理图裁剪与参数更新，并同步变更至宿主主 PCB
    with run.write(backend, "apply_eco_and_sync_pcb"):
        apply_res = backend.apply_eco_and_sync_pcb(
            copy_ref=copy_ref,
            remove_targets=[t.to_dict() for t in plan.remove_targets],
            update_targets=[t.to_dict() for t in plan.update_targets],
        )

    # 3. 开启全新独立会话重开副本并做原理图 + PCB 全量验收
    reopened = backend.reopen_and_verify_snapshot(
        copy_ref=copy_ref,
        inspect_sch_designators=inspect_sch,
        include_archive=True,
    )
    reopened_sha = ""
    if reopened.archive_bytes is not None:
        reopened_sha = hashlib.sha256(reopened.archive_bytes).hexdigest()
        archive_file((evidence_dir / "reopened_eco_copy.epro2"), reopened.archive_bytes)

    verification = verify_reopened_eco_snapshot(plan, reopened)
    try:
        exported = inspect_export(reopened.archive_bytes or b"", max_bytes=64 * 1024 * 1024)
        scope = [(doc.kind, doc.uuid) for doc in exported.documents]
        if (
            scope.count(("PCB", copy_ref.pcb_doc_uuid)) != 1
            or scope.count(("SCH", copy_ref.schematic_uuid)) != 1
        ):
            verification["identity_issues"].append("重开归档未唯一匹配目标原理图与 PCB")
    except Exception as exc:
        verification["identity_issues"].append(f"重开归档缺失或无法解析：{type(exc).__name__}")
    if reopened.copy_ref != copy_ref:
        verification["identity_issues"].append("重开副本与执行目标不一致")
    if verification["identity_issues"]:
        verification["verdict"] = "FAILED_COMPONENT_SCOPE_MISMATCH"

    run.verify(reopened, verification)
    receipt = {
        "schema": "m10_eco_execution_receipt_v1",
        "executed_at": ts.isoformat(),
        "verdict": verification["verdict"],
        "plan_id": plan.plan_id,
        "label": plan.label,
        "plan_digest": plan.digest(),
        "source_project_uuid": plan.source_project_uuid,
        "copy_ref": {
            "project_uuid": copy_ref.project_uuid,
            "friendly_name": copy_ref.friendly_name,
            "board_uuid": copy_ref.board_uuid,
            "account_uuid": copy_ref.account_uuid,
            "board_name": copy_ref.board_name,
            "schematic_uuid": copy_ref.schematic_uuid,
            "schematic_name": copy_ref.schematic_name,
            "page_names": list(copy_ref.page_names),
            "page_uuid_by_name": copy_ref.page_uuid_by_name,
            "pcb_doc_uuid": copy_ref.pcb_doc_uuid,
        },
        "approval": run.evidence,
        "apply_summary": apply_res,
        "reopened_archive_sha256": reopened_sha,
        "verification": verification,
    }
    run.finish(receipt, evidence_dir / "eco_execution_receipt.json")
    return receipt


def _main() -> None:
    parser = argparse.ArgumentParser(description="M10 受控真实 ECO 改版执行与独立重开验收执行器")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_exec = sub.add_parser(
        "execute", help="按人工审批在独立副本执行 ECO 改版、同步 PCB 并独立重开验收"
    )
    p_exec.add_argument("--plan", required=True, help="eco_delivery_plan.json 路径")
    p_exec.add_argument("--approval", required=True, help="独立签署的审批包 JSON 路径")
    p_exec.add_argument("--evidence-dir", required=True, help="本次执行证据输出目录")
    p_exec.add_argument("--root", default=".", help="工作空间根目录")
    p_exec.add_argument("--existing-copy-uuid", default="", help="旧参数，禁止指定外部副本")
    p_exec.add_argument("--open-view", action="store_true", help="验收通过后自动弹出可见窗口供检阅")

    p_view = sub.add_parser("open-view", help="只读打开 ECO 回执对应的独立副本可见窗口")
    p_view.add_argument("--receipt", required=True, help="eco_execution_receipt.json 路径")
    p_view.add_argument("--root", default=".", help="工作空间根目录")

    args = parser.parse_args()
    root = Path(args.root).resolve()

    if args.cmd == "execute":
        from .stage1_ledger import ROOT

        if root != ROOT:
            raise ValueError("仅允许当前工作树执行")
        plan = EcoDeliveryPlan.from_dict(
            json.loads(Path(args.plan).read_text(encoding="utf-8-sig"))
        )
        approval = Path(args.approval).read_bytes()
        backend = LiveEcoBackend(detect(), root)
        receipt = execute_verified_eco_delivery(
            backend,
            plan=plan,
            approval=approval,
            evidence_dir=Path(args.evidence_dir),
            existing_copy_uuid=str(args.existing_copy_uuid).strip() or None,
        )
        if args.open_view and receipt["verdict"] == "COMPLETED_VERIFIED_REOPENED":
            c = receipt["copy_ref"]
            backend.open_visible_window(
                copy_ref=EcoCopyRef(
                    project_uuid=c["project_uuid"],
                    friendly_name=c["friendly_name"],
                    board_uuid=c["board_uuid"],
                    account_uuid=c["account_uuid"],
                    board_name=c["board_name"],
                    schematic_uuid=c["schematic_uuid"],
                    schematic_name=c["schematic_name"],
                    page_names=tuple(c["page_names"]),
                    page_uuid_by_name=dict(c["page_uuid_by_name"]),
                    pcb_doc_uuid=c["pcb_doc_uuid"],
                ),
                focus_page_names=list(receipt["apply_summary"].get("touched_pages") or []),
            )
        print(
            json.dumps(
                {
                    "verdict": receipt["verdict"],
                    "copy_ref": receipt["copy_ref"],
                    "verification": receipt["verification"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        if receipt["verdict"] != "COMPLETED_VERIFIED_REOPENED":
            raise SystemExit(2)
    elif args.cmd == "open-view":
        receipt = json.loads(Path(args.receipt).read_text(encoding="utf-8-sig"))
        c = receipt["copy_ref"]
        backend = LiveEcoBackend(detect(), root)
        backend.open_visible_window(
            copy_ref=EcoCopyRef(
                project_uuid=c["project_uuid"],
                friendly_name=c["friendly_name"],
                board_uuid=c["board_uuid"],
                account_uuid=c["account_uuid"],
                board_name=c["board_name"],
                schematic_uuid=c["schematic_uuid"],
                schematic_name=c["schematic_name"],
                page_names=tuple(c["page_names"]),
                page_uuid_by_name=dict(c["page_uuid_by_name"]),
                pcb_doc_uuid=c["pcb_doc_uuid"],
            ),
            focus_page_names=list(receipt.get("apply_summary", {}).get("touched_pages") or []),
        )
        print(json.dumps({"opened": True, "project_uuid": c["project_uuid"]}, ensure_ascii=False))


if __name__ == "__main__":
    _main()
