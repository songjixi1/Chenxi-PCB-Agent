"""使用合成个人库清单测试独立审批与只读对账，不访问真实账户。"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest

from eda_agent.safe_executor.approval import Decision
from eda_agent.safe_executor.guards import Effect, after_reconciliation
from eda_agent.safe_executor.library import (
    Asset,
    Creation,
    LibraryDecision,
    LibraryReview,
    LibrarySnapshot,
    library_effect,
)

DATA = b"synthetic-content"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
REQ = Creation(
    "plan",
    sha256(b"synthetic plan").hexdigest(),
    "create",
    "user",
    "lib",
    "模块A",
    sha256(DATA).hexdigest(),
    "只新增一个模块",
)
PRIMARY = Decision(
    "p",
    "PLAN_EXECUTION",
    "synthetic",
    "plan",
    REQ.plan_digest,
    NOW,
    NOW + timedelta(minutes=2),
    False,
    "first",
)
SECONDARY = replace(PRIMARY, approval_id="s", purpose="PERSONAL_LIB_WRITE", nonce="second")
OLD = Asset("old", "已有", sha256(b"old").hexdigest())
NEW = Asset("new", REQ.name, REQ.digest)
BEFORE = LibrarySnapshot("user", "lib", "before", True, (OLD,))
AFTER = replace(BEFORE, reading="after", entries=(NEW, OLD))


def review(secondary: Decision = SECONDARY, scope: Creation = REQ) -> LibraryReview:
    return LibraryReview(
        lambda _: PRIMARY, lambda _: LibraryDecision(secondary, scope), lambda: NOW
    )


def inspect(
    gate: LibraryReview,
    before: LibrarySnapshot = BEFORE,
    payload: bytes = DATA,
    approval: str = "s",
) -> None:
    gate.preflight(
        REQ, before=before, payload=payload, plan_approval="p", library_approval=approval
    )


def test_independent_decisions_and_new_asset_readback() -> None:
    inspect(review())
    assert library_effect(
        REQ, before=BEFORE, after=AFTER, settled=True, reported_uid="new"
    ) == Effect("create", "APPLIED", False)
    unchanged = replace(BEFORE, reading="after")
    assert library_effect(
        REQ, before=BEFORE, after=unchanged, settled=True, reported_uid=None
    ) == Effect("create", "NOT_APPLIED", False)


@pytest.mark.parametrize(
    "gate",
    [
        LibraryReview(),
        replace(review(), plan_lookup=None),
        replace(review(), library_lookup=None),
        replace(review(), plan_lookup=lambda _: SECONDARY),
        replace(review(), library_lookup=lambda _: None),
        review(replace(SECONDARY, purpose="PLAN_EXECUTION")),
        review(replace(SECONDARY, nonce=PRIMARY.nonce)),
        review(replace(SECONDARY, consumed=True)),
        review(replace(SECONDARY, approved_digest="other")),
        review(replace(SECONDARY, plan_id="other")),
        replace(review(), clock=lambda: PRIMARY.expires_at),
        review(scope=replace(REQ, library="other")),
        review(scope=replace(REQ, account="other")),
        review(scope=replace(REQ, disclosure="")),
        review(scope=replace(REQ, name="other")),
        review(scope=replace(REQ, digest=OLD.digest)),
        review(scope=replace(REQ, operation="update")),
    ],
)
def test_missing_replayed_or_stale_decisions(gate: LibraryReview) -> None:
    with pytest.raises(ValueError):
        inspect(gate)


def test_different_content_or_identical_reference() -> None:
    with pytest.raises(ValueError, match="摘要"):
        inspect(review(), payload=b"changed")
    with pytest.raises(ValueError, match="PERSONAL_LIB_NOT_AUTHORIZED"):
        inspect(review(), approval="p")


@pytest.mark.parametrize(
    "before",
    [
        replace(BEFORE, complete=False),
        replace(BEFORE, entries=(OLD, OLD)),
        replace(BEFORE, entries=(replace(OLD, name="模块ａ "),)),
        AFTER,
    ],
)
def test_cannot_assume_empty_or_overwrite(before: LibrarySnapshot) -> None:
    with pytest.raises(ValueError):
        inspect(review(), before)


@pytest.mark.parametrize(
    ("after", "uid", "settled"),
    [
        (AFTER, None, True),
        (AFTER, "other", True),
        (AFTER, "new", False),
        (replace(AFTER, reading="before"), "new", True),
        (replace(AFTER, account="other"), "new", True),
        (replace(AFTER, library="other"), "new", True),
        (replace(AFTER, complete=False), "new", True),
        (replace(AFTER, entries=(NEW,)), "new", True),
        (replace(AFTER, entries=(NEW, OLD, replace(NEW, uid="extra"))), "new", True),
        (replace(AFTER, entries=(replace(NEW, digest=OLD.digest), OLD)), "new", True),
        (replace(AFTER, entries=(NEW, replace(OLD, name="改名"))), "new", True),
        (replace(AFTER, entries=(OLD,)), "new", True),
    ],
)
def test_other_changes_or_unknown_library_effect_require_review(
    after: LibrarySnapshot, uid: str | None, settled: bool
) -> None:
    effect = library_effect(REQ, before=BEFORE, after=after, settled=settled, reported_uid=uid)
    assert effect.state == "INDETERMINATE"
    assert effect.may_arrive_late is not settled
    assert (
        after_reconciliation(
            frozenset({"copy", "create"}),
            (Effect("copy", "APPLIED", False), effect),
            residual_effects=False,
        )
        == "MANUAL_REVIEW"
    )
