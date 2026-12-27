"""冻结母版实例化的端点与实验范围。重映射只替换经 UID 差集确认的位号。"""

import re
from collections import defaultdict
from copy import deepcopy
from dataclasses import asdict
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Any
from zipfile import BadZipFile, ZipFile

from eda_agent.circuit_graph.contacts import Point
from eda_agent.circuit_graph.evidence import Terminal
from eda_agent.eda_adapter.cbb_archive import module_symbol_identity
from eda_agent.eda_adapter.schematic import inspect_export

from . import lab_approval, stage1_ledger
from .historical_source import _meta, host_pcbs
from .local_inventory import local_inventory
from .stage1_authority import _parse
from .stage1_readback import _check_geometry, _pin_evidence, validate_expected

HOST = "__host__"


def host_power_review(plan: Any) -> dict[str, Any]:
    """只报告接入前的宿主证据，新增负载或同名网不能反向证明电源存在。"""
    if not plan.host_connections:
        return {}
    from eda_agent.historical_assets.project_parser import parse_layout_board
    from eda_agent.historical_assets.project_reader import read_graph
    from eda_agent.module_engine.net_classifier import net_classes_for_preview
    from eda_agent.pcb_organizer.board_channels import plan_board_channels

    path = Path(plan.host_archive_path)
    graph = read_graph(path)
    if graph.provenance.archive_sha256 != plan.host_archive_sha256:
        raise ValueError("复核接入网络时宿主基线已变化")
    for key, kind in net_classes_for_preview(graph).items():
        name = graph.nets[key].net_name
        role = plan.host_connections.get(name)
        if role and kind.value in {"POWER", "GROUND"} and kind.value != role:
            raise ValueError(f"宿主网络 {name} 的电源或参考地角色与接入声明冲突")
    supply = {n for n, role in plan.host_connections.items() if role == "POWER"}
    if not supply:
        return {}
    rails = {r["net"]: r for r in plan_board_channels(parse_layout_board(path), graph).rails}
    return {
        n: {
            "direction": rails[n]["direction"],
            "source_kind": rails[n]["source_kind"],
            "source_count": len(rails[n]["source_candidates"]),
            "input_nets": rails[n]["input_nets"],
            "missing_evidence": rails[n]["missing_evidence"],
        }
        if n in rails
        else {
            "direction": "UNKNOWN",
            "source_kind": "未核实",
            "source_count": None,
            "input_nets": [],
            "missing_evidence": "未取得该轨的宿主供电证据",
        }
        for n in sorted(supply)
    }


def verify_instance_review(item: Any, raw: bytes, check: dict[str, Any], strict: bool) -> None:
    """以派生后的实际脚网重算，拒绝把旧卡、改值或缺件当成完整母版。"""
    from eda_agent.historical_assets.module_review import (
        apply_gaps,
        review_summary,
        topology_review,
    )
    from eda_agent.historical_assets.project_parser import parse_epro2_payload

    project = parse_epro2_payload(raw, path=item.cbb_name + ".epro2")
    parts = project.component_by_uid()
    members = {m["source_unique_id"] for m in item.members}
    anchor = check.get("anchor_uid")
    gaps = check.get("source_gaps")
    changed = any(m.get("value_override") for m in item.members)
    target = check.get("target_designator")
    derived = check.get("eco", {}).get("cbb_designator", target)
    if target is not None and (
        len(item.members) != 1
        or item.members[0]["source_designator"] != derived
        or item.members[0].get("target_designator") != target
    ):
        raise ValueError("单件派生位号与核验记录不符")
    if "value_overrides" in check and check["value_overrides"] != {
        m.get("master_designator", m["source_designator"]): m["value_override"]
        for m in item.members
        if m.get("value_override")
    }:
        raise ValueError("实例改值与核验记录不符")
    if (
        parts.keys() != members
        or len(parts) != len(item.members)
        or any(
            {pad.number: pad.net for pad in parts[m["source_unique_id"]].pads}
            != m["expected_pin_nets"]
            for m in item.members
        )
        or not isinstance(anchor, str)
        or anchor not in members
        or not isinstance(gaps, list)
        or ("value_overrides" in gaps) != changed
        or check.get("electrically_verified") is not False
        or not re.fullmatch("[0-9a-f]{64}", str(check.get("card_digest", "")))
    ):
        raise ValueError(f"实例 {item.instance_id} 缺少匹配的母版功能证据")
    if "eco" in check:
        addition = check["eco"]
        if (
            not target
            or addition.get("evidence_level") != "USER_DECLARED"
            or addition.get("electrically_verified") is not False
            or stage1_ledger.digest(addition) != check.get("review_digest")
            or addition["target_designator"] != target
            or addition["source_designator"] != item.members[0]["master_designator"]
            or addition["value_override"] != item.members[0].get("value_override")
            or (
                addition["value_override"] is not None
                and (
                    addition["value_override"][1] != item.members[0]["value"]
                    or item.members[0]["expected_properties"]
                    != {
                        "Value": addition["value_override"][1],
                        **item.members[0].get("material", {}).get("properties", {}),
                    }
                )
            )
            or addition["port_bindings"] != item.net_renames
            or addition["card_digest"] != check["card_digest"]
            or addition["master_cbb_sha256"] != item.master_cbb_sha256
            or (addition["module_id"], addition["revision"]) != (item.module_id, item.revision)
            or {c["pin"]: c["net"] for c in addition["expected_connections"]}
            != item.members[0]["expected_pin_nets"]
        ):
            raise ValueError("补件声明与派生实例不一致")
    ports = set(item.net_renames.values()) - set(item.private_nets)
    result = topology_review(project, members, anchor, ports)
    actual = review_summary(apply_gaps(result.model_dump(mode="json"), gaps))
    if (
        review_summary(check) != actual
        or check.get("complete_for_reuse") is not actual["complete_for_reuse"]
        or (strict and not actual["complete_for_reuse"])
    ):
        raise ValueError(f"实例 {item.instance_id} 派生后的功能完整性复核不通过")


def verify_lab_sources(plan: Any, *, signing: bool = False) -> None:
    """只允许签前实读的原生派生模块，拒绝整板、更名副本和未声明附加文件。"""
    review = plan.reuse_review
    if review and (
        type(review.get("require_complete")) is not bool
        or review.get("electrical_compatibility") != "UNKNOWN"
        or not isinstance(review.get("instances"), dict)
        or review["instances"].keys() != {i.instance_id for i in plan.instances}
        or review.get("host_power") != host_power_review(plan)
    ):
        raise ValueError("计划与实际宿主供电或模块复核范围不符")
    archives: dict[str, bytes] = {}
    reserved_refs = {c.designator.casefold() for c in plan.preexisting_components}
    for item in plan.instances:
        path = Path(item.archive_path)
        if (
            not path.is_relative_to(stage1_ledger.ROOT)
            or path.resolve() != path
            or not path.is_file()
            or path.stat().st_nlink != 1
        ):
            raise ValueError("本地实验模块路径越界或重定向")
        raw = path.read_bytes()
        if signing:
            if path.name in archives:
                raise ValueError("派生归档名重复")
            archives[path.name] = raw
        if sha256(raw).hexdigest() != item.archive_sha256:
            raise ValueError("签前复核派生归档时摘要不符")
        try:
            with ZipFile(BytesIO(raw)) as z:
                if (
                    sorted(z.namelist()) != sorted(["project2.json", item.cbb_name + ".epru"])
                    or sum(entry.file_size for entry in z.infolist()) > 64 << 20
                ):
                    raise ValueError("仅接受派生原生模块的独立归档")
                info = _parse(z.read("project2.json"))
        except BadZipFile as error:
            raise ValueError("实验模块归档损坏") from error
        if info.get("cbb_project") is not True or info.get("title") != item.cbb_name:
            raise ValueError("本地实验不得使用整板工程或更名副本")
        snap = inspect_export(raw, max_bytes=64 << 20)
        _, port_names = module_symbol_identity(snap)
        if (
            sorted(d.kind for d in snap.documents if d.kind in {"BOARD", "SCH", "SCH_PAGE", "PCB"})
            != ["BOARD", "PCB", "SCH", "SCH_PAGE"]
            or len(snap.sheets[0].instances) != len(item.members)
            or {(c.uid, c.designator) for c in snap.sheets[0].instances}
            != {(m["source_unique_id"], m["source_designator"]) for m in item.members}
        ):
            raise ValueError("实验模块与计划的定义、成员或原始身份不一致")
        if review:
            check = review["instances"][item.instance_id]
            if "eco" in check:
                addition = check["eco"]
                for key in ("target_designator", "cbb_designator"):
                    if key not in addition:
                        continue
                    ref = addition[key]
                    if (
                        not isinstance(ref, str)
                        or not ref
                        or not ref.isprintable()
                        or re.search(r"[\s/=]", ref)
                        or ref.casefold() in reserved_refs
                    ):
                        raise ValueError("补件位号无效或与宿主及同批实例冲突")
                    reserved_refs.add(ref.casefold())
            if "eco" in check and (
                not plan.preexisting_components
                or check["eco"]["host_archive_sha256"] != plan.host_archive_sha256
            ):
                raise ValueError("补件宿主归档与分析基线不符")
            if set(port_names) != set(item.net_renames.values()) - set(item.private_nets):
                raise ValueError("派生归档的实际端口与计划声明不符")
            verify_instance_review(
                item, raw, review["instances"][item.instance_id], review["require_complete"]
            )

    if signing:
        from .cbb_presign import verify_presign

        verify_presign(plan, archives)


def _host(plan: Any) -> tuple[str, list[dict[str, Any]]]:
    if not plan.preexisting_components:
        if plan.host_archive_path or plan.host_archive_sha256:
            raise ValueError("空白接收计划不得携带宿主副本")
        return "", []
    path = Path(plan.host_archive_path)
    if not path.is_absolute() or path.resolve() != path or not path.is_file():
        raise ValueError("非空宿主缺少独立归档或路径不规范")
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != plan.host_archive_sha256:
        raise ValueError("宿主归档摘要漂移")
    snap = inspect_export(raw, max_bytes=64 << 20)
    docs = {d.uuid: d for d in snap.documents}
    pcbs = host_pcbs(snap.documents)
    if len(pcbs) != 1 or _meta(pcbs[0]).get("parent") != "":
        raise ValueError("宿主主板不唯一或归属不明")
    pcb = pcbs[0]
    board = next(a.data["board"] for a in pcb.records if a.kind == "META")
    if not isinstance(board, str) or not board:
        raise ValueError("宿主主板归属不明确")
    pages = [o.page for o in snap.owners if o.board == board and not o.findings]
    if len(pages) != 1:
        raise ValueError("接收工程要求唯一且归属明确的宿主图页")
    # 按实际图页符号和封装核对同源副本。旧器件只读，不允许以库默认符号替代实例。
    local = local_inventory(snap, board, pcb)
    title = _meta(docs[pages[0]])["title"]
    approved = {c.unique_id: c for c in plan.preexisting_components}
    if len(approved) != len(plan.preexisting_components):
        raise ValueError("宿主 UID 重复")
    rows = []
    positions: dict[str, list[tuple[Terminal, Point | None]]] = defaultdict(list)
    nets: dict[Terminal, str] = {}
    for part in local.host.components:
        uid = part.uid
        if uid is None or uid not in approved or uid not in local.bindings:
            raise ValueError("宿主器件缺失或 UID 不一致")
        binding, state = local.bindings[uid], approved.pop(uid)
        if (
            binding.instance.designator != state.designator
            or part.designator != state.designator
            or part.source.local_id != state.primitive_id
            or part.x_mil != state.x_mil
            or part.y_mil != state.y_mil
            or part.source.data.get("layerId") != state.layer_id
            or part.locked is not state.locked
            or part.angle != state.angle_deg
        ):
            raise ValueError("宿主器件身份、位姿或锁定与归档不符")
        ids: dict[str, list[str]] = defaultdict(list)
        for pad in part.pad_nets:
            if pad.net is None or state.pin_nets.get(pad.number) != pad.net:
                raise ValueError("宿主既有焊盘网表不符")
            ids[pad.number].append(pad.pad_id)
        if ids.keys() != state.pin_nets.keys() or ids.keys() != {p.number for p in binding.pins}:
            raise ValueError("宿主引脚或焊盘覆盖不完整")
        _pin_evidence(
            local.archive,
            snap.archive_sha256,
            binding,
            state.pin_nets,
            positions,
            nets,
            mirror=True,
        )
        rows.append(
            dict(
                instance=HOST,
                source_uid=uid,
                designator=part.designator,
                page=title,
                symbol=binding.instance.symbol,
                device=part.device,
                footprint=part.footprint,
                properties={},
                pins=state.pin_nets,
                pads=dict(ids),
            )
        )
    if approved:
        raise ValueError("宿主器件或焊盘覆盖不完整")
    _check_geometry(
        local.archive, positions, nets, frozenset(local.bindings), local_flags=local.flags
    )
    return str(title), rows


def host_links(plan: Any) -> dict[str, Any]:
    """只认明确声明的宿主接入网。原脚、新脚和私网来自冻结的两侧端点。"""
    declared = plan.host_connections
    if not plan.preexisting_components:
        if declared:
            raise ValueError("空板没有既有接入端点")
        return {}
    old: dict[str, list[list[str]]] = defaultdict(list)
    for part in plan.preexisting_components:
        for pin, net in part.pin_nets.items():
            if net:
                old[net].append([part.unique_id, pin])
    index: dict[str, set[str]] = defaultdict(set)
    for name in old:
        index[name.casefold()].add(name)
    added: dict[str, list[list[str]]] = defaultdict(list)
    for item in plan.instances:
        ports = set(item.net_renames.values()) - set(item.private_nets)
        for member in item.members:
            for pin, net in member["expected_pin_nets"].items():
                if not net or net.casefold() not in index:
                    continue
                if index[net.casefold()] != {net}:
                    raise ValueError("宿主接入网络大小写有歧义")
                if net not in ports or re.fullmatch(r"\$\d+N\d+|PRIVATE_[a-f0-9]{24}", net, re.I):
                    raise ValueError("禁止接入宿主私网或匿名网")
                role = declared.get(net)
                if role not in {"POWER", "GROUND", "SIGNAL"} or (
                    (net in item.shared_power_nets) != (role != "SIGNAL")
                ):
                    raise ValueError(f"宿主网络 {net} 缺少明确接入声明或角色冲突")
                added[net].append([item.instance_id, member["source_unique_id"], pin])
    if declared.keys() != added.keys():
        raise ValueError("宿主接入声明与实际端点不符")
    return {
        name: dict(role=declared[name], existing=sorted(old[name]), added=sorted(added[name]))
        for name in sorted(added)
    }


def cbb_expected(plan: Any) -> dict[str, Any]:
    """以签前的派生表和宿主归档建立端点预期，不从验收结果推断脚网。"""
    page, rows = _host(plan)
    host_links(plan)
    if page and len(plan.schematic_pages) != 1:
        raise ValueError("已有宿主副本无法增建图页")
    for item in plan.instances:
        if item.instance_id == HOST:
            raise ValueError("实例名与宿主保留身份冲突")
        for m in item.members:
            rows.append(
                dict(
                    instance=item.instance_id,
                    source_uid=m.get("historical_unique_id") or m["source_unique_id"],
                    designator=f"{item.instance_id}/{m['source_designator']}",
                    page=page or item.page_name,
                    device=m["device_uuid"],
                    footprint=m["footprint_uuid"],
                    symbol=m["symbol_uuid"],
                    pins=m["expected_pin_nets"],
                    pads=m["expected_pads"],
                    properties=m.get("expected_properties", {}),
                )
            )
    result = dict(allow_remap=True, components=rows)
    validate_expected(result)
    return deepcopy(result)


def cbb_baseline(plan: Any, *, environment: dict[str, Any]) -> dict[str, Any]:
    """本地环境须由 LiveCbbBackend.local_environment 实读，适配器临写前再核对。"""
    result = dict(
        account_uuid=environment["account_uuid"],
        archives={i.archive_path: i.archive_sha256 for i in plan.instances},
        preexisting_components=[asdict(c) for c in plan.preexisting_components],
        host_archive_path=plan.host_archive_path,
        host_archive_sha256=plan.host_archive_sha256,
    )
    if plan.preexisting_components:
        result["host_links"] = host_links(plan)
    if plan.reuse_review:
        result["reuse_review"] = plan.reuse_review
    if plan.local_path or plan.local_mode:
        if plan.local_mode not in ("HALF_OFFLINE", "OFFLINE") or (
            plan.local_mode != environment.get("mode")
            or not isinstance(environment.get("version"), str)
            or not environment["version"]
            or not isinstance(environment.get("roots"), list)
            or not all(isinstance(p, str) and p for p in environment["roots"])
            or type(environment.get("offline_principal")) is not bool
            or (environment["offline_principal"] and plan.local_mode != "OFFLINE")
        ):
            raise ValueError("本地模式、账号或客户端基线不符")
        path = Path(plan.local_path)
        if path.stem != plan.receiver_friendly_name:
            raise ValueError("接收工程名和批准路径不符")
        parent = lab_approval.local_parent(path, copy=bool(plan.preexisting_components))
        result.update(
            mode=plan.local_mode,
            version=environment["version"],
            roots=environment["roots"],
            offline_principal=environment["offline_principal"],
            local_project_path=str(path),
            parent_sha256=stage1_ledger.digest([parent.st_dev, parent.st_ino]),
        )
    elif environment.get("mode", "ONLINE") != "ONLINE":
        raise ValueError("本地接收缺少批准路径")
    return deepcopy(result)


def project_cbb_expected(
    expected: dict[str, Any], mapping: list[dict[str, Any]]
) -> tuple[dict[str, Any], frozenset[str]]:
    """锁定位号和 UID。宿主禁止重映射，所有脚网、焊盘和库引用保持原审批值。"""
    result = deepcopy(expected)
    links = {(r["instance"], r["source_uid"]): r for r in mapping}
    if len(links) != len(mapping) or len({r["unique_id"] for r in mapping}) != len(mapping):
        raise ValueError("实测 UID 映射重复")
    moved = set()
    for row in result["components"]:
        link = links.pop((row["instance"], row["source_uid"]), None)
        if not link or not link["unique_id"]:
            raise ValueError("缺少完整实测 UID 映射")
        if row["instance"] == HOST:
            if (row["source_uid"], row["designator"]) != (link["unique_id"], link["designator"]):
                raise ValueError("既有宿主身份发生变化")
        else:
            moved.add(link["unique_id"])
            row["designator"] = link["designator"]
    if links:
        raise ValueError("含计划外实测 UID 映射")
    validate_expected(result)
    return result, frozenset(moved)
