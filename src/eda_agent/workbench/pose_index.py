"""供模型一次读取草稿器件和焊盘坐标，不传递图元、飞线或同网邻接表。"""

from __future__ import annotations

import math
from typing import Any, TypeGuard

from .review import project_pin

Row = dict[str, Any]


def _number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _pose(row: Row) -> bool:
    return row.get("side") in ("Top", "Bottom") and all(
        _number(row.get(key)) for key in ("x", "y", "angle")
    )


def _rect(box: Any) -> TypeGuard[list[float] | tuple[float, ...]]:
    return (
        isinstance(box, (list, tuple))
        and len(box) == 4
        and all(map(_number, box))
        and box[0] <= box[2]
        and box[1] <= box[3]
    )


def _row(part: Row, pose: Row) -> list[Any]:
    base = part.get("base") or part
    known = isinstance(base, dict) and _pose(base) and _pose(pose)

    def xy(x: Any, y: Any) -> list[Any]:
        if not known or not _number(x) or not _number(y):
            return [None, None]
        result = []
        for v in project_pin([x, y], base, pose):
            n = round(v, 4)
            result.append(int(n) if n.is_integer() else n)
        return result

    # 与画布一致，先按换面镜像，再旋转到草稿姿态。原本体框只是轴对齐投影，
    # 不能作为试布避让、装配碰撞或板边检查的精确物理边界。
    box = part.get("box") or part.get("fp_box")
    projected = None
    if known and _rect(box):
        points = [xy(x, y) for x in (box[0], box[2]) for y in (box[1], box[3])]
        xs, ys = zip(*points, strict=True)
        projected = [min(xs), min(ys), max(xs), max(ys)]
    pins = [
        [pad.get("pin"), pad.get("net"), *xy(pad.get("x"), pad.get("y"))]
        for pad in part.get("pads") or []
        if isinstance(pad, dict)
    ]
    return [
        part["id"],
        part.get("ref"),
        *(pose.get(k) if _number(pose.get(k)) else None for k in ("x", "y", "angle")),
        pose.get("side"),
        pose.get("locked"),
        part.get("fixed"),
        projected,
        pins,
    ]


def pose_index(project: Row, draft: Row) -> Row:
    """只投影 PCB。老草稿缺少位姿或图元时，坐标未知保留为空。"""
    view: Row = next((v for v in project.get("views") or [] if v.get("id") == "pcb"), {})
    state = draft.get("state") or {}
    rows = []
    for part in view.get("components") or []:
        if not part.get("id"):
            continue
        pose = state.get(part["id"])
        rows.append(_row(part, pose if isinstance(pose, dict) else {}))
    bbox = view.get("bbox")
    return dict(
        unit=view.get("unit") or "mil",
        bounds=list(bbox) if _rect(bbox) else None,
        columns=["id", "ref", "x", "y", "angle", "side", "locked", "fixed", "box", "pins"],
        pin_columns=["pin", "net", "x", "y"],
        rows=rows,
        note="当前草稿绝对坐标，Y 向上。框为视图投影 [左,下,右,上]，仅供定位。复试还须保留未写入的手调。",
    )
