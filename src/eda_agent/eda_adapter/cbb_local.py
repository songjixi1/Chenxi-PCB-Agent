"""原生 CBB 的独立本地接收通道。只在执行器授权窗口内创建全新路径。"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
import time
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from typing import Any

from . import _live_scope as live
from . import online_project
from .capture import _read
from .client import Client, _blank_session, _mode, _object, _scratch, _sessions
from .client import _value as _transport_value
from .offline import _finite, _unique, code_size
from .write_permit import WritePermit

MODES = ("HALF_OFFLINE", "OFFLINE")
_ENV = """
    const env = eda.sys_Environment;
    const checkMode = async () => {
        check(await env.isClient() === true &&
            (args.mode === "HALF_OFFLINE" ? await env.isHalfOfflineMode() === true :
             args.mode === "OFFLINE" && await env.isOfflineMode() === true),
             "本地模式已改变");
    };
    await checkMode();
"""
_PROBE = (
    live._BASE
    + _ENV
    + """
    // 空白会话不会加载工程。先等客户端文件服务响应，再检查无工程身份。
    const probeRead = async (label, fn) => {
        let timer;
        try {
            return await Promise.race([fn(), new Promise((_,reject)=>{
                timer=setTimeout(()=>reject(Error(label+"未就绪")),8000);
            })]);
        } finally { clearTimeout(timer); }
    };
    const roots = await probeRead("工程目录",()=>eda.sys_FileSystem.getProjectsPaths());
    const entries = await probeRead("文件服务",()=>
        eda.sys_FileSystem.listFilesOfFileSystem(args.parent,false));
    check((await probeRead("空白会话身份",()=>P.getCurrentProjectInfo())) == null,
          "预检必须使用独立空白会话");
    check(Array.isArray(entries) &&
        typeof eda.sys_FileManager?.importProjectByProjectFile === "function" &&
        typeof eda.sys_FileManager?.extractProjectInfo === "function" &&
        (args.batch ?
            typeof eda.pcb_PrimitiveComponent?.modify === "function" &&
            typeof eda.pcb_PrimitiveAttribute?.modify === "function" &&
            typeof eda.pcb_Document?.save === "function" &&
            typeof eda.pcb_Drc?.checkDetailed === "function" :
            typeof eda.sch_SourcePrimitiveComponent?.addCbbCircuitFromFile === "function" &&
            typeof eda.pcb_Document?.importChanges === "function") &&
        typeof eda.sch_SourceDocument?.waitForPersistReady === "function",
        "无法核实本地接收目录或原生放置接口");
    let account=(await env.getUserInfo())?.uuid;
    if(args.mode==="HALF_OFFLINE"){
        for(let i=0;!account && i<24;i++){
            await new Promise(resolve=>setTimeout(resolve,250));
            account=(await env.getUserInfo())?.uuid;
        }
        check(!!account,"半离线账号未就绪");
    }
    return {ok:true, roots, account:account ?? null};
"""
    + live.END
)
_RUNTIME = (
    live._BASE
    + _ENV
    + """
    const account = args.accountUuid;
    const matchesOwner = owner => args.offlinePrincipal ? true : owner === account;
    const verify = async () => {
        await checkMode();
        let actualOwner=(await env.getUserInfo())?.uuid;
        for(let i=0;!actualOwner && !args.offlinePrincipal && i<24;i++){
            await new Promise(resolve=>setTimeout(resolve,250));
            actualOwner=(await env.getUserInfo())?.uuid;
        }
        check(text(account) && matchesOwner(actualOwner), "本地身份变化");
        const roots = await eda.sys_FileSystem.getProjectsPaths();
        check(JSON.stringify(roots) === JSON.stringify(args.roots),"本地根目录配置变化");
    };
    await verify();
"""
)
_IMPORT = (
    _RUNTIME
    + """
    const data = Uint8Array.from(atob(args.archiveBase64),c=>c.charCodeAt(0));
    const file = new File([data],args.friendlyName+".epro2",{type:"application/octet-stream"});
    const info = await eda.sys_FileManager.extractProjectInfo(file);
    check(info?.title===args.friendlyName && info.cbbProject===false,"接收模板身份异常");
    const entries = await eda.sys_FileSystem.listFilesOfFileSystem(args.folder,false);
    check(Array.isArray(entries) && !entries.length && (await P.getCurrentProjectInfo()) == null,
        "本地接收目录或导入会话非空");
    await verify();
    deadline();
    const result = await eda.sys_FileManager.importProjectByProjectFile(file,"JLCEDA Pro",
        {importOption:"ImportDocument"},
        {operation:"Offline Client Local Path",folderPath:args.folder,fileFormat:"eprj3"});
    check(result?.itemType==="Project" && result.uuid===args.projectUuid &&
          result.friendlyName===args.friendlyName && matchesOwner(result.teamUuid) &&
          !result.folderUuid, "独立本地工程回执缺失或身份不符，须只读对账");
    return {ok:true,projectUuid:result.uuid};
"""
    + live.END
)

# 路径已由新建 CLI 会话绑定。不调用云端按 ID 打开，也不允许切换当前工程。
LOCAL_OPEN = (
    _RUNTIME
    + live._EXPORT
    + live.WAIT_LOCAL_DATA
    + """
    const id = args.projectUuid;
    check(await P.waitForReady(id,10000)===true,"本地工程屏障失败");
    check((await P.getCurrentProjectInfo())?.uuid===id,"本地工程启动身份冲突");
    const scope = async () => {
        await verify();
        const p = await P.getCurrentProjectInfo();
        check(p?.uuid===id && p.itemType==="Project","本地宿主标识或类型改变");
        check(!p.folderUuid,"本地宿主带目录归属");
        check(p.friendlyName===args.friendlyName,"本地宿主名称改变");
        check(matchesOwner(p.teamUuid) ||
              (text(args.projectRoot) && args.roots.includes(args.projectRoot) &&
               p.teamUuid===args.projectRoot),"本地宿主团队与账号或登记根目录不符");
        const project = p;
        const boards = await eda.dmt_Board.getAllBoardsInfo();
"""
)
PERSIST = """
    if (args.mode) {
        const flushed = await eda.sch_SourceDocument.waitForPersistReady(
            {projectId:id,timeoutMs:10000});
        const state = await eda.sch_SourceDocument.getPersistState({projectId:id});
        check(flushed?.ok===true && !flushed.timeout && state?.ok===true &&
            state.value?.isFolder===true && state.value.pendingDocs?.length===0 &&
            state.value.pendingManifest===false && !state.value.lastError,
            "本地文档持久化未确认");
        await scope();
    }
"""


def _local_principal() -> str:
    """无 EDA 登录的全离线模式绑定操作系统登录身份，与真人审批无关。"""
    identity = os.getlogin()
    if not identity.strip():
        raise ValueError("无法核实本机登录身份")
    return hashlib.sha256(("offline-login:" + identity).encode()).hexdigest()[:32]


def environment(
    client: Client, root: Path, *, copy: bool = False, batch: bool = False
) -> dict[str, Any]:
    mode = _mode(client)
    if mode not in MODES:
        raise ValueError("独立本地实验要求本地模式")
    parent = root / ".work" / ("copy_projects" if copy else "lab_projects")
    _directory(parent)
    with TemporaryDirectory(dir=_scratch(root)) as td, _blank_session(client) as session:
        result = _read(
            client,
            session,
            Path(td) / "env.js",
            _PROBE,
            {"mode": mode, "parent": str(parent), "batch": batch},
        )
    owner = result.get("account")
    roots = result.get("roots")
    # OFFLINE 无云端登录时使用本机身份；HALF_OFFLINE 账号必须在会话就绪后读到，
    # 不能用本机身份替代真实账号，否则会把原工程所有者校验降级为无条件通过。
    offline = mode == "OFFLINE" and owner in ("", None)
    if offline:
        owner = _local_principal()
    if (
        not isinstance(owner, str)
        or not owner.strip()
        or not isinstance(roots, list)
        or not all(isinstance(r, str) and r.strip() for r in roots)
    ):
        raise ValueError("本地账号或根目录未核实")
    return dict(
        mode=mode,
        account_uuid=owner,
        version=client.version,
        roots=roots,
        offline_principal=offline,
    )


def _directory(path: Path) -> tuple[int, int]:
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or path.resolve(strict=True) != path
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("本地工程目录身份异常")
    return info.st_dev, info.st_ino


def _destination(root: Path, baseline: dict[str, Any], name: str) -> Path:
    index = Path(baseline["local_project_path"])
    base = (
        root
        / ".work"
        / ("copy_projects" if baseline.get("preexisting_components") else "lab_projects")
    )
    slug = index.parent.parent.name
    if (
        not root.is_absolute()
        or not name
        or name != name.strip()
        or name.endswith(".")
        or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
        or not re.fullmatch("[A-Za-z0-9_-]{1,80}", slug)
        or any(PureWindowsPath(v).is_reserved() for v in (name, slug))
        or str(index) != str(base / slug / name / (name + ".eprj3"))
        or index.resolve() != index
    ):
        raise ValueError("拒绝非专用本地接收路径")
    _directory(root)
    _directory(root / ".work")
    actual = hashlib.sha256(
        json.dumps(_directory(base), separators=(",", ":")).encode()
    ).hexdigest()
    if actual != baseline.get("parent_sha256"):
        raise ValueError("批准的接收父目录已更换")
    return index


def _exclusive(client: Client, slot: Path, own: str = "") -> None:
    for sid, row in _sessions(client).items():
        if sid != own and row.get("path") and row.get("status") != "closed":
            if Path(str(row["path"])).resolve().is_relative_to(slot):
                raise ValueError("本地目标已有会话，禁止接管")


def _ascii_response(template: str) -> str:
    """在编辑器内转义非 ASCII 字符，避免 CLI 分块时切断多字节字符。"""
    return (
        "const reply = await (async () => {\n"
        + template
        + "\n})();\n"
        + r"""
const ascii = JSON.stringify(reply).replace(/[^\x20-\x7e]/g,
    c => "\\u" + c.charCodeAt(0).toString(16).padStart(4,"0"));
const hash = await globalThis.crypto.subtle.digest("SHA-256", new TextEncoder().encode(ascii));
return {ascii, digest:Array.from(new Uint8Array(hash),
    b => b.toString(16).padStart(2,"0")).join("")};
"""
    )


def _value(client: Client, *args: str) -> object:
    """先验证编辑器侧的回包摘要，再按原样解码，禁止猜测或替换属性内容。"""
    envelope = _object(_transport_value(client, *args))
    payload = envelope.get("ascii")
    if (
        not isinstance(payload, str)
        or not payload.isascii()
        or hashlib.sha256(payload.encode("ascii")).hexdigest() != envelope.get("digest")
    ):
        raise ValueError("编辑器回包编码或摘要不一致")
    return json.loads(
        payload, object_pairs_hook=_unique, parse_float=_finite, parse_constant=_finite
    )


@dataclass
class _LocalReceiver:
    client: Client
    index: Path
    project_uuid: str
    scope: dict[str, Any]
    folder_identity: tuple[int, int]
    slot_identity: tuple[int, int]
    files: dict[str, str]
    designated: bool = False

    def check(self, sid: str = "") -> dict[str, str]:
        """允许客户端保存时原子换代索引，禁止目录换代、链接或并发接管。"""
        folder = self.index.parent
        if (
            self.scope["mode"] != _mode(self.client)
            or self.scope["offlinePrincipal"]
            and self.scope["accountUuid"] != _local_principal()
            or _directory(folder.parent) != self.slot_identity
            or _directory(folder) != self.folder_identity
            or (not self.designated and list(folder.parent.iterdir()) != [folder])
        ):
            raise ValueError("本地目录、模式或身份变化")
        _exclusive(self.client, folder if self.designated else folder.parent, sid)
        current = online_project.folder_files(folder)
        if [f for f in current if f.lower().endswith(".eprj3")] != [self.index.name]:
            raise ValueError("本地工程索引不唯一")
        doc = json.loads(self.index.read_text("utf-8-sig"), object_pairs_hook=_unique)
        if (
            doc.get("name") != self.index.stem
            or doc.get("format") != "folder"
            or not self.scope["offlinePrincipal"]
            and doc.get("owner_uuid") != self.scope["accountUuid"]
        ):
            raise ValueError("本地工程索引身份漂移")
        return current

    def invoke(
        self, session: tuple[str, int], path: Path, template: str, args: dict[str, object]
    ) -> dict[str, object]:
        # 默认工程目录的 teamUuid 是客户端登记的根路径，账号仍由环境和清单 owner_uuid 双重核对。
        root = str(self.index.parent.parent)
        # 已登记的独立展示库也会以精确扫描根目录作为团队标识。仍逐次核对清单所有者。
        registered_root = root if root in self.scope["roots"] else None
        payload = {
            **args,
            **self.scope,
            "projectRoot": root if self.designated else registered_root,
        }
        script = (
            "const args=" + json.dumps(payload, allow_nan=False) + ";\n" + _ascii_response(template)
        )
        code_size(script)
        path.write_bytes(script.encode())
        self.check(session[0])
        online_project._assert_owner(self.client, self.index, *session)
        result = _object(
            _value(self.client, "invoke", "--session", session[0], "--code-file", path.as_posix())
        )
        if result.get("ok") is not True:
            raise ValueError("本地接收失败", result.get("stage"))
        return result


def _create_local(
    client: Client, root: Path, permit: WritePermit, name: str, raw: bytes, *, batch: bool = False
) -> _LocalReceiver:
    b = permit.baseline
    index = _destination(root, b, name)
    slot = index.parent.parent
    if os.path.lexists(slot):
        raise ValueError("接收目录已存在，禁止接管")
    _exclusive(client, slot)
    runtime = environment(client, root, copy=bool(b.get("preexisting_components")), batch=batch)
    if any(runtime[k] != b.get(k) for k in runtime):
        raise ValueError("运行身份或配置与审批基线不符")
    project = hashlib.sha256(str(index.parent).encode()).hexdigest()
    scope = dict(
        mode=b["mode"],
        roots=b["roots"],
        accountUuid=b["account_uuid"],
        offlinePrincipal=b["offline_principal"],
        projectUuid=project,
        friendlyName=name,
    )
    args = dict(
        scope,
        folder=str(slot),
        expiresMs=permit.expires_ms,
        archiveBase64=base64.b64encode(raw).decode(),
    )
    code_size("const args = " + json.dumps(args) + "\n" + _IMPORT)
    with TemporaryDirectory(dir=_scratch(root)) as td, _blank_session(client) as session:
        _destination(root, b, name)
        if time.time_ns() // 1_000_000 >= permit.expires_ms:
            raise ValueError("接收审批已过期")
        slot.mkdir()
        slot_id = _directory(slot)
        _exclusive(client, slot)
        result = _read(client, session, Path(td) / "import.js", _IMPORT, args)
        if result.get("projectUuid") != project:
            raise ValueError("本地导入未返回预期标识，禁止按路径猜测")
        permit.register(project)
    receiver = _LocalReceiver(client, index, project, scope, _directory(index.parent), slot_id, {})
    receiver.files = receiver.check()
    return receiver
