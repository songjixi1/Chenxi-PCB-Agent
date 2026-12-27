"""真实单板只读验收。导出仅留在工作树的本地证据目录。"""

import json
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import contracts as c
from eda_agent.eda_adapter.capture import Capture, capture
from eda_agent.eda_adapter.client import detect
from eda_agent.eda_adapter.schematic import inspect_export

from .archive_graph import inspect_snapshot
from .diagnostics import _ROOT
from .pcb_evidence import pcb_evidence, physical_geometry
from .projection import project_graph
from .supplement import with_supplement


@dataclass(frozen=True)
class Inspection:
    graph: c.UnifiedCircuitGraph
    evidence: Capture
    design_digest: str
    versions: dict[str, str]
    deleted: dict[str, int]


def inspect_capture(data: Capture, project_ref: str, options: c.GraphLoadOptions) -> Inspection:
    """从同次自有会话的归档、补充证据与独立末次导出重建图。"""
    board = options.expected_board_uuid
    primary = options.expected_primary_pcb_doc_uuid
    pcb = data.board.get("pcb")
    if (
        not board
        or not primary
        or data.board.get("uuid") != board
        or data.board.get("parentProjectUuid") != project_ref
        or not isinstance(pcb, dict)
        or pcb.get("uuid") != primary
        or pcb.get("parentProjectUuid") != project_ref
    ):
        raise ValueError("工程、板卡或主板身份不符")
    snapshot = inspect_export(data.archive, max_bytes=options.max_archive_bytes)
    versions = {d.uuid: d.version or "" for d in snapshot.documents}
    version = versions.get(primary, "")
    if options.include_live_supplement:
        if not data.final_archive:
            raise ValueError("缺少末次归档")
        end = inspect_export(data.final_archive, max_bytes=options.max_archive_bytes)
        if snapshot.design_digest != end.design_digest or versions != {
            d.uuid: d.version for d in end.documents
        }:
            raise ValueError("首尾基线不一致")
        view = with_supplement(
            snapshot,
            project=project_ref,
            board=board,
            primary=primary,
            version=version,
            live=data.supplement,
        )
    else:
        view = inspect_snapshot(
            snapshot, project=project_ref, board=board, primary=primary, version=version
        )
    identity = c.ProjectIdentity(
        project_uuid=project_ref,
        project_name=data.name,
        project_role=c.ProjectRole.SOURCE_READONLY,
        run_mode=c.RunMode(data.mode),
        client_version=data.version,
        board_uuid=board,
        primary_pcb_doc_uuid=primary,
    )
    graph = project_graph(
        snapshot, view, identity, include_routing=options.include_routing_primitives
    )
    if options.include_live_supplement and "pcb_check" in data.supplement:
        geometry = physical_geometry(graph, data.supplement["pcb_check"])
        placements = {
            uid: place.model_copy(update={"bbox_mil": geometry[uid].full})
            if uid in geometry
            else place
            for uid, place in graph.pcb_placements.items()
        }
        missing = [
            item for item in graph.coverage.missing_items if item.details.get("field") != "bbox_mil"
        ]
        absent = sorted(set(placements) - set(geometry))
        if absent:
            missing.append(
                c.DiagnosticItem(
                    code="PLACEMENT_INCOMPLETE",
                    message="封装缺少 bbox_mil 证据",
                    details=dict(field="bbox_mil", uids=absent),
                )
            )
        graph = graph.model_copy(
            update={
                "pcb_placements": placements,
                "coverage": graph.coverage.model_copy(update={"missing_items": missing}),
            }
        )
        graph = graph.model_copy(update={"graph_digest": c.canonical_digest(graph)})
    if c.UnifiedCircuitGraph.model_validate_json(
        graph.model_dump_json()
    ) != graph or graph.graph_digest != c.canonical_digest(graph):
        raise ValueError("统一图序列化或摘要校验失败")
    deleted = Counter(a.kind for d in snapshot.documents for a in d.tombstones)
    return Inspection(graph, data, snapshot.design_digest, versions, dict(deleted))


def read_project(
    project_ref: str, options: c.GraphLoadOptions, *, check_pcb: bool = False
) -> Inspection:
    if not options.expected_board_uuid or not options.expected_primary_pcb_doc_uuid:
        raise ValueError("真实采集必须绑定板卡与主 PCB")
    if check_pcb and not options.include_live_supplement:
        raise ValueError("原生检查需要同快照补充证据")
    data = capture(
        detect(),
        _ROOT,
        project=project_ref,
        board=options.expected_board_uuid,
        pcb=options.expected_primary_pcb_doc_uuid,
        limit=options.max_archive_bytes,
        supplement=options.include_live_supplement,
        check_pcb=check_pcb,
    )
    result = inspect_capture(data, project_ref, options)
    if check_pcb:
        pcb_evidence(result.graph, data.supplement.get("pcb_check"))
    return result


def evidence_directory() -> Path:
    root = _ROOT / ".work" / "evidence"
    if not root.resolve().is_relative_to(_ROOT):
        raise ValueError("证据目录越界")
    target = root / datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    target.mkdir(parents=True, exist_ok=False)
    return target


def save_inspection(result: Inspection) -> Path:
    graph = result.graph
    data = result.evidence
    target = evidence_directory()

    def save(name: str, value: object) -> None:
        (target / name).write_text(
            json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf8"
        )

    (target / "baseline.epro2").write_bytes(data.archive)
    if data.final_archive:
        (target / "after-read.epro2").write_bytes(data.final_archive)
    save(
        "capture.json",
        dict(
            name=data.name,
            mode=data.mode,
            version=data.version,
            session=data.session,
            board=data.board,
            supplement=data.supplement,
        ),
    )
    if "pcb_check" in data.supplement:
        save("pcb-check.json", asdict(pcb_evidence(graph, data.supplement["pcb_check"])))
    save("graph.json", graph.model_dump(mode="json"))
    save("coverage.json", graph.coverage.model_dump(mode="json"))
    save("identity.json", [i.model_dump(mode="json") for i in graph.cross_doc_identity])
    rows = []
    for p in graph.pads.values():
        pins = [graph.pins[k] for k in p.matched_pin_keys]
        rows.append(
            dict(
                位号=graph.components[p.component_unique_id].designator,
                焊盘号=p.pad_number,
                焊盘键=p.pad_key,
                原理图引脚=p.matched_pin_keys,
                原理图网络=[v.resolved_net for v in pins],
                PCB网络=p.pcb_net,
                状态=p.match_state,
            )
        )
    save("networks.json", dict(统计=graph.coverage.electrical_state_counts, 逐焊盘=rows))
    save(
        "inspection.json",
        dict(
            类型="真实只读采集",
            会话已关闭=True,
            工程=graph.project.model_dump(mode="json"),
            设计摘要=result.design_digest,
            图摘要=graph.graph_digest,
            文档版本=result.versions,
            已排除删除记录=result.deleted,
            引脚接触=Counter(p.contact_state for p in graph.pins.values()),
            已定位引脚=sum(p.location_mil is not None for p in graph.pins.values()),
            导线组=len(graph.local_wires),
            非空网名数=sum(not n.is_explicit_empty for n in graph.nets.values()),
            未验证库默认值=[
                v.designator for v in graph.components.values() if not v.library_verified
            ],
            文件摘要={p.name: sha256(p.read_bytes()).hexdigest() for p in sorted(target.iterdir())},
        ),
    )
    return target
