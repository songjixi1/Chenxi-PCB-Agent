"""专用校准板的固定官方接口，禁止透传代码或工程路径。"""

import json
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .capture import _EXPORT, _OPEN, _OPEN_BOARD, _archive, _read
from .client import Client, _blank_session, _mode, _object, _owned, _scratch, _value
from .offline import code_size
from .schematic import inspect_export

_CATALOG = """
let stage="版本";try{
const version=await eda.sys_Environment.getEditorCurrentVersion()

stage="系统库";const lib=await eda.lib_LibrariesList.getSystemLibraryUuid()
if(!lib) return {ok:false,stage:"系统库未就绪"}
stage="搜索";const items=await eda.lib_Device.searchByProperties({supplierId:"C1523"},lib,undefined,undefined,5,1)
if(items.length!==1||items[0].otherProperty["Supplier Part"]!=="C1523")return {ok:false,stage:"系统库不唯一"}
const {uuid,footprint,symbol,name}=items[0]
stage="封装";const shape=await eda.lib_Footprint.getGeometry(footprint.uuid,lib)
stage="符号";const sch=await eda.lib_Symbol.getGeometry(symbol.uuid,lib)
stage="账号"
let user,teams
for(let i=0;i<24;i++){
    try {
        user=await eda.sys_Environment.getUserInfo()
        teams=await eda.dmt_Team.getAllTeamsInfo()
        if(user?.uuid && teams?.some(t=>t.uuid===user.uuid))break
    }catch{}
    await new Promise(r=>setTimeout(r,300))
}
if(!user?.uuid || !teams?.some(t=>t.uuid===user.uuid))return {ok:false,stage:"个人空间未就绪"}
const projects=[]
for(const t of teams){
    if(t.uuid!==user.uuid)continue
    for(let i=0;i<24;i++){
        const ids=await eda.dmt_Project.getAllProjectsUuid(t.uuid)
        if(ids.length){projects.push(...ids);break}
        await new Promise(r=>setTimeout(r,400))
    }
}
return {ok:true,version,lib,uuid,footprint,symbol,name,shape,sch,user:user.uuid,
 teams:teams.map(t=>({id:t.uuid,identity:t.identity,personal:t.name==="个人",same:t.uuid===user.uuid,account:t.uuid===user.username})),projects:projects.sort()}
}catch(e){return {ok:false,stage:stage+String(e).slice(0,180)}}
"""


def catalog(client: Client, root: Path) -> dict[str, object]:
    if _mode(client) != "ONLINE":
        raise ValueError("仅支持已核验的在线客户端")
    with TemporaryDirectory(dir=_scratch(root)) as tmp, _blank_session(client) as session:
        return _read(client, session, Path(tmp) / "系统库.js", _CATALOG, {})


_GUARD = """
let stage="初始身份"
const p=args.plan
const fail=message=>{throw new Error(message)}
const check=(ok,message)=>{if(!ok)fail(message)}
const current=async id=>{
    const info=await eda.dmt_Project.getCurrentProjectInfo()
    check(info?.itemType==="Project" && info.uuid===id && info.friendlyName===p.source &&
          info.teamUuid===p.account,"当前工程不符")
    return info
}
const board=async id=>{
    const boards=await eda.dmt_Board.getAllBoardsInfo()
    const b=boards[0]
    check(boards.length===1 && b.uuid && b.parentProjectUuid===id &&
          b.pcb?.itemType==="PCB" && b.pcb.parentProjectUuid===id &&
          b.schematic?.itemType==="Schematic" && b.schematic.parentProjectUuid===id,"板卡归属不符")
    return b
}
const active=async (id,doc,kind)=>{
    await current(id)
    const d=await eda.dmt_SelectControl.getCurrentDocumentInfo()
    check(d?.uuid===doc && d.parentProjectUuid===id && d.documentType===kind,"当前文档不符")
}
const activate=async (id,doc,kind)=>{
    const tab=await eda.dmt_EditorControl.openDocument(doc)
    check(tab && await eda.dmt_EditorControl.waitForDocumentReady(tab,10000) &&
          await eda.dmt_EditorControl.activateDocument(tab),"文档屏障失败")
    await active(id,doc,kind)
}
try{
check(Date.now()<Date.parse(p.expires),"授权过期")
check((await eda.sys_Environment.getUserInfo())?.uuid===p.account,"账号变化")
const id=args.project
"""
_NEW = """
stage="创建空工程"
const uuid=await eda.dmt_Project.createProject(p.source,"cal-"+p.token)
return {ok:!!uuid,stage,uuid}
"""
_DOC = """
const b=await board(id)
check(b.uuid===args.board && b.pcb.uuid===args.pcb && b.schematic.page.length===1 &&
      b.schematic.page[0].uuid===args.page,"板卡变化")
const ref={libraryUuid:p.library,uuid:p.device}
const uids=p.designators.map((_,i)=>"cal"+p.token+i)
"""
_SCH = (
    _DOC
    + """
stage="激活原理图"
await activate(id,args.page,1)
check((await eda.sch_PrimitiveComponent.getAll("part")).length===0,"图页非空")
for(const [i,xy] of p.schematic.entries()){
    stage="放置原理图"+i
    await active(id,args.page,1)
    const obj=await eda.sch_PrimitiveComponent.create(ref,...xy,undefined,0,false,true,true)
    check(obj && obj.getState_PrimitiveId(),"原理图器件缺失")
    await active(id,args.page,1)
    const result=await eda.sch_PrimitiveComponent.modify(obj.getState_PrimitiveId(),
        {designator:p.designators[i],uniqueId:uids[i]})
    check(result?.getState_UniqueId()===uids[i] && result.getState_Designator()===p.designators[i],"原理图身份未落定")
}
stage="原理图保存"
await active(id,args.page,1)
check(await eda.sch_Document.save()===true,"原理图保存失败")
check((await eda.sch_Document.waitForAllDocsConsistent())?.ok===true,"原理图屏障")
return {ok:true,stage,uids}
"""
)
_PCB = (
    _DOC
    + """
stage="激活主板"
await activate(id,args.pcb,3)
check((await eda.pcb_PrimitiveComponent.getAll()).length===0,"主板非空")
const polygon=eda.pcb_MathPolygon.createPolygon(p.outline)
stage="创建板框"
check(polygon && await eda.pcb_PrimitivePolyline.create("",11,polygon,p.width,false),"板框创建失败")
for(const [i,xy] of p.positions.entries()){
    stage="放置封装"+i
    await active(id,args.pcb,3)
    const obj=await eda.pcb_PrimitiveComponent.create(ref,p.top,...xy,p.angle,false)
    check(obj && obj.getState_PrimitiveId(),"封装缺失")
    await active(id,args.pcb,3)
    const result=await eda.pcb_PrimitiveComponent.modify(obj.getState_PrimitiveId(),
        {designator:p.designators[i],uniqueId:uids[i]})
    check(result?.getState_UniqueId()===uids[i] && result.getState_Designator()===p.designators[i] &&
        result.getState_X()===xy[0] && result.getState_Y()===xy[1] &&
        result.getState_Layer()===p.top && result.getState_Rotation()===p.angle,"封装身份或位姿")
}
stage="主板保存"
await active(id,args.pcb,3)
check(await eda.pcb_Document.save()===true,"主板保存失败")
return {ok:true,stage,uids}
"""
)
_SYNC = (
    _DOC
    + """
stage="核验关联原理图"
check(b.schematic.uuid===args.schematic,"原理图不符")
await activate(id,args.page,1)
check((await eda.sch_Document.waitForAllDocsConsistent())?.ok===true,"原理图屏障")
await activate(id,args.pcb,3)
const positions=async ()=>{
    const parts=await eda.pcb_PrimitiveComponent.getAll()
    check(parts.length===2,"封装数量")
    return uids.map((uid,i)=>{
        const obj=parts.find(v=>v.getState_UniqueId()===uid)
        check(obj && obj.getState_Designator()===p.designators[i] &&
              obj.getState_X()===p.positions[i][0] && obj.getState_Y()===p.positions[i][1] &&
              obj.getState_Layer()===p.top && obj.getState_Rotation()===p.angle,"封装位姿或身份不符")
        return obj.getState_PrimitiveId()
    })
}
const before=await positions()
const diff=await eda.sys_Tool.netlistComparison(args.schematic,args.pcb)
check(Array.isArray(diff) && diff.length===0,"存在组件或网络差异")
await active(id,args.pcb,3)
stage="关联原理图同步"
check(await eda.pcb_Document.importChanges(args.schematic,true)===true,"同步未确认")
await active(id,args.pcb,3)
const after=await positions()
check(JSON.stringify(before)===JSON.stringify(after),"封装身份变化")
stage="同步保存"
check(await eda.pcb_Document.save()===true,"保存未确认")
return {ok:true,stage,before,after}
"""
)

_END = """
}catch(e){return {ok:false,stage,reason:String(e).slice(0,240)}}
"""


def _initialize(
    client: Client,
    root: Path,
    plan: dict[str, Any],
    baseline: dict[str, Any],
    log: Callable[[str, dict[str, Any]], None],
    *,
    finish: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """固定步骤，仅在本次空白会话内消费新建回执。写操作没有重试。"""
    if client.version != plan["version"] or _mode(client) != "ONLINE":
        raise ValueError("初始化环境变化")
    with TemporaryDirectory(dir=_scratch(root)) as tmp, _blank_session(client) as session:
        path = Path(tmp) / "校准.js"
        snapshot = _read(client, session, path, _CATALOG, {})
        if snapshot != baseline:
            raise ValueError("初始化基线变化")
        args: dict[str, Any] = {"plan": plan, "project": None}

        def issue(label: str, code: str) -> dict[str, Any]:
            script = "const args=" + json.dumps(args) + "\n" + _GUARD + code + _END
            code_size(script)
            path.write_bytes(script.encode())
            sid, render = session
            _owned(client, sid, render)
            log(label + "意图", dict(session=sid, project=args["project"]))
            reply = _object(
                _value(client, "invoke", "--session", sid, "--code-file", path.as_posix())
            )
            log(label + "回执", reply)
            if reply.get("ok") is not True:
                raise ValueError("初始化未确认", reply)
            return reply

        if finish:
            project = finish["project"]
            args.update({k: finish[k] for k in ("project", "pcb", "page", "board")}, limit=64 << 20)
            _read(client, session, path, _OPEN + "\nreturn {ok:true}", args)
            export = _read(client, session, path, _EXPORT, args)
            snap = inspect_export(_archive(export, 64 << 20), max_bytes=64 << 20)
            if (
                snap.design_digest != finish["design"]
                or {d.uuid: d.version for d in snap.documents} != finish["versions"]
                or export["name"] != plan["source"]
            ):
                raise ValueError("临写前文档版本或设计基线变化")
            if finish["purpose"] == "SYNC_NEW_CALIBRATION_ONLY":
                args["schematic"] = finish["schematic"]
                return issue("关联原理图同步", _SYNC)
            if finish["purpose"] != "CALIBRATION_FINISH_NEW_ONLY":
                raise ValueError("未授权的初始化目的")
            issue("原理图", _SCH)
            issue("主板", _PCB)
            return {k: args[k] for k in ("project", "board", "pcb", "page")}
        reply = issue("新建", _NEW)
        project = reply.get("uuid")
        if not isinstance(project, str) or not project.strip() or project in baseline["projects"]:
            raise ValueError("新工程身份未确认")
        return {"project": project}


_INSPECT = """
const info=await eda.dmt_Project.getProjectInfo(args.project)
if(info?.uuid!==args.project || info.friendlyName!==args.name || info.itemType!=="Project")
    return {ok:false,stage:"工程查询"}
if(!(await eda.dmt_Project.openProject(args.project)) || !(await eda.dmt_Project.waitForReady(args.project,12000)))
    return {ok:false,stage:"工程就绪"}
const current=await eda.dmt_Project.getCurrentProjectInfo()
const boards=await eda.dmt_Board.getAllBoardsInfo()
return {ok:true,info,current,boards}
"""


_MANUFACTURING = """
const doc=await eda.dmt_SelectControl.getCurrentDocumentInfo()
if(doc?.uuid!==args.pcb || doc.parentProjectUuid!==args.project || doc.documentType!==3)
    return {ok:false,stage:"检查文档"}
const result={}
try{result.diff=await eda.sys_Tool.netlistComparison(args.sch,args.pcb)}catch(e){result.error=String(e)}
try{const f=await eda.pcb_ManufactureData.getPcbInfoFile()
if(f && f.size<100000)result.info=await f.text()}catch(e){result.infoError=String(e)}
try{const f=await eda.pcb_ManufactureData.getAutoLayoutJsonFile()
if(f && f.size<300000)result.layout=await f.text()}catch(e){result.layoutError=String(e)}
return {ok:true,result}
"""


def _inspect_new(client: Client, root: Path, project: str, name: str) -> dict[str, Any]:
    if _mode(client) != "ONLINE":
        raise ValueError("运行模式变化")
    with TemporaryDirectory(dir=_scratch(root)) as tmp, _blank_session(client) as session:
        path = Path(tmp) / "对账.js"
        baseline = _read(client, session, path, _CATALOG, {})
        if not isinstance(baseline["projects"], list) or project not in baseline["projects"]:
            raise ValueError("新建工程未出现在本人清单")
        result = _read(client, session, path, _INSPECT, {"project": project, "name": name})
        if isinstance(result["boards"], list) and len(result["boards"]) == 1:
            board = result["boards"][0]
            args = dict(
                project=project, board=board["uuid"], pcb=board["pcb"]["uuid"], limit=64 << 20
            )
            _read(
                client,
                session,
                path,
                _OPEN_BOARD + "\nreturn {ok:true}",
                args,
            )
            first = _read(client, session, path, _EXPORT, args)
            result["archive"] = _archive(first, 64 << 20)
            result["manufacturing"] = _read(
                client, session, path, _MANUFACTURING, dict(args, sch=board["schematic"]["uuid"])
            )["result"]
        return dict(result, baseline=baseline, session=session[0])


def _discover_copies(client: Client, root: Path, known: list[str]) -> dict[str, Any]:
    """无 UUID 时只读核对个人空间新增工程，不改动或打开候选项。"""
    if _mode(client) != "ONLINE":
        raise ValueError("运行模式变化")
    with TemporaryDirectory(dir=_scratch(root)) as tmp, _blank_session(client) as session:
        path = Path(tmp) / "副本对账.js"
        baseline = _read(client, session, path, _CATALOG, {})
        projects = baseline.get("projects")
        if not isinstance(projects, list) or not set(known) <= set(projects):
            raise ValueError("空间清单不全")
        added = sorted(set(projects) - set(known))
        result = _read(
            client,
            session,
            path,
            """
const items=[]
for(const id of args.added)items.push(await eda.dmt_Project.getProjectInfo(id))
return {ok:true,items}
""",
            {"added": added},
        )
        return dict(result, session=session[0], baseline=baseline)


_IMPORT = """
stage="校验独立归档"
const bytes=Uint8Array.from(atob(args.payload),c=>c.charCodeAt(0))
const file=new File([bytes],"calibration.epro2",{type:"application/octet-stream"})
check(file.size===args.size,"工程文件长度不符")
const ids=await eda.dmt_Project.getAllProjectsUuid(p.account)
check(JSON.stringify(ids.sort())===JSON.stringify(args.known),"工程清单变化")
stage="独立归档导入"
const created=await eda.sys_FileManager.importProjectByProjectFile(file,"JLCEDA Pro",
    {importOption:"ImportDocument"},
    {operation:"New Project",newProjectOwnerTeamUuid:p.account,
     newProjectName:"cal-import-"+p.token,newProjectFriendlyName:args.target})
return {ok:!!created?.uuid && created.itemType==="Project" && created.teamUuid===p.account &&
    created.friendlyName===args.target,stage,created}
"""


def _import_snapshot(
    client: Client,
    root: Path,
    plan: dict[str, Any],
    baseline: dict[str, Any],
    target: str,
    archive: bytes,
    log: Callable[[str, dict[str, Any]], None],
) -> dict[str, Any]:
    import base64

    if client.version != plan["version"] or _mode(client) != "ONLINE":
        raise ValueError("导入运行环境不符")
    with TemporaryDirectory(dir=_scratch(root)) as tmp, _blank_session(client) as session:
        path = Path(tmp) / "导入.js"
        if _read(client, session, path, _CATALOG, {}) != baseline:
            raise ValueError("原请求可能迟到或工程清单变化")
        args = dict(
            plan=plan,
            target=target,
            known=baseline["projects"],
            size=len(archive),
            payload=base64.b64encode(archive).decode("ascii"),
        )
        script = "const args=" + json.dumps(args) + "\n" + _GUARD + _IMPORT + _END
        code_size(script)
        path.write_bytes(script.encode())
        sid, render = session
        _owned(client, sid, render)
        log("独立归档导入意图", dict(session=sid, target=target))
        reply = _object(_value(client, "invoke", "--session", sid, "--code-file", path.as_posix()))
        log("独立归档导入回执", reply)
        if reply.get("ok") is not True:
            raise ValueError("导入未确认", reply)
        item = _object(reply["created"])
        if not item["uuid"] or item["uuid"] in baseline["projects"]:
            raise ValueError("导入工程身份冲突")
        return item
