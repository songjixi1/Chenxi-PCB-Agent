"""本地 Skill 使用的工程校验与布局支持。"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any

from eda_agent.circuit_graph.contacts import Point
from eda_agent.circuit_graph.evidence import Terminal
from eda_agent.eda_adapter.batch_move import (
    BatchMoveTarget,
    LiveBoardSnapshot,
    LiveComponentPose,
    LiveSilkscreenPose,
    SilkscreenMoveTarget,
)
from eda_agent.eda_adapter.cbb_live import ReceiverBoardSnapshot
from eda_agent.eda_adapter.client import detect
from eda_agent.eda_adapter.records import Atom, Document
from eda_agent.eda_adapter.schematic import inspect_export
from eda_agent.pcb_organizer.layout_preflight import reasons, writable

from . import layout_netlists
from . import stage1_ledger as ledger
from .historical_source import _meta, _read_project2, host_pcbs
from .layout_pin_sync import after_sync
from .layout_pose_evidence import pose_rows
from .layout_workspace import designated_parent, first_workspace
from .local_inventory import local_inventory
from .pose_checks import Mismatch, PlacementLimit, limits
from .stage1_ledger import digest
from .stage1_readback import (
    _attrs,
    _batch_digest,
    _check_geometry,
    _host_pages,
    _pin_evidence,
    validate_expected,
    verify_endpoints,
)

if TYPE_CHECKING:
    from eda_agent.eda_adapter.batch_local import LocalBatchBackend

Row = dict[str, Any]


def _backend() -> LocalBatchBackend:
    from eda_agent.eda_adapter.batch_local import LocalBatchBackend

    return LocalBatchBackend(detect(), ledger.ROOT)


def _generate(path: Path, options: Row) -> Row:
    from eda_agent.pcb_organizer.initial_layout import generate_initial_layout

    if not isinstance(options, dict):
        raise ValueError("缺少初始布局约束")
    try:
        if "checkpoint_file" in options:
            raise ValueError("不支持旧版检查点")
        else:
            layout = generate_initial_layout(path, **options)
        if not writable(layout.get("preflight", {})):
            detail = "、".join(reasons(layout["preflight"])[:6])
            raise ValueError(f"重算时图板接网或电路完整性复核未通过，请先修正再重新生成。{detail}")
        return layout
    except TypeError as exc:
        raise ValueError("初始布局约束不合法") from exc


@dataclass(frozen=True)
class LayerMove(BatchMoveTarget):
    """仅用于检查点续接。源面由导入基线锁定，目标面取自派生计划。"""

    target_layer_id: int


@dataclass(frozen=True)
class LocalLayoutPlan:
    plan_id: str
    receiver_friendly_name: str
    local_path: str
    options: Row
    source: Row
    expected: Row
    moves: tuple[BatchMoveTarget, ...]
    silkscreen_moves: tuple[SilkscreenMoveTarget, ...]


def _plan(
    path: Path,
    layout: Row,
    slug: str,
    name: str,
    *,
    revised: bytes | None = None,
    readback_limits: dict[str, Row] | None = None,
    writeback_receipt: str | None = None,
    writeback_target: Path | None = None,
    refresh_index: Path | None = None,
    pin_sync: list[Row] | None = None,
    relayout: bool = False,
    local_environment: Row | None = None,
) -> LocalLayoutPlan:
    if (
        writeback_target is None
        or local_environment is None
        or "skill_home" not in local_environment
        or any(x is not None for x in (writeback_receipt, revised, refresh_index, pin_sync))
        or relayout
    ):
        raise ValueError("仅支持明确指定的本地工作工程布局")
    if not re.fullmatch(r"[\w ()（）-]{1,100}", name):
        raise ValueError("目标名称无效")
    target = writeback_target
    writeback = first_workspace(target, path, layout, slug, name, local_environment)
    if path.suffix.lower() != ".epro2" or not path.is_file():
        raise ValueError("写回请提供只读 .epro2 归档或本地工程导出的 .epro2 快照")
    catalog = layout.get("catalog")
    if catalog and (not writeback_receipt or revised is not None or pin_sync or refresh_index):
        raise ValueError("模块说明禁止与其他操作合并")
    if (
        revised is None
        and not catalog
        and (
            not writable(layout.get("preflight", {}))
            or layout["feasible"] is not True
            or layout["after"]["hard_passed"] is not True
            or layout["constraint_summary"]["hard_infeasible"]
        )
    ):
        raise ValueError("初始布局不可行或物理、丝印门禁未通过")
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != layout["archive_sha256"] or (
        not writeback and _read_project2(raw).get("title") == name
    ):
        raise ValueError("源归档已改变或副本与源工程同名")
    if (
        not layout.get("continuation")
        and revised is None
        and (ledger.DB.exists() or ledger.DB.with_suffix(".initialized").exists())
    ):
        raise ValueError("检测到开发环境台账，请使用独立安装环境")
    snapshot = inspect_export(raw if revised is None else revised, max_bytes=64 << 20)
    (pcb,) = host_pcbs(snapshot.documents)
    board = _meta(pcb)["board"]
    if layout["pcb_doc_uuid"] != pcb.uuid:
        raise ValueError("源工程与初始布局的宿主 PCB 不一致")
    local = local_inventory(snapshot, board, pcb)
    host, bindings = local.host, local.bindings
    owners = [o for o in snapshot.owners if o.board == board]
    (schematic,) = {owner.schematic for owner in owners}
    if not schematic:
        raise ValueError("宿主原理图身份缺失")
    pages = _host_pages(snapshot, board, schematic, pcb.uuid)
    uids = frozenset(c.uid for c in host.components if c.uid)
    positions: dict[str, list[tuple[Terminal, Point | None]]] = defaultdict(list)
    nets: dict[Terminal, str] = {}
    poses, silk, rows = [], [], []
    moves: list[BatchMoveTarget] = []
    resume = layout.get("continuation", {})
    if bool(resume) != ("checkpoint_file" in layout["options"]):
        raise ValueError("布局计划与续接阶段不符")
    layers = resume.get("target_layers", {})
    fixed = set(layout["options"].get("fixed_designators") or [])
    fixed.update(resume.get("protected_designators", []))
    if resume and (
        resume["stage"] != "layout"
        or not layers
        or set(layers) != {c.uid for c in host.components if c.designator not in fixed}
    ):
        raise ValueError("续接板面与批准范围不符")
    arrange = bool(resume or layout["options"].get("arrange_silkscreen"))
    eligible: set[str] = set()
    for c in host.components:
        uid, pid, des = c.uid, c.source.local_id, c.designator
        if not uid or not des or not c.device or uid not in bindings or c.locked is None:
            raise ValueError("缺少图板完整器件身份或锁定状态")
        binding = bindings[uid]
        _attrs(c.attributes)
        pads: dict[str, list[str]] = defaultdict(list)
        pins: dict[str, str] = {}
        for pad in c.pad_nets:
            if pad.net is None or pins.setdefault(pad.number, pad.net) != pad.net:
                raise ValueError("物理焊盘网络缺失或不一致")
            pads[pad.number].append(pad.pad_id)
        if binding.instance.designator != des or pins.keys() != {p.number for p in binding.pins}:
            raise ValueError("原理图与 PCB 器件或脚号不一致")
        sch_pins = pins | {e["pin"]: e["new"] for e in pin_sync or [] if e["uid"] == uid}
        _pin_evidence(
            local.archive,
            snapshot.archive_sha256,
            binding,
            sch_pins,
            positions,
            nets,
            mirror=True,
        )
        rows.append(
            dict(
                instance="host",
                source_uid=uid,
                designator=des,
                device=c.device,
                footprint=c.footprint,
                symbol=binding.instance.symbol,
                page=pages[binding.page],
                pins=pins,
                pads=dict(pads),
                properties={},
            )
        )
        layer = 1 if c.side == "Top" else 2
        poses.append(
            asdict(LiveComponentPose(uid, pid, des, c.x_mil, c.y_mil, layer, c.angle, c.locked))
        )
        if not c.locked and des not in fixed:
            eligible.add(pid)
        x, y, angle = layout["draft_poses"][des]
        if any(type(v) not in (int, float) or not math.isfinite(v) for v in (x, y, angle)):
            raise ValueError("布局目标位姿无效")
        if (
            max(
                abs(c.x_mil - x),
                abs(c.y_mil - y),
                abs(math.remainder(c.angle - angle, 360)),
            )
            > 1e-9
            or layers.get(uid, layer) != layer
        ):
            if c.locked or des in fixed:
                raise ValueError("计划不得移动锁定或固定器件")
            target_pose = BatchMoveTarget(uid, pid, des, c.x_mil, c.y_mil, c.angle, x, y, angle)
            moves.append(
                LayerMove(**asdict(target_pose), target_layer_id=layers[uid])
                if resume
                else target_pose
            )
        for attr in c.attributes:
            a: Row = dict(attr.data)
            if a["key"] == "Designator":
                if (
                    type(a.get("valueVisible")) is not bool
                    or type(a.get("layerId")) is not int
                    or a["layerId"] != layer + 2
                    or any(
                        type(a.get(k)) not in (int, float) or not math.isfinite(a[k])
                        for k in ("x", "y", "angle")
                    )
                    or (
                        arrange
                        and pid in eligible
                        and a["valueVisible"]
                        and a.get("locked", False) is not False
                    )
                ):
                    raise ValueError("位号丝印位姿、层、显示或锁定状态不符")
                silk.append(
                    asdict(
                        LiveSilkscreenPose(
                            attr.local_id,
                            pid,
                            des,
                            a["x"],
                            a["y"],
                            a["angle"],
                            a["layerId"],
                            a["valueVisible"],
                        )
                    )
                )
    expected = dict(allow_remap=False, components=rows)
    validate_expected(expected)
    if pin_sync:
        validate_expected(after_sync(expected, pin_sync))
    _check_geometry(local.archive, positions, nets, uids, local_flags=local.flags)
    if refresh_index is not None and (
        not writeback or digest(expected) != writeback["expected_sha256"]
    ):
        raise ValueError("现场器件、原理图页面、逐脚接网或焊盘与上次验收不符")
    if bindings.keys() != uids or len(poses) != len(layout["draft_poses"]):
        raise ValueError("布局与宿主器件覆盖不一致")
    silks = tuple(
        SilkscreenMoveTarget(
            r["attr_id"],
            r["parent_pid"],
            r["designator"],
            r["target_x_mil"],
            r["target_y_mil"],
            r["target_angle_deg"],
        )
        for r in layout["silk_moves"]
        if r["parent_pid"] in eligible
    )
    # 冻结前只拒绝不可精确写回的目标，绝不就地修改已评估的计划或原始基线。
    targets: tuple[BatchMoveTarget | SilkscreenMoveTarget, ...] = (*moves, *silks)
    for move in targets:
        if any(
            type(value) not in (float, int) or not math.isfinite(value) or round(value, 4) != value
            for value in (move.target_x_mil, move.target_y_mil, move.target_angle_deg)
        ):
            raise ValueError("器件或位号目标超过四位小数精度，请重新生成并复核布局")
    visible = {(r["attr_id"], r["parent_pid"], r["designator"]) for r in silk if r["visible"]}
    visible = {entry for entry in visible if entry[1] in eligible}
    if not arrange:
        visible = set()
    if (
        (not moves and not silks and revised is None and not catalog)
        or (catalog and bool(moves or silks))
        or (revised is not None and bool(moves or silks))
        or len(silks) != len(visible)
        or {(m.attr_id, m.parent_pid, m.designator) for m in silks} != visible
    ):
        raise ValueError("空计划或可见位号目标不完整")
    tickets: dict[str, int] = {}
    invariant = _batch_digest(
        snapshot,
        pcb.uuid,
        allow_silk=bool(silks),
        tickets=tickets,
        local_layout=True,
        movable=frozenset(c.source.local_id for c in host.components),
        pin_sync=pin_sync,
    )
    source = dict(
        host_archive_path=str(path),
        host_archive_sha256=layout["archive_sha256"],
        source_project_uuid=layout["archive_sha256"],
        board_uuid=board,
        pcb_doc_uuid=pcb.uuid,
        schematic_uuid=schematic,
        page_uuids=sorted(pages),
        library_defaults={uid: list(pair) for uid, pair in local.defaults.items()},
        preexisting_components=poses,
        silk_poses=silk,
        first_tickets=tickets,
        invariant=invariant,
    )
    if writeback:
        source["writeback"] = writeback
    if catalog:
        source["catalog"] = catalog
    if pin_sync:
        from .historical_source import read_layout_board

        board_check = read_layout_board(path)
        if (
            not board_check["routing_summary"]
            or any(board_check["routing_summary"].values())
            or any(p["locked"] and p["unique_id"] in {e["uid"] for e in pin_sync} for p in poses)
        ):
            raise ValueError("仅允许无布线、无铜皮且目标未锁定的工作工程同步支路")
        source["pin_sync"] = pin_sync
    if resume:
        source["continuation"] = resume
    if revised is None and not catalog:
        from .historical_source import read_layout_board

        board_data = read_layout_board(path)
        parts = {p["pid"]: p for p in board_data["components"]}
        if board_data["archive_sha256"] != source["host_archive_sha256"]:
            raise ValueError("容差分类来源变化")
        if readback_limits is not None:
            by_name = {m.designator: m for m in moves}
            if not readback_limits or not readback_limits.keys() <= by_name.keys():
                raise ValueError("指定机械上限只允许绑定本次获准移动器件")
            required = {}
            for des, rule in readback_limits.items():
                limit = PlacementLimit.model_validate(rule)
                if (
                    limit.required_angle_deg is not None
                    and math.remainder(
                        by_name[des].target_angle_deg - limit.required_angle_deg, 360
                    )
                    != 0
                ):
                    raise ValueError(f"{des} 目标角度与指定机械朝向不符")
                required[des] = limit.model_dump()
            source["readback_limits"] = required
        constraints = dict(layout["options"], readback_limits=readback_limits)
        source["pose_limits"] = dict(
            components={m.unique_id: limits(parts[m.primitive_id], constraints) for m in moves},
            silkscreen={
                s.attr_id: limits(parts[s.parent_pid], layout["options"], silk=True) for s in silks
            },
        )
    if revised is not None:
        source["sheet_review"] = layout["sheet_review"]
        source["sheet_request"] = layout["options"]["sheet_request"]
    return LocalLayoutPlan(
        "layout-" + digest(layout),
        name,
        str(target),
        layout["options"],
        source,
        expected,
        tuple(moves),
        silks,
    )


def layout_manifest(plan: LocalLayoutPlan, environment: Row, *, model: bool = False) -> Row:
    if type(plan) is not LocalLayoutPlan:
        raise ValueError("仅接受本地初始布局计划")
    writeback = plan.source.get("writeback")
    if model and writeback and "relayout" in writeback:
        raise ValueError("现场重排须按新基线由工程师签批")
    continuation = plan.source.get("continuation")
    if continuation and writeback and continuation["receipt_id"] != writeback["receipt_id"]:
        raise ValueError("原位续接必须绑定同一份同步验收回执")
    local = "skill_home" in environment
    if local and (
        model
        or not writeback
        or not writeback.get("designated")
        or any(k in plan.source for k in ("catalog", "pin_sync", "continuation", "sheet_review"))
    ):
        raise ValueError("一次确认只适用于指定工作工程的纯布局")
    if not local:
        raise ValueError("仅支持本地 Skill 写入")
    parent = designated_parent(
        Path(plan.local_path), local_root=Path(plan.local_path).parent.parent
    )
    if writeback and any(environment[k] != writeback[k] for k in ("mode", "account_uuid")):
        raise ValueError("工作工程账号或模式已改变")
    if writeback and writeback.get("designated"):
        from .layout_workspace import check_local_root

        check_local_root(Path(plan.local_path), environment)
    mode, version = environment.get("mode"), environment.get("version")
    roots, offline = environment.get("roots"), environment.get("offline_principal")
    if (
        mode not in ("HALF_OFFLINE", "OFFLINE")
        or not isinstance(version, str)
        or not version.strip()
        or type(offline) is not bool
        or (offline and mode != "OFFLINE")
        or not isinstance(roots, list)
        or not all(isinstance(r, str) and r.strip() for r in roots)
    ):
        raise ValueError("本地模式、账号或客户端基线不符")
    ledger.project(environment["account_uuid"])
    moves = [asdict(m) for m in plan.moves]
    silk = [asdict(s) for s in plan.silkscreen_moves]
    baseline = dict(
        **plan.source,
        account_uuid=environment["account_uuid"],
        mode=mode,
        version=version,
        roots=roots,
        offline_principal=offline,
        local_project_path=plan.local_path,
        parent_sha256=digest([parent.st_dev, parent.st_ino]),
        moves_sha256=digest([moves, silk]),
    )
    plan_hash = digest(asdict(plan))
    if local:
        return dict(
            kind="batch",
            domain="local-confirmation-v1",
            plan_hash=plan_hash,
            baseline=baseline,
            options=plan.options,
            moves=moves,
            silk_moves=silk,
            before=plan.expected,
            after=plan.expected,
        )
    raise ValueError("仅支持本地 Skill 写入")


def _native_order_pairs(before: Document, after: Document, doc: Row) -> dict[str, list[str]]:
    """仅识别已批准移动器件的隐藏封装和可见位号从未分配到相邻顺序的变化。"""
    moved = {r["primitive_id"] for r in doc["moves"]}
    labels = {r["parent_pid"]: r["attr_id"] for r in doc["silk_moves"]}
    eligible = moved & labels.keys()

    def collect(pcb: Document) -> tuple[dict[str, Atom], dict[str, dict[str, Atom]]]:
        parts: dict[str, Atom] = {}
        attrs: dict[str, dict[str, Atom]] = defaultdict(dict)
        for r in pcb.records:
            if r.kind == "COMPONENT" and r.local_id in eligible:
                parts[r.local_id] = r
            if r.kind != "ATTR":
                continue
            pid, key = str(r.data.get("parentId")), str(r.data.get("key"))
            if pid in eligible and key in ("Designator", "Footprint"):
                if key in attrs[pid]:
                    raise ValueError("显示顺序对账的器件文字不唯一")
                attrs[pid][key] = r
        return parts, attrs

    old, a = collect(before)
    new, b = collect(after)
    pairs = {}
    for pid in sorted(old.keys() & new.keys()):
        if (
            old[pid].data.get("locked") is not False
            or new[pid].data.get("locked") is not False
            or all(old[pid].data[k] == new[pid].data[k] for k in ("x", "y", "angle", "layerId"))
            or set(a[pid]) != {"Designator", "Footprint"}
            or a[pid].keys() != b[pid].keys()
        ):
            continue
        fp, label = b[pid]["Footprint"], b[pid]["Designator"]
        if (
            label.local_id != labels[pid]
            or fp.local_id == label.local_id
            or any(a[pid][k].local_id != r.local_id for k, r in b[pid].items())
        ):
            continue
        if any(
            r.data.get("locked") is not False
            or r.data.get("keyVisible") is not False
            or r.data.get("valueVisible") is not (k == "Designator")
            or type(r.data.get("zIndex")) is not int
            or "layerId" not in r.data
            for group in (a[pid], b[pid])
            for k, r in group.items()
        ):
            continue
        z = fp.data["zIndex"]
        if (
            all(r.data["zIndex"] == -1 for r in a[pid].values())
            and isinstance(z, int)
            and z >= 0
            and label.data["zIndex"] == z + 1
        ):
            pairs[pid] = [fp.local_id, label.local_id]
    return pairs


def _review_native_order(doc: Row, snapshot: LiveBoardSnapshot, proof: Row) -> None:
    """原摘要不符时复核一次。必须用签前源归档和同一重开归档重算出原摘要。"""
    base = doc["baseline"]
    source = Path(base["host_archive_path"]).read_bytes()
    if sha256(source).hexdigest() != base["host_archive_sha256"] or not snapshot.archive_bytes:
        raise ValueError("显示顺序对账缺少原始归档或源摘要不符")
    original = inspect_export(source, max_bytes=64 << 20)
    reopened = inspect_export(snapshot.archive_bytes, max_bytes=64 << 20)
    host = base["pcb_doc_uuid"]
    (before,) = (d for d in original.documents if d.kind == "PCB" and d.uuid == host)
    (after,) = (d for d in reopened.documents if d.kind == "PCB" and d.uuid == host)
    pairs = _native_order_pairs(before, after, doc)
    if not pairs:
        return
    checked = _batch_digest(
        reopened,
        host,
        allow_silk=True,
        local_layout=True,
        sync_final=True,
        tickets={},
        movable=frozenset(c.primitive_id for c in snapshot.poses),
        native_order_ids=frozenset(i for ids in pairs.values() for i in ids),
    )
    if checked == base["invariant"]:
        proof["native_display_order"] = dict(
            raw_invariant_sha256=proof["batch_invariant_sha256"],
            pairs=pairs,
        )
        proof["batch_invariant_sha256"] = checked


def layout_proof(
    doc: Row, snapshot: LiveBoardSnapshot, scope: dict[str, str], *, final: bool
) -> Row:
    """导入和重开均与签前冻结的源记录比对，不把导入时的漂移带入基线。"""
    base = doc["baseline"]
    if (
        any(scope[k] != base[k] for k in ("board_uuid", "pcb_doc_uuid", "schematic_uuid"))
        or sorted(snapshot.page_uuids) != base["page_uuids"]
    ):
        raise ValueError("本地副本与源归档主板或图页身份不符")
    for rows in pose_rows(doc, snapshot, final=final).values():
        for row in rows:
            if row["issues"]:
                raise Mismatch(row["diagnostic"])
    proof = verify_endpoints(
        doc["before"] if not final and "pin_sync" in base else doc["after"],
        snapshot,
        scope,
        local_layout=True,
        cbb_defaults=base["library_defaults"],
        arrange_silkscreen=bool(doc["silk_moves"]),
        pin_sync=base.get("pin_sync"),
        sync_final=final,
    )
    if (
        final
        and doc["moves"]
        and doc["silk_moves"]
        and not base.get("pin_sync")
        and proof["batch_invariant_sha256"] != base["invariant"]
    ):
        _review_native_order(doc, snapshot, proof)
    if final and "catalog" in base:
        raise ValueError("本地布局不支持修改目录")
    if proof["batch_invariant_sha256"] != base["invariant"]:
        raise ValueError("本地布局授权范围外归档漂移")
    ledger.check_tickets(base, proof)
    proof["netlists_sha256"] = digest([snapshot.schematic_netlist, snapshot.pcb_netlist])
    if not final:
        layout_netlists.check_initial_layers(doc, snapshot.pcb_netlist)
        proof["netlist_policy"] = layout_netlists.POLICY
    return proof


def _check_drc_evidence(reopened: LiveBoardSnapshot | ReceiverBoardSnapshot, drc: Row) -> None:
    """核对原生摘要、分组和逐条明细。连接错误按组计数，明细按焊盘计数。"""
    summary = reopened.drc_summary or {}
    groups = (reopened.drc_details or {}).get("groups")
    if (
        summary.get("source") != "checkDetailed"
        or summary.get("complete") is not True
        or summary.get("error")
        or type(summary.get("total_items")) is not int
        or summary["total_items"] != drc["total_count"]
        or summary.get("passed") is not drc["passed"]
        or not isinstance(groups, list)
    ):
        raise ValueError("原生 DRC 摘要、分组或明细缺失或冲突")
    counts: dict[str, int] = {}
    for group in groups:
        if not isinstance(group, dict):
            raise ValueError("原生 DRC 分组无效")
        name, count = group.get("name"), group.get("count")
        if (
            not isinstance(name, str)
            or not name.strip()
            or name in counts
            or type(count) is not int
            or not 0 <= count <= drc["total_count"]
        ):
            raise ValueError("原生 DRC 分组名称或计数异常")
        counts[name] = count
    positive = {name for name, count in counts.items() if count}
    if ledger.expected_unrouted(drc) and positive != {"Connection Error"}:
        raise ValueError("原生 DRC 分组不符合仅未布线结论")
