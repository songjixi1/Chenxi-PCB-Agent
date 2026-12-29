"""低侧差分采样与可选窗口的直流方程。电阻及失调独立取端点，偏置和门限共用同一供电。"""

from __future__ import annotations

from math import isclose
from typing import Annotated, Any

import numpy as np
from numpy.typing import NDArray
from pydantic import BaseModel, ConfigDict, Field

Row = dict[str, Any]
Array = NDArray[np.float64]
Positive = Annotated[float, Field(gt=0)]
Offset = Annotated[float, Field(ge=0)]
Metric = dict[str, list[float]]


class Options(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        allow_inf_nan=False,
        str_min_length=1,
        str_strip_whitespace=True,
    )


class Channel(Options):
    amp: str
    buffer: str
    shunt: str
    adc: str | None = None
    window: list[str] | None = Field(default=None, min_length=2, max_length=2)


class Corners(Options):
    supply_v: list[Positive | None] | None = Field(default=None, max_length=2)
    amp_offset_v: Offset | None = None
    comparator_offset_v: Offset | None = None
    open_loop_gain: Positive | None = None


class Request(Options):
    basis: str
    supply_v: Positive
    channels: list[Any] = Field(min_length=1)
    peak_a: Positive | None = None
    corners: Corners | None = None
    limits: Metric = Field(default_factory=dict, min_length=1)
    archive_sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")


class Review(Exception):
    def __init__(self, code: str, detail: str):
        self.issue = dict(issue=code, detail=detail)
        super().__init__(detail)


def _dc(
    r: dict[str, Array],
    supply: float,
    peak: float | None,
    inverse_gain: float,
    buffer_offset: Array,
    amp_offset: Array,
    cmp_offset: Array,
) -> dict[str, Array]:
    # 分流低端与模拟地等电位。对两侧电阻独立计算，不假设失配后仍然是对称差分。
    mid = (supply * r["bottom"] / (r["top"] + r["bottom"]) + buffer_offset) / (1 + inverse_gain)
    noise = 1 + r["feedback"] / r["minus"]
    gain = noise / (1 + noise * inverse_gain)
    alpha = r["reference"] / (r["reference"] + r["plus"])
    input_zero = r["plus"] * mid / (r["reference"] + r["plus"])
    zero = gain * (input_zero + amp_offset)
    slope = alpha * gain * r["shunt"]
    y = dict(mid_v=mid, gain=alpha * gain, bias_v=zero, slope_v_per_a=slope)
    if peak is not None:
        dv = peak * r["shunt"] * alpha
        y.update(
            input_min_v=input_zero - dv,
            input_max_v=input_zero + dv,
            output_min_v=zero - peak * slope,
            output_max_v=zero + peak * slope,
        )
    if "high" in r:
        total = r["high"] + r["upper"] + r["lower"] + r["low"]
        y["high_v"] = supply * (1 - r["high"] / total)
        y["low_v"] = supply * r["low"] / total
        # 正负方向分别求极值，两个比较器的失调符号不代表联合概率或相关性。
        y["high_trip_a"] = (y["high_v"] + cmp_offset - zero) / slope
        y["low_trip_a"] = (y["low_v"] + cmp_offset - zero) / slope
        if peak is not None:
            y["high_margin_v"] = y["high_v"] + cmp_offset - y["output_max_v"]
            y["low_margin_v"] = y["output_min_v"] - y["low_v"] - cmp_offset
    if any(not np.isfinite(v).all() for v in y.values()):
        raise Review("INVALID_RANGE", "计算结果非有限数")
    return y


def calculate(req: Request, detail: Row) -> list[Row]:
    components = detail["resistors"]
    raw = {k: np.array([v["ohm"]], dtype=float) for k, v in components.items() if k != "series"}
    z = np.zeros(1)
    ideal = _dc(raw, req.supply_v, req.peak_a, 0, z, z, z)
    detail["nominal"] = {k: float(v[0]) for k, v in ideal.items()}
    points = [ideal]
    c = req.corners
    if c is None and "corners" in req.model_fields_set:
        raise Review("MISSING_INPUT", "角点配置为空")
    if c:
        # 角点缺证仅影响范围和依赖范围的判定，保留上面已算出的标称值。
        if not c.supply_v or len(c.supply_v) != 2 or None in c.supply_v:
            raise Review("MISSING_INPUT", "角点缺 supply_v 的上下界")
        if c.amp_offset_v is None:
            raise Review("MISSING_INPUT", "角点缺 amp_offset_v")
        if c.open_loop_gain is None:
            raise Review("MISSING_INPUT", "角点缺 open_loop_gain")
        supplies = [s for s in c.supply_v if s is not None]
        if not supplies[0] <= req.supply_v <= supplies[1]:
            raise Review("INVALID_RANGE", "供电上下界需包含标称电压")
        if "high" in raw and c.comparator_offset_v is None:
            raise Review("MISSING_INPUT", "窗口角点缺 comparator_offset_v")
        # 单向各种组合最多 11 只电阻和 3 个独立失调，各取两端。
        n = len(raw) + 2 + int("high" in raw)
        signs = np.where(np.arange(1 << n) & (1 << np.arange(n)[:, None]), 1.0, -1.0)
        perturbed: dict[str, Array] = {}
        for i, (k, x) in enumerate(raw.items()):
            tol = components[k]["tolerance_pct"]
            if tol is None:
                raise Review("MISSING_TOLERANCE", components[k]["ref"])
            perturbed[k] = x * (1 + signs[i] * tol / 100)
        points = []
        detail["corners"] = []
        for supply in sorted(set([req.supply_v, *supplies])):
            values = _dc(
                perturbed,
                supply,
                req.peak_a,
                1 / c.open_loop_gain,
                signs[len(raw)] * c.amp_offset_v,
                signs[len(raw) + 1] * c.amp_offset_v,
                signs[-1] * (c.comparator_offset_v or 0.0),
            )
            points.append(values)
            detail["corners"].append(
                dict(supply_v=supply, combinations=1 << n, ranges=_ranges([values]))
            )
    bounds = _ranges(points)
    detail["ranges"] = bounds
    flags = []
    for key, interval in req.limits.items():
        if key not in bounds or len(interval) != 2 or interval[0] > interval[1]:
            flags.append(dict(issue="INVALID_LIMIT", field=key, limit=interval))
        elif any(
            violates and not isclose(actual, target, rel_tol=1e-12)
            for actual, target, violates in [
                (bounds[key][0], interval[0], bounds[key][0] < interval[0]),
                (bounds[key][1], interval[1], bounds[key][1] > interval[1]),
            ]
        ):
            flags.append(
                dict(issue="LIMIT_EXCEEDED", field=key, actual=bounds[key], limit=interval)
            )
    return flags


def _ranges(points: list[dict[str, Array]]) -> Metric:
    return {
        k: [
            min(float(np.min(p[k], axis=None)) for p in points),
            max(float(np.max(p[k], axis=None)) for p in points),
        ]
        for k in points[0]
    }
