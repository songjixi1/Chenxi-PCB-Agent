"""主板只读机械审查。网格和属性估算分开取证，同面净距按轴对齐包围盒计算。"""

import math
import re
from itertools import combinations
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ._obj_mesh import Bounds, Box, parse_obj_mesh
from .board_outline import (
    BoardOutlineSpec,
    box_inside_outline,
    connector_exit_strip,
    from_outline,
    nearest_box_edge,
)
from .generic_board import _is_connector_component, box_gap, world_bbox

Row = dict[str, Any]
NonNegative = Annotated[float, Field(ge=0)]
_MM = 0.0254
_HEIGHT = re.compile(r"-H(\d+(?:\.\d+)?)(?:mm)?(?=[-_ ]|$)", re.IGNORECASE)


class KeepoutZone(BaseModel):
    """PCB 世界坐标（毫米，Y 向上），与器件投影有正面积交集时生效。"""

    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, str_strip_whitespace=True
    )
    name: str = Field(min_length=1)
    side: Literal["top", "bottom"]
    x_min_mm: float
    y_min_mm: float
    x_max_mm: float
    y_max_mm: float
    max_height_mm: NonNegative

    @model_validator(mode="after")
    def rectangle(self) -> Self:
        if self.x_min_mm >= self.x_max_mm or self.y_min_mm >= self.y_max_mm:
            raise ValueError("局部限高区的宽度和长度必须为正")
        return self


class MechanicalLimits(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    max_top_height_mm: NonNegative | None = None
    max_bottom_height_mm: NonNegative | None = None
    enclosure_clearance_mm: NonNegative = 0.0
    min_3d_clearance_mm: NonNegative = 0.0
    plug_margin_mm: NonNegative = 2.0
    keepout_zones: list[KeepoutZone] | None = None


def _transform(raw: object) -> list[float] | None:
    # DEVICE 常用逗号分隔的九元字符串。第三项在非零高度的模型上也可为零。
    fields = raw.split(",") if isinstance(raw, str) else raw
    if not isinstance(fields, list) or len(fields) != 9 or any(isinstance(v, bool) for v in fields):
        return None
    try:
        values = [float(v) for v in fields]
    except (ValueError, TypeError, OverflowError):
        return None
    return values if all(map(math.isfinite, values)) else None


def _height(title: str) -> float | None:
    tokens = _HEIGHT.findall(title)
    if len(tokens) != 1:
        return None
    height = float(tokens[0])
    return height if math.isfinite(height) and height > 0 else None


def _mm(box: Box) -> Box:
    left, bottom, right, top = (round(v * _MM, 8) for v in box)
    if not all(map(math.isfinite, box)) or left >= right or bottom >= top:
        raise ValueError("板框或器件外框无效")
    return left, bottom, right, top


def _footprint(part: Row) -> Box:
    a, b, c, d = part["bbox"]
    # 只读快照保留封装原始坐标。底面先沿 X 轴镜像，再按板上角度旋转。
    local = (a, -d, c, -b) if part["layer"] == 2 else (a, b, c, d)
    return _mm(world_bbox(local, part["x"], part["y"], part["ang"]))


def _collisions(
    boxes: dict[str, Bounds], sides: dict[str, str], required: float
) -> tuple[list[Row], float | None]:
    hits: list[Row] = []
    minimum = None
    for a, b in combinations(sorted(boxes), 2):
        if sides[a] != sides[b]:
            continue
        p, q = boxes[a], boxes[b]
        spans = [min(p[i + 3], q[i + 3]) - max(p[i], q[i]) for i in range(3)]
        distance = math.hypot(*(min(0.0, v) for v in spans))
        minimum = distance if minimum is None else min(minimum, distance)
        overlap = min(spans) > 1e-9
        if overlap or distance + 1e-9 < required:
            hits.append(
                dict(
                    designators=[a, b],
                    side=sides[a],
                    kind="overlap" if overlap else "clearance",
                    clearance_mm=round(distance, 8),
                    overlap_xyz_mm=[round(max(0.0, v), 8) for v in spans],
                )
            )
    return hits, None if minimum is None else round(minimum, 8)


def _mil(box: Box) -> Box:
    x, y, r, t = box
    return x / _MM, y / _MM, r / _MM, t / _MM


def _clearance(box: Box, spec: BoardOutlineSpec) -> float:
    if spec.irregular:
        return nearest_box_edge(box, spec, include_holes=True)[0]
    x, y, r, t = box
    a, b, c, d = spec.bounds
    radius = spec.corner_radius_mil
    u, v = min(x - a, c - r), min(y - b, d - t)
    return (
        min(u, v, radius - math.hypot(max(0.0, radius - u), max(0.0, radius - v)))
        if min(u, v) < radius
        else min(u, v)
    )


def _access(
    name: str,
    outline: Box,
    xy: dict[str, Box],
    sides: dict[str, str],
    heights: dict[str, float],
    margin: float,
    radius: float,
    spec: BoardOutlineSpec,
) -> Row:
    """只判断最近板边方向的二维通道。未获高度的障碍也必须保留。"""
    side, height = sides[name], heights.get(name)
    if name not in xy:
        return dict(designator=name, side=side, edge=None, corridor_clear=None, blockers=[])
    x, y, r, t = xy[name]
    left, bottom, right, top = outline
    travel, edge, strip = min(
        (x - left, "left", (left, y - margin, x, t + margin)),
        (right - r, "right", (r, y - margin, right, t + margin)),
        (y - bottom, "bottom", (x - margin, bottom, r + margin, y)),
        (top - t, "top", (x - margin, t, r + margin, top)),
        key=lambda item: item[0],
    )
    corner = (
        (y - margin < bottom + radius or t + margin > top - radius)
        if edge in ("left", "right")
        else (x - margin < left + radius or r + margin > right - radius)
    )
    if spec.irregular:
        depth, edge, channel, corner = connector_exit_strip(_mil(xy[name]), spec, margin / _MM)
        travel = depth * _MM
        strip = _mm(channel) if travel > 1e-8 else xy[name]
    blockers = []
    for other, box in sorted(xy.items()):
        if other == name or sides[other] != side or travel <= 0 or box_gap(strip, box) > 0:
            continue
        h = heights.get(other)
        blockers.append(
            dict(
                designator=other,
                height_above_board_mm=h,
                height_difference_mm=None if h is None or height is None else round(h - height, 8),
            )
        )
    clear: bool | None = not blockers and not corner
    if clear and any(k not in xy for k, s in sides.items() if s == side):
        clear = None
    return dict(
        designator=name,
        side=side,
        height_above_board_mm=height,
        edge=edge,
        travel_mm=round(max(0, travel), 8),
        crosses_corner=corner,
        blockers=blockers,
        corridor_clear=clear,
    )


def review_mechanical_3d(
    board: Row, *, obj_zip: bytes | None = None, limits: MechanicalLimits | None = None
) -> Row:
    """检查未镜像的只读板快照。没有 OBJ 时，Z 相对器件各自安装面，板厚未知。"""
    limits = limits or MechanicalLimits()
    if board.get("outline_verified") is not True:
        raise ValueError("机械审查需要已核实的主板轮廓")
    o = board["outline"]
    spec = from_outline(o)
    radius = round(o.get("corner_radius_mil", 0.0) * _MM, 8)
    outline = _mm((o["min_x"], o["min_y"], o["max_x"], o["max_y"]))
    parts = {p["des"]: p for p in board["components"]}
    if (
        not parts
        or len(parts) != len(board["components"])
        or any(not k.strip() or p["layer"] not in (1, 2) for k, p in parts.items())
    ):
        raise ValueError("器件位号缺失、重复或安装面不明")
    sides = {k: "top" if p["layer"] == 1 else "bottom" for k, p in parts.items()}
    xy = {k: _footprint(p) for k, p in parts.items() if p["has_geometry"]}
    missing_xy = sorted(parts.keys() - xy.keys())
    titles = {k: str(p.get("model_title") or "").strip() for k, p in parts.items()}
    board_z = None
    unassigned = 0
    native = obj_zip is not None
    if obj_zip is not None:
        planar = frozenset(k for k, p in parts.items() if p.get("planar"))
        board_z, boxes, unassigned = parse_obj_mesh(obj_zip, outline, xy, sides, planar=planar)
        heights = {}
        for k, (x, y, z, r, t, h) in boxes.items():
            heights[k] = round(h - board_z[1] if sides[k] == "top" else board_z[0] - z, 8)
            xy[k] = x, y, r, t
    else:
        boxes = {}
        heights = {k: mm for k, title in titles.items() if (mm := _height(title)) is not None}
        for k, height in heights.items():
            if k in xy:
                x, y, r, t = xy[k]
                z0, z1 = (0.0, height) if sides[k] == "top" else (-height, 0.0)
                boxes[k] = x, y, z0, r, t, z1

    components, connectors = [], []
    outside = []
    for k, part in sorted(parts.items()):
        clearance = None
        if k in xy:
            footprint = _mil(xy[k])
            if not box_inside_outline(footprint, spec):
                outside.append(k)
            else:
                clearance = round(_clearance(footprint, spec) * _MM, 8)
        components.append(
            dict(
                designator=k,
                side=sides[k],
                board_edge_clearance_mm=clearance,
                height_above_board_mm=heights.get(k),
                bbox_3d_mm=list(boxes[k]) if k in boxes else None,
                bbox_xy_mm=list(xy[k]) if k in xy else None,
                xy_source=("OBJ_MESH" if native and k in boxes else "FOOTPRINT")
                if k in xy
                else None,
                model_title=titles[k] or None,
                model_transform=_transform(part.get("model_transform")),
            )
        )
        if _is_connector_component({**part, "dev_name": f"{part['dev_name']} {titles[k]}"}):
            connectors.append(
                _access(k, outline, xy, sides, heights, limits.plug_margin_mm, radius, spec)
            )

    ranked: dict[str, list[Row]] = {"top": [], "bottom": []}
    violations, local = [], []
    for k in sorted(heights, key=lambda key: (-heights[key], key)):
        side, height = sides[k], heights[k]
        row = dict(designator=k, side=side, height_above_board_mm=height)
        ranked[side].append(row)
        limit = limits.max_top_height_mm if side == "top" else limits.max_bottom_height_mm
        if limit is not None:
            excess = height + limits.enclosure_clearance_mm - limit
            if excess > 1e-9:
                violations.append(dict(row, max_height_mm=limit, excess_mm=round(excess, 8)))
        for zone in limits.keepout_zones or ():
            if zone.side != side or k not in xy or height <= zone.max_height_mm:
                continue
            rect = zone.x_min_mm, zone.y_min_mm, zone.x_max_mm, zone.y_max_mm
            if box_gap(xy[k], rect) < 0:
                local.append(
                    dict(
                        row,
                        name=zone.name,
                        max_height_mm=zone.max_height_mm,
                        excess_mm=round(height - zone.max_height_mm, 8),
                    )
                )

    collisions, minimum = _collisions(boxes, sides, limits.min_3d_clearance_mm)
    return dict(
        evidence_mode="NATIVE_OBJ_MESH" if native else "TRANSFORM_ESTIMATE",
        z_reference="OBJ_WORLD" if native else "MOUNTING_SURFACE",
        outline_mm=list(outline),
        outline_kind=spec.kind,
        board_area_mm2=spec.area_mil2 * _MM**2,
        oob_components=outside,
        oob_count=len(outside),
        corner_radius_mm=radius,
        board_z_range_mm=list(board_z) if board_z else None,
        board_thickness_mm=round(board_z[1] - board_z[0], 8) if board_z else None,
        component_count=len(parts),
        components=components,
        unmodeled_designators=sorted(parts.keys() - boxes.keys()) if native else [],
        unassigned_fragments=unassigned,
        missing_height_designators=sorted(parts.keys() - heights.keys()),
        missing_footprint_designators=missing_xy,
        tallest_top=ranked["top"][:5],
        tallest_bottom=ranked["bottom"][:5],
        constraints=limits.model_dump(),
        collision_method="SAME_SIDE_AABB",
        height_violations=violations,
        collisions_3d=collisions,
        min_clearance_3d_mm=minimum,
        connector_access=connectors,
        keepout_violations=local,
    )
