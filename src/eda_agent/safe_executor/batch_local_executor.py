"""只读重算布局并冻结独立端点，独立审批后在副本或指定工作工程中移动和复核。"""

from __future__ import annotations

import math
import re
import secrets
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

from . import human_signer, lab_approval, layout_netlists
from . import stage1_ledger as ledger
from .historical_source import _meta, _read_project2, host_pcbs
from .layout_pin_sync import after_sync
from .layout_pose_evidence import pose_rows, save_pose_evidence
from .layout_workspace import check_available, designated_parent, first_workspace
from .local_inventory import local_inventory
from .pose_checks import Mismatch, PlacementLimit, diagnostic, limits
from .stage1_authority import _canonical, _parse
from .stage1_execution import Run, archive_file, evidence_folder, execution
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


def start_layout_client() -> str:
    """仅显式启动，不在执行中重启。"""
    from eda_agent.eda_adapter.client import start_desktop

    return start_desktop()


def _backend() -> LocalBatchBackend:
    from eda_agent.eda_adapter.batch_local import LocalBatchBackend

    return LocalBatchBackend(detect(), ledger.ROOT)


def capture_layout_source(index: Path, expected_sha256: str) -> tuple[Path, LiveBoardSnapshot]:
    """按当前已分析的分文件摘要导出同版签前证据，不新建工程。"""
    from .historical_source import folder_snapshot
    from .layout_workspace import check_local_root, observe_workspace

    backend = _backend()
    environment = backend.local_environment()
    check_local_root(index, environment)
    snapshot = folder_snapshot(index)
    if snapshot.archive_sha256 != expected_sha256:
        raise ValueError("指定工程与布局时的基线不同")
    observed = observe_workspace(index, environment, snapshot)
    if not observed.archive_bytes:
        raise ValueError("现场未返回可供核验的归档")
    if folder_snapshot(index).archive_sha256 != expected_sha256:
        raise ValueError("获取快照时发生现场变化")
    out = _folder() / "source.epro2"
    archive_file(out, observed.archive_bytes)
    return out, observed


def _generate(path: Path, options: Row) -> Row:
    from eda_agent.pcb_organizer.initial_layout import generate_initial_layout

    if not isinstance(options, dict):
        raise ValueError("缺少初始布局约束")
    try:
        if "checkpoint_file" in options:
            from .cbb_resume import resume_layout

            layout = resume_layout(
                path, **{**options, "checkpoint_file": Path(options["checkpoint_file"])}
            )
        else:
            layout = generate_initial_layout(path, **options)
        if not writable(layout.get("preflight", {})):
            detail = "、".join(reasons(layout["preflight"])[:6])
            raise ValueError(f"重算时图板接网或电路完整性复核未通过，请先修正再重新生成。{detail}")
        return layout
    except TypeError as exc:
        raise ValueError("初始布局约束不合法") from exc


def load_layout_plan(path: Path, plan_file: Path) -> Row:
    """只接收可由源归档及约束确定性重现的方案，不接受手写移动指令。"""
    doc = _parse(human_signer.read_approval_file(plan_file).removeprefix(b"\xef\xbb\xbf"))
    doc.pop("plan_file", None)
    actual = _generate(path, doc.get("options", {}))
    if doc.pop("ok", True) is not True or digest(doc) != digest(actual):
        raise ValueError("计划与源工程重算结果不符，拒绝篡改或漂移")
    return actual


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


def _sheet_plan(path: Path, request: Row, slug: str, name: str) -> LocalLayoutPlan:
    """在签批前及执行时从只读来源重算；不接受外部提供的归档或坐标变换结果。"""
    from eda_agent.eda_adapter.schematic_sheet import arrange_sheet
    from eda_agent.pcb_organizer.initial_layout import audit_initial_layout

    from .historical_source import read_layout_board

    board = read_layout_board(path)
    options = dict(
        sheet_request=request,
        min_clearance_mil=20.0,
        board_margin_mil=25.0,
        fixed_designators=[],
        arrange_silkscreen=False,
    )
    audit = audit_initial_layout(board, min_clearance_mil=20.0, board_margin_mil=25.0)
    if not board["outline_verified"] or not audit["body_geometry_verified"]:
        raise ValueError("原板板框或器件本体未核实")
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != board["archive_sha256"]:
        raise ValueError("原理图整理来源已变化")
    revised, review = arrange_sheet(raw, request, name)
    review["prior_layout_findings"] = audit["hard_failure_reasons"]
    return _plan(
        path,
        dict(
            options=options,
            archive_sha256=board["archive_sha256"],
            pcb_doc_uuid=board["pcb_doc_uuid"],
            draft_poses={c["des"]: [c["x"], c["y"], c["ang"]] for c in board["components"]},
            silk_moves=[],
            sheet_review=review,
        ),
        slug,
        name,
        revised=revised,
    )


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
    if relayout and (refresh_index is None or pin_sync is not None or revised is not None):
        raise ValueError("现场重排只接受同一已登记工作工程的纯布局计划")
    if pin_sync is not None and (refresh_index is None or not pin_sync):
        raise ValueError("同步支路须重新读取指定工作工程")
    if refresh_index is not None and (not writeback_receipt or writeback_target is not None):
        raise ValueError("现场重取必须绑定最近工作工程回执")
    existing = writeback_target is not None or writeback_receipt is not None
    if (
        not existing
        and not re.fullmatch("[A-Za-z0-9_-]{1,80}", slug)
        or not re.fullmatch(r"[\w ()（）-]{1,100}" if existing else r"[\w-]{1,100}", name)
    ):
        raise ValueError("目标目录或本地副本名称无效")
    target = ledger.ROOT / ".work/copy_projects" / slug / name / (name + ".eprj3")
    writeback = None
    if writeback_target is not None:
        if writeback_receipt is not None or revised is not None:
            raise ValueError("首次指定与回执续写互斥，仅支持 PCB 布局")
        target = writeback_target
        writeback = first_workspace(
            target, path, layout, slug, name, local_environment or _backend().local_environment()
        )
    elif writeback_receipt is not None:
        from .layout_workspace import resolve_workspace

        if revised is not None:
            raise ValueError("仅支持原位写回 PCB 布局")
        target, writeback = resolve_workspace(
            writeback_receipt,
            path,
            layout,
            slug,
            name,
            refresh_index=refresh_index,
            relayout=relayout,
        )
    else:
        lab_approval.local_parent(target, copy=True)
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
        ledger.ExecutionJournal(readonly=True).require_layout_source(layout["archive_sha256"])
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
            local.archive, snapshot.archive_sha256, binding, sch_pins, positions, nets, mirror=True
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
            max(abs(c.x_mil - x), abs(c.y_mil - y), abs(math.remainder(c.angle - angle, 360)))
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
    parent = (
        designated_parent(
            Path(plan.local_path), local_root=Path(plan.local_path).parent.parent if local else None
        )
        if writeback and writeback.get("designated")
        else lab_approval.local_parent(
            Path(plan.local_path),
            copy=writeback["copy"] if writeback else True,
            occupied=bool(writeback),
        )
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
    sheet = "sheet_review" in baseline
    from .catalog_sheet import operation

    if "catalog" in baseline and (model or not writeback or sheet or moves or silk):
        raise ValueError("模块说明只接受独立的真人原位审批")
    if sheet and (moves or silk or plan.options["sheet_request"] != baseline["sheet_request"]):
        raise ValueError("整理图页不得夹带 PCB 操作")
    return dict(
        domain=lab_approval.MODEL_DOMAIN if model else human_signer.DOMAIN,
        kind="batch",
        approval_channel="model" if model else human_signer.CHANNEL,
        authority=lab_approval.layout_authority() if model else human_signer.authority(),
        receiver_friendly_name=plan.receiver_friendly_name,
        plan_id=plan.plan_id,
        plan_hash=plan_hash,
        parameters_sha256=plan_hash,
        options=plan.options,
        operations=["bind_local_project", operation(baseline["catalog"])]
        if "catalog" in baseline
        else ["create_local_copy"]
        if sheet
        else list(ledger.WRITEBACK_OPERATIONS if writeback else ledger.LOCAL_LAYOUT_OPERATIONS),
        ledger=digest(str(ledger.DB).casefold()),
        mode=mode,
        version=version,
        copy=None,
        baseline=baseline,
        before=plan.expected,
        after=after_sync(plan.expected, baseline["pin_sync"])
        if "pin_sync" in baseline
        else plan.expected,
        instances=[],
        instance_count=0,
        moves=moves,
        move_count=len(moves),
        silk_moves=silk,
        silk_count=len(silk),
    )


def _folder() -> Path:
    parent = ledger.ROOT / ".work/evidence"
    folder = evidence_folder(parent / ("layout_" + secrets.token_hex(12)))
    parent.mkdir(exist_ok=True)
    lab_approval._directory(parent)
    folder.mkdir()
    return folder


def preview_sheet(manifest: Row) -> Any:
    """只读复现待签图面。仅返回经来源与输出摘要复核的解析快照。"""
    from eda_agent.eda_adapter.schematic_sheet import arrange_sheet

    if not human_signer.sheet_only(manifest):
        raise ValueError("需要图页整理清单")
    base = manifest["baseline"]
    raw = Path(base["host_archive_path"]).read_bytes()
    if sha256(raw).hexdigest() != base["host_archive_sha256"]:
        raise ValueError("图页来源漂移")
    name = Path(base["local_project_path"]).stem
    result, report = arrange_sheet(raw, base["sheet_request"], name)
    if report != {k: v for k, v in base["sheet_review"].items() if k != "prior_layout_findings"}:
        raise ValueError("图面与整理清单不一致")
    return inspect_export(result, max_bytes=64 << 20)


def prepare_sheet(path: Path, request: Row, slug: str, friendly_name: str) -> Row:
    """仅发布待签摘要。实际图纸在独立本地副本创建时按已签范围重算。"""
    human_signer.authority()
    for folder in (ledger.ROOT / ".work", ledger.ROOT / ".work/copy_projects"):
        folder.mkdir(exist_ok=True)
        lab_approval._directory(folder)
    return _publish_plan(_sheet_plan(path.resolve(strict=True), request, slug, friendly_name))


def _check_designated_snapshot(plan: LocalLayoutPlan, observed: LiveBoardSnapshot) -> Row:
    """把实际原理图、PCB 网表和画布读数提前纳入签前检查，执行时仍重新核验。"""
    base = plan.source
    identity = base["writeback"]
    if (
        identity["project_uuid"] != observed.project_uuid
        or identity["account_uuid"] != observed.account_uuid
        or plan.receiver_friendly_name != observed.friendly_name
        or sha256(observed.archive_bytes or b"").hexdigest() != base["host_archive_sha256"]
    ):
        raise ValueError("现场快照身份与计划源不符")
    scope = {
        k: getattr(observed, k)
        for k in ("project_uuid", "board_uuid", "schematic_uuid", "pcb_doc_uuid")
    }
    doc = dict(
        baseline=base,
        before=plan.expected,
        after=plan.expected,
        silk_moves=[asdict(m) for m in plan.silkscreen_moves],
    )
    if "pin_sync" in base:
        doc["after"] = after_sync(plan.expected, base["pin_sync"])
    return layout_proof(doc, observed, scope, final=False)


def prepare_local_layout(
    path: Path,
    plan_file: Path,
    slug: str,
    friendly_name: str,
    *,
    readback_limits: dict[str, Row] | None = None,
    writeback_receipt: str | None = None,
    writeback_target: Path | None = None,
    approval_channel: str = "human",
    pin_sync: list[Row] | None = None,
    relayout: bool = False,
) -> Row:
    if approval_channel not in ("model", "human"):
        raise ValueError("未知的布局审批通道")
    direct = path.suffix.lower() == ".eprj3"
    refresh = path if direct and writeback_receipt is not None else None
    if relayout and (refresh is None or pin_sync is not None or approval_channel != "human"):
        raise ValueError("现场重排需要原工作工程、最近回执及人工通道，不能同时改网")
    if direct and (path != writeback_target if refresh is None else writeback_target is not None):
        raise ValueError("分文件只支持同一指定工程首次写入或按回执续写")
    if refresh is not None:
        if approval_channel != "human":
            raise ValueError("现场重取后须独立签署新的工作工程计划")
        state = ledger.ExecutionJournal(readonly=True).inspect(str(writeback_receipt))
        if (
            state["frozen"]
            or state["state"] not in ledger.ACCEPTED
            or state["history"]["bound"]["local_project_path"] != str(refresh)
        ):
            raise ValueError("回执与指定工作工程不符或已冻结")
    if approval_channel == "model":
        # 在启动客户端和导出前检查签发通道，避免委托未部署时重复占用现场。
        lab_approval.layout_authority()
    path = path.resolve(strict=True)
    layout = load_layout_plan(path, plan_file)
    for folder in (ledger.ROOT / ".work", ledger.ROOT / ".work/copy_projects"):
        folder.mkdir(exist_ok=True)
        lab_approval._directory(folder)
    observed = None
    if direct:
        path, observed = capture_layout_source(path, layout["archive_sha256"])
        actual = _generate(path, layout["options"])
        for key in ("pcb_doc_uuid", "draft_poses", "silk_moves", "layers_preserved"):
            if digest(layout[key]) != digest(actual[key]):
                raise ValueError(f"现场归档重算与分文件计划不符，字段 {key}")
        layout = actual
    plan = _plan(
        path,
        layout,
        slug,
        friendly_name,
        readback_limits=readback_limits,
        writeback_receipt=writeback_receipt,
        writeback_target=writeback_target,
        refresh_index=refresh,
        pin_sync=pin_sync,
        relayout=relayout,
    )
    if observed is not None:
        proof = _check_designated_snapshot(plan, observed)
        archive_file(path.with_name("before_proof.json"), _canonical(proof))
    return _publish_plan(plan, model=approval_channel == "model")


def _publish_plan(plan: LocalLayoutPlan, *, model: bool = False) -> Row:
    manifest = layout_manifest(plan, _backend().local_environment(), model=model)
    if "writeback" in plan.source:
        check_available(manifest)
        _backend().ensure_closed(Path(plan.local_path))
    out = _folder() / "manifest.json"
    human_signer._publish(out, _canonical(manifest))
    return dict(
        **(
            dict(
                writeback=dict(
                    project_uuid=plan.source["writeback"]["project_uuid"],
                    pcb_doc_uuid=plan.source["pcb_doc_uuid"],
                    board_uuid=plan.source["board_uuid"],
                    disk=plan.source["writeback"]["disk"],
                    operations=manifest["operations"],
                    source_sha256=plan.source["host_archive_sha256"],
                )
            )
            if "writeback" in plan.source
            else {}
        ),
        approval_channel=manifest["approval_channel"],
        manifest_file=str(out),
        manifest_sha256=digest(manifest),
        plan_digest=manifest["plan_hash"],
        local_project_path=plan.local_path,
        move_count=len(plan.moves),
        silk_count=len(plan.silkscreen_moves),
    )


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
        from .catalog_sheet import verify_change

        proof.update(verify_change(base, snapshot.archive_bytes or b""))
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


def _verify_reopened(run: Run, reopened: LiveBoardSnapshot, archive: Path) -> Row:
    from eda_agent.historical_assets.project_parser import parse_layout_board
    from eda_agent.historical_assets.quality_gate import analyze_native_drc
    from eda_agent.pcb_organizer.initial_layout import audit_initial_layout

    check: Row = dict(verdict="FAILED_READBACK", drc_details=reopened.drc_details)
    try:
        pair = [reopened.schematic_netlist, reopened.pcb_netlist]
        archive_file(archive.with_name("reopened_netlists.json"), _canonical(pair))
        check["pose_evidence"] = save_pose_evidence(
            archive.with_name("reopened_poses.json"), run.manifest, reopened
        )
        poses = check["pose_evidence"]
        if poses.get("diagnostic"):
            check["diagnostic"] = poses["diagnostic"]
        # 先留存和定位差异，避免端点拒绝后丢失具体引脚与实读值。
        initial = layout_netlists.load_pair(
            archive.parent, "before", run.previous["netlists_sha256"]
        )
        report = layout_netlists.review(run.manifest, initial, pair)
        check["netlist_review"] = report
        check["netlists_unchanged"] = report["before_sha256"] == report["reopened_sha256"]
        if report["blocked"]:
            issue = report["blocked"][0]
            check.setdefault("diagnostic", issue)
            raise ValueError(f"重开网表 {issue['component']} 的 {issue['field']} 与批准范围不符")
        proof = run.observe(reopened, final=True)
        if poses["archive_issue"] is not None or poses["issue_count"] != 0:
            raise ValueError("重开逐件位姿证据缺失或冲突")
        if proof["netlists_sha256"] != report["reopened_sha256"]:
            raise ValueError("重开网表与逐字段核验输入不一致")
        ledger.check_tickets(run.previous, proof)
        source = run.manifest["baseline"]
        if (
            sha256(Path(source["host_archive_path"]).read_bytes()).hexdigest()
            != source["host_archive_sha256"]
        ):
            raise ValueError("只读源归档发生变化")
        check.update(
            endpoints=proof,
            pose_hits=len(run.plan.moves),
            silk_hits=len(run.plan.silkscreen_moves),
        )
        board = parse_layout_board(archive)
        if (
            board["archive_sha256"] != proof["archive_sha256"]
            or not board["outline_verified"]
            or not all(c["fp_verified"] for c in board["components"])
        ):
            raise ValueError("重开归档、板框或封装几何未核实")
        audit = audit_initial_layout(
            board,
            advisory=run.plan.options.get("design_policy") == "advisory",
            min_clearance_mil=run.plan.options["min_clearance_mil"],
            board_margin_mil=run.plan.options["board_margin_mil"],
        )
        drc = analyze_native_drc(
            reopened.drc_details,
            board=board,
            routing_summary=board.get("routing_summary"),
            previous_summary=reopened.drc_summary,
        )
        audit["drc_analysis"] = drc
        if not audit["hard_passed"]:
            check["diagnostic"] = dict(
                stage="重开物理复验",
                component=audit["oob_components"]
                or audit["global_min_physical_clearance_pair"]
                or "主板",
                field="硬约束",
                expected=[],
                actual=audit["hard_failure_reasons"],
            )
        elif drc["classification"] != "PASSED" and not ledger.expected_unrouted(drc):
            check["diagnostic"] = dict(
                stage="重开原生检查",
                component="主板",
                field="DRC",
                expected="通过或仅可解释的未布线",
                actual=drc["classification"],
            )
        if resume := source.get("continuation"):
            from .cbb_checkpoint import load_checkpoint
            from .host_increment import compare_host_drc

            original, first = load_checkpoint(
                Path(resume["checkpoint_file"]), Path(source["host_archive_path"])
            )
            if digest(first) != resume["checkpoint_sha256"]:
                raise ValueError("续接检查点与审批绑定不符")
            if original.preexisting_components:
                check["host_delta"] = compare_host_drc(
                    first["verification"]["host_increment"],
                    board,
                    drc,
                    original.preexisting_components,
                )
        check.update(pcb_quality_audit=audit, verdict="FAILED_PCB_QUALITY_GATE")
        if (
            audit["hard_passed"] is True
            and ledger.cbb_physical_passed(audit, [])
            and drc["complete"] is True
            and type(drc["failed_items"]) is int
        ):
            _check_drc_evidence(reopened, drc)
            if drc["classification"] == "PASSED" and drc["passed"] is True:
                check["verdict"] = ledger.DONE
            elif ledger.expected_unrouted(drc):
                check["verdict"] = ledger.LAYOUT_DONE
    except (KeyError, TypeError, AttributeError, ValueError, OSError) as exc:
        check.update(verdict="FAILED_READBACK", readback_issue=str(exc))
        if info := diagnostic(exc):
            check.setdefault("diagnostic", info)
    return check


def apply_local_layout(approval_file: Path) -> Row:
    raw = human_signer.read_approval_file(approval_file)
    bundle = _parse(raw)
    doc = bundle.get("manifest")
    if not isinstance(doc, dict) or doc.get("kind") != "batch":
        raise ValueError("需要独立签署的本地批量移动审批")
    # 验签之后才解引用源路径；按冻结约束重算并在 SQLite 占用事务内重新验签。
    if doc.get("domain") == lab_approval.MODEL_DOMAIN:
        if set(bundle) != {"manifest", "model_approval"} or _canonical(bundle) != raw:
            raise ValueError("模型布局授权格式不符")
        lab_approval.verify_layout(_canonical(bundle["model_approval"]), doc)
    else:
        human_signer.verify_human_approval(raw, doc)
    base = doc["baseline"]
    path = Path(base["host_archive_path"]).resolve(strict=True)
    target = Path(base["local_project_path"])
    sheet = human_signer.sheet_only(doc)
    if sheet:
        plan = _sheet_plan(
            path, doc["options"]["sheet_request"], target.parent.parent.name, target.stem
        )
    elif "catalog" in base:
        from .catalog_sheet import rebuild

        plan = rebuild(doc)
    else:
        plan = _plan(
            path,
            _generate(path, doc["options"]),
            target.parent.parent.name,
            target.stem,
            readback_limits=base.get("readback_limits"),
            writeback_receipt=base.get("writeback", {}).get("receipt_id"),
            writeback_target=target if ledger.first_writeback(doc) else None,
            pin_sync=base.get("pin_sync"),
            relayout="relayout" in base.get("writeback", {}),
            refresh_index=target if "prior_archive_sha256" in base.get("writeback", {}) else None,
        )
    if "writeback" in base:
        check_available(doc)
        _backend().ensure_closed(target)
    with execution("batch", plan, raw) as run:
        folder = _folder()
        backend = _backend()
        if "writeback" in base:
            with run.write(backend, "bind_local_project"):
                ref = backend.bind_local_project(friendly_name=plan.receiver_friendly_name)
        else:
            with run.write(backend, "create_local_copy"):
                ref = backend.create_local_copy(friendly_name=plan.receiver_friendly_name)
        run.bind(ref)
        before = backend.read_snapshot(copy_ref=ref, final=False)
        archive_file(folder / "before.epro2", before.archive_bytes or b"")
        archive_file(
            folder / "before_netlists.json",
            _canonical([before.schematic_netlist, before.pcb_netlist]),
        )
        run.observe(before, final=False)
        if "detach" in base.get("catalog", {}):
            from .catalog_sheet import DETACH

            with run.write(backend, DETACH):
                backend.detach_catalog_definition(copy_ref=ref, before=before)
        elif "catalog" in base:
            with run.write(backend, "document_module_and_save"):
                backend.document_module_and_save(copy_ref=ref, before=before)
        elif not sheet:
            with run.write(backend, "apply_batch_moves_and_save"):
                backend.apply_batch_moves_and_save(
                    copy_ref=ref,
                    moves=run.plan.moves,
                    silk_moves=run.plan.silkscreen_moves,
                    before=before,
                )
        reopened = backend.read_snapshot(copy_ref=ref, final=True)
        archive = folder / "reopened.epro2"
        archive_file(archive, reopened.archive_bytes or b"")
        check = _verify_reopened(run, reopened, archive)
        verdict = check["verdict"]
        receipt = dict(
            ok=verdict in ledger.VERIFIED,
            verdict=verdict,
            drc_passed=verdict == ledger.DONE,
            production_reuse_allowed=False,
            plan_id=plan.plan_id,
            plan_digest=doc["plan_hash"],
            approval=run.evidence,
            copy_ref=asdict(ref),
            local_project_path=plan.local_path,
            source_archive_sha256=base["host_archive_sha256"],
            verification=check,
            **({"continuation": base["continuation"]} if "continuation" in base else {}),
            before_archive_sha256=run.previous["archive_sha256"],
            reopened_archive_sha256=sha256(reopened.archive_bytes or b"").hexdigest(),
            receipt_file=str(folder / "receipt.json"),
        )
        if verdict == ledger.LAYOUT_DONE:
            receipt["next_action"] = "人工布线并复验 DRC"
        run.finish(receipt, folder / "receipt.json")
        return receipt
