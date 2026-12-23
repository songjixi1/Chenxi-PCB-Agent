"""半离线单模块陈列工程。按已验收的文档身份解除引用并移除唯一的定义板。"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time_ns
from typing import Any

from .catalog_export import single_board
from .cbb_archive import _serialize_atom_line
from .cbb_live import _copy_scope
from .client import Client, _scratch, validate_records
from .offline import _unique
from .online_project import folder_files
from .records import Document, read_documents

Row = dict[str, Any]


def inventory(index: Path) -> tuple[Row, dict[Path, tuple[Document, ...]]]:
    files = folder_files(index.parent)
    manifest = json.loads(index.read_text("utf-8-sig"), object_pairs_hook=_unique)
    if (
        manifest.get("format") != "folder"
        or manifest.get("cbb_project")
        or manifest["name"] != index.stem
    ):
        raise ValueError("仅支持独立本地展示工程")
    docs = {}
    for name in files:
        path = index.parent / name
        if path == index or name == "eprj3-intro.md":
            continue
        if path.suffix.lower() not in {".esch2", ".epcb2", ".ecfg"}:
            raise ValueError("工程包含未识别资源")
        docs[path] = tuple(read_documents(path.read_bytes(), exported=True, split_library=True))
    return manifest, docs


def prepare(
    index: Path, raw: bytes, catalog: Row, count: int
) -> tuple[Row, dict[Path, bytes | None]]:
    """归档与分文件分别推导变更。全程不新建工程，不接受外部传入删除路径。"""
    scope = _copy_scope(raw)
    ((symbol, definition),) = scope.definitions.items()
    archived = single_board(raw, catalog, count, annotated=True)
    expected = _copy_scope(archived)
    manifest, docs = inventory(index)
    profile = manifest["profile"]
    host = scope.host
    name = definition["boardName"]
    title = catalog["board_name"]
    if profile["boards"][host["boardUuid"]]["title"] != title:
        raise ValueError("主板名与已验收图注不符")
    excluded = set()
    for table, key, keep in (
        ("boards", definition["boardUuid"], host["boardUuid"]),
        ("schematics", definition["schematicUuid"], host["schematicUuid"]),
        ("pcbs", definition["pcbDocUuid"], host["pcbDocUuid"]),
        ("blockSymbols", symbol, None),
    ):
        rows = profile[table]
        if set(rows) != ({key, keep} if keep else {key}) or rows[key]["uuid"] != key:
            raise ValueError("定义板或符号身份不唯一")
        entry = rows.pop(key)
        if (
            entry.get("title", entry.get("name")) != name
            or entry.get("board", definition["boardUuid"]) != definition["boardUuid"]
        ):
            raise ValueError("定义板归属或名称不符")
        excluded.add(key)
    for key in definition["pageUuids"]:
        if profile["sheets"].pop(key)["schematic_uuid"] != definition["schematicUuid"]:
            raise ValueError("定义图页归属不符")
        excluded.add(key)
    if (
        set(profile["sheets"]) != set(host["pageUuids"])
        or manifest.get("boards")
        or manifest.get("block_symbol_attrs_groups")
        or manifest.get("pcb_count") not in (0, 2)
    ):
        raise ValueError("存在其他板或未支持的关联")
    if manifest.get("pcb_count") == 2:
        manifest["pcb_count"] = 1
    changes: dict[Path, bytes | None] = {}
    lost: set[str] = set()
    retained: set[str] = set()
    edits = {"SCH_PAGE": 0, "PCB": 0}
    for path, group in docs.items():
        ids = {d.uuid for d in group}
        if not ids.isdisjoint(excluded):
            if any(
                d.kind not in {"SYMBOL", "FOOTPRINT", "DEVICE", "BLOB", "FONT"}
                and d.uuid not in excluded
                for d in group
            ):
                raise ValueError("定义文档与宿主共用文件，禁止删除")
            lost.update(ids)
            changes[path] = None
            continue
        retained.update(ids)
        original = path.read_bytes()
        lines = original.splitlines(keepends=True)
        for doc in group:
            if doc.uuid not in (host["pcbDocUuid"], catalog["page"]):
                continue
            for atom in doc.records:
                data: Row = dict(atom.data)
                if atom.kind == "ATTR" and data.get("key") == "Reuse Block":
                    if data.get("value") != name or doc.kind != "SCH_PAGE":
                        raise ValueError("原理图存在其他模块关联")
                    edits["SCH_PAGE"] += 1
                    lines[atom.line - 1] = b""
                    continue
                if doc.kind == "PCB" and atom.kind == "COMPONENT":
                    if data.get("attrs", {}).get("Reuse Block") != name:
                        raise ValueError("PCB 器件关联与定义板不符")
                    data["attrs"] = dict(data["attrs"])
                    del data["attrs"]["Reuse Block"]
                    edits["PCB"] += 1
                elif atom.kind == "GROUP" and re.fullmatch(
                    re.escape(name) + r"(?:_\d+)?", str(data.get("title"))
                ):
                    data["title"] = title
                elif atom.kind == "ATTR" and data.get("key") == "@Board Name":
                    data["value"] = title
                else:
                    continue
                lines[atom.line - 1] = _serialize_atom_line(dict(atom.header), data).encode()
        content = b"".join(lines)
        if content != original:
            parsed = read_documents(content, exported=True, split_library=True)
            if {d.uuid for d in parsed} != ids:
                raise ValueError("宿主文件变化超出范围")
            changes[path] = content
    if (
        lost - retained != excluded - {definition["boardUuid"]}
        or retained & excluded
        or set(edits.values()) != {count}
    ):
        raise ValueError("资源将丢失或器件引用数量不符")
    changes[index] = json.dumps(manifest, ensure_ascii=False, indent=2).encode()
    for path in (*docs, index):
        final = changes[path] if path in changes else path.read_bytes()
        if final is not None and any(
            s.encode() in final for s in (*excluded, name, '"Reuse Block"')
        ):
            raise ValueError("发现残留关联，禁止删除")
    files = {
        path.relative_to(index.parent).as_posix(): sha256(body).hexdigest() if body else None
        for path, body in changes.items()
    }
    return dict(
        symbol=symbol,
        definition=definition,
        expected_signature=expected.signature,
        references=edits,
        files=files,
    ), changes


def validate_delta(client: Client, root: Path, path: Path, after: bytes) -> None:
    """按文档及记录身份比较官方诊断，避免删除属性后行号变化造成误判。"""

    def checks(payload: bytes) -> tuple[int, int, int, Counter[tuple[str, str, str, str]]]:
        result = validate_records(client, root, payload, suffix=path.suffix)
        records = {
            r.line: (d.uuid, r.kind, r.local_id)
            for d in read_documents(payload, exported=True, split_library=True)
            for r in (d.head, *d.records, *d.tombstones)
        }
        issues = Counter((code, *records[line]) for code, line in result.issues if line in records)
        if sum(issues.values()) != len(result.issues):
            raise ValueError("格式诊断无法关联记录")
        return result.errors, result.warnings, result.info, issues

    old, new = checks(path.read_bytes()), checks(after)
    if any(a > b for a, b in zip(new[:3], old[:3], strict=True)) or new[3] - old[3]:
        raise ValueError(f"解除关联后新增格式诊断 {path.name}")


def commit(backend: Any, index: Path, before: bytes, root: Path) -> None:
    """仅用受控窗口，先解除主板引用，再更新清单，最后移除已脱离的定义文档。"""
    from .write_permit import require_write

    permit = require_write(backend, "detach_catalog_definition")
    base = permit.baseline
    raw = Path(base["host_archive_path"]).read_bytes()
    if (
        str(index) != base["local_project_path"]
        or sha256(raw).hexdigest() != base["host_archive_sha256"]
        or base != backend._baseline
        or _copy_scope(before) != _copy_scope(raw)
        or not backend._local
        or backend._local.index != index
    ):
        raise ValueError("展示库身份不一致")
    catalog = base["catalog"]
    detail, changes = prepare(index, raw, catalog, len(base["preexisting_components"]))
    if detail != catalog["detach"]["plan"]:
        raise ValueError("分离清单与审批不符")
    local = backend._local
    files = local.files.copy()
    with TemporaryDirectory(dir=_scratch(root)) as tmp:
        staged = {}
        for n, (path, data) in enumerate(changes.items()):
            if data is not None:
                stage = Path(tmp) / f"record-{n}"
                stage.write_bytes(data)
                staged[path] = stage
        for path in sorted(changes, key=lambda p: 2 if changes[p] is None else int(p == index)):
            if (
                local.check() != files
                or time_ns() // 1_000_000 >= permit.expires_ms
                or path.resolve(strict=True) != path
                or not path.is_relative_to(index.parent)
            ):
                raise ValueError("工程被占用、内容变化或授权过期，停止分离")
            rel = str(path.relative_to(index.parent))
            if path in staged:
                if (
                    sha256(staged[path].read_bytes()).hexdigest()
                    != detail["files"][Path(rel).as_posix()]
                ):
                    raise ValueError("临时记录变化")
                os.replace(staged[path], path)
                files[rel] = detail["files"][Path(rel).as_posix()]
            else:
                path.unlink()
                del files[rel]
        if local.check() != files:
            raise ValueError("展示库分文件写回不完整")
        local.files = files
