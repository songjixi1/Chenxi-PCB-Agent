"""本地布局独立重开的逐件位姿证据。只记录观测和差异，执行结果由执行器判定。"""

import math
from collections import defaultdict
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from typing import Any

from eda_agent.eda_adapter.batch_move import LiveBoardSnapshot
from eda_agent.eda_adapter.pcb import read_host_pcb
from eda_agent.eda_adapter.schematic import inspect_export

from .pose_checks import compare
from .stage1_authority import _canonical
from .stage1_execution import archive_file

Row = dict[str, Any]
_AXES = ("x_mil", "y_mil", "angle_deg")


def expected_pose(row: Row, target: Row | None, parent: Row | None) -> tuple[float, float, float]:
    """复核和留证共用签前基线与批准动作，绝不以重开归档反推目标。"""
    if target:
        return target["target_x_mil"], target["target_y_mil"], target["target_angle_deg"]
    if parent:
        # 未获独立移动许可的位号只能随父件刚性变换，底面文字角增量相反。
        from eda_agent.pcb_organizer.generic_board import rot_pt

        delta = parent["target_angle_deg"] - parent["before_angle_deg"]
        if parent.get("target_layer_id", row["layer"] - 2) != row["layer"] - 2:
            # 翻面时先撤销原旋转，镜像局部 Y，再应用新旋转。
            dx, dy = rot_pt(
                row["x_mil"] - parent["before_x_mil"],
                row["y_mil"] - parent["before_y_mil"],
                -parent["before_angle_deg"],
            )
            dx, dy = rot_pt(dx, -dy, parent["target_angle_deg"])
            return (
                parent["target_x_mil"] + dx,
                parent["target_y_mil"] + dy,
                180 - row["angle_deg"] + (delta if row["layer"] == 4 else -delta),
            )
        dx, dy = rot_pt(
            row["x_mil"] - parent["before_x_mil"],
            row["y_mil"] - parent["before_y_mil"],
            delta,
        )
        return (
            parent["target_x_mil"] + dx,
            parent["target_y_mil"] + dy,
            row["angle_deg"] + (delta if row["layer"] == 3 else -delta),
        )
    return row["x_mil"], row["y_mil"], row["angle_deg"]


def _archive_poses(raw: bytes, base: Row) -> tuple[list[Row], list[Row]]:
    """仅按冻结的板卡和主 PCB 取原值，不要求网表或图板端点已复核通过。"""
    snapshot = inspect_export(raw, max_bytes=64 << 20)
    matches = [d for d in snapshot.documents if d.uuid == base["pcb_doc_uuid"]]
    if len(matches) != 1:
        raise ValueError("重开归档中批准的主 PCB 缺失或不唯一")
    (pcb,) = matches
    host = read_host_pcb(
        snapshot,
        board=base["board_uuid"],
        primary_pcb=pcb.uuid,
        expected_version=pcb.version or "",
    )
    parts = [
        dict(
            unique_id=c.uid,
            primitive_id=c.source.local_id,
            designator=c.designator,
            x_mil=c.x_mil,
            y_mil=c.y_mil,
            angle_deg=c.angle,
            layer=c.source.data.get("layerId"),
            locked=c.locked,
        )
        for c in host.components
    ]
    # 同时保留归属异常的位号，不能只看成功绑定到器件的属性。
    labels = [
        dict(
            attr_id=a.local_id,
            parent_pid=a.data.get("parentId"),
            designator=a.data.get("value"),
            x_mil=a.data.get("x"),
            y_mil=a.data.get("y"),
            angle_deg=a.data.get("angle"),
            layer=a.data.get("layerId"),
            visible=a.data.get("valueVisible"),
        )
        for a in host.document.records
        if a.kind == "ATTR" and a.data.get("key") == "Designator"
    ]
    return parts, labels


def _compare(row: Row, left: str, right: str) -> None:
    a, b = row[left], row[right]
    if a is None or b is None:
        return
    name = f"{left}_minus_{right}"
    policy = row["limits"] if right == "target" else None
    if issue := compare(f"{row['stage']} {left}/{right}", b["designator"], b, a, policy):
        row.setdefault("diagnostic", issue)
        row["issues"].append(f"{left} 与 {right} 的 {issue['field']} 冲突")
    delta: Row = {}
    for key in _AXES:
        try:
            if any(type(v) not in (int, float) for v in (a[key], b[key])):
                raise ValueError
            value = a[key] - b[key]
            if not math.isfinite(value):
                raise ValueError
        except (OverflowError, ValueError):
            row["issues"].append(f"{left} 或 {right} 的 {key} 无效")
            delta[key] = None
            continue
        delta[key] = math.remainder(value, 360.0) if key == "angle_deg" else value
    row["deltas"][name] = delta


def _rows(
    key: str,
    baseline: list[Row],
    moves: list[Row],
    parents: Row,
    canvas: list[Row],
    archive: list[Row],
    policies: Row,
    stage: str,
) -> list[Row]:
    approved = {m[key]: m for m in moves}
    targets: list[Row] = []
    kinds = {}
    for source in baseline:
        identity = source[key]
        move = approved.get(identity)
        parent = parents.get(source["parent_pid"]) if key == "attr_id" else None
        x, y, angle = expected_pose(source, move, parent)
        layer = source["layer"]
        if key == "unique_id" and move:
            layer = move.get("target_layer_id", layer)
        if parent and "target_layer_id" in parent:
            layer = parent["target_layer_id"] + 2
        targets.append(dict(source, x_mil=x, y_mil=y, angle_deg=angle, layer=layer))
        kinds[identity] = "批准移动" if move else "跟随父件" if parent else "原位保留"

    # 取三方并集。缺项留空，重复项原样保留，不按位号猜测或覆盖同一身份。
    index: dict[str, dict[str, list[Row]]] = defaultdict(lambda: defaultdict(list))
    for origin, entries in (("target", targets), ("canvas", canvas), ("archive", archive)):
        for entry in entries:
            for axis in _AXES:
                if isinstance(entry[axis], float) and not math.isfinite(entry[axis]):
                    entry[axis] = str(entry[axis])
            index[entry[key]][origin].append(entry)
    result = []
    for identity, group in index.items():
        row: Row = {key: identity, "target_kind": kinds.get(identity), "issues": [], "deltas": {}}
        row.update(stage=stage, limits=policies.get(identity) if identity in approved else None)
        for origin in ("target", "canvas", "archive"):
            matches = group[origin]
            row[origin] = matches[0] if len(matches) == 1 else None
            if len(matches) != 1:
                row.setdefault(
                    "diagnostic",
                    dict(
                        stage=stage,
                        component=identity,
                        field=origin,
                        expected=1,
                        actual=len(matches),
                    ),
                )
            if not matches:
                row["issues"].append(f"{origin} 缺失")
            elif len(matches) > 1:
                row["issues"].append(f"{origin} 身份重复")
                row.setdefault("duplicates", {})[origin] = matches
        _compare(row, "canvas", "target")
        _compare(row, "archive", "target")
        _compare(row, "canvas", "archive")
        result.append(row)
    return result


def pose_rows(
    doc: Row,
    reopened: LiveBoardSnapshot,
    *,
    final: bool,
    archive: tuple[list[Row], list[Row]] | None = None,
) -> dict[str, list[Row]]:
    base = doc["baseline"]
    parts, labels = archive or _archive_poses(reopened.archive_bytes or b"", base)
    stage = "独立重开" if final else "写前基线"
    policies = base.get("pose_limits", {}) if final else {}
    moves = doc["moves"] if final else []
    # 归档中父子应一起保存。独立画布与归档的每个轴还须通过严格比对。
    persisted = {p["primitive_id"]: p for p in parts}
    parents = {}
    for m in moves:
        # 未批准独立移动的位号必须严格跟随实测父件，不能继承父件的工程容差。
        pid = m["primitive_id"]
        if parent := persisted.get(pid):
            parents[pid] = dict(
                m,
                target_x_mil=parent["x_mil"],
                target_y_mil=parent["y_mil"],
                target_angle_deg=parent["angle_deg"],
            )
    return dict(
        components=_rows(
            "unique_id",
            base["preexisting_components"],
            moves,
            {},
            [asdict(p) for p in reopened.poses],
            parts,
            policies.get("components", {}),
            stage,
        ),
        silkscreen=_rows(
            "attr_id",
            base["silk_poses"],
            doc["silk_moves"] if final else [],
            parents,
            [asdict(s) for s in reopened.silk_poses],
            labels,
            policies.get("silkscreen", {}),
            stage,
        ),
    )


def save_pose_evidence(path: Path, doc: Row, reopened: LiveBoardSnapshot) -> Row:
    """整板逐件记录独占落盘，回执绑定文件摘要，不把整板重复写进台账。"""
    base = doc["baseline"]
    raw = reopened.archive_bytes or b""
    evidence: Row = dict(
        plan_digest=doc["plan_hash"],
        reopened_archive_sha256=sha256(raw).hexdigest(),
        project_uuid=reopened.project_uuid,
        board_uuid=reopened.board_uuid,
        pcb_doc_uuid=reopened.pcb_doc_uuid,
    )
    try:
        parts, labels = _archive_poses(raw, base)
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OverflowError,
        RecursionError,
        OSError,
    ) as exc:
        parts, labels = [], []
        evidence["archive_issue"] = str(exc)
    rows = pose_rows(doc, reopened, final=True, archive=(parts, labels))
    evidence.update(rows)
    issue = next((r["diagnostic"] for items in rows.values() for r in items if r["issues"]), None)
    payload = _canonical(evidence)
    archive_file(path, payload)
    if path.read_bytes() != payload:
        raise ValueError("重开位姿证据落盘后内容不符")
    return dict(
        file=str(path),
        sha256=sha256(payload).hexdigest(),
        canvas_component_count=len(reopened.poses),
        canvas_silk_count=len(reopened.silk_poses),
        issue_count=sum(
            bool(r["issues"]) for group in ("components", "silkscreen") for r in evidence[group]
        ),
        archive_issue=evidence.get("archive_issue"),
        diagnostic=issue,
    )
