"""洁净校准板单件首移。只消费公共计划与已核实的独立导入回执。"""

import json
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import contracts as c
from eda_agent.eda_adapter.content import content_hash, design_digest
from eda_agent.eda_adapter.schematic import inspect_export

from .binding import Binding, CopyFacts, bind_moves
from .calibration import _confirmed, _folder, _load, digest, verify_fixture
from .copy_audit import audit_existing, reread
from .geometry import FootprintBounds, check_geometry
from .guards import Alignment
from .inspection import Inspection
from .move_digest import MoveScope
from .move_preflight import Move
from .pcb_plan import check_source, project_moves
from .saved_board import _inventory

CLEARANCE_MIL = 100.0
ANGLE_TOLERANCE_DEG = 0.0001


@dataclass(frozen=True)
class Trial:
    token: str
    source_dir: Path
    copy_dir: Path
    partition: c.ModulePartitionResult
    plan: c.PCBOrganizePlan


@dataclass(frozen=True)
class Review:
    source: Inspection
    copy: Inspection
    scope: MoveScope
    binding: Binding
    account: str
    target: dict[str, Any]
    geometry: dict[str, Any]

    @property
    def approval_digest(self) -> str:
        return digest(self.target)


def projected_design(data: Inspection, primitive: str, move: Move) -> str:
    """在内存中仅替换目标坐标，正向逐记录预测，反向复算必须恢复原始归档设计摘要。"""
    snapshot = inspect_export(data.evidence.archive, max_bytes=64 << 20)
    found = 0
    rows = []
    for doc in snapshot.documents:
        hashes = []
        for row in (*doc.records, *doc.tombstones):
            value = row.content_hash
            if (
                doc.uuid == data.graph.project.primary_pcb_doc_uuid
                and row.kind == "COMPONENT"
                and row.local_id == primitive
            ):
                found += 1
                if (
                    not row.move_context
                    or row.deleted
                    or (row.data.get("x"), row.data.get("y"))
                    != (move.before.x_mil, move.before.y_mil)
                ):
                    raise ValueError("目标定位或原始坐标不符")
                header = json.loads(json.dumps(dict(row.header)), parse_float=Decimal)
                body = json.loads(json.dumps(dict(row.data)), parse_float=Decimal)
                body.update(x=Decimal(str(move.after.x_mil)), y=Decimal(str(move.after.y_mil)))
                value = content_hash(header, body)
                body.update(x=Decimal(str(move.before.x_mil)), y=Decimal(str(move.before.y_mil)))
                if content_hash(header, body) != row.content_hash:
                    raise ValueError("目标记录不能精确恢复")
            hashes.append(value)
        rows.append((doc.head.content_hash, hashes))
    result = design_digest(rows)
    if found != 1 or snapshot.design_digest != data.design_digest or result == data.design_digest:
        raise ValueError("目标不唯一、摘要漂移或零位移")
    return result


def projected_design_with_attrs(data: Inspection, primitive: str, move: Move) -> str:
    """在内存中同步平移目标 COMPONENT 及跟随其平移的子 ATTR 坐标，反向复算必须恢复原始摘要。"""
    snapshot = inspect_export(data.evidence.archive, max_bytes=64 << 20)
    dx = Decimal(str(move.after.x_mil)) - Decimal(str(move.before.x_mil))
    dy = Decimal(str(move.after.y_mil)) - Decimal(str(move.before.y_mil))
    found = 0
    rows = []
    for doc in snapshot.documents:
        hashes = []
        for row in (*doc.records, *doc.tombstones):
            value = row.content_hash
            is_host = doc.uuid == data.graph.project.primary_pcb_doc_uuid
            if is_host and row.kind == "COMPONENT" and row.local_id == primitive:
                found += 1
                if (
                    not row.move_context
                    or row.deleted
                    or (row.data.get("x"), row.data.get("y"))
                    != (move.before.x_mil, move.before.y_mil)
                ):
                    raise ValueError("目标定位或原始坐标不符")
                header = json.loads(json.dumps(dict(row.header)), parse_float=Decimal)
                body = json.loads(json.dumps(dict(row.data)), parse_float=Decimal)
                body.update(x=Decimal(str(move.after.x_mil)), y=Decimal(str(move.after.y_mil)))
                value = content_hash(header, body)
                body.update(x=Decimal(str(move.before.x_mil)), y=Decimal(str(move.before.y_mil)))
                if content_hash(header, body) != row.content_hash:
                    raise ValueError("目标记录不能精确恢复")
            elif (
                is_host
                and row.kind == "ATTR"
                and not row.deleted
                and row.move_context is not None
                and row.data.get("parentId") == primitive
            ):
                header = json.loads(json.dumps(dict(row.header)), parse_float=Decimal)
                body = json.loads(json.dumps(dict(row.data)), parse_float=Decimal)
                bx, by = body["x"], body["y"]
                body.update(x=bx + dx, y=by + dy)
                value = content_hash(header, body)
                body.update(x=bx, y=by)
                if content_hash(header, body) != row.content_hash:
                    raise ValueError("子属性记录不能精确恢复")
            hashes.append(value)
        rows.append((doc.head.content_hash, hashes))
    result = design_digest(rows)
    if found != 1 or snapshot.design_digest != data.design_digest or result == data.design_digest:
        raise ValueError("目标不唯一、摘要漂移或零位移")
    return result


def _clearance(data: Inspection, move: Move) -> dict[str, Any]:
    graph = data.graph
    outline = tuple((p.x_mil, p.y_mil) for p in graph.pcb_routing_summary.board_outline_mil)
    bounds = {}
    positions = {m.uid: m.state.placement for m in _inventory(data).members}
    for uid, p in graph.pcb_placements.items():
        box = p.bbox_mil
        if not box or not box.verified or box.source != "LIB_Footprint.getGeometry.fullBBox":
            raise ValueError("缺失实测全封装边界")
        bounds[uid] = FootprintBounds(
            positions[uid],
            box.min_x_mil,
            box.min_y_mil,
            box.max_x_mil,
            box.max_y_mil,
            box.source,
            True,
        )
    origin = bounds[move.uid]
    (other,) = [v for k, v in bounds.items() if k != move.uid]
    dx = move.after.x_mil - move.before.x_mil
    end = replace(origin, origin=move.after, left=origin.left + dx, right=origin.right + dx)
    # 仅允许固定校准板向右水平平移。扫掠矩形覆盖途中每个位置。
    sweep = replace(origin, right=end.right)
    check_geometry(
        outline=outline,
        bounds={**bounds, move.uid: sweep},
        placements=positions,
        moves=(Move(move.uid, move.before, move.before),),
        clearance_mil=CLEARANCE_MIL,
    )
    check_geometry(
        outline=outline,
        bounds={**bounds, move.uid: end},
        placements={**positions, move.uid: move.after},
        moves=(Move(move.uid, move.after, move.before),),
        clearance_mil=CLEARANCE_MIL,
    )
    return dict(
        before=asdict(origin),
        after=asdict(end),
        protected=asdict(other),
        sweep=asdict(sweep),
        edge_mil=min(end.left, end.bottom, 1600 - end.right, 1000 - end.top),
        swept_edge_mil=min(sweep.left, sweep.bottom, 1600 - sweep.right, 1000 - sweep.top),
        component_gap_mil=round(other.left - end.right, 4),
        courtyard="UNKNOWN",
    )


def review_trial(trial: Trial) -> Review:
    folder = _folder(trial.token)
    init = _load(folder / "plan.json")
    source_job = _load(folder / "import.json")
    base = _load(folder / "baseline.json")
    imported = _confirmed(folder / "import.jsonl", "已关闭归档导入会话待只读复核")[-1]["data"]
    source, copy = reread(trial.source_dir), reread(trial.copy_dir)
    left, right = source.graph.project, copy.graph.project
    original = reread(folder.parent / source_job["evidence"])
    if (
        left.project_uuid != source_job["project"]
        or right.project_uuid != imported["uuid"]
        or left != original.graph.project
        or source_job["archive"] != original.graph.provenance.archive_sha256
        or init["baseline"] != digest(base)
        or init["account"] != imported["teamUuid"]
        or left.project_name != init["source"]
        or right.project_name != source_job["target"]
        or right.project_name != "首移校准归档副本-" + trial.token
        or right.run_mode != c.RunMode.ONLINE
        or source.design_digest != source_job["design"]
        or source.versions != source_job["versions"]
        or right.project_uuid in base["projects"]
        or left.project_uuid in base["projects"]
    ):
        raise ValueError("独立导入身份或源基线不符")
    for item in (source, copy):
        verify_fixture(item, init, base)
    audit = audit_existing(source, copy)
    if (
        audit.blockers
        or audit.record.id_preservation != c.IdPreservation.VERIFIED_PRESERVED
        or not audit.record.design_equivalent
        or len(audit.record.scoped_id_mappings) != 194
    ):
        raise ValueError("独立副本映射未通过")
    plan = trial.plan
    scope = project_moves(source, trial.partition, plan)
    (step,) = scope.steps
    (op,) = plan.operations
    move = step.move
    if (
        op.op_type != c.OperationType.PCB_MOVE_COMPONENT
        or move.uid != "cal" + trial.token + "0"
        or (move.before.x_mil, move.before.y_mil, move.before.side, move.before.angle)
        != (400, 500, "Top", 0)
        or move.after != replace(move.before, x_mil=800)
        or len(scope.protected) != 1
        or plan.warnings
        or any(
            x.tolerance_mil is not None
            for x in op.verification_expectation.checks
            if x.field_name == "angle_deg"
        )
    ):
        raise ValueError("超出首移单件白名单")
    inner = check_source(source, scope, plan, limit=64 << 20, clearance_mil=CLEARANCE_MIL)
    a, b = _inventory(source), _inventory(copy)
    other = b.objects()
    pairs = tuple(
        Alignment(k, replace(k, project=b.project), replace(k, project=b.project) in other)
        for k in a.objects()
    )
    facts = CopyFacts(
        audit.facts.diff_id,
        audit.facts.purpose.value,
        a.graph_digest,
        b.graph_digest,
        audit.record.design_equivalent,
        not audit.blockers,
        bool(audit.facts.unexpected_changes),
        pairs,
    )
    binding = bind_moves(
        scope=scope,
        source=a,
        copy=b,
        facts=facts,
        known_projects=frozenset([a.project, *base["projects"]]),
        imported_project=imported["uuid"],
    )
    geometry = _clearance(copy, move)
    expected = projected_design(copy, step.primitive_id, move)
    target = dict(
        purpose="CALIBRATION_FIRST_MOVE",
        public_hash=plan.plan_hash,
        internal_hash=inner,
        binding=binding.digest,
        account_hash=digest(init["account"]),
        source=a.project,
        copy=b.project,
        board=b.board,
        host=b.host,
        versions=dict(b.versions),
        source_versions=dict(a.versions),
        before=b.graph_digest,
        expected=expected,
        geometry=digest(geometry),
        step=asdict(step),
        protected=sorted(scope.protected),
        clearance_mil=CLEARANCE_MIL,
        tolerance_deg=ANGLE_TOLERANCE_DEG,
        tolerance_mil=c.GEOMETRY_TOLERANCE_MIL,
        copy_report=audit.facts.diff_id,
        source_archive=a.archive_sha256,
        copy_archive=b.archive_sha256,
    )
    return Review(source, copy, scope, binding, init["account"], target, geometry)
