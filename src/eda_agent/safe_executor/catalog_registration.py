"""为已核验的独立模块库管理半离线工程目录，不移动工程或重新导入。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from eda_agent.eda_adapter import project_paths
from eda_agent.eda_adapter.batch_local import project_fingerprint
from eda_agent.eda_adapter.online_project import ids

from . import human_signer, lab_approval
from . import stage1_ledger as ledger
from .journal import Reservation, VerifiedApproval
from .recovery import _writer
from .stage1_authority import _canonical
from .stage1_execution import archive_file, register_catalog_path
from .standalone import _directory, _project_origin, load_package

KIND = "catalog_registration"
Row = dict[str, Any]


def _source(root: Path, module_id: str, revision: int) -> tuple[Row, Row]:
    card = load_package(root, module_id, revision)
    path = _directory(root, module_id) / f"origin-{revision}.json"
    if path.resolve(strict=True) != path or path.stat().st_size > 16384:
        raise ValueError("模块来源索引无效")
    origin = json.loads(path.read_bytes())
    if origin != _project_origin(card, origin["receipt_id"], origin["instance_id"]):
        raise ValueError("关联位置和已核验的独立母版不匹配")
    journal = ledger.ExecutionJournal(readonly=True)
    initial = journal.inspect(origin["receipt_id"])["history"]
    bound = initial["bound"]
    current = journal.latest_workspace(bound["project_uuid"])
    if (
        current["state"] not in ledger.VERIFIED
        or bound["local_mode"] != "HALF_OFFLINE"
        or initial["reserved"]["baseline"]["preexisting_components"]
        or current["history"]["bound"]["local_project_path"] != bound["local_project_path"]
    ):
        raise ValueError("目录登记仅接受已验收的半离线独立陈列工程")
    return bound, dict(
        module_id=module_id,
        revision=revision,
        library_root=str(root),
        master_sha256=card["master_cbb_sha256"],
        receipt_id=current["receipt_id"],
    )


def _status(env: Row, cfg: Row, index: Path) -> str:
    slot = index.parent.parent
    entries = env["entries"]
    if entries:
        if (
            len(entries) != 1
            or not entries[0]["valid"]
            or entries[0]["name"] != index.stem
            or entries[0]["id"] not in ids(index)
            or Path(entries[0]["root"]) != slot
        ):
            raise ValueError("客户端已有同名或不同位置的工程，不重复登记")
    configured = cfg["before_sha256"] == cfg["after_sha256"]
    if configured:
        return "VISIBLE" if entries and env["roots"] == cfg["roots"] else "WAITING_FOR_REFRESH"
    if entries or env["roots"] != cfg["roots"]:
        raise ValueError("客户端与磁盘目录不一致，禁止覆盖")
    return "UNREGISTERED"


def plan(root: Path, module_id: str, revision: int) -> tuple[str, Row]:
    root = root.resolve(strict=True)
    bound, source = _source(root, module_id, revision)
    index = Path(bound["local_project_path"])
    lab_approval.local_parent(index, copy=False, occupied=True)
    disk = project_fingerprint(index)
    env = project_paths.observe(ledger.ROOT, index)
    if env["account"] != bound["account_uuid"] or bound["project_uuid"] not in ids(index):
        raise ValueError("当前客户端身份或库工程身份不一致")
    slot = index.parent.parent
    configuration = project_paths.configuration(env, slot)
    status = _status(env, configuration, index)
    base = dict(
        account_uuid=env["account"],
        local_project_path=str(index),
        project_uuid=bound["project_uuid"],
        parent_sha256=ledger.digest(disk["slot"]),
        add_root=str(slot),
        disk=disk,
        source=source,
        configuration=configuration,
        ledger=ledger.digest(str(ledger.DB).casefold()),
    )
    digest = ledger.digest(base)
    return status, dict(
        domain=human_signer.DOMAIN,
        approval_channel=human_signer.CHANNEL,
        kind=KIND,
        plan_id="register-" + digest,
        plan_hash=digest,
        operations=[project_paths.OP],
        authority=human_signer.authority(),
        mode="HALF_OFFLINE",
        version=env["version"],
        receiver_friendly_name=index.stem,
        baseline=base,
    )


def check(doc: Row) -> None:
    source = doc["baseline"]["source"]
    status, rebuilt = plan(Path(source["library_root"]), source["module_id"], source["revision"])
    if status != "UNREGISTERED" or ledger.digest(rebuilt) != ledger.digest(doc):
        raise ValueError("目录已登记或工程、客户端、批准范围发生变化")


def _execute(doc: Row, envelope: bytes, directory: Path) -> Row:
    decision = human_signer.verify_human_approval(envelope, doc)
    check(doc)
    base = doc["baseline"]
    index = Path(base["local_project_path"])
    key = ledger.digest(doc)
    book = ledger.ExecutionJournal()
    targets = frozenset(
        {
            "settings:" + base["configuration"]["config"].casefold(),
            "local:" + base["add_root"].casefold(),
            base["project_uuid"],
        }
    )
    request = Reservation(key, key, targets, (key + "/" + project_paths.OP,))

    def approve() -> VerifiedApproval:
        if human_signer.verify_human_approval(envelope, doc) != decision:
            raise ValueError("工程目录签批漂移")
        return VerifiedApproval(decision.approval_id, decision.nonce, track_moves=True)

    claim = book.claim(request, check_approval=approve)
    if not claim.fresh or not claim.writer:
        raise ValueError("登记审批已消费")
    archive_file(
        directory / "intent.json", _canonical(dict(manifest=key, operation=project_paths.OP))
    )
    try:
        journal_state = book.latest_workspace(base["project_uuid"])
        if (
            journal_state["receipt_id"] != base["source"]["receipt_id"]
            or project_fingerprint(index) != base["disk"]
        ):
            raise ValueError("陈列工程已变化")
        register_catalog_path(doc, envelope)
        env = project_paths.observe(ledger.ROOT, index)
        cfg = project_paths.configuration(env, index.parent.parent)
        if (
            env["account"] != base["account_uuid"]
            or cfg["before_sha256"] != base["configuration"]["after_sha256"]
            or project_fingerprint(index) != base["disk"]
        ):
            raise ValueError("客户端或陈列工程重读不一致")
        result = dict(
            status=_status(env, cfg, index),
            receipt=key,
            roots=cfg["roots"],
            client_roots=env["roots"],
            matches=env["entries"],
            project_unchanged=True,
        )
        archive_file(directory / "receipt.json", _canonical(result))
    except BaseException as exc:
        archive_file(
            directory / "unknown.json", _canonical(dict(receipt=key, reason=type(exc).__name__))
        )
        raise
    with book._transaction() as db:
        book._identity(db)
        _writer(db, claim)
        db.execute("DELETE FROM targets WHERE receipt=?", (key,))
        db.execute("DELETE FROM operations WHERE receipt=?", (key,))
    return result


def register(root: Path, module_id: str, revision: int) -> Row:
    """同一次调用中先核对，已经登记则不再弹窗或写入。"""
    from .batch_local_executor import _folder

    status, doc = plan(root, module_id, revision)
    if status != "UNREGISTERED":
        return dict(status=status, path=doc["baseline"]["local_project_path"], changed=False)
    directory = _folder()
    manifest, approval = directory / "manifest.json", directory / "approval.json"
    archive_file(manifest, _canonical(doc))
    human_signer.sign_manifest_dialog(manifest, approval)
    result = _execute(doc, human_signer.read_approval_file(approval), directory)
    return dict(result, evidence=str(directory), changed=True)
