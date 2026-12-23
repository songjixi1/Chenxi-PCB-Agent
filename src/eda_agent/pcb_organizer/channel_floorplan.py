"""跨模块区域与通道的几何代价。共享网络只估算连接空间，不规定串接或铺铜方式。"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Mapping
from itertools import combinations, product
from math import dist, hypot, isfinite
from typing import TYPE_CHECKING

from . import generic_board as geo
from .channel_geometry import review_geometry
from .constraint_graph import component_box
from .power_paths import MIL_MM, Box, Key, Path, Point, Pose, Row, _between, _box_gap, _pad_key

if TYPE_CHECKING:
    from .board_channels import ChannelPlan

PadTarget = tuple[Row, str, Row]


def _tree(points: dict[Key, Point], roots: tuple[Key, ...] = ()) -> Iterator[tuple[Key, Key]]:
    """按当前几何求最小生成树，避免高扇出公共网把所有支路拉向单一中心。"""
    if len(points) < 2:
        return
    seeds = roots or (min(points),)
    waiting = {
        k: min((dist(points[k], points[u]), u) for u in seeds) for k in points if k not in seeds
    }
    while waiting:
        nxt = min(waiting, key=lambda k: (waiting[k][0], k))
        _, prev = waiting.pop(nxt)
        yield prev, nxt
        for k in waiting:
            waiting[k] = min(waiting[k], (dist(points[k], points[nxt]), nxt))


def _position(pad: Row, at: Pose) -> Point:
    dx, dy = geo.rot_pt(pad["x"], pad["y"], at[2])
    return at[0] + dx, at[1] + dy


def _center(box: Box) -> Point:
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


def _facing(center: Point, pin: Point, target: Point) -> float:
    """引脚朝外方向与目标的余弦损失。中心焊盘没有方向偏好。"""
    dx, dy = pin[0] - center[0], pin[1] - center[1]
    tx, ty = target[0] - center[0], target[1] - center[1]
    scale = hypot(dx, dy) * hypot(tx, ty)
    return 1 - (dx * tx + dy * ty) / scale if scale else 0.0


def _adjacent(local: Box, anchor: Box, offset: Point, gap: float) -> Iterator[Point]:
    """对齐同网焊盘，沿外框四边留出正对及错位出线备选。"""
    for axis in (0, 1):
        tangent = 1 - axis
        step = (local[tangent + 2] - local[tangent]) / 2 + gap
        for normal in (anchor[axis] - local[axis + 2] - gap, anchor[axis + 2] - local[axis] + gap):
            for shift in (0.0, -step, step):
                along = offset[tangent] + shift
                yield (along, normal) if axis else (normal, along)


def shared_corridors(board: Row, poses: Mapping[str, Pose], plan: ChannelPlan) -> tuple[Path, ...]:
    """公共轨所有物理端点均须纳入，优先在同面连通；异面桥段留给换层复核。"""
    pads = {
        _pad_key(p, i): (pad, set(geo.copper_layers(p, pad)))
        for p in board["components"]
        for i, pad in enumerate(p["pads"])
    }
    supply = {rail["net"] for rail in plan.rails}
    result = [p for p in plan.paths if plan.details[p.role]["kind"] == "critical"]
    for net, keys in plan.domains.items():
        points: dict[Key, Point] = {}
        for k in keys:
            at = poses.get(k[0])
            pad = pads[k][0]
            # 缺坐标时仅保留待核端点，几何复核会将整组标为 UNKNOWN。
            points[k] = (
                _position(pad, at)
                if at
                and len(at) == 3
                and all(
                    isinstance(v, (int, float)) and isfinite(v)
                    for v in (*at, pad.get("x"), pad.get("y"))
                )
                else (0.0, 0.0)
            )
        kind = "supply" if net in supply else "return"
        # 先连接共同面的端点。通孔可成为两面共享的连接点，不虚构新过孔。
        both = [k for k in keys if len(pads[k][1]) > 1]
        edges = list(_tree({k: points[k] for k in both}))
        for side in ("Top", "Bottom"):
            group = {k: points[k] for k in keys if side in pads[k][1]}
            if not group:
                continue
            # 多个通孔已经连成主干，其他端点逐个并入当前最近的树枝。
            edges.extend(_tree(group, tuple(both)))
        if not both and len(edges) < len(keys) - 1:
            cross = (
                (dist(points[k], points[q]), k, q)
                for k, q in combinations(keys, 2)
                if not pads[k][1].intersection(pads[q][1])
            )
            pair = min(cross, default=None)
            if pair:
                edges.append((pair[1], pair[2]))
        for a, b in edges:
            result.append(
                Path(f"{kind}-tree-{len(result) + 1}", a, b, net, plan.width_mm, plan.gap_mm)
            )
    return tuple(result)


class ChannelGuide:
    """从整板端点建立分区与摆件的软偏好，不改模块归属或任何硬约束。"""

    def __init__(
        self,
        plan: ChannelPlan,
        parts: dict[str, Row],
        owners: dict[str, str],
        fixed: Mapping[str, Pose],
    ):
        self.parts = parts
        self.pads = {_pad_key(p, i): pad for p in parts.values() for i, pad in enumerate(p["pads"])}
        self.owners = owners
        self.plan = plan
        self.fixed = {
            k: _position(pad, fixed[k[0]]) for k, pad in self.pads.items() if k[0] in fixed
        }
        self.obstacles = [
            (self.pads[key].get("net"), geo.pad_world_bbox(self.pads[key], *fixed[key[0]]))
            for key in self.fixed
            if not plan.legacy
        ]
        self.critical = [p for p in plan.paths if plan.details[p.role]["kind"] == "critical"]
        self.probes = tuple(
            path for path in plan.paths if plan.details[path.role]["kind"] != "critical"
        )
        self.loads = {
            source: [key for key in rail["endpoints"] if key[0] != source[0]]
            for rail in plan.rails
            if rail["direction"] in ("CANDIDATE", "USER_CONFIRMED")
            for source in rail["source_candidates"]
        }
        self.local: dict[str, list[tuple[Key, Key, float]]] = defaultdict(list)
        self.affinity: dict[tuple[str, str], float] = defaultdict(float)
        # 仅有外部口的公共网缺少内部供、受电依据。保留全局通道树与检查，
        # 避免把每对接口当双向电源拉近，造成重复通道的局部外围互相挤占。
        ports_only = {r["net"] for r in plan.rails if r["endpoints"] == r["external_ports"]}
        probes = {
            role
            for p in plan.paths
            if p.net in ports_only
            for role in (p.role, *plan.details[p.role].get("returns", []))
        }
        for p in plan.paths:
            if p.role in probes:
                continue
            a, b = p.start, p.end
            kind = plan.details[p.role]["kind"]
            # 关键脚对优先，公共供电按支路数归一。避免分布式负载全挤到源端。
            weight = 2.0 if kind == "critical" else 1.0 / len(plan.domains[p.net])
            self.local[a[0]].append((a, b, weight))
            self.local[b[0]].append((b, a, weight))
            if kind == "return":
                continue
            u, v = owners[a[0]], owners[b[0]]
            self.affinity[u, v] += weight
            self.affinity[v, u] += weight

    def cost(self, centers: Mapping[str, Point], pitch: float) -> float:
        """比较整个候选分区的供回通道长度、关键脚跨度和各网络的投影交叉。"""

        def pos(k: Key) -> Point:
            return self.fixed.get(k, centers[self.owners[k[0]]])

        links = [(p.net, pos(p.start), pos(p.end), 2.0) for p in self.critical]
        for net, keys in self.plan.domains.items():
            unique = {pos(k): k for k in keys}
            points = {k: pt for pt, k in unique.items()}
            links.extend((net, points[a], points[b], 0.6) for a, b in _tree(points))
        lines = [(net, a, b, w) for net, a, b, w in links if a != b]
        length = sum(dist(a, b) * w for _, a, b, w in lines)
        crosses = sum(
            1
            for (net, a, b, _), (other, u, v, _) in combinations(lines, 2)
            if net != other and a not in (u, v) and b not in (u, v) and _between(a, b, u, v) < 1e-7
        )
        radius = (self.plan.width_mm / 2 + self.plan.gap_mm) / MIL_MM
        blocked = sum(
            weight
            for net, start, end, weight in lines
            for other, box in self.obstacles
            if net != other and _box_gap(start, end, box) < radius
        )
        return length + (crosses + blocked) * pitch

    def links(
        self, d: str, poses: Mapping[str, Pose], centers: Mapping[str, Point]
    ) -> list[tuple[Row, Point, float]]:
        """已定位用真实焊盘，未定位只给跨区方向。保留共用件和电源分支的活动空间。"""
        links = []
        for a, b, w in self.local.get(d, ()):
            if b[0] in poses:
                links.append((self.pads[a], _position(self.pads[b], poses[b[0]]), w))
            elif self.owners[d] != self.owners[b[0]]:
                links.append((self.pads[a], centers[self.owners[b[0]]], w * 0.4))
        return links

    def pin_cost(self, name: str, poses: Mapping[str, Pose]) -> float:
        """对实际焊盘计算输出朝向、关键脚正对和自身异网阻挡。"""

        def point(key: Key) -> Point:
            return _position(self.pads[key], poses[key[0]])

        cost = 0.0
        radius = (self.plan.width_mm / 2 + self.plan.gap_mm) / MIL_MM
        for source, loads in self.loads.items():
            if source[0] == name and loads:
                xs, ys = zip(*(point(key) for key in loads), strict=True)
                target = sum(xs) / len(xs), sum(ys) / len(ys)
                cost += 120 * _facing(
                    _center(component_box(self.parts[name], poses[name])), point(source), target
                )
        for path in self.critical:
            if name not in (path.start[0], path.end[0]):
                continue
            start, end = point(path.start), point(path.end)
            cost += dist(start, end)
            for key, pin, target in ((path.start, start, end), (path.end, end, start)):
                part, at = self.parts[key[0]], poses[key[0]]
                cost += 90 * _facing(_center(component_box(part, at)), pin, target)
                cost += 600 * sum(
                    _box_gap(start, end, geo.pad_world_bbox(pad, *at)) < radius
                    for pad in part["pads"]
                    if pad.get("net") != path.net
                )
        return cost

    def _score(self, board: Row, poses: dict[str, Pose]) -> tuple[int, float]:
        paths = shared_corridors(board, poses, self.plan)
        rows = review_geometry(board, poses, paths)
        unknown = critical = blocked = 0
        cost = 0.0
        for path in paths:
            row = rows[path.role]
            unknown += row["status"] == "UNKNOWN"
            risk = row["status"] == "RISK"
            critical += risk and path.role in self.plan.details
            if path.role in self.plan.details:
                blocked += any(key[0] in (path.start[0], path.end[0]) for key in row["obstacles"])
            cost += 10 * risk + 4 * len(row["conflicts"]) + 2 * len(row["obstacles"])
            cost += (row["span_mm"] or 0) * (0.5 if path.role in self.plan.details else 0.06)
        direct = review_geometry(board, poses, self.probes, simultaneous=False)
        for path in self.probes:
            row = direct[path.role]
            unknown += row["status"] == "UNKNOWN"
            weight = 8 if self.plan.details[path.role]["kind"] == "supply" else 2
            cost += weight * (row["status"] == "RISK") + 0.2 * len(row["obstacles"])
        return unknown, cost + 25 * critical + 12 * blocked

    def _orient_groups(
        self,
        board: Row,
        poses: dict[str, Pose],
        fixed: set[str],
        gap: float,
        inside: Callable[[Box], bool],
    ) -> None:
        """只刚性旋转完整可动的输出模块，不改变板面或模块归属。"""
        for owner in sorted({self.owners[key[0]] for key in self.loads}):
            names = sorted(name for name in poses if self.owners[name] == owner)
            if len(names) < 2 or fixed.intersection(names):
                continue
            group = [component_box(self.parts[name], poses[name]) for name in names]
            cx = (min(box[0] for box in group) + max(box[2] for box in group)) / 2
            cy = (min(box[1] for box in group) + max(box[3] for box in group)) / 2
            others = {
                name: component_box(self.parts[name], at)
                for name, at in poses.items()
                if name not in names
            }

            def rank(trial: dict[str, Pose], members: list[str] = names) -> tuple[int, float]:
                unknown, cost = self._score(board, trial)
                return unknown, cost + sum(self.pin_cost(name, trial) for name in members) / 100

            best = rank(poses)
            winner = poses
            for angle in (90.0, 180.0, 270.0):
                candidate = poses.copy()
                for name in names:
                    x, y, initial = poses[name]
                    dx, dy = geo.rot_pt(x - cx, y - cy, angle)
                    at = geo.plan_pose((cx + dx, cy + dy, (initial + angle) % 360))
                    box = component_box(self.parts[name], at)
                    if not inside(box) or any(
                        geo.box_gap(box, other) < gap for other in others.values()
                    ):
                        break
                    candidate[name] = at
                else:
                    score = rank(candidate)
                    if score < best:
                        best, winner = score, candidate
            poses.update(winner)

    def _manual_targets(self, checks: list[Row]) -> Iterator[tuple[str, list[PadTarget], float]]:
        """仅消费手册复核已核对脚号、同网和共层的候选，不据此确认归属。"""
        for check in checks:
            limit = check.get("max_distance_mm")
            candidates = (check.get("proximity") or {}).get("candidates", [])
            if not candidates or limit is None:
                continue
            owner = check["des"]
            chosen = min(candidates, key=lambda item: (item["max_envelope_gap_mm"], item["des"]))
            name = chosen["des"]
            anchors = []
            for pair in chosen["distances"]:
                ends = [
                    [
                        pad
                        for pad in self.parts[device]["pads"]
                        if pad.get("num") == pair[field] and pad.get("net") == pair["net"]
                    ]
                    for device, field in ((name, "pad"), (owner, "pin"))
                ]
                if all(len(group) == 1 for group in ends):
                    anchors.append((ends[0][0], owner, ends[1][0]))
            if anchors and len(anchors) == len(chosen["distances"]):
                yield name, anchors, limit

    def _balance_supply(
        self,
        board: Row,
        poses: dict[str, Pose],
        protected: set[str],
        fixed: set[str],
        gap: float,
        inside: Callable[[Box], bool],
    ) -> None:
        """对直连受阻的源、负载和挡路件微调，在两轮间尝试整组汇流。"""
        buses = [rail for rail in self.plan.rails if not rail["source_candidates"]]
        supply = tuple(path for path in self.probes if path.role.startswith("supply-"))
        outline = board["outline"]
        bounds = tuple(float(outline[key]) for key in ("min_x", "min_y", "max_x", "max_y"))
        stages = set(self.plan.high_di_dt_devices) | {
            name
            for rail in self.plan.rails
            if rail["source_kind"] == "转换级"
            for name in rail["via_devices"]
        }
        entries: dict[str, list[tuple[Key, int]]] = defaultdict(list)
        for bus in buses:
            if edge := bus.get("planned_entry_edge"):
                index = ("left", "bottom", "right", "top").index(edge)
                for key in bus["endpoints"]:
                    if key[0] in stages:
                        entries[key[0]].append((key, index))

        def edge_distance(name: str, trial: dict[str, Pose]) -> float:
            return sum(
                abs(_position(self.pads[key], trial[name])[index % 2] - bounds[index])
                for key, index in entries.get(name, ())
            )

        boxes = {name: component_box(self.parts[name], at) for name, at in poses.items()}
        pad_gap = max(gap, geo.pad_clearance(board, gap))

        def assess(trial: dict[str, Pose]) -> tuple[tuple[float, ...], float, Counter[str]]:
            paths = shared_corridors(board, trial, self.plan)
            tree = review_geometry(board, trial, paths)
            risks = Counter(path.net for path in paths if tree[path.role]["status"] == "RISK")
            critical = sum(tree[path.role]["status"] == "RISK" for path in self.critical)
            blocked = sum(
                any(key[0] in (path.start[0], path.end[0]) for key in tree[path.role]["obstacles"])
                for path in self.critical
            )
            conflicts = sum(len(row["conflicts"]) for row in tree.values()) // 2
            rail_risks = tuple(risks[rail["net"]] for rail in self.plan.rails)
            return_risks = sum(
                row["status"] == "RISK" for role, row in tree.items() if role.startswith("return-")
            )
            span = round(sum(tree[path.role]["span_mm"] or 0 for path in self.critical), 4)
            tree_limits = (critical, span, blocked, conflicts, return_risks, *rail_risks)
            if limits and any(new > old for new, old in zip(tree_limits, limits, strict=False)):
                return (), float("inf"), Counter()
            direct = review_geometry(board, trial, self.probes, simultaneous=False)
            unknown = sum(row["status"] == "UNKNOWN" for row in (*tree.values(), *direct.values()))
            pressure: Counter[str] = Counter()
            for path in (*supply, *paths):
                if not path.role.startswith("supply-"):
                    continue
                row = tree.get(path.role) or direct[path.role]
                if row["status"] == "RISK":
                    pressure.update({key[0] for key in (path.start, path.end, *row["obstacles"])})
            probes = sum(direct[path.role]["status"] == "RISK" for path in supply)
            returns = sum(
                row["status"] == "RISK"
                for role, row in direct.items()
                if role.startswith("return-")
            )
            counts = (*tree_limits, unknown, probes, returns)
            cost: float = (
                12 * probes
                + 10 * sum(rail_risks)
                + 5 * sum(risks.values())
                + 4 * conflicts
                + 2 * returns
            )
            cost += sum(
                (row["span_mm"] or 0) * (0.6 if role.startswith("critical-") else 0.02)
                for role, row in tree.items()
            )
            for bus in buses:
                cost += 0.1 * sum(
                    tree[path.role]["span_mm"] or 0 for path in paths if path.net == bus["net"]
                )
            cost += 0.02 * sum(edge_distance(name, trial) for name in entries)
            return counts, cost, pressure

        limits: tuple[float, ...] = ()
        limits, best, pressure = assess(poses)

        def search(names: list[str], step: float, reach: int, budget: int) -> None:
            nonlocal best, pressure
            group = [boxes[name] for name in names]
            cx = (min(box[0] for box in group) + max(box[2] for box in group)) / 2
            cy = (min(box[1] for box in group) + max(box[3] for box in group)) / 2
            others = {name: box for name, box in boxes.items() if name not in names}
            centers = [
                (cx + dx * step, cy + dy * step)
                for dx, dy in product(range(-reach, reach + 1), repeat=2)
            ]
            angles = (0,) if buses and len(names) > 1 else (0, 90, 180, 270)
            options = []
            for center, angle in product(centers, angles):
                trial = poses.copy()
                for name in names:
                    px, py, initial = poses[name]
                    dx, dy = geo.rot_pt(px - cx, py - cy, angle)
                    at = geo.plan_pose((center[0] + dx, center[1] + dy, (initial + angle) % 360))
                    box = component_box(self.parts[name], at)
                    if not inside(box) or any(
                        geo.box_gap(box, other) < pad_gap
                        and (
                            self.parts[name]["side"] == self.parts[peer]["side"]
                            or geo.cross_side_blocked(
                                geo.physical_features(self.parts[name], at),
                                geo.physical_features(self.parts[peer], poses[peer]),
                                pad_gap,
                            )
                        )
                        for peer, other in others.items()
                    ):
                        break
                    trial[name] = at
                else:
                    if trial != poses:
                        preference = (
                            self.pin_cost(names[0], trial) + edge_distance(names[0], trial)
                            if buses and len(names) == 1
                            else dist(center, (cx, cy))
                        )
                        options.append((preference, trial))
            winner = poses
            for _, trial in sorted(options, key=lambda entry: entry[0])[:budget]:
                counts, cost, focus = assess(trial)
                if (
                    cost < best
                    and all(new <= old for new, old in zip(counts, limits, strict=True))
                    and geo.check_parallel_decoupling_layout(board, trial, metadata_only=True)[
                        "passed"
                    ]
                ):
                    winner, best, pressure = trial, cost, focus
            poses.update(winner)
            for name in names:
                boxes[name] = component_box(self.parts[name], poses[name])

        def clear_exits() -> None:
            for name in sorted(pressure.keys() - fixed, key=lambda key: (-pressure[key], key))[:16]:
                box = boxes[name]
                step = min(box[2] - box[0], box[3] - box[1]) / 2 + gap
                search([name], step * (0.5 if buses else 0.7), 2, 12)

        clear_exits()
        owners = {
            self.owners[key[0]]
            for rail in self.plan.rails
            for key in rail["endpoints"]
            if key[0] in stages
        }
        for owner in sorted(owners)[:8]:
            names = sorted(
                name for name in poses if self.owners[name] == owner and name not in protected
            )
            if len(names) >= 2 or (names and names[0] in entries):
                search(names, pad_gap * (3 if buses else 2.25), 5, 64)
        clear_exits()

    def _align_bypass(
        self,
        board: Row,
        poses: dict[str, Pose],
        fixed: set[str],
        manual: list[tuple[str, list[PadTarget], float]],
    ) -> None:
        """单件反向受并联约束阻挡时，仅联动外框不变、未受保护的一对电容。"""
        for name, targets, limit in manual:
            if name in fixed:
                continue

            def distance(at: Pose, pairs: list[PadTarget] = targets) -> float:
                return MIL_MM * max(
                    geo.box_gap(
                        geo.pad_world_bbox(pad, *at), geo.pad_world_bbox(anchor, *poses[peer])
                    )
                    for pad, peer, anchor in pairs
                )

            if distance(poses[name]) <= limit:
                continue
            trial = poses.copy()
            px, py, angle = trial[name]
            trial[name] = (px, py, (angle + 180) % 360)
            if distance(trial[name]) > limit:
                continue
            errors = geo.check_parallel_decoupling_layout(board, trial, metadata_only=True)[
                "violations"
            ]
            if len(errors) != 1 or name not in (errors[0]["a"], errors[0]["b"]):
                continue
            peer = errors[0]["b"] if name == errors[0]["a"] else errors[0]["a"]
            if peer in fixed or any(peer == cap for cap, _, _ in manual):
                continue
            px, py, angle = trial[peer]
            trial[peer] = (px, py, (angle + 180) % 360)
            if (
                all(
                    component_box(self.parts[key], trial[key])
                    == component_box(self.parts[key], poses[key])
                    for key in (name, peer)
                )
                and geo.check_parallel_decoupling_layout(board, trial, metadata_only=True)["passed"]
            ):
                poses.update(trial)

    def refine(
        self,
        board: Row,
        poses: dict[str, Pose],
        protected: set[str],
        checks: list[Row],
        gap: float,
        inside: Callable[[Box], bool],
    ) -> dict[str, Pose]:
        """以完整分区为种子，局部候选逐个重建双面供回树，最终仍由初排独立验收。"""
        poses = poses.copy()
        fixed = protected | {
            name
            for name, part in self.parts.items()
            if part.get("kind") == "connector" or geo._is_connector_component(dict(part, des=""))
        }
        protected = fixed.copy()
        self._orient_groups(board, poses, fixed, gap, inside)
        boxes = {name: component_box(self.parts[name], at) for name, at in poses.items()}
        score = self._score(board, poses)
        pad_gap = max(gap, geo.pad_clearance(board, gap))

        def improve(
            name: str, targets: list[PadTarget], limit: float | None = None, *, shift: bool = False
        ) -> None:
            nonlocal score
            if name in fixed:
                return
            part = self.parts[name]
            same = {
                peer: box
                for peer, box in boxes.items()
                if peer != name and self.parts[peer]["side"] == part["side"]
            }
            opposite = [
                geo.physical_features(self.parts[peer], at)
                for peer, at in poses.items()
                if peer != name and peer not in same
            ]
            peers = [self.parts[peer] for peer in same if peer in self.plan.capacitor_devices]

            def proximity(at: Pose) -> float:
                if limit is None:
                    return 0.0
                worst = max(
                    geo.box_gap(
                        geo.pad_world_bbox(pad, *at), geo.pad_world_bbox(anchor, *poses[peer])
                    )
                    for pad, peer, anchor in targets
                )
                return max(0.0, worst * MIL_MM - limit)

            current = poses[name]
            center = _center(boxes[name])
            options: list[tuple[float, float, Pose]] = []
            for angle in (0.0, 90.0, 180.0, 270.0):
                local = component_box(part, (0.0, 0.0, angle))
                cx, cy = _center(local)
                sites = {(center[0] - cx, center[1] - cy)}
                if shift:
                    step = min(local[2] - local[0], local[3] - local[1]) / 2 + gap
                    sites.update(
                        (center[0] - cx + dx, center[1] - cy + dy)
                        for dx, dy in ((step, 0), (-step, 0), (0, step), (0, -step))
                    )
                offsets: dict[str, list[Point]] = defaultdict(list)
                for pad, peer, anchor in targets:
                    px, py = _position(anchor, poses[peer])
                    dx, dy = _position(pad, (0.0, 0.0, angle))
                    offsets[peer].append((px - dx, py - dy))
                for peer, points in offsets.items():
                    xs, ys = zip(*points, strict=True)
                    offset = sum(xs) / len(xs), sum(ys) / len(ys)
                    sites.update(_adjacent(local, boxes[peer], offset, gap + 0.01))
                    sites.update(_adjacent(local, boxes[peer], current[:2], gap + 0.01))
                    if limit is None:
                        for other, obstacle in same.items():
                            if other != peer and geo.box_gap(obstacle, boxes[peer]) <= max(
                                part["w"], part["h"]
                            ):
                                sites.update(_adjacent(local, obstacle, offset, gap + 0.01))
                for x, y in sorted(sites):
                    at = geo.plan_pose((x, y, angle))
                    box = component_box(part, at)
                    if (
                        at == current
                        or not inside(box)
                        or any(geo.box_gap(box, other) < gap for other in same.values())
                    ):
                        continue
                    if opposite:
                        features = geo.physical_features(part, at)
                        if any(
                            geo.cross_side_blocked(features, other, pad_gap) for other in opposite
                        ):
                            continue
                    trial = {**poses, name: at}
                    if (
                        name in self.plan.capacitor_devices
                        and peers
                        and not geo.check_parallel_decoupling_layout(
                            {"components": [part, *peers]}, trial, metadata_only=True
                        )["passed"]
                    ):
                        continue
                    options.append(
                        (
                            proximity(at),
                            self.pin_cost(name, trial) + 0.1 * dist(center, _center(box)),
                            at,
                        )
                    )
            best = (score[0], proximity(current), score[1] + self.pin_cost(name, poses) / 100)
            for excess, local_cost, at in sorted(options)[: 10 if targets else 6]:
                candidate = self._score(board, {**poses, name: at})
                rank = (candidate[0], excess, candidate[1] + local_cost / 100)
                if rank < best:
                    best, score = rank, candidate
                    poses[name], boxes[name] = at, component_box(part, at)

        manual = list(self._manual_targets(checks))
        for name, anchors, limit in manual:
            fixed.add(anchors[0][1])
            improve(name, anchors, limit)

        pairs: dict[str, list[PadTarget]] = defaultdict(list)
        for path in self.critical:
            pairs[path.end[0]].append((self.pads[path.end], path.start[0], self.pads[path.start]))
        for name in sorted(
            {path.start[0] for path in self.critical} | {key[0] for key in self.loads}
        ):
            improve(name, [], shift=True)
        for name in sorted(pairs, key=lambda key: (-len(pairs[key]), key)):
            improve(name, pairs[name])
        for name, anchors, limit in manual:
            improve(name, anchors, limit)
            fixed.add(name)
        paths = shared_corridors(board, poses, self.plan)
        rows = review_geometry(board, poses, paths)
        pressure: dict[str, int] = defaultdict(int)
        for path in paths:
            row = rows[path.role]
            if row["status"] == "RISK":
                for key in (path.start, path.end, *row["obstacles"]):
                    pressure[key[0]] += 1 + len(row["conflicts"])
        for name in sorted(pressure.keys() - fixed, key=lambda key: (-pressure[key], key))[:32]:
            improve(name, pairs.get(name, []), shift=True)
        if self.plan.supply_gaps is not None and any(
            rail["source_kind"] == "未定位"
            or (rail["source_kind"] == "外部端口" and len(rail["endpoints"]) > 2)
            for rail in self.plan.rails
        ):
            for name, anchors, _ in manual:
                peer = anchors[0][1]
                if self.owners[name] != self.owners[peer] or protected.intersection((name, peer)):
                    protected.update((name, peer))
            self._balance_supply(board, poses, protected, fixed, gap, inside)
            self._align_bypass(board, poses, protected, manual)
        return poses
