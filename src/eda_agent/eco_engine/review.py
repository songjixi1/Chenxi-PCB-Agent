"""案例 C 内部影响分析。输入为已消歧事实和独立指定的修改范围，模型建议仅供比对。"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal

from .impact import Impact, Ownership, _analyze_scope

Pin = tuple[str, str]


@dataclass(frozen=True, slots=True)
class Circuit:
    project: str
    graph_digest: str
    partition_digest: str
    entities: frozenset[str]
    pins: Mapping[Pin, str | None]
    nets: Mapping[str, tuple[Pin, ...]]
    coverage_complete: bool
    verified_pinless: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class ValueChange:
    uid: str
    before: str
    after: str


@dataclass(frozen=True, slots=True)
class Request:
    intent: str
    remove_modules: tuple[str, ...]
    values: tuple[ValueChange, ...]


@dataclass(frozen=True, slots=True)
class Hint:
    """由上游完成外层校验，仍须在本地核对用途、输入摘要和载荷。"""

    suggestion_id: str
    kind: str
    input_digest: str
    schema_valid: bool
    payload: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class NetEffect:
    net: str
    removed: tuple[Pin, ...]
    retained: tuple[Pin, ...]
    changed_values: tuple[Pin, ...]


@dataclass(frozen=True, slots=True)
class Review:
    request: Request
    removal: Impact
    direct: frozenset[str]
    untouched: frozenset[str]
    nets: tuple[NetEffect, ...]
    matched_hints: tuple[str, ...]
    status: Literal["ANALYSIS_ONLY"] = "ANALYSIS_ONLY"


def intent_digest(circuit: Circuit, intent: str) -> str:
    """绑定建议所见的文本与基线，不能当作计划哈希或审批记录。"""
    data = [
        "internal/eco-intent/1",
        circuit.project,
        circuit.graph_digest,
        circuit.partition_digest,
        intent,
    ]
    return sha256(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _matching(hints: tuple[Hint, ...], digest: str, request: Request) -> tuple[str, ...]:
    # 仅比较已明确的需求。不得采纳额外字段、操作、脚本或模型宣称的审批状态。
    expected = {
        "remove_modules": list(request.remove_modules),
        "values": [
            {"uid": item.uid, "before": item.before, "after": item.after} for item in request.values
        ],
    }
    seen: set[str] = set()
    duplicate: set[str] = set()
    matched = []
    for hint in hints:
        key = hint.suggestion_id
        if key in seen:
            duplicate.add(key)
        seen.add(key)
        if (
            hint.schema_valid is True
            and key.strip()
            and hint.kind == "ECO_INTENT"
            and hint.input_digest == digest
            and hint.payload == expected
        ):
            matched.append(key)
    return tuple(key for key in matched if key not in duplicate)


def _check_pins(circuit: Circuit) -> None:
    # 反向核对引脚全集，显式空网与缺证分离，防止漏掉跨页保留端点。
    with_pins = {uid for uid, _ in circuit.pins}
    if (
        with_pins & circuit.verified_pinless
        or with_pins | circuit.verified_pinless != circuit.entities
    ):
        raise ValueError("无引脚实体未独立核实或证据冲突")
    routed: dict[Pin, str] = {}
    for (uid, pin), net in circuit.pins.items():
        if (
            uid not in circuit.entities
            or not pin.strip()
            or not isinstance(net, str)
            or (net and not net.strip())
        ):
            raise ValueError("引脚身份或网络证据不足")
        if net:
            routed[uid, pin] = net
    if routed != {pin: net for net, pins in circuit.nets.items() for pin in pins}:
        raise ValueError("引脚与网络端点不守恒")


def review_changes(
    *,
    circuit: Circuit,
    ownership: Ownership,
    request: Request,
    observed_values: Mapping[str, tuple[str, ...]],
    hints: tuple[Hint, ...] = (),
) -> Review:
    """仅分析独占模块裁剪和现有 Value 参数变化，其他属性、替件及图元清理均不执行。"""
    modules = frozenset(request.remove_modules)
    if (
        not circuit.project.strip()
        or not request.intent.strip()
        or not (modules or request.values)
        or len(modules) != len(request.remove_modules)
    ):
        raise ValueError("需求或工程范围无效")
    removal = _analyze_scope(
        graph_digest=circuit.graph_digest,
        expected_partition_digest=circuit.partition_digest,
        entities=circuit.entities,
        ownership=ownership,
        selected_modules=modules,
        nets=circuit.nets,
        coverage_complete=circuit.coverage_complete,
    )
    _check_pins(circuit)
    changed: set[str] = set()
    exclusive = {uid for members in ownership.exclusive.values() for uid in members}
    for item in request.values:
        if item.uid not in exclusive or item.uid in removal.removed or item.uid in changed:
            raise ValueError("参数目标共享、未归属、重复或与裁剪冲突")
        if (
            not all(isinstance(v, str) and v.strip() for v in (item.before, item.after))
            or item.before == item.after
            or observed_values.get(item.uid) != (item.before,)
        ):
            raise ValueError("参数值缺失、多解、已漂移或未变化")
        changed.add(item.uid)
    direct = removal.removed | changed
    affected = []
    for net, pins in sorted(circuit.nets.items()):
        if not any(uid in direct for uid, _ in pins):
            continue
        affected.append(
            NetEffect(
                net,
                tuple(sorted(pin for pin in pins if pin[0] in removal.removed)),
                tuple(sorted(pin for pin in pins if pin[0] not in removal.removed)),
                tuple(sorted(pin for pin in pins if pin[0] in changed)),
            )
        )
    matches = _matching(hints, intent_digest(circuit, request.intent), request)
    return Review(request, removal, direct, circuit.entities - direct, tuple(affected), matches)
