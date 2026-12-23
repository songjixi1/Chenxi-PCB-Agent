"""初排约束。输入与修复建议使用 mm，内部沿用板框的 mil 和逆时针角度。"""

from __future__ import annotations

import math
from collections import Counter
from itertools import pairwise
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import generic_board as geo
from .board_outline import Box, Point, box_inside_outline, box_inside_rounded_rect, from_outline
from .constraint_graph import (
    ModuleConstraintGraph,
    _conflicts,
    adapt_module_placement,
    component_box,
    extract_module_ccg,
    pad_span_mil,
)

Row = dict[str, Any]
Pose = tuple[float, float, float]
Poses = dict[str, Pose]
Priority = Literal["hard", "strong", "soft"]
Rotation = Literal[0, 90, 180, 270]
Name = Annotated[str, Field(min_length=1, pattern=r"\S")]
MM = 0.0254
# 仅用于相切位置，避免浮点抵消使净距略低于硬门槛。
_EPS = 1e-6
_ORDER = ("anchor", "array", "group_transform", "relative", "align")
_PRIORITY = ("hard", "strong", "soft")


class _Constraint(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    priority: Priority = "hard"

    @field_validator("rotation", mode="before", check_fields=False)
    @classmethod
    def _integer_angle(cls, value: Any) -> Any:
        if value is not None and type(value) is not int:
            raise ValueError("旋转角度必须是整数")
        return value


class _Position(_Constraint):
    x_mm: float | None = None
    y_mm: float | None = None

    @model_validator(mode="after")
    def _point(self) -> Self:
        point = getattr(self, "target", getattr(self, "anchor", None)) == "point"
        if (self.x_mm is not None) != point or (self.y_mm is not None) != point:
            raise ValueError("仅 point 需要且必须同时给出 x_mm 和 y_mm")
        return self


class _Members(_Constraint):
    members: list[Name] = Field(min_length=2, json_schema_extra={"uniqueItems": True})

    @field_validator("members")
    @classmethod
    def _unique(cls, members: list[str]) -> list[str]:
        if len(set(members)) != len(members):
            raise ValueError("成员位号重复")
        return members


class AnchorConstraint(_Position):
    kind: Literal["anchor"]
    designator: Name
    target: Literal[
        "top_left",
        "top_right",
        "bottom_left",
        "bottom_right",
        "top_edge",
        "bottom_edge",
        "left_edge",
        "right_edge",
        "center",
        "point",
    ]
    offset_mm: float = Field(0.0, ge=0)
    offset_x_mm: float | None = Field(None, ge=0)
    offset_y_mm: float | None = Field(None, ge=0)
    rotation: Rotation | None = None


class ArrayConstraint(_Members, _Position):
    kind: Literal["array"]
    axis: Literal["x", "y"] = "x"
    pitch_mm: float | None = Field(None, gt=0)
    align: Literal["start", "center", "end"] = "center"
    anchor: Literal["top_edge", "bottom_edge", "left_edge", "right_edge", "center", "point"] = (
        "center"
    )
    offset_mm: float = Field(0.0, ge=0)
    rotation: Rotation | None = None


class RelativeConstraint(_Constraint):
    kind: Literal["relative"]
    priority: Priority = "strong"
    designator: Name
    ref_designator: Name
    direction: (
        Literal["north", "south", "east", "west", "above", "below", "left", "right"] | None
    ) = None
    gap_mm: float = Field(1.5, ge=0)
    dx_mm: float | None = None
    dy_mm: float | None = None
    rotation: Rotation | None = None

    @model_validator(mode="after")
    def _relative(self) -> Self:
        if self.designator == self.ref_designator:
            raise ValueError("相对位置不能自引用")
        if self.direction is None and self.dx_mm is None and self.dy_mm is None:
            raise ValueError("需要方向或中心偏移")
        return self


class AlignConstraint(_Members):
    kind: Literal["align"]
    priority: Priority = "soft"
    axis: Literal["x", "y"]
    reference: Name | None = None
    edge: Literal["center", "min", "max"] = "center"


class RegionFit(BaseModel):
    """以已恢复到当前宿主的模块为基线，按板框左下角的相对毫米坐标限定空间。"""

    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    mode: Literal["RIGID", "ELASTIC"] = "RIGID"
    bounds_mm: list[float] = Field(min_length=4, max_length=4, description="左、下、右、上")
    anchor_mm: list[float] | None = Field(None, min_length=2, max_length=2)

    @model_validator(mode="after")
    def _valid_bounds(self) -> Self:
        left, bottom, right, top = self.bounds_mm
        if left >= right or bottom >= top:
            raise ValueError("适配区域必须具有正宽度和高度")
        return self


class GroupTransformConstraint(_Members, _Position):
    kind: Literal["group_transform"]
    priority: Priority = "strong"
    target: (
        Literal[
            "top_left",
            "top_right",
            "bottom_left",
            "bottom_right",
            "north",
            "south",
            "east",
            "west",
            "center",
            "point",
        ]
        | None
    ) = None
    dx_mm: float = 0.0
    dy_mm: float = 0.0
    rotation: Rotation = 0
    fit: RegionFit | None = None

    @model_validator(mode="after")
    def _fit_options(self) -> Self:
        if self.fit:
            if self.target is not None or self.dx_mm or self.dy_mm:
                raise ValueError("适配区域不能与其他平移目标混用")
            if "priority" in self.model_fields_set and self.priority != "hard":
                raise ValueError("模块适配须声明为硬约束，禁止静默解散模块")
            self.priority = "hard"
        return self


LayoutConstraint = Annotated[
    AnchorConstraint
    | ArrayConstraint
    | RelativeConstraint
    | AlignConstraint
    | GroupTransformConstraint,
    Field(discriminator="kind"),
]


def _center(box: Box) -> Point:
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


def _half(box: Box, axis: int) -> float:
    return (box[axis + 2] - box[axis]) / 2


def _envelope(boxes: list[Box]) -> Box:
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def _shift(poses: Poses, dx: float, dy: float) -> Poses:
    return {d: (x + dx, y + dy, a) for d, (x, y, a) in poses.items()}


def _source(part: Row) -> Pose:
    return part["x"], part["y"], geo.norm_angle(part["ang"])


def _sides(target: str) -> tuple[int, int]:
    return (
        1
        if "right" in target or target == "east"
        else -1
        if "left" in target or target == "west"
        else 0,
        1
        if "top" in target or target == "north"
        else -1
        if "bottom" in target or target == "south"
        else 0,
    )


class ConstraintSolver:
    """每条约束原子提交。已接受的位姿供后续依赖和普通布局共同避障。"""

    def __init__(
        self,
        board: Row,
        constraints: list[LayoutConstraint],
        fixed: Poses,
        margin: float,
        gap: float,
        *,
        relax: set[int] | None = None,
        advisory: bool = False,
    ):
        self.advisory = advisory
        self.board = board
        self.parts = {p["des"]: p for p in board["components"]}
        self.spec = from_outline(board["outline"])
        self.margin, self.gap = margin, gap
        self.pad_gap = geo.pad_clearance(board, gap)
        left, bottom, right, top = self.spec.bounds
        self.bounds = left + margin, bottom + margin, right - margin, top - margin
        self.constraints = constraints
        self.fixed = dict(fixed)
        self.adapted: dict[int, tuple[ModuleConstraintGraph, Box, list[Box]]] = {}
        self.placed = dict(fixed)
        self.hard = set(fixed)
        self.feedback: list[Row] = []
        self.pending: list[int] = []
        for i, c in enumerate(constraints):
            members = (
                [c.designator]
                if isinstance(c, (AnchorConstraint, RelativeConstraint))
                else c.members
            )
            refs = (
                [c.ref_designator]
                if isinstance(c, RelativeConstraint)
                else ([c.reference] if isinstance(c, AlignConstraint) and c.reference else [])
            )
            unknown = sorted(set(members + refs) - self.parts.keys())
            row: Row = dict(
                index=i,
                kind=c.kind,
                priority=c.priority,
                members=members,
                status="infeasible",
                reason="LAYOUT_UNAVAILABLE",
            )
            self.feedback.append(row)
            if unknown:
                row.update(reason="UNKNOWN_DESIGNATOR", conflicts=unknown)
            elif relax and i in relax and c.priority != "hard":
                row.update(status="relaxed", reason="LAYOUT_BLOCKED")
            else:
                self.pending.append(i)
        self.pending.sort(
            key=lambda i: (
                _ORDER.index(constraints[i].kind),
                _PRIORITY.index(constraints[i].priority),
            )
        )

    def summary(self) -> dict[str, int]:
        return dict(
            total=len(self.feedback),
            **{
                s: sum(r["status"] == s for r in self.feedback)
                for s in ("satisfied", "relaxed", "infeasible")
            },
            hard_infeasible=sum(
                r["priority"] == "hard" and r["status"] == "infeasible" for r in self.feedback
            ),
        )

    def blockers(self, *, before_align: bool = False) -> list[str]:
        return [
            f"layout_constraints[{r['index']}] {r['kind']}: {r['reason']}"
            for r in self.feedback
            if r["priority"] == "hard"
            and r["status"] != "satisfied"
            and not (before_align and r["kind"] == "align" and r["index"] in self.pending)
        ]

    def _box(self, d: str, at: Pose) -> Box:
        return component_box(self.parts[d], at)

    def _group_box(self, poses: Poses) -> Box:
        return _envelope([self._box(d, p) for d, p in poses.items()])

    def _at(self, d: str, center: Point, angle: float) -> Pose:
        x, y = _center(self._box(d, (0, 0, angle)))
        return center[0] - x, center[1] - y, angle

    def _angle(self, d: str, rotation: Rotation | None) -> float:
        return _source(self.parts[d])[2] if rotation is None else float(rotation)

    def _point(self, c: _Position) -> Point:
        assert c.x_mm is not None and c.y_mm is not None
        return self.spec.bounds[0] + c.x_mm / MM, self.spec.bounds[1] + c.y_mm / MM

    def _check(self, trial: Poses, others: Poses) -> Row:
        placed = dict(others)
        for d, at in trial.items():
            part = self.parts[d]
            box = self._box(d, at)
            features = geo.physical_features(part, at)
            if not all(
                box_inside_outline(b, self.spec, self.margin)
                for b in (box, geo.feature_envelope(features))
            ):
                return dict(reason="OUT_OF_BOARD_BOUNDS", conflicts=[d])
            for peer, pose in placed.items():
                other = self.parts[peer]
                if part["side"] == other["side"]:
                    gap = geo.box_gap(box, self._box(peer, pose))
                    if gap < self.gap:
                        return dict(
                            reason="COLLISION_WITH_PLACED",
                            conflicts=[peer],
                            gap_mm=gap * MM,
                            required_gap_mm=self.gap * MM,
                        )
                    if (part.get("holes") or other.get("holes")) and geo.cross_side_blocked(
                        features, geo.physical_features(other, pose), self.pad_gap
                    ):
                        return dict(reason="COLLISION_WITH_PLACED", conflicts=[peer])
                elif geo.cross_side_blocked(
                    features, geo.physical_features(other, pose), self.pad_gap
                ):
                    return dict(reason="CROSS_SIDE_TH_COLLISION", conflicts=[peer])
            placed[d] = at
        if self.advisory:
            # 默认布局建议由最终整板审计统一报告，不据此推开草图或撤销显式约束。
            return {}
        partial = dict(outline=self.board["outline"], components=[self.parts[d] for d in trial])
        edge = geo.check_connector_edge_placement(partial, trial, metadata_only=True)
        if edge["violations"]:
            return dict(
                reason="CONNECTOR_EDGE_DISTANCE",
                conflicts=[v["designator"] for v in edge["violations"]],
            )
        partial["components"] = [self.parts[d] for d in placed]
        parallel = geo.check_parallel_decoupling_layout(partial, placed, metadata_only=True)
        if not parallel["passed"]:
            return dict(
                reason="PARALLEL_DECOUPLING",
                conflicts=sorted({v[key] for v in parallel["violations"] for key in ("a", "b")}),
            )
        return {}

    def _nearest(
        self,
        trial: Poses,
        others: Poses,
        *,
        inward: tuple[int, int] = (0, 0),
        fixed_axis: int | None = None,
        max_shift: float = math.inf,
    ) -> Poses | None:
        """为修复建议、自由基准和沿对齐线的避障搜索平移，候选须通过整组物理检查。"""
        box = self._group_box(trial)
        x, y = _center(box)
        axes: list[list[float]] = []
        for i, origin in enumerate((x, y)):
            if i == fixed_axis:
                axes.append([origin])
                continue
            h = _half(box, i)
            low, high = self.bounds[i] + h + _EPS, self.bounds[i + 2] - h - _EPS
            if low > high:
                return None
            values = {origin, low, high, (low + high) / 2}
            for d, at in others.items():
                b = self._box(d, at)
                values.update((b[i] - h - self.pad_gap - _EPS, b[i + 2] + h + self.pad_gap + _EPS))
            values.update(low + (high - low) * k / 16 for k in range(1, 16))
            axes.append(
                sorted(v for v in values if low <= v <= high and (v - origin) * inward[i] <= _EPS)
            )
        sites = sorted(
            (
                (u, v)
                for u in axes[0]
                for v in axes[1]
                if math.hypot(u - x, v - y) <= max_shift + 0.0001
            ),
            key=lambda p: math.dist(p, (x, y)),
        )
        for u, v in sites:
            shifted = _shift(trial, u - x, v - y)
            if not self._check(shifted, others):
                return shifted
        return None

    def _suggest(self, row: Row, trial: Poses, others: Poses) -> None:
        c = self.constraints[row["index"]]
        if isinstance(c, RelativeConstraint) and c.ref_designator in trial:
            others = {**others, c.ref_designator: trial[c.ref_designator]}
            trial = {c.designator: trial[c.designator]}
        # 刚性组内部的碰撞无法靠整组平移修复。
        if set(row["conflicts"]).intersection(trial) and row["reason"] in (
            "COLLISION_WITH_PLACED",
            "CROSS_SIDE_TH_COLLISION",
        ):
            return
        if candidate := self._nearest(trial, others):
            x, y = _center(self._group_box(candidate))
            row["suggested_position_mm"] = dict(
                x_mm=(x - self.spec.bounds[0]) * MM, y_mm=(y - self.spec.bounds[1]) * MM
            )
            if isinstance(c, (RelativeConstraint, GroupTransformConstraint)):
                tx, ty = _center(self._group_box(trial))
                row["suggested_offset_mm"] = dict(
                    dx_mm=(c.dx_mm or 0) + (x - tx) * MM, dy_mm=(c.dy_mm or 0) + (y - ty) * MM
                )

    def _target(self, c: AnchorConstraint | GroupTransformConstraint, box: Box) -> Point:
        if c.target == "point":
            return self._point(c)
        if c.target is None:
            return _center(box)
        sides = _sides(c.target)
        xy = list(_center(self.bounds))
        for i, sign in enumerate(sides):
            offset = 0.0
            if isinstance(c, AnchorConstraint):
                value = c.offset_x_mm if i == 0 else c.offset_y_mm
                offset = (value if value is not None else c.offset_mm) / MM
            if sign:
                xy[i] = self.bounds[i + (2 if sign > 0 else 0)] - sign * (
                    _half(box, i) + offset + _EPS
                )
        # 圆角的两条边同时向内退到圆弧上，保留已有的轴向内缩。
        radius = max(0.0, self.spec.corner_radius_mil - self.margin)
        if radius and all(sides):
            delta = [
                max(
                    0.0,
                    radius
                    + _half(box, i)
                    - abs(xy[i] - self.bounds[i + (2 if sides[i] > 0 else 0)]),
                )
                for i in range(2)
            ]
            length = math.hypot(*delta)
            if length > radius:
                for i in range(2):
                    xy[i] -= sides[i] * delta[i] * (1 - radius / length)
        return xy[0], xy[1]

    def _transform(self, c: GroupTransformConstraint) -> Poses:
        source = {d: _source(self.parts[d]) for d in c.members}
        box = self._group_box(source)
        cx, cy = _center(box)
        rotated: Poses = {}
        for d, (x, y, a) in source.items():
            dx, dy = geo.rot_pt(x - cx, y - cy, c.rotation)
            rotated[d] = (cx + dx, cy + dy, geo.norm_angle(a + c.rotation))
        tx, ty = self._target(c, self._group_box(rotated))
        return _shift(rotated, tx - cx + c.dx_mm / MM, ty - cy + c.dy_mm / MM)

    def _adapt(self, c: GroupTransformConstraint, row: Row) -> Poses:
        fit = c.fit
        assert fit is not None
        overlap = sorted(
            {d for g, _, _ in self.adapted.values() for d in c.members if d in g.parts}
        )
        if overlap:
            row.update(reason="OVERLAPPING_MODULES", conflicts=overlap)
            return {}
        g = extract_module_ccg(self.board, c.members)
        if g.parts.keys() != set(c.members):
            raise ValueError("模块位号与约束图身份不一致")
        ox, oy = self.spec.bounds[:2]
        left, bottom, right, top = fit.bounds_mm
        bounds = (
            max(ox + left / MM, self.bounds[0]),
            max(oy + bottom / MM, self.bounds[1]),
            min(ox + right / MM, self.bounds[2]),
            min(oy + top / MM, self.bounds[3]),
        )
        report: Row = dict(
            mode=fit.mode,
            anchor=g.anchor,
            graph_digest=g.input_digest,
            source="当前宿主模块位姿",
            bounds_mil=list(bounds),
            member_uids={d: p["uid"] for d, p in g.parts.items()},
        )
        row["fit"] = report
        if bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
            row.update(reason="EMPTY_MODULE_REGION")
            return {}
        anchor = None
        if fit.anchor_mm:
            anchor = (ox + fit.anchor_mm[0] / MM, oy + fit.anchor_mm[1] / MM)
        elif g.anchor in self.placed:
            anchor = self.placed[g.anchor][:2]
        report["anchor_target_mil"] = [geo.plan_mil(v) for v in anchor] if anchor else None
        # 已放置的同面器件与跨层障碍参与搜索，整板物理检查仍须独立通过。
        sides = {p["side"] for p in g.parts.values()}
        obstacles = [
            self._box(d, at)
            for d, at in self.placed.items()
            if d not in g.parts
            and (
                self.parts[d]["side"] in sides
                or self.parts[d].get("holes")
                or any(
                    len(geo.copper_layers(self.parts[d], pad)) > 1 for pad in self.parts[d]["pads"]
                )
            )
        ]
        result = adapt_module_placement(
            g,
            bounds,
            mode=fit.mode,
            anchor_xy=anchor,
            rotation=c.rotation,
            obstacles=obstacles,
            min_clearance_mil=self.gap,
            plan_grid=True,
        )
        if not result.feasible:
            row.update(reason="MODULE_REGION_INFEASIBLE", conflicts=list(result.conflicts))
            return {}
        self.adapted[row["index"]] = (g, bounds, obstacles)
        return result.poses

    def _check_fit(self, row: Row, trial: Poses, rotation: int) -> bool:
        g, bounds, obstacles = self.adapted[row["index"]]
        errors = _conflicts(g, trial, bounds, obstacles, self.gap)
        report = row["fit"]
        ax, ay, _ = trial[g.anchor]
        if report["anchor_target_mil"] is not None and report["anchor_target_mil"] != [ax, ay]:
            errors.append("显式锚点或已固定锚点与适配结果不一致")
        shifts = {}
        for d, local in g.local_poses.items():
            x, y, angle = trial[d]
            dx, dy = geo.rot_pt(local.dx, local.dy, rotation)
            shift = math.hypot(x - ax - dx, y - ay - dy)
            if shift > 1e-9:
                shifts[d] = shift
            if abs(math.remainder(angle - g.parts[d]["ang"] - rotation, 360)) > 1e-9:
                errors.append(f"{d} 旋转与原模块不符")
        if shifts and report["mode"] == "RIGID":
            errors.append("量化后刚性组相对位置改变")
        report.update(
            relative_shifts_mil=shifts,
            spans=[
                dict(
                    kind=e.kind,
                    a=e.a,
                    b=e.b,
                    net=e.net,
                    before_mil=e.baseline_span_mil,
                    after_mil=pad_span_mil(g.parts, trial, e.a, e.b, e.net),
                    limit_mil=e.max_span_mil,
                )
                for e in g.edges
                if not e.relation
            ],
        )
        if errors:
            row.update(reason="MODULE_FIT_CONFLICT", conflicts=errors)
        return not errors

    def _relative(self, c: RelativeConstraint) -> Poses:
        d, ref = c.designator, c.ref_designator
        angle = self._angle(d, c.rotation)
        trial: Poses = {}
        if ref not in self.placed:
            trial[ref] = self._at(ref, _center(self.bounds), self._angle(ref, None))
        box = self._box(ref, self.placed.get(ref) or trial[ref])
        x, y = _center(box)
        if c.direction:
            i = int(c.direction in ("north", "south", "above", "below"))
            sign = 1 if c.direction in ("north", "east", "above", "right") else -1
            distance = sign * (
                _half(box, i)
                + _half(self._box(d, (0, 0, angle)), i)
                + max(c.gap_mm / MM, self.gap)
                + _EPS
            )
            x, y = (x, y + distance) if i else (x + distance, y)
        trial[d] = self._at(d, (x + (c.dx_mm or 0) / MM, y + (c.dy_mm or 0) / MM), angle)
        if ref in trial and (error := self._check(trial, self.placed)):
            if (
                error["reason"] not in ("COLLISION_WITH_PLACED", "CROSS_SIDE_TH_COLLISION")
                or ref not in error["conflicts"]
            ):
                return self._nearest(trial, self.placed) or trial
        return trial

    def _span(self, axis: int, line: float, h: float) -> Point:
        """给定横截带，返回可容纳整个带的最长连续区间。"""
        low, high = self.bounds[axis] + _EPS, self.bounds[axis + 2] - _EPS
        j = 1 - axis
        if not self.spec.irregular:
            r = max(0.0, self.spec.corner_radius_mil - self.margin)
            depth = min(line - h - self.bounds[j], self.bounds[j + 2] - line - h)
            if depth < 0:
                return low, low
            if depth < r:
                trim = r - math.sqrt(max(0.0, r * r - (r - depth) ** 2))
                low += trim
                high -= trim
            return low, high

        def inside(a: float, b: float) -> bool:
            box = (a, line - h, b, line + h) if axis == 0 else (line - h, a, line + h, b)
            return box_inside_outline(box, self.spec, self.margin)

        # 二分横截带，凹口、孔洞两侧不能拼接成一段。仅在边界附近细分。
        runs: list[Point] = []

        def visit(a: float, b: float, depth: int) -> None:
            if inside(a, b):
                if runs and runs[-1][1] == a:
                    runs[-1] = (runs[-1][0], b)
                else:
                    runs.append((a, b))
                return
            m = (a + b) / 2
            if depth >= 26 or depth >= 7 and not any(inside(t, t) for t in (a, m, b)):
                return
            visit(a, m, depth + 1)
            visit(m, b, depth + 1)

        visit(low, high, 0)
        return max(runs, key=lambda p: p[1] - p[0], default=(low, low))

    def _array(self, c: ArrayConstraint, row: Row, *, inset: float = 0.0) -> Poses:
        i = int(c.axis == "y")
        j = 1 - i
        angles = [self._angle(d, c.rotation) for d in c.members]
        boxes = [self._box(d, (0, 0, a)) for d, a in zip(c.members, angles, strict=True)]
        halves = [_half(b, i) for b in boxes]
        height = max(_half(b, j) for b in boxes)
        first, last = halves[0], halves[-1]
        steps = len(boxes) - 1
        minimum = max(a + b + self.gap for a, b in pairwise(halves))
        sides = _sides(c.anchor)
        offset = c.offset_mm / MM
        point = self._point(c) if c.anchor == "point" else _center(self.bounds)
        line = point[j]
        if side := sides[j]:
            line = self.bounds[j + (2 if side > 0 else 0)] - side * (height + offset + _EPS)
        low, high = self._span(i, line, height)
        low += inset
        high -= inset
        if sides[i] < 0:
            low += offset
        elif sides[i] > 0:
            high -= offset
        start, end = low + first, high - last
        align = "start" if sides[i] < 0 else "end" if sides[i] > 0 else c.align
        maximum = (end - start) / steps
        if c.anchor == "point":
            left, right = point[i] - start, end - point[i]
            maximum = {"center": 2 * min(left, right), "start": right, "end": left}[align] / steps
        pitch = maximum if c.pitch_mm is None else round(c.pitch_mm / MM, 12)
        if pitch > maximum + 1e-9 or maximum < minimum and c.pitch_mm is None:
            size = "width" if i == 0 else "height"
            row.update(
                reason="ARRAY_SPAN_EXCEEDS_BOARD",
                suggested_max_pitch_mm=max(0.0, maximum) * MM,
                min_feasible_pitch_mm=(minimum + _EPS) * MM,
                **{
                    f"required_{size}_mm": (max(pitch, minimum) * steps + first + last) * MM,
                    f"available_{size}_mm": max(0.0, maximum * steps + first + last) * MM,
                },
            )
            return {}
        if pitch < minimum - 1e-9:
            row.update(
                reason="ARRAY_PITCH_TOO_SMALL",
                requested_pitch_mm=c.pitch_mm,
                min_feasible_pitch_mm=(minimum + _EPS) * MM,
            )
            return {}
        span = pitch * steps
        if c.anchor == "point":
            origin = point[i] - {"center": span / 2, "start": 0.0, "end": span}[align]
        else:
            origin = {"center": (start + end - span) / 2, "start": start, "end": end - span}[align]
        row["applied_pitch_mm"] = pitch * MM
        trial: Poses = {}
        # 先在绝对坐标较大的一端消除封装原点偏心，再平移整倍节距。
        # 同封装的整数 mil 间距可精确表示，避免逐项减偏心时舍入到不同精度。
        base = steps if abs(origin + span) > abs(origin) else 0
        v = origin + base * pitch
        center = (v, line) if i == 0 else (line, v)
        for k, (d, a) in enumerate(zip(c.members, angles, strict=True)):
            x, y, angle = self._at(d, center, a)
            delta = (k - base) * pitch
            trial[d] = (x + delta, y, angle) if i == 0 else (x, y + delta, angle)
        return trial

    def _commit(self, index: int, trial: Poses, poses: Poses, protected: set[str]) -> None:
        row = self.feedback[index]
        # 先取最终可写坐标，再执行整组约束。不得在校验或签发之后修约。
        trial = {d: geo.plan_pose(at) for d, at in trial.items()}
        for d, at in trial.items():
            if d not in protected:
                continue
            old = poses[d]
            if (
                ("fit" in row and at != old)
                or math.dist(at[:2], old[:2]) > 0.1
                or abs(math.remainder(at[2] - old[2], 360)) > 1e-6
            ):
                hard = row["priority"] == "hard" and d in self.hard
                x, y = _center(self._box(d, old))
                row.update(
                    reason="CONFLICTING_HARD_CONSTRAINTS" if hard else "CONFLICTING_TARGET",
                    conflicts=[d],
                    suggested_position_mm=dict(
                        x_mm=(x - self.spec.bounds[0]) * MM, y_mm=(y - self.spec.bounds[1]) * MM
                    ),
                )
                return
            trial[d] = old
        c = self.constraints[index]
        if isinstance(c, GroupTransformConstraint) and c.fit:
            if not self._check_fit(row, trial, c.rotation):
                return
        elif isinstance(c, GroupTransformConstraint):
            anchor = c.members[0]
            ax, ay, _ = _source(self.parts[anchor])
            for d in c.members[1:]:
                x, y, _ = _source(self.parts[d])
                dx, dy = geo.rot_pt(x - ax, y - ay, c.rotation)
                if (
                    max(
                        abs(trial[d][0] - trial[anchor][0] - dx),
                        abs(trial[d][1] - trial[anchor][1] - dy),
                    )
                    > 1e-9
                ):
                    row.update(reason="RIGID_GROUP_PRECISION", conflicts=[anchor, d])
                    return
        others = {d: p for d, p in poses.items() if d not in trial}
        error = self._check(trial, others)
        if error.get("reason") == "OUT_OF_BOARD_BOUNDS" and not protected.intersection(trial):
            # 自适应节距会占满板宽。端点落格越界时，各缩一格后重新求整列，绝不改显式节距。
            if isinstance(c, ArrayConstraint) and c.pitch_mm is None:
                adjusted: Row = {}
                retry = self._array(c, adjusted, inset=0.0001)
                if retry:
                    trial = {d: geo.plan_pose(at) for d, at in retry.items()}
                    row.update(adjusted, span_inset_mil=0.0001)
                    error = self._check(trial, others)
            # 取整后恰好越界的贴边件只允许整体向内移一格，显式坐标不能擅自挪动。
            side = (
                c.anchor
                if isinstance(c, ArrayConstraint)
                else (c.target if isinstance(c, AnchorConstraint) else "")
            )
            sx, sy = _sides(side)
            if error.get("reason") == "OUT_OF_BOARD_BOUNDS" and (sx or sy):
                inward = _shift(trial, -sx * 0.0001, -sy * 0.0001)
                neighbor = {d: geo.plan_pose(at) for d, at in inward.items()}
                if not self._check(neighbor, others):
                    trial, error = neighbor, {}
                    row["inward_shift_mil"] = [-sx * 0.0001, -sy * 0.0001]
        if error:
            row.update(error)
            if row["kind"] != "align" and "fit" not in row and not protected.intersection(trial):
                self._suggest(row, trial, others)
            return
        poses.update(trial)
        if row["priority"] == "hard":
            self.hard.update(trial)
        row.pop("reason", None)
        row.update(status="satisfied")

    def legalize(self, draft: dict[str, list[float]], limit: float) -> Row:
        """有界局部修复。先保留固定项和合法草图，只有冲突件尝试相邻格点。"""
        proposed = {d: (x, y, geo.norm_angle(a)) for d, (x, y, a) in draft.items()}
        ready = dict(self.placed)
        failures: list[str] = []
        changes: list[Row] = []
        grid = {d: geo.plan_pose(at) for d, at in proposed.items()}
        initial = {**grid, **ready}
        pairs = geo.check_parallel_decoupling_layout(
            dict(self.board, components=[self.parts[d] for d in initial]),
            initial,
            metadata_only=True,
        )
        # 一件反向可能同时影响多对。优先保留其余器件，让共享冲突点尝试一次旋转。
        affected = Counter(v[k] for v in pairs["violations"] for k in ("a", "b"))

        # 同一个草图不依赖 JSON 字段顺序。结构接口和大封装优先保留原位。
        def priority(d: str) -> tuple[bool, int, float, str]:
            p = self.parts[d]
            return (
                not geo._is_connector_component(dict(p, des="")),
                affected[d],
                -p["w"] * p["h"],
                p["uid"],
            )

        for d in sorted(draft, key=priority):
            original = proposed[d]
            at = grid[d]
            if d in ready:
                if ready[d] != (original if d in self.fixed else at):
                    failures.append(f"草图与固定或已约束器件 {d} 位姿冲突")
                    continue
                at = ready[d]
            issue = {} if d in ready else self._check({d: at}, ready)
            if not issue:
                shift = math.dist(at[:2], original[:2])
                if shift > limit:
                    failures.append(f"草图 {d} 量化后超出允许的 {limit:g} mil 位移")
                    continue
                if at != original:
                    changes.append(
                        dict(
                            des=d,
                            before=list(original),
                            after=list(at),
                            shift_mil=shift,
                            reason="COORDINATE_PRECISION",
                        )
                    )
                ready[d] = at
                continue
            options = [at]
            if geo._is_two_pin_capacitor(dict(self.parts[d], des="")):
                options.extend(
                    (at[0], at[1], geo.norm_angle(at[2] + turn)) for turn in (180, 90, -90)
                )
            found: list[tuple[float, bool, Pose]] = []
            for opt in options:
                nearby = self._nearest({d: opt}, ready, max_shift=limit)
                if not nearby:
                    continue
                x, y, a = nearby[d]
                for dx in (0.0, -0.0001, 0.0001):
                    for dy in (0.0, -0.0001, 0.0001):
                        candidate = geo.plan_pose((x + dx, y + dy, a))
                        shift = math.dist(candidate[:2], original[:2])
                        if shift <= limit and not self._check({d: candidate}, ready):
                            found.append((shift, a != at[2], candidate))
            if not found:
                failures.append(
                    f"草图 {d} 在允许的 {limit:g} mil 内未找到合法位置，原因 {issue.get('reason')}"
                )
                continue
            distance, _, ready[d] = min(found)
            changes.append(
                dict(
                    des=d,
                    before=list(original),
                    after=list(ready[d]),
                    shift_mil=distance,
                    reason=issue["reason"],
                )
            )
        if not failures:
            self.placed.update(ready)
        return dict(
            input_count=len(draft),
            unchanged_count=len(draft) - len(changes) if not failures else None,
            changes=changes,
            blockers=failures,
            applied=not failures,
        )

    def place(self) -> None:
        pending = [i for i in self.pending if self.constraints[i].kind != "align"]
        while pending:
            targets = {
                c.designator
                for i in pending
                if isinstance(c := self.constraints[i], RelativeConstraint)
            }
            for index in pending:
                c = self.constraints[index]
                if (
                    not isinstance(c, RelativeConstraint)
                    or c.ref_designator in self.placed
                    or c.ref_designator not in targets
                ):
                    break
            else:
                for index in pending:
                    self.feedback[index].update(
                        reason="CYCLIC_DEPENDENCY", conflicts=sorted(targets)
                    )
                break
            pending.remove(index)
            row = self.feedback[index]
            if isinstance(c, AnchorConstraint):
                d = c.designator
                angle = self._angle(d, c.rotation)
                box = self._box(d, (0, 0, angle))
                trial = {d: self._at(d, self._target(c, box), angle)}
                if (
                    self.spec.irregular
                    and any(_sides(c.target))
                    and not box_inside_outline(self._group_box(trial), self.spec, self.margin)
                    and box_inside_rounded_rect(self._group_box(trial), self.bounds, 0)
                ):
                    trial = self._nearest(trial, {}, inward=_sides(c.target)) or trial
            elif isinstance(c, ArrayConstraint):
                trial = self._array(c, row)
            elif isinstance(c, GroupTransformConstraint):
                trial = self._adapt(c, row) if c.fit else self._transform(c)
            elif isinstance(c, RelativeConstraint):
                trial = self._relative(c)
            else:
                raise AssertionError
            if trial:
                self._commit(index, trial, self.placed, set(self.placed))
            if row["status"] != "satisfied":
                row.pop("applied_pitch_mm", None)

    def align(self, poses: Poses) -> None:
        protected = set(self.placed)
        for index in self.pending:
            c = self.constraints[index]
            if not isinstance(c, AlignConstraint):
                continue
            j = int(c.axis == "x")

            def coordinate(d: str, axis: int = j, edge: str = c.edge) -> float:
                b = self._box(d, poses[d])
                return {"center": _center(b)[axis], "min": b[axis], "max": b[axis + 2]}[edge]

            ref = c.reference or next((d for d in c.members if d in protected), None)
            coords = {d: coordinate(d) for d in c.members}
            line = coordinate(ref) if ref else math.fsum(coords.values()) / len(coords)
            row = self.feedback[index]
            self.feedback[index] = row = dict(
                index=index,
                kind=c.kind,
                priority=c.priority,
                members=c.members,
                status="infeasible",
            )
            trial: Poses = {}
            obstacles = {
                d: p for d, p in poses.items() if d not in coords or d in protected or d == ref
            }
            for d, v in coords.items():
                x, y, a = poses[d]
                trial[d] = (x, y + (line - v), a) if j else (x + (line - v), y, a)
                if d not in obstacles:
                    # 单纯投影可能重合，保持对齐坐标不变，沿线找最近的安全位置。
                    if self._check({d: trial[d]}, obstacles):
                        shifted = self._nearest({d: trial[d]}, obstacles, fixed_axis=j)
                        if shifted:
                            trial.update(shifted)
                    obstacles[d] = trial[d]
            self._commit(index, trial, poses, protected)
            if row["status"] == "satisfied":
                protected.update(trial)
                if ref:
                    protected.add(ref)
            else:
                row["target_line_mm"] = (line - self.spec.bounds[j]) * MM
                row["max_deviation_mm"] = max(abs(v - line) for v in coords.values()) * MM
