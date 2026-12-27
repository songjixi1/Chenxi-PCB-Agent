"""在独立副本上对照旧宿主、同步、重开三阶段证据。不得以差量替代整板 DRC。"""

from collections import Counter
from pathlib import Path
from typing import Any

from eda_agent.eda_adapter.cbb_live import LivePcbComponentState, ReceiverBoardSnapshot
from eda_agent.historical_assets.quality_gate import analyze_native_drc

from .batch_local_executor import _check_drc_evidence
from .cbb_scope import HOST
from .historical_source import read_layout_board
from .host_preservation import verify_host_preservation
from .stage1_authority import _canonical
from .stage1_execution import archive_file
from .stage1_ledger import expected_unrouted
from .stage1_readback import verify_endpoints

Row = dict[str, Any]


def observe_frozen_import(
    receipt_id: str, *, sync_archive: bytes | None = None
) -> ReceiverBoardSnapshot:
    """只对账完整绑定且停在导入或同步后的副本。不产生许可或改变台账。"""
    from hashlib import sha256

    from eda_agent.eda_adapter.cbb_live import ReceiverProjectRef, read_imported_host
    from eda_agent.eda_adapter.client import detect

    from .stage1_execution import reconcile
    from .stage1_ledger import ROOT, UNKNOWN, digest, local_batch_target

    status = reconcile(receipt_id)
    history = status["history"]
    events = {"reserved", "intent:create_receiver_project", "registered", "bound", UNKNOWN}
    if sync_archive is not None:
        count = history.get("reserved", {}).get("instance_count", 0)
        events.update(
            {
                "intent:place_instances_and_sync_pcb",
                "intent:save_schematic",
                "intent:import_changes",
                "intent:save_pcb",
                *(f"intent:place_{i}" for i in range(count)),
            }
        )
    # 画布与归档的同步比对可能在 before 事件落盘前拒绝。只允许以归档核对已绑定的现场。
    saved = (
        sync_archive is not None
        and "before" not in history
        and history.get("reserved", {}).get("stage") == "sync"
        and "intent:save_pcb" in history
        and history.get(UNKNOWN, {}).get("index") == 2
    )
    synced = "before" in history and sync_archive is not None
    if synced:
        if sha256(sync_archive or b"").hexdigest() != history["before"]["archive_sha256"]:
            raise ValueError("对账同步归档与已核实的台账摘要不同")
        events.add("before")
        if history["reserved"].get("stage") != "sync":
            events.update({"intent:restore_pcb_poses_and_save", "intent:restore_poses"})
    if status["state"] != UNKNOWN or status["frozen"] is not True or set(history) != events:
        raise ValueError("冻结副本须已绑定，且未开始放置或有完整同步归档")
    doc = history["reserved"]
    ref = ReceiverProjectRef(**history["bound"])
    if (
        digest(doc) != receipt_id
        or doc["kind"] != "cbb"
        or not local_batch_target(doc)
        or not (saved or synced or doc["baseline"].get("preexisting_components"))
        or history["registered"]["project_uuid"] != ref.project_uuid
        or doc["receiver_friendly_name"] != ref.friendly_name
    ):
        raise ValueError("对账登记与原审批清单不一致")
    return read_imported_host(detect(), ROOT, doc["baseline"], ref, sync_archive=sync_archive)


def _contacts(board: Row, drc: Row) -> Counter[tuple[str, str, str, str]]:
    """原生 obj1 是器件图元 ID 与封装焊盘 ID 的拼接。同号多焊盘不能互相抵销。"""
    rows = [r for r in drc["violations"] if r["error_type"] == "No Connection"]
    contacts: Counter[tuple[str, str, str, str]] = Counter()
    if not rows:
        return contacts
    pads: dict[str, tuple[str, str, str]] = {}
    for part in board["components"]:
        for pad in part.get("pads", ()):
            pid, local = part.get("pid"), pad.get("id")
            if not isinstance(pid, str) or not pid or not isinstance(local, str) or not local:
                raise ValueError("增量 DRC 缺少物理焊盘身份")
            if pid + local in pads:
                raise ValueError("增量 DRC 物理焊盘身份拼接不唯一")
            pads[pid + local] = (part["des"], pad["num"], pad["net"])
    for row in rows:
        token = row.get("obj1")
        point = (row.get("component"), row.get("pin"), row.get("net"))
        if not isinstance(token, str) or token not in pads or pads[token] != point:
            raise ValueError("增量 DRC 断连缺少可核实的物理焊盘身份")
        contacts[(*pads[token], token)] += 1
    return contacts


def capture_host(doc: Row, prior: ReceiverBoardSnapshot, evidence: Path) -> Row:
    """放置前对照已批准的原始归档和刚导入的副本，任何缺口均停止。"""
    baseline = doc["baseline"]
    if not prior.archive_bytes:
        raise ValueError("增量放置前缺少副本归档")
    # 判定前先保存原生证据。导入当次的编辑器元数据可能在重开时消失。
    path = evidence / "host_before.epro2"
    archive_file(path, prior.archive_bytes)
    original = Path(baseline["host_archive_path"]).read_bytes()
    kept = verify_host_preservation(
        original,
        prior.archive_bytes,
        receiver=prior.receiver,
        importing=bool(baseline.get("local_project_path")),
    )
    if kept["baseline_sha256"] != baseline["host_archive_sha256"] or kept["added_counts"]:
        raise ValueError("宿主副本导入时出现非预期变化")
    items = [r for r in doc["after"]["components"] if r["instance"] == HOST]
    endpoints = verify_endpoints(
        dict(components=items, allow_remap=False), prior, cbb_uids=frozenset()
    )
    board = read_layout_board(path)
    if not (
        board["archive_sha256"] == kept["archive_sha256"] == endpoints["archive_sha256"]
        and board["pcb_doc_uuid"] == prior.receiver.pcb_doc_uuid
    ):
        raise ValueError("导入副本的旧宿主证据不一致")
    drc = analyze_native_drc(
        prior.drc_details,
        board=board,
        routing_summary=board["routing_summary"],
        previous_summary=prior.drc_summary,
    )
    archive_file(
        evidence / "host_drc.json",
        _canonical(dict(summary=prior.drc_summary, details=prior.drc_details, analysis=drc)),
    )
    _check_drc_evidence(prior, drc)
    if not (drc["complete"] and (drc["passed"] or expected_unrouted(drc))):
        raise ValueError("宿主原生 DRC 存在未解释违例，禁止继续放置")
    _contacts(board, drc)
    return dict(
        imported=kept,
        endpoints=endpoints,
        links=baseline["host_links"],
        drc_before=drc,
    )


def compare_host_drc(
    evidence: Row, board: Row, drc: Row, protected: tuple[LivePcbComponentState, ...]
) -> Row:
    """导入前后按位号、引脚和实际网名逐项对照。旧件上新出现的断连单独列出。"""
    before = evidence["drc_before"]
    if not drc.get("complete") or drc.get("mapping_missing"):
        raise ValueError("重开增量 DRC 缺少完整焊盘映射")
    if before["routing_summary"] != drc["routing_summary"]:
        raise ValueError("旧宿主布线计数变化")
    old = {p.designator: p for p in protected}
    if len(old) != len(protected):
        raise ValueError("宿主旧位号重复")
    old_nets = {net for p in protected for net in p.pin_nets.values() if net}
    new = {c["des"] for c in board["components"]} - old.keys()
    connected = {
        net
        for c in board["components"]
        if c["des"] in new
        for net in c["pin_nets"].values()
        if net in old_nets
    }
    if connected != evidence["links"].keys():
        raise ValueError("重开实测接入宿主的网络与声明不同")

    # 既有器件和封装图元须逐次保留，故旧断连也必须能在重开主板上反查到同一焊盘。
    previous, current = _contacts(board, before), _contacts(board, drc)
    removed = previous - current
    if removed:
        raise ValueError("旧宿主断连无依据消失，无法解释增量 DRC")
    added = [key[:3] for key in (current - previous).elements()]
    for component, pin, net in added:
        if component not in new and (
            component not in old or net not in connected or old[component].pin_nets.get(pin) != net
        ):
            raise ValueError("非接入端点出现新增断连")
    return dict(
        protected_count=len(old),
        added_count=len(new),
        retained_disconnections=sum((current & previous).values()),
        removed_disconnections=sorted(key[:3] for key in removed.elements()),
        new_host_disconnections=sorted(p for p in added if p[0] in old),
        new_module_disconnections=sorted(p for p in added if p[0] in new),
        other_violations=drc["total_count"] - sum(current.values()),
    )
