"""受控隔离副本的批量 PCB 器件移动、保存与独立重开读回适配器。

仅限 SafeExecutor 调用：
- 仅使用固定官方 JS 模板，严禁透传调用方脚本；
- 所有写入必须发生在独立新副本（project_uuid != source_project_uuid）；
- 写入后自动退出会话，由调用方在全新独立 CLI 会话中重新打开并读回验证。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from . import _live_scope as live
from .board_ingest import extract_generic_board_from_snapshot
from .capture import _archive, _read
from .client import Client, _blank_session, _mode, _object, _owned, _scratch, _value
from .offline import _match_live_board, _read_netlist, code_size
from .schematic import inspect_export
from .write_permit import require_write

_UUID_RE = re.compile(r"^[0-9a-f]{16,32}$")


@dataclass(frozen=True)
class BatchCopyRef:
    """已验证的独立工作副本身份引用。"""

    project_uuid: str
    friendly_name: str
    board_uuid: str
    pcb_doc_uuid: str
    account_uuid: str
    source_project_uuid: str
    schematic_uuid: str = ""
    page_uuids: tuple[str, ...] = ()


@dataclass(frozen=True)
class LiveComponentPose:
    """实时从嘉立创 PCB 画布读取的单器件位姿。"""

    unique_id: str
    primitive_id: str
    designator: str
    x_mil: float
    y_mil: float
    layer: int
    angle_deg: float
    locked: bool


@dataclass(frozen=True)
class BatchMoveTarget:
    """单器件批量移动目标（由 SafeExecutor 核验后下发）。"""

    unique_id: str
    primitive_id: str
    designator: str
    before_x_mil: float
    before_y_mil: float
    before_angle_deg: float
    target_x_mil: float
    target_y_mil: float
    target_angle_deg: float


@dataclass(frozen=True)
class LiveSilkscreenPose:
    """实时从嘉立创 PCB 画布读取的器件位号丝印（Designator ATTR）位姿。"""

    attr_id: str
    parent_pid: str
    designator: str
    x_mil: float
    y_mil: float
    angle_deg: float
    layer: int
    visible: bool


@dataclass(frozen=True)
class SilkscreenMoveTarget:
    """单个位号丝印的受控整理目标（与器件旋转彻底解耦）。"""

    attr_id: str
    parent_pid: str
    designator: str
    target_x_mil: float
    target_y_mil: float
    target_angle_deg: float


@dataclass(frozen=True)
class LiveBoardSnapshot:
    """独立会话中读取的整板实时快照（位姿 + 位号丝印 + PCB 网表 + 原生 DRC + 归档）。"""

    project_uuid: str
    friendly_name: str
    board_uuid: str
    pcb_doc_uuid: str
    account_uuid: str
    poses: tuple[LiveComponentPose, ...]
    pcb_netlist: dict[str, Any]
    drc_summary: dict[str, Any] | None
    archive_bytes: bytes | None
    silk_poses: tuple[LiveSilkscreenPose, ...] = ()
    schematic_netlist: dict[str, Any] | None = None
    schematic_uuid: str = ""
    page_uuids: tuple[str, ...] = ()
    drc_details: dict[str, Any] | None = None


_CLONE_COPY_JS = live.IMPORT_SOURCE

_POSES = """
    check(id !== args.source,"严禁触碰源工程");
    const pose = x => [
        x.getState_UniqueId(),x.getState_PrimitiveId(),x.getState_Designator(),
        x.getState_X(),x.getState_Y(),x.getState_Layer(),
        x.getState_Rotation(),x.getState_PrimitiveLock()
    ];
    const readPoses = async () => (await eda.pcb_PrimitiveComponent.getAll()).map(pose)
        .sort((a,b) => a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0);
    const silkPose = a => [a.getState_PrimitiveId(),a.getState_ParentPrimitiveId(),
        a.getState_Value(),a.getState_X(),a.getState_Y(),a.getState_Rotation(),
        a.getState_Layer(),a.getState_ValueVisible()];
    const silk = async () => (await eda.pcb_PrimitiveAttribute.getAll())
        .filter(a => a.getState_Key() === "Designator").map(silkPose)
        .sort((a,b) => a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0);
"""
_SCOPE_AND_POSES_JS = live.SCOPE + _POSES

_SNAPSHOT = (
    """
    const sch = await readSchematic();
    await activate(args.pcbDocUuid,3);
    const live = await readPoses();
    const pcbNetRaw = await eda.pcb_Net.getNetlist("JLCEDA");
    const silkLive = await silk();
    let summary = null, details = null;
    if (args.includeDrc) {
"""
    + live.DRC
    + """
        summary = drcSummary;
        details = drcDetails;
    }
    const encoded = args.includeArchive ? await archive() : "";
    await active(args.pcbDocUuid,3);
    return {ok:true,live,silkLive,pcbNetRaw,drcSummary:summary,drcDetails:details,sch,encoded};
"""
    + live.END
)
_READ_SNAPSHOT_JS = _SCOPE_AND_POSES_JS + _SNAPSHOT

_BATCH_MOVE_AND_SAVE_JS = (
    _SCOPE_AND_POSES_JS
    + live.SAVE_PCB
    + """
await activate(args.pcbDocUuid,3);
check(await sha256(await (await exportFile(id)).arrayBuffer()) === args.archiveSha256,
    "临写时副本归档与批准版本不符");
const netlist = await eda.pcb_Net.getNetlist("JLCEDA");
check(typeof netlist === "string" &&
    await sha256(new TextEncoder().encode(netlist)) === args.rawNetlistSha256,
    "临写时网表漂移");
check(JSON.stringify(await silk()) === JSON.stringify(args.expectedSilk),
    "临写时丝印或归属变化");
const live = await readPoses();
deadline();
const tol = Number(args.tolMil ?? 0.05);
const angTol = Number(args.tolDeg ?? 0.05);
const normAng = a => {
    let r = ((Number(a) % 360) + 360) % 360;
    if (Math.abs(r - 360) < 1e-6) r = 0;
    return r;
};
const angDiff = (a, b) => {
    const d = Math.abs(normAng(a) - normAng(b));
    return Math.min(d, 360 - d);
};

// 1. 临写前全板快照比对，防止写前状态发生意外漂移
if (live.length !== args.expectedBeforePoses.length) {
    return { ok: false, stage: "临写前器件总数变化", liveCount: live.length };
}
const liveByPid = new Map();
for (let i = 0; i < live.length; i++) {
    const cur = live[i];
    const exp = args.expectedBeforePoses[i];
    if (
        ![cur[3],cur[4],cur[5],cur[6]].every(Number.isFinite) ||
        cur[0] !== exp[0] ||
        cur[1] !== exp[1] ||
        cur[2] !== exp[2] ||
        Math.abs(cur[3] - exp[3]) > tol ||
        Math.abs(cur[4] - exp[4]) > tol ||
        cur[5] !== exp[5] ||
        angDiff(cur[6], exp[6]) > angTol ||
        cur[7] !== exp[7]
    ) {
        return { ok: false, stage: "临写前全板状态变化", designator: cur[2], cur, exp };
    }
    liveByPid.set(cur[1], cur);
}

// 2. 逐件预校验目标器件未锁定且起点完全匹配
for (const mv of args.moves) {
    const cur = liveByPid.get(mv.primitive_id);
    if (!cur || cur[0] !== mv.unique_id || cur[2] !== mv.designator) {
        return { ok: false, stage: "目标器件身份不匹配", designator: mv.designator };
    }
    if (cur[7] === true) {
        return { ok: false, stage: "目标器件已锁定", designator: mv.designator };
    }
    if (
        Math.abs(cur[3] - mv.before_x_mil) > tol ||
        Math.abs(cur[4] - mv.before_y_mil) > tol ||
        angDiff(cur[6], mv.before_angle_deg) > angTol
    ) {
        return { ok: false, stage: "目标写前位姿不匹配", designator: mv.designator, cur };
    }
}

// 3. 逐件批量执行 modify，并即刻校验返回值
const applied = [];
for (const mv of args.moves) {
    const patch = { x: Number(mv.target_x_mil), y: Number(mv.target_y_mil) };
    if (angDiff(mv.before_angle_deg, mv.target_angle_deg) > angTol) {
        patch.rotation = Number(mv.target_angle_deg);
    }
    await active(args.pcbDocUuid,3);
    const now = pose(await eda.pcb_PrimitiveComponent.get(mv.primitive_id));
    check(JSON.stringify(now) === JSON.stringify(liveByPid.get(mv.primitive_id)),
          "逐件临写时位姿或身份已变化");
    deadline();
    const res = await eda.pcb_PrimitiveComponent.modify(mv.primitive_id, patch);
    if (res?.getState_PrimitiveId() !== mv.primitive_id || res.getState_UniqueId() !== mv.unique_id) {
        return { ok: false, stage: "器件写入未确认", designator: mv.designator, appliedCount: applied.length };
    }
    const rx = Number(res.getState_X());
    const ry = Number(res.getState_Y());
    const ra = Number(res.getState_Rotation());
    if (
        ![rx,ry,ra].every(Number.isFinite) ||
        Math.abs(rx - mv.target_x_mil) > tol ||
        Math.abs(ry - mv.target_y_mil) > tol ||
        angDiff(ra, mv.target_angle_deg) > angTol
    ) {
        return {
            ok: false,
            stage: "写后读回未命中目标",
            designator: mv.designator,
            got: [rx, ry, ra],
            expected: [mv.target_x_mil, mv.target_y_mil, mv.target_angle_deg]
        };
    }
    applied.push(mv.designator);
}

const silkApplied = [];
for (const sm of args.silkMoves) {
    await active(args.pcbDocUuid,3);
    const rows = (await silk()).filter(r => r[0] === sm.attr_id);
    check(rows.length === 1 && rows[0][1] === sm.parent_pid && rows[0][2] === sm.designator &&
        rows[0][7] === true, "丝印属性未唯一绑定到目标器件");
    deadline();
    const attr = await eda.pcb_PrimitiveAttribute.modify(sm.attr_id, {
        x:sm.target_x_mil, y:sm.target_y_mil, rotation:sm.target_angle_deg
    });
    check(attr?.getState_PrimitiveId() === sm.attr_id &&
        attr.getState_ParentPrimitiveId() === sm.parent_pid &&
        Math.abs(attr.getState_X()-sm.target_x_mil) <= tol &&
        Math.abs(attr.getState_Y()-sm.target_y_mil) <= tol &&
        angDiff(attr.getState_Rotation(),sm.target_angle_deg) <= angTol,"丝印修改未确认");
    silkApplied.push(sm.designator);
}
await savePcb();
const afterLive = await readPoses();
return {ok:true,appliedCount:applied.length,silkAppliedCount:silkApplied.length,afterLive};
"""
    + live.END
)


def _scope(copy_ref: BatchCopyRef) -> dict[str, object]:
    return dict(
        projectUuid=copy_ref.project_uuid,
        source=copy_ref.source_project_uuid,
        friendlyName=copy_ref.friendly_name,
        accountUuid=copy_ref.account_uuid,
        boardUuid=copy_ref.board_uuid,
        pcbDocUuid=copy_ref.pcb_doc_uuid,
        schematicUuid=copy_ref.schematic_uuid,
        pageUuids=copy_ref.page_uuids,
    )


def _valid_pose(item: object) -> bool:
    return (
        isinstance(item, list)
        and len(item) == 8
        and all(isinstance(v, str) and v and v == v.strip() for v in item[:3])
        and all(type(v) in (float, int) and math.isfinite(v) for v in item[3:7])
        and isinstance(item[7], bool)
    )


def _check_uuid(val: str, label: str) -> None:
    if not _UUID_RE.fullmatch(val):
        raise ValueError(f"{label} 格式无效：{val!r}")


def _parse_poses(raw: object) -> tuple[LiveComponentPose, ...]:
    if not isinstance(raw, list):
        raise ValueError("实时位姿列表无效")
    result: list[LiveComponentPose] = []
    for item in raw:
        if not _valid_pose(item) or type(item[5]) is not int:
            raise ValueError("实时位姿项结构异常")
        result.append(
            LiveComponentPose(
                unique_id=str(item[0]),
                primitive_id=str(item[1]),
                designator=str(item[2]),
                x_mil=float(item[3]),
                y_mil=float(item[4]),
                layer=int(item[5]),
                angle_deg=float(item[6]) % 360,
                locked=bool(item[7]),
            )
        )
    if len({p.unique_id for p in result}) != len(result) or len(
        {p.primitive_id for p in result}
    ) != len(result):
        raise ValueError("实时器件 UID 或图元重复")
    return tuple(result)


def _parse_pcb_netlist(raw: object) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        return _read_netlist(raw.encode("utf-8"))
    raise ValueError("PCB 网表返回格式无效")


def _encode_poses(poses: tuple[LiveComponentPose, ...]) -> list[list[Any]]:
    return [
        [
            p.unique_id,
            p.primitive_id,
            p.designator,
            p.x_mil,
            p.y_mil,
            p.layer,
            p.angle_deg,
            p.locked,
        ]
        for p in poses
    ]


def clone_project_copy(
    client: Client,
    root: Path,
    *,
    source_project_uuid: str,
    friendly_name: str,
    slug: str,
    forbidden_uuids: frozenset[str] = frozenset(),
) -> BatchCopyRef:
    """只读导出源工程并在个人空间导入全新独立副本，绝不修改源工程。"""
    permit = require_write(client, "clone_project_copy")
    _check_uuid(source_project_uuid, "source_project_uuid")
    if _mode(client) != "ONLINE":
        raise ValueError("仅支持已登录的 ONLINE 嘉立创专业版客户端")
    if not friendly_name.strip() or not slug.strip():
        raise ValueError("独立副本名称与短标识不能为空")

    args: dict[str, object] = {
        "version": client.version,
        "sourceProjectUuid": source_project_uuid,
        "friendlyName": friendly_name.strip(),
        "slug": slug.strip(),
        "accountUuid": permit.baseline["account_uuid"],
        "sourceArchiveSha256": permit.baseline["source_archive_sha256"],
        "expiresMs": permit.expires_ms,
    }
    with (
        TemporaryDirectory(dir=_scratch(root), prefix="副本导入-") as tmp,
        _blank_session(client) as session,
    ):
        path = Path(tmp) / "clone_copy.js"
        reply = _read(client, session, path, _CLONE_COPY_JS, args)

        binding = live.bind_import(reply, permit.register, friendly_name.strip(), slug.strip())
        reply = _read(client, session, path, live.BIND, binding)
    new_uuid = str(reply["projectUuid"])
    board_uuid = str(reply["boardUuid"])
    pcb_uuid = str(reply["pcbDocUuid"])
    account_uuid = str(reply["accountUuid"])
    pages = reply["pageUuidByName"]
    if not isinstance(pages, dict) or not pages:
        raise ValueError("副本图页身份缺失")
    _check_uuid(new_uuid, "new_project_uuid")
    _check_uuid(board_uuid, "board_uuid")
    _check_uuid(pcb_uuid, "pcb_doc_uuid")
    if new_uuid == source_project_uuid or new_uuid in forbidden_uuids:
        raise ValueError(f"新副本 UUID 触发红线保护冲突：{new_uuid}")

    return BatchCopyRef(
        project_uuid=new_uuid,
        friendly_name=str(reply["friendlyName"]),
        schematic_uuid=str(reply["schematicUuid"]),
        page_uuids=tuple(sorted(pages.values())),
        board_uuid=board_uuid,
        pcb_doc_uuid=pcb_uuid,
        account_uuid=account_uuid,
        source_project_uuid=source_project_uuid,
    )


def _parse_silk_poses(raw: object) -> tuple[LiveSilkscreenPose, ...]:
    if not isinstance(raw, list):
        raise ValueError("丝印证据缺失")
    out: list[LiveSilkscreenPose] = []
    for item in raw:
        if not _valid_pose(item) or type(item[6]) is not int:
            raise ValueError("丝印属性证据不完整")
        out.append(
            LiveSilkscreenPose(
                attr_id=str(item[0]),
                parent_pid=str(item[1]),
                designator=str(item[2]),
                x_mil=float(item[3]),
                y_mil=float(item[4]),
                angle_deg=float(item[5]) % 360,
                layer=int(item[6]),
                visible=bool(item[7]),
            )
        )
    if len({p.attr_id for p in out}) != len(out):
        raise ValueError("丝印属性标识重复")
    return tuple(out)


def read_copy_snapshot(
    client: Client,
    root: Path,
    *,
    copy_ref: BatchCopyRef,
    include_archive: bool = True,
    include_drc: bool = True,
    limit: int = 64 << 20,
) -> LiveBoardSnapshot:
    """在独立隔离会话中只读打开副本，采集全板位姿、PCB 网表、原生 DRC 与归档。"""
    if copy_ref.project_uuid == copy_ref.source_project_uuid:
        raise ValueError("禁止直接以源工程作为写后复验目标")
    _check_uuid(copy_ref.project_uuid, "project_uuid")
    _check_uuid(copy_ref.board_uuid, "board_uuid")
    _check_uuid(copy_ref.pcb_doc_uuid, "pcb_doc_uuid")

    args = {**_scope(copy_ref), "includeDrc": include_drc, "includeArchive": include_archive}
    with (
        TemporaryDirectory(dir=_scratch(root), prefix="副本快照-") as tmp,
        _blank_session(client) as session,
    ):
        snap = _read(client, session, Path(tmp) / "snapshot.js", _READ_SNAPSHOT_JS, args)
    return _decode_snapshot(copy_ref, snap, include_archive, limit)


_EMPTY_PAD = {
    "": {"name": "", "number": "", "net": "", "pinClass": "", "pinDifferentialPairClass": ""}
}


def _normalize_mounting_holes(
    pcb: dict[str, Any],
    sch: dict[str, Any],
    poses: tuple[LiveComponentPose, ...],
    archive: bytes,
    pcb_uuid: str,
    limit: int,
) -> None:
    """仅将同次归档、图板身份和实测位姿共同确认的纯机械孔占位投影为空引脚表。"""
    components = pcb.get("components")
    if not isinstance(components, dict):
        return
    pending = {
        uid: c
        for uid, c in components.items()
        if isinstance(c, dict) and c.get("pinInfoMap") == _EMPTY_PAD
    }
    if not pending:
        return
    snapshot = inspect_export(archive, max_bytes=limit)
    board = extract_generic_board_from_snapshot(
        snapshot, archive_sha256=snapshot.archive_sha256, target_pcb_uuid=pcb_uuid
    )
    by_uid = {p.unique_id: p for p in poses}
    for uid, component in pending.items():
        pose = by_uid.get(uid)
        matches = [c for c in board["components"] if c.get("uid") == uid]
        symbol = sch["components"].get(uid)
        props = component.get("props")
        if not pose or len(matches) != 1 or not isinstance(symbol, dict):
            continue
        part = matches[0]
        pads = part.get("pads")
        if (
            part.get("fp_verified") is not True
            or part.get("fp_reference_conflict")
            or part.get("pid") != pose.primitive_id
            or part.get("des") != pose.designator
            or part.get("pin_nets") != {"": ""}
            or not pads
            or not all(
                p.get("mechanical_only") is True
                and p.get("net") == ""
                and not p.get("net_conflict")
                for p in pads
            )
            or symbol.get("pinInfoMap") != {}
            or not isinstance(props, dict)
            or not isinstance(symbol.get("props"), dict)
        ):
            continue
        identity = {
            "Unique ID": uid,
            "Designator": pose.designator,
            "Device": props.get("Device"),
            "Footprint": part.get("fp_uuid"),
            "Add into BOM": "no",
        }
        if all(
            isinstance(v, str) and v.strip() and props.get(k) == symbol["props"].get(k) == v
            for k, v in identity.items()
        ):
            component["pinInfoMap"] = {}


def _decode_snapshot(
    copy_ref: BatchCopyRef, snap: dict[str, object], include_archive: bool, limit: int
) -> LiveBoardSnapshot:
    archive_bytes = _archive(snap, limit) if include_archive else None
    poses = _parse_poses(snap.get("live"))
    raw = snap.get("pcbNetRaw")
    if not isinstance(raw, str):
        raise ValueError("缺少完整的主板网表或器件清单")
    netlist = _read_netlist(raw.encode("utf-8"))
    schematic = live.sch_netlist(snap.get("sch"))
    if archive_bytes:
        _normalize_mounting_holes(
            netlist, schematic, poses, archive_bytes, copy_ref.pcb_doc_uuid, limit
        )
    _match_live_board(netlist, [{"unique_id": p.unique_id} for p in poses])
    drc_raw = snap.get("drcSummary")
    drc_summary = dict(drc_raw) if isinstance(drc_raw, dict) else None
    details = snap.get("drcDetails")
    return LiveBoardSnapshot(
        project_uuid=copy_ref.project_uuid,
        friendly_name=copy_ref.friendly_name,
        board_uuid=copy_ref.board_uuid,
        pcb_doc_uuid=copy_ref.pcb_doc_uuid,
        account_uuid=copy_ref.account_uuid,
        poses=poses,
        pcb_netlist=netlist,
        schematic_netlist=schematic,
        schematic_uuid=copy_ref.schematic_uuid,
        page_uuids=copy_ref.page_uuids,
        drc_summary=drc_summary,
        drc_details=dict(details) if isinstance(details, dict) else None,
        archive_bytes=archive_bytes,
        silk_poses=_parse_silk_poses(snap.get("silkLive")),
    )


def apply_batch_moves_and_save(
    client: Client,
    root: Path,
    *,
    copy_ref: BatchCopyRef,
    moves: tuple[BatchMoveTarget, ...],
    expected_before_poses: tuple[LiveComponentPose, ...],
    expires_ms: int,
    silk_moves: tuple[SilkscreenMoveTarget, ...] = (),
    tol_mil: float = 0.05,
    tol_deg: float = 0.05,
) -> tuple[LiveComponentPose, ...]:
    """在独立隔离副本中执行全板写前核验、逐件批量移动（含可选位号丝印整理）并单次保存，退出后关闭会话。"""
    permit = require_write(client, "apply_batch_moves_and_save")
    baseline = permit.baseline
    if expires_ms != permit.expires_ms or copy_ref.account_uuid != baseline["account_uuid"]:
        raise ValueError("批量移动账号或有效期超出许可")
    if not 0 <= tol_mil <= 0.05 or not 0 <= tol_deg <= 0.05:
        raise ValueError("位姿容差超出范围")
    if copy_ref.project_uuid == copy_ref.source_project_uuid:
        raise ValueError("红线拦截：严禁在源工程上执行写入")
    if _mode(client) != "ONLINE":
        raise ValueError("仅支持 ONLINE 模式下执行受控写入")
    if not moves and not silk_moves:
        raise ValueError("批量移动与丝印整理列表不能同时为空")

    args: dict[str, Any] = {
        **_scope(copy_ref),
        "archiveSha256": baseline["archive_sha256"],
        "expiresMs": int(expires_ms),
        "tolMil": float(tol_mil),
        "tolDeg": float(tol_deg),
        "expectedBeforePoses": _encode_poses(expected_before_poses),
        "moves": [asdict(m) for m in moves],
        "silkMoves": [asdict(s) for s in silk_moves],
    }

    with (
        TemporaryDirectory(dir=_scratch(root), prefix="批量移动-") as tmp,
        _blank_session(client) as session,
    ):
        path = Path(tmp) / "batch_move.js"
        snap = _read(client, session, path, _READ_SNAPSHOT_JS, _scope(copy_ref))
        net = snap.get("pcbNetRaw")
        if not isinstance(net, str):
            raise ValueError("缺少写前主板网表")
        poses = _parse_poses(snap.get("live"))
        silk = _parse_silk_poses(snap.get("silkLive"))
        for key, value in (
            ("pcb_netlist_sha256", _parse_pcb_netlist(net)),
            ("poses_sha256", [asdict(p) for p in sorted(poses, key=lambda p: p.unique_id)]),
            ("silk_sha256", [asdict(p) for p in sorted(silk, key=lambda p: p.attr_id)]),
        ):
            payload = json.dumps(
                value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
            )
            if hashlib.sha256(payload.encode()).hexdigest() != baseline[key]:
                raise ValueError("临写网表或丝印属性与审批版本不符")
        args["rawNetlistSha256"] = hashlib.sha256(net.encode()).hexdigest()
        args["expectedSilk"] = snap["silkLive"]

        script = (
            "const args = " + json.dumps(args, allow_nan=False) + "\n" + _BATCH_MOVE_AND_SAVE_JS
        )
        code_size(script)
        path.write_bytes(script.encode("utf-8"))
        sid, render = session
        _owned(client, sid, render)
        reply = _object(_value(client, "invoke", "--session", sid, "--code-file", path.as_posix()))
        if reply.get("ok") is not True:
            stage = reply.get("stage", "未知阶段")
            raise ValueError(f"批量写入未确认（{stage}），请立即只读对账，严禁自动重试：{reply}")
        if reply.get("appliedCount") != len(moves) or reply.get("silkAppliedCount") != len(
            silk_moves
        ):
            raise ValueError("批量移动回执件数异常")
        return _parse_poses(reply.get("afterLive"))
