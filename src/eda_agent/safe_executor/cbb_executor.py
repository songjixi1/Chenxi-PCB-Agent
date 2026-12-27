"""M9 受控原生 CBB（案例 B）提取、独立新工程实例化、PCB 相对布局恢复与重开全量验收执行器。

安全红线：
1. 唯一 EDA 通道：业务层仅消费离线提取结果，所有真机实例化/同步/恢复/重开均经本模块调度 `eda_adapter/`；
2. 原工程只读保护：绝不修改源工程，所有实例化均作用于新建独立接收工程；
3. 人工审批哈希绑定（P0-1）：`CbbInstantiationPlan.digest()` 强绑定每个实例归档 SHA-256、
   网络重命名表与目标相对位姿；拒绝 AI 代批、拒绝过期令牌、拒绝重放；
4. 独立新会话重开全量验收（P0-2/P0-4）：
   - 核验宿主主 PCB 器件总数；
   - 核验显式命名网络逐引脚 100% 匹配；
   - 核验内部匿名私有网（如 `$1N4/$1N8/$1N9`）拓扑同构且跨实例零串扰；
   - 核验 PCB 相对坐标、旋转角度与 Top/Bottom 板面 100% 命中。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from eda_agent.eda_adapter.board_ingest import extract_generic_board_from_epro2
from eda_agent.eda_adapter.cbb_live import (
    LiveCbbBackend,
    LivePcbComponentState,
    PlacedCbbInstanceReceipt,
    ReceiverBoardSnapshot,
    ReceiverProjectRef,
)
from eda_agent.eda_adapter.client import detect
from eda_agent.historical_assets.models import OwnershipBinding
from eda_agent.historical_assets.quality_gate import analyze_native_drc
from eda_agent.pcb_organizer.generic_board import (
    _orient_bottom,
    audit_physical_layout,
    organize_silkscreen,
)

from .human_signer import read_approval_file
from .offline_extraction import OfflineCbbBatch
from .pose_checks import Mismatch
from .stage1_execution import Run, archive_file, evidence_folder, execution
from .stage1_ledger import (
    DONE,
    LAYOUT_DONE,
    UNROUTED_RESTRICTION,
    VERIFIED,
    cbb_physical_passed,
    expected_unrouted,
)


@dataclass(frozen=True, slots=True)
class CbbInstancePlanItem:
    """单个原生 CBB 实例的放置规格、归档哈希与预期相对 PCB 成员清单。"""

    instance_id: str
    cbb_name: str
    archive_path: str
    archive_sha256: str
    schematic_x_10mil: float
    schematic_y_10mil: float
    pcb_anchor_x_mil: float
    pcb_anchor_y_mil: float
    net_renames: dict[str, str]
    shared_power_nets: tuple[str, ...]
    members: tuple[dict[str, Any], ...]
    group_rotation_deg: float = 0.0
    module_id: str = ""
    revision: int = 0
    master_cbb_sha256: str = ""
    private_nets: tuple[str, ...] = ()
    page_name: str = "P1"
    schematic_frame_box: tuple[float, float, float, float] | None = None
    schematic_title: str = ""
    schematic_summary: str = ""

    def __post_init__(self) -> None:
        if isinstance(self.group_rotation_deg, bool) or self.group_rotation_deg not in (
            0,
            90,
            180,
            270,
        ):
            raise ValueError("整体旋转仅支持 0、90、180、270 度")

        box = self.schematic_frame_box
        if box is not None and (
            len(box) != 4
            or not all(type(v) in (int, float) and math.isfinite(v) for v in box)
            or min(box[2:]) <= 0
        ):
            raise ValueError("功能框须有有限坐标和正尺寸")

    def canonical_dict(self) -> dict[str, Any]:
        return {
            "instance_id": self.instance_id,
            "cbb_name": self.cbb_name,
            "archive_sha256": self.archive_sha256,
            "schematic_x_10mil": round(self.schematic_x_10mil, 4),
            "schematic_y_10mil": round(self.schematic_y_10mil, 4),
            "pcb_anchor_x_mil": round(self.pcb_anchor_x_mil, 4),
            "pcb_anchor_y_mil": round(self.pcb_anchor_y_mil, 4),
            "net_renames": dict(sorted(self.net_renames.items())),
            "shared_power_nets": list(self.shared_power_nets),
            "members": [dict(m) for m in self.members],
            **(
                {"group_rotation_deg": float(self.group_rotation_deg)}
                if self.group_rotation_deg
                else {}
            ),
            **(
                dict(
                    module_id=self.module_id,
                    revision=self.revision,
                    master_cbb_sha256=self.master_cbb_sha256,
                )
                if self.module_id
                else {}
            ),
            **(
                {"page_name": self.page_name}
                if self.page_name != "P1" or self.schematic_frame_box
                else {}
            ),
            **(
                {"schematic_frame_box": list(self.schematic_frame_box)}
                if self.schematic_frame_box
                else {}
            ),
            **({"schematic_title": self.schematic_title} if self.schematic_title else {}),
            **({"schematic_summary": self.schematic_summary} if self.schematic_summary else {}),
            **({"private_nets": list(self.private_nets)} if self.private_nets else {}),
        }


@dataclass(frozen=True, slots=True)
class CbbInstantiationPlan:
    """跨工程原生 CBB 实例化计划（支持单实例与多实例零串扰）。"""

    plan_id: str
    label: str
    receiver_friendly_name: str
    description: str
    instances: tuple[CbbInstancePlanItem, ...]
    board_width_mil: float | None = None
    board_height_mil: float | None = None
    standalone: bool = False
    local_path: str = ""
    local_mode: str = ""
    arrange_silkscreen: bool = False
    preexisting_components: tuple[LivePcbComponentState, ...] = ()
    host_bboxes: dict[str, tuple[float, ...]] = field(default_factory=dict)
    host_archive_path: str = ""
    host_archive_sha256: str = ""
    schematic_pages: tuple[str, ...] = ("P1",)
    host_connections: dict[str, str] = field(default_factory=dict)
    reuse_review: dict[str, Any] = field(default_factory=dict)
    sync_only: bool = False

    def __post_init__(self) -> None:
        pages = self.schematic_pages
        if (
            not pages
            or any(not isinstance(p, str) or not p.strip() for p in pages)
            or len(set(pages)) != len(pages)
            or any(i.page_name not in pages for i in self.instances)
        ):
            raise ValueError("计划图页为空、重复或实例所属图页未声明")

    def canonical_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "plan_id": self.plan_id,
            "label": self.label,
            "receiver_friendly_name": self.receiver_friendly_name,
            "description": self.description,
            "instances": [inst.canonical_dict() for inst in self.instances],
        }
        if self.sync_only:
            payload["sync_only"] = True
        if self.host_connections:
            payload["host_connections"] = dict(self.host_connections)
        if self.reuse_review:
            payload["reuse_review"] = self.reuse_review
        if self.schematic_pages != ("P1",) or any(i.schematic_frame_box for i in self.instances):
            payload["schematic_pages"] = list(self.schematic_pages)
        if self.board_width_mil is not None and self.board_height_mil is not None:
            payload["board_width_mil"] = round(float(self.board_width_mil), 4)
            payload["board_height_mil"] = round(float(self.board_height_mil), 4)
        if self.standalone or self.local_mode or self.local_path or self.arrange_silkscreen:
            payload.update(
                standalone=self.standalone,
                local_mode=self.local_mode,
                local_path=self.local_path,
                arrange_silkscreen=self.arrange_silkscreen,
            )
        if (
            self.preexisting_components
            or self.host_archive_path
            or self.host_bboxes
            or self.host_archive_sha256
        ):
            payload.update(
                preexisting_components=[asdict(c) for c in self.preexisting_components],
                host_bboxes=self.host_bboxes,
                host_archive_path=self.host_archive_path,
                host_archive_sha256=self.host_archive_sha256,
            )
        return payload

    def digest(self) -> str:
        raw = json.dumps(
            self.canonical_payload(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CbbInstantiationPlan:
        items = tuple(
            CbbInstancePlanItem(
                instance_id=str(item["instance_id"]),
                cbb_name=str(item["cbb_name"]),
                archive_path=str(item["archive_path"]),
                archive_sha256=str(item["archive_sha256"]),
                schematic_x_10mil=float(item["schematic_x_10mil"]),
                schematic_y_10mil=float(item["schematic_y_10mil"]),
                pcb_anchor_x_mil=float(item["pcb_anchor_x_mil"]),
                pcb_anchor_y_mil=float(item["pcb_anchor_y_mil"]),
                net_renames={
                    str(k): str(v) for k, v in dict(item.get("net_renames") or {}).items()
                },
                shared_power_nets=tuple(str(n) for n in (item.get("shared_power_nets") or [])),
                members=tuple(dict(m) for m in (item.get("members") or [])),
                group_rotation_deg=item.get("group_rotation_deg", 0.0),
                module_id=item.get("module_id", ""),
                revision=item.get("revision", 0),
                master_cbb_sha256=item.get("master_cbb_sha256", ""),
                private_nets=tuple(item.get("private_nets", ())),
                page_name=item.get("page_name", "P1"),
                schematic_frame_box=(
                    tuple(item["schematic_frame_box"])
                    if item.get("schematic_frame_box") is not None
                    else None
                ),
                schematic_title=item.get("schematic_title", ""),
                schematic_summary=item.get("schematic_summary", ""),
            )
            for item in data["instances"]
        )
        plan = cls(
            plan_id=str(data["plan_id"]),
            label=str(data["label"]),
            receiver_friendly_name=str(data["receiver_friendly_name"]),
            description=str(data.get("description") or ""),
            instances=items,
            schematic_pages=tuple(data.get("schematic_pages", ("P1",))),
            standalone=data.get("standalone", False),
            sync_only=data.get("sync_only", False),
            local_mode=data.get("local_mode", ""),
            local_path=data.get("local_path", ""),
            arrange_silkscreen=data.get("arrange_silkscreen", False),
            preexisting_components=tuple(
                LivePcbComponentState(**r) for r in data.get("preexisting_components", ())
            ),
            host_bboxes={u: tuple(box) for u, box in data.get("host_bboxes", {}).items()},
            host_archive_path=data.get("host_archive_path", ""),
            host_archive_sha256=data.get("host_archive_sha256", ""),
            host_connections=dict(data.get("host_connections", {})),
            reuse_review=dict(data.get("reuse_review", {})),
            board_width_mil=(
                float(data["board_width_mil"]) if data.get("board_width_mil") is not None else None
            ),
            board_height_mil=(
                float(data["board_height_mil"])
                if data.get("board_height_mil") is not None
                else None
            ),
        )
        expected_digest = data.get("plan_digest")
        if expected_digest and str(expected_digest) != plan.digest():
            raise ValueError(
                f"CBB 实例化计划摘要不匹配：声明 {expected_digest}，实际 {plan.digest()}"
            )
        return plan


@dataclass(frozen=True, slots=True)
class CbbHumanApprovalToken:
    """仅用于解读旧数据，不能凭此结构获得写权限。"""

    approval_id: str
    approver: str
    confirmation: str
    plan_digest: str
    issued_at_iso: str
    expires_at_iso: str

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CbbHumanApprovalToken:
        return cls(
            approval_id=str(data["approval_id"]),
            approver=str(data["approver"]),
            confirmation=str(data["confirmation"]),
            plan_digest=str(data["plan_digest"]),
            issued_at_iso=str(data["issued_at_iso"]),
            expires_at_iso=str(data["expires_at_iso"]),
        )


class CbbExecutionBackend(Protocol):
    def create_receiver_project(
        self,
        *,
        friendly_name: str,
        description: str = "",
        template_epro2: Path | None = None,
        board_width_mil: float | None = None,
        board_height_mil: float | None = None,
        page_names: tuple[str, ...] = ("P1",),
    ) -> ReceiverProjectRef: ...

    def place_instances_and_sync_pcb(
        self, *, receiver: ReceiverProjectRef, instances: list[dict[str, Any]]
    ) -> tuple[tuple[PlacedCbbInstanceReceipt, ...], ReceiverBoardSnapshot]: ...

    def restore_pcb_poses_and_save(
        self,
        *,
        receiver: ReceiverProjectRef,
        moves: list[dict[str, Any]],
        silk_moves: list[dict[str, Any]] | None = None,
    ) -> int: ...

    def reopen_and_verify_snapshot(
        self, *, receiver: ReceiverProjectRef, include_archive: bool = True
    ) -> ReceiverBoardSnapshot: ...


def _is_auto_net(net: str) -> bool:
    return re.fullmatch(r"\$[0-9]+N[0-9]+", net) is not None


def _valid_pin_map(pins: dict[str, str]) -> bool:
    """仅明确的空字符串表示未连接，拒绝缺失或未知的端点证据。"""
    return bool(pins) and all(
        isinstance(pin, str) and pin.strip() and isinstance(net, str) and net == net.strip()
        for pin, net in pins.items()
    )


def _norm_angle(deg: float) -> float:
    r = ((float(deg) % 360.0) + 360.0) % 360.0
    return 0.0 if abs(r - 360.0) < 1e-6 else round(r, 4)


def _angle_diff(a: float, b: float) -> float:
    d = abs(_norm_angle(a) - _norm_angle(b))
    return min(d, 360.0 - d)


def _strip_des_suffix(des: str) -> str:
    """去除嘉立创多实例自动追加的 `_1` / `_2` 后缀，辅助同类无源件消歧。"""
    return re.sub(r"_\d+$", "", des.strip())


def match_live_components_to_expected(
    plan: CbbInstantiationPlan,
    live_components: tuple[LivePcbComponentState, ...],
    added_uids_by_instance: Mapping[str, Collection[str]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """将宿主主 PCB 上新生成的器件确定性地匹配回各实例的预期成员。

    匹配依据（禁止硬编码猜位号序号）：
    1. 显式命名引脚网表逐脚精确一致（权重最高，彻底区分双实例的不同信号域）；
    2. 匿名内部私有网引脚的同构存在性（有网对有网、空脚对空脚）；
    3. 器件名称/型号（MPN）匹配与原位号前缀相似度（仅用于同网同封装并联电容间消歧）。
    """
    protected = {c.unique_id for c in plan.preexisting_components}
    eligible = [c for c in live_components if c.unique_id not in protected]
    if added_uids_by_instance is not None:
        _validate_uid_groups(plan, eligible, added_uids_by_instance)
    expected_rows: list[dict[str, Any]] = []
    for inst in plan.instances:
        for member in inst.members:
            raw_pins = member.get("expected_pin_nets")
            exp_pins = raw_pins if isinstance(raw_pins, dict) else {}
            valid_pins = _valid_pin_map(exp_pins)
            expected_rows.append(
                {
                    "instance_id": inst.instance_id,
                    "cbb_name": inst.cbb_name,
                    "source_designator": str(member["source_designator"]),
                    "historical_unique_id": str(member.get("historical_unique_id") or ""),
                    "mpn": str(member.get("mpn") or ""),
                    "value": str(member.get("value") or ""),
                    "target_x_mil": round(inst.pcb_anchor_x_mil + float(member["dx_mil"]), 4),
                    "target_y_mil": round(inst.pcb_anchor_y_mil + float(member["dy_mil"]), 4),
                    "target_angle_deg": _norm_angle(float(member["angle_deg"])),
                    "target_layer_id": int(member["layer_id"]),
                    "expected_pin_nets": exp_pins if valid_pins else {},
                    "source_unique_id": str(member.get("source_unique_id") or ""),
                }
            )

    def _pair_score(exp: dict[str, Any], live: LivePcbComponentState) -> tuple[int, int, int, int]:
        exp_pins: dict[str, str] = exp["expected_pin_nets"]
        live_pins = live.pin_nets
        # 1. 显式命名网络逐脚匹配与冲突数
        named_expected = {k: v for k, v in exp_pins.items() if v and not _is_auto_net(v)}
        named_hits = 0
        named_conflicts = 0
        for pnum, enet in named_expected.items():
            lnet = live_pins.get(pnum, "")
            if lnet == enet:
                named_hits += 1
            else:
                named_conflicts += 1
        # 2. 匿名内部网（$...）引脚是否也连着非空网络（且不与已命名网冲突）
        auto_expected = {k: v for k, v in exp_pins.items() if _is_auto_net(v)}
        auto_hits = sum(1 for pnum in auto_expected if bool(live_pins.get(pnum, "")))
        # 3. 引脚总数一致度
        pin_count_match = 1 if len(live_pins) == len(exp_pins) else 0
        # 4. 型号/原位号前缀辅助消歧（仅在网络完全等价的并联电容之间生效）
        mpn_match = 1 if exp["mpn"] and exp["mpn"].upper() in live.name.upper() else 0
        src_des = exp["source_designator"]
        des_exact = (
            2
            if live.designator == src_des
            else (1 if _strip_des_suffix(live.designator) == src_des else 0)
        )
        return (
            -named_conflicts,
            named_hits * 10 + auto_hits * 3 + pin_count_match * 4,
            mpn_match * 4 + des_exact,
            -abs(len(live_pins) - len(exp_pins)),
        )

    # 先按「拥有独立显式信号网最多」的预期成员排序，保证主芯片/连接器最先锁定
    indexed_exp = list(enumerate(expected_rows))
    indexed_exp.sort(
        key=lambda kv: (
            -sum(1 for v in kv[1]["expected_pin_nets"].values() if v and not _is_auto_net(v)),
            -len(kv[1]["expected_pin_nets"]),
            kv[0],
        )
    )

    used_live_uids: set[str] = set()
    matched_pairs: list[dict[str, Any]] = []
    unmatched_expected: list[dict[str, Any]] = []

    for _, exp in indexed_exp:
        candidates = [
            lc
            for lc in eligible
            if lc.unique_id not in used_live_uids
            and (
                added_uids_by_instance is None
                or lc.unique_id in added_uids_by_instance[exp["instance_id"]]
            )
        ]
        if not candidates:
            unmatched_expected.append(exp)
            continue
        best_live = max(candidates, key=lambda lc: (_pair_score(exp, lc), lc.unique_id))
        score = _pair_score(exp, best_live)
        # 若显式命名网完全冲突（例如全不匹配），标记为未匹配防止错误乱配
        named_total = sum(1 for v in exp["expected_pin_nets"].values() if v and not _is_auto_net(v))
        if named_total > 0 and (-score[0]) == named_total:
            unmatched_expected.append(exp)
            continue
        used_live_uids.add(best_live.unique_id)
        matched_pairs.append(
            {
                **exp,
                "live_unique_id": best_live.unique_id,
                "live_primitive_id": best_live.primitive_id,
                "live_designator": best_live.designator,
                "live_name": best_live.name,
                "before_x_mil": best_live.x_mil,
                "before_y_mil": best_live.y_mil,
                "before_angle_deg": best_live.angle_deg,
                "before_layer_id": best_live.layer_id,
                "live_pin_nets": best_live.pin_nets,
            }
        )

    return matched_pairs, unmatched_expected


def _validate_uid_groups(
    plan: CbbInstantiationPlan,
    eligible: list[LivePcbComponentState],
    groups: Mapping[str, Collection[str]],
) -> None:
    counts = {i.instance_id: len(i.members) for i in plan.instances}
    if len(counts) != len(plan.instances) or groups.keys() != counts.keys():
        raise ValueError("实例 UID 差集缺失或多余")
    seen: set[str] = set()
    for key, uids in groups.items():
        if (
            isinstance(uids, str)
            or len(uids) != counts[key]
            or any(not isinstance(u, str) or not u or u != u.strip() for u in uids)
            or len(set(uids)) != len(uids)
            or seen.intersection(uids)
        ):
            raise ValueError(f"实例 {key} 的 UID 差集存在空值、重复、串位或数量不符")
        seen.update(uids)
    if len(eligible) != len(seen) or seen != {c.unique_id for c in eligible}:
        raise ValueError("实例 UID 差集与主板新增器件不一致")


def _host_diffs(
    baseline: tuple[LivePcbComponentState, ...], current: tuple[LivePcbComponentState, ...]
) -> list[dict[str, Any]]:
    by_uid = {c.unique_id: c for c in current}
    issues: list[dict[str, Any]] = []
    if len(by_uid) != len(current) or len({c.unique_id for c in baseline}) != len(baseline):
        issues.append({"issue": "主板存在重复 UID"})
    for c in baseline:
        actual = by_uid.get(c.unique_id)
        if not actual or not c.unique_id or not _valid_pin_map(c.pin_nets):
            issues.append(
                {
                    "uid": c.unique_id,
                    "issue": "宿主器件缺失或基线不完整",
                    "diagnostic": dict(
                        stage="宿主保护",
                        component=c.designator,
                        field="unique_id" if not actual or not c.unique_id else "pin_nets",
                        expected=c.unique_id if not actual else "完整的基线身份和引脚证据",
                        actual=None if not actual else c.pin_nets if c.unique_id else c.unique_id,
                    ),
                }
            )
            continue
        fields = [
            key
            for key in ("primitive_id", "designator", "layer_id", "locked", "pin_nets")
            if getattr(c, key) != getattr(actual, key)
        ]
        if not math.isclose(c.x_mil, actual.x_mil, rel_tol=0.0, abs_tol=1e-9):
            fields.append("x_mil")
        if not math.isclose(c.y_mil, actual.y_mil, rel_tol=0.0, abs_tol=1e-9):
            fields.append("y_mil")
        if abs(((actual.angle_deg - c.angle_deg) % 360.0 + 180.0) % 360.0 - 180.0) > 1e-9:
            fields.append("angle_deg")
        if fields:
            issues.append(
                {
                    "uid": c.unique_id,
                    "fields": fields,
                    "diagnostic": dict(
                        stage="宿主保护",
                        component=c.designator,
                        field=fields[0],
                        expected=getattr(c, fields[0]),
                        actual=getattr(actual, fields[0]),
                    ),
                }
            )
    return issues


def verify_reopened_cbb_snapshot(
    plan: CbbInstantiationPlan,
    reopened: ReceiverBoardSnapshot,
    *,
    pos_tol_mil: float = 0.5,
    angle_tol_deg: float = 0.5,
    added_uids_by_instance: Mapping[str, Collection[str]] | None = None,
    preexisting_components: tuple[LivePcbComponentState, ...] | None = None,
    sync_components: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """在全新独立会话重开后，对宿主主 PCB 执行全量器件、全引脚网表、内部网同构、多实例隔离与位姿核验。"""
    baseline = (
        plan.preexisting_components or preexisting_components or reopened.preexisting_components
    )
    host_issues = _host_diffs(baseline, reopened.components) if baseline else []
    for evidence in (preexisting_components, reopened.preexisting_components):
        if evidence and (len(evidence) != len(baseline) or _host_diffs(baseline, evidence)):
            host_issues.append({"issue": "既有宿主基线冲突"})
    expected_total_components = len(baseline) + sum(len(inst.members) for inst in plan.instances)
    actual_total_components = len(reopened.components)
    groups = added_uids_by_instance
    if groups is None:
        groups = reopened.added_uids_by_instance
    uid_mapping_issues: list[dict[str, Any]] = []
    if plan.standalone and groups is None:
        uid_mapping_issues.append({"issue": "脱源实例缺少放置时的 UID 差集"})
    if (
        groups is not None
        and reopened.added_uids_by_instance is not None
        and (
            {k: set(v) for k, v in groups.items()}
            != {k: set(v) for k, v in reopened.added_uids_by_instance.items()}
        )
    ):
        uid_mapping_issues.append({"issue": "重开 UID 差集与放置回执冲突"})
    protected = {c.unique_id for c in baseline}
    try:
        matched, unmatched = match_live_components_to_expected(
            plan, tuple(c for c in reopened.components if c.unique_id not in protected), groups
        )
    except ValueError as exc:
        uid_mapping_issues.append({"issue": str(exc)})
        matched, unmatched = [], []

    pose_hits = 0
    pose_misses: list[dict[str, Any]] = []
    named_pin_checked = 0
    named_pin_hits = 0
    pin_evidence_issues: list[dict[str, Any]] = []
    named_pin_diffs: list[dict[str, Any]] = []
    unconnected_pin_checked = 0
    unconnected_pin_hits = 0
    unexpected_pin_connections: list[dict[str, Any]] = []
    uid_pairs: list[dict[str, Any]] = []
    historical_uid_to_reopened: dict[tuple[str, str], str] = {}
    reopened_uid_to_historical: dict[str, str] = {}
    expected_member_count = sum(len(inst.members) for inst in plan.instances)
    members_with_historical_uid = sum(
        1
        for inst in plan.instances
        for member in inst.members
        if str(member.get("historical_unique_id") or "").strip()
    )
    if expected_member_count == 0 or members_with_historical_uid == 0:
        uid_mapping_status = "UNAVAILABLE_LEGACY"
    elif members_with_historical_uid == expected_member_count:
        uid_mapping_status = "COMPLETE"
    else:
        uid_mapping_status = "PARTIAL"

    # 按实例收集内部匿名私有网的实际映射，验证拓扑同构且跨实例零串扰
    # instance_id -> expected_auto_net -> set(actual_net_names)
    auto_net_mapping: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    # instance_id -> set(actual non-shared nets) 用于验证跨实例隔离
    instance_non_shared_actual_nets: dict[str, set[str]] = defaultdict(set)
    instance_actual_nets: dict[str, set[str]] = defaultdict(set)
    shared_by_instance = {inst.instance_id: set(inst.shared_power_nets) for inst in plan.instances}

    if len(shared_by_instance) != len(plan.instances) or any(
        not inst.instance_id.strip() or not inst.members for inst in plan.instances
    ):
        uid_mapping_issues.append({"issue": "实例标识为空、重复或缺少成员"})

    legacy_source_keys: set[tuple[str, str]] = set()
    component_details: list[dict[str, Any]] = []
    for row in matched:
        inst_id = str(row["instance_id"])
        historical_uid = str(row.get("historical_unique_id") or "")
        reopened_uid = str(row["live_unique_id"] or "")
        if not reopened_uid or reopened_uid != reopened_uid.strip():
            uid_mapping_issues.append(
                {"instance_id": inst_id, "issue": "重开 UID 为空或首尾含空白"}
            )
        if historical_uid != historical_uid.strip():
            uid_mapping_issues.append({"instance_id": inst_id, "issue": "历史 UID 首尾含空白"})
        if uid_mapping_status == "UNAVAILABLE_LEGACY":
            # 旧版原生提取计划只有实例内源标识，须独立核验，不能充当历史 UID。
            source_key = (inst_id, str(row["source_unique_id"]).strip())
            if not source_key[1] or source_key in legacy_source_keys:
                uid_mapping_issues.append({"instance_id": inst_id, "issue": "源标识为空或重复"})
            legacy_source_keys.add(source_key)
        if historical_uid:
            uid_key = (inst_id, historical_uid)
            if uid_key in historical_uid_to_reopened:
                uid_mapping_issues.append(
                    {
                        "instance_id": inst_id,
                        "source_designator": row["source_designator"],
                        "historical_unique_id": historical_uid,
                        "issue": "同一实例内历史 UID 被多个成员复用，无法形成唯一映射",
                    }
                )
            else:
                historical_uid_to_reopened[uid_key] = reopened_uid
                uid_pairs.append(
                    {
                        "instance_id": inst_id,
                        "source_designator": row["source_designator"],
                        "live_designator": row["live_designator"],
                        "historical_unique_id": historical_uid,
                        "reopened_unique_id": reopened_uid,
                    }
                )
        if reopened_uid in reopened_uid_to_historical:
            uid_mapping_issues.append(
                {
                    "instance_id": inst_id,
                    "source_designator": row["source_designator"],
                    "reopened_unique_id": reopened_uid,
                    "issue": "重开 UID 被多个成员复用",
                }
            )
        else:
            reopened_uid_to_historical[reopened_uid] = historical_uid
        if sync_components is not None:
            if not plan.sync_only:
                raise ValueError("完整布局不能用同步位姿代替目标")
            prior = sync_components[reopened_uid]
            for field_name in ("x_mil", "y_mil", "angle_deg", "layer_id"):
                row["target_" + field_name] = prior[field_name]
            pos_tol_mil = angle_tol_deg = 1e-9
        dx = abs(float(row["before_x_mil"]) - float(row["target_x_mil"]))
        dy = abs(float(row["before_y_mil"]) - float(row["target_y_mil"]))
        da = _angle_diff(float(row["before_angle_deg"]), float(row["target_angle_deg"]))
        layer_ok = int(row["before_layer_id"]) == int(row["target_layer_id"])
        pose_ok = dx <= pos_tol_mil and dy <= pos_tol_mil and da <= angle_tol_deg and layer_ok
        if pose_ok:
            pose_hits += 1
        else:
            pose_misses.append(
                {
                    "instance_id": inst_id,
                    "source_designator": row["source_designator"],
                    "live_designator": row["live_designator"],
                    "expected": [
                        row["target_x_mil"],
                        row["target_y_mil"],
                        row["target_angle_deg"],
                        row["target_layer_id"],
                    ],
                    "actual": [
                        row["before_x_mil"],
                        row["before_y_mil"],
                        row["before_angle_deg"],
                        row["before_layer_id"],
                    ],
                }
            )

        exp_pins: dict[str, str] = row["expected_pin_nets"]
        live_pins: dict[str, str] = row["live_pin_nets"]
        valid_live = _valid_pin_map(live_pins)
        if not exp_pins or not valid_live or exp_pins.keys() != live_pins.keys():
            pin_evidence_issues.append(
                {
                    "instance_id": inst_id,
                    "source_designator": row["source_designator"],
                    "missing_pins": sorted(exp_pins.keys() - live_pins.keys()),
                    "extra_pins": sorted(map(str, live_pins.keys() - exp_pins.keys())),
                    "expected_valid": bool(exp_pins),
                    "live_valid": valid_live,
                }
            )
        for pnum, enet in sorted(exp_pins.items()):
            if pnum not in live_pins or not valid_live:
                continue
            anet = live_pins[pnum]
            if not enet:
                unconnected_pin_checked += 1
                if not anet:
                    unconnected_pin_hits += 1
                else:
                    unexpected_pin_connections.append(
                        {
                            "instance_id": inst_id,
                            "source_designator": row["source_designator"],
                            "live_designator": row["live_designator"],
                            "pin": pnum,
                            "expected_net": "",
                            "actual_net": anet,
                        }
                    )
                continue
            if _is_auto_net(enet):
                auto_net_mapping[inst_id][enet].add(anet)
            else:
                named_pin_checked += 1
                if anet == enet:
                    named_pin_hits += 1
                else:
                    named_pin_diffs.append(
                        {
                            "instance_id": inst_id,
                            "source_designator": row["source_designator"],
                            "live_designator": row["live_designator"],
                            "pin": pnum,
                            "expected_net": enet,
                            "actual_net": anet,
                        }
                    )
        # 跨实例隔离覆盖该实例所有实际非共享网络，不仅限于预期连接引脚。
        for anet in live_pins.values():
            if isinstance(anet, str) and anet:
                instance_actual_nets[inst_id].add(anet)
                if _is_auto_net(anet) or anet not in shared_by_instance[inst_id]:
                    instance_non_shared_actual_nets[inst_id].add(anet)

        component_details.append(
            {
                "instance_id": inst_id,
                "source_designator": row["source_designator"],
                "historical_unique_id": historical_uid,
                "source_unique_id": row["source_unique_id"],
                "live_designator": row["live_designator"],
                "live_unique_id": row["live_unique_id"],
                "expected_pin_nets": dict(exp_pins),
                "reopened_pin_nets": dict(live_pins),
                "expected_pose": [
                    row["target_x_mil"],
                    row["target_y_mil"],
                    row["target_angle_deg"],
                    row["target_layer_id"],
                ],
                "reopened_pose": [
                    row["before_x_mil"],
                    row["before_y_mil"],
                    row["before_angle_deg"],
                    row["before_layer_id"],
                ],
                "pose_hit": pose_ok,
            }
        )

    # 校验每个实例内部匿名私有网拓扑同构：
    # 1) 每条原匿名网在实例内必须唯一映射到 1 条非空实测网（不能分裂成多条网或断开）；
    # 2) 同一实例内两条不同原匿名网不得短接到同一条实测网。
    auto_net_checked = 0
    auto_net_hits = 0
    auto_net_issues: list[dict[str, Any]] = []
    for inst_id, nmap in sorted(auto_net_mapping.items()):
        seen_actual_in_inst: dict[str, str] = {}
        for exp_auto, actual_set in sorted(nmap.items()):
            auto_net_checked += 1
            non_empty = {n for n in actual_set if n}
            if len(non_empty) == 1 and "" not in actual_set:
                actual_net = next(iter(non_empty))
                if not _is_auto_net(actual_net):
                    auto_net_issues.append(
                        {
                            "instance_id": inst_id,
                            "expected_auto_net": exp_auto,
                            "actual_nets": [actual_net],
                            "issue": "匿名私有网被改接到命名网",
                        }
                    )
                elif actual_net in seen_actual_in_inst:
                    auto_net_issues.append(
                        {
                            "instance_id": inst_id,
                            "expected_auto_net": exp_auto,
                            "issue": f"与同实例 {seen_actual_in_inst[actual_net]} 短接到同一实测网 {actual_net}",
                        }
                    )
                else:
                    seen_actual_in_inst[actual_net] = exp_auto
                    auto_net_hits += 1
            else:
                auto_net_issues.append(
                    {
                        "instance_id": inst_id,
                        "expected_auto_net": exp_auto,
                        "actual_nets": sorted(actual_set),
                        "issue": "内部私有网分裂或存在未连接引脚",
                    }
                )

    # 多实例隔离检查：不同实例之间的非共享网络集合必须完全不相交
    cross_instance_leaks: list[dict[str, Any]] = []
    host_nets = {v for c in baseline for v in c.pin_nets.values() if v}
    for inst in plan.instances:
        overlap = sorted(
            net
            for net in instance_actual_nets[inst.instance_id] & host_nets
            if _is_auto_net(net) or net in inst.private_nets or net not in plan.host_connections
        )
        if overlap:
            cross_instance_leaks.append(
                {"instance_a": inst.instance_id, "host": True, "leaked_nets": overlap}
            )
    inst_ids = [inst.instance_id for inst in plan.instances]
    for i in range(len(inst_ids)):
        for j in range(i + 1, len(inst_ids)):
            a_id, b_id = inst_ids[i], inst_ids[j]
            overlap = sorted(
                net
                for net in instance_actual_nets[a_id] & instance_actual_nets[b_id]
                if _is_auto_net(net)
                or net not in shared_by_instance[a_id]
                or net not in shared_by_instance[b_id]
            )
            if overlap:
                cross_instance_leaks.append(
                    {"instance_a": a_id, "instance_b": b_id, "leaked_nets": overlap}
                )

    uid_mapping_incomplete = uid_mapping_status == "PARTIAL" or (
        plan.standalone and uid_mapping_status != "COMPLETE"
    )
    if host_issues:
        verdict = "FAILED_HOST_DRIFT"
    elif (
        not expected_member_count
        or actual_total_components != expected_total_components
        or unmatched
    ):
        verdict = "FAILED_COMPONENT_MISMATCH"
    elif uid_mapping_incomplete or uid_mapping_issues:
        verdict = "FAILED_UID_MAPPING"
    elif pin_evidence_issues or named_pin_diffs or auto_net_issues or unexpected_pin_connections:
        verdict = "FAILED_PIN_NET_MISMATCH"
    elif cross_instance_leaks:
        verdict = "FAILED_CROSS_INSTANCE_LEAK"
    elif pose_misses:
        verdict = "FAILED_POSE_MISMATCH"
    else:
        verdict = DONE

    return {
        "verdict": verdict,
        "preexisting_component_count": len(baseline),
        "host_issues": host_issues,
        "added_uids_by_instance": {k: sorted(v) for k, v in (groups or {}).items()},
        "expected_component_count": expected_total_components,
        "reopened_component_count": actual_total_components,
        "unmatched_expected_count": len(unmatched),
        "pose_hits": pose_hits,
        "pose_misses": pose_misses,
        "named_pin_checked": named_pin_checked,
        "named_pin_hits": named_pin_hits,
        "named_pin_diffs": named_pin_diffs,
        "pin_evidence_issues": pin_evidence_issues,
        "unconnected_pin_checked": unconnected_pin_checked,
        "unconnected_pin_hits": unconnected_pin_hits,
        "unexpected_pin_connections": unexpected_pin_connections,
        "auto_private_net_checked": auto_net_checked,
        "auto_private_net_hits": auto_net_hits,
        "auto_private_net_issues": auto_net_issues,
        "auto_private_net_mapping": {
            inst_id: {
                expected_net: sorted(actual_nets)
                for expected_net, actual_nets in sorted(nmap.items())
            }
            for inst_id, nmap in sorted(auto_net_mapping.items())
        },
        "instance_actual_nets": {
            inst_id: sorted(nets) for inst_id, nets in sorted(instance_actual_nets.items())
        },
        "instance_non_shared_actual_nets": {
            inst_id: sorted(nets)
            for inst_id, nets in sorted(instance_non_shared_actual_nets.items())
        },
        "shared_nets_by_instance": {
            inst_id: sorted(nets) for inst_id, nets in sorted(shared_by_instance.items())
        },
        "cross_instance_leaks": cross_instance_leaks,
        "uid_mapping_status": uid_mapping_status,
        "expected_member_count": expected_member_count,
        "members_with_historical_uid": members_with_historical_uid,
        "uid_pairs": uid_pairs,
        "uid_mapping_issues": uid_mapping_issues,
        "drc_reopened": reopened.drc_summary,
        "component_details": component_details,
    }


def execute_verified_cbb_instantiation(
    backend: CbbExecutionBackend,
    *,
    plan: CbbInstantiationPlan,
    approval: bytes | CbbHumanApprovalToken,
    evidence_dir: Path,
    now: datetime | None = None,
) -> dict[str, Any]:
    """受控执行原生 CBB 新工程实例化、PCB 相对布局恢复与全新独立会话重开全量验收。"""
    if now is not None:
        raise ValueError("禁止指定执行时间")
    return _execute_cbb(lambda: backend, plan, approval, evidence_dir)


def _execute_cbb(
    backend_factory: Callable[[], CbbExecutionBackend],
    plan: CbbInstantiationPlan,
    approval: bytes | CbbHumanApprovalToken,
    evidence_dir: Path,
) -> dict[str, Any]:
    """验签并原子占用审批后才允许探测真实客户端。"""
    evidence_dir = evidence_folder(evidence_dir)
    with execution("cbb", plan, approval) as run:
        return _cbb(backend_factory(), run, evidence_dir)


execute_cbb_instantiation = execute_verified_cbb_instantiation


def _standalone_plan(path: Path, stage: str = "full") -> CbbInstantiationPlan:
    from .stage1_authority import _parse
    from .stage1_ledger import ROOT

    if Path.cwd().resolve() != ROOT:
        raise ValueError("仅允许当前工作树执行")
    data = _parse(path.read_text(encoding="utf-8-sig").encode())
    plan = CbbInstantiationPlan.from_dict(data)
    if plan.standalone is not True or data.get("plan_digest") != plan.digest():
        raise ValueError("需提供完整且摘要一致的脱源实例化计划")
    if stage not in ("full", "sync") or plan.sync_only is not False:
        raise ValueError("须从原始独立计划显式选择完整执行或仅同步")
    return replace(plan, sync_only=True) if stage == "sync" else plan


def prepare_standalone_cbb(
    plan_file: Path,
    manifest_file: Path,
    account_uuid: str | None = None,
    *,
    approval_mode: str | None = None,
    stage: str = "full",
) -> dict[str, Any]:
    """V2 命令默认真人签发。保留旧版 Python 调用方的独立证书预检。"""
    from .cbb_scope import cbb_baseline, cbb_expected, verify_lab_sources
    from .stage1_authority import _canonical
    from .stage1_execution import manifest, prepare_cbb_human_approval, prepare_cbb_lab_approval
    from .stage1_ledger import ROOT, digest

    path = manifest_file.absolute()
    if (
        not path.is_relative_to(ROOT / ".work" / "evidence")
        or path.suffix.lower() != ".json"
        or path.resolve() != path
        or path.exists()
    ):
        raise ValueError("待签清单须为当前工作树 .work/evidence 下未占用的 JSON 文件")
    plan = _standalone_plan(plan_file, stage)
    if plan.local_path and account_uuid is not None:
        raise ValueError("本地接收的账号只能由执行器实读")
    if approval_mode == "lab":
        pending = prepare_cbb_lab_approval(plan)
    elif approval_mode == "human" or (approval_mode is None and account_uuid is None):
        pending = prepare_cbb_human_approval(plan, account_uuid)
    elif approval_mode is None:
        # 已有在线证书审批调用只传目标账号，不接触本机签发通道。
        verify_lab_sources(plan, signing=True)
        expected = cbb_expected(plan)
        if not account_uuid:
            raise ValueError("在线人工审批清单缺少待核对的目标账号 account_uuid")
        pending = manifest(
            "cbb",
            plan,
            baseline=cbb_baseline(plan, environment={"account_uuid": account_uuid}),
            before=None,
            after=expected,
        )
    else:
        raise ValueError("审批模式仅允许 human 或 lab")
    path.parent.mkdir(parents=True, exist_ok=True)
    archive_file(path, _canonical(pending))
    return dict(
        status="AWAITING_APPROVAL",
        plan_digest=plan.digest(),
        manifest_file=str(path),
        manifest_digest=digest(pending),
        domain=pending["domain"],
        **(
            {"stage": stage, "source_plan_digest": pending["source_plan_digest"]}
            if plan.sync_only
            else {}
        ),
    )


def apply_standalone_cbb(
    plan_file: Path, approval_file: Path, evidence_dir: Path, *, stage: str = "full"
) -> dict[str, Any]:
    """只接受独立签署的原始审批包，不从调用者参数生成审批、身份或时间。"""
    from .stage1_ledger import ROOT

    plan = _standalone_plan(plan_file, stage)
    approval = read_approval_file(approval_file)
    return _execute_cbb(lambda: LiveCbbBackend(detect(), ROOT), plan, approval, evidence_dir)


def _silk_targets(
    path: Path, receiver: ReceiverProjectRef, matched: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    board = extract_generic_board_from_epro2(
        path, project_uuid=receiver.project_uuid, target_pcb_uuid=receiver.pcb_doc_uuid
    )
    targets = {r["live_unique_id"]: r for r in matched}
    poses = {}
    original = {}
    for part in board["components"]:
        des, silk = part["des"], part["silkscreen"]
        target = targets.pop(part["uid"], None)
        if des in poses or not part["fp_verified"]:
            raise ValueError("丝印位号冲突或封装缺证")
        if target:
            if part["pid"] != target["live_primitive_id"] or des != target["live_designator"]:
                raise ValueError("丝印宿主身份不一致")
            poses[des] = (
                target["target_x_mil"],
                target["target_y_mil"],
                target["target_angle_deg"],
            )
            part["layer"] = target["target_layer_id"]
            if silk and silk["visible"]:
                original[des] = silk
                if part["layer"] != target["before_layer_id"]:
                    silk["layer"] = 3 if part["layer"] == 1 else 4
        else:
            poses[des] = (part["x"], part["y"], part["ang"])
            # 宿主位号作为只读障碍，禁止整理器生成其移动指令。
            if silk and silk["visible"]:
                board["board_strings"].append(silk)
            part["silkscreen"] = None
        if part["layer"] == 2:
            _orient_bottom(part)
    if targets:
        raise ValueError("同步归档缺失新增器件")
    moves: list[dict[str, Any]] = organize_silkscreen(board, poses)["silk_moves"]
    for m in moves:
        before = original[m["designator"]]
        m.update(
            before_x_mil=before["x"],
            before_y_mil=before["y"],
            before_angle_deg=before["angle"],
            target_layer_id=before["layer"],
        )
    return moves


def _check_silk(board: dict[str, Any], moves: list[dict[str, Any]]) -> list[str]:
    by_pid = {p["pid"]: p for p in board["components"]}
    issues = []
    for m in moves:
        part = by_pid.get(m["parent_pid"], {})
        silk = part.get("silkscreen")
        if (
            not silk
            or not silk["visible"]
            or silk["attr_id"] != m["attr_id"]
            or part["des"] != m["designator"]
            or silk["layer"] != m["target_layer_id"]
            or not math.isclose(silk["x"], m["target_x_mil"], rel_tol=0, abs_tol=0.01)
            or not math.isclose(silk["y"], m["target_y_mil"], rel_tol=0, abs_tol=0.01)
            or not _angle_diff(silk["angle"], m["target_angle_deg"]) <= 0.01
        ):
            issues.append(m["designator"])
    return issues


def _cbb(backend: CbbExecutionBackend, run: Run, evidence_dir: Path) -> dict[str, Any]:
    ts = datetime.now(UTC)
    plan: CbbInstantiationPlan = run.plan
    # 执行前先核验所有本地 .epro2 归档 SHA-256 与计划完全一致（防篡改）
    for inst in plan.instances:
        arc_path = Path(inst.archive_path)
        if not arc_path.is_file():
            raise FileNotFoundError(f"CBB 归档不存在：{arc_path}")
        actual_sha = hashlib.sha256(arc_path.read_bytes()).hexdigest()
        if actual_sha != inst.archive_sha256:
            raise ValueError(
                f"实例 {inst.instance_id} 归档哈希被篡改：{actual_sha} != {inst.archive_sha256}"
            )

    evidence_dir.mkdir(parents=True, exist_ok=True)

    template = Path(plan.host_archive_path or plan.instances[0].archive_path)
    if plan.preexisting_components and (
        not plan.host_archive_path
        or hashlib.sha256(template.read_bytes()).hexdigest() != plan.host_archive_sha256
    ):
        raise ValueError("宿主基线归档缺失或变更")
    # 1. 创建全新独立接收工程（原工程零触碰）
    with run.write(backend, "create_receiver_project"):
        options: dict[str, Any] = {}
        if plan.board_width_mil is not None and plan.board_height_mil is not None:
            options.update(
                board_width_mil=plan.board_width_mil, board_height_mil=plan.board_height_mil
            )
        if plan.schematic_pages != ("P1",):
            options["page_names"] = plan.schematic_pages
        receiver = backend.create_receiver_project(
            friendly_name=plan.receiver_friendly_name,
            description=plan.description,
            template_epro2=template,
            **options,
        )
    if (
        (plan.standalone or plan.schematic_pages != ("P1",))
        and not plan.preexisting_components
        and (set(receiver.page_names) != set(plan.schematic_pages))
    ):
        raise ValueError("接收工程图页与计划不符")
    run.bind(receiver)
    host_evidence = None
    if plan.preexisting_components:
        from .host_increment import capture_host

        initial = getattr(backend, "host_snapshot", None)
        if initial is None:
            raise ValueError("增量接收缺少宿主放置前读回能力")
        prior = initial(receiver=receiver)
        issues = _host_diffs(plan.preexisting_components, prior.components)
        if issues and issues[0].get("diagnostic"):
            raise Mismatch(issues[0]["diagnostic"])
        if prior.receiver != receiver or issues:
            raise ValueError("宿主放置前副本范围或位姿与基线不符")
        host_evidence = capture_host(run.manifest, prior, evidence_dir)
        run.host_tickets = host_evidence["imported"].get("first_tickets")
    # 2. 原生放置全部 CBB 实例并同步到宿主主 PCB
    place_specs = [
        {
            "instance_id": inst.instance_id,
            "cbb_name": inst.cbb_name,
            "archive_path": inst.archive_path,
            "schematic_x_10mil": inst.schematic_x_10mil,
            "schematic_y_10mil": inst.schematic_y_10mil,
            "page_name": receiver.page_name if plan.preexisting_components else inst.page_name,
            "schematic_frame_box": inst.schematic_frame_box,
            "schematic_title": inst.schematic_title,
            "schematic_summary": inst.schematic_summary,
        }
        for inst in plan.instances
    ]
    with run.write(backend, "place_instances_and_sync_pcb"):
        placed_receipts, after_sync_snap = backend.place_instances_and_sync_pcb(
            receiver=receiver,
            instances=place_specs,
        )

    if after_sync_snap.receiver != receiver:
        raise ValueError("同步快照不属于指定接收工程，禁止恢复位姿")
    sync_arc_path = evidence_dir / "after_sync_receiver.epro2"
    if after_sync_snap.archive_bytes:
        archive_file(sync_arc_path, after_sync_snap.archive_bytes)
        # 重开时编辑器会重建画布，保留恢复前真正用于门禁的同步内存读数。
        archive_file(
            evidence_dir / "after_sync_components.json",
            json.dumps(
                dict(
                    archive_sha256=hashlib.sha256(after_sync_snap.archive_bytes).hexdigest(),
                    components=[asdict(c) for c in after_sync_snap.components],
                ),
                ensure_ascii=False,
                sort_keys=True,
                allow_nan=False,
            ).encode("utf-8"),
        )

    # 3. 确定性匹配并恢复各实例的 PCB 相对坐标/角度/板面，未获批的丝印不作自动调整
    groups = after_sync_snap.added_uids_by_instance
    if any(r.added_uids for r in placed_receipts):
        recorded = {r.instance_id: r.added_uids for r in placed_receipts}
        if groups is not None and {k: set(v) for k, v in recorded.items()} != {
            k: set(v) for k, v in groups.items()
        }:
            raise ValueError("同步与放置 UID 差集冲突")
        groups = recorded
        after_sync_snap = replace(after_sync_snap, added_uids_by_instance=groups)
    baseline = plan.preexisting_components
    if plan.standalone and groups is None:
        raise ValueError("放置差集缺失，不得恢复位姿")
    for label, observed in (
        ("同步前宿主基线", after_sync_snap.preexisting_components),
        ("同步后宿主保护", after_sync_snap.components),
    ):
        if drift := _host_diffs(baseline, observed):
            if detail := drift[0].get("diagnostic"):
                raise Mismatch(dict(detail, stage=label))
            raise ValueError(f"{label}发生漂移，{drift[0]['issue']}")
    if len(baseline) != len(after_sync_snap.preexisting_components):
        raise Mismatch(
            dict(
                stage="同步前宿主基线",
                component="主板",
                field="component_count",
                expected=len(baseline),
                actual=len(after_sync_snap.preexisting_components),
            )
        )
    matched, unmatched = match_live_components_to_expected(plan, after_sync_snap.components, groups)
    if plan.standalone:
        run.bind_cbb_members(matched)
    sync = run.observe(after_sync_snap, final=False)
    mapped = {(r["instance"], r["source_uid"]): r["unique_id"] for r in sync["uid_mapping"]}
    if (
        unmatched
        or not matched
        or len(matched) + len(baseline) != len(after_sync_snap.components)
        or any(
            c.locked and c.unique_id not in {p.unique_id for p in baseline}
            for c in after_sync_snap.components
        )
        or (
            not plan.standalone
            and any(r["before_layer_id"] != r["target_layer_id"] for r in matched)
        )
        or any(
            mapped.get((r["instance_id"], r["historical_unique_id"] or r["source_unique_id"]))
            != r["live_unique_id"]
            for r in matched
        )
        or [(r.instance_id, r.cbb_name) for r in placed_receipts]
        != [(i.instance_id, i.cbb_name) for i in plan.instances]
        or any(r.primitive_count <= 0 for r in placed_receipts)
    ):
        raise ValueError("同步后实例或映射未通过，不得恢复位姿")
    if plan.sync_only:
        from .cbb_checkpoint import finish_sync

        return finish_sync(run, backend, after_sync_snap, host_evidence, evidence_dir)
    restore_moves = [
        {
            "primitive_id": row["live_primitive_id"],
            "designator": row["live_designator"],
            "target_x_mil": row["target_x_mil"],
            "target_y_mil": row["target_y_mil"],
            "target_angle_deg": row["target_angle_deg"],
            "target_layer_id": row["target_layer_id"],
        }
        for row in matched
    ]

    silk_moves: list[dict[str, Any]] = []
    if restore_moves and after_sync_snap.archive_bytes:
        if plan.arrange_silkscreen:
            silk_moves = _silk_targets(sync_arc_path, receiver, matched)
    with run.write(backend, "restore_pcb_poses_and_save"):
        restored_count = (
            backend.restore_pcb_poses_and_save(
                receiver=receiver, moves=restore_moves, silk_moves=silk_moves
            )
            if restore_moves
            else 0
        )

    if restored_count != len(restore_moves):
        raise ValueError("恢复位姿数量不符")
    # 4. 全新独立 CLI 会话重开接收工程并全量验收（含重开归档级 PCB 质量与丝印硬验收）
    reopened_snap = backend.reopen_and_verify_snapshot(receiver=receiver, include_archive=True)
    reopened_sha = ""
    reopened_arc_path: Path | None = None
    if reopened_snap.archive_bytes is not None:
        reopened_sha = hashlib.sha256(reopened_snap.archive_bytes).hexdigest()
        reopened_arc_path = evidence_dir / "reopened_receiver.epro2"
        archive_file(reopened_arc_path, reopened_snap.archive_bytes)

    verification = verify_reopened_cbb_snapshot(
        plan,
        reopened_snap,
        added_uids_by_instance=groups,
        pos_tol_mil=0.0001 if plan.standalone else 0.5,
        angle_tol_deg=0.0001 if plan.standalone else 0.5,
        preexisting_components=after_sync_snap.preexisting_components,
    )
    if reopened_snap.receiver != receiver:
        verification["receiver_mismatch"] = True
        verification["verdict"] = "FAILED_COMPONENT_MISMATCH"

    # 对真实重开 .epro2 归档执行客观 PCB 几何、丝印与完整原生 DRC 审计。
    # 必须区分真实本体/焊盘碰撞与完整封装包围框相交，不能把后者误判为器件重叠。
    pcb_quality_audit: dict[str, Any] | None = None
    quality_verdict = "FAILED_PCB_QUALITY_GATE"
    drc_class = "MISSING"
    if reopened_arc_path is not None and reopened_arc_path.is_file():
        try:
            reopened_board = extract_generic_board_from_epro2(
                reopened_arc_path,
                project_uuid=receiver.project_uuid,
                project_name=receiver.friendly_name,
                target_pcb_uuid=receiver.pcb_doc_uuid,
            )
            if plan.standalone:
                for part in reopened_board["components"]:
                    if part["layer"] == 2:
                        _orient_bottom(part)
            silk_issues = _check_silk(reopened_board, silk_moves) if silk_moves else []
            verification["silkscreen_issues"] = silk_issues
            ev_q = audit_physical_layout(
                reopened_board,
                enforce_parallel_decoupling=True,
            )
            silk_q = ev_q["silkscreen_audit"]
            drc_analysis = analyze_native_drc(
                reopened_snap.drc_details,
                board=reopened_board,
                routing_summary=dict(reopened_board.get("routing_summary") or {}),
                previous_summary=reopened_snap.drc_summary,
            )
            drc_class = str(drc_analysis.get("classification") or "MISSING")
            if host_evidence is not None:
                from .batch_local_executor import _check_drc_evidence
                from .host_increment import compare_host_drc

                verification["host_increment"] = host_evidence
                _check_drc_evidence(reopened_snap, drc_analysis)
                host_evidence["delta"] = compare_host_drc(
                    host_evidence, reopened_board, drc_analysis, plan.preexisting_components
                )
            pcb_quality_audit = {
                "oob_count": ev_q["oob_count"],
                "oob_components": ev_q["oob_components"],
                "body_geometry_verified": ev_q["body_geometry_verified"],
                "body_geometry_fallback_designators": ev_q["body_geometry_fallback_designators"],
                "body_overlap_count": ev_q["body_overlap_count"],
                "body_overlaps": ev_q["body_overlaps"],
                "pad_overlap_count": ev_q["pad_overlap_count"],
                "pad_overlaps": ev_q["pad_overlaps"],
                "pad_body_overlap_count": ev_q["pad_body_overlap_count"],
                "pad_body_overlaps": ev_q["pad_body_overlaps"],
                "same_side_overlap_count": ev_q["body_overlap_count"],
                "same_side_overlaps": ev_q["body_overlaps"],
                "envelope_overlap_count": ev_q["envelope_overlap_count"],
                "envelope_overlaps": ev_q["envelope_overlaps"],
                "global_min_physical_clearance_mil": ev_q["global_min_physical_clearance_mil"],
                "global_min_physical_clearance_pair": ev_q["global_min_physical_clearance_pair"],
                "global_min_clearance_mil": ev_q["global_min_physical_clearance_mil"],
                "parallel_decoupling_check": ev_q["parallel_decoupling_check"],
                "silkscreen_audit": {
                    "visible_count": silk_q["visible_count"],
                    "inverted_count": silk_q["inverted_count"],
                    "silk_overlap_count": silk_q["silk_overlap_count"],
                    "pad_overlap_count": silk_q["pad_overlap_count"],
                    "body_occluded_count": silk_q["body_occluded_count"],
                    "oob_count": silk_q["oob_count"],
                },
                "drc_analysis": drc_analysis,
                "quality_decision": "REJECT_REUSE",
                "production_reuse_allowed": False,
                "quality_restrictions": [
                    "仅表示组合机械/物理检查结论；不构成电气、热、EMC 或可制造性签核",
                    "资产质量等级不被本执行器提升",
                ]
                + ([UNROUTED_RESTRICTION] if drc_class == "UNROUTED_ONLY" else []),
            }
            verification["pcb_quality_audit"] = pcb_quality_audit
            verification["drc_details"] = reopened_snap.drc_details
            verification["drc_reopened"] = {
                **reopened_snap.drc_summary,
                "passed": drc_analysis.get("passed") is True,
                "classification": drc_class,
                "complete": bool(drc_analysis.get("complete")),
                "violation_count": len(drc_analysis.get("violations", [])),
                "net_count": drc_analysis.get("net_count", 0),
                "nets": drc_analysis.get("nets", []),
                "root_cause": drc_analysis.get("root_cause"),
                "expected_unrouted_no_connection": bool(
                    drc_analysis.get("expected_unrouted_no_connection")
                ),
            }
            if (
                cbb_physical_passed(pcb_quality_audit, silk_issues)
                and drc_analysis.get("complete") is True
            ):
                if drc_class == "PASSED" and drc_analysis.get("passed") is True:
                    quality_verdict = DONE
                elif plan.standalone is True and expected_unrouted(drc_analysis):
                    quality_verdict = LAYOUT_DONE
        except Exception as exc:
            verification["archive_issue"] = f"重开归档审计失败：{type(exc).__name__} {exc}"
            pcb_quality_audit = None
    else:
        verification["archive_issue"] = "缺少重开归档"

    # 保留位姿、网络、身份等具体失败原因。两种完成状态均须再核验独立重开端点。
    if verification["verdict"] == DONE:
        verification["verdict"] = quality_verdict
    run.verify(reopened_snap, verification)
    if verification["host_issues"] and verification["host_issues"][0].get("diagnostic"):
        verification["diagnostic"] = verification["host_issues"][0]["diagnostic"]
    elif misses := verification["pose_misses"]:
        miss = misses[0]
        for axis, expected, actual in zip(
            ("x_mil", "y_mil", "angle_deg", "layer_id"),
            miss["expected"],
            miss["actual"],
            strict=True,
        ):
            delta = _angle_diff(expected, actual) if axis == "angle_deg" else abs(expected - actual)
            if delta > (0.0001 if plan.standalone else 0.5):
                verification["diagnostic"] = dict(
                    stage="布局重开",
                    component=miss["live_designator"],
                    field=axis,
                    expected=expected,
                    actual=actual,
                )
                break
    quality_decision = "REJECT_REUSE"
    if pcb_quality_audit is not None and verification["verdict"] in VERIFIED:
        quality_decision = "EXPERIMENTAL_REUSE_ALLOWED"
        pcb_quality_audit["quality_decision"] = quality_decision

    receipt = {
        "schema": "m9_cbb_execution_receipt_v1",
        "executed_at": ts.isoformat(),
        "verdict": verification["verdict"],
        "quality_gate": {
            "decision": quality_decision,
            "production_reuse_allowed": False,
            "drc_classification": drc_class,
        },
        "plan_id": plan.plan_id,
        "label": plan.label,
        "plan_digest": plan.digest(),
        "receiver": asdict(receiver),
        "approval": run.evidence,
        "placed_instances": [
            {
                "instance_id": r.instance_id,
                "cbb_name": r.cbb_name,
                "placed_x_10mil": r.placed_x_10mil,
                "placed_y_10mil": r.placed_y_10mil,
                "group_id": r.group_id,
                "group_name": r.group_name,
                "module_name": r.module_name,
                "cbb_uuid": r.cbb_uuid,
                "landing_library_uuid": r.landing_library_uuid,
                "primitive_count": r.primitive_count,
                "added_uids": sorted((groups or {}).get(r.instance_id, ())),
            }
            for r in placed_receipts
        ],
        "sync_unmatched_count": len(unmatched),
        "restored_pose_count": restored_count,
        "restored_silkscreen_count": len(silk_moves),
        "silkscreen_moves": silk_moves,
        "reopened_archive_sha256": reopened_sha,
        "verification": verification,
    }
    run.finish(receipt, evidence_dir / "cbb_execution_receipt.json")
    return receipt


def build_offline_cbb_plan(
    *,
    source_epro2: Path,
    plan_id: str,
    label: str,
    receiver_friendly_name: str,
    component_designators: list[str],
    anchor_designator: str,
    instances_spec: list[dict[str, Any]],
    output_dir: Path,
    description: str = "AI Hardware Agent M9 原生 CBB 跨工程复用验证",
    library_root: Path | None = None,
    expected_ownership: OwnershipBinding | None = None,
) -> dict[str, Any]:
    """纯离线只读：从源 `.epro2` 为每个目标实例生成标准原生 CBB `.epro2` 归档与实例化计划。"""
    batch = OfflineCbbBatch(output_dir, library_root=library_root)
    plan_items: list[CbbInstancePlanItem] = []
    manifests: list[dict[str, Any]] = []

    for spec in instances_spec:
        inst_id = str(spec["instance_id"])
        cbb_name = str(spec["cbb_name"])
        if not cbb_name.strip() or Path(cbb_name).name != cbb_name:
            raise ValueError("CBB 名称必须为非空文件名，不得包含目录")
        net_renames = {str(k): str(v) for k, v in dict(spec.get("net_renames") or {}).items()}
        shared_nets = tuple(str(n) for n in (spec.get("shared_power_nets") or []))
        arc_path = output_dir / f"{cbb_name}.epro2"
        bundle = batch.prepare(
            source_epro2,
            expected_ownership=expected_ownership,
            archive_path=arc_path,
            cbb_name=cbb_name,
            component_designators=component_designators,
            anchor_designator=anchor_designator,
            net_renames=net_renames,
            description=description,
        )
        manifests.append(bundle.manifest)
        plan_items.append(
            CbbInstancePlanItem(
                instance_id=inst_id,
                cbb_name=cbb_name,
                archive_path=str(arc_path.resolve()),
                archive_sha256=bundle.archive_sha256,
                schematic_x_10mil=float(spec["schematic_x_10mil"]),
                schematic_y_10mil=float(spec["schematic_y_10mil"]),
                pcb_anchor_x_mil=float(spec["pcb_anchor_x_mil"]),
                pcb_anchor_y_mil=float(spec["pcb_anchor_y_mil"]),
                net_renames=net_renames,
                shared_power_nets=shared_nets,
                members=tuple(bundle.manifest["members"]),
            )
        )

    plan = CbbInstantiationPlan(
        plan_id=plan_id,
        label=label,
        receiver_friendly_name=receiver_friendly_name,
        description=description,
        instances=tuple(plan_items),
    )
    payload = {
        **plan.canonical_payload(),
        "instances": [
            {**inst.canonical_dict(), "archive_path": inst.archive_path} for inst in plan.instances
        ],
        "plan_digest": plan.digest(),
        "instance_count": len(plan.instances),
        "total_expected_components": sum(len(inst.members) for inst in plan.instances),
    }
    batch.write_archives()
    for item, manifest in zip(plan_items, manifests, strict=True):
        (output_dir / f"{item.cbb_name}.manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    plan_path = output_dir / "cbb_instantiation_plan.json"
    plan_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"plan_path": str(plan_path.resolve()), "plan": payload, "manifests": manifests}


def _main() -> None:
    parser = argparse.ArgumentParser(description="M9 受控原生 CBB 提取、真机实例化与重开验收执行器")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_lab = sub.add_parser("prepare-lab", help="只读采集本机实验基线，输出待总控独立复核的清单")
    p_lab.add_argument("--plan", required=True, type=Path)
    p_lab.add_argument("--out", required=True, type=Path)
    p_lab.add_argument("--root", default=".")
    p_exec = sub.add_parser(
        "execute", help="按分级审批新建接收工程、放置 CBB、恢复 PCB 并独立重开验收"
    )
    p_exec.add_argument("--plan", required=True, help="cbb_instantiation_plan.json 路径")
    p_exec.add_argument("--approval", required=True, help="独立签署的审批包 JSON 路径")
    p_exec.add_argument("--evidence-dir", required=True, help="本次执行证据输出目录")
    p_exec.add_argument("--root", default=".", help="工作空间根目录")
    p_exec.add_argument(
        "--open-view", action="store_true", help="验收通过后自动弹出可见嘉立创窗口供检阅"
    )

    p_view = sub.add_parser("open-view", help="只读打开指定执行回执对应的接收工程可见窗口")
    p_view.add_argument("--receipt", required=True, help="cbb_execution_receipt.json 路径")
    p_view.add_argument("--root", default=".", help="工作空间根目录")

    args = parser.parse_args()
    root = Path(args.root).resolve()

    if args.cmd in ("prepare-lab", "execute"):
        from .stage1_ledger import ROOT

        if root != ROOT:
            raise ValueError("仅允许当前工作树执行")
        plan = CbbInstantiationPlan.from_dict(
            json.loads(Path(args.plan).read_text(encoding="utf-8-sig"))
        )
        if args.cmd == "prepare-lab":
            from .stage1_execution import prepare_cbb_lab_approval

            folder = args.out.absolute().parent
            if not folder.is_relative_to(ROOT / ".work" / "evidence") or folder.resolve() != folder:
                raise ValueError("待签清单必须位于本工作树的独立证据目录且不可重定向")
            pending = prepare_cbb_lab_approval(plan)
            folder.mkdir(parents=True, exist_ok=True)
            archive_file(
                args.out.absolute(),
                json.dumps(
                    pending, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False
                ).encode(),
            )
            print(
                json.dumps(
                    {"plan_digest": plan.digest(), "manifest": str(args.out)}, ensure_ascii=False
                )
            )
            return
        if args.open_view and plan.local_path:
            raise ValueError("本地独立工程禁止复用在线展示入口")
        approval = read_approval_file(Path(args.approval))
        receipt = _execute_cbb(
            lambda: LiveCbbBackend(detect(), root), plan, approval, Path(args.evidence_dir)
        )
        if args.open_view and receipt["verdict"] in VERIFIED:
            r = receipt["receiver"]
            LiveCbbBackend(detect(), root).open_visible_window(
                receiver=ReceiverProjectRef(
                    project_uuid=r["project_uuid"],
                    friendly_name=r["friendly_name"],
                    board_uuid=r["board_uuid"],
                    account_uuid=r["account_uuid"],
                    board_name=r["board_name"],
                    schematic_uuid=r["schematic_uuid"],
                    schematic_name=r["schematic_name"],
                    page_uuid=r["page_uuid"],
                    page_name=r["page_name"],
                    page_uuid_by_name=r.get("page_uuid_by_name", {}),
                    pcb_doc_uuid=r["pcb_doc_uuid"],
                )
            )
        print(
            json.dumps(
                {
                    "verdict": receipt["verdict"],
                    "receiver": receipt["receiver"],
                    "placed_instances": receipt["placed_instances"],
                    "verification_summary": {
                        k: v for k, v in receipt["verification"].items() if k != "component_details"
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        if receipt["verdict"] not in VERIFIED:
            raise SystemExit(2)
    elif args.cmd == "open-view":
        receipt = json.loads(Path(args.receipt).read_text(encoding="utf-8-sig"))
        r = receipt["receiver"]
        if r.get("local_project_path") or r.get("local_mode"):
            raise ValueError("本地独立工程禁止复用在线展示入口")
        backend = LiveCbbBackend(detect(), root)
        backend.open_visible_window(
            receiver=ReceiverProjectRef(
                project_uuid=r["project_uuid"],
                friendly_name=r["friendly_name"],
                board_uuid=r["board_uuid"],
                account_uuid=r["account_uuid"],
                board_name=r["board_name"],
                schematic_uuid=r["schematic_uuid"],
                schematic_name=r["schematic_name"],
                page_uuid=r["page_uuid"],
                page_name=r["page_name"],
                page_uuid_by_name=r.get("page_uuid_by_name", {}),
                pcb_doc_uuid=r["pcb_doc_uuid"],
            )
        )
        print(json.dumps({"opened": True, "project_uuid": r["project_uuid"]}, ensure_ascii=False))


if __name__ == "__main__":
    _main()
