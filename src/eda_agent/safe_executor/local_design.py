"""复用既有电路树、历史布局、几何检查及预览。读本次会话的冻结数据。"""

from __future__ import annotations

import re
import time
from hashlib import sha256
from pathlib import Path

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


def refresh(home: Path, note: Row | None = None) -> Row:
    marker = get(home / "library.json")
    path = Path(marker["index"])
    snap = folder_snapshot(path)
    if get(path)["owner_uuid"] != marker["account"] or not set(marker["boards"]) <= set(
        get(path)["profile"]["boards"]
    ):
        raise ValueError("历史库身份变化")
    notes = home / "notes.json"
    notes_data = get(notes) if notes.exists() else {}
    rows = []
    profile = get(path)["profile"]
    definitions = {
        s["title"] for s in profile.get("blockSymbols", {}).values() if s.get("docType") == 17
    }
    pages = {p.page: profile["boards"][p.board]["title"] for p in snap.owners if p.board}
    for sheet in snap.sheets:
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
        if not parts and not sheet.groups:
            continue
        nets = [dict(net=g.net, segments=len(g.segments)) for g in sheet.groups]
        page = sheet.document.uuid
        revision = digest(
            [page, parts, nets, [r.content_hash.hex() for r in sheet.document.records]]
        )
        if note and note["revision"] == revision:
            notes_data[revision] = note["description"]
            put(notes, notes_data)
        desc = notes_data.get(revision)
        name = pages.get(page)
        grouped = {p.source.data.get("groupId") for p in sheet.instances if p.designator}
        group_names = [
            r.data.get("title")
            for r in sheet.document.records
            if r.kind == "GROUP" and r.local_id in grouped
        ]
        rows.append(
            dict(
                board=name,
                definition=name in definitions,
                groups=group_names,
                page=page,
                title=_meta(sheet.document)["title"],
                revision=revision,
                parts=parts,
                nets=nets,
                usage=desc,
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
    info = dict(source=str(path), version=snap.archive_sha256, modules=rows)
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


def search(home: Path, run: Path, path: Path, board: Row) -> tuple[Row, dict[str, Row]]:
    graph = read_graph(path)
    try:
        index = refresh(home)
        history, cards = history_layout.discover(home / "assets", board, graph)
        history["pages"] = [
            {
                k: p.get(k)
                for k in ("board", "title", "revision", "usage", "question", "native_layout")
            }
            for p in index["modules"]
        ]
        history["library_version"] = index["version"]
    except (OSError, ValueError, KeyError) as exc:
        history, cards = dict(status="UNAVAILABLE", reason=str(exc), matches=[]), {}
    put(run / "search.json", history)
    return history, cards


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
    if data.get("base"):
        previous = record(home, data["base"])
        original = get(previous / "design.json")
        if (
            (previous / "cancelled").exists()
            or (previous / "consumed.json").exists()
            or set(data) - {"base", "poses", "fixed"}
        ):
            raise ValueError("续改只接受未取消方案的位姿或固定件")
        data = {
            **original,
            "fixed": sorted(set(original["fixed"] + data.get("fixed", []))),
            "poses": {**original["poses"], **data.get("poses", {})},
        }
    scan = record(home, data["scan"])
    info = get(scan / "result.json")
    source = Path(info["source"])
    path = scan / "before/board.epro2"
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
    anchor = data["anchor"]
    history, cards = search(home, run, path, board)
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
        if not data.get("supplements") and not data.get("references"):
            raise ValueError("整板关键器件缺少手册依据")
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
    if not info.get("silk") and not staged:
        raise ValueError("基线丝印有缺陷，只能对全部在框外的未布线工程执行整板初排")
    if not staged and any(
        p["des"] in requested for side in ink["sides"].values() for p in side["graphics_contacts"]
    ):
        raise ValueError("目标件自身丝印图形压开窗，需修复封装")
    if not requested or set(requested) - parts.keys() or any(parts[d]["locked"] for d in requested):
        raise ValueError("无有效移动范围或包含锁定器件")
    manual = record(home, data["manual"])
    citation = get(manual / "result.json")
    evidence = manual_proof(home, data["manual"])
    sha = evidence["sha256"]
    if (
        not str(data.get("review") or "").strip()
        or not any(
            endpoint.rsplit(".", 1)[0] == anchor
            for pair in data["pairs"]
            for endpoint in pair.split(":")
        )
        or not parts[anchor]["mpn"]
        or not any(has_model(p["text"], parts[anchor]["mpn"]) for p in citation["excerpt"]["pages"])
    ):
        raise ValueError("手册型号、原文、图页判断或测量端点不完整")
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
    if any(r.sha256 != sha or r.url != citation["url"] for m in refs.records for r in m.references):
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
    if plan["feasible"]:
        from .mechanical_check import check_candidate_3d

        mechanical = check_candidate_3d(path, plan)
        put(run / "mechanical.json", mechanical)
        permitted = set(data.get("interface_moves", [])) if sections else set()
        for r in mechanical["connector_access"]:
            d = r["designator"]
            if d in requested and (d not in permitted or not r["corridor_clear"]):
                raise ValueError(f"接口 {d} 默认固定，须明确授权且插接通道畅通")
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
            raise ValueError("机械冲突或接口受阻，须修改方案")
    put(run / "plan.json", plan)
    put(run / "design.json", data)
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
    )
    if ok:
        after = plan["draft_poses"]
        changed = {d: p for d, p in after.items() if list(before[d]) != list(p)}
        if not changed or set(changed) - requested.keys():
            raise ValueError("无移动或存在非目标变化")
        if sections:
            for d in data.get("interface_moves", []):
                if list(after[d]) != list(requested[d]):
                    raise ValueError("指定接口位姿不能由优化器另行调整")
            review = get(run / "board-review.json")
            for group in data.get("history_channels", []):
                if group.get("mode") == "LAYOUT_ONLY" and any(
                    list(after[k]) != list(v) for k, v in group["planned"].items()
                ):
                    raise ValueError("目标约束改变了历史相对布局，须重新选取锚点")
            for item in review:
                item["planned"] = after[item["des"]]
            put(run / "board-review.json", review)
        render_layout_preview_svg(board, after, run / "after.svg")
        result.update(changed=changed, after=measures(board, after, data["pairs"]))
        binding = dict(
            source=str(source),
            ink=digest(ink),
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


def ink_check(folder: Path, path: Path) -> Row:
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
                    ("GTO", "GBO", "GTS", "GBS", "GKO") if name == "all" else ("GTO", "GBO")
                ):
                    layers[("" if name == "all" else "text") + key] = z.read(entry).decode("utf8")
    result = printed(layers, parse_layout_board(path), folder)
    put(folder / "ink.json", result)
    return result
