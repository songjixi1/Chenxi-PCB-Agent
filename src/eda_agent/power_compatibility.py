"""只读对照原件和候选件的归档证据。引脚映射只用于本次对照，不改网表和器件库。

reference、candidate 是位号。candidate_archive 可选，相对配置目录。pin_map 按原脚号到
候选脚号填写，未列脚号保持原号。ratings 只比较用户给出的同单位值与上下限。
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from typing import Any

from eda_agent.board_audit import _file, _sha
from eda_agent.eda_adapter.cbb_archive import _extract_symbol_pins, _part_pins
from eda_agent.eda_adapter.records import Document
from eda_agent.eda_adapter.schematic import SchematicSnapshot
from eda_agent.safe_executor.historical_source import (
    BoardRead,
    _meta,
    host_pcbs,
)

Row = dict[str, Any]


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"{field} 需要非空字符串，首尾不得有空白")
    return value


def _load(source: BoardRead) -> tuple[SchematicSnapshot, Row]:
    if source.path.suffix.lower() != ".epro2" or not source.path.is_file():
        raise ValueError("请提供包含原理图、PCB 与器件库的 .epro2 归档")
    return source.snapshot, source.board


def _pins(
    snap: SchematicSnapshot, owner: str, part: Row, docs: dict[str, Document], issues: list[Row]
) -> Row:
    pages = {o.page for o in snap.owners if owner and o.board == owner}
    pins: Row = {}
    for sheet in snap.sheets:
        if sheet.document.uuid not in pages:
            continue
        for inst in sheet.instances:
            if inst.source.deleted or inst.uid != part["uid"]:
                continue
            symbol = docs.get(inst.symbol or "")
            if inst.designator != part["des"] or not symbol or symbol.kind != "SYMBOL":
                issues.append(dict(issue="SYMBOL_IDENTITY", page=sheet.document.uuid))
                continue
            # 只检查本次实际使用的分部，保留跨图页器件的全部脚。
            records = tuple(r for r in symbol.records if not r.deleted)
            rows = _part_pins(_extract_symbol_pins(replace(symbol, records=records)), inst.part)
            if not rows:
                issues.append(dict(issue="MISSING_SYMBOL_PINS", symbol=symbol.uuid, part=inst.part))
            for pin in rows:
                number = pin["number"]
                attrs = [
                    a.data
                    for a in records
                    if a.kind == "ATTR" and a.data.get("parentId") == pin["id"]
                ]
                types = {
                    str(a["value"]) for a in attrs if a.get("key") == "Pin Type" and a.get("value")
                }
                if not number or number in pins or len(types) > 1:
                    issues.append(dict(issue="AMBIGUOUS_PIN", number=number, symbol=symbol.uuid))
                    continue
                pins[number] = dict(
                    name=pin["name"].strip(),
                    type=next(iter(types), None),
                    symbol=symbol.uuid,
                    part=inst.part,
                    page=sheet.document.uuid,
                    id=pin["id"],
                )
    if not pins:
        issues.append(dict(issue="MISSING_PIN_EVIDENCE"))
    conflicts = {p["num"] for p in part["pads"] if p.get("net_conflict")}
    for number, row in pins.items():
        row["pcb_net"] = None if number in conflicts else part["pin_nets"].get(number)
    return pins


def _same_net_labels(left: Row, right: Row, mapping: dict[str, str]) -> bool | None:
    """实际网络仅作背景。不同通道的同款器件也可能有不同网名。"""
    pins = left["pins"]
    other = right["pins"]
    if not pins or {mapping[n] for n in pins} != set(other):
        return None
    pairs = [(p["pcb_net"], other[mapping[n]]["pcb_net"]) for n, p in pins.items()]
    if any(a is None or b is None for a, b in pairs):
        return None
    return all(a == b for a, b in pairs)


def _pads(doc: Document, issues: list[Row]) -> dict[str, list[Row]]:
    """保留真实局部原点、孔、异形路径、分层盘和开窗。不同实例的世界位姿和网络不参与比较。"""
    groups: dict[str, list[Row]] = defaultdict(list)
    for rec in doc.records:
        if rec.deleted or rec.kind not in ("PAD", "HOLE"):
            continue
        data = rec.data
        number = str(data.get("num") or "").strip()
        # 不用几何解析器回填的图元 ID 冒充无编号机械盘的脚号。
        geometry = {
            k: v
            for k, v in data.items()
            if k not in {"groupId", "locked", "zIndex", "netName", "num", "attrsMap"}
        }
        if rec.kind == "PAD" and (
            not data.get("defaultPad")
            or any(data.get(k) is None for k in ("centerX", "centerY", "layerId"))
        ):
            issues.append(dict(issue="MISSING_PAD_GEOMETRY", pin=number, id=rec.local_id))
        groups[number].append(dict(id=rec.local_id, kind=rec.kind, geometry=geometry))
    if not groups:
        issues.append(dict(issue="MISSING_PAD_EVIDENCE"))
    return dict(groups)


def _part(
    loaded: tuple[SchematicSnapshot, Row],
    ref: str,
    side: str,
    issues: list[Row],
    unknown: list[str],
) -> Row:
    snap, board = loaded
    matches = [c for c in board["components"] if c["des"] == ref]
    if len(matches) != 1:
        raise ValueError(f"{side} 无法在宿主 PCB 唯一定位位号 {ref}")
    part = matches[0]
    if sum(c["uid"] == part["uid"] for c in board["components"]) != 1:
        raise ValueError(f"{ref} 的 PCB 实例 UID 不唯一")
    owner = _meta(host_pcbs(snap.documents)[0]).get("board")
    docs = {d.uuid: d for d in snap.documents}
    local: list[Row] = []
    pins = _pins(snap, str(owner or ""), part, docs, local)
    fp = docs.get(part["fp_uuid"])
    if not part.get("fp_verified") or not fp or fp.kind != "FOOTPRINT":
        local.append(dict(issue="FOOTPRINT_UNVERIFIED"))
    meta = _meta(fp) if fp and fp.kind == "FOOTPRINT" else {}
    pads = _pads(fp, local) if fp and fp.kind == "FOOTPRINT" else {}
    for number in sorted((set(pins) ^ set(pads)) - {""}):
        local.append(
            dict(issue="PIN_WITHOUT_PAD" if number in pins else "PAD_WITHOUT_PIN", pin=number)
        )
    unresolved = [n for n, p in pins.items() if not p["name"] or p["name"] == n]
    if unresolved:
        unknown.append(f"{side} {ref} 缺少独立功能名称的脚号：{', '.join(sorted(unresolved))}")
    if "" in pads:
        unknown.append(f"{side} {ref} 无编号盘或孔已按几何对照，机械固定和导电用途需核实")
    issues.extend(dict(item, side=side, designator=ref) for item in local)
    return dict(
        designator=ref,
        uid=part["uid"],
        archive_sha256=snap.archive_sha256,
        pcb_doc_uuid=board["pcb_doc_uuid"],
        board_uuid=owner,
        mpn=part.get("mpn"),
        supplier_part=part.get("part_identity", {}).get("Supplier Part", []),
        footprint=dict(uuid=part["fp_uuid"], title=meta.get("title"), source=meta.get("source")),
        placement={k: part[k] for k in ("x", "y", "ang", "layer")},
        pins=pins,
        pads=pads,
        pad_count=sum(map(len, pads.values())),
        multiple_pad_pins=sorted(n for n, group in pads.items() if n and len(group) > 1),
        exposed_pad_labels=sorted(
            n
            for n, pin in pins.items()
            if pin["name"].upper() in {"EP", "EPAD", "EXPOSED PAD", "THERMAL PAD"}
        ),
    )


def _numbers(part: Row) -> set[str]:
    return set(part["pins"]) | set(part["pads"])


def _mapping(raw: Any, left: Row, right: Row) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise ValueError("pin_map 应为原脚号到候选脚号的对象")
    numbers = _numbers(left)
    mapping = {n: n for n in sorted(numbers)}
    for old, new in raw.items():
        if _text(old, "pin_map") not in numbers or _text(new, "pin_map") not in _numbers(right):
            raise ValueError(f"pin_map 找不到实际脚号 {old} → {new}")
        mapping[old] = new
    if len(set(mapping.values())) != len(mapping):
        raise ValueError("pin_map 不能合并不同脚号，请同时核对未列出的同号脚")
    return mapping


def _paired(src: list[Row], dst: list[Row]) -> list[tuple[Row, Row]]:
    """先消去完全相同的盘。余下同脚多盘按局部中心与尺寸近似配对，仅用于定位差异。"""
    left, right = list(src), list(dst)
    for a in src:
        for b in right:
            if a["kind"] == b["kind"] and a["geometry"] == b["geometry"]:
                left.remove(a)
                right.remove(b)
                break

    def position(pad: Row) -> tuple[float, ...]:
        geo = pad["geometry"]
        face = geo.get("defaultPad") or {}
        return (
            geo.get("centerX", geo.get("x")) or 0,
            geo.get("centerY", geo.get("y")) or 0,
            face.get("width") or 0,
            face.get("height") or 0,
        )

    pairs = []
    while left and right:
        x, y = min(
            ((p, q) for p in left for q in right),
            key=lambda pair: (
                pair[0]["kind"] != pair[1]["kind"],
                math.dist(position(pair[0]), position(pair[1])),
            ),
        )
        left.remove(x)
        right.remove(y)
        pairs.append((x, y))
    return pairs


def _changes(a: Row, b: Row, prefix: str = "") -> Row:
    changed: Row = {}
    for k in sorted(a.keys() | b.keys()):
        x, y = a.get(k), b.get(k)
        if isinstance(x, dict) and isinstance(y, dict):
            changed.update(_changes(x, y, prefix + k + "."))
        elif k not in a or k not in b or x != y:
            changed[prefix + k] = dict(reference=x, candidate=y)
    return changed


def _compare(left: Row, right: Row, mapping: dict[str, str], issues: list[Row]) -> None:
    for extra in sorted(_numbers(right) - set(mapping.values())):
        issues.append(dict(issue="CANDIDATE_ONLY", candidate_pin=extra))
    for old, new in mapping.items():
        loc = dict(reference_pin=old, candidate_pin=new)
        if new not in _numbers(right):
            issues.append(dict(issue="REFERENCE_ONLY", **loc))
            continue
        a, b = left["pins"].get(old, {}), right["pins"].get(new, {})
        for key in ("name", "type"):
            if a.get(key) != b.get(key):
                issues.append(
                    dict(
                        issue="PIN_FUNCTION",
                        field=key,
                        reference=a.get(key),
                        candidate=b.get(key),
                        **loc,
                    )
                )
        # 同脚可能同时有普通引脚和一块大面积散热焊盘，不得按脚号合并或按局部 ID 比对。
        src = left["pads"].get(old, [])
        dst = right["pads"].get(new, [])
        if len(src) != len(dst):
            issues.append(dict(issue="PAD_COUNT", reference=len(src), candidate=len(dst), **loc))
        for x, y in _paired(src, dst):
            fields = _changes(x["geometry"], y["geometry"])
            if x["kind"] != y["kind"]:
                fields["kind"] = dict(reference=x["kind"], candidate=y["kind"])
            issues.append(
                dict(
                    issue="PAD_GEOMETRY",
                    reference_id=x["id"],
                    candidate_id=y["id"],
                    fields=fields,
                    **loc,
                )
            )


def _ratings(rows: Any, issues: list[Row], unknown: list[str]) -> list[Row]:
    if not isinstance(rows, list):
        raise ValueError("ratings 应为同单位参数对照列表")
    result = []
    for row in rows:
        if not isinstance(row, dict) or set(row) - {
            "name",
            "unit",
            "minimum",
            "maximum",
            "value",
            "source",
            "conditions",
        }:
            raise ValueError("ratings 只接受参数名、单位、上下限、实值、来源和条件")
        name = _text(row.get("name"), "name")
        _text(row.get("unit"), "unit")
        for key in ("source", "conditions"):
            if row.get(key) is not None and row[key] != "":
                _text(row[key], key)
        for key in ("minimum", "maximum", "value"):
            if row.get(key) is not None and (
                type(row[key]) not in (int, float) or not math.isfinite(row[key])
            ):
                raise ValueError(f"{name} 的 {key} 必须是有限数值")
        lo, hi, value = row.get("minimum"), row.get("maximum"), row.get("value")
        if lo is not None and hi is not None and lo > hi:
            raise ValueError(f"{name} 的上下限颠倒")
        missing = []
        if value is None:
            missing.append("value")
        if not row.get("source"):
            missing.append("source")
        if lo is None and hi is None:
            missing.append("minimum/maximum")
        if missing:
            status = "UNKNOWN"
            unknown.append(f"{name} 缺少 {', '.join(missing)}，未比较")
        elif (lo is not None and value < lo) or (hi is not None and value > hi):
            status = "OUTSIDE_INPUT_LIMITS"
            issues.append(dict(issue="RATING_LIMIT", **row))
        else:
            status = "WITHIN_INPUT_LIMITS"
        result.append(dict(row, status=status, missing=missing))
    return result


def audit_compatibility(archive: Path, config: Row, base: Path) -> Row:
    """对照归档事实和可选的外部输入。无写入、无选型，也不向执行器提供放行结论。"""
    return _audit_compatibility(BoardRead(archive), config, base)


def _audit_compatibility(source: BoardRead, config: Row, base: Path) -> Row:
    archive = source.path
    allowed = {"reference", "candidate", "candidate_archive", "pin_map", "ratings"}
    if not isinstance(config, dict) or set(config) - allowed:
        raise ValueError("对照配置仅接受 reference、candidate、candidate_archive、pin_map、ratings")
    ref = _text(config.get("reference"), "reference")
    candidate = _text(config.get("candidate"), "candidate")
    path = _file(base, config["candidate_archive"]) if "candidate_archive" in config else archive
    original = _load(source)
    same = path.samefile(archive)
    if same and candidate == ref:
        raise ValueError("同一归档请给出两个不同的位号")
    second = original if same else _load(BoardRead(path))
    issues: list[Row] = []
    unknown = ["未列明的额定值、热阻、栅极驱动及工作条件未核实，不能从料号、焊盘或脚名推导"]
    left = _part(original, ref, "reference", issues, unknown)
    right = _part(second, candidate, "candidate", issues, unknown)
    mapping = _mapping(config.get("pin_map", {}), left, right)
    if any(k != v for k, v in mapping.items()):
        unknown.append("使用了指定脚号映射，未证明不改网表即可原位替换")
    _compare(left, right, mapping, issues)
    ratings = _ratings(config.get("ratings", []), issues, unknown)
    missing = [r["name"] for r in ratings if r["status"] == "UNKNOWN"]
    if _sha(archive) != left["archive_sha256"] or _sha(path) != right["archive_sha256"]:
        raise ValueError("核查期间归档发生变化，请重新读取")
    return dict(
        schema="xingluoyin.power-compatibility/1",
        ok=not issues,
        status="REVIEW" if issues else "CHECKED",
        issues=issues,
        unverified=unknown,
        rating_summary=dict(
            requested=len(ratings),
            compared=len(ratings) - len(missing),
            outside_limits=sum(r["status"] == "OUTSIDE_INPUT_LIMITS" for r in ratings),
            unknown=missing,
        ),
        details=dict(
            reference=left,
            candidate=right,
            pin_map=mapping,
            same_net_labels=_same_net_labels(left, right, mapping),
            ratings=ratings,
        ),
        scope="只对照指定映射下的原理图脚名、引脚类型及封装局部 PAD/HOLE 记录（mil、度）。"
        "同号多盘、散热盘及固定耳按实际图元保留，不猜测用途。板上坐标、朝向、网络和库 UUID 不作为匹配依据。"
        "外部参数仅按输入的同单位数值比较，未验证来源或工况。CHECKED 只表示已比较项未见差异，"
        "UNKNOWN 项未计入比较，不表示可直接替换或允许写入。",
    )
