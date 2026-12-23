"""布局目标的工程容差与只读基线的严格比对。位置使用平面欧氏距离。"""

from __future__ import annotations

import json
import math
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from eda_agent.pcb_organizer.layout_preview import _is_connector_part, _is_mounting_part

Row = dict[str, Any]
STRICT = 1e-9
AXES = ("x_mil", "y_mil", "angle_deg")


class PlacementLimit(BaseModel):
    """额外机械要求，只可收紧获准移动件的回读上限。"""

    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    position_mil: float = Field(default=2.0, ge=0, le=2)
    angle_deg: float = Field(default=0.1, ge=0, le=0.1)
    required_angle_deg: float | None = Field(default=None, ge=0, lt=360)


class Mismatch(ValueError):
    def __init__(self, detail: Row) -> None:
        self.diagnostic = detail
        super().__init__(
            f"{detail['stage']} {detail['component']} 位姿或基线的 {detail['field']} 不符，"
            f"预期 {detail['expected']}，实读 {detail['actual']}"
        )


def diagnostic(exc: BaseException) -> Row:
    if isinstance(exc, Mismatch):
        return exc.diagnostic
    # 适配器的脚本异常可能被客户端包装，保留结构化实读，不依赖自然语言分词。
    marker = "EDA_DIFF="
    if marker in str(exc):
        try:
            data, _ = json.JSONDecoder().raw_decode(str(exc).split(marker, 1)[1])
            return {k: data[k] for k in ("stage", "component", "field", "expected", "actual")}
        except (ValueError, TypeError, KeyError):
            pass
    return {}


def limits(part: Row, options: Row, *, silk: bool = False) -> Row:
    """仅给获批移动生成限值。硬定位、刚性组、固定角度按精确目标复核。"""
    meta = {**part, "des": ""}
    mechanical = (
        _is_connector_part(meta)
        or _is_mounting_part(meta)
        or part.get("kind") in ("mounting_hole", "connector")
        or bool(part.get("holes") and not part.get("pads"))
        or part["des"] in (options.get("edge_preferences") or {})
    )
    reason = "位号丝印" if silk else "接插件或安装定位" if mechanical else "普通器件"
    distance = 1.0 if mechanical and not silk else 2.0
    angle = 0.1
    if not silk:
        for c in options.get("layout_constraints") or ():
            refs = [
                c.get("designator"),
                c.get("reference"),
                c.get("ref_designator"),
                *(c.get("members") or []),
            ]
            if part["des"] in refs and c.get("priority", "hard") == "hard":
                distance = angle = STRICT
                reason = "显式硬约束"
    if not silk and part["des"] in (options.get("readback_limits") or {}):
        explicit = PlacementLimit.model_validate(options["readback_limits"][part["des"]])
        distance = min(distance, explicit.position_mil)
        angle = min(angle, explicit.angle_deg)
        reason += "，叠加指定机械上限"
    return dict(position_mil=distance, angle_deg=angle, source=reason)


def compare(
    stage: str, component: str, expected: Row, actual: Row, policy: Row | None = None
) -> Row:
    """位置按圆形边界，角度按最短弧。十进制相减避免 359.9° 在边界外误判。"""

    def fail(field: str, want: Any, got: Any) -> Row:
        return dict(stage=stage, component=component, field=field, expected=want, actual=got)

    for k, v in expected.items():
        if k not in AXES and (type(actual.get(k)) is not type(v) or actual.get(k) != v):
            return fail(k, v, actual.get(k))
    for k in AXES:
        for row in (expected, actual):
            if type(row.get(k)) not in (int, float) or not math.isfinite(row[k]):
                return fail(k, str(expected.get(k)), str(actual.get(k)))
    x, y, a = (Decimal(str(actual[k])) - Decimal(str(expected[k])) for k in AXES)
    pos = Decimal(str(policy["position_mil"] if policy else STRICT))
    angle = Decimal(str(policy["angle_deg"] if policy else STRICT))
    if x * x + y * y > pos * pos if policy else max(abs(x), abs(y)) > pos:
        k = "x_mil" if abs(x) >= abs(y) else "y_mil"
        return dict(
            fail(k, expected[k], actual[k]), distance_mil=math.hypot(x, y), limit_mil=float(pos)
        )
    if abs(a.remainder_near(Decimal(360))) > angle:
        return dict(
            fail("angle_deg", expected["angle_deg"], actual["angle_deg"]), limit_deg=float(angle)
        )
    return {}
