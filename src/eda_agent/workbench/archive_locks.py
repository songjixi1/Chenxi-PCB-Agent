"""仅升级旧归档因悬空覆铜而生成的整板自动锁。保留历史快照和手动约束。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .module_extract import _fingerprint
from .review import route_snapshot
from .routing import _last
from .store import STAGES, components, event, latest, pending, save_draft

Row = dict[str, Any]
_LEGACY = dict(
    view="pcb", ids=[], text="板上已有布线或铜皮", reason="画布未还原铜层，保留原位，允许批注。"
)


def _identity(project: Row) -> Row:
    rows = [p for v in project["views"] for p in v["components"]]
    index = {p["id"]: (p.get("uid"), p["ref"], p["base"]) for p in rows}
    if len(index) != len(rows):
        raise ValueError("归档存在重复的器件标识，已保留原草稿")
    return index


def refresh_archive(
    con: sqlite3.Connection, source: Path, scope: str, project: Row, data: Row
) -> bool:
    """在 start 的同一写事务中比对来源和每版锁定状态。返回 False 时保持整个旧范围。"""
    if _LEGACY not in project.get("issues", []):
        return True
    if (
        project.get("busy")
        or project.get("write_status")
        or project.get("readback_run")
        or pending(con, scope) is not None
    ):
        return False
    rev, draft = latest(con, scope)
    if route := _last(con, scope):
        active = route_snapshot(route, rev)
        if active["status"] == "running" or active.get("feedback", {}).get("running"):
            return False
    # 仅支持首次导入时就存在的自动锁。重开、缺少初始快照或其他来源的锁不在此迁移。
    snapshots = con.execute(
        "SELECT revision,data FROM snapshots WHERE scope=? ORDER BY revision LIMIT 2", (scope,)
    ).fetchall()
    if len(snapshots) != 1:
        return False
    first, raw = snapshots[0]
    initial = json.loads(raw)
    if (
        first != con.execute("SELECT min(id) FROM drafts WHERE scope=?", (scope,)).fetchone()[0]
        or _LEGACY not in initial.get("issues", [])
        or initial.get("write_status")
        or initial.get("readback_run")
    ):
        return False
    old = initial["views"][0]
    if (
        old["id"] != "pcb"
        or not old["components"]
        or not all(p["fixed"] is True and p["locked"] is True for p in old["components"])
    ):
        return False
    expected = _identity(data)
    for previous in (initial, project):
        if (
            previous.get("scope") != scope
            or previous.get("source") != str(source)
            or any(previous.get(k) != data[k] for k in ("baseline", "board_id", "pcb_id"))
            or _identity(previous) != expected
        ):
            raise ValueError("归档或器件身份变化，未更改现有草稿")
    current = components(data)
    automatic = {
        p["id"]: dict(p["base"], locked=True)
        for p in old["components"]
        if not current[p["id"]]["fixed"] and not current[p["id"]]["locked"]
    }
    # 逐版排除曾被移动、旋转、翻面或手动解锁再上锁的器件，即使它已回到原位。
    for row in con.execute("SELECT draft FROM drafts WHERE scope=? ORDER BY id", (scope,)):
        state = json.loads(row[0])["state"]
        if state.keys() != expected.keys():
            raise ValueError("草稿器件与归档不一致，已保留原版本")
        automatic = {
            k: v for k, v in automatic.items() if state[k] == v and state[k]["locked"] is True
        }
    if _fingerprint(source) != data["baseline"]:
        raise ValueError("读取期间归档发生变化，未更新原草稿")
    issues = [i for i in project["issues"] if i != _LEGACY]
    issues.extend(i for i in data["issues"] if i not in issues)
    project["issues"] = issues
    if automatic:
        for key in automatic:
            draft["state"][key]["locked"] = False
        # 新版本使旧页面编辑自然触发冲突，不修改旧草稿、验证快照或读者位置。
        new = save_draft(con, scope, draft)
        event(
            con,
            scope,
            new,
            "工作台",
            f"已核对历史覆铜，解除 {len(automatic)} 个器件的旧版自动锁，保留手动约束",
            sorted(automatic),
            STAGES[0],
        )
    return True
