"""受控真机原理图/ECO 执行包装器：写前整目录备份、互斥锁、独立 CLI 会话执行、落盘与重开回读。"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from eda_agent.eda_adapter import client
from eda_agent.eda_adapter import online_project as projects
from eda_agent.eda_adapter._live_scope import WAIT_LOCAL_DATA
from eda_agent.eda_adapter.batch_local import LocalBatchBackend
from eda_agent.eda_adapter.client import _object, _value
from eda_agent.eda_adapter.offline import code_size

from .local_skill import Row, get, parse_switches, put, snapshot
from .local_write import backup, exclusive, require_disk

if TYPE_CHECKING:
    from eda_agent.eda_adapter.schematic import SchematicSnapshot

_READY_WAIT_JS = (
    "try {\n"
    + WAIT_LOCAL_DATA
    + """
    {
        const p = eda.dmt_Project;
        if (!await p.waitForReady(undefined,10000)) throw Error("工程树就绪超时");
        const current = await p.getCurrentProjectInfo();
        if (!current?.uuid) throw Error("本地工程身份未就绪");
        const boards = await eda.dmt_Board.getAllBoardsInfo();
        if (!Array.isArray(boards) || !boards[0]?.schematic?.page?.length)
            throw Error("主板或原理图页未就绪");
    }
"""
)
_READY_END_JS = """
} catch (e) {
    return { ok: false, error: String(e?.message || e).slice(0, 500) };
}
"""


_RESYNC_PCB_JS = (
    _READY_WAIT_JS
    + """
const __boards2 = await eda.dmt_Board.getAllBoardsInfo();
const __proj2 = await eda.dmt_Project.getCurrentProjectInfo();
if (!Array.isArray(__boards2) || !__boards2.length || !__boards2[0].pcb?.uuid) {
    throw new Error("补同步缺少有效 PCB 文档");
}
const __pcbTab2 = await eda.dmt_EditorControl.openDocument(__boards2[0].pcb.uuid);
if (!__pcbTab2 || !(await eda.dmt_EditorControl.waitForDocumentReady(__pcbTab2, 15000))) {
    throw new Error("补同步打开 PCB 超时");
}
await eda.dmt_EditorControl.activateDocument(__pcbTab2);
if ((await eda.pcb_Document.importChanges(__boards2[0].schematic.uuid, true)) !== true) {
    throw new Error("新会话补同步 PCB 失败");
}
await new Promise(r => setTimeout(r, 600));
if ((await eda.pcb_Document.save()) !== true) {
    throw new Error("补同步 PCB 保存失败");
}
await eda.sch_SourceDocument.waitForPersistReady({ projectId: __proj2.uuid, timeoutMs: 15000 });
return { ok: true, resynced: true };
"""
    + _READY_END_JS
)


def _preflight_session(
    client_ref: client.Client,
    run: Path,
    target: Path,
    session: tuple[str, int],
    *,
    label: str = "session-ready",
) -> None:
    """先在同一无界面会话只读核实就绪和身份。失败时没有发送修改脚本。"""
    sid, render = session
    projects._assert_owner(client_ref, target, sid, render, fresh=True)
    probe = run / f"{label}.js"
    probe.write_text(
        _READY_WAIT_JS
        + """
        const project = await eda.dmt_Project.getCurrentProjectInfo();
        return {ok:true, projectUuid:project.uuid};
        """
        + _READY_END_JS,
        encoding="utf-8",
    )
    result = _object(
        _value(client_ref, "invoke", "--session", sid, "--code-file", probe.as_posix())
    )
    put(run / f"{label}.json", result, new=True)
    if result.get("ok") is not True or result.get("projectUuid") not in projects.ids(target):
        raise ValueError(f"写前只读会话未就绪或目标不符：{result.get('error', '')}")
    projects._assert_owner(client_ref, target, sid, render, fresh=True)


def _eco_scan_sha(target: Path, archive: Path, env: Row) -> str | None:
    """复用实读时须有独立于计划文件的来源记录。旧回执证据不足则现场采集。"""
    live_path = archive.parent / "live.json"
    geometry = archive.parent.parent / "geometry.json"
    if archive.parent.name != "before" or not live_path.is_file() or not geometry.is_file():
        return None
    live = get(live_path)
    if (
        live.get("project_uuid") not in projects.ids(target)
        or not live.get("account_uuid")
        or live["account_uuid"] != env.get("account_uuid")
    ):
        raise ValueError("ECO 实读记录与目标工程或账号不符，请重新实读")
    return str(get(geometry).get("archive_sha256") or "") or None


def _eco_folder_design(snapshot: SchematicSnapshot) -> str:
    """比较分文件和导出包共有的主板、原理图、图页及器件封装定义。"""
    import json

    from eda_agent.eda_adapter.content import content_hash, design_digest, exact_decimal
    from eda_agent.eda_adapter.host_scope import host_pcbs
    from eda_agent.eda_adapter.records import Atom

    def page_hash(row: Atom) -> bytes:
        # 4.1.128 在分文件图页采用向上的 Y 轴，导出时换成向下。只换算已知几何字段。
        if row.deleted or row.data.get("yAxisDirection") != "up":
            return row.content_hash
        data: Row = dict(row.data)
        data.pop("yAxisDirection")
        for key in ("y", "centerY", "dotY1", "dotY2", "startY", "endY"):
            if type(data.get(key)) in (int, float):
                data[key] = -data[key]
        if isinstance(data.get("points"), list):
            data["points"] = [dict(p, y=-p["y"]) for p in data["points"]]
        body = json.loads(json.dumps(data, allow_nan=False), parse_float=exact_decimal)
        return content_hash(dict(row.header), body)

    (pcb,) = host_pcbs(snapshot.documents)
    return design_digest(
        (
            doc.head.content_hash,
            [
                page_hash(r) if doc.kind == "SCH_PAGE" else r.content_hash
                for r in (*doc.records, *doc.tombstones)
            ],
        )
        for doc in snapshot.documents
        if doc is pcb or doc.kind in {"SCH", "SCH_PAGE", "DEVICE", "FOOTPRINT"}
    )


def _check_eco_baseline(
    target: Path, plan: Row, before: Path, *, scan_sha: str | None = None
) -> Row:
    """比较计划来源和写前真实目标。容器时间戳不参与不同导出之间的设计比较。"""
    from .historical_source import _archive_host, folder_snapshot

    actual = _archive_host(before)
    if scan_sha is not None and actual.archive_sha256 != scan_sha:
        raise ValueError("ECO 缓存归档与原实读指纹不符，请重新实读")
    source = Path(plan["source_archive"]).resolve(strict=True)
    folder = source.suffix.lower() == ".eprj3"
    if folder and source != target:
        raise ValueError("ECO 计划来自其他本地工程，尚未写入")
    planned = folder_snapshot(source) if folder else _archive_host(source)
    # 仅对同一份计划输入检查原文件指纹，防止规划后被替换。
    if planned.archive_sha256 != plan["archive_sha256"]:
        raise ValueError("ECO 计划来源已变，请重新实读后重算")
    before_design = actual.design_digest
    if folder:
        matched = _eco_folder_design(planned) == _eco_folder_design(actual)
    else:
        matched = planned.design_digest == before_design
    if not matched:
        raise ValueError("ECO 计划与目标工程写前图板不一致，尚未写入，请按当前实读重算")
    # 有客户端双端网表时，再独立核查同次实读的保留引脚，防止几何解析掩盖真实连接。
    native = None
    live_path = before.parent / "live.json"
    live = get(live_path) if live_path.is_file() else {}
    if "schematic_netlist" in live or "pcb_netlist" in live:
        from .native_equivalence import verify_native

        changes = plan.get("preflight", {}).get("planned_net_changes", [])
        native = verify_native(live, planned_changes=frozenset((d, p) for d, p in changes))
        if not native["passed"]:
            sample = "、".join(
                f"{row['designator']}.{row['pin']} {row['pcb']} → {row['schematic']}"
                for row in native["diffs"][:6]
            )
            reason = sample or native.get("reason") or "缺少可核对的引脚"
            raise ValueError(f"ECO 写前原生网表冲突，尚未写入：{reason}")
    return dict(
        native=native,
        source_sha256=planned.archive_sha256,
        before_sha256=actual.archive_sha256,
        before_design=before_design,
        source_kind="folder" if folder else "archive",
        reused_scan=scan_sha is not None,
    )


def execute_script_with_backup_and_reopen(
    home: Path,
    run: Path,
    target_project: Path,
    script_path: Path,
    *,
    action_label: str,
    eco_plan: Row | None = None,
    placement_sha256: str | None = None,
    reusable_before_archive: Path | None = None,
    reusable_before_disk: dict[str, str] | None = None,
    include_reopen_drc: bool = True,
) -> Row:
    """在写前整目录备份与互斥锁保护下，通过独立 CLI 会话执行原生脚本并独立重开回读。

    - 拒绝接管或关闭 origin: user 用户窗口（通过 backend.ensure_closed 检查）；
    - 拒绝向当前绑定历史库执行工作板写入；
    - 写前整目录只读备份至 home/backups/<run>/，失败或结果不明可随时恢复；
    - 若已有同磁盘哈希的基线归档则直接复用（省去一轮写前开关工程）；
    - 重开后只写待验记录，保留锁，业务核验结束再由 finish_live_write 统一结案。
    """
    import shutil

    if action_label == "eco" and (
        not eco_plan
        or not eco_plan.get("validated")
        or eco_plan.get("blockers")
        or eco_plan.get("preflight", {}).get("passed") is not True
    ):
        raise ValueError("ECO 执行缺少已通过预检的计划")
    target = target_project.resolve(strict=True)
    if target.suffix.lower() != ".eprj3" or target.parent.name != target.stem:
        raise ValueError("真机受控执行仅支持同名目录中的本地 .eprj3 工程")
    if (home / "library.json").is_file() and target == Path(get(home / "library.json")["index"]):
        raise ValueError("不得通过工作板脚本直接修改已绑定的历史模块库")

    c = client.start_desktop_client()
    backend = LocalBatchBackend(c, home)
    env = backend.local_environment()

    with exclusive(home, target, run):
        backend.ensure_closed(target)
        before_disk = projects.folder_files(target.parent)
        if reusable_before_disk is not None and reusable_before_disk != before_disk:
            raise ValueError("执行前工程已变化，须按最新状态重算")
        put(run / "before-disk.json", before_disk)
        backup_dir = backup(home, target, run, before_disk)

        # 若已有磁盘指纹 100% 一致的基线归档，直接复用，免去一轮无头重开；否则现场只读采集
        reused_before = False
        before_component_count: int | None = None
        before_drc: Row | None = None
        scan_sha = None
        if action_label == "eco" and reusable_before_archive is not None:
            scan_sha = _eco_scan_sha(target, reusable_before_archive, env)
        if (
            reusable_before_archive is not None
            and reusable_before_archive.is_file()
            and reusable_before_disk is not None
            and reusable_before_disk == before_disk
            and (action_label != "eco" or scan_sha is not None)
        ):
            (run / "before").mkdir(exist_ok=True)
            dest_before = run / "before" / "board.epro2"
            if reusable_before_archive.resolve() != dest_before.resolve():
                shutil.copy2(reusable_before_archive, dest_before)
            source_live = reusable_before_archive.parent / "live.json"
            if source_live.is_file():
                saved = get(source_live)
                if saved.get("project_uuid") not in projects.ids(target) or saved.get(
                    "account_uuid"
                ) != env.get("account_uuid"):
                    raise ValueError("基线快照与指定工程或账号不符，须重新实读")
                if source_live.resolve() != (dest_before.parent / "live.json").resolve():
                    shutil.copy2(source_live, dest_before.parent / "live.json")
                before_component_count = len(saved.get("poses") or [])
                before_drc = saved.get("drc_summary")
            reused_before = True
        else:
            before_live = snapshot(
                backend, target, env, run / "before", include_drc=include_reopen_drc
            )
            before_component_count = len(before_live.poses)
            before_drc = before_live.drc_summary
            require_disk(target, before_disk)

        if action_label == "eco" and eco_plan is not None:
            check = _check_eco_baseline(
                target,
                eco_plan,
                run / "before" / "board.epro2",
                scan_sha=scan_sha if reused_before else None,
            )
            put(run / "eco-baseline.json", check, new=True)

        raw_js = script_path.read_text(encoding="utf-8")
        full_js = _READY_WAIT_JS + "\n" + raw_js + "\n" + _READY_END_JS
        code_size(full_js)
        wrapped_js = run / f"{action_label}.wrapped.js"
        wrapped_js.write_text(full_js, encoding="utf-8")

        with projects._own_project(c, target) as session:
            _preflight_session(c, run, target, session)
            sid, _ = session
            require_disk(target, before_disk)
            put(
                run / "native-write.json",
                dict(
                    action=action_label,
                    project=projects.ids(target)[1],
                    source=str(target),
                    account=env.get("account_uuid"),
                    drc_required=include_reopen_drc,
                    **({"placement_sha256": placement_sha256} if placement_sha256 else {}),
                ),
                new=True,
            )
            (run / "writing").touch(exist_ok=False)
            reply = _object(
                _value(c, "invoke", "--session", sid, "--code-file", wrapped_js.as_posix())
            )
        put(run / "invoke-reply.json", reply)
        if (
            not isinstance(reply, dict)
            or reply.get("ok") is not True
            or reply.get("rollback")
            or reply.get("committed") is False
        ):
            raise ValueError(f"真机脚本执行未确认：{reply}")

        # 4.1.128 同会话 SCH_Source 新增后首轮 importChanges 可能遗漏首颗新件信号脚，
        # 若脚本实测检出空网焊盘，则在独立新会话执行一次幂等 importChanges + save 补齐。
        if reply.get("synced") and reply.get("empty_pcb_pads"):
            resync_js = run / f"{action_label}.resync.js"
            resync_js.write_text(_RESYNC_PCB_JS, encoding="utf-8")
            with projects._own_project(c, target) as resync_sess:
                _preflight_session(c, run, target, resync_sess, label="resync-ready")
                r_sid, _ = resync_sess
                resync_reply = _object(
                    _value(c, "invoke", "--session", r_sid, "--code-file", resync_js.as_posix())
                )
            put(run / "resync-reply.json", resync_reply)
            if not isinstance(resync_reply, dict) or resync_reply.get("ok") is not True:
                raise ValueError(f"新会话 PCB 补同步失败：{resync_reply}")
            reply["fresh_session_resync"] = True

        after_disk = projects.folder_files(target.parent)
        put(run / "post.json", after_disk)

        # 独立新会话重开回读，确证落盘与实际图板结果
        try:
            reopened_live = snapshot(
                backend,
                target,
                env,
                run / "reopened",
                include_drc=include_reopen_drc,
                retain_incomplete_drc=True,
            )
        except Exception as exc:
            # 接口层的 TIMEOUT_UNKNOWN 也可能是其他写后异常。只标记独立读回时的真超时。
            if action_label == "pcb_place" and placement_sha256:
                from .placement_reconcile import is_reopen_timeout
                from .stage1_ledger import digest

                if is_reopen_timeout(exc):
                    put(
                        run / "reopen-timeout.json",
                        dict(
                            stage="reopen",
                            placement_sha256=placement_sha256,
                            post_sha256=digest(after_disk),
                        ),
                        new=True,
                    )
            raise
        if projects.folder_files(target.parent) != after_disk:
            raise ValueError("独立重开回读期间工程磁盘发生变化")

        receipt: Row = dict(
            ok=False,
            status="PENDING_VERIFICATION",
            project=projects.ids(target)[1],
            action=action_label,
            source=str(target),
            backup_dir=str(backup_dir),
            reused_before_snapshot=reused_before,
            before_archive=str(run / "before" / "board.epro2"),
            reopened_archive=str(run / "reopened" / "board.epro2"),
            before_component_count=before_component_count,
            reopened_component_count=len(reopened_live.poses),
            before_drc=before_drc,
            reopened_drc=reopened_live.drc_summary,
            invoke_reply=reply,
        )
        put(run / "pending-verification.json", receipt, new=True)
        return receipt


_PCB_PLACE_JS_TEMPLATE = """
const args = __ARGS_JSON__;
const check = (ok, msg) => { if (!ok) throw new Error(msg); };
const info = await eda.dmt_Project.getCurrentProjectInfo();
check(info && info.itemType === "Project", "未打开有效嘉立创工程");
const boards = await eda.dmt_Board.getAllBoardsInfo();
check(Array.isArray(boards) && boards.length > 0 && boards[0]?.pcb?.uuid, "缺少有效 PCB 文档");
const pcbUuid = boards[0].pcb.uuid;
const pcbTab = await eda.dmt_EditorControl.openDocument(pcbUuid);
check(pcbTab && await eda.dmt_EditorControl.waitForDocumentReady(pcbTab, 15000), "打开 PCB 文档超时");
await eda.dmt_EditorControl.activateDocument(pcbTab);

const allComps = await eda.pcb_PrimitiveComponent.getAll();
const byDes = new Map();
for (const c of allComps) {
    const d = String(c.getState_Designator() || "");
    if (d) byDes.set(d, c);
}

const moved = [];
for (const m of args.moves) {
    const comp = byDes.get(m.designator);
    check(comp, "PCB 中未找到器件：" + m.designator);
    check(!comp.getState_PrimitiveLock(), "器件已锁定，拒绝移动：" + m.designator);
    const pid = comp.getState_PrimitiveId();
    const curLayer = Number(comp.getState_Layer());
    const patch = { x: Number(m.x_mil), y: Number(m.y_mil), rotation: Number(m.angle_deg) };
    if (m.layer_id && Number(m.layer_id) !== curLayer) {
        patch.layer = Number(m.layer_id);
    }
    const updated = await eda.pcb_PrimitiveComponent.modify(pid, patch);
    check(updated, "修改器件位姿失败：" + m.designator);
    moved.push({
        designator: m.designator,
        x_mil: Number(updated.getState_X()),
        y_mil: Number(updated.getState_Y()),
        angle_deg: Number(updated.getState_Rotation()),
        layer_id: Number(updated.getState_Layer()),
    });
}

let silkMoved = 0;
if (Array.isArray(args.silk_moves) && args.silk_moves.length > 0) {
    const attrs = await eda.pcb_PrimitiveAttribute.getAll();
    const byAttrId = new Map();
    const byParentDes = new Map();
    for (const a of attrs) {
        if (String(a.getState_Key() || "") !== "Designator") continue;
        byAttrId.set(String(a.getState_PrimitiveId()), a);
        const parentId = String(a.getState_ParentPrimitiveId?.() || "");
        if (parentId) byParentDes.set(parentId, a);
    }
    const desToPid = new Map();
    for (const c of await eda.pcb_PrimitiveComponent.getAll()) {
        desToPid.set(String(c.getState_Designator() || ""), String(c.getState_PrimitiveId()));
    }
    for (const sm of args.silk_moves) {
        let attr = sm.attr_id ? byAttrId.get(String(sm.attr_id)) : null;
        if (!attr && sm.designator) {
            const pid = desToPid.get(String(sm.designator));
            if (pid) attr = byParentDes.get(pid) || null;
        }
        if (!attr || attr.getState_PrimitiveLock()) continue;
        const attrPatch = {
            x: Number(sm.target_x_mil),
            y: Number(sm.target_y_mil),
            rotation: Number(sm.target_angle_deg),
        };
        if (sm.font_size && Number(sm.font_size) > 0) {
            attrPatch.fontSize = Number(sm.font_size);
        }
        if (sm.stroke_width && Number(sm.stroke_width) > 0) {
            attrPatch.lineWidth = Number(sm.stroke_width);
        }
        await eda.pcb_PrimitiveAttribute.modify(attr.getState_PrimitiveId(), attrPatch);
        silkMoved += 1;
    }
}

check(await eda.pcb_Document.save() === true, "PCB 保存失败");
await eda.sch_SourceDocument.waitForPersistReady({ projectId: info.uuid, timeoutMs: 15000 });
return { ok: true, movedCount: moved.length, silkMovedCount: silkMoved, moved };
"""


def _normalize_pose_spec(spec: Any, current: Row) -> tuple[float, float, float, int]:
    cur_layer = 2 if str(current.get("side") or "top").lower() == "bottom" else 1
    if isinstance(spec, (list, tuple)) and len(spec) >= 3:
        return (
            float(spec[0]),
            float(spec[1]),
            float(spec[2]) % 360.0,
            int(spec[3]) if len(spec) >= 4 and spec[3] else cur_layer,
        )
    if isinstance(spec, dict):
        if "x_mm" in spec and "y_mm" in spec:
            x_mil = float(spec["x_mm"]) / 0.0254
            y_mil = float(spec["y_mm"]) / 0.0254
        else:
            raw_x = spec.get("x_mil") if spec.get("x_mil") is not None else spec.get("x")
            raw_y = spec.get("y_mil") if spec.get("y_mil") is not None else spec.get("y")
            x_mil = float(raw_x) if raw_x is not None else float(current["x"])
            y_mil = float(raw_y) if raw_y is not None else float(current["y"])
        raw_ang = (
            spec.get("angle_deg")
            if spec.get("angle_deg") is not None
            else (spec.get("rotation") if spec.get("rotation") is not None else spec.get("ang"))
        )
        ang = (float(raw_ang) if raw_ang is not None else float(current["ang"])) % 360.0
        side_raw = str(spec.get("side") or "").strip().lower()
        if side_raw in ("bottom", "bot", "back", "b"):
            layer_id = 2
        elif side_raw in ("top", "front", "t"):
            layer_id = 1
        elif spec.get("layer_id"):
            layer_id = int(spec["layer_id"])
        else:
            layer_id = cur_layer
        return x_mil, y_mil, ang, layer_id
    raise ValueError(f"无法识别的位姿规格：{spec!r}")


def top_conflicts(audit: Row) -> list[Row]:
    """每类先取最小净距，避免多个焊盘挤掉其他类型的冲突。"""
    from heapq import nsmallest

    samples: list[Row] = []
    extra: list[Row] = []
    for kind in (
        "body_overlaps",
        "pad_overlaps",
        "pad_body_overlaps",
        "oob_components",
        "package_clearances",
        "envelope_overlaps",
    ):
        hits = audit.get(kind) or []
        if not hits:
            continue
        details = (h if isinstance(h, dict) else {"designator": h} for h in hits)
        worst = nsmallest(3, details, key=lambda h: h.get("gap_mil") or 0)
        samples.append(dict(worst[0], kind=kind))
        extra.extend(dict(h, kind=kind) for h in worst[1:])
        if len(samples) == 3:
            return samples
    for issue in audit.get("commit_blockers") or []:
        if isinstance(issue, dict) and issue.get("kind") not in {s["kind"] for s in samples}:
            samples.append(issue)
            if len(samples) == 3:
                break
    return (samples + sorted(extra, key=lambda h: h.get("gap_mil") or 0))[:3]


def unverified_checks(row: Row) -> list[str]:
    """接口检查只覆盖最近板边的二维通道，无法确认实际配对件的插拔。"""
    pending = list(row.get("unverified") or row.get("gaps") or [])
    coverage = row.get("coverage") or {}
    mech = row.get("mechanical_3d") or row
    if (
        mech.get("collisions_3d", mech.get("collisions")) is None
        or mech.get("evidence_mode", mech.get("evidence")) == "TRANSFORM_ESTIMATE"
    ):
        pending.append("原生 3D 模型未验证")
    if (
        mech.get("missing_height_designators")
        or mech.get("unmodeled_designators")
        or mech.get("missing")
    ):
        pending.append("部分器件缺少模型或高度")
    # 只读事实报告已在 gaps 中逐项列出未覆盖的检查。
    if row.get("gerber_silk_clear") is None and coverage.get("silk") is not False:
        pending.append("Gerber 丝印未验证")
    if (not row.get("drc_summary") and coverage.get("drc") is not False) or row.get(
        "drc_classification"
    ) in ("MISSING", "INCOMPLETE", "NOT_REQUESTED"):
        pending.append("真机 DRC 未核实")
    pending.append("最近板边仅供估算，实际插拔方向与净空未验证，3D 无碰撞不代表可插拔")
    return list(dict.fromkeys(pending))


def mechanical_evidence(report: Row) -> Row:
    return {
        key: report[key]
        for key in (
            "evidence_mode",
            "collisions_3d",
            "missing_height_designators",
            "component_count",
            "unmodeled_designators",
            "connector_access",
            "height_violations",
            "keepout_violations",
            "error",
        )
        if key in report
    }


def execute_pcb_placement_and_reopen(
    home: Path,
    run: Path,
    target_project: Path,
    data: Row,
    *,
    reusable_before_archive: Path | None = None,
    reusable_before_disk: dict[str, str] | None = None,
) -> Row:
    """通用 PCB 布局写前预检、真机批量落盘、丝印整理与独立重开核验。"""
    import json
    from copy import deepcopy

    from eda_agent.historical_assets.project_parser import parse_layout_board
    from eda_agent.pcb_organizer.electrical_layout_audit import audit_electrical_layout
    from eda_agent.pcb_organizer.generic_board import (
        apply_component_pose,
        fixed_text_risk_delta,
        layout_geometry,
        organize_silkscreen,
    )
    from eda_agent.pcb_organizer.initial_layout import audit_initial_layout
    from eda_agent.pcb_organizer.layout_preview import render_layout_preview_svg
    from eda_agent.pcb_organizer.real_routing_trial import RealBoardTrialRouter
    from eda_agent.pcb_organizer.reserved_zones import (
        check_reserved_zones,
        render_zones_overlay_svg,
    )

    from .local_audit import return_path_review
    from .local_design import poses as board_poses
    from .write_verification import evaluate_layout_acceptance, finish_live_write

    switches = parse_switches(data)
    target = target_project.resolve(strict=True)
    raw_poses = data.get("poses")
    has_history = "reuse_run" in data or "reuse_runs" in data
    if switches["auto_fit"] and not has_history:
        raise ValueError("试排历史模块需给出 reuse_run 或已验证落图的 reopened_run")
    if not has_history and (not isinstance(raw_poses, dict) or not raw_poses):
        raise ValueError("place 动作需要非空的 poses 字典（位号 -> 位姿）")

    # 1. 获取当前最新基线归档（若磁盘指纹与已有 scan 一致则复用，否则现场无头抓取一次）
    before_disk = projects.folder_files(target.parent)
    if reusable_before_disk is not None and reusable_before_disk != before_disk:
        raise ValueError("布局前工程已变化，须按最新状态重算")
    before_archive = run / "before" / "board.epro2"
    reused_before = False
    if (
        reusable_before_archive is not None
        and reusable_before_archive.is_file()
        and reusable_before_disk is not None
        and reusable_before_disk == before_disk
    ):
        import shutil

        before_archive.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(reusable_before_archive, before_archive)
        source_live = reusable_before_archive.parent / "live.json"
        if source_live.is_file():
            shutil.copy2(source_live, before_archive.parent / "live.json")
        reused_before = True
    else:
        c_pre = client.start_desktop_client()
        backend_pre = LocalBatchBackend(c_pre, home)
        env_pre = backend_pre.local_environment()
        backend_pre.ensure_closed(target)
        snapshot(backend_pre, target, env_pre, run / "before", include_drc=False)

    board_before = layout_geometry(parse_layout_board(before_archive))
    comps_before = {str(c["des"]): c for c in board_before.get("components", [])}
    history_proofs: list[Row] = []
    if has_history:
        from .reuse_flow import merge_poses

        raw_poses, history_proofs = merge_poses(home, data, comps_before)
    assert isinstance(raw_poses, dict)
    if not raw_poses:
        raise ValueError("未选择需要调整的器件")
    fit_report = prepared_silk = None
    if switches["auto_fit"]:
        from .place_context import suggest

        raw_poses, fit_report, prepared_silk = suggest(
            home,
            data,
            board_before,
            raw_poses,
            history_proofs,
            switches,
        )
    planned_poses = dict(board_poses(board_before))
    moves_payload: list[Row] = []
    target_meta: dict[str, tuple[float, float, float, int]] = {}
    for des_raw, spec in raw_poses.items():
        des = str(des_raw)
        if des not in comps_before:
            raise ValueError(f"当前 PCB 中不存在位号：{des}")
        comp = comps_before[des]
        if comp.get("locked"):
            raise ValueError(f"器件 {des} 已锁定，禁止移动")
        x_mil, y_mil, ang, layer_id = _normalize_pose_spec(spec, comp)
        # 使用与原生脚本一致的精度，避免预检与重开核验比较不同目标。
        x_mil, y_mil, ang = round(x_mil, 3), round(y_mil, 3), round(ang, 3) % 360
        planned_poses[des] = (x_mil, y_mil, ang)
        target_meta[des] = (x_mil, y_mil, ang, layer_id)
        moves_payload.append(
            dict(
                designator=des,
                x_mil=x_mil,
                y_mil=y_mil,
                angle_deg=ang,
                layer_id=layer_id,
            )
        )

    # 2. 预检几何、预留区与自动丝印
    min_clr = float(data.get("min_clearance_mil", 15.0))
    margin = float(data.get("board_margin_mil", 12.0))
    before_svg = run / "before.svg"
    planned_svg = run / "planned.svg"
    render_layout_preview_svg(board_before, board_poses(board_before), before_svg)
    planned_components = []
    for comp in board_before["components"]:
        meta = target_meta.get(str(comp["des"]))
        planned_components.append(apply_component_pose(comp, *meta) if meta else deepcopy(comp))
    planned_board = dict(board_before, components=planned_components)
    render_layout_preview_svg(planned_board, planned_poses, planned_svg)
    silk_moves: list[Row] = []
    changed_labels: set[str] = set()
    silk_summary: Row | None = None
    if switches["auto_silk"]:
        # 局部布局只整理目标器件。其余位号仍参与避让，不回写锁定器件。
        fixed_labels = {
            ref
            for ref, comp in comps_before.items()
            if comp.get("locked") or (ref not in target_meta and not switches["all_labels"])
        }
        silk_out = prepared_silk or organize_silkscreen(
            planned_board,
            planned_poses,
            min_silk_gap_mil=float(data.get("min_silk_gap_mil", 14.0)),
            board_margin_mil=margin,
            allow_font_shrink=switches["allow_silk_font_shrink"],
            fixed_labels=fixed_labels,
        )
        silk_moves = [
            move
            for move in silk_out.get("silk_moves") or []
            if move["designator"] not in fixed_labels
        ]
        silk_poses_map = silk_out.get("silk_poses") or {}
        from eda_agent.pcb_organizer.generic_board import norm_angle, rot_pt

        for comp in planned_board.get("components", []):
            if str(comp["des"]) in fixed_labels:
                continue
            sp = silk_poses_map.get(str(comp["des"]))
            if sp and isinstance(comp.get("silkscreen"), dict):
                if any(
                    sp.get(key, comp["silkscreen"].get(key)) != comp["silkscreen"].get(key)
                    for key in ("x", "y", "angle", "font_size", "stroke_width")
                ):
                    changed_labels.add(str(comp["des"]))
                dx_s = float(sp["x"]) - float(comp["x"])
                dy_s = float(sp["y"]) - float(comp["y"])
                lx_s, ly_s = rot_pt(dx_s, dy_s, -float(comp["ang"]))
                comp["silkscreen"] = dict(
                    comp["silkscreen"],
                    x=sp["x"],
                    y=sp["y"],
                    angle=sp["angle"],
                    font_size=sp.get("font_size", comp["silkscreen"].get("font_size")),
                    stroke_width=sp.get("stroke_width", comp["silkscreen"].get("stroke_width")),
                    local_dx=round(lx_s, 4),
                    local_dy=round(ly_s, 4),
                    local_angle_offset=round(
                        norm_angle(float(sp["angle"]) - float(comp["ang"])), 4
                    ),
                )
        silk_summary = dict(
            scope="board" if switches["all_labels"] else "targets",
            fixed_count=len(fixed_labels),
            before_audit=silk_out.get("before_audit"),
            after_audit=silk_out.get("after_audit"),
            move_count=len(silk_moves),
        )
        put(run / "silk-plan.json", silk_summary)

    planned_audit = audit_initial_layout(
        planned_board, advisory=True, min_clearance_mil=min_clr, board_margin_mil=margin
    )
    put(run / "planned-audit.json", planned_audit)

    before_audit = audit_initial_layout(
        board_before, advisory=True, min_clearance_mil=min_clr, board_margin_mil=margin
    )
    put(run / "before-audit.json", before_audit)
    moved_refs = set(target_meta)

    planned_acceptance = evaluate_layout_acceptance(
        before_audit,
        planned_audit,
        moved_refs=moved_refs,
        changed_labels=changed_labels,
        allow_hard_warnings=switches["allow_hard_warnings"],
    )

    planned_electrical = audit_electrical_layout(planned_board, planned_poses)
    put(run / "planned-electrical-audit.json", planned_electrical)

    trial_pairs = list(data.get("trial_route_pairs") or [])
    planned_routing_trial: Row | None = None
    if trial_pairs:
        router_pre = RealBoardTrialRouter(
            planned_board,
            planned_poses,
            res_mil=float(data.get("trial_res_mil", 5.0)),
            reserved_zones=list(data.get("reserved_zones") or []),
        )
        planned_routing_trial = router_pre.negotiated_congestion_trial(trial_pairs)
        put(run / "planned-routing-trial.json", planned_routing_trial)

    zones_report: Row | None = None
    zones_svg: Path | None = None
    zones_list = list(data.get("reserved_zones") or []) if data.get("reserved_zones") else []
    if zones_list:
        zones_report = check_reserved_zones(planned_board, planned_poses, zones_list)
        put(run / "planned-zones.json", zones_report)
        zones_svg = run / "zones-overlay.svg"
        render_zones_overlay_svg(
            planned_board,
            board_poses(board_before),
            planned_poses,
            zones_report,
            zones_svg,
        )

    out: Row = dict(
        ok=True,
        action="place",
        run=run.name,
        source=str(target),
        target_count=len(moves_payload),
        before_svg=str(before_svg),
        planned_svg=str(planned_svg),
        zones_svg=str(zones_svg) if zones_svg else None,
        before_audit=before_audit,
        moved_refs=sorted(moved_refs),
        changed_labels=sorted(changed_labels),
        planned_audit=dict(
            planned_audit,
            connector_edge_passed=(planned_audit.get("connector_edge_check") or {}).get("passed"),
        ),
        **planned_acceptance,
        planned_electrical_audit=dict(
            electrical_passed=planned_electrical.get("electrical_passed"),
            summary=planned_electrical.get("summary"),
            findings=(planned_electrical.get("findings") or [])[:15],
        ),
        planned_return_paths=return_path_review(run, planned_board, "planned"),
        planned_routing_trial=planned_routing_trial,
        planned_zones=zones_report,
        silk_plan=silk_summary,
        executed=False,
    )

    out["placement"] = dict(poses=target_meta)
    if fit_report:
        out["placement"]["fit"] = fit_report
    if data.get("place_run"):
        from .local_design import record

        out["placement"]["based_on"] = data["place_run"]
        saved = get(record(home, str(data["place_run"])) / "layout-input.json")
        if (
            not fit_report
            and saved.get("fit")
            and saved["poses"] == {k: list(v) for k, v in target_meta.items()}
        ):
            out["placement"]["fit"] = saved["fit"]
    if history_proofs:
        out["history_reuse"] = dict(
            applied=False,
            module_count=len(history_proofs),
            footprint_reviews=[g.get("footprint_review") for g in history_proofs],
            verified_targets=[ref for g in history_proofs for ref in g["target_poses"]],
        )
    if zones_report and not zones_report["passed"]:
        out["commit_blockers"].append(dict(kind="reserved_zones", reason="预留区内仍有器件"))
    if switches["strict_electrical"] and not planned_electrical.get("electrical_passed"):
        out["commit_blockers"].append(
            dict(
                kind="electrical",
                reason="严重电气布局退化",
                summary=planned_electrical.get("summary"),
            )
        )
    out["can_commit"] = not out["commit_blockers"]
    plan = out["planned_audit"]
    plan.update(can_commit=out["can_commit"], commit_blockers=out["commit_blockers"])
    if (plan.get("connector_edge_check") or {}).get("checked_count"):
        from .mechanical_check import check_candidate_3d

        # 用候选位姿和板面估算通道，不能沿用原板的插拔结论。
        try:
            candidate = check_candidate_3d(
                before_archive,
                dict(
                    archive_sha256=board_before["archive_sha256"],
                    pcb_doc_uuid=board_before["pcb_doc_uuid"],
                    draft_poses={ref: list(meta[:3]) for ref, meta in target_meta.items()},
                    continuation=dict(
                        target_layers={
                            comps_before[ref]["uid"]: meta[3] for ref, meta in target_meta.items()
                        }
                    ),
                ),
            )
            plan["mechanical_3d"] = mechanical_evidence(candidate)
        except (ValueError, KeyError, OSError, RuntimeError) as exc:
            plan["unverified"] = [f"候选插拔通道估算失败：{exc}"]
    plan.update(
        top_conflicts=top_conflicts(plan),
        unverified=unverified_checks(plan),
        fixed_text_delta=fixed_text_risk_delta(before_audit, planned_audit),
    )
    if not switches["execute"]:
        from .place_context import keep_preview

        keep_preview(run, data, before_disk, out, target_meta)
        return out
    if not out["can_commit"]:
        out.update(
            ok=False,
            error=f"预检未通过（硬几何冲突、丝印或其他门禁），已中止写入：{out['commit_blockers'][:8]}",
        )
        return out

    # 3. 编译并执行原生批量移动脚本 + 写前备份 + 独立新会话重开核验
    js_args = dict(moves=moves_payload, silk_moves=silk_moves)
    script_path = run / "place_pcb.js"
    script_path.write_text(
        _PCB_PLACE_JS_TEMPLATE.replace("__ARGS_JSON__", json.dumps(js_args, ensure_ascii=False)),
        encoding="utf-8",
    )
    # 将实际下发的范围与验收条件绑定，保存后超时可只读重走同一验收，不重发脚本。
    from hashlib import sha256

    from .stage1_ledger import digest

    check_plan: Row = dict(
        data=data,
        target_meta=target_meta,
        changed_labels=sorted(changed_labels),
        history_proofs=history_proofs,
        before_audit=before_audit,
        planned_audit=planned_audit,
        js_args=js_args,
        reused_before=reused_before,
        out=out,
        before_sha256=sha256(before_archive.read_bytes()).hexdigest(),
        request_sha256=digest(get(run / "request.json"))
        if (run / "request.json").is_file()
        else None,
    )
    put(run / "placement-plan.json", check_plan, new=True)
    live_receipt = execute_script_with_backup_and_reopen(
        home,
        run,
        target,
        script_path,
        action_label="pcb_place",
        placement_sha256=digest(get(run / "placement-plan.json")),
        reusable_before_archive=before_archive,
        reusable_before_disk=before_disk,
        include_reopen_drc=True,
    )

    board_after = layout_geometry(parse_layout_board(Path(live_receipt["reopened_archive"])))
    result = verify_reopened_placement(
        run, target, check_plan, live_receipt, board_before=board_before, board_after=board_after
    )
    finish_live_write(home, run, result, board=board_after)
    return result


def verify_reopened_placement(
    run: Path,
    target: Path,
    plan: Row,
    live_receipt: Row,
    *,
    board_before: Row | None = None,
    board_after: Row | None = None,
) -> Row:
    """核对已重开文件。写入、对账共用同一套条件，这里不执行保存或解锁。"""
    import math

    from eda_agent.historical_assets.project_parser import parse_layout_board
    from eda_agent.pcb_organizer.electrical_layout_audit import audit_electrical_layout
    from eda_agent.pcb_organizer.generic_board import fixed_text_risk_delta, layout_geometry
    from eda_agent.pcb_organizer.initial_layout import audit_initial_layout
    from eda_agent.pcb_organizer.layout_preview import render_layout_preview_svg
    from eda_agent.pcb_organizer.real_routing_trial import RealBoardTrialRouter
    from eda_agent.pcb_organizer.reserved_zones import (
        check_reserved_zones,
        render_zones_overlay_svg,
    )

    from .local_audit import return_path_review
    from .local_design import poses as board_poses
    from .write_verification import evaluate_drc, evaluate_layout_acceptance

    home = run.parent.parent
    data = plan["data"]
    switches = parse_switches(data)
    target_meta = plan["target_meta"]
    history_proofs = plan["history_proofs"]
    reused_before = plan["reused_before"]
    zones_list = list(data.get("reserved_zones") or [])
    trial_pairs = list(data.get("trial_route_pairs") or [])
    min_clr = float(data.get("min_clearance_mil", 15.0))
    margin = float(data.get("board_margin_mil", 12.0))
    out = dict(plan["out"])
    reopened_archive = Path(live_receipt["reopened_archive"])
    if board_before is None:
        board_before = layout_geometry(parse_layout_board(run / "before/board.epro2"))
    if board_after is None:
        board_after = layout_geometry(parse_layout_board(reopened_archive))
    comps_before = {str(c["des"]): c for c in board_before.get("components", [])}
    comps_after = {str(c["des"]): c for c in board_after.get("components", [])}
    actual_svg = run / "actual.svg"
    render_layout_preview_svg(board_after, board_poses(board_after), actual_svg)
    if zones_list:
        reopened_zones_rep = check_reserved_zones(board_after, board_poses(board_after), zones_list)
        zones_actual_svg = run / "zones-actual.svg"
        render_zones_overlay_svg(
            board_after,
            board_poses(board_before),
            board_poses(board_after),
            reopened_zones_rep,
            zones_actual_svg,
        )
        out["zones_actual_svg"] = str(zones_actual_svg)
        out["reopened_zones"] = reopened_zones_rep

    # 4. 逐件核验 XY <= 2 mil、角度、板面、非目标零漂移、焊盘网表 100% 等价
    pose_errors: list[Row] = []
    non_target_drift: list[Row] = []
    max_xy_err_mil = 0.0
    for field in ("board_strings", "outline", "standalone_pads"):
        if board_before.get(field) != board_after.get(field):
            non_target_drift.append(dict(field=field, reason="非目标板级对象变化"))
    for extra in sorted(set(comps_after) - set(comps_before)):
        non_target_drift.append(dict(designator=extra, reason="出现未授权器件"))
    for des, comp_b in comps_before.items():
        comp_a = comps_after.get(des)
        if comp_a is None:
            pose_errors.append(dict(designator=des, reason="重开后器件缺失"))
            continue
        if des in target_meta:
            tx, ty, tang, tlayer = target_meta[des]
            err = math.hypot(float(comp_a["x"]) - tx, float(comp_a["y"]) - ty)
            max_xy_err_mil = max(max_xy_err_mil, err)
            da = abs(((float(comp_a["ang"]) - tang + 180.0) % 360.0) - 180.0)
            alayer = 2 if str(comp_a.get("side") or "top").lower() == "bottom" else 1
            if err > 2.0 or da > 0.5 or alayer != tlayer:
                pose_errors.append(
                    dict(
                        designator=des,
                        xy_err_mil=round(err, 3),
                        angle_err_deg=round(da, 3),
                        expected_layer=tlayer,
                        actual_layer=alayer,
                    )
                )
        else:
            err = math.hypot(
                float(comp_a["x"]) - float(comp_b["x"]), float(comp_a["y"]) - float(comp_b["y"])
            )
            da = abs(((float(comp_a["ang"]) - float(comp_b["ang"]) + 180.0) % 360.0) - 180.0)
            if err > 1e-6 or da > 1e-6 or str(comp_a.get("side")) != str(comp_b.get("side")):
                non_target_drift.append(
                    dict(designator=des, xy_err_mil=round(err, 5), angle_err_deg=round(da, 5))
                )
            if not switches["all_labels"] or comp_b.get("locked"):
                old, new = comp_b.get("silkscreen") or {}, comp_a.get("silkscreen") or {}
                changed = [
                    k
                    for k in ("x", "y", "angle", "layer", "visible", "font_size", "stroke_width")
                    if old.get(k) != new.get(k)
                ]
                if changed:
                    non_target_drift.append(
                        dict(designator=des, reason="非目标位号丝印变化", fields=changed)
                    )

    def _pad_nets_map(board: Row) -> dict[tuple[str, str], list[str]]:
        # 同号焊盘逐个计入，避免后一个同号焊盘把前面的异网或缺失覆盖。
        nets: dict[tuple[str, str], list[str]] = {}
        for component in board.get("components", []):
            for pad in component.get("pads", []):
                key = str(component["des"]), str(pad.get("num"))
                nets.setdefault(key, []).append(str(pad.get("net") or ""))
        return {k: sorted(v) for k, v in nets.items()}

    net_before = _pad_nets_map(board_before)
    net_after = _pad_nets_map(board_after)
    net_mismatches = [
        dict(pin=f"{k[0]}.{k[1]}", before=net_before.get(k), after=net_after.get(k))
        for k in sorted(set(net_before) | set(net_after))
        if net_before.get(k) != net_after.get(k)
    ]

    reopened_audit = audit_initial_layout(
        board_after, advisory=True, min_clearance_mil=min_clr, board_margin_mil=margin
    )
    put(run / "reopened-audit.json", reopened_audit)

    reopened_electrical = audit_electrical_layout(board_after, board_poses(board_after))
    put(run / "reopened-electrical-audit.json", reopened_electrical)
    reopened_paths = return_path_review(run, board_after, "reopened", reopened_archive)

    reopened_routing_trial: Row | None = None
    if trial_pairs:
        router_post = RealBoardTrialRouter(
            board_after,
            board_poses(board_after),
            res_mil=float(data.get("trial_res_mil", 5.0)),
            reserved_zones=zones_list,
        )
        reopened_routing_trial = router_post.negotiated_congestion_trial(trial_pairs)
        put(run / "reopened-routing-trial.json", reopened_routing_trial)

    reopened_live_json = get(run / "reopened" / "live.json")
    drc_analysis = evaluate_drc(reopened_live_json, board_after, required=True)

    mech_report: Row | None = None
    if switches["check_3d"]:
        from eda_agent.eda_adapter import _live_scope

        from .mechanical_check import check_3d

        obj_path = run / "components.zip"
        obj_path.write_bytes(
            _live_scope.capture_obj(target, str(reopened_live_json["pcb_doc_uuid"]))
        )
        mech_report = check_3d(reopened_archive, obj_zip=obj_path)
        put(run / "reopened-3d.json", mech_report)

    gerber_ink: Row | None = None
    if switches["verify_gerber_silk"]:
        import base64
        from tempfile import TemporaryDirectory

        from .local_design import ink_check

        gerber_dir = run / "gerber-silk"
        gerber_dir.mkdir(parents=True, exist_ok=True)
        c_ink = client.start_desktop_client()
        backend_ink = LocalBatchBackend(c_ink, home)
        backend_ink.ensure_closed(target)
        gerber_js = (
            _READY_WAIT_JS
            + """
        const boards = await eda.dmt_Board.getAllBoardsInfo();
        const pcbs = await eda.dmt_Pcb.getAllPcbsInfo();
        const pcbUuid = (typeof boards?.[0]?.pcb === "string" ? boards[0].pcb : boards?.[0]?.pcb?.uuid) || pcbs?.[0]?.uuid;
        if (!pcbUuid) throw new Error("未找到 PCB 文档 UUID");
        const tab = await eda.dmt_EditorControl.openDocument(pcbUuid);
        await eda.dmt_EditorControl.waitForDocumentReady(tab, 15000);
        await eda.dmt_EditorControl.activateDocument(tab);
        const exportG = async (objects) => {
            const file = await eda.pcb_ManufactureData.getGerberFile("layers", false, "mm", undefined, undefined, undefined, objects);
            if (!file || file.size <= 0) throw new Error("Gerber 导出为空");
            let encoded = "";
            const bytes = new Uint8Array(await file.arrayBuffer());
            for (let i = 0; i < bytes.length; i += 24576) {
                encoded += btoa(String.fromCharCode(...bytes.subarray(i, i + 24576)));
            }
            return encoded;
        };
        const all = await exportG(undefined);
        const letters = await exportG(["Text", "ComponentProperty", "BoardOutline"]);
        return { ok: true, pcbUuid, all, letters };
        """
            + _READY_END_JS
        )
        with TemporaryDirectory(dir=str(gerber_dir)) as td:
            js_p = Path(td) / "gerber_ink.js"
            js_p.write_text(gerber_js, encoding="utf-8")
            with projects._own_project(c_ink, target) as (g_sid, g_render):
                projects._assert_owner(c_ink, target, g_sid, g_render)
                g_reply = _object(
                    _value(c_ink, "invoke", "--session", g_sid, "--code-file", js_p.as_posix())
                )
        if not isinstance(g_reply, dict) or g_reply.get("ok") is not True:
            raise ValueError(f"Gerber 丝印核验导出失败：{g_reply}")
        (gerber_dir / "all.zip").write_bytes(base64.b64decode(str(g_reply["all"])))
        (gerber_dir / "letters.zip").write_bytes(base64.b64decode(str(g_reply["letters"])))
        gerber_ink = ink_check(gerber_dir, reopened_archive)
        put(run / "reopened-gerber-ink.json", gerber_ink)

    from .native_equivalence import after_reopen

    reopened_acceptance = evaluate_layout_acceptance(
        plan["before_audit"],
        reopened_audit,
        moved_refs=set(target_meta),
        changed_labels=set(plan["changed_labels"]),
        planned_audit=plan["planned_audit"],
        allow_hard_warnings=switches["allow_hard_warnings"],
    )
    native_check = after_reopen(run)
    verified_ok = bool(
        native_check["passed"]
        and drc_analysis["accepted"]
        and reopened_acceptance["can_commit"]
        and not pose_errors
        and not non_target_drift
        and not net_mismatches
        and (not zones_list or reopened_zones_rep["passed"])
        and (not switches["strict_electrical"] or reopened_electrical.get("electrical_passed"))
        and (mech_report is None or not mech_report.get("collisions_3d"))
        and (gerber_ink is None or bool(gerber_ink.get("clear")))
    )
    out.update(
        ok=verified_ok,
        executed=True,
        reused_before_snapshot=reused_before,
        actual_svg=str(actual_svg),
        live_execution=live_receipt,
        reopened_audit=reopened_audit,
        reopened_verification=dict(
            **reopened_acceptance,
            passed=verified_ok,
            max_xy_err_mil=round(max_xy_err_mil, 3),
            pose_errors=pose_errors,
            non_target_drift=non_target_drift,
            native=native_check,
            netlist_preserved=not net_mismatches,
            net_mismatches=net_mismatches[:20],
            hard_passed=reopened_audit.get("hard_passed"),
            hard_failure_reasons=reopened_audit.get("hard_failure_reasons", [])[:20],
            oob_count=reopened_audit.get("oob_count"),
            oob_details=reopened_audit.get("oob_details", []),
            fixed_text_delta=fixed_text_risk_delta(plan["before_audit"], reopened_audit),
            body_overlap_count=reopened_audit.get("body_overlap_count"),
            pad_overlap_count=reopened_audit.get("pad_overlap_count"),
            pad_body_overlap_count=reopened_audit.get("pad_body_overlap_count"),
            envelope_overlap_count=reopened_audit.get("envelope_overlap_count"),
            package_clearance_count=reopened_audit.get("package_clearance_count"),
            top_conflicts=top_conflicts(dict(reopened_audit, **reopened_acceptance)),
            silkscreen_defects=reopened_audit.get("silkscreen_defects"),
            gerber_silk_clear=(bool(gerber_ink.get("clear")) if gerber_ink is not None else None),
            exposed_copper_clear=gerber_ink.get("exposed_copper_clear") if gerber_ink else None,
            exposed_copper_contacts=(
                {
                    side: info.get("exposed_copper_contacts")
                    for side, info in gerber_ink["sides"].items()
                }
                if gerber_ink is not None
                else None
            ),
            footprint_mask_contacts=(
                {
                    side: info.get("graphics_contacts", [])
                    for side, info in gerber_ink["sides"].items()
                }
                if gerber_ink is not None
                else None
            ),
            gerber_silk_defects=(
                {
                    side: (info or {}).get("defects")
                    for side, info in (gerber_ink.get("sides") or {}).items()
                }
                if gerber_ink is not None
                else None
            ),
            hpwl_mil=reopened_audit.get("hpwl_mil"),
            connector_edge_passed=(reopened_audit.get("connector_edge_check") or {}).get("passed"),
            connector_edge_check=reopened_audit.get("connector_edge_check"),
            electrical_passed=reopened_electrical.get("electrical_passed"),
            electrical_summary=reopened_electrical.get("summary"),
            electrical_findings=(reopened_electrical.get("findings") or [])[:15],
            return_paths=reopened_paths,
            routing_trial=reopened_routing_trial,
            drc_classification=drc_analysis.get("classification"),
            drc_summary=reopened_live_json.get("drc_summary"),
            mechanical_3d=mechanical_evidence(mech_report) if mech_report else None,
        ),
    )
    proof = out["reopened_verification"]
    proof["unverified"] = unverified_checks(proof)
    if history_proofs:
        from .reuse_flow import verify_modules

        out["history_reuse"] = dict(
            verify_modules(run, board_after, history_proofs, verified_ok), applied=True
        )
        if not out["history_reuse"]["passed"]:
            out["ok"] = False
    return out
