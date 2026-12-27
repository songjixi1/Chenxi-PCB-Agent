"""内部审批事实及案例 A 移动占用。未接入可信人工审批源时一律拒绝。"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from .journal import Claim, Journal, Reservation, VerifiedApproval
from .move_digest import MoveScope, move_digest


@dataclass(frozen=True, slots=True)
class Decision:
    """执行器从可信来源读到的审批事实，不接收调用方自报的审批记录。"""

    approval_id: str
    purpose: str
    approver: str
    plan_id: str
    approved_digest: str
    approved_at: datetime
    expires_at: datetime
    consumed: bool
    nonce: str = field(repr=False)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _checked(
    record: Decision | None,
    *,
    approval_id: str,
    purpose: str,
    plan_id: str,
    digest: str,
    clock: Callable[[], datetime],
) -> Decision:
    if (
        record is None
        or not approval_id.strip()
        or record.approval_id != approval_id
        or record.purpose != purpose
        or not record.approver.strip()
        or record.plan_id != plan_id
        or not record.nonce.strip()
    ):
        raise ValueError("APPROVAL_MISSING_OR_INVALID")
    if record.approved_digest != digest:
        raise ValueError("APPROVAL_HASH_MISMATCH")
    now = clock()
    timestamps = (record.approved_at, now, record.expires_at)
    if any(stamp.utcoffset() is None for stamp in timestamps):
        raise ValueError("APPROVAL_MISSING_OR_INVALID")
    start, current, end = (stamp.astimezone(UTC) for stamp in timestamps)
    if start >= end or current < start:
        raise ValueError("APPROVAL_MISSING_OR_INVALID")
    if record.consumed is not False or current >= end:
        raise ValueError("APPROVAL_EXPIRED_OR_CONSUMED")
    return record


@dataclass(frozen=True, slots=True)
class MoveApprovalGate:
    """由执行器持有。本地核验函数须短时只读，不在数据库锁内请求用户交互。"""

    journal: Journal
    trusted_lookup: Callable[[str], Decision | None] | None = None
    clock: Callable[[], datetime] = _utc_now

    def reserve(self, *, scope: MoveScope, receipt_id: str, approval_id: str) -> Claim:
        """仅建立占用记录。副本验证、写前复核和真实写通道均不在本方法内。"""
        digest = move_digest(scope)
        request = Reservation(
            receipt_id,
            digest,
            frozenset({scope.project}),
            tuple(step.operation_key for step in scope.steps),
        )

        def verify() -> VerifiedApproval:
            if self.trusted_lookup is None or not approval_id.strip():
                raise ValueError("APPROVAL_MISSING_OR_INVALID")
            record = self.trusted_lookup(approval_id)
            record = _checked(
                record,
                approval_id=approval_id,
                purpose="PLAN_EXECUTION",
                plan_id=scope.plan_id,
                digest=digest,
                clock=self.clock,
            )
            return VerifiedApproval(
                record.approval_id, record.nonce, track_moves=True, require_binding=True
            )

        return self.journal.claim(request, check_approval=verify)
