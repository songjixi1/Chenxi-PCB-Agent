"""在本机核对工作台身份，跨会话读取或更新同一份草稿。"""

from __future__ import annotations

import argparse
import json
import secrets
import sqlite3
import sys
from contextlib import closing, nullcontext
from hashlib import sha256
from pathlib import Path
from typing import Any

from eda_agent import __version__

from .store import dump, edit, latest, resolve, resume

Row = dict[str, Any]
_FIELDS = ("home", "source", "scope", "board_id", "pcb_id", "copied_revision")
_DRAFT_KEYS = {
    "scope",
    "base_revision",
    "actor",
    "changes",
    "updates",
    "selection",
    "note",
    "zone",
    "evidence",
    "text",
    "propose",
    "route_feedback",
}


def _ticket(home: Path, project: Row, revision: int) -> Row:
    data = dict(home=str(home), **{k: project[k] for k in _FIELDS[1:-1]}, copied_revision=revision)
    if not all(isinstance(data[k], str) and data[k] for k in _FIELDS[:-1]):
        raise ValueError("工程或主板标识不完整，未生成接续指令")
    # 防止混用两个窗口的参数或沿用另一份基线。校验值不授予工程写入权限。
    stamp = sha256(dump([data, project["baseline"]]).encode()).hexdigest()
    return dict(data, stamp=stamp)


def _quote(value: str) -> str:
    # PowerShell 也把弯引号视为引号。路径只作为单个字面参数。
    if any(c in value for c in "\r\n\x00\u2018\u2019\u201a\u201b"):
        raise ValueError("路径含无法安全复制的字符，请使用工程路径和作用域手动核对")
    return "'" + value.replace("'", "''") + "'"


def instruction(home: Path, project: Row, revision: int, port: int) -> Row:
    if project.get("busy") or project.get("write_status") in {"已写入待核", "结果待核"}:
        raise ValueError("正在写入或有待核结果，请先核实当前工作台状态")
    ticket = _ticket(home.resolve(strict=True), project, revision)
    options = " ".join(
        f"--{k.replace('_', '-')} {_quote(str(value))}" for k, value in ticket.items()
    )
    # 开发工作树使用实际导入源。安装版始终使用独立运行时，忽略当前目录和环境变量。
    root = Path(__file__).resolve().parents[2]
    dev = root.name == "src" and (root.parent / "pyproject.toml").is_file()
    prefix = f"$env:PYTHONPATH={_quote(str(root))}\n" if dev else ""
    python = _quote(sys.executable)
    flags = "-P" if dev else "-I"
    text = (
        "请用 eda-hardware-agent 接续本机工作台。先在 PowerShell 运行下面的读取命令，"
        "只使用校验通过的工程与最新草稿，概述工程、主板、版本、手调和待办。"
        "身份不符、路径失联或读取失败时停止，不要改用当前工程或其他窗口。\n"
        f"星罗引 {__version__}，板号 {project['pcb_id']}，基线 {project['baseline'][:12]}。"
        f"工作台 http://127.0.0.1:{port}/ 仅供看图，复制时为 v{revision}。"
        "切勿按端口判断工程。仅接续草稿，不包含写入原板或库的授权。\n"
        f"{prefix}& {python} {flags} -X utf8 -m eda_agent.workbench.handoff {options} "
        f"--actor '接续-{secrets.token_hex(4)}'\n"
        "首次读取可加 --output-file 新回执.json 保留完整增量，后续用 show 按位号或网名查。"
        "要直接展开用 --full。按用户要求更新草稿时，"
        "在原命令后加 --update-file 请求文件，必须携带刚读取的 scope 和 base_revision。"
    )
    return dict(
        ok=True,
        ticket=ticket,
        text=text,
        revision=revision,
        runtime_version=__version__,
        **{k: project[k] for k in ("scope", "source", "board_id", "pcb_id", "baseline")},
    )


def receive(ticket: Row, actor: str, update: Row | None = None) -> Row:
    """不选择默认工程，不依赖端口，也不在目录失联时创建数据库。"""
    from eda_agent.eda_adapter.schematic_organizer import _load_snapshot

    if (
        set(ticket) != {*_FIELDS, "stamp"}
        or not all(isinstance(ticket[k], str) and ticket[k] for k in (*_FIELDS[:-1], "stamp"))
        or type(ticket["copied_revision"]) is not int
        or ticket["copied_revision"] < 1
        or not actor.strip()
    ):
        raise ValueError("接续信息不完整，请重新复制")
    home = Path(ticket["home"])
    db = home / "drafts.sqlite3"
    if (
        not home.is_absolute()
        or str(home).startswith(("\\\\", "//"))
        or not db.is_file()
        or db.resolve() != db
    ):
        raise ValueError("原工作台草稿目录失联或重定向，请核对原目录")
    if update is not None and (
        not isinstance(update, dict)
        or set(update) - _DRAFT_KEYS
        or update.get("scope") != ticket["scope"]
        or update.get("actor", actor) != actor
        or type(update.get("base_revision")) is not int
    ):
        raise ValueError("仅接受同一工作台的草稿操作，请核对 scope、base_revision 和会话")
    with closing(sqlite3.connect(db.as_uri() + "?mode=rw", uri=True, timeout=8)) as con, con:
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")
        project = resolve(con, {"scope": ticket["scope"]})
        copied = ticket["copied_revision"]
        if _ticket(home.resolve(), project, copied) != ticket:
            raise ValueError("草稿目录、工程、板卡或基线不匹配，请从目标工作台重新复制")
        if project.get("busy") or project.get("write_status") in {"已写入待核", "结果待核"}:
            raise ValueError("工程正在写入或结果待核，请先核对现场")
        latest(con, project["scope"], copied)
        source = Path(project["source"])
        if not source.is_file() or source.resolve() != source:
            raise ValueError("原工程失联或路径发生变化，请核对工程")
        if _load_snapshot(source).archive_sha256 != project["baseline"]:
            raise ValueError("原工程在草稿外发生变化，请重新实读，旧草稿已保留")
        if update is not None:
            if "route_feedback" in update:
                from .route_feedback import compare_layouts

                # 比较器按范围和版本二次读取，计算期间不能占住草稿锁。
                con.commit()
                return compare_layouts(home, dict(update, actor=actor))
            return edit(con, project, dict(update, actor=actor))
        return dict(resume(con, project, {}, actor), actor=actor, copied_revision=copied)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for key in (*_FIELDS, "stamp", "actor"):
        parser.add_argument("--" + key.replace("_", "-"), required=True)
    parser.add_argument("--full", action="store_true", help="展开引脚、测量和完整历史上下文")
    parser.add_argument("--output-file", type=Path, help="读取时将完整回执写入新文件，保留本次增量")
    parser.add_argument("--update-file", type=Path, help="仅提交到已核对的草稿")
    args = parser.parse_args()
    try:
        ticket = {k: getattr(args, k) for k in (*_FIELDS, "stamp")}
        ticket["copied_revision"] = int(ticket["copied_revision"])
        payload = None
        if args.output_file and args.update_file:
            raise ValueError("--output-file 仅供读取，请勿将读取参数与更新请求混用")
        if args.update_file:
            payload = json.loads(args.update_file.read_text("utf-8-sig"))
            if not isinstance(payload, dict):
                raise ValueError("草稿请求必须为 JSON 对象")
        path = args.output_file
        if path is not None:
            path = path.absolute()
            if path.exists() or not path.parent.is_dir():
                raise ValueError("请选择现有目录中的新回执文件，尚未读取草稿")
        with path.open("x", encoding="utf-8") if path is not None else nullcontext() as file:
            result = receive(ticket, args.actor, payload)
            if file is not None:
                try:
                    file.write(dump(result) + "\n")
                    file.close()
                except OSError as exc:
                    result["output_warning"] = (
                        f"本次已读取，请保留以下完整增量。回执保存失败，{exc}"
                    )
        if payload is None:
            from eda_agent.cli.draft_summary import draft_brief

            if not args.full and "output_warning" not in result:
                try:
                    result = draft_brief(result, path)
                except (TypeError, AttributeError, KeyError, ValueError):
                    # 未知结构直接返回本次完整增量，不能为了重建摘要再推进一次游标。
                    pass
    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError) as exc:
        result = dict(ok=False, error=str(exc))
    failed = result.get("ok") is False
    stream = sys.stderr if failed else sys.stdout
    stream.buffer.write((dump(result) + "\n").encode())
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
