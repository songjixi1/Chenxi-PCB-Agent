"""为工作台原生追加只读导出当前宿主，既有用户窗口不接管、不保存。"""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from eda_agent.eda_adapter import capture, client, online_project
from eda_agent.safe_executor.historical_source import MAX_ARCHIVE_BYTES

Row = dict[str, Any]


def _live_export(c: client.Client, session: tuple[str, int], home: Path, project: Row) -> bytes:
    sid, render = session

    def check() -> None:
        row = client._sessions(c, fresh=True).get(sid, {})
        if (
            row.get("status") != "alive"
            or row.get("origin") != "cli"
            or row.get("renderId") != render
            or not row.get("path")
            or Path(str(row["path"])).resolve(strict=True) != Path(project["source"])
        ):
            raise ValueError("只读导出时工程会话或来源已变化")

    check()
    args = {"board": project["board_id"], "pcb": project["pcb_id"], "limit": MAX_ARCHIVE_BYTES}
    script = (
        "const args="
        + json.dumps(args, ensure_ascii=True)
        + "\n"
        + """
    for (let i=0; i<60; i++) {
        args.project=(await eda.dmt_Project.getCurrentProjectInfo())?.uuid;
        if (args.project) break;
        await new Promise(resolve=>setTimeout(resolve,250));
    }
    if (!args.project) return {ok:false,stage:"工程未就绪"};
    if (!await eda.dmt_Project.waitForReady(args.project,12000)) return {ok:false,stage:"等待工程就绪超时"};
    """
        + capture._EXPORT
    )
    with TemporaryDirectory(dir=client._scratch(home), prefix="历史模块读取-") as td:
        entry = Path(td) / "export.js"
        entry.write_text(script, encoding="utf-8")
        item = client._object(
            client._value(c, "invoke", "--session", sid, "--code-file", entry.as_posix())
        )
    check()
    if item.get("ok") is not True:
        raise ValueError(
            "未能核实原生导出，请检查当前工程及图板身份：" + str(item.get("stage", ""))
        )
    return capture._archive(item, MAX_ARCHIVE_BYTES)


def export_source(home: Path, project: Row) -> bytes:
    path = Path(project["source"])
    if path.suffix.lower() != ".eprj3":
        raise ValueError("原生导出需要本地工程")
    c = client.detect()
    matches = [
        r
        for r in client._sessions(c, fresh=True).values()
        if r.get("path") and Path(str(r["path"])).resolve() == path and r.get("status") != "closed"
    ]
    if matches:
        if len(matches) != 1 or matches[0].get("origin") != "cli":
            raise ValueError(
                "来源正由用户窗口或多个会话占用，未接管。请保存后关闭该工程窗口再追加。"
            )
        row = matches[0]
        render = row.get("renderId")
        if type(render) is not int:
            raise ValueError("CLI 会话缺少有效窗口标识")
        return _live_export(c, (str(row["sessionId"]), render), home, project)
    with online_project._own_project(c, path) as session:
        return _live_export(c, session, home, project)
