"""仅限隔离会话的工程只读导出，脚本固定，不接受调用方代码。"""

import base64
import json
import re
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from .client import Client, _blank_session, _mode, _object, _owned, _scratch, _value
from .offline import code_size
from .schematic import inspect_export
from .symbols import bind_pins, symbol_roles

_LOOKUP = """
const v = eda.sys_Environment.getEditorCurrentVersion()
if (!["4.1.128", args.version].includes(v)) return {ok:false,stage:"版本"}
const info = await eda.dmt_Project.getProjectInfo(args.project)
if (info?.uuid !== args.project || info.itemType !== "Project") return {ok:false,stage:"工程查询"}
return {ok:true}
"""
_OPEN = """
for (let i=0;i<24;i++) {
    try {
        const u=await eda.sys_Environment.getUserInfo()
        const ts=await eda.dmt_Team.getAllTeamsInfo()
        if (u?.uuid && ts?.some(t=>t.uuid===u.uuid)) break
    } catch {}
    await new Promise(r=>setTimeout(r,300))
}
const opened=await eda.dmt_Project.openProject(args.project)
if (opened !== true) return {ok:false,stage:"打开"}
if (await eda.dmt_Project.waitForReady(args.project,12000) !== true) return {ok:false,stage:"工程就绪"}
"""
_OPEN_BOARD = """
const target = (await eda.dmt_Board.getAllBoardsInfo()).find(b=>b.uuid===args.board)
if (target?.pcb?.uuid !== args.pcb || target.parentProjectUuid !== args.project)
    return {ok:false,stage:"主板身份"}
const tab=await eda.dmt_EditorControl.openDocument(args.pcb)
if (!tab || !await eda.dmt_EditorControl.waitForDocumentReady(tab,18000))
    return {ok:false,stage:"主板就绪"}
"""
_OPEN += _OPEN_BOARD
_EXPORT = """
const project = await eda.dmt_Project.getCurrentProjectInfo()
if (project?.uuid !== args.project || project.itemType !== "Project")
    return {ok:false,stage:"工程身份"}
const boards = await eda.dmt_Board.getAllBoardsInfo()
const board = boards.find(b=>b.uuid===args.board)
if (board?.parentProjectUuid !== args.project || board.pcb?.uuid !== args.pcb ||
    board.pcb.parentProjectUuid !== args.project || !board.schematic?.page?.length)
    return {ok:false,stage:"主板身份"}
const file = await eda.sys_FileManager.getProjectFileByProjectUuid(args.project,undefined,undefined,"epro2")
if (!file || !file.size || file.size>args.limit) return {ok:false,stage:"归档大小"}
const bytes = new Uint8Array(await file.arrayBuffer())
let encoded = ""
for (let i=0;i<bytes.length;i+=24576)
    encoded+=btoa(String.fromCharCode(...bytes.subarray(i,i+24576)))
return {ok:true, name:project.friendlyName, board, encoded}
"""
_SUPPLEMENT = """
const project = await eda.dmt_Project.getCurrentProjectInfo()
if (project?.uuid !== args.project) return {ok:false,stage:"工程身份"}
const activate = async id=>{
    const tab=await eda.dmt_EditorControl.openDocument(id)
    if (!tab || !await eda.dmt_EditorControl.waitForDocumentReady(tab,8000)) return false
    const doc=await eda.dmt_SelectControl.getCurrentDocumentInfo()
    return doc?.uuid===id && doc.parentProjectUuid===args.project
}
if (!await activate(args.page)) return {ok:false,stage:"原理图就绪"}
const ready=await eda.sch_Document.waitForAllDocsConsistent()
if (ready?.ok !== true) return {ok:false,stage:"原理图一致性"}
const sch=await eda.sch_Netlist.getNetlist("JLCEDA")
const geometry=[]
for (const q of args.pins) {
    const r=await eda.sch_SourcePin.getGeometry({
        projectId:args.project,schematicName:args.schematic,
        pageName:q.pageName,primitiveId:q.primitiveId
    })
    if (r?.ok!==true || !Array.isArray(r.value)) return {ok:false,stage:"引脚几何"}
    geometry.push({...q, result:r})
}
if (!await activate(args.pcb)) return {ok:false,stage:"主板就绪"}
const pcb=await eda.pcb_Net.getNetlist("JLCEDA")
return {ok:!!sch && !!pcb,sch,pcb,geometry}
"""


_PCB_CHECK = """
const doc=await eda.dmt_SelectControl.getCurrentDocumentInfo()
if (doc?.uuid!==args.pcb || doc.parentProjectUuid!==args.project)
    return {ok:false,stage:"检查文档"}
const footprints=[]
for (const uuid of args.footprints) {
    const result=await eda.lib_Footprint.getGeometry(uuid,"project")
    footprints.push({uuid,result:result??null})
}
const drc=await eda.pcb_Drc.checkDetailed({includeGroups:true})
return {ok:!!drc,footprints,drc}
"""


@dataclass(frozen=True)
class Capture:
    archive: bytes
    name: str
    mode: str
    version: str
    session: str
    board: dict[str, object]
    supplement: dict[str, object]
    final_archive: bytes | None = None


def _read(
    client: Client, session: tuple[str, int], path: Path, template: str, args: dict[str, object]
) -> dict[str, object]:
    script = "const args = " + json.dumps(args, ensure_ascii=True) + "\n" + template
    code_size(script)
    path.write_bytes(script.encode())
    sid, render = session
    _owned(client, sid, render)
    result = _object(_value(client, "invoke", "--session", sid, "--code-file", path.as_posix()))
    if result.get("ok") is not True:
        detail = result.get("detail")
        if detail is not None:
            raise ValueError("只读采集失败", result.get("stage"), detail)
        raise ValueError("只读采集失败", result.get("stage"))
    return result


def _archive(data: dict[str, object], limit: int) -> bytes:
    raw = data.get("encoded")
    if not isinstance(raw, str) or not raw or len(raw) > 4 * ((limit + 2) // 3):
        raise ValueError("归档传输无效")
    return base64.b64decode(raw, validate=True)


def capture(
    client: Client,
    root: Path,
    *,
    project: str,
    board: str,
    pcb: str,
    limit: int,
    supplement: bool = True,
    check_pcb: bool = False,
) -> Capture:
    """在首尾两次导出的版本及设计摘要一致时才合并中间的 API 证据。"""
    if not all(re.fullmatch("[0-9a-f]{16,32}", key) for key in (project, board, pcb)):
        raise ValueError("工程或板卡标识无效")
    mode = _mode(client)
    args: dict[str, object] = dict(
        project=project, board=board, pcb=pcb, limit=limit, version=client.version
    )
    with (
        TemporaryDirectory(dir=_scratch(root), prefix="只读 采集-") as tmp,
        _blank_session(client) as session,
    ):
        path = Path(tmp) / "工程.js"
        _read(client, session, path, _LOOKUP, args)
        _read(client, session, path, _OPEN + "\nreturn {ok:true}", args)
        first = _read(client, session, path, _EXPORT, args)
        raw = _archive(first, limit)
        start = inspect_export(raw, max_bytes=limit)
        scope = _object(first["board"])
        name = first.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("工程名称缺失")
        final = None
        live: dict[str, object] = {}
        if supplement:
            sch = _object(scope["schematic"])
            pages = sch.get("page")
            if not isinstance(pages, list) or not pages:
                raise ValueError("图页缺失")
            titles = {p["uuid"]: p["name"] for p in pages}
            if (
                len(set(titles.values())) != len(pages)
                or len(titles) != len(pages)
                or set(titles)
                != {o.page for o in start.owners if o.board == board and o.schematic == sch["uuid"]}
            ):
                raise ValueError("原理图作用域不一致")
            roles = symbol_roles(start)
            queries = [
                dict(page=b.page, pageName=titles[b.page], primitiveId=b.instance.source.local_id)
                for b in bind_pins(start)
                if b.page in titles and roles.get(b.instance.symbol or "") == "PART"
            ]
            live = _read(
                client,
                session,
                path,
                _SUPPLEMENT,
                dict(args, schematic=sch["name"], page=pages[0]["uuid"], pins=queries),
            )
            if check_pcb:
                live["pcb_check"] = _read(
                    client,
                    session,
                    path,
                    _PCB_CHECK,
                    dict(
                        args, footprints=[d.uuid for d in start.documents if d.kind == "FOOTPRINT"]
                    ),
                )
            last = _read(client, session, path, _EXPORT, args)
            final = _archive(last, limit)
            end = inspect_export(final, max_bytes=limit)
            if (
                last["board"] != scope
                or last["name"] != name
                or start.design_digest != end.design_digest
                or {d.uuid: d.version for d in start.documents}
                != {d.uuid: d.version for d in end.documents}
            ):
                raise ValueError("采集期间工程基线漂移")
        return Capture(raw, name, mode, client.version, session[0], scope, live, final)
