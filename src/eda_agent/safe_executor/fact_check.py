"""独立事实检查：给出几何、目标位置、丝印、3D 和检查覆盖。

这里不给出设计偏好或审批结论；模型根据事实决定取舍。所有检查可单独运行，
也可以消费官方 CLI 或本项目先前导出的事实文件。
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from eda_agent.pcb_organizer.generic_board import layout_geometry
from eda_agent.pcb_organizer.initial_layout import audit_initial_layout

Row = dict[str, Any]
DEFAULT_TOLERANCE_MIL = 2.0


def _pose(value: Any) -> tuple[float, float, float]:
    if isinstance(value, dict):
        return float(value["x_mil"]), float(value["y_mil"]), float(value["angle_deg"])
    if isinstance(value, (list, tuple)) and len(value) >= 3:
        return float(value[0]), float(value[1]), float(value[2])
    raise ValueError("目标坐标须为 [x_mil, y_mil, angle_deg] 或对象")


def _angle_delta(left: float, right: float) -> float:
    value = (left - right) % 360.0
    return min(value, 360.0 - value)


def compare_targets(
    board: Row,
    targets: Row,
    *,
    tolerance_mil: float = DEFAULT_TOLERANCE_MIL,
    angle_tolerance_deg: float = 0.1,
    fixed: list[str] | None = None,
) -> Row:
    """逐实例比较目标与实读坐标，不用实读值反填缺失目标。"""
    if (
        tolerance_mil < 0
        or not math.isfinite(tolerance_mil)
        or angle_tolerance_deg < 0
        or not math.isfinite(angle_tolerance_deg)
    ):
        raise ValueError("位置与角度容差须为非负有限数")
    parts = {part["des"]: part for part in board["components"]}
    rows = []
    missing = []
    fixed_set = set(fixed or [])
    for des, target in sorted(targets.items()):
        if des not in parts:
            rows.append(dict(designator=des, status="目标不存在", target=target))
            continue
        if des in fixed_set:
            rows.append(dict(designator=des, status="固定件被指定移动", target=target))
            continue
        x, y, angle = _pose(target)
        part = parts[des]
        distance = math.hypot(part["x"] - x, part["y"] - y)
        angle_delta = _angle_delta(part["ang"], angle)
        side_ok = True
        if isinstance(target, dict) and target.get("side"):
            side_ok = part["side"] == target["side"]
        rows.append(
            dict(
                designator=des,
                status="偏差超限"
                if distance > tolerance_mil + 1e-9
                else "角度或板面偏差"
                if angle_delta > angle_tolerance_deg + 1e-9 or not side_ok
                else "偏离"
                if distance > 1e-9 or angle_delta > 1e-9
                else "通过",
                target=dict(
                    x_mil=x,
                    y_mil=y,
                    angle_deg=angle,
                    side=target.get("side") if isinstance(target, dict) else None,
                ),
                actual=dict(
                    x_mil=part["x"], y_mil=part["y"], angle_deg=part["ang"], side=part["side"]
                ),
                distance_mil=round(distance, 6),
                angle_delta_deg=round(angle_delta, 6),
                tolerance_mil=tolerance_mil,
                angle_tolerance_deg=angle_tolerance_deg,
                side_ok=side_ok,
            )
        )
    for des in sorted(parts):
        if des not in targets:
            missing.append(des)
    return dict(
        tolerance_mil=tolerance_mil,
        checked=rows,
        uncompared=missing,
        passed=not any(
            row["status"] in ("偏差超限", "角度或板面偏差", "目标不存在", "固定件被指定移动")
            or row.get("side_ok") is False
            for row in rows
        ),
    )


def geometry_facts(board: Row) -> Row:
    """复用既有物理审计，只返回事实，不把接口布局偏好当成授权问题。"""
    report = audit_initial_layout(
        layout_geometry(board),
        min_clearance_mil=0,
        board_margin_mil=0,
        advisory=True,
    )
    return dict(
        outline_verified=report.get("outline_verified"),
        bounds=dict(
            out_of_bounds=report.get("oob_components", []), count=report.get("oob_count", 0)
        ),
        body_overlaps=report.get("body_overlaps", []),
        body_overlap_count=report.get("body_overlap_count", 0),
        pad_overlaps=report.get("pad_overlaps", []),
        pad_overlap_count=report.get("pad_overlap_count", 0),
        pad_body_overlaps=report.get("pad_body_overlaps", []),
        envelope_overlaps=report.get("envelope_overlaps", []),
        cross_side_th=report.get("cross_side_th_details", []),
        minimal_clearance=dict(
            mil=report.get("global_min_physical_clearance_mil"),
            pair=report.get("global_min_physical_clearance_pair"),
        ),
        hard_passed=report.get("hard_passed"),
        hard_failure_reasons=report.get("hard_failure_reasons", []),
        silk=report.get("silkscreen_audit", {}),
        silk_defects=report.get("silkscreen_defects", []),
        connector_edge_as_fact=report.get("connector_edge_check", {}),
        hpwl_mil=report.get("hpwl_mil"),
        signal_hpwl_mil=report.get("signal_hpwl_mil"),
        ratsnest_crossings=report.get("ratsnest_crossings"),
    )


def build_facts(
    board: Row,
    *,
    data: Row | None = None,
    ink: Row | None = None,
    mechanical: Row | None = None,
    drc: Row | None = None,
    layers: Row | None = None,
    routing: Row | None = None,
    three_d_attempted: bool = False,
    three_d_error: str | None = None,
) -> Row:
    data = data or {}
    targets = data.get("targets") or data.get("target") or {}
    target_report = (
        compare_targets(
            board,
            targets,
            tolerance_mil=float(data.get("tolerance_mil", DEFAULT_TOLERANCE_MIL)),
            angle_tolerance_deg=float(data.get("angle_tolerance_deg", 0.1)),
            fixed=data.get("fixed", []),
        )
        if isinstance(targets, dict) and targets
        else None
    )
    checks = dict(
        geometry=True,
        silk=True if ink is not None else False,
        three_d=three_d_attempted,
        drc=drc is not None,
        target=target_report is not None,
        manual="not_run_by_fact_tool",
        mechanical=mechanical is not None,
        layers=layers is not None,
        routing=routing is not None,
    )
    findings = []
    geometry = geometry_facts(board)
    if geometry["bounds"]["count"]:
        findings.append(
            dict(
                code="越界",
                objects=geometry["bounds"]["out_of_bounds"],
                evidence=geometry["bounds"],
            )
        )
    if geometry["body_overlap_count"]:
        findings.append(
            dict(
                code="器件碰撞",
                objects=geometry["body_overlaps"],
                evidence=dict(count=geometry["body_overlap_count"]),
            )
        )
    if "pad_overlap_count" in geometry and geometry["pad_overlap_count"]:
        findings.append(
            dict(
                code="焊盘重叠",
                objects=geometry["pad_overlaps"],
                evidence=dict(count=geometry["pad_overlap_count"]),
            )
        )
    silk = (ink or {}).get("sides", {})
    for side, item in silk.items():
        if item.get("defects", {}).get("missing") or item.get("graphics_contacts"):
            findings.append(
                dict(
                    code="丝印缺陷或压窗",
                    objects=dict(
                        side=side,
                        defects=item.get("defects"),
                        contacts=item.get("graphics_contacts"),
                    ),
                    evidence=item,
                )
            )
    if mechanical:
        for key in ("collisions_3d", "keepout_violations", "height_violations", "oob_count"):
            value = mechanical.get(key)
            if value:
                findings.append(dict(code="3D机械", field=key, objects=value, evidence=mechanical))
    if target_report and not target_report["passed"]:
        findings.append(
            dict(
                code="目标坐标偏差",
                objects=[row for row in target_report["checked"] if row["status"] != "通过"],
                evidence=target_report,
            )
        )
    return dict(
        geometry=geometry,
        targets=target_report,
        silk=ink,
        mechanical=mechanical,
        drc=drc,
        layers=layers,
        routing=routing,
        coverage=checks,
        findings=findings,
        gaps=[
            *([] if ink is not None else ["丝印与制版图层未检查"]),
            *([] if three_d_attempted else ["3D 模型未尝试获取"]),
            *([three_d_error] if three_d_error else []),
            *([] if mechanical is not None else ["3D 机械检查未运行"]),
            *([] if drc is not None else ["原生 DRC 未读取"]),
            *([] if target_report is not None else ["未提供目标坐标，不能判断位置误差"]),
            *([] if layers is not None else ["未读取制版层和禁布规则"]),
            *([] if routing is not None else ["可布线性分析未运行"]),
        ],
        note="本报告是客观事实，不代替手册核查、电源设计判断或实物装配验证。",
    )


def check_files(
    board: Row,
    *,
    data: Row | None = None,
    ink_path: Path | None = None,
    mechanical_path: Path | None = None,
    layers_path: Path | None = None,
    drc: Row | None = None,
) -> Row:
    import json

    def load(path: Path | None) -> Row | None:
        return json.loads(path.read_text("utf-8-sig")) if path and path.is_file() else None

    return build_facts(
        board,
        data=data,
        ink=load(ink_path),
        mechanical=load(mechanical_path),
        layers=load(layers_path),
        drc=drc,
    )
