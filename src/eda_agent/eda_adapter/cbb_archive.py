"""M9 通用原生 CBB（复用模块）离线裁切与 `.epro2` 打包引擎。

架构边界：
- 位于 `eda_adapter/`，仅由 `safe_executor/` 或受控测试调度；
- 100% 通用、零芯片型号硬编码：接收任意源工程 `.epro2` 归档与目标模块位号集合，
  基于原理图符号引脚几何、导线连通性与 PCB 真实焊盘网表/位姿，自动完成：
  1. 提取目标模块器件及最小依赖库资产（DEVICE / SYMBOL / FOOTPRINT）；
  2. 保留模块内部原版原理图导线，将跨外部共享总线裁剪为整洁引脚引线；
  3. 强制将所有端口、电源、地与需隔离信号的网络名显式写入导线 `ATTR(key="NET")`
     （遵循实证试样 B 法则，确保 `addCbbCircuitFromFile` 100% 保真网表）；
  4. 支持多实例网络重命名（`net_renames`），实现双实例零串扰与共享电源可控合并；
  5. 打包符合嘉立创 Pro 4.1.128 规范的原生 CBB `.epro2`（`project2.json` + `.epru`）
     与伴生相对布局验收清单 `cbb_manifest.json`（含相对坐标、角度、板面、预期全引脚网表）。
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import re
import zipfile
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .board_ingest import _extract_fp_geom
from .pcb import PadNet, _check_pads, _identity, _pad_net, component_uid
from .pin_geometry import native_pin
from .records import Atom, Document
from .schematic import Finding, Instance, SchematicSnapshot, connected_vertices, inspect_export
from .wire_flags import flags_by_wire


@dataclass(frozen=True, slots=True)
class ExtractedCbbBundle:
    """离线提取生成的原生 CBB `.epro2` 归档及其机器可读验收清单。"""

    cbb_name: str
    cbb_uuid: str
    archive_bytes: bytes
    archive_sha256: str
    manifest: dict[str, Any]


def _det_uuid(seed: str, length: int = 16) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:length]


def _f(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return default
    return default


def _i(value: object, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value))
        except ValueError:
            return default
    return default


def _as_dict(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _serialize_atom_line(header: dict[str, Any], body: dict[str, Any]) -> str:
    h_str = json.dumps(header, ensure_ascii=False, separators=(",", ":"))
    b_str = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    return f"{h_str}||{b_str}|\n"


def _serialize_document(doc: Document) -> str:
    out = [_serialize_atom_line(dict(doc.head.header), dict(doc.head.data))]
    for rec in doc.records:
        out.append(_serialize_atom_line(dict(rec.header), dict(rec.data)))
    return "".join(out)


def _point_key(x: float, y: float) -> tuple[float, float]:
    return (round(x, 2), round(y, 2))


def _point_on_segment(
    px: float,
    py: float,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    tol: float = 0.25,
) -> bool:
    if (
        px < min(x1, x2) - tol
        or px > max(x1, x2) + tol
        or py < min(y1, y2) - tol
        or py > max(y1, y2) + tol
    ):
        return False
    dx, dy = x2 - x1, y2 - y1
    seg_len = math.hypot(dx, dy)
    if seg_len < 1e-6:
        return math.hypot(px - x1, py - y1) <= tol
    dist = abs((px - x1) * dy - (py - y1) * dx) / seg_len
    return dist <= tol


def _part_pins(pins: list[dict[str, Any]], part_id: object) -> list[dict[str, Any]]:
    """符号的多个分部各有局部坐标，只取本实例实际使用的引脚。"""
    return [pin for pin in pins if part_id and pin["source"].get("partId") == part_id]


def _extract_symbol_pins(doc: Document) -> list[dict[str, Any]]:
    """提取 SYMBOL 文档内所有引脚及其编号（来自挂在 PIN 上的 ATTR key='Number'）。"""
    pin_attrs: dict[str, dict[str, Any]] = defaultdict(dict)
    for rec in doc.records:
        if rec.kind == "ATTR" and rec.data.get("parentId"):
            pin_attrs[str(rec.data["parentId"])][str(rec.data.get("key") or "")] = rec.data.get(
                "value"
            )
    pins: list[dict[str, Any]] = []
    for rec in doc.records:
        if rec.kind != "PIN":
            continue
        pa = pin_attrs.get(rec.local_id, {})
        pins.append(
            {
                "id": rec.local_id,
                "source": rec.data,
                # 嘉立创 Pro 4.1.128 的符号引脚属性为 "Pin Number"/"Pin Name"；
                # 旧样本可能使用 "Number"/"Name"，两种都识别，禁止回退到图元 local_id 冒充引脚号。
                "number": str(pa.get("Pin Number") or pa.get("Number") or "").strip(),
                "name": str(pa.get("Pin Name") or pa.get("Name") or ""),
                "x": _f(rec.data.get("x")),
                "y": _f(rec.data.get("y")),
                "rotation": _f(rec.data.get("rotation")),
                "length": _f(rec.data.get("length"), 10.0),
            }
        )
    return pins


def schematic_pin_connections(
    archive_bytes: bytes,
    *,
    max_bytes: int = 64 << 20,
) -> dict[tuple[str, str], dict[str, Any]]:
    """读取 CBB 归档原理图，返回每个元件引脚实际接触的 WIRE 及其显式 NET 标签。

    真实嘉立创 EDA 在 CBB 实例化后按原理图连接关系重建 PCB 网表。仅检查 PCB PAD_NET
    不足以发现“归档 PCB 有网、原理图引脚却悬空”的提取缺陷；本函数用于在真实执行前
    对每个预期连接的引脚核验其原理图接触点。内部纯 WIRE 允许无显式 NET 标签，但仍
    必须被 WIRE 接触；命名网络必须在接触 WIRE 上具有相同 NET 标签。
    """
    snapshot = inspect_export(archive_bytes, max_bytes=max_bytes)
    symbol_pins = {
        document.uuid: _extract_symbol_pins(document)
        for document in snapshot.documents
        if document.kind == "SYMBOL"
    }
    connections: dict[tuple[str, str], dict[str, Any]] = {}
    for document in snapshot.documents:
        if document.kind != "SCH_PAGE":
            continue
        attrs_by_parent: dict[str, dict[str, Any]] = defaultdict(dict)
        for record in document.records:
            parent_id = str(record.data.get("parentId") or "")
            if record.kind == "ATTR" and parent_id:
                attrs_by_parent[parent_id][str(record.data.get("key") or "")] = record.data.get(
                    "value"
                )
        wires_by_id = {
            record.local_id: record for record in document.records if record.kind == "WIRE"
        }
        lines_by_group: dict[str, list[Any]] = defaultdict(list)
        for record in document.records:
            if record.kind == "LINE":
                group_id = str(record.data.get("lineGroup") or "")
                if group_id:
                    lines_by_group[group_id].append(record)
        wire_segments: dict[str, list[tuple[float, float, float, float]]] = {}
        for wire_id in wires_by_id:
            wire_segments[wire_id] = [
                (
                    _f(line.data.get("startX")),
                    _f(line.data.get("startY")),
                    _f(line.data.get("endX")),
                    _f(line.data.get("endY")),
                )
                for line in lines_by_group.get(wire_id, [])
            ]
        wire_nets = {
            wire_id: str(attrs_by_parent.get(wire_id, {}).get("NET") or "").strip()
            for wire_id in wires_by_id
        }
        for component in document.records:
            if component.kind != "COMPONENT":
                continue
            component_attrs = attrs_by_parent.get(component.local_id, {})
            designator = str(component_attrs.get("Designator") or "").strip()
            if not designator:
                continue
            symbol_uuid = _extract_attr_uuid(component_attrs, "Symbol", "SymbolName")
            if not symbol_uuid:
                continue
            for pin in _part_pins(symbol_pins.get(symbol_uuid, []), component.data.get("partId")):
                wx, wy, _ = native_pin(component.data, pin["source"])
                touching_wires = [
                    wire_id
                    for wire_id, segments in wire_segments.items()
                    if any(_point_on_segment(wx, wy, x1, y1, x2, y2) for x1, y1, x2, y2 in segments)
                ]
                nets = {wire_nets[wire_id] for wire_id in touching_wires if wire_nets.get(wire_id)}
                key = (designator, str(pin["number"]))
                existing = connections.get(key)
                if existing is None:
                    connections[key] = {
                        "touched": bool(touching_wires),
                        "wire_groups": [(document.uuid, wid) for wid in touching_wires],
                        "nets": sorted(nets),
                    }
                else:
                    existing["wire_groups"].extend((document.uuid, wid) for wid in touching_wires)
                    existing["touched"] = bool(existing["touched"] or touching_wires)
                    existing["nets"] = sorted(set(existing["nets"]) | nets)
    return connections


def verify_pin_groups(
    schematic: dict[tuple[str, str], dict[str, Any]],
    expected: dict[tuple[str, str], str],
    private: set[str] | None = None,
) -> list[dict[str, Any]]:
    """未标线必须在同页同组内覆盖整网端点，不能凭网名前缀或单个接触点放行。"""
    if schematic.keys() != expected.keys():
        raise ValueError("预览的图页引脚、清单与焊盘网络无法逐项对应")
    rows = []
    for key, net in sorted(expected.items()):
        obs = schematic[key]
        groups = obs["wire_groups"]
        if obs["touched"] != bool(net):
            raise ValueError(f"预览引脚 {key} 接线状态与源板不符")
        if not net:
            kind = "未接"
        elif obs["nets"] == [net]:
            kind = "显式"
        elif (
            not obs["nets"]
            and len(groups) == 1
            and (net in private if private is not None else net.startswith("$"))
        ):
            peers = {k for k, v in schematic.items() if groups[0] in v["wire_groups"]}
            if len(peers) < 2 or peers != {k for k, v in expected.items() if v == net}:
                raise ValueError(f"预览引脚 {key} 的匿名线组端点集合不一致")
            kind = "同页同组"
        else:
            raise ValueError(f"预览引脚 {key} 的网标与源板不符")
        rows.append(dict(key=key, net=net, kind=kind, **obs))
    return rows


def _extract_device_refs(doc: Document) -> tuple[str | None, str | None, dict[str, Any]]:
    for rec in doc.records:
        if rec.kind == "META":
            attrs = _as_dict(rec.data.get("attributes"))
            sym = str(attrs.get("Symbol") or "") or None
            fp = str(attrs.get("Footprint") or "") or None
            return sym, fp, attrs
    return None, None, {}


def _parse_json_uuid(raw: Any) -> str:
    if isinstance(raw, str) and raw.startswith("{"):
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                return str(data.get("uuid") or "")
        except json.JSONDecodeError:
            return ""
    return ""


def _extract_attr_uuid(attrs: dict[str, Any], primary_key: str, json_key: str) -> str:
    raw_primary = str(attrs.get(primary_key) or "").strip()
    if raw_primary:
        return raw_primary
    return _parse_json_uuid(attrs.get(json_key))


def _parse_pad_net_id(local_id: str) -> tuple[str, str]:
    """解析 PCB PAD_NET 的键式 id（形如 '["PAD_NET","<comp_pid>","<pad_num>","<pad_id>"]'）。"""
    if local_id.startswith("["):
        try:
            arr = json.loads(local_id)
            if isinstance(arr, list) and len(arr) >= 3 and arr[0] == "PAD_NET":
                return str(arr[1]), str(arr[2])
        except json.JSONDecodeError:
            pass
    return "", ""


def _map_pcb_net(
    rec: Atom,
    renames: dict[str, str],
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """原生 NET 常将网名编码在键式 id 中，正文和键必须按同一个源名同步替换。"""
    header, data = dict(rec.header), dict(rec.data)
    source = str(data.get("name") or rec.local_id)
    if rec.local_id.startswith("["):
        key = json.loads(rec.local_id)
        if not isinstance(key, list) or len(key) != 2 or key[0] != "NET":
            raise ValueError("PCB NET 键式身份不完整")
        source = str(key[1])
        if "name" in data and data["name"] != source:
            raise ValueError("PCB NET 键名与正文不一致")
        header["id"] = json.dumps(
            ["NET", renames.get(source, source)], ensure_ascii=False, separators=(",", ":")
        )
    elif rec.local_id == source:
        header["id"] = renames.get(source, source)
    if "name" in data:
        data["name"] = renames.get(source, source)
    return source, header, data


def module_symbol_identity(snapshot: SchematicSnapshot) -> tuple[str, list[str]]:
    """从母版实读唯一模块符号及其有序端口，复核归档内图板实例与依赖闭合。"""
    docs = {doc.uuid: doc for doc in snapshot.documents}
    modules = [
        doc
        for doc in docs.values()
        if doc.kind == "SYMBOL"
        and any(r.kind == "META" and r.data.get("docType") == 17 for r in doc.records)
    ]
    boards = [doc for doc in docs.values() if doc.kind == "PCB"]
    if len(modules) != 1 or len(boards) != 1 or len(snapshot.sheets) != 1:
        raise ValueError("母版必须有唯一的原生模块符号、原理图页和定义板")
    module = modules[0]
    pins = _extract_symbol_pins(module)
    ports = [pin["name"] for pin in pins]
    if (
        any(not name.strip() or name != name.strip() for name in ports)
        or len(set(ports)) != len(ports)
        or any(pin["number"] != str(i) for i, pin in enumerate(pins, 1))
    ):
        raise ValueError("母版模块符号端口名称或编号不完整")
    # 未命名组不能靠相同的 lineGroup 字段证明物理连通，分裂和退化导线均拒绝。
    for group in snapshot.sheets[0].groups:
        if not group.net:
            connected_vertices(group.segments)
    _check_master_references(snapshot, boards[0], docs)
    return module.uuid, ports


def _check_master_references(
    snapshot: SchematicSnapshot, pcb: Document, docs: dict[str, Document]
) -> None:
    def require(uid: str, kind: str) -> Document:
        if not uid or uid not in docs or docs[uid].kind != kind:
            raise ValueError(f"母版 {kind} 引用缺失或类型不符 {uid}")
        return docs[uid]

    blobs = {r.local_id for d in docs.values() if d.kind == "BLOB" for r in d.records}
    for doc in docs.values():
        if doc.kind == "DEVICE":
            symbol, footprint, _ = _extract_device_refs(doc)
            if symbol:
                require(symbol, "SYMBOL")
            if footprint:
                require(footprint, "FOOTPRINT")
        if doc.kind != "BLOB":
            missing = set(re.findall(r'"blob:([^"]+)"', _serialize_document(doc))) - blobs
            if missing:
                raise ValueError(f"母版缺失 BLOB 引用 {sorted(missing)}")

    attrs: dict[str, dict[str, Any]] = defaultdict(dict)
    pads: dict[str, list[PadNet]] = defaultdict(list)
    findings: list[Finding] = []
    for r in pcb.records:
        if r.kind == "ATTR":
            attrs[str(r.data.get("parentId"))][str(r.data.get("key"))] = r.data.get("value")
        elif r.kind == "PAD_NET":
            pad = _pad_net(r, findings)
            pads[pad.component_id].append(pad)
    components = [r for r in pcb.records if r.kind == "COMPONENT"]
    by_des = {attrs[r.local_id].get("Designator"): r for r in components}
    items = snapshot.sheets[0].instances
    if len(by_des) != len(components) or len(items) != len(components):
        raise ValueError("母版图板器件数量不一致或位号重复")
    for inst in items:
        part = by_des.pop(inst.designator, None)
        if part is None or not inst.uid:
            raise ValueError("母版图板器件身份无法匹配")
        sch = {str(r.data["key"]): r.data.get("value") for r in inst.attributes}
        board = {**_as_dict(part.data.get("attrs")), **attrs[part.local_id]}
        device = _extract_attr_uuid(board, "Device", "DeviceName")
        _, default_fp, _ = _extract_device_refs(require(device, "DEVICE"))
        footprint = _extract_attr_uuid(board, "Footprint", "FootprintName") or default_fp or ""
        if (
            inst.uid != board.get("Unique ID")
            or _extract_attr_uuid(sch, "Device", "DeviceName") != device
            or (_extract_attr_uuid(sch, "Footprint", "FootprintName") or default_fp) != footprint
        ):
            raise ValueError(f"母版图板 UID、器件或实例封装不一致 {inst.designator}")
        require(_extract_attr_uuid(sch, "Symbol", "SymbolName"), "SYMBOL")
        _check_pads(
            part, tuple(pads.pop(part.local_id, [])), require(footprint, "FOOTPRINT"), findings
        )
    if findings or pads or not components:
        raise ValueError("母版实例封装与实际 PAD_NET 的焊盘号、身份或数量不一致")


def _compact_schematic_records(
    records: list[tuple[dict[str, Any], dict[str, Any]]],
    *,
    symbol_pins: dict[str, list[dict[str, Any]]],
    devices_by_uuid: dict[str, Document],
    gap_10mil: float = 35.0,
) -> tuple[list[tuple[dict[str, Any], dict[str, Any]]], dict[str, float]]:
    """按原理图物理连通分量打包刚体子块，将离群孤立子块紧凑码放到主块旁并归一化原点。

    保证：
    - 同一连通子块内的器件、导线与显式网标同步平移，不断开任何一根模块内部导线；
    - 彻底消除源工程跨页/远端孤立退耦电容造成的超大空白占地与多实例原理图重叠。
    """
    comp_ids: list[str] = []
    wire_ids: list[str] = []
    comp_rec_by_id: dict[str, dict[str, Any]] = {}
    attrs_by_parent: dict[str, list[dict[str, Any]]] = defaultdict(list)
    attr_map_by_parent: dict[str, dict[str, Any]] = defaultdict(dict)
    lines_by_wire: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for h, b in records:
        kind = str(h.get("type") or "")
        rid = str(h.get("id") or "")
        if kind == "COMPONENT":
            comp_ids.append(rid)
            comp_rec_by_id[rid] = b
        elif kind == "WIRE":
            wire_ids.append(rid)
        elif kind == "ATTR" and b.get("parentId"):
            pid = str(b["parentId"])
            attrs_by_parent[pid].append(b)
            attr_map_by_parent[pid][str(b.get("key") or "")] = b.get("value")
        elif kind == "LINE" and b.get("lineGroup"):
            lines_by_wire[str(b["lineGroup"])].append(b)

    if not comp_ids:
        return records, {
            "min_x": 0.0,
            "min_y": 0.0,
            "max_x": 0.0,
            "max_y": 0.0,
            "width": 0.0,
            "height": 0.0,
        }

    # Union-Find 连接每个器件与触碰其引脚的导线、以及共享端点的导线
    nodes = [*comp_ids, *wire_ids]
    parent_uf = {n: n for n in nodes}

    def _find(x: str) -> str:
        while parent_uf[x] != x:
            parent_uf[x] = parent_uf[parent_uf[x]]
            x = parent_uf[x]
        return x

    def _union(a: str, b: str) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent_uf[rb] = ra

    wire_segs: dict[str, list[tuple[float, float, float, float]]] = {}
    for wid in wire_ids:
        wire_segs[wid] = [
            (_f(lb.get("startX")), _f(lb.get("startY")), _f(lb.get("endX")), _f(lb.get("endY")))
            for lb in lines_by_wire.get(wid, [])
        ]

    # 导线间共享端点连通
    for i, wa in enumerate(wire_ids):
        segs_a = wire_segs[wa]
        pts_a = [(x1, y1) for x1, y1, _, _ in segs_a] + [(x2, y2) for _, _, x2, y2 in segs_a]
        for wb in wire_ids[i + 1 :]:
            segs_b = wire_segs[wb]
            if any(
                _point_on_segment(px, py, x1, y1, x2, y2)
                for px, py in pts_a
                for x1, y1, x2, y2 in segs_b
            ):
                _union(wa, wb)

    # 器件引脚与导线连通
    comp_pin_pts: dict[str, list[tuple[float, float]]] = {}
    for cid in comp_ids:
        cb = comp_rec_by_id[cid]
        ca = attr_map_by_parent.get(cid, {})
        sym_u = _extract_attr_uuid(ca, "Symbol", "SymbolName")
        dev_u = _extract_attr_uuid(ca, "Device", "DeviceName")
        if not sym_u and dev_u in devices_by_uuid:
            sym_u = _extract_device_refs(devices_by_uuid[dev_u])[0] or ""
        cx, cy = _f(cb.get("x")), _f(cb.get("y"))
        pts: list[tuple[float, float]] = [(cx, cy)]
        for pin in _part_pins(symbol_pins.get(sym_u, []), cb.get("partId")):
            wx, wy, _ = native_pin(cb, pin["source"])
            pts.append((wx, wy))
            for wid in wire_ids:
                if any(
                    _point_on_segment(wx, wy, x1, y1, x2, y2) for x1, y1, x2, y2 in wire_segs[wid]
                ):
                    _union(cid, wid)
        comp_pin_pts[cid] = pts

    # 按连通分量聚合并计算每个子块的紧凑包围盒
    groups: dict[str, dict[str, list[str]]] = defaultdict(lambda: {"comps": [], "wires": []})
    for cid in comp_ids:
        groups[_find(cid)]["comps"].append(cid)
    for wid in wire_ids:
        groups[_find(wid)]["wires"].append(wid)

    # 按「包含器件数量降序，面积降序，首器件坐标」排序，主子块置首
    def _group_bbox(g: dict[str, list[str]]) -> tuple[float, float, float, float]:
        xs: list[float] = []
        ys: list[float] = []
        for cid in g["comps"]:
            for px, py in comp_pin_pts.get(cid, []):
                xs.extend([px - 15.0, px + 15.0])
                ys.extend([py - 15.0, py + 15.0])
        for wid in g["wires"]:
            for x1, y1, x2, y2 in wire_segs.get(wid, []):
                xs.extend([x1, x2])
                ys.extend([y1, y2])
        if not xs:
            return (0.0, 0.0, 40.0, 40.0)
        return (min(xs), min(ys), max(xs), max(ys))

    sorted_roots = sorted(
        groups.keys(),
        key=lambda r: (
            -len(groups[r]["comps"]),
            -(_group_bbox(groups[r])[2] - _group_bbox(groups[r])[0]),
            r,
        ),
    )

    # 主子块放在基准 (40, -40) 处；其余孤立小块整齐竖排码放在主子块右侧紧邻列中
    shift_by_root: dict[str, tuple[float, float]] = {}
    main_root = sorted_roots[0]
    mx0, my0, mx1, my1 = _group_bbox(groups[main_root])
    main_dx = round(40.0 - mx0, 2)
    main_dy = round(-40.0 - my1, 2)
    shift_by_root[main_root] = (main_dx, main_dy)

    side_col_x = round((mx1 + main_dx) + gap_10mil, 2)
    side_cur_top = -40.0
    # 保持方正紧凑长宽比（至少允许右侧叠放 220 单位高度，避免把小电容拉成细长一字排开）
    main_height = max(220.0, my1 - my0)
    side_col_max_w = 0.0

    for root in sorted_roots[1:]:
        gx0, gy0, gx1, gy1 = _group_bbox(groups[root])
        gw = gx1 - gx0
        gh = gy1 - gy0
        # 若当前列已超目标高度，自动换到下一右侧紧邻列
        if side_cur_top < -40.0 and (-40.0 - (side_cur_top - gh)) > main_height + 20.0:
            side_col_x = round(side_col_x + side_col_max_w + gap_10mil, 2)
            side_cur_top = -40.0
            side_col_max_w = 0.0
        dx = round(side_col_x - gx0, 2)
        dy = round(side_cur_top - gy1, 2)
        shift_by_root[root] = (dx, dy)
        side_cur_top = round(side_cur_top - gh - 25.0, 2)
        side_col_max_w = max(side_col_max_w, gw)

    # 对所有记录按其所属连通分量施加刚体平移（保持原器件/导线相对坐标 100% 精确）
    all_xs: list[float] = []
    all_ys: list[float] = []
    for h, b in records:
        kind = str(h.get("type") or "")
        rid = str(h.get("id") or "")
        owner = ""
        if kind in ("COMPONENT", "WIRE"):
            owner = rid
        elif kind == "ATTR" and b.get("parentId"):
            owner = str(b["parentId"])
        elif kind == "LINE" and b.get("lineGroup"):
            owner = str(b["lineGroup"])
        if owner not in parent_uf:
            continue
        dx, dy = shift_by_root[_find(owner)]
        if kind == "COMPONENT":
            b["x"] = round(_f(b.get("x")) + dx, 2)
            b["y"] = round(_f(b.get("y")) + dy, 2)
            all_xs.append(float(b["x"]))
            all_ys.append(float(b["y"]))
        elif kind == "ATTR":
            if isinstance(b.get("x"), (int, float)):
                b["x"] = round(_f(b.get("x")) + dx, 2)
            if isinstance(b.get("y"), (int, float)):
                b["y"] = round(_f(b.get("y")) + dy, 2)
        elif kind == "LINE":
            b["startX"] = round(_f(b.get("startX")) + dx, 2)
            b["startY"] = round(_f(b.get("startY")) + dy, 2)
            b["endX"] = round(_f(b.get("endX")) + dx, 2)
            b["endY"] = round(_f(b.get("endY")) + dy, 2)
            all_xs.extend([float(b["startX"]), float(b["endX"])])
            all_ys.extend([float(b["startY"]), float(b["endY"])])

    if not all_xs:
        bbox_info = {
            "min_x": 0.0,
            "min_y": 0.0,
            "max_x": 0.0,
            "max_y": 0.0,
            "width": 0.0,
            "height": 0.0,
        }
    else:
        min_x, max_x = round(min(all_xs), 2), round(max(all_xs), 2)
        min_y, max_y = round(min(all_ys), 2), round(max(all_ys), 2)
        bbox_info = {
            "min_x": min_x,
            "min_y": min_y,
            "max_x": max_x,
            "max_y": max_y,
            "width": round(max_x - min_x, 2),
            "height": round(max_y - min_y, 2),
        }
    return records, bbox_info


def _fit_rebound_instance(
    slot: Instance,
    adopted: Instance,
    before: dict[str, str],
    after: dict[str, str],
    symbols: dict[str, list[dict[str, Any]]],
) -> tuple[Atom, list[Atom]]:
    """将换入符号刚体对齐原线端；无极性对调资格由执行器先核实，这里再验实际脚位。"""
    old_pins = _part_pins(symbols.get(slot.symbol or "", []), slot.part)
    new_pins = _part_pins(symbols.get(adopted.symbol or "", []), adopted.part)
    points = {pin["number"]: native_pin(slot.source.data, pin["source"])[:2] for pin in old_pins}
    if (
        not points
        or len(points) != len(old_pins)
        or points.keys() != before.keys()
        or {p["number"] for p in new_pins} != after.keys()
        or len(new_pins) != len(after)
    ):
        raise ValueError("等价换绑缺少一一对应的符号引脚")
    if before != after:
        if len(before) != 2 or len(after) != 2 or sorted(before.values()) != sorted(after.values()):
            raise ValueError("等价换绑的引脚网络不一致")
        by_net = {before[number]: point for number, point in points.items()}
        if len(by_net) != 2:
            raise ValueError("无法确定换绑后的引脚对应关系")
        points = {number: by_net[net] for number, net in after.items()}

    # 符号原点可以偏心，不能仅在原位置旋转 180 度；按首脚反求原点并复核所有脚。
    body = dict(adopted.source.data)
    body.update(x=0, y=0, isMirror=slot.source.data["isMirror"], yAxisDirection="down")
    for delta in (0, 180, 90, 270):
        body["rotation"] = (_f(slot.source.data["rotation"]) + delta) % 360
        offsets = {pin["number"]: native_pin(body, pin["source"])[:2] for pin in new_pins}
        first = next(iter(points))
        x = points[first][0] - offsets[first][0]
        y = points[first][1] - offsets[first][1]
        if all(math.dist((u + x, v + y), points[k]) < 1e-7 for k, (u, v) in offsets.items()):
            body.update(x=x, y=y)
            break
    else:
        raise ValueError("换入符号无法与原版导线逐脚对齐")

    labels = {a.data["key"]: a.data for a in slot.attributes}
    fields = []
    for attr in adopted.attributes:
        field = dict(attr.data, parentId=slot.source.local_id)
        original = labels.get(field["key"])
        for axis in ("x", "y"):
            if original is not None:
                field[axis] = original.get(axis)
            elif isinstance(field.get(axis), (int, float)):
                field[axis] = _f(field[axis]) + _f(body[axis]) - _f(adopted.source.data[axis])
        fields.append(replace(attr, data=field))
    return replace(slot.source, data=body), fields


def extract_native_cbb_from_epro2(
    source_epro2: Path,
    *,
    cbb_name: str,
    component_designators: list[str],
    anchor_designator: str | None = None,
    net_renames: dict[str, str] | None = None,
    description: str = "由 AI Hardware Agent 自动提取的原生复用模块",
    max_bytes: int = 32 * 1024 * 1024,
    source_payload: bytes | None = None,
    standalone: bool = False,
    schematic_rebinds: dict[str, str] | None = None,
    port_nets: set[str] | None = None,
) -> ExtractedCbbBundle:
    """从任意真实嘉立创 `.epro2` 工程中离线裁切并打包标准原生 CBB `.epro2` 归档。

    Args:
        source_epro2: 源工程 `.epro2` 文件路径（只读）。
        cbb_name: 生成的原生 CBB 模块名称。
        component_designators: 属于该模块的实体器件位号清单。
        anchor_designator: 相对 PCB 布局原点锚点器件位号（默认取 `component_designators[0]`）。
        net_renames: 可选网名重写表，用于多实例零串扰。
        description: 模块描述。
        max_bytes: `.epru` 解压字节上限。
        source_payload: 执行器已核验的同一份源归档字节，传入时不再按路径读取。
        standalone: 保留未命名私有线组，以便执行器逐组核对端点集合。
        schematic_rebinds: 已确认的原位号到换入位号映射，目标清单使用换入后的位号。
        port_nets: 明确指定的边界源网名，必须包含所有有外部焊盘的成员网络。
    """
    if not component_designators:
        raise ValueError("目标模块器件位号列表不能为空")
    target_order = list(dict.fromkeys(d.strip() for d in component_designators if d.strip()))
    target_set = set(target_order)
    anchor_des = anchor_designator or target_order[0]
    if anchor_des not in target_set:
        raise ValueError(f"锚点位号 {anchor_des} 不在目标模块成员列表 {target_order} 中")
    renames = {str(k): str(v) for k, v in (net_renames or {}).items()}
    rebinds = schematic_rebinds or {}
    if (
        rebinds.keys() & target_set
        or not set(rebinds.values()) <= target_set
        or len(set(rebinds.values())) != len(rebinds)
        or (not standalone and (rebinds or port_nets is not None))
    ):
        raise ValueError("母版换绑目标与提取范围不一致")
    if standalone and (
        not cbb_name.strip()
        or cbb_name in (".", "..")
        or any(char in cbb_name for char in ("/", "\\", ":", "\x00"))
    ):
        raise ValueError("母版名称不允许作为路径使用")

    raw_bytes = source_epro2.read_bytes() if source_payload is None else source_payload
    source_sha = hashlib.sha256(raw_bytes).hexdigest()
    snap = inspect_export(raw_bytes, max_bytes=max_bytes)

    docs_by_type: dict[str, list[Document]] = defaultdict(list)
    symbols_by_uuid: dict[str, Document] = {}
    devices_by_uuid: dict[str, Document] = {}
    footprints_by_uuid: dict[str, Document] = {}
    symbol_pins: dict[str, list[dict[str, Any]]] = {}

    for doc in snap.documents:
        docs_by_type[doc.kind].append(doc)
        if doc.kind == "SYMBOL":
            symbols_by_uuid[doc.uuid] = doc
            symbol_pins[doc.uuid] = _extract_symbol_pins(doc)
        elif doc.kind == "DEVICE":
            devices_by_uuid[doc.uuid] = doc
        elif doc.kind == "FOOTPRINT":
            footprints_by_uuid[doc.uuid] = doc

    # 1. 仅允许唯一的源 PCB 文档，获取目标成员的精确 PCB 位姿与焊盘网表
    pcb_docs = docs_by_type.get("PCB") or []
    if not pcb_docs:
        raise ValueError(f"源归档 {source_epro2} 中未找到 PCB 文档")
    if len(pcb_docs) != 1:
        raise ValueError("归档含多个 PCB，须先明确宿主与定义板")
    src_pcb = pcb_docs[0]

    pcb_attrs: dict[str, dict[str, Any]] = defaultdict(dict)
    pcb_fields: dict[str, list[Atom]] = defaultdict(list)
    pcb_pad_nets: dict[str, dict[str, str]] = defaultdict(dict)
    pcb_comps_by_des: dict[str, Atom] = {}
    replaced_pcbs: dict[str, str] = {}
    pcb_comp_pid_set: set[str] = set()
    pcb_des_by_pid: dict[str, str] = {}

    for rec in src_pcb.records:
        if rec.kind == "ATTR" and rec.data.get("parentId"):
            parent = str(rec.data["parentId"])
            pcb_fields[parent].append(rec)
            pcb_attrs[parent][str(rec.data.get("key") or "")] = rec.data.get("value")
        elif rec.kind == "PAD_NET":
            cid, pnum = _parse_pad_net_id(rec.local_id)
            if not cid:
                cid = str(rec.data.get("componentId") or "")
                pnum = str(rec.data.get("padNumber") or "")
            net = rec.data.get("padNet", rec.data.get("net"))
            if (
                not cid.strip()
                or not pnum.strip()
                or not isinstance(net, str)
                or net != net.strip()
            ):
                raise ValueError("源 PCB 焊盘缺少明确端点或网络证据")
            if pcb_pad_nets[cid].setdefault(pnum, net) != net:
                raise ValueError("源 PCB 同一引脚的焊盘网络冲突")

    for rec in src_pcb.records:
        if rec.kind != "COMPONENT":
            continue
        pa = pcb_attrs.get(rec.local_id, {})
        des = str(pa.get("Designator") or "")
        if des in rebinds:
            if des in replaced_pcbs:
                raise ValueError(f"换出 PCB 器件位号不唯一 {des}")
            replaced_pcbs[des] = rec.local_id
        if des in target_set:
            fields = tuple(pcb_fields[rec.local_id])
            identity = _identity(fields, [])
            uid = component_uid(rec, fields, identity)
            if des in pcb_comps_by_des or not uid or identity.get("Designator") != des:
                raise ValueError("目标位号重复或缺 PCB UID")
            pa["Unique ID"] = uid
            pcb_comps_by_des[des] = rec
            pcb_comp_pid_set.add(rec.local_id)
            pcb_des_by_pid[rec.local_id] = des

    missing_pcb = sorted(target_set - set(pcb_comps_by_des))
    if missing_pcb:
        raise ValueError(f"源 PCB 中缺少以下目标器件位号：{missing_pcb}")

    # 统计源主 PCB 上每条网络是否连到模块外器件（用于准确划分内部私有网与外部端口/公共电源网）
    external_pcb_nets: set[str] = set()
    internal_pcb_nets: set[str] = set()
    for cid, pmap in pcb_pad_nets.items():
        is_member = cid in pcb_comp_pid_set
        for net in pmap.values():
            if not net:
                continue
            if is_member:
                internal_pcb_nets.add(net)
            else:
                external_pcb_nets.add(net)

    def _map_net(net_name: str) -> str:
        if not net_name:
            return ""
        return renames.get(net_name, net_name)

    boundary = internal_pcb_nets & external_pcb_nets
    if port_nets is not None:
        if not boundary <= port_nets <= internal_pcb_nets:
            raise ValueError("母版边界端口未覆盖真实板外网络或包含未知网络")
        boundary = port_nets
    if standalone and (
        not renames.keys() <= boundary
        or any(not value or value != value.strip() for value in renames.values())
        or len({_map_net(net) for net in internal_pcb_nets}) != len(internal_pcb_nets)
    ):
        raise ValueError("端口别名必须唯一且不得覆盖内部私有网")

    rebound: dict[str, tuple[Atom, list[Atom]]] = {}
    if rebinds:
        instances = [
            inst
            for sheet in snap.sheets
            for inst in sheet.instances
            if inst.designator in rebinds or inst.designator in rebinds.values()
        ]
        indexed = {inst.designator: inst for inst in instances}
        if (
            len(indexed) != len(instances)
            or len(instances) != 2 * len(rebinds)
            or replaced_pcbs.keys() != rebinds.keys()
        ):
            raise ValueError("换绑图板实例身份缺失或重复")
        for old, new in rebinds.items():
            rebound[old] = _fit_rebound_instance(
                indexed[old],
                indexed[new],
                pcb_pad_nets[replaced_pcbs[old]],
                pcb_pad_nets[pcb_comps_by_des[new].local_id],
                symbol_pins,
            )

    # 2. 在原理图页中定位全部目标实体器件、收集其连线并显式写入网络标签
    sch_pages = docs_by_type.get("SCH_PAGE") or []
    if not sch_pages:
        raise ValueError(f"源归档 {source_epro2} 中未找到 SCH_PAGE 文档")

    selected_sch_records: list[tuple[dict[str, Any], dict[str, Any]]] = []
    found_sch_des: set[str] = set()
    used_device_uuids: set[str] = set()
    used_symbol_uuids: set[str] = set()
    used_footprint_uuids: set[str] = set()
    explicit_wire_nets_written: dict[str, str] = {}
    default_sheet_symbol_uuid: str | None = None
    drawing_frame_records: list[tuple[dict[str, Any], dict[str, Any]]] = []

    for cfg in docs_by_type.get("CONFIG") or []:
        for rec in cfg.records:
            if rec.kind == "META" and rec.data.get("defaultSheet"):
                default_sheet_symbol_uuid = str(rec.data["defaultSheet"])

    page_offset_x = 0.0
    max_ticket = 10000

    wire_flags = flags_by_wire(snap)
    for page_doc in sch_pages:
        attrs_by_parent: dict[str, list[Atom]] = defaultdict(list)
        attr_map_by_parent: dict[str, dict[str, Any]] = defaultdict(dict)
        wires_by_id: dict[str, Atom] = {}
        lines_by_group: dict[str, list[Atom]] = defaultdict(list)
        comp_atoms: list[Atom] = []

        for rec in page_doc.records:
            tkt = rec.header.get("ticket")
            if isinstance(tkt, int) and tkt > max_ticket:
                max_ticket = tkt
            if rec.kind == "ATTR" and rec.data.get("parentId"):
                pid = str(rec.data["parentId"])
                attrs_by_parent[pid].append(rec)
                attr_map_by_parent[pid][str(rec.data.get("key") or "")] = rec.data.get("value")
            elif rec.kind == "WIRE":
                wires_by_id[rec.local_id] = rec
            elif rec.kind == "LINE" and rec.data.get("lineGroup"):
                lines_by_group[str(rec.data["lineGroup"])].append(rec)
            elif rec.kind == "COMPONENT":
                comp_atoms.append(rec)

        # 查找本页包含的目标器件、外部实体器件、以及辅助电源/端口符号
        page_targets: list[Atom] = []
        external_entity_pins: set[tuple[float, float]] = set()

        for comp in comp_atoms:
            ca = attr_map_by_parent.get(comp.local_id, {})
            des = str(ca.get("Designator") or "").strip()
            dev_u = _extract_attr_uuid(ca, "Device", "DeviceName")
            sym_u = _extract_attr_uuid(ca, "Symbol", "SymbolName")
            if not sym_u and dev_u in devices_by_uuid:
                sym_u = _extract_device_refs(devices_by_uuid[dev_u])[0] or ""

            # 记录第一页的图框（用于保持合法原理图页面上下文）
            is_frame = "Drawing-Symbol" in str(ca.get("DeviceName") or "") or (
                dev_u in devices_by_uuid
                and any(
                    "Drawing-Symbol" in str(r.data.get("title") or "")
                    for r in devices_by_uuid[dev_u].records
                    if r.kind == "META"
                )
            )
            if not drawing_frame_records and is_frame:
                drawing_frame_records.append((dict(comp.header), dict(comp.data)))
                for a_rec in attrs_by_parent.get(comp.local_id, []):
                    drawing_frame_records.append((dict(a_rec.header), dict(a_rec.data)))
                if dev_u:
                    used_device_uuids.add(dev_u)
                if sym_u:
                    used_symbol_uuids.add(sym_u)
                continue

            pins = _part_pins(symbol_pins.get(sym_u, []), comp.data.get("partId"))

            if des in rebound:
                comp, fields_for_slot = rebound[des]
                attrs_by_parent[comp.local_id] = fields_for_slot
                ca = {str(a.data["key"]): a.data.get("value") for a in fields_for_slot}
                attr_map_by_parent[comp.local_id] = ca
                des = rebinds[des]
            elif des not in target_set or des in rebinds.values():
                # 换入器件原先所在的原理图线组同样属于外部，避免引入外部母线。
                if not des or not ca.get("Unique ID"):
                    continue
                for pin in pins:
                    wx, wy, _ = native_pin(comp.data, pin["source"])
                    external_entity_pins.add(_point_key(wx, wy))
                continue
            if des in found_sch_des or ca.get("Unique ID") != pcb_attrs[
                pcb_comps_by_des[des].local_id
            ].get("Unique ID"):
                raise ValueError("原理图目标重复或 UID 与 PCB 不符")
            page_targets.append(comp)
            found_sch_des.add(des)

        if not page_targets:
            continue

        # 构建本页每条 WIRE 的几何线段与网络名来源
        wire_segments: dict[str, list[tuple[float, float, float, float]]] = {}
        wire_existing_net: dict[str, str] = {}
        for wid in wires_by_id:
            segs: list[tuple[float, float, float, float]] = []
            for lrec in lines_by_group.get(wid, []):
                segs.append(
                    (
                        _f(lrec.data.get("startX")),
                        _f(lrec.data.get("startY")),
                        _f(lrec.data.get("endX")),
                        _f(lrec.data.get("endY")),
                    )
                )
            wire_segments[wid] = segs
            w_attrs = attr_map_by_parent.get(wid, {})
            if str(w_attrs.get("NET") or "").strip():
                wire_existing_net[wid] = str(w_attrs["NET"]).strip()

        def _wire_touches_point(
            wid: str,
            px: float,
            py: float,
            seg_map: dict[str, list[tuple[float, float, float, float]]] = wire_segments,
        ) -> bool:
            return any(
                _point_on_segment(px, py, x1, y1, x2, y2) for x1, y1, x2, y2 in seg_map.get(wid, [])
            )

        # 为每个目标器件的每个引脚查找连接的 WIRE 与真实网络名
        wire_touched_by_targets: dict[str, list[tuple[str, str, float, float, float, str]]] = (
            defaultdict(list)
        )
        wire_touches_external: dict[str, bool] = {}
        for wid, segs in wire_segments.items():
            if not segs:
                wire_touches_external[wid] = False
                continue
            wire_touches_external[wid] = any(
                _point_on_segment(ex, ey, x1, y1, x2, y2)
                for ex, ey in external_entity_pins
                for x1, y1, x2, y2 in segs
            )

        # 记录每个目标器件及所有子 ATTR（顺带应用多页防重叠水平偏移）
        target_points: set[tuple[float, float]] = set()
        target_pin_stub_requests: list[tuple[str, str, float, float, float, str]] = []
        for comp in page_targets:
            ca = attr_map_by_parent.get(comp.local_id, {})
            des = str(ca.get("Designator") or "").strip()
            dev_u = _extract_attr_uuid(ca, "Device", "DeviceName")
            sym_u = _extract_attr_uuid(ca, "Symbol", "SymbolName")
            if dev_u in devices_by_uuid:
                used_device_uuids.add(dev_u)
                d_sym, d_fp, _ = _extract_device_refs(devices_by_uuid[dev_u])
                if d_sym:
                    used_symbol_uuids.add(d_sym)
                if d_fp:
                    used_footprint_uuids.add(d_fp)
                if not sym_u and d_sym:
                    sym_u = d_sym
            if sym_u:
                used_symbol_uuids.add(sym_u)
            fp_u = _extract_attr_uuid(ca, "Footprint", "FootprintName")
            if fp_u in footprints_by_uuid:
                used_footprint_uuids.add(fp_u)

            c_body = dict(comp.data)
            cx = _f(c_body.get("x"))
            c_body["x"] = cx + page_offset_x
            selected_sch_records.append((dict(comp.header), c_body))

            for a_rec in attrs_by_parent.get(comp.local_id, []):
                ab = dict(a_rec.data)
                if isinstance(ab.get("x"), (int, float)):
                    ab["x"] = _f(ab.get("x")) + page_offset_x
                selected_sch_records.append((dict(a_rec.header), ab))

            pcb_pid = pcb_comps_by_des[des].local_id
            comp_pcb_nets = pcb_pad_nets.get(pcb_pid, {})

            pins = _part_pins(symbol_pins.get(sym_u, []), comp.data.get("partId"))
            if (
                not pins
                or any(not pin["number"] for pin in pins)
                or len({pin["number"] for pin in pins}) != len(pins)
            ):
                raise ValueError(f"目标器件 {des} 的符号分部或引脚身份不完整")
            for pin in pins:
                wx, wy, out_ang = native_pin(comp.data, pin["source"])
                target_points.add((wx, wy))
                pnum = pin["number"]
                pcb_net = comp_pcb_nets.get(pnum, "")
                hit_wids = [wid for wid in wires_by_id if _wire_touches_point(wid, wx, wy)]
                if hit_wids:
                    for wid in hit_wids:
                        wire_touched_by_targets[wid].append((des, pnum, wx, wy, out_ang, pcb_net))
                elif pcb_net:
                    # 引脚在原理图上直接接电源/网络端口符号而无中间 WIRE（典型情况）→ 生成短引线 + 显式 NET 标签
                    target_pin_stub_requests.append((des, pnum, wx, wy, out_ang, pcb_net))

        # 处理与目标引脚相接的所有 WIRE：
        # - 若该 WIRE 未触碰外部实体器件：完整保留该 WIRE 与全部 LINE，并强制写入显式 NET ATTR；
        # - 若该 WIRE 触碰外部实体器件（例如跨整页的 12v/GND/5V 干线）：为该 WIRE 上的每个目标引脚生成干净短引线 + 显式 NET ATTR，彻底切掉外部长尾巴！
        for wid, pin_hits in sorted(wire_touched_by_targets.items()):
            # 在改名、生成短引线前交叉核验。禁止按遍历顺序选择第一个网名。
            names = {f.name for f in wire_flags.get((page_doc.uuid, wid), ())}
            if wid in wire_existing_net:
                names.add(wire_existing_net[wid])
            names.update(hit[5] for hit in pin_hits if hit[5])
            if len(names) > 1:
                raise ValueError(
                    f"图板证据冲突，线组 {page_doc.uuid}::{wid} 有多个网名 {sorted(names)}"
                )
            inferred_net = next(iter(names), "")
            mapped_net = _map_net(inferred_net) if inferred_net else ""

            if wire_touches_external.get(wid, False):
                for des, pnum, wx, wy, out_ang, pcb_net in pin_hits:
                    net_for_stub = pcb_net or inferred_net
                    if net_for_stub:
                        target_pin_stub_requests.append((des, pnum, wx, wy, out_ang, net_for_stub))
                continue

            # 原生档也会用值为空的 NET 属性表示纯导线，不能借此把板侧推导伪装成源网标。
            need_explicit = bool(mapped_net) and (
                inferred_net in boundary
                or inferred_net in renames
                or wid in wire_existing_net
                or bool(wire_flags.get((page_doc.uuid, wid)))
                or (not standalone and not inferred_net.startswith("$"))
            )
            w_atom = wires_by_id[wid]
            selected_sch_records.append((dict(w_atom.header), dict(w_atom.data)))
            segs = wire_segments.get(wid, [])
            for lrec in lines_by_group.get(wid, []):
                lb = dict(lrec.data)
                lb["startX"] = _f(lb.get("startX")) + page_offset_x
                lb["endX"] = _f(lb.get("endX")) + page_offset_x
                selected_sch_records.append((dict(lrec.header), lb))

            has_net_attr = False
            for a_rec in attrs_by_parent.get(wid, []):
                ab = dict(a_rec.data)
                if isinstance(ab.get("x"), (int, float)):
                    ab["x"] = _f(ab.get("x")) + page_offset_x
                if str(ab.get("key") or "") == "NET":
                    has_net_attr = True
                    if mapped_net and (not standalone or need_explicit):
                        ab["value"] = mapped_net
                        ab["valueVisible"] = True
                        explicit_wire_nets_written[wid] = mapped_net
                selected_sch_records.append((dict(a_rec.header), ab))

            # 若该 WIRE 原本没有显式 NET 属性（例如仅靠 GND/12v/3V3/5V 符号或跨外部端口连接，或被重命名）→ 强制补写显式 ATTR(key="NET")
            if not has_net_attr and need_explicit and segs:
                max_ticket += 1
                sx, sy, ex, ey = segs[0]
                ax = round((sx + ex) / 2.0 + page_offset_x, 2)
                ay = round((sy + ey) / 2.0, 2)
                attr_id = _det_uuid(f"explicit-net-{cbb_name}-{wid}-{mapped_net}")
                selected_sch_records.append(
                    (
                        {"type": "ATTR", "ticket": max_ticket, "id": attr_id},
                        {
                            "x": ax,
                            "y": ay,
                            "rotation": 0,
                            "color": None,
                            "fontFamily": None,
                            "fontSize": None,
                            "fontWeight": None,
                            "italic": None,
                            "underline": None,
                            "align": None,
                            "value": mapped_net,
                            "keyVisible": False,
                            "valueVisible": True,
                            "key": "NET",
                            "fillColor": None,
                            "parentId": wid,
                            "zIndex": 3,
                            "locked": False,
                        },
                    )
                )
                explicit_wire_nets_written[wid] = mapped_net

        # 为直接挂电源符号或从共享干线裁断的目标引脚生成整洁短引线 + 显式 NET ATTR
        for idx_stub, (des, pnum, wx, wy, out_ang, stub_net) in enumerate(target_pin_stub_requests):
            # 直接引出与裁断干线均保留源名，在此统一改名一次。
            mapped_stub = _map_net(stub_net)
            if not mapped_stub:
                continue
            rad = math.radians(out_ang)
            # 两根相对引出线各至多占相邻引脚间距的三分之一，防止端点吸附到邻脚。
            length = min(
                20.0,
                min(
                    (
                        math.hypot(x - wx, y - wy) / 3
                        for x, y in target_points
                        if (x, y) != (wx, wy)
                    ),
                    default=20.0,
                ),
            )
            if length <= 0.5:
                raise ValueError(f"引脚 {des}.{pnum} 间距不足，无法生成独立引出线")
            ex = round(wx + length * math.cos(rad), 2)
            ey = round(wy + length * math.sin(rad), 2)
            wid = _det_uuid(f"stub-wire-{cbb_name}-{des}-{pnum}-{idx_stub}")
            lid = _det_uuid(f"stub-line-{cbb_name}-{des}-{pnum}-{idx_stub}")
            aid = _det_uuid(f"stub-attr-{cbb_name}-{des}-{pnum}-{idx_stub}")
            max_ticket += 1
            selected_sch_records.append(
                ({"type": "WIRE", "ticket": max_ticket, "id": wid}, {"zIndex": 50, "locked": False})
            )
            max_ticket += 1
            selected_sch_records.append(
                (
                    {"type": "LINE", "ticket": max_ticket, "id": lid},
                    {
                        "fillColor": None,
                        "fillStyle": None,
                        "strokeColor": None,
                        "strokeStyle": "SOLID",
                        "strokeWidth": 1,
                        "startX": round(wx + page_offset_x, 2),
                        "startY": wy,
                        "endX": round(ex + page_offset_x, 2),
                        "endY": ey,
                        "lineGroup": wid,
                    },
                )
            )
            max_ticket += 1
            selected_sch_records.append(
                (
                    {"type": "ATTR", "ticket": max_ticket, "id": aid},
                    {
                        "x": round((wx + ex) / 2.0 + page_offset_x, 2),
                        "y": round((wy + ey) / 2.0, 2),
                        "rotation": 0,
                        "color": None,
                        "fontFamily": None,
                        "fontSize": None,
                        "fontWeight": None,
                        "italic": None,
                        "underline": None,
                        "align": None,
                        "value": mapped_stub,
                        "keyVisible": False,
                        "valueVisible": True,
                        "key": "NET",
                        "fillColor": None,
                        "parentId": wid,
                        "zIndex": 3,
                        "locked": False,
                    },
                )
            )
            explicit_wire_nets_written[wid] = mapped_stub

        # 若模块跨多页原理图，平移下一页避免两页重叠
        page_offset_x += 600.0

    missing_sch = sorted(target_set - found_sch_des)
    if missing_sch:
        raise ValueError(f"源原理图中缺少以下目标器件位号：{missing_sch}")

    # 紧凑归位离群孤立子块并归一化原理图原点（彻底消除超宽占地与多实例重叠，且不塞入 A4 图框）
    selected_sch_records, sch_bbox_info = _compact_schematic_records(
        selected_sch_records,
        symbol_pins=symbol_pins,
        devices_by_uuid=devices_by_uuid,
    )

    if default_sheet_symbol_uuid and default_sheet_symbol_uuid in symbols_by_uuid:
        used_symbol_uuids.add(default_sheet_symbol_uuid)

    # 3. 构造纯净的模块定义 PCB 文档与相对 PCB 布局验收清单
    anchor_pcb = pcb_comps_by_des[anchor_des]
    anchor_x = _f(anchor_pcb.data.get("x"))
    anchor_y = _f(anchor_pcb.data.get("y"))

    # 补全从 PCB 侧引用的设备与封装 UUID，并预计算各封装局部包围盒用于输出精确 PCB 相对边界
    fp_local_boxes: dict[str, tuple[float, float, float, float]] = {}
    for fp_u, fp_doc in footprints_by_uuid.items() if not standalone else ():
        fxs: list[float] = []
        fys: list[float] = []
        for frec in fp_doc.records:
            if frec.kind == "PAD":
                px = _f(frec.data.get("centerX"))
                py = _f(frec.data.get("centerY"))
                dp = _as_dict(frec.data.get("defaultPad"))
                pw = _f(dp.get("width"), 30.0)
                ph = _f(dp.get("height"), 30.0)
                fxs.extend([px - pw / 2.0, px + pw / 2.0])
                fys.extend([py - ph / 2.0, py + ph / 2.0])
            elif frec.kind == "LINE":
                fxs.extend([_f(frec.data.get("startX")), _f(frec.data.get("endX"))])
                fys.extend([_f(frec.data.get("startY")), _f(frec.data.get("endY"))])
        fp_local_boxes[fp_u] = (
            (min(fxs), min(fys), max(fxs), max(fys)) if fxs else (-60.0, -60.0, 60.0, 60.0)
        )

    for des in target_order:
        comp_rec = pcb_comps_by_des[des]
        pa = pcb_attrs.get(comp_rec.local_id, {})
        dev_u = _extract_attr_uuid(pa, "Device", "DeviceName")
        fp_u = _extract_attr_uuid(pa, "Footprint", "FootprintName")
        if fp_u in footprints_by_uuid:
            used_footprint_uuids.add(fp_u)
        if dev_u in devices_by_uuid:
            used_device_uuids.add(dev_u)
            d_sym, d_fp, _ = _extract_device_refs(devices_by_uuid[dev_u])
            if d_sym:
                used_symbol_uuids.add(d_sym)
            if d_fp:
                used_footprint_uuids.add(d_fp)

    relative_members: list[dict[str, Any]] = []
    mapped_all_nets: set[str] = set()
    pcb_keep_records: list[tuple[dict[str, Any], dict[str, Any]]] = []
    pcb_meta_kinds = {
        "META",
        "CANVAS",
        "LAYER",
        "LAYER_PHYS",
        "ACTIVE_LAYER",
        "RULE_TEMPLATE",
        "RULE",
        "SILK_OPTS",
        "PREFERENCE",
    }

    rel_min_x, rel_min_y = 1e9, 1e9
    rel_max_x, rel_max_y = -1e9, -1e9

    for des in target_order:
        rec = pcb_comps_by_des[des]
        pa = pcb_attrs.get(rec.local_id, {})
        cx = _f(rec.data.get("x"))
        cy = _f(rec.data.get("y"))
        # 嘉立创 .epru PCB COMPONENT 真实字段为 angle 与 layerId（兼容 rotation/layer）
        raw_ang = rec.data.get("angle") if "angle" in rec.data else rec.data.get("rotation")
        rot = _f(raw_ang) % 360.0
        raw_layer = rec.data.get("layerId") if "layerId" in rec.data else rec.data.get("layer")
        layer_id = _i(raw_layer, 1)
        if standalone and (
            raw_layer not in (1, 2)
            or type(raw_layer) is not int
            or any(
                type(v) not in (int, float) for v in (rec.data.get("x"), rec.data.get("y"), raw_ang)
            )
        ):
            raise ValueError(f"母版器件 {des} 缺少原生 PCB 位姿或板面")
        dev_u = _extract_attr_uuid(pa, "Device", "DeviceName")
        fp_u = _extract_attr_uuid(pa, "Footprint", "FootprintName")
        mpn = ""
        val = str(pa.get("Value") or "")
        if dev_u in devices_by_uuid:
            _, d_fp, dattrs = _extract_device_refs(devices_by_uuid[dev_u])
            if not fp_u and d_fp:
                fp_u = d_fp
            mpn = str(dattrs.get("Manufacturer Part") or dattrs.get("Name") or "")
            if not val:
                val = str(dattrs.get("Value") or "")
        dx_m = round(cx - anchor_x, 4)
        dy_m = round(cy - anchor_y, 4)
        if standalone and fp_u not in fp_local_boxes:
            if fp_u not in footprints_by_uuid:
                raise ValueError(f"母版器件 {des} 缺少 FOOTPRINT 定义")
            # 与历史板读取共用完整封装图形、孔槽和带角度焊盘。仅计算入选件的封装。
            left, bottom, right, top = _extract_fp_geom(footprints_by_uuid[fp_u])["bbox"]
            fp_local_boxes[fp_u] = left, bottom, right, top
        fp_box = fp_local_boxes.get(fp_u, (-60.0, -60.0, 60.0, 60.0))
        if standalone and layer_id == 2:
            fp_box = fp_box[0], -fp_box[3], fp_box[2], -fp_box[1]
        rad = math.radians(rot)
        ca_r, sa_r = math.cos(rad), math.sin(rad)
        for lx, ly in (
            (fp_box[0], fp_box[1]),
            (fp_box[0], fp_box[3]),
            (fp_box[2], fp_box[1]),
            (fp_box[2], fp_box[3]),
        ):
            rx = dx_m + (lx * ca_r - ly * sa_r)
            ry = dy_m + (lx * sa_r + ly * ca_r)
            rel_min_x = min(rel_min_x, rx)
            rel_max_x = max(rel_max_x, rx)
            rel_min_y = min(rel_min_y, ry)
            rel_max_y = max(rel_max_y, ry)
        raw_pins = dict(pcb_pad_nets.get(rec.local_id, {}))
        mapped_pins = {pnum: _map_net(net) for pnum, net in sorted(raw_pins.items())}
        for net in mapped_pins.values():
            if net:
                mapped_all_nets.add(net)
        relative_members.append(
            {
                "source_designator": des,
                "source_unique_id": str(pa["Unique ID"]),
                "source_primitive_id": rec.local_id,
                "device_uuid": dev_u,
                "mpn": mpn,
                "value": val,
                "dx_mil": dx_m,
                "dy_mil": dy_m,
                "angle_deg": round(rot, 4),
                "layer_id": layer_id,
                "side": "Bottom" if layer_id == 2 else "Top",
                "source_x_mil": round(cx, 4),
                "source_y_mil": round(cy, 4),
                "expected_pin_nets": mapped_pins,
            }
        )

    for rec in src_pcb.records:
        if rec.kind in pcb_meta_kinds:
            pcb_keep_records.append((dict(rec.header), dict(rec.data)))
        elif rec.kind == "COMPONENT" and rec.local_id in pcb_comp_pid_set:
            cb = dict(rec.data)
            if cb.get("groupId"):
                cb["groupId"] = ""
            pcb_keep_records.append((dict(rec.header), cb))
        elif rec.kind == "ATTR" and str(rec.data.get("parentId") or "") in pcb_comp_pid_set:
            pcb_keep_records.append((dict(rec.header), dict(rec.data)))
        elif rec.kind == "PAD_NET":
            cid, _ = _parse_pad_net_id(rec.local_id)
            if not cid:
                cid = str(rec.data.get("componentId") or "")
            if cid in pcb_comp_pid_set:
                nb = dict(rec.data)
                if "padNet" in nb:
                    nb["padNet"] = _map_net(str(nb.get("padNet") or ""))
                else:
                    nb["net"] = _map_net(str(nb.get("net") or ""))
                pcb_keep_records.append((dict(rec.header), nb))
        elif rec.kind == "NET":
            if standalone:
                source_name, nh, nb = _map_pcb_net(rec, renames)
                if source_name in internal_pcb_nets:
                    pcb_keep_records.append((nh, nb))
            else:
                mapped = _map_net(str(rec.data.get("name") or rec.local_id))
                if mapped in mapped_all_nets:
                    nb = dict(rec.data)
                    if "name" in nb:
                        nb["name"] = mapped
                    pcb_keep_records.append((dict(rec.header), nb))

    # 汇总模块网络分类统计（模块符号仅暴露边界网络，严禁暴露内部私有网络）
    private_nets = sorted(_map_net(n) for n in (internal_pcb_nets - boundary))
    boundary_nets = sorted(_map_net(n) for n in boundary)

    # 4. 生成新 CBB 工程文档树 UUID（确定性，便于幂等判重与独立回溯）
    seed_base = json.dumps(
        {
            "src": source_sha,
            "name": cbb_name,
            "members": target_order,
            "renames": renames,
            **({"rebinds": rebinds, "ports": boundary_nets} if standalone else {}),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    cbb_uuid = _det_uuid(f"cbb-proj-{seed_base}", 32)
    module_symbol_uuid = _det_uuid(f"cbb-modsym-{seed_base}", 16)
    board_uuid = _det_uuid(f"cbb-board-{seed_base}", 16)
    sch_uuid = _det_uuid(f"cbb-sch-{seed_base}", 16)
    sch_page_uuid = _det_uuid(f"cbb-page-{seed_base}", 16)
    pcb_uuid = _det_uuid(f"cbb-pcb-{seed_base}", 16)

    # 复用源工程中的 user/client 头部元数据以保持完全合法的 4.1.128 DOCHEAD 结构
    base_head_data = dict(src_pcb.head.data)
    client_id = str(base_head_data.get("client") or "114038628d158fc5")
    user_obj = base_head_data.get("user") or {"uuid": client_id}
    edit_ver = str(base_head_data.get("editVersion") or "4.1.128")
    update_ts = _i(base_head_data.get("updateTime"), 1797063500000)

    def _make_dochead(doc_type: str, doc_uuid: str, ticket: int) -> str:
        return _serialize_atom_line(
            {"type": "DOCHEAD", "ticket": ticket},
            {
                "docType": doc_type,
                "client": client_id,
                "uuid": doc_uuid,
                "updateTime": update_ts,
                "version": str(update_ts // 1000),
                "editVersion": edit_ver,
                "user": user_obj,
            },
        )

    def _build_module_symbol_doc(
        sym_uuid: str,
        title: str,
        ports: list[str],
    ) -> str:
        """构造嘉立创原生 CBB 必需的模块符号文档（SYMBOL，META.docType=17）。"""
        part_id = _det_uuid(f"cbb-modsym-part-{sym_uuid}", 16)
        left_ports = ports[: (len(ports) + 1) // 2]
        right_ports = ports[(len(ports) + 1) // 2 :]
        rows_per_side = max(1, len(left_ports), len(right_ports))
        box_h = float(rows_per_side * 20 + 20)
        box_w = 120.0

        tkt = 100
        lines: list[str] = [_make_dochead("SYMBOL", sym_uuid, tkt)]
        tkt += 1
        lines.append(
            _serialize_atom_line(
                {"type": "META", "ticket": tkt, "id": "META"},
                {"title": title, "description": "", "tags": [], "docType": 17, "source": ""},
            )
        )
        tkt += 1
        lines.append(
            _serialize_atom_line(
                {"type": "CANVAS", "ticket": tkt, "id": "CANVAS"},
                {"originX": 0, "originY": 0},
            )
        )
        tkt += 1
        lines.append(
            _serialize_atom_line(
                {"type": "PART", "ticket": tkt, "id": part_id},
                {"title": "Schematic1.1", "Footprints": []},
            )
        )
        # 自引用 Symbol / Name / Designator 属性
        for attr_key, attr_val, ax, ay, vis, zidx in (
            ("Symbol", sym_uuid, None, None, None, 4),
            ("Name", "={Symbol}", None, None, None, 2),
            ("Designator", "CBB?", 0, -box_h, True, 3),
        ):
            tkt += 1
            lines.append(
                _serialize_atom_line(
                    {
                        "type": "ATTR",
                        "ticket": tkt,
                        "id": _det_uuid(f"modsym-attr-{sym_uuid}-{attr_key}", 16),
                    },
                    {
                        "x": ax,
                        "y": ay,
                        "rotation": None,
                        "color": None,
                        "fontFamily": None,
                        "fontSize": None,
                        "fontWeight": None,
                        "italic": None,
                        "underline": None,
                        "align": None,
                        "value": attr_val,
                        "keyVisible": None,
                        "valueVisible": vis,
                        "key": attr_key,
                        "fillColor": None,
                        "parentId": part_id,
                        "zIndex": zidx,
                        "partId": part_id,
                    },
                )
            )
        # 基础矩形本体轮廓
        tkt += 1
        lines.append(
            _serialize_atom_line(
                {"type": "RECT", "ticket": tkt, "id": _det_uuid(f"modsym-rect-{sym_uuid}", 16)},
                {
                    "radiusX": 0,
                    "radiusY": 0,
                    "dotX1": 0,
                    "dotX2": box_w,
                    "dotY1": -box_h,
                    "dotY2": 0,
                    "strokeColor": None,
                    "strokeStyle": None,
                    "fillColor": None,
                    "strokeWidth": None,
                    "fillStyle": None,
                    "rotation": 0,
                    "locked": False,
                    "text": {
                        "x": 0,
                        "y": 0,
                        "align": None,
                        "zIndex": None,
                        "locked": None,
                        "groupId": None,
                        "fillColor": None,
                        "strikeout": None,
                        "color": None,
                        "italic": None,
                        "fontSize": None,
                        "rotation": 0,
                        "underline": None,
                        "fontFamily": None,
                        "fontWeight": None,
                        "lineHeight": None,
                    },
                    "zIndex": 1,
                    "partId": part_id,
                },
            )
        )

        # 仅按边界网络生成模块符号端口 PIN（绝不暴露私有网络）
        pin_seq = 0
        for side_idx, side_ports in enumerate((left_ports, right_ports)):
            is_left = side_idx == 0
            px = -20.0 if is_left else (box_w + 20.0)
            prot = 0 if is_left else 180
            for row_idx, port_name in enumerate(side_ports):
                pin_seq += 1
                py = -float(15 + row_idx * 20)
                pin_id = _det_uuid(f"modsym-pin-{sym_uuid}-{pin_seq}-{port_name}", 16)
                tkt += 1
                lines.append(
                    _serialize_atom_line(
                        {"type": "PIN", "ticket": tkt, "id": pin_id},
                        {
                            "display": True,
                            "x": px,
                            "y": py,
                            "length": 20,
                            "rotation": prot,
                            "color": None,
                            "pinShape": "NONE",
                            "locked": False,
                            "zIndex": 4 + pin_seq,
                            "partId": part_id,
                        },
                    )
                )
                pin_type_val = "BI"
                pin_attrs_spec: list[
                    tuple[
                        str,
                        Any,
                        float | None,
                        float | None,
                        int | None,
                        str,
                        bool | None,
                        int | None,
                    ]
                ] = [
                    (
                        "Pin Type",
                        pin_type_val,
                        (-8.0 if is_left else box_w + 8.0),
                        py + 10.0,
                        0,
                        ("RIGHT_BOTTOM" if is_left else "LEFT_BOTTOM"),
                        False,
                        0,
                    ),
                    (
                        "Pin Name",
                        port_name,
                        (3.0 if is_left else box_w - 3.0),
                        py,
                        0,
                        ("LEFT_MIDDLE" if is_left else "RIGHT_MIDDLE"),
                        True,
                        1,
                    ),
                    (
                        "Pin Number",
                        str(pin_seq),
                        (-5.0 if is_left else box_w + 5.0),
                        py,
                        0,
                        ("RIGHT_BOTTOM" if is_left else "LEFT_BOTTOM"),
                        False,
                        2,
                    ),
                    ("Simulide Pin", "", None, None, None, "RIGHT_MIDDLE", None, None),
                    ("NGspice Pin", "", None, None, None, "RIGHT_MIDDLE", None, None),
                ]
                for a_key, a_val, pax, pay, arot, aalign, avis, az in pin_attrs_spec:
                    tkt += 1
                    lines.append(
                        _serialize_atom_line(
                            {
                                "type": "ATTR",
                                "ticket": tkt,
                                "id": _det_uuid(f"modsym-pa-{pin_id}-{a_key}", 16),
                            },
                            {
                                "x": pax,
                                "y": pay,
                                "rotation": arot,
                                "color": None,
                                "fontFamily": None,
                                "fontSize": None,
                                "fontWeight": None,
                                "italic": None,
                                "underline": None,
                                "align": aalign,
                                "value": a_val,
                                "keyVisible": None,
                                "valueVisible": avis,
                                "key": a_key,
                                "fillColor": None,
                                "parentId": pin_id,
                                "zIndex": az,
                                "partId": part_id,
                            },
                        )
                    )
        return "".join(lines)

    epru_parts: list[str] = []

    # 4.1 依赖库资产：FOOTPRINT -> SYMBOL（含原生 CBB 必需的 docType=17 模块符号） -> DEVICE
    for fp_u in sorted(used_footprint_uuids):
        if fp_u in footprints_by_uuid:
            epru_parts.append(_serialize_document(footprints_by_uuid[fp_u]))
    for sym_u in sorted(used_symbol_uuids):
        if sym_u in symbols_by_uuid:
            epru_parts.append(_serialize_document(symbols_by_uuid[sym_u]))
    epru_parts.append(_build_module_symbol_doc(module_symbol_uuid, cbb_name, boundary_nets))
    for dev_u in sorted(used_device_uuids):
        if dev_u in devices_by_uuid:
            epru_parts.append(_serialize_document(devices_by_uuid[dev_u]))

    # 4.2 BLOB（按需仅保留被引用的 blob:<id> 记录，确保零 REF_DANGLING 且不带冗余大图片）
    serialized_assets = "".join(epru_parts)
    if standalone:
        serialized_assets += "".join(
            _serialize_atom_line(h, b) for h, b in (*selected_sch_records, *pcb_keep_records)
        )
        serialized_assets += "".join(_serialize_document(c) for c in docs_by_type["CONFIG"][:1])
    for blob_doc in docs_by_type.get("BLOB") or []:
        epru_parts.append(
            _serialize_atom_line(dict(blob_doc.head.header), dict(blob_doc.head.data))
        )
        for b_rec in blob_doc.records:
            if f"blob:{b_rec.local_id}" in serialized_assets:
                epru_parts.append(_serialize_atom_line(dict(b_rec.header), dict(b_rec.data)))
        if not standalone:
            break

    # 4.3 BOARD -> SCH -> SCH_PAGE
    epru_parts.append(_make_dochead("BOARD", board_uuid, 1))
    epru_parts.append(
        _serialize_atom_line(
            {"type": "META", "ticket": 1, "id": "META"}, {"title": cbb_name, "zIndex": 1}
        )
    )

    epru_parts.append(_make_dochead("SCH", sch_uuid, 2))
    epru_parts.append(
        _serialize_atom_line(
            {"type": "META", "ticket": 2, "id": "META"},
            {"title": cbb_name, "source": "", "board": board_uuid, "zIndex": None},
        )
    )

    epru_parts.append(_make_dochead("SCH_PAGE", sch_page_uuid, max_ticket + 1))
    epru_parts.append(
        _serialize_atom_line(
            {"type": "META", "ticket": 3, "id": "META"},
            {"title": "P1", "schematic": sch_uuid, "source": "", "zIndex": 1},
        )
    )
    # 复用模块图块不塞入整张 A4 图框，确保导入目标原理图时紧凑干净
    for h_dict, b_dict in selected_sch_records:
        epru_parts.append(_serialize_atom_line(h_dict, b_dict))

    # 4.4 PCB
    epru_parts.append(_make_dochead("PCB", pcb_uuid, max_ticket + 2))
    for h_dict, b_dict in pcb_keep_records:
        if h_dict.get("type") == "META":
            mb = dict(b_dict)
            mb["title"] = cbb_name
            mb["board"] = board_uuid
            epru_parts.append(_serialize_atom_line(h_dict, mb))
        else:
            epru_parts.append(_serialize_atom_line(h_dict, b_dict))

    # 4.5 CONFIG
    for cfg in docs_by_type.get("CONFIG") or []:
        epru_parts.append(_serialize_document(cfg))
        break

    epru_bytes = "".join(epru_parts).encode("utf-8")
    project2_meta = {
        "title": cbb_name,
        "cbb_project": True,
        "editorVersion": edit_ver,
        "introduction": "",
        "description": description,
        "custom_tags": "",
    }

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for filename, data in (
            ("project2.json", json.dumps(project2_meta, ensure_ascii=False, indent=2).encode()),
            (f"{cbb_name}.epru", epru_bytes),
        ):
            # 母版摘要只绑定内容，避免 ZIP 的默认写入时间让同一次裁定的重放产生漂移。
            zf.writestr(
                zipfile.ZipInfo(filename) if standalone else filename,
                data,
                compress_type=zipfile.ZIP_DEFLATED,
            )
    archive_bytes = zip_buf.getvalue()
    archive_sha = hashlib.sha256(archive_bytes).hexdigest()

    total_expected_pins = sum(len(m["expected_pin_nets"]) for m in relative_members)
    non_empty_expected_pins = sum(
        sum(1 for net in m["expected_pin_nets"].values() if net) for m in relative_members
    )
    # 以「距模块内任意其他成员的最近邻距离 > 500 mil」判定跨通道孤立错位器件（避免误报正常串联链末尾件）
    far_member_warnings: list[dict[str, Any]] = []
    if len(relative_members) >= 2:
        for idx_m, m in enumerate(relative_members):
            mx, my = float(m["dx_mil"]), float(m["dy_mil"])
            nearest_d = min(
                math.hypot(mx - float(o["dx_mil"]), my - float(o["dy_mil"]))
                for idx_o, o in enumerate(relative_members)
                if idx_o != idx_m
            )
            if nearest_d > 500.0:
                far_member_warnings.append(
                    {
                        "designator": str(m["source_designator"]),
                        "nearest_member_distance_mil": round(nearest_d, 1),
                        "distance_to_anchor_mil": round(math.hypot(mx, my), 1),
                        "dx_mil": m["dx_mil"],
                        "dy_mil": m["dy_mil"],
                        "hint": "该器件在源 PCB 上距模块内其他成员均超过 500 mil，疑似跨通道公共电源电容错位归属",
                    }
                )

    manifest = {
        "schema": "m9_cbb_manifest_v1",
        "cbb_name": cbb_name,
        "cbb_uuid": cbb_uuid,
        "module_symbol_uuid": module_symbol_uuid,
        "module_symbol_ports": boundary_nets,
        "schematic_bbox_10mil": sch_bbox_info,
        "pcb_relative_bbox_mil": {
            "min_x": round(rel_min_x, 2) if rel_min_x < 1e8 else 0.0,
            "min_y": round(rel_min_y, 2) if rel_min_y < 1e8 else 0.0,
            "max_x": round(rel_max_x, 2) if rel_max_x > -1e8 else 0.0,
            "max_y": round(rel_max_y, 2) if rel_max_y > -1e8 else 0.0,
            "width": round(rel_max_x - rel_min_x, 2) if rel_max_x > -1e8 else 0.0,
            "height": round(rel_max_y - rel_min_y, 2) if rel_max_y > -1e8 else 0.0,
        },
        "far_member_warnings": far_member_warnings,
        "archive_sha256": archive_sha,
        "archive_size_bytes": len(archive_bytes),
        "source_epro2": str(source_epro2),
        "source_archive_sha256": source_sha,
        "source_pcb_doc_uuid": src_pcb.uuid,
        "source_board_uuid": next(
            (rec.data.get("board") for rec in src_pcb.records if rec.kind == "META"), None
        ),
        "anchor_designator": anchor_des,
        "component_count": len(relative_members),
        "total_expected_pins": total_expected_pins,
        "connected_expected_pins": non_empty_expected_pins,
        "dependency_counts": {
            "devices": len(used_device_uuids),
            "symbols": len(used_symbol_uuids) + 1,
            "footprints": len(used_footprint_uuids),
        },
        "net_renames": renames,
        "private_nets": private_nets,
        "boundary_nets": boundary_nets,
        "explicit_wire_net_count": len(explicit_wire_nets_written),
        "members": relative_members,
    }
    return ExtractedCbbBundle(
        cbb_name=cbb_name,
        cbb_uuid=cbb_uuid,
        archive_bytes=archive_bytes,
        archive_sha256=archive_sha,
        manifest=manifest,
    )


def _page_frame(
    seed: str,
    part: str,
    values: dict[str, Any],
    attrs: dict[str, Any],
    styles: dict[str, Any],
    friendly_name: str,
    name: str,
    index: int,
    count: int,
) -> list[str]:
    frame: list[str] = []
    cid = _det_uuid(f"frame-{seed}", 16)
    frame.append(
        _serialize_atom_line(
            {"type": "COMPONENT", "id": cid, "ticket": 4},
            {
                "partId": part,
                "x": 0,
                "y": 0,
                "rotation": 0,
                "isMirror": False,
                "attrs": {},
                "zIndex": None,
            },
        )
    )
    fields = {
        "@Project Name": friendly_name,
        "@Board Name": "Board1",
        "@Schematic Name": "Schematic1",
        "@Page Name": name,
        "@Page No": str(index),
        "@Page Count": str(count),
    }
    for ticket, (key, value) in enumerate(sorted({**values, **fields}.items()), 5):
        if key in {"Designator", "Unique ID", "Reuse Block", "Group ID", "Channel ID"}:
            continue
        if key.startswith("@") and key not in fields:
            continue
        if key in ("Width", "Height") and type(value) in (int, float):
            value = str(value)
        if not isinstance(value, str) or not value.strip():
            continue
        data = {
            "x": 0,
            "y": 0,
            "rotation": 0,
            "valueVisible": False,
            **attrs.get(key, styles.get(key, {})),
        }
        data.pop("partId", None)
        data.update(
            parentId=cid,
            key=key,
            value=value,
        )
        frame.append(
            _serialize_atom_line(
                {"type": "ATTR", "id": _det_uuid(f"{cid}-{key}", 16), "ticket": ticket},
                data,
            )
        )
    return frame


def build_blank_receiver_epro2(
    template_epro2: Path | None,
    *,
    friendly_name: str,
    description: str = "AI Hardware Agent M9 空白独立接收工程",
    board_width_mil: float = 3500.0,
    board_height_mil: float = 2400.0,
    native_outline: bool = False,
    include_sheet_frame: bool = True,
    page_names: Sequence[str] = ("P1",),
    max_bytes: int = 32 * 1024 * 1024,
) -> bytes:
    """基于任意合法 `.epro2` 的图层与规则元数据，离线构造零器件的空白接收工程 `.epro2`。

    用于通过 `sys_FileManager.importProjectByProjectFile(..., {operation: 'New Project'})`
    稳定创建带宿主 Board + Schematic + PCB 的独立新工程（彻底规避 ONLINE 模式下
    `dmt_Project.createProject` 的内部 `username` 异常）。
    """
    if (
        isinstance(page_names, str)
        or not page_names
        or any(
            not isinstance(p, str)
            or not p.strip()
            or p != p.strip()
            or re.search(r'[\\/:*?"<>|\x00-\x1f]', p)
            for p in page_names
        )
        or len({p.casefold() for p in page_names}) != len(page_names)
    ):
        raise ValueError("图页名不能为空、重复或包含非法字符")
    if not all(
        type(d) in (float, int) and math.isfinite(d) and d > 0
        for d in (board_width_mil, board_height_mil)
    ):
        raise ValueError("接收板框尺寸须为有限正数")
    if template_epro2 is None:
        import secrets
        import time

        if include_sheet_frame or not native_outline:
            raise ValueError("无模板时只生成原生空页")
        raw_bytes = secrets.token_bytes(32)
        client_id = secrets.token_hex(8)
        user_obj: object = {"uuid": client_id}
        edit_ver = "4.1.128"
        update_ts = time.time_ns() // 1_000_000
    else:
        raw_bytes = template_epro2.read_bytes()
        snap = inspect_export(raw_bytes, max_bytes=max_bytes)

    docs_by_type: dict[str, list[Document]] = defaultdict(list)
    symbols_by_uuid: dict[str, Document] = {}
    devices_by_uuid: dict[str, Document] = {}
    if template_epro2 is not None:
        for doc in snap.documents:
            docs_by_type[doc.kind].append(doc)
            if doc.kind == "SYMBOL":
                symbols_by_uuid[doc.uuid] = doc
            elif doc.kind == "DEVICE":
                devices_by_uuid[doc.uuid] = doc

        pcb_docs = docs_by_type.get("PCB") or []
        if not pcb_docs:
            raise ValueError(f"模板归档 {template_epro2} 缺少 PCB 文档")
        if len(pcb_docs) != 1:
            raise ValueError("归档含多个 PCB，须先明确宿主与定义板")
        src_pcb = pcb_docs[0]

        base_head = dict(src_pcb.head.data)
        client_id = str(base_head.get("client") or "114038628d158fc5")
        user_obj = base_head.get("user") or {"uuid": client_id}
        edit_ver = str(base_head.get("editVersion") or "4.1.128")
        update_ts = _i(base_head.get("updateTime"), 1797063500000)

    seed = f"blank-receiver-{friendly_name}-{hashlib.sha256(raw_bytes).hexdigest()[:12]}"
    board_uuid = _det_uuid(f"b-{seed}", 16)
    sch_uuid = _det_uuid(f"s-{seed}", 16)
    pcb_uuid = _det_uuid(f"k-{seed}", 16)

    def _head(doc_type: str, doc_uuid: str, ticket: int) -> str:
        return _serialize_atom_line(
            {"type": "DOCHEAD", "ticket": ticket},
            {
                "docType": doc_type,
                "client": client_id,
                "uuid": doc_uuid,
                "updateTime": update_ts,
                "version": str(update_ts // 1000),
                "editVersion": edit_ver,
                "user": user_obj,
            },
        )

    default = next(
        (
            str(r.data["defaultSheet"])
            for d in docs_by_type["CONFIG"]
            for r in d.records
            if r.kind == "META" and r.data.get("defaultSheet")
        ),
        "",
    )
    blobs = {r.local_id: r for d in docs_by_type["BLOB"] for r in d.records}
    parts: list[str] = []
    page_frames: list[list[str]] = []
    device_id = ""
    if include_sheet_frame:
        # Native defaultSheet normally identifies a DEVICE. Detached masters can
        # retain only its type-20 SYMBOL and the title-block image.
        devices = {
            d.uuid: next(
                (_as_dict(r.data.get("attributes")) for r in d.records if r.kind == "META"), {}
            )
            for d in devices_by_uuid.values()
        }
        preferred = devices.get(default, {}).get("Symbol", default)
        placed = {
            i.symbol: i
            for sheet in reversed(snap.sheets)
            for i in reversed(sheet.instances)
            if not i.designator and i.symbol
        }
        for uid in sorted(symbols_by_uuid, key=lambda u: (u != preferred, u not in placed, u)):
            symbol = symbols_by_uuid[uid]
            meta = next((r.data for r in symbol.records if r.kind == "META"), {})
            if str(meta.get("docType")) != "20" and (
                uid != preferred or meta.get("docType") is not None
            ):
                continue
            ids = [r.local_id for r in symbol.records if r.kind == "PART"]
            if not ids or any(r.kind == "PIN" for r in symbol.records):
                continue
            original = placed.get(uid)
            attrs = {str(r.data["key"]): r.data for r in original.attributes} if original else {}
            linked = attrs.get("Device", {}).get("value")
            dev = next(
                (
                    k
                    for k in (linked, default, *sorted(devices))
                    if k in devices and devices[k].get("Symbol", uid if k == linked else "") == uid
                ),
                "",
            )
            candidate_id = dev or _det_uuid(f"device-{seed}", 16)
            refs = {"Symbol": uid, "Device": candidate_id}
            part = original.part if original and original.part in ids else ids[0]
            styles = {
                str(r.data["key"]): r.data
                for r in symbol.records
                if r.kind == "ATTR" and r.data.get("partId") == part and not r.data.get("parentId")
            }
            values = {k: v.get("value") for k, v in styles.items()}
            values.update(devices.get(dev, {}))
            values.update({k: v.get("value") for k, v in attrs.items()})
            values.update(refs)
            if values.get("Footprint"):
                continue
            # Detached symbols can still point to the source library identity.
            assets = []
            for doc in [symbol] + ([devices_by_uuid[dev]] if dev else []):
                for record in (doc.head, *doc.records):
                    body = dict(record.data)
                    if record.kind == "ATTR" and body.get("key") in refs:
                        body["value"] = refs[str(body["key"])]
                    if doc.kind == "SYMBOL" and record.kind == "META":
                        body["docType"] = 20
                    if doc.kind == "DEVICE" and record.kind == "META":
                        body["attributes"] = {**devices[dev], "Symbol": uid}
                    assets.append(_serialize_atom_line(dict(record.header), body))
            if not dev:
                assets.append(_head("DEVICE", candidate_id, 1))
                assets.append(
                    _serialize_atom_line(
                        {"type": "META", "id": "META", "ticket": 1},
                        {"title": meta.get("title", uid), "attributes": {"Symbol": uid}},
                    )
                )
            frames = [
                _page_frame(
                    seed if index == 1 else f"{seed}-{index}",
                    part,
                    values,
                    attrs,
                    styles,
                    friendly_name,
                    name,
                    index,
                    len(page_names),
                )
                for index, name in enumerate(page_names, 1)
            ]
            required = set(re.findall(r"blob:([\w.-]+)", "".join(assets + frames[0])))
            if not required <= blobs.keys():
                continue
            device_id = candidate_id
            page_frames = frames
            parts.extend(assets)
            for blob_doc in docs_by_type["BLOB"]:
                selected = [r for r in blob_doc.records if r.local_id in required]
                if selected:
                    for record in (blob_doc.head, *selected):
                        parts.append(_serialize_atom_line(dict(record.header), dict(record.data)))
            break

    parts.append(_head("BOARD", board_uuid, 1))
    parts.append(
        _serialize_atom_line(
            {"type": "META", "ticket": 1, "id": "META"}, {"title": "Board1", "zIndex": 1}
        )
    )

    parts.append(_head("SCH", sch_uuid, 2))
    parts.append(
        _serialize_atom_line(
            {"type": "META", "ticket": 2, "id": "META"},
            {"title": "Schematic1", "source": "", "board": board_uuid, "zIndex": None},
        )
    )

    for index, name in enumerate(page_names, 1):
        page_uuid = _det_uuid(f"p-{seed}" if index == 1 else f"p-{seed}-{index}", 16)
        parts.append(_head("SCH_PAGE", page_uuid, index + 2))
        if native_outline:
            parts.append(
                _serialize_atom_line(
                    {"type": "CANVAS", "ticket": 2, "id": "CANVAS"},
                    {"originX": 0, "originY": 0, "yAxisDirection": "up"},
                )
            )
        parts.append(
            _serialize_atom_line(
                {"type": "META", "ticket": 3, "id": "META"},
                {"title": name, "schematic": sch_uuid, "source": "", "zIndex": index},
            )
        )
        if page_frames:
            parts.extend(page_frames[index - 1])
    pcb_meta_kinds = {
        "META",
        "CANVAS",
        "LAYER",
        "LAYER_PHYS",
        "ACTIVE_LAYER",
        "RULE_TEMPLATE",
        "RULE",
        "SILK_OPTS",
        "PREFERENCE",
    }
    parts.append(_head("PCB", pcb_uuid, len(page_names) + 3))
    if template_epro2 is None:
        parts.append(
            _serialize_atom_line(
                {"type": "META", "ticket": 1, "id": "META"},
                {"title": "PCB1", "board": board_uuid, "parent": "", "zIndex": 1},
            )
        )
    for rec in src_pcb.records if template_epro2 is not None else ():
        if rec.kind not in pcb_meta_kinds:
            continue
        if rec.kind == "META":
            mb = dict(rec.data)
            mb["title"] = "PCB1"
            mb["board"] = board_uuid
            mb["parent"] = ""
            parts.append(_serialize_atom_line(dict(rec.header), mb))
        else:
            parts.append(_serialize_atom_line(dict(rec.header), dict(rec.data)))
    # 4.1.128 的矩形轮廓以左上角、宽、高表示，板形和轮廓须相同。
    outline = ["R", 0, board_height_mil, board_width_mil, board_height_mil, 0, 0]
    parts.append(
        _serialize_atom_line(
            {"type": "POLY", "ticket": 999, "id": _det_uuid(f"outline-{seed}", 16)},
            {
                "groupId": 0,
                "netName": "",
                "layerId": 11,
                "width": 5,
                "polyType": "BOARD_OUTLINE",
                "path": outline,
                "locked": False,
                "zIndex": -1,
            }
            if native_outline
            else {
                "layer": 11,
                "net": "",
                "path": [
                    0.0,
                    0.0,
                    board_width_mil,
                    0.0,
                    board_width_mil,
                    board_height_mil,
                    0.0,
                    board_height_mil,
                    "L",
                    0.0,
                    0.0,
                ],
                "strokeWidth": 10,
                "polyType": "BOARD_OUTLINE",
                "locked": False,
            },
        )
    )
    if native_outline:
        parts.append(
            _serialize_atom_line(
                {"type": "BOARD", "ticket": 1000, "id": "BOARD"}, {"path": [outline]}
            )
        )

    for cfg in docs_by_type.get("CONFIG") or []:
        for rec in (cfg.head, *cfg.records):
            body = dict(rec.data)
            if rec.kind == "META":
                if device_id:
                    body["defaultSheet"] = device_id
                else:
                    body.pop("defaultSheet", None)
            parts.append(_serialize_atom_line(dict(rec.header), body))
        break

    project2_meta = {
        "title": friendly_name,
        "sheet_frame_status": "placed"
        if page_frames
        else ("unavailable" if include_sheet_frame else "disabled"),
        "cbb_project": False,
        "editorVersion": edit_ver,
        "introduction": "",
        "description": description,
        "custom_tags": "",
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("project2.json", json.dumps(project2_meta, ensure_ascii=False, indent=2))
        zf.writestr("receiver.epru", "".join(parts).encode("utf-8"))
    return buf.getvalue()
