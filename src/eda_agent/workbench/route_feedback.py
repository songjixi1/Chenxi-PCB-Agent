"""试布结果交给原对话。模型选择位姿，宿主按相同规则复试，最多形成一份可撤销的草稿建议。"""

from __future__ import annotations

import json
import secrets
import sqlite3
from copy import deepcopy
from pathlib import Path
from time import time
from typing import Any

from eda_agent.eda_adapter.schematic_organizer import _load_snapshot
from eda_agent.pcb_organizer.router_profiles import resolve_router
from eda_agent.pcb_organizer.trial_run import run_trials

from .review import metrics, route_snapshot
from .route_decision import decide
from .routing import Routing, _last, _request, summarize_case
from .store import (
    apply_changes,
    dump,
    edit,
    event,
    latest,
    pending,
    resolve,
    transaction,
    uncommitted,
)

Row = dict[str, Any]


def _current(
    con: sqlite3.Connection, api: Routing, revision: int, key: str
) -> tuple[Row, Row, Row]:
    project = resolve(con, dict(scope=api.scope))
    rev, draft = latest(con, api.scope)
    last = _last(con, api.scope)
    if (
        not last
        or type(revision) is not int
        or rev != revision
        or last["revision"] != rev
        or key != last["id"]
    ):
        raise ValueError("草稿或试布任务已变化，请按新版本重新试布")
    route = route_snapshot(last, rev)
    if (
        route["status"] not in ("done", "warning")
        or "feedback" not in route
        or route.get("timeout")
    ):
        raise ValueError("请先完成当前版本的有效试布")
    if pending(con, api.scope):
        raise ValueError("已有布局候选，请先处理")
    _request(project, draft, {})
    if _load_snapshot(Path(project["source"])).archive_sha256 != project["baseline"]:
        raise ValueError("工程基线有变，需重新实读")
    return project, draft, route


def _notify(
    con: sqlite3.Connection, scope: str, route: Row, text: str, actor: str, status: str
) -> None:
    event(con, scope, route["revision"], actor, text, [], "布局复试", status, route=route)


def request_feedback(api: Routing, data: Row) -> Row:
    with transaction(api.home) as con:
        _, _, route = _current(con, api, data["base_revision"], data["route_id"])
        feedback = route["feedback"]
        if not feedback.get("requested") and not feedback.get("running"):
            feedback.update(requested=True)
            feedback.pop("summary", None)
            _notify(
                con,
                api.scope,
                route,
                "已请求 AI 根据试布优化布局，等待对话接续",
                "网页",
                "等待用户",
            )
        return dict(ok=True, route=route)


def _candidate(project: Row, draft: Row, plan: Row) -> tuple[Row, list[str], list[str]]:
    if not isinstance(plan, dict) or set(plan) != {"name", "changes"}:
        raise ValueError("每个候选需提供名称和 PCB 位姿修改")
    changes = plan["changes"]
    if not isinstance(changes, list) or not changes or not isinstance(plan["name"], str):
        raise ValueError("候选没有可复试的修改")
    parts = {p["id"]: p for p in project["views"][0]["components"]}
    protected = {p["id"] for p in uncommitted(project, draft)}
    refs = []
    for change in changes:
        if (
            not isinstance(change, dict)
            or set(change) - {"id", "x", "y", "angle"}
            or not isinstance(change.get("id"), str)
            or change["id"] not in parts
        ):
            raise ValueError("复试只允许用 PCB 器件 id 调整坐标和角度")
        key = change["id"]
        if key in protected or draft["state"][key]["locked"] or parts[key]["fixed"]:
            raise ValueError(f"{parts[key]['ref']} 已锁定、固定或有未写入手调，保留当前位姿")
        refs.append(parts[key]["ref"])
    moved = deepcopy(draft)
    apply_changes(project, moved, changes, manual=False)
    if moved == draft:
        raise ValueError("候选与当前草稿没有位姿差异")
    poses = _request(project, moved, {})["cases"][0]["poses"]
    baseline = {p["key"]: p["after_mm"] for p in metrics(project, draft)}
    worse = [
        p["text"] + " 距离增加"
        for p in metrics(project, moved)
        if p["after_mm"] > baseline[p["key"]] + 0.05
    ]
    return dict(name=plan["name"], poses=poses), worse, refs


def compare_layouts(home: Path, data: Row) -> Row:
    """调用期间释放数据库锁。并发编辑、另一批试布或基线重开都使旧建议失效。"""
    if (
        not isinstance(data.get("scope"), str)
        or not data["scope"]
        or set(data)
        - {
            "scope",
            "base_revision",
            "actor",
            "route_feedback",
        }
    ):
        raise ValueError("请单独提交带 scope 和 base_revision 的布局复试请求")
    opt = data["route_feedback"]
    if isinstance(opt, dict) and set(opt) == {"route_id", "conflict"}:
        reason = opt["conflict"]
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 1200:
            raise ValueError("请给出本次保留原稿的具体原因")
        api = Routing(home, data["scope"])
        rev = data.get("base_revision", 0)
        with transaction(home) as con:
            _, _, route = _current(con, api, rev, opt["route_id"])
            feedback = route["feedback"]
            if not feedback.get("requested") or feedback.get("running"):
                raise ValueError("当前没有待处理的布局复试请求")
            summary = "保留当前草稿。" + reason.strip()
            feedback.update(requested=False, conflict=reason.strip(), summary=summary)
            _notify(con, api.scope, route, summary, str(data.get("actor") or "模型"), "冲突")
            return dict(ok=True, scope=api.scope, revision=rev, proposal=None, summary=summary)
    if not isinstance(opt, dict) or set(opt) - {"route_id", "text", "candidates", "watch_nets"}:
        raise ValueError("仅接受已知试布、依据、重点网与候选布局")
    key, text = opt.get("route_id"), opt.get("text")
    plans, watch = opt.get("candidates"), opt.get("watch_nets", [])
    if (
        not isinstance(key, str)
        or not isinstance(text, str)
        or not text.strip()
        or not isinstance(plans, list)
        or not 1 <= len(plans) <= 2
        or not isinstance(watch, list)
        or not all(isinstance(n, str) and n for n in watch)
    ):
        raise ValueError("请给出对应任务、调整依据和一至两份候选")
    api = Routing(home, data["scope"])
    actor = str(data.get("actor") or "模型")
    rev = data.get("base_revision", 0)
    job = secrets.token_hex(12)
    output = api._file(job)
    with transaction(home) as con:
        project, draft, route = _current(con, api, rev, key)
        if route["feedback"].get("running"):
            raise ValueError("该版本已有布局复试正在进行")
        base_file = api._file(key)
        saved = json.loads(base_file.read_text("utf-8"))
        index = route.get("case_index", 0)
        old = saved["cases"][index]
        if old["input_id"] != route["input_id"] or old["source_sha256"] != project["baseline"]:
            raise ValueError("试布记录与当前基线不符")
        profile = resolve_router(home, route["router"])
        req = _request(project, draft, saved["budget"])
        req["cases"][0]["reuse"] = str(base_file.with_suffix(".trial") / str(index))
        alternatives = [_candidate(project, draft, p) for p in plans]
        req["cases"].extend(c[0] for c in alternatives)
        req.update(
            rules=saved["rules"],
            priority_groups=saved["priority_groups"],
            power_nets=saved.get("power_nets", []),
            ground_plane=saved["ground_plane"],
            watch_nets=saved["watch_nets"],
        )
        valid_nets = set(old["report"]["per_net"])
        if not set(watch) <= valid_nets:
            raise ValueError("指定的重点网不存在或未参与试布")
        protected = {r["net"] for r in route["widths"] if r["priority"] <= 3} & valid_nets
        route["feedback"].update(
            running=True, job=job, deadline=time() + len(plans) * (route["seconds"] + 60) + 180
        )
        route["feedback"].pop("summary", None)
        _notify(con, api.scope, route, "复核原试布并比较候选 · " + text[:140], actor, "进行中")

    try:
        run_trials(
            req,
            profile,
            output,
            expected_source=(project["baseline"], project["pcb_id"]),
            sense_taps=route.get("sense_taps"),
            bridge_plan=route,
        )
        cases = json.loads(output.read_text("utf-8"))["cases"]
        base = cases[0]
        if (
            not base["replayed"]
            or base["input_id"] != route["input_id"]
            or base["report"] != old["report"]
        ):
            raise ValueError("试布基线的复核结果已变化，取消对比")
        comparisons = []
        for case, (_, worse, refs) in zip(cases[1:], alternatives, strict=True):
            decision = decide(base, case, protected | set(watch), worse)
            comparisons.append(dict(name=case["name"], refs=refs, **decision))
        candidates = [i for i, c in enumerate(comparisons) if c["eligible"]]
        chosen = min(
            candidates,
            key=lambda i: (comparisons[i]["delta_vias"], comparisons[i]["delta_mm"]),
            default=None,
        )
        accepted = None
        if chosen is not None:
            decision = comparisons[chosen]
            after = cases[chosen + 1]["report"]
            summary = (
                f"{decision['name']} · {'、'.join(decision['refs'])} · 连通 {route['connected']} → {after['connected_nets']}"
                f" / {route['total']}，走线 {route['length_mm']:.2f} → {after['length_mm']:.2f} mm，"
                f"过孔 {route['vias']} → {after['vias']}。{decision['reason']}。仅候选，未写入原板"
            )
            accepted = dict(route, id=job, territory=None)
            accepted.update(
                summarize_case(output, chosen + 1, cases[chosen + 1], project, route["widths"])
            )
        else:
            summary = "保留当前草稿。" + "。".join(
                c["name"] + " · " + c["reason"] for c in comparisons
            )
        with transaction(home) as con:
            current, _, snapshot = _current(con, api, rev, key)
            f = snapshot["feedback"]
            if f.get("job") != job or not f.get("running"):
                raise ValueError("本次复试已失效")
            proposal = None
            if accepted is not None and chosen is not None:
                result = edit(
                    con,
                    current,
                    dict(
                        scope=api.scope,
                        base_revision=rev,
                        actor=actor,
                        changes=plans[chosen]["changes"],
                        propose=True,
                        text=text.strip() + "。" + summary,
                    ),
                )
                proposal = result["proposal"]
                proposal.update(route_id=key, trial=accepted)
                con.execute(
                    "UPDATE pcb_proposals SET proposal=? WHERE scope=?", (dump(proposal), api.scope)
                )
            f.update(
                running=False,
                requested=False,
                summary=summary,
                selected=chosen,
                comparisons=[{k: v for k, v in c.items() if k != "changes"} for c in comparisons],
            )
            _notify(con, api.scope, snapshot, summary, actor, "完成" if accepted else "待核")
            return dict(
                ok=True,
                scope=api.scope,
                revision=rev,
                proposal=proposal,
                comparisons=comparisons,
                summary=summary,
                report=str(output),
            )
    except Exception as exc:
        with transaction(home) as con:
            last = _last(con, api.scope)
            msg = "复试未生成建议，保留草稿 · " + str(exc)[:220]
            if last and last["id"] == key and last["feedback"].get("job") == job:
                last["feedback"].update(running=False, summary=msg)
                _notify(con, api.scope, last, msg, actor, "失败")
            else:
                event(con, api.scope, rev, actor, msg, [], "布局复试", "失败")
        raise
