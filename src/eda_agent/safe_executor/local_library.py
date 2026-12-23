"""从已复验的实测结果提取模块，及一次性空库演练。"""

from __future__ import annotations

import time
from hashlib import sha256
from pathlib import Path

from eda_agent.eda_adapter import client
from eda_agent.eda_adapter import local_skill as native
from eda_agent.eda_adapter import online_project as projects
from eda_agent.eda_adapter.offline import read_epro2
from eda_agent.eda_adapter.records import Document, read_documents
from eda_agent.eda_adapter.write_permit import _window
from eda_agent.historical_assets.module_check import check_module

from . import standalone
from .historical_source import SchematicSnapshot, _meta, folder_snapshot, host_pcbs
from .local_design import record, refresh
from .local_skill import NAME, Row, get, permit, put
from .local_write import backup, exclusive
from .offline_extraction import pack_standalone_module
from .stage1_ledger import digest


def remember(home: Path, run: Path, data: Row, confirm: str | None) -> Row:
    old = record(home, data["receipt"])
    if not (old / "verified.json").exists() or not get(old / "verified.json").get("hard_passed"):
        raise ValueError("只允许保存重开已核对的模块")
    raw = old / "reopened/board.epro2"
    if sha256(raw.read_bytes()).hexdigest() != get(old / "poses.json")["reopened_archive_sha256"]:
        raise ValueError("重开归档已改变")
    root = home / "assets"
    report = check_module(raw, library_root=root, members=data["members"], anchor=data["anchor"])
    put(run / "check.json", report)
    if report["extraction_blockers"]:
        raise ValueError(report["extraction_blockers"])
    key = digest([report, data])
    if not confirm:
        return dict(run=run.name, confirmation=key, name=data["name"], members=data["members"])
    if key != confirm:
        raise ValueError("保存模块的范围已变化")
    card = pack_standalone_module(
        raw,
        library_root=root,
        check=report,
        name=data["name"],
        summary=data["summary"],
        applicable_conditions=data["conditions"],
        revision=data.get("revision", 1),
    )
    return dict(
        run=run.name,
        module=card["module_id"],
        revision=card["revision"],
        sha256=card["master_cbb_sha256"],
        layout=card["pcb_layout"],
    )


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
    key = digest([data, disk, card["card_digest"]])
    if not confirm:
        return dict(
            run=run.name,
            confirmation=key,
            library=str(index),
            name=card["name"],
            revision=card["revision"],
        )
    if key != confirm:
        raise ValueError("演练库版本变化")
    with exclusive(home, index, run):
        item = native.receiver(c, index, env)
        if item.files != disk:
            raise ValueError("演练库已改变")
        backup(home, index, run, disk)
        ticket = permit(run, dict(source=str(index), disk=disk, card=card["card_digest"]))
        put(created / "example-consumed.json", dict(run=run.name), new=True)
        (run / "writing").touch(exist_ok=False)
        result = native.add_example
        with _window(c, "add_example", ticket):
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


def _library_scope(profile: Row, snap: SchematicSnapshot, name: str) -> Row:
    """只接收唯一宿主、单张目录页、无宿主 PCB 元件的原生库。"""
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
    right = max([float(str(r.data.get("x") or 0)) for r in sheet.document.records] + [0.0])
    return dict(
        boardUuid=host,
        pageUuid=page,
        expectedUids=uids,
        definitionCount=len(defs),
        definitionScopes=defs,
        x10mil=int(right) + 500,
        y10mil=100,
    )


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
    marker = get(home / "library.json")
    index = Path(marker["index"])
    if (
        marker["root"] not in env["roots"]
        or marker["account"] != env["account_uuid"]
        or index != Path(marker["root"]) / NAME / (NAME + ".eprj3")
    ):
        raise ValueError("未唯一登记原生库")
    disk = native.receiver(c, index, env).files
    refresh(home)
    raw, card = standalone.load_master_package(home / "assets", data["module"], data["revision"])
    name = card["name"]
    snap = folder_snapshot(index)
    profile = get(index)["profile"]
    scope = _library_scope(profile, snap, name)
    target = dict(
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
        backup(home, index, run, disk)
        ticket = permit(run, target)
        if time.time() > binding["expires"]:
            raise ValueError("入库授权过期")
        put(preview / "consumed.json", dict(run=run.name), new=True)
        (run / "writing").touch(exist_ok=False)
        with _window(c, "append_module", ticket):
            placed = native.append_module(c, home, index, env, raw, name)
        put(run / "placed.json", placed)
        post = native.receiver(c, index, env).files
        put(run / "post.json", post)
        opened = native.check_library(c, home, index, env)
        put(run / "opened.json", opened)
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
        checked = refresh(home)
        (added,) = [r for r in checked["modules"] if r["definition"] and r["board"] == name]
        if len(placed["ids"]) != len(scope["expectedUids"]) + len(proof["poses"]):
            raise ValueError("目录器件增量不符")
        refresh(home, dict(revision=added["revision"], description=card["summary"]))
        if projects.folder_files(index.parent) != post:
            raise ValueError("重开核验期间磁盘变化")
        result = dict(
            run=run.name,
            library=str(index),
            placed=placed,
            opened=opened,
            poses=len(proof["poses"]),
            pads=len(proof["pads"]),
            preserved=True,
            revision=added["revision"],
            name=name,
        )
        put(run / "verified.json", result, new=True)
        return result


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
        for doc in read_documents(path.read_bytes(), exported=True, split_library=True):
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
