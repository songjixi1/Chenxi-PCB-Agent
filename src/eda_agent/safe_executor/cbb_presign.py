"""从派生字节重算签前证据。单个模块不要求自带整板入口或独占共享外围。"""

from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from typing import Any

from eda_agent.circuit_graph.contacts import Point
from eda_agent.circuit_graph.evidence import Terminal
from eda_agent.eda_adapter.cbb_revision import _PART, _attrs, _device
from eda_agent.eda_adapter.schematic import inspect_export
from eda_agent.historical_assets.completeness import PeripheralStatus, board_power_requirements
from eda_agent.historical_assets.project_parser import MinedComponent, parse_epro2_payload
from eda_agent.module_engine.manual_sources import load_manuals
from eda_agent.module_engine.net_classifier import net_classes_for_preview
from eda_agent.pcb_organizer.layout_preflight import check_circuit

from .archive_inventory import _physical
from .historical_source import historical_board
from .materials import _record, selection
from .stage1_ledger import digest
from .stage1_readback import _cbb_projection, _check_geometry, _pin_evidence

Row = dict[str, Any]


def _material(m: Row, record: Row, part: Any, snap: Any, grounds: set[str]) -> None:
    binding = m["material"]
    actual = selection(binding["key"], part.value, m["expected_pin_nets"], grounds)
    expected = {"Value": part.value, **actual["properties"]}
    if (
        binding != actual
        or record != actual
        or m.get("selection_pending") is not False
        or m["value"] != m["value_override"][1]
        or m["value"] != part.value
        or m["expected_properties"] != expected
        or m["mpn"] != part.mpn
        or part.mpn != expected["Manufacturer Part"]
        or not part.footprint_verified
        or not part.library_verified
        or m["device_uuid"] != part.device_uuid
        or m["footprint_uuid"] != part.footprint_uuid
        or m["symbol_uuid"] != part.symbol_uuid
        or m["source_designator"] != part.designator
    ):
        raise ValueError("派生器件与目录、审批属性或封装不符")
    fields = {**expected, **actual["attributes"]}
    if any(part.device_attributes.get(k) != v for k, v in fields.items()):
        raise ValueError("私有器件定义缺少选型属性")
    # 合并视图可能把显示值补成商品名，采购身份只取原始器件定义与两侧显式字段。
    views = [part.device_attributes]
    for kind in ("SCH_PAGE", "PCB"):
        (doc,) = [d for d in snap.documents if d.kind == kind]
        _, attrs = _attrs(doc, part.designator)
        if _device(attrs) != part.device_uuid:
            raise ValueError("图板器件未绑定同一私有定义")
        views.append(attrs)
    for view in views:
        if any(view.get(k, v) != v for k, v in fields.items()) or any(
            view.get(k) and view[k] != expected.get(k) for k in _PART
        ):
            raise ValueError("图板物料属性为空、覆盖不符或残留旧料号")


def audit_sources(plan: Any, archives: dict[str, bytes]) -> Row:
    index = load_manuals()
    issues: list[Row] = []
    cores: list[Row] = []
    merged: list[MinedComponent] = []
    bound = 0
    evidence = {}
    if "instances" in plan.reuse_review and set(plan.reuse_review["instances"]) != {
        i.instance_id for i in plan.instances
    }:
        issues.append(dict(code="INSTANCE_SCOPE", message="实例与复核范围不一致"))
    for item in plan.instances:
        iid = item.instance_id
        raw = archives[Path(item.archive_path).name]
        project = parse_epro2_payload(raw, path=item.cbb_name + ".epro2")
        if project.sha256 != item.archive_sha256 or project.graph is None:
            raise ValueError("派生归档摘要不符或缺少电路图")
        snap = inspect_export(raw, max_bytes=64 << 20)
        board = historical_board(snap, archive_sha256=project.sha256, project_name=iid)
        parts = project.component_by_uid()
        report = check_circuit(board, project.graph, project.components, index)[0]
        evidence[iid] = [project.sha256, report["index_sha256"]]
        topology = {
            c["uid"]: c["topology"] for c in report["cores"] if c["topology"] in {"ldo", "buck"}
        }
        for part in project.components:
            tags = part.device_tags
            if part.unique_id in topology:
                tags = (*tags, topology[part.unique_id])
            merged.append(replace(part, unique_id=iid + "/" + part.unique_id, device_tags=tags))
        for core in report["cores"]:
            cores.append(
                dict(
                    instance=iid,
                    des=core["des"],
                    mpn=core["mpn"],
                    sources_sha256=digest(core["sources"]),
                )
            )
        # 仅在跨实例合并后裁定电源外围。供电入口和桥外负载需在宿主整板预检。
        deferred = {
            r["code"].upper() for core in report["cores"] for r in core.get("requirements", [])
        }
        for issue in [*report["blockers"], *report["warnings"]]:
            if issue["code"] not in deferred | {
                "MISSING_SOURCE",
                "BRIDGE_OUTPUT",
                "BRIDGE_SUPPLY",
                "BRIDGE_SENSE",
            }:
                issues.append(dict(instance=iid, **issue))
        projected = _cbb_projection(snap, frozenset(parts))
        try:
            boards = {owner.board for owner in projected.owners}
            (board_id,) = boards
            if not board_id or not all(p.footprint_uuid for p in parts.values()):
                raise ValueError("板或封装身份缺失")
            physical = _physical(
                projected, board_id, {uid: str(p.footprint_uuid) for uid, p in parts.items()}
            )
            if physical.keys() != parts.keys():
                raise ValueError("图页与主板成员不一致")
            positions: dict[str, list[tuple[Terminal, Point | None]]] = defaultdict(list)
            nets: dict[Terminal, str] = {}
            for uid, component in parts.items():
                _pin_evidence(
                    projected,
                    project.sha256,
                    physical[uid],
                    {pad.number: pad.net for pad in component.pads},
                    positions,
                    nets,
                    mirror=True,
                )
            _check_geometry(projected, positions, nets, frozenset(parts))
        except ValueError as exc:
            issues.append(dict(instance=iid, code="SCHEMATIC_EVIDENCE", message=str(exc)))
        for sheet in projected.sheets:
            attrs = {
                a.line: (p.designator, a.data.get("key"))
                for p in sheet.instances
                for a in p.attributes
            }
            for problem in sheet.findings:
                if problem.code == "ATTRIBUTE_VALUE_UNKNOWN":
                    for line in problem.lines:
                        des, key = attrs.get(line, ("", ""))
                        issues.append(
                            dict(instance=iid, code=problem.code, des=des, key=key, line=line)
                        )
        check = plan.reuse_review.get("instances", {}).get(iid, {})
        bindings = check.get("material_bindings", {})
        changed = check.get("value_overrides", {})
        grounds = {
            project.graph.nets[k].net_name
            for k, kind in net_classes_for_preview(project.graph).items()
            if kind.value == "GROUND"
        }
        required = set()
        for m in item.members:
            ref = m.get("master_designator", m["source_designator"])
            if not (
                m.get("selection_pending")
                or m.get("value_override")
                or m.get("material")
                or ref in changed
                or m.get("expected_properties")
            ):
                continue
            required.add(ref)
            if not m.get("material") or ref not in bindings:
                issues.append(dict(instance=iid, des=ref, code="MATERIAL_REQUIRED"))
                continue
            try:
                _material(m, bindings[ref], parts[m["source_unique_id"]], snap, grounds)
                bound += 1
            except (ValueError, TypeError, KeyError, IndexError) as exc:
                issues.append(
                    dict(instance=iid, des=ref, code="MATERIAL_CONFLICT", message=str(exc))
                )
        if set(bindings) - required or set(changed) - required:
            issues.append(dict(instance=iid, code="MATERIAL_SCOPE"))
    power = board_power_requirements(tuple(merged))
    for uid, (_, rules) in power.items():
        for rule in rules:
            if rule.blocking and rule.status != PeripheralStatus.EVIDENCED_IN_ASSET:
                issues.append(dict(uid=uid, code=rule.code.upper(), message=rule.label))
    return dict(
        status="BLOCKED" if issues else "READY",
        sources_sha256=digest(evidence),
        index_sha256=index.digest(),
        cores=cores,
        materials=bound,
        components=len(merged),
        power_stages=len(power),
        blockers=issues,
    )


def check_pending(baseline: Row) -> None:
    """确认界面打开前重新校验归档、目录和手册版本。执行时另做完整重算。"""
    from hashlib import sha256

    from .stage1_ledger import ROOT

    review = baseline.get("reuse_review", {})
    proof = review.get("presign", {})
    if (
        proof.get("status") != "READY"
        or proof.get("blockers") != []
        or not baseline.get("archives")
        or proof.get("index_sha256") != load_manuals().digest()
    ):
        raise ValueError("缺少通过的签前核验或手册已变化，请重新生成清单")
    count = 0
    for check in review["instances"].values():
        materials = check.get("material_bindings", {})
        if materials.keys() != check.get("value_overrides", {}).keys():
            raise ValueError("改值与选型范围不一致")
        for binding in materials.values():
            if digest(_record(binding["key"])) != binding["digest"]:
                raise ValueError("物料目录已变化，请重新生成清单")
            count += 1
    if count != proof["materials"]:
        raise ValueError("改值与选型数量不一致")
    for name, expected in baseline["archives"].items():
        path = Path(name)
        if (
            not path.is_relative_to(ROOT)
            or path.resolve() != path
            or not path.is_file()
            or path.stat().st_nlink != 1
            or sha256(path.read_bytes()).hexdigest() != expected
        ):
            raise ValueError("签前派生归档变化，请重新生成清单")


def _sync_targets(plan: Any, archives: dict[str, bytes]) -> None:
    """在第一阶段签批前就拒绝不可续接的成员及错误的板面、旋转和目标坐标。"""
    from eda_agent.eda_adapter.board_ingest import extract_generic_board_from_snapshot
    from eda_agent.eda_adapter.cbb_instantiate import _project

    from .pose_checks import Mismatch

    if not plan.reuse_review.get("presign"):
        raise ValueError("同步检查点需要完整签前核验")
    for item in plan.instances:
        snap = inspect_export(archives[Path(item.archive_path).name], max_bytes=64 << 20)
        (pcb,) = (d for d in snap.documents if d.kind == "PCB")
        board = extract_generic_board_from_snapshot(
            snap, archive_sha256=snap.archive_sha256, target_pcb_uuid=pcb.uuid
        )
        parts = {p["uid"]: p for p in board["components"]}
        docs = {d.uuid: d for d in snap.documents}
        anchor_uid = plan.reuse_review["instances"][item.instance_id]["anchor_uid"]
        if len(parts) != len(board["components"]) or anchor_uid not in parts:
            raise ValueError("同步实例器件身份重复或缺失布局锚点")
        origin = parts[anchor_uid]
        for member in item.members:
            uid = member["source_unique_id"]
            p = parts.get(uid)
            if not p or p["layer"] not in (1, 2) or p["fp_uuid"] not in docs:
                raise ValueError(f"{item.instance_id} 的 {uid} 缺少匹配的封装或板面")
            # 不能用计划自报的相对偏移验证同一计划的目标坐标。
            projected = _project(
                p,
                docs[p["fp_uuid"]],
                round(p["x"] - origin["x"], 4),
                round(p["y"] - origin["y"], 4),
                (item.pcb_anchor_x_mil, item.pcb_anchor_y_mil),
                item.group_rotation_deg,
            )
            projected.update(
                historical_unique_id=uid, source_primitive_id=p["pid"], footprint_uuid=p["fp_uuid"]
            )
            for field, expected in projected.items():
                if digest(member.get(field)) != digest(expected):
                    raise Mismatch(
                        dict(
                            stage="同步签前目标复算",
                            component=p["des"],
                            field=field,
                            expected=expected,
                            actual=member.get(field),
                        )
                    )


def verify_presign(plan: Any, archives: dict[str, bytes]) -> None:
    if getattr(plan, "sync_only", False):
        _sync_targets(plan, archives)
    actual = audit_sources(plan, archives)
    if actual["blockers"]:
        codes = sorted({b["code"] for b in actual["blockers"]})
        raise ValueError("签前核验阻断 " + "、".join(codes))
    # 旧格式无复用卡的纯结构计划仍实读全部属性，无主件和改值时无额外目录证据。
    if not plan.reuse_review and not actual["cores"] and not actual["materials"]:
        return
    if digest(actual) != digest(plan.reuse_review.get("presign", {})):
        raise ValueError("签前手册、物料或属性证据已变化，请重新生成计划")


def check_stages(doc: Row) -> None:
    """确认前从原始资料重建阶段与精确目标。不得只凭待签文件自报通过。"""
    from . import stage1_ledger as ledger
    from .stage1_execution import _human_manifest, _human_sources

    base = doc["baseline"]
    if doc["kind"] == "catalog_registration":
        from .catalog_registration import check

        check(doc)
        return
    if doc["kind"] == "cbb" and ("stage" in doc or "sync_plan" in doc):
        from .cbb_executor import CbbInstantiationPlan

        plan = CbbInstantiationPlan.from_dict(doc["sync_plan"])
        _human_sources(plan)
        rebuilt = _human_manifest(plan, dict(base, mode=doc["mode"], version=doc["version"]))
    elif "catalog" in base:
        from .batch_local_executor import layout_manifest
        from .catalog_sheet import check_detach_projection, rebuild

        local = rebuild(doc)
        if "detach" in base["catalog"]:
            check_detach_projection(doc)
        rebuilt = layout_manifest(local, base)
    elif doc["kind"] == "batch" and (
        "writeback" in base
        or "continuation" in base
        or "checkpoint_file" in doc.get("options", {})
        or "readback_limits" in base
    ):
        from .batch_local_executor import _backend, _generate, _plan, layout_manifest

        path = Path(base["host_archive_path"])
        target = Path(base["local_project_path"])
        local = _plan(
            path,
            _generate(path, doc["options"]),
            target.parent.parent.name,
            target.stem,
            readback_limits=base.get("readback_limits"),
            writeback_receipt=base.get("writeback", {}).get("receipt_id"),
            writeback_target=target if ledger.first_writeback(doc) else None,
            pin_sync=base.get("pin_sync"),
            relayout="relayout" in base.get("writeback", {}),
            refresh_index=target if "prior_archive_sha256" in base.get("writeback", {}) else None,
        )
        if ledger.first_writeback(doc) or "prior_archive_sha256" in base.get("writeback", {}):
            backend = _backend()
            backend.ensure_closed(target)
            rebuilt = layout_manifest(local, backend.local_environment())
        else:
            rebuilt = layout_manifest(local, base)
    else:
        if doc["kind"] == "cbb" and doc["operations"] != list(ledger.OPERATIONS["cbb"]):
            raise ValueError("实例化审批阶段与操作范围不符")
        if (
            ledger.local_layout(doc)
            and "sheet_review" not in base
            and (ledger.DB.exists() or ledger.DB.with_suffix(".initialized").exists())
        ):
            ledger.ExecutionJournal(readonly=True).require_layout_source(
                base["host_archive_sha256"]
            )
        return
    if digest(doc) != digest(rebuilt):
        raise ValueError("签前重算与检查点、阶段或批准范围不符")
    if ledger.DB.exists() or ledger.DB.with_suffix(".initialized").exists():
        ledger.ExecutionJournal(readonly=True).check_pending(doc)
