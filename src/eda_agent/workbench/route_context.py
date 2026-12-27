"""网页电源占区与模型接力。只携带当前草稿的线索，不向布线规则写入前端推断。"""

from __future__ import annotations

from typing import Any

Row = dict[str, Any]


def territory(data: Any, power: Row) -> Row | None:
    if data is None:
        return None

    def count(value: Any) -> bool:
        return type(value) is int and 0 <= value <= 4_000_000

    fields = {"cells", "blocked", "contested"}
    if (
        not isinstance(data, dict)
        or set(data) != fields | {"pitch_mm", "counts"}
        or not all(count(data[k]) for k in fields)
        or data["contested"] > data["cells"]
        or type(data["pitch_mm"]) not in (int, float)
        or not 0 < data["pitch_mm"] <= 1000
        or not isinstance(data["counts"], list)
    ):
        raise ValueError("电源域栅格摘要无效，请刷新工作台")
    names = {d["net"] for d in power.get("domains", [])}
    total = shared = 0
    for row in data["counts"]:
        if (
            not isinstance(row, dict)
            or set(row) != {"net", "cells", "seeds", "contested"}
            or not isinstance(row["net"], str)
            or row["net"] not in names
            or not all(count(row[k]) for k in ("cells", "contested", "seeds"))
            or row["contested"] > data["contested"]
        ):
            raise ValueError("电源域与当前工程不符，请刷新工作台")
        names.remove(row["net"])
        total += row["cells"]
        shared += row["contested"]
    if total != data["cells"] or shared != 2 * data["contested"]:
        raise ValueError("电源占区与边界格数不一致")
    return dict(
        data,
        source="工作台双面投影",
        note="按供电脚推算的占区，争用格分别计入相邻两域。不能当作铜面、载流或真实回流依据",
    )


def route_task(route: Row | None, scope: str, rev: int, blocked: bool) -> Row | None:
    if not route:
        return None
    feedback = route.get("feedback", {})
    task: Row = dict(
        scope=scope,
        base_revision=rev,
        route_id=route.get("id"),
        revision=route.get("revision"),
        action="review",
    )
    if route.get("stale") or route.get("revision") != rev:
        return dict(task, action="stale", next="旧试布不能覆盖手改。需要比较时按新草稿重新试布")
    if route.get("status") == "running" or feedback.get("running"):
        return dict(task, action="running", next="本机仍在试布，暂不重复提交")
    if route.get("timeout") or route.get("status") == "failed":
        return dict(task, action="retry", next=route.get("detail", "结果不完整，不能选稿"))
    if blocked:
        return dict(task, action="hold", next="先处理已有候选或待核写入，不能直接改动")
    if feedback.get("requested"):
        task.update(
            action="route_feedback",
            next="结合 routing.handoff、territory 和重点网对比一至两稿。用 collaborate 的 route_feedback 复试，保留手调、锁定、机械位置。没有合适调整时说明冲突原因",
        )
    elif feedback.get("conflict"):
        task.update(action="conflict", next=feedback.get("summary"))
    elif feedback.get("comparisons"):
        task.update(action="compared", next=feedback.get("summary"))
    else:
        task["next"] = "当前试布可供审查，尚无待接手的优化请求"
    return task
