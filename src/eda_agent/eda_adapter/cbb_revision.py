"""仅在内存中派生独立 CBB。复用原生记录与封装，改值件使用私有定义。"""

from __future__ import annotations

import io
import json
from hashlib import sha256
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from .cbb_archive import (
    _det_uuid,
    _extract_device_refs,
    _map_pcb_net,
    _parse_json_uuid,
    _serialize_atom_line,
    _serialize_document,
)
from .records import Atom, Document
from .schematic import SchematicSnapshot, inspect_export

Row = dict[str, Any]
_DESIGN = {"BOARD", "SCH", "SCH_PAGE", "PCB"}
_PART = {
    "Manufacturer Part",
    "Manufacturer",
    "Supplier Part",
    "Supplier",
    "LCSC Part Name",
    "LCSC Part",
    "Part Number",
    "Datasheet",
    "Description",
    "JLCPCB Part Class",
    "Supplier Part Number",
    "Manufacturer Part Number",
    "MPN",
}


def _attrs(doc: Document, ref: str) -> tuple[str, Row]:
    ids = [
        x.data.get("parentId")
        for x in doc.records
        if x.kind == "ATTR" and x.data.get("key") == "Designator" and x.data.get("value") == ref
    ]
    if len(ids) != 1 or not isinstance(ids[0], str):
        raise ValueError(f"{ref} 图板实例缺失或重复")
    pid = ids[0]
    comp = next((x for x in doc.records if x.kind == "COMPONENT" and x.local_id == pid), None)
    if not comp:
        raise ValueError(f"{ref} 实例不存在")
    inline = comp.data.get("attrs") or {}
    if not isinstance(inline, dict):
        raise ValueError("实例属性格式异常")
    attrs = dict(inline)
    for x in doc.records:
        if x.kind == "ATTR" and x.data.get("parentId") == pid:
            k = str(x.data.get("key"))
            if k in attrs:
                raise ValueError(f"{ref} 的 {k} 属性重复")
            attrs[k] = x.data.get("value")
    return pid, attrs


def _device(row: Row) -> str:
    ids = {str(row["Device"])} if row.get("Device") else set()
    if row.get("DeviceName"):
        ids.add(_parse_json_uuid(row["DeviceName"]))
    if len(ids) != 1 or "" in ids:
        raise ValueError("器件库链接不唯一")
    return ids.pop()


def _private_device(doc: Document, key: str, value: str, binding: Row | None) -> tuple[str, Row]:
    if len(doc.records) != 1 or doc.records[0].kind != "META":
        raise ValueError("无法独立派生该器件定义")
    meta = doc.records[0]
    old = meta.data.get("attributes")
    if not isinstance(old, dict) or not old.get("Symbol") or not old.get("Footprint"):
        raise ValueError("缺少器件符号或封装引用")
    attrs = {
        k: v
        for k, v in old.items()
        if k
        in {
            "Symbol",
            "Footprint",
            "Supplier Footprint",
            "Designator",
            "Convert to PCB",
            "Add into BOM",
            "3D Model",
            "3D Model Transform",
            "3D Model Title",
        }
    }
    attrs.update(Value=value, Name="={Value}")
    if binding:
        if old.get("Supplier Footprint") != binding["properties"]["Supplier Footprint"]:
            raise ValueError("已选物料封装与母版不一致，禁止仅靠改值替换封装")
        attrs.update(binding["properties"])
        attrs.update(binding["attributes"])
    return _serialize_atom_line(
        dict(doc.head.header), dict(doc.head.data, uuid=key)
    ) + _serialize_atom_line(
        dict(meta.header),
        dict(
            title=value,
            attributes=attrs,
            tags=meta.data.get("tags", []),
            description="已按目录绑定物料，待实测" if binding else "参数已修改，物料待选型",
            source="",
        ),
    ), attrs if binding else {}


def _patch(attrs: Row, key: str, value: str, bound: Row) -> Row:
    result = dict(attrs)
    for k in attrs:
        if k in bound and k not in {"Designator", "Symbol", "Footprint", "Name"}:
            result[k] = bound[k]
        elif k in _PART:
            result[k] = ""
        elif k == "Device":
            result[k] = key
        elif k == "DeviceName":
            result[k] = json.dumps(dict(uuid=key, name=value), ensure_ascii=False)
        elif k == "Value":
            result[k] = value
        elif k == "Name" and attrs[k]:
            result[k] = "={Value}"
    return result


def _instance(rec: Atom, edits: dict[str, tuple[str, str, Row]]) -> Row:
    data: Row = dict(rec.data)
    if rec.kind == "COMPONENT" and rec.local_id in edits:
        data["attrs"] = _patch(data.get("attrs") or {}, *edits[rec.local_id])
    if rec.kind == "ATTR" and data.get("parentId") in edits:
        k = data["key"]
        data["value"] = _patch({k: data.get("value")}, *edits[data["parentId"]])[k]
    return data


def revise_cbb(raw: bytes, changes: dict[str, tuple[str, str]], *, max_bytes: int) -> bytes:
    """以位号定位双端实例，调用方另以 UID、网络和封装逐项复核。"""
    if not changes:
        raise ValueError("仅支持独立单页原生 CBB 的参数改版")
    seed = sha256(raw).hexdigest() + json.dumps(changes, sort_keys=True)
    result, _ = _rewrite_cbb(raw, changes, max_bytes=max_bytes, seed=seed)
    return result


def _rewrite_cbb(
    raw: bytes,
    changes: dict[str, tuple[str, str]],
    *,
    max_bytes: int,
    seed: str,
    net_renames: dict[str, str] | None = None,
    target_designator: str | None = None,
    materials: dict[str, Row] | None = None,
) -> tuple[bytes, SchematicSnapshot]:
    """实例化与单独改版共用一次图板改写，避免先改值再实例化产生两套文档引用。"""
    docs = inspect_export(raw, max_bytes=max_bytes).documents
    with ZipFile(io.BytesIO(raw)) as z:
        info = json.loads(z.read("project2.json"))
    design = {d.kind: d for d in docs if d.kind in _DESIGN}
    symbols = [
        d
        for d in docs
        if d.kind == "SYMBOL"
        and any(x.kind == "META" and x.data.get("docType") == 17 for x in d.records)
    ]
    if (
        info.get("cbb_project") is not True
        or len(symbols) != 1
        or set(design) != _DESIGN
        or sum(d.kind in _DESIGN for d in docs) != 4
        or any(d.tombstones for d in docs)
    ):
        raise ValueError("仅支持独立单页原生 CBB 的参数改版")
    symbol = symbols[0]
    refs = [
        r.data.get("value")
        for r in symbol.records
        if r.kind == "ATTR" and r.data.get("key") == "Symbol"
    ]
    if refs != [symbol.uuid]:
        raise ValueError("母版模块符号自引用缺失或不唯一")
    title = "CBB-" + _det_uuid(seed, 12)
    remap = {d.uuid: _det_uuid(seed + d.uuid) for d in [*design.values(), *symbols]}
    devices = {d.uuid: d for d in docs if d.kind == "DEVICE"}
    edits: dict[str, dict[str, tuple[str, str, Row]]] = {"PCB": {}, "SCH_PAGE": {}}
    private: dict[str, list[str]] = {}
    expected = {}
    for ref, (old, new) in sorted(changes.items()):
        sch, sa = _attrs(design["SCH_PAGE"], ref)
        pcb, pa = _attrs(design["PCB"], ref)
        dev = _device(sa)
        # 原生实例常以缺失或 null 表示继承 DEVICE.Value。双端均须有可核验的原值。
        if dev != _device(pa) or dev not in devices:
            raise ValueError(f"{ref} 图板器件绑定不一致")
        default = _extract_device_refs(devices[dev])[2].get("Value")
        if (
            any((default if row.get("Value") is None else row["Value"]) != old for row in (sa, pa))
            or not sa.get("Unique ID")
            or sa["Unique ID"] != pa.get("Unique ID")
        ):
            raise ValueError(f"{ref} 图板器件、原值或身份不一致")
        key = _det_uuid(seed + "device:" + ref)
        definition, bound = _private_device(devices[dev], key, new, (materials or {}).get(ref))
        private.setdefault(dev, []).append(definition)
        edits["SCH_PAGE"][sch] = edits["PCB"][pcb] = (key, new, bound)
        expected[ref] = (key, new)
    body = []
    for d in docs:
        if d.uuid in private:
            body.extend(private[d.uuid])
            # 仅当同一定义仍被其他实例使用时才保留原器件。
            if not any(
                d.uuid in str(_instance(x, edits[k]))
                for k in edits
                for x in design[k].records
                if x.kind in ("COMPONENT", "ATTR")
            ):
                continue
        if d.uuid not in remap:
            body.append(_serialize_document(d))
            continue
        body.append(
            _serialize_atom_line(dict(d.head.header), dict(d.head.data, uuid=remap[d.uuid]))
        )
        for rec in d.records:
            header = dict(rec.header)
            row = _instance(rec, edits.get(d.kind, {}))
            if (
                target_designator is not None
                and d.kind in edits
                and rec.kind == "ATTR"
                and row.get("key") == "Designator"
            ):
                row["value"] = target_designator
            if d is symbol and rec.kind == "ATTR" and row.get("key") == "Symbol":
                row["value"] = remap[symbol.uuid]
            if net_renames is not None:
                field = None
                if d.kind == "PCB" and rec.kind == "NET":
                    source, header, row = _map_pcb_net(rec, net_renames)
                    if source not in net_renames:
                        raise ValueError("PCB NET 不属于母版网络")
                elif d.kind == "PCB" and rec.kind == "PAD_NET":
                    field = "padNet"
                elif rec.kind == "ATTR" and (
                    (d is symbol and row.get("key") == "Pin Name")
                    or (d.kind == "SCH_PAGE" and row.get("key") == "NET")
                ):
                    field = "value"
                if field and row.get(field):
                    if row[field] not in net_renames:
                        raise ValueError("原理图、端口或焊盘出现母版之外的网络")
                    row[field] = net_renames[row[field]]
            if rec.kind == "META":
                if d.kind != "SCH_PAGE":
                    row["title"] = title
                for field in ("board", "schematic"):
                    if row.get(field) in remap:
                        row[field] = remap[row[field]]
            body.append(_serialize_atom_line(header, row))
    info.update(title=title)
    if changes:
        info.update(description="独立参数改版，按实例复核选型，未电气签核")
    buf = io.BytesIO()
    with ZipFile(buf, "w") as target:
        for name, text in (
            ("project2.json", json.dumps(info, ensure_ascii=False)),
            (title + ".epru", "".join(body)),
        ):
            target.writestr(ZipInfo(name), text.encode(), compress_type=ZIP_DEFLATED)
    result = buf.getvalue()
    checked = inspect_export(result, max_bytes=max_bytes)
    for d in checked.documents:
        if d.kind in edits:
            for ref, (key, value) in expected.items():
                _, attrs = _attrs(d, target_designator or ref)
                if (
                    _device(attrs) != key
                    or attrs.get("Value", value) != value
                    or any(
                        attrs.get(k)
                        and attrs[k] != (materials or {}).get(ref, {}).get("properties", {}).get(k)
                        for k in _PART
                    )
                ):
                    raise ValueError(f"{ref} 改值或物料解绑回读失败")
    return result, checked
