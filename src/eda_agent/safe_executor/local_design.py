"""复用既有电路树、历史布局、几何检查及预览。读本次会话的冻结数据。"""

from __future__ import annotations

import re
import time
from hashlib import sha256
from pathlib import Path
from typing import Any

from eda_agent.eda_adapter import online_project as projects
from eda_agent.historical_assets.project_parser import parse_layout_board
from eda_agent.historical_assets.project_reader import read_graph
from eda_agent.module_engine.context_rules import build_dynamic_context
from eda_agent.module_engine.manual_sources import ManualIndex
from eda_agent.pcb_organizer import history_layout, history_match, initial_layout
from eda_agent.pcb_organizer.generic_board import layout_geometry, measure_pad_distances
from eda_agent.pcb_organizer.layout_preflight import writable
from eda_agent.pcb_organizer.layout_preview import render_layout_preview_svg

from .historical_source import _meta, folder_snapshot
from .local_skill import Row, get, put
from .stage1_ledger import digest


def _extract_subcircuits(sheet: Any, parts: list[Row]) -> list[Row]:
    """区分同页不同小电路（按原生 GROUP 分组），同一来源去重。"""
    if not parts:
        return []
    group_titles = {
        r.local_id: str(r.data.get("title") or "").strip()
        for r in sheet.document.records
        if r.kind == "GROUP"
    }
    by_group: dict[str, list[Row]] = {}
    uid_to_group = {
        p.uid: str(p.source.data.get("groupId") or "") for p in sheet.instances if p.designator
    }
    for part in parts:
        gid = uid_to_group.get(str(part.get("uid") or ""), "")
        if gid and gid in group_titles:
            by_group.setdefault(gid, []).append(part)
    if len(by_group) <= 1:
        return []
    subcircuits: list[Row] = []
    for gid in sorted(by_group):
        members = by_group[gid]
        subcircuits.append(
            dict(
                subcircuit_id=digest([sheet.document.uuid, gid, [m["uid"] for m in members]]),
                group_id=gid,
                title=group_titles.get(gid) or gid,
                parts=members,
                designators=sorted(str(m["des"]) for m in members),
            )
        )
    return subcircuits


def refresh(home: Path, note: Row | None = None) -> Row:
    from .local_bindings import bound_library, library_index_file, library_notes_file

    marker = bound_library(home)
    path = Path(marker["index"])
    snap = folder_snapshot(path)
    doc = get(path)
    if doc["owner_uuid"] != marker["account"] or not set(marker["boards"]) <= set(
        doc["profile"]["boards"]
    ):
        raise ValueError("历史库身份变化")
    notes = library_notes_file(home, marker)
    notes_data: Row = get(notes) if notes.exists() else {}
    rows: list[Row] = []
    profile = doc["profile"]
    definitions = {
        s["title"] for s in profile.get("blockSymbols", {}).values() if s.get("docType") == 17
    }
    pages = {p.page: profile["boards"][p.board]["title"] for p in snap.owners if p.board}
    seen_pages: set[str] = set()
    for sheet in snap.sheets:
        page = sheet.document.uuid
        if page in seen_pages:
            continue
        seen_pages.add(page)
        parts = [
            dict(
                des=p.designator,
                uid=p.uid,
                symbol=p.symbol,
                attrs={
                    str(a.data["key"]): a.data.get("value") for a in p.attributes if "key" in a.data
                },
            )
            for p in sheet.instances
            if p.designator
        ]
        # 空白图页（既无器件也无连线组）不能算模块。
        if not parts and not sheet.groups:
            continue
        nets = [dict(net=g.net, segments=len(g.segments)) for g in sheet.groups]
        revision = digest(
            [page, parts, nets, [r.content_hash.hex() for r in sheet.document.records]]
        )
        if note and note["revision"] == revision:
            notes_data[revision] = dict(
                user=note["description"],
                inference=note.get("inference", ""),
                observations=note.get("observations", []),
                conditions=note.get("conditions", []),
                verified_state=note.get("verified_state", "unverified"),
                source=revision,
            )
            put(notes, notes_data)
        desc = notes_data.get(revision)
        name = pages.get(page)
        grouped = {p.source.data.get("groupId") for p in sheet.instances if p.designator}
        group_names = [
            r.data.get("title")
            for r in sheet.document.records
            if r.kind == "GROUP" and r.local_id in grouped
        ]
        subcircuits = _extract_subcircuits(sheet, parts)
        rows.append(
            dict(
                library_id=marker["library_id"],
                library_name=marker["name"],
                board=name,
                definition=name in definitions,
                groups=group_names,
                subcircuits=subcircuits,
                page=page,
                title=_meta(sheet.document)["title"],
                revision=revision,
                parts=parts,
                nets=nets,
                usage=desc.get("user") if isinstance(desc, dict) else desc,
                experience=desc if isinstance(desc, dict) else dict(user=desc),
                layout=False,
                question=None
                if desc is not None
                else "这页小电路用于什么负载或场景？有什么选型、打板经验或注意事项？可以跳过。",
            )
        )
    if note and note["revision"] not in {r["revision"] for r in rows}:
        raise ValueError("模块已变化，请重新读取")

    def devices(row: Row) -> list[str]:
        return sorted(str(p["attrs"].get("Device")) for p in row["parts"])

    from .local_library import definition_layouts

    layouts = definition_layouts(path, profile)
    for item in rows:
        if item["definition"]:
            layout = layouts.get(item["board"])
            if layout and set(layout["positions"]) == {part["uid"] for part in item["parts"]}:
                item["layout"] = True
                item["native_layout"] = layout
            host = [
                r
                for r in rows
                if not r["definition"]
                and devices(r) == devices(item)
                and any(g and g.startswith(item["board"] + "_") for g in r["groups"])
            ]
            if len(host) == 1:
                item["instance_page"] = host[0]["page"]
                item["question"] = None
    info = dict(
        library_id=marker["library_id"],
        library_name=marker["name"],
        source=str(path),
        version=snap.archive_sha256,
        modules=rows,
    )
    put(library_index_file(home, marker), info)
    put(home / "index.json", info)
    return info


def poses(board: Row) -> dict[str, tuple[float, float, float]]:
    return {p["des"]: (p["x"], p["y"], p["ang"]) for p in board["components"]}


def measures(board: Row, at: Row, pairs: list[str]) -> list[Row]:
    pads = {
        p["des"] + "." + str(q["num"]): q["net"] for p in board["components"] for q in p["pads"]
    }
    rows = measure_pad_distances(board, at, pairs)
    for r in rows:
        left, right = r["query"].split(":")
        if not pads[left] or pads[left] != pads[right]:
            raise ValueError("指定的两个焊盘未接同一网络")
        r["net"] = pads[left]
    return rows


def record(home: Path, key: str) -> Path:
    path = (home / "runs" / key).resolve(strict=True)
    if path.parent != home / "runs" or path.name != key:
        raise ValueError("无效记录号")
    return path


def _page_identity(part: Row) -> tuple[str, str, str]:
    attrs = part.get("attrs") or {}
    mpn = attrs.get("Manufacturer Part") or attrs.get("LCSC Part Name") or ""
    value = attrs.get("Value") or ""
    footprint = attrs.get("Supplier Footprint") or ""
    return str(mpn).strip(), str(value).strip(), str(footprint).strip()


def _target_identity(part: Row) -> tuple[str, str, str]:
    identity = part.get("part_identity") or {}
    mpn = (identity.get("Manufacturer Part") or [""])[0] or part.get("mpn") or ""
    value = part.get("val") or ""
    footprint = (identity.get("Supplier Footprint") or [""])[0] or ""
    return str(mpn).strip(), str(value).strip(), str(footprint).strip()


def library_references(index: Row, board: Row) -> list[Row]:
    """把绑定库里的原生布局页面接成可核对的参考，而不是伪装成精确卡片。

    只有页面布局和当前板的 UID 同时可核对，或位号与完整物料身份一致时，
    才给出参考。缺少用途说明不阻断；缺少独立逐脚拓扑证据时不标 MATCHED。
    """
    by_uid = {part["uid"]: part for part in board["components"]}
    by_des = {part["des"]: part for part in board["components"]}
    results = []
    for module in index.get("modules", []):
        native = module.get("native_layout") or {}
        positions = native.get("positions") or {}
        parts = module.get("parts") or []
        if not module.get("layout") or len(parts) < 2:
            continue
        if set(positions) != {part["uid"] for part in parts}:
            continue
        mapping: dict[str, str] = {}
        basis = ""
        if all(part["uid"] in by_uid for part in parts):
            mapping = {part["des"]: by_uid[part["uid"]]["des"] for part in parts}
            basis = "UID"
        else:
            candidates: dict[str, list[Row]] = {}
            for part in parts:
                page_mpn, page_value, page_fp = _page_identity(part)
                if not (page_mpn or page_value or page_fp):
                    candidates[part["des"]] = []
                    continue
                matches = []
                for target in board["components"]:
                    mpn, value, footprint = _target_identity(target)
                    if (
                        (page_mpn and mpn == page_mpn or not page_mpn)
                        and (page_value and value == page_value or not page_value)
                        and (page_fp and footprint == page_fp or not page_fp)
                    ):
                        matches.append(target)
                candidates[part["des"]] = matches
            if all(len(rows) == 1 for rows in candidates.values()):
                mapping = {des: rows[0]["des"] for des, rows in candidates.items()}
                if len(set(mapping.values())) == len(parts):
                    basis = "位号与完整物料身份"
        if not mapping or set(mapping) != {part["des"] for part in parts}:
            continue
        confirmed, unverified = [], []
        mismatch = False
        for part in parts:
            target = by_uid.get(part["uid"]) if basis == "UID" else by_des.get(mapping[part["des"]])
            if target is None or target["des"] != mapping[part["des"]]:
                mismatch = True
                break
            page_mpn, page_value, page_fp = _page_identity(part)
            mpn, value, footprint = _target_identity(target)
            if (
                (page_mpn and page_mpn != mpn)
                or (page_value and page_value != value)
                or (page_fp and page_fp != footprint)
            ):
                mismatch = True
                break
            if page_mpn or page_value or page_fp:
                confirmed.append(part["des"])
            else:
                unverified.append(part["des"])
        if mismatch:
            continue
        members = sorted(mapping.values())
        anchor_part = max(
            parts,
            key=lambda part: (
                len(by_uid.get(part["uid"], by_des.get(mapping[part["des"]], {})).get("pads", []))
                if basis == "UID"
                else len(by_des.get(mapping[part["des"]], {}).get("pads", [])),
                part["des"],
            ),
        )
        anchor = mapping[anchor_part["des"]]
        anchor_pos = positions[anchor_part["uid"]]
        relative = {
            mapping[part["des"]]: [
                round(positions[part["uid"]][1] - anchor_pos[1], 4),
                round(positions[part["uid"]][2] - anchor_pos[2], 4),
                round((positions[part["uid"]][3] - anchor_pos[3]) % 360, 4),
            ]
            for part in parts
        }
        results.append(
            dict(
                status="REFERENCE",
                basis=basis,
                module_id=f"library:{module['revision']}",
                revision=module["revision"],
                name=module.get("board"),
                page=module.get("page"),
                anchor=anchor,
                mapping=mapping,
                members=members,
                relative=relative,
                layout=native,
                identity=dict(confirmed=confirmed, unverified=unverified),
                reason=(
                    "绑定库中的原生页面与目标存在同源布局；"
                    "缺少独立逐脚拓扑核验，只能作为布局参考，不能当作精确卡片自动应用。"
                    "缺少用途说明不阻断本次参考检索。"
                ),
            )
        )
    return results


def search(home: Path, run: Path, path: Path, board: Row) -> tuple[Row, dict[str, Row]]:
    from .local_bindings import bound_library, library_assets_root

    graph = read_graph(path)
    try:
        index = refresh(home)
        try:
            marker = bound_library(home)
            assets_dir = library_assets_root(home, marker)
        except ValueError:
            marker = {}
            assets_dir = home / "assets"
        excluded: set[tuple[str, int]] = set()
        if marker and (assets_dir / "card_notes").is_dir():
            from .catalog_notes import visible_index
            from .module_catalog import list_cards

            index, _, excluded = visible_index(index, list_cards(home, include_trashed=True))
        if excluded:
            history, cards = history_layout.discover(assets_dir, board, graph, excluded=excluded)
        else:
            history, cards = history_layout.discover(assets_dir, board, graph)
        if marker.get("library_id"):
            history["library_id"] = marker["library_id"]
            history["library_name"] = marker.get("name")
        history["pages"] = [
            {
                k: p.get(k)
                for k in (
                    "board",
                    "title",
                    "revision",
                    "usage",
                    "experience",
                    "question",
                    "native_layout",
                    "subcircuits",
                )
            }
            for p in index["modules"]
        ]
        references = library_references(index, board)
        if references:
            history["references"] = references
            if history["status"] == "NO_MATCH":
                history["status"] = "REFERENCE"
                history["reason"] = (
                    "本地母版卡无精确匹配；绑定库存在同源布局参考，需人工确认后才能采用"
                )
        if not index["modules"] and history["status"] == "NO_MATCH":
            history["status"] = "EMPTY_LIBRARY"
            history["reason"] = "当前绑定的历史模块库为空，可直接独立设计"
        history["library_version"] = index["version"]
    except (OSError, ValueError, KeyError) as exc:
        history, cards = dict(status="UNAVAILABLE", reason=str(exc), matches=[]), {}
    put(run / "search.json", history)
    return history, cards


def _tokens(query: str) -> list[str]:
    return [tok.casefold() for tok in re.split(r"[\s,，;；/|+]+", query.strip()) if tok.strip()]


def _evaluate_conditions(
    candidate_text: str,
    recorded_conditions: list[str],
    required: Row | None,
    *,
    has_topology_proof: bool,
) -> tuple[str, list[str], list[str]]:
    """根据实际工况、资料边界与拓扑证据判定复用级别，绝不凭“以前用过”判完全适用。"""
    reasons: list[str] = []
    gaps: list[str] = []
    if not required:
        if has_topology_proof:
            return (
                "PARTIAL_ADJUST",
                ["缺少本次目标工况输入，须核对原厂手册与实际供电/负载后再确认复用"],
                ["未提供本次工况上限"],
            )
        return (
            "REFERENCE_ONLY",
            ["缺少独立逐脚拓扑与工况核验，仅可作为电路参考"],
            ["未提供逐脚拓扑与本次工况"],
        )

    req_v = required.get("voltage_max_v")
    req_i = required.get("current_peak_a")
    # 仅从显式记录的适用工况/备注中解析电压电流上限，绝不把原理图普通网络名（如 5V/12V/3V3）误当器件耐压上限。
    recorded_text = " ".join(str(x) for x in recorded_conditions if str(x).strip())

    # 解析历史记录中显式写明的电压/电流上限（如 "12V"、"3.6A"、"max 24V"）
    volt_hits = [float(m) for m in re.findall(r"(\d+(?:\.\d+)?)\s*[Vv]\b", recorded_text)]
    curr_hits = [float(m) for m in re.findall(r"(\d+(?:\.\d+)?)\s*[Aa]\b", recorded_text)]

    incompatible = False
    needs_adjust = False
    if isinstance(req_v, (int, float)) and req_v > 0:
        if volt_hits:
            max_recorded_v = max(volt_hits)
            if req_v > max_recorded_v:
                incompatible = True
                reasons.append(f"目标最高电压 {req_v} V 超出历史记录电压 {max_recorded_v} V")
            else:
                reasons.append(
                    f"目标最高电压 {req_v} V 在历史记录电压 {max_recorded_v} V 范围内（仍须以原厂手册为准）"
                )
        else:
            gaps.append(f"历史记录未标明耐压上限，须按原厂手册核对 {req_v} V 工况")
    if isinstance(req_i, (int, float)) and req_i > 0:
        if curr_hits:
            max_recorded_i = max(curr_hits)
            if req_i > max_recorded_i:
                incompatible = True
                reasons.append(f"目标峰值/堵转电流 {req_i} A 超出历史记录电流 {max_recorded_i} A")
            else:
                reasons.append(
                    f"目标电流 {req_i} A 在历史记录 {max_recorded_i} A 范围内（仍须核对热与堵转时长）"
                )
        else:
            gaps.append(f"历史记录未标明电流/堵转上限，须按原厂手册核对 {req_i} A 及散热条件")

    if required.get("require_recalculation"):
        needs_adjust = True
        reasons.append("需按本次工况重算外围参数")

    if incompatible:
        return "INCOMPATIBLE", reasons, gaps
    if not has_topology_proof:
        return "REFERENCE_ONLY", reasons + ["仅有图页/料号线索，缺少逐脚拓扑证明，仅作参考"], gaps
    if gaps:
        return "INSUFFICIENT_EVIDENCE", reasons, gaps
    if needs_adjust:
        return "PARTIAL_ADJUST", reasons, gaps
    return "EXACT_MATCH", reasons, gaps


def _framed_capacitors(
    archive: Path, modules: list[Row], by_uid: dict[str, Row]
) -> dict[str, list[Row]]:
    """共享电源器件只能作为归属推断。仅补齐唯一带标题分区内的同轨两脚电容。"""
    from eda_agent.eda_adapter.cbb_sch_layout import _circuit
    from eda_agent.eda_adapter.schematic_frames import partition_frames
    from eda_agent.eda_adapter.schematic_organizer import _load_snapshot

    snap = _load_snapshot(archive)
    frames: dict[tuple[str, str], Row] = {}
    slots: dict[str, tuple[str, str]] = {}
    for sheet in snap.sheets:
        bounds = partition_frames(sheet)
        for inst in sheet.instances:
            if not inst.designator or not inst.uid or inst.uid not in by_uid:
                continue
            d = inst.source.data
            x = float(str(d["x"]))
            y = float(str(d["y"])) * (1 if d.get("yAxisDirection") == "up" else -1)
            hits = [f for f in bounds if f["x1"] < x < f["x2"] and f["y1"] < y < f["y2"]]
            if len(hits) == 1 and inst.designator == by_uid[inst.uid]["des"]:
                key = (sheet.document.uuid, hits[0]["id"])
                frames[key] = hits[0]
                slots[inst.uid] = key
    if not frames:
        return {}
    partitions = _circuit(snap, allow_dangling_line_groups=True).partitions()
    claimed: set[str] = set()
    owners: dict[tuple[str, str], list[Row]] = {}
    for mod in modules:
        ids = {u for group in mod.get("sub_groups", {}).values() for u in group}
        claimed.update(ids)
        for key in {slots[u] for u in ids if u in slots}:
            owners.setdefault(key, []).append(mod)

    def paired_nets(c: Row) -> set[str]:
        nets: set[str] = set()
        for pin, net in c["pin_nets"].items():
            if not net:
                continue
            info = partitions.get((c["des"], str(pin)))
            if not info or not info[1] or info[2] != (str(net).upper(),):
                return set()
            nets.add(str(net).upper())
        return nets

    extra: dict[str, list[Row]] = {}
    for uid, key in slots.items():
        if uid in claimed or len(owners.get(key, [])) != 1:
            continue
        mod = owners[key][0]
        core = {u for group in mod.get("sub_groups", {}).values() for u in group}
        if any(slots.get(u) != key for u in core):
            continue
        anchor = next(
            (by_uid[u] for u in core if by_uid[u]["des"] == mod.get("anchor_designator")), None
        )
        part = by_uid[uid]
        if not anchor or len(part.get("pin_nets", {})) != 2:
            continue
        if not re.fullmatch(r"\s*[0-9]+(?:\.[0-9]+)?\s*[fpnumµμ]?f\s*", str(part.get("val")), re.I):
            continue
        rails = mod.get("boundary_ports") or {}
        power = {str(v.get("net")).upper() for v in rails.get("POWER", [])}
        ground = {str(v.get("net")).upper() for v in rails.get("GROUND", [])}
        nets = paired_nets(part)
        if len(nets) != 2 or not (nets & power and nets & ground and nets <= paired_nets(anchor)):
            continue
        extra.setdefault(mod["module_id"], []).append(
            dict(
                uid=uid,
                designator=part["des"],
                value=part["val"],
                nets=sorted(nets),
                page=key[0],
                frame=key[1],
                title=frames[key]["title"],
                basis="同一独占分区内的两脚电容，图板逐脚同网且跨接锚点电源与地",
            )
        )
    return extra


def _inspect_explicit_source(source: Path, query: str, conditions: Row | None) -> Row:
    """第一优先级：从用户明确指定的历史工程 (.eprj3 / .epro2) 只读提取候选，不改绑、不入库。"""
    if not source.exists():
        return dict(
            status="SOURCE_UNAVAILABLE",
            source_priority="EXPLICIT_SOURCE",
            source=str(source),
            candidates=[],
            fallback="INDEPENDENT_DESIGN",
            reason=f"指定的历史工程不存在或不可访问：{source}",
        )
    resolved = source.resolve(strict=True)
    tokens = _tokens(query)
    candidates: list[Row] = []

    if resolved.suffix.lower() == ".epro2":
        try:
            board = parse_layout_board(resolved)
            ctx = build_dynamic_context(
                resolved,
                functional_tree=True,
                include_rules=False,
                manual_index=ManualIndex(version="eda-agent/manuals/v1", records=[]),
            )
        except Exception as exc:
            return dict(
                status="SOURCE_UNAVAILABLE",
                source_priority="EXPLICIT_SOURCE",
                source=str(resolved),
                candidates=[],
                fallback="INDEPENDENT_DESIGN",
                reason=f"指定的历史归档无法读取：{exc}",
            )
        from .connector_groups import connector_candidates

        candidates.extend(connector_candidates(board, query, resolved))
        uid_to_part = {p["uid"]: p for p in board.get("components", [])}
        try:
            supply_candidates = _framed_capacitors(resolved, ctx.get("modules", []), uid_to_part)
        except (ValueError, KeyError, TypeError, OSError):
            # 原理图证据不完整时，仅返回原有拓扑候选，不凭位号或距离猜测。
            supply_candidates = {}
        for mod in ctx.get("modules", []):
            anchor = mod.get("anchor_designator") or ""
            member_uids = [u for ids in mod.get("sub_groups", {}).values() for u in ids]
            members = [uid_to_part[u] for u in member_uids if u in uid_to_part]
            core_members = sorted(m["des"] for m in members)
            extras = supply_candidates.get(str(mod.get("module_id")), [])
            members.extend(uid_to_part[e["uid"]] for e in extras)
            mpns = sorted({str(m.get("mpn") or "") for m in members if m.get("mpn")})
            packages = sorted(
                {
                    str((m.get("part_identity") or {}).get("Supplier Footprint", [""])[0])
                    for m in members
                    if (m.get("part_identity") or {}).get("Supplier Footprint")
                }
            )
            hint = str(mod.get("function_evidence", {}).get("hint") or "")
            ports = {
                role: [item.get("net") for item in items]
                for role, items in (mod.get("boundary_ports") or {}).items()
            }
            searchable = " ".join(
                [
                    str(mod.get("module_id") or ""),
                    anchor,
                    hint,
                    " ".join(mpns),
                    " ".join(packages),
                    " ".join(m["des"] for m in members),
                    " ".join(str(n) for nets in ports.values() for n in nets if n),
                ]
            ).casefold()
            matched_tokens = [t for t in tokens if t in searchable]
            if tokens and not matched_tokens:
                continue
            suitability, reasons, gaps = _evaluate_conditions(
                searchable, [], conditions, has_topology_proof=bool(members and ports)
            )
            candidates.append(
                dict(
                    source_project=str(resolved),
                    source_type="EXPLICIT_ARCHIVE",
                    module_id=mod.get("module_id"),
                    anchor=anchor,
                    core_members=core_members,
                    inferred_members=extras,
                    members=sorted(m["des"] for m in members),
                    mpns=mpns,
                    packages=packages,
                    ports=ports,
                    suitability=suitability,
                    match_basis=matched_tokens or ["整板候选模块"],
                    differences=gaps,
                    evaluation_reasons=reasons,
                    user_facts=dict(source="用户明确指定历史工程"),
                    model_inference=dict(hint=hint, category=mod.get("category")),
                    verified_state="historical_archive_unverified_for_new_board",
                )
            )
        for candidate in candidates:
            candidate["source_sha256"] = board.get("archive_sha256")
    elif resolved.suffix.lower() == ".eprj3":
        try:
            snap = folder_snapshot(resolved)
            doc = get(resolved)
        except Exception as exc:
            return dict(
                status="SOURCE_UNAVAILABLE",
                source_priority="EXPLICIT_SOURCE",
                source=str(resolved),
                candidates=[],
                fallback="INDEPENDENT_DESIGN",
                reason=f"指定的历史工程无法读取：{exc}",
            )
        profile = doc.get("profile", {})
        pages = {
            p.page: profile.get("boards", {}).get(p.board, {}).get("title")
            for p in snap.owners
            if p.board
        }
        for sheet in snap.sheets:
            parts: list[Row] = [
                dict(
                    des=p.designator,
                    uid=p.uid,
                    attrs={
                        str(a.data["key"]): a.data.get("value")
                        for a in p.attributes
                        if "key" in a.data
                    },
                )
                for p in sheet.instances
                if p.designator
            ]
            if not parts and not sheet.groups:
                continue
            title = str(_meta(sheet.document).get("title") or "")
            board_name = str(pages.get(sheet.document.uuid) or "")
            mpns = sorted(
                {
                    str(p_attrs.get("Manufacturer Part") or p_attrs.get("Device") or "")
                    for p in parts
                    for p_attrs in (p["attrs"] if isinstance(p.get("attrs"), dict) else {},)
                    if p_attrs.get("Manufacturer Part") or p_attrs.get("Device")
                }
            )
            nets = sorted({str(g.net) for g in sheet.groups if g.net})
            searchable = " ".join(
                [
                    board_name,
                    title,
                    " ".join(mpns),
                    " ".join(str(p["des"]) for p in parts),
                    " ".join(nets),
                ]
            ).casefold()
            matched_tokens = [t for t in tokens if t in searchable]
            if tokens and not matched_tokens:
                continue
            suitability, reasons, gaps = _evaluate_conditions(
                searchable, [], conditions, has_topology_proof=False
            )
            candidates.append(
                dict(
                    source_project=str(resolved),
                    source_type="EXPLICIT_PROJECT",
                    source_sha256=snap.archive_sha256,
                    board=board_name,
                    page=sheet.document.uuid,
                    title=title,
                    members=sorted(p["des"] for p in parts),
                    mpns=mpns,
                    nets=nets,
                    subcircuits=_extract_subcircuits(sheet, parts),
                    suitability=suitability,
                    match_basis=matched_tokens or ["指定工程图页"],
                    differences=gaps,
                    evaluation_reasons=reasons,
                    user_facts=dict(source="用户明确指定历史工程"),
                    model_inference=dict(note="仅图页只读提取，须结合完整归档与手册逐脚核验"),
                    verified_state="unverified",
                )
            )
    else:
        return dict(
            status="SOURCE_UNAVAILABLE",
            source_priority="EXPLICIT_SOURCE",
            source=str(resolved),
            candidates=[],
            fallback="INDEPENDENT_DESIGN",
            reason="指定历史工程须为本地 .eprj3 或 .epro2 文件",
        )

    if not candidates:
        return dict(
            status="NO_MATCH",
            source_priority="EXPLICIT_SOURCE",
            source=str(resolved),
            query=query,
            candidates=[],
            fallback="INDEPENDENT_DESIGN",
            reason="在用户指定的历史工程中未找到匹配模块（未擅自改查其他库），可转入自主设计",
        )
    return dict(
        status="FOUND",
        source_priority="EXPLICIT_SOURCE",
        source=str(resolved),
        query=query,
        candidates=candidates,
        fallback=None,
        library_switched=False,
        auto_appended=False,
    )


def _proposal_terms(card: Row) -> str:
    return " ".join(
        str(p.get(k) or "")
        for p in card.get("material_proposals", {}).values()
        for k in ("supplier_part", "mpn", "package", "value")
    )


def query_modules(home: Path, data: Row) -> Row:
    """T1.2 历史模块检索顺序与复用判断。

    1. 用户明确指定历史工程（source/archive）时，优先只读检索该来源，不换库、不入库；
    2. 未指定来源时，默认刷新并检索当前绑定历史库（含独立母版卡与原生图页）；
    3. 无合适资产时返回清晰分类与转入自主设计建议，不把仅参考项冒充精确匹配。
    """
    from eda_agent.historical_assets.library import AssetLibrary

    from .local_bindings import bound_library, library_assets_root

    query = str(data.get("query") or "").strip()
    raw_cond = data.get("conditions") or data.get("operating_conditions")
    conditions = raw_cond if isinstance(raw_cond, dict) else None
    explicit = data.get("source") or data.get("source_project") or data.get("archive")
    if explicit:
        return _inspect_explicit_source(Path(str(explicit)), query, conditions)

    try:
        marker = bound_library(home)
        index = refresh(home)
    except (OSError, ValueError, KeyError) as exc:
        return dict(
            status="UNAVAILABLE",
            source_priority="BOUND_LIBRARY",
            error=str(exc),
            modules=[],
            candidates=[],
            fallback="INDEPENDENT_DESIGN",
            reason="当前绑定的历史模块库不可访问，可直接进入自主电路设计",
        )

    # 无 query 且无 conditions 时保持原有 index 兼容输出，并补充状态摘要与独立母版数。
    assets_dir = library_assets_root(home, marker)
    standalone_cards: list[Row] = []
    if (assets_dir / "standalone_modules").is_dir():
        try:
            standalone_cards = AssetLibrary(assets_dir).list_standalone_modules()
        except Exception:
            standalone_cards = []

    from .catalog_notes import visible_index
    from .module_catalog import display_group, list_cards

    catalog = []
    filtered_pages: set[str] = set()
    if query or conditions or (assets_dir / "card_notes").is_dir():
        catalog = list_cards(home, include_trashed=True)
        index, filtered_pages, excluded = visible_index(index, catalog)
        catalog = [c for c in catalog if not c.get("trashed")]
        standalone_cards = [
            c for c in standalone_cards if (c["module_id"], c["revision"]) not in excluded
        ]

    if not query and not conditions:
        status = "EMPTY_LIBRARY" if (not index["modules"] and not standalone_cards) else "OK"
        return dict(
            status=status,
            source_priority="BOUND_LIBRARY",
            standalone_count=len(standalone_cards),
            **index,
        )

    from .reuse_flow import card_candidate

    tokens = _tokens(query)
    stored = []
    native_cards: dict[str, list[Row]] = {}
    masters: dict[tuple[str, int], Row] = {}
    for entry in catalog:
        if entry["source_type"] == "NATIVE_LIBRARY_PAGE":
            native_cards.setdefault(entry["page"], []).append(entry)
        if entry["source_type"] == "STANDALONE":
            masters[entry["module_id"], entry["revision"]] = entry
        if entry["source_type"] not in ("EXPLICIT_ARCHIVE", "EXPLICIT_PROJECT") and not (
            entry["source_type"] == "NATIVE_LIBRARY_PAGE" and entry["page"] in filtered_pages
        ):
            continue
        terms = " ".join(
            [
                entry["title"],
                entry["description"],
                entry["source_name"],
                *entry["members"],
                *entry["mpns"],
                *entry["ports"],
                *entry.get("supplier_parts", {}).values(),
                _proposal_terms(entry),
            ]
        ).casefold()
        if tokens and not all(token in terms for token in tokens):
            continue
        card_row = card_candidate(entry)
        card_row["match_basis"] = tokens
        card_row["differences"] = ["已整理的历史卡片，需核实本次工况和端口，不能视为已验证产品"]
        stored.append(card_row)

    if not index["modules"] and not standalone_cards and not stored:
        return dict(
            status="EMPTY_LIBRARY",
            source_priority="BOUND_LIBRARY",
            library_id=marker["library_id"],
            library_name=marker["name"],
            source=marker["index"],
            version=index["version"],
            modules=[],
            candidates=[],
            fallback="INDEPENDENT_DESIGN",
            reason="当前绑定的历史模块库为空，可直接进入自主电路设计",
        )

    candidates: list[Row] = list(stored)
    # 先检索当前库隔离目录中的已打包独立母版（具逐脚端口与拓扑证据）
    for card in standalone_cards:
        master = masters.get((card["module_id"], card["revision"]), {})
        mpns = sorted({str(c.get("mpn") or "") for c in card.get("components", []) if c.get("mpn")})
        ports = [
            dict(name=p.get("name"), net_class=p.get("net_class"), direction=p.get("direction"))
            for p in card.get("ports", [])
        ]
        searchable = " ".join(
            [
                str(card.get("name") or ""),
                str(master.get("title") or ""),
                str(card.get("summary") or ""),
                " ".join(str(x) for x in card.get("applicable_conditions", [])),
                " ".join(mpns),
                " ".join(str(p.get("name") or "") for p in ports),
            ]
        ).casefold()
        matched_tokens = [t for t in tokens if t in searchable]
        if tokens and not matched_tokens:
            continue
        suitability, reasons, gaps = _evaluate_conditions(
            searchable,
            [str(x) for x in card.get("applicable_conditions", [])],
            conditions,
            has_topology_proof=True,
        )
        candidates.append(
            dict(
                source_project=marker["index"],
                library_id=marker["library_id"],
                library_name=marker["name"],
                source_type="STANDALONE_MASTER",
                candidate_id=master.get("id") or card["module_id"],
                title=master.get("title") or card["name"],
                module_id=card["module_id"],
                revision=card["revision"],
                name=card["name"],
                mpns=mpns,
                ports=ports,
                suitability=suitability,
                match_basis=matched_tokens or ["独立母版"],
                differences=gaps,
                evaluation_reasons=reasons,
                user_facts=dict(
                    summary=card.get("summary"),
                    applicable_conditions=card.get("applicable_conditions", []),
                    maturity=card.get("maturity"),
                    electrically_verified=card.get("electrically_verified"),
                ),
                model_inference=dict(note="来自当前绑定库隔离母版，实例化前仍须逐脚核对原厂手册"),
            )
        )

    # 再检索绑定库原生图页（含用户手绘的小电路与用户备注）
    definitions = {m["board"] for m in index["modules"] if m.get("definition") and m.get("layout")}
    for mod in index["modules"]:
        # 已具备完整定义页的实例仅作目录镜像，不可把多个实例所在的宿主页当作一组候选。
        if (
            not mod.get("definition")
            and mod.get("parts")
            and all(p["attrs"].get("Reuse Block") in definitions for p in mod["parts"])
        ):
            continue
        page_cards = native_cards.get(mod["page"], [])
        refs = sorted(p["des"] for p in mod["parts"])
        current = next((c for c in page_cards if c["members"] == refs), {})
        # 实例可能只给出器件 UUID。优先沿图页卡片解析的器件定义取型号，避免把 UUID 当成料号。
        mpns = sorted(
            set(current.get("mpns", []))
            | {
                str(p["attrs"]["Manufacturer Part"])
                for p in mod.get("parts", [])
                if (p.get("attrs") or {}).get("Manufacturer Part")
            }
        )
        exp = mod.get("experience") if isinstance(mod.get("experience"), dict) else {}
        usage_text = str(mod.get("usage") or "")
        recorded_conds = (
            [str(x) for x in exp.get("conditions", [])]
            if isinstance(exp.get("conditions"), list)
            else []
        )
        searchable = " ".join(
            [
                str(mod.get("board") or ""),
                str(mod.get("title") or ""),
                " ".join(c["title"] for c in page_cards),
                " ".join(
                    str(code) for c in page_cards for code in c.get("supplier_parts", {}).values()
                ),
                " ".join(_proposal_terms(c) for c in page_cards),
                " ".join(refs),
                usage_text,
                str(exp.get("inference") or ""),
                " ".join(str(x) for x in exp.get("observations", [])),
                " ".join(recorded_conds),
                " ".join(str(g) for g in mod.get("groups", []) if g),
                " ".join(mpns),
                " ".join(str(n.get("net") or "") for n in mod.get("nets", [])),
            ]
        ).casefold()
        matched_tokens = [t for t in tokens if t in searchable]
        if tokens and not matched_tokens:
            continue
        suitability, reasons, gaps = _evaluate_conditions(
            searchable,
            recorded_conds + ([usage_text] if usage_text else []),
            conditions,
            has_topology_proof=False,
        )
        candidates.append(
            dict(
                source_project=marker["index"],
                library_id=marker["library_id"],
                library_name=marker["name"],
                source_type="NATIVE_LIBRARY_PAGE",
                candidate_id=current.get("id") or mod["page"],
                source_sha256=index["version"],
                members=refs,
                board=mod.get("board"),
                page=mod.get("page"),
                title=current.get("title") or mod.get("title"),
                revision=mod.get("revision"),
                definition=mod.get("definition"),
                has_native_layout=bool(mod.get("layout")),
                mpns=mpns,
                subcircuits=mod.get("subcircuits", []),
                suitability=suitability,
                match_basis=matched_tokens or ["绑定库图页"],
                differences=gaps,
                evaluation_reasons=reasons,
                user_facts=dict(
                    usage=mod.get("usage"),
                    observations=exp.get("observations", []),
                    conditions=recorded_conds,
                    verified_state=exp.get("verified_state", "unverified"),
                ),
                model_inference=dict(
                    inference=exp.get("inference", ""),
                    question=mod.get("question"),
                ),
            )
        )

    order = {
        "EXACT_MATCH": 0,
        "PARTIAL_ADJUST": 1,
        "INSUFFICIENT_EVIDENCE": 2,
        "REFERENCE_ONLY": 3,
        "INCOMPATIBLE": 4,
    }
    candidates.sort(
        key=lambda c: (
            order.get(str(c.get("suitability")), 9),
            c.get("source_type") != "STANDALONE_MASTER",
        )
    )
    if not candidates:
        return dict(
            status="NO_MATCH",
            source_priority="BOUND_LIBRARY",
            library_id=marker["library_id"],
            library_name=marker["name"],
            source=marker["index"],
            version=index["version"],
            query=query,
            modules=index["modules"],
            candidates=[],
            fallback="INDEPENDENT_DESIGN",
            reason="当前绑定库中未找到匹配模块，可直接转入自主电路设计",
        )
    # 展示按逐脚、物料和相对位姿归并，选择及执行仍按原始候选编号逐一核对。
    catalog_by_id = {entry["id"]: entry for entry in catalog}
    for candidate in candidates:
        matched_card = catalog_by_id.get(candidate.get("candidate_id"))
        if matched_card:
            candidate["display_group"] = display_group(matched_card)
            candidate.setdefault("members", matched_card["members"])
            for key in ("missing_materials", "material_proposals"):
                if matched_card.get(key):
                    candidate[key] = matched_card[key]
    top_status = (
        "INCOMPATIBLE"
        if all(c["suitability"] == "INCOMPATIBLE" for c in candidates)
        else (
            "REFERENCE_ONLY"
            if not any(c["suitability"] in ("EXACT_MATCH", "PARTIAL_ADJUST") for c in candidates)
            else "MATCHED"
        )
    )
    return dict(
        status=top_status,
        source_priority="BOUND_LIBRARY",
        library_id=marker["library_id"],
        library_name=marker["name"],
        source=marker["index"],
        version=index["version"],
        query=query,
        modules=index["modules"],
        candidates=candidates,
        fallback="INDEPENDENT_DESIGN" if top_status == "INCOMPATIBLE" else None,
    )


def has_model(text: str, model: str) -> bool:
    """防止较长料号或相邻变体误命中。中文技术说明可紧邻料号。"""
    return bool(
        model.strip()
        and re.search(
            rf"(?<![a-z0-9_]){re.escape(model.strip())}(?![a-z0-9_])",
            text,
            re.IGNORECASE | re.ASCII,
        )
    )


def manual_proof(home: Path, key: str) -> Row:
    folder = record(home, key)
    citation = get(folder / "result.json")
    pdf = folder / "manual.pdf"
    sha = sha256(pdf.read_bytes()).hexdigest()
    if sha != citation["excerpt"]["sha256"] or citation["file"] != str(pdf):
        raise ValueError("手册文件与原始回执不一致，须重新读取并核实")
    pages = [p["page"] for p in citation["excerpt"]["pages"]]
    images = {}
    for f in citation["images"]:
        path = Path(f)
        if path.parent != folder or path.name not in {f"page-{n}.png" for n in pages}:
            raise ValueError("图页来源与手册不一致")
        images[path.name] = sha256(path.read_bytes()).hexdigest()
    if images != citation.get("image_sha256", images):
        raise ValueError("原始图页发生变化，须重读")
    return dict(
        sha256=sha, pages=pages, url=citation["url"], images=images, record=digest(citation)
    )


def reference_channels(spec: Row, parts: dict[str, Row], data: Row) -> list[Row]:
    """显式历史工程只读布局映射。保留当前图板身份、物料、板面与网络。"""
    source = Path(spec["archive"]).resolve(strict=True)
    if source.suffix.lower() != ".epro2" or source.stat().st_size > 64 << 20:
        raise ValueError("历史布局只接受本地工程归档")
    original = layout_geometry(parse_layout_board(source))
    if original["archive_sha256"] != spec["sha256"]:
        raise ValueError("历史工程版本不同")
    items = {p["des"]: p for p in original["components"]}
    if len(items) != len(original["components"]):
        raise ValueError("历史板位号不唯一")
    result = []
    for entry in spec["channels"]:
        mapping = entry["mapping"]
        anchor = entry["anchor"]
        center = items[anchor]
        if not entry.get("reason") or not center["mpn"] or anchor not in mapping:
            raise ValueError("须注明核心与逐脚映射依据")
        members = []
        for a, b in mapping.items():
            x, y = items[a], parts[b]
            identity = x["part_identity"]
            other = y["part_identity"]
            if (
                b in data["poses"]
                or b in data.get("fixed", [])
                or not x["fp_verified"]
                or not y["fp_verified"]
                or x.get("fp_reference_conflict")
                or y.get("fp_reference_conflict")
                or x["side"] != y["side"]
                or x["pin_nets"] != y["pin_nets"]
                or not any(x["pin_nets"].values())
                or x["val"] != y["val"]
                or not identity.get("Supplier Footprint")
                or any(
                    identity.get(k) != other.get(k)
                    for k in ("Supplier Footprint", "Manufacturer Part")
                )
                or (not identity.get("Manufacturer Part") and not x["val"])
                or history_match._geometry(x) != history_match._geometry(y)
            ):
                raise ValueError(f"历史位姿不能直接映射 {a} 到 {b}，核对物料、焊盘及网络")
            members.append(
                dict(
                    uid=x["uid"],
                    designator=a,
                    dx_mil=x["x"] - center["x"],
                    dy_mil=x["y"] - center["y"],
                    angle_deg=x["ang"],
                    side=x["side"],
                )
            )
        card = dict(
            components=members,
            pcb_layout=dict(anchor_designator=anchor, anchor_uid=center["uid"], members=members),
        )
        match = dict(
            anchor=mapping[anchor],
            status="MATCHED",
            mapping=mapping,
            reason=entry["reason"],
            source_sha256=spec["sha256"],
        )
        transformed = history_match.place_layout(card, match, entry["at"])
        adjustments = entry.get("adjustments_mil", {})
        final = {k: list(v) for k, v in transformed.items()}
        for k, offset in adjustments.items():
            if k == match["anchor"] or k not in final or not entry.get("adjustment_reason"):
                raise ValueError("历史微调必须属于本支路外围且注明原因")
            px, py, angle = final[k]
            dx, dy = offset
            final[k] = [px + dx, py + dy, angle]
        data["poses"].update(final)
        result.append(
            dict(
                match=match,
                transformed=transformed,
                planned=final,
                adjustments_mil=adjustments,
                adjustment_reason=entry.get("adjustment_reason"),
                at=entry["at"],
                relative=members,
                mode="LAYOUT_ONLY",
            )
        )
    if not result:
        raise ValueError("显式工程缺少布局映射")
    return result


def initial_placement(board: Row, data: Row, ink: Row) -> bool:
    """仅当整板均待入框时允许修复现有位号缺陷，写后仍须完整核查。"""
    if not data.get("board_sections") or not board.get("outline_verified"):
        return False
    outline = board["outline"]
    parts = board["components"]
    if not parts or any(
        outline["min_x"] <= p["x"] <= outline["max_x"]
        and outline["min_y"] <= p["y"] <= outline["max_y"]
        for p in parts
    ):
        return False
    if set(data["poses"]) != {p["des"] for p in parts}:
        return False
    layers = ink["sides"]
    return (
        set(layers) == {"GTO", "GBO"}
        and sum(s["visible"] for s in layers.values()) == len(parts)
        and all(not s["defects"]["missing"] for s in layers.values())
    )


def design(home: Path, run: Path, data: Row) -> Row:
    from .local_audit import audit, changes, context

    parent = data.get("base")
    if not parent and any(k in data for k in ("reference_source", "history_channels")):
        raise ValueError("历史映射必须由工具重建")
    if data.get("base"):
        previous = record(home, data["base"])
        original = get(previous / "design.json")
        if (
            (previous / "cancelled").exists()
            or (previous / "consumed.json").exists()
            or set(data)
            - {"base", "poses", "fixed", "checks", "pairs", "judgments", "reserved_zones"}
        ):
            raise ValueError("续改只接受未取消方案的位姿、固定件或预留区域")
        merged_zones = list(original.get("reserved_zones", []))
        if data.get("reserved_zones"):
            by_zid = {str(z.get("id") or z.get("name") or i): z for i, z in enumerate(merged_zones)}
            for j, z in enumerate(data["reserved_zones"]):
                by_zid[str(z.get("id") or z.get("name") or f"new_{j}")] = z
            merged_zones = list(by_zid.values())
        data = {
            **original,
            **{k: data[k] for k in ("pairs",) if k in data},
            **{k: {**original.get(k, {}), **data.get(k, {})} for k in ("checks", "judgments")},
            "fixed": sorted(set(original["fixed"] + data.get("fixed", []))),
            "poses": {**original["poses"], **data.get("poses", {})},
            "reserved_zones": merged_zones,
        }
    scan = record(home, data["scan"])
    info = get(scan / "result.json")
    source = Path(info["source"])
    path = scan / "before/board.epro2"
    if not (scan / "audit.json").exists() or not (scan / "disk.json").exists():
        raise ValueError("缺少当前版本实读审查，请重新扫描工作副本")
    if (
        info.get("action") not in ("review", "inspect", "sandbox")
        or source.suffix.lower() != ".eprj3"
    ):
        raise ValueError("草案需本机工程实读，离线归档仅可审查")
    disk = projects.folder_files(source.parent)
    if disk != get(scan / "disk.json"):
        raise ValueError("扫描后工程有更新，须重新读取")
    scope = info.get("layers", {})
    if scope.get("regions") != 0 or scope.get("rules") != []:
        raise ValueError("本机区域或禁布规则缺证或需专项处理，先核查图层")
    board = layout_geometry(parse_layout_board(path))
    if any(board["routing_summary"].values()) or not board["outline_verified"]:
        raise ValueError("首版仅支持已核实板框且未布线的工程")
    parts = {p["des"]: p for p in board["components"]}
    if (
        board["archive_sha256"] != get(scan / "audit.json")["revision"]
        or board["pcb_doc_uuid"] != scope.get("pcb")
        or info["project"] != scope.get("projectUuid")
    ):
        raise ValueError("已冻结的板卡或扫描归档发生变化")
    data.setdefault("review", "研究草案，逐件核查见 audit.json")
    data.setdefault("pairs", [])
    data.setdefault("poses", {})
    anchor = data.get("anchor", "")
    history, cards = search(home, run, path, board)
    if parent and data.get("reference_source"):
        ref = data["reference_source"]
        if sha256(Path(ref["archive"]).read_bytes()).hexdigest() != ref["sha256"]:
            raise ValueError("历史工程版本发生变化")
        history["status"] = "MATCHED"
    original_request = get(scan / "request.json")["arguments"]
    data["critical"] = sorted(
        set(data.get("critical", [])) | set(original_request.get("critical", []))
    )
    data["checks"] = {**original_request.get("checks", {}), **data.get("checks", {})}
    data["judgments"] = {**original_request.get("judgments", {}), **data.get("judgments", {})}
    data.setdefault("parameter_examples", original_request.get("parameter_examples", []))
    channels = []
    reference = data.pop("layout_reference", None)
    if reference:
        if data.get("template") or data.get("templates") or not data.get("board_sections"):
            raise ValueError("只读工程映射需按整板明确范围，不可再叠加其他母版")
        channels.extend(reference_channels(reference, parts, data))
        data["reference_source"] = dict(archive=reference["archive"], sha256=reference["sha256"])
        history["status"] = "MATCHED"
    for spec in data.pop("templates", []):
        hits = [
            m
            for m in history["matches"]
            if m["module_id"] == spec["template"]
            and m["anchor"] == spec["anchor"]
            and m["status"] == "MATCHED"
        ]
        if len(hits) != 1:
            raise ValueError("历史布局未唯一匹配指定分支")
        hit = hits[0]
        placed = history_match.place_layout(cards[hit["module_id"]], hit, spec["at"])
        allowed = set(spec["members"])
        if (
            not allowed
            or not allowed <= placed.keys()
            or spec["anchor"] not in allowed
            or allowed.intersection(data["poses"])
            or allowed.intersection(data.get("fixed", []))
        ):
            raise ValueError("历史分支之间或与明确位姿、固定件存在冲突")
        transformed = {d: placed[d] for d in sorted(allowed)}
        data["poses"].update(transformed)
        channels.append(dict(match=hit, transformed=transformed, at=spec["at"]))
    if channels:
        put(run / "mapped.json", dict(channels=channels))
        data["history_channels"] = channels
    if data.get("template"):
        (hit,) = [
            m
            for m in history["matches"]
            if m["module_id"] == data["template"]
            and m["anchor"] == anchor
            and m["status"] == "MATCHED"
        ]
        mapped = history_match.place_layout(cards[hit["module_id"]], hit, data["at"])
        allowed = set(data.get("members", []))
        if not allowed or not allowed <= mapped.keys():
            raise ValueError("使用历史布局须明确本路可移动 members，且全部属于匹配集合")
        if set(data.get("poses", {})) - allowed:
            raise ValueError("覆盖位姿超出允许范围")
        data["poses"] = {**{d: mapped[d] for d in allowed}, **data.get("poses", {})}
        put(run / "mapped.json", dict(match=hit, transformed=mapped))
        data.pop("template")
    data.setdefault("fixed", [])
    for d in data["fixed"]:
        if d not in parts:
            raise ValueError("固定件不存在")
        data["poses"].pop(d, None)
    requested = data["poses"]
    if original_request.get("targets") and not requested.keys() <= set(original_request["targets"]):
        raise ValueError("超出本次指定的移动范围")
    sections = data.get("board_sections", [])
    if sections:
        covered = [d for group in sections for d in group["members"]]
        if (
            set(covered) != set(parts)
            or len(covered) != len(parts)
            or set(requested) | set(data["fixed"]) != set(parts)
            or any(not g["reason"].strip() or not g["members"] for g in sections)
        ):
            raise ValueError("整板方案必须逐件归入唯一功能区并明确移动或固定")

        if data.get("interface_moves") and not set(data["interface_moves"]) <= requested.keys():
            raise ValueError("接口移动例外必须包含在可移动集合")
        put(
            run / "board-review.json",
            [
                dict(
                    group=g["group"],
                    reason=g["reason"],
                    des=d,
                    mpn=parts[d]["mpn"],
                    nets=parts[d]["pin_nets"],
                    side=parts[d]["side"],
                    locked=parts[d]["locked"],
                    initial=[parts[d][k] for k in ("x", "y", "ang")],
                    fixed=d not in requested,
                    requested=requested.get(d),
                )
                for g in sections
                for d in g["members"]
            ],
        )
    data.setdefault("members", sorted(requested))
    if set(requested) - set(data["members"]):
        raise ValueError("续改不能扩大初始移动范围")
    ink = get(scan / "ink.json")
    staged = initial_placement(board, data, ink)
    baseline_blocks = []
    if not info.get("silk") and not staged:
        baseline_blocks.append("基线丝印有缺陷，只能对全部在框外的未布线工程执行整板初排")
    if not staged and any(
        p["des"] in requested for side in ink["sides"].values() for p in side["graphics_contacts"]
    ):
        baseline_blocks.append("目标件自身丝印图形压开窗，需修复封装")
    if not requested or set(requested) - parts.keys() or any(parts[d]["locked"] for d in requested):
        raise ValueError("无有效移动范围或包含锁定器件")
    evidence = manual_proof(home, data["manual"]) if data.get("manual") else {}
    sha = evidence.get("sha256")
    refs = ManualIndex.model_validate(
        data.get("references", dict(version="eda-agent/manuals/v1", records=[]))
    )
    if refs.records and not all(
        m.mpn == parts[anchor]["mpn"]
        and m.manufacturer in parts[anchor]["part_identity"].get("Manufacturer", [])
        and m.package in parts[anchor]["part_identity"].get("Supplier Footprint", [])
        for m in refs.records
    ):
        raise ValueError("关键件料号或封装与手册记录不一致")
    if any(
        r.sha256 != sha or r.url != evidence.get("url") for m in refs.records for r in m.references
    ):
        raise ValueError("引用与实读资料不一致")
    supplements = {}
    for ref in data.get("supplements", []):
        extra = manual_proof(home, ref["manual"])
        if (
            not ref["figure"].strip()
            or ref["page"] not in extra["pages"]
            or ref["part"] not in parts
        ):
            raise ValueError("补充图例缺少实读图页、器件或图号")
        family = ref.get("family", parts[ref["part"]]["mpn"])
        source_pages = get(record(home, ref["manual"]) / "result.json")["excerpt"]["pages"]
        if (
            not family
            or not parts[ref["part"]]["mpn"].casefold().startswith(family.casefold())
            or not any(has_model(p["text"], family) for p in source_pages)
        ):
            raise ValueError("补充资料与实际器件系列不符")
        supplements[ref["manual"]] = extra
    proof = dict(
        primary=evidence, supplements=supplements, figure_status=data.get("figure_status", "未声明")
    )
    put(run / "manual-proof.json", proof)
    ctx = build_dynamic_context(path, manual_index=refs, functional_tree=True, include_rules=False)
    put(run / "context.json", ctx)
    plan = initial_layout.generate_initial_layout(
        path,
        manual_snapshot=refs.model_dump(),
        fixed_designators=sorted(parts.keys() - requested.keys()),
        draft_poses=requested,
        max_draft_shift_mil=float(data.get("adjust_mil", 0)) if sections else 0.0,
        keep_fixed_labels=True,
        design_policy="advisory",
        ownership_policy="bounded",
    )
    mechanical: Row = {}
    constraints = baseline_blocks
    if plan["feasible"]:
        from .mechanical_check import check_candidate_3d

        mechanical = check_candidate_3d(path, plan)
        put(run / "mechanical.json", mechanical)
        permitted = set(data.get("interface_moves", [])) if sections else set()
        for r in mechanical["connector_access"]:
            d = r["designator"]
            if d in requested and (d not in permitted or not r["corridor_clear"]):
                constraints.append(f"接口 {d} 默认固定，须明确授权且插接通道畅通")
        if (
            mechanical["collisions_3d"]
            or mechanical["keepout_violations"]
            or mechanical["height_violations"]
            or any(
                r["blockers"]
                for r in mechanical["connector_access"]
                if r["designator"] in requested
                or any(b["designator"] in requested for b in r["blockers"])
            )
        ):
            constraints.append("机械冲突或接口受阻，须修改方案")
    put(run / "plan.json", plan)
    put(run / "design.json", data)
    from eda_agent.pcb_organizer import routing_analysis

    pose_state = routing_analysis.pose_state(
        {d: list(v) for d, v in requested.items()},
        plan.get("draft_poses") if plan.get("feasible") else None,
        None,
    )
    cells = (plan.get("metrics") or {}).get("congestion_cells")
    if cells is not None:
        put(run / "congestion-cells.json", cells)
    evidence = {
        "plan": str(run / "plan.json"),
        "summary": str(run / "routing-summary.json"),
        "priorities": str(run / "routing-priorities.json"),
        "congestion_cells": str(run / "congestion-cells.json") if cells is not None else None,
    }
    base_routing = routing_analysis.compact(
        plan, board=board, pose_state=pose_state, evidence=evidence
    )
    probe_options = dict(data.get("routing_probe") or {})
    probes = []
    if probe_options.get("enabled") is not False and plan.get("feasible"):
        try:
            probes = routing_analysis.probe_priorities(
                board,
                plan.get("draft_poses") or {},
                base_routing["highest_priority"],
                limit=int(probe_options.get("limit", 3)),
                budget=int(probe_options.get("budget", 20000)),
                options=probe_options,
            )
        except Exception as exc:
            base_routing["probe_error"] = str(exc)
    put(run / "routing-probes.json", probes)
    evidence["probes"] = str(run / "routing-probes.json") if probes else None
    routing = routing_analysis.compact(
        plan, board=board, pose_state=pose_state, evidence=evidence, probes=probes
    )
    if base_routing.get("probe_error"):
        routing["probe_error"] = base_routing["probe_error"]
    capacity_options = dict(data.get("routing_capacity") or {})
    capacity_full: Row | None = None
    if capacity_options.get("enabled", True) is not False and plan.get("feasible"):
        try:
            from eda_agent.pcb_organizer import routing_capacity

            capacity_full = routing_capacity.analyze(
                board,
                plan.get("draft_poses") or {},
                plan,
                limit=int(capacity_options.get("limit", 6)),
                order_probe=bool(capacity_options.get("probe_order", True)),
                order_limit=int(capacity_options.get("order_limit", 2)),
                order_budget=int(capacity_options.get("order_budget", 10000)),
                order_time_s=float(capacity_options.get("order_time_s", 1.0)),
            )
            put(run / "routing-capacity.json", capacity_full)
            evidence["capacity"] = str(run / "routing-capacity.json")
            routing["capacity"] = routing_capacity.brief(capacity_full)
            routing["evidence"] = evidence
        except Exception as exc:
            routing["capacity"] = {"status": "UNKNOWN", "reason": str(exc)}
    else:
        routing["capacity"] = {"status": "NOT_RUN"}
    try:
        from eda_agent.pcb_organizer.routing_svg import render_routing_svg

        congestion = (plan.get("metrics") or {}).get("congestion", {}) or {}
        svg_path = render_routing_svg(
            board,
            plan.get("draft_poses") or poses(board),
            run / "routing.svg",
            probes=probes,
            congestion_cells=cells if isinstance(cells, list) else None,
            cell_mil=congestion.get("cell_mil"),
            capacity=capacity_full,
        )
        evidence["svg"] = svg_path
        routing["evidence"] = evidence
    except Exception as exc:
        routing["svg_error"] = str(exc)
    put(run / "routing-summary.json", routing)
    put(run / "routing-priorities.json", routing_analysis.priorities(plan))
    before = poses(board)
    render_layout_preview_svg(board, before, run / "before.svg")
    ok = bool(plan["feasible"] and plan["after"]["hard_passed"] and writable(plan["preflight"]))
    result = dict(
        run=run.name,
        members=sorted(requested),
        whole_board=bool(sections),
        initial_placement=staged,
        baseline_silk={
            k: dict(defects=v["defects"], graphics_contacts=v["graphics_contacts"])
            for k, v in ink["sides"].items()
        },
        reviewed_count=len(parts) if sections else len(requested),
        reused_channels=[h["match"]["anchor"] for h in data.get("history_channels", [])],
        fixed=sorted(parts.keys() - requested.keys()),
        source=str(source),
        history=history["status"],
        feasible=ok,
        issues=plan.get("blocking_reasons", []) + plan.get("preexisting_issues", []),
        review=data["review"],
        manual_sha256=sha,
        figure_status=proof["figure_status"],
        manual_warnings=[
            dict(des=r.get("des"), code=r.get("code"), issues=r.get("issues", []))
            for r in plan["preflight"].get("warnings", [])
        ],
        before=measures(board, before, data["pairs"]),
        routing=routing_analysis.brief_routing(routing),
    )
    after = plan.get("draft_poses") if plan["feasible"] else None
    if not after:
        after = {**before, **requested}
        from eda_agent.pcb_organizer.generic_board import audit_physical_layout

        trial = dict(
            board,
            components=[
                dict(p, x=after[d][0], y=after[d][1], ang=after[d][2]) for d, p in parts.items()
            ],
        )
        plan["after"] = audit_physical_layout(trial, metadata_only=True, parallel_advisory=True)
    render_layout_preview_svg(board, after, run / "after.svg")
    zone_report: Row | None = None
    zones_svg: str | None = None
    if data.get("reserved_zones"):
        from eda_agent.pcb_organizer.reserved_zones import (
            check_reserved_zones,
            render_zones_overlay_svg,
        )

        zone_report = check_reserved_zones(
            board,
            after,
            list(data["reserved_zones"]),
            fixed_designators=set(parts.keys() - requested.keys()) | set(data.get("fixed", [])),
        )
        put(run / "reserved-zones.json", zone_report)
        zones_svg = render_zones_overlay_svg(
            board, before, after, zone_report, run / "zones-overlay.svg"
        )
        if zone_report["fixed_conflicts"]:
            conflict_des = sorted({h["designator"] for h in zone_report["fixed_conflicts"]})
            constraints.append(
                f"固定接口或锁定器件 {', '.join(conflict_des)} 与预留区域冲突，须用户决定调整区域或放开接口"
            )
        if zone_report["movable_conflicts"]:
            mv_des = sorted({h["designator"] for h in zone_report["movable_conflicts"]})
            constraints.append(f"可移动器件 {', '.join(mv_des)} 仍占用预留区域，须避让")
    changed = {d: p for d, p in after.items() if list(before[d]) != list(p)}
    if closer := data.get("closer"):
        if not set(closer) <= set(data["pairs"]):
            raise ValueError("要求靠近的焊盘必须纳入测量")
        for b, a in zip(result["before"], measures(board, after, data["pairs"]), strict=True):
            if b["query"] in closer and b["center_distance_mm"] <= a["center_distance_mm"]:
                constraints.append(b["query"] + " 未缩短，须调整草案")
    if len(requested) == len(parts) and not sections:
        constraints.append("整板必须提供功能分区和完整覆盖")
    if not changed or set(changed) - requested.keys():
        constraints.append("无移动或存在非目标变化")
    if not ok:
        constraints.append("几何、位号或电路预检未通过")
    if not data.get("adjust_mil") and any(list(after[d]) != list(v) for d, v in requested.items()):
        constraints.append("算法返回与指定位姿不一致")
    current = audit(
        home,
        board,
        context(path, get(scan / "before/live.json")),
        data,
        after,
        history,
        mechanical,
        plan.get("after") or {},
    )
    current["blockers"].extend(constraints)
    put(
        run / "metrics.json",
        dict(hpwl_mil=plan.get("after", {}).get("hpwl_mil"), changed=sorted(changed)),
    )
    current["summary"]["blockers"] = len(current["blockers"])
    put(run / "audit.json", current)
    prior = record(home, parent) if parent else scan
    put(run / "delta.json", changes(get(prior / "audit.json"), current))
    put(run / "branch.json", dict(parent=parent, scan=scan.name, poses=after))
    result.update(
        changed=changed,
        after=measures(board, after, data["pairs"]),
        audit=current["summary"],
        judgments=current["judgments"],
        risk_counts=current["risk_counts"],
        feasible=not current["blockers"],
        status="仅可草案" if current["blockers"] else "待真人确认",
    )
    if zone_report is not None:
        result["reserved_zones"] = zone_report
        result["zones_overlay_svg"] = zones_svg
    if sections:
        sections_review = get(run / "board-review.json")
        for item in sections_review:
            item["planned"] = after[item["des"]]
        put(run / "board-review.json", sections_review)
    if not current["blockers"]:
        if sections:
            for d in data.get("interface_moves", []):
                if list(after[d]) != list(requested[d]):
                    raise ValueError("指定接口位姿不能由优化器另行调整")
            for group in data.get("history_channels", []):
                if group.get("mode") == "LAYOUT_ONLY" and any(
                    list(after[k]) != list(v) for k, v in group["planned"].items()
                ):
                    raise ValueError("目标约束改变了历史相对布局，须重新选取锚点")
        live = get(scan / "before/live.json")
        from .local_bindings import selected

        selection = None
        if (home / "current-project.json").exists():
            selected_project = selected(home)
            if Path(selected_project["source"]) == source and selected_project["selection"]:
                selection = selected_project["selection"]
        binding = dict(
            selection=selection,
            source=str(source),
            ink=digest(ink),
            audit=digest(current),
            account=live["account_uuid"],
            pcb=live["pcb_doc_uuid"],
            board=live["board_uuid"],
            history=digest(history),
            scan=digest(live),
            request=digest(original_request),
            preview=digest((run / "after.svg").read_text("utf8")),
            project=info["project"],
            disk=disk,
            plan=digest(plan),
            design=digest(data),
            manual=sha,
            proof=digest(proof),
            expires=int(time.time()) + 3600,
        )
        put(run / "binding.json", binding)
        result["confirmation"] = digest(binding)
    if projects.folder_files(source.parent) != disk:
        raise ValueError("草拟期间工程变化")
    put(run / "result.json", result)
    return result


def ink_check(folder: Path, path: Path, *, output: Path | None = None) -> Row:
    from zipfile import ZipFile

    from eda_agent.pcb_organizer.printed_silk import printed

    layers = {}
    for name in ("all", "letters"):
        with ZipFile(folder / (name + ".zip")) as z:
            if sum(i.file_size for i in z.infolist()) > 64 << 20:
                raise ValueError("制版压缩包超限")
            for entry in z.namelist():
                key = entry.split(".")[-1].upper()
                if key in (
                    ("GTO", "GBO", "GTS", "GBS", "GKO", "GTL", "GBL", "GTP", "GBP")
                    if name == "all"
                    else ("GTO", "GBO")
                ):
                    layers[("" if name == "all" else "text") + key] = z.read(entry).decode("utf8")
    output = output or folder
    output.mkdir(exist_ok=True)
    result = printed(layers, parse_layout_board(path), output)
    put(output / "ink.json", result)
    return result
