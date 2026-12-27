"""个人库新增资产的独立预检和只读对账。无库访问、审批消费或写入入口。"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from unicodedata import normalize

from .approval import Decision, _checked, _utc_now
from .guards import Effect


@dataclass(frozen=True, slots=True)
class Asset:
    uid: str
    name: str
    digest: str


@dataclass(frozen=True, slots=True)
class LibrarySnapshot:
    account: str
    library: str
    reading: str
    complete: bool
    entries: tuple[Asset, ...]


@dataclass(frozen=True, slots=True)
class Creation:
    # 计划摘要由执行器重算，另行比对个人库授权声明。
    plan_id: str
    plan_digest: str
    operation: str
    account: str
    library: str
    name: str
    digest: str
    disclosure: str


@dataclass(frozen=True, slots=True)
class LibraryDecision:
    decision: Decision
    allowed: Creation


def _name(value: str) -> str:
    return normalize("NFKC", value).strip().casefold()


def _digest(value: str) -> bool:
    return len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _index(request: Creation, reading: LibrarySnapshot) -> dict[str, Asset]:
    if (
        not all(
            s.strip()
            for s in (
                request.plan_id,
                request.operation,
                request.account,
                request.library,
                request.disclosure,
                reading.reading,
            )
        )
        or not _name(request.name)
        or not _digest(request.digest)
        or not _digest(request.plan_digest)
        or reading.complete is not True
        or (reading.account, reading.library) != (request.account, request.library)
    ):
        raise ValueError("个人库授权范围或快照不完整")
    result: dict[str, Asset] = {}
    for entry in reading.entries:
        if (
            not entry.uid.strip()
            or entry.uid in result
            or not _name(entry.name)
            or not _digest(entry.digest)
        ):
            raise ValueError("个人库资产身份重复或缺证")
        result[entry.uid] = entry
    return result


def _baseline(request: Creation, reading: LibrarySnapshot) -> dict[str, Asset]:
    entries = _index(request, reading)
    if any(_name(item.name) == _name(request.name) for item in entries.values()):
        raise ValueError("拒绝覆盖已有资产或使用相近名称")
    return entries


@dataclass(frozen=True, slots=True)
class LibraryReview:
    plan_lookup: Callable[[str], Decision | None] | None = None
    library_lookup: Callable[[str], LibraryDecision | None] | None = None
    clock: Callable[[], datetime] = _utc_now

    def preflight(
        self,
        request: Creation,
        *,
        before: LibrarySnapshot,
        payload: bytes,
        plan_approval: str,
        library_approval: str,
    ) -> None:
        """仅报告缺失条件。真正执行仍需在同一事务内复核并占用两份授权。"""
        _baseline(request, before)
        if not payload or sha256(payload).hexdigest() != request.digest:
            raise ValueError("待核验资产与已披露摘要不符")
        if (
            self.plan_lookup is None
            or self.library_lookup is None
            or not plan_approval.strip()
            or not library_approval.strip()
            or plan_approval == library_approval
        ):
            raise ValueError("PERSONAL_LIB_NOT_AUTHORIZED")
        plan = self.plan_lookup(plan_approval)
        grant = self.library_lookup(library_approval)
        if grant is None or grant.allowed != request:
            raise ValueError("PERSONAL_LIB_NOT_AUTHORIZED")
        now = self.clock()
        primary = _checked(
            plan,
            approval_id=plan_approval,
            purpose="PLAN_EXECUTION",
            plan_id=request.plan_id,
            digest=request.plan_digest,
            clock=lambda: now,
        )
        secondary = _checked(
            grant.decision,
            approval_id=library_approval,
            purpose="PERSONAL_LIB_WRITE",
            plan_id=request.plan_id,
            digest=request.plan_digest,
            clock=lambda: now,
        )
        if primary.nonce == secondary.nonce:
            raise ValueError("PERSONAL_LIB_NOT_AUTHORIZED")


def library_effect(
    request: Creation,
    *,
    before: LibrarySnapshot,
    after: LibrarySnapshot,
    settled: bool,
    reported_uid: str | None,
) -> Effect:
    """仅把独立读回且与原清单相比恰好新增一个指定资产视为已生效。"""
    unknown = Effect(request.operation, "INDETERMINATE", settled is not True)
    if settled is not True or before.reading == after.reading:
        return unknown
    try:
        left = _baseline(request, before)
        right = _index(request, after)
    except ValueError:
        return unknown
    if left == right and reported_uid is None:
        return Effect(request.operation, "NOT_APPLIED", False)
    if not reported_uid or reported_uid in left:
        return unknown
    expected = Asset(reported_uid, request.name, request.digest)
    if right != left | {reported_uid: expected}:
        return unknown
    return Effect(request.operation, "APPLIED", False)
