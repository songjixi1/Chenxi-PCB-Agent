"""M9 嘉立创 Pro 4.1.128 原生 CBB 真机实例化、PCB 相对布局恢复与独立重开验收适配器。

架构边界：
- 仅由 `safe_executor/cbb_executor.py` 调度；
- 严格遵循安全红线 4 与 10：
  1. 绝不触碰任何源工程，所有实例化均作用于新建独立接收工程；
  2. 严格锁定宿主 Board 的主 PCB UUID，绝不把工程库内 CBB 定义板误当宿主主板；
  3. 写后强制关闭 CLI 会话，并在全新独立 CLI 会话重开验证全引脚网表与相对位姿；
  4. 仅管理本次创建的 `origin: cli` 会话，严禁触碰用户已有窗口。
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import time
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile

from . import _live_scope as live
from . import cbb_local, online_project
from .capture import _read
from .cbb_archive import build_blank_receiver_epro2
from .client import Client, _blank_session, _mode, _scratch
from .content import content_hash, design_digest
from .host_scope import _meta, host_pcbs
from .offline import _unique, read_epro2, read_live_board
from .records import Atom, Document
from .schematic import inspect_export
from .write_permit import WritePermit, require_write


@dataclass(frozen=True, slots=True)
class ReceiverProjectRef:
    """新建独立接收工程的身份句柄（严格绑定宿主主原理图与宿主主 PCB）。"""

    project_uuid: str
    friendly_name: str
    board_name: str
    schematic_uuid: str
    schematic_name: str
    page_uuid: str
    page_name: str
    pcb_doc_uuid: str
    board_uuid: str = ""
    account_uuid: str = ""
    local_project_path: str = ""
    local_mode: str = ""
    page_uuid_by_name: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        pages = self.page_uuid_by_name or {self.page_name: self.page_uuid}
        if (
            pages.get(self.page_name) != self.page_uuid
            or len(set(pages.values())) != len(pages)
            or not all(pages)
            or not all(pages.values())
        ):
            raise ValueError("接收工程图页范围不符或身份冲突")
        object.__setattr__(self, "page_uuid_by_name", dict(pages))

    @property
    def page_names(self) -> tuple[str, ...]:
        return tuple(self.page_uuid_by_name)


@dataclass(frozen=True, slots=True)
class LivePcbComponentState:
    """宿主主 PCB 上单个实测器件的位姿与全引脚网表状态。"""

    unique_id: str
    primitive_id: str
    designator: str
    name: str
    x_mil: float
    y_mil: float
    layer_id: int
    angle_deg: float
    pin_nets: dict[str, str]
    locked: bool = False


@dataclass(frozen=True, slots=True)
class ReceiverBoardSnapshot:
    """宿主主 PCB 的只读实时快照（可选附带重开后完整 `.epro2` 归档）。"""

    receiver: ReceiverProjectRef
    components: tuple[LivePcbComponentState, ...]
    pcb_netlist: dict[str, Any]
    drc_summary: dict[str, Any]
    archive_bytes: bytes | None = None
    drc_details: dict[str, Any] | None = None
    schematic_netlist: dict[str, Any] | None = None
    preexisting_components: tuple[LivePcbComponentState, ...] = ()
    added_uids_by_instance: dict[str, tuple[str, ...]] | None = None


@dataclass(frozen=True, slots=True)
class PlacedCbbInstanceReceipt:
    """单次原生 `addCbbCircuitFromFile` 放置的真实回执。"""

    instance_id: str
    cbb_name: str
    placed_x_10mil: float
    placed_y_10mil: float
    group_id: str
    group_name: str
    module_name: str
    cbb_uuid: str
    landing_library_uuid: str
    primitive_count: int
    added_uids: tuple[str, ...] = ()


_CREATE_RECEIVER_JS = live.IMPORT_BLANK
# 放置后工程树含独立定义板。只按首次核定的宿主 UUID 和完整父链选择主板。
_ONLINE = live._COMMON + live._OPEN + live._PROJECT
_HOST = """
        check(Array.isArray(boards), "缺少板卡树");
        const hosts = boards.filter(b => !args.boardUuid || b?.uuid === args.boardUuid);
        const definitions = args.definitionScopes;
        check(hosts.length === 1 && boards.length <= 1 + (args.definitionCount || 0) &&
            (!definitions || (definitions.length === args.definitionCount &&
              boards.length === 1 + definitions.length)),
            "登记宿主缺失、重复或含额外板卡");
        const b = hosts[0], sch = b.schematic, pcb = b.pcb;
        check(!sch?.cbbSymbol, "禁止将模块定义当作宿主");
        const seen = new Set([id,b.uuid,sch?.uuid,pcb?.uuid,...(sch?.page||[]).map(p=>p.uuid)]);
        for (const extra of boards.filter(d => d !== b)) {
            const s=extra.schematic, p=extra.pcb;
            check(extra.itemType==="Board" && extra.parentProjectUuid===id &&
                s?.parentProjectUuid===id && p?.parentProjectUuid===id &&
                (!s.parentBoardUuid || s.parentBoardUuid===extra.uuid) &&
                (!p.parentBoardName || p.parentBoardName===extra.name) &&
                ["CBB PCB","PCB"].includes(p.itemType) && Array.isArray(s.page) && s.page.length &&
                s.page.every(pg=>pg.parentSchematicUuid===s.uuid),
                "定义板归属不符");
            if (definitions) {
                const registered = definitions.find(d=>d.boardUuid===extra.uuid);
                check(registered && registered.boardName===extra.name &&
                    registered.schematicUuid===s.uuid && registered.pcbDocUuid===p.uuid &&
                    registered.pageUuids.length===s.page.length &&
                    s.page.every(pg=>registered.pageUuids.includes(pg.uuid)),
                    "原生模块定义板身份或图页改变");
            }
            for (const key of [extra.uuid,s.uuid,p.uuid,...s.page.map(pg=>pg.uuid)]) {
                check(text(key) && !seen.has(key), "定义板与宿主身份冲突");
                seen.add(key);
            }
        }
"""
_SCOPE = _ONLINE + _HOST + live._DOCUMENTS
_CHECK_PCB = """
    const host = args.preexisting || [];
    const angleDiff = (x,y) => Math.abs(((x-y)%360+540)%360-180);
    const assertBaseline = async (expected,parts,exact) => {
        check(!exact || parts.length===expected.length,"主板器件数量变化");
        if (!expected.length) return;
        const netlist = JSON.parse((await eda.pcb_Net.getNetlist("JLCEDA")).trim()).components;
        for (const row of expected) {
            const matches = parts.filter(p=>p.getState_UniqueId()===row.unique_id);
            const p = matches[0];
            const pins = netlist[row.unique_id]?.pinInfoMap;
            const label = "主板基线 " + row.unique_id + " " + row.designator + " ";
            const field = (name,actual,prior,ok) =>
                check(ok,label+name+"不符 EDA_DIFF="+JSON.stringify({stage:"主板基线",
                    component:row.designator,uid:row.unique_id,field:name,
                    expected:prior,actual:actual??null}));
            field("身份缺失或重复",matches.length,1,matches.length===1);
            field("图元",p.getState_PrimitiveId(),row.primitive_id,p.getState_PrimitiveId()===row.primitive_id);
            field("位号",p.getState_Designator(),row.designator,p.getState_Designator()===row.designator);
            field("锁定",p.getState_PrimitiveLock(),row.locked,p.getState_PrimitiveLock()===row.locked);
            field("X",p.getState_X(),row.x_mil,Math.abs(p.getState_X()-row.x_mil)<=1e-9);
            field("Y",p.getState_Y(),row.y_mil,Math.abs(p.getState_Y()-row.y_mil)<=1e-9);
            field("角度",p.getState_Rotation(),row.angle_deg,angleDiff(p.getState_Rotation(),row.angle_deg)<=1e-9);
            field("板面",p.getState_Layer(),row.layer_id,p.getState_Layer()===row.layer_id);
            field("引脚数量变化",Object.keys(pins||{}).length,Object.keys(row.pin_nets).length,
                  pins && Object.keys(pins).length===Object.keys(row.pin_nets).length);
            for (const [n,v] of Object.entries(row.pin_nets))
                field("引脚"+n,pins[n]?.net,v,pins[n]?.net===v);
        }
    };
"""
_BIND_BLANK_JS = (
    _SCOPE
    + cbb_local.PERSIST
    + _CHECK_PCB
    + """
    const names = host.length ? target.pageNames : args.expectedPages;
    check(names.length === target.pageNames.length &&
        names.every(n => target.pageNames.includes(n)) && (!host.length || names.length === 1),
        "接收工程图页与计划不符");
    const pageName = names[0], pageUuid = target.pageUuidByName[pageName];
    const ids = [];
    for (const name of names) {
        const page = target.pageUuidByName[name];
        await activate(page,1);
        await consistent(page);
        ids.push(...(await eda.sch_PrimitiveComponent.getAll("part")).map(c=>c.getState_UniqueId()));
        await active(page,1);
    }
    check(ids.length===host.length && host.every(row=>ids.includes(row.unique_id)),
        "原理图与批准的宿主基线不同");
    await activate(target.pcbDocUuid,3);
    await assertBaseline(host,await eda.pcb_PrimitiveComponent.getAll(),true);
    return {ok:true,...target,pageName,pageUuid,archiveBase64:await archive()};
"""
    + live.END
)

_SCH = (
    _SCOPE
    + """
    const page = target.pageUuidByName[args.pageName];
    check(text(page) && page === args.pageUuid, "指定图页身份改变");
    const members = async () => {
        const parts = await eda.sch_PrimitiveComponent.getAll("part");
        const ids = parts.map(c => c.getState_UniqueId());
        check(ids.every(text) && new Set(ids).size === ids.length,"原理图器件身份不明");
        return ids;
    };
    const checkPage = async (uuid, expected) => {
        await activate(uuid,1);
        await consistent(uuid);
        const ids = await members();
        await active(uuid,1);
        check(ids.length === expected.length && ids.every(uid => expected.includes(uid)),
              "原理图器件或所属图页改变");
        return ids;
    };
"""
)

_PLACE_SINGLE_CBB_JS = (
    _SCH
    + _CHECK_PCB
    + """
    const before = await checkPage(page, args.expectedUids);
    const libraries = async () => {
        const libs = eda.lib_LibrariesList;
        const project = await libs.getProjectLibraryUuid();
        const personal = await libs.getPersonalLibraryUuid();
        const key = v => v.toLowerCase().replaceAll("-","");
        check(text(project) &&
            (args.mode ? (project === id || project === "project") :
            (text(personal) && key(project)!==key(personal))) &&
            (!personal || (text(personal) && ![key(project),key(id)].includes(key(personal)))),
            "工程库与个人库身份不明确");
        await active(page,1);
        return {project,personal};
    };
    const expected = await libraries();
    if (!args.placementIndex) {
        if (args.mode) {
            await activate(target.pcbDocUuid,3);
            await assertBaseline(host,await eda.pcb_PrimitiveComponent.getAll(),true);
            await activate(page,1);
            await consistent(page);
        } else check(await sha256(await (await exportFile(id)).arrayBuffer()) === args.blankSha256,
            "首次放置前接收工程已改变");
    }
    const data = Uint8Array.from(atob(args.archiveBase64),c => c.charCodeAt(0));
    const file = new File([data],args.fileName,{type:"application/octet-stream"});
    await active(page,1);
    deadline();
    const res = await eda.sch_SourcePrimitiveComponent.addCbbCircuitFromFile({
        projectId:id, schematicName:target.schematicName, pageName:args.pageName,
        source:file, x:args.x10mil, y:args.y10mil, nameConflict:"rename"
    });
    const v = res?.value;
    args.definitionCount = (args.definitionCount || 0) + 1;
    check(await P.waitForReady(id,10000)===true,"放置后工程树未就绪");
    if (args.mode) {
        const flushed = await eda.sch_SourceDocument.waitForPersistReady(
            {projectId:id,timeoutMs:10000});
        const state = await eda.sch_SourceDocument.getPersistState({projectId:id});
        check(flushed?.ok===true && !flushed.timeout && state?.ok===true &&
            state.value?.isFolder===true && state.value.pendingDocs?.length===0 &&
            state.value.pendingManifest===false && !state.value.lastError,
            "本地文档持久化未确认");
    }
    for (let n=0; n<20; ++n) {
        const list = await eda.dmt_Board.getAllBoardsInfo();
        const ready = Array.isArray(list) &&
            (!args.definitionScopes || list.length===1+args.definitionCount) && list.every(d =>
            d?.uuid===target.boardUuid ||
            (d?.itemType==="Board" && d.parentProjectUuid===id &&
             d.schematic?.parentProjectUuid===id && d.pcb?.parentProjectUuid===id &&
             ["CBB PCB","PCB"].includes(d.pcb.itemType) && d.schematic.page?.length &&
             d.schematic.page.every(pg=>pg.parentSchematicUuid===d.schematic.uuid)));
        if (ready) {
            if (args.definitionScopes) {
                const added = list.filter(d=>d.uuid!==target.boardUuid &&
                    !args.definitionScopes.some(old=>old.boardUuid===d.uuid));
                check(added.length===1 && text(added[0].name) &&
                    added[0].name===(v?.moduleName || args.cbbName),
                    "放置后缺少唯一对应的原生模块定义板");
                const extra = added[0];
                args.definitionScopes.push({
                    boardUuid:extra.uuid,boardName:extra.name,schematicUuid:extra.schematic.uuid,
                    pcbDocUuid:extra.pcb.uuid,pageUuids:extra.schematic.page.map(p=>p.uuid).sort()
                });
            }
            break;
        }
        check(n<19,"放置后定义板未就绪");
        await new Promise(resolve=>setTimeout(resolve,150));
    }
    await consistent(page);
    if (args.frameBox) {
        check(res?.ok === true, "原生模块放置失败");
        await activate(page,1);
        await consistent(page);
        const [x,y,w,h] = args.frameBox;
        deadline();
        check(await eda.sch_PrimitiveRectangle.create(
            x,y,w,h,0,0,"#000000",undefined,2,0), "功能框创建失败");
        for (const [content,offset,size,bold] of [
            [args.title,16,14,true], [args.summary,35,10,false]
        ]) {
            if (!content) continue;
            await active(page,1);
            deadline();
            check(await eda.sch_PrimitiveText.create(
                x+12,y-offset,content,0,"#000000",undefined,size,bold,false,false,0),
                "功能框文字创建失败");
        }
        if (args.mode) {
            const flushed2 = await eda.sch_SourceDocument.waitForPersistReady(
                {projectId:id,timeoutMs:10000});
            const state2 = await eda.sch_SourceDocument.getPersistState({projectId:id});
            check(flushed2?.ok===true && !flushed2.timeout && state2?.ok===true &&
                state2.value?.isFolder===true && state2.value.pendingDocs?.length===0 &&
                state2.value.pendingManifest===false && !state2.value.lastError,
                "功能框标注持久化未确认");
        }
        await consistent(page);
    }
    const actual = await libraries();
    check(actual.project === expected.project && actual.personal === expected.personal &&
          (v?.landingLibraryUuid === expected.project || (args.mode && v?.landingLibraryUuid===id)),
          "模块落地库与登记工程库不一致");
    check(res?.ok === true && text(v?.groupId) && text(v.cbbUuid) && text(v.landingLibraryUuid) &&
        Array.isArray(v.primitiveIds) && v.primitiveIds.length && v.primitiveIds.every(text) &&
        new Set(v.primitiveIds).size === v.primitiveIds.length, "原生模块放置回执不完整");
    const ids = await members();
    await active(page,1);
    check(ids.length > before.length && before.every(uid => ids.includes(uid)),
          "原生模块放置后器件身份或数量不符");
    return {ok:true,groupId:v.groupId,groupName:v.groupName,moduleName:v.moduleName,
        cbbUuid:v.cbbUuid,landingLibraryUuid:v.landingLibraryUuid,
        definition:args.definitionScopes?.at(-1),primitiveCount:v.primitiveIds.length,ids};
"""
    + live.END
)

_SAVE_SCH_JS = (
    _SCH
    + live.SAVE_PAGE
    + """
    for (const name of target.pageNames) {
        const uuid = target.pageUuidByName[name];
        await checkPage(uuid, args.uidsByPage?.[name] ?? args.expectedUids);
        await savePage(uuid);
    }
"""
    + cbb_local.PERSIST
    + """
    return {ok:true};
"""
    + live.END
)

_SYNC_JS = (
    _SCH
    + _CHECK_PCB
    + """
    for (const name of target.pageNames)
        await checkPage(target.pageUuidByName[name], args.uidsByPage?.[name] ?? args.expectedUids);
    await activate(target.pcbDocUuid,3);
    await assertBaseline(host,await eda.pcb_PrimitiveComponent.getAll(),true);
    await active(target.pcbDocUuid,3);
    deadline();
    check(await eda.pcb_Document.importChanges(target.schematicUuid,true) === true,
          "原理图同步失败");
    await active(target.pcbDocUuid,3);
    if (host.length) await assertBaseline(host,await eda.pcb_PrimitiveComponent.getAll(),false);
    return {ok:true};
"""
    + live.END
)

_SAVE_PCB_JS = (
    _SCOPE
    + _CHECK_PCB
    + live.SAVE_PCB
    + """
    await activate(target.pcbDocUuid,3);
    const parts = await eda.pcb_PrimitiveComponent.getAll();
    const ids = parts.map(c => c.getState_UniqueId());
    check(new Set(ids).size === ids.length && ids.length === args.expectedUids.length &&
        ids.every(uid => args.expectedUids.includes(uid)), "主板器件与原理图映射冲突");
    await assertBaseline(host,parts,false);
    await savePcb();
"""
    + cbb_local.PERSIST
    + """
    return {ok:true};
"""
    + live.END
)

_RESTORE_PCB_POSES_JS = (
    _SCOPE
    + _CHECK_PCB
    + """
    const pcb = args.pcbDocUuid;
    await activate(pcb,3);
    if (!args.mode) check(await sha256(await (await exportFile(id)).arrayBuffer()) === args.syncArchiveSha256,
          "恢复前主板归档已变化");
    const all = await eda.pcb_PrimitiveComponent.getAll();
    await assertBaseline(args.syncComponents,all,true);
    const same = (item,mv) => item?.getState_PrimitiveId() === mv.primitive_id &&
        item.getState_UniqueId() === mv.unique_id &&
        item.getState_Designator() === mv.designator && item.getState_PrimitiveLock() === false &&
        Math.abs(item.getState_X() - mv.before_x_mil) <= 0.0001 &&
        Math.abs(item.getState_Y() - mv.before_y_mil) <= 0.0001 &&
        item.getState_Layer() === mv.before_layer_id &&
        angleDiff(item.getState_Rotation(),mv.before_angle_deg) <= 0.0001;
    check(all.length === args.moves.length + host.length &&
        !args.moves.some(m=>host.some(p=>p.unique_id===m.unique_id)) &&
        args.moves.every(m => all.filter(c => same(c,m)).length === 1),
        "恢复前主板身份或位姿变化");
    const attr = (attrs,sm) => {
        const matches = attrs.filter(a => a.getState_PrimitiveId() === sm.attr_id);
        const a = matches[0];
        check(matches.length===1 && a.getState_Key()==="Designator" &&
            a.getState_PrimitiveLock()===false && a.getState_ValueVisible()===true &&
            a.getState_Value()===sm.designator && a.getState_ParentPrimitiveId()===sm.parent_pid &&
            args.moves.some(m=>m.primitive_id===sm.parent_pid && m.designator===sm.designator),
            "丝印归属变化");
        return a;
    };
    if (args.silkMoves.length) {
        const attrs = await eda.pcb_PrimitiveAttribute.getAll();
        for (const sm of args.silkMoves) {
            const a = attr(attrs,sm);
            check(Math.abs(a.getState_X()-sm.before_x_mil) <= 0.0001 &&
                Math.abs(a.getState_Y()-sm.before_y_mil) <= 0.0001 &&
                angleDiff(a.getState_Rotation(),sm.before_angle_deg) <= 0.0001,
                "同步后丝印位姿已改变");
        }
    }
    for (const mv of args.moves) {
        await active(pcb,3);
        check(same(await eda.pcb_PrimitiveComponent.get(mv.primitive_id),mv),
              "临写时器件位姿不符");
        deadline();
        const updated = await eda.pcb_PrimitiveComponent.modify(mv.primitive_id, {
            x:mv.target_x_mil, y:mv.target_y_mil,
            rotation:mv.target_angle_deg, layer:mv.target_layer_id
        });
        check(same(updated,{...mv,before_x_mil:mv.target_x_mil,before_y_mil:mv.target_y_mil,
            before_angle_deg:mv.target_angle_deg,before_layer_id:mv.target_layer_id}),
            "主板位姿修改未确认");
    }
    for (const sm of args.silkMoves) {
        await active(pcb,3);
        const a = attr(await eda.pcb_PrimitiveAttribute.getAll(),sm);
        check(a.getState_Layer()===sm.target_layer_id &&
            [a.getState_X(),a.getState_Y(),a.getState_Rotation()].every(Number.isFinite),
            "移动后缺少丝印位姿");
        deadline();
        const result = await eda.pcb_PrimitiveAttribute.modify(sm.attr_id, {
            x:sm.target_x_mil, y:sm.target_y_mil, rotation:sm.target_angle_deg
        });
        check(result?.getState_PrimitiveId() === sm.attr_id &&
              result.getState_ParentPrimitiveId() === sm.parent_pid &&
              result.getState_Layer() === sm.target_layer_id &&
              Math.abs(result.getState_X()-sm.target_x_mil)<=0.0001 &&
              Math.abs(result.getState_Y()-sm.target_y_mil)<=0.0001 &&
              angleDiff(result.getState_Rotation(),sm.target_angle_deg)<=0.0001,"丝印修改未确认");
    }
    return {ok:true,appliedCount:args.moves.length,silkAppliedCount:args.silkMoves.length};
"""
    + live.END
)

_READ_PCB = (
    _SCOPE
    + cbb_local.PERSIST
    + """
    const schNetlist = [];
    for (const name of target.pageNames) {
        const raw = await readSchematic(name);
        if (!schNetlist.includes(raw)) schNetlist.push(raw);
    }
    await activate(args.pcbDocUuid,3);
    const comps = await eda.pcb_PrimitiveComponent.getAll();
    const rawNetlist = await eda.pcb_Net.getNetlist("JLCEDA");

    const rows = (comps || []).map(c => {
        const uid = String(c.getState_UniqueId() || "");
        return {
            unique_id: uid,
            primitive_id: String(c.getState_PrimitiveId() || ""),
            designator: String(c.getState_Designator() || ""),
            name: String(c.getState_Name() || ""),
            locked: c.getState_PrimitiveLock(),
            x_mil: Number(c.getState_X()),
            y_mil: Number(c.getState_Y()),
            layer_id: Number(c.getState_Layer()),
            angle_deg: Number(c.getState_Rotation())
        };
    });

    await active(args.pcbDocUuid,3);
"""
)
_READ_RESULT = (
    """
    const archiveBase64 = args.includeArchive ? await archive() : "";
    await active(args.pcbDocUuid,3);
    return {ok:true,components:rows,netlist:rawNetlist,archiveBase64,schNetlist,
        drcSummary,drcDetails};
"""
    + live.END
)
_READ_SYNC_JS = _READ_PCB + "const drcSummary={}, drcDetails=null;" + _READ_RESULT
_REOPEN_VERIFY_JS = _READ_PCB + live.DRC + _READ_RESULT


def _schematic_netlist(raw: object) -> dict[str, Any]:
    """Accept one schematic-wide export or consistent per-page component maps."""
    if not isinstance(raw, list) or not raw:
        return live.sch_netlist(raw)
    result = live.sch_netlist(raw[0])
    for entry in raw[1:]:
        other = live.sch_netlist(entry)
        if any(result.get(k) != other.get(k) for k in ("version", "projectId")):
            raise ValueError("原理图跨页网表身份不一致")
        for uid, component in other["components"].items():
            if result["components"].setdefault(uid, component) != component:
                raise ValueError("原理图跨页网表器件冲突")
    return result


def _scope(ref: ReceiverProjectRef) -> dict[str, object]:
    return dict(
        accountUuid=ref.account_uuid,
        projectUuid=ref.project_uuid,
        friendlyName=ref.friendly_name,
        boardUuid=ref.board_uuid,
        boardName=ref.board_name,
        schematicUuid=ref.schematic_uuid,
        schematicName=ref.schematic_name,
        pageName=ref.page_name,
        pageUuid=ref.page_uuid,
        pageUuidByName=ref.page_uuid_by_name,
        pcbDocUuid=ref.pcb_doc_uuid,
    )


def _editor_hash(record: Atom) -> bytes:
    """4.1.128 本地重开可能移除首次票号，保留设计数据和全部其余外壳字段。"""
    if record.without_first_ticket is not None:
        first = record.header["firstTicket"]
        if type(first) is not int or first < 0:
            raise ValueError("首次票号无效")
    return record.without_first_ticket or record.content_hash


def _document_signature(documents: tuple[Document, ...]) -> str:
    return design_digest(
        (_editor_hash(d.head), (_editor_hash(r) for r in (*d.records, *d.tombstones)))
        for d in documents
    )


def _copy_signature(raw: bytes) -> str:
    return _document_signature(inspect_export(raw, max_bytes=64 << 20).documents)


@dataclass(frozen=True)
class _CopyScope:
    """副本导入保持文档身份。模块符号 UUID 与定义板 UUID 是两个不同的标识。"""

    signature: str
    host: dict[str, Any]
    definitions: dict[str, dict[str, Any]]
    definition_signatures: dict[str, str]


def _copy_scope(raw: bytes) -> _CopyScope:
    snapshot = inspect_export(raw, max_bytes=64 << 20)
    docs = snapshot.documents
    hosts = host_pcbs(docs)
    if len(hosts) != 1 or _meta(hosts[0]).get("parent") != "":
        raise ValueError("副本宿主不唯一或归属不明")
    boards = [d for d in docs if d.kind == "BOARD"]
    schemas = [d for d in docs if d.kind == "SCH"]
    pcbs = [d for d in docs if d.kind == "PCB"]
    pages = [d for d in docs if d.kind == "SCH_PAGE"]
    symbols = [d for d in docs if d.kind == "SYMBOL" and _meta(d).get("docType") == 17]
    if (
        not len(boards) == len(schemas) == len(pcbs) == 1 + len(symbols)
        or len(snapshot.owners) != len(pages)
        or any(owner.findings for owner in snapshot.owners)
    ):
        raise ValueError("副本图板、图页或原生模块符号归属不完整")
    host: dict[str, Any] = {}
    definitions: dict[str, dict[str, Any]] = {}
    signatures: dict[str, str] = {}
    for board in boards:
        (sch,) = [d for d in schemas if _meta(d).get("board") == board.uuid]
        (pcb,) = [d for d in pcbs if _meta(d).get("board") == board.uuid]
        sheets = [d for d in pages if _meta(d).get("schematic") == sch.uuid]
        if not sheets:
            raise ValueError("副本板卡缺少原理图页")
        binding = dict(
            boardUuid=board.uuid,
            schematicUuid=sch.uuid,
            pcbDocUuid=pcb.uuid,
            pageUuids=sorted(d.uuid for d in sheets),
        )
        if pcb.uuid == hosts[0].uuid:
            host = binding
            continue
        title = _meta(board).get("title")
        matches = [d for d in symbols if _meta(d).get("title") == title]
        if not title or len(matches) != 1 or _meta(sch).get("title") != title:
            raise ValueError("原生模块符号与定义板不一一对应")
        symbol = matches[0]
        definitions[symbol.uuid] = dict(binding, boardName=title)
        signatures[symbol.uuid] = _document_signature((board, sch, pcb, *sheets, symbol))
    if not host or len(definitions) != len(symbols):
        raise ValueError("副本宿主或定义板身份冲突")
    return _CopyScope(_document_signature(docs), host, definitions, signatures)


def _blank_rectangle(row: Atom) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """仅认模板折线和 4.1.128 的零偏移、无旋转、无圆角矩形。"""
    path = row.data.get("path")
    derived = row.kind == "BOARD"
    if row.header.keys() - {"type", "id", "ticket", "firstTicket"}:
        raise ValueError("空板板框含未知外壳字段")
    body: dict[str, object] = {}
    if derived:
        if row.local_id != "BOARD" or not isinstance(path, list) or len(path) != 1:
            raise ValueError("空板板形标识或轮廓数量异常")
        path = path[0]
    else:
        if (
            row.data.get("polyType") != "BOARD_OUTLINE"
            or row.data.get("locked") is not False
            or not ({"layer", "layerId"} & row.data.keys())
            or not ({"net", "netName"} & row.data.keys())
        ):
            raise ValueError("空板板框属性不完整或已锁定")
        # 只允许已知的字段别名和导入样式，所有出现的层、网络字段均须一致。
        fields = {
            "polyType": "BOARD_OUTLINE",
            "locked": False,
            "layer": 11,
            "layerId": 11,
            "net": "",
            "netName": "",
            "strokeWidth": 10,
            "width": 5,
            "groupId": 0,
            "zIndex": -1,
        }
        body = {k: v for k, v in fields.items() if k in row.data}

    if not isinstance(path, list):
        raise ValueError("空板板框路径无效")
    if len(path) == 7 and path[0] == "R":
        w, h = path[3], path[4]
    elif len(path) == 11 and path[8] == "L":
        w, h = path[2], path[5]
    else:
        raise ValueError("空板板框路径格式不符")
    if any(type(n) not in (int, float) or n <= 0 for n in (w, h)):
        raise ValueError("空板板框尺寸无效")
    width, height = Decimal(str(w)), Decimal(str(h))
    ring = (
        ["R", 0, height, width, height, 0, 0]
        if path[0] == "R"
        else [0, 0, width, 0, width, height, 0, height, "L", 0, 0]
    )
    body["path"] = [ring] if derived else ring
    # 按原始十进制摘要反验整条记录，避免浮点舍入、布尔零或额外路径蒙混过关。
    if content_hash(dict(row.header), body) != row.content_hash:
        raise ValueError("空板板框属性或矩形几何不符")
    return Decimal(0), Decimal(0), width, height


_PCB_UI_PREF_KEYS = frozenset({"color", "display", "pick", "transparency", "viewMode"})


def _is_pcb_ui_pref(record: Atom) -> bool:
    return (
        record.kind == "PRIMITIVE"
        and record.local_id.startswith('["PRIMITIVE",')
        and set(record.data) <= _PCB_UI_PREF_KEYS
    )


def _is_default_sch_canvas(record: Atom) -> bool:
    return (
        record.kind == "CANVAS"
        and record.local_id == "CANVAS"
        and record.data.get("originX") == 0
        and record.data.get("originY") == 0
        and set(record.data) <= {"originX", "originY", "yAxisDirection"}
        and record.data.get("yAxisDirection", "up") == "up"
    )


def _verified_blank_sheet_frame(snap: Any, doc: Any) -> tuple[str | None, set[str], bytes | None]:
    """仅认无引脚、无封装的 docType=20 原生图框及其附属非物理属性。"""
    comps = [r for r in doc.records if r.kind == "COMPONENT"]
    if not comps:
        return None, set(), None
    if len(comps) != 1:
        return None, set(), None
    fc = comps[0]
    frame_symbols = {
        d.uuid
        for d in snap.documents
        if d.kind == "SYMBOL"
        and not d.tombstones
        and [r.data.get("docType") for r in d.records if r.kind == "META"] == [20]
        and not any(r.kind == "PIN" for r in d.records)
    }
    frame_devices = {
        d.uuid
        for d in snap.documents
        if d.kind == "DEVICE"
        and not d.tombstones
        and any(
            r.kind == "META"
            and isinstance(r.data.get("attributes"), dict)
            and r.data["attributes"].get("Symbol") in frame_symbols
            and not r.data["attributes"].get("Footprint")
            for r in d.records
        )
    }
    attrs = [r for r in doc.records if r.kind == "ATTR" and r.data.get("parentId") == fc.local_id]
    by_key = {str(r.data.get("key") or ""): r.data.get("value") for r in attrs}
    sym = by_key.get("Symbol")
    dev = by_key.get("Device")
    forbidden = {"Footprint", "Designator", "Unique ID", "Reuse Block"}
    if (
        sym not in frame_symbols
        or (dev is not None and dev not in frame_devices)
        or any(by_key.get(k) for k in forbidden)
    ):
        return None, set(), None
    digest = content_hash(
        {"type": "SHEET_FRAME"},
        {
            "partId": fc.data.get("partId"),
            "x": fc.data.get("x"),
            "y": fc.data.get("y"),
            "rotation": fc.data.get("rotation"),
            "isMirror": bool(fc.data.get("isMirror", False)),
            "page": [by_key.get(k) for k in ("@Page Name", "@Page No", "@Page Count")],
        },
    )
    return fc.local_id, {r.local_id for r in attrs}, digest


def _blank_signature(
    raw: bytes, receiver: ReceiverProjectRef | None = None, *, local: bool = False
) -> tuple[bytes, ...]:
    """按唯一角色及父链核对空白接收工程，支持导入后的无歧义文档重映射。"""
    snap = inspect_export(raw, max_bytes=64 << 20)
    (board,) = [d for d in snap.documents if d.kind == "BOARD"]
    (sch,) = [d for d in snap.documents if d.kind == "SCH"]
    (pcb,) = [d for d in snap.documents if d.kind == "PCB"]
    pages: dict[str, str] = {}
    settings = []
    for doc in (board, sch, *(d for d in snap.documents if d.kind == "SCH_PAGE"), pcb):
        kind = doc.kind
        if doc.tombstones:
            raise ValueError("空板存在删除记录")
        (meta,) = [r for r in doc.records if r.kind == "META"]
        if kind in ("SCH", "PCB") and meta.data.get("board") != board.uuid:
            raise ValueError("空板宿主归属异常")
        if kind == "SCH_PAGE" and meta.data.get("schematic") != sch.uuid:
            raise ValueError("空板图页归属异常")
        allowed = {"CANVAS", "META"}
        frame_cid: str | None = None
        frame_attr_ids: set[str] = set()
        if kind == "SCH_PAGE":
            name = meta.data.get("title")
            if (
                not isinstance(name, str)
                or not name.strip()
                or name in pages
                or doc.uuid in pages.values()
            ):
                raise ValueError("空板图页身份不唯一")
            pages[name] = doc.uuid
            settings.append(
                content_hash(
                    {"type": "SCH_PAGE"}, {"title": name, "zIndex": meta.data.get("zIndex")}
                )
            )
            frame_cid, frame_attr_ids, frame_digest = _verified_blank_sheet_frame(snap, doc)
            if frame_digest is not None:
                settings.append(frame_digest)
        if kind == "PCB":
            edges = [r for r in doc.records if r.kind == "POLY"]
            shapes = [r for r in doc.records if r.kind == "BOARD"]
            if len(edges) != 1 or len(shapes) > 1:
                raise ValueError("空板须有唯一板框且至多一条派生板形")
            bounds = _blank_rectangle(edges[0])
            if shapes and _blank_rectangle(shapes[0]) != bounds:
                raise ValueError("空板板形与轮廓不符")
            settings.append(content_hash({"type": "BOARD_OUTLINE"}, {"bounds": list(bounds)}))
            allowed.update(
                {
                    "LAYER",
                    "LAYER_PHYS",
                    "ACTIVE_LAYER",
                    "RULE_TEMPLATE",
                    "RULE",
                    "SILK_OPTS",
                    "PREFERENCE",
                    "POLY",
                    "BOARD",
                }
            )
        for r in doc.records:
            if local and kind == "PCB" and _is_pcb_ui_pref(r):
                continue
            if local and kind == "SCH_PAGE" and _is_default_sch_canvas(r):
                continue
            if kind == "SCH_PAGE" and frame_cid is not None:
                if r.kind == "COMPONENT" and r.local_id == frame_cid:
                    continue
                if r.kind == "ATTR" and r.local_id in frame_attr_ids:
                    continue
            if r.kind not in allowed:
                raise ValueError(f"空白工程含计划外图元（{kind} 第 {r.line} 行 {r.kind}）")
            if r.kind != "META":
                digest = _editor_hash(r) if local else r.content_hash
                if r.kind not in ("BOARD", "POLY"):
                    settings.append(digest)
    if not pages or (
        receiver
        and (
            board.uuid != receiver.board_uuid
            or sch.uuid != receiver.schematic_uuid
            or pcb.uuid != receiver.pcb_doc_uuid
            or pages != receiver.page_uuid_by_name
        )
    ):
        raise ValueError("空板身份不符")
    return tuple(sorted(settings))


def _checked_payload(path: Path, permit: WritePermit) -> bytes:
    expected = permit.baseline["archives"].get(str(path))
    if not expected:
        raise ValueError("模块归档不在审批范围")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("模块归档摘要发生变化")
    return data


def _copy_payload(path: Path, permit: WritePermit, name: str, *, sheet: bool = False) -> bytes:
    """只给获批副本更换工程标题。保留文档、器件、归属和原始记录流。"""
    if str(path) != permit.baseline["host_archive_path"] or path.resolve(strict=True) != path:
        raise ValueError("宿主副本来源不符")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != permit.baseline["host_archive_sha256"]:
        raise ValueError("宿主副本基线已改变")
    if sheet:
        from .schematic_sheet import arrange_sheet

        raw, report = arrange_sheet(raw, permit.baseline["sheet_request"], name)
        if report != {
            k: v for k, v in permit.baseline["sheet_review"].items() if k != "prior_layout_findings"
        }:
            raise ValueError("图框或原理图分组重算与签批不一致")
    stream = read_epro2(raw, max_bytes=64 << 20)
    buf = BytesIO()
    with ZipFile(BytesIO(raw)) as src, ZipFile(buf, "w", compression=ZIP_DEFLATED) as dest:
        if (
            len(set(src.namelist())) != len(src.namelist())
            or sum(i.file_size for i in src.infolist()) > 64 << 20
        ):
            raise ValueError("宿主归档重复或超限")
        for member in src.namelist():
            if (
                member not in (stream.member, "project2.json")
                and not member.startswith("IMAGE/")
                or member.startswith("/")
                or ".." in member.split("/")
                or "\\" in member
                or ":" in member
            ):
                raise ValueError("宿主归档含非预期文件")
            if member != "project2.json":
                dest.writestr(member, src.read(member))
        meta = json.loads(src.read("project2.json"), object_pairs_hook=_unique)
        if meta.get("cbb_project") or meta.get("title") == name:
            raise ValueError("接收副本名称须独立且来源不能为模块定义")
        meta["title"] = name
        dest.writestr("project2.json", json.dumps(meta, ensure_ascii=False))
    return buf.getvalue()


def _added_uids(before: list[str], after: object) -> tuple[str, ...]:
    if (
        not isinstance(after, list)
        or not all(isinstance(uid, str) and uid and uid.strip() == uid for uid in after)
        or len(set(after)) != len(after)
        or not set(before) < set(after)
    ):
        raise ValueError("原生放置缺失、删除或重复器件身份")
    return tuple(sorted(set(after).difference(before)))


def _check_host(
    baseline: tuple[LivePcbComponentState, ...], observed: tuple[LivePcbComponentState, ...]
) -> None:
    # 归档器件名称与画布显示名可能不同。坐标与角度仅容忍 4.1.128 的 IEEE-754 往返舍入（1e-9），其余全等。
    parts = {p.unique_id: p for p in observed}
    if len(parts) != len(observed) or len({p.unique_id for p in baseline}) != len(baseline):
        raise ValueError("主板器件身份重复")
    for old in baseline:
        current = parts.get(old.unique_id)
        if (
            current is None
            or current.primitive_id != old.primitive_id
            or current.designator != old.designator
            or current.layer_id != old.layer_id
            or current.locked != old.locked
            or current.pin_nets != old.pin_nets
            or not math.isclose(current.x_mil, old.x_mil, rel_tol=0.0, abs_tol=1e-9)
            or not math.isclose(current.y_mil, old.y_mil, rel_tol=0.0, abs_tol=1e-9)
            or abs(((current.angle_deg - old.angle_deg) % 360.0 + 180.0) % 360.0 - 180.0) > 1e-9
        ):
            raise ValueError("实测宿主基线与审批不符")


def _as_dict(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value))
        except ValueError:
            return default
    return default


def _parse_components(raw_rows: list[dict[str, Any]]) -> tuple[LivePcbComponentState, ...]:
    out: list[LivePcbComponentState] = []
    for r in raw_rows:
        if type(r.get("locked")) is not bool or not r["primitive_id"] or not r["unique_id"]:
            raise ValueError("缺少主板锁定状态或器件标识")
        out.append(
            LivePcbComponentState(
                unique_id=str(r["unique_id"]),
                primitive_id=str(r["primitive_id"]),
                designator=str(r["designator"]),
                name=str(r.get("name") or ""),
                x_mil=float(r["x_mil"]),
                y_mil=float(r["y_mil"]),
                layer_id=int(r["layer_id"]),
                angle_deg=float(r["angle_deg"]) % 360.0,
                pin_nets={str(k): str(v) for k, v in dict(r.get("pin_nets") or {}).items()},
                locked=r["locked"],
            )
        )
    return tuple(out)


def read_imported_host(
    client: Client,
    root: Path,
    baseline: dict[str, Any],
    receiver: ReceiverProjectRef,
    *,
    sync_archive: bytes | None = None,
) -> ReceiverBoardSnapshot:
    """重读已登记的本地宿主。使用独立只读会话，不对外返回可写后端。"""
    index = cbb_local._destination(root, baseline, receiver.friendly_name)
    if (
        (not baseline.get("preexisting_components") and sync_archive is None)
        or str(index) != receiver.local_project_path
        or hashlib.sha256(str(index.parent).encode()).hexdigest() != receiver.project_uuid
        or receiver.local_mode != baseline["mode"]
        or receiver.account_uuid != baseline["account_uuid"]
    ):
        raise ValueError("对账宿主与原接收路径、身份或模式不一致")
    imported = bool(baseline.get("preexisting_components"))
    if imported:
        original = Path(baseline["host_archive_path"]).read_bytes()
        if hashlib.sha256(original).hexdigest() != baseline["host_archive_sha256"]:
            raise ValueError("对账来源摘要已改变")
        copy = _copy_scope(original)
    else:
        if (
            sync_archive is None
            or baseline.get("host_archive_path")
            or baseline.get("host_archive_sha256")
        ):
            raise ValueError("缺少独立工程同步归档或来源范围不明")
        copy = _copy_scope(sync_archive)
        if sorted(d["boardName"] for d in copy.definitions.values()) != sorted(
            Path(name).stem for name in baseline["archives"]
        ):
            raise ValueError("独立工程定义板范围与审批不一致")
    if imported and sync_archive is not None:
        observed = _copy_scope(sync_archive)
        added = observed.definitions.keys() - copy.definitions.keys()
        if (
            copy.host != observed.host
            or not copy.definition_signatures.items() <= observed.definition_signatures.items()
            or sorted(observed.definitions[k]["boardName"] for k in added)
            != sorted(Path(name).stem for name in baseline["archives"])
        ):
            raise ValueError("对账归档的主板、旧定义或新增模块范围与审批不一致")
        copy = observed
    if copy.host != dict(
        boardUuid=receiver.board_uuid,
        schematicUuid=receiver.schematic_uuid,
        pcbDocUuid=receiver.pcb_doc_uuid,
        pageUuids=sorted(receiver.page_uuid_by_name.values()),
    ):
        raise ValueError("对账图板与原宿主不一致")
    runtime = cbb_local.environment(client, root, copy=imported)
    if any(runtime[k] != baseline.get(k) for k in runtime):
        raise ValueError("对账时账号、客户端或本地配置已改变")
    local = cbb_local._LocalReceiver(
        client,
        index,
        receiver.project_uuid,
        dict(
            mode=receiver.local_mode,
            roots=baseline["roots"],
            accountUuid=receiver.account_uuid,
            offlinePrincipal=baseline["offline_principal"],
            projectUuid=receiver.project_uuid,
            friendlyName=receiver.friendly_name,
        ),
        cbb_local._directory(index.parent),
        cbb_local._directory(index.parent.parent),
        {},
    )
    files = local.check()
    local.files = files
    backend = LiveCbbBackend(client, root)
    backend._local = local
    backend._copy = copy
    backend._definitions = dict(copy.definitions)
    snap = backend.reopen_and_verify_snapshot(receiver=receiver, include_archive=True)
    if local.files != files:
        raise ValueError("只读采集期间副本文件发生变化，保持冻结")
    return snap


class LiveCbbBackend:
    """面向真实嘉立创 EDA Pro 4.1.128 的原生 CBB 实例化与重开验收后端。"""

    def __init__(self, client: Client, root: Path) -> None:
        self._client = client
        self._root = root
        self._blank: tuple[ReceiverProjectRef, str] | None = None
        self._synced: ReceiverBoardSnapshot | None = None
        self._local: cbb_local._LocalReceiver | None = None
        self._sessions: set[str] = set()
        self._host: tuple[LivePcbComponentState, ...] = ()
        self._host_snapshot: ReceiverBoardSnapshot | None = None
        self._copy: _CopyScope | None = None
        self._definitions: dict[str, dict[str, Any]] = {}
        self._added: dict[str, tuple[str, ...]] = {}

    def local_environment(self, *, copy: bool = False) -> dict[str, Any]:
        """只读核实本机模式、登录身份和工程根，供审批前采集及执行时复核。"""
        return cbb_local.environment(self._client, self._root, copy=copy)

    def online_environment(self, *, friendly_name: str) -> dict[str, Any]:
        """在独立空会话只读核对个人空间及名称占用。导入时还会核对实际生成的短名。"""
        if _mode(self._client) != "ONLINE":
            raise ValueError("在线接收必须使用 ONLINE 模式")
        probe = (
            live._CATALOG
            + """
            check((await P.getCurrentProjectInfo()) == null, "预检必须使用独立空白会话");
            return {ok:true, accountUuid:account};
        """
            + live.END
        )
        with (
            TemporaryDirectory(dir=_scratch(self._root)) as td,
            _blank_session(self._client) as sess,
        ):
            result = _read(
                self._client,
                sess,
                Path(td) / "catalog.js",
                probe,
                {"friendlyName": friendly_name, "slug": friendly_name},
            )
        return dict(mode="ONLINE", version=self._client.version, account_uuid=result["accountUuid"])

    @contextmanager
    def _session(self, receiver: ReceiverProjectRef | None = None) -> Iterator[tuple[str, int]]:
        local = self._local
        if receiver and (
            receiver.local_project_path != (str(local.index) if local else "")
            or receiver.local_mode != (local.scope["mode"] if local else "")
            or local
            and receiver.project_uuid != local.project_uuid
        ):
            raise ValueError("未登记的本地接收工程")
        if local:
            if local.check() != local.files:
                raise ValueError("本地接收工程在会话间发生变化")
            manager = online_project._own_project(self._client, local.index)
        else:
            if _mode(self._client) != "ONLINE":
                raise ValueError("接收工程与当前运行模式不符")
            manager = _blank_session(self._client)
        with manager as session:
            if session[0] in self._sessions:
                raise ValueError("未取得独立新会话")
            self._sessions.add(session[0])
            yield session
        if local:
            local.files = local.check()

    def _invoke(
        self, session: tuple[str, int], path: Path, script: str, args: dict[str, object]
    ) -> dict[str, object]:
        # 首次放置仍要复核宿主基线。已有定义数量与本轮已放置次数分别计数。
        args = dict(args, definitionCount=len(self._added), placementIndex=len(self._added))
        if self._copy:
            for key, value in self._copy.host.items():
                if args.setdefault(key, value) != value:
                    raise ValueError("调用范围与批准的宿主图板不一致")
            if self._copy.definitions:
                if len(self._definitions) != len(self._copy.definitions) + len(self._added):
                    raise ValueError("原生模块定义板数量与放置回执不一致")
                args.update(
                    definitionCount=len(self._definitions),
                    definitionScopes=list(self._definitions.values()),
                )
        if self._local:
            if not script.startswith(_ONLINE):
                raise ValueError("非本地受控模板")
            script = cbb_local.LOCAL_OPEN + script.removeprefix(_ONLINE)
            return self._local.invoke(session, path, script, args)
        return _read(self._client, session, path, script, args)

    def _verify_definitions(self, raw: bytes | None) -> None:
        """比对同步、重开归档中原定义的设计内容，以及本轮实测的完整定义集合。"""
        if not self._copy or not self._copy.definitions:
            return
        if not raw:
            raise ValueError("缺少含原生模块定义板的完整副本归档")
        observed = _copy_scope(raw)
        if (
            observed.host != self._copy.host
            or observed.definitions != self._definitions
            or not self._copy.definition_signatures.items()
            <= observed.definition_signatures.items()
        ):
            raise ValueError("副本宿主、既有定义内容或放置回执与归档不符")

    def host_snapshot(self, *, receiver: ReceiverProjectRef) -> ReceiverBoardSnapshot:
        """返回本次独立导入后、放置前实读的宿主快照，不打开工程或重算 DRC。"""
        snapshot = self._host_snapshot
        if snapshot is None or snapshot.receiver != receiver:
            raise ValueError("没有匹配当前接收副本的宿主实读快照")
        return deepcopy(snapshot)

    def _args(self, receiver: ReceiverProjectRef, permit: WritePermit) -> dict[str, object]:
        if (
            receiver.local_project_path != permit.baseline.get("local_project_path", "")
            or (receiver.local_mode or "ONLINE") != (permit.baseline.get("mode") or "ONLINE")
            or receiver.account_uuid != permit.baseline["account_uuid"]
        ):
            raise ValueError("写许可中的接收路径、模式或账号改变")
        return {
            **_scope(receiver),
            "expiresMs": permit.expires_ms,
            "preexisting": [asdict(p) for p in self._host],
        }

    def create_receiver_project(
        self,
        *,
        friendly_name: str,
        description: str = "",
        template_epro2: Path | None = None,
        board_width_mil: float | None = None,
        board_height_mil: float | None = None,
        page_names: tuple[str, ...] = ("P1",),
    ) -> ReceiverProjectRef:
        permit = require_write(self, "create_receiver_project")
        self._blank = self._synced = None
        self._host = ()
        self._host_snapshot = None
        self._copy = None
        self._definitions = {}
        self._added = {}
        self._local = None
        if template_epro2 is None:
            raise ValueError("缺少审批模板归档")
        mode = _mode(self._client)
        if mode != (permit.baseline.get("mode") or "ONLINE"):
            raise ValueError("审批与终端运行模式不符")
        if (board_width_mil is None) != (board_height_mil is None):
            raise ValueError("板框尺寸不完整")
        approved = permit.baseline.get("preexisting_components") or []
        local = mode in cbb_local.MODES
        if approved:
            _parse_components(approved)
            payload = _copy_payload(template_epro2, permit, friendly_name)
            self._copy = _copy_scope(payload)
            self._definitions = dict(self._copy.definitions)
        else:
            template = _checked_payload(template_epro2, permit)
            with TemporaryDirectory(dir=_scratch(self._root), prefix="m9-template-") as td:
                path = Path(td) / "template.epro2"
                path.write_bytes(template)
                payload = build_blank_receiver_epro2(
                    path,
                    friendly_name=friendly_name,
                    description=description,
                    board_width_mil=3500.0 if board_width_mil is None else board_width_mil,
                    board_height_mil=2400.0 if board_height_mil is None else board_height_mil,
                    native_outline="preexisting_components" in permit.baseline,
                    page_names=page_names,
                )
            blank_signature = _blank_signature(payload, local=local)
        binding: dict[str, object] = {}
        if local:
            self._local = cbb_local._create_local(
                self._client, self._root, permit, friendly_name, payload
            )
        elif permit.baseline.get("local_project_path"):
            raise ValueError("云端接收禁止复用本地路径")
        with (
            TemporaryDirectory(dir=_scratch(self._root), prefix="m9-create-") as td,
            self._session() as sess,
        ):
            if not self._local:
                slug = f"m9-cbb-recv-{int(time.time() * 1000)}"
                res = _read(
                    self._client,
                    sess,
                    Path(td) / "create_receiver.js",
                    _CREATE_RECEIVER_JS,
                    {
                        "friendlyName": friendly_name,
                        "slug": slug,
                        "accountUuid": permit.baseline["account_uuid"],
                        "expiresMs": permit.expires_ms,
                        "blankArchiveBase64": base64.b64encode(payload).decode("ascii"),
                    },
                )
                binding = live.bind_import(res, permit.register, friendly_name, slug)
            res = self._invoke(
                sess,
                Path(td) / "bind.js",
                _BIND_BLANK_JS,
                {**binding, "preexisting": approved, "expectedPages": list(page_names)},
            )
            if self._copy:
                if any(res.get(k) != v for k, v in self._copy.host.items() if k != "pageUuids"):
                    raise ValueError("导入回执与批准的宿主身份不符")
                baseline = self._invoke(
                    sess,
                    Path(td) / "read_host.js",
                    _REOPEN_VERIFY_JS,
                    {
                        **{k: v for k, v in res.items() if k != "archiveBase64"},
                        "includeArchive": True,
                    },
                )
                host_archive = base64.b64decode(str(baseline["archiveBase64"]), validate=True)
                if _copy_signature(host_archive) != self._copy.signature:
                    raise ValueError("实测宿主与副本设计内容不一致")
                host_netlist, rows = read_live_board(
                    baseline.get("netlist"), baseline.get("components")
                )
                self._host = _parse_components(rows)
                if len(self._host) != len(approved):
                    raise ValueError("实测宿主基线与审批不符")
                _check_host(_parse_components(approved), self._host)
        mapping = res.get("pageUuidByName", {res["pageName"]: res["pageUuid"]})
        if not isinstance(mapping, dict) or (not approved and set(mapping) != set(page_names)):
            raise ValueError("接收工程图页与计划不符")
        ref = ReceiverProjectRef(
            project_uuid=str(res["projectUuid"]),
            friendly_name=str(res["friendlyName"]),
            board_name=str(res["boardName"]),
            schematic_uuid=str(res["schematicUuid"]),
            schematic_name=str(res["schematicName"]),
            page_uuid=str(res["pageUuid"]),
            page_name=str(res["pageName"]),
            page_uuid_by_name=mapping,
            pcb_doc_uuid=str(res["pcbDocUuid"]),
            board_uuid=str(res["boardUuid"]),
            account_uuid=str(res["accountUuid"]),
            local_project_path=str(self._local.index) if self._local else "",
            local_mode=mode if self._local else "",
        )
        raw = base64.b64decode(str(res["archiveBase64"]), validate=True)
        if not approved and blank_signature != _blank_signature(raw, ref, local=local):
            raise ValueError("空板规则或板框改变")
        if self._copy:
            if self._copy.signature != _copy_signature(raw) or self._copy.host[
                "pageUuids"
            ] != sorted(mapping.values()):
                raise ValueError("非空副本与批准归档的设计内容或身份不符")
            summary = _as_dict(baseline.get("drcSummary"))
            details = _as_dict(baseline.get("drcDetails"))
            violations = details.get("violations")
            if (
                summary.get("complete") is not True
                or summary.get("source") != "checkDetailed"
                or not isinstance(violations, list)
                or type(details.get("totalCount")) is not int
                or details["totalCount"] != len(violations)
                or summary.get("total_items") != len(violations)
            ):
                raise ValueError("放置前宿主原生 DRC 缺失或不完整")
            self._host_snapshot = ReceiverBoardSnapshot(
                receiver=ref,
                components=self._host,
                pcb_netlist=host_netlist,
                drc_summary=summary,
                archive_bytes=host_archive,
                drc_details=details,
                schematic_netlist=_schematic_netlist(baseline.get("schNetlist")),
                preexisting_components=self._host,
            )
        self._blank = (ref, hashlib.sha256(raw).hexdigest())
        return ref

    def place_instances_and_sync_pcb(
        self,
        *,
        receiver: ReceiverProjectRef,
        instances: list[dict[str, Any]],
    ) -> tuple[tuple[PlacedCbbInstanceReceipt, ...], ReceiverBoardSnapshot]:
        """在单个隔离会话内依次放置全部 CBB 实例并同步到宿主主 PCB，返回放置回执与同步后 PCB 快照。"""
        permit = require_write(self, "place_instances_and_sync_pcb")
        blank, self._blank = self._blank, None
        if (
            not instances
            or blank is None
            or blank[0] != receiver
            or receiver.account_uuid != permit.baseline["account_uuid"]
        ):
            raise ValueError("未登记独立接收工程")
        if len({str(i["instance_id"]) for i in instances}) != len(instances):
            raise ValueError("实例标识重复")
        payloads = [_checked_payload(Path(inst["archive_path"]), permit) for inst in instances]
        args = self._args(receiver, permit)
        ids = [p.unique_id for p in self._host]
        by_page: dict[str, list[str]] = {name: [] for name in receiver.page_names}
        by_page[receiver.page_name].extend(ids)
        if any(i.get("page_name", receiver.page_name) not in by_page for i in instances):
            raise ValueError("实例目标图页未登记")
        receipts: list[PlacedCbbInstanceReceipt] = []
        with (
            TemporaryDirectory(dir=_scratch(self._root), prefix="m9-place-") as td,
            self._session(receiver) as sess,
        ):
            for idx, inst in enumerate(instances):
                name = inst.get("page_name", receiver.page_name)
                permit.intent(f"place_{idx}")
                epro2_bytes = payloads[idx]
                encoded = base64.b64encode(epro2_bytes).decode("ascii")
                res = self._invoke(
                    sess,
                    Path(td) / f"place_{idx}.js",
                    _PLACE_SINGLE_CBB_JS,
                    {
                        **args,
                        "expectedUids": by_page[name],
                        "pageName": name,
                        "pageUuid": receiver.page_uuid_by_name[name],
                        "frameBox": inst.get("schematic_frame_box"),
                        "title": inst.get("schematic_title", ""),
                        "summary": inst.get("schematic_summary", ""),
                        "fileName": f"{inst['cbb_name']}.epro2",
                        "cbbName": inst["cbb_name"],
                        "archiveBase64": encoded,
                        "blankSha256": blank[1],
                        "x10mil": float(inst["schematic_x_10mil"]),
                        "y10mil": float(inst["schematic_y_10mil"]),
                    },
                )
                added = _added_uids(by_page[name], res.get("ids"))
                if set(added).intersection(ids):
                    raise ValueError("原理图跨页 UID 冲突")
                by_page[name].extend(added)
                cbb_uuid = str(res["cbbUuid"])
                group_id = str(res["groupId"])
                group_name = str(res.get("groupName") or "")
                # 4.1.128 的 groupId 为同模块名下的实例序号（不同 cbbUuid 首次放置均为 "1"），
                # 以 cbbUuid 唯一性与非空 groupName 唯一性防止重复实例冲突。
                if (
                    any(
                        r.cbb_uuid == cbb_uuid or (group_name and r.group_name == group_name)
                        for r in receipts
                    )
                    or cbb_uuid in self._definitions
                ):
                    raise ValueError("原生放置分组或模块身份重复")
                if self._copy and self._copy.definitions:
                    definition = _as_dict(res.get("definition"))
                    if not definition or definition.get("boardName") != (
                        res.get("moduleName") or inst["cbb_name"]
                    ):
                        raise ValueError("放置回执缺少可核实的原生模块定义板")
                    self._definitions[cbb_uuid] = definition
                ids.extend(added)
                self._added[str(inst["instance_id"])] = added
                receipts.append(
                    PlacedCbbInstanceReceipt(
                        instance_id=str(inst["instance_id"]),
                        cbb_name=str(inst["cbb_name"]),
                        placed_x_10mil=float(inst["schematic_x_10mil"]),
                        placed_y_10mil=float(inst["schematic_y_10mil"]),
                        group_id=group_id,
                        # 可选显示名为 undefined 时 CLI JSON 会省略字段。身份仍取强校验的 ID。
                        group_name=group_name,
                        module_name=str(res.get("moduleName") or ""),
                        cbb_uuid=cbb_uuid,
                        landing_library_uuid=str(res["landingLibraryUuid"]),
                        primitive_count=_as_int(res.get("primitiveCount")),
                        added_uids=added,
                    )
                )

            args = self._args(receiver, permit)
            for step, script in (
                ("save_schematic", _SAVE_SCH_JS),
                ("import_changes", _SYNC_JS),
                ("save_pcb", _SAVE_PCB_JS),
            ):
                permit.intent(step)
                self._invoke(
                    sess,
                    Path(td) / f"{step}.js",
                    script,
                    {**args, "expectedUids": ids, "uidsByPage": by_page},
                )
            sync_res = self._invoke(
                sess,
                Path(td) / "read_sync.js",
                _READ_SYNC_JS,
                {**args, "includeArchive": True},
            )
            netlist, rows = read_live_board(sync_res.get("netlist"), sync_res.get("components"))
            sync_b64 = str(sync_res.get("archiveBase64") or "")
            sync_arc = base64.b64decode(sync_b64, validate=True) if sync_b64 else None
            snapshot = ReceiverBoardSnapshot(
                receiver=receiver,
                components=_parse_components(rows),
                pcb_netlist=netlist,
                drc_summary={},
                archive_bytes=sync_arc,
                schematic_netlist=_schematic_netlist(sync_res.get("schNetlist")),
                preexisting_components=self._host,
                added_uids_by_instance=dict(self._added),
            )
            if not sync_arc or set(ids) != {c.unique_id for c in snapshot.components}:
                raise ValueError("同步后归档或身份映射不完整")
            self._verify_definitions(sync_arc)
            _check_host(self._host, snapshot.components)
        self._synced = snapshot
        return tuple(receipts), snapshot

    def restore_pcb_poses_and_save(
        self,
        *,
        receiver: ReceiverProjectRef,
        moves: list[dict[str, Any]],
        silk_moves: list[dict[str, Any]] | None = None,
    ) -> int:
        """在独立写会话中按精确映射结果恢复宿主主 PCB 各器件坐标/角度/板面、整理位号丝印并保存。"""
        permit = require_write(self, "restore_pcb_poses_and_save")
        snap, self._synced = self._synced, None
        if (
            not snap
            or snap.receiver != receiver
            or not snap.archive_bytes
            or receiver.account_uuid != permit.baseline["account_uuid"]
        ):
            raise ValueError("缺少完整同步前置证据")
        new_uids = {uid for group in self._added.values() for uid in group}
        by_id = {c.primitive_id: c for c in snap.components if c.unique_id in new_uids}
        if (
            not new_uids
            or len(by_id) != len(new_uids)
            or len(by_id) + len(self._host) != len(snap.components)
            or any(p.unique_id in new_uids or p.primitive_id in by_id for p in self._host)
            or any(c.locked for c in by_id.values())
            or len(moves) != len(by_id)
            or {m["primitive_id"] for m in moves} != by_id.keys()
            or any(
                s["parent_pid"] not in by_id or by_id[s["parent_pid"]].designator != s["designator"]
                for s in silk_moves or ()
            )
            or len({s["attr_id"] for s in silk_moves or ()}) != len(silk_moves or ())
        ):
            raise ValueError("恢复范围只允许本次新增且未锁定的器件和所属丝印")
        bound = []
        for m in moves:
            part = by_id[m["primitive_id"]]
            if (
                m["designator"] != part.designator
                or m.get("unique_id", part.unique_id) != part.unique_id
            ):
                raise ValueError("恢复目标器件位号不符")
            bound.append(
                dict(
                    m,
                    unique_id=part.unique_id,
                    before_x_mil=part.x_mil,
                    before_y_mil=part.y_mil,
                    before_angle_deg=part.angle_deg,
                    before_layer_id=part.layer_id,
                )
            )
        args = self._args(receiver, permit)
        with (
            TemporaryDirectory(dir=_scratch(self._root), prefix="m9-restore-") as td,
            self._session(receiver) as sess,
        ):
            permit.intent("restore_poses")
            res = self._invoke(
                sess,
                Path(td) / "restore_pcb.js",
                _RESTORE_PCB_POSES_JS,
                {
                    **args,
                    "syncArchiveSha256": hashlib.sha256(snap.archive_bytes).hexdigest(),
                    "syncComponents": [asdict(c) for c in snap.components],
                    "moves": bound,
                    "silkMoves": list(silk_moves or []),
                },
            )
            if res.get("appliedCount") != len(moves) or res.get("silkAppliedCount") != len(
                silk_moves or []
            ):
                raise ValueError("恢复回执计数异常")
            permit.intent("save_restored_pcb")
            self._invoke(
                sess,
                Path(td) / "save_restored.js",
                _SAVE_PCB_JS,
                {**args, "expectedUids": [c.unique_id for c in snap.components]},
            )
        return len(moves)

    def reopen_and_verify_snapshot(
        self,
        *,
        receiver: ReceiverProjectRef,
        include_archive: bool = True,
    ) -> ReceiverBoardSnapshot:
        """开启全新独立 CLI 会话重开接收工程，回读宿主主 PCB 全量位姿、网表、DRC 与归档。"""
        with (
            TemporaryDirectory(dir=_scratch(self._root), prefix="m9-reopen-") as td,
            self._session(receiver) as sess,
        ):
            res = self._invoke(
                sess,
                Path(td) / "reopen_verify.js",
                _REOPEN_VERIFY_JS,
                {
                    **_scope(receiver),
                    "includeArchive": include_archive,
                },
            )
        netlist, rows = read_live_board(res.get("netlist"), res.get("components"))
        raw_b64 = str(res.get("archiveBase64") or "")
        arc_bytes = base64.b64decode(raw_b64, validate=True) if raw_b64 else None
        self._verify_definitions(arc_bytes)
        return ReceiverBoardSnapshot(
            receiver=receiver,
            components=_parse_components(rows),
            pcb_netlist=netlist,
            drc_summary=_as_dict(res.get("drcSummary")),
            archive_bytes=arc_bytes,
            schematic_netlist=_schematic_netlist(res.get("schNetlist")),
            drc_details=_as_dict(res.get("drcDetails")) if res.get("drcDetails") else None,
            preexisting_components=self._host,
            added_uids_by_instance=dict(self._added) if self._added else None,
        )

    def open_visible_window(self, *, receiver: ReceiverProjectRef) -> None:
        """打开一个新的可见嘉立创 EDA 窗口展示接收工程的原理图与宿主 PCB，并释放 CLI 句柄。"""
        if receiver.local_project_path or self._local or _mode(self._client) != "ONLINE":
            raise ValueError("本地接收只使用已登记的独立无界面会话")
        live.open_view(
            self._client, self._root, {**_scope(receiver), "focusPages": [receiver.page_uuid]}
        )
