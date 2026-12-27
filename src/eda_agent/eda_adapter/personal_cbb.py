"""半离线个人复用模块库的只读探测。不接管已有会话，不以其他库代替个人库。"""

from pathlib import Path
from tempfile import TemporaryDirectory

from . import _live_scope as live
from .capture import _read
from .cbb_local import _ENV
from .client import _blank_session, _scratch
from .online_project import local_client

# 4.1.128 的个人库标识可能为空。若省略库标识，search 会默认检索系统库。
_PROBE = (
    live._BASE
    + _ENV
    + """
    const libs = eda.lib_LibrariesList, cbb = eda.lib_Cbb, cls = eda.lib_Classification;
    const owner = (await env.getUserInfo())?.uuid;
    const scope = async () => {
        await checkMode();
        check(text(owner) && (await env.getUserInfo())?.uuid === owner &&
              (await P.getCurrentProjectInfo()) == null, "账号变化或会话并非空白");
    };
    await scope();
    const editor = await env.getEditorCurrentVersion();
    check(editor === args.version || editor === "4.1.128", "编辑器版本不符");
    let ready = await libs.getLibrariesReadyState();
    for (let i = 0; ready === "notReady" && i < 10; ++i) {
        await new Promise(resolve => setTimeout(resolve, 250));
        ready = await libs.getLibrariesReadyState();
    }
    check(ready === "ready", "库列表未就绪");
    const personal = await libs.getPersonalLibraryUuid();
    const verify = async () => {
        await scope();
        check(await libs.getLibrariesReadyState() === "ready" &&
              await libs.getPersonalLibraryUuid() === personal, "个人库身份或状态变化");
    };
    const others = await libs.getAllLibrariesList();
    check(Array.isArray(others) && others.every(o => text(o?.uuid)), "其他库标识不完整");
    const system = await libs.getSystemLibraryUuid();
    const project = await libs.getProjectLibraryUuid();
    const facts = {
        ok: true, editor, ready, personal: text(personal), other_count: others.length,
        available: {
            classification: typeof cls?.createClassification === "function",
            copy: typeof cbb?.copy === "function", modify: typeof cbb?.modify === "function",
            search: typeof cbb?.search === "function", get: typeof cbb?.get === "function",
            export: typeof eda.sys_FileManager?.getCbbFileByCbbUuid === "function",
            project_cbb: typeof eda.sch_SourcePrimitiveComponent?.addCbbCircuitFromFile === "function"
        },
        categories: null, candidates: null
    };
    await verify();
    if (!facts.personal) return facts;
    const key = s => s.normalize("NFKC").trim().toLowerCase().replaceAll("-", "");
    const reserved = [system, project, "system", "project", "star", ...others.map(o => o.uuid)];
    check(text(system) && key(personal) &&
          !reserved.some(id => text(id) && key(id) === key(personal)), "个人库与其他库身份冲突");
    // 文档中的带 UUID 分类树接口已标记废弃，无法读取时分类保持未知。
    if (typeof cls?.getAllClassificationTree === "function") {
        const tree = await cls.getAllClassificationTree(personal, "1").catch(() => undefined);
        if (Array.isArray(tree) && tree.every(n => text(n?.name) && text(n.uuid)))
            facts.categories = tree.map(n => n.name);
    }
    if (args.name && facts.available.search) {
        await verify();
        const rows = await cbb.search(args.name, personal, undefined, 50, 1);
        check(Array.isArray(rows) && rows.every(row => row?.libraryUuid === personal &&
              text(row.uuid) && text(row.name)) &&
              new Set(rows.map(r => r.uuid)).size === rows.length, "搜索结果库归属或条目标识不明");
        facts.candidates = rows.map(r => r.name);
    }
    await verify();
    return facts;
"""
    + live.END
)


def probe(root: Path, *, name: str) -> dict[str, object]:
    """仅向执行器返回分类名和首屏候选名，不打开模块、工程或写权限测试。"""
    client = local_client()
    with TemporaryDirectory(dir=_scratch(root)) as tmp, _blank_session(client) as session:
        row = _read(
            client,
            session,
            Path(tmp) / "个人库预检.js",
            _PROBE,
            {"mode": "HALF_OFFLINE", "version": client.version, "name": name},
        )
    return dict(row, version=client.version)
