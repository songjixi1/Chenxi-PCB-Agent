from dataclasses import replace

import pytest

from eda_agent.safe_executor.guards import (
    Alignment,
    Effect,
    Scope,
    after_reconciliation,
    check_host,
    classify_copy,
)

A = Scope("base", "page-1", "pin", "7")
B = Scope("base", "page-2", "pin", "7")
C = replace(A, project="new")
D = replace(B, project="new")


def classify(
    *pairs: Alignment,
    copy_project: str = "new",
    equivalent: bool | None = True,
    expected: frozenset[Scope] = frozenset({C, D}),
) -> str:
    return classify_copy(
        baseline="base",
        protected_projects=frozenset({"base", "history"}),
        copy_project=copy_project,
        required_source=frozenset({A, B}),
        required_copy=expected,
        alignments=pairs,
        design_equivalent=equivalent,
    )


def test_document_scoped_copy() -> None:
    first, second = Alignment(A, C, True), Alignment(B, D, True)
    assert classify(first, second) == "VERIFIED_PRESERVED"
    remap = replace(D, document="page-3", local_id="8")
    assert classify(first, Alignment(B, remap, True), expected=frozenset({C, remap})) == "REMAPPED"
    assert classify(first) == "UNVERIFIED"
    assert classify(first, second, equivalent=None) == "UNVERIFIED"
    assert classify(first, second, copy_project="history") == "UNVERIFIED"
    assert classify(first, second, copy_project="base") == "UNVERIFIED"
    assert classify(first, replace(second, evidence_verified=False)) == "UNVERIFIED"
    assert classify(first, Alignment(B, C, True)) == "UNVERIFIED"
    collision = replace(C, local_id="other")
    assert (
        classify(first, Alignment(B, collision, True), expected=frozenset({C, collision}))
        == "UNVERIFIED"
    )


def test_definition_board_or_stale_version() -> None:
    def check(kind: str, version: str) -> None:
        check_host(
            project="new",
            board="b",
            primary="d",
            actual_project="new",
            actual_board="b",
            document="d",
            kind=kind,
            version=version,
            expected_version="2",
        )

    check("HOST_PCB", "2")
    with pytest.raises(ValueError, match="PROJECT_IDENTITY_MISMATCH"):
        check("CBB_PCB_DEF", "2")
    with pytest.raises(ValueError, match="DOCUMENT_VERSION_CONFLICT"):
        check("HOST_PCB", "1")


@pytest.mark.parametrize(
    ("effect", "residual", "reverse", "expected"),
    [
        (Effect("import", "INDETERMINATE", False), False, False, "MANUAL_REVIEW"),
        (Effect("import", "NOT_APPLIED", True), False, False, "MANUAL_REVIEW"),
        (Effect("import", "NOT_APPLIED", False), True, False, "MANUAL_REVIEW"),
        (Effect("import", "NOT_APPLIED", False), None, False, "MANUAL_REVIEW"),
        (Effect("import", "NOT_APPLIED", False), False, False, "FAILED_SAFE"),
        (Effect("import", "NOT_APPLIED", False), False, True, "MANUAL_REVIEW"),
        (Effect("import", "APPLIED", False), False, False, "VERIFY_READBACK"),
        (Effect("import", "APPLIED", False), False, True, "VERIFY_COMPENSATION"),
    ],
)
def test_reconciliation_never_grants_success_or_retry(
    effect: Effect,
    residual: bool | None,
    reverse: bool,
    expected: str,
) -> None:
    assert (
        after_reconciliation(
            frozenset({"import"}), [effect], residual_effects=residual, compensation=reverse
        )
        == expected
    )


def test_partial_missing_or_duplicate_evidence() -> None:
    applied = Effect("move", "APPLIED", False)
    for observations in (
        [applied],
        [applied, applied],
        [applied, Effect("save", "NOT_APPLIED", False)],
    ):
        assert (
            after_reconciliation(frozenset({"move", "save"}), observations, residual_effects=False)
            == "MANUAL_REVIEW"
        )
