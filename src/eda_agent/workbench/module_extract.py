"""工作台对当前整板做拓扑识别、只读图板预检和显式个人收藏。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from eda_agent.circuit_composer.circuit_synthesis import build_subcircuit_blueprint
from eda_agent.historical_assets.project_parser import parse_layout_board
from eda_agent.module_engine.context_rules import build_dynamic_context
from eda_agent.module_engine.manual_sources import ManualIndex
from eda_agent.safe_executor import historical_source
from eda_agent.safe_executor import module_catalog as catalog
from eda_agent.safe_executor.connector_groups import connector_candidates
from eda_agent.safe_executor.local_bindings import bound_library
from eda_agent.safe_executor.local_design import _framed_capacitors
from eda_agent.safe_executor.local_library import _derive_from_library_page, _page_source
from eda_agent.safe_executor.local_skill import get

Row = dict[str, Any]
_fingerprint = historical_source.source_fingerprint


def _label(candidate: Row, parts: Row) -> str:
    ref = candidate["anchor"]
    hint = (candidate.get("model_inference") or {}).get("hint", "")
    if candidate.get("title"):
        title = " ".join(str(candidate["title"]).split())
        if re.search(rf"(?:^|[\s/·（(]){re.escape(ref)}[）)]?$", title):
            return title
        return f"{title} · {ref}"
    chip = parts[ref].get("mpn") or ""
    connectors = [
        d
        for d in candidate["members"]
        if d != ref and parts[d].get("has_through_hole") and re.search(r"[\u4e00-\u9fff]", d)
    ]
    if hint == "桥式驱动候选":
        return f"{chip} 桥式驱动 · {'、'.join(connectors) or ref}".strip()
    if hint == "供电串联边界候选":
        return f"供电入口 · {ref}"
    if hint in {"开关功率级候选", "稳压/转换候选", "电源转换候选"}:
        return f"{chip} {hint.removesuffix('候选')} · {ref}".strip()
    return f"{hint.removesuffix('候选').split('，')[0] or '功能模块'} · {ref}"


def structure(archive: Path) -> list[Row]:
    """与工程树共用已保存的图页和分组。不给浏览器拼接或裁剪器件清单。"""
    from .geometry import read_views

    path = archive.resolve(strict=True)
    data = read_views(path)
    rows = []
    for view in data["views"]:
        if not view["id"].startswith("sch:") or not view["components"]:
            continue
        page = view["id"].removeprefix("sch:")
        sheet = view["name"]
        groups: dict[str, list[Row]] = {}
        for part in view["components"]:
            groups.setdefault(part["module"] or "未分组", []).append(part)
        # 整页与唯一分组完全相同时，只给一个选项。
        options: list[tuple[str | None, list[Row]]] = [(None, view["components"])]
        if len(groups) > 1:
            options.extend(groups.items())
        for group, parts in options:
            members = sorted(p["ref"] for p in parts)
            if len(members) != len(set(members)):
                raise ValueError(f"图页「{sheet}」存在重复位号，请核对工程结构")
            anchor = min(parts, key=lambda p: (-len(p["pads"]), p["ref"]))["ref"]
            label = group or (next(iter(groups)) if len(groups) == 1 else sheet)
            whole = group is None
            title = sheet if whole and label == sheet else f"{sheet} · {label}"
            if not whole and label == sheet:
                title = f"{sheet} · 页内分组"
            scope = "整页" if whole else "分组"
            rows.append(
                dict(
                    source_type="EXPLICIT_PROJECT"
                    if path.suffix.lower() == ".eprj3"
                    else "EXPLICIT_ARCHIVE",
                    source_project=str(path),
                    source_sha256=data["baseline"],
                    page=page,
                    structure_group=group,
                    sheet=sheet,
                    anchor=anchor,
                    members=members,
                    title=title,
                    summary=f"原理图「{sheet}」{scope}，共 {len(parts)} 件。按工程结构保留全部成员。",
                )
            )
    if data["baseline"] != _fingerprint(path):
        raise ValueError("读取期间工程发生变化，请重新打开工程结构")
    return rows


def scan(archive: Path) -> list[Row]:
    """分文件工程和归档均按拓扑分组，避免把整个多功能图页误当一个模块。"""
    path = archive.resolve(strict=True)
    if path.suffix.lower() not in {".eprj3", ".epro2"}:
        raise ValueError("请选择当前工程的本机快照")
    board = parse_layout_board(path)
    modules = build_dynamic_context(
        path,
        board=board,
        functional_tree=True,
        include_rules=False,
        manual_index=ManualIndex(version="eda-agent/manuals/v1", records=[]),
    )["modules"]
    return scan_board(path, board, modules)


def _frame_candidates(candidates: list[Row], groups: list[Row], parts: Row) -> list[Row]:
    """分区保留原始范围，拓扑保留原有证据。相同成员仅展示一条。"""
    if not groups:
        return candidates
    frame_by_ref = {ref: g for g in groups for ref in g["members"]}
    exact, others = [], []
    anchors: dict[str, int] = {}
    covered: set[str] = set()
    for item in candidates:
        refs = set(item["members"])
        if not refs or item["anchor"] not in refs:
            continue
        covered.update(refs)
        group = frame_by_ref.get(item["anchor"])
        if group and all(frame_by_ref.get(ref) is group for ref in refs):
            item.update({k: group[k] for k in ("page", "sheet", "frame_id", "frame_title")})
            item["frame_count"] = len(group["members"])
            if len(refs) == item["frame_count"]:
                exact.append(item)
                continue
            anchor = item["anchor"]
            anchors[anchor] = max(anchors.get(anchor, 0), len(refs))
        others.append(item)

    # 从板上实际引脚重新计算完整分区的跨界网络。模块扩大后旧端口可能已变成内部网。
    nets = {ref: {n for n in part.get("pin_nets", {}).values() if n} for ref, part in parts.items()}
    endpoints: dict[str, set[str]] = {}
    for ref, names in nets.items():
        for net in names:
            endpoints.setdefault(net, set()).add(ref)
    known = {(c["page"], c["frame_id"]) for c in exact}
    complete: list[Row] = []
    for group in groups:
        refs = set(group["members"])
        if (group["page"], group["frame_id"]) in known or any(not nets[r] for r in refs):
            continue
        # 已在较大电路中的单件不再单列。缺少独立拓扑的分区只作原图范围参考。
        if len(refs) == 1 and refs <= covered:
            continue
        anchor = min(refs, key=lambda r: (-len(parts[r]["pin_nets"]), -anchors.get(r, 0), r))
        boundary = sorted({n for r in refs for n in nets[r] if not endpoints[n] <= refs})
        complete.append(
            dict(
                group,
                title=group["frame_title"],
                module_id=f"frame:{group['page']}:{group['frame_id']}",
                anchor=anchor,
                core_members=group["members"],
                inferred_members=[],
                frame_count=len(refs),
                ports={"EXTERNAL": boundary},
                model_inference=dict(category="SCHEMATIC_FRAME", hint="原理图分区"),
                verified_state="schematic_frame_reference_only",
            )
        )
    # 先列原图与拓扑一致的电路，再列完整分区和原有子电路，单件参考排后。
    return (
        exact
        + [c for c in complete if c["frame_count"] > 1]
        + others
        + [c for c in complete if c["frame_count"] == 1]
    )


def scan_board(path: Path, board: Row, modules: list[Row]) -> list[Row]:
    """工作台与指定历史来源共用整板候选，不重复构建电路树。"""
    path = path.resolve(strict=True)
    parts = {p["des"]: p for p in board["components"]}
    by_uid = {p["uid"]: p for p in parts.values()}
    if not parts or len(parts) != len(board["components"]) or len(by_uid) != len(parts):
        raise ValueError("来源器件为空或位号、身份不唯一")
    groups: list[Row] = []
    extras = _framed_capacitors(path, modules, by_uid, groups, board)
    candidates = connector_candidates(board, "", path)
    for mod in modules:
        core = sorted(
            {by_uid[u]["des"] for ids in mod["sub_groups"].values() for u in ids if u in by_uid}
        )
        add = extras.get(str(mod["module_id"]), [])
        members = sorted(set(core) | {p["designator"] for p in add})
        if not members:
            continue
        candidates.append(
            dict(
                anchor=mod.get("anchor_designator") or members[0],
                module_id=mod["module_id"],
                core_members=core,
                inferred_members=add,
                members=members,
                ports={
                    role: [p["net"] for p in keys] for role, keys in mod["boundary_ports"].items()
                },
                model_inference=dict(
                    category=mod["category"], hint=mod["function_evidence"]["hint"]
                ),
            )
        )
    if _fingerprint(path) != board["archive_sha256"]:
        raise ValueError("识别期间工程发生变化，请重新读取")
    seen: set[tuple[str, ...]] = set()
    out = []
    for item in _frame_candidates(candidates, groups, parts):
        key = tuple(sorted(item["members"]))
        if not key or key in seen or item.get("anchor") not in key:
            continue
        seen.add(key)
        # 自动名称同时满足原生库文件名限制，型号中的斜杠不能变成路径。
        title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "·", _label(item, parts))[:48].rstrip(" .")
        title = title or "候选模块"
        anchor = parts[item["anchor"]]
        hint = (item.get("model_inference") or {}).get("hint") or "候选模块"
        summary = f"{hint}，基准 {anchor['des']}，共 {len(key)} 件。"
        if item.get("frame_title"):
            size = item["frame_count"]
            scope = "完整分区" if size == len(key) else f"{size} 件中的局部电路"
            summary += f"原图「{item['frame_title']}」{scope}。"
        if item.get("inferred_members"):
            summary += (
                "按同框同轨推断的电容包括"
                + "、".join(p["designator"] for p in item["inferred_members"])
                + "。"
            )
        summary += (
            "按分区保留成员，功能与连接需核实。"
            if item["model_inference"]["category"] == "SCHEMATIC_FRAME"
            else "按原板连接识别，复用前需核实工况。"
        )
        out.append(
            dict(
                item,
                source_type="EXPLICIT_PROJECT"
                if path.suffix.lower() == ".eprj3"
                else "EXPLICIT_ARCHIVE",
                source_project=str(path),
                source_sha256=board["archive_sha256"],
                title=title,
                summary=summary,
                mpns=sorted({parts[ref]["mpn"] for ref in key if parts[ref].get("mpn")}),
                signal_names=sorted(
                    {net for ref in key for net in parts[ref].get("pin_nets", {}).values() if net}
                ),
                supplier_parts={
                    ref: codes[0]
                    for ref in key
                    if (codes := (parts[ref].get("part_identity") or {}).get("Supplier Part"))
                    and len(codes) == 1
                },
                packages=sorted(
                    {
                        name
                        for ref in key
                        for name in (parts[ref].get("part_identity") or {}).get(
                            "Supplier Footprint", []
                        )
                        if name
                    }
                ),
                anchor_xy=[anchor["x"], anchor["y"]],
            )
        )
    return out


def _ports(
    board: Row,
    record: Row,
    result: Row,
    missing: list[str],
    *,
    port_notes: list[str] | None = None,
) -> Row:
    # 原图只按导线端点查名会漏掉接在同一线段中间的引脚。这里沿用派生器
    # 已核实的图板实际连接，用跨模块端点判断边界，包括供电和地。
    parts = record["parts"]
    mapped = {c["source_designator"]: c for c in result["synthesize_blueprint"]["components"]}
    inside: dict[str, set[str]] = {}
    endpoints: dict[str, set[str]] = {}
    unknown: set[str] = set()
    for component in board["components"]:
        ref = component["des"]
        for number, net in component.get("pin_nets", {}).items():
            if not net:
                continue
            label = f"{ref}.{number}"
            endpoints.setdefault(net, set()).add(label)
            if ref not in parts:
                continue
            inside.setdefault(net, set()).add(label)
            pins = [p for p in parts[ref]["pins"] if p["number"] == str(number)]
            if not pins or not mapped.get(ref, {}).get("pins", {}).get(str(number)):
                missing.append(f"{label} 缺少可复核的原理图引脚连接")
                unknown.add(net)
                continue
            for pin in pins:
                pin["board_net"] = net
    ports = {}
    for net, names in inside.items():
        outside = sorted(endpoints[net] - names)
        kind = "EXTERNAL" if outside else "INTERNAL" if len(names) > 1 else "UNRESOLVED"
        if kind == "UNRESOLVED":
            note = f"{net} 仅找到一个接点，需核对端口"
            missing.append(note)
            if port_notes is not None and net not in unknown:
                # 来源检索可单列端口疑问。工作台提取和入库仍按原始缺项检查。
                port_notes.append(note)
        ports[net] = dict(
            kind=kind,
            inside_pins=sorted(names),
            outside_pins=outside,
            pin_count=len(endpoints[net]),
            graph_board_verified=net not in unknown,
        )
    for ref, part in parts.items():
        if not any(p.get("board_net") for p in part["pins"]):
            missing.append(f"{ref} 未找到可核实的网络连接")
    return ports


def _preview_lines(record: Row, snap: Any) -> None:
    # 子集提取不继承整页导线。示意图仅展示直接接触本组引脚的原图线段，
    # 不把这些线段写入派生蓝图，避免复用时带入同页其他模块的接线。
    contacts = {
        tuple(round(x * 10, 4) for x in pin["at"])
        for part in record["parts"].values()
        for pin in part.get("pins", [])
    }
    for sheet in snap.sheets:
        if sheet.document.uuid != record["page"]:
            continue
        for group in sheet.groups:
            for line in group.segments:
                ends = (line.start_mil, line.end_mil)
                if any(tuple(round(v, 4) for v in pt) in contacts for pt in ends):
                    record["lines"].append([v / 10 for pt in ends for v in pt])


def _boundary_issues(result: Row, ports: Row) -> list[str]:
    issues = []
    for evidence in (ports, result.get("port_evidence", {})):
        for key, proof in evidence.items():
            net = proof.get("board_net") or key
            if proof.get("graph_board_verified") is not True:
                issues.append(f"网络 {net} 的原理图引脚与 PCB 焊盘未能逐一对应")
            elif proof.get("kind") not in {"INTERNAL", "EXTERNAL"}:
                issues.append(f"网络 {net} 的模块内外端点尚未确定")
    for channel in result.get("channels") or []:
        for net in channel.get("unresolved_nets") or []:
            issues.append(f"网络 {net} 的模块内外端点尚未确定")
    return issues


def _material_only(result: Row, card: Row, ports: Row) -> bool:
    """原位号单通道收藏。缺料可留待复用时补齐，图板和端口仍须完整。"""
    refs = set(card["members"])
    missing = [row["source_designator"] for row in result["missing_material_bindings"]]
    channels = result.get("channels") or []
    spec = result["synthesize_blueprint"]
    bp = result.get("blueprint") or {}
    if (
        not missing
        or len(set(missing)) != len(missing)
        or sorted(missing) != card.get("missing_materials")
        or result["ok"] is not False
        or result["layout_evidence"]["status"] != "READY"
        or result["layout_evidence"]["missing"]
        or len(channels) != 1
        or channels[0].get("unresolved_nets") != []
        or set(channels[0].get("members", [])) != refs
        or not ports
        or _boundary_issues(result, ports)
    ):
        return False
    # 当前预览不含宿主重映射。对原始输入按同一校验器复核，每个缺料位号
    # 恰好产生一个阻断，不按提示文字放行，也不伪填料号或改写派生结果。
    return (
        bp.get("ok") is True
        and bp.get("validated") is False
        and bp.get("missing_material_bindings") == missing
        and bp.get("designator_conflicts") == []
        and bp.get("net_conflicts") == []
        and bp.get("wiring_issues") == bp.get("blockers")
        and len(bp.get("blockers") or []) == len(missing)
        and set(bp.get("expected_pin_nets") or {}) == refs
        and all(c.get("designator") == c.get("source_designator") for c in spec["components"])
        and bp == build_subcircuit_blueprint(spec)
    )


def eligible_for_personal(previewed: Row) -> bool:
    """只判断个人收藏；原生入库仍须全部通过。"""
    result = previewed["result"]
    card = previewed["card"]
    if (
        previewed.get("blocking_missing") != []
        or previewed["missing"] != previewed.get("material_missing")
        or card["status"] != "COMPLETE"
        or result.get("copper_free_verified") is not True
    ):
        return False
    if result["missing_material_bindings"]:
        return _material_only(result, card, previewed["ports"])
    return not previewed["missing"] and result["ok"] is True


def _preview_board(path: Path, candidate: Row) -> Row:
    """原生定义页的 PCB 可能是子板。按图页身份与派生器选择同一块板。"""
    page = candidate.get("page")
    if path.suffix.lower() != ".eprj3" or not page:
        return parse_layout_board(path)
    snap = historical_source.folder_snapshot(path)
    if snap.archive_sha256 != candidate["source_sha256"]:
        raise ValueError("历史来源已变化，请重新检索并核对模块")
    if sum(s.document.uuid == page for s in snap.sheets) != 1:
        raise ValueError("无法唯一定位所选原理图页，请重新核对来源")
    profile = get(path).get("profile") or {}
    _, pcb, board = _page_source(snap, page, profile.get("pcbs") or {}, path)
    if not pcb or not board:
        raise ValueError("此图页未找到唯一的已装配 PCB，请核对对应定义页和板面")
    if board["pcb_doc_uuid"] != pcb.uuid:
        raise ValueError("所选图页与实际 PCB 身份不一致")
    return board


def preview(home: Path, archive: Path, candidate: Row, title: str) -> Row:
    """仅使用服务端扫描出的候选。派生器不落盘，材料缺失仍可核对几何。"""
    path = archive.resolve(strict=True)
    if (
        candidate.get("source_project") != str(path)
        or not candidate.get("source_sha256")
        or path.suffix.lower() not in {".eprj3", ".epro2"}
    ):
        raise ValueError("候选与当前来源不一致或内容已变化，请重新识别")
    refs = candidate.get("members")
    if (
        not isinstance(refs, list)
        or not refs
        or not all(isinstance(d, str) and d.strip() for d in refs)
        or len(set(refs)) != len(refs)
        or candidate.get("anchor") not in refs
    ):
        raise ValueError("候选成员缺失或重复，请重新识别")
    name = title.strip() or candidate["title"]
    if len(name) > 96 or any(ord(ch) < 32 for ch in name):
        raise ValueError("请使用最多 96 字的单行名称")
    board = _preview_board(path, candidate)
    anchor = candidate["anchor"]
    by_ref = {p["des"]: p for p in board["components"]}
    if board["archive_sha256"] != candidate["source_sha256"] or not set(refs) <= by_ref.keys():
        raise ValueError("候选来源或器件已变化")
    request = dict(
        candidate=candidate,
        name=name,
        summary=candidate.get("summary", ""),
        source_anchor=anchor,
        channels=[
            dict(
                prefix="原组",
                keep_identity=True,
                pcb_anchor_x_mil=by_ref[anchor]["x"],
                pcb_anchor_y_mil=by_ref[anchor]["y"],
            )
        ],
    )
    result = _derive_from_library_page(home, None, request)
    if (
        sorted(refs) != result["source_members"]
        or result["layout_evidence"]["source_pcb"] != board["pcb_doc_uuid"]
        or result["source_sha256"] != candidate["source_sha256"]
    ):
        raise ValueError("实际提取范围或主板身份与候选不一致")
    marker = (
        bound_library(home) if (home / "library.json").exists() else {"library_id": "preview-only"}
    )
    record = catalog._from_result(marker, result, request)
    snap = historical_source.folder_snapshot(path) if path.suffix.lower() == ".eprj3" else None
    if (
        not record
        or set(record["parts"]) != set(refs)
        or (snap.archive_sha256 if snap else _fingerprint(path)) != result["source_sha256"]
    ):
        raise ValueError("原始图板资料不完整或已过期，请重新核对")
    material_missing = [
        f"{p['source_designator']} 缺具体料号" for p in result["missing_material_bindings"]
    ]
    missing = list(result["layout_evidence"]["missing"])
    if result["layout_evidence"]["status"] != "READY":
        missing.append("PCB 位姿未完整匹配")
    if result.get("copper_free_verified") is not True:
        missing.append("未核实历史走线与铜皮已排除")
    port_notes: list[str] = []
    ports = _ports(board, record, result, missing, port_notes=port_notes)
    record["ports"] = sorted(n for n, v in ports.items() if v["kind"] == "EXTERNAL")
    if snap and not record["lines"]:
        _preview_lines(record, snap)
    # 复用目录中的版本规则，按补足后的真实端口、引脚与原图线段计算卡号。
    record["id"] = catalog._record(
        marker,
        path,
        record["page"],
        record["source_type"],
        record["parts"],
        record["poses"],
        record["lines"],
        record["ports"],
        name,
        record["description"],
    )["id"]
    record["source_sha256"] = result["source_sha256"]
    card = catalog._archived_card(home, record)
    if card["status"] != "COMPLETE":
        missing.append("图板资料不齐")
    if not missing:
        missing.extend(_boundary_issues(result, ports))
    if material_missing:
        if not missing and not _material_only(result, card, ports):
            bp = result.get("blueprint") or {}
            missing.extend(bp.get("designator_conflicts") or [])
            missing.extend(bp.get("net_conflicts") or [])
            if not missing:
                missing.append("蓝图与原始器件或接线记录不一致，请重新识别并核对图页")
    elif not result["ok"]:
        missing.extend((result.get("blueprint") or {}).get("blockers") or ["派生蓝图预检未通过"])
    return dict(
        card=card,
        missing=list(dict.fromkeys(material_missing + missing)),
        material_missing=material_missing,
        blocking_missing=list(dict.fromkeys(missing)),
        port_notes=port_notes,
        ports=ports,
        result=result,
        request=request,
        record=record,
    )


def save_personal(home: Path, previewed: Row) -> Row:
    """仅由持有工作台和库锁的入口调用，不接收来自浏览器的原始记录。"""
    card = previewed["card"]
    marker = bound_library(home)
    if not eligible_for_personal(previewed):
        raise ValueError("候选仍有图板或连接缺项，请先修正后重新预览")
    if marker["library_id"] != card["library_id"]:
        raise ValueError("绑定库已变化，请重新预览")
    if _fingerprint(Path(card["source_project"])) != card["source_sha256"]:
        raise ValueError("来源已更新，请重新预览")
    record = dict(previewed["record"])
    if record["library_id"] != marker["library_id"] or catalog._archived_card(home, record) != card:
        raise ValueError("预览内容与收藏对象不一致")
    return catalog._store_record(home, marker, record, card["title"], "")
