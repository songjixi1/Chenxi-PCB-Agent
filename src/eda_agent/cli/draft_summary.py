"""接续、复制指令与草稿反馈共用的模型摘要。保留决策输入，详细证据按原路径查。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

Row = dict[str, Any]


def _pick(item: Row, keys: str) -> Row:
    return {k: item[k] for k in keys.split() if k in item}


def _cases(rows: list[Row]) -> list[Row]:
    cases = []
    for row in rows:
        case = _pick(row, "name eligible refs delta_mm delta_vias delta_connected reason")
        d = row.get("diagnostic") or {}
        if d:
            case["diagnostic"] = _pick(
                d, "comparable preview_only before after restored lost watch_losses"
            )
        cases.append(case)
    return cases


def _route(r: Row, revision: int | None) -> Row:
    view = _pick(r, "id revision stale status detail timeout")
    if r.get("stale") or (revision is not None and r.get("revision") != revision):
        return dict(view, stale=True)
    view.update(
        _pick(
            r,
            (
                "connected total length_mm vias issues open stackup corners stitched trial_notes "
                "territory handoff sense_taps via_mil grid_mil seconds"
            ),
        )
    )
    feedback = r.get("feedback") or {}
    f = _pick(feedback, "requested running conflict selected focus summary")
    if feedback.get("comparisons"):
        f["comparisons"] = _cases(feedback["comparisons"])
    view["feedback"] = f
    return view


def _event(row: Row) -> Row:
    # 事件内嵌的是当时的试布快照，绝不能把该快照误认成当前试布。
    result = {k: v for k, v in row.items() if k != "route"}
    if row.get("route"):
        result["route"] = _pick(row["route"], "id status revision detail")
    return result


def _proposal(row: Row) -> Row:
    return _pick(row, "id actor base_revision route_id changes text")


def _active_design(result: Row, out: Row) -> None:
    selected = set((result.get("selection") or {}).get("ids", []))
    for note in out.get("todo", []):
        selected.update(note.get("ids", []))
    related = result.get("related") or []
    # 保留选区和待办的跨图板关联，电源域和候选关注件交给紧凑索引。
    refs = {p["ref"] for p in related if p["id"] in selected}
    if refs:
        out["related"] = [
            dict(
                _pick(p, "id ref module name pose"),
                pins=[
                    _pick(a, "pin name net xy") if a.get("net") else a for a in p.get("pins", [])
                ],
            )
            for p in related
            if p["ref"] in refs
        ]
    index = result.get("pcb_index") or {}
    task = (out.get("route_task") or {}).get("action")
    if not index or task != "route_feedback" or (out.get("routing") or {}).get("stale"):
        return
    rows = index["rows"]
    # 常见规模的板一次带够复试所需数据。大板限制首屏，仍能在同一回执查全板。
    if len(rows) <= 100 and sum(len(r[-1]) for r in rows) <= 500:
        out["pcb_index"] = index
    else:
        focus = {p["ref"] for p in related}
        subset = [r for r in rows if r[1] in focus][:32]
        out["pcb_index"] = dict(
            index, rows=subset, total=len(rows), omitted=len(rows) - len(subset)
        )


def draft_brief(result: Row, path: Path | None = None) -> Row:
    """仅改变投给模型的内容，不替换原始回执、推进读取游标或提交操作。"""
    if result.get("ok") is False:
        return result
    out = _pick(
        result,
        (
            "ok scope actor source project board board_id pcb_id baseline baseline_revision baseline_status "
            "base_revision revision copied_revision from_revision readback_run busy write_status draft_only "
            "route_task todo_by_view todo selection selected_refs pending_design_changes changes locked zones "
            "constraints issues summary report"
        ),
    )
    if path:
        out["full_result"] = str(path)
        out["expand"] = (
            "用 show --input-file 此回执，按 --field 展开详情，有 pcb_index 可按 --ref 或 --net 查板。"
        )
    else:
        out["expand"] = (
            "原读取命令加 --full 查详情。需保留同一次增量时，在首次读取时加 --output-file 新回执.json。"
        )
    if "notes" in result and "todo" not in out:
        # 协作回执还需要确认已处理的批注和理由，不能只留下一批待办。
        out["notes"] = result["notes"]
    if "manual" in result:
        out["manual"] = [_event(e) for e in result["manual"]]
    if result.get("latest_failure"):
        out["latest_failure"] = _event(result["latest_failure"])
    if "proposal" in result:
        out["proposal"] = _proposal(result["proposal"]) if result["proposal"] else None
    if "comparisons" in result:
        out["comparisons"] = _cases(result["comparisons"])
    if result.get("routing"):
        out["routing"] = _route(result["routing"], result.get("revision"))
    if "views" in result:
        out["views"] = [_pick(v, "id name unit count") for v in result["views"]]
    _active_design(result, out)
    return out
