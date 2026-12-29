"""沿用第二版 server.py 草稿事务、agent_tools.py 版本检查，按主板基线隔离。"""

from __future__ import annotations

import json
import math
import re
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from eda_agent import __version__

from .geometry import Row, read_views
from .review import CLOSED_NOTES, metrics, progress, project_pin, route_snapshot

FIELDS = ("x", "y", "angle", "side", "locked")
RULES = [
    "选区表示关注范围，手调位置不等于永久固定。",
    "保留锁定件和预留区，按实际引脚及焊盘核对手册要求。",
    "原理图移动后须重连并逐脚核实，图板网络差异单列。",
    "原理图按功能分区，网页与原生图纸都要有边框、标题和说明。保留既有标注，避让标题栏。",
    "PCB 复核出线、回流、丝印及装配，独立重开后再确认写入。",
]
STAGES = ["读取工程", "检查手册", "调整设计", "设计复核"]


def dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


@contextmanager
def transaction(home: Path) -> Iterator[sqlite3.Connection]:
    home.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(home / "drafts.sqlite3", timeout=8)) as con, con:
        con.row_factory = sqlite3.Row
        con.executescript("""
        CREATE TABLE IF NOT EXISTS snapshots(scope TEXT,revision INTEGER,data TEXT,PRIMARY KEY(scope,revision));
        CREATE TABLE IF NOT EXISTS projects(scope TEXT PRIMARY KEY,source TEXT,baseline TEXT,data TEXT);
        CREATE TABLE IF NOT EXISTS drafts(id INTEGER PRIMARY KEY,scope TEXT,stamp TEXT,draft TEXT);
        CREATE INDEX IF NOT EXISTS versions ON drafts(scope,id);
        CREATE TABLE IF NOT EXISTS pcb_proposals(scope TEXT PRIMARY KEY,proposal TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS readers(scope TEXT,actor TEXT,revision INTEGER,PRIMARY KEY(scope,actor));
        CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,scope TEXT,event TEXT);
        CREATE INDEX IF NOT EXISTS timeline ON events(scope,id);
        """)
        con.execute("BEGIN IMMEDIATE")
        yield con


def stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def latest(con: sqlite3.Connection, scope: str, revision: int | None = None) -> tuple[int, Row]:
    row = con.execute(
        "SELECT id,draft FROM drafts WHERE scope=? AND (? IS NULL OR id=?) ORDER BY id DESC LIMIT 1",
        (scope, revision, revision),
    ).fetchone()
    if not row:
        raise ValueError("该工程无此草稿版本")
    return row["id"], json.loads(row["draft"])


def event(
    con: sqlite3.Connection,
    scope: str,
    rev: int,
    actor: str,
    text: str,
    ids: list[str],
    stage: str = STAGES[2],
    status: str = "完成",
    **more: Any,
) -> None:
    con.execute(
        "INSERT INTO events(scope,event) VALUES(?,?)",
        (
            scope,
            dump(
                dict(
                    time=stamp(),
                    actor=actor,
                    text=text,
                    stage=stage,
                    status=status,
                    ids=ids,
                    revision=rev,
                    **more,
                )
            ),
        ),
    )


def save_draft(con: sqlite3.Connection, scope: str, draft: Row) -> int:
    cur = con.execute(
        "INSERT INTO drafts(scope,stamp,draft) VALUES(?,?,?)", (scope, stamp(), dump(draft))
    )
    con.execute("DELETE FROM pcb_proposals WHERE scope=?", (scope,))
    assert cur.lastrowid is not None
    return cur.lastrowid


def components(project: Row) -> dict[str, Row]:
    return {c["id"]: c for v in project["views"] for c in v["components"]}


def start(home: Path, source: Path) -> str:
    from eda_agent.safe_executor.local_bindings import load_preferences

    source = source.resolve(strict=True)
    data = read_views(source)
    rules = list(RULES)
    pref = load_preferences(home).get("design_preferences")
    data["preferences"] = pref
    with transaction(home) as con:
        old = con.execute(
            "SELECT scope FROM projects WHERE source=? AND baseline=?",
            (str(source), data["baseline"]),
        ).fetchone()
        if old:
            scope = str(old[0])
            project = resolve(con, dict(scope=scope))
            if project["board_id"] != data["board_id"] or project["pcb_id"] != data["pcb_id"]:
                raise ValueError("主板身份变化，请重新核对目标")
            if source.suffix.lower() == ".epro2" and data["views"][0].get("orphan_pour_count"):
                from .archive_locks import refresh_archive

                if not refresh_archive(con, source, scope, project, data):
                    return scope
            project.update(
                rules=rules,
                preferences=pref,
                review_pairs=data["review_pairs"],
                power=data.get("power", {}),
                stackup=data.get("stackup", {}),
                views=data["views"],
            )
            con.execute("UPDATE projects SET data=? WHERE scope=?", (dump(project), scope))
            return scope
        scope = secrets.token_hex(12)
        data.update(scope=scope, rules=rules, stages=STAGES, source=str(source))
        con.execute(
            "INSERT INTO projects VALUES(?,?,?,?)",
            (scope, str(source), data["baseline"], dump(data)),
        )
        state = {key: {k: c[k] for k in FIELDS} for key, c in components(data).items()}
        rev = save_draft(
            con, scope, dict(state=state, selection=dict(view="pcb", ids=[]), notes=[], zones=[])
        )
        con.execute("INSERT INTO snapshots VALUES(?,?,?)", (scope, rev, dump(data)))
        event(
            con,
            scope,
            rev,
            "工作台",
            f"读取 {len(data['views']) - 1} 张图页、{len(data['views'][0]['components'])} 个 PCB 器件",
            [],
            STAGES[0],
        )
        return scope


def resolve(con: sqlite3.Connection, args: Row) -> Row:
    scope = args.get("scope")
    source = str(Path(args["source"]).resolve()) if args.get("source") else None
    rows = con.execute(
        "SELECT data FROM projects WHERE (? IS NULL OR scope=?) AND (? IS NULL OR source=?) ORDER BY rowid DESC LIMIT 2",
        (scope, scope, source, source),
    ).fetchall()
    if not rows:
        raise ValueError("未找到同一目标的共享草稿，请先启动工作台")
    if len(rows) > 1 and not source:
        raise ValueError("存在多份共享草稿，请按当前工程路径或作用域读取")
    data: Row = json.loads(rows[0][0])
    return data


def difference(old: Row, new: Row, project: Row) -> list[Row]:
    index = components(project)
    return [
        dict(id=k, ref=index[k]["ref"], before=old["state"].get(k, {}), after=v)
        for k, v in new["state"].items()
        if old["state"].get(k) != v
    ]


def pending(con: sqlite3.Connection, scope: str) -> Row | None:
    row = con.execute("SELECT proposal FROM pcb_proposals WHERE scope=?", (scope,)).fetchone()
    return json.loads(row[0]) if row else None


def uncommitted(project: Row, draft: Row) -> list[Row]:
    before = {key: dict(c["base"], locked=c["fixed"]) for key, c in components(project).items()}
    return difference(dict(state=before), draft, project)


def _baseline(con: sqlite3.Connection, scope: str, rev: int) -> sqlite3.Row | None:
    row: sqlite3.Row | None = con.execute(
        "SELECT revision,json_extract(data,'$.write_status'),json_extract(data,'$.readback_run') FROM snapshots "
        "WHERE scope=? AND revision<=? ORDER BY revision DESC LIMIT 1",
        (scope, rev),
    ).fetchone()
    return row


def _draft_status(
    con: sqlite3.Connection,
    project: Row,
    draft: Row,
    changed: list[Row],
    baseline: sqlite3.Row | None,
    rev: int,
) -> Row:
    """选区参与版本冲突检查和接续，但不改变工程的写入状态。"""
    original = baseline[0] if baseline else None
    old_status = baseline[1] if baseline else None
    draft_only = bool(not baseline or changed or draft["zones"])
    if not draft_only and original != rev:
        # 器件以实读差异为准。保留基线已有的批注，只比较本轮的其他草稿内容。
        row = con.execute(
            "SELECT json_remove(draft,'$.state','$.selection') FROM drafts WHERE scope=? AND id=?",
            (project["scope"], original),
        ).fetchone()
        extras = {k: v for k, v in draft.items() if k not in {"state", "selection"}}
        draft_only = row is None or json.loads(row[0]) != extras
    status = project.get("write_status", "未写入工程")
    if old_status in {"已写入待核", "结果待核"} and status == "草稿有更改":
        status = old_status
    elif not draft_only and status == "草稿有更改":
        status = old_status or "未写入工程"
    elif draft_only and status in {"实读已核对", "草稿有更改"}:
        status = "仅草稿 · 未写入工程"
    return dict(
        baseline_revision=original,
        baseline_status=old_status,
        baseline_run=baseline[2] if baseline else None,
        draft_only=draft_only,
        write_status=status,
    )


def state(con: sqlite3.Connection, project: Row, revision: int | None = None) -> Row:
    scope = project["scope"]
    rev, draft = latest(con, scope, revision)
    live_project = project
    baseline = _baseline(con, scope, rev)
    if revision is not None and baseline:
        row = con.execute(
            "SELECT data FROM snapshots WHERE scope=? AND revision=?", (scope, baseline[0])
        ).fetchone()
        if row:
            archived = json.loads(row[0])
            if archived["baseline"] == project["baseline"] and "review_pairs" not in archived:
                archived.update(
                    views=project["views"], review_pairs=project.get("review_pairs", [])
                )
            project = archived
            project["write_status"] = baseline[1] or "历史版本"
    changed = uncommitted(project, draft)
    for key, c in components(project).items():
        c.update(draft["state"][key])
    versions = [
        r[0] for r in con.execute("SELECT id FROM drafts WHERE scope=? ORDER BY id DESC", (scope,))
    ]
    events = [
        json.loads(r[0])
        for r in con.execute(
            "SELECT event FROM events WHERE scope=? AND json_extract(event,'$.revision')<=? ORDER BY id DESC LIMIT 200",
            (scope, rev),
        )
    ][::-1]
    if revision is not None and baseline and baseline[2]:
        # 同次重开有时在快照生成后补查制造问题，只从复查事件发生时开始显示。
        for e in events:
            if e["revision"] < baseline[0] or e["stage"] != "制造复核":
                continue
            additions = e.get("additional_issues", []) if e.get("run") == baseline[2] else []
            if (
                not e.get("run")
                and live_project.get("readback_run") == baseline[2]
                and live_project["baseline"] == project["baseline"]
            ):
                extra = [item for item in live_project["issues"] if item not in project["issues"]]
                if e["text"] == f"重开报告有 {len(extra)} 项待核":
                    additions = extra
            project["issues"].extend(item for item in additions if item not in project["issues"])
    version_status = _draft_status(con, project, draft, changed, baseline, rev)
    nodes = progress({**project, **version_status}, draft, events, changed, revision=rev)
    route = next((e["route"] for e in reversed(events) if e.get("route")), None)
    if route:
        route = route_snapshot(route, rev)
    if revision is not None:
        version_status["write_status"] = "历史版本"
    proposal = pending(con, scope) if revision is None else None
    if proposal:
        proposal["metrics"] = metrics(project, draft, proposal)
    draft["zones"] = [*draft["zones"], *project.get("verified_zones", [])]
    readers = dict(con.execute("SELECT actor,revision FROM readers WHERE scope=?", (scope,)))
    return dict(
        project,
        ok=True,
        revision=rev,
        versions=versions,
        runtime_version=__version__,
        **version_status,
        proposal=proposal,
        progress=nodes,
        routing=route,
        metrics=metrics(project, draft),
        pending_design_changes=changed,
        events=events,
        readers=readers if revision is None else {},
        **{k: v for k, v in draft.items() if k != "state"},
    )


def conflict(con: sqlite3.Connection, project: Row, old: Any, rev: int, draft: Row) -> Row:
    reply: Row = dict(
        ok=False,
        conflict=True,
        scope=project["scope"],
        revision=rev,
        error="草稿已变化，请重新读取。没有覆盖任何版本。",
    )
    if type(old) is int:
        try:
            _, previous = latest(con, project["scope"], old)
        except ValueError:
            return reply
        reply["changes"] = difference(previous, draft, project)
        reply["changed_refs"] = sorted({d["ref"] for d in reply["changes"]})
        event(
            con,
            project["scope"],
            rev,
            "工作台",
            f"已拦截基于 v{old} 的旧操作，保留 v{rev}，请按当前版本重算",
            [d["id"] for d in reply["changes"]],
            status="冲突",
        )
    return reply


def number(x: Any) -> bool:
    return type(x) in (float, int) and math.isfinite(x) and abs(x) < 1e8


def validate_region(project: Row, item: Row) -> None:
    view = next((v for v in project["views"] if v["id"] == item.get("view")), None)
    ids = item.get("ids", [])
    if (
        not view
        or not isinstance(ids, list)
        or not set(ids) <= {c["id"] for c in view["components"]}
    ):
        raise ValueError("图页或选中对象不属于该视图")
    rect = item.get("rect")
    if rect is not None and (
        not isinstance(rect, list)
        or len(rect) != 4
        or not all(map(number, rect))
        or rect[0] >= rect[2]
        or rect[1] >= rect[3]
    ):
        raise ValueError("区域须为有效的左下和右上坐标")


def apply_changes(project: Row, draft: Row, changes: list[Row], *, manual: bool) -> None:
    index = components(project)
    seen = set()
    for patch in changes:
        key = patch["id"]
        if key not in index or key in seen or set(patch) - {"id", *FIELDS}:
            raise ValueError("未知或重复器件、位姿字段异常")
        seen.add(key)
        old = draft["state"][key]
        after = {k: patch.get(k, old[k]) for k in FIELDS}
        if (
            not all(number(after[k]) for k in FIELDS[:3])
            or type(after["locked"]) is not bool
            or after["side"] not in ("Top", "Bottom")
        ):
            raise ValueError("位姿或板层格式错误")
        if (after["angle"] - old["angle"]) % 90 or (
            key.startswith("sch:") and after["side"] != "Top"
        ):
            raise ValueError("仅支持直角旋转，图纸不能换面")
        after["angle"] %= 360
        if after == old:
            continue
        if (
            index[key]["fixed"]
            or (old["locked"] and not (manual and after == dict(old, locked=False)))
            or (not manual and after["locked"] != old["locked"])
        ):
            raise ValueError(f"{index[key]['ref']} 已固定或无权更改锁定状态")
        draft["state"][key] = after


def resume(con: sqlite3.Connection, project: Row, args: Row, actor: str) -> Row:
    from .pose_index import pose_index

    scope = project["scope"]
    rev, draft = latest(con, scope)
    reader = con.execute(
        "SELECT revision FROM readers WHERE scope=? AND actor=?", (scope, actor)
    ).fetchone()
    baseline = _baseline(con, scope, rev)
    first = baseline[0] if baseline else None
    if not first:
        first = con.execute("SELECT min(id) FROM drafts WHERE scope=?", (scope,)).fetchone()[0]
    since = args.get("since") or (reader[0] if reader else first)
    # 同一事务内已读到该草稿，接续增量为空。与原板的未提交差异仍须单独计算。
    changes = (
        []
        if type(since) is int and since == rev
        else difference(latest(con, scope, since)[1], draft, project)
    )
    todo = [n for n in draft["notes"] if n["status"] not in CLOSED_NOTES]
    changed = uncommitted(project, draft)
    measures = metrics(project, draft)
    ids = (
        set(args.get("ids", []))
        | set(draft["selection"]["ids"])
        | {k for n in todo for k in n["ids"]}
        | {d["id"] for d in changes + changed}
    )
    index = components(project)
    refs = {index[k]["ref"] for k in ids if k in index}
    from .routing import _last

    previous_route = _last(con, scope)
    routing = route_snapshot(previous_route, rev) if previous_route else None
    from .route_context import route_task

    proposal = pending(con, scope)
    task = route_task(
        routing,
        scope,
        rev,
        bool(
            proposal
            or project.get("busy")
            or project.get("write_status")
            in {"已写入待核", "结果待核", "写入状态待核", "已写入待复核"}
        ),
    )
    if routing and not routing["stale"]:
        focus = routing.get("feedback", {}).get("focus", [])
        refs.update(ref for row in focus for ref in row["refs"])
        refs.update(routing.get("handoff", {}).get("ids", {}))
    locked = [
        dict(id=k, ref=index[k]["ref"], **p) for k, p in draft["state"].items() if p["locked"]
    ]
    related = []
    for k, c in index.items():
        if c["ref"] not in refs:
            continue
        p = draft["state"][k]
        related.append(
            dict(
                id=k,
                ref=c["ref"],
                name=c["name"],
                module=c["module"],
                pose=p,
                pins=[
                    dict(
                        pin=a["pin"],
                        name=a.get("name", ""),
                        net=a["net"],
                        peers=a.get("peers", []),
                        xy=project_pin([a["x"], a["y"]], c["base"], p),
                    )
                    for a in c["pads"]
                ],
            )
        )
    history = [
        json.loads(r[0])
        for r in con.execute(
            "SELECT event FROM events WHERE scope=? ORDER BY id DESC LIMIT 30", (scope,)
        )
    ]
    manual = [
        json.loads(r[0])
        for r in con.execute(
            "SELECT event FROM events WHERE scope=? AND json_extract(event,'$.actor')='网页' AND json_extract(event,'$.revision')>? ORDER BY id",
            (scope, since),
        )
    ]
    last_failure = con.execute(
        "SELECT event FROM events WHERE scope=? AND json_extract(event,'$.status') IN ('失败','冲突','待核') ORDER BY id DESC LIMIT 1",
        (scope,),
    ).fetchone()
    if not reader or reader[0] != rev:
        con.execute("INSERT OR REPLACE INTO readers VALUES(?,?,?)", (scope, actor, rev))
        event(con, scope, rev, actor, f"已读取至 v{rev}", list(ids), STAGES[0])
    return dict(
        ok=True,
        scope=scope,
        source=project["source"],
        **_draft_status(con, project, draft, changed, baseline, rev),
        project=project["project"],
        board=project["board"],
        board_id=project["board_id"],
        pcb_id=project.get("pcb_id"),
        selected_refs={k: index[k]["ref"] for k in draft["selection"]["ids"] if k in index},
        pcb_index=pose_index(project, draft),
        baseline=project["baseline"],
        runtime_version=__version__,
        base_revision=rev,
        revision=rev,
        from_revision=since,
        todo=todo,
        todo_by_view={
            view["name"]: sum(n["view"] == view["id"] for n in todo)
            for view in project["views"]
            if any(n["view"] == view["id"] for n in todo)
        },
        pending_design_changes=changed,
        latest_failure=json.loads(last_failure[0]) if last_failure else None,
        preferences=project.get("preferences"),
        metrics=[m for m in measures if set(m["ids"]) & ids or m["before_mm"] != m["after_mm"]],
        changes=changes,
        manual=manual,
        selection=draft["selection"],
        notes=draft["notes"],
        locked=locked,
        zones=[*draft["zones"], *project.get("verified_zones", [])],
        constraints=project.get("constraints", []),
        evidence=draft.get("evidence", []),
        busy=project.get("busy", False),
        readback_run=project.get("readback_run"),
        related=related,
        rules=project["rules"],
        issues=project["issues"],
        proposal=proposal,
        recent=[{k: v for k, v in e.items() if k != "route"} for e in history[:8]],
        route_task=task,
        routing=routing,
        power=project.get("power", {}),
        stackup=project.get("stackup", {}),
        views=[
            dict(id=v["id"], name=v["name"], unit=v["unit"], count=len(v["components"]))
            for v in project["views"]
        ],
    )


def _note_context(project: Row, selection: Row, body: Row) -> Row:
    pcb = selection["view"] == "pcb"
    perspective = body.get("perspective", "front" if pcb else "schematic")
    if perspective not in (("front", "back") if pcb else ("schematic",)):
        raise ValueError("批注视角与图页不符")
    mirrored = perspective == "back"
    if body.get("mirrored", mirrored) is not mirrored:
        raise ValueError("批注镜像与观察视角不符")
    layer = body.get("surface_filter") or "All"
    if not isinstance(layer, str) or not re.fullmatch(r"All|Top|Bottom|Inner[0-9]+", layer):
        raise ValueError("批注筛选层无效")
    # 从视角推导方向，不能让自由文本覆盖原板坐标含义。
    plane = "PCB" if pcb else "原理图"
    sign = "-" if mirrored else "+"
    index = components(project)
    return dict(
        perspective=perspective,
        mirrored=mirrored,
        surface_filter=layer if pcb else "All",
        coord_convention=f"屏幕向右 = {plane} {sign}X，向上 = {plane} +Y",
        target_refs=list(dict.fromkeys(index[k]["ref"] for k in selection["ids"])),
    )


def _note_diff(change: Row) -> Row:
    before, after = change["before"], change["after"]
    scale = 10 if change["id"].startswith("sch:") else 1
    return dict(
        change,
        dx_mil=(after["x"] - before["x"]) * scale,
        dy_mil=(after["y"] - before["y"]) * scale,
        d_ang=(after["angle"] - before["angle"] + 180) % 360 - 180,
        side_changed=before["side"] != after["side"],
    )


def _update_note(note: Row, update: Row, delta: list[Row], zone: Row | None) -> None:
    status = update.get("status")
    reason = str(update.get("reason") or "").strip()
    if status not in ("待处理", "处理中", "已答复", "已处理", "草稿已修改", "冲突"):
        raise ValueError("批注状态无效，已写回核实只能由独立重开核对产生")
    if status in ("冲突", "已答复", "已处理") and not reason:
        raise ValueError("请提供答复或冲突原因")
    changes = [
        d
        for d in delta
        if d["id"] in note["ids"] or (not note["ids"] and d["id"].startswith(note["view"] + ":"))
    ]
    region = zone if zone and zone["view"] == note["view"] else None
    if status == "已处理" and update.get("kind") != "answer" and (changes or region):
        status = "草稿已修改"
    diff = []
    if status == "草稿已修改":
        diff = [_note_diff(d) for d in changes]
        if region:
            diff.append(dict(kind="zone", before=None, after=region))
        if not diff:
            raise ValueError("草稿已修改须有本次关联器件或预留区的真实变更")
    elif status in ("已处理", "已答复"):
        if re.search(
            r"已(?:经)?(?!核对|确认|检查|说明|解释)[^，。；！？]*?"
            r"(?:移|旋转|转动|翻|换面|换层|切换至|锁定|解锁|固定(?!件)|改|调整|放置|设置|新增|添加|删除|预留)"
            r"|(?:移动|旋转|翻面|锁定|调整|修改|偏移|平移|[上下左右]移)(?:了|完成|到|至|[ +-]*[0-9])"
            r"|位置已|已就位|已向[上下左右] *[0-9]|moved|rotated|flipped|locked",
            reason,
            re.I,
        ):
            raise ValueError("答复声称修改但没有对应变更，请提交真实草稿差异")
        if update.get("kind") == "answer":
            status = "已答复"
    # 旧客户端按原字符串判断已处理，另用 kind 和 has_changes 明示纯答复。
    for key in ("applied_revision", "verified_run", "kind"):
        note.pop(key, None)
    if status in ("已答复", "已处理"):
        note["kind"] = "answer"
    note.update(status=status, reason=reason, has_changes=bool(diff), diff=diff)


def edit(con: sqlite3.Connection, project: Row, b: Row, *, manual: bool = False) -> Row:
    scope = project["scope"]
    rev, draft = latest(con, scope)
    if project.get("busy"):
        raise ValueError("正在保存或写入状态待核，请保留未同步修改")
    base = b.get("base_revision")
    if b.get("scope") != scope or type(base) is not int or base != rev:
        return conflict(con, project, base, rev, draft)
    if manual and set(b) - {
        "scope",
        "base_revision",
        "changes",
        "selection",
        "zone",
        "note",
        "perspective",
        "mirrored",
        "surface_filter",
        "coord_convention",
        "restore",
        "accept",
        "reject",
    }:
        raise ValueError("网页只支持草稿编辑")
    actor = "网页" if manual else str(b.get("actor") or "模型")
    proposal = pending(con, scope)
    changes = b.get("changes", [])
    updates = b.get("updates", [])
    text = str(b.get("text") or "")
    actions = []
    if b.get("propose"):
        if proposal:
            raise ValueError("已有候选，请先处理或按最新草稿重算")
        if not changes or not text.strip():
            raise ValueError("候选缺少修改或依据")
        apply_changes(project, draft, changes, manual=False)
        item = dict(
            id=secrets.token_hex(8), base_revision=rev, actor=actor, text=text, changes=changes
        )
        con.execute("INSERT INTO pcb_proposals VALUES(?,?)", (scope, dump(item)))
        event(con, scope, rev, actor, "候选预览 · " + text, [v["id"] for v in changes])
        return dict(ok=True, proposal=item, revision=rev)
    if "accept" in b or "reject" in b:
        if (
            not proposal
            or proposal["id"] != b.get("accept", b.get("reject"))
            or proposal["base_revision"] != rev
        ):
            raise ValueError("候选已失效，请从当前版本重算")
        if "reject" in b:
            con.execute("DELETE FROM pcb_proposals WHERE scope=?", (scope,))
            event(con, scope, rev, actor, "已放弃候选", [])
            return state(con, project)
        if proposal.get("route_id"):
            from eda_agent.eda_adapter.schematic_organizer import _load_snapshot

            from .routing import _last

            last = _last(con, scope)
            if (
                set(b) - {"actor", "scope", "base_revision", "accept"}
                or not last
                or last["id"] != proposal["route_id"]
                or _load_snapshot(Path(project["source"])).archive_sha256 != project["baseline"]
            ):
                raise ValueError("试布提案只能单独应用至原版本，请核对工程和草稿")
        changes = proposal["changes"]
        actions.append("接受候选 · " + proposal["text"])
    if "restore" in b:
        if (
            not manual
            or type(b["restore"]) is not int
            or con.execute(
                "SELECT 1 FROM snapshots WHERE scope=? AND revision>?", (scope, b["restore"])
            ).fetchone()
        ):
            raise ValueError("只能在当前工程基线内撤销草稿，历史版本仅供查看")
        _, draft = latest(con, scope, b["restore"])
        actions.append(f"从 v{b['restore']} 撤销到新草稿")
    if "selection" in b:
        sel = b["selection"]
        validate_region(project, sel)
        draft["selection"] = dict(view=sel["view"], ids=sel.get("ids", []), rect=sel.get("rect"))
    if "zone" in b:
        zone = b["zone"]
        validate_region(project, zone)
        if not zone.get("rect"):
            raise ValueError("预留区需要矩形")
        draft["zones"].append(
            dict(view=zone["view"], rect=zone["rect"], text=str(zone.get("text") or "预留"))
        )
        actions.append("增加预留区")
    if "note" in b:
        note = str(b["note"]).strip()
        if not note or not (draft["selection"]["ids"] or draft["selection"].get("rect")):
            raise ValueError("请先选择对象或框定区域并输入批注")
        draft["notes"].append(
            dict(
                **draft["selection"],
                **_note_context(project, draft["selection"], b),
                base_revision=rev,
                has_changes=False,
                diff=[],
                id=secrets.token_hex(6),
                text=note,
                status="待处理",
                reason="",
                revision=0,
            )
        )
        actions.append("批注 · " + note)
    if changes:
        apply_changes(project, draft, changes, manual=manual and "accept" not in b)
        actions.append(f"编辑 {len(changes)} 件")
    delta = difference(latest(con, scope)[1], draft, project) if changes or "restore" in b else []
    new_zone = draft["zones"][-1] if "zone" in b else None
    if new_zone and new_zone in draft["zones"][:-1]:
        new_zone = None
    affected = []
    updated: list[Row] = []
    for u in updates:
        n = next((v for v in draft["notes"] if v["id"] == u.get("id")), None)
        if not n or n in updated:
            raise ValueError("批注不存在或重复更新")
        _update_note(n, u, delta, new_zone)
        updated.append(n)
        affected.extend(n["ids"])
        actions.append(n["status"] + " · " + n["text"] + " " + n["reason"])
    if b.get("evidence"):
        for item in b["evidence"]:
            if not isinstance(item, dict) or not all(
                str(item.get(k) or "").strip() for k in ("source", "finding")
            ):
                raise ValueError("请附手册来源与核对结论")
            refs = set(item.get("refs", []))
            if not refs <= {c["ref"] for c in components(project).values()}:
                raise ValueError("资料关联了当前工程不存在的器件")
            draft.setdefault("evidence", []).append(dict(item, actor=actor))
            affected.extend(k for k, c in components(project).items() if c["ref"] in refs)
            actions.append(str(item["source"]) + " · " + str(item["finding"]))
    if not actions:
        if "selection" not in b:
            raise ValueError("无草稿动作")
        # 选区供页面和模型接续使用，单独更新不创建撤销节点或使候选、试布过期。
        con.execute(
            "UPDATE drafts SET draft=json_set(draft,'$.selection',json(?)) WHERE scope=? AND id=?",
            (dump(draft["selection"]), scope, rev),
        )
        if manual:
            return state(con, project)
        return dict(ok=True, revision=rev, scope=scope, changes=[], notes=draft["notes"])
    if project.get("write_status") and (delta or b.get("zone")):
        project["write_status"] = "草稿有更改"
        con.execute("UPDATE projects SET data=? WHERE scope=?", (dump(project), scope))
    new = save_draft(con, scope, draft)
    if "note" in b:
        draft["notes"][-1]["revision"] = new
    for n in updated:
        if n["has_changes"]:
            n["applied_revision"] = new
    if updated or "note" in b:
        con.execute("UPDATE drafts SET draft=? WHERE id=?", (dump(draft), new))
    ids = [v["id"] for v in delta] or affected or draft["selection"]["ids"]
    event(
        con,
        scope,
        new,
        actor,
        " · ".join(actions + ([text] if text else [])),
        ids,
        stage="共享草稿" if manual else STAGES[1] if b.get("evidence") and not delta else STAGES[2],
        changes=delta,
        note_ids=[u["id"] for u in updates] + ([draft["notes"][-1]["id"]] if "note" in b else []),
        status=next(
            (
                status
                for status in ("冲突", "处理中", "待处理", "草稿已修改", "已答复", "已处理")
                if any(u["status"] == status for u in updated)
            ),
            "完成",
        ),
    )
    if proposal and "accept" in b and proposal.get("trial"):
        from .routing import _record

        _record(con, scope, dict(proposal["trial"], revision=new))
    if proposal and "accept" not in b:
        event(
            con, scope, new, "工作台", f"v{rev} 候选因草稿变化失效，请重新计算", ids, status="待核"
        )
    return (
        state(con, project)
        if manual
        else dict(ok=True, revision=new, scope=scope, changes=delta, notes=draft["notes"])
    )


def manufacturing_issues(folder: Path, project: Row) -> list[Row]:
    """将重开的未布线与封装图形压窗单列，不能用位号检查结果代替。"""
    rows: list[Row] = []
    refs = {c["ref"]: c["id"] for c in project["views"][0]["components"]}
    drc = folder / "reopened-drc.json"
    if drc.exists():
        check = json.loads(drc.read_text("utf8"))
        if not check.get("passed"):
            rows.append(
                dict(
                    view="pcb",
                    ids=[],
                    text=f"原生 DRC 未通过 · {check.get('total_count', '待核')} 项",
                    reason=check.get("root_cause") or "请核查原生检查明细",
                )
            )
    ink = folder / "reopened-gerber-ink.json"
    if ink.exists():
        report = json.loads(ink.read_text("utf8"))
        # 旧重开报告只统计字形。按原始层文件复算，保留原始报告。
        if "exposed_copper_clear" not in report and (folder / "gerber-silk" / "all.zip").exists():
            from eda_agent.safe_executor.local_design import ink_check

            report = ink_check(
                folder / "gerber-silk",
                folder / "reopened" / "board.epro2",
                output=folder / "manufacturing",
            )
        for layer, side in report["sides"].items():
            contacts = side.get("graphics_contacts", [])
            for ref in sorted({p["des"] for p in contacts}):
                pads = [str(p["pad"]) for p in contacts if p["des"] == ref]
                area = sum(
                    p["area"] for p in side.get("exposed_copper_contacts", []) if p["des"] == ref
                )
                description = "封装图形进入露铜区" if area else "封装图形与开窗相交"
                where = f"与露铜区交集约 {area:.4f} mm²。" if area else ""
                pins = [
                    [p["x"], p["y"]]
                    for c in project["views"][0]["components"]
                    if c["ref"] == ref
                    for p in c["pads"]
                    if p["pin"] in pads
                ]
                rows.append(
                    dict(
                        view="pcb",
                        key=f"ink-{layer}-{ref}",
                        pins=pins,
                        ids=[refs[ref]] if ref in refs else [],
                        text=f"{ref} {description}",
                        reason=f"{layer} · 焊盘 {', '.join(pads)}。{where}按重开基线定位，生产前需处理封装图形。",
                    )
                )
    return rows


def _readback_matches(change: Row, incoming: dict[str, Row], zones: list[Row]) -> bool:
    after = change["after"]
    if change.get("kind") == "zone":
        return after["view"] == "pcb" and any(
            z["name"] == after["text"] and z["box_mil"] == after["rect"] for z in zones
        )
    # 必须比较独立实读值。合并后的草稿可能仍保留尚未写入的位姿。
    part = incoming.get(change["id"])
    return bool(part and part["ref"] == change["ref"] and all(part[k] == after[k] for k in FIELDS))


def attach_readback(home: Path, scope: str, run_id: str) -> Row:
    """同工程独立重开后追加基线；旧版本仍使用当时的几何，旧候选自动失效。"""
    from eda_agent.eda_adapter.online_project import folder_files
    from eda_agent.safe_executor.local_design import record
    from eda_agent.safe_executor.native_equivalence import verify_native

    folder = record(home, run_id)
    receipt = json.loads((folder / "verified.json").read_text("utf8"))
    path = Path(receipt["source"]).resolve(strict=True)
    disk = json.loads((folder / "post.json").read_text("utf8"))
    if not receipt["ok"] or folder_files(path.parent) != disk:
        raise ValueError("当前工程与独立重开版本不同，已保留原草稿")
    current = read_views(path)
    live = json.loads((folder / "reopened/live.json").read_text("utf8"))
    check = verify_native(live)
    if (
        live["pcb_doc_uuid"] != current["pcb_id"]
        or live["board_uuid"] != current["board_id"]
        or folder_files(path.parent) != disk
    ):
        raise ValueError("读取时工程或板卡身份已变化")
    with transaction(home) as con:
        project = resolve(con, dict(scope=scope, source=str(path)))
        if current["board_id"] != project["board_id"] or current["pcb_id"] != project["pcb_id"]:
            raise ValueError("拒绝跨板复用草稿")
        rev, draft = latest(con, scope)
        additional = manufacturing_issues(folder, current)
        if project.get("readback_run") == run_id:
            if any(issue not in project["issues"] for issue in additional):
                project["issues"].extend(
                    issue for issue in additional if issue not in project["issues"]
                )
                con.execute("UPDATE projects SET data=? WHERE scope=?", (dump(project), scope))
                event(
                    con,
                    scope,
                    rev,
                    "实读复查",
                    f"重开报告有 {len(additional)} 项待核",
                    [],
                    stage="制造复核",
                    status="待核",
                    run=run_id,
                    additional_issues=additional,
                )
            return dict(scope=scope, revision=rev, write_status=project["write_status"], removed=[])
        current["issues"].extend(additional)
        old = components(project)
        incoming = components(current)
        reconciled = {}
        removed = []
        for key, c in incoming.items():
            p = {k: c[k] for k in FIELDS}
            if key in old and c["uid"] == old[key]["uid"] and c["ref"] == old[key]["ref"]:
                original = draft["state"][key]
                p["locked"] = p["locked"] or original["locked"]
                if c["base"] == old[key]["base"] and not c["fixed"]:
                    p = original
            reconciled[key] = p
        removed = [
            k
            for k in old
            if k not in incoming
            or old[k]["ref"] != incoming[k]["ref"]
            or old[k]["uid"] != incoming[k]["uid"]
        ]

        # 换型、改网或删除后，只在旧版本保留当时的有效依据。
        def fingerprint(parts: dict[str, Row]) -> dict[str, Any]:
            return {
                c["ref"]: (
                    c["uid"],
                    c["name"],
                    c.get("value"),
                    sorted((p["pin"], p["net"]) for p in c["pads"]),
                )
                for c in parts.values()
                if c["id"].startswith("pcb:")
            }

        previous_parts = fingerprint(old)
        new_parts = fingerprint(incoming)
        for item in draft.get("evidence", []):
            if any(previous_parts.get(ref) != new_parts.get(ref) for ref in item.get("refs", [])):
                item.update(outdated=True, kind="待重新核对")
        draft["state"] = reconciled
        draft["selection"]["ids"] = [k for k in draft["selection"]["ids"] if k not in removed]
        for note in draft["notes"]:
            if set(note["ids"]) & set(removed):
                note.update(status="冲突", reason="改版移除或更换了关联对象，请核对原版本")
        by_ref = {c["ref"]: c["id"] for c in current["views"][0]["components"]}
        for d in check["diffs"]:
            ref = d["designator"]
            current["issues"].append(
                dict(
                    view="pcb",
                    ids=[by_ref[ref]] if ref in by_ref else [],
                    text=f"原生网表不一致 · {ref}.{d['pin']}",
                    reason=f"原理图 {d['schematic']}，PCB {d['pcb']}",
                )
            )
        project.update(current, readback_run=run_id)
        result = json.loads((folder / "result.json").read_text("utf8"))
        if result.get("reopened_zones"):
            actual = result["reopened_zones"]["zones"]
            project["constraints"] = [z["spec"] for z in actual]
            project["verified_zones"] = [
                dict(
                    view="pcb",
                    verified=True,
                    rect=z["box_mil"],
                    text=z["name"],
                    owner_designator=z["spec"].get("owner_designator"),
                )
                for z in actual
                if not any(d["text"] == z["name"] and d["view"] == "pcb" for d in draft["zones"])
            ]
        elif result.get("inherited_reserved_zones"):
            project["constraints"] = result["inherited_reserved_zones"]
        project["busy"] = False
        project["write_status"] = (
            "实读已核对" if result.get("ok") and check["passed"] else "已写入待核"
        )
        if project["write_status"] == "实读已核对":
            zones = (result.get("reopened_zones") or {}).get("zones", [])
            for note in draft["notes"]:
                if (
                    note["status"] == "草稿已修改"
                    and note.get("applied_revision")
                    and note.get("diff")
                    and all(_readback_matches(d, incoming, zones) for d in note["diff"])
                ):
                    note.update(status="已写回核实", verified_run=run_id)
        if not con.execute("SELECT 1 FROM snapshots WHERE scope=?", (scope,)).fetchone():
            con.execute(
                "INSERT INTO snapshots VALUES(?,?,?)",
                (scope, rev, dump(resolve(con, dict(scope=scope)))),
            )
        new = save_draft(con, scope, draft)
        con.execute("INSERT INTO snapshots VALUES(?,?,?)", (scope, new, dump(project)))
        con.execute(
            "UPDATE projects SET baseline=?,data=? WHERE scope=?",
            (project["baseline"], dump(project), scope),
        )
        removed_refs = sorted({old[k]["ref"] for k in removed})
        event(
            con,
            scope,
            new,
            "Skill",
            f"独立重开 · {check.get('pcb_pins', 0)} 个焊盘引脚 · {len(check['diffs'])} 处图板差异",
            [],
            STAGES[3],
            "完成" if check["passed"] else "待核",
            run=run_id,
            removed=removed_refs,
        )
        return dict(
            scope=scope, revision=new, write_status=project["write_status"], removed=removed_refs
        )
