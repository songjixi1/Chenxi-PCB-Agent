"""复用 Journal 的原子审批占用，持久化每个写调用的意图和副本登记。"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

from . import human_signer
from .journal import Claim, Journal
from .lab_approval import CBB_DOMAIN, MODEL_DOMAIN
from .recovery import _writer
from .stage1_authority import DOMAIN, _canonical, _parse

ROOT = Path(__file__).resolve().parents[3]
DB = ROOT / ".work" / "execution" / "journal.sqlite3"
UNKNOWN = "TIMEOUT_UNKNOWN"
NO_WRITE = "RECONCILED_BEFORE_WRITE"
DONE = "COMPLETED_VERIFIED_REOPENED"
LAYOUT_DONE = "COMPLETED_LAYOUT_VERIFIED_UNROUTED"
SYNC_DONE = "COMPLETED_SYNC_VERIFIED_REOPENED"
# 电路检查点只能作为只读来源，原工作工程续写仍需另行核验和审批。
VERIFIED = (DONE, LAYOUT_DONE)
ACCEPTED = (*VERIFIED, SYNC_DONE)
_TERMINAL = (*ACCEPTED, "REJECTED")
UNROUTED_RESTRICTION = "完整原生 DRC 未通过，未布线 No Connection，生产复用前必须完成布线与复检"
PROTECTED_SOURCE_UUIDS = frozenset(
    {
        "08735b7e5f2341509c8a1e7d50222aa8",
        "33204013951f4e7883f5c54c08c3c260",
    }
)


def digest(value: object) -> str:
    return sha256(_canonical(value)).hexdigest()


def project(value: str, *, local: bool = False) -> str:
    if (
        local
        and isinstance(value, str)
        and re.fullmatch("[a-f0-9]{64}", value)
        and value.strip("0")
    ):
        return value
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:[a-fA-F0-9]{16}|[a-fA-F0-9]{32}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12})",
        value,
    ):
        raise ValueError("工程 UUID 缺失或不规范")
    return value.lower().replace("-", "")


def target(value: str, source: str | None = None) -> str:
    key = project(value, local=True)
    if key in PROTECTED_SOURCE_UUIDS or (source is not None and key == project(source)):
        raise ValueError("只读保护工程或与源工程相同，禁止写入")
    return key


def local_layout(doc: dict[str, Any]) -> bool:
    return doc["kind"] == "batch" and doc.get("domain") in (human_signer.DOMAIN, MODEL_DOMAIN)


def first_writeback(doc: dict[str, Any]) -> bool:
    previous = doc["baseline"].get("writeback", {})
    return (
        local_layout(doc)
        and previous.get("designated") is True
        and "receipt_id" not in previous
        and "continuation" not in doc["baseline"]
    )


def local_batch_target(doc: dict[str, Any]) -> str | None:
    baseline = doc["baseline"]
    if (
        (local_layout(doc) or (doc["kind"] == "cbb" and doc.get("standalone")))
        and baseline.get("local_project_path")
        and baseline.get("mode") in ("HALF_OFFLINE", "OFFLINE")
    ):
        folder = Path(baseline["local_project_path"]).parent
        if baseline.get("writeback", {}).get("designated"):
            return "local:" + str(folder).casefold()
        return "local:" + str(folder.parent).casefold()
    return None


def _check_scope(doc: dict[str, Any], scope: str, targets: set[str]) -> None:
    actual = json.loads(scope)
    account = "import:" + project(doc["baseline"]["account_uuid"])
    if local := local_batch_target(doc):
        targets = targets | {local}
        if actual == sorted(targets):
            return
        if local_layout(doc):
            raise ValueError("本地布局仅允许占用获批目录和副本名")
    # 旧版本地接收还占用同一账号。只兼容该精确集合，不改写历史占用。
    if actual != sorted(targets | {account}):
        raise ValueError("台账占用范围与审批不符")


OPERATIONS = {
    "eco": ("clone_eco_copy", "apply_eco_and_sync_pcb"),
    "cbb": (
        "create_receiver_project",
        "place_instances_and_sync_pcb",
        "restore_pcb_poses_and_save",
    ),
    "batch": ("apply_batch_moves_and_save",),
}
LOCAL_LAYOUT_OPERATIONS = ("create_local_copy", *OPERATIONS["batch"])
WRITEBACK_OPERATIONS = ("bind_local_project", *OPERATIONS["batch"])


def _sequence(doc: dict[str, Any]) -> list[str]:
    kind = doc["kind"]
    count = doc["instance_count"]
    local = local_layout(doc)
    sheet = local and human_signer.sheet_only(doc)
    sync = doc.get("stage") == "sync"
    if sync:
        plan = doc["sync_plan"]
        if (
            kind != "cbb"
            or not doc.get("standalone")
            or doc["arrange_silkscreen"]
            or plan["sync_only"] is not True
            or not re.fullmatch("[0-9a-f]{64}", doc["source_plan_digest"])
        ):
            raise ValueError("同步清单与执行范围不一致")
    elif "stage" in doc or "sync_plan" in doc or "source_plan_digest" in doc:
        raise ValueError("未知执行阶段")
    operations = LOCAL_LAYOUT_OPERATIONS if local else OPERATIONS.get(kind, ())
    from .catalog_sheet import operation, scope

    catalog = scope(doc) if "catalog" in doc["baseline"] else False
    writeback = doc["baseline"].get("writeback")
    if "writeback" in doc["baseline"]:
        if not local or sheet or not isinstance(writeback, dict) or not writeback:
            raise ValueError("原位写回仅限本地 PCB 布局")
        operations = (
            ("bind_local_project", operation(doc["baseline"]["catalog"]))
            if catalog
            else WRITEBACK_OPERATIONS
        )
    if local and ("pin_sync" in doc["baseline"] or doc["before"] != doc["after"]):
        from .layout_pin_sync import check_scope

        check_scope(doc)
    if "continuation" in doc["baseline"]:
        continuation = doc["baseline"]["continuation"]
        if (
            not local
            or sheet
            or not isinstance(continuation, dict)
            or not re.fullmatch("[0-9a-f]{64}", continuation.get("receipt_id", ""))
            or (writeback and writeback.get("receipt_id") != continuation["receipt_id"])
        ):
            raise ValueError("续接回执与工作工程不一致")
    if sync:
        operations = operations[:2]
    if (
        kind not in OPERATIONS
        or doc["operations"] != (["create_local_copy"] if sheet else list(operations))
        or doc["domain"] not in (DOMAIN, CBB_DOMAIN, human_signer.DOMAIN, MODEL_DOMAIN)
        or (
            doc["domain"] in (human_signer.DOMAIN, MODEL_DOMAIN)
            and (
                (not local and (kind != "cbb" or doc.get("standalone") is not True))
                or (
                    local
                    and (
                        doc.get("standalone")
                        or not local_batch_target(doc)
                        or doc["copy"] is not None
                        or doc["move_count"] != len(doc["moves"])
                        or doc["silk_count"] != len(doc["silk_moves"])
                        or not (sheet or catalog or doc["moves"] or doc["silk_moves"])
                    )
                )
                or (
                    doc["domain"] == MODEL_DOMAIN
                    and (
                        not local
                        or sheet
                        or doc["approval_channel"] != "model"
                        or doc["authority"]["issuer"] == doc["authority"]["executor"]
                    )
                )
                or (
                    doc["domain"] == human_signer.DOMAIN
                    and (
                        doc["approval_channel"] != human_signer.CHANNEL
                        or not re.fullmatch("[0-9a-f]{64}", doc["authority"]["key_sha256"])
                    )
                )
                or doc["mode"] not in ("HALF_OFFLINE", "OFFLINE", "ONLINE")
                or doc["mode"] != doc["baseline"].get("mode", "ONLINE")
                or len(doc["instances"]) != count
            )
        )
        or (
            doc["domain"] == CBB_DOMAIN
            and (
                kind != "cbb"
                or doc.get("standalone") is not True
                or doc["baseline"]["mode"] not in ("HALF_OFFLINE", "OFFLINE")
                or not doc["baseline"]["local_project_path"]
                or doc["baseline"]["preexisting_components"]
                or doc["baseline"]["host_archive_path"]
                or doc["authority"]["issuer"] == doc["authority"]["executor"]
            )
        )
        or doc["ledger"] != digest(str(DB).casefold())
        or not re.fullmatch("[0-9a-f]{64}", doc["plan_hash"])
        or type(count) is not int
        or (count < 1 if kind == "cbb" else count != 0)
    ):
        raise ValueError("执行范围或原计划与台账不符")
    if kind == "batch":
        create = ["intent:" + operations[0], "registered"] if local else []
        if sheet:
            return ["reserved", *create, "bound", "before"]
        return ["reserved", *create, "bound", "before", "intent:" + operations[-1]]
    if kind == "eco":
        return [
            "reserved",
            "intent:clone_eco_copy",
            "registered",
            "bound",
            "before",
            "intent:apply_eco_and_sync_pcb",
        ]
    return [
        "reserved",
        "intent:create_receiver_project",
        "registered",
        "bound",
        "intent:place_instances_and_sync_pcb",
        *(f"intent:place_{i}" for i in range(count)),
        "intent:save_schematic",
        "intent:import_changes",
        "intent:save_pcb",
        "before",
        *(
            []
            if sync
            else [
                "intent:restore_pcb_poses_and_save",
                "intent:restore_poses",
                "intent:save_restored_pcb",
            ]
        ),
    ]


def _ref(value: dict[str, Any]) -> dict[str, Any]:
    return {**value, "project_uuid": target(value["project_uuid"])}


def _bound(
    doc: dict[str, Any], history: dict[str, Any], uid: str | None, binding: bytes | None
) -> None:
    registered = history.get("registered")
    if (registered is None) != (uid is None) or (
        registered is not None and target(registered["project_uuid"]) != target(str(uid))
    ):
        raise ValueError("工程登记与占用不一致")
    ref = history.get("bound")
    if ref is None:
        if binding is not None:
            raise ValueError("缺少工程绑定事件")
        return
    if binding is None or _ref(_parse(binding)) != _ref(ref):
        raise ValueError("绑定与台账不符")
    account = doc["baseline"]["account_uuid"]
    if project(ref["account_uuid"]) != project(account):
        raise ValueError("绑定账号漂移")
    if doc.get("standalone") or local_layout(doc):
        baseline = doc["baseline"]
        path = baseline.get("local_project_path", "")
        if "writeback" in baseline and baseline["writeback"]["project_uuid"] != uid:
            raise ValueError("写回工作工程与原登记身份不一致")
        if (
            path != ref.get("local_project_path", "")
            or baseline.get("mode", "") != ref.get("local_mode", "")
            or (path and sha256(str(Path(path).parent).encode()).hexdigest() != uid)
        ):
            raise ValueError("台账工程路径或模式与绑定不符")
    if doc["kind"] == "batch" and not local_layout(doc):
        if _ref(doc["copy"]) != _ref(ref) or uid is not None:
            raise ValueError("批量移动副本与审批不符")
    elif local_layout(doc) and ref["source_project_uuid"] != doc["baseline"]["source_project_uuid"]:
        raise ValueError("批量移动副本来源与审批不符")
    elif target(ref["project_uuid"]) != target(str(uid)):
        raise ValueError("导入与绑定工程不一致")


def _proof(
    proof: dict[str, Any],
    expected: dict[str, Any],
    ref: dict[str, Any],
    *,
    standalone: bool = False,
) -> None:
    rows = proof["uid_mapping"]
    if standalone:
        from .cbb_library_binding import project_libraries
        from .cbb_scope import HOST, project_cbb_expected

        expected, _ = project_cbb_expected(expected, rows)
        aliases = proof["library_mapping"]
        if set(aliases) != {row["instance"] for row in rows} - {HOST} or any(
            not links or len(links) != len(set(links.values())) for links in aliases.values()
        ):
            raise ValueError("实例库映射缺失或合并")
        project_libraries(expected, aliases)

    def members(items: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
        return sorted((r["instance"], r["source_uid"], r["designator"]) for r in items)

    if (
        not rows
        or not re.fullmatch("[a-f0-9]{64}", proof["batch_invariant_sha256"])
        or not re.fullmatch("[a-f0-9]{64}", proof["archive_sha256"])
        or any(type(proof[k]) is not int for k in ("component_count", "pin_count", "pad_count"))
        or proof["component_count"] != len(rows)
        or proof["pin_count"] != sum(len(r["pins"]) for r in expected["components"])
        or proof["pad_count"]
        != sum(len(ids) for r in expected["components"] for ids in r["pads"].values())
        or members(rows) != members(expected["components"])
        or len({r["unique_id"] for r in rows if r["unique_id"]}) != len(rows)
        or proof["expected_sha256"] != digest(expected)
        or any(
            project(proof["scope"][k], local=k == "project_uuid")
            != project(ref[k], local=k == "project_uuid")
            for k in ("project_uuid", "board_uuid", "schematic_uuid", "pcb_doc_uuid")
        )
    ):
        raise ValueError("端点证据缺失或身份偏移")


def check_cbb_transition(before: dict[str, Any], after: dict[str, Any]) -> None:
    if "host_preservation" in before or "host_preservation" in after:
        for k in ("baseline_sha256", "preserved_sha256", "preserved_counts"):
            if before["host_preservation"][k] != after["host_preservation"][k]:
                raise ValueError("既有宿主图元证据在同步与重开之间变化")
    if before["library_mapping"] != after["library_mapping"]:
        raise ValueError("已核实的库映射发生变化")
    check_tickets(before, after)


def check_tickets(before: dict[str, Any], after: dict[str, Any]) -> None:
    """首次票号属于编辑器元数据，保存重开只允许移除已有记录的票号。"""
    first, second = before.get("first_tickets"), after.get("first_tickets")
    if (
        not isinstance(first, dict)
        or not isinstance(second, dict)
        or any(
            type(value) is not int or value < 0
            for data in (first, second)
            for value in data.values()
        )
        or any(first.get(key) != value for key, value in second.items())
    ):
        raise ValueError("首次票号缺证、增加或改变")


def cbb_physical_passed(audit: dict[str, Any], silk_issues: list[str]) -> bool:
    """执行和恢复采用同一组本体、焊盘、并联去耦和丝印门禁。"""
    silk = audit["silkscreen_audit"]
    counts = (
        audit["oob_count"],
        audit["body_overlap_count"],
        audit["pad_overlap_count"],
        audit["pad_body_overlap_count"],
        audit["parallel_decoupling_check"]["violation_count"],
        silk["inverted_count"],
        silk["silk_overlap_count"],
        silk["pad_overlap_count"],
        silk["body_occluded_count"],
        silk["oob_count"],
    )
    return (
        silk_issues == []
        and all(type(n) is int and n == 0 for n in counts)
        and (audit["body_geometry_verified"] is True or audit["envelope_overlap_count"] == 0)
    )


def expected_unrouted(drc: dict[str, Any]) -> bool:
    """未布线仅允许完整、已解释的 No Connection，不能省略或改写 DRC 结论。"""
    rows = drc.get("violations")
    return (
        drc.get("classification") == "UNROUTED_ONLY"
        and drc.get("complete") is True
        and drc.get("passed") is False
        and drc.get("expected_unrouted_no_connection") is True
        and isinstance(rows, list)
        and type(drc.get("total_count")) is int
        and drc["total_count"] == len(rows) > 0
        and all(isinstance(row, dict) and row.get("error_type") == "No Connection" for row in rows)
    )


def _check_increment(
    doc: dict[str, Any], ref: dict[str, Any], check: dict[str, Any], before: dict[str, Any]
) -> None:
    """核对导入、同步和重开确实保护同一组旧件和图元。"""
    from .cbb_scope import HOST

    base, evidence = doc["baseline"], check["host_increment"]
    rows = [r for r in doc["after"]["components"] if r["instance"] == HOST]
    _proof(evidence["endpoints"], dict(components=rows, allow_remap=False), ref)
    imported = evidence["imported"]
    drc, delta = evidence["drc_before"], evidence.get("delta", {})
    if (
        not rows
        or len(rows) != len(base["preexisting_components"])
        or imported["baseline_sha256"] != base["host_archive_sha256"]
        or imported["archive_sha256"] != evidence["endpoints"]["archive_sha256"]
        or imported["added_counts"]
        or imported["preserved_counts"]["PCB.COMPONENT"] != len(rows)
        or evidence["links"] != base["host_links"]
        or drc["complete"] is not True
        or not (drc["passed"] is True or expected_unrouted(drc))
    ) or (
        doc.get("stage") != "sync"
        and (
            delta["protected_count"] != len(rows)
            or delta["added_count"] != len(doc["after"]["components"]) - len(rows)
            or delta["removed_disconnections"]
            or delta["other_violations"] != 0
            or delta["retained_disconnections"] != drc["total_count"]
        )
    ):
        raise ValueError("既有宿主导入证据或增量核验不完整")
    reviews = base.get("reuse_review", {}).get("instances", {})
    if any("eco" in review for review in reviews.values()):
        expected = {
            (reviews[row["instance"]]["target_designator"], number, pad_id, net, net)
            for row in doc["after"]["components"]
            if row["instance"] != HOST
            for number, net in row["pins"].items()
            for pad_id in row["pads"][number]
        }
        for proof in (before, check["endpoints"]):
            actual = proof["added_connections"]
            observed = [
                (p["designator"], p["pin"], p["pad_id"], p["schematic_net"], p["pcb_net"])
                for p in actual["endpoints"]
            ]
            if (
                actual["evidence_level"] != "ARCHIVE_VERIFIED"
                or actual["electrically_verified"] is not False
                or any(actual[k] != "UNKNOWN" for k in ("direction", "polarity", "rated_current"))
                or not expected
                or len(observed) != len(expected)
                or set(observed) != expected
            ):
                raise ValueError("单件归档实读与签批端点不符")
    previous = imported
    for proof in (before, check["endpoints"]):
        kept = proof["host_preservation"]
        if "first_tickets" in previous or "first_tickets" in kept:
            permitted = dict(previous["first_tickets"])
            for token, pair in kept.get("materialized_tickets", {}).items():
                if (
                    proof is not before
                    or token in permitted
                    or not isinstance(pair, list)
                    or len(pair) != 2
                    or any(type(n) is not int for n in pair)
                    or not 0 <= pair[0] < pair[1]
                    or kept["first_tickets"].get(token) != pair[0]
                ):
                    raise ValueError("既有图元的首次票号来源不符")
                permitted[token] = pair[0]
            check_tickets({"first_tickets": permitted}, kept)
        previous = kept
        if kept["archive_sha256"] != proof["archive_sha256"] or any(
            kept[k] != imported[k]
            for k in ("baseline_sha256", "preserved_sha256", "preserved_counts")
        ):
            raise ValueError("宿主图元证据与导入基线不一致")


def _terminal(
    key: str,
    approval_id: str,
    event: str,
    history: dict[str, Any],
    scope: str,
    times: dict[str, datetime],
) -> None:
    doc, payload = history["reserved"], history[event]
    receipt = payload["receipt"]
    approval = receipt["approval"]
    check = receipt["verification"]
    verdict = receipt["verdict"]
    kind = doc["kind"]
    ref = history["bound"]
    targets: set[str] = set()
    if doc["domain"] in (CBB_DOMAIN, MODEL_DOMAIN) and (
        approval.get("domain") != doc["domain"]
        or approval["approver"] != doc["authority"]["issuer"]
        or approval.get("executor") != doc["authority"]["executor"]
    ):
        raise ValueError("实验签发或执行主体漂移")
    if doc["domain"] == human_signer.DOMAIN and (
        approval.get("domain") != human_signer.DOMAIN
        or approval.get("approval_channel") != human_signer.CHANNEL
        or approval["approver"] != doc["authority"]["approver"]
        or approval.get("key_sha256") != doc["authority"]["key_sha256"]
        or ref["friendly_name"] != doc["receiver_friendly_name"]
    ):
        raise ValueError("真人审批的签发主体或目标漂移")
    if kind == "batch" and not local_layout(doc):
        targets.add(target(ref["project_uuid"]))
    else:
        targets.add("name:" + ref["friendly_name"].strip().casefold())
        if kind == "eco":
            source = project(receipt["source_project_uuid"])
            target(ref["project_uuid"], source)
            targets.add(source)
    _check_scope(doc, scope, targets)
    start = datetime.fromisoformat(approval["issued_at_iso"])
    end = datetime.fromisoformat(approval["expires_at_iso"])
    if (
        not approval["approver"].strip()
        or not 0 < (end - start).total_seconds() <= 900
        or any(not start <= at < end for k, at in times.items() if k.startswith("intent:"))
        or payload["receipt_sha256"] != digest(receipt)
        or approval["approved_digest"] != key
        or approval["receipt_id"] != key
        or approval["approval_id"] != approval_id
        or receipt["plan_id"] != doc["plan_id"]
        or receipt["plan_digest"] != doc["plan_hash"]
        or not isinstance(verdict, str)
        or not verdict
        or not (payload["verdict"] == verdict == check["verdict"])
        or event != (verdict if verdict in ACCEPTED else "REJECTED")
        or _ref(receipt["receiver" if kind == "cbb" else "copy_ref"]) != _ref(ref)
    ):
        raise ValueError("终局回执、审批、绑定或原计划不符")
    if event in ACCEPTED and (event == SYNC_DONE) != (doc.get("stage") == "sync"):
        raise ValueError("终局与审批阶段不一致")
    if event == SYNC_DONE:
        from .cbb_checkpoint import validate_sync

        validate_sync(doc, receipt, history["before"])
    if event == DONE and kind == "cbb" and check.get("pcb_quality_audit"):
        drc = check["pcb_quality_audit"]["drc_analysis"]
        if (
            drc["classification"] != "PASSED"
            or drc["passed"] is not True
            or drc["complete"] is not True
        ):
            raise ValueError("完整重开通过与原生 DRC 结果不符")
    if local_layout(doc) and event in VERIFIED:
        from .layout_netlists import validate_receipt

        validate_receipt(ROOT, doc, history["before"], receipt)
        if "catalog" in doc["baseline"]:
            detail = doc["baseline"]["catalog"]
            if "detach" in detail and (
                check["endpoints"].get("detached_signature")
                != detail["detach"]["plan"]["expected_signature"]
                or check["endpoints"].get("master_sha256") != detail["detach"]["master"]["sha256"]
            ):
                raise ValueError("未通过单板和独立母版重开核验")
            if check["endpoints"].get("catalog_verified") != dict(
                board=detail["board_name"], lines=len(detail["rows"])
            ):
                raise ValueError("展示板说明缺少独立重开核验")
        audit = check["pcb_quality_audit"]
        drc = audit["drc_analysis"]
        passed = event == DONE
        check_tickets(doc["baseline"], history["before"])
        check_tickets(history["before"], check["endpoints"])
        if continuation := doc["baseline"].get("continuation"):
            if (
                receipt.get("continuation") != continuation
                or continuation["stage"] != "layout"
                or continuation["checkpoint_file"] != doc["options"]["checkpoint_file"]
                or check["pose_evidence"]["issue_count"] != 0
                or check["pose_evidence"]["archive_issue"] is not None
                or (
                    continuation["protected_designators"]
                    and check["host_delta"]["protected_count"]
                    != len(continuation["protected_designators"])
                )
            ):
                raise ValueError("续接阶段、宿主保护或逐件位姿证据不符")
        if (
            receipt["ok"] is not True
            or receipt["local_project_path"] != ref["local_project_path"]
            or receipt["drc_passed"] is not passed
            or check["pose_hits"] != doc["move_count"]
            or check["silk_hits"] != doc["silk_count"]
            or history["before"]["batch_invariant_sha256"] != doc["baseline"]["invariant"]
            or audit["hard_passed"] is not True
            or not cbb_physical_passed(audit, [])
            or (
                passed
                and (
                    drc["classification"] != "PASSED"
                    or drc["complete"] is not True
                    or drc["passed"] is not True
                    or drc["total_count"] != 0
                )
            )
            or (
                not passed
                and (
                    not expected_unrouted(drc)
                    or receipt["production_reuse_allowed"] is not False
                    or receipt["next_action"] != "人工布线并复验 DRC"
                )
            )
        ):
            raise ValueError("本地布局终局与重开质量证据不符")
    elif event == LAYOUT_DONE:
        audit = check["pcb_quality_audit"]
        gate = receipt["quality_gate"]
        issue_fields = (
            "host_issues",
            "uid_mapping_issues",
            "pose_misses",
            "pin_evidence_issues",
            "named_pin_diffs",
            "unexpected_pin_connections",
            "auto_private_net_issues",
            "cross_instance_leaks",
        )
        if (
            kind != "cbb"
            or doc.get("standalone") is not True
            or "archive_issue" in check
            or "readback_issue" in check
            or check["uid_mapping_status"] != "COMPLETE"
            or check["unmatched_expected_count"] != 0
            or check["expected_component_count"] != check["reopened_component_count"]
            or check["pose_hits"] != check["expected_member_count"]
            or check["pose_hits"] <= 0
            or check["named_pin_hits"] != check["named_pin_checked"]
            or check["unconnected_pin_hits"] != check["unconnected_pin_checked"]
            or check["auto_private_net_hits"] != check["auto_private_net_checked"]
            or any(check[field] != [] for field in issue_fields)
            or not cbb_physical_passed(audit, check["silkscreen_issues"])
            or not expected_unrouted(audit["drc_analysis"])
            or audit["quality_decision"] != "EXPERIMENTAL_REUSE_ALLOWED"
            or audit["production_reuse_allowed"] is not False
            or UNROUTED_RESTRICTION not in audit["quality_restrictions"]
            or gate["decision"] != audit["quality_decision"]
            or gate["drc_classification"] != "UNROUTED_ONLY"
            or gate["production_reuse_allowed"] is not False
        ):
            raise ValueError("未布线布局终局与脱源实例或质量证据不符")
    if event in ACCEPTED:
        after = check["endpoints"]
        _proof(after, doc["after"], ref, standalone=doc.get("standalone", False))
        before = history["before"]
        if doc.get("standalone"):
            check_cbb_transition(before, after)
            if "host_links" in doc["baseline"]:
                _check_increment(doc, ref, check, before)
        previous = {r["designator"]: r for r in before["uid_mapping"]}
        if (
            any(previous.get(r["designator"]) != r for r in after["uid_mapping"])
            or (
                kind != "eco"
                and before["batch_invariant_sha256"] != after["batch_invariant_sha256"]
            )
            or check.get("readback_issue")
            or receipt["reopened_archive_sha256"] != after["archive_sha256"]
            or (kind == "batch" and receipt["before_archive_sha256"] != before["archive_sha256"])
        ):
            raise ValueError("重开后保留件或工程证据发生漂移")


def _unwritten(history: dict[str, Any]) -> dict[str, Any]:
    """只认既有工程已绑定、尚无临写快照和写入意图的失败。"""
    doc = history["reserved"]
    base = doc["baseline"]
    prior = base.get("writeback", {})
    if (
        list(history) != ["reserved", "intent:bind_local_project", "registered", "bound", UNKNOWN]
        or not local_layout(doc)
        or not prior.get("receipt_id")
        or history[UNKNOWN].get("index") != 1
        or not local_batch_target(doc)
        or doc["operations"][0] != "bind_local_project"
        or prior["project_uuid"] != history["bound"]["project_uuid"]
    ):
        raise ValueError("缺少写前失败证明或已经进入写入阶段")
    return dict(
        receipt=digest(doc),
        prior=prior["receipt_id"],
        project=prior["project_uuid"],
        disk=prior["disk"],
        archive=base["host_archive_sha256"],
        proof=digest(history),
    )


def _registration(db: sqlite3.Connection, uid: str, *, before: str | None = None) -> str:
    """唯一创建登记永久保留。后续工作工程回执通过同一 UUID 的登记事件串联。"""
    if not db.execute("SELECT 1 FROM move_control WHERE copy_project=?", (uid,)).fetchone():
        raise ValueError("缺少初次创建登记")
    events = db.execute(
        """SELECT receipt FROM execution_events WHERE event='registered' AND payload=?
           AND (? IS NULL OR rowid < (SELECT rowid FROM execution_events
                WHERE receipt=? AND event='registered')) ORDER BY rowid DESC""",
        (_canonical({"project_uuid": target(uid)}), before, before),
    )
    expected = None
    for (receipt,) in events:
        released = db.execute(
            "SELECT payload FROM execution_events WHERE receipt=? AND event=?", (receipt, NO_WRITE)
        ).fetchone()
        if not released:
            if expected is not None and receipt != expected:
                raise ValueError("写前对账的前序回执不一致")
            return str(receipt)
        rows = db.execute(
            "SELECT event,payload FROM execution_events WHERE receipt=? ORDER BY seq", (receipt,)
        ).fetchall()
        proof = _unwritten({k: _parse(v) for k, v in rows[:-1]})
        if (
            rows[-1][0] != NO_WRITE
            or proof != _parse(released[0])
            or proof["receipt"] != receipt
            or proof["project"] != uid
            or expected not in (None, proof["prior"])
        ):
            raise ValueError("写前对账记录不完整")
        expected = proof["prior"]
    raise ValueError("缺少工程登记事件")


class ExecutionJournal(Journal):
    def __init__(self, *, readonly: bool = False) -> None:
        if DB.parent.parent.resolve() != DB.parent.parent:
            raise ValueError("台账父路径异常")
        if not readonly:
            DB.parent.mkdir(parents=True, exist_ok=True)
        if DB.resolve() != DB or DB.is_symlink() or DB.parent.resolve() != DB.parent:
            raise ValueError("执行台账路径异常")
        if readonly:
            self._path = DB
            with self._reader() as db:
                self._identity(db)
            return
        marker = DB.with_suffix(".initialized")
        if marker.exists() and (not DB.is_file() or DB.stat().st_size == 0):
            raise ValueError("执行台账丢失，禁止初始化或重试")
        super().__init__(DB)
        with self._transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS execution_events(
                receipt TEXT NOT NULL REFERENCES requests, seq INTEGER NOT NULL,
                event TEXT NOT NULL, at_utc TEXT NOT NULL, payload BLOB NOT NULL,
                PRIMARY KEY(receipt,seq), UNIQUE(receipt,event))""")
            db.execute("CREATE TABLE IF NOT EXISTS execution_identity(id TEXT PRIMARY KEY)")
            row = db.execute("SELECT id FROM execution_identity").fetchone()
            if row is None:
                if marker.exists():
                    raise ValueError("执行台账已被替换")
                db.execute("INSERT INTO execution_identity VALUES (?)", (os.urandom(32).hex(),))
            identity = db.execute("SELECT id FROM execution_identity").fetchone()[0]
            if not marker.exists():
                with marker.open("x", encoding="ascii") as stream:
                    stream.write(identity)
                    stream.flush()
                    os.fsync(stream.fileno())
            if marker.read_text("ascii") != identity:
                raise ValueError("执行台账身份不符")

    def _identity(self, db: sqlite3.Connection) -> None:
        marker = self._path.with_suffix(".initialized")
        rows = db.execute("SELECT id FROM execution_identity").fetchall()
        if marker.is_symlink() or rows != [(marker.read_text("ascii"),)]:
            raise ValueError("台账与独立标记不一致")

    def record(self, claim: Claim, event: str, payload: Any) -> None:
        data = _canonical(payload)
        key = claim.receipt_id
        with self._transaction() as db:
            self._identity(db)
            _writer(db, claim)
            events = [
                r[0]
                for r in db.execute(
                    "SELECT event FROM execution_events WHERE receipt=? ORDER BY seq", (key,)
                )
            ]
            if events and events[-1] in (*_TERMINAL, UNKNOWN, NO_WRITE):
                raise ValueError("已结束或冻结，禁止再写")
            if not events:
                if event != "reserved" or digest(payload) != key:
                    raise ValueError("初始登记与审批不符")
            elif event != UNKNOWN:
                doc = json.loads(
                    db.execute(
                        "SELECT payload FROM execution_events WHERE receipt=? AND seq=0", (key,)
                    ).fetchone()[0]
                )
                if digest(doc) != key:
                    raise ValueError("冻结清单已改变")
                steps = _sequence(doc)
                if events != steps[: len(events)] or (
                    event not in _TERMINAL if events == steps else event != steps[len(events)]
                ):
                    raise ValueError("写入意图、映射或重开步骤不完整")
            if event == "registered":
                uid = target(payload["project_uuid"])
                try:
                    if first_writeback(doc):
                        self._fresh(db, doc, key)
                    db.execute("INSERT INTO targets VALUES (?,?)", (uid, key))
                    if (previous := doc["baseline"].get("writeback")) and not first_writeback(doc):
                        if (
                            previous["project_uuid"] != uid
                            or _registration(db, uid) != previous["receipt_id"]
                            or self._restore(db, previous["receipt_id"])["frozen"]
                        ):
                            raise ValueError("工作工程已冻结或回执过期")
                    else:
                        db.execute(
                            "UPDATE move_control SET copy_project=? WHERE receipt=?", (uid, key)
                        )
                except sqlite3.IntegrityError as exc:
                    raise ValueError("副本已被登记或冻结") from exc
            if event == "bound":
                key_project = target(payload["project_uuid"])
                registered = db.execute(
                    "SELECT copy_project FROM move_control WHERE receipt=?", (key,)
                ).fetchone()[0]
                if doc["kind"] == "batch" and not local_layout(doc):
                    if digest(doc["copy"]) != digest(payload):
                        raise ValueError("副本范围与审批不符")
                elif (prior := doc["baseline"].get("writeback")) and not first_writeback(doc):
                    if (
                        registered is not None
                        or key_project != prior["project_uuid"]
                        or _registration(db, key_project) != key
                    ):
                        raise ValueError("工作工程二次绑定不一致")
                elif key_project != registered:
                    raise ValueError("副本未登记")
                # 绑定完成后只释放本请求持有的账号级导入互斥。
                db.execute("DELETE FROM targets WHERE receipt=? AND id LIKE 'import:%'", (key,))
                db.execute("UPDATE move_control SET binding=? WHERE receipt=?", (data, key))
            db.execute(
                "INSERT INTO execution_events VALUES (?,?,?,?,?)",
                (key, len(events), event, datetime.now(UTC).isoformat(), data),
            )
            if event in _TERMINAL:
                # 终局与释放必须同时提交，动作链损坏时事务回滚并保留占用。
                self._restore(db, key)
            if event in ACCEPTED:
                db.execute("DELETE FROM targets WHERE receipt=?", (key,))
                db.execute("DELETE FROM operations WHERE receipt=?", (key,))

    def _restore(self, db: sqlite3.Connection, key: str) -> dict[str, Any]:
        # 同一个读事务内核对审批占用、完整动作链、工程身份和终局，不能拼接两次快照。
        claim = db.execute(
            """SELECT r.digest, r.operations, r.nonce_hash, a.approval_id, r.scope,
                        c.copy_project, c.binding FROM requests r
                        JOIN approval_refs a ON a.receipt=r.receipt
                        JOIN move_control c ON c.receipt=r.receipt
                        JOIN move_runs w ON w.receipt=r.receipt WHERE r.receipt=?""",
            (key,),
        ).fetchall()
        if len(claim) != 1:
            raise ValueError("缺少审批占用或执行登记")
        approved, operations, nonce, ticket, scope, uid, binding = claim[0]
        if (
            key != approved
            or not re.fullmatch("[a-f0-9]{64}", nonce)
            or not re.fullmatch("(?:lab-write:|human-local:|model-layout:)?[a-f0-9]{32}", ticket)
        ):
            raise ValueError("审批记录或计划摘要无效")
        rows = db.execute(
            "SELECT seq,event,payload,at_utc FROM execution_events WHERE receipt=? ORDER BY seq",
            (key,),
        ).fetchall()
        history: dict[str, Any] = {}
        state = UNKNOWN
        if rows:
            if rows[0][1] != "reserved":
                raise ValueError("缺少冻结清单")
            doc = _parse(rows[0][2])
            if (
                digest(doc) != key
                or (doc["domain"] == MODEL_DOMAIN) != ticket.startswith("model-layout:")
                or (doc["domain"] == CBB_DOMAIN) != ticket.startswith("lab-write:")
                or (doc["domain"] == human_signer.DOMAIN) != ticket.startswith("human-local:")
            ):
                raise ValueError("审批清单、签发域与请求不符")
            steps = _sequence(doc)
            if json.loads(operations) != [key + "/" + op for op in doc["operations"]]:
                raise ValueError("审批操作范围已变")
            index = -1
            times: dict[str, datetime] = {}
            last: datetime | None = None
            for pos, (seq, event, raw, at) in enumerate(rows):
                moment = datetime.fromisoformat(at)
                if moment.utcoffset() != UTC.utcoffset(None) or (
                    last is not None and moment < last
                ):
                    raise ValueError("执行事件时间异常")
                last = times[event] = moment
                if type(seq) is not int or seq != pos or event in history:
                    raise ValueError("动作序号不连续或重复")
                data = _parse(raw)
                if event == NO_WRITE:
                    if pos != len(rows) - 1 or data != _unwritten(history):
                        raise ValueError("写前对账不一致")
                elif event == UNKNOWN and pos == len(rows) - 2 and rows[-1][1] == NO_WRITE:
                    state = UNKNOWN
                elif event in (*_TERMINAL, UNKNOWN):
                    if pos != len(rows) - 1 or (event != UNKNOWN and pos != len(steps)):
                        raise ValueError("终局前核验步骤不完整")
                    state = event
                elif pos >= len(steps) or event != steps[pos]:
                    raise ValueError("执行步骤缺失或乱序")
                if event.startswith("intent:"):
                    if event[7:] in doc["operations"]:
                        index += 1
                    if type(data.get("index")) is not int or data["index"] != index:
                        raise ValueError("意图与审批操作序号不符")
                history[event] = data
            if (
                "writeback" in doc["baseline"]
                and "registered" in history
                and not first_writeback(doc)
            ):
                previous = doc["baseline"]["writeback"]
                project_id = target(history["registered"]["project_uuid"])
                if (
                    uid is not None
                    or project_id != previous["project_uuid"]
                    or _registration(db, project_id, before=key) != previous["receipt_id"]
                ):
                    raise ValueError("工作工程回执链不一致")
                uid = project_id
            _bound(doc, history, uid, binding)
            if "before" in history:
                _proof(
                    history["before"],
                    doc["after" if doc["kind"] == "cbb" else "before"],
                    history["bound"],
                    standalone=doc.get("standalone", False),
                )
            if state != UNKNOWN:
                _terminal(key, ticket, state, history, scope, times)
            elif local_batch_target(doc):
                # 绑定前也能从已批准的本地文件名复核接收工程名。
                name = Path(doc["baseline"]["local_project_path"]).stem
                _check_scope(doc, scope, {"name:" + name.strip().casefold()})
        elif uid is not None or binding is not None:
            raise ValueError("缺少已绑定工程的事件链")
        return {
            "receipt_id": key,
            "state": state,
            "frozen": state not in ACCEPTED,
            "history": history,
        }

    def reconcile_before_write(self, key: str) -> dict[str, Any]:
        """保留失败回执和已消费审批。只释放完全未写入且同基线的工作工程。"""
        from eda_agent.eda_adapter.batch_local import project_fingerprint

        with self._transaction() as db:
            self._identity(db)
            history = self._restore(db, key)["history"]
            proof = _unwritten(history)
            uid = proof["project"]
            prior = self._restore(db, proof["prior"])
            base = history["reserved"]["baseline"]
            index = Path(base["local_project_path"])
            if (
                prior["frozen"]
                or _registration(db, uid) != key
                or prior["history"]["bound"]["project_uuid"] != uid
                or prior["history"][prior["state"]]["receipt"]["reopened_archive_sha256"]
                != proof["archive"]
                or sha256(Path(base["host_archive_path"]).read_bytes()).hexdigest()
                != proof["archive"]
                or project_fingerprint(index, designated=bool(base["writeback"].get("designated")))
                != proof["disk"]
            ):
                raise ValueError("目标、归档或工作工程已变化，保留冻结")
            db.execute(
                "INSERT INTO execution_events VALUES (?,?,?,?,?)",
                (key, len(history), NO_WRITE, datetime.now(UTC).isoformat(), _canonical(proof)),
            )
            self._restore(db, key)
            if _registration(db, uid) != proof["prior"]:
                raise ValueError("未恢复到原登记工作工程")
            db.execute("DELETE FROM targets WHERE receipt=?", (key,))
            db.execute("DELETE FROM operations WHERE receipt=?", (key,))
            return proof

    def require_layout_source(self, archive_sha256: str) -> None:
        """普通布局不得通过改名或删除续接参数使用已登记的同步、冻结归档。"""
        with self._reader() as db:
            self._identity(db)
            rows = db.execute(
                """SELECT receipt,event,payload FROM execution_events
                   WHERE event IN ('before',?, 'REJECTED') AND instr(payload,?) > 0""",
                (SYNC_DONE, archive_sha256.encode("ascii")),
            )
            for key, event, raw in rows:
                data = _parse(raw)
                if event == "before":
                    if data.get("archive_sha256") != archive_sha256:
                        continue
                    # 批量副本写前读数可能与原始只读来源字节相同，不能连带封禁原件。
                    reserved = db.execute(
                        "SELECT payload FROM execution_events WHERE receipt=? AND event='reserved'",
                        (key,),
                    ).fetchone()
                    if reserved and _parse(reserved[0])["kind"] != "cbb":
                        continue
                elif data["receipt"].get("reopened_archive_sha256") != archive_sha256:
                    continue
                raise ValueError("同步或冻结快照不可直接写回，续接必须提供合格检查点")

    def latest_workspace(self, uid: str) -> dict[str, Any]:
        with self._reader() as db:
            self._identity(db)
            return self._restore(db, _registration(db, uid))

    def require_latest(self, key: str, uid: str) -> str | None:
        """同一登记工程只接受最后一次验收，禁止从旧基线覆盖后续调整。"""
        with self._reader() as db:
            self._identity(db)
            if _registration(db, uid) != key:
                raise ValueError("工作工程回执已过期或登记缺失")
            last = db.execute(
                "SELECT receipt FROM execution_events WHERE event='registered' AND payload=? "
                "ORDER BY rowid DESC LIMIT 1",
                (_canonical({"project_uuid": target(uid)}),),
            ).fetchone()[0]
            return str(last) if last != key else None

    @staticmethod
    def _fresh(db: sqlite3.Connection, doc: dict[str, Any], own: str = "") -> None:
        base = doc["baseline"]
        uid = target(base["writeback"]["project_uuid"])
        if (
            db.execute("SELECT 1 FROM move_control WHERE copy_project=?", (uid,)).fetchone()
            or db.execute("SELECT 1 FROM targets WHERE id=?", (uid,)).fetchone()
        ):
            raise ValueError("工程已有登记或冻结，禁止冒用首次写回")
        rows = db.execute(
            "SELECT payload FROM execution_events WHERE event='reserved' AND receipt<>?", (own,)
        )
        for (raw,) in rows:
            old = _parse(raw)["baseline"]
            if (
                str(old.get("local_project_path", "")).casefold()
                == base["local_project_path"].casefold()
                or old.get("writeback", {}).get("disk", {}).get("folder")
                == base["writeback"]["disk"]["folder"]
                or old.get("pcb_doc_uuid") == base["pcb_doc_uuid"]
                and old.get("writeback")
                and old.get("board_uuid") == base["board_uuid"]
            ):
                raise ValueError("工作工程或同一设计已有登记，禁止冒用首次写回")

    def check_pending(self, doc: dict[str, Any]) -> None:
        """签前只读提示既有占用。执行时仍在事务内重新验签和原子占用。"""
        with self._reader() as db:
            self._identity(db)
            if db.execute("SELECT 1 FROM requests WHERE receipt=?", (digest(doc),)).fetchone():
                raise ValueError("清单已消费，禁止重放")
            if first_writeback(doc):
                self._fresh(db, doc)
            keys = [
                "name:" + doc["receiver_friendly_name"].strip().casefold(),
                local_batch_target(doc) or "import:" + project(doc["baseline"]["account_uuid"]),
            ]
            if db.execute("SELECT 1 FROM targets WHERE id IN (?,?)", keys).fetchone():
                raise ValueError("目标已占用或冻结")

    def inspect(self, key: str) -> dict[str, Any]:
        """只读恢复。残缺台账不暴露可用于打开工程的绑定，也不恢复成功。"""
        with self._reader() as db:
            self._identity(db)
            if not db.execute("SELECT 1 FROM requests WHERE receipt=?", (key,)).fetchone():
                raise KeyError("未找到该回执")
            try:
                return self._restore(db, key)
            except (
                ValueError,
                KeyError,
                IndexError,
                TypeError,
                AttributeError,
                RecursionError,
            ) as exc:
                return {
                    "receipt_id": key,
                    "state": UNKNOWN,
                    "frozen": True,
                    "history": {},
                    "issue": "执行证据不完整或不一致，禁止接管：" + type(exc).__name__,
                }
