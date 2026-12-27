"""原生空白工程导入与独立会话复查。"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from . import _live_scope as live
from . import cbb_local as local
from . import online_project as projects
from .capture import _read
from .client import Client, _blank_session, _scratch
from .write_permit import WritePermit, require_write

_IMPORT_INTO_ROOT = (
    local._RUNTIME
    + """
    const data = Uint8Array.from(atob(args.archiveBase64),c=>c.charCodeAt(0));
    const file = new File([data],args.friendlyName+".epro2",{type:"application/octet-stream"});
    const info = await eda.sys_FileManager.extractProjectInfo(file);
    check(info?.title===args.friendlyName && info.cbbProject===false,"空白库模板身份异常");
    check(args.roots.includes(args.folder),"目标根目录未在客户端登记");
    const entries = await eda.sys_FileSystem.listFilesOfFileSystem(args.folder,false);
    const exists = Array.isArray(entries) && entries.some(e => {
        const label = typeof e === "string" ? e : (e?.name ?? e?.fileName ?? "");
        return label.toLowerCase() === args.friendlyName.toLowerCase();
    });
    check(Array.isArray(entries) && !exists && (await P.getCurrentProjectInfo()) == null,
        "同名历史模块库目录已存在或导入会话非空");
    await verify();
    deadline();
    const result = await eda.sys_FileManager.importProjectByProjectFile(file,"JLCEDA Pro",
        {importOption:"ImportDocument"},
        {operation:"Offline Client Local Path",folderPath:args.folder,fileFormat:"eprj3"});
    check(result?.itemType==="Project" && result.uuid===args.projectUuid &&
          result.friendlyName===args.friendlyName && matchesOwner(result.teamUuid) &&
          !result.folderUuid, "空白历史模块库回执缺失或身份不符，须只读对账");
    return {ok:true,projectUuid:result.uuid};
"""
    + live.END
)


def import_new(
    client: Client,
    home: Path,
    index: Path,
    raw: bytes,
    *,
    into_registered_root: bool = False,
) -> str:
    permit = require_write(client, "import_new")
    env = permit.baseline
    folder = index.parent.parent
    uid = projects.ids(index)[1]
    args = dict(
        folder=str(folder),
        accountUuid=env["account_uuid"],
        roots=env["roots"],
        mode=env["mode"],
        offlinePrincipal=env["offline_principal"],
        projectUuid=uid,
        friendlyName=index.stem,
        expiresMs=permit.expires_ms,
        archiveBase64=base64.b64encode(raw).decode(),
    )
    if index.parent.name != index.stem or str(index) != env["local_project_path"]:
        raise ValueError("导入目标不符")
    if into_registered_root:
        if not folder.is_dir() or index.parent.exists():
            raise ValueError("目标根目录不存在或同名工程目录已存在，拒绝覆盖")
    else:
        if folder.exists():
            if not folder.is_dir() or any(folder.iterdir()):
                raise ValueError("独立接收目录须为空目录，拒绝覆盖已有内容")
        else:
            folder.mkdir(parents=True, exist_ok=False)
    local._directory(folder)
    script = _IMPORT_INTO_ROOT if into_registered_root else local._IMPORT
    with TemporaryDirectory(dir=_scratch(home)) as td, _blank_session(client) as session:
        result = _read(client, session, Path(td) / "import.js", script, args)
    if result.get("projectUuid") != uid:
        raise ValueError("导入身份未知")
    permit.register(uid)
    return uid


def receiver(
    client: Client, index: Path, env: dict[str, Any], *, sid: str = ""
) -> local._LocalReceiver:
    uid = projects.ids(index)[1]
    scope = dict(
        accountUuid=env["account_uuid"],
        roots=env["roots"],
        mode=env["mode"],
        offlinePrincipal=env["offline_principal"],
        projectUuid=uid,
        friendlyName=index.stem,
    )
    item = local._LocalReceiver(
        client,
        index,
        uid,
        scope,
        local._directory(index.parent),
        local._directory(index.parent.parent),
        {},
        designated=True,
    )
    item.files = item.check(sid)
    return item


def check_library(
    client: Client, home: Path, index: Path, env: dict[str, Any], *, first_open: bool = False
) -> dict[str, Any]:
    item = receiver(client, index, env)
    profile = json.loads(index.read_text("utf-8-sig"))["profile"]
    with (
        TemporaryDirectory(dir=_scratch(home)) as td,
        projects._own_project(client, index) as session,
    ):
        result: dict[str, Any] = item.invoke(
            session,
            Path(td) / "library.js",
            local.LOCAL_OPEN
            + """
            check(boards.length>0,"库中缺少图页");
            return boards.map(b=>({board:b.uuid,pages:b.schematic.page.map(p=>p.uuid),pcb:b.pcb.uuid}));
        };
        const documents=await scope();
        """
            + local.PERSIST
            + """
        return {ok:true,projectUuid:id,documents};
        """
            + live.END,
            {},
        )
    changed = item.check()
    if first_open:
        if {k: v for k, v in changed.items() if k != index.name} != {
            k: v for k, v in item.files.items() if k != index.name
        }:
            raise ValueError("首开时工程图板发生变化")
        if get_profile := json.loads(index.read_text("utf-8-sig"))["profile"]:
            if any(
                get_profile[key].keys() != profile[key].keys()
                for key in ("boards", "sheets", "pcbs")
            ):
                raise ValueError("首开文档身份发生变化")
    if {b["board"] for b in result["documents"]} != set(profile["boards"]) or (
        not first_open and changed != item.files
    ):
        raise ValueError("模块库重开身份或磁盘变化")
    return result


def add_example(
    client: Client, home: Path, index: Path, env: dict[str, Any], raw: bytes, name: str
) -> dict[str, Any]:
    """在本次登记的空白演练库加入一个原生电路，不同步宿主 PCB。"""
    return _place_module(client, home, index, env, raw, name, require_write(client, "add_example"))


def append_module(
    client: Client, home: Path, index: Path, env: dict[str, Any], raw: bytes, name: str
) -> dict[str, Any]:
    ticket = require_write(client, "append_module")
    if ticket.baseline["source"] != str(index) or ticket.baseline["name"] != name:
        raise ValueError("新增目标与登记不符")
    return _place_module(client, home, index, env, raw, name, ticket)


def _place_module(
    client: Client,
    home: Path,
    index: Path,
    env: dict[str, Any],
    raw: bytes,
    name: str,
    ticket: WritePermit,
) -> dict[str, Any]:
    from . import cbb_live

    scope = ticket.baseline.get("scope")
    item = receiver(client, index, env)
    if item.files != ticket.baseline["disk"]:
        raise ValueError("空库基线变化")
    profile = json.loads(index.read_text("utf-8-sig"))["profile"]
    if scope is None:
        (board,) = profile["boards"]
        (page,) = profile["sheets"].values()
    else:
        board = scope["boardUuid"]
        page = profile["sheets"][scope["pageUuid"]]
    args = dict(
        boardUuid=board,
        pageUuids=[page["uuid"]],
        pageUuid=page["uuid"],
        pageName=page["title"],
        definitionCount=0,
        placementIndex=0,
        expectedUids=[],
        x10mil=100,
        y10mil=100,
        archiveBase64=base64.b64encode(raw).decode(),
        fileName=name + ".epro2",
        cbbName=name,
        expiresMs=ticket.expires_ms,
    )
    if scope is not None:
        args.update(scope)
    with TemporaryDirectory(dir=_scratch(home)) as td, projects._own_project(client, index) as sess:
        placed: dict[str, Any] = item.invoke(
            sess,
            Path(td) / "place.js",
            local.LOCAL_OPEN + cbb_live._PLACE_SINGLE_CBB_JS.removeprefix(cbb_live._ONLINE),
            args,
        )
        if not placed["ids"] or placed["landingLibraryUuid"] not in ("project", item.project_uuid):
            raise ValueError("未核实工程库落点")
        if scope is not None:
            if not placed.get("definition") or placed["definition"]["boardName"] != name:
                raise ValueError("新定义板未核实")
            args["definitionScopes"] = [*scope["definitionScopes"], placed["definition"]]
        args.update(expectedUids=placed["ids"], definitionCount=args["definitionCount"] + 1)
        args.pop("archiveBase64")
        item.invoke(
            sess,
            Path(td) / "save-page.js",
            local.LOCAL_OPEN + cbb_live._SAVE_SCH_JS.removeprefix(cbb_live._ONLINE),
            args,
        )
    return placed


def fabrication(
    client: Client,
    home: Path,
    index: Path,
    env: dict[str, Any],
    out: Path,
    *,
    session: tuple[str, int] | None = None,
) -> dict[str, Any]:
    """读取本机输出的实际丝印、开窗及禁布区证据，不发起制造订单。"""
    from .batch_local import _SCOPE
    from .capture import _archive

    active_sid = session[0] if session else ""
    item = receiver(client, index, env, sid=active_sid)

    def collect(active_session: tuple[str, int], folder: Path) -> dict[str, Any]:
        return item.invoke(
            active_session,
            folder / "layers.js",
            _SCOPE
            + """
            await activate(target.pcbDocUuid,3);
            const regions=await eda.pcb_PrimitiveRegion.getAll();
            const rules=await eda.pcb_Drc.getRegionRules();
            const gerber=async (objects)=>{
                const file=await eda.pcb_ManufactureData.getGerberFile("layers",false,"mm",
                    undefined,undefined,undefined,objects);
                check(file && file.size>0 && file.size<8*1024*1024,"原生图层缺失或过大");
                let encoded="";
                const bytes=new Uint8Array(await file.arrayBuffer());
                for(let i=0;i<bytes.length;i+=24576)
                    encoded+=btoa(String.fromCharCode(...bytes.subarray(i,i+24576)));
                return encoded;
            };
            const all=await gerber(undefined);
            const letters=await gerber(["Text","ComponentProperty","BoardOutline"]);
            await active(target.pcbDocUuid,3);
            return {ok:true,projectUuid:id,pcb:target.pcbDocUuid,regions:regions.length,rules,all,letters};
        """
            + live.END,
            {},
        )

    with TemporaryDirectory(dir=_scratch(home)) as td:
        if session is None:
            with projects._own_project(client, index) as own:
                res = collect(own, Path(td))
        else:
            res = collect(session, Path(td))
    if item.check(active_sid) != item.files:
        raise ValueError("导出期间工程变化")
    for name in ("all", "letters"):
        (out / (name + ".zip")).write_bytes(_archive(dict(encoded=res.pop(name)), 8 << 20))
    return res
