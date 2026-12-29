"""散乱主板初排。只用图页信号拓扑划分模块，几何搜索及验收均以 mil 为单位。"""

from __future__ import annotations

import heapq
import math
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from itertools import chain, combinations, product
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

import contracts as c
from eda_agent.historical_assets.project_parser import parse_layout_board
from eda_agent.historical_assets.project_reader import read_layout_circuit
from eda_agent.module_engine import partition_modules
from eda_agent.module_engine.manual_review import layout_manual_notes
from eda_agent.module_engine.manual_sources import ManualIndex, load_manuals
from eda_agent.module_engine.net_classifier import (
    _GROUND_PATTERNS,
    _POWER_PATTERNS,
    _match_any,
    classify_nets,
)

from . import generic_board as geo
from .board_channels import (
    ChannelPlan,
    SupplyDeclarations,
    corridor_changes,
    plan_board_channels,
    review_board_channels,
)
from .board_outline import (
    BoardOutlineSpec,
    box_inside_outline,
    connector_exit_strip,
    edge_direction,
    from_outline,
    nearest_outline_edge,
    sample_interior_points,
)
from .channel_floorplan import ChannelGuide
from .congestion_compact import (
    candidate_cost,
    compact_layout_outline,
    compute_routing_channel_margins,
    estimate_routing_congestion,
)
from .constraint_graph import component_box as _box
from .layout_constraints import ConstraintSolver, LayoutConstraint
from .layout_ownership import propose_exchanges, review_ownership
from .layout_preflight import check_circuit
from .layout_preview import LayoutIterationTracker, evaluate_layout_quality
from .power_paths import Path as PowerPath
from .power_paths import infer_power_path_candidates, score_layout_power_paths

Row = dict[str, Any]
Point = tuple[float, float]
Box = tuple[float, float, float, float]
Pose = tuple[float, float, float]
Zone = Literal["north", "south", "east", "west", "center", "ne", "nw", "se", "sw"]
Edge = Literal["top", "bottom", "left", "right"]
_ZONES = {
    "north": (0.5, 1.0),
    "south": (0.5, 0.0),
    "east": (1.0, 0.5),
    "west": (0.0, 0.5),
    "ne": (1.0, 1.0),
    "se": (1.0, 0.0),
    "nw": (0.0, 1.0),
    "sw": (0.0, 0.0),
    "center": (0.5, 0.5),
}
_EDGES = {"top": (0, 1), "bottom": (0, -1), "left": (-1, 0), "right": (1, 0)}


class LayoutOptions(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    channel_revision: Literal[2, 3, 4] = 4
    design_policy: Literal["strict", "advisory"] = Field(
        "strict",
        description="advisory 只提示默认贴边距离和并联电容方向，仍执行物理检查与显式硬约束",
    )
    supply_declarations: SupplyDeclarations | None = Field(
        None, description="用户确认的实接端口方向或待补入口边"
    )

    @property
    def legacy_channels(self) -> bool:
        """旧计划冻结了全部默认值但没有通道版本；按原口径重算以保留完整哈希校验。"""
        return self.model_fields_set - {"keep_fixed_labels"} == set(LayoutOptions.model_fields) - {
            "keep_fixed_labels",
            "design_policy",
            "channel_revision",
            "supply_declarations",
        }

    def frozen_options(self) -> Row:
        exclude = {"channel_revision"} if self.legacy_channels else set()
        if not self.keep_fixed_labels:
            exclude.add("keep_fixed_labels")
        if self.design_policy == "strict":
            exclude.add("design_policy")  # 保持已有计划的字段与摘要。
        if self.supply_declarations is None:
            exclude.add("supply_declarations")
        return self.model_dump(exclude=exclude)

    min_clearance_mil: float = Field(default=20.0, ge=0)
    board_margin_mil: float = Field(default=25.0, ge=0)
    zone_hints: dict[str, Zone] | None = Field(
        None, description="模块 ID 或代表位号到板区偏好的映射"
    )
    edge_preferences: dict[str, Edge] | None = Field(None, description="接插件位号到板边偏好的映射")
    fixed_designators: list[str] | None = Field(None, description="除锁定件之外保持原位的位号")
    draft_poses: dict[str, Annotated[list[float], Field(min_length=3, max_length=3)]] | None = (
        Field(
            None,
            min_length=1,
            description="整板或局部草图，位号到 [绝对 X mil, Y mil, 逆时针角度]，保留板面",
        )
    )
    max_draft_shift_mil: float = Field(
        default=100.0, ge=0, description="草图单件最大平移，超出即返回阻塞"
    )
    layout_constraints: list[LayoutConstraint] | None = Field(
        None, description="按外框中心定位，mm 相对板框左下角，向右、向上为正，角度逆时针"
    )
    arrange_silkscreen: bool = True
    keep_fixed_labels: bool = False
    preserve_layers: bool = True
    reserve_routing_channels: bool = True
    compact_outline: bool = False
    max_congestion_ratio: float = Field(default=1.0, gt=0)


def _bounds(board: Row, margin: float) -> Box:
    b = board["outline"]
    return b["min_x"] + margin, b["min_y"] + margin, b["max_x"] - margin, b["max_y"] - margin


@dataclass(frozen=True)
class _Space:
    spec: BoardOutlineSpec
    margin: float
    sites: tuple[Point, ...] = ()
    pad_gap: float = 10.0


def _inside(b: Box, region: Box, radius: float = 0.0, space: _Space | None = None) -> bool:
    if space and space.spec.irregular:
        return box_inside_outline(b, space.spec, space.margin)
    return geo.box_inside_rounded_rect(b, region, radius)


def _radius(board: Row, margin: float) -> float:
    return max(0.0, float(board["outline"].get("corner_radius_mil", 0.0)) - margin)


def _center(b: Box) -> Point:
    return (b[0] + b[2]) / 2, (b[1] + b[3]) / 2


def _pose(p: Row) -> Pose:
    return p["x"], p["y"], geo.norm_angle(p["ang"])


def _connector(p: Row) -> bool:
    return geo._is_connector_component({**p, "des": ""})


def _cap(p: Row) -> tuple[str, ...]:
    if geo._is_two_pin_capacitor({**p, "des": ""}):
        return tuple(sorted(pad["net"] for pad in p["pads"]))
    return ()


def _issues(
    parts: dict[str, Row],
    poses: dict[str, Pose],
    bounds: Box,
    gap: float,
    radius: float,
    space: _Space,
    *,
    cross_audit: Row,
    clearance_hits: list[Row] | None = None,
) -> tuple[list[str], list[str]]:
    boxes = {d: _box(parts[d], pose) for d, pose in poses.items()}
    oob = sorted(d for d, b in boxes.items() if not _inside(b, bounds, radius, space))
    issues = [f"{d} 封装超出板框或板边余量" for d in oob]
    # 复用同一轮物理审计；固定件预检仅阻断两端均固定的冲突。
    cross_pairs = {frozenset((hit["a"], hit["b"])) for hit in cross_audit["cross_side_th_details"]}
    for a, b in combinations(boxes, 2):
        if parts[a]["side"] == parts[b]["side"]:
            clearance = geo.box_gap(boxes[a], boxes[b])
            if clearance < gap:
                if clearance_hits is not None:
                    clearance_hits.append(dict(a=a, b=b, gap_mil=clearance))
                issues.append(f"{a} 与 {b} 封装重叠或净距不足（{clearance:g} mil）")
        elif frozenset((a, b)) in cross_pairs:
            issues.append(f"{a} 与 {b} 跨面焊盘或钻孔冲突")
    return issues, oob


def audit_initial_layout(
    board: Row,
    *,
    min_clearance_mil: float,
    board_margin_mil: float,
    silk_poses: dict[str, Row] | None = None,
    power_nets: set[str] | None = None,
    advisory: bool = False,
) -> Row:
    """草案与独立重开共用的硬门禁。净距使用未舍入的实测几何。"""
    board = geo.layout_geometry(board)
    parts = {p["des"]: p for p in board["components"]}
    poses = {d: _pose(p) for d, p in parts.items()}
    audit = geo.audit_physical_layout(
        board,
        parallel_advisory=advisory,
        board_margin_mil=board_margin_mil,
        min_clearance_mil=min_clearance_mil,
        metadata_only=True,
        silk_poses=silk_poses,
    )
    edge = geo.check_connector_edge_placement(board, poses, metadata_only=True)
    reasons = audit["hard_failure_reasons"]
    physical_reason_count = len(reasons)
    if (
        not parts
        or len(parts) != len(board["components"])
        or board.get("outline_verified") is not True
    ):
        reasons.append("缺少器件、位号不唯一或未核实板框")
    if any(
        p.get("fp_verified") is not True
        or p["side"] not in ("Top", "Bottom")
        or p.get("layer") not in (1, 2)
        for p in parts.values()
    ):
        reasons.append("封装几何或板面未核实")
    audit["verification_errors"] = reasons[physical_reason_count:]
    clearance_hits: list[Row] = []
    issues, oob = _issues(
        parts,
        poses,
        _bounds(board, board_margin_mil),
        min_clearance_mil,
        _radius(board, board_margin_mil),
        _Space(from_outline(board["outline"]), board_margin_mil),
        cross_audit=audit,
        clearance_hits=clearance_hits,
    )
    audit.update(package_clearances=clearance_hits, package_clearance_count=len(clearance_hits))
    reasons.extend(issues)
    oob = sorted(set(oob).union(audit["oob_components"]))
    audit.update(oob_count=len(oob), oob_components=oob)
    if not advisory:
        reasons.extend(v["reason"] for v in edge["violations"])
    hpwl, per_net = geo.compute_generic_hpwl(board, poses)
    power_nets = (power_nets or set()) | {
        name for name in per_net if _match_any(_GROUND_PATTERNS + _POWER_PATTERNS, name)
    }
    crossings = geo.compute_ratsnest_crossings(board, poses)
    signal_crossings = geo.compute_ratsnest_crossings(board, poses, exclude_nets=power_nets)
    return {
        **audit,
        "hard_passed": not reasons,
        "feasible": not reasons,
        "connector_edge_check": edge,
        "hpwl_mil": hpwl,
        "hpwl_by_net_mil": per_net,
        "signal_hpwl_mil": round(sum(v for k, v in per_net.items() if k not in power_nets), 2),
        "ratsnest_crossings": crossings["total_crossings"],
        "ratsnest": crossings,
        "signal_crossings": signal_crossings["total_crossings"],
        "power_nets": sorted(power_nets),
    }


@dataclass
class _Module:
    members: list[str]
    core: str
    signals: set[str]
    area: float
    zone: str = ""


def _modules(
    graph: c.UnifiedCircuitGraph, parts: dict[str, Row], gap: float
) -> tuple[dict[str, _Module], dict[str, set[str]], set[str]]:
    # 历史图中 resolved_net 可来自 PCB。仅保留独立图页的引脚、网络与局部导线。
    names = {uid: part.designator for uid, part in graph.components.items()}
    if names != {p["uid"]: d for d, p in parts.items()}:
        raise ValueError("原理图与主板身份不匹配")
    pins = {k: p.model_copy(update={"resolved_net": p.archive_net}) for k, p in graph.pins.items()}
    nets = {}
    for k, net in graph.nets.items():
        keys = [
            pk
            for pk in net.pin_keys
            if pins[pk].archive_net and pins[pk].archive_net == net.net_name
        ]
        if keys:
            nets[k] = net.model_copy(update={"pin_keys": keys, "pad_keys": []})
    schematic = graph.model_copy(
        update={"pcb_placements": {}, "pads": {}, "pins": pins, "nets": nets}
    )
    partition = partition_modules(schematic, use_placement=False)
    classes = classify_nets(schematic)
    power = {str(net.net_name) for k, net in nets.items() if classes[k].is_power_or_ground}
    totals: Counter[str] = Counter()
    counts: Counter[str] = Counter()
    signals: dict[str, set[str]] = {d: set() for d in parts}
    rails: dict[str, set[str]] = defaultdict(set)
    for pin in pins.values():
        d = names[pin.component_unique_id]
        totals[d] += 1
        if pin.archive_net and pin.archive_net not in power:
            counts[d] += 1
            signals[d].add(pin.archive_net)
        elif pin.archive_net:
            rails[d].add(pin.archive_net)
    groups = {m.module_id: [names[u] for u in m.member_component_ids] for m in partition.modules}
    # 分区中已经有信号归属的被动件仅在其他组有更强信号证据时重新归属。
    for key, members in list(groups.items()):
        for d in list(members):
            if len(members) == 1 or not signals[d] or (totals[d] > 2 and not _connector(parts[d])):
                continue
            strengths = {
                k: sum(len(signals[d] & signals[peer]) for peer in ds if peer != d)
                for k, ds in groups.items()
            }
            strongest = max(strengths, key=lambda k: strengths[k])
            if strengths[strongest] > strengths[key]:
                members.remove(d)
                groups[strongest].append(d)
    # 仅按独立信号边传播，电源/地不能给跨模块外围投票。无信号证据的保留为独立组。
    pending = set(parts).difference(*(set(ds) for ds in groups.values()))
    while pending:
        links = {key: Counter(n for d in ds for n in signals[d]) for key, ds in groups.items()}
        votes = [
            (sum(freq[n] for n in signals[d]), key, d)
            for d in sorted(pending)
            for key, freq in links.items()
        ]
        score, owner, des = max(votes, default=(0, "", ""))
        if not score:
            des = min(pending, key=lambda d: parts[d]["uid"])
            owner = "isolated-" + parts[des]["uid"]
            groups[owner] = []
            # 单独归并图页上同轨的纯电源无源件，不能据共用电源推断其信号核心。
            if totals[des] == 2 and rails[des] and not signals[des] and not _connector(parts[des]):
                same = sorted(
                    d
                    for d in pending
                    if d != des
                    and not signals[d]
                    and rails[d] == rails[des]
                    and totals[d] == 2
                    and not _connector(parts[d])
                )
                groups[owner].extend(same)
                pending.difference_update(same)
        groups[owner].append(des)
        pending.remove(des)

    def rank(d: str) -> tuple[int, int, float, str]:
        p = parts[d]
        return -counts[d], -totals[d], -p["w"] * p["h"], p["uid"]

    modules = {}
    for key, ds in sorted(groups.items()):
        ds.sort(key=rank)
        by_side: dict[str, float] = defaultdict(float)
        for d in ds:
            p = parts[d]
            by_side[p["side"]] += (p["w"] + gap) * (p["h"] + gap)
        modules[key] = _Module(
            ds, ds[0], set().union(*(signals[d] for d in ds)), max(by_side.values())
        )
    return modules, signals, power


def _suggestions(
    options: LayoutOptions, modules: dict[str, _Module], parts: dict[str, Row], sha: str
) -> c.AISuggestion | None:
    payload = options.model_dump(
        include={
            "zone_hints",
            "edge_preferences",
            "fixed_designators",
            "layout_constraints",
            "draft_poses",
            "supply_declarations",
        },
        exclude_none=True,
    )
    if not payload:
        return None
    fixed = options.fixed_designators or []
    if options.draft_poses:
        if not options.draft_poses.keys() <= parts.keys():
            raise ValueError("草图含未知位号")
        if options.compact_outline:
            raise ValueError("草图模式必须保留原板框")
        payload["max_draft_shift_mil"] = options.max_draft_shift_mil
    if len(fixed) != len(set(fixed)) or not set(fixed) <= parts.keys():
        raise ValueError("固定器件位号重复或未知")
    for d in options.edge_preferences or {}:
        if d not in parts or not _connector(parts[d]):
            raise ValueError(f"贴边偏好需要已识别的接插件位号 {d}")
    by_des = {d: key for key, m in modules.items() for d in m.members}
    zones: dict[str, str] = {}
    for ref, zone in (options.zone_hints or {}).items():
        key = ref if ref in modules else by_des.get(ref, "")
        if not key or (ref in by_des and by_des[ref] != key) or zones.setdefault(key, zone) != zone:
            raise ValueError(f"板区偏好的模块或位号未知、有歧义或冲突 {ref}")
    payload["zone_hints"] = zones
    return c.AISuggestion(
        suggestion_id="initial-layout",
        kind=c.AISuggestionKind.MODULE_LABEL,
        input_digest=sha,
        model_ref="structured-layout-preferences",
        payload=payload,
        schema_valid=True,
        accepted=True,
        deterministic_checks=["schema", "module_membership", "connector_metadata"]
        + (["supply_topology"] if options.supply_declarations else [])
        + (["draft_designators", "draft_coordinates"] if options.draft_poses else [])
        + (
            ["module_fit_scope"]
            if any(getattr(cst, "fit", None) for cst in options.layout_constraints or ())
            else []
        ),
    )


def _floorplan(
    modules: dict[str, _Module],
    bounds: Box,
    radius: float,
    space: _Space,
    guide: ChannelGuide | None = None,
) -> dict[str, Box]:
    """按面积划分互斥条带/网格，比较信号网跨区半周长、形状和板区偏好。"""
    left, bottom, right, top = bounds
    width, height = right - left, top - bottom
    areas = {key: m.area for key, m in modules.items()}
    weight = sum(areas.values())
    matrix = {
        (a, b): len(modules[a].signals & modules[b].signals) for a, b in combinations(modules, 2)
    }
    nets: dict[str, list[str]] = defaultdict(list)
    for key, module in modules.items():
        for signal in sorted(module.signals):
            nets[signal].append(key)
    order: list[str] = []
    remaining = set(modules)
    while remaining:

        def affinity(key: str) -> tuple[float, float, str]:
            links = sum(matrix.get((k, key), matrix.get((key, k), 0)) for k in order[-2:])
            channels = sum(guide.affinity[k, key] for k in order[-2:]) if guide else 0.0
            return -links - channels, -areas[key], key

        order.append(min(remaining, key=affinity))
        remaining.remove(order[-1])

    def zone(key: str) -> Point:
        return _ZONES[modules[key].zone or "center"]

    best = math.inf
    regions: dict[str, Box] = {}
    n = len(order)
    for cols in sorted({1, n, *range(2, min(n, math.ceil(math.sqrt(n * width / height)) + 3))}):
        for seq in (order, sorted(order, key=lambda k: zone(k)[::-1]), order[::-1]):
            rows = [seq[i : i + cols] for i in range(0, n, cols)]
            trial = {}
            y = bottom
            score = 0.0
            for row in rows:
                row_weight = sum(areas[k] for k in row)
                h = height * row_weight / weight
                x = left
                for k in sorted(row, key=lambda k: zone(k)[0]):
                    w = width * areas[k] / row_weight
                    trial[k] = (x, y, x + w, y + h)
                    score += abs(math.log(w / h)) * (w + h) * 0.05
                    if radius and not _inside(trial[k], bounds, radius):
                        score += radius
                    if modules[k].zone:
                        u, v = zone(k)
                        score += 5 * math.dist(
                            _center(trial[k]), (left + u * width, bottom + v * height)
                        )
                    x += w
                y += h
            for members in nets.values():
                if len(members) > 1:
                    xs, ys = zip(*(_center(trial[k]) for k in members), strict=True)
                    score += max(xs) - min(xs) + max(ys) - min(ys)
            if guide:
                score += guide.cost(
                    {k: _center(b) for k, b in trial.items()}, math.sqrt(width * height / n)
                )
            if score < best:
                best, regions = score, trial
    if space.spec.irregular:
        # 在实体采样网格上选取接近目标分区、又留有组内空间的锚点。
        # 分区只影响代价，器件仍可搜索全板的合法空位。
        used: set[Point] = set()
        for k in order:
            region = regions[k]
            goal = _center(region)
            candidates = sorted(space.sites, key=lambda pt: (pt in used, math.dist(pt, goal)))
            hw, hh = (region[2] - region[0]) / 2, (region[3] - region[1]) / 2
            scale = min(1.0, math.sqrt(2 * areas[k] / (4 * hw * hh)))
            while scale > 1e-6:
                for x, y in candidates:
                    box = x - hw * scale, y - hh * scale, x + hw * scale, y + hh * scale
                    if _inside(box, bounds, radius, space):
                        break
                else:
                    scale *= 0.7
                    continue
                break
            else:
                x, y = candidates[0]
                box = x, y, x, y
            used.add((x, y))
            # 围绕锚点扩大可用区域，不让区域中心偏好掉入缺口。
            while 1e-6 < scale < 1:
                scale = min(1.0, scale * 1.3)
                larger = x - hw * scale, y - hh * scale, x + hw * scale, y + hh * scale
                if not _inside(larger, bounds, radius, space):
                    break
                box = larger
            regions[k] = box
    return regions


def _pad(pad: Row, pose: Pose) -> Point:
    dx, dy = geo.rot_pt(pad["x"], pad["y"], pose[2])
    return pose[0] + dx, pose[1] + dy


def _outward(part: Row, angle: float, edge: str) -> float:
    # 缺乏机械开口模型时以焊盘排朝内、本体伸向板外为偏好。
    body = _center(geo.world_bbox(part.get("body_bbox") or part["bbox"], 0, 0, angle))
    pads = [_pad(pad, (0, 0, angle)) for pad in part["pads"]]
    nx, ny = _EDGES[edge]
    inward = sum(nx * (x - body[0]) + ny * (y - body[1]) for x, y in pads) / len(pads)
    return inward


def _axis(p: Row, at: Pose) -> float:
    """以网名对齐极性，即使两个封装的同网焊盘编号相反。"""
    a, b = sorted(p["pads"], key=lambda item: item["net"])
    dx, dy = geo.rot_pt(b["x"] - a["x"], b["y"] - a["y"], at[2])
    return math.atan2(dy, dx)


def _edge_sites(space: _Space, edge: str, hw: float, hh: float, target: Point) -> list[Point]:
    """沿 CCW 外轮廓左法线内移半个器件投影及板边余量。"""
    sites = []
    ring = space.spec.polygon_mil
    for i, a in enumerate(ring):
        b = ring[(i + 1) % len(ring)]
        if edge_direction(a, b) != edge:
            continue
        length = math.dist(a, b)
        dx, dy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
        offset = abs(dy) * hw + abs(dx) * hh + space.margin
        count = max(1, math.ceil(length / max(40.0, min(hw, hh))))
        along = (target[0] - a[0]) * dx + (target[1] - a[1]) * dy
        for dist in [
            min(length, max(0.0, along)),
            *((j + 0.5) * length / count for j in range(count)),
        ]:
            for extra in (0.01, 5.0, 25.0, 60.0):
                sites.append(
                    (
                        a[0] + dx * dist - dy * (offset + extra),
                        a[1] + dy * dist + dx * (offset + extra),
                    )
                )
    return sorted(sites, key=lambda p: math.dist(p, target))


def _search(
    part: Row,
    parts: dict[str, Row],
    poses: dict[str, Pose],
    target: Point,
    region: Box,
    bounds: Box,
    gap: float,
    links: list[tuple[Row, Point, float]],
    edge: str | None,
    *,
    radius: float,
    space: _Space,
    pack: bool = False,
    penalty: Callable[[Pose], float] | None = None,
    advisory: bool = False,
    channels: dict[str, float] | None = None,
) -> Pose | None:
    """沿目标与障碍四边生成相切行列，先局部再全板，所有候选遵守同一净距。"""
    same = {
        d: _box(parts[d], pose) for d, pose in poses.items() if parts[d]["side"] == part["side"]
    }
    # 只将共享表面的对侧图元作为障碍，允许普通双面贴片共用 XY 位置。
    cross_gap = max(gap, space.pad_gap)
    active = {part["side"]}
    for pad in part["pads"]:
        active.update(geo.copper_layers(part, pad))
    if part.get("holes"):
        active.update(("Top", "Bottom"))
    opposite = []
    for d, at in poses.items():
        if d in same:
            continue
        features = geo.physical_features(parts[d], at)
        obstacles = [f.box for f in features if active.intersection(f.layers)]
        if obstacles:
            opposite.append((geo.feature_envelope(features), features, obstacles))
    plug_margin = 2.0 / 0.0254  # 与机械审查默认插头侧向余量一致。
    corridors = [
        connector_exit_strip(b, space.spec, plug_margin)[2]
        for d, b in same.items()
        if space.spec.irregular and _connector(parts[d])
    ]
    pair = _cap(part)
    peers = [d for d in same if pair and pair == _cap(parts[d])]
    best = math.inf
    result = None
    shortlist: list[tuple[float, Pose]] = []
    tx, ty = target
    # 首轮留出显示精度余量。紧板回退到精确相切的行列，仍以实际几何复核。
    slack = 0.0 if pack else 0.01
    inset = slack / 10
    for angle in (0.0, 90.0, 180.0, 270.0):
        local = _box(part, (0.0, 0.0, angle))
        cx, cy = _center(local)
        hw, hh = (local[2] - local[0]) / 2, (local[3] - local[1]) / 2
        left, bottom, right, top = bounds
        x0, x1, y0, y1 = left + hw, right - hw, bottom + hh, top - hh
        if x0 > x1 or y0 > y1:
            continue
        # 搜索边界处向内取整，保留投影与序列化误差余量。
        xs = {tx, x0 + inset, x1 - inset}
        ys = {ty, y0 + inset, y1 - inset}
        if radius:
            xs.update((x0 + radius + inset, x1 - radius - inset, (x0 + x1) / 2))
            ys.update((y0 + radius + inset, y1 - radius - inset, (y0 + y1) / 2))
        for peer, (a, b, c1, e) in same.items():
            spacing = max(gap, (channels or {}).get(peer, 0.0))
            xs.update((a - hw - spacing - slack, c1 + hw + spacing + slack, (a + c1) / 2))
            ys.update((b - hh - spacing - slack, e + hh + spacing + slack, (b + e) / 2))
        for envelope, _, obstacles in opposite:
            for a, b, r, t in [envelope] if len(active) == 2 else obstacles:
                xs.update((a - hw - cross_gap - slack, r + hw + cross_gap + slack))
                ys.update((b - hh - cross_gap - slack, t + hh + cross_gap + slack))
        if edge == "top":
            ys = {y1 - inset}
        elif edge == "bottom":
            ys = {y0 + inset}
        elif edge == "left":
            xs = {x0 + inset}
        elif edge == "right":
            xs = {x1 - inset}
        pads = [(_pad(pad, (-cx, -cy, angle)), point, w) for pad, point, w in links]
        rotation = _outward(part, angle, edge) if edge else 0.0
        x_sites = sorted(
            {geo.plan_mil(min(max(x, x0), x1) - cx) for x in xs},
            key=lambda x: (abs(x + cx - tx), x),
        )
        y_sites = sorted(
            {geo.plan_mil(min(max(y, y0), y1) - cy) for y in ys},
            key=lambda y: (abs(y + cy - ty), y),
        )
        sites = product(x_sites, y_sites)
        candidates: Iterable[Point]
        if space.spec.irregular:
            points = _edge_sites(space, edge, hw, hh, target) if edge else space.sites
            extra_sites = ((geo.plan_mil(u - cx), geo.plan_mil(v - cy)) for u, v in points)
            candidates = extra_sites if edge else chain(sites, extra_sites)
        else:
            candidates = sites
        # 同一列共用横向候选障碍。单轴距离已足够的器件不必重复算欧氏净距。
        column: float | None = None
        obstacles_x: list[tuple[Box, float]] = []
        limits = [(box, max(gap, (channels or {}).get(k, 0.0))) for k, box in same.items()]
        for x, y in candidates:
            center = x + cx, y + cy
            if pack and not edge:
                cost = (center[1] - bottom - hh) * (right - left + 1) + center[0] - left - hw
            elif edge:
                nx, ny = _EDGES[edge]
                cost = (
                    math.dist(center, target)
                    if space.spec.irregular
                    else abs((center[0] - tx) * ny + (center[1] - ty) * nx)
                ) + rotation
            else:
                cost = math.dist(center, target)
            if cost >= best:
                continue
            box = x + local[0], y + local[1], x + local[2], y + local[3]
            if not _inside(box, bounds, radius, space):
                continue
            if any(geo.box_gap(box, strip) <= 0 for strip in corridors):
                continue
            if edge and space.spec.irregular:
                travel, exit_edge, strip, blocked = connector_exit_strip(
                    box, space.spec, plug_margin
                )
                if (
                    blocked
                    or exit_edge != edge
                    or any(geo.box_gap(strip, b) <= 0 for b in same.values())
                ):
                    continue
                cost += 2 * travel
            if not edge and not _inside(box, region):
                cost += 400.0
            if cost >= best:
                continue
            for (dx, dy), (px, py), w in pads:
                cost += w * (abs(center[0] + dx - px) + abs(center[1] + dy - py))
            if cost >= best:
                continue
            if column != x:
                column = x
                obstacles_x = [
                    (other, limit)
                    for other, limit in limits
                    if box[0] - other[2] < limit and other[0] - box[2] < limit
                ]
            if any(
                box[1] - other[3] < limit
                and other[1] - box[3] < limit
                and geo.box_gap(box, other) < limit
                for other, limit in obstacles_x
            ):
                continue
            pose = x, y, angle
            nearby = [fs for other, fs, _ in opposite if geo.box_gap(box, other) <= cross_gap]
            if nearby:
                candidate = geo.physical_features(part, pose)
                if any(geo.cross_side_blocked(candidate, fs, cross_gap) for fs in nearby):
                    continue
            if peers:
                near = [d for d in peers if geo.box_gap(box, same[d]) <= 120.0]
                if (
                    not advisory
                    and near
                    and not geo.check_parallel_decoupling_layout(
                        {"components": [part, *(parts[d] for d in near)]},
                        {**poses, part["des"]: pose},
                        metadata_only=True,
                    )["passed"]
                ):
                    continue
                if not near:
                    cost += 800.0
                else:
                    direction = _axis(part, pose)
                    cost += min(
                        math.dist(center, _center(same[d]))
                        + 800 * (1 - math.cos(direction - _axis(parts[d], poses[d])))
                        + abs(
                            (center[0] - _center(same[d])[0]) * math.cos(direction)
                            + (center[1] - _center(same[d])[1]) * math.sin(direction)
                        )
                        * 2
                        for d in near
                    )
            if penalty is not None:
                # 先按几何代价筛短名单，再复算焊盘通道和网格压力。
                heapq.heappush(shortlist, (-cost, pose))
                if len(shortlist) > 8:
                    heapq.heappop(shortlist)
                if len(shortlist) == 8:
                    best = -shortlist[0][0]
            elif cost < best:
                best, result = cost, pose
    if shortlist and penalty is not None:
        return min((-neg + penalty(pose), pose) for neg, pose in shortlist)[1]
    return result


def _penalty(
    board: Row,
    poses: dict[str, Pose],
    d: str,
    paths: tuple[PowerPath, ...],
    power: set[str],
    limit: float,
) -> Callable[[Pose], float]:
    return lambda at: candidate_cost(board, {**poses, d: at}, paths, power, limit)


def _place(
    modules: dict[str, _Module],
    parts: dict[str, Row],
    regions: dict[str, Box],
    signals: dict[str, set[str]],
    bounds: Box,
    fixed: dict[str, Pose],
    preferences: dict[str, str],
    gap: float,
    reserve: float,
    *,
    radius: float,
    space: _Space,
    pack: bool = False,
    margins: dict[str, float] | None = None,
    advisory: bool = False,
    power: set[str] | None = None,
    limit: float = 1.0,
    guide: ChannelGuide | None = None,
) -> tuple[dict[str, Pose], str]:
    poses = dict(fixed)
    owners = {d: k for k, m in modules.items() for d in m.members}

    def channels(d: str) -> dict[str, float]:
        if not margins:
            return {}
        return {
            p: max(margins[owners[d]], margins[owners[p]])
            for p in poses
            if owners[p] != owners[d] or max(len(parts[d]["pads"]), len(parts[p]["pads"])) >= 8
        }

    centers: dict[str, Point] = {}
    for key, region in regions.items():
        x, y = _center(region)
        if modules[key].zone:
            u, v = _ZONES[modules[key].zone]
            x += (u - 0.5) * (region[2] - region[0]) * 0.5
            y += (v - 0.5) * (region[3] - region[1]) * 0.5
        centers[key] = x, y
    order = sorted(modules, key=lambda k: (-modules[k].area, k))
    # 先为所有接口争取边缘空间，已有固定核心的模块按该核心定位。
    for k in order:
        module = modules[k]
        if module.core in fixed:
            centers[k] = _center(_box(parts[module.core], fixed[module.core]))
        for d in module.members:
            if not _connector(parts[d]) or d in poses:
                continue
            x, y = centers[k]
            distances = {
                "left": x - bounds[0],
                "right": bounds[2] - x,
                "bottom": y - bounds[1],
                "top": bounds[3] - y,
            }
            if space.spec.irregular:
                _, start, end = nearest_outline_edge((x, y), space.spec)
                distances[edge_direction(start, end)] = -1.0
            for edge in sorted(distances, key=lambda e: (e != preferences.get(d), distances[e])):
                pose = _search(
                    parts[d],
                    parts,
                    poses,
                    centers[k],
                    regions[k],
                    bounds,
                    gap,
                    guide.links(d, poses, centers) if guide and not pack else [],
                    edge,
                    radius=radius,
                    space=space,
                    pack=pack,
                    channels=channels(d),
                )
                if pose:
                    poses[d] = pose
                    break
            else:
                return {}, f"接插件 {d} 没有满足净距与板边余量的贴边位置"

    for k in order:
        m = modules[k]
        core = m.core
        local_board = {
            "components": [parts[member] for member in m.members],
            "outline": space.spec.as_dict()
            if space.spec.irregular
            else dict(min_x=bounds[0], min_y=bounds[1], max_x=bounds[2], max_y=bounds[3]),
        }
        paths = infer_power_path_candidates(local_board)
        pending = [d for d in m.members if d not in poses]
        while pending:

            def priority(
                d: str, m: _Module = m, core: str = core
            ) -> tuple[bool, int, bool, float, str]:
                paired = bool(_cap(parts[d])) and any(
                    _cap(parts[e]) == _cap(parts[d]) for e in m.members if e in poses
                )
                return (
                    d != core,
                    -len(signals[d] & signals[core]),
                    not paired,
                    parts[d]["w"] * parts[d]["h"],
                    parts[d]["uid"],
                )

            d = min(pending, key=priority)
            pending.remove(d)
            part = parts[d]
            target = centers[k]
            links = []
            for placed in m.members:
                if placed not in poses:
                    continue
                for pad in part["pads"]:
                    net = pad.get("net")
                    if not net or (net not in signals[d] and placed != core):
                        continue
                    for other in parts[placed]["pads"]:
                        if net == other.get("net"):
                            w = 1.2 if net in signals[d] else 0.12
                            links.append((pad, _pad(other, poses[placed]), w))
            if core in poses:
                target = _center(_box(parts[core], poses[core]))
            elif links:
                # 接口已占用外圈，将核心靠近接口的内侧引脚，在宏区内保留周边空间。
                x, y = target
                px = sum(pt[0] for _, pt, _ in links) / len(links)
                py = sum(pt[1] for _, pt, _ in links) / len(links)
                distance = math.hypot(x - px, y - py)
                ratio = min(1.0, (0.6 * math.sqrt(m.area) + reserve) / max(1.0, distance))
                target = px + (x - px) * ratio, py + (y - py) * ratio
            if guide and not pack:
                links.extend(guide.links(d, poses, centers))
            pose = _search(
                part,
                parts,
                poses,
                target,
                regions[k],
                bounds,
                gap + reserve,
                [] if pack else links,
                None,
                radius=radius,
                space=space,
                pack=pack,
                channels=channels(d),
                advisory=advisory,
                penalty=None
                if pack or not links and not paths
                else _penalty(local_board, poses, d, paths, power or set(), limit),
            )
            if pose is None:
                return {}, f"{d} 在板框余量 {bounds} 内未找到满足 {gap:g} mil 净距的合法位置"
            poses[d] = pose
    return poses, ""


def generate_initial_layout(
    path: Path,
    *,
    manual_snapshot: Row | None = None,
    ownership_policy: Literal["exchange", "bounded"] | None = None,
    **options: Any,
) -> Row:
    """只读生成可重算的草案。不能完整合法化时绝不导出部分移动。"""
    opts = LayoutOptions.model_validate(options)
    # 带完整冻结选项、但没有归属版本的旧计划按原口径重建，不能暗改已存坐标。
    old_plan = manual_snapshot is not None and opts.frozen_options().keys() <= options.keys()
    if ownership_policy is None and not old_plan:
        ownership_policy = "bounded" if "max_draft_shift_mil" in options else "exchange"
    if ownership_policy not in (None, "bounded", "exchange"):
        raise ValueError("未知模块归属复核策略")
    index = (
        ManualIndex.model_validate(manual_snapshot)
        if manual_snapshot is not None
        else load_manuals()
    )
    plan = _generate(path, opts, set(), index, ownership_policy)
    # 约束本身通过但阻塞后续硬约束、普通布局或丝印时，依次撤销较低优先级。
    relaxed: set[int] = set()
    retry = plan
    while not retry["feasible"] and not retry["preexisting_issues"]:
        rows = retry["constraint_feedback"]
        candidates = [r for r in rows if r["priority"] != "hard" and r["status"] == "satisfied"]
        if not candidates:
            break
        conflicts = {
            d
            for r in rows
            if r["priority"] == "hard" and r["status"] == "infeasible"
            for d in r.get("conflicts", [])
        }
        relevant = [r for r in candidates if conflicts.intersection(r["members"])] or candidates
        priority = "soft" if any(r["priority"] == "soft" for r in relevant) else "strong"
        relaxed.update(r["index"] for r in relevant if r["priority"] == priority)
        retry = _generate(path, opts, relaxed, index, ownership_policy)
        if retry["feasible"]:
            for row in retry["constraint_feedback"]:
                if row["status"] == "relaxed":
                    row["blocking_reasons"] = plan["blocking_reasons"]
                    row["suggested_positions_mm"] = {
                        d: [
                            (v - retry["outline"][key]) * 0.0254
                            for v, key in zip(
                                retry["draft_poses"][d][:2], ("min_x", "min_y"), strict=True
                            )
                        ]
                        for d in row["members"]
                    }
            return retry
    return plan


def _generate(
    path: Path,
    opts: LayoutOptions,
    relaxed: set[int],
    manual_index: ManualIndex,
    ownership_policy: str | None,
) -> Row:
    path = Path(path).resolve(strict=True)
    board = parse_layout_board(path)
    graph, members = read_layout_circuit(path)
    if not board["outline_verified"] or graph.provenance.archive_sha256 != board["archive_sha256"]:
        raise ValueError("板框未核实或读取期间源工程漂移")
    parts = {p["des"]: p for p in board["components"]}
    if (
        not parts
        or len(parts) != len(board["components"])
        or any(
            not d.strip()
            or p["fp_verified"] is not True
            or p["layer"] not in (1, 2)
            or p["w"] <= 0
            or p["h"] <= 0
            for d, p in parts.items()
        )
    ):
        raise ValueError("器件位号缺失或重复、板面或封装几何未核实")
    declarations = opts.frozen_options().get("supply_declarations")
    preflight, review, frozen, channels = check_circuit(
        board, graph, members, manual_index, supply_declarations=declarations
    )
    if channels is None:
        plan = ChannelPlan.unavailable(board)
    elif not opts.legacy_channels and opts.channel_revision == 4:
        plan = channels
    else:
        plan = plan_board_channels(
            board,
            graph,
            legacy=opts.legacy_channels,
            intake=opts.channel_revision >= 3,
            bridge_paths=opts.channel_revision >= 4,
            supply_declarations=declarations,
        )
    candidate = _solve_geometry(board, graph, parts, opts, relaxed, plan, review)
    if ownership_policy:
        if candidate["feasible"]:
            candidate = _review_candidate(
                board,
                graph,
                parts,
                opts,
                relaxed,
                plan,
                candidate,
                ownership_policy,
                preflight["status"] == "READY",
            )
        candidate["options"]["ownership_policy"] = ownership_policy
    candidate["preflight"] = preflight
    candidate["options"]["manual_snapshot"] = frozen.model_dump()
    candidate["manual_review"] = layout_manual_notes(
        review,
        candidate["metrics"].get("board_channels", {}),
        board,
        candidate["draft_poses"],
    )
    return candidate


def _review_candidate(
    board: Row,
    graph: c.UnifiedCircuitGraph,
    parts: Row,
    opts: LayoutOptions,
    relaxed: set[int],
    plan: ChannelPlan,
    original: Row,
    policy: str,
    ready: bool,
) -> Row:
    """复核已选方案。只试一次等价位置交换，复核失败时保留原可行解。"""
    poses = original["draft_poses"]
    report = review_ownership(graph, poses)
    original["ownership_review"] = report
    if not report["conflicts"]:
        return original
    if not ready or opts.compact_outline:
        report["reason"] = "图板待核或正在缩框，仅提示归属冲突"
        return original
    protected = set(original["fixed_designators"])
    for row in original["constraint_feedback"]:
        protected.update(row["members"])
    for constraint in opts.layout_constraints or []:
        for key in ("ref_designator", "reference"):
            if ref := getattr(constraint, key, None):
                protected.add(ref)
    try:
        exchanges = propose_exchanges(graph, parts, report["conflicts"], protected)
    except ValueError as exc:
        report["reason"] = f"独立归属证据待核，{exc}"
        return original
    if not exchanges:
        report["reason"] = "无唯一且可自由交换的等价位置"
        return original
    draft = opts.draft_poses or {}
    trial = {d: poses[exchanges.get(d, d)] for d in poses}
    if policy == "bounded" and any(
        math.dist(draft[d][:2], trial[d][:2]) > opts.max_draft_shift_mil
        for d in exchanges
        if d in draft
    ):
        report["reason"] = "交换超出显式草图位移限制"
        return original
    # 复用原始约束、锁定、丝印、几何和通道评测，不把草图改写成新的模型建议。
    try:
        corrected = _candidate(board, graph, parts, opts, relaxed, plan, True, replay=trial)
    except ValueError as exc:
        report["reason"] = f"交换复验未通过，已保留原方案，{exc}"
        return original
    if not corrected["feasible"] or corrected["draft_poses"] != trial:
        report["reason"] = "交换复验未通过，已保留原方案"
        report["trial_issues"] = corrected["blocking_reasons"][:3]
        return original
    final = review_ownership(graph, trial)
    remaining = {r["des"] for r in report["conflicts"]} - exchanges.keys()
    if (
        final["status"] == "UNKNOWN"
        or final["ambiguous"] != report["ambiguous"]
        or {r["des"] for r in final["conflicts"]} != remaining
    ):
        report["reason"] = "交换后归属证据不一致，已保留原方案"
        return original
    final["corrections"] = [
        dict(
            r,
            slot_from=exchanges[d],
            before=poses[d],
            after=trial[d],
            corrected_mil=round(math.dist(trial[d][:2], trial[r["expected"]][:2]), 3),
        )
        for r in report["conflicts"]
        if (d := r["des"]) in exchanges
    ]
    corrected["ownership_review"] = final
    if feedback := corrected.get("draft_feedback"):
        changes = [c for c in feedback["changes"] if c["des"] not in exchanges]
        changes.extend(
            dict(
                des=d,
                before=draft[d],
                after=trial[d],
                reason="MODULE_SLOT_EXCHANGE",
                shift_mil=math.dist(draft[d][:2], trial[d][:2]),
            )
            for d in sorted(exchanges)
            if d in draft and draft[d] != trial[d]
        )
        feedback.update(changes=changes, unchanged_count=len(draft) - len(changes))
    if comparison := original["metrics"].get("floorplan_comparison"):
        corrected["metrics"]["floorplan_comparison"] = comparison
    return corrected


def _solve_geometry(
    board: Row,
    graph: c.UnifiedCircuitGraph,
    parts: Row,
    opts: LayoutOptions,
    relaxed: set[int],
    plan: ChannelPlan,
    review: Row,
) -> Row:
    """比较几何候选。此层不产生电路审查凭证，结果不能用于签批。"""

    # 只读一次基线，比较跨区引导与原有信号分区。二者必须接受完全相同的整板检查。
    guided = _candidate(board, graph, parts, opts, relaxed, plan, True)
    if (
        not plan.paths
        and (opts.legacy_channels or not plan.domains)
        or not guided["modules"]
        or guided["preexisting_issues"]
        or opts.draft_poses
        and len(opts.draft_poses) == len(parts)
    ):
        return guided
    if not guided["after"] and guided["constraint_summary"].get("hard_infeasible"):
        return guided
    baseline = _candidate(board, graph, parts, opts, relaxed, plan, False)
    trials = {"整板通道引导": guided, "信号分区": baseline}
    selected = max(trials, key=lambda name: LayoutIterationTracker._rank_key(trials[name]))
    seed = trials[selected]
    if (
        not opts.legacy_channels
        and seed["feasible"]
        and not (opts.draft_poses or opts.layout_constraints or opts.compact_outline)
    ):
        checks = layout_manual_notes(review, {}, board, seed["draft_poses"])["layout_checks"]
        trials["焊盘与供回树精排"] = _candidate(
            board,
            graph,
            parts,
            opts,
            relaxed,
            plan,
            selected == "整板通道引导",
            seed=seed,
            checks=checks,
        )

        def rank(name: str) -> tuple[float, ...]:
            trial = trials[name]
            base = LayoutIterationTracker._rank_key(trial)
            if not checks or not trial["feasible"]:
                return base
            notes = layout_manual_notes(review, {}, board, trial["draft_poses"])
            excess = sum(
                max(
                    0.0,
                    min(item["max_envelope_gap_mm"] for item in check["proximity"]["candidates"])
                    - check["max_distance_mm"],
                )
                for check in notes["layout_checks"]
                if (check.get("proximity") or {}).get("candidates")
            )
            return (*base[:-2], -excess, *base[-2:])

        selected = max(trials, key=rank)
    chosen = trials[selected]
    chosen["metrics"]["floorplan_comparison"] = {
        "selected": selected,
        "alternatives": {
            name: {
                "feasible": trial["feasible"],
                "signal_hpwl_mil": (trial["after"] or {}).get("signal_hpwl_mil"),
                **{
                    k: v
                    for k, v in trial["metrics"]
                    .get("board_channels", {})
                    .get("summary", {})
                    .items()
                    if k
                    in (
                        "critical_span_mm",
                        "corridor_span_mm",
                        "corridor_risk_count",
                        "conflict_count",
                        "critical_risk_count",
                        "unknown_count",
                    )
                },
            }
            for name, trial in trials.items()
        },
    }
    return chosen


def _candidate(
    board: Row,
    graph: c.UnifiedCircuitGraph,
    parts: dict[str, Row],
    opts: LayoutOptions,
    relaxed: set[int],
    channel_plan: ChannelPlan,
    guided: bool,
    *,
    seed: Row | None = None,
    checks: list[Row] | None = None,
    replay: Row | None = None,
) -> Row:
    gap, margin = opts.min_clearance_mil, opts.board_margin_mil
    bounds = _bounds(board, margin)
    modules, signals, power = _modules(graph, parts, gap)
    suggestion = _suggestions(opts, modules, parts, board["archive_sha256"])
    hints = suggestion.payload if suggestion else {}
    for key, zone in hints.get("zone_hints", {}).items():
        modules[key].zone = zone
    fixed = {
        d: _pose(p)
        for d, p in parts.items()
        if p["locked"] or d in hints.get("fixed_designators", [])
    }
    radius = _radius(board, margin)
    spec = from_outline(board["outline"])
    space = _Space(spec, margin, pad_gap=geo.pad_clearance(board, gap))
    metrics: Row = {"min_clearance_mil": gap, "board_margin_mil": margin, "power_nets": power}
    metrics["advisory"] = opts.design_policy == "advisory"
    before = audit_initial_layout(board, **metrics)
    issues, _ = _issues(parts, fixed, bounds, gap, radius, space, cross_audit=before)
    blockers = issues.copy()
    width, height = bounds[2] - bounds[0], bounds[3] - bounds[1]
    area: dict[str, float] = defaultdict(float)
    if width <= 0 or height <= 0:
        blockers.append("板边余量已占满板框")
    else:
        for d, p in parts.items():
            box = _box(p, fixed.get(d, (0.0, 0.0, 0.0)))
            w, h = box[2] - box[0], box[3] - box[1]
            area[p["side"]] += w * h
            if (w > width or h > height) and (w > height or h > width):
                blockers.append(f"{d} 两个正交方向均超出可用板框 {width:g} × {height:g} mil")
        available = spec.area_mil2 if spec.irregular else width * height - (4 - math.pi) * radius**2
        for side, needed in area.items():
            if needed > available:
                blockers.append(f"{side} 面总封装面积 {needed:g} 超出可用面积 {available:g} mil²")
    if not blockers and spec.irregular:
        for resolution in (24, 64, 128):
            sites = tuple(sample_interior_points(spec, max(width, height) / resolution, margin))
            if sites:
                space = _Space(spec, margin, sites, space.pad_gap)
                break
        else:
            blockers.append("板内未找到满足板边余量的模块锚点")
    solver = ConstraintSolver(
        board,
        opts.layout_constraints or [],
        fixed,
        margin,
        gap,
        relax=relaxed,
        advisory=opts.design_policy == "advisory",
    )
    solver.place()
    blockers.extend(solver.blockers(before_align=True))
    sketch = None
    if hints.get("draft_poses") and not blockers:
        draft = hints["draft_poses"]
        if replay is not None:
            draft = {d: replay[d] for d in draft}
        sketch = solver.legalize(draft, opts.max_draft_shift_mil)
        blockers.extend(sketch["blockers"])
    guide = (
        ChannelGuide(
            channel_plan,
            parts,
            {d: k for k, m in modules.items() for d in m.members},
            solver.placed,
        )
        if guided
        else None
    )
    regions = {} if blockers else _floorplan(modules, bounds, radius, space, guide)
    result: Row = {
        "archive_sha256": board["archive_sha256"],
        "pcb_doc_uuid": board["pcb_doc_uuid"],
        "options": opts.frozen_options(),
        "constraint_feedback": solver.feedback,
        "constraint_summary": solver.summary(),
        "outline": board["outline"],
        "ai_suggestion": suggestion.model_dump(mode="json") if suggestion else None,
        "modules": [
            {
                "module_id": key,
                "core": m.core,
                "members": m.members,
                "region": list(regions[key]) if key in regions else None,
                "signal_nets": sorted(m.signals),
                "estimated_area_mil2": m.area,
            }
            for key, m in modules.items()
        ],
        "fixed_designators": sorted(fixed),
        "layers_preserved": True,
        "preexisting_issues": issues,
        "blocking_reasons": blockers,
        "hard_passed": False,
        "feasible": False,
        "new_violations": None,
        "before": before,
        "after": None,
        "metrics": {"channel_plan": channel_plan.brief()},
        "draft_poses": {},
        "silk_moves": [],
    }
    if sketch is not None:
        result["draft_feedback"] = sketch
    if blockers:
        blockers.extend(reason for reason in solver.blockers() if reason not in blockers)
        return result

    def record_after(audit: Row) -> None:
        """按器件、引脚、图元类型比对跨面违规，避免一消一增被总数抵消。"""

        def keys(report: Row) -> Counter[tuple[str, ...]]:
            return Counter(
                tuple(
                    row.get(k, "")
                    for k in ("a", "a_pad", "a_kind", "b", "b_pad", "b_kind", "violation")
                )
                for row in report["cross_side_th_details"]
            )

        audit["new_violations"] = sum((keys(audit) - keys(before)).values())
        result.update(after=audit, new_violations=audit["new_violations"])

    groups = {k: m.members for k, m in modules.items()}
    margins = (
        compute_routing_channel_margins(board, groups, power_nets=power)
        if opts.reserve_routing_channels
        else {}
    )
    paths = tuple(path for ds in groups.values() for path in infer_power_path_candidates(board, ds))
    # 首轮紧凑排布；若只有丝印空间不足，再尝试扩大局部间隔。绝不降低净距。
    retry_spacing = opts.arrange_silkscreen and not seed and replay is None
    for reserve in (0.0, 45.0, 85.0) if retry_spacing else (0.0,):
        channel_fallback = False
        if replay is not None:
            poses = {d: (x, y, angle) for d, (x, y, angle) in replay.items()}
            error = ""
        elif seed:
            planner = guide or ChannelGuide(
                channel_plan,
                parts,
                {d: key for key, group in groups.items() for d in group},
                solver.placed,
            )
            poses = planner.refine(
                board,
                {d: (x, y, angle) for d, (x, y, angle) in seed["draft_poses"].items()},
                set(solver.placed),
                checks or [],
                gap,
                lambda box: _inside(box, bounds, radius, space),
            )
            error = ""
            channel_fallback = bool(margins) and poses != {
                d: tuple(at) for d, at in seed["draft_poses"].items()
            }
            channel_fallback |= seed["metrics"]["channel_fallback"]
        else:
            poses, error = _place(
                modules,
                parts,
                regions,
                signals,
                bounds,
                solver.placed,
                hints.get("edge_preferences") or {},
                gap,
                reserve,
                radius=radius,
                space=space,
                margins=margins,
                power=power,
                limit=opts.max_congestion_ratio,
                advisory=opts.design_policy == "advisory",
                guide=guide,
            )
        if error and not reserve:
            # 固定框紧板保留原相切回退。自由框仍须逐对通过通道门禁。
            channel_fallback = bool(margins)
            poses, error = _place(
                modules,
                parts,
                regions,
                signals,
                bounds,
                solver.placed,
                hints.get("edge_preferences") or {},
                gap,
                0.0,
                radius=radius,
                space=space,
                pack=True,
                advisory=opts.design_policy == "advisory",
            )
        if error:
            blockers.append(error)
            blockers.extend(solver.blockers())
            break
        poses = {d: at if d in fixed else geo.plan_pose(at) for d, at in poses.items()}
        solver.align(poses)
        result["constraint_summary"] = solver.summary()
        if failures := solver.blockers():
            blockers[:] = failures
            break
        moved = {
            **board,
            "components": [
                {**parts[d], "x": x, "y": y, "ang": angle}
                for d, (x, y, angle) in sorted(poses.items())
            ],
        }
        silk = (
            geo.organize_silkscreen(
                board,
                poses,
                board_margin_mil=max(14.0, margin),
                fixed_labels=set(fixed) if opts.keep_fixed_labels else None,
            )
            if opts.arrange_silkscreen
            else {}
        )
        after = audit_initial_layout(
            moved,
            **metrics,
            silk_poses=silk["silk_poses"]
            if silk
            else geo._project_coupled_silkscreen(board, poses),
        )
        record_after(after)
        blockers[:] = after["hard_failure_reasons"]
        if not blockers:
            report = result["metrics"]
            if opts.compact_outline and (spec.irregular or opts.layout_constraints):
                # 缩框会改变锚点与自动阵列的参照系，且压缩器要求固定件维持源位姿。
                reason = "NON_RECTANGULAR_OUTLINE" if spec.irregular else "LAYOUT_CONSTRAINTS"
                result["compaction_skipped_reason"] = reason
                report["compaction"] = dict(compaction_skipped_reason=reason)
            if opts.compact_outline and "compaction_skipped_reason" not in result:
                compact = compact_layout_outline(
                    board,
                    poses,
                    modules=groups,
                    fixed_designators=set(fixed),
                    board_margin_mil=margin,
                    min_clearance_mil=gap,
                    max_congestion_ratio=opts.max_congestion_ratio,
                    reserve_routing_channels=opts.reserve_routing_channels,
                    power_nets=power,
                    arrange_silkscreen=opts.arrange_silkscreen,
                )
                report["compaction"] = {
                    k: v for k, v in compact.items() if k not in ("poses", "silk", "congestion")
                }
                if not compact["feasible"]:
                    blockers.append(compact["reason"])
                    continue
                poses, silk = compact["poses"], compact["silk"]
                result["recommended_outline"] = compact["recommended_outline"]
                moved = {
                    **board,
                    "outline": result["recommended_outline"],
                    "components": [
                        dict(parts[d], x=x, y=y, ang=a) for d, (x, y, a) in sorted(poses.items())
                    ],
                }
                after = audit_initial_layout(
                    moved,
                    **metrics,
                    silk_poses=silk["silk_poses"]
                    if silk
                    else geo._project_coupled_silkscreen(board, poses),
                )
                record_after(after)
                blockers[:] = after["hard_failure_reasons"]
                if blockers:
                    continue
                congestion = compact["congestion"]
            else:
                congestion = estimate_routing_congestion(
                    board,
                    poses,
                    power_nets=power,
                    max_congestion_ratio=opts.max_congestion_ratio,
                    fixed_designators=set(solver.placed),
                )
            if any(poses.get(d) != at for d, at in solver.placed.items()):
                blockers.append("最终布局偏离已核实的固定件、草图或约束目标")
                continue
            if any(at != geo.plan_pose(at) for d, at in poses.items() if d not in fixed):
                blockers.append("最终器件位姿超出四位小数精度")
                continue
            report["congestion"] = {k: v for k, v in congestion.items() if k != "cells"}
            report["congestion_cells"] = congestion.get("cells", [])
            report["power_path_score"] = score_layout_power_paths(board, poses, paths=paths)
            report["board_channels"] = review_board_channels(moved, poses, channel_plan)
            if (
                not channel_plan.unknown_reason
                and sketch is not None
                and opts.draft_poses
                and len(opts.draft_poses) == len(parts)
            ):
                original = {d: (x, y, a) for d, (x, y, a) in opts.draft_poses.items()}
                sketch["corridor_changes"] = corridor_changes(
                    review_board_channels(board, original, channel_plan), report["board_channels"]
                )
            report["channel_margins_mil"] = margins
            report["channel_fallback"] = channel_fallback and not opts.compact_outline
            result.update(
                feasible=True,
                hard_passed=True,
                draft_poses={d: list(poses[d]) for d in sorted(poses)},
                silk_moves=silk.get("silk_moves", []),
                layout_quality_feedback=evaluate_layout_quality(
                    moved, poses, after, result.get("constraint_summary")
                ),
            )
            break
    return result
