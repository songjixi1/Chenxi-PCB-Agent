"""布局方案与 Phase 3.1 质量门禁的只读桥接。

本模块复用 ``generic_board.audit_physical_layout`` 的物理本体/焊盘/丝印/
并联去耦审计，只做两件事：

1. 把一次候选位姿推进成与基线可比较的缺陷集合，禁止新增缺陷；
2. 计算连接器贴边、去耦成对间距、关键网络 HPWL、飞线交叉等评价指标。

它不执行任何 EDA 写入，也不改变资产质量等级。既有缺陷始终单列保留。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import contracts as c

from .generic_board import (
    _is_two_pin_capacitor,
    audit_physical_layout,
    box_gap,
    check_connector_edge_placement,
    compute_generic_hpwl,
    compute_ratsnest_crossings,
    world_bbox,
)

Point = tuple[float, float]
Pose = tuple[float, float, float]


@dataclass(frozen=True)
class LayoutQualityMetrics:
    """布局质量评价；数值全部来自当前板级几何和既有通用评估函数。"""

    connector_edge_mil: dict[str, float]
    connector_violations: tuple[str, ...]
    decoupling_pair_gaps_mil: dict[str, float]
    decoupling_violations: tuple[str, ...]
    critical_hpwl_mil: dict[str, float]
    critical_total_mil: float
    interface_signal_hpwl_mil: dict[str, float]
    interface_signal_total_mil: float
    objective_hpwl_mil: dict[str, float]
    objective_total_mil: float
    ratsnest_crossings: int
    physical_min_gap_mil: float
    physical_min_pair: tuple[str, str]
    physical_defect_tokens: tuple[str, ...]
    silk_defect_tokens: tuple[str, ...]
    decoupling_defect_tokens: tuple[str, ...]
    connector_defect_tokens: tuple[str, ...]
    defect_tokens: tuple[str, ...]
    oob_count: int
    body_overlap_count: int
    pad_overlap_count: int
    pad_body_overlap_count: int
    silk_defect_counts: dict[str, int]
    connector_violation_count: int
    parallel_decoupling_violation_count: int
    body_geometry_verified: bool


def _poses(board: Mapping[str, Any]) -> dict[str, Pose]:
    return {
        str(comp["des"]): (float(comp["x"]), float(comp["y"]), float(comp["ang"]))
        for comp in board["components"]
    }


def _parallel_cap_gaps(board: Mapping[str, Any]) -> dict[str, float]:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for comp in board["components"]:
        if not _is_two_pin_capacitor(comp):
            continue
        nets = sorted(str(pad.get("net") or "").strip() for pad in comp["pads"])
        groups[(nets[0], nets[1])].append(comp)
    result: dict[str, float] = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        boxes = {
            str(comp["des"]): world_bbox(
                comp["bbox"], float(comp["x"]), float(comp["y"]), float(comp["ang"])
            )
            for comp in members
        }
        names = sorted(boxes)
        for i, left in enumerate(names):
            for right in names[i + 1 :]:
                result[f"{left}↔{right}"] = round(box_gap(boxes[left], boxes[right]), 2)
    return dict(sorted(result.items()))


def _defect_token_sets(
    audit: Mapping[str, Any], connector_check: Mapping[str, Any]
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    physical: set[str] = set()
    physical.update(f"oob:{des}" for des in audit["oob_components"])
    for row in audit["body_overlaps"]:
        physical.add(f"body_overlap:{row['a']}:{row['b']}")
    for row in audit["pad_overlaps"]:
        physical.add(f"pad_overlap:{row['a']}.{row['a_pad']}:{row['b']}.{row['b_pad']}")
    for row in audit["pad_body_overlaps"]:
        physical.add(f"pad_body:{row['a']}.{row['a_pad']}:{row['b']}")
    decoupling = {
        f"decoupling:{row['a']}:{row['b']}"
        for row in audit["parallel_decoupling_check"]["violations"]
    }
    silk_audit = audit["silkscreen_audit"]
    silk: set[str] = set()
    for row in silk_audit["inverted_items"]:
        silk.add(f"silk_inverted:{row['designator']}")
    silk.update(f"silk_oob:{des}" for des in silk_audit["oob_items"])
    for row in silk_audit["pad_overlaps"]:
        silk.add(f"silk_pad:{row['designator']}")
    for row in silk_audit["body_occluded"]:
        silk.add(f"silk_body:{row['designator']}")
    for row in silk_audit["silk_overlaps"]:
        silk.add(f"silk_overlap:{row['a']}:{row['b']}")
    connectors = {f"connector_edge:{row['designator']}" for row in connector_check["violations"]}
    return (
        tuple(sorted(physical)),
        tuple(sorted(silk)),
        tuple(sorted(decoupling)),
        tuple(sorted(connectors)),
    )


class LayoutQualityGate:
    """绑定一张同源板与统一图的质量门禁。"""

    def __init__(
        self,
        graph: c.UnifiedCircuitGraph,
        board: Mapping[str, Any],
        *,
        critical_nets: Iterable[str] = (),
        objective_nets: Iterable[str] | None = None,
        connector_designators: Iterable[str] | None = None,
    ) -> None:
        self.graph = graph
        self.board = dict(board)
        board_components = {str(comp["uid"]): comp for comp in board["components"]}
        if set(board_components) != set(graph.components):
            raise ValueError("质量门禁板与统一图组件集合不一致")
        self.designator_by_uid: dict[str, str] = {}
        for uid, comp in board_components.items():
            designator = str(comp["des"])
            if designator != graph.components[uid].designator:
                raise ValueError("质量门禁位号与统一图不一致")
            place = graph.pcb_placements[uid]
            if (
                abs(float(comp["x"]) - place.x_mil) > 0.01
                or abs(float(comp["y"]) - place.y_mil) > 0.01
                or abs(float(comp["ang"]) - place.angle_deg) > 0.01
            ):
                raise ValueError("质量门禁位姿与统一图不一致")
            self.designator_by_uid[uid] = designator
        self.uid_by_designator = {
            designator: uid for uid, designator in self.designator_by_uid.items()
        }
        self.base_poses = _poses(self.board)
        if connector_designators is None:
            detected = check_connector_edge_placement(self.board, self.base_poses)
            self.connector_designators = tuple(
                sorted(str(row["designator"]) for row in detected["checked_connectors"])
            )
        else:
            given = set(connector_designators)
            missing = sorted(given - set(self.base_poses))
            if missing:
                raise ValueError(f"未知连接器位号：{missing}")
            self.connector_designators = tuple(sorted(given))
        self.critical_nets = tuple(sorted(set(critical_nets)))
        known_nets = {
            str(pad.get("net"))
            for comp in board["components"]
            for pad in comp["pads"]
            if pad.get("net")
        }
        missing_nets = sorted(set(self.critical_nets) - known_nets)
        if missing_nets:
            raise ValueError(f"未知关键网络：{missing_nets}")
        objective = (
            self.critical_nets if objective_nets is None else tuple(sorted(set(objective_nets)))
        )
        missing_objective = sorted(set(objective) - known_nets)
        if missing_objective:
            raise ValueError(f"未知目标网络：{missing_objective}")
        self.objective_nets = objective
        connector_nets = {
            str(pad.get("net"))
            for comp in board["components"]
            if str(comp["des"]) in self.connector_designators
            for pad in comp["pads"]
            if pad.get("net")
        }
        resource_nets = {
            key
            for key, net in graph.nets.items()
            if net.power_symbol_names or net.net_class in (c.NetClass.POWER, c.NetClass.GROUND)
        }
        self.interface_signal_nets = tuple(sorted(connector_nets - resource_nets))
        self.baseline_tokens = set(token for group in self._tokens(self.board) for token in group)
        self.baseline_metrics = self.metrics(
            {uid: (float(comp["x"]), float(comp["y"])) for uid, comp in board_components.items()}
        )
        self.baseline_objective_hpwl = dict(self.baseline_metrics.objective_hpwl_mil)

    def _board_at(self, points: Mapping[str, Point]) -> dict[str, Any]:
        components: list[dict[str, Any]] = []
        for comp in self.board["components"]:
            uid = str(comp["uid"])
            if uid in points:
                x, y = points[uid]
                components.append({**comp, "x": round(float(x), 4), "y": round(float(y), 4)})
            else:
                components.append(comp)
        return {**self.board, "components": components}

    def _points_for_board(self, board: Mapping[str, Any]) -> dict[str, Point]:
        return {
            str(comp["uid"]): (float(comp["x"]), float(comp["y"])) for comp in board["components"]
        }

    def _tokens(
        self, board: Mapping[str, Any]
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        poses = _poses(board)
        audit = audit_physical_layout(dict(board))
        connector = check_connector_edge_placement(
            dict(board),
            poses,
            connector_designators=set(self.connector_designators),
        )
        return _defect_token_sets(audit, connector)

    def new_defects(self, points: Mapping[str, Point]) -> tuple[str, ...]:
        board_at = self._board_at(points)
        current = {token for group in self._tokens(board_at) for token in group}
        if self.objective_nets:
            _, per_net = compute_generic_hpwl(board_at, _poses(board_at))
            for key in self.objective_nets:
                before = self.baseline_objective_hpwl.get(key)
                after = per_net.get(key)
                if before is not None and after is not None and after > before + 1e-6:
                    current.add(f"net_hpwl_worsened:{key}")
        return tuple(sorted(current - self.baseline_tokens))

    def interface_hpwl(self, points: Mapping[str, Point]) -> float:
        """快速计算接口信号网络焊盘级 HPWL 总量，供搜索目标使用。"""
        board_at = self._board_at(points)
        _, per_net = compute_generic_hpwl(board_at, _poses(board_at))
        return round(sum(per_net.get(key, 0.0) for key in self.interface_signal_nets), 4)

    def metrics(self, points: Mapping[str, Point]) -> LayoutQualityMetrics:
        board_at = self._board_at(points)
        poses = _poses(board_at)
        audit = audit_physical_layout(board_at)
        connector = check_connector_edge_placement(
            board_at,
            poses,
            connector_designators=set(self.connector_designators),
        )
        physical, silk, decoupling, connector_tokens = _defect_token_sets(audit, connector)
        _, per_net = compute_generic_hpwl(board_at, poses)
        critical = {key: round(per_net[key], 4) for key in self.critical_nets if key in per_net}
        interface_signal = {
            key: round(per_net[key], 4) for key in self.interface_signal_nets if key in per_net
        }
        objective = {key: round(per_net[key], 4) for key in self.objective_nets if key in per_net}
        crossings = compute_ratsnest_crossings(board_at, poses)
        silk_audit = audit["silkscreen_audit"]
        connector_edges = {
            str(row["designator"]): float(row["edge_distance_mil"])
            for row in connector["checked_connectors"]
        }
        pair_gaps = _parallel_cap_gaps(board_at)
        physical_pair = audit["global_min_physical_clearance_pair"]
        return LayoutQualityMetrics(
            connector_edge_mil=dict(sorted(connector_edges.items())),
            connector_violations=tuple(
                sorted(str(row["designator"]) for row in connector["violations"])
            ),
            decoupling_pair_gaps_mil=pair_gaps,
            decoupling_violations=tuple(
                sorted(
                    str(row["a"]) + "↔" + str(row["b"])
                    for row in audit["parallel_decoupling_check"]["violations"]
                )
            ),
            critical_hpwl_mil=critical,
            critical_total_mil=round(sum(critical.values()), 4),
            interface_signal_hpwl_mil=interface_signal,
            interface_signal_total_mil=round(sum(interface_signal.values()), 4),
            objective_hpwl_mil=objective,
            objective_total_mil=round(sum(objective.values()), 4),
            ratsnest_crossings=int(crossings["total_crossings"]),
            physical_min_gap_mil=float(audit["global_min_physical_clearance_mil"]),
            physical_min_pair=(str(physical_pair[0]), str(physical_pair[1])),
            physical_defect_tokens=physical,
            silk_defect_tokens=silk,
            decoupling_defect_tokens=decoupling,
            connector_defect_tokens=connector_tokens,
            defect_tokens=tuple(
                sorted(set(physical) | set(silk) | set(decoupling) | set(connector_tokens))
            ),
            oob_count=int(audit["oob_count"]),
            body_overlap_count=int(audit["body_overlap_count"]),
            pad_overlap_count=int(audit["pad_overlap_count"]),
            pad_body_overlap_count=int(audit["pad_body_overlap_count"]),
            silk_defect_counts={
                "visible": int(silk_audit["visible_count"]),
                "inverted": int(silk_audit["inverted_count"]),
                "overlap": int(silk_audit["silk_overlap_count"]),
                "pad_overlap": int(silk_audit["pad_overlap_count"]),
                "body_occluded": int(silk_audit["body_occluded_count"]),
                "oob": int(silk_audit["oob_count"]),
            },
            connector_violation_count=int(connector["violation_count"]),
            parallel_decoupling_violation_count=int(
                audit["parallel_decoupling_check"]["violation_count"]
            ),
            body_geometry_verified=bool(audit["body_geometry_verified"]),
        )
