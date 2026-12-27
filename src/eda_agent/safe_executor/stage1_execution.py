"""三条旧交付路径共用的审批清单、写前门禁和只读恢复。"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

from eda_agent.eda_adapter.write_permit import WritePermit, _window

from . import human_signer, lab_approval
from . import stage1_ledger as ledger
from .approval import Decision
from .cbb_library_binding import bind_libraries, project_libraries
from .cbb_scope import HOST, cbb_baseline, cbb_expected, project_cbb_expected, verify_lab_sources
from .journal import Claim, Reservation, VerifiedApproval
from .stage1_authority import DOMAIN, _canonical, _parse, verify_approval
from .stage1_ledger import DONE, UNKNOWN, VERIFIED, ExecutionJournal, digest, project, target
from .stage1_readback import validate_expected, verify_endpoints

_STEPS = ledger.OPERATIONS


def _sha(value: object) -> None:
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("基线摘要无效")


def evidence_folder(folder: Path) -> Path:
    """拒绝外部路径、旧证据目录及链接。保留每次失败证据。"""
    dest = folder.absolute()
    if (
        dest.resolve() != dest
        or not dest.is_relative_to(ledger.ROOT)
        or dest == ledger.ROOT
        or dest.is_relative_to(ledger.DB.parent)
        or (dest.exists() and (not dest.is_dir() or any(dest.iterdir())))
    ):
        raise ValueError("需本工作树内独立空证据目录")
    return dest


def archive_file(path: Path, payload: bytes) -> None:
    if path.resolve() != path:
        raise ValueError("拒绝归档路径重定向")
    with path.open("xb") as stream:
        stream.write(payload)


def batch_baseline(snapshot: Any) -> dict[str, Any]:
    if not snapshot.archive_bytes or not snapshot.poses or not snapshot.pcb_netlist:
        raise ValueError("批量移动缺少临写归档、位姿或网表")
    return {
        "archive_sha256": sha256(snapshot.archive_bytes).hexdigest(),
        "pcb_netlist_sha256": digest(snapshot.pcb_netlist),
        "poses_sha256": digest(
            sorted((asdict(p) for p in snapshot.poses), key=lambda p: p["unique_id"])
        ),
        "silk_sha256": digest(
            sorted((asdict(p) for p in snapshot.silk_poses), key=lambda p: p["attr_id"])
        ),
        "account_uuid": snapshot.account_uuid,
    }


def _positions(snapshot: Any, plan: Any = None) -> str:
    """批准的全板移动投影只替换目标位姿。只读对账不假设断线时移动未生效。"""
    poses = {r.unique_id: r for r in snapshot.poses}
    silks = {r.attr_id: r for r in snapshot.silk_poses}
    if len(poses) != len(snapshot.poses) or len(silks) != len(snapshot.silk_poses):
        raise ValueError("批量位姿身份重复")
    if plan:
        for index, operations, key in (
            (poses, plan.moves, "unique_id"),
            (silks, plan.silkscreen_moves, "attr_id"),
        ):
            for op in operations:
                uid = getattr(op, key)
                if uid not in index:
                    raise ValueError("目标不存在")
                index[uid] = replace(
                    index[uid],
                    x_mil=op.target_x_mil,
                    y_mil=op.target_y_mil,
                    angle_deg=op.target_angle_deg,
                    layer=getattr(op, "target_layer_id", index[uid].layer),
                )

    def normalize(row: Any) -> dict[str, Any]:
        return {
            **asdict(row),
            "x_mil": float(row.x_mil),
            "y_mil": float(row.y_mil),
            "angle_deg": float(row.angle_deg) % 360,
        }

    return digest([{k: normalize(v) for k, v in index.items()} for index in (poses, silks)])


def _validate_design(kind: str, plan: Any, before: Any, after: Any) -> None:
    validate_expected(after)
    if kind == "cbb":
        if before is not None or not plan.instances:
            raise ValueError("接收工程必须全新创建")
        pairs = [
            (
                i.instance_id,
                m.get("historical_unique_id") or m.get("source_unique_id"),
                m["expected_pin_nets"],
            )
            for i in plan.instances
            for m in i.members
        ]
        if plan.standalone:
            if digest(after) != digest(cbb_expected(plan)):
                raise ValueError("独立端点与母版计划或宿主基线不符")
            pairs.extend((HOST, c.unique_id, c.pin_nets) for c in plan.preexisting_components)
        if (
            len({i.instance_id for i in plan.instances}) != len(plan.instances)
            or any(not i.members or not i.instance_id.strip() for i in plan.instances)
            or len(pairs) != len(after["components"])
            or {(i, u): pins for i, u, pins in pairs}
            != {(c["instance"], c["source_uid"]): c["pins"] for c in after["components"]}
        ):
            raise ValueError("独立预期与实例、源身份或网络不符")
        shared: dict[str, set[str]] = defaultdict(set)
        for instance, _, pins in pairs:
            if plan.standalone and instance == HOST:
                continue
            for net in pins.values():
                if net and not re.fullmatch(r"\$[0-9]+N[0-9]+", net):
                    shared[net].add(instance)
        if any(
            len(ids) > 1
            and any(net not in i.shared_power_nets for i in plan.instances if i.instance_id in ids)
            for net, ids in shared.items()
        ):
            raise ValueError("跨实例共享网络未获得各方明确授权")
        return
    validate_expected(before)
    if kind == "batch":
        if not plan.moves and not plan.silkscreen_moves:
            raise ValueError("空移动计划")
        if digest(before) != digest(after):
            raise ValueError("批量移动不得更改设计")
        return
    # ECO 改值不得顺便授权其他保留脚、属性或库引用的变化。
    rows = {r["designator"]: deepcopy(r) for r in before["components"]}
    if not (plan.remove_targets or plan.update_targets):
        raise ValueError("空 ECO 计划")
    if {r["designator"]: r["unique_id"] for r in plan.baseline_components} != {
        k: v["source_uid"] for k, v in rows.items()
    } or len(plan.baseline_components) != len(rows):
        raise ValueError("ECO 源身份与独立预期不符")
    targets = (*plan.remove_targets, *plan.update_targets)
    if (
        before["allow_remap"] != after["allow_remap"]
        or any(c.get("pin_nets") != rows[c["designator"]]["pins"] for c in plan.baseline_components)
        or len({t.designator for t in targets}) != len(targets)
    ):
        raise ValueError("ECO 预期端点、映射或目标有冲突")
    for item in targets:
        row = rows.get(item.designator)
        if not row or row["source_uid"] != item.unique_id or row["page"] != item.page_name:
            raise ValueError("ECO 目标身份或图页有误")
    for removal in plan.remove_targets:
        if removal.with_wires or removal.designator in plan.protected_designators:
            raise ValueError("禁止连线连带删除或删除保护对象")
        del rows[removal.designator]
    for update in plan.update_targets:
        props = rows[update.designator]["properties"]
        if (
            not update.property_updates
            or update.property_updates.keys() != update.expected_before_values.keys()
        ):
            raise ValueError("改值缺少逐项旧值")
        if any(props.get(k) != v for k, v in update.expected_before_values.items()):
            raise ValueError("改值与审批旧值不一致")
        props.update(update.property_updates)
    if rows != {r["designator"]: r for r in after["components"]}:
        raise ValueError("ECO 重开预期含计划外变化")


def _parameters_digest(plan: Any) -> str:
    # 无接入网络时沿用原参数编码，既有空板审批摘要不变。
    values = asdict(plan)
    if values.get("sync_only") is False:
        del values["sync_only"]
    if values.get("host_connections") == {}:
        del values["host_connections"]
    if values.get("reuse_review") == {}:
        del values["reuse_review"]
    return digest(values)


def manifest(
    kind: str,
    plan: Any,
    *,
    baseline: dict[str, Any],
    before: dict[str, Any] | None,
    after: dict[str, Any],
    copy_ref: Any = None,
) -> dict[str, Any]:
    """供人工终端审查。原计划哈希不变，批准摘要额外绑定完整参数、证据与执行域。"""
    if kind not in _STEPS or not isinstance(baseline, dict):
        raise ValueError("未知执行类型或基线不完整")
    if (kind != "batch" and copy_ref is not None) or (
        kind != "cbb" and not isinstance(before, dict)
    ):
        raise ValueError("执行路径与副本或基线不匹配")
    _validate_design(kind, plan, before, after)
    sync = kind == "cbb" and plan.sync_only
    if sync and (sync is not True or not plan.standalone):
        raise ValueError("仅同步阶段不允许夹带布局或丝印操作")
    account = baseline.get("account_uuid", "")
    project(account)
    if kind == "batch":
        _sha(plan.source_graph_digest)
        if copy_ref is None or copy_ref.source_project_uuid != plan.source_project_uuid:
            raise ValueError("批量副本来源不符")
        target(copy_ref.project_uuid, plan.source_project_uuid)
        _binding(copy_ref, account)
        if account != copy_ref.account_uuid:
            raise ValueError("副本账号不符")
        for key in ("archive_sha256", "pcb_netlist_sha256", "poses_sha256", "silk_sha256"):
            _sha(baseline.get(key))
    elif kind == "eco":
        if not plan.copy_friendly_name.strip():
            raise ValueError("缺失副本名称")
        project(plan.source_project_uuid)
        _sha(plan.source_archive_sha256)
        if baseline.get("source_archive_sha256") != plan.source_archive_sha256:
            raise ValueError("源归档摘要不符")
    elif kind == "cbb":
        if not plan.receiver_friendly_name.strip():
            raise ValueError("缺失接收工程名")
        archives = {i.archive_path: i.archive_sha256 for i in plan.instances}
        for name, value in archives.items():
            _sha(value)
            path = Path(name)
            if path.resolve() != path or not path.is_relative_to(ledger.ROOT):
                raise ValueError("归档不在本阶段工作区或路径不规范")
        if baseline.get("archives") != archives:
            raise ValueError("模块归档基线不符")
        if plan.standalone:
            if type(plan.standalone) is not bool or type(plan.arrange_silkscreen) is not bool:
                raise ValueError("实例化范围必须显式声明")
            if digest(baseline) != digest(cbb_baseline(plan, environment=baseline)):
                raise ValueError("接收工程基线与现场环境或目标不符")
        elif (
            plan.local_path
            or plan.local_mode
            or plan.preexisting_components
            or plan.host_archive_path
            or plan.host_archive_sha256
            or plan.arrange_silkscreen
            or baseline.keys() != {"archives", "account_uuid"}
        ):
            raise ValueError("旧接收计划不得扩展本地、副本或丝印范围")
    return deepcopy(
        {
            "domain": DOMAIN,
            **(
                dict(
                    standalone=True,
                    arrange_silkscreen=plan.arrange_silkscreen and not sync,
                    library_sources={i.instance_id: i.archive_path for i in plan.instances},
                )
                if kind == "cbb" and plan.standalone
                else {}
            ),
            "kind": kind,
            "plan_id": plan.plan_id,
            "plan_hash": plan.digest(),
            "parameters_sha256": _parameters_digest(plan),
            "ledger": digest(str(ledger.DB).casefold()),
            "instance_count": len(plan.instances) if kind == "cbb" else 0,
            "operations": list(_STEPS[kind][:2] if sync else _STEPS[kind]),
            **(
                dict(
                    stage="sync",
                    sync_plan=asdict(plan),
                    source_plan_digest=replace(plan, sync_only=False).digest(),
                )
                if sync
                else {}
            ),
            "copy": asdict(copy_ref) if copy_ref else None,
            "baseline": baseline,
            "before": before,
            "after": after,
        }
    )


def cbb_lab_manifest(plan: Any, *, baseline: dict[str, Any]) -> dict[str, Any]:
    """仅限重新生成的独立空白本地接收计划。副本和云端仍需独立人工审批。"""
    if (
        not plan.standalone
        or not plan.local_path
        or plan.preexisting_components
        or plan.host_archive_path
        or plan.host_archive_sha256
        or plan.local_mode not in ("HALF_OFFLINE", "OFFLINE")
    ):
        raise ValueError("实验只允许本地独立空白接收工程")
    for item in plan.instances:
        _sha(item.master_cbb_sha256)
    verify_lab_sources(plan, signing=True)
    result = manifest("cbb", plan, baseline=baseline, before=None, after=cbb_expected(plan))
    result.update(domain=lab_approval.CBB_DOMAIN, authority=lab_approval.cbb_authority())
    return result


def prepare_cbb_lab_approval(plan: Any) -> dict[str, Any]:
    """受控只读预检。输出待独立签发的清单，不签名、不创建实验目标。"""
    from eda_agent.eda_adapter.cbb_live import LiveCbbBackend
    from eda_agent.eda_adapter.client import detect

    lab_approval.cbb_authority()
    lab_approval.local_parent(Path(plan.local_path), copy=False)
    if not plan.standalone or plan.preexisting_components or plan.host_archive_path:
        raise ValueError("仅限本地空白接收计划")
    verify_lab_sources(plan, signing=True)
    environment = LiveCbbBackend(detect(), ledger.ROOT).local_environment()
    return cbb_lab_manifest(plan, baseline=cbb_baseline(plan, environment=environment))


def cbb_lab_request(manifest: dict[str, Any]) -> dict[str, Any]:
    """仅生成可供总控核对的待签字段，不能凭此执行。"""
    return lab_approval.lab_request(**lab_approval.cbb_arguments(manifest))


def _human_sources(plan: Any) -> None:
    if plan.standalone is not True or not plan.instances:
        raise ValueError("真人终端仅接受独立母版实例化计划")
    for item in plan.instances:
        _sha(item.master_cbb_sha256)
    verify_lab_sources(plan, signing=True)
    if plan.local_path:
        lab_approval.local_parent(Path(plan.local_path), copy=bool(plan.preexisting_components))


def _human_environment(plan: Any, backend: Any) -> dict[str, Any]:
    if plan.local_path:
        if plan.preexisting_components:
            return dict(backend.local_environment(copy=True))
        return dict(backend.local_environment())
    return dict(backend.online_environment(friendly_name=plan.receiver_friendly_name))


def _human_manifest(plan: Any, environment: dict[str, Any]) -> dict[str, Any]:
    mode, version = environment.get("mode"), environment.get("version")
    if (
        mode != (plan.local_mode or "ONLINE")
        or not isinstance(version, str)
        or not version.strip()
        or not environment.get("account_uuid")
    ):
        raise ValueError("真人审批缺少匹配的客户端模式、版本或账号")
    result = manifest(
        "cbb",
        plan,
        baseline=cbb_baseline(plan, environment=environment),
        before=None,
        after=cbb_expected(plan),
    )
    result.update(
        domain=human_signer.DOMAIN,
        approval_channel=human_signer.CHANNEL,
        authority=human_signer.authority(),
        receiver_friendly_name=plan.receiver_friendly_name,
        mode=mode,
        version=version,
        instances=[
            dict(
                instance_id=i.instance_id,
                group_rotation_deg=i.group_rotation_deg,
                pcb_anchor=[i.pcb_anchor_x_mil, i.pcb_anchor_y_mil],
                port_net_map={k: v for k, v in i.net_renames.items() if v not in i.private_nets},
            )
            for i in plan.instances
        ],
    )
    return result


def prepare_cbb_human_approval(plan: Any, account_uuid: str | None = None) -> dict[str, Any]:
    """真人签发前只读采集，在线个人空间须与工程师指定的账号一致。"""
    from eda_agent.eda_adapter.cbb_live import LiveCbbBackend
    from eda_agent.eda_adapter.client import detect

    human_signer.authority()
    _human_sources(plan)
    if plan.local_path and account_uuid is not None:
        raise ValueError("本地接收的账号只能由执行器实读")
    if not plan.local_path and not account_uuid:
        raise ValueError("在线人工审批清单缺少待核对的目标账号 account_uuid")
    environment = _human_environment(plan, LiveCbbBackend(detect(), ledger.ROOT))
    if account_uuid is not None and environment.get("account_uuid") != account_uuid:
        raise ValueError("在线个人空间与指定账号不符")
    return _human_manifest(plan, environment)


def _request(kind: str, plan: Any, approval: object, copy_ref: Any) -> tuple[dict[str, Any], bytes]:
    if type(approval) is not bytes or len(approval) > human_signer.MAX_APPROVAL_BYTES:
        raise ValueError("禁止 AI 代批或自报身份，必须提交独立签署的审批文件")
    bundle = _parse(approval)
    m = bundle.get("manifest")
    if set(bundle) == {"manifest", "model_approval"}:
        from .batch_local_executor import layout_manifest

        if kind != "batch" or copy_ref is not None or not isinstance(m, dict):
            raise ValueError("模型授权用途不符")
        expected = layout_manifest(plan, m["baseline"], model=True)
        if digest(m) != digest(expected):
            raise ValueError("模型授权与本地布局重算不一致")
        return expected, _canonical(bundle["model_approval"])
    if bundle.get("domain") == human_signer.DOMAIN:
        if kind not in ("cbb", "batch") or copy_ref is not None or not isinstance(m, dict):
            raise ValueError("真人终端审批用途不符")
        baseline = m.get("baseline")
        if not isinstance(baseline, dict):
            raise ValueError("真人终端审批缺少基线")
        if kind == "batch":
            from .batch_local_executor import layout_manifest

            expected = layout_manifest(plan, baseline)
        else:
            _human_sources(plan)
            environment = dict(baseline, mode=m.get("mode"), version=m.get("version"))
            expected = _human_manifest(plan, environment)
        if digest(expected) != digest(m):
            raise ValueError("真人终端审批与当前计划、目标或基线不匹配")
        return expected, approval
    if set(bundle) == {"manifest", "lab_approval"}:
        if kind != "cbb" or copy_ref is not None or not isinstance(m, dict):
            raise ValueError("实验审批用途不符")
        lab = cbb_lab_manifest(plan, baseline=m["baseline"])
        if digest(m) != digest(lab):
            raise ValueError("实验审批清单不匹配")
        return lab, _canonical(bundle["lab_approval"])
    if (
        set(bundle) != {"manifest", "approval"}
        or not isinstance(m, dict)
        or not {"baseline", "before", "after"} <= m.keys()
    ):
        raise ValueError("审批包结构无效")
    if kind == "cbb" and plan.standalone:
        verify_lab_sources(plan, signing=True)
    expected = manifest(
        kind, plan, baseline=m["baseline"], before=m["before"], after=m["after"], copy_ref=copy_ref
    )
    if digest(expected) != digest(m):
        raise ValueError("审批清单不匹配")
    return expected, _canonical(bundle["approval"])


def _scope(ref: Any) -> dict[str, str]:
    result = {
        k: getattr(ref, k) for k in ("project_uuid", "board_uuid", "schematic_uuid", "pcb_doc_uuid")
    }
    if len(
        {
            project(v, local=k == "project_uuid" and bool(getattr(ref, "local_project_path", "")))
            for k, v in result.items()
        }
    ) != len(result):
        raise ValueError("主板文档身份冲突")
    return result


def _binding(ref: Any, account: str) -> None:
    scope = _scope(ref)
    pages = getattr(ref, "page_uuids", None) or getattr(ref, "page_uuid_by_name", {}).values()
    ids = list(pages) or [getattr(ref, "page_uuid", "")]
    key = project(scope.pop("project_uuid"), local=bool(getattr(ref, "local_project_path", "")))
    all_ids = [*scope.values(), *ids]
    if ref.account_uuid != account or len({key, *map(project, all_ids)}) != len(all_ids) + 1:
        raise ValueError("账号、板或图页身份不明")


def _cbb_proof(
    doc: dict[str, Any],
    snapshot: Any,
    scope: dict[str, str],
    mapping: list[dict[str, Any]],
    host_tickets: dict[str, int] | None = None,
    *,
    syncing: bool = False,
) -> dict[str, Any]:
    checks = doc["baseline"].get("reuse_review", {}).get("instances", {})
    for row in mapping:
        target = checks.get(row["instance"], {}).get("target_designator")
        if target is not None and row["designator"] != target:
            raise ValueError("单件实际位号偏离审批目标")
    projected, moved = project_cbb_expected(doc["after"], mapping)
    aliases, defaults = bind_libraries(doc, snapshot, projected["components"], mapping)
    project_libraries(projected, aliases)
    proof = verify_endpoints(
        projected,
        snapshot,
        scope,
        cbb_uids=moved,
        cbb_defaults=defaults,
        arrange_silkscreen=doc["arrange_silkscreen"],
    )
    if doc["baseline"].get("preexisting_components"):
        from .host_preservation import verify_host_preservation

        base = doc["baseline"]
        kept = verify_host_preservation(
            Path(base["host_archive_path"]).read_bytes(),
            snapshot.archive_bytes,
            receiver=snapshot.receiver,
            prior_tickets=host_tickets,
            syncing=syncing,
        )
        if (
            kept["baseline_sha256"] != base["host_archive_sha256"]
            or kept["archive_sha256"] != proof["archive_sha256"]
        ):
            raise ValueError("宿主保留证据与冻结归档或实测快照不一致")
        proof["host_preservation"] = kept
    # 旧审批的回放摘要保持原样。仅补件单独列出归档逐脚实读明细。
    if not any("eco" in check for check in checks.values()):
        proof.pop("added_connections", None)
    proof["library_mapping"] = aliases
    proof["library_identity"] = (
        "REMAPPED"
        if any(a != b for group in aliases.values() for a, b in group.items())
        else "VERIFIED_PRESERVED"
    )

    def identities(rows: list[dict[str, Any]]) -> set[tuple[str, str, str, str]]:
        return {(r["instance"], r["source_uid"], r["designator"], r["unique_id"]) for r in rows}

    if identities(proof["uid_mapping"]) != identities(mapping):
        raise ValueError("图板及归档身份与新增器件差集不一致")
    return proof


@dataclass
class Run:
    journal: ExecutionJournal
    claim: Claim
    approved: Decision
    plan: Any
    manifest: dict[str, Any]
    registered: str = ""
    ref: Any = None
    previous: Any = None
    index: int = 0
    ended: bool = False
    cbb_mapping: list[dict[str, Any]] | None = None
    host_tickets: dict[str, int] | None = None

    @property
    def expires_ms(self) -> int:
        return int(self.approved.expires_at.timestamp() * 1000)

    @property
    def evidence(self) -> dict[str, str]:
        result = {
            "approval_id": self.approved.approval_id,
            "approver": self.approved.approver,
            "issued_at_iso": self.approved.approved_at.isoformat(),
            "expires_at_iso": self.approved.expires_at.isoformat(),
            "receipt_id": self.claim.receipt_id,
            "approved_digest": self.approved.approved_digest,
        }
        if self.approved.purpose == human_signer.DOMAIN:
            result.update(
                domain=human_signer.DOMAIN,
                approval_channel=human_signer.CHANNEL,
                key_sha256=self.manifest["authority"]["key_sha256"],
            )
        elif self.approved.purpose in (lab_approval.CBB_DOMAIN, lab_approval.MODEL_DOMAIN):
            result.update(
                domain=self.approved.purpose, executor=self.manifest["authority"]["executor"]
            )
        return result

    def register(self, uid: str) -> None:
        key = target(uid, getattr(self.plan, "source_project_uuid", None))
        if self.registered or (
            self.manifest["kind"] == "batch" and not ledger.local_layout(self.manifest)
        ):
            raise ValueError("重复登记导入")
        local = self.manifest["baseline"].get("local_project_path")
        if local and sha256(str(Path(local).parent).encode()).hexdigest() != uid:
            raise ValueError("登记工程身份与本地路径不符")
        if not local and len(key) == 64:
            raise ValueError("非本地接收工程标识不规范")
        self.journal.record(self.claim, "registered", {"project_uuid": key})
        self.registered = key

    def bind(self, ref: Any) -> None:
        local = ledger.local_layout(self.manifest)
        if self.manifest["kind"] != "batch" or local:
            label = (
                self.plan.copy_friendly_name
                if self.manifest["kind"] == "eco"
                else self.plan.receiver_friendly_name
            )
            if ref.friendly_name != label:
                raise ValueError("导入工程名称与批准目标不符")
        if self.manifest["kind"] == "batch" and not local:
            if digest(asdict(ref)) != digest(self.manifest["copy"]):
                raise ValueError("批量副本身份变更")
        elif self.registered != target(
            ref.project_uuid, getattr(self.plan, "source_project_uuid", None)
        ):
            raise ValueError("缺少明确导入登记或返回了其他工程")
        baseline = self.manifest["baseline"]
        if local and ref.source_project_uuid != baseline["source_project_uuid"]:
            raise ValueError("副本来源不同于已批准的布局快照")
        if (self.manifest["kind"] == "cbb" or local) and (
            getattr(ref, "local_project_path", "") != baseline.get("local_project_path", "")
            or getattr(ref, "local_mode", "") != baseline.get("mode", "")
        ):
            raise ValueError("绑定路径或运行模式不符")
        _binding(ref, baseline["account_uuid"])
        self.ref = deepcopy(ref)
        self.journal.record(self.claim, "bound", asdict(ref))

    def bind_cbb_members(self, matched: list[dict[str, Any]]) -> None:
        if not self.manifest.get("standalone") or self.cbb_mapping is not None:
            raise ValueError("禁止缺少审批范围或重复映射实例")
        self.cbb_mapping = [
            dict(
                instance=r["instance_id"],
                designator=r["live_designator"],
                source_uid=r["historical_unique_id"] or r["source_unique_id"],
                unique_id=r["live_unique_id"],
            )
            for r in matched
        ] + [
            dict(
                instance=HOST,
                designator=c.designator,
                source_uid=c.unique_id,
                unique_id=c.unique_id,
            )
            for c in self.plan.preexisting_components
        ]

    def check(self) -> None:
        if (
            _parameters_digest(self.plan) != self.manifest["parameters_sha256"]
            or digest(self.manifest) != self.approved.approved_digest
        ):
            raise ValueError("审批后参数变更")
        if self.approved.purpose in (lab_approval.CBB_DOMAIN, lab_approval.MODEL_DOMAIN):
            if self.manifest["authority"] != lab_approval.execution_authority(
                self.approved.purpose
            ):
                raise ValueError("实验委托已变更")
        if self.approved.purpose == human_signer.DOMAIN:
            if self.manifest["authority"] != human_signer.authority():
                raise ValueError("真人审批公钥已变更")
        baseline = self.manifest["baseline"]
        if baseline.get("local_project_path") and (
            self.manifest.get("standalone") or ledger.local_layout(self.manifest)
        ):
            from .layout_workspace import designated_parent

            path = Path(baseline["local_project_path"])
            parent = (
                designated_parent(path)
                if baseline.get("writeback", {}).get("designated")
                else lab_approval.local_parent(
                    path,
                    copy=baseline.get("writeback", {}).get(
                        "copy", bool(baseline["preexisting_components"])
                    ),
                    occupied=bool(self.registered or baseline.get("writeback")),
                )
            )
            if digest([parent.st_dev, parent.st_ino]) != baseline["parent_sha256"]:
                raise ValueError("本地工程父目录已变更")
        if not self.approved.approved_at <= datetime.now(UTC) < self.approved.expires_at:
            raise ValueError("审批已过期或尚未生效")

    def intent(self, name: str) -> None:
        self.check()
        self.journal.record(self.claim, "intent:" + name, {"index": self.index})

    @contextmanager
    def write(self, backend: object, method: str) -> Iterator[None]:
        if self.ref is None and method not in (
            "create_receiver_project",
            "clone_eco_copy",
            "create_local_copy",
            "bind_local_project",
        ):
            raise ValueError("尚未绑定独立副本")
        if (
            method
            in (
                "apply_batch_moves_and_save",
                "document_module_and_save",
                "detach_catalog_definition",
                "apply_eco_and_sync_pcb",
                "restore_pcb_poses_and_save",
            )
            and self.previous is None
        ):
            raise ValueError("缺少临写实读")
        if self.manifest["operations"][self.index] != method:
            raise ValueError("写操作次序或范围与审批不符")
        if self.approved.purpose == human_signer.DOMAIN and method == "create_receiver_project":
            environment = _human_environment(self.plan, backend)
            if digest(_human_manifest(self.plan, environment)) != self.approved.approved_digest:
                raise ValueError("客户端现场与真人审批基线不符")
        if method == "bind_local_project" and not ledger.first_writeback(self.manifest):
            previous = self.manifest["baseline"]["writeback"]
            last = self.journal.require_latest(previous["receipt_id"], previous["project_uuid"])
            if last != previous.get("reconciled_before_write"):
                raise ValueError("写前对账状态有变化，需刷新计划")
        if method in ("create_local_copy", "bind_local_project"):
            from .batch_local_executor import layout_manifest

            if (
                not ledger.local_layout(self.manifest)
                or digest(
                    layout_manifest(
                        self.plan,
                        cast(Any, backend).local_environment(),
                        model=self.approved.purpose == lab_approval.MODEL_DOMAIN,
                    )
                )
                != self.approved.approved_digest
            ):
                raise ValueError("客户端现场与本地布局审批基线不符")
        if resume := self.manifest["baseline"].get("continuation"):
            from .cbb_checkpoint import load_checkpoint

            _, checkpoint = load_checkpoint(
                Path(resume["checkpoint_file"]),
                Path(self.manifest["baseline"]["host_archive_path"]),
            )
            if digest(checkpoint) != resume["checkpoint_sha256"]:
                raise ValueError("临写检查点与审批不一致")
        self.intent(method)
        permit = WritePermit(
            self.expires_ms, deepcopy(self.manifest["baseline"]), self.register, self.intent
        )
        with _window(backend, method, permit):
            yield
        self.index += 1

    def observe(self, snapshot: Any, *, final: bool) -> dict[str, Any]:
        kind = self.manifest["kind"]
        if kind == "batch":
            if (
                not final
                and not ledger.local_layout(self.manifest)
                and batch_baseline(snapshot) != self.manifest["baseline"]
            ):
                raise ValueError("临写实读基线与审批不符")
            for k in ("account_uuid", "page_uuids", "friendly_name"):
                if getattr(snapshot, k) != getattr(self.ref, k):
                    raise ValueError("批量快照发生身份漂移")
        elif (snapshot.receiver if kind == "cbb" else snapshot.copy_ref) != self.ref:
            raise ValueError("快照身份与登记目标不符")
        expected = self.manifest["after" if final or kind == "cbb" else "before"]
        if ledger.local_layout(self.manifest):
            from .batch_local_executor import layout_proof

            proof = layout_proof(self.manifest, snapshot, _scope(self.ref), final=final)
        elif self.manifest.get("standalone"):
            if not self.cbb_mapping:
                raise ValueError("实例 UID 尚未绑定")
            if not final:
                ids: dict[str, set[str]] = defaultdict(set)
                for link in self.cbb_mapping:
                    if link["instance"] != HOST:
                        ids[link["instance"]].add(link["unique_id"])
                delta = snapshot.added_uids_by_instance
                if (
                    not delta
                    or ids != {k: set(v) for k, v in delta.items()}
                    or any(len(v) != len(set(v)) for v in delta.values())
                ):
                    raise ValueError("实测 UID 差集与批准实例绑定冲突")
            proof = _cbb_proof(
                self.manifest,
                snapshot,
                _scope(self.ref),
                self.cbb_mapping,
                self.host_tickets,
                syncing=not final and self.host_tickets is not None,
            )
            if self.manifest.get("stage") == "sync":
                from .cbb_checkpoint import _observed

                provisional = frozenset(
                    uid
                    for group in (snapshot.added_uids_by_instance or {}).values()
                    for uid in group
                ) - {p.unique_id for p in self.plan.preexisting_components}
                proof["observation_sha256"] = digest(
                    _observed(snapshot, provisional=provisional if not final else frozenset())
                )
            if not final:
                self.host_tickets = proof.get("host_preservation", {}).get("first_tickets")
        else:
            proof = verify_endpoints(expected, snapshot, _scope(self.ref))
        if not final:
            if kind == "batch":
                proof["before_positions"] = _positions(snapshot)
                proof["after_positions"] = _positions(snapshot, self.plan)
            self.previous = deepcopy(proof)
            self.journal.record(self.claim, "before", proof)
        else:
            if not self.previous:
                raise ValueError("缺少写前证据")
            if self.manifest.get("standalone"):
                ledger.check_cbb_transition(self.previous, proof)
            prev = {r["designator"]: r for r in self.previous["uid_mapping"]}
            if any(prev.get(r["designator"]) != r for r in proof["uid_mapping"]):
                raise ValueError("保留件映射发生漂移")
            if (
                kind in ("batch", "cbb")
                and self.previous["batch_invariant_sha256"] != proof["batch_invariant_sha256"]
            ):
                raise ValueError("移动范围外归档漂移")
        return proof

    def verify(self, snapshot: Any, verification: dict[str, Any]) -> None:
        try:
            proof = self.observe(snapshot, final=True)
            verification["endpoints"] = proof
            if self.manifest["kind"] != "cbb" and (
                not snapshot.drc_summary
                or snapshot.drc_summary.get("passed") is not True
                or snapshot.drc_summary.get("error")
                or type(snapshot.drc_summary.get("total_items")) is not int
                or snapshot.drc_summary.get("total_items") != 0
                or snapshot.drc_summary.get("complete") is not True
            ):
                raise ValueError("重开 DRC 未通过或缺证")
        except ValueError as exc:
            from .pose_checks import diagnostic

            verification["readback_issue"] = str(exc)
            if detail := diagnostic(exc):
                verification["diagnostic"] = detail
        if "readback_issue" in verification and verification["verdict"] in VERIFIED:
            verification["verdict"] = "FAILED_READBACK"

    def finish(self, receipt: dict[str, Any], path: Path) -> None:
        if (
            self.index != len(self.manifest["operations"])
            or not self.ref
            or digest(self.manifest) != self.claim.receipt_id
        ):
            raise ValueError("写调用或绑定不完整")
        success = receipt["verdict"] in ledger.ACCEPTED
        if success and not receipt["verification"].get("endpoints"):
            raise ValueError("缺少全量端点核验")
        if _parameters_digest(self.plan) != self.manifest["parameters_sha256"]:
            raise ValueError("执行期间计划漂移")
        # 台账原子提交完整回执后才对外输出。证据目录写失败也只能从台账恢复。
        self.journal.record(
            self.claim,
            receipt["verdict"] if success else "REJECTED",
            {"verdict": receipt["verdict"], "receipt_sha256": digest(receipt), "receipt": receipt},
        )
        self.ended = True
        archive_file(path, _canonical(receipt))


@contextmanager
def execution(kind: str, plan: Any, approval: object, copy_ref: Any = None) -> Iterator[Run]:
    frozen = deepcopy(plan)
    m, envelope = _request(kind, frozen, approval, copy_ref)
    key = digest(m)

    # 预验拒绝伪造输入，事务内再次验签，避免等锁过期。
    def check() -> Decision:
        if m["domain"] == human_signer.DOMAIN:
            return human_signer.verify_human_approval(envelope, m)
        if m["domain"] in (lab_approval.CBB_DOMAIN, lab_approval.MODEL_DOMAIN):
            token = (
                lab_approval.verify_layout(envelope, m)
                if m["domain"] == lab_approval.MODEL_DOMAIN
                else lab_approval.verify_lab(envelope, **lab_approval.cbb_arguments(m))
            )
            record = _parse(envelope)["record"]
            if m["authority"] != lab_approval.execution_authority(m["domain"]):
                raise ValueError("清单签发或执行主体发生变化")
            return Decision(
                approval_id=token.approval_id,
                nonce=token.nonce,
                purpose=m["domain"],
                approver=record["issuer"],
                plan_id=frozen.plan_id,
                approved_digest=key,
                approved_at=datetime.fromtimestamp(record["issued_at"], UTC),
                expires_at=datetime.fromtimestamp(record["expires_at"], UTC),
                consumed=False,
            )
        return verify_approval(envelope, plan_id=frozen.plan_id, plan_hash=key)

    decision = check()
    targets = (
        {target(copy_ref.project_uuid)}
        if copy_ref
        else {
            "name:"
            + (frozen.copy_friendly_name if kind == "eco" else frozen.receiver_friendly_name)
            .strip()
            .casefold(),
        }
    )
    targets.add(ledger.local_batch_target(m) or "import:" + project(m["baseline"]["account_uuid"]))
    if kind == "eco":
        targets.add(project(frozen.source_project_uuid))
    journal = ExecutionJournal()
    request = Reservation(
        key, key, frozenset(targets), tuple(key + "/" + s for s in m["operations"])
    )

    def approve() -> VerifiedApproval:
        if check() != decision:
            raise ValueError("审批身份不一致")
        return VerifiedApproval(
            decision.approval_id, decision.nonce, track_moves=True, require_binding=True
        )

    claim = journal.claim(request, check_approval=approve)
    if not claim.fresh or not claim.writer:
        raise ValueError("审批已消费，禁止重放")
    run = Run(journal, claim, decision, frozen, m)
    try:
        journal.record(claim, "reserved", m)
        yield run
        if not run.ended:
            raise ValueError("未形成完整回执")
    except BaseException as exc:
        if not run.ended:
            from .pose_checks import diagnostic

            failure: dict[str, Any] = {"exception": type(exc).__name__, "index": run.index}
            if detail := diagnostic(exc):
                failure["diagnostic"] = detail
            journal.record(claim, UNKNOWN, failure)
            if (
                run.index == 1
                and run.ref is not None
                and m["operations"][0] == "bind_local_project"
            ):
                try:
                    journal.reconcile_before_write(key)
                except Exception:
                    exc.add_note(f"写前对账未通过，保留冻结：{key}")
                else:
                    exc.add_note(f"确认写前失败，工程可继续使用，本次审批已消费：{key}")
            else:
                exc.add_note(f"执行结果未知，冻结并只读对账：{key}")
        raise


def reconcile(receipt_id: str, snapshot: Any = None) -> dict[str, Any]:
    """重启后只读比对。绝不猜认导入、不释放占用、不补偿、不调用写后端。"""
    result = ExecutionJournal(readonly=True).inspect(receipt_id)
    history = result["history"]
    result["observation"] = "UNKNOWN"
    if snapshot is None or "bound" not in history:
        return result
    # 新事实不能借用历史成功。只有独立快照也与原终局一致，才保留原成功状态。
    historical = result["state"]
    if historical in ledger.ACCEPTED:
        result.update(historical_state=historical, state=UNKNOWN, frozen=True)
    scope = {
        k: history["bound"][k]
        for k in ("project_uuid", "board_uuid", "schematic_uuid", "pcb_doc_uuid")
    }
    ref = getattr(snapshot, "receiver", getattr(snapshot, "copy_ref", snapshot))
    if getattr(ref, "account_uuid", None) != history["bound"]["account_uuid"]:
        return result
    if ref is snapshot:
        if digest(getattr(ref, "page_uuids", None)) != digest(history["bound"].get("page_uuids")):
            return result
    elif digest(asdict(ref)) != digest(history["bound"]):
        return result
    if history["reserved"]["kind"] == "batch":
        expected = history["reserved"]["after"]
        try:
            if ledger.local_layout(history["reserved"]):
                from .batch_local_executor import layout_proof

                if historical in VERIFIED:
                    proof = layout_proof(history["reserved"], snapshot, scope, final=True)
                    check = history[historical]["receipt"]["verification"]
                    if digest(proof) == digest(check["endpoints"]) and digest(
                        snapshot.drc_details
                    ) == digest(check["drc_details"]):
                        result.update(state=historical, frozen=False, observation="AFTER_POSITIONS")
                return result
            proof = verify_endpoints(expected, snapshot, scope)
            before = history["before"]
            if (
                proof["batch_invariant_sha256"] != before["batch_invariant_sha256"]
                or proof["uid_mapping"] != before["uid_mapping"]
            ):
                return result
            positions = _positions(snapshot)
            if before["before_positions"] != before["after_positions"]:
                if positions == before["before_positions"]:
                    result["observation"] = "BEFORE_POSITIONS"
                if positions == before["after_positions"]:
                    result["observation"] = "AFTER_POSITIONS"
                    if DONE in history and digest(proof) == digest(
                        history[DONE]["receipt"]["verification"]["endpoints"]
                    ):
                        result.update(state=DONE, frozen=False)
        except (ValueError, KeyError, AttributeError):
            pass
        return result
    matches = []
    for name in ("before", "after"):
        expected = history["reserved"][name]
        if expected:
            try:
                if history["reserved"].get("standalone"):
                    if "before" not in history:
                        return result
                    proof = _cbb_proof(
                        history["reserved"],
                        snapshot,
                        scope,
                        history["before"]["uid_mapping"],
                        history["before"].get("host_preservation", {}).get("first_tickets"),
                    )
                    if history["reserved"].get("stage") == "sync":
                        from .cbb_checkpoint import _observed

                        proof["observation_sha256"] = digest(_observed(snapshot))
                else:
                    proof = verify_endpoints(expected, snapshot, scope)
                if (
                    name == "after"
                    and historical in ledger.ACCEPTED
                    and digest(proof)
                    == digest(history[historical]["receipt"]["verification"]["endpoints"])
                ):
                    result.update(state=historical, frozen=False)
            except ValueError:
                continue
            matches.append(name)
    if len(matches) == 1:
        result["observation"] = matches[0].upper() + "_ENDPOINTS_ONLY"
    return result


def observe_registered(receipt_id: str, backend: Any) -> dict[str, Any]:
    """只按已落盘的完整绑定重新采集。没有绑定时不打开工程，也不猜测归属。"""
    from eda_agent.eda_adapter.batch_move import BatchCopyRef
    from eda_agent.eda_adapter.cbb_live import ReceiverProjectRef
    from eda_agent.eda_adapter.eco_live import EcoCopyRef

    status = reconcile(receipt_id)
    history = status["history"]
    if "bound" not in history:
        return status
    doc = history["reserved"]
    fields = dict(history["bound"])
    if doc["kind"] == "batch":
        if ledger.local_layout(doc):
            # 新进程没有原有目录句柄，禁止按文件名重新接管本地副本。
            return status
        if digest(fields) != digest(doc["copy"]):
            raise ValueError("对账目标与审批范围不符")
        fields["page_uuids"] = tuple(fields["page_uuids"])
        batch = BatchCopyRef(**fields)
        snapshot = backend.read_snapshot(copy_ref=batch, include_archive=True, include_drc=True)
    else:
        if target(fields["project_uuid"]) != target(history["registered"]["project_uuid"]):
            raise ValueError("导入登记与对账身份不符")
        if doc["kind"] == "eco":
            fields["page_names"] = tuple(fields["page_names"])
            eco = EcoCopyRef(**fields)
            names = sorted(r["designator"] for r in doc["before"]["components"])
            snapshot = backend.reopen_and_verify_snapshot(
                copy_ref=eco, inspect_sch_designators=names, include_archive=True
            )
        else:
            snapshot = backend.reopen_and_verify_snapshot(
                receiver=ReceiverProjectRef(**fields), include_archive=True
            )
    return reconcile(receipt_id, snapshot)


def local_intent(folder: Path, baseline: dict[str, Any]) -> WritePermit:
    import secrets
    import time

    from .local_skill import put

    def record(what: str) -> None:
        put(
            folder / (secrets.token_hex(8) + ".event.json"),
            dict(time=time.time(), event=what),
            new=True,
        )

    put(folder / "intent.json", baseline, new=True)
    return WritePermit(int(time.time() * 1000) + 600_000, baseline, record, record)


@contextmanager
def local_call(
    folder: Path,
    backend: object,
    operation: str,
    ticket: WritePermit,
    *,
    append_preview: tuple[str, str] | None = None,
) -> Iterator[None]:
    """入库复核已确认的单次预览，其他动作按各自的授权来源校验。"""
    import time

    from .local_skill import get, put

    if operation not in {
        "import_new",
        "add_example",
        "append_module",
        "bind_local_project",
        "apply_batch_moves_and_save",
    }:
        raise ValueError("不支持此本机操作")
    if digest(get(folder / "intent.json")) != digest(ticket.baseline):
        raise ValueError("本机意图变化")
    allow_no_dialog_import = operation == "import_new" and ticket.baseline.get("action") in {
        "create_blank_library",
        "create_blank_project",
    }
    if operation == "append_module":
        # 调用方仅在明确委托入库后提交预览摘要。摘要用于绑定范围，不能代替用户同意。
        from .local_design import record

        if not append_preview:
            raise ValueError("入库缺少明确确认的预览")
        key, confirmation = append_preview
        preview = record(folder.parent.parent, key)
        binding = get(preview / "append.json")
        request = get(folder / "request.json")
        if (
            not confirmation
            or digest(binding) != confirmation
            or binding["preview"] != key
            or binding["target"] != ticket.baseline
            or get(preview / "request.json")["action"] != "append"
            or get(preview / "result.json").get("confirmation") != confirmation
            or get(preview / "consumed.json") != {"run": folder.name}
            or request["action"] != "append"
            or request["arguments"].get("preview") != key
            or any(
                request["arguments"].get(k) != ticket.baseline[k] for k in ("module", "revision")
            )
            or time.time() >= binding["expires"]
        ):
            raise ValueError("入库预览与本次操作不符或已过期")
        put(
            folder / "append-confirmation.json",
            dict(
                preview=key,
                digest=confirmation,
                method="调用方明确提交的单次入库预览摘要",
                run=folder.name,
                time=time.time(),
            ),
            new=True,
        )
    elif (
        operation not in {"bind_local_project", "apply_batch_moves_and_save"}
        and not allow_no_dialog_import
    ):
        approval = get(folder / "authorization.json")
        allowed = {
            "import_new": {"新建空白历史模块复用库", "导入新的隔离工作副本"},
            "add_example": {"添加演练电路"},
            "apply_batch_moves_and_save": {"备份并直接写入指定本地工程"},
        }
        if (
            approval["run"] != folder.name
            or (approval.get("intent") and approval["intent"] != digest(ticket.baseline))
            or approval["action"] not in allowed[operation]
            or digest(approval["binding"]) != approval["digest"]
            or time.time()
            >= min(approval["time"] + 600, approval["binding"].get("expires", float("inf")))
        ):
            raise ValueError("本机授权记录与动作不符或已过期")
    put(
        folder / (operation + ".dispatch.json"),
        dict(operation=operation, baseline=digest(ticket.baseline)),
        new=True,
    )
    with _window(backend, operation, ticket):
        yield


def register_catalog_path(doc: dict[str, Any], envelope: bytes) -> None:
    """仅在目录登记审批经过核实后开放对应动作。"""
    from eda_agent.eda_adapter import project_paths

    decision = human_signer.verify_human_approval(envelope, doc)
    backend = object()
    permit = WritePermit(
        int(decision.expires_at.timestamp() * 1000), doc["baseline"], lambda _: None, lambda _: None
    )
    with _window(backend, project_paths.OP, permit):
        project_paths.register(backend)
