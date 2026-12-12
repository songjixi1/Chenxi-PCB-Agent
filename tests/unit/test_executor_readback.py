from dataclasses import replace

import pytest

from eda_agent.safe_executor.readback import (
    CheckKey,
    Observation,
    OnlineEvidence,
    Readback,
    readback_blockers,
)

ONLINE = OnlineEvidence(True, True, True, True, True, True)
FACTS = Readback("EXECUTION_READBACK", True, True, True, True, False, False)
MOVE = Observation(CheckKey("op", "B", "component", "A", "xy"), True, True)
KEEP = Observation(CheckKey("op", "B", "component", "B", "xy"), True, True)
PIN = Observation(CheckKey("op", "B", "pad", "1", "net"), True, True)
ALL = (MOVE, KEEP, PIN)
REQUIRED = frozenset(obs.key for obs in ALL)


def test_readback_requires_exact_object_set() -> None:
    assert not readback_blockers(
        required=REQUIRED, actual=reversed(ALL), facts=FACTS, online=ONLINE
    )
    assert readback_blockers(required=frozenset(), actual=[], facts=FACTS, online=ONLINE)
    for rows in [
        (MOVE, KEEP),
        (MOVE, MOVE, PIN),
        (*ALL, KEEP),
        (MOVE, replace(KEEP, key=replace(KEEP.key, document="wrong")), PIN),
        (MOVE, replace(KEEP, matches=False), PIN),
        (MOVE, KEEP, replace(PIN, matches=False)),
        (MOVE, KEEP, replace(PIN, comparable=False)),
        (MOVE, KEEP, replace(PIN, matches=None)),
    ]:
        assert readback_blockers(required=REQUIRED, actual=rows, facts=FACTS, online=ONLINE)


@pytest.mark.parametrize(
    "online",
    [
        replace(ONLINE, transport_ok=False),
        replace(ONLINE, business_ok=False),
        replace(ONLINE, documents_consistent=False),
        replace(ONLINE, saved=False),
        replace(ONLINE, exported_in_new_session=False),
        replace(ONLINE, targeted_readback=False),
    ],
)
def test_online_barriers(online: OnlineEvidence) -> None:
    assert readback_blockers(required=REQUIRED, actual=ALL, facts=FACTS, online=online)


@pytest.mark.parametrize(
    "facts",
    [
        replace(FACTS, purpose="CROSS_VERSION"),
        replace(FACTS, purpose="COPY_VERIFICATION"),
        replace(FACTS, identity_verified=False),
        replace(FACTS, mapping_complete=False),
        replace(FACTS, outcome_known=False),
        replace(FACTS, evidence_complete=False),
        replace(FACTS, unexpected_changes=True),
        replace(FACTS, new_violations=True),
    ],
)
def test_forbidden_success_conditions(facts: Readback) -> None:
    assert readback_blockers(required=REQUIRED, actual=ALL, facts=facts, online=ONLINE)
