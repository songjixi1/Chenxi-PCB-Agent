"""受控批量 PCB 器件移动安全执行器（M8 核心写入与独立重开复验通道）。

安全边界：
1. 唯一执行通道：只有本模块可调度 eda_adapter.batch_move；
2. 写时复制保护：严禁对源工程或任意受保护工程执行写入；
3. 人工审批绑定：审批记录强绑定 plan_digest + copy_project_uuid + 过期时间 + 一次性防重放，禁止 AI 代批；
4. 独立重开验收：写入后关闭会话并在全新独立会话重新打开导出，逐项核验目标命中、非目标零漂移与全板焊盘网络零变化。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from eda_agent.eda_adapter.batch_move import (
    BatchCopyRef,
    BatchMoveTarget,
    LiveBoardSnapshot,
    LiveComponentPose,
    SilkscreenMoveTarget,
    apply_batch_moves_and_save,
    read_copy_snapshot,
)
from eda_agent.eda_adapter.board_ingest import (
    export_project_epro2,
    extract_generic_board_from_epro2,
)
from eda_agent.eda_adapter.client import Client, detect

from .stage1_execution import Run, archive_file, batch_baseline, evidence_folder, execution
from .stage1_ledger import PROTECTED_SOURCE_UUIDS as PROTECTED_SOURCE_UUIDS
from .stage1_ledger import target

_POS_TOL_MIL = 0.05
_ANG_TOL_DEG = 0.05


class BatchMoveBackend(Protocol):
    """批量移动底层适配协议（便于真实 EDA 与离线 Mock 单元测试无缝切换）。"""

    def clone_copy(
        self,
        *,
        source_project_uuid: str,
        friendly_name: str,
        slug: str,
        forbidden_uuids: frozenset[str],
    ) -> BatchCopyRef: ...

    def read_snapshot(
        self,
        *,
        copy_ref: BatchCopyRef,
        include_archive: bool = True,
        include_drc: bool = True,
    ) -> LiveBoardSnapshot: ...

    def apply_and_save(
        self,
        *,
        copy_ref: BatchCopyRef,
        moves: tuple[BatchMoveTarget, ...],
        expected_before_poses: tuple[LiveComponentPose, ...],
        expires_ms: int,
        silk_moves: tuple[SilkscreenMoveTarget, ...] = (),
    ) -> tuple[LiveComponentPose, ...]: ...


class RealEdaBatchBackend:
    """真实嘉立创专业版客户端后端（仅由 SafeExecutor 实例化）。"""

    def __init__(self, root: Path, client: Client | None = None) -> None:
        self.root = root.resolve()
        self._client = client

    def _get_client(self) -> Client:
        if self._client is None:
            self._client = detect()
        return self._client

    def clone_copy(
        self,
        *,
        source_project_uuid: str,
        friendly_name: str,
        slug: str,
        forbidden_uuids: frozenset[str],
    ) -> BatchCopyRef:
        raise ValueError("禁止绕过独立建副本审批，旧克隆入口已关闭")

    def read_snapshot(
        self,
        *,
        copy_ref: BatchCopyRef,
        include_archive: bool = True,
        include_drc: bool = True,
    ) -> LiveBoardSnapshot:
        return read_copy_snapshot(
            self._get_client(),
            self.root,
            copy_ref=copy_ref,
            include_archive=include_archive,
            include_drc=include_drc,
        )

    def apply_and_save(
        self,
        *,
        copy_ref: BatchCopyRef,
        moves: tuple[BatchMoveTarget, ...],
        expected_before_poses: tuple[LiveComponentPose, ...],
        expires_ms: int,
        silk_moves: tuple[SilkscreenMoveTarget, ...] = (),
    ) -> tuple[LiveComponentPose, ...]:
        if self._client is None:
            raise ValueError("未登记移动客户端")
        return apply_batch_moves_and_save(
            self._get_client(),
            self.root,
            copy_ref=copy_ref,
            moves=moves,
            expected_before_poses=expected_before_poses,
            expires_ms=expires_ms,
            silk_moves=silk_moves,
        )


@dataclass(frozen=True)
class PlannedMoveItem:
    """标准化批量移动计划中的单器件条目。"""

    unique_id: str
    primitive_id: str
    designator: str
    before_x_mil: float
    before_y_mil: float
    before_angle_deg: float
    target_x_mil: float
    target_y_mil: float
    target_angle_deg: float
    reason: str = ""


@dataclass(frozen=True)
class BatchMovePlan:
    """与业务解耦的标准化批量移动计划（由离线研究轨道导出、由 SafeExecutor 核验执行）。"""

    plan_id: str
    label: str
    scenario_kind: str  # 例如 "LOCAL_OPTIMIZATION" 或 "SCRAMBLED_ZONE_ORGANIZE"
    source_project_uuid: str
    source_graph_digest: str
    moves: tuple[PlannedMoveItem, ...]
    notes: str = ""
    silkscreen_moves: tuple[SilkscreenMoveTarget, ...] = ()

    def to_canonical_dict(self) -> dict[str, Any]:
        base: dict[str, Any] = {
            "plan_id": self.plan_id,
            "label": self.label,
            "scenario_kind": self.scenario_kind,
            "source_project_uuid": self.source_project_uuid,
            "source_graph_digest": self.source_graph_digest,
            "moves": [asdict(m) for m in self.moves],
            "notes": self.notes,
        }
        if self.silkscreen_moves:
            base["silkscreen_moves"] = [asdict(s) for s in self.silkscreen_moves]
        return base

    def digest(self) -> str:
        raw = json.dumps(
            self.to_canonical_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BatchMovePlan:
        raw_moves = data.get("moves") or []
        raw_silk = data.get("silkscreen_moves") or []
        if (
            not isinstance(raw_moves, list)
            or not isinstance(raw_silk, list)
            or (not raw_moves and not raw_silk)
        ):
            raise ValueError("批量移动计划必须包含至少 1 条器件移动或丝印整理记录")
        moves: list[PlannedMoveItem] = []
        seen_uids: set[str] = set()
        for item in raw_moves:
            uid = str(item["unique_id"])
            if uid in seen_uids:
                raise ValueError(f"批量移动计划存在重复器件 unique_id：{uid}")
            seen_uids.add(uid)
            moves.append(
                PlannedMoveItem(
                    unique_id=uid,
                    primitive_id=str(item["primitive_id"]),
                    designator=str(item["designator"]),
                    before_x_mil=round(float(item["before_x_mil"]), 4),
                    before_y_mil=round(float(item["before_y_mil"]), 4),
                    before_angle_deg=round(float(item["before_angle_deg"]), 4),
                    target_x_mil=round(float(item["target_x_mil"]), 4),
                    target_y_mil=round(float(item["target_y_mil"]), 4),
                    target_angle_deg=round(float(item["target_angle_deg"]), 4),
                    reason=str(item.get("reason") or ""),
                )
            )
        silk_moves: list[SilkscreenMoveTarget] = []
        for s_item in raw_silk:
            silk_moves.append(
                SilkscreenMoveTarget(
                    attr_id=str(s_item["attr_id"]),
                    parent_pid=str(s_item["parent_pid"]),
                    designator=str(s_item["designator"]),
                    target_x_mil=round(float(s_item["target_x_mil"]), 4),
                    target_y_mil=round(float(s_item["target_y_mil"]), 4),
                    target_angle_deg=round(float(s_item["target_angle_deg"]), 4),
                )
            )
        plan = cls(
            plan_id=str(data["plan_id"]),
            label=str(data["label"]),
            scenario_kind=str(data.get("scenario_kind") or "LOCAL_OPTIMIZATION"),
            source_project_uuid=str(data["source_project_uuid"]),
            source_graph_digest=str(data.get("source_graph_digest") or ""),
            moves=tuple(moves),
            notes=str(data.get("notes") or ""),
            silkscreen_moves=tuple(silk_moves),
        )
        declared = data.get("plan_digest")
        if declared and str(declared) != plan.digest():
            raise ValueError(f"计划摘要校验失败：声明 {declared} 与实际 {plan.digest()} 不符")
        return plan


@dataclass(frozen=True)
class HumanApprovalToken:
    """仅用于解读旧数据，不能凭此结构获得写权限。"""

    approval_id: str
    approver: str
    confirmation: str
    plan_digest: str
    copy_project_uuid: str
    issued_at_iso: str
    expires_at_iso: str

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HumanApprovalToken:
        return cls(
            approval_id=str(data["approval_id"]),
            approver=str(data["approver"]),
            confirmation=str(data["confirmation"]),
            plan_digest=str(data["plan_digest"]),
            copy_project_uuid=str(data["copy_project_uuid"]),
            issued_at_iso=str(data["issued_at_iso"]),
            expires_at_iso=str(data["expires_at_iso"]),
        )


def _norm_angle(deg: float) -> float:
    r = ((deg % 360.0) + 360.0) % 360.0
    return 0.0 if abs(r - 360.0) < 1e-6 else r


def _angle_diff(a: float, b: float) -> float:
    d = abs(_norm_angle(a) - _norm_angle(b))
    return min(d, 360.0 - d)


def _extract_pad_net_map(pcb_netlist: dict[str, Any]) -> dict[str, str]:
    """从 JLCEDA PCB 网表提取规范化的 `unique_id::pin -> net_name` 全量映射。"""
    comps = pcb_netlist.get("components")
    if not isinstance(comps, dict) or not comps:
        raise ValueError("缺少 PCB 器件网表")
    mapping: dict[str, str] = {}
    for uid, comp_data in comps.items():
        if not isinstance(uid, str) or not uid.strip() or not isinstance(comp_data, dict):
            raise ValueError("PCB 网表器件身份无效")
        pin_map = comp_data.get("pinInfoMap")
        if not isinstance(pin_map, dict) or not pin_map:
            raise ValueError(f"器件 {uid} 缺少引脚网表")
        for pin_key, info in pin_map.items():
            key = f"{uid}::{pin_key}"
            net = info.get("net") if isinstance(info, dict) else None
            if (
                not isinstance(pin_key, str)
                or not pin_key.strip()
                or key in mapping
                or not isinstance(net, str)
                or net != net.strip()
            ):
                raise ValueError(f"端点身份冲突或缺少明确的焊盘网络：{key}")
            mapping[key] = net
    return mapping


def _validate_copy_target(copy_ref: BatchCopyRef, plan: BatchMovePlan) -> None:
    target(copy_ref.project_uuid, plan.source_project_uuid)
    if copy_ref.source_project_uuid != plan.source_project_uuid:
        raise ValueError("副本来源与批准工程不符")


def _checked_pose_index(poses: tuple[LiveComponentPose, ...]) -> dict[str, LiveComponentPose]:
    """位号、图元与 UID 须一一对应，防止构造索引时覆盖冲突。"""
    if not poses:
        raise ValueError("整板位姿为空")
    for keys in (
        [p.unique_id for p in poses],
        [p.primitive_id for p in poses],
        [p.designator for p in poses],
    ):
        if any(not isinstance(k, str) or not k or k != k.strip() for k in keys) or len(
            set(keys)
        ) != len(poses):
            raise ValueError("整板 UID、图元或位号重复或缺失")
    for pose in poses:
        if (
            type(pose.locked) is not bool
            or type(pose.layer) is not int
            or pose.layer <= 0
            or not all(math.isfinite(v) for v in (pose.x_mil, pose.y_mil, pose.angle_deg))
        ):
            raise ValueError("整板位姿或锁定状态无效")
    return {p.unique_id: p for p in poses}


def _resolve_targets_against_live(
    plan: BatchMovePlan, live_poses: tuple[LiveComponentPose, ...]
) -> tuple[BatchMoveTarget, ...]:
    """将计划条目与副本实读位姿逐件核验绑定（支持独立副本 primitive_id 映射或保真核验）。"""
    by_uid = _checked_pose_index(live_poses)
    if len({m.unique_id for m in plan.moves}) != len(plan.moves):
        raise ValueError("移动目标身份重复")
    for ids in (
        {s.attr_id for s in plan.silkscreen_moves},
        {s.parent_pid for s in plan.silkscreen_moves},
        {s.designator for s in plan.silkscreen_moves},
    ):
        if len(ids) != len(plan.silkscreen_moves) or any(not key.strip() for key in ids):
            raise ValueError("丝印目标身份缺失或重复")
    parents = {(p.primitive_id, p.designator) for p in live_poses}
    for silk in plan.silkscreen_moves:
        if (silk.parent_pid, silk.designator) not in parents or not all(
            math.isfinite(v) for v in (silk.target_x_mil, silk.target_y_mil, silk.target_angle_deg)
        ):
            raise ValueError("丝印目标的父器件或位姿无效")
    resolved: list[BatchMoveTarget] = []
    for item in plan.moves:
        if not all(
            math.isfinite(v)
            for v in (
                item.before_x_mil,
                item.before_y_mil,
                item.before_angle_deg,
                item.target_x_mil,
                item.target_y_mil,
                item.target_angle_deg,
            )
        ):
            raise ValueError("移动计划中存在非有限位姿")
        live = by_uid.get(item.unique_id)
        if live is None:
            raise ValueError(
                f"目标器件在独立副本中缺失：designator={item.designator}, unique_id={item.unique_id}"
            )
        if live.designator != item.designator:
            raise ValueError(
                f"器件位号身份漂移：计划 {item.designator}，副本实读 {live.designator}（uid={item.unique_id}）"
            )
        if live.locked:
            raise ValueError(f"目标器件在副本中处于锁定状态，拒绝移动：{item.designator}")
        if (
            abs(live.x_mil - item.before_x_mil) > _POS_TOL_MIL
            or abs(live.y_mil - item.before_y_mil) > _POS_TOL_MIL
            or _angle_diff(live.angle_deg, item.before_angle_deg) > _ANG_TOL_DEG
        ):
            raise ValueError(
                f"目标器件写前坐标/角度与基线不符：{item.designator} "
                f"实读=({live.x_mil}, {live.y_mil}, {live.angle_deg}°) "
                f"期望=({item.before_x_mil}, {item.before_y_mil}, {item.before_angle_deg}°)"
            )
        resolved.append(
            BatchMoveTarget(
                unique_id=live.unique_id,
                primitive_id=live.primitive_id,
                designator=live.designator,
                before_x_mil=live.x_mil,
                before_y_mil=live.y_mil,
                before_angle_deg=live.angle_deg,
                target_x_mil=item.target_x_mil,
                target_y_mil=item.target_y_mil,
                target_angle_deg=item.target_angle_deg,
            )
        )
    return tuple(resolved)


def verify_reopened_board(
    *,
    before_snap: LiveBoardSnapshot,
    reopened_snap: LiveBoardSnapshot,
    targets: tuple[BatchMoveTarget, ...],
    silk_targets: tuple[SilkscreenMoveTarget, ...] = (),
) -> dict[str, Any]:
    """对比临写前快照与独立重开快照，给出客观事实与最终判定。"""
    identity_issues: list[str] = []
    if (
        not before_snap.page_uuids
        or any(not page.strip() for page in before_snap.page_uuids)
        or len(set(before_snap.page_uuids)) != len(before_snap.page_uuids)
        or before_snap.page_uuids != reopened_snap.page_uuids
    ):
        identity_issues.append("重开图页作用域缺失、重复或变化")
    for field in (
        "project_uuid",
        "board_uuid",
        "pcb_doc_uuid",
        "account_uuid",
        "schematic_uuid",
        "friendly_name",
    ):
        value = getattr(before_snap, field)
        if (
            not isinstance(value, str)
            or not value.strip()
            or value != getattr(reopened_snap, field)
        ):
            identity_issues.append(f"重开作用域缺失或变化：{field}")
    try:
        before_by_uid = _checked_pose_index(before_snap.poses)
        after_by_uid = _checked_pose_index(reopened_snap.poses)
    except ValueError as exc:
        # 仍收集其他事实，但身份不唯一时绝不签发成功回执。
        identity_issues.append(str(exc))
        before_by_uid = {p.unique_id: p for p in before_snap.poses}
        after_by_uid = {p.unique_id: p for p in reopened_snap.poses}
    target_by_uid = {t.unique_id: t for t in targets}
    if len(target_by_uid) != len(targets) or not target_by_uid.keys() <= before_by_uid.keys():
        identity_issues.append("目标重复或不在临写基线中")

    target_hits = 0
    target_misses: list[dict[str, Any]] = []
    non_target_checked = 0
    non_target_drifts: list[dict[str, Any]] = []
    moved_details: list[dict[str, Any]] = []

    missing_uids = sorted(set(before_by_uid) - set(after_by_uid))
    extra_uids = sorted(set(after_by_uid) - set(before_by_uid))

    for uid, before in sorted(before_by_uid.items(), key=lambda kv: kv[1].designator):
        after = after_by_uid.get(uid)
        if after is None:
            continue
        if (
            after.designator != before.designator
            or after.primitive_id != before.primitive_id
            or after.locked != before.locked
        ):
            identity_issues.append(f"重开器件身份或锁定状态变化：{uid}")
        if uid in target_by_uid:
            tgt = target_by_uid[uid]
            if (
                tgt.designator != before.designator
                or tgt.primitive_id != before.primitive_id
                or before.locked
                or tgt.before_x_mil != before.x_mil
                or tgt.before_y_mil != before.y_mil
                or tgt.before_angle_deg != before.angle_deg
            ):
                identity_issues.append(f"目标未与临写基线绑定：{uid}")
            dx = abs(after.x_mil - tgt.target_x_mil)
            dy = abs(after.y_mil - tgt.target_y_mil)
            da = _angle_diff(after.angle_deg, tgt.target_angle_deg)
            hit = (
                dx <= _POS_TOL_MIL
                and dy <= _POS_TOL_MIL
                and da <= _ANG_TOL_DEG
                and after.layer == before.layer
            )
            dist_mil = round(math.hypot(after.x_mil - before.x_mil, after.y_mil - before.y_mil), 3)
            row = {
                "designator": before.designator,
                "unique_id": uid,
                "before": [before.x_mil, before.y_mil, before.angle_deg],
                "expected_target": [tgt.target_x_mil, tgt.target_y_mil, tgt.target_angle_deg],
                "reopened_actual": [after.x_mil, after.y_mil, after.angle_deg],
                "distance_mil": dist_mil,
                "hit": hit,
            }
            moved_details.append(row)
            if hit:
                target_hits += 1
            else:
                target_misses.append(row)
        else:
            non_target_checked += 1
            dx = abs(after.x_mil - before.x_mil)
            dy = abs(after.y_mil - before.y_mil)
            da = _angle_diff(after.angle_deg, before.angle_deg)
            if (
                dx > _POS_TOL_MIL
                or dy > _POS_TOL_MIL
                or da > _ANG_TOL_DEG
                or after.layer != before.layer
                or after.designator != before.designator
            ):
                non_target_drifts.append(
                    {
                        "designator": before.designator,
                        "unique_id": uid,
                        "before": [before.x_mil, before.y_mil, before.angle_deg, before.layer],
                        "reopened": [after.x_mil, after.y_mil, after.angle_deg, after.layer],
                    }
                )

    pad_diffs: list[dict[str, Any]] = []
    before_pads: dict[str, str] = {}
    after_pads: dict[str, str] = {}
    try:
        before_pads = _extract_pad_net_map(before_snap.pcb_netlist)
        after_pads = _extract_pad_net_map(reopened_snap.pcb_netlist)
        if (
            before_snap.pcb_netlist["components"].keys() != before_by_uid.keys()
            or reopened_snap.pcb_netlist["components"].keys() != after_by_uid.keys()
        ):
            pad_diffs.append({"issue": "网表器件集合与实读位姿不一致"})
    except ValueError as exc:
        pad_diffs.append({"issue": str(exc)})
    all_pad_keys = sorted(set(before_pads) | set(after_pads))
    for key in all_pad_keys:
        b_net = before_pads.get(key)
        a_net = after_pads.get(key)
        if b_net != a_net:
            pad_diffs.append({"pad_key": key, "before_net": b_net, "reopened_net": a_net})

    # 核验可选的独立位号丝印整理（重开后实读 Designator ATTR）
    silk_hits = 0
    silk_misses: list[dict[str, Any]] = []
    old_silk = {s.attr_id: s for s in before_snap.silk_poses}
    new_silk = {s.attr_id: s for s in reopened_snap.silk_poses}
    expected_silk = {s.attr_id: s for s in silk_targets}
    owners = {(p.primitive_id, p.designator) for p in before_snap.poses}
    if (
        len(old_silk) != len(before_snap.silk_poses)
        or len(new_silk) != len(reopened_snap.silk_poses)
        or len(expected_silk) != len(silk_targets)
        or not expected_silk.keys() <= old_silk.keys()
        or old_silk.keys() != new_silk.keys()
        or len({s.parent_pid for s in old_silk.values()}) != len(old_silk)
    ):
        silk_misses.append({"reason": "丝印身份重复或集合变化"})
    for attr, previous in old_silk.items():
        actual = new_silk.get(attr)
        st = expected_silk.get(attr)
        owner = previous.parent_pid, previous.designator
        if (
            not attr.strip()
            or owner not in owners
            or actual is None
            or (actual.parent_pid, actual.designator) != owner
            or (st is not None and (st.parent_pid, st.designator) != owner)
            or actual.layer != previous.layer
            or actual.visible != previous.visible
            or not all(
                math.isfinite(v) for v in (previous.x_mil, previous.y_mil, previous.angle_deg)
            )
        ):
            silk_misses.append({"designator": previous.designator, "reason": "丝印身份或状态异常"})
            continue
        x, y, angle = (
            (st.target_x_mil, st.target_y_mil, st.target_angle_deg)
            if st is not None
            else (previous.x_mil, previous.y_mil, previous.angle_deg)
        )
        if (
            abs(actual.x_mil - x) <= _POS_TOL_MIL
            and abs(actual.y_mil - y) <= _POS_TOL_MIL
            and _angle_diff(actual.angle_deg, angle) <= _ANG_TOL_DEG
        ):
            silk_hits += int(st is not None)
        else:
            silk_misses.append(
                {
                    "designator": previous.designator,
                    "expected": [x, y, angle],
                    "reopened": [actual.x_mil, actual.y_mil, actual.angle_deg],
                }
            )

    # 严格执行红线 P0-4：有任何缺失、未命中、非目标漂移、焊盘网络漂移或丝印未命中严禁判成功
    if identity_issues or missing_uids or extra_uids:
        verdict = "FAILED_COMPONENT_SET_CHANGED"
    elif target_misses:
        verdict = "FAILED_TARGET_MISMATCH"
    elif non_target_drifts:
        verdict = "FAILED_NON_TARGET_DRIFT"
    elif pad_diffs or not before_pads:
        verdict = "FAILED_NET_DRIFT"
    elif silk_misses:
        verdict = "FAILED_SILKSCREEN_MISMATCH"
    else:
        verdict = "COMPLETED_VERIFIED_REOPENED"

    return {
        "verdict": verdict,
        "identity_issues": identity_issues,
        "total_components_before": len(before_by_uid),
        "total_components_reopened": len(after_by_uid),
        "missing_uids": missing_uids,
        "extra_uids": extra_uids,
        "target_count": len(targets),
        "target_hits": target_hits,
        "target_misses": target_misses,
        "non_target_checked": non_target_checked,
        "non_target_drifts": non_target_drifts,
        "pad_count_before": len(before_pads),
        "pad_count_reopened": len(after_pads),
        "pad_net_unchanged_count": sum(
            before_pads[k] == after_pads[k] for k in before_pads.keys() & after_pads.keys()
        ),
        "pad_net_diffs": pad_diffs,
        "silk_target_count": len(silk_targets),
        "silk_target_hits": silk_hits,
        "silk_target_misses": silk_misses,
        "drc_before": before_snap.drc_summary,
        "drc_reopened": reopened_snap.drc_summary,
        "moved_details": moved_details,
    }


def preflight_batch_move(
    backend: BatchMoveBackend,
    *,
    copy_ref: BatchCopyRef,
    plan: BatchMovePlan,
) -> dict[str, Any]:
    """只读预检：打开独立副本实读全板位姿，核验全部目标器件可安全执行并输出审批摘要。"""
    _validate_copy_target(copy_ref, plan)
    snap = backend.read_snapshot(copy_ref=copy_ref, include_archive=True, include_drc=True)
    for field in (
        "project_uuid",
        "board_uuid",
        "pcb_doc_uuid",
        "account_uuid",
        "schematic_uuid",
        "page_uuids",
    ):
        if getattr(snap, field) != getattr(copy_ref, field):
            raise ValueError("预检读回与副本范围不符")
    targets = _resolve_targets_against_live(plan, snap.poses)
    pad_map = _extract_pad_net_map(snap.pcb_netlist)
    return {
        "status": "PREFLIGHT_READY",
        "baseline": batch_baseline(snap),
        "plan_id": plan.plan_id,
        "label": plan.label,
        "scenario_kind": plan.scenario_kind,
        "plan_digest": plan.digest(),
        "copy_ref": asdict(copy_ref),
        "live_component_count": len(snap.poses),
        "live_pad_count": len(pad_map),
        "target_move_count": len(targets),
        "non_target_count": len(snap.poses) - len(targets),
        "targets": [asdict(t) for t in targets],
        "drc_before": snap.drc_summary,
    }


def execute_verified_batch_move(
    backend: BatchMoveBackend,
    *,
    copy_ref: BatchCopyRef,
    plan: BatchMovePlan,
    approval: bytes | HumanApprovalToken,
    evidence_dir: Path,
    consumed_ledger_path: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """受控执行批量 PCB 移动，并强制执行关闭重开全量验收与回执落盘。"""
    _validate_copy_target(copy_ref, plan)
    if consumed_ledger_path is not None or now is not None:
        raise ValueError("禁止调用方指定审批台账或执行时间")
    evidence_dir = evidence_folder(evidence_dir)
    with execution("batch", plan, approval, copy_ref) as run:
        return _batch(backend, copy_ref, run, evidence_dir)


def _batch(
    backend: BatchMoveBackend, copy_ref: BatchCopyRef, run: Run, evidence_dir: Path
) -> dict[str, Any]:
    current_time = datetime.now(UTC)
    plan: BatchMovePlan = run.plan
    run.bind(copy_ref)
    expires_ms = run.expires_ms
    # 1. 临写前独立会话只读快照（保存基线位姿、网表、DRC 与归档）
    before_snap = backend.read_snapshot(copy_ref=copy_ref, include_archive=True, include_drc=True)
    targets = _resolve_targets_against_live(plan, before_snap.poses)

    silk_ids = {(s.attr_id, s.parent_pid, s.designator) for s in before_snap.silk_poses}
    if any((s.attr_id, s.parent_pid, s.designator) not in silk_ids for s in plan.silkscreen_moves):
        raise ValueError("临写丝印身份未核实")
    run.observe(before_snap, final=False)
    owner = backend._get_client() if type(backend) is RealEdaBatchBackend else backend
    # 3. 批量写入（含可选丝印整理）并单次保存（内部自动关闭写入会话）
    with run.write(owner, "apply_batch_moves_and_save"):
        if plan.silkscreen_moves:
            after_save_poses = backend.apply_and_save(
                copy_ref=copy_ref,
                moves=targets,
                expected_before_poses=before_snap.poses,
                expires_ms=expires_ms,
                silk_moves=plan.silkscreen_moves,
            )
        else:
            after_save_poses = backend.apply_and_save(
                copy_ref=copy_ref,
                moves=targets,
                expected_before_poses=before_snap.poses,
                expires_ms=expires_ms,
            )

    # 4. 在全新独立会话中重新打开副本工程并做全量复验
    reopened_snap = backend.read_snapshot(copy_ref=copy_ref, include_archive=True, include_drc=True)
    verification = verify_reopened_board(
        before_snap=before_snap,
        reopened_snap=reopened_snap,
        targets=targets,
        silk_targets=plan.silkscreen_moves,
    )

    run.verify(reopened_snap, verification)
    # 5. 落盘完整证据包与重开归档
    evidence_dir.mkdir(parents=True, exist_ok=True)
    before_archive_sha = None
    reopened_archive_sha = None
    if before_snap.archive_bytes is not None:
        before_path = evidence_dir / "before_copy.epro2"
        archive_file(before_path, before_snap.archive_bytes)
        before_archive_sha = hashlib.sha256(before_snap.archive_bytes).hexdigest()
    if reopened_snap.archive_bytes is not None:
        reopened_path = evidence_dir / "reopened_copy.epro2"
        archive_file(reopened_path, reopened_snap.archive_bytes)
        reopened_archive_sha = hashlib.sha256(reopened_snap.archive_bytes).hexdigest()

    receipt = {
        "schema": "m8_batch_execution_receipt_v1",
        "executed_at": current_time.isoformat(),
        "verdict": verification["verdict"],
        "plan_id": plan.plan_id,
        "label": plan.label,
        "scenario_kind": plan.scenario_kind,
        "plan_digest": plan.digest(),
        "copy_ref": asdict(copy_ref),
        "approval": run.evidence,
        "in_session_after_save_count": len(after_save_poses),
        "before_archive_sha256": before_archive_sha,
        "reopened_archive_sha256": reopened_archive_sha,
        "verification": verification,
    }
    run.finish(receipt, evidence_dir / "batch_execution_receipt.json")
    return receipt


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="SafeExecutor 受控批量 PCB 移动真机执行入口（仅作用于独立副本且须人工审批）。"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_ingest = sub.add_parser(
        "ingest", help="纯只读入库任意陌生工程（从本地 .epro2 或在线 UUID 生成 board.json）"
    )
    p_ingest.add_argument("--epro2", help="本地只读 .epro2 归档路径")
    p_ingest.add_argument("--project-uuid", help="在线只读导出的工程 UUID（不修改源工程）")
    p_ingest.add_argument("--project-name", default="", help="可选：工程名称")
    p_ingest.add_argument("--output-dir", required=True, help="标准化 board.json 输出目录")

    p_clone = sub.add_parser("create-copy", help="旧入口已停用，创建副本需独立审批")
    p_clone.add_argument("--source-uuid", required=True, help="源工程 UUID（仅只读导出）")
    p_clone.add_argument("--name", required=True, help="新副本显示名称")
    p_clone.add_argument("--slug", required=True, help="新副本短标识（ASCII）")
    p_clone.add_argument("--output", required=True, help="副本引用 JSON 输出路径")

    p_pre = sub.add_parser("preflight", help="在独立副本上执行只读预检并输出审批摘要")
    p_pre.add_argument("--copy-ref", required=True, help="副本引用 JSON 路径")
    p_pre.add_argument("--plan", required=True, help="标准化批量移动计划 JSON 路径")
    p_pre.add_argument("--output", help="预检结果 JSON 输出路径")

    p_exec = sub.add_parser("execute", help="凭人工审批令牌执行批量移动并独立重开验收")
    p_exec.add_argument("--copy-ref", required=True, help="副本引用 JSON 路径")
    p_exec.add_argument("--plan", required=True, help="标准化批量移动计划 JSON 路径")
    p_exec.add_argument("--approval", required=True, help="独立签署的审批包 JSON 路径")
    p_exec.add_argument("--evidence-dir", required=True, help="回执与归档落盘目录")
    p_exec.add_argument("--ledger", help="旧参数，指定后拒绝执行")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    ns = parser.parse_args(argv)
    root = Path.cwd()
    backend = RealEdaBatchBackend(root)

    if ns.command == "ingest":
        out_dir = Path(ns.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        proj_uuid = str(ns.project_uuid or "")
        proj_name = str(ns.project_name or "")
        if ns.epro2:
            epro2_path = Path(ns.epro2)
        elif proj_uuid:
            epro2_path, detected_name = export_project_epro2(
                backend._get_client(),
                root,
                project_uuid=proj_uuid,
                output_epro2=out_dir / "source.epro2",
            )
            proj_name = proj_name or detected_name
        else:
            raise ValueError("ingest 必须提供 --epro2 或 --project-uuid 之一")
        board = extract_generic_board_from_epro2(
            epro2_path, project_uuid=proj_uuid, project_name=proj_name
        )
        board_path = out_dir / "board.json"
        board_path.write_text(json.dumps(board, ensure_ascii=False, indent=2), encoding="utf-8")
        print(
            json.dumps(
                {
                    "board_json": str(board_path.resolve()),
                    "project_name": board["project_name"],
                    "project_uuid": board["project_uuid"],
                    "pcb_doc_uuid": board["pcb_doc_uuid"],
                    "outline": board["outline"],
                    "routing_summary": board["routing_summary"],
                    "component_count": board["component_count"],
                    "verified_footprint_components": board["verified_footprint_components"],
                    "visible_silkscreen_count": board["visible_silkscreen_count"],
                    "net_count": board["net_count"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if ns.command == "create-copy":
        raise ValueError("创建副本需要单独审批，旧命令禁止直接创建")

    ref_fields = json.loads(Path(ns.copy_ref).read_text(encoding="utf-8"))
    ref_fields["page_uuids"] = tuple(ref_fields.get("page_uuids", ()))
    copy_ref = BatchCopyRef(**ref_fields)
    plan = BatchMovePlan.from_dict(json.loads(Path(ns.plan).read_text(encoding="utf-8")))

    if ns.command == "preflight":
        res = preflight_batch_move(backend, copy_ref=copy_ref, plan=plan)
        txt = json.dumps(res, ensure_ascii=False, indent=2)
        if ns.output:
            out = Path(ns.output)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(txt, encoding="utf-8")
        print(txt)
        return 0

    if ns.command == "execute":
        from .stage1_ledger import ROOT

        if root.resolve() != ROOT:
            raise ValueError("仅允许当前工作树执行")
        if ns.ledger:
            raise ValueError("不接受自选审批台账")
        approval = Path(ns.approval).read_bytes()
        receipt = execute_verified_batch_move(
            backend,
            copy_ref=copy_ref,
            plan=plan,
            approval=approval,
            evidence_dir=Path(ns.evidence_dir),
        )
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
        return 0 if receipt["verdict"] == "COMPLETED_VERIFIED_REOPENED" else 2

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
