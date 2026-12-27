"""固定实读焊盘对，比较同一对端点。进度只汇总已经发生的操作。"""

from __future__ import annotations

from collections import defaultdict
from math import dist
from time import time
from typing import Any

from eda_agent.pcb_organizer.electrical_layout_audit import audit_electrical_layout
from eda_agent.pcb_organizer.generic_board import rot_pt

Row = dict[str, Any]


def route_snapshot(route: Row, revision: int) -> Row:
    """服务中断后按原任务期限释放入口，历史事件保留原样。"""
    current = dict(route, stale=route["revision"] != revision)
    feedback = current.get("feedback", {})
    if current["stale"] and feedback:
        current["feedback"] = dict(
            feedback, running=False, requested=False, summary="旧版试布，需按当前草稿重算"
        )
    elif feedback.get("running") and time() >= feedback["deadline"]:
        current["feedback"] = dict(feedback, running=False, summary="复试中断，保留当前草稿")
    if current["status"] == "running" and time() >= current["deadline"]:
        current.update(status="failed", stage="试布中断", detail="上次任务未返回，结果作废")
    return current


def review_pairs(board: Row, parts: list[Row]) -> list[Row]:
    """先在原始位姿匹配一次，避免移动后自动改选目标造成距离虚降。"""
    report = audit_electrical_layout(board)
    pins: dict[str, list[tuple[Row, Row]]] = defaultdict(list)
    for c in parts:
        for pad in c["pads"]:
            pins[f"{c['ref']}.{pad['pin']}"].append((c, pad))
    pairs: dict[str, Row] = {}

    def add(left: str, right: str, net: str, label: str) -> None:
        if not net or len(pins[left]) != 1 or len(pins[right]) != 1:
            return
        ends = [pins[left][0], pins[right][0]]
        if any(p["net"] != net for c, p in ends):
            return
        key = "|".join([net, *sorted((left, right))])
        pairs.setdefault(
            key,
            dict(
                key=key,
                net=net,
                label=label,
                names=[left, right],
                refs=[c["ref"] for c, p in ends],
                ids=[c["id"] for c, p in ends],
                original=[[p["x"], p["y"]] for c, p in ends],
            ),
        )

    by_ref = {c["ref"]: c for c in parts}
    for check in report["decoupling_checks"]:
        label = "旁路" if check["role"] == "DECOUPLING" else "储能"
        add(check["cap_pwr_pad"], check["target_ic_pad"], check["net"], label + "供电")
        ground = check.get("target_ic_gnd_pad")
        if ground and len(pins[ground]) == 1:
            net = pins[ground][0][1]["net"]
            ref = check["capacitor"]
            matches = [p["pin"] for p in by_ref[ref]["pads"] if p["net"] == net]
            if len(matches) == 1:
                add(f"{ref}.{matches[0]}", ground, net, label + "接地")
    for local in report["critical_local_nets"]:
        for d in local["pairs"]:
            add(d["from_pad"], d["to_pad"], local["net"], "局部网络")
    return list(pairs.values())


def project_pin(point: list[float], base: Row, pose: Row) -> list[float]:
    mirror = pose["side"] != base["side"]
    angle = pose["angle"] + (1 if mirror else -1) * base["angle"]
    dx, dy = rot_pt(point[0] - base["x"], (point[1] - base["y"]) * (-1 if mirror else 1), angle)
    return [pose["x"] + dx, pose["y"] + dy]


def metrics(project: Row, draft: Row, proposal: Row | None = None) -> list[Row]:
    base = {p["id"]: p["base"] for p in project["views"][0]["components"]}
    poses = draft["state"].copy()
    if proposal:
        for change in proposal["changes"]:
            k = change["id"]
            poses[k] = {**poses[k], **change}
    result = []
    for pair in project.get("review_pairs", []):
        ids, refs, original = pair["ids"], pair["refs"], pair["original"]
        points = [project_pin(pt, base[k], poses[k]) for k, pt in zip(ids, original, strict=True)]
        before = round(dist(*original) * 0.0254, 3)
        after = round(dist(*points) * 0.0254, 3)
        sources = [
            e["source"]
            for e in draft.get("evidence", [])
            if set(e.get("refs", [])) & set(refs) and not e.get("outdated")
        ]
        result.append(
            dict(
                view="pcb",
                key=pair["key"],
                ids=ids,
                refs=refs,
                pins=points,
                text=pair["label"] + " · " + " ↔ ".join(pair["names"]),
                reason="实读基线固定同网焊盘对，按板面投影量中心距。变化提示需复核，不代表走线长度或硬性限值。",
                net=pair["net"],
                before_mm=before,
                after_mm=after,
                regressed=after > before,
                source="、".join(dict.fromkeys(sources)) or "工程实读 · 逐脚网络与焊盘坐标",
            )
        )
    return sorted(result, key=lambda m: (not m["regressed"], -abs(m["after_mm"] - m["before_mm"])))


def _note_event(e: Row) -> bool:
    """旧草稿事件只有摘要，新事件另存批注编号。"""
    return (
        bool(e.get("note_ids"))
        or e["status"] in {"处理中", "待处理", "已处理"}
        or (
            "changes" in e
            and (
                e["text"].startswith(("处理中 ·", "已处理 ·", "冲突 ·", "待处理 ·"))
                or "批注 · " in e["text"]
            )
        )
    )


def _operation(events: list[Row], last: Row) -> Row:
    node: Row = {
        k: last[k]
        for k in ("stage", "text", "ids", "time", "run", "status", "revision", "done", "total")
        if k in last
    }
    # 只连续计算同一版同一操作的失败重试。已成功的另一轮调用不累计。
    attempts = 0
    label = last.get("action") or last["text"].split(" · ")[0]
    for e in reversed(events):
        if e["stage"] != last["stage"] or (e.get("action") or e["text"].split(" · ")[0]) != label:
            break
        if e is not last and e["status"] == "完成":
            break
        if e["status"] == "进行中":
            attempts += 1
    if attempts > 1:
        node["attempt"] = attempts
    return node


def progress(
    project: Row, draft: Row, events: list[Row], changed: list[Row], *, revision: int | None = None
) -> list[Row]:
    """当前操作与未结风险分别展示。完整事件和原板重开记录仍供回看。"""
    if revision is None:
        revision = max((e.get("revision", 0) for e in events), default=0)
    current = [
        e
        for e in events
        if e.get("revision", revision) == revision and not e["text"].startswith("已读取至 v")
    ]
    last = current[-1] if current else None
    nodes: list[Row] = []
    notes = draft.get("notes", [])
    todo = [n for n in notes if n["status"] != "已处理"]
    handling = next((n for n in todo if n["status"] == "处理中"), None)
    note_task = bool(last and notes and _note_event(last))
    if last and not note_task:
        nodes.append(_operation(current, last))
        if last.get("route") and last["stage"] == "布局复试":
            feedback = route_snapshot(last["route"], revision).get("feedback", {})
            if last["status"] == "进行中" and not feedback.get("running"):
                nodes[-1].update(status="失败", text="复试中断，保留当前草稿")
        elif last.get("route"):
            route = route_snapshot(last["route"], revision)
            nodes[-1]["label"] = "布线 · " + route["stage"]
            if route["status"] == "failed":
                nodes[-1].update(status="失败", text=route["detail"])
                nodes[-1].pop("done", None)
                nodes[-1].pop("total", None)
            else:
                nodes[-1]["meter"] = "试布步骤" if last["status"] == "进行中" else "已连通网络"
                if route.get("batch"):
                    nodes[-1]["meter"] = "本轮已尝试网络"
    write = next((e for e in reversed(current) if e["stage"] == "保存重开"), None)
    uncertain = project.get("write_status") in {
        "已写入待核",
        "结果待核",
        "写入状态待核",
        "已写入待复核",
    }
    writing = bool(project.get("busy") or uncertain)
    if writing:
        nodes = [n for n in nodes if n["stage"] != "保存重开"]
        writing_node = _operation(current, write) if write else dict(stage="保存重开")
        if uncertain or writing_node.get("status") != "进行中":
            writing_node.update(status="待核", text="写入结果待核，请先核对原板，勿重复写入")
        nodes.append(writing_node)
    elif nodes and nodes[-1]["stage"] == "保存重开" and nodes[-1]["status"] == "完成":
        # 保存事件先落在旧版本。重开后的核对结果以新实读快照为准。
        nodes[-1].update(status="待核", text="保存操作已返回，核对结果见独立重开记录")
    elif (
        last
        and last.get("run")
        and last.get("run") == project.get("readback_run")
        and last["text"].startswith("独立重开")
        and last["status"] == "完成"
        and project.get("write_status") == "实读已核对"
        and not changed
        and not draft.get("zones")
    ):
        # 仅当本版确为该次保存后的新快照，才把前一版同回执的保存列为本次操作。
        saved = next(
            (
                e
                for e in reversed(events)
                if e.get("run") == last["run"]
                and e["stage"] == "保存重开"
                and e["status"] == "完成"
            ),
            None,
        )
        if saved:
            nodes.insert(0, _operation([saved], saved))
    if notes and (note_task or todo):
        focus = (
            handling
            or next((n for n in todo if n["status"] == "冲突"), None)
            or (todo[-1] if todo else notes[-1])
        )
        status = focus["status"] if todo else "完成"
        message = focus.get("reason") or focus["text"]
        if not todo:
            message = "本轮批注已处理，查看处理结果与未核事项"
        node = dict(
            stage="批注",
            status=status,
            ids=focus["ids"],
            text=message,
            done=len(notes) - len(todo),
            total=len(notes),
            revision=revision,
        )
        if last and note_task:
            node["time"] = last.get("time")
        nodes.append(node)
    # 批注可以包含耗时的工具操作。当前操作唯一，父项只保留真实计数。
    focal = next((n for n in nodes if n["stage"] == "保存重开" and writing), None)
    if not focal:
        focal = next(
            (
                n
                for n in nodes
                if n["status"] in ("进行中", "等待客户端", "等待用户", "失败", "待核", "冲突")
            ),
            None,
        )
    if not focal:
        focal = next((n for n in nodes if n["status"] == "处理中"), None)
    if not focal and nodes:
        focal = next((n for n in reversed(nodes) if n["stage"] != "批注"), nodes[-1])
    for n in nodes:
        n["current"] = n is focal
        if n is not focal and n["status"] in ("进行中", "处理中"):
            n["status"] = "等待" if n["stage"] == "批注" else "待核"
    if changed or draft.get("zones"):
        nodes.append(
            dict(
                stage="设计复核",
                kind="check",
                status="待核",
                text=f"草稿位姿或锁定变化 {len(changed)} 项，预留区 {len(draft.get('zones', []))} 项，正式应用前须核对",
                ids=[d["id"] for d in changed],
            )
        )
    if project.get("issues"):
        nodes.append(
            dict(
                stage="制造复核",
                kind="check",
                status="待核",
                text=f"原板实读有 {len(project['issues'])} 项待核",
                ids=project["issues"][0].get("ids", []),
            )
        )
    return nodes
