"""安全执行器的局部判定。身份检查与只读对账均不能直接触发写入。"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class Scope:
    project: str
    document: str
    kind: str
    local_id: str

    def complete(self) -> bool:
        return all(x.strip() for x in (self.project, self.document, self.kind, self.local_id))


@dataclass(frozen=True)
class Alignment:
    source: Scope
    copy: Scope
    evidence_verified: bool


def classify_copy(
    *,
    baseline: str,
    protected_projects: frozenset[str],
    copy_project: str,
    required_source: frozenset[Scope],
    required_copy: frozenset[Scope],
    alignments: Iterable[Alignment],
    design_equivalent: bool | None,
) -> Literal["VERIFIED_PRESERVED", "REMAPPED", "UNVERIFIED"]:
    """两侧全集需从基线与独立读回分别取得，不能由映射表自身反推。"""
    if (
        not baseline.strip()
        or baseline not in protected_projects
        or not copy_project.strip()
        or copy_project in protected_projects
        or not required_source
        or not required_copy
        or design_equivalent is not True
    ):
        return "UNVERIFIED"
    sources: set[Scope] = set()
    copies: set[Scope] = set()
    docs: dict[str, str] = {}
    reverse: dict[str, str] = {}
    remapped = False
    for pair in alignments:
        a, b = pair.source, pair.copy
        if (
            pair.evidence_verified is not True
            or not a.complete()
            or not b.complete()
            or a.project != baseline
            or b.project != copy_project
            or a.kind != b.kind
            or a in sources
            or b in copies
            or docs.setdefault(a.document, b.document) != b.document
            or reverse.setdefault(b.document, a.document) != a.document
        ):
            return "UNVERIFIED"
        sources.add(a)
        copies.add(b)
        remapped |= a.document != b.document or a.local_id != b.local_id
    if sources != required_source or copies != required_copy:
        return "UNVERIFIED"
    return "REMAPPED" if remapped else "VERIFIED_PRESERVED"


def check_host(
    *,
    project: str,
    board: str,
    primary: str,
    actual_project: str,
    actual_board: str,
    document: str,
    kind: str,
    version: str,
    expected_version: str,
) -> None:
    if not all(x.strip() for x in (project, board, primary)) or (
        actual_project,
        actual_board,
        document,
        kind,
    ) != (project, board, primary, "HOST_PCB"):
        raise ValueError("PROJECT_IDENTITY_MISMATCH")
    if not expected_version.strip() or version != expected_version:
        raise ValueError("DOCUMENT_VERSION_CONFLICT")


@dataclass(frozen=True)
class Effect:
    key: str
    state: Literal["APPLIED", "NOT_APPLIED", "INDETERMINATE"]
    may_arrive_late: bool


def after_reconciliation(
    required: frozenset[str],
    observations: Iterable[Effect],
    *,
    residual_effects: bool | None,
    compensation: bool = False,
) -> Literal["MANUAL_REVIEW", "FAILED_SAFE", "VERIFY_READBACK", "VERIFY_COMPENSATION"]:
    """返回下一步。覆盖操作、保存、建副本和库副作用。可逆白名单为空。"""
    if not required or any(not key.strip() for key in required):
        return "MANUAL_REVIEW"
    seen: set[str] = set()
    states: set[str] = set()
    for observation in observations:
        if (
            observation.key in seen
            or observation.may_arrive_late is not False
            or observation.state == "INDETERMINATE"
        ):
            return "MANUAL_REVIEW"
        seen.add(observation.key)
        states.add(observation.state)
    if seen != required:
        return "MANUAL_REVIEW"
    if states == {"APPLIED"} and residual_effects is False:
        return "VERIFY_COMPENSATION" if compensation else "VERIFY_READBACK"
    if states == {"NOT_APPLIED"} and residual_effects is False and not compensation:
        return "FAILED_SAFE"
    return "MANUAL_REVIEW"
