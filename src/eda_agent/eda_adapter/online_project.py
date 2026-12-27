"""按半离线目录、工程 ID 和所有者读取个人工程的临时副本。"""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from . import capture as cap
from .client import (
    Client,
    _blank_session,
    _mode,
    _object,
    _remember_session,
    _scratch,
    _session_id,
    _sessions,
    _value,
    detect,
    invalidate_sessions,
)
from .offline import code_size
from .schematic import inspect_export
from .symbols import bind_pins, symbol_roles

Row = dict[str, Any]


def _fresh_sessions(client: Client) -> dict[str, dict[str, object]]:
    """本模块的会话列表来源可被测试或上层替换；不要绕过它直接调用客户端私有缓存。"""
    invalidate_sessions()
    return _sessions(client)


_INDEX = """
const env=eda.sys_Environment,P=eda.dmt_Project;
const owner=(await env.getUserInfo())?.uuid;
if(!owner || !await env.isHalfOfflineMode() || (await P.getCurrentProjectInfo())!=null)
 return {ok:false,stage:"无法核实当前本机账号"};
const roots=await eda.sys_FileSystem.getProjectsPaths();
const projects=[];
for(const root of roots) {
 const ids=await P.getAllProjectsUuid(root);
 if(!Array.isArray(ids)||ids.length!==new Set(ids).size)return {ok:false,stage:"工程清单重复或无效"};
 for(const id of ids) {
  const info=await P.getProjectInfo(id);
  if(info?.itemType==="Project" && info.uuid===id && info.teamUuid===owner && info.friendlyName)
    projects.push({id,root,name:info.friendlyName,owner});
 }
}
return {ok:owner===(await env.getUserInfo())?.uuid,projects};
"""
_READY = """
const P=eda.dmt_Project;
let p;
for(let i=0;i<48;i++){p=await P.getCurrentProjectInfo();if(p?.uuid)break;await new Promise(r=>setTimeout(r,250))}
if(!await eda.sys_Environment.isHalfOfflineMode() || !args.ids.includes(p?.uuid)||p.friendlyName!==args.name||p.itemType!=="Project"||
 (await eda.sys_Environment.getUserInfo())?.uuid!==args.owner)return {ok:false,stage:"临时副本身份或账号不符"};
if(await P.waitForReady(p.uuid,12000)!==true)return {ok:false,stage:"临时工程未就绪"};
for(let i=0;i<24;i++){
 const boards=await eda.dmt_Board.getAllBoardsInfo();
 if(boards?.length>1)return {ok:false,stage:"当前执行器要求单主板，请先选择单板工程"};
 if(boards?.length===1&&boards[0].pcb?.uuid&&boards[0].schematic?.page?.length)
   return {ok:true,project:p.uuid,board:boards[0].uuid,pcb:boards[0].pcb.uuid};
 await new Promise(r=>setTimeout(r,250))
}
return {ok:false,stage:"缺少关联的 PCB 或原理图"};
"""


def ids(index: Path) -> list[str]:
    return [sha256(str(p).encode()).hexdigest() for p in (index, index.parent)]


def checked_index(ref: Row) -> Path:
    root = Path(ref["root"])
    path = Path(ref["path"])
    if (
        not root.is_absolute()
        or not path.is_absolute()
        or path.suffix.lower() != ".eprj3"
        or path.resolve(strict=True) != path
        or not path.parent.is_relative_to(root)
        or path.parent == root
        or ref["id"] not in ids(path)
    ):
        raise ValueError("工程路径或登记身份不符")
    doc = json.loads(path.read_text("utf-8-sig"))
    if not ref["owner"] or doc.get("owner_uuid") != ref["owner"] or doc.get("name") != ref["name"]:
        raise ValueError("工程所有者或名称已改变")
    return path


def local_client() -> Client:
    client = detect()
    if _mode(client) != "HALF_OFFLINE":
        raise ValueError("只能使用已核实的半离线客户端")
    return client


@contextmanager
def _own_project(client: Client, index: Path) -> Iterator[tuple[str, int]]:
    existing = _fresh_sessions(client)

    def matches(row: dict[str, object]) -> bool:
        return bool(row.get("path")) and Path(str(row["path"])).resolve() == index

    if any(matches(r) and r.get("status") != "closed" for r in existing.values()):
        raise ValueError("目标已有会话，禁止接管")
    opened = _object(_value(client, "open", "--path", str(index), "--headless", "true"))
    sid = _session_id(opened)
    render = opened.get("renderId")
    if (
        sid in existing
        or type(render) is not int
        or any(row.get("renderId") == render for row in existing.values())
        or not matches(opened)
        or opened.get("origin", "cli") != "cli"
        or opened.get("headless") is not True
        or ("status" in opened and opened.get("status") != "alive")
    ):
        raise ValueError("未确认本次打开的新会话")
    _remember_session(
        client,
        sid,
        {**opened, "sessionId": sid, "origin": "cli", "status": "alive"},
    )
    _assert_owner(client, index, sid, render, fresh=True)
    try:
        yield sid, render
    finally:
        _assert_owner(client, index, sid, render, fresh=True)
        closed = _value(client, "session", "close", "--session", sid, "--destroy")
        if not (isinstance(closed, dict) and closed.get("status") == "closed"):
            if _fresh_sessions(client).get(sid, {"status": "closed"}).get("status") != "closed":
                raise ValueError("独立会话关闭未确认")
        _remember_session(client, sid, {"status": "closed"}, remove=True)


def _assert_owner(
    client: Client, index: Path, sid: str, render: int, *, fresh: bool = False
) -> None:
    row = (_fresh_sessions(client) if fresh else _sessions(client)).get(sid, {})
    if (
        row.get("origin") != "cli"
        or type(row.get("renderId")) is not int
        or row.get("renderId") != render
        or row.get("headless") is not True
        or row.get("status") != "alive"
        or Path(str(row.get("path"))).resolve() != index
    ):
        raise ValueError("独立本地会话身份不匹配")


def folder_files(folder: Path) -> dict[str, str]:
    if folder.resolve(strict=True) != folder or not folder.is_dir():
        raise ValueError("副本目录身份不符")
    files = {}
    for p in folder.rglob("*"):
        if p.is_symlink() or p.resolve() != p or not p.resolve().is_relative_to(folder):
            raise ValueError("副本存在路径重定向")
        if p.is_file():
            if p.stat().st_nlink != 1:
                raise ValueError("副本文件存在硬链接")
            files[str(p.relative_to(folder))] = sha256(p.read_bytes()).hexdigest()
    return files


def catalog(root: Path) -> list[Row]:
    """只查当前账号的工程目录，不打开工程或遍历归档。"""
    client = local_client()
    with TemporaryDirectory(dir=_scratch(root)) as tmp, _blank_session(client) as session:
        rows: Any = cap._read(client, session, Path(tmp) / "catalog.js", _INDEX, {})["projects"]
    if not isinstance(rows, list) or len({p["id"] for p in rows}) != len(rows):
        raise ValueError("工程清单重复或无效")
    return rows


def locate(ref: Row) -> Row:
    """仅在所选工程的已登记根目录匹配索引，不按显示名猜测。"""
    base = Path(ref["root"])
    if not base.is_absolute() or base.resolve(strict=True) != base or base == base.parent:
        raise ValueError("工程根目录不可信")
    matches = [path for path in base.rglob("*.eprj3") if ref["id"] in ids(path)]
    if len(matches) != 1:
        raise ValueError("缺少唯一的工程索引")
    result = dict(ref, path=str(matches[0]))
    checked_index(result)
    return result


def fingerprint(ref: Row) -> dict[str, str]:
    return folder_files(checked_index(ref).parent)


def capture_folder(root: Path, ref: Row, files: dict[str, str]) -> cap.Capture:
    index = checked_index(ref)
    if fingerprint(ref) != files:
        raise ValueError("源工程清单发生变化")
    client = local_client()
    with TemporaryDirectory(dir=_scratch(root), prefix="只读采集-") as tmp:
        folder = Path(tmp) / index.parent.name
        # 仅复制已核实清单内的文件，任何未授权的路径变化都会中止。
        for name in files:
            src = index.parent / name
            if src.resolve(strict=True) != src or not src.is_relative_to(index.parent):
                raise ValueError("源路径发生变化")
            target = folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, target)
        if folder_files(folder) != files:
            raise ValueError("复制期间工程发生变化")
        local = folder / index.name
        with _own_project(client, local) as (sid, render):

            def read(template: str, **args: Any) -> Row:
                args["owner"] = ref["owner"]
                code = "const args=" + json.dumps(args, ensure_ascii=True) + ";\n"
                code += (
                    """if(!await eda.sys_Environment.isHalfOfflineMode() ||
                    (await eda.sys_Environment.getUserInfo())?.uuid!==args.owner)
                    return {ok:false,stage:"账号或模式发生变化"};
                """
                    + template
                )
                code_size(code)
                path = Path(tmp) / "read.js"
                path.write_text(code, encoding="utf8")
                _assert_owner(client, local, sid, render)
                result = _object(
                    _value(client, "invoke", "--session", sid, "--code-file", str(path))
                )
                if result.get("ok") is not True:
                    raise ValueError(str(result.get("stage") or "工程读取失败"))
                return result

            ready = read(_READY, ids=ids(local), owner=ref["owner"], name=ref["name"])
            scope = {key: ready[key] for key in ("project", "board", "pcb")}
            scope["limit"] = 64 << 20
            first = read(cap._EXPORT, **scope)
            raw = cap._archive(first, 64 << 20)
            snap = inspect_export(raw, max_bytes=64 << 20)
            sch = first["board"]["schematic"]
            titles = {p["uuid"]: p["name"] for p in sch["page"]}
            roles = symbol_roles(snap)
            pins = [
                dict(page=b.page, pageName=titles[b.page], primitiveId=b.instance.source.local_id)
                for b in bind_pins(snap)
                if b.page in titles and roles.get(b.instance.symbol or "") == "PART"
            ]
            if (
                len(set(titles.values())) != len(sch["page"])
                or len(titles) != len(sch["page"])
                or set(titles)
                != {
                    o.page
                    for o in snap.owners
                    if o.board == scope["board"] and o.schematic == sch["uuid"]
                }
            ):
                raise ValueError("原理图作用域不一致")
            info = read(
                cap._SUPPLEMENT,
                **scope,
                schematic=sch["name"],
                page=sch["page"][0]["uuid"],
                pins=pins,
            )
            info["pcb_check"] = read(
                cap._PCB_CHECK,
                **scope,
                footprints=[d.uuid for d in snap.documents if d.kind == "FOOTPRINT"],
            )
            final = read(cap._EXPORT, **scope)
            end = cap._archive(final, 64 << 20)
            if (
                first["name"] != ref["name"]
                or final["name"] != ref["name"]
                or final["board"] != first["board"]
                or inspect_export(end, max_bytes=64 << 20).design_digest != snap.design_digest
            ):
                raise ValueError("采集期间工程变化")
        if fingerprint(ref) != files:
            raise ValueError("原工程保存版本发生变化，请刷新")
        return cap.Capture(
            raw, ref["name"], "HALF_OFFLINE", client.version, sid, first["board"], info, end
        )
