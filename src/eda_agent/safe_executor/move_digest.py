"""仅用于离线验证案例 A 的审批绑定。此内部投影不定义公共契约的哈希格式。"""

import json
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256

from .move_preflight import Move, Placement


@dataclass(frozen=True, slots=True)
class MoveStep:
    operation_id: str
    operation_key: str
    primitive_id: str
    footprint_id: str
    move: Move


@dataclass(frozen=True, slots=True)
class MoveScope:
    """由执行器从已完成移动预检的源计划提取。副本绑定和采集元数据不进入此处。"""

    schema_version: str
    plan_id: str
    project: str
    board: str
    host_pcb: str
    document_versions: tuple[tuple[str, str], ...]
    graph_digest: str
    partition_digest: str
    protected: frozenset[str]
    steps: tuple[MoveStep, ...]


def _number(value: float) -> str:
    # 不用读回容差舍入签批参数，微小改动也需要重新审批。
    number = Decimal(str(value))
    if number.is_zero():
        return "0"
    text = format(number, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _placement(value: Placement) -> tuple[str, str, str, str]:
    if not value.valid():
        raise ValueError("PRECONDITION_FAILED")
    return (_number(value.x_mil), _number(value.y_mil), value.side, _number(value.angle))


def move_digest(scope: MoveScope) -> str:
    """固定移动语义、排序无序集合，保留原操作次序，独立计算范围摘要。"""
    docs = dict(scope.document_versions)
    identifiers = [
        scope.schema_version,
        scope.plan_id,
        scope.project,
        scope.board,
        scope.host_pcb,
        scope.graph_digest,
        scope.partition_digest,
        *docs,
        *docs.values(),
        *scope.protected,
    ]
    if len(docs) != len(scope.document_versions) or scope.host_pcb not in docs or not scope.steps:
        raise ValueError("PRECONDITION_FAILED")
    operations = []
    for step in scope.steps:
        move = step.move
        identifiers.extend(
            (step.operation_id, step.operation_key, step.primitive_id, step.footprint_id, move.uid)
        )
        if move.uid in scope.protected or (move.before.side, move.before.angle) != (
            move.after.side,
            move.after.angle,
        ):
            raise ValueError("PRECONDITION_FAILED")
        operations.append(
            {
                "op_type": "PCB_MOVE_COMPONENT",
                "op_id": step.operation_id,
                "idempotency_key": step.operation_key,
                "primitive_id": step.primitive_id,
                "footprint_id": step.footprint_id,
                "uid": move.uid,
                "before": _placement(move.before),
                "expected_after": _placement(move.after),
            }
        )
    if any(not isinstance(key, str) or not key.strip() for key in identifiers):
        raise ValueError("PRECONDITION_FAILED")
    for keys in (
        {s.operation_id for s in scope.steps},
        {s.operation_key for s in scope.steps},
        {s.primitive_id for s in scope.steps},
        {s.move.uid for s in scope.steps},
    ):
        if len(keys) != len(scope.steps):
            raise ValueError("PRECONDITION_FAILED")
    payload = {
        "domain": "internal/pcb-move/offline/1",
        "schema_version": scope.schema_version,
        "plan_id": scope.plan_id,
        "project": scope.project,
        "board": scope.board,
        "host_pcb": scope.host_pcb,
        "document_versions": docs,
        "graph_digest": scope.graph_digest,
        "partition_digest": scope.partition_digest,
        "protected": sorted(scope.protected),
        "operations": operations,
        "preconditions": ["unlocked", "unrouted", "bounds_verified", "clearance_verified"],
        "unit": "mil",
        "tolerance_mil": "0.0001",
    }
    content = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return sha256(content.encode("utf-8")).hexdigest()
