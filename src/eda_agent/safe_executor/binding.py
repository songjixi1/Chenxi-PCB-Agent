"""按独立采集的源端和副本清单核验移动目标。内部投影不改写源计划。"""

import json
import re
from dataclasses import asdict, dataclass
from hashlib import sha256
from typing import Literal

from .guards import Alignment, Scope, classify_copy
from .move_digest import MoveScope, move_digest
from .move_preflight import LiveState


@dataclass(frozen=True, slots=True)
class Member:
    uid: str
    page: str
    instance: str
    primitive: str
    device: str
    footprint: str
    state: LiveState

    def keys(self, project: str, host: str) -> tuple[Scope, ...]:
        return (
            Scope(project, self.page, "INSTANCE", self.instance),
            Scope(project, self.page, "UID", self.uid),
            Scope(project, self.page, "DEVICE", self.device),
            Scope(project, host, "COMPONENT", self.primitive),
            Scope(project, host, "FOOTPRINT", self.footprint),
        )


@dataclass(frozen=True, slots=True)
class Inventory:
    project: str
    board: str
    host: str
    host_kind: str
    versions: tuple[tuple[str, str], ...]
    graph_digest: str
    archive_sha256: str
    members: tuple[Member, ...]
    # 其余需独立核对的作用域对象，如焊盘和导线。
    additional: frozenset[Scope]
    complete: bool

    def objects(self) -> frozenset[Scope]:
        versions = dict(self.versions)
        if (
            self.complete is not True
            or self.host_kind != "HOST_PCB"
            or not self.board.strip()
            or not self.project.strip()
            or not self.graph_digest.strip()
            or not re.fullmatch("[a-f0-9]{64}", self.archive_sha256)
            or len(versions) != len(self.versions)
            or self.host not in versions
            or any(not doc.strip() or not ver.strip() for doc, ver in self.versions)
            or not self.members
        ):
            raise ValueError("WORKING_COPY_UNVERIFIED")
        keys = {Scope(self.project, doc, "DOCUMENT", doc) for doc in versions}
        keys.add(Scope(self.project, self.host, "BOARD", self.board))
        uids: set[str] = set()
        for item in self.members:
            refs = item.keys(self.project, self.host)
            if (
                item.uid in uids
                or item.page == self.host
                or item.page not in versions
                or refs[0] in keys
                or refs[3] in keys
                or not item.state.placement.valid()
                or type(item.state.locked) is not bool
                or type(item.state.routed) is not bool
            ):
                raise ValueError("WORKING_COPY_UNVERIFIED")
            uids.add(item.uid)
            keys.update(refs)
        if any(
            o.kind in {"DOCUMENT", "BOARD", "INSTANCE", "UID", "DEVICE", "COMPONENT", "FOOTPRINT"}
            for o in self.additional
        ):
            raise ValueError("WORKING_COPY_UNVERIFIED")
        keys.update(self.additional)
        if any(
            not o.complete() or o.project != self.project or o.document not in versions
            for o in keys
        ):
            raise ValueError("WORKING_COPY_UNVERIFIED")
        return frozenset(keys)


@dataclass(frozen=True, slots=True)
class CopyFacts:
    report_id: str
    purpose: str
    source_graph: str
    copy_graph: str
    design_equivalent: bool | None
    evidence_complete: bool
    unexpected_changes: bool
    alignments: tuple[Alignment, ...]


@dataclass(frozen=True, slots=True)
class Target:
    source: Member
    copy: Member
    # 保护对象没有操作编号，仍须逐项绑定和复验。
    operation: str | None


@dataclass(frozen=True, slots=True)
class Binding:
    plan_id: str
    plan_hash: str
    baseline_sha256: str
    copy_project: str
    copy_board: str
    copy_host: str
    copy_versions: tuple[tuple[str, str], ...]
    copy_graph: str
    copy_sha256: str
    report_id: str
    preservation: Literal["VERIFIED_PRESERVED", "REMAPPED"]
    targets: tuple[Target, ...]
    mappings: tuple[Alignment, ...]

    def evidence(self) -> bytes:
        return json.dumps(
            asdict(self), sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode()

    @property
    def digest(self) -> str:
        return sha256(self.evidence()).hexdigest()


def bind_moves(
    *,
    scope: MoveScope,
    source: Inventory,
    copy: Inventory,
    facts: CopyFacts,
    known_projects: frozenset[str],
    imported_project: str | None,
) -> Binding:
    """导入回执、独立读回、同一基线差异报告三者相符后才绑定。"""
    digest = move_digest(scope)
    if not imported_project or not imported_project.strip():
        raise ValueError("WORKING_COPY_CREATE_UNKNOWN")
    if (
        (scope.project, scope.board, scope.host_pcb, scope.graph_digest)
        != (source.project, source.board, source.host, source.graph_digest)
        or imported_project != copy.project
        or copy.project in known_projects
    ):
        raise ValueError("PROJECT_IDENTITY_MISMATCH")
    if dict(scope.document_versions) != dict(source.versions):
        raise ValueError("DOCUMENT_VERSION_CONFLICT")
    if (
        facts.purpose != "COPY_VERIFICATION"
        or not facts.report_id.strip()
        or facts.source_graph != source.graph_digest
        or facts.copy_graph != copy.graph_digest
        or facts.evidence_complete is not True
        or facts.unexpected_changes is not False
    ):
        raise ValueError("WORKING_COPY_UNVERIFIED")
    state = classify_copy(
        baseline=source.project,
        protected_projects=known_projects,
        copy_project=copy.project,
        required_source=source.objects(),
        required_copy=copy.objects(),
        alignments=facts.alignments,
        design_equivalent=facts.design_equivalent,
    )
    if state == "UNVERIFIED" or (
        state == "VERIFIED_PRESERVED" and source.graph_digest != copy.graph_digest
    ):
        raise ValueError("WORKING_COPY_UNVERIFIED")
    mapped = {a.source: a.copy for a in facts.alignments}
    if mapped[Scope(source.project, source.host, "BOARD", source.board)] != Scope(
        copy.project, copy.host, "BOARD", copy.board
    ):
        raise ValueError("WORKING_COPY_UNVERIFIED")
    # 引用本身与对应文档不能各自形成不同的双射。
    versions = dict(source.versions)
    for left, right in mapped.items():
        if left.kind in ("BOARD", "DEVICE", "FOOTPRINT") and left.local_id in versions:
            linked = mapped[Scope(source.project, left.local_id, "DOCUMENT", left.local_id)]
            if linked.document != right.local_id:
                raise ValueError("WORKING_COPY_UNVERIFIED")
    steps = {s.move.uid: s for s in scope.steps}
    if {m.uid for m in source.members} != steps.keys() | scope.protected:
        raise ValueError("计划目标及保护集与基线不符")
    by_primitive = {m.primitive: m for m in copy.members}
    targets = []
    for original in sorted(source.members, key=lambda m: m.uid):
        mapped_keys = tuple(mapped[key] for key in original.keys(source.project, source.host))
        item = by_primitive.get(mapped_keys[3].local_id)
        if (
            item is None
            or mapped_keys != item.keys(copy.project, copy.host)
            or original.state != item.state
        ):
            raise ValueError("副本对象引用或写前状态不符")
        step = steps.get(original.uid)
        if step and (
            step.primitive_id != original.primitive
            or step.footprint_id != original.footprint
            or step.move.before != original.state.placement
            or original.state.locked is not False
            or original.state.routed is not False
        ):
            raise ValueError("计划目标与基线不符")
        targets.append(Target(original, item, step.operation_id if step else None))
    mappings = tuple(
        sorted(
            facts.alignments, key=lambda a: (a.source.document, a.source.kind, a.source.local_id)
        )
    )
    return Binding(
        scope.plan_id,
        digest,
        source.archive_sha256,
        copy.project,
        copy.board,
        copy.host,
        tuple(sorted(copy.versions)),
        copy.graph_digest,
        copy.archive_sha256,
        facts.report_id,
        state,
        tuple(targets),
        mappings,
    )
