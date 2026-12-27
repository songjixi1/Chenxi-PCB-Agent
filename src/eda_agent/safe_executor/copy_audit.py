"""独立复读两侧证据，逐类核对作用域。只读对照不产生副本写权限。"""

import json
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import contracts as c
from eda_agent.eda_adapter.capture import Capture
from eda_agent.eda_adapter.offline import _unique
from eda_agent.eda_adapter.schematic import inspect_export
from eda_agent.graph_diff import diff

from .diagnostics import _ROOT
from .guards import Alignment, Scope, classify_copy
from .inspection import Inspection, evidence_directory, inspect_capture


def reread(directory: Path) -> Inspection:
    """离线复核采集包，重算图和文件摘要。只用于证据复盘，不能证明当前工程仍未变化。"""
    result, graph = _rebuild(directory, full=False)
    if result.graph.model_copy(update={"captured_at": graph.captured_at}) != graph:
        raise ValueError("归档复算不一致")
    return result


def reproject_archive(directory: Path) -> Inspection:
    """用当前解析器重建旧采集包，仅用于离线分析。旧图不得沿用到新审批。"""
    return _rebuild(directory, full=True)[0]


def _rebuild(directory: Path, *, full: bool) -> tuple[Inspection, c.UnifiedCircuitGraph]:
    directory = directory.resolve(strict=True)
    if not directory.is_relative_to(_ROOT / ".work" / "evidence"):
        raise ValueError("采集包越界")

    def read(name: str) -> bytes:
        path = (directory / name).resolve(strict=True)
        if path.parent != directory or path.stat().st_size > 64 << 20:
            raise ValueError("证据文件路径或大小无效")
        return path.read_bytes()

    info = json.loads(read("inspection.json"), object_pairs_hook=_unique)

    def checked(name: str) -> bytes:
        payload = read(name)
        if sha256(payload).hexdigest() != info["文件摘要"].get(name):
            raise ValueError("采集证据摘要不符")
        return payload

    data = Capture(
        archive=checked("baseline.epro2"),
        final_archive=checked("after-read.epro2"),
        **json.loads(checked("capture.json"), object_pairs_hook=_unique),
    )
    graph = c.UnifiedCircuitGraph.model_validate_json(checked("graph.json"))
    project = graph.project
    result = inspect_capture(
        data,
        project.project_uuid,
        c.GraphLoadOptions(
            expected_board_uuid=project.board_uuid,
            expected_primary_pcb_doc_uuid=project.primary_pcb_doc_uuid,
            include_routing_primitives=full or graph.pcb_routing_primitives is not None,
        ),
    )
    if (
        result.design_digest != info["设计摘要"]
        or result.versions != info["文档版本"]
        or graph.graph_digest != info["图摘要"]
        or graph.graph_digest != c.canonical_digest(graph)
        or graph.project != result.graph.project
    ):
        raise ValueError("归档复算不一致")
    return result, graph


@dataclass(frozen=True)
class Audit:
    record: c.WorkingCopyRecord
    facts: c.GraphDiffReport
    statistics: dict[str, dict[str, int]]
    blockers: tuple[str, ...]


def _scope(data: Inspection) -> dict[Scope, str]:
    graph = data.graph
    project = graph.project
    host = project.primary_pcb_doc_uuid or ""
    objects: dict[Scope, str] = {}

    def add(doc: str, kind: str, local: str, identity: object) -> None:
        key = Scope(project.project_uuid, doc, kind, local)
        if not key.complete() or key in objects:
            raise ValueError("重复或不完整的副本对象身份")
        objects[key] = json.dumps(identity, ensure_ascii=False, sort_keys=True)

    snapshot = inspect_export(data.evidence.archive, max_bytes=64 << 20)
    if (
        snapshot.archive_sha256 != graph.provenance.archive_sha256
        or snapshot.design_digest != data.design_digest
    ):
        raise ValueError("归档身份漂移")
    for d in snapshot.documents:
        add(d.uuid, "DOCUMENT", d.uuid, d.kind)
        if d.uuid == host:
            for r in d.records:
                # 主板每条现行记录单独核对，包含板框、铜层、规则、属性及空网占位。
                add(
                    host,
                    "PCB_" + r.kind + "_RECORD",
                    r.local_id,
                    sha256(
                        json.dumps(dict(r.data), sort_keys=True, ensure_ascii=False).encode()
                    ).hexdigest(),
                )
                if r.kind == "NET":
                    net = json.loads(r.local_id)
                    if (
                        not isinstance(net, list)
                        or len(net) != 2
                        or net[0] != "NET"
                        or not isinstance(net[1], str)
                    ):
                        raise ValueError("网络键不完整")
                    add(host, "NET", r.local_id, net[1])
                if r.kind == "PAD_NET":
                    add(host, "PAD_NET", r.local_id, r.data.get("padNet"))
    add(host, "BOARD", project.board_uuid or "", host)
    for mapping in graph.cross_doc_identity:
        left, right = mapping.schematic_ref, mapping.pcb_ref
        uid = mapping.component_unique_id
        if not mapping.matched or not left or not right or not uid or right.doc_uuid != host:
            raise ValueError("副本实体无法唯一对齐")
        part = graph.components[uid]
        if (
            left.project_uuid != project.project_uuid
            or right.project_uuid != project.project_uuid
            or part.pcb_primitive_id != right.local_id
            or graph.pcb_placements[uid].primitive_id != right.local_id
        ):
            raise ValueError("副本实体跨作用域")
        add(
            left.doc_uuid,
            "UID",
            uid,
            [part.device_uuid, part.symbol_uuid, part.footprint_uuid, part.designator],
        )
        add(left.doc_uuid, "INSTANCE", left.local_id, [uid, part.symbol_uuid])
        add(host, "PCB_COMPONENT", right.local_id, [uid, part.footprint_uuid])
    for pin in graph.pins.values():
        add(
            pin.doc_uuid,
            "PIN",
            pin.pin_key,
            [pin.component_unique_id, pin.pin_number, pin.resolved_net],
        )
    for pad in graph.pads.values():
        add(
            host,
            "PAD",
            pad.pad_key,
            [pad.component_unique_id, pad.pad_number, pad.pcb_net, sorted(pad.matched_pin_keys)],
        )
    return objects


def _ref(key: Scope) -> c.ScopedObjectRef:
    return c.ScopedObjectRef(
        project_uuid=key.project, doc_uuid=key.document, object_type=key.kind, local_id=key.local_id
    )


def audit_existing(source: Inspection, other: Inspection) -> Audit:
    """仅为既有工程的只读对照。缺少独立证据的重映射一律不按同名或位号猜配。"""
    a, b = source.graph, other.graph
    original, candidate = a.project.project_uuid, b.project.project_uuid
    if original == candidate or source.evidence.session == other.evidence.session:
        raise ValueError("必须是独立工程和独立会话")
    if any(g.graph_digest != c.canonical_digest(g) for g in (a, b)):
        raise ValueError("统一图摘要不一致")
    facts = diff(a, b, c.DiffPurpose.COPY_VERIFICATION)
    left, right = _scope(source), _scope(other)
    pairs = []
    for key, value in left.items():
        target = Scope(candidate, key.document, key.kind, key.local_id)
        if target in right:
            pairs.append(Alignment(key, target, value == right[target]))
    matched = Counter(p.source.kind for p in pairs if p.evidence_verified)
    lc = Counter(k.kind for k in left)
    rc = Counter(k.kind for k in right)
    counts = {
        k: dict(源端=lc[k], 对照端=rc[k], 同键同身份=matched[k])
        for k in sorted(lc.keys() | rc.keys())
    }
    blockers = []
    equivalent = source.design_digest == other.design_digest
    if not equivalent:
        blockers.append("完整归档设计摘要不同")
    if matched != lc or matched != rc:
        blockers.append("存在缺失、变化或无法独立证明的对象映射")
    if not facts.identity_alignment or not all(i.verified for i in facts.identity_alignment):
        blockers.append("图差异存在未核验身份")
    if facts.unexpected_changes or facts.routing_primitive_diffs or facts.new_issues:
        blockers.append("存在计划外设计差异")
        equivalent = False
    if (
        facts.missing_data_items
        or facts.incomparable_items
        or any(
            g.coverage.identities_unresolved
            or g.coverage.pads_excluded
            or g.coverage.pins_excluded
            or not g.pads
            or not g.pins
            or not g.components
            or g.pcb_routing_primitives is None
            or any(p.resolved_net is None or p.geometry_conflict for p in g.pins.values())
            or any(p.pcb_net is None or len(p.matched_pin_keys) != 1 for p in g.pads.values())
            for g in (a, b)
        )
    ):
        blockers.append("存在缺证或不可比项")
    status = classify_copy(
        baseline=original,
        protected_projects=frozenset({original}),
        copy_project=candidate,
        required_source=frozenset(left),
        required_copy=frozenset(right),
        alignments=pairs,
        design_equivalent=equivalent and not blockers,
    )
    record = c.WorkingCopyRecord(
        source_project_uuid=original,
        baseline_archive_sha256=a.provenance.archive_sha256,
        copy_project_uuid=candidate,
        copy_verification_diff_id=facts.diff_id,
        design_equivalent=equivalent,
        id_preservation=c.IdPreservation(status),
        copy_doc_versions=other.versions,
        scoped_id_mappings=[
            c.ScopedIdMapping(
                source_ref=_ref(p.source),
                copy_ref=_ref(p.copy),
                evidence_basis="逐类作用域键与实例引用、端点或网络身份对照",
                verified=p.evidence_verified,
            )
            for p in pairs
        ],
        disposal_status=c.CopyDisposalStatus.RETAINED_FOR_AUDIT,
        verified_at=datetime.now(UTC),
    )
    return Audit(record, facts, counts, tuple(blockers))


def save_audit(audit: Audit) -> Path:
    directory = evidence_directory()
    (directory / "copy.json").write_text(audit.record.model_dump_json(indent=2), encoding="utf8")
    (directory / "diff.json").write_text(audit.facts.model_dump_json(indent=2), encoding="utf8")
    (directory / "summary.json").write_text(
        json.dumps(
            dict(
                范围="两份工程独立只读对照，本次对照不授予写权限",
                设计等价=audit.record.design_equivalent,
                身份核验=audit.record.id_preservation,
                分类=audit.statistics,
                阻断项=audit.blockers,
                未核验身份数=sum(not v.verified for v in audit.facts.identity_alignment),
                非预期变化数=len(audit.facts.unexpected_changes),
                布线差异数=len(audit.facts.routing_primitive_diffs),
                既有问题数=len(audit.facts.preexisting_issues),
                新增问题数=len(audit.facts.new_issues),
            ),
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf8",
    )
    return directory
