"""独立母版的离线验收与本地目录。加载只认当前包中的三份文件。"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zipfile import BadZipFile

from eda_agent.eda_adapter import cbb_archive
from eda_agent.eda_adapter.cbb_archive import verify_pin_groups as verify_pin_groups
from eda_agent.eda_adapter.schematic import inspect_export
from eda_agent.historical_assets.models import ProjectParseStatus
from eda_agent.historical_assets.module_check import ModuleMaturity, digest, spatial_facts
from eda_agent.historical_assets.module_review import apply_gaps, topology_review
from eda_agent.historical_assets.project_parser import MinedProject, parse_epro2_payload
from eda_agent.historical_assets.storage import ensure_safe_name
from eda_agent.pcb_organizer.generic_board import world_bbox

from .historical_source import historical_board

_MASTER = "master.cbb.epro2"
_CARD = "module_card.json"
_INTEGRITY = "integrity.sha256"
_SCHEMA = "standalone_module_v1"


def _bom(
    project: MinedProject, selected: set[str], anchor: str, aliases: dict[str, str]
) -> list[dict[str, Any]]:
    parts = project.component_by_uid()
    rows = []
    for uid in sorted(selected):
        part = parts[uid]
        default = part.device_attributes.get("Footprint")
        if not part.footprint_uuid or part.attributes.get("Footprint") != part.footprint_uuid:
            raise ValueError(f"图板实例封装引用不一致 {part.designator}")
        rows.append(
            dict(
                uid=uid,
                designator=part.designator,
                value=part.value,
                mpn=part.mpn,
                device_uuid=part.device_uuid,
                symbol_uuid=part.symbol_uuid,
                footprint_uuid=part.footprint_uuid,
                device_footprint_uuid=default,
                footprint_override=bool(default and default != part.footprint_uuid),
                role="核心锚点" if uid == anchor else (part.device_tags or ("外围器件",))[-1],
                pin_nets={p.number: aliases.get(p.net, p.net) for p in part.pads},
            )
        )
    return rows


def _pins(bom: list[dict[str, Any]], name: str) -> list[dict[str, str]]:
    return [
        dict(uid=row["uid"], designator=row["designator"], number=number)
        for row in bom
        for number, net in sorted(row["pin_nets"].items())
        if net == name
    ]


def _ports(
    project: MinedProject,
    check: dict[str, Any],
    bom: list[dict[str, Any]],
    aliases: dict[str, str],
) -> list[dict[str, Any]]:
    parts = project.component_by_uid()
    ports = []
    scope = check["schematic_ownership"]
    for net in scope["networks"]:
        if not net["boundary"]:
            continue
        source = net["net"]
        name = aliases.get(source, source)
        pins = _pins(bom, name)
        types = {parts[p["uid"]].pin_type_by_number().get(p["number"], "").upper() for p in pins}
        direction = (
            {
                "IN": "INPUT",
                "INPUT": "INPUT",
                "OUT": "OUTPUT",
                "OUTPUT": "OUTPUT",
                "BIDIR": "BIDIRECTIONAL",
                "POWER_OUT": "OUTPUT",
            }.get(next(iter(types)), "UNKNOWN")
            if len(types) == 1
            else "UNKNOWN"
        )
        # 换入件已属母版，换出件只保留在相应源网的外部端点披露中。
        pending = set(net["external_pending_uids"])
        for row in check["rebind_decisions"]:
            pending.discard(row["adopted_uid"])
            uid = row["replaced_uid"]
            if uid in scope["pending_uids"] and source in parts[uid].nets():
                pending.add(uid)
        ports.append(
            dict(
                name=name,
                source_net=source,
                direction=direction,
                power_domain=source if net["net_class"] in ("POWER", "GROUND") else None,
                net_class=net["net_class"],
                pins=pins,
                external_pending_uids=sorted(pending),
            )
        )
    ports.sort(key=lambda p: p["name"])
    for index, port in enumerate(ports, 1):
        port["symbol_pin_number"] = str(index)
    return ports


def build_card(
    project: MinedProject,
    check: dict[str, Any],
    bundle: cbb_archive.ExtractedCbbBundle,
    *,
    summary: str,
    applicable_conditions: list[str],
    revision: int,
    aliases: dict[str, str],
    user_validation_note: str | None,
) -> dict[str, Any]:
    selected = set(check["effective_members"].values())
    anchor = check["selection"]["anchor"]
    bom = _bom(project, selected, anchor, aliases)
    layout = spatial_facts(project, selected, anchor, check["selection"]["far_threshold_mil"])
    layout["bbox_mil"] = bundle.manifest["pcb_relative_bbox_mil"]
    ports = _ports(project, check, bom, aliases)
    private = sorted(check["schematic_ownership"]["private_nets"])
    if (
        bundle.manifest["module_symbol_ports"] != [p["name"] for p in ports]
        or bundle.manifest["private_nets"] != private
    ):
        raise ValueError("母版裁切边界与源网表不一致")
    return dict(
        schema=_SCHEMA,
        module_id=check["module_id"],
        name=bundle.cbb_name,
        revision=revision,
        summary=summary,
        applicable_conditions=applicable_conditions,
        ports=ports,
        private_nets=private,
        components=bom,
        function_completeness=check["function_completeness"],
        pcb_layout=layout,
        module_symbol_uuid=bundle.manifest["module_symbol_uuid"],
        cbb_uuid=bundle.cbb_uuid,
        rebind_decisions=check["rebind_decisions"],
        provenance=dict(
            **check["binding"],
            source_project=project.name,
            extractor_version="standalone-v1",
            selection=check["selection"],
            rebind_evidence=[
                row
                for row in check["equivalence_candidates"]
                if any(
                    row["adopted_uid"] == d["adopted_uid"]
                    and row["replaced_uid"] == d["replaced_uid"]
                    for d in check["rebind_decisions"]
                )
            ],
        ),
        maturity=ModuleMaturity.PACKABLE.value,
        user_validation_note=user_validation_note,
        electrically_verified=False,
        master_cbb_sha256=bundle.archive_sha256,
    )


def _read_bbox(board: dict[str, Any], layout: dict[str, Any]) -> dict[str, float]:
    """按母版实际封装重算锚点外框，防止只验证器件中心而遗漏外形漂移。"""
    poses = {p["uid"]: p for p in layout["members"]}
    corners = []
    for row in board["components"]:
        pose = poses[row["uid"]]
        box = row["bbox"]
        if row["side"] == "Bottom":
            box = [box[0], -box[3], box[2], -box[1]]
        corners.append(world_bbox(box, pose["dx_mil"], pose["dy_mil"], row["ang"] % 360))
    xs, ys, xe, ye = zip(*corners, strict=True)
    left, bottom, right, top = min(xs), min(ys), max(xe), max(ye)
    return dict(
        min_x=round(left, 2),
        min_y=round(bottom, 2),
        max_x=round(right, 2),
        max_y=round(top, 2),
        width=round(right - left, 2),
        height=round(top - bottom, 2),
    )


def verify_master(
    payload: bytes, card: dict[str, Any], *, review: dict[str, Any] | None = None
) -> dict[str, Any]:
    """同一套断源检查用于发布前的内存归档和读库后的实际归档。"""
    if hashlib.sha256(payload).hexdigest() != card["master_cbb_sha256"]:
        raise ValueError("母版 master_cbb_sha256 不一致")
    snapshot = inspect_export(payload, max_bytes=64 << 20)
    symbol, names = cbb_archive.module_symbol_identity(snapshot)
    project = parse_epro2_payload(payload, path=_MASTER)
    layout = card["pcb_layout"]
    selected = set(project.component_by_uid())
    anchor = layout["anchor_uid"]
    bom = _bom(project, selected, anchor, {})
    if (
        project.parse_status != ProjectParseStatus.OK
        or project.extras["project2"].get("cbb_project") is not True
        or project.name != card["name"]
        or symbol != card["module_symbol_uuid"]
        or names != [p["name"] for p in card["ports"]]
        or any(p["symbol_pin_number"] != str(i) for i, p in enumerate(card["ports"], 1))
        or bom != card["components"]
        or anchor not in selected
        or spatial_facts(project, selected, anchor, layout["far_threshold_mil"])
        != {k: v for k, v in layout.items() if k != "bbox_mil"}
    ):
        raise ValueError("母版器件、库引用、模块符号或相对位姿与卡片不符")
    board = historical_board(snapshot, archive_sha256=project.sha256, project_name=project.name)
    if _read_bbox(board, layout) != layout["bbox_mil"]:
        raise ValueError("母版封装相对外框与卡片不符")
    expected = {(p["designator"], num): net for p in bom for num, net in p["pin_nets"].items()}
    private = set(card["private_nets"])
    if (
        set(names) & private
        or (set(expected.values()) - {""}) != set(names) | private
        or any(not p["pins"] or p["pins"] != _pins(bom, p["name"]) for p in card["ports"])
    ):
        raise ValueError("端口关联引脚或内部网络与母版不符")
    rows = verify_pin_groups(cbb_archive.schematic_pin_connections(payload), expected, private)
    if "function_completeness" in card or review is not None:
        actual = topology_review(project, selected, anchor, set(names))
        saved = card.get("function_completeness")
        if "function_completeness" in card:
            if (
                not isinstance(saved, dict)
                or saved.get("anchor_uid") != anchor
                or saved.get("member_uids") != sorted(selected)
                or saved.get("electrically_verified") is not False
                or not isinstance(saved.get("source_gaps"), list)
                or any(
                    saved.get(k) != v
                    for k, v in apply_gaps(
                        actual.model_dump(mode="json"), saved["source_gaps"]
                    ).items()
                )
                or bool(saved.get("omitted_uids")) != ("omitted_members" in saved["source_gaps"])
                or (saved.get("ownership_unconfirmed") and "ownership" not in saved["source_gaps"])
                or saved.get("complete_for_reuse")
                is not (actual.complete and not saved["source_gaps"])
            ):
                raise ValueError("母版功能完整性与实际成员、锚点或逐脚复算结果不一致")
            if review is not None:
                review.update(saved)
        elif review is not None:
            # 旧卡仍按原始摘要验证。脱源只能重算内部拓扑，无法恢复原板的真实选区边界。
            review.update(
                apply_gaps(actual.model_dump(mode="json"), ["legacy_scope"]),
                anchor_uid=anchor,
                member_uids=sorted(selected),
            )
    return dict(
        pin_count=len(rows),
        pad_count=sum(len(x.pads) for x in project.components),
        counts=dict(Counter(r["kind"] for r in rows)),
        topology_only_nets=sorted({r["net"] for r in rows if r["kind"] == "同页同组"}),
    )


def _directory(root: Path, module_id: str) -> Path:
    name = ensure_safe_name(module_id)
    path = root.resolve() / "standalone_modules" / name
    if (
        path.resolve() != path
        or path.is_symlink()
        or path.parent.is_symlink()
        or name.endswith(".")
        or name.strip() != name
        or path.is_reserved()
    ):
        raise ValueError("非法或重定向的母版目录")
    return path


def _versions(folder: Path) -> list[int]:
    if not folder.is_dir():
        return []
    return sorted(int(p.name) for p in folder.iterdir() if re.fullmatch(r"[1-9][0-9]*", p.name))


def _integrity(payload: bytes, raw: bytes) -> bytes:
    return "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n"
        for name, data in ((_MASTER, payload), (_CARD, raw))
    ).encode()


def publish(root: Path, card: dict[str, Any], payload: bytes, recheck: Callable[[], None]) -> None:
    folder = _directory(root, card["module_id"])
    revision = card["revision"]
    if type(revision) is not int or revision < 1:
        raise ValueError("母版版本必须是正整数")
    target = folder / str(revision)
    if target.exists() or target.is_symlink():
        raise ValueError("母版版本已占用，禁止覆盖")
    card["readback"] = verify_master(payload, card)
    card["card_digest"] = digest(card)
    raw = (json.dumps(card, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
    recheck()
    folder.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder, prefix=".packing-") as staging:
        stage = Path(staging)
        (stage / _MASTER).write_bytes(payload)
        (stage / _CARD).write_bytes(raw)
        (stage / _INTEGRITY).write_bytes(_integrity(payload, raw))
        recheck()
        if _directory(root, card["module_id"]) != folder or target.exists() or target.is_symlink():
            raise ValueError("发布期间母版目标变化或已占用")
        stage.rename(target)


def load_package(root: Path, module_id: str, revision: int | None = None) -> dict[str, Any]:
    return load_master_package(root, module_id, revision)[1]


def load_master_package(
    root: Path,
    module_id: str,
    revision: int | None = None,
    *,
    review: dict[str, Any] | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """将完整性校验用过的同一份字节交给派生器，避免再次打开路径。"""
    folder = _directory(root, module_id)
    if revision is None:
        revision = max(_versions(folder), default=0)
    if type(revision) is not int or revision < 1:
        raise ValueError("未找到有效母版版本")
    target = folder / str(revision)
    files = [target / name for name in (_MASTER, _CARD, _INTEGRITY)]
    if (
        target.resolve() != target
        or target.is_symlink()
        or any(p.is_symlink() or not p.is_file() for p in files)
    ):
        raise ValueError("母版包缺失或存在重定向")
    payload, raw, record = (p.read_bytes() for p in files)
    if record != _integrity(payload, raw):
        raise ValueError("母版 integrity.sha256 校验失败")
    card = json.loads(raw)
    if (
        not isinstance(card, dict)
        or card.get("schema") != _SCHEMA
        or card.get("module_id") != module_id
        or card.get("revision") != revision
        or card.get("card_digest") != digest({k: v for k, v in card.items() if k != "card_digest"})
    ):
        raise ValueError("母版描述卡身份或 card_digest 校验失败")
    if verify_master(payload, card, review=review) != card["readback"]:
        raise ValueError("母版回读证据与卡片不一致")
    return payload, card


def _project_origin(card: dict[str, Any], receipt_id: str, instance_id: str) -> dict[str, Any]:
    """只接受已重开验收的工程库实例。比较图板实读与母版相对姿态，不从展示名猜来源。"""
    from eda_agent.pcb_organizer.generic_board import rot_pt

    from .cbb_executor import _standalone_plan
    from .historical_source import read_layout_board
    from .stage1_ledger import ROOT, ExecutionJournal

    state = ExecutionJournal(readonly=True).inspect(receipt_id)
    if state["frozen"] or state["state"] not in {
        "COMPLETED_LAYOUT_VERIFIED_UNROUTED",
        "COMPLETED_VERIFIED_REOPENED",
    }:
        raise ValueError("工程库实例未完成重开验收或已冻结")
    history = state["history"]
    approval = history["reserved"]
    receipt = history[state["state"]]["receipt"]
    if (
        approval["kind"] != "cbb"
        or not approval["standalone"]
        or instance_id not in approval["library_sources"]
    ):
        raise ValueError("回执不含所选脱源实例")
    path = Path(approval["library_sources"][instance_id]).with_name("cbb_instantiation_plan.json")
    if not path.is_relative_to(ROOT / ".work/evidence") or path.resolve() != path:
        raise ValueError("工程库来源计划路径不可信")
    plan = _standalone_plan(path)
    (item,) = (p for p in plan.instances if p.instance_id == instance_id)
    receiver = receipt["receiver"]
    (placed,) = (r for r in receipt["placed_instances"] if r["instance_id"] == instance_id)
    if (
        not plan.local_path
        or plan.digest() != approval["plan_hash"]
        or receipt["plan_digest"] != plan.digest()
        or placed["landing_library_uuid"] not in {"project", receiver["project_uuid"]}
        or item.module_id != card["module_id"]
        or item.revision != card["revision"]
        or item.master_cbb_sha256 != card["master_cbb_sha256"]
        or any(m.get("selection_pending") for m in item.members)
    ):
        raise ValueError("工程库实例与母版版本不一致")
    details = [
        r for r in receipt["verification"]["component_details"] if r["instance_id"] == instance_id
    ]
    index = Path(receiver["local_project_path"])
    if (
        not index.is_relative_to(ROOT / ".work")
        or index.resolve() != index
        or index != Path(plan.local_path)
        or index.suffix.lower() != ".eprj3"
    ):
        raise ValueError("工程库不在原登记位置")
    board = read_layout_board(index)
    current = {p["uid"]: p for p in board["components"]}
    if (
        len(current) != len(board["components"])
        or board["pcb_doc_uuid"] != receiver["pcb_doc_uuid"]
    ):
        raise ValueError("工程库主板或成员身份不唯一")
    poses = {}
    for row in details:
        part = current[row["live_unique_id"]]
        at = [part["x"], part["y"], part["ang"] % 360, part["layer"]]
        px, py, angle, layer = row["reopened_pose"]
        if (
            not part["fp_verified"]
            or part.get("fp_reference_conflict")
            or part["des"] != row["live_designator"]
            or part["pin_nets"] != row["reopened_pin_nets"]
            or at != [px, py, angle % 360, layer]
        ):
            raise ValueError("工程库现场与重开时的封装、位姿或接网不符")
        poses[row["historical_unique_id"]] = at
    layout = card["pcb_layout"]
    if len(poses) != len(details) or len(poses) != len(layout["members"]):
        raise ValueError("重开成员无法唯一映射")
    x, y, _, _ = poses[layout["anchor_uid"]]
    for member in layout["members"]:
        px, py, angle, layer = poses[member["uid"]]
        dx, dy = rot_pt(px - x, py - y, -item.group_rotation_deg)
        if (
            layer != (1 if member["side"] == "Top" else 2)
            or math.dist((dx, dy), (member["dx_mil"], member["dy_mil"])) > 0.0002
            or abs(math.remainder(angle - member["angle_deg"] - item.group_rotation_deg, 360))
            > 0.0001
        ):
            raise ValueError("工程库重开相对布局不等于母版")
    return dict(
        receipt_id=receipt_id,
        instance_id=instance_id,
        project=receiver["friendly_name"],
        cbb_uuid=placed["cbb_uuid"],
        cbb_name=placed["cbb_name"],
        reopened_sha256=receipt["reopened_archive_sha256"],
    )


def link_project(
    root: Path,
    module_id: str,
    revision: int,
    receipt_id: str,
    instance_id: str,
    *,
    register_visible: bool = False,
) -> dict[str, Any]:
    """来源关联和本机工程列表登记分开核验，重入不会覆盖母版或重新建库。"""
    card = load_package(root, module_id, revision)
    origin = _project_origin(card, receipt_id, instance_id)
    path = _directory(root, module_id) / f"origin-{revision}.json"
    if path.exists():
        if (
            path.resolve(strict=True) != path
            or path.stat().st_size > 16384
            or json.loads(path.read_bytes()) != origin
        ):
            raise ValueError("已登记其他来源，禁止覆盖")
    else:
        with path.open("x", encoding="utf-8") as stream:
            json.dump(origin, stream, ensure_ascii=False, indent=2)
    if register_visible:
        from .catalog_registration import register
        from .stage1_ledger import ExecutionJournal

        prior = ExecutionJournal(readonly=True).inspect(receipt_id)["history"]
        if (
            prior["bound"]["local_mode"] == "HALF_OFFLINE"
            and not prior["reserved"]["baseline"]["preexisting_components"]
        ):
            return dict(origin, registration=register(root, module_id, revision))
    return origin


def _display_origin(origin: dict[str, Any], card: dict[str, Any]) -> dict[str, Any]:
    """原始关联保留作审计。分离后的查找结果不再给出已删除的工程内符号。"""
    from .stage1_ledger import VERIFIED, ExecutionJournal

    journal = ExecutionJournal(readonly=True)
    bound = journal.inspect(origin["receipt_id"])["history"]["bound"]
    current = journal.latest_workspace(bound["project_uuid"])
    if current["state"] in VERIFIED:
        base = current["history"]["reserved"]["baseline"]
        detached = base.get("catalog", {}).get("detach")
        if detached:
            master = detached["master"]
            if (
                master["origin_receipt"] != origin["receipt_id"]
                or master["sha256"] != card["master_cbb_sha256"]
            ):
                raise ValueError("原库分离记录与母版不一致")
            return dict(
                project=origin["project"],
                receipt_id=current["receipt_id"],
                definition_detached=True,
                layout_source="STANDALONE_MASTER",
                master_sha256=master["sha256"],
            )
    return origin


def layout_templates(
    root: Path,
    materials: set[tuple[str, str]],
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """本地库只查最新版本。卡片初筛不授信，命中后验包、断源重算并提取同份字节的几何。"""
    parent = root.resolve() / "standalone_modules"
    if parent.resolve() != parent or parent.is_symlink():
        raise ValueError("非法的母版库路径")
    cards: list[dict[str, Any]] = []
    rejected: list[dict[str, str]] = []
    if not parent.is_dir():
        return cards, rejected
    for folder in sorted(parent.iterdir()):
        try:
            checked = _directory(root, folder.name)
            latest = max(_versions(checked), default=0)
            if not latest:
                continue
            path = checked / str(latest) / _CARD
            if path.resolve() != path or path.is_symlink() or path.stat().st_size > 4 << 20:
                raise ValueError("卡片路径或大小异常")
            meta = json.loads(path.read_bytes())
            anchor = meta["pcb_layout"]["anchor_uid"]
            (core,) = (p for p in meta["components"] if p["uid"] == anchor)
            mpn, value = core.get("mpn"), core.get("value") or ""
            if len(meta["components"]) < 2 or not any(
                (not mpn or mpn == m) and value == v for m, v in materials
            ):
                continue
            review: dict[str, Any] = {}
            raw, card = load_master_package(root, folder.name, latest, review=review)
            if review.get("complete_for_reuse") is not True:
                rejected.append(dict(module_id=folder.name, reason="结构完整性或原始归属待核"))
                continue
            board = historical_board(
                inspect_export(raw, max_bytes=64 << 20),
                archive_sha256=card["master_cbb_sha256"],
                project_name=card["name"],
            )
            link = checked / f"origin-{latest}.json"
            if link.is_symlink() or link.resolve() != link:
                raise ValueError("来源索引路径异常")
            if link.exists():
                if link.stat().st_size > 16384:
                    raise ValueError("来源索引过大")
                origin = json.loads(link.read_bytes())
                if origin != _project_origin(card, origin["receipt_id"], origin["instance_id"]):
                    raise ValueError("工程库来源变更，保留独立布局")
                card = dict(card, project_origin=_display_origin(origin, card))
            cards.append(dict(card, master_board=board))
        except (
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            OSError,
            RecursionError,
            IndexError,
            RuntimeError,
            BadZipFile,
            sqlite3.Error,
        ):
            rejected.append(dict(module_id=folder.name, reason="最新母版无法核验，未回退旧版"))
    return cards, rejected


def list_packages(root: Path) -> list[dict[str, Any]]:
    parent = root.resolve() / "standalone_modules"
    if parent.resolve() != parent or parent.is_symlink():
        raise ValueError("非法的母版库路径")
    if not parent.is_dir():
        return []
    return [
        load_package(root, folder.name, revision)
        for folder in sorted(parent.iterdir())
        for revision in _versions(_directory(root, folder.name))
    ]
