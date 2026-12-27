"""T2 原生原理图落图与接网脚本生成（基于嘉立创 Pro 4.1.128 官方 SCH_Source API）。

严格遵循官方 CLI 推荐链路：
1. 优先用 `eda.lib_Device.getByLcscIds`（冷启动可用）或 `searchByProperties` 解析器件；
2. 使用 `eda.sch_SourcePrimitiveComponent.add` 直接写入原理图源数据；
3. 使用 `eda.sch_SourcePin.getGeometry` 获取每个引脚的精确连接点坐标与 `side`（left/right/top/bottom），
   绝不猜测引脚方向，避免短线插进器件本体或四舍五入破坏半格坐标；
4. 使用 `eda.sch_SourcePrimitiveWire.add` 引出正交短线并绑定网络，对电源/地自动放置
   `eda.sch_SourcePrimitiveComponent.addNetFlag`（与资深工程师习惯一致，零交叉）；
5. 调用 `waitForAllDocsConsistent`、`sch_Document.save` 与 `sch_SourceDocument.waitForPersistReady`，
   可选执行 `pcb_Document.importChanges` 同步至 PCB 并等待落盘完成。
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from .schematic_frames import NATIVE_DRAW_FRAMES_JS
from .synthesis_frames import NATIVE_SYNTHESIS_SHEET_JS, build_synthesis_frames

Row = dict[str, Any]

_DRAW_SYNTHESIS_FRAMES_JS = """
const drawSynthesisFrames = async (wired, flags) => {
    if (!eda.sch_PrimitiveComponent?.getAll || !eda.sch_PrimitiveRectangle?.create ||
        !eda.sch_PrimitiveText?.create) {
        return {skipped_frames:args.partitionFrames.map(f=>({id:f.id,reason:"原生绘图接口不可用"}))};
    }
    __NATIVE_SYNTHESIS_SHEET__
    // 历史折线按原有连通片测量。片内所有触点都在本分区时才计入边界，
    // 跨区、宿主和无触点导线不拉大框。wired 是绘图专用副本。
    const contacts = new Map();
    for (const w of candidates) {
        const key = root(w.a);
        if (!contacts.has(key)) contacts.set(key, new Set());
        for (const p of localPins) {
            if (contains(w.line,p.x,p.y)) contacts.get(key).add(p.designator);
        }
    }
    for (const w of candidates) {
        const refs = [...contacts.get(root(w.a))];
        if (refs.length && args.partitionFrames.some(f=>refs.every(r=>f.members?.includes(r)))) {
            wired.push({designator:refs[0],line:w.line});
        }
    }
    __NATIVE_DRAW_FRAMES__
    check(titleBlockPreserved, "目标原理图原生图框未能保留");
    return {drawn_frames:drawnFrames, drawn_titles:drawnTitles, title_block_preserved:titleBlockPreserved,
        skipped_frames:[...(args.skippedSheetFrames || []),...skippedFrames]};
};
"""

_SYNTHESIZE_SCH_JS = """
const args = __ARGS_JSON__;
const check = (ok, msg) => { if (!ok) throw new Error(msg); };
const isPowerNet = n => /^(VCC|VDD|3V3|5V|12V|24V|VBAT|VM|VIN|VBUS|AVCC|DVCC)$/i.test(String(n || ""));
const isGroundNet = n => /^(GND|AGND|DGND|PGND|VSS)$/i.test(String(n || ""));

const info = await eda.dmt_Project.getCurrentProjectInfo();
check(info && info.itemType === "Project", "未打开有效嘉立创工程");
if (args.projectUuid) {
    check(info.uuid === args.projectUuid, "当前打开工程与目标身份不符");
}
const projectId = info.uuid;

const boards = await eda.dmt_Board.getAllBoardsInfo();
check(Array.isArray(boards) && boards.length > 0, "工程缺少有效板卡");
check(args.boardUuid || boards.length === 1, "存在多块板卡，请指定目标板卡");
const board = args.boardUuid ? boards.find(b => b.uuid === args.boardUuid) : boards[0];
check(board?.schematic?.name && board.schematic.page?.length, "缺少目标原理图页");
check(!args.sync_pcb || board.pcb?.uuid, "同步目标 PCB 不存在");
const schematicName = board.schematic.name;
const pages = board.schematic.page;
const targets = pages.filter(p =>
    (!args.pageName || p.name === args.pageName) && (!args.pageUuid || p.uuid === args.pageUuid));
check(targets.length === 1, "目标图页不存在或不唯一，请核对图页名称和编号");
const {name: pageName, uuid: pageUuid} = targets[0];
const identity = pageName => ({projectId, schematicName, pageName});
const touchedPages = new Set([pageUuid]);
const created = [], wired = [], flags = [], copiedWires = [], hostLinks = [], requests = [];
const stubLen = args.stub_len_10mil;
check(Number.isFinite(stubLen) && stubLen > 0, "引线长度无效");
const sameNet = (a,b) => a.toUpperCase() === b.toUpperCase();
const activate = async uuid => {
    const tab = await eda.dmt_EditorControl.openDocument(uuid);
    check(tab && await eda.dmt_EditorControl.waitForDocumentReady(tab, 15000) === true &&
        await eda.dmt_EditorControl.activateDocument(tab) === true, "文档未就绪：" + uuid);
};
const consistent = async () => {
    const r = await eda.sch_Document.waitForAllDocsConsistent({timeoutMs:15000});
    check(r?.ok === true && !r.timeout, "原理图读模型未就绪");
};
const persist = async () => {
    const r = await eda.sch_SourceDocument.waitForPersistReady({projectId,timeoutMs:15000});
    check(r?.ok === true && !r.timeout && !r.value?.pendingDocs?.length && !r.value?.pendingManifest,
        "源数据落盘未就绪：" + JSON.stringify(r));
};
const pinMap = async api => {
    const raw = await api.getNetlist("JLCEDA");
    const table = typeof raw === "string" ? JSON.parse(raw) : raw;
    check(table?.components, "无法读取原生器件网表");
    const components = Object.values(table.components);
    return (des, pin) => {
        const rows = components.filter(c => c.props?.Designator === des &&
            Object.prototype.hasOwnProperty.call(c.pinInfoMap || {},pin));
        const net = rows[0]?.pinInfoMap[pin]?.net;
        check(rows.length === 1 && typeof net === "string",
            "网表缺脚、重复或网络状态未知：" + des + "." + pin);
        return net;
    };
};
const getPins = async (pageName, primitiveId) => {
    const r = await eda.sch_SourcePin.getGeometry({...identity(pageName),primitiveId});
    check(r?.ok && Array.isArray(r.value) && r.value.length,
        "无法读取精确引脚几何：" + pageName + " / " + primitiveId);
    return r.value;
};
const contact = (geometry, designator, pin, net, page) => {
    const hits = geometry.filter(p=>String(p.pinNumber)===pin);
    const p = hits[0];
    const endpoint = designator + "." + pin;
    check(hits.length === 1 && Number.isFinite(p.x) && Number.isFinite(p.y),
        "引脚缺失、重复或坐标不明：" + endpoint);
    check(!p.noConnect && !p.isNoConnect, "引脚已标为不连接：" + endpoint);
    return {designator, pin, net, pageName:page.name, pageUuid:page.uuid,
        x:p.x, y:p.y, side:String(p.side || "").toLowerCase()};
};

// 先对照同板原生网表和逐页引脚几何，异网或不确定时不做任何源写入。
if (args.host_pin_links.length) {
    await activate(pageUuid);
    await consistent();
    const current = await pinMap(eda.sch_Netlist);
    for (const link of args.host_pin_links) {
        const {designator, pin, net} = link;
        const before = current(designator,pin);
        check(!before || sameNet(before,net),
            "宿主引脚已接异网：" + designator + "." + pin + " / " + before);
        const matches = [];
        for (const pg of pages) {
            if ((link.page_uuid && link.page_uuid !== pg.uuid) ||
                (link.page_name && link.page_name !== pg.name)) continue;
            const res = await eda.sch_SourcePrimitiveComponent.get({...identity(pg.name),designator});
            if (!res?.ok) continue;
            const primitiveId = res.value?.primitiveId;
            check(primitiveId, "宿主器件缺少标识：" + designator);
            const pins = await getPins(pg.name, primitiveId);
            if (pins.some(p=>String(p.pinNumber)===pin)) {
                matches.push({...contact(pins,designator,pin,net,pg),primitiveId,before_net:before});
            }
        }
        check(matches.length===1,"宿主引脚图页不存在或不唯一：" + designator + "." + pin);
        const item = matches[0];
        if (before) item.via = "existing";
        else {
            touchedPages.add(item.pageUuid);
            requests.push(item);
        }
        hostLinks.push(item);
    }
}
for (const spec of args.components) {
    for (const pg of pages) {
        const dup = await eda.sch_SourcePrimitiveComponent.get({
            ...identity(pg.name),designator:spec.designator
        });
        check(!dup?.ok, "位号在主板已存在，拒绝重号：" + spec.designator);
    }
}
const sysLib = await eda.lib_LibrariesList.getSystemLibraryUuid();
for (const spec of args.components) {
    let libUuid = spec.library_uuid || "";
    let devName = spec.device_name || "";
    if (!(libUuid && devName)) {
        if (spec.supplier_part) {
            let hit = null;
            try {
                const byId = await eda.lib_Device.getByLcscIds(spec.supplier_part, sysLib || undefined, false);
                hit = Array.isArray(byId) ? byId[0] : (byId && byId.uuid ? byId : null);
            } catch {}
            if (!hit && sysLib) {
                const hits = await eda.lib_Device.searchByProperties(
                    { supplierId: spec.supplier_part }, sysLib, undefined, undefined, 5, 1
                );
                hit = Array.isArray(hits) && hits.length >= 1 ? hits[0] : null;
            }
            check(hit && hit.name, "系统库未找到立创编号器件：" + spec.supplier_part);
            libUuid = hit.libraryUuid || sysLib;
            devName = hit.name;
        } else if (spec.mpn && sysLib) {
            const hits = await eda.lib_Device.searchByProperties(
                { partNumber: spec.mpn }, sysLib, undefined, undefined, 5, 1
            );
            const hit = Array.isArray(hits) && hits.length >= 1 ? hits[0] : null;
            check(hit && hit.name, "系统库未找到型号器件：" + spec.mpn);
            libUuid = hit.libraryUuid || sysLib;
            devName = hit.name;
        } else {
            throw new Error("器件缺少 device_name/library_uuid、supplier_part 或 mpn：" + spec.designator);
        }
    }

    const props = {};
    if (spec.value) props["Value"] = String(spec.value);
    const addRes = await eda.sch_SourcePrimitiveComponent.add({
        projectId,
        schematicName,
        pageName,
        libraryUuid: libUuid,
        name: devName,
        x: Number(spec.x_10mil),
        y: Number(spec.y_10mil),
        designator: String(spec.designator),
        rotation: Number(spec.rotation || 0),
        mirror: Boolean(spec.mirror),
        properties: Object.keys(props).length ? props : undefined,
    });
    check(addRes && addRes.ok && addRes.value?.primitiveId,
        "源数据放置器件失败：" + spec.designator + " -> " + JSON.stringify(addRes?.error || addRes));
    const pid = addRes.value.primitiveId;

    const geometry = await getPins(pageName,pid);
    const pinSummary = Object.entries(spec.pins || {}).map(([pin,net])=>
        contact(geometry,spec.designator,pin,net,targets[0]));
    requests.push(...pinSummary);
    created.push({designator:spec.designator,primitiveId:pid,libraryUuid:libUuid,deviceName:devName,pins:pinSummary});
}

// 原生导线仅在精确端点建立连接。相交或擦过引脚不能替代端点。
// 匿名历史折线按共同端点归组，仅在有且仅有一个网络依据时补名。
const point = (x,y) => JSON.stringify([x,y]);
const parent = new Map();
const root = k => {
    while (parent.has(k)) k = parent.get(k);
    return k;
};
const known = new Map();
const bind = (key,net) => {
    if (!net) return;
    const prior = known.get(root(key));
    check(!prior || sameNet(prior,net), "历史导线端点异网：" + prior + " / " + net);
    known.set(root(key),net);
};
const candidates = args.preserved_wires.map(w => {
    const [x,y,u,v] = w.line;
    const a = point(x,y), b = point(u,v);
    if (root(a)!==root(b)) parent.set(root(a),root(b));
    return {...w,a,b};
});
for (const w of candidates) bind(w.a,w.net);
const localPins = [...requests,...hostLinks.filter(p=>p.via==="existing")].filter(p=>p.pageUuid===pageUuid);
for (const p of localPins) bind(point(p.x,p.y),p.net);
const contains = ([x,y,u,v],a,b) =>
    Math.min(x,u)<=a && a<=Math.max(x,u) && Math.min(y,v)<=b && b<=Math.max(y,v);
const planned = [];
for (const w of candidates) {
    const net = known.get(root(w.a));
    check(net, "匿名历史导线没有可核实的同网端点：" + w.line);
    const [x,y,u,v] = w.line;
    const points = [[x,y],[u,v]];
    for (const p of localPins) {
        if (!contains(w.line,p.x,p.y)) continue;
        check(sameNet(net,p.net),"历史导线与引脚异网：" + p.designator + "." + p.pin);
        // 线段中间恰有目标引脚时分段，确保引脚确实是原生端点。
        points.push([p.x,p.y]);
        if (!p.via) p.via = "preserved_wire";
    }
    const distance = ([a,b]) => Math.abs(a-x)+Math.abs(b-y);
    points.sort((a,b)=>distance(a)-distance(b));
    for (let i=1;i<points.length;i++) {
        if (distance(points[i-1])!==distance(points[i])) {
            planned.push({pageName,net,line:[...points[i-1],...points[i]]});
        }
    }
}
for (const p of requests) {
    if (p.via) continue;
    const delta = {left:[-stubLen,0],right:[stubLen,0],top:[0,stubLen],bottom:[0,-stubLen]}[p.side];
    check(Array.isArray(delta),"无法确认引脚方向：" + p.designator + "." + p.pin);
    p.via = "new_stub";
    planned.push({pageName:p.pageName,net:p.net,line:[p.x,p.y,p.x+delta[0],p.y+delta[1]],pin:p});
}
// 不允许本批短线端点落到异网导线上，正交线内部互相跨过不自动视作连接。
for (let i=0;i<planned.length;i++) {
    const a=planned[i];
    for (let j=0;j<i;j++) {
        const b=planned[j];
        if (a.pageName!==b.pageName || sameNet(a.net,b.net)) continue;
        const touches = (l,r) => contains(l,r[0],r[1]) || contains(l,r[2],r[3]);
        check(!touches(a.line,b.line) && !touches(b.line,a.line),
            "异网导线端点相交：" + a.net + " / " + b.net);
    }
}
for (const {pageName,net,line,pin:p} of planned) {
    const result = await eda.sch_SourcePrimitiveWire.add({...identity(pageName),line,net});
    check(result?.ok === true && (!result.value?.net || sameNet(result.value.net,net)),
        "导线添加失败或返回异网：" + pageName + " / " + net + " / " + JSON.stringify(result?.error || result));
    if (!p) {
        copiedWires.push({line,net,pageName,primitiveId:result.value?.primitiveId});
        continue;
    }
    const {designator,pin,side}=p;
    wired.push({designator,pin,side,net,line,pageName});
    if (!args.place_net_flags || !(isPowerNet(net) || isGroundNet(net))) continue;
    const ground = isGroundNet(net);
    const type = ground ? "Ground" : "Power";
    const rotation = (ground ? {bottom:0,top:180,left:270,right:90} : {top:0,bottom:180,left:90,right:270})[side];
    const flag = {type,net,x:line[2],y:line[3],rotation};
    const r = await eda.sch_SourcePrimitiveComponent.addNetFlag({...identity(pageName),...flag});
    check(r?.ok === true,"创建电源或地标志失败：" + designator + "." + pin);
    flags.push({designator,pin,pageName,...flag});
}

__DRAW_SYNTHESIS_FRAMES__
let frameReport = {drawn_frames:[],drawn_titles:[],title_block_preserved:null,skipped_frames:[]};
await persist();
for (const uuid of touchedPages) {
    await activate(uuid);
    await consistent();
    if (uuid === pageUuid && args.partitionFrames.length) {
        const onTarget = item=>item.pageName===pageName;
        frameReport = {...frameReport, ...await drawSynthesisFrames(wired.filter(onTarget),flags.filter(onTarget))};
    }
    check(await eda.sch_Document.save() === true, "原理图保存失败：" + uuid);
    await persist();
}
await new Promise(r => setTimeout(r,1200));
await consistent();
const endpoints = [...hostLinks,...created.flatMap(c=>c.pins)];
const emptyPcbPads = [];
const verify = (lookup,field) => {
    for (const p of endpoints) {
        const actual = lookup(p.designator,p.pin);
        // 首次导入偶尔漏同步新件空脚，仅把明确的空网交给执行器补同步并重开逐脚复核。
        if (field === "pcb_net" && actual === "" && !hostLinks.includes(p)) {
            emptyPcbPads.push({designator:p.designator,pin:p.pin,expected:p.net});
            continue;
        }
        check(sameNet(actual,p.net),field + " 实读不符：" + p.designator + "." + p.pin +
            " 期望 " + p.net + " 实得 " + (actual || "空网"));
        p[field] = actual;
    }
};
verify(await pinMap(eda.sch_Netlist),"actual_net");
let overlaps = null;
try {
    overlaps = await eda.sch_Document.checkComponentOverlaps();
} catch {}
let synced = false;
if (args.sync_pcb) {
    await activate(board.pcb.uuid);
    check(await eda.pcb_Document.importChanges(board.schematic.uuid, true) === true, "原理图同步至 PCB 失败");
    await new Promise(r => setTimeout(r,800));
    check(await eda.pcb_Document.save() === true,"PCB 保存失败");
    await persist();
    verify(await pinMap(eda.pcb_Net),"pcb_net");
    synced = true;
}
return {
    ok:true, projectUuid:projectId, boardUuid:board.uuid, schematicName, pageName, pageUuid,
    created,wired,flags,overlaps,synced,empty_pcb_pads:emptyPcbPads,...frameReport,
    host_pin_links:hostLinks,copied_wires:copiedWires,saved_page_uuids:[...touchedPages],
};
"""


def render_schematic_synthesis_script(
    blueprint: Row,
    *,
    project_uuid: str = "",
    board_uuid: str = "",
    page_uuid: str = "",
    page_name: str = "",
    sync_pcb: bool = True,
    stub_len_10mil: int = 30,
    place_net_flags: bool = True,
    frame_spec: Row | None = None,
) -> str:
    """将已验证的子电路蓝图编译为嘉立创 4.1.128 官方 SCH_Source API 可执行脚本。"""
    if not blueprint.get("validated"):
        raise ValueError(f"子电路蓝图未通过预检，禁止生成落图脚本：{blueprint.get('blockers')}")
    wires = list(blueprint.get("preserved_wires") or [])
    for wire in wires:
        line = wire.get("line")
        if (
            not isinstance(line, list)
            or len(line) != 4
            or not all(type(n) in (int, float) and math.isfinite(n) for n in line)
        ):
            raise ValueError("历史导线必须是有效线段")
        x, y, u, v = line
        if (x == u) == (y == v):
            raise ValueError("只允许非零长度的正交历史导线")
    links = list(blueprint.get("host_pin_links") or [])
    seen = set()
    for link in links:
        key = (link["designator"], link["pin"])
        if key in seen or not all((*key, link["net"])):
            raise ValueError("宿主目标重复或缺失")
        seen.add(key)
    frames = build_synthesis_frames(blueprint, frame_spec)
    payload = dict(
        projectUuid=project_uuid,
        boardUuid=board_uuid,
        pageUuid=page_uuid,
        pageName=page_name,
        sync_pcb=bool(sync_pcb),
        stub_len_10mil=int(stub_len_10mil),
        place_net_flags=bool(place_net_flags),
        components=blueprint["components"],
        preserved_wires=wires,
        host_pin_links=links,
        partitionFrames=frames,
    )
    drawing = ""
    if frames:
        drawing = _DRAW_SYNTHESIS_FRAMES_JS.replace(
            "__NATIVE_SYNTHESIS_SHEET__", NATIVE_SYNTHESIS_SHEET_JS
        ).replace("__NATIVE_DRAW_FRAMES__", NATIVE_DRAW_FRAMES_JS)
    return _SYNTHESIZE_SCH_JS.replace("__DRAW_SYNTHESIS_FRAMES__", drawing).replace(
        "__ARGS_JSON__",
        json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")),
    )


def write_synthesis_script(
    blueprint: Row,
    output_path: Path,
    *,
    project_uuid: str = "",
    board_uuid: str = "",
    page_uuid: str = "",
    page_name: str = "",
    sync_pcb: bool = True,
    place_net_flags: bool = True,
    frame_spec: Row | None = None,
) -> Path:
    script = render_schematic_synthesis_script(
        blueprint,
        project_uuid=project_uuid,
        board_uuid=board_uuid,
        page_uuid=page_uuid,
        page_name=page_name,
        sync_pcb=sync_pcb,
        place_net_flags=place_net_flags,
        frame_spec=frame_spec,
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(script, encoding="utf-8")
    return output_path
