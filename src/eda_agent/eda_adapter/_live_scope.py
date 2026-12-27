"""三个旧执行入口共用的固定模板，工程导入和只读绑定严格分开。"""

import json
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .capture import _archive
from .client import (
    Client,
    _mode,
    _object,
    _scratch,
    _session_id,
    _sessions,
    _value,
    detect,
    invalidate_sessions,
)
from .offline import _read_netlist, code_size
from .online_project import _own_project, ids

_BASE = """
try {
    const check = (value, label) => { if (!value) throw Error(label); };
    const text = v => typeof v === "string" && !!v && v.trim() === v;
    const deadline = () => check(Number.isSafeInteger(args.expiresMs) &&
        Date.now() < args.expiresMs, "审批已过期或缺失");
    const sha256 = async bytes => Array.from(
        new Uint8Array(await globalThis.crypto.subtle.digest("SHA-256", bytes)),
        v => v.toString(16).padStart(2,"0")).join("");
    const P = eda.dmt_Project;
"""
_ACCOUNT = """
    const user = await eda.sys_Environment.getUserInfo();
    const teams = await eda.dmt_Team.getAllTeamsInfo();
    const account = user?.uuid;
    check(text(account) && Array.isArray(teams) &&
        teams.filter(t => t?.uuid === account && t.itemType === "Team").length === 1 &&
        (!("accountUuid" in args) || account === args.accountUuid), "个人空间未核实");
"""
_EXPORT = """
    const exportFile = async id => {
        const file = await eda.sys_FileManager.getProjectFileByProjectUuid(
            id, undefined, undefined, "epro2");
        check(file?.size > 0 && file.size <= (64 << 20), "工程归档缺失或过大");
        return file;
    };
    const archive = async () => {
        const data = new Uint8Array(await (await exportFile(args.projectUuid)).arrayBuffer());
        let encoded = "";
        for (let i = 0; i < data.length; i += 24576)
            encoded += btoa(String.fromCharCode(...data.subarray(i, i + 24576)));
        return encoded;
    };
"""
_COMMON = _BASE + _ACCOUNT + _EXPORT
END = """
} catch (e) {
    return {ok:false,stage:String(e)};
}
"""

# 导入没有可靠回执时，绝不比较前后差集猜测归属，也不自动换名再试。
_CATALOG = (
    _COMMON
    + """
    const ids = await P.getAllProjectsUuid(account);
    const canonical = id => id.toLowerCase().replaceAll("-", "");
    check(Array.isArray(ids) && ids.length && ids.every(text), "工程清单未就绪");
    const known = new Set(ids.map(canonical));
    check(known.size === ids.length && text(args.friendlyName) && text(args.slug),
          "工程清单或目标名称不明确");
    for (const id of ids) {
        const item = await P.getProjectInfo(id);
        check(item?.uuid === id && item.teamUuid === account && item.itemType === "Project" &&
            text(item.friendlyName) && text(item.name) &&
            item.friendlyName !== args.friendlyName && item.name !== args.slug,
            "个人工程清单不明确或名称已占用");
    }
"""
)
_IMPORT = (
    """
    check(file.size > 0 && (await eda.sys_Environment.getUserInfo())?.uuid === account,
        "导入前账号或文件异常");
    deadline();
    const created = await eda.sys_FileManager.importProjectByProjectFile(file, "JLCEDA Pro",
        {importOption:"ImportDocument"}, {operation:"New Project", newProjectOwnerTeamUuid:account,
        newProjectName:args.slug, newProjectFriendlyName:args.friendlyName});
    check(created?.itemType === "Project" && text(created.uuid) &&
        !known.has(canonical(created.uuid)) && created.teamUuid === account &&
        created.friendlyName === args.friendlyName &&
        (created.name === undefined || created.name === args.slug),
        "无可靠独立新工程回执，须只读对账");
    return {ok:true,projectUuid:created.uuid,accountUuid:account};
"""
    + END
)

IMPORT_SOURCE = (
    _CATALOG
    + """
    check(ids.includes(args.sourceProjectUuid), "源工程身份不符");
    const file = await exportFile(args.sourceProjectUuid);
    check(await sha256(await file.arrayBuffer()) === args.sourceArchiveSha256,
          "源归档与审批基线不一致");
"""
    + _IMPORT
)

IMPORT_BLANK = (
    _CATALOG
    + """
    const data = Uint8Array.from(atob(args.blankArchiveBase64), c => c.charCodeAt(0));
    const file = new File([data], "receiver.epro2", {type:"application/octet-stream"});
"""
    + _IMPORT
)

# 所有会话逐次验证父链，只有明确匹配的宿主板可以用作同步目标。
_OPEN = """
    const id = args.projectUuid;
    const current = await P.getCurrentProjectInfo();
    check(text(id) && (current?.uuid === id || await P.openProject(id) === true), "工程打开失败");
    check(await P.waitForReady(id, 15000) === true, "工程就绪屏障失败");
"""
_PROJECT = """
    const scope = async () => {
        const project = await P.getCurrentProjectInfo();
        check(project?.uuid === id && project.itemType === "Project" &&
              project.teamUuid === account && text(project.friendlyName) &&
              (await eda.sys_Environment.getUserInfo())?.uuid === account &&
              (!("slug" in args) || args.slug === project.name) &&
              (!("friendlyName" in args) || args.friendlyName === project.friendlyName),
              "工程或账号身份改变");
        const boards = await eda.dmt_Board.getAllBoardsInfo();
"""
_ONE_BOARD = """
        check(Array.isArray(boards) && boards.length === 1, "宿主板不唯一");
        const b = boards[0], sch = b.schematic, pcb = b.pcb;
"""
_BIND_DOCUMENTS = """
        check(b.itemType === "Board" && b.parentProjectUuid === id &&
              sch?.itemType === "Schematic" && sch.parentProjectUuid === id &&
              (!sch.parentBoardUuid || sch.parentBoardUuid === b.uuid) &&
              pcb?.itemType === "PCB" && pcb.parentProjectUuid === id &&
              (!pcb.parentBoardName || pcb.parentBoardName === b.name) &&
              Array.isArray(sch.page) && sch.page.length, "板卡归属未确认");
        const pages = Object.create(null);
        for (const p of sch.page) {
            check(p?.itemType === "Schematic Page" && p.parentSchematicUuid === sch.uuid &&
                text(p.name) && text(p.uuid) && !(p.name in pages), "图页归属不明或同名");
            pages[p.name] = p.uuid;
        }
        const keys = [id,b.uuid,sch.uuid,pcb.uuid,...Object.values(pages)];
        check(keys.every(text) && new Set(keys).size === keys.length, "文档标识冲突");
        const target = {projectUuid:id,accountUuid:account,friendlyName:project.friendlyName,
            boardUuid:b.uuid,boardName:b.name,schematicUuid:sch.uuid,schematicName:sch.name,
            pcbDocUuid:pcb.uuid};
        for (const [key,v] of Object.entries(target)) {
            check(text(v) && (!(key in args) || args[key] === v), "目标绑定发生变化");
        }
        if ("pageUuidByName" in args) {
            check(Object.keys(args.pageUuidByName).length === sch.page.length &&
                sch.page.every(p => args.pageUuidByName[p.name] === p.uuid), "图页映射改变");
        }
        if ("pageUuids" in args) {
            check(args.pageUuids.length === sch.page.length &&
                sch.page.every(p => args.pageUuids.includes(p.uuid)), "图页范围改变");
        }
        return {...target,pageUuidByName:pages,pageNames:Object.keys(pages)};
    };
    const target = await scope();
"""
_ACTIVATE = """
    const active = async (uuid, kind) => {
        await scope();
        const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
        check(doc?.uuid === uuid && doc.documentType === kind &&
              doc.parentProjectUuid === id, "活动文档身份改变");
    };
    const activate = async (uuid, kind) => {
        const editor = eda.dmt_EditorControl;
        const tab = await editor.openDocument(uuid);
        const label = "文档就绪屏障失败 " + uuid + " 类型 " + kind;
        check(tab, label + " 未返回标签页");
        check(await editor.waitForDocumentReady(tab,20000) === true, label + " 等待加载超时");
        check(await editor.activateDocument(tab) === true, label + " 激活失败");
        await active(uuid,kind);
    };
"""
_DOCUMENTS = (
    _BIND_DOCUMENTS
    + _ACTIVATE
    + """
    const consistent = async page => {
        const state = await eda.sch_Document.waitForAllDocsConsistent({timeoutMs:13000});
        check(state?.ok === true && !state.timeout, "原理图一致性屏障失败");
        await active(page,1);
    };
    const readSchematic = async (name = target.pageNames[0]) => {
        const page = target.pageUuidByName[name];
        await activate(page,1);
        await consistent(page);
        const netlist = await eda.sch_Netlist.getNetlist("JLCEDA");
        await active(page,1);
        check(text(netlist.trim()), "缺少原理图网表");
        return netlist;
    };
"""
)
SCOPE = _COMMON + _OPEN + _PROJECT + _ONE_BOARD + _DOCUMENTS
SAVE_PAGE = """
    const savePage = async page => {
        await activate(page,1);
        await consistent(page);
        deadline();
        check(await eda.sch_Document.save() === true, "原理图保存失败");
        const state = await eda.sch_SourceDocument.waitForPersistReady(
            {projectId:id,timeoutMs:13000});
        check(state?.ok === true && !state.timeout && !state.value?.pendingDocs?.length &&
              !state.value?.pendingManifest, "原理图持久化屏障失败");
        await consistent(page);
    };
"""
SAVE_PCB = """
    const savePcb = async () => {
        await active(target.pcbDocUuid,3);
        deadline();
        check(await eda.pcb_Document.save() === true, "主板保存失败");
        await active(target.pcbDocUuid,3);
    };
"""
SYNC = """
    const sync = async () => {
        await active(target.pcbDocUuid,3);
        deadline();
        check(await eda.pcb_Document.importChanges(target.schematicUuid,true) === true,
              "原理图变更同步失败");
        await savePcb();
    };
"""
BIND = SCOPE + "return {ok:true,...target};" + END


def bind_import(
    result: dict[str, object], register: Callable[[str], None], name: str, slug: str
) -> dict[str, object]:
    """登记导入回执后才允许后续打开、等待和只读核验。"""
    uid = result.get("projectUuid")
    if not isinstance(uid, str) or not uid or uid != uid.strip():
        raise ValueError("导入未返回可靠的新工程标识")
    register(uid)
    account = result.get("accountUuid")
    if not isinstance(account, str) or not account.strip():
        raise ValueError("导入未明确返回个人账号")
    return dict(projectUuid=uid, accountUuid=account, friendlyName=name, slug=slug)


def sch_netlist(raw: object) -> dict[str, Any]:
    if not isinstance(raw, str):
        raise ValueError("缺少原理图网表")
    result = _read_netlist(raw.encode("utf-8"))
    if not isinstance(result.get("components"), dict):
        raise ValueError("原理图网表缺少器件映射")
    return result


# 不接受布尔替代值，也不把空对象当成 DRC 通过。
DRC = """
    const drcDetails = await eda.pcb_Drc.checkDetailed({includeGroups:true});
    const items = drcDetails?.violations;
    const total = drcDetails?.totalCount;
    const complete = Array.isArray(items) && Number.isInteger(total) && total === items.length;
    const drcSummary = {
        passed: complete && drcDetails.state === "passed" && total === 0,
        total_items: complete ? total : -1,
        complete,
        source: "checkDetailed"
    };
"""

VIEW = (
    SCOPE
    + """
    for (const page of args.focusPages) {
        check(Object.values(target.pageUuidByName).includes(page), "图页超出查看范围");
        await activate(page,1);
    }
    await activate(args.pcbDocUuid,3);
    await eda.dmt_EditorControl.zoomToAllPrimitives();
    return {ok:true};
"""
    + END
)


# --headless 返回时渲染进程可能还没有注册工程消息通道。
# 必须先等数据层就绪。提前调用 getCurrentProjectInfo 可能一直等到 CLI 总超时。
WAIT_LOCAL_DATA = """
    {
        const projectApi = eda.dmt_Project;
        const end = Date.now() + 15000;
        for (let attempt=0; ; ++attempt) {
            const state = await projectApi.getReadyState();
            if (state === "ready") break;
            if (state === "failed") throw Error("本地工程启动失败");
            if (Date.now() >= end || attempt >= 99) throw Error("本地工程数据就绪超时");
            await new Promise(resolve=>setTimeout(resolve,150));
        }
    }
"""

# 路径已由 CLI 绑定，禁止再按 UUID 切换工程。定义板在本地重开时也可能显示为普通 PCB。
_LOCAL_SCOPE = (
    _BASE
    + WAIT_LOCAL_DATA
    + """
    let id;
    for (let n=0; n<24 && !id; ++n) {
        id = (await P.getCurrentProjectInfo())?.uuid;
        if (!id) await new Promise(resolve=>setTimeout(resolve,250));
    }
    check(args.ids.includes(id) && await P.waitForReady(id,12000) === true,
          "本地工程身份不符或未就绪");
    const scope = async () => {
        const p = await P.getCurrentProjectInfo();
        check(p?.uuid === id && p.itemType === "Project" && !p.folderUuid, "本地工程已切换");
    };
    await scope();
"""
    + _ACTIVATE
)
_LOCAL_VIEW = (
    _LOCAL_SCOPE
    + """
    const boards = (await eda.dmt_Board.getAllBoardsInfo()).filter(b =>
        b?.pcb?.itemType === "PCB" && b.schematic?.itemType === "Schematic" &&
        !b.schematic.cbbSymbol);
    check(boards.length === 1, "宿主板不唯一");
    const b = boards[0], sch = b.schematic, pcb = b.pcb, page = sch.page?.[0];
    check(b.itemType === "Board" && b.parentProjectUuid === id &&
          sch.parentProjectUuid === id && (!sch.parentBoardUuid || sch.parentBoardUuid === b.uuid) &&
          page?.itemType === "Schematic Page" && page.parentSchematicUuid === sch.uuid &&
          pcb.parentProjectUuid === id && (!pcb.parentBoardName || pcb.parentBoardName === b.name) &&
          [b.uuid,sch.uuid,page.uuid,pcb.uuid].every(text), "宿主图板归属不明");
    for (const [uuid,kind] of [[page.uuid,1],[pcb.uuid,3]]) {
        await activate(uuid,kind);
        check(await eda.dmt_EditorControl.zoomToAllPrimitives(), "图板缩放失败");
    }
    return {ok:true};
"""
    + END
)


_LOCAL_OBJ = (
    _LOCAL_SCOPE
    + """
    const boards = (await eda.dmt_Board.getAllBoardsInfo()).filter(b =>
        b?.itemType === "Board" && b.pcb?.uuid === args.pcb);
    check(boards.length === 1 && boards[0].parentProjectUuid === id &&
          boards[0].pcb.itemType === "PCB" && boards[0].pcb.parentProjectUuid === id,
          "本地主板身份不符");
    await activate(args.pcb,3);
    const file = await eda.pcb_ManufactureData.get3DFile("components","obj",["Component Model"],"Parts",false);
    await active(args.pcb,3);
    check(file?.size > 0 && file.size <= args.limit, "OBJ 压缩包缺失或过大");
    const data = new Uint8Array(await file.arrayBuffer());
    let encoded = "";
    for (let i=0; i<data.length; i+=24576)
        encoded += btoa(String.fromCharCode(...data.subarray(i,i+24576)));
    return {ok:true, size:file.size, encoded};
"""
    + END
)


def capture_obj(
    index: Path,
    pcb_uuid: str,
    *,
    client: Client | None = None,
    session: tuple[str, int] | None = None,
) -> bytes:
    """只采集已核实的本地主板，禁用自动补模，脚本和结果仅在内存中传递。"""
    if index.resolve(strict=True) != index or not index.is_file() or not pcb_uuid.strip():
        raise ValueError("本地工程或主板身份异常")
    if client is None:
        client = detect()
    if session is None and _mode(client) not in ("HALF_OFFLINE", "OFFLINE"):
        raise ValueError("仅允许本地模式采集 OBJ")
    limit = 24 << 20
    args = dict(ids=ids(index), pcb=pcb_uuid, limit=limit)
    script = "const args=" + json.dumps(args) + ";\n" + _LOCAL_OBJ
    code_size(script)
    if session is not None:
        result = _object(_value(client, "invoke", "--session", session[0], "--code", script))
    else:
        with _own_project(client, index) as opened:
            result = _object(_value(client, "invoke", "--session", opened[0], "--code", script))
    if result.get("ok") is not True:
        raise ValueError("只读 OBJ 采集失败", result.get("stage"))
    data = _archive(result, limit)
    if result.get("size") != len(data) or len(data) > limit:
        raise ValueError("OBJ 传输长度异常")
    return data


def open_view(
    client: Client, root: Path, args: dict[str, object], *, index: Path | None = None
) -> None:
    """只对刚登记的新建可见 CLI 会话调用查看模板和释放句柄。"""
    if index is not None and _mode(client) not in ("HALF_OFFLINE", "OFFLINE"):
        raise ValueError("请在本地模式预览工程")
    invalidate_sessions()
    existing = _sessions(client)

    def matches(row: dict[str, object]) -> bool:
        return bool(row.get("path")) and Path(str(row["path"])).resolve() == index

    if index is None:
        template = VIEW
        opened = _object(_value(client, "open", "--new"))
    else:
        if any(matches(r) and r.get("status") != "closed" for r in existing.values()):
            raise ValueError("本地工程已有会话，禁止接管")
        if index.resolve(strict=True) != index or not index.is_file():
            raise ValueError("本地工程已重定向")
        args, template = {"ids": ids(index)}, _LOCAL_VIEW
        opened = _object(_value(client, "open", "--path", str(index), "--headless", "false"))
    sid = _session_id(opened)
    render = opened.get("renderId")
    invalidate_sessions()
    if (
        sid in existing
        or type(render) is not int
        or opened.get("origin", "cli") != "cli"
        or index is not None
        and (
            opened.get("headless") is not False
            or not matches(opened)
            or any(r.get("renderId") == render for r in existing.values())
        )
    ):
        raise ValueError("可见会话未独立登记")

    def owned() -> None:
        invalidate_sessions()
        row = _sessions(client).get(sid)
        if (
            not row
            or row.get("origin") != "cli"
            or row.get("headless") is not False
            or row.get("status") != "alive"
            or type(row.get("renderId")) is not int
            or row["renderId"] != render
            or index is not None
            and not matches(row)
        ):
            raise ValueError("可见会话归属改变")

    owned()
    try:
        with TemporaryDirectory(dir=_scratch(root), prefix="view-") as td:
            js = Path(td) / "view.js"
            script = "const args = " + json.dumps(args, allow_nan=False) + "\n" + template
            code_size(script)
            js.write_bytes(script.encode())
            owned()
            res = _object(_value(client, "invoke", "--session", sid, "--code-file", js.as_posix()))
            if res.get("ok") is not True:
                raise ValueError("查看副本失败", res.get("stage"))
    finally:
        owned()
        _value(client, "session", "close", "--session", sid)
        invalidate_sessions()
