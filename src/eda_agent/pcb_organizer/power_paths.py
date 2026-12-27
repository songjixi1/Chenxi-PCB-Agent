"""同层功率路径的布局复核。以焊盘中心直连为试验，不生成铜线。"""

import re
from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from itertools import combinations, product
from math import dist, hypot, isfinite
from typing import Any

import contracts as c

from . import generic_board as geo

Key = tuple[str, str]
Point = tuple[float, float]
Box = tuple[float, float, float, float]


@dataclass(frozen=True)
class Path:
    role: str
    start: Key
    end: Key
    net: str
    width_mm: float
    gap_mm: float


@dataclass(frozen=True)
class PathStudy:
    scope: str
    rationale: str
    paths: tuple[Path, ...]
    pads: tuple[tuple[Key, str], ...]
    priorities: tuple[tuple[str, ...], ...] = ()


@dataclass(frozen=True)
class Passage:
    path: Path
    span_mm: float
    obstacles: tuple[Key, ...]
    conflicts: tuple[str, ...]

    @property
    def clear(self) -> bool:
        return not self.obstacles and not self.conflicts


def _number(x: object) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and isfinite(x)


def _key(x: object) -> bool:
    return (
        isinstance(x, (list, tuple))
        and len(x) == 2
        and all(isinstance(k, str) and k.strip() for k in x)
    )


def review_paths(
    hint: c.AISuggestion,
    *,
    scope: str,
    pads: Mapping[Key, str],
    rules: Mapping[str, tuple[float, float]],
) -> PathStudy:
    """模型指定功能与物理端点。线宽和净距由调用方提供，不能从名字或线长反推。"""
    payload = hint.payload
    if (
        not scope.strip()
        or hint.input_digest != scope
        or not hint.schema_valid
        or hint.accepted
        or hint.kind != c.AISuggestionKind.AMBIGUITY_EXPLANATION
        or set(payload) not in ({"依据", "路径"}, {"依据", "路径", "优先级"})
        or not isinstance(payload["依据"], str)
        or not payload["依据"].strip()
        or not isinstance(payload["路径"], list)
        or not payload["路径"]
        or not pads
        or any(not _key(k) or not isinstance(n, str) or n.strip() != n for k, n in pads.items())
    ):
        raise ValueError("建议范围、依据或焊盘表无效")
    seen: set[frozenset[Key]] = set()
    paths = []
    roles = set()
    for row in payload["路径"]:
        if (
            not isinstance(row, dict)
            or set(row) != {"功能", "起点", "终点"}
            or not _key(row["起点"])
            or not _key(row["终点"])
        ):
            raise ValueError("路径端点格式无效")
        role = row["功能"]
        a: Key = tuple(row["起点"])
        b: Key = tuple(row["终点"])
        pair = frozenset((a, b))
        net = pads.get(a)
        if (
            not isinstance(role, str)
            or role not in rules
            or not role.strip()
            or role in roles
            or a[0] == b[0]
            or pair in seen
            or not net
            or net != pads.get(b)
        ):
            raise ValueError("路径重复、功能未声明或端点不属于同一已知网络")
        w, g = rules[role]
        if not _number(w) or not _number(g) or w <= 0 or g < 0:
            raise ValueError("线宽或净距无效")
        seen.add(pair)
        roles.add(role)
        paths.append(Path(role, a, b, net, w, g))
    if roles != rules.keys():
        raise ValueError("模型未覆盖全部待核路径")
    priorities: tuple[tuple[str, ...], ...] = ()
    if "优先级" in payload:
        levels = payload["优先级"]
        if (
            not isinstance(levels, list)
            or not levels
            or any(
                not isinstance(level, list)
                or not level
                or any(not isinstance(role, str) for role in level)
                for level in levels
            )
        ):
            raise ValueError("优先级必须为非空的功能分组")
        listed = [role for level in levels for role in level]
        if len(listed) != len(roles) or set(listed) != roles:
            raise ValueError("优先级必须逐条覆盖功能，不能重复或遗漏")
        priorities = tuple(tuple(sorted(level)) for level in levels)
    return PathStudy(scope, payload["依据"], tuple(paths), tuple(sorted(pads.items())), priorities)


def _distance(p: Point, a: Point, b: Point) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = dx * dx + dy * dy
    if not length:
        return dist(p, a)
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length))
    return hypot(p[0] - a[0] - dx * t, p[1] - a[1] - dy * t)


def _between(a: Point, b: Point, c: Point, d: Point) -> float:
    def side(u: Point, v: Point, p: Point) -> float:
        return (v[0] - u[0]) * (p[1] - u[1]) - (v[1] - u[1]) * (p[0] - u[0])

    if side(a, b, c) * side(a, b, d) < 0 and side(c, d, a) * side(c, d, b) < 0:
        return 0.0
    return min(_distance(a, c, d), _distance(b, c, d), _distance(c, a, b), _distance(d, a, b))


def _box_gap(a: Point, b: Point, box: Box) -> float:
    """线段至矩形的最短距离。先查穿越，再取端点到边或角到线段的最小值。"""
    left, t, r, u = box
    low, high = 0.0, 1.0
    for x, y, m, n in ((a[0], b[0], left, r), (a[1], b[1], t, u)):
        if x == y:
            if x < m or x > n:
                break
        else:
            start, end = sorted(((m - x) / (y - x), (n - x) / (y - x)))
            low, high = max(low, start), min(high, end)
            if low > high:
                break
    else:
        return 0.0
    return min(
        min(hypot(max(left - x, 0.0, x - r), max(t - y, 0.0, y - u)) for x, y in (a, b)),
        min(_distance((x, y), a, b) for x, y in product((left, r), (t, u))),
    )


def assess_paths(study: PathStudy, *, scope: str, boxes: Mapping[Key, Box]) -> tuple[Passage, ...]:
    """按完整同层焊盘表复算。空网也阻挡，异网之间同时检查交叉和并行间距。"""
    if scope != study.scope or len(boxes) != len(study.pads):
        raise ValueError("候选作用域或焊盘覆盖变化")
    for k, _ in study.pads:
        rect = boxes.get(k)
        if (
            not rect
            or len(rect) != 4
            or not all(_number(v) for v in rect)
            or rect[0] >= rect[2]
            or rect[1] >= rect[3]
        ):
            raise ValueError("焊盘外框缺失或无效")

    def center(k: Key) -> Point:
        x, y, r, t = boxes[k]
        return (x + r) / 2, (y + t) / 2

    segments = {p: (center(p.start), center(p.end)) for p in study.paths}
    clashes: dict[Path, list[str]] = {p: [] for p in segments}
    for p, q in combinations(segments, 2):
        if (
            p.net != q.net
            and _between(*segments[p], *segments[q])
            < (p.width_mm + q.width_mm) / 2 + max(p.gap_mm, q.gap_mm) - 1e-9
        ):
            clashes[p].append(q.role)
            clashes[q].append(p.role)
    result = []
    for p, (a, b) in segments.items():
        if a == b:
            raise ValueError("不同实例端点重合，必须先复核器件碰撞")
        radius = p.width_mm / 2 + p.gap_mm
        left, right = min(a[0], b[0]) - radius, max(a[0], b[0]) + radius
        lower, upper = min(a[1], b[1]) - radius, max(a[1], b[1]) + radius
        blocked = []
        for k, n in study.pads:
            if n == p.net:
                continue
            box = boxes[k]
            if box[2] < left or box[0] > right or box[3] < lower or box[1] > upper:
                continue
            if _box_gap(a, b, box) < radius - 1e-9:
                blocked.append(k)
        result.append(Passage(p, dist(a, b), tuple(blocked), tuple(sorted(clashes[p]))))
    return tuple(result)


def check_priority_paths(
    before: tuple[Passage, ...],
    after: tuple[Passage, ...],
    *,
    outputs: tuple[str, str],
    feeds: tuple[str, ...],
    bypass_uids: frozenset[str],
) -> tuple[str, ...]:
    """独立于总分复核两路输出及局部供电。已有阻挡仍由原始路径详情报告。"""
    old = {p.path.role: p for p in before}
    new = {p.path.role: p for p in after}
    if (
        len(old) != len(before)
        or len(new) != len(after)
        or old.keys() != new.keys()
        or any(old[k].path != new[k].path for k in old)
        or len(outputs) != 2
        or not feeds
        or len(set(outputs + feeds)) != len(outputs + feeds)
        or not set(outputs + feeds) <= old.keys()
        or not bypass_uids
        or not bypass_uids <= {old[r].path.end[0] for r in feeds}
        or old[outputs[0]].path.net == old[outputs[1]].path.net
    ):
        raise ValueError("两次复核的路径、输出网络或供电端点不匹配")
    reasons = []
    if outputs[1] in new[outputs[0]].conflicts:
        reasons.append("两路输出交叉或间距不足")
    for k in outputs:
        if any(u in bypass_uids for u, _ in new[k].obstacles):
            reasons.append(f"{k}仍被电容焊盘阻挡")
        if len(new[k].obstacles) > len(old[k].obstacles):
            reasons.append(f"{k}阻挡增加")
    for label, reduce in (("总跨度", sum), ("最长跨度", max)):
        if reduce(new[k].span_mm for k in outputs) > reduce(old[k].span_mm for k in outputs) + 1e-6:
            reasons.append(f"输出{label}增加")
    for k in feeds:
        if new[k].obstacles:
            reasons.append(f"{k}直达受阻")
        if new[k].span_mm > old[k].span_mm + 1e-6:
            reasons.append(f"{k}跨度增加")
    return tuple(reasons)


@dataclass(frozen=True)
class ModuleReview:
    """排序只用于同一基线同一建议的候选。未发现直线冲突也不能证明已布通。"""

    paths: tuple[Passage, ...]
    ranking: tuple[tuple[int, int, int, float, float], ...]
    regressions: tuple[str, ...]
    unresolved: tuple[str, ...]


def review_module(
    study: PathStudy,
    *,
    scope: str,
    baseline: Mapping[Key, Box],
    candidate: Mapping[Key, Box],
    candidate_nets: Mapping[Key, str],
) -> ModuleReview:
    """先逐焊盘核对网络，再按模型声明的顺序逐级比较，不对不同优先级求加权和。"""
    if not study.priorities:
        raise ValueError("组内优先级未经指定")
    if dict(study.pads) != dict(candidate_nets):
        raise ValueError("候选物理焊盘集合或网络已变化")
    before = {v.path.role: v for v in assess_paths(study, scope=scope, boxes=baseline)}
    after = {v.path.role: v for v in assess_paths(study, scope=scope, boxes=candidate)}
    ranking = []
    regressions = []
    unresolved = []
    seen: set[str] = set()
    for level in study.priorities:
        seen.update(level)
        counts = []
        spans = []
        conflicts: set[frozenset[str]] = set()
        for role in level:
            p, old = after[role], before[role]
            counts.append(len(p.obstacles))
            spans.append(p.span_mm)
            # 不同级别相遇时，由后处理的线路让出空间。同级冲突只计一次。
            contacts = seen.intersection(p.conflicts)
            conflicts.update(frozenset((role, other)) for other in contacts)
            if len(p.obstacles) > len(old.obstacles):
                regressions.append(f"{role}的异网焊盘阻挡增加")
            for other in sorted(contacts.difference(old.conflicts)):
                if other not in level or role < other:
                    regressions.append(f"{role}与{other}新增通道冲突")
            if not p.clear:
                unresolved.append(role)
        # 只在排序时消除旋转坐标换算的浮点尾差，几何判定保留原精度。
        ranking.append(
            (max(counts), sum(counts), len(conflicts), round(max(spans), 6), round(sum(spans), 6))
        )
    return ModuleReview(
        tuple(after.values()), tuple(ranking), tuple(regressions), tuple(unresolved)
    )


Row = dict[str, Any]
Pose = tuple[float, float, float]
MIL_MM = 0.0254


def is_series_element(part: Row) -> bool:
    """只使用器件类别、物理量和引脚拓扑，忽略位号、料号和网络名称。"""
    pads = part["pads"]
    return (
        len(pads) == 2
        and all(p.get("net") for p in pads)
        and pads[0]["net"] != pads[1]["net"]
        and (
            str(part.get("kind", "")).lower() in {"inductor", "ferrite", "shunt"}
            or bool(
                re.fullmatch(
                    r"\s*\d+(?:\.\d+)?\s*(?:[pnuμµm]?H|mΩ|mohm)\s*", str(part.get("val", "")), re.I
                )
            )
        )
    )


def _pad_key(part: Row, index: int) -> Key:
    pad = part["pads"][index]
    # 逻辑引脚号可能对应多个物理焊盘。没有物理 ID 时按封装内的序号区分。
    return part["des"], str(pad.get("id") or f"#{index}")


def infer_power_path_candidates(
    board: Row,
    members: Collection[str] | None = None,
    *,
    width_mm: float = 0.4,
    gap_mm: float = 0.15,
) -> tuple[Path, ...]:
    """按板面和网构造星形候选。并脚取最大铜面，固定端点以便公平复核不同位姿。
    默认线宽、净距仅用于比较通道，不代表载流能力或生产规则。
    """
    if not _number(width_mm) or not _number(gap_mm) or width_mm <= 0 or gap_mm < 0:
        raise ValueError("路径试算宽度或间距无效")
    parts = {p["des"]: p for p in board["components"] if members is None or p["des"] in members}
    nets: dict[tuple[str, str], dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    for d, part in parts.items():
        for i, pad in enumerate(part["pads"]):
            if pad.get("net"):
                nets[part["side"], pad["net"]][d].append(i)
    result = []
    for (_, net), pins in sorted(nets.items()):
        if len(pins) < 2:
            continue

        def area(d: str, i: int) -> float:
            pad = parts[d]["pads"][i]
            return float(pad.get("w", 0) * pad.get("h", 0))

        ends = {d: min((-area(d, i), i) for i in indices)[1] for d, indices in pins.items()}
        # 至少一处串联储能/取样、同网并脚或宽焊盘（约 2 mm²）。
        high = {
            d
            for d, i in ends.items()
            if is_series_element(parts[d]) or len(pins[d]) > 1 or area(d, i) >= 3100
        }
        if not high:
            continue
        root = min((-len(parts[d]["pads"]), -len(pins[d]), d) for d in pins)[2]
        for d in sorted(pins.keys() - {root}):
            if d not in high and root not in high:
                continue
            a, b = _pad_key(parts[root], ends[root]), _pad_key(parts[d], ends[d])
            result.append(Path(repr((a, b)), a, b, net, width_mm, gap_mm))
    return tuple(result)


def layout_passages(
    board: Row, poses: Mapping[str, Pose], paths: tuple[Path, ...]
) -> tuple[Passage, ...]:
    """输入 mil，向冷备的毫米复核器提供完整同层焊盘。支持搜索中的部分布局。"""
    layers: dict[str, dict[Key, Box]] = defaultdict(dict)
    nets: dict[Key, str] = {}
    for part in board["components"]:
        d = part["des"]
        if d not in poses:
            continue
        for i, pad in enumerate(part["pads"]):
            key = _pad_key(part, i)
            if key in nets:
                raise ValueError(f"重复的物理焊盘标识 {key}")
            nets[key] = pad.get("net") or ""
            x, y, r, t = geo.pad_world_bbox(pad, *poses[d])
            layers[part["side"]][key] = (x * MIL_MM, y * MIL_MM, r * MIL_MM, t * MIL_MM)
    passages: list[Passage] = []
    for layer, boxes in sorted(layers.items()):
        active = tuple(p for p in paths if p.start in boxes and p.end in boxes)
        if not active:
            continue
        if any(nets[p.start] != p.net or nets[p.end] != p.net for p in active):
            raise ValueError("功率候选端点网络已变化")
        study = PathStudy(layer, "同层直连试算", active, tuple((k, nets[k]) for k in sorted(boxes)))
        passages.extend(assess_paths(study, scope=layer, boxes=boxes))
    return tuple(passages)


def score_layout_power_paths(
    board: Row,
    poses: Mapping[str, Pose] | None = None,
    *,
    paths: tuple[Path, ...] | None = None,
    members: Collection[str] | None = None,
) -> Row:
    """异网交叉和不足净距均计为冲突，每对只计一次。"""
    if poses is None:
        poses = {p["des"]: (p["x"], p["y"], p["ang"]) for p in board["components"]}
    if paths is None:
        paths = infer_power_path_candidates(board, members)
    rows = layout_passages(board, poses, paths)
    if len(rows) != len(paths):
        raise ValueError("候选路径端点缺失或跨面")
    # 区分中心线相交和仅净距不足。仅检查已由 assess_paths 判为冲突的异网对。
    centers: dict[Key, Point] = {}
    for part in board["components"]:
        if part["des"] not in poses:
            continue
        x, y, angle = poses[part["des"]]
        for i, pad in enumerate(part["pads"]):
            dx, dy = geo.rot_pt(pad["x"], pad["y"], angle)
            centers[_pad_key(part, i)] = (x + dx, y + dy)
    segments = {r.path.role: (centers[r.path.start], centers[r.path.end]) for r in rows}
    conflicts = [(r.path.role, other) for r in rows for other in r.conflicts if r.path.role < other]
    crossings = sum(_between(*segments[a], *segments[b]) <= 1e-8 for a, b in conflicts)
    clear = sum(p.clear for p in rows)
    return dict(
        path_count=len(rows),
        clear_count=clear,
        clear_ratio=clear / len(rows) if rows else 1.0,
        obstacle_count=sum(len(p.obstacles) for p in rows),
        conflict_count=len(conflicts),
        crossing_count=crossings,
        clearance_conflict_count=len(conflicts) - crossings,
        total_span_mm=round(sum(p.span_mm for p in rows), 6),
    )
