"""仅用于已登记校准副本的固定画布读回、单轴平移和保存。"""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .capture import _EXPORT, _LOOKUP, _OPEN, _archive, _read
from .client import Client, _blank_session, _mode, _object, _owned, _scratch, _value
from .offline import code_size

_CHECK = """
const scope=async()=>{
 const user=await eda.sys_Environment.getUserInfo()
 const p=await eda.dmt_Project.getCurrentProjectInfo()
 const d=await eda.dmt_SelectControl.getCurrentDocumentInfo()
 const boards=await eda.dmt_Board.getAllBoardsInfo()
 return user?.uuid===args.account && p?.uuid===args.project && p.teamUuid===args.account &&
 p.friendlyName===args.name && p.itemType==="Project" && p.uuid!==args.source &&
 d?.parentProjectUuid===p.uuid && d.uuid===args.pcb && d.documentType===3 &&
 boards.length===1 && boards[0].uuid===args.board && boards[0].pcb?.uuid===d.uuid &&
 boards[0].pcb.itemType==="PCB" && boards[0].pcb.parentProjectUuid===p.uuid
}
if(!await scope())return {ok:false,stage:"副本身份"}
const poses=async()=> (await eda.pcb_PrimitiveComponent.getAll()).map(x=>[
 x.getState_UniqueId(),x.getState_PrimitiveId(),x.getState_Designator(),
 x.getState_X(),x.getState_Y(),x.getState_Layer(),x.getState_Rotation(),x.getState_PrimitiveLock()
]).sort((a,b)=>a[0]<b[0]?-1:1)
const live=await poses()
"""
_WRITE = """
if(JSON.stringify(live)!==JSON.stringify(args.poses)||live.length!==2||!await scope()||
 Date.now()>=args.expires)return {ok:false,stage:"临写前状态变化或审批过期"}
"""
_MOVE = """
if(live[0][3]!==args.from_x||live[0][4]!==500||live[0][5]!==1||live[0][6]!==0||
 live[0][7]!==false||live[0][1]!==args.primitive)return {ok:false,stage:"单件白名单不符"}
const result=await eda.pcb_PrimitiveComponent.modify(args.primitive,{x:args.to_x})
return {ok:result?.getState_PrimitiveId()===args.primitive && result.getState_X()===args.to_x}
"""
_SAVE = """
if(live[0][3]!==args.to_x || live[0][1]!==args.primitive)return {ok:false}
return {ok:(await eda.pcb_Document.save())===true}
"""


@dataclass(frozen=True)
class _Canvas:
    client: Client
    session: tuple[str, int]
    path: Path
    args: dict[str, Any]

    def observe(self) -> tuple[bytes, object]:
        export = _read(self.client, self.session, self.path, _EXPORT, self.args)
        state = _read(
            self.client, self.session, self.path, _CHECK + "return {ok:true,live}", self.args
        )
        return _archive(export, 64 << 20), state["live"]

    def _send(self, *, save: bool, poses: object, expires: int) -> None:
        code = (
            "const args="
            + json.dumps(dict(self.args, poses=poses, expires=expires), allow_nan=False)
            + "\n"
            + _CHECK
            + _WRITE
            + (_SAVE if save else _MOVE)
        )
        code_size(code)
        self.path.write_bytes(code.encode())
        sid, render = self.session
        _owned(self.client, sid, render)
        reply = _object(
            _value(self.client, "invoke", "--session", sid, "--code-file", self.path.as_posix())
        )
        if reply.get("ok") is not True:
            raise ValueError("画布操作未确认，须只读对账")


@contextmanager
def _copy_canvas(
    client: Client,
    root: Path,
    *,
    project: str,
    source: str,
    name: str,
    account: str,
    board: str,
    pcb: str,
    primitive: str,
    from_x: int = 400,
    to_x: int = 800,
) -> Iterator[_Canvas]:
    if (
        project == source
        or not name.startswith("首移校准归档副本-")
        or _mode(client) != "ONLINE"
        or (from_x, to_x) not in ((400, 800), (800, 400))
    ):
        raise ValueError("仅限独立在线校准副本与白名单单轴位移")
    args = dict(
        project=project,
        source=source,
        name=name,
        account=account,
        board=board,
        pcb=pcb,
        primitive=primitive,
        from_x=from_x,
        to_x=to_x,
        limit=64 << 20,
        version=client.version,
    )
    with TemporaryDirectory(dir=_scratch(root)) as tmp, _blank_session(client) as session:
        path = Path(tmp) / "校准读回.js"
        _read(client, session, path, _LOOKUP, args)
        _read(client, session, path, _OPEN + "\nreturn {ok:true}", args)
        yield _Canvas(client, session, path, args)
