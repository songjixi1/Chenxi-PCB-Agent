"""从已复验的实测结果提取模块，及一次性空库演练。"""

from __future__ import annotations

import math
import re
import time
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from eda_agent.eda_adapter import client
from eda_agent.eda_adapter import local_skill as native
from eda_agent.eda_adapter import online_project as projects
from eda_agent.eda_adapter.offline import read_epro2
from eda_agent.eda_adapter.records import Document, read_documents
from eda_agent.historical_assets.module_check import check_module

from . import standalone
from .historical_source import (
    SchematicSnapshot,
    _meta,
    folder_snapshot,
    host_pcbs,
    read_library_documents,
    reading_library,
)
from .local_design import record, refresh
from .local_skill import NAME, Row, approve, get, parse_switches, put
from .local_write import backup, exclusive
from .offline_extraction import pack_standalone_module
from .stage1_execution import local_call, local_intent
from .stage1_ledger import digest


def _active_assets_root(home: Path) -> Path:
    from .local_bindings import bound_library, library_assets_root

    if not (home / "library.json").exists():
        return home / "assets"
    return library_assets_root(home, bound_library(home))


def remember(home: Path, run: Path, data: Row, confirm: str | None) -> Row:
    """从实读历史板或已验证回执提取母版；不要求本工具旧回执，不写原生库。"""
    assets_root = _active_assets_root(home)
    if "archive" in data:
        source = Path(data["archive"]).resolve(strict=True)
        if source.suffix.lower() != ".epro2" or source.stat().st_size > 64 << 20:
            raise ValueError("历史板提取只接受本地 .epro2 归档")
        digest_actual = sha256(source.read_bytes()).hexdigest()
        if data.get("sha256") and data["sha256"] != digest_actual:
            raise ValueError("历史板归档版本不符")
        if not any(data.get(key) for key in ("members", "anchor", "module_id")):
            raise ValueError("需要历史板位号集合、核心位号或功能模块标识")
        report = check_module(
            source,
            library_root=assets_root,
            members=data.get("members"),
            anchor=data.get("anchor"),
            module_id=data.get("module_id"),
        )
        selected = report.get("effective_members") or data.get("members") or []
    else:
        if "receipt" not in data:
            raise ValueError("需要历史板归档路径或已验证回执")
        old = record(home, data["receipt"])
        if not (old / "verified.json").exists() or not get(old / "verified.json").get(
            "hard_passed"
        ):
            raise ValueError("只允许保存重开已核对的模块")
        source = old / "reopened/board.epro2"
        if (
            sha256(source.read_bytes()).hexdigest()
            != get(old / "poses.json")["reopened_archive_sha256"]
        ):
            raise ValueError("重开归档已改变")
        report = check_module(
            source,
            library_root=assets_root,
            members=data.get("members"),
            anchor=data.get("anchor"),
            module_id=data.get("module_id"),
        )
        selected = data.get("members") or report.get("effective_members") or []
    put(run / "check.json", report)
    if report["extraction_blockers"]:
        raise ValueError(report["extraction_blockers"])
    root = assets_root
    preview = record(home, data.pop("preview")) if confirm else run
    expires = get(preview / "result.json")["expires"] if confirm else int(time.time()) + 1800
    payload = {
        **data,
        "source": str(source),
        "source_sha256": sha256(source.read_bytes()).hexdigest(),
        "members": selected,
    }
    key = digest([report, payload, preview.name, expires, str(root)])
    if not confirm:
        return dict(
            run=run.name,
            confirmation=key,
            expires=expires,
            name=data["name"],
            members=selected,
            source=str(source),
            source_sha256=payload["source_sha256"],
            provenance="直接读取历史归档，未导入铜皮、走线或过孔",
        )
    if key != confirm or time.time() >= expires or (preview / "consumed.json").exists():
        raise ValueError("保存模块的范围已变化、已消费或已过期")
    put(preview / "consumed.json", dict(run=run.name), new=True)
    card = pack_standalone_module(
        source,
        library_root=root,
        check=report,
        name=data["name"],
        summary=data["summary"],
        applicable_conditions=data["conditions"],
        revision=data.get("revision", 1),
    )
    card_out = dict(
        run=run.name,
        module=card["module_id"],
        revision=card["revision"],
        sha256=card["master_cbb_sha256"],
        layout=card["pcb_layout"],
    )
    put(run / "verified.json", card_out, new=True)
    return card_out


def example(
    home: Path, run: Path, data: Row, confirm: str | None, c: client.Client, env: Row
) -> Row:
    created = record(home, data["init"])
    old = get(created / "result.json")
    index = Path(old["index"])
    if (
        not old["created"]
        or not old["visible"]
        or old["account"] != env["account_uuid"]
        or old["opened"]["projectUuid"] != projects.ids(index)[1]
        or get(home / "library.json")["index"] != str(index)
        or refresh(home)["modules"]
        or len(get(index)["profile"]["boards"]) != 1
    ):
        raise ValueError("仅允许本次新建的空白演练库")
    raw, card = standalone.load_master_package(home / "assets", data["module"], data["revision"])
    disk = projects.folder_files(index.parent)
    preview = record(home, data.pop("preview")) if confirm else run
    expires = get(preview / "result.json")["expires"] if confirm else int(time.time()) + 1800
    key = digest([data, disk, card["card_digest"], preview.name, expires, env["account_uuid"]])
    if not confirm:
        return dict(
            run=run.name,
            confirmation=key,
            expires=expires,
            library=str(index),
            name=card["name"],
            revision=card["revision"],
        )
    if key != confirm or time.time() >= expires:
        raise ValueError("演练库版本变化或已过期")
    approve(run, "添加演练电路", index, str(data["module"]), dict(key=key, expires=expires))
    with exclusive(home, index, run):
        item = native.receiver(c, index, env)
        if item.files != disk:
            raise ValueError("演练库已改变")
        backup(home, index, run, disk)
        ticket = local_intent(run, dict(source=str(index), disk=disk, card=card["card_digest"]))
        if time.time() >= expires:
            raise ValueError("演练方案已过期")
        put(created / "example-consumed.json", dict(run=run.name), new=True)
        (run / "writing").touch(exist_ok=False)
        result = native.add_example
        with local_call(run, c, "add_example", ticket):
            placed = result(c, home, index, env, raw, card["name"])
        put(run / "placed.json", placed)
        opened = native.check_library(c, home, index, env)
        put(run / "opened.json", opened)
        checked = refresh(home)
        if not checked["modules"]:
            raise ValueError("重开未发现电路")
        result_data = dict(run=run.name, placed=placed, opened=opened, index=checked)
        put(run / "verified.json", result_data, new=True)
        return result_data


def _library_scope(profile: Row, snap: SchematicSnapshot, name: str, raw: bytes) -> Row:
    """只接收唯一宿主、单张目录页、无宿主 PCB 元件的原生库。"""
    from .module_catalog import catalog_position

    (pcb,) = host_pcbs(snap.documents)
    host = _meta(pcb)["board"]
    titles = {r["title"] for r in profile["boards"].values()}
    if name in titles or any(r.kind == "COMPONENT" for r in pcb.records):
        raise ValueError("已有同名模块或宿主 PCB 非空")
    (page,) = [p.page for p in snap.owners if p.board == host]
    (sheet,) = [s for s in snap.sheets if s.document.uuid == page]
    uids = [item.uid for item in sheet.instances if item.designator]
    if not all(uids) or len(uids) != len(set(uids)):
        raise ValueError("原有目录页身份不唯一")
    defs = []
    for b, item in profile["boards"].items():
        if b == host:
            continue
        (sch,) = [k for k, v in profile["schematics"].items() if v["board"] == b]
        (pid,) = [k for k, v in profile["pcbs"].items() if v["board"] == b]
        defs.append(
            dict(
                boardUuid=b,
                boardName=item["title"],
                schematicUuid=sch,
                pcbDocUuid=pid,
                pageUuids=sorted(p.page for p in snap.owners if p.board == b),
            )
        )
    position = catalog_position(snap, sheet, raw)
    x, y = position["anchor_10mil"]
    return dict(
        boardUuid=host,
        pageUuid=page,
        expectedUids=uids,
        definitionCount=len(defs),
        definitionScopes=defs,
        x10mil=x,
        y10mil=y,
        catalog_position=position,
    )


def _verify_copper_free_pcb(doc: Document) -> Row:
    """核验派生 CBB 的 PCB 文档不包含历史走线、过孔或铺铜，并统计封装与焊盘数。"""
    attr_uid: dict[str, str] = {}
    for r in doc.records:
        if r.kind == "ATTR" and r.data.get("key") == "Unique ID" and r.data.get("parentId"):
            attr_uid[str(r.data["parentId"])] = str(r.data.get("value") or "")
    parts: dict[str, list[object]] = {}
    pads: list[list[object]] = []
    for r in doc.records:
        if r.kind == "COMPONENT":
            attrs = r.data.get("attrs")
            uid = (
                str(attrs.get("Unique ID") or "")
                if isinstance(attrs, dict)
                else attr_uid.get(r.local_id, "")
            ) or r.local_id
            parts[uid] = [
                r.local_id,
                r.data.get("x"),
                r.data.get("y"),
                r.data.get("angle", r.data.get("rotation", 0)),
                r.data.get("layerId"),
            ]
        elif r.kind == "PAD_NET":
            pads.append([r.local_id, r.data.get("padNet")])
        elif r.kind in ("VIA", "POUR", "TRACK"):
            raise ValueError("派生模块包含历史过孔、走线或铺铜")
        elif r.kind in ("LINE", "ARC") and r.data.get("layerId") in (1, 2):
            raise ValueError("派生模块包含铜层走线")
    return dict(poses=parts, pads=pads)


def _pcb_proof(doc: Document) -> Row:
    parts = {}
    pins = []
    for r in doc.records:
        if r.kind == "COMPONENT":
            attrs = r.data["attrs"]
            if not isinstance(attrs, dict):
                raise ValueError("缺少模块属性")
            uid = str(attrs["Unique ID"])
            if not uid or uid in parts:
                raise ValueError("模块 PCB 身份不唯一")
            parts[uid] = [r.local_id, *[r.data[k] for k in ("x", "y", "angle", "layerId")]]
        elif r.kind == "PAD_NET":
            pins.append([r.local_id, r.data["padNet"]])
        elif r.kind in ("VIA", "POUR", "LINE", "ARC", "TRACK"):
            raise ValueError("模块包含铜或走线")
    return dict(poses=parts, pads=sorted(pins))


def _check_definition(index: Path, definition: Row, raw: bytes) -> Row:
    stream = read_epro2(raw, max_bytes=64 << 20)
    docs = read_documents(stream.content, exported=True)
    (source,) = [d for d in docs if d.kind == "PCB"]
    (actual,) = [
        d
        for f in index.parent.rglob("*.epcb2")
        for d in read_documents(f.read_bytes(), exported=True, split_library=True)
        if d.kind == "PCB" and d.uuid == definition["pcbDocUuid"]
    ]
    result = _pcb_proof(actual)
    if not result["poses"] or result != _pcb_proof(source):
        raise ValueError("原生定义 PCB 位姿或焊盘网络不符")
    snap = folder_snapshot(index)
    (sheet,) = [s for s in snap.sheets if s.document.uuid in definition["pageUuids"]]
    if {c.uid for c in sheet.instances if c.designator} != set(result["poses"]):
        raise ValueError("原生定义原理图成员不符")
    return result


def append_module(
    home: Path, run: Path, data: Row, confirm: str | None, c: client.Client, env: Row
) -> Row:
    from .local_bindings import bound_library, library_assets_root

    marker = bound_library(home, env)
    index = Path(marker["index"])
    registered = str(marker.get("name") or NAME)
    if index != Path(marker["root"]) / registered / (registered + ".eprj3") or (
        not marker.get("custom_name") and marker["root"] not in env["roots"]
    ):
        raise ValueError("未唯一登记当前历史模块库")
    disk = native.receiver(c, index, env).files
    refresh(home)
    scoped_assets = library_assets_root(home, marker)
    # 只从本次明确绑定的库读取。旧目录须经显式预览和导入，损坏的同名文件不能触发回退。
    raw, card = standalone.load_master_package(scoped_assets, data["module"], data["revision"])
    name = card["name"]
    snap = folder_snapshot(index)
    profile = get(index)["profile"]
    scope = _library_scope(profile, snap, name, raw)
    target = dict(
        library_id=marker["library_id"],
        source=str(index),
        disk=disk,
        name=name,
        card=card["card_digest"],
        scope=scope,
        account=marker["account"],
        module=data["module"],
        revision=data["revision"],
    )
    if not confirm:
        binding = dict(target=target, expires=time.time() + 1800, preview=run.name)
        put(run / "append.json", binding, new=True)
        return dict(
            run=run.name,
            library=str(index),
            name=name,
            confirmation=digest(binding),
            members=card["pcb_layout"]["members"],
            existing=list(profile["boards"]),
            catalog_position=scope["catalog_position"],
        )
    preview = record(home, data["preview"])
    binding = get(preview / "append.json")
    if (
        digest(binding) != confirm
        or binding["target"] != target
        or binding["preview"] != preview.name
    ):
        raise ValueError("模块或库已改变，需重新确认")
    with exclusive(home, index, run):
        if time.time() >= binding["expires"] or (preview / "consumed.json").exists():
            raise ValueError("入库方案已过期或已消费")
        ticket = local_intent(run, target)
        backup(home, index, run, disk)
        if time.time() > binding["expires"]:
            raise ValueError("入库授权过期")
        put(preview / "consumed.json", dict(run=run.name), new=True)
        with local_call(run, c, "append_module", ticket, append_preview=(preview.name, confirm)):
            (run / "writing").touch(exist_ok=False)
            placed = native.append_module(c, home, index, env, raw, name)
        put(run / "placed.json", placed)
        post = native.receiver(c, index, env).files
        put(run / "post.json", post)
        opened = native.check_library(c, home, index, env)
        put(run / "opened.json", opened)
        return _verify_append(
            home, run, index, target, raw, card, snap, profile, placed, post, opened, finalize=True
        )


def _verify_append(
    home: Path,
    run: Path,
    index: Path,
    target: Row,
    raw: bytes,
    card: Row,
    snap: SchematicSnapshot,
    profile: Row,
    placed: Row,
    post: Row,
    opened: Row,
    *,
    finalize: bool,
) -> Row:
    """正常追加和冻结后的独立复核共享同一套图、板、旧内容及目录检查。"""
    scope, name, disk = target["scope"], target["name"], target["disk"]
    definition = placed["definition"]
    after = get(index)["profile"]
    if set(after["boards"]) != set(profile["boards"]) | {definition["boardUuid"]}:
        raise ValueError("非预期的定义板变化")
    proof = _check_definition(index, definition, raw)
    put(run / "pcb-proof.json", proof)
    new_snap = folder_snapshot(index)
    page = scope["pageUuid"]

    def content(snapshot: SchematicSnapshot) -> set[tuple[str, str, str, str]]:
        return {
            (d.uuid, r.kind, r.local_id, r.content_hash.hex())
            for d in snapshot.documents
            if d.kind in ("PCB", "SCH_PAGE")
            for r in d.records
            if r.kind not in ("CANVAS", "META")
        }

    lost = content(snap) - content(new_snap)
    if lost:
        put(run / "changed.json", sorted(lost))
        raise ValueError("目录原有内容变化")
    if any(
        post.get(f) != v
        for f, v in disk.items()
        if f != index.name and Path(f).name != profile["sheets"][page]["title"] + ".esch2"
    ):
        raise ValueError("已有工程文档变化")
    from .module_catalog import catalog_readback

    (sheet,) = [s for s in new_snap.sheets if s.document.uuid == page]
    measured = catalog_readback(new_snap, sheet, placed, scope)
    put(run / "catalog-position.json", measured)
    if not measured["anchor_matched"] or not measured["clear_of_existing"]:
        raise ValueError("原生目录新增分组位置或间距异常，请先只读核对")
    if len(placed["ids"]) != len(scope["expectedUids"]) + len(proof["poses"]):
        raise ValueError("目录器件增量不符")
    if {d["board"] for d in opened["documents"]} != set(after["boards"]):
        raise ValueError("独立重开板卡清单不一致")
    revision = None
    if finalize:
        checked = refresh(home)
        (added,) = [r for r in checked["modules"] if r["definition"] and r["board"] == name]
        revision = added["revision"]
        refresh(home, dict(revision=revision, description=card["summary"]))
    if projects.folder_files(index.parent) != post:
        raise ValueError("重开核验期间磁盘变化")
    result = dict(
        run=run.name,
        library=str(index),
        placed=placed,
        opened=opened,
        poses=len(proof["poses"]),
        pads=len(proof["pads"]),
        catalog_position=measured,
        preserved=True,
        revision=revision,
        name=name,
    )
    if finalize:
        put(run / "verified.json", result, new=True)
    return result


def reconcile_append(home: Path, run: Path, data: Row, c: client.Client, env: Row) -> Row:
    """只复核已有落盘记录。通过后可明确引用这份复核释放同次冻结，绝不重放追加。"""
    from .local_bindings import bound_library, library_assets_root
    from .local_write import require_disk

    previous = record(home, data["receipt"])
    marker = bound_library(home, env)
    index = Path(marker["index"])
    lock = home / "locks" / (projects.ids(index)[1] + ".json")
    intent = get(previous / "intent.json")
    entry = get(previous / "backup.json")
    dest = home / "backups" / previous.name / index.stem
    post = get(previous / "post.json")
    frozen = dict(run=previous.name, source=str(index))
    receipt = get(previous / "append-confirmation.json")
    preview = record(home, receipt["preview"])
    binding = get(preview / "append.json")
    if (
        get(previous / "request.json")["action"] != "append"
        or get(previous / "error.json")["phase"] != "post-save"
        or not (previous / "writing").exists()
        or (previous / "verified.json").exists()
        or get(lock) != frozen
        or receipt["run"] != previous.name
        or digest(binding) != receipt["digest"]
        or binding["target"] != intent
        or get(preview / "consumed.json") != {"run": previous.name}
        or intent["library_id"] != marker["library_id"]
        or intent["account"] != marker["account"]
        or intent["source"] != str(index)
        or entry["source"] != str(index)
        or str(dest) != entry["backup"]
        or dest.resolve() != dest
        or projects.folder_files(dest) != entry["files"]
        or entry["files"] != intent["disk"]
    ):
        raise ValueError("冻结记录、库身份、确认范围或备份不一致，保持冻结")
    require_disk(index, post)
    raw, card = standalone.load_master_package(
        library_assets_root(home, marker), intent["module"], intent["revision"]
    )
    if card["card_digest"] != intent["card"] or card["name"] != intent["name"]:
        raise ValueError("冻结期间母版变化")
    original = dest / index.name
    placed = get(previous / "placed.json")
    release = data.get("release_verified")
    evidence = dict(receipt=previous.name, post_digest=digest(post), intent_digest=digest(intent))
    if release:
        report = get(record(home, release) / "append-review.json")
        if report != evidence:
            raise ValueError("未找到本次冻结对应的独立复核")
    opened = native.check_library(c, home, index, env)
    if opened["projectUuid"] != get(previous / "opened.json")["projectUuid"]:
        raise ValueError("重开工程身份不符")
    require_disk(index, post)

    def verify(finalize: bool) -> Row:
        return _verify_append(
            home,
            run,
            index,
            intent,
            raw,
            card,
            folder_snapshot(original),
            get(original)["profile"],
            placed,
            post,
            opened,
            finalize=finalize,
        )

    if release:
        with exclusive(home, index, run, recovery=previous):
            require_disk(index, post)
            put(run / "previous-lock.json", get(lock), new=True)
            result = verify(True)
    else:
        result = verify(False)
        put(run / "append-review.json", evidence, new=True)
    return dict(
        **result,
        receipt=previous.name,
        frozen=not release,
        replayed=False,
        unchanged_after_save=True,
        verified_append=True,
    )


def definition_layouts(index: Path, profile: Row) -> Row:
    """仅公开本地原生定义的位姿，供人工匹配。无完整性母版时不自动采用。"""
    blocks = {
        v["title"] for v in profile.get("blockSymbols", {}).values() if v.get("docType") == 17
    }
    ids = {
        k: profile["boards"][v["board"]]["title"]
        for k, v in profile["pcbs"].items()
        if profile["boards"][v["board"]]["title"] in blocks
    }
    result: Row = {}
    if not ids:
        return result
    for path in index.parent.rglob("*.epcb2"):
        for doc in read_library_documents(path.read_bytes()):
            if doc.kind != "PCB" or doc.uuid not in ids:
                continue
            try:
                proof = _pcb_proof(doc)
            except (KeyError, ValueError):
                continue
            if proof["poses"] and proof["pads"]:
                result[ids[doc.uuid]] = dict(
                    pcb=doc.uuid, positions=proof["poses"], pad_records=len(proof["pads"])
                )
    return result


def _indexed_reuse(home: Path, data: Row) -> Row:
    """只选择指定检索记录中的候选，避免把检索排序当作设计决定。"""
    key = data.get("index_run")
    number, identifier = data.get("candidate_number"), data.get("candidate_id")
    if key is None and number is None and identifier is None:
        return data
    if not isinstance(key, str) or not key.strip():
        raise ValueError("按候选编号复用需要 index_run")
    if data.get("candidate") or (number is not None and identifier is not None):
        raise ValueError("仅可传入一项候选选择条件，不能混合候选对象、编号和 ID")
    folder = record(home, key)
    if get(folder / "request.json").get("action") != "index":
        raise ValueError("index_run 必须来自 index 历史检索")
    candidates = get(folder / "result.json").get("candidates") or []
    if not candidates:
        raise ValueError("该次检索没有候选，请调整查询条件或独立设计")
    if number is not None:
        if type(number) is not int or not 1 <= number <= len(candidates):
            raise ValueError(f"candidate_number 须为 1 到 {len(candidates)} 的整数")
        candidates = [candidates[number - 1]]
    if identifier is not None:
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError("candidate_id 须为非空字符串")
        candidates = [
            c
            for c in candidates
            if identifier in (c.get("candidate_id"), c.get("module_id"), c.get("page"))
        ]
    if len(candidates) != 1:
        raise ValueError(
            f"匹配 {len(candidates)} 个候选，请明确指定 candidate_number（从 1 开始）或 candidate_id"
        )
    if (
        number is None
        and identifier is None
        and candidates[0].get("match_kind") == "MATERIAL_REFERENCE"
    ):
        raise ValueError(
            "这是按完整料号找到的参考，核实未命中词后请明确指定 candidate_number 或 candidate_id"
        )
    return _selected_reuse(home, data, candidates[0])


def _selected_reuse(home: Path, data: Row, chosen: Row) -> Row:
    """卡号与检索编号走同一套来源、版本、实例检查。"""
    from .catalog_notes import require_active

    if chosen.get("suitability") == "INCOMPATIBLE":
        raise ValueError("候选与本次检索工况冲突，不能直接派生，请先核对工况或更换候选")
    if chosen.get("source_type") == "STANDALONE_MASTER":
        require_active(home, chosen)
        from .local_bindings import bound_library

        if chosen.get("library_id") != bound_library(home)["library_id"]:
            raise ValueError("绑定库已切换，请重新检索母版")
        module, revision = chosen["module_id"], chosen["revision"]
        if any(
            data.get(k)
            for k in ("library_root", "archive", "channels", "library_board", "library_page")
        ):
            raise ValueError("独立母版只接受本库 instances，不与图页或其他来源混合")
        for spec in [data, *(data.get("instances") or [])]:
            if (
                not isinstance(spec, dict)
                or spec.get("module_id", module) != module
                or spec.get("revision", revision) != revision
            ):
                raise ValueError("实例的母版或版本与所选候选不符")
        return dict(data, module_id=module, revision=revision)
    if data.get("instances") or data.get("module_id") or data.get("library_root"):
        raise ValueError("图页或归档候选请使用 channels，不能与独立母版实例混用")
    return dict(data, candidate=chosen)


def _source_poses(
    pcb: Document | None,
    parts: list[Row],
    *,
    local_ids: dict[str, str] | None = None,
) -> tuple[dict[str, list[float]], list[str]]:
    """图板按 Unique ID 唯一关联。缺坐标、板面或身份歧义均不能生成目标位姿。"""
    result: dict[str, list[float]] = {}
    issues: list[str] = []
    rows: dict[str, list[Row]] = {}
    if pcb is None:
        return {}, ["来源图页没有唯一对应的 PCB，未继承布局"]
    attributes: dict[str, set[str]] = {}
    for item in pcb.records:
        if not item.deleted and item.kind == "ATTR" and item.data.get("key") == "Unique ID":
            value = str(item.data.get("value") or "").strip()
            if value:
                attributes.setdefault(str(item.data.get("parentId") or ""), set()).add(value)
    for r in pcb.records:
        if r.deleted or r.kind != "COMPONENT":
            continue
        attrs = r.data.get("attrs")
        uid = str(attrs.get("Unique ID") or "").strip() if isinstance(attrs, dict) else ""
        identities = attributes.get(r.local_id, set()) | ({uid} if uid else set())
        if len(identities) == 1:
            rows.setdefault(next(iter(identities)), []).append(dict(r.data, _local_id=r.local_id))
    uids = [p["uid"] for p in parts]
    for part in parts:
        des, uid = part["source_designator"], part["uid"]
        matches = rows.get(uid, [])
        if len(matches) != 1 or uids.count(uid) != 1:
            issues.append(f"{des} 的图板身份缺失或不唯一")
            continue
        row = matches[0]
        layer = row.get("layerId")
        raw = (row.get("x"), row.get("y"), row.get("angle", row.get("rotation")))
        xyz = [float(v) for v in raw if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if (
            type(layer) is not int
            or layer not in (1, 2)
            or len(xyz) != 3
            or not all(map(math.isfinite, xyz))
        ):
            issues.append(f"{des} 的位置、角度或板面不完整")
            continue
        result[des] = [xyz[0], xyz[1], xyz[2] % 360.0, layer]
        if local_ids is not None:
            local_ids[des] = row["_local_id"]
    return result, issues


def _page_source(
    snap: SchematicSnapshot,
    page: str,
    pcbs: Row,
    path: Path,
) -> tuple[SchematicSnapshot, Document | None, Row]:
    """限定在所选板内解析。宿主和不同定义板允许有同名位号与相同 UID。"""
    from eda_agent.eda_adapter.board_ingest import extract_generic_board_from_snapshot

    board = next((owner.board for owner in snap.owners if owner.page == page), None)
    if board:
        pages = {owner.page for owner in snap.owners if owner.board == board}
        snap = replace(snap, sheets=tuple(s for s in snap.sheets if s.document.uuid in pages))
    candidates = [key for key, value in pcbs.items() if board and value.get("board") == board]
    if not candidates and len(pcbs) == 1 and len({o.board for o in snap.owners if o.board}) <= 1:
        only_id, meta = next(iter(pcbs.items()))
        if not board or not meta.get("board"):
            candidates = [only_id]
    pcb_id = candidates[0] if len(candidates) == 1 else None
    pcb = next((d for d in snap.documents if d.kind == "PCB" and d.uuid == pcb_id), None)
    archive = path.suffix.lower() == ".epro2"
    if pcb is None and pcb_id and not archive:
        # folder_snapshot 已核对清单，但仅保留主板 PCB，按定义板 ID 补读子板。
        for file in sorted(path.parent.rglob("*.epcb2")):
            docs = read_library_documents(file.read_bytes())
            pcb = next((d for d in docs if d.kind == "PCB" and d.uuid == pcb_id), None)
            if pcb:
                if _meta(pcb).get("board") != board:
                    raise ValueError("来源 PCB 与所选定义板身份不符")
                snap = replace(snap, documents=(*snap.documents, pcb))
                break
    if not pcb or not any(r.kind == "COMPONENT" and not r.deleted for r in pcb.records):
        if archive:
            raise ValueError("历史归档图页缺少唯一对应的已装配 PCB，不能核验引脚")
        return snap, pcb, {}
    actual = extract_generic_board_from_snapshot(
        snap,
        archive_sha256=snap.archive_sha256,
        target_pcb_uuid=pcb.uuid,
    )
    return snap, pcb, actual


def _derive_from_library_page(home: Path, run: Path | None, data: Row) -> Row:
    """直接从绑定历史库（或用户指定历史 .eprj3）原生图页提取完整器件/逐脚网络/PCB 相对位姿，
    派生 N 路通道并输出可直接交由 synthesize(--execute) 实机落图的蓝图（无历史走线铜皮）。
    """
    from eda_agent.circuit_composer.circuit_synthesis import (
        allowed_host_names,
        build_subcircuit_blueprint,
    )
    from eda_agent.eda_adapter.cbb_sch_layout import _circuit, _meta
    from eda_agent.eda_adapter.schematic_organizer import _load_snapshot

    from .local_bindings import bound_library

    switches = parse_switches(data)
    candidate = data.get("candidate") or {}
    if not isinstance(candidate, dict):
        raise ValueError("candidate 须为 index 返回的单个候选对象")
    from .catalog_notes import checked_proposals, material_warnings, require_active, update_note
    from .reuse_constraints import (
        channel_constraints,
        checked_constraints,
        port_mapping,
        review_mapping,
        shared_nets,
    )

    card_note = require_active(home, candidate)
    if candidate and candidate.get("source_type") not in {
        "EXPLICIT_ARCHIVE",
        "EXPLICIT_PROJECT",
        "NATIVE_LIBRARY_PAGE",
    }:
        raise ValueError("该候选不是原生图页或归档候选，独立母版请传 module_id 和 instances")
    selected = (
        data.get("library_source")
        or candidate.get("source_project")
        or data.get("source")
        or data.get("archive")
    )
    if candidate and not candidate.get("source_project"):
        raise ValueError("候选缺少历史来源 source_project")
    if candidate.get("library_id") or candidate.get("source_type") == "NATIVE_LIBRARY_PAGE":
        marker = bound_library(home)
        if candidate.get("library_id") != marker.get("library_id"):
            raise ValueError("绑定库已切换，请重新检索图页或卡片")
        if (
            candidate.get("source_type") == "NATIVE_LIBRARY_PAGE"
            and Path(candidate["source_project"]).resolve() != Path(marker["index"]).resolve()
        ):
            raise ValueError("候选来源与当前绑定库不符")
    lib_path = Path(str(selected or bound_library(home)["index"])).resolve(strict=True)
    if candidate and lib_path != Path(candidate["source_project"]).resolve(strict=True):
        raise ValueError("历史来源和候选不一致")
    raw_members = data.get("members", candidate.get("members"))
    if raw_members is not None and (
        not isinstance(raw_members, list)
        or not raw_members
        or not all(isinstance(v, str) and v.strip() for v in raw_members)
    ):
        raise ValueError("members 须为非空历史位号列表")
    members = set(raw_members or [])
    if candidate.get("members") and not members.issubset(candidate["members"]):
        raise ValueError("指定器件超出候选范围")
    is_archive = lib_path.suffix.lower() == ".epro2"
    if is_archive:
        if candidate and not members:
            raise ValueError("历史归档候选缺少成员，拒绝误取整页")
        snap = _load_snapshot(lib_path)
        boards_meta = {d.uuid: _meta(d) for d in snap.documents if d.kind == "BOARD"}
        pcbs_meta = {d.uuid: _meta(d) for d in snap.documents if d.kind == "PCB"}
    elif lib_path.suffix.lower() == ".eprj3":
        snap = folder_snapshot(lib_path)
        profile = get(lib_path).get("profile") or {}
        boards_meta = profile.get("boards") or {}
        pcbs_meta = profile.get("pcbs") or {}
    else:
        raise ValueError("原生图页派生只接受 .eprj3 或 .epro2 历史工程")
    page_to_board = {
        o.page: str((boards_meta.get(o.board) or {}).get("title") or "")
        for o in snap.owners
        if o.board
    }
    if candidate.get("source_sha256") and candidate["source_sha256"] != snap.archive_sha256:
        raise ValueError("历史来源已变化，请重新检索并核对模块")

    req_board = str(data.get("library_board") or data.get("module_name") or "").strip()
    req_page = str(data.get("library_page") or candidate.get("page") or "").strip()
    matched_sheets = []
    for s in snap.sheets:
        b_title = page_to_board.get(s.document.uuid, "")
        p_title = str(_meta(s.document).get("title") or "")
        comps = [i for i in s.instances if i.designator]
        if not comps or not members.issubset({c.designator for c in comps}):
            continue
        if candidate.get("page") and s.document.uuid != candidate["page"]:
            continue
        if req_page and req_page not in (s.document.uuid, p_title):
            continue
        if req_board and not any(
            req_board.casefold() in label.casefold() for label in (b_title, p_title)
        ):
            continue
        matched_sheets.append(s)
    if req_board and len(matched_sheets) > 1:
        exact = [
            s
            for s in matched_sheets
            if req_board in (page_to_board.get(s.document.uuid), _meta(s.document).get("title"))
        ]
        if exact:
            matched_sheets = exact
    if len(matched_sheets) != 1:
        raise ValueError(
            f"历史工程 {lib_path.name} 无法唯一定位图页或指定成员，"
            f"匹配 {len(matched_sheets)} 页，请核对 library_page 或 members"
        )
    target_sheet = matched_sheets[0]
    page_members = {i.designator for i in target_sheet.instances if i.designator}
    subset = bool(members and members != page_members)

    snap, pcb_doc, actual = _page_source(snap, target_sheet.document.uuid, pcbs_meta, lib_path)
    pcb_uuid = pcb_doc.uuid if pcb_doc else None
    circ = _circuit(snap, allow_dangling_line_groups=True)
    partitions = circ.partitions()
    aliases: dict[str, str] = {}
    if actual and circ.short_nodes:
        from .reuse_flow import proven_aliases

        aliases = proven_aliases(circ, partitions, actual)
        partitions = {
            pin: (peers, connected, tuple(sorted({aliases.get(n, n) for n in names})))
            for pin, (peers, connected, names) in partitions.items()
        }
    dev_attrs_by_uuid = {
        d.uuid: (_meta(d).get("attributes") or {}) for d in snap.documents if d.kind == "DEVICE"
    }

    def _fnum(v: object) -> float:
        return float(v) if isinstance(v, (int, float, str)) and not isinstance(v, bool) else 0.0

    # 提取母版图页全部器件、完整 LCSC/MPN/Value/Footprint、逐脚网络与原理图坐标
    template_parts: list[Row] = []
    unnamed: dict[str, frozenset[tuple[str, str]]] = {}
    named: set[str] = set()
    for inst in target_sheet.instances:
        if not inst.designator or (members and inst.designator not in members):
            continue
        des = str(inst.designator)
        attrs = {
            str(a.data["key"]): a.data.get("value") for a in inst.attributes if "key" in a.data
        }
        d_attrs = dev_attrs_by_uuid.get(str(attrs.get("Device") or ""), {})
        lcsc = str(attrs.get("Supplier Part") or d_attrs.get("Supplier Part") or "").strip()
        mpn = str(attrs.get("Manufacturer Part") or d_attrs.get("Manufacturer Part") or "").strip()
        val = str(attrs.get("Value") or d_attrs.get("Value") or "").strip()
        pkg = str(
            attrs.get("Supplier Footprint") or d_attrs.get("Supplier Footprint") or ""
        ).strip()
        pins: dict[str, str] = {}
        for (d, pnum), (peers, conn, names) in partitions.items():
            if d == des and conn:
                if len(names) > 1:
                    raise ValueError(f"历史器件 {des}.{pnum} 存在异网冲突：{names}")
                if names:
                    pins[str(pnum)] = str(names[0])
                    named.add(str(names[0]).upper())
                else:
                    p0 = min(peers)
                    generated = f"PRIVATE_{p0[0]}_{p0[1]}"
                    if unnamed.setdefault(generated.upper(), peers) != peers:
                        raise ValueError(f"未命名网络标识冲突，请核对 {des}.{pnum}")
                    pins[str(pnum)] = generated
        template_parts.append(
            dict(
                source_designator=des,
                uid=str(inst.uid or ""),
                supplier_part=lcsc,
                mpn=mpn,
                value=val,
                package=pkg,
                x=_fnum(inst.source.data.get("x")),
                y=_fnum(inst.source.data.get("y"))
                * (1 if inst.source.data.get("yAxisDirection") == "up" else -1),
                rotation=int(round(_fnum(inst.source.data.get("rotation")))) % 360,
                mirror=bool(
                    inst.source.data.get("isMirror", inst.source.data.get("mirror", False))
                ),
                pins=pins,
            )
        )

    if not template_parts:
        raise ValueError("目标历史库图页没有任何有效器件")
    if named.intersection(unnamed):
        raise ValueError("原图网名与未命名网络的临时标识重复，请核对网络")
    if len({p["source_designator"] for p in template_parts}) != len(template_parts):
        raise ValueError("历史位号不唯一，无法安全建立逐件映射")

    # 直接提取母版图页已画好的原生导线（LINE + WIRE NET），复用时原样平移复制，避免拆散重画
    wire_ids = {
        r.local_id for r in target_sheet.document.records if not r.deleted and r.kind == "WIRE"
    }
    wire_net_by_id: dict[str, str] = {}
    for r in target_sheet.document.records:
        if r.deleted or r.kind != "ATTR":
            continue
        pid_w = str(r.data.get("parentId") or "")
        if pid_w in wire_ids and str(r.data.get("key") or "").upper() == "NET":
            val_n = str(r.data.get("value") or "").strip()
            if val_n:
                wire_net_by_id[pid_w] = aliases.get(val_n.upper(), val_n)
    pcb_net_pins: dict[str, set[tuple[str, str]]] = {}
    source_names: dict[str, str] = {}
    unnamed_pcb: dict[str, str] = {}
    if actual:
        from eda_agent.eda_adapter.cbb_archive import schematic_pin_connections

        # 网名大写仅做图板比对。原板拼写要传递给沿用身份的引脚和导线。
        pads = {str(c.get("uid")): c for c in actual["components"]}
        for item in actual["components"]:
            for pin_id, pad_net in item.get("pin_nets", {}).items():
                if pad_net:
                    key = str(pad_net).upper()
                    if source_names.setdefault(key, pad_net) != pad_net:
                        raise ValueError(
                            f"来源 PCB 存在仅大小写不同的网络：{source_names[key]} / {pad_net}"
                        )
                    pcb_net_pins.setdefault(key, set()).add((str(item["des"]), str(pin_id)))
        contacts = schematic_pin_connections(lib_path.read_bytes()) if is_archive else {}
        own: set[str] = set()
        other: set[str] = set()
        for (des, _pin), state in contacts.items():
            for pg, wid in state.get("wire_groups", ()):
                if pg == target_sheet.document.uuid and des not in (members or page_members):
                    other.add(wid)
        for part in template_parts:
            des = part["source_designator"]
            pcb_part = pads.get(part["uid"])
            if not pcb_part and not is_archive:
                continue  # 保留尚未同步的图页参考，不会生成完整 PCB 布局。
            if not pcb_part or pcb_part["des"] != des:
                raise ValueError(f"历史器件 {des} 的图板身份不一致")
            pin_map = pcb_part.get("pin_nets", {})
            for pin in part["pins"].keys() | pin_map.keys():
                name = str(part["pins"].get(pin) or "")
                pcb_net = str(pin_map.get(pin) or "")
                if name.upper() in unnamed and (
                    pcb_net.startswith("$") or pcb_net.upper() == name.upper()
                ):
                    # 原图未标网名时，PCB 自动名仅用于定位。须比对整板端点，包含候选外部引脚。
                    peers_sch = unnamed[name.upper()]
                    peers_pcb = pcb_net_pins[pcb_net.upper()]
                    if peers_sch != peers_pcb:
                        diff = "、".join(f"{d}.{p}" for d, p in sorted(peers_sch ^ peers_pcb)[:6])
                        raise ValueError(
                            f"历史引脚 {des}.{pin} 所在网络 {pcb_net} 图板端点不一致，请核对 {diff}"
                        )
                    unnamed_pcb[name.upper()] = pcb_net.upper()
                elif name != pcb_net.upper():
                    raise ValueError(f"历史引脚 {des}.{pin} 图板网络不一致：{name} / {pcb_net}")
                for pg, wid in contacts.get((des, pin), {}).get("wire_groups", ()):
                    if pg == target_sheet.document.uuid:
                        own.add(wid)
                        if name:
                            if wire_net_by_id.get(wid, name).upper() != name.upper():
                                raise ValueError(f"导线与历史端点 {des}.{pin} 异网")
                            wire_net_by_id[wid] = name
        if subset:
            wire_ids &= own - other
    elif subset:
        # 本地工程只选部分成员时，不能把同页其他模块的线复制到宿主。
        wire_ids.clear()
    if aliases:
        # 蓝图未复制原短接符号，须按已证实的等价网重新引线，避免复制断头线。
        wire_ids.clear()
    template_wires: list[Row] = []
    for r in target_sheet.document.records:
        if r.deleted or r.kind != "LINE":
            continue
        lg = str(r.data.get("lineGroup") or "")
        if lg not in wire_ids:
            continue
        sx1, sy1 = _fnum(r.data.get("startX")), _fnum(r.data.get("startY"))
        sx2, sy2 = _fnum(r.data.get("endX")), _fnum(r.data.get("endY"))
        if r.data.get("yAxisDirection") != "up":
            sy1, sy2 = -sy1, -sy2
        if abs(sx1 - sx2) < 1e-6 and abs(sy1 - sy2) < 1e-6:
            continue
        template_wires.append(
            dict(
                line_group=lg,
                net=wire_net_by_id.get(lg, ""),
                x1=sx1,
                y1=sy1,
                x2=sx2,
                y2=sy2,
            )
        )

    source_poses, missing = _source_poses(pcb_doc, template_parts)
    anchor_des = str(
        data.get("source_anchor")
        or (candidate.get("anchor") if candidate.get("anchor") in source_poses else None)
        or max(template_parts, key=lambda p: len(p["pins"]))["source_designator"]
    )
    if anchor_des not in {p["source_designator"] for p in template_parts}:
        raise ValueError("source_anchor 须为已选择的历史器件位号")
    if source_poses and anchor_des not in source_poses:
        missing.append(f"锚点 {anchor_des} 缺少对应 PCB 位姿，不用其他器件代替")

    material_bindings: dict[str, Row] = data.get("material_bindings") or {}
    if not isinstance(material_bindings, dict) or not all(
        isinstance(item, dict) for item in material_bindings.values()
    ):
        raise ValueError(
            'material_bindings 按来源位号传对象，如 {"C1":{"supplier_part":"C号","mpn":"完整型号","note":"选用依据"}}'
        )
    save_proposals = switches["save_material_proposals"]
    use_proposals = switches["use_material_proposals"]
    if save_proposals or use_proposals:
        if (
            run is None
            or not data.get("card_id")
            or data["card_id"] != candidate.get("candidate_id")
            or set(candidate.get("members", [])) != {p["source_designator"] for p in template_parts}
        ):
            raise ValueError("补料建议仅支持从当前库按卡号选择的完整图页卡片")
        if use_proposals and (save_proposals or "material_bindings" in data):
            raise ValueError("采用已存建议与手动补料不能同时指定")
        material_bindings = checked_proposals(
            template_parts,
            candidate.get("material_proposals") if use_proposals else material_bindings,
        )
    channels_input = data.get("channels")
    if channels_input is None:
        channels_input = [dict(prefix="CH1", origin_x=200.0, origin_y=200.0)]
    if (
        not isinstance(channels_input, list)
        or not channels_input
        or any(not isinstance(ch, dict) for ch in channels_input)
    ):
        raise ValueError("通道须为非空数组，各路映射须为对象")
    retained_ports = shared_nets(data, named, len(channels_input) > 1)
    explicit_shared = "shared_nets" in data
    save_constraints = switches["save_reuse_constraints"]
    recorded = card_note.get("reuse_constraints")
    if (
        recorded
        and card_note.get("constraint_source") != snap.archive_sha256
        and not save_constraints
    ):
        raise ValueError("卡片约束与当前图板来源版本不符，请重新核对")
    if save_constraints and (
        run is None
        or "reuse_constraints" not in data
        or not data.get("card_id")
        or candidate.get("candidate_id") != data["card_id"]
        or set(candidate.get("members", [])) != {p["source_designator"] for p in template_parts}
    ):
        raise ValueError("保存约束须按当前库 card_id 选择完整来源并提供 reuse_constraints")
    constraints: Row = {}
    if "reuse_constraints" in data or recorded:
        constraints = checked_constraints(template_parts, data.get("reuse_constraints", recorded))
        if recorded and constraints != recorded and not save_constraints:
            raise ValueError("当前派生与卡片已有约束冲突，请先明确修订")
    targets = data.get("target_rails", {})

    # 归一化原理图相对坐标（相对左下角原点）
    min_sx = min(p["x"] for p in template_parts)
    min_sy = min(p["y"] for p in template_parts)

    from .reuse_context import _board, host_parts

    host_board, host_context = _board(home, data, live=False)
    host_comps, host_nets = host_parts(host_board)

    derived_components: list[Row] = []
    preserved_wires: list[Row] = []
    pcb_target_poses: dict[str, list[float]] = {}
    missing_materials: list[Row] = []
    applied_materials: dict[str, Row] = {}
    channel_summaries: list[Row] = []
    layout_channels: list[Row] = []
    used_des = set(host_comps.keys())
    host_nets_by_upper = {k.upper(): k for k in host_nets}
    if len(host_nets_by_upper) != len(host_nets):
        raise ValueError("宿主存在仅大小写不同的网络，不能确定对应关系")
    allowed = {n.upper(): host_nets_by_upper.get(n.upper(), n) for n in allowed_host_names(data)}
    all_allowed_host_nets = set(allowed.values())
    all_external_ports: set[str] = set()
    all_private_nets: set[str] = set()
    port_evidence: dict[str, Row] = {}
    board_terminals: dict[str, list[str]] = {}
    for terminal in actual.get("standalone_pads", []):
        if terminal.get("net") and terminal.get("id"):
            board_terminals.setdefault(terminal["net"].upper(), []).append(str(terminal["id"]))
    # 原生母版实例化时，cbb_instantiate 会给带网标的内部线分配这个名称。
    # 旧式直接指定图页也须核对全部端点，不能只凭前缀封闭网络。
    instance_nets = {n for n in named if re.fullmatch(r"PRIVATE_[0-9A-F]{24}", n)}
    if candidate or instance_nets or actual:
        # 即使本次声明共享，也保留原板真实边界；声明本身不证明来源有外接点。
        for part in template_parts:
            for pin_id, name in part["pins"].items():
                net = name.upper()
                if net in port_evidence:
                    continue
                group = partitions[(part["source_designator"], pin_id)][0]
                outside = sorted(f"{d}.{p}" for d, p in group if d not in (members or page_members))
                pcb_key = unnamed_pcb.get(net, net)
                verified = pcb_net_pins.get(pcb_key) == set(group)
                kind = "UNRESOLVED"
                if verified and (outside or board_terminals.get(pcb_key)):
                    kind = "EXTERNAL"
                elif verified and len(group) > 1:
                    kind = "INTERNAL"
                port_evidence[net] = dict(
                    kind=kind,
                    outside_pins=outside,
                    pin_count=len(group),
                    graph_board_verified=verified,
                )
                if pcb_key in board_terminals:
                    port_evidence[net]["standalone_pads"] = sorted(board_terminals[pcb_key])
                if net in unnamed_pcb:
                    port_evidence[net]["board_net"] = source_names[pcb_key]

    for ch_idx, ch in enumerate(channels_input, 1):
        prefix = str(ch.get("prefix") or ch.get("instance_id") or f"CH{ch_idx}").strip().rstrip("_")
        des_map: dict[str, str] = {
            str(k): str(v) for k, v in (ch.get("designator_map") or {}).items()
        }
        port_map = port_mapping(ch, named | set(unnamed))
        resolved_nets: dict[str, str] = {}
        keep_identity = ch.get("keep_identity") is True
        if keep_identity:
            if len(channels_input) != 1 or des_map:
                raise ValueError("沿用原位号只适用于单组且不与位号重映射混用")
            des_map = {t["source_designator"]: t["source_designator"] for t in template_parts}
            if used_des.intersection(des_map):
                raise ValueError("宿主位号重复，请显式重映射")
        ox = float(ch.get("origin_x", 200.0 + (ch_idx - 1) * 420.0))
        oy = float(ch.get("origin_y", 200.0))
        pcb_ax = ch.get("pcb_anchor_x_mil")
        pcb_ay = ch.get("pcb_anchor_y_mil")
        pcb_rot = float(ch.get("group_rotation_deg", 0.0))
        if (pcb_ax is None) != (pcb_ay is None) or not all(
            math.isfinite(float(n)) for n in (pcb_ax, pcb_ay, pcb_rot) if n is not None
        ):
            raise ValueError(f"{prefix} 的 PCB 锚点须同时提供 X、Y，且坐标和旋转角须为有限数值")
        channel_missing = list(missing)
        if pcb_ax is None:
            channel_missing.append(
                f"{prefix} 未指定 pcb_anchor_x_mil 和 pcb_anchor_y_mil，仅保留来源布局"
            )
        source_to_target: dict[str, str] = {}
        target_poses: dict[str, list[float]] = {}
        rad = math.radians(pcb_rot)
        ch_private_map: dict[str, str] = {}
        ch_private: set[str] = set()
        ch_unknown: set[str] = set()
        ch_priv_idx = 0
        ch_members: list[str] = []

        for tp in template_parts:
            src_des = tp["source_designator"]
            base_des = src_des.rsplit("_", 1)[0] if src_des.endswith("_1") else src_des
            mapped = des_map.get(src_des) or des_map.get(base_des)
            new_des = mapped if mapped else f"{prefix}_{base_des}"
            seq = 1
            while new_des in used_des:
                seq += 1
                new_des = f"{mapped or (prefix + '_' + base_des)}_{seq}"
            used_des.add(new_des)
            ch_members.append(new_des)
            source_to_target[src_des] = new_des

            bind = material_bindings.get(src_des) or material_bindings.get(base_des) or {}
            # 替换已标料器件时，不把原型号或原订货号拼进新的器件身份。
            lcsc = str(bind.get("supplier_part") or "").strip()
            mpn = str(bind.get("mpn") or "").strip()
            if not (
                (lcsc and tp["supplier_part"] and lcsc != tp["supplier_part"])
                or (mpn and tp["mpn"] and mpn != tp["mpn"])
                or (bind.get("library_uuid") and bind.get("device_name"))
            ):
                lcsc = lcsc or tp["supplier_part"]
                mpn = mpn or tp["mpn"]
            val = str(bind.get("value") or tp["value"] or "").strip()
            pkg = str(bind.get("package") or tp["package"] or "").strip()
            library_uuid = str(bind.get("library_uuid") or "").strip()
            device_name = str(bind.get("device_name") or "").strip()
            if bind:
                # 记录真正采用的来源位号和目标位号，兼容原生库的 _1 后缀与多路改名。
                if src_des not in applied_materials:
                    applied_materials[src_des] = dict(
                        bind,
                        supplier_part=lcsc,
                        mpn=mpn,
                        value=val,
                        package=pkg,
                        previous={k: tp[k] for k in ("supplier_part", "mpn", "value", "package")},
                        targets=[],
                    )
                applied_materials[src_des]["targets"].append(new_des)
            if not lcsc and not mpn and not (library_uuid and device_name):
                missing_materials.append(
                    dict(
                        channel=prefix,
                        source_designator=src_des,
                        designator=new_des,
                        value=val,
                        package=pkg,
                        source_pins=tp["pins"],
                    )
                )

            mapped_pins: dict[str, str] = {}
            shared_ports: set[str] = set()
            for pnum, raw_net in tp["pins"].items():
                nu = raw_net.upper()
                if nu in port_map or (explicit_shared and nu in retained_ports):
                    mapped = port_map.get(nu, source_names.get(nu, raw_net))
                    if mapped.upper() in host_nets_by_upper:
                        mapped = host_nets_by_upper[mapped.upper()]
                        all_allowed_host_nets.add(mapped)
                    else:
                        all_external_ports.add(mapped)
                    shared_ports.add(mapped)
                elif nu in unnamed and (not candidate or port_evidence[nu]["kind"] == "INTERNAL"):
                    if nu not in ch_private_map:
                        ch_priv_idx += 1
                        ch_private_map[nu] = f"{prefix}_NET{ch_priv_idx}"
                    mapped = ch_private_map[nu]
                else:
                    # 名称保留不产生端口授权，撞宿主网由蓝图统一拦截。
                    mapped = (
                        source_names.get(nu, raw_net)
                        if (keep_identity and nu not in unnamed) or nu in retained_ports
                        else f"{prefix}_{raw_net}"
                    )
                    channel_kind = port_evidence.get(nu, {}).get("kind")
                    if mapped.upper() in allowed and mapped.upper() in host_nets_by_upper:
                        mapped = allowed[mapped.upper()]
                        shared_ports.add(mapped)
                    elif channel_kind == "INTERNAL" and (candidate or nu in instance_nets):
                        ch_private.add(mapped)
                    elif not candidate or channel_kind == "EXTERNAL":
                        all_external_ports.add(mapped)
                    else:
                        ch_unknown.add(mapped)
                if resolved_nets.setdefault(nu, mapped) != mapped:
                    raise ValueError(f"{raw_net} 的来源网络大小写不唯一，请核对映射")
                mapped_pins[pnum] = mapped

            derived_components.append(
                dict(
                    designator=new_des,
                    source_designator=src_des,
                    reuse_run=run.name if run is not None else "",
                    shared_ports=sorted(shared_ports),
                    channel=prefix,
                    value=val,
                    mpn=mpn,
                    supplier_part=lcsc,
                    library_uuid=library_uuid,
                    device_name=device_name,
                    package=pkg,
                    x_10mil=round(ox + (tp["x"] - min_sx), 1),
                    y_10mil=round(oy + (tp["y"] - min_sy), 1),
                    rotation=tp["rotation"],
                    mirror=bool(tp.get("mirror", False)),
                    pins=mapped_pins,
                )
            )
            if (
                pcb_ax is not None
                and pcb_ay is not None
                and src_des in source_poses
                and anchor_des in source_poses
            ):
                px, py, rang, layer = source_poses[src_des]
                ax, ay = source_poses[anchor_des][:2]
                rx, ry = px - ax, py - ay
                tx = float(pcb_ax) + rx * math.cos(rad) - ry * math.sin(rad)
                ty = float(pcb_ay) + rx * math.sin(rad) + ry * math.cos(rad)
                pose = [round(tx, 2), round(ty, 2), round(rang + pcb_rot, 2) % 360]
                target_poses[new_des] = [*pose, layer]
                pcb_target_poses[new_des] = pose

        # 同步平移复制该通道母版原理图上的全部原始导线（自动映射网络名，直接保留原厂/人工画好的图纸布线！）
        dx_sch = ox - min_sx
        dy_sch = oy - min_sy
        for tw in template_wires:
            raw_wnet = str(tw.get("net") or "").strip()
            mapped_wnet = ""
            if raw_wnet:
                wnu = raw_wnet.upper()
                if wnu in resolved_nets:
                    mapped_wnet = resolved_nets[wnu]
                elif wnu in port_map:
                    mapped_wnet = host_nets_by_upper.get(port_map[wnu].upper(), port_map[wnu])
                elif wnu in ch_private_map:
                    mapped_wnet = ch_private_map[wnu]
                elif keep_identity or wnu in retained_ports:
                    mapped_wnet = source_names.get(wnu, raw_wnet)
                else:
                    mapped_wnet = f"{prefix}_{raw_wnet}"
            preserved_wires.append(
                dict(
                    channel=prefix,
                    line=[
                        round(tw["x1"] + dx_sch, 2),
                        round(tw["y1"] + dy_sch, 2),
                        round(tw["x2"] + dx_sch, 2),
                        round(tw["y2"] + dy_sch, 2),
                    ],
                    net=mapped_wnet,
                )
            )

        ch_private.update(ch_private_map.values())
        all_private_nets.update(ch_private)
        layout_channels.append(
            dict(
                prefix=prefix,
                source_to_target=source_to_target,
                source_anchor=anchor_des,
                source_poses=source_poses,
                target_poses=target_poses,
                group_rotation_deg=pcb_rot,
                wire_count=len(template_wires),
                missing=channel_missing,
            )
        )
        channel_summaries.append(
            dict(
                prefix=prefix,
                members=ch_members,
                private_nets=sorted(ch_private),
                unresolved_nets=sorted(ch_unknown),
                port_map=port_map,
                net_map=resolved_nets,
                constraints=channel_constraints(
                    constraints, source_to_target, resolved_nets, targets
                ),
            )
        )

    mapping_review = review_mapping(
        channel_summaries,
        retained_ports,
        actual.get("standalone_pads", []),
        targets,
        explicit_shared,
    )
    blueprint_spec = dict(
        name=f"{page_to_board.get(target_sheet.document.uuid) or '历史模块'}({len(channels_input)}路派生)",
        allowed_host_nets=sorted(all_allowed_host_nets),
        external_ports=sorted(
            all_external_ports | set(str(n) for n in (data.get("external_ports") or []))
        ),
        components=derived_components,
        preserved_wires=preserved_wires,
    )
    if candidate or all_private_nets:
        blueprint_spec["private_nets"] = sorted(all_private_nets)
    bp = build_subcircuit_blueprint(blueprint_spec, host_components=host_comps, host_nets=host_nets)
    if len(pcb_target_poses) == len(derived_components):
        layout_status = "READY"
    elif pcb_target_poses:
        layout_status = "PARTIAL"
    elif source_poses and not missing:
        layout_status = "NO_TARGET"
    else:
        layout_status = "UNAVAILABLE"
    result_lib: Row = dict(
        ok=bool(bp["validated"]) and not missing_materials,
        run=run.name if run is not None else "",
        mode="library_page_derivation",
        source_library=str(lib_path),
        source_sha256=snap.archive_sha256,
        source_board=page_to_board.get(target_sheet.document.uuid) or "",
        source_page_uuid=target_sheet.document.uuid,
        source_members=sorted(members or page_members),
        host_context=host_context,
        verified_net_aliases=aliases,
        port_evidence=port_evidence,
        partial_page=subset,
        copied_segments=len(template_wires),
        channel_count=len(channels_input),
        channels=channel_summaries,
        shared_net_review=mapping_review,
        reuse_constraints=constraints,
        missing_material_bindings=missing_materials,
        copper_free_verified=True,
        synthesize_blueprint=blueprint_spec,
        blueprint=bp,
        pcb_target_poses=pcb_target_poses,
        layout_evidence=dict(
            status=layout_status,
            applied=False,
            source_pcb=pcb_uuid,
            source_count=len(source_poses),
            target_count=len(pcb_target_poses),
            expected_count=len(derived_components),
            wire_count=len(preserved_wires),
            missing=list(dict.fromkeys(msg for item in layout_channels for msg in item["missing"])),
            channels=layout_channels,
        ),
        conditions_note=data.get("operating_conditions")
        or f"已派生原理图蓝图，PCB 位姿可用 {len(pcb_target_poses)}/{len(derived_components)} 件。尚未写入工程，须按原厂手册复核工况。",
    )
    if candidate.get("library_id"):
        result_lib["source_reference"] = {
            k: candidate[k] for k in ("library_id", "candidate_id", "source_type") if k in candidate
        }
    if applied_materials:
        result_lib["applied_materials"] = applied_materials
        if warnings := material_warnings(applied_materials):
            result_lib["material_warnings"] = warnings
    if save_proposals or save_constraints:
        if save_proposals:
            result_lib["material_proposals_saved"] = False
        if save_constraints:
            result_lib["reuse_constraints_saved"] = False
        if result_lib["ok"] and not missing and result_lib["copper_free_verified"]:
            update_note(
                home,
                candidate["library_id"],
                data["card_id"],
                proposals=material_bindings if save_proposals else None,
                constraints=constraints if save_constraints else None,
                source_sha256=snap.archive_sha256,
            )
            if save_proposals:
                result_lib["material_proposals_saved"] = True
            if save_constraints:
                result_lib["reuse_constraints_saved"] = True
    if run is not None:
        put(run / "library-reuse-plan.json", result_lib)
    return result_lib


@reading_library()
def derive_reuse_plan(home: Path, run: Path, data: Row) -> Row:
    """T1.4：从单一母版、历史归档或历史库原生图页派生多路可接线实例，验证共享电源与私网隔离且无历史走线铜皮。"""
    switches = parse_switches(data)
    for flag in ("use_material_proposals", "save_material_proposals", "save_reuse_constraints"):
        if switches[flag] and not data.get("card_id"):
            raise ValueError("保存约束、保存或采用补料建议请指定当前库 card_id")
    if "card_id" in data:
        from .reuse_flow import search_cards

        if any(
            k in data
            for k in (
                "index_run",
                "candidate",
                "candidate_number",
                "candidate_id",
                "source",
                "library_source",
                "archive",
                "source_project",
                "library_board",
                "library_page",
            )
        ):
            raise ValueError("卡片与其他历史来源不能混用")
        match = search_cards(home, data)
        if not match or len(match["candidates"]) != 1:
            raise ValueError("当前库找不到这张卡片，请重新检索")
        if (switches["save_material_proposals"] or switches["use_material_proposals"]) and (
            match["candidates"][0].get("source_type") == "STANDALONE_MASTER"
        ):
            raise ValueError("独立母版请用 instances 逐实例核对物料")
        data = _selected_reuse(home, data, match["candidates"][0])
    else:
        data = _indexed_reuse(home, data)
    if (
        data.get("candidate")
        or data.get("channels")
        or data.get("library_board")
        or data.get("library_page")
    ):
        return _derive_from_library_page(home, run, data)

    if any(key in data for key in ("reuse_constraints", "target_rails", "save_reuse_constraints")):
        raise ValueError("逐网约束仅适用于图页和归档卡片，独立母版请核对实例工况")

    from eda_agent.eda_adapter.cbb_archive import schematic_pin_connections, verify_pin_groups

    from .standalone_instantiation import plan_standalone_instantiation

    instances_input = data.get("instances")
    if not isinstance(instances_input, list) or not instances_input:
        raise ValueError("复用实例化须提供非空 instances 列表")
    if not data.get("host_baseline") and (
        data.get("board_width_mil") is None or data.get("board_height_mil") is None
    ):
        raise ValueError(
            "独立母版派生需要宿主基线 host_baseline，或目标板尺寸 board_width_mil 和 board_height_mil"
        )

    library_root = _active_assets_root(home)
    temp_master_info: Row | None = None
    if data.get("archive") and not data.get("module_id"):
        # 允许直接从只读历史归档临时打包母版用于本次派生，不污染个人历史库。
        source = Path(str(data["archive"])).resolve(strict=True)
        if source.suffix.lower() != ".epro2" or source.stat().st_size > 64 << 20:
            raise ValueError("历史归档须为本地 .epro2 文件")
        temp_lib = run / "temp_master_lib"
        report = check_module(
            source,
            library_root=temp_lib,
            members=data.get("members"),
            anchor=data.get("anchor"),
            module_id=data.get("source_module_id"),
        )
        put(run / "module-check.json", report)
        if report["extraction_blockers"]:
            raise ValueError(f"历史模块提取受阻：{report['extraction_blockers']}")
        card = pack_standalone_module(
            source,
            library_root=temp_lib,
            check=report,
            name=str(data.get("name") or "历史复用模块"),
            summary=str(data.get("summary") or "只读提取的历史复用模块"),
            applicable_conditions=list(
                data.get("applicable_conditions") or ["须按本次工况核对原厂手册"]
            ),
            revision=1,
        )
        library_root = temp_lib
        default_module_id = str(card["module_id"])
        default_revision = int(card["revision"])
        temp_master_info = dict(
            source=str(source),
            module_id=default_module_id,
            revision=default_revision,
            name=card["name"],
            ports=card["ports"],
            private_nets=card["private_nets"],
        )
    else:
        default_module_id = str(data.get("module_id") or "")
        default_revision = int(data.get("revision") or 1)
        if data.get("library_root"):
            library_root = Path(str(data["library_root"])).resolve(strict=True)

    spec_list: list[Row] = []
    for idx, raw_inst in enumerate(instances_input, 1):
        if not isinstance(raw_inst, dict):
            raise ValueError("每个实例规格须为 JSON 对象")
        if raw_inst.get("pcb_anchor_x_mil") is None or raw_inst.get("pcb_anchor_y_mil") is None:
            raise ValueError(f"第 {idx} 个实例缺少目标位置 pcb_anchor_x_mil 和 pcb_anchor_y_mil")
        inst_id = str(raw_inst.get("instance_id") or f"ch{idx}")
        mod_id = str(raw_inst.get("module_id") or default_module_id)
        rev = int(raw_inst.get("revision") or default_revision)
        if not mod_id:
            raise ValueError(f"实例 {inst_id} 缺少 module_id")
        item: Row = dict(
            module_id=mod_id,
            revision=rev,
            instance_id=inst_id,
            port_net_map=dict(raw_inst.get("port_net_map") or {}),
            pcb_anchor_x_mil=float(raw_inst["pcb_anchor_x_mil"]),
            pcb_anchor_y_mil=float(raw_inst["pcb_anchor_y_mil"]),
            group_rotation_deg=float(raw_inst.get("group_rotation_deg", 0)),
        )
        if raw_inst.get("schematic_x_10mil") is not None:
            item["schematic_x_10mil"] = float(raw_inst["schematic_x_10mil"])
        if raw_inst.get("schematic_y_10mil") is not None:
            item["schematic_y_10mil"] = float(raw_inst["schematic_y_10mil"])
        if raw_inst.get("value_overrides"):
            item["value_overrides"] = raw_inst["value_overrides"]
        if raw_inst.get("material_bindings"):
            item["material_bindings"] = raw_inst["material_bindings"]
        spec_list.append(item)

    derived_dir = run / "derived"
    host_baseline = (
        Path(str(data["host_baseline"])).resolve(strict=True) if data.get("host_baseline") else None
    )
    plan = plan_standalone_instantiation(
        library_root=library_root,
        instances_spec=spec_list,
        output_dir=derived_dir,
        plan_id=str(data.get("plan_id") or f"reuse-{run.name}"),
        receiver_friendly_name=str(data.get("receiver_friendly_name") or "复用组合工程"),
        board_width_mil=float(data["board_width_mil"])
        if data.get("board_width_mil") is not None
        else None,
        board_height_mil=float(data["board_height_mil"])
        if data.get("board_height_mil") is not None
        else None,
        host_baseline=host_baseline,
        host_connections=data.get("host_connections"),
        auto_schematic_layout=switches["auto_schematic_layout"],
        require_complete=switches["require_complete"],
    )

    # 逐实例复查：无历史铜皮走线、原理图逐脚接网与清单一致、共享电源与私网隔离统计。
    channel_reports: list[Row] = []
    private_net_owners: dict[str, str] = {}
    shared_net_users: dict[str, list[str]] = {}
    for inst_item in plan.instances:
        archive_path = Path(inst_item.archive_path)
        raw_bytes = archive_path.read_bytes()
        stream = read_epro2(raw_bytes, max_bytes=64 << 20)
        docs = read_documents(stream.content, exported=True)
        (pcb_doc,) = [d for d in docs if d.kind == "PCB"]
        # 核验零历史走线、过孔与铺铜带入。
        pcb_proof = _verify_copper_free_pcb(pcb_doc)
        sch_conns = schematic_pin_connections(raw_bytes)
        expected_map: dict[tuple[str, str], str] = {}
        for m in inst_item.members:
            des = str(m["source_designator"])
            for pin_num, net_name in (m.get("expected_pin_nets") or {}).items():
                expected_map[(des, str(pin_num))] = str(net_name)
        pin_check = verify_pin_groups(sch_conns, expected_map, set(inst_item.private_nets))
        for pnet in inst_item.private_nets:
            if pnet in private_net_owners and private_net_owners[pnet] != inst_item.instance_id:
                raise ValueError(f"跨通道私网串接：{pnet}")
            private_net_owners[pnet] = inst_item.instance_id
        for port_net in set(inst_item.net_renames.values()) | set(inst_item.shared_power_nets):
            if port_net:
                shared_net_users.setdefault(port_net, []).append(inst_item.instance_id)
        channel_reports.append(
            dict(
                instance_id=inst_item.instance_id,
                module_id=inst_item.module_id,
                revision=inst_item.revision,
                derived_archive=str(archive_path),
                archive_sha256=inst_item.archive_sha256,
                port_net_map=dict(inst_item.net_renames),
                shared_power_nets=list(inst_item.shared_power_nets),
                private_nets=list(inst_item.private_nets),
                copper_free_verified=True,
                pcb_component_count=len(pcb_proof["poses"]),
                pcb_pad_count=len(pcb_proof["pads"]),
                schematic_pin_count=len(pin_check),
                pin_wiring_verified=True,
                members=[
                    dict(
                        designator=m["source_designator"],
                        target_x_mil=m["target_x_mil"],
                        target_y_mil=m["target_y_mil"],
                        target_angle_deg=m["target_angle_deg"],
                        expected_pin_nets=m.get("expected_pin_nets", {}),
                    )
                    for m in inst_item.members
                ],
            )
        )

    shared_rails = sorted(net for net, users in shared_net_users.items() if len(users) > 1)
    isolated_signals = sorted(net for net, users in shared_net_users.items() if len(users) == 1)
    summary = dict(
        ok=True,
        run=run.name,
        plan_id=plan.plan_id,
        derived_dir=str(derived_dir),
        plan_file=str(derived_dir / "cbb_instantiation_plan.json"),
        instance_count=len(channel_reports),
        shared_nets=shared_rails,
        channel_unique_nets=isolated_signals,
        private_net_isolation_verified=True,
        copper_free_verified=True,
        pin_wiring_verified=True,
        temp_master=temp_master_info,
        instances=channel_reports,
        conditions_note=data.get("operating_conditions")
        or "须结合原厂数据手册核对实际最高电压、峰值/堵转电流、持续时间与散热条件，不能仅凭历史使用判通过",
    )
    put(run / "reuse-plan.json", summary)
    return summary
