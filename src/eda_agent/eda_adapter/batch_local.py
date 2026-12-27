"""本地布局写回。使用新副本或已核验的本地工作工程，独占无界面会话。"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import asdict, astuple, dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from . import _live_scope as live
from . import batch_move as batch
from . import cbb_live, cbb_local, online_project
from .client import Client, _scratch
from .schematic import inspect_export
from .write_permit import require_write


@dataclass(frozen=True)
class LocalCopyRef(batch.BatchCopyRef):
    local_project_path: str = ""
    local_mode: str = ""


# 仅按批准归档的宿主 UUID 验证完整父链，允许同时存在工程库中的定义板。
_SCOPE = cbb_local.LOCAL_OPEN + cbb_live._HOST + live._DOCUMENTS + cbb_local.PERSIST
_BIND_JS = _SCOPE + "return {ok:true,...target};" + live.END
_READ_JS = _SCOPE + batch._POSES + batch._SNAPSHOT
_DOCUMENT_JS = (
    _SCOPE
    + live.SAVE_PAGE
    + """
    const info=args.catalog;
    const page=info.page;
    check(target.boardName===info.old_name && target.pageNames.length===1 &&
        Object.values(target.pageUuidByName)[0]===page,"展示板或图页不符");
    check(typeof eda.dmt_Board.modifyBoardName==="function" &&
        typeof eda.sch_PrimitiveText.create==="function","客户端不支持板名或图注");
    await activate(page,1);
    await consistent(page);
    for (const row of info.rows) {
        await active(page,1);
        deadline();
        check(await eda.sch_PrimitiveText.create(
            row.x,row.y,row.value,0,"#000000",undefined,row.size,row.bold,false,false,0),
            "模块说明创建失败");
    }
    await savePage(page);
    if (target.boardName !== info.board_name) {
        await active(page,1);
        deadline();
        await eda.dmt_Board.modifyBoardName(target.boardName,info.board_name);
        check(await eda.dmt_Project.waitForReady(id,10000)===true,"板名就绪超时");
        for (let n=0; n<20; n++) {
            const updated=await scope();
            if (updated.boardName===info.board_name) break;
            check(n<19,"展示板改名未确认");
            await new Promise(resolve=>setTimeout(resolve,150));
        }
    }
"""
    + cbb_local.PERSIST
    + """
    return {ok:true,count:info.rows.length,name:(await scope()).boardName};
"""
    + live.END
)
_WRITE_JS = (
    _SCOPE
    + batch._POSES
    + live.SAVE_PCB
    + """
    const pcb = target.pcbDocUuid;
    const digest = value => sha256(new TextEncoder().encode(value));
    check(await digest(await readSchematic()) === args.schHash,"临写原理图网表漂移");
    await activate(pcb,3);
    check(await digest(await eda.pcb_Net.getNetlist("JLCEDA")) === args.pcbHash,
        "临写主板网表漂移");

    const near = (x,y) => Number.isFinite(x) && Number.isFinite(y) && Math.abs(x-y)<=1e-9;
    const angleNear = (x,y) => Number.isFinite(x) && Number.isFinite(y) &&
        near((x-y),360*Math.round((x-y)/360));
    const same = (a,b,angle,limit=null) => {
        if (!a || !b || a.length!==8 || b.length!==8) return false;
        const fields = angle===6 ?
            ["unique_id","primitive_id","designator","x_mil","y_mil","layer","angle_deg","locked"] :
            ["attr_id","parent_pid","designator","x_mil","y_mil","angle_deg","layer","visible"];
        const dx=a[3]-b[3], dy=a[4]-b[4];
        const nearTarget = Math.hypot(dx,dy)<=limit?.position_mil;
        for (let i=0; i<8; i++) {
            const v=a[i], delta=v-b[i];
            const ok=i===angle ? (limit ? Number.isFinite(v) &&
                Math.abs(delta-360*Math.round(delta/360))<=limit.angle_deg+1e-12 : angleNear(v,b[i])) :
                (i===3 || i===4) ? (limit ? Number.isFinite(v) && nearTarget : near(v,b[i])) : v===b[i];
            if (!ok) {
                const j = i===3 && Math.abs(dy)>Math.abs(dx) ? 4 : i;
                check(false,"EDA_DIFF="+JSON.stringify({stage:limit?"修改确认":"临写比对",
                    component:b[2],field:fields[j],expected:b[j],actual:a[j]}));
            }
        }
        return true;
    };
    const compare = (rows,expected,angle) => check(rows.length===expected.length &&
        rows.every((r,i)=>same(r,expected[i],angle)),"整板身份、锁定、位姿或丝印变化");
    compare(await readPoses(),args.parts,6);
    compare(await silk(),args.labels,5);
    if (args.pinSync) {
        const expected = JSON.parse(await eda.pcb_Net.getNetlist("JLCEDA"));
        const net = args.pinSync[0].new;
        check(!Object.hasOwn(expected.designRule.netRule,net),"待拆网络已存在");
        expected.designRule.netRule[net] = {net,ruleMap:{TrackPhysics:""}};
        for (const e of args.pinSync) {
            const p = expected.components[e.uid].pinInfoMap[e.pin];
            check(p.net===e.old && e.new===net,"拆网原始引脚与计划不符");
            p.net=net;
        }
        const canonical = x => JSON.stringify(x,(_,v) =>
            v && typeof v==="object" && !Array.isArray(v) ?
            Object.fromEntries(Object.keys(v).sort().map(k=>[k,v[k]])) : v);
        await active(pcb,3);
        deadline();
        check(await eda.pcb_Document.importChanges(target.schematicUuid,true) === true,
              "原理图变更同步失败");
        await active(pcb,3);
        const observed = JSON.parse(await eda.pcb_Net.getNetlist("JLCEDA"));
        check(canonical(expected)===canonical(observed),"同步后 PCB 网表与逐脚计划不符，禁止保存");
        compare(await readPoses(),args.parts,6);
        compare(await silk(),args.labels,5);
    }
    const parts = new Map(args.parts.map(p=>[p[1],p]));
    const labels = new Map(args.labels.map(p=>[p[0],p]));
    const getLabel = (attrs,m,limit=null) => {
        const found = attrs.filter(a=>a.getState_PrimitiveId()===m.attr_id);
        const a = found[0], row = labels.get(m.attr_id);
        check(found.length===1 && a.getState_Key()==="Designator" &&
            a.getState_PrimitiveLock()===false && row?.[7]===true &&
            row[1]===m.parent_pid && row[2]===m.designator &&
            parts.get(row[1])?.[2]===m.designator && same(silkPose(a),row,5,limit),
            "位号丝印归属、锁定或临写位姿不符");
        return row;
    };
    const attrs = await eda.pcb_PrimitiveAttribute.getAll();
    for (const m of args.silkMoves) getLabel(attrs,m);
    const patch = m => ({x:m.target_x_mil,y:m.target_y_mil,rotation:m.target_angle_deg});
    for (const m of args.moves) {
        await active(pcb,3);
        const row = parts.get(m.primitive_id);
        const now = pose(await eda.pcb_PrimitiveComponent.get(m.primitive_id));
        check(same(now,row,6) && row[7]===false && row[0]===m.unique_id &&
            near(now[3],m.before_x_mil) && near(now[4],m.before_y_mil) &&
            angleNear(now[6],m.before_angle_deg) &&
            row[2]===m.designator, "临写器件锁定、身份或位姿不符");
        deadline();
        const side = m.target_layer_id ?? row[5];
        const update = side===row[5] ? patch(m) : {...patch(m),layer:side};
        const result = pose(await eda.pcb_PrimitiveComponent.modify(m.primitive_id,update));
        const target = [...row.slice(0,3),m.target_x_mil,m.target_y_mil,side,m.target_angle_deg,false];
        check(same(result,target,6,args.limits?.components?.[m.unique_id]),"器件写入未确认");
        // 后续比对只接受刚性跟随实读父件的位号。跨面先撤销原世界旋转再镜像。
        const flip = side!==row[5], delta=result[6]-row[6];
        const t = (flip ? result[6]+row[6] : delta)*Math.PI/180;
        for (const label of labels.values()) if (label[1]===row[1]) {
            const x = label[3]-row[3], y = (label[4]-row[4])*(flip ? -1 : 1);
            label[3] = result[3]+x*Math.cos(t)-y*Math.sin(t);
            label[4] = result[4]+x*Math.sin(t)+y*Math.cos(t);
            label[5] = (flip ? 180-label[5] : label[5]) + (side===2 ? -delta : delta);
            label[6] = side+2;
        }
        Object.assign(row,result);
    }
    for (const m of args.silkMoves) {
        await active(pcb,3);
        const row = getLabel(await eda.pcb_PrimitiveAttribute.getAll(),m);
        deadline();
        const result = await eda.pcb_PrimitiveAttribute.modify(m.attr_id,patch(m));
        row[3]=m.target_x_mil; row[4]=m.target_y_mil; row[5]=m.target_angle_deg;
        getLabel([result],m,args.limits?.silkscreen?.[m.attr_id]);
        Object.assign(row,silkPose(result));
    }
    compare(await readPoses(),args.parts,6);
    compare(await silk(),args.labels,5);
    await savePcb();
"""
    + cbb_local.PERSIST
    + """
    return {ok:true,persisted:true,pendingDocs:0,appliedCount:args.moves.length,silkAppliedCount:args.silkMoves.length};
"""
    + live.END
)


def project_fingerprint(index: Path, *, designated: bool = False) -> dict[str, Any]:
    """签前绑定工作目录与文件内容，拒绝链接、同名替换与额外工程。"""
    folder = index.parent
    slot = folder.parent
    if not index.is_file() or (not designated and list(slot.iterdir()) != [folder]):
        raise ValueError("原工作工程目录缺失或不唯一")
    files = online_project.folder_files(folder)
    if [f for f in files if f.lower().endswith(".eprj3")] != [index.name]:
        raise ValueError("原工作工程索引不唯一")
    return dict(
        folder=list(cbb_local._directory(folder)),
        slot=list(cbb_local._directory(slot)),
        files_sha256=sha256(json.dumps(files, sort_keys=True).encode()).hexdigest(),
    )


class LocalBatchBackend:
    """导入、临写快照、写入、独立重开分别使用新 CLI 会话。"""

    def __init__(self, client: Client, root: Path) -> None:
        self._client = client
        self._root = root
        self._local: cbb_local._LocalReceiver | None = None
        self._ref: LocalCopyRef | None = None
        self._before: batch.LiveBoardSnapshot | None = None
        self._sessions: set[str] = set()
        self._definitions = 0
        self._saved = False
        self._baseline: dict[str, Any] = {}
        self._lease: (
            tuple[
                LocalCopyRef,
                cbb_local._LocalReceiver,
                tuple[str, int],
                Path,
                ExitStack,
            ]
            | None
        ) = None

    def ensure_closed(self, index: Path) -> None:
        own = ""
        if self._lease and self._local and self._lease[0] == self._ref:
            own = self._lease[2][0]
        cbb_local._exclusive(self._client, index.parent, own)

    def lease(self, ref: LocalCopyRef) -> None:
        """同一操作阶段复用一个受控会话，避免每个查询和写入重开客户端窗口。"""
        if self._lease and self._lease[0] == ref:
            return
        self.release()
        local = self._local
        if not local or self._ref != ref or local.index != Path(ref.local_project_path):
            raise ValueError("独立副本未登记或会话间发生变化")
        if local.files != local.check():
            raise ValueError("独立副本未登记或会话间发生变化")
        stack = ExitStack()
        try:
            tmp = Path(stack.enter_context(TemporaryDirectory(dir=_scratch(self._root))))
            session = stack.enter_context(online_project._own_project(self._client, local.index))
        except BaseException:
            stack.close()
            raise
        self._lease = (ref, local, session, tmp, stack)

    def release(self) -> None:
        lease, self._lease = self._lease, None
        if lease:
            lease[4].close()
            if self._local:
                self._local.files = self._local.check()

    @property
    def session(self) -> tuple[str, int]:
        if not self._lease:
            raise ValueError("尚未租用受控会话")
        return self._lease[2]

    def __del__(self) -> None:
        try:
            self.release()
        except Exception:
            pass

    def local_environment(self) -> dict[str, Any]:
        return cbb_local.environment(self._client, self._root, copy=True, batch=True)

    def read_designated(
        self,
        index: Path,
        environment: dict[str, Any],
        *,
        board: str,
        schematic: str,
        pcb: str,
        pages: tuple[str, ...],
        source: str,
        include_drc: bool = False,
        definition_count: int = 0,
    ) -> batch.LiveBoardSnapshot:
        """独立只读会话抓取真实网表、位姿和归档，不建立写入状态。"""
        disk = project_fingerprint(index, designated=True)
        uid = sha256(str(index.parent).encode()).hexdigest()
        ref = LocalCopyRef(
            project_uuid=uid,
            friendly_name=index.stem,
            account_uuid=environment["account_uuid"],
            source_project_uuid=source,
            local_project_path=str(index),
            local_mode=environment["mode"],
            board_uuid=board,
            pcb_doc_uuid=pcb,
            schematic_uuid=schematic,
            page_uuids=pages,
        )
        scope = dict(
            mode=environment["mode"],
            roots=environment["roots"],
            accountUuid=environment["account_uuid"],
            offlinePrincipal=environment["offline_principal"],
            projectUuid=uid,
            friendlyName=index.stem,
        )
        local = cbb_local._LocalReceiver(
            self._client,
            index,
            uid,
            scope,
            cbb_local._directory(index.parent),
            cbb_local._directory(index.parent.parent),
            {},
            designated=True,
        )
        local.files = local.check()
        with (
            TemporaryDirectory(dir=_scratch(self._root)) as td,
            online_project._own_project(self._client, index) as session,
        ):
            args = dict(
                batch._scope(ref),
                definitionCount=definition_count,
                includeArchive=True,
                includeDrc=include_drc,
            )
            result = local.invoke(session, Path(td) / "snapshot.js", _READ_JS, args)
        if local.check() != local.files or disk != project_fingerprint(index, designated=True):
            raise ValueError("导出前后指定工程发生变化，请重新读取")
        return batch._decode_snapshot(ref, result, True, 64 << 20)

    @contextmanager
    def _session(
        self, ref: LocalCopyRef
    ) -> Iterator[tuple[cbb_local._LocalReceiver, tuple[str, int], Path]]:
        if self._lease and self._lease[0] == ref:
            local, session, tmp, _ = self._lease[1], self._lease[2], self._lease[3], self._lease[4]
            yield local, session, tmp
            return
        registered = self._local
        if not registered or self._ref != ref or registered.files != registered.check():
            raise ValueError("独立副本未登记或会话间发生变化")
        with (
            TemporaryDirectory(dir=_scratch(self._root)) as td,
            online_project._own_project(self._client, registered.index) as session,
        ):
            self._sessions.add(session[0])
            yield registered, session, Path(td)
        registered.files = registered.check()

    def _scope(self, ref: LocalCopyRef) -> dict[str, object]:
        return dict(batch._scope(ref), definitionCount=self._definitions)

    def create_local_copy(self, *, friendly_name: str) -> LocalCopyRef:
        permit = require_write(self, "create_local_copy")
        b = permit.baseline
        if self._local or not b.get("preexisting_components") or b["mode"] not in cbb_local.MODES:
            raise ValueError("只允许从已核实的宿主创建全新本地布局副本")
        source = Path(b["host_archive_path"])
        payload = cbb_live._copy_payload(source, permit, friendly_name, sheet="sheet_review" in b)
        docs = inspect_export(payload, max_bytes=64 << 20).documents
        self._definitions = sum(d.kind == "BOARD" for d in docs) - 1
        index = cbb_local._destination(self._root, b, friendly_name)
        if b["source_project_uuid"] == sha256(
            str(index.parent).encode()
        ).hexdigest() or source.is_relative_to(index.parent.parent):
            raise ValueError("禁止写入源工程")
        self._local = cbb_local._create_local(
            self._client, self._root, permit, friendly_name, payload, batch=True
        )
        return self._bind(b, index, friendly_name)

    def bind_local_project(self, *, friendly_name: str) -> LocalCopyRef:
        permit = require_write(self, "bind_local_project")
        b = permit.baseline
        identity = b["writeback"]
        index = Path(b["local_project_path"])
        uid = sha256(str(index.parent).encode()).hexdigest()
        if (
            self._local
            or uid != identity["project_uuid"]
            or index.stem != friendly_name
            or b["mode"] not in cbb_local.MODES
            or "sheet_review" in b
            or project_fingerprint(index, designated=identity.get("designated", False))
            != identity["disk"]
        ):
            raise ValueError("原工作工程身份或磁盘基线漂移")
        raw = Path(b["host_archive_path"]).read_bytes()
        if sha256(raw).hexdigest() != b["host_archive_sha256"]:
            raise ValueError("原工作工程的只读基线漂移")
        docs = inspect_export(raw, max_bytes=64 << 20).documents
        self._definitions = sum(d.kind == "BOARD" for d in docs) - 1
        scope = dict(
            mode=b["mode"],
            roots=b["roots"],
            accountUuid=b["account_uuid"],
            offlinePrincipal=b["offline_principal"],
            projectUuid=uid,
            friendlyName=friendly_name,
        )
        local = cbb_local._LocalReceiver(
            self._client,
            index,
            uid,
            scope,
            cbb_local._directory(index.parent),
            cbb_local._directory(index.parent.parent),
            {},
            designated=identity.get("designated", False),
        )
        local.files = local.check()
        if (
            project_fingerprint(index, designated=identity.get("designated", False))
            != identity["disk"]
        ):
            raise ValueError("登记前本地工作工程发生变化")
        permit.register(uid)
        self._local = local
        return self._bind(b, index, friendly_name)

    def _bind(self, b: dict[str, Any], index: Path, friendly_name: str) -> LocalCopyRef:
        if self._local is None:
            raise ValueError("未登记本地工程")
        self._baseline = deepcopy(b)
        self._ref = ref = LocalCopyRef(
            project_uuid=self._local.project_uuid,
            friendly_name=friendly_name,
            account_uuid=b["account_uuid"],
            source_project_uuid=b["source_project_uuid"],
            local_project_path=str(index),
            local_mode=b["mode"],
            board_uuid=b["board_uuid"],
            pcb_doc_uuid=b["pcb_doc_uuid"],
            schematic_uuid=b["schematic_uuid"],
            page_uuids=tuple(b["page_uuids"]),
        )
        with self._session(ref) as (local, sess, tmp):
            scope = self._scope(ref)
            result = local.invoke(sess, tmp / "bind.js", _BIND_JS, scope)
            pages = result.get("pageUuidByName")
            if (
                not isinstance(pages, dict)
                or any(
                    result.get(k) != v
                    for k, v in scope.items()
                    if k not in {"source", "definitionCount", "pageUuids"}
                )
                or sorted(pages.values()) != sorted(ref.page_uuids)
            ):
                raise ValueError("导入副本宿主与批准范围不符")
        return ref

    def read_snapshot(self, *, copy_ref: LocalCopyRef, final: bool) -> batch.LiveBoardSnapshot:
        if final is not self._saved or not final and self._before is not None:
            raise ValueError("读取布局快照次序有误")
        with self._session(copy_ref) as (local, sess, tmp):
            args = dict(
                self._scope(copy_ref),
                includeArchive=True,
                includeDrc=final or bool(self._baseline.get("compare_drc")),
            )
            snap = local.invoke(sess, tmp / "snapshot.js", _READ_JS, args)
        observed = batch._decode_snapshot(copy_ref, snap, True, 64 << 20)
        if not final:
            if "writeback" in self._baseline:
                raw = Path(self._baseline["host_archive_path"]).read_bytes()
                if sha256(raw).hexdigest() != self._baseline[
                    "host_archive_sha256"
                ] or cbb_live._copy_signature(raw) != cbb_live._copy_signature(
                    observed.archive_bytes or b""
                ):
                    raise ValueError("原工作工程现场文档与上次验收归档不同")
            self._before = deepcopy(observed)
            # 整理图页的副本在原生导入时已持久化，只允许再开独立会话读取。
            if "sheet_review" in self._baseline:
                self._saved = True
        elif not observed.drc_details or not observed.drc_summary:
            raise ValueError("重开缺少原生 DRC 明细")
        return observed

    def detach_catalog_definition(
        self, *, copy_ref: LocalCopyRef, before: batch.LiveBoardSnapshot
    ) -> None:
        from .catalog_detach import commit

        if (
            copy_ref != self._ref
            or self._saved
            or before != self._before
            or not before.archive_bytes
            or self._definitions != 1
            or self._local is None
        ):
            raise ValueError("分离前必须独立读取唯一的展示工程")
        commit(self, self._local.index, before.archive_bytes, self._root)
        self._before = None
        self._definitions = 0
        self._saved = True

    def document_module_and_save(
        self, *, copy_ref: LocalCopyRef, before: batch.LiveBoardSnapshot
    ) -> None:
        permit = require_write(self, "document_module_and_save")
        approved, self._before = self._before, None
        if (
            before != approved
            or self._saved
            or not before.archive_bytes
            or permit.baseline != self._baseline
            or "catalog" not in self._baseline
        ):
            raise ValueError("缺少已批准的展示板和图注范围")
        info = self._baseline["catalog"]
        with self._session(copy_ref) as (local, sess, tmp):
            scope = self._scope(copy_ref)
            snap = local.invoke(
                sess,
                tmp / "preflight.js",
                _READ_JS,
                dict(scope, includeArchive=True, includeDrc=False),
            )
            now = batch._decode_snapshot(copy_ref, snap, True, 64 << 20)
            if (
                not now.archive_bytes
                or now.pcb_netlist != before.pcb_netlist
                or now.schematic_netlist != before.schematic_netlist
                or cbb_live._copy_signature(now.archive_bytes)
                != cbb_live._copy_signature(before.archive_bytes)
            ):
                raise ValueError("临写工程库范围漂移")
            result = local.invoke(
                sess,
                tmp / "document.js",
                _DOCUMENT_JS,
                dict(scope, expiresMs=permit.expires_ms, catalog=info),
            )
            if result["count"] != len(info["rows"]) or result["name"] != info["board_name"]:
                raise ValueError("展示板说明回执不一致")
        self._saved = True

    def apply_batch_moves_and_save(
        self,
        *,
        copy_ref: LocalCopyRef,
        moves: tuple[batch.BatchMoveTarget, ...],
        silk_moves: tuple[batch.SilkscreenMoveTarget, ...],
        before: batch.LiveBoardSnapshot,
    ) -> None:
        permit = require_write(self, "apply_batch_moves_and_save")
        approved, self._before = self._before, None
        rows = [[asdict(m) for m in moves], [asdict(s) for s in silk_moves]]
        encoded = json.dumps(
            rows, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
        )
        if (
            before != approved
            or not before.archive_bytes
            or self._saved
            or permit.baseline != self._baseline
            or not any(rows)
            or sha256(encoded.encode()).hexdigest() != self._baseline["moves_sha256"]
        ):
            raise ValueError("临写缺少匹配的快照或审批清单")
        with self._session(copy_ref) as (local, sess, tmp):
            scope = self._scope(copy_ref)
            snap = local.invoke(
                sess,
                tmp / "preflight.js",
                _READ_JS,
                dict(scope, includeArchive=True, includeDrc=False),
            )
            now = batch._decode_snapshot(copy_ref, snap, True, 64 << 20)
            if (
                not now.archive_bytes
                or now.pcb_netlist != before.pcb_netlist
                or now.schematic_netlist != before.schematic_netlist
                or cbb_live._copy_signature(now.archive_bytes)
                != cbb_live._copy_signature(before.archive_bytes)
            ):
                raise ValueError("临写副本归档或双网表漂移")
            args = dict(
                scope,
                moves=rows[0],
                limits=self._baseline.get("pose_limits"),
                silkMoves=rows[1],
                pinSync=self._baseline.get("pin_sync"),
                expiresMs=permit.expires_ms,
                parts=batch._encode_poses(before.poses),
                labels=[astuple(p) for p in before.silk_poses],
                schHash=sha256(str(snap["sch"]).encode()).hexdigest(),
                pcbHash=sha256(str(snap["pcbNetRaw"]).encode()).hexdigest(),
            )
            result = local.invoke(sess, tmp / "apply.js", _WRITE_JS, args)
            for key, expected in (
                ("appliedCount", len(moves)),
                ("silkAppliedCount", len(silk_moves)),
            ):
                if type(result.get(key)) is not int or result[key] != expected:
                    raise ValueError("批量移动回执数量异常")
        self._saved = True
