"""执行复验的必要条件。输入来自执行器的独立检查与差异报告的内部投影。"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class OnlineEvidence:
    transport_ok: bool
    business_ok: bool
    documents_consistent: bool
    saved: bool
    exported_in_new_session: bool
    targeted_readback: bool

    def complete(self) -> bool:
        # ONLINE 下 notApplicable 不能替代一致性、保存和重开证据。
        return all(
            x is True
            for x in (
                self.transport_ok,
                self.business_ok,
                self.documents_consistent,
                self.saved,
                self.exported_in_new_session,
                self.targeted_readback,
            )
        )


@dataclass(frozen=True)
class CheckKey:
    """按操作与对象逐项核验。保护集也须单独列出。"""

    operation: str
    document: str
    object_type: str
    local_id: str
    field: str


@dataclass(frozen=True)
class Observation:
    key: CheckKey
    comparable: bool
    matches: bool | None


@dataclass(frozen=True)
class Readback:
    purpose: Literal["EXECUTION_READBACK", "COPY_VERIFICATION", "CROSS_VERSION"]
    identity_verified: bool
    mapping_complete: bool
    outcome_known: bool
    evidence_complete: bool
    unexpected_changes: bool
    new_violations: bool


def readback_blockers(
    *,
    required: frozenset[CheckKey],
    actual: Iterable[Observation],
    facts: Readback,
    online: OnlineEvidence,
) -> frozenset[str]:
    """仅为 ONLINE 执行读回收集阻断原因。检查全集来自已签批计划及保护集。"""
    errors: set[str] = set()
    if facts.purpose != "EXECUTION_READBACK":
        errors.add("差异用途不符")
    if facts.identity_verified is not True or facts.mapping_complete is not True:
        errors.add("身份或映射未核实")
    if facts.outcome_known is not True:
        errors.add("执行结果未知")
    if not online.complete() or facts.evidence_complete is not True:
        errors.add("执行或持久化证据不足")
    if facts.unexpected_changes is not False or facts.new_violations is not False:
        errors.add("存在非预期变化或新增违规")
    seen: set[CheckKey] = set()
    for item in actual:
        if item.key in seen:
            errors.add("重复检查项")
        seen.add(item.key)
        if item.comparable is not True or item.matches is None:
            errors.add("存在不可比项")
        elif item.matches is not True:
            errors.add("预期与实际不符")
    if (
        not required
        or required != seen
        or any(
            not all(
                x.strip() for x in (k.operation, k.document, k.object_type, k.local_id, k.field)
            )
            for k in required
        )
    ):
        errors.add("验收范围不完整或不一致")
    return frozenset(errors)
