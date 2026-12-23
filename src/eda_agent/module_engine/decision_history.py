"""离线归属裁定。重放只接受重新解析的图及原分区，绝不从文件加载已批准的分区。

操作者是未认证的自述。摘要链用于核对调用方固定的版本，不是身份签名、审核或写许可。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import contracts as c

from .clustering import apply_ambiguity_resolutions, verify_partition_conservation
from .net_classifier import net_classes_for_preview


@dataclass(frozen=True, slots=True)
class DecisionState:
    """已从原分区重放并复核的当前版本。执行器应独立固定版本号和链头。"""

    partition: c.ModulePartitionResult
    revision: int
    head_digest: str
    base_partition_digest: str


def net_members(graph: c.UnifiedCircuitGraph) -> dict[str, set[str]]:
    """按原图的网络索引合并引脚和焊盘，不把显式空网当成公共连接。"""
    return {
        key: {graph.pins[k].component_unique_id for k in net.pin_keys if k in graph.pins}
        | {graph.pads[k].component_unique_id for k in net.pad_keys if k in graph.pads}
        for key, net in graph.nets.items()
        if not net.is_explicit_empty
    }


def _refresh_boundaries(
    graph: c.UnifiedCircuitGraph, partition: c.ModulePartitionResult, changed: set[str]
) -> c.ModulePartitionResult:
    """只扫描一次网络，跨模块网络和电源地始终保留为边界。"""
    owners = {
        uid: m.module_id
        for m in partition.modules
        if m.module_id in changed
        for uid in m.member_component_ids
    }
    classes = net_classes_for_preview(graph)
    updates: dict[str, dict[str, list[str]]] = {
        mid: {"internal_nets": [], "boundary_nets": []} for mid in changed
    }
    for key, connected in sorted(net_members(graph).items()):
        touched = {owners[uid] for uid in connected if uid in owners}
        private = (
            len(touched) == 1
            and connected <= owners.keys()
            and classes[key] not in (c.NetClass.POWER, c.NetClass.GROUND)
        )
        for mid in touched:
            updates[mid]["internal_nets" if private else "boundary_nets"].append(key)
    modules = [
        m.model_copy(update=updates[m.module_id]) if m.module_id in changed else m
        for m in partition.modules
    ]
    draft = partition.model_copy(update={"modules": modules})
    return draft.model_copy(update={"partition_digest": c.canonical_digest(draft)})


def _json(value: dict[str, Any]) -> str:
    # 契约摘要默认排除 graph_digest 和 partition_digest，历史记录须显式包含两者。
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _digest(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _initial(
    graph: c.UnifiedCircuitGraph, base: c.ModulePartitionResult
) -> tuple[DecisionState, str]:
    project = graph.project
    board, pcb = project.board_uuid, project.primary_pcb_doc_uuid
    archive = graph.provenance.archive_sha256
    hosts = [doc for doc in graph.documents if doc.doc_type == c.DocType.HOST_PCB]
    if (
        not re.fullmatch("[0-9a-f]{64}", archive)
        or not board
        or not board.strip()
        or not pcb
        or not pcb.strip()
        or len(hosts) != 1
        or hosts[0].doc_uuid != pcb
        or hosts[0].board_uuid != board
        or hosts[0].project_uuid != project.project_uuid
    ):
        raise ValueError("裁定缺少唯一、完整的归档、板或主 PCB 身份")
    if graph.graph_digest != c.canonical_digest(graph) or base.graph_digest != graph.graph_digest:
        raise ValueError("裁定的源图摘要 graph_digest 不一致")
    base = c.ModulePartitionResult.model_validate(base.model_dump())
    if (
        base.partition_digest != c.canonical_digest(base)
        or base.resolved_ambiguity_history
        or base.requires_user_confirmation != bool(base.ambiguous_components)
        or not verify_partition_conservation(base, graph)["passed"]
    ):
        raise ValueError("裁定需要原始、守恒且摘要匹配的分区")
    modules = {m.module_id for m in base.modules}
    for item in base.ambiguous_components:
        component = graph.components[item.component_unique_id]
        if (
            component.unique_id != item.component_unique_id
            or component.designator != item.designator
            or item.resolution_record is not None
            or not modules.issuperset(item.candidate_module_ids)
            or (
                item.recommended_module_id is not None
                and item.recommended_module_id not in item.candidate_module_ids
            )
        ):
            raise ValueError("源图器件、候选模块或原始待裁定记录不一致")
    source = _json(
        {
            "version": 1,
            "archive_sha256": archive,
            "board_uuid": board,
            "pcb_doc_uuid": pcb,
            "graph_digest": graph.graph_digest,
            "base_partition_digest": base.partition_digest,
            "ambiguity_evidence": [a.model_dump(mode="json") for a in base.ambiguous_components],
            "source_conflicts": [
                f.model_dump(mode="json") for f in graph.provenance.source_conflicts
            ],
            "preexisting_issues": [
                i.model_dump(mode="json") for i in graph.coverage.preexisting_issues
            ],
        }
    )
    return DecisionState(base, 0, _digest(source), base.partition_digest), source


def _advance(
    graph: c.UnifiedCircuitGraph,
    state: DecisionState,
    reviewer: str,
    decisions: list[dict[str, Any]],
    recorded_at: str,
) -> tuple[DecisionState, str]:
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise ValueError("裁定必须注明操作者")
    if not isinstance(decisions, list) or not decisions:
        raise ValueError("裁定批次不能为空")
    pending = {a.component_unique_id: a for a in state.partition.ambiguous_components}
    module_ids = {m.module_id for m in state.partition.modules}
    changed: set[str] = set()
    fields = {"component_unique_id", "resolution_status", "resolved_module_id", "note"}
    for entry in decisions:
        if not isinstance(entry, dict) or entry.keys() - fields:
            raise ValueError("裁定含未允许的字段")
        uid, status = entry.get("component_unique_id"), entry.get("resolution_status")
        target, note = entry.get("resolved_module_id"), entry.get("note")
        if not isinstance(uid, str) or not uid.strip() or uid not in pending:
            raise ValueError("裁定器件重复或不在待裁定范围内")
        item = pending.pop(uid)
        if not isinstance(note, str) or not note.strip():
            raise ValueError("每项裁定须注明理由")
        if status == c.ResolutionStatus.RESOLVED_BY_USER:
            if (
                not isinstance(target, str)
                or target not in module_ids
                or target not in item.candidate_module_ids
            ):
                raise ValueError(f"器件 {uid} 的归属超出候选模块范围")
            changed.add(target)
        elif status != c.ResolutionStatus.DEFERRED_TO_SHARED or target is not None:
            raise ValueError("裁定状态无效或共享器件指定了目标模块")

    result, _ = apply_ambiguity_resolutions(
        state.partition, decisions, reviewer=reviewer, graph=graph
    )
    if changed:
        result = _refresh_boundaries(graph, result, changed)
    if not verify_partition_conservation(result, graph)["passed"]:
        raise ValueError("裁定后的分区不满足四集合守恒")
    revision = state.revision + 1
    record = _json(
        {
            "revision": revision,
            "parent_head_digest": state.head_digest,
            "before_partition_digest": state.partition.partition_digest,
            "partition_digest": result.partition_digest,
            "recorded_at": recorded_at,
            "reviewer": reviewer.strip(),
            "reviewer_verified": False,
            "decisions": decisions,
        }
    )
    return DecisionState(result, revision, _digest(record), state.base_partition_digest), record


_HEAD = "CREATE TABLE decision_head (source TEXT NOT NULL, revision INTEGER NOT NULL, digest TEXT NOT NULL)"
_EVENTS = "CREATE TABLE decisions (revision INTEGER PRIMARY KEY, record TEXT NOT NULL, digest TEXT NOT NULL)"
_APPLICATION_ID = int.from_bytes(b"EDA1", "big")


def _replay(
    db: sqlite3.Connection, graph: c.UnifiedCircuitGraph, state: DecisionState, source: str
) -> DecisionState:
    schema = db.execute("SELECT sql FROM sqlite_schema ORDER BY name").fetchall()
    if schema != [(_HEAD,), (_EVENTS,)]:
        raise ValueError("不是专用裁定历史数据库，拒绝读写")
    heads = db.execute("SELECT source, revision, digest FROM decision_head").fetchall()
    if len(heads) != 1 or heads[0][0] != source:
        raise ValueError("裁定历史的来源、板、主 PCB、源图或原始分区已变化")
    for revision, raw, digest in db.execute(
        "SELECT revision, record, digest FROM decisions ORDER BY revision"
    ):
        if not isinstance(raw, str) or revision != state.revision + 1 or _digest(raw) != digest:
            raise ValueError("裁定历史版本不连续或记录摘要不符")
        try:
            event = json.loads(raw)
            stamp = event["recorded_at"]
            if datetime.fromisoformat(stamp).tzinfo != UTC:
                raise ValueError("裁定记录时间缺少 UTC 时区")
            state, expected = _advance(graph, state, event["reviewer"], event["decisions"], stamp)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"第 {revision} 版裁定历史无效") from exc
        if raw != expected:
            raise ValueError("裁定历史的父版本或重算分区与记录不一致")
    if not state.revision or heads[0][1:] != (state.revision, state.head_digest):
        raise ValueError("裁定历史被截断或当前版本摘要不符")
    return state


class DecisionHistory:
    """每个文件只保存一个源版本。读不建库，追加须同时匹配版本、链头和当前分区。"""

    def __init__(self, path: Path) -> None:
        self.path = path.absolute()

    @contextmanager
    def _database(self, *, write: bool, create: bool = False) -> Iterator[sqlite3.Connection]:
        try:
            if create:
                # 排他创建防止两个首次提交者共同初始化，也不接管已有空文件。
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if any(
                    Path(f"{self.path}{suffix}").exists() for suffix in ("-journal", "-wal", "-shm")
                ):
                    raise ValueError("裁定路径已有数据库日志，拒绝接管")
                with self.path.open("xb"):
                    pass
            else:
                if (
                    self.path.is_symlink()
                    or not self.path.is_file()
                    or self.path.stat().st_nlink != 1
                ):
                    raise ValueError("裁定历史路径无效或文件已被占用")
                # 先以不可变模式识别文件，避免 SQLite 接管其他库的日志或创建旁文件。
                uri = f"{self.path.as_uri()}?mode=ro&immutable=1"
                with closing(sqlite3.connect(uri, uri=True)) as probe:
                    if probe.execute("PRAGMA application_id").fetchone() != (_APPLICATION_ID,):
                        raise ValueError("不是专用裁定历史数据库，拒绝读写")
            mode = "rw" if write else "ro"
            with closing(sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True)) as db, db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                if create:
                    db.execute(f"PRAGMA application_id={_APPLICATION_ID}")
                    db.execute(_HEAD)
                    db.execute(_EVENTS)
                yield db
        except (sqlite3.Error, OSError) as exc:
            raise ValueError("无法打开或提交裁定历史，请核对路径、文件格式和并发版本") from exc

    def read(
        self,
        graph: c.UnifiedCircuitGraph,
        base_partition: c.ModulePartitionResult,
        *,
        expected_revision: int | None = None,
        expected_head_digest: str | None = None,
    ) -> DecisionState:
        """只读重放全部历史。指定版本与当前记录不符时拒绝回退。"""
        state, source = _initial(graph, base_partition)
        if self.path.exists() or self.path.is_symlink():
            with self._database(write=False) as db:
                state = _replay(db, graph, state, source)
        if (
            expected_revision is not None
            and (type(expected_revision) is not int or state.revision != expected_revision)
            or expected_head_digest is not None
            and state.head_digest != expected_head_digest
        ):
            raise ValueError("裁定历史版本或链头摘要已变化")
        return state

    def append(
        self,
        graph: c.UnifiedCircuitGraph,
        base_partition: c.ModulePartitionResult,
        *,
        expected_revision: int,
        expected_head_digest: str,
        expected_partition_digest: str,
        reviewer: str,
        decisions: list[dict[str, Any]],
    ) -> DecisionState:
        """将裁定、旧状态引用和新分区摘要作为一个事务追加，拒绝旧页面覆盖。"""
        state, source = _initial(graph, base_partition)

        def prepare(current: DecisionState) -> tuple[DecisionState, str]:
            if (
                type(expected_revision) is not int
                or current.revision != expected_revision
                or current.head_digest != expected_head_digest
                or current.partition.partition_digest != expected_partition_digest
            ):
                raise ValueError("裁定版本、链头摘要或当前分区已变化，请重新读取")
            return _advance(graph, current, reviewer, decisions, datetime.now(UTC).isoformat())

        create = not self.path.exists()
        if create:
            # 第一次裁定先在内存验证完整批次，拒绝时不留下空库。
            result, record = prepare(state)
        with self._database(write=True, create=create) as db:
            if create:
                db.execute(
                    "INSERT INTO decision_head VALUES (?, ?, ?)", (source, 0, state.head_digest)
                )
            else:
                result, record = prepare(_replay(db, graph, state, source))
            db.execute(
                "INSERT INTO decisions VALUES (?, ?, ?)",
                (result.revision, record, result.head_digest),
            )
            db.execute(
                "UPDATE decision_head SET revision=?, digest=?",
                (result.revision, result.head_digest),
            )
        return result
