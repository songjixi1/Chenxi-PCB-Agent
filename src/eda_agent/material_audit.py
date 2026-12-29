"""归档物料一致性审查。采购归并不能证明封装可替换，不查询在线库。"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from eda_agent.material_values import equivalent_value, value_key
from eda_agent.safe_executor.historical_source import (
    BoardRead,
    _meta,
    host_pcbs,
)

Row = dict[str, Any]
_FIELDS = {"value", "mpn", "supplier_part", "device_uuid", "footprint_uuid"}
_CODES = {"mpn": "Manufacturer Part", "supplier_part": "Supplier Part"}


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _inventory(source: BoardRead, issues: list[Row]) -> tuple[Row, dict[str, Row]]:
    """仅统计唯一宿主。按物理 UID 合并跨页子部，不能用同名位号拼接身份。"""
    snap = source.snapshot
    pcb = host_pcbs(snap.documents)[0]
    board = source.board
    owner = _meta(pcb).get("board")
    pages = {o.page for o in snap.owners if owner and o.board == owner}
    if not pages:
        raise ValueError("无法确定宿主原理图图页")
    devices = {
        d.uuid: _meta(d).get("attributes") or {} for d in snap.documents if d.kind == "DEVICE"
    }
    titles = {d.uuid: _meta(d).get("title") for d in snap.documents if d.kind == "FOOTPRINT"}
    sch: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for sheet in snap.sheets:
        if sheet.document.uuid not in pages:
            continue
        for inst in sheet.instances:
            if inst.source.deleted:
                continue
            if not inst.uid:
                if inst.designator:
                    issues.append(dict(designator=inst.designator, issue="MISSING_SCHEMATIC_UID"))
                continue
            for attr in inst.attributes:
                val = _text(attr.data.get("value"))
                if not attr.deleted and val:
                    sch[inst.uid][str(attr.data.get("key"))].add(val)
    attrs: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for atom in pcb.records:
        if atom.deleted:
            continue
        if atom.kind == "COMPONENT":
            instance_attrs = atom.data.get("attrs") or {}
            if not isinstance(instance_attrs, dict):
                raise ValueError("PCB 实例属性格式不正确")
            for key, val in instance_attrs.items():
                if _text(val):
                    attrs[atom.local_id][key].add(_text(val))
        if atom.kind == "ATTR" and _text(atom.data.get("value")):
            attrs[str(atom.data.get("parentId"))][str(atom.data.get("key"))].add(
                _text(atom.data["value"])
            )

    parts: dict[str, Row] = {}
    uids: set[str] = set()
    for p in board["components"]:
        ref, uid = p["des"], p["uid"]
        if ref in parts or uid in uids:
            raise ValueError(f"PCB 位号或 UID 重复，不能归并物料：{ref}")
        uids.add(uid)
        parts[ref] = _check_part(p, sch.get(uid, {}), attrs[p["pid"]], devices, titles, issues)

    for uid in sorted(sch.keys() - uids):
        if sch[uid].get("Convert to PCB") != {"no"}:
            issues.append(
                dict(
                    issue="PCB_MISSING",
                    uid=uid,
                    designators=sorted(sch[uid].get("Designator", set())),
                )
            )
    if not parts:
        raise ValueError("无可核对的 PCB 器件")
    return dict(archive_sha256=snap.archive_sha256, pcb_doc_uuid=pcb.uuid, board_uuid=owner), parts


def _check_part(
    component: Row,
    sch: dict[str, set[str]],
    pcb: dict[str, set[str]],
    devices: Row,
    titles: Row,
    issues: list[Row],
) -> Row:
    ref, uid = component["des"], component["uid"]
    device_ids = sorted(pcb.get("Device", set()))
    device = device_ids[0] if len(device_ids) == 1 else ""
    lib = devices.get(device, {})
    if not isinstance(lib, dict):
        raise ValueError(f"{ref} 的器件库属性格式不正确")
    library_value = _text(lib.get("Value"))
    value = component["val"] or min(sch.get("Value") or sch.get("Name") or {""})
    found: list[Row] = []

    def flag(code: str, **detail: Any) -> None:
        found.append(dict(designator=ref, issue=code, **detail))

    if not sch or sch.get("Designator") != {ref} or pcb.get("Unique ID") != {uid}:
        flag("SCHEMATIC_IDENTITY", uid=uid, schematic=sorted(sch.get("Designator", set())))
    # 解析器为布局选取最终显示值，采购核对仍须检查实例属性与独立 ATTR 的全部证据。
    designators = pcb.get("Designator", set())
    if designators != {ref}:
        flag("PCB_ATTRIBUTE_CONFLICT", field="Designator", values=sorted(designators))
    pcb_values = pcb.get("Value", set())
    if any(not equivalent_value(v, component["val"]) for v in pcb_values):
        flag("PCB_ATTRIBUTE_CONFLICT", field="Value", values=sorted(pcb_values))
    if not device or not lib or sch.get("Device") != {device}:
        flag(
            "DEVICE_MISMATCH",
            schematic=sorted(sch.get("Device", set())),
            pcb=device_ids,
            library_record=bool(lib),
        )
    fp = component["fp_uuid"]
    sch_fp = sch.get("Footprint") or {_text(lib.get("Footprint"))}
    if (
        not fp
        or not component["fp_verified"]
        or sch_fp != {fp}
        or pcb.get("Footprint", {fp}) != {fp}
    ):
        flag("FOOTPRINT_MISMATCH", schematic=sorted(sch_fp), pcb=fp)
    flags = {s.lower() for s in sch.get("Add into BOM", set()) | pcb.get("Add into BOM", set())}
    if not flags:
        flags = {_text(lib.get("Add into BOM")).lower() or "yes"}
    if flags not in ({"yes"}, {"no"}):
        flag("ASSEMBLY_CONFLICT", flags=sorted(flags))
    # 板上 DNP 可覆盖库的默认实装状态。仅有明确不入 BOM 且纯机械孔才视为机械项。
    mechanical = bool(component["pads"] or component["holes"]) and all(
        pad["through_hole"] and not pad["plated"] and not pad["net"] for pad in component["pads"]
    )
    status = "fitted" if flags != {"no"} else "mechanical" if mechanical else "dnp"
    part: Row = dict(
        designator=ref,
        uid=uid,
        assembly=status,
        value=value,
        schematic_values=component["schematic_values"],
        pcb_value=component["val"],
        device_value=library_value,
        device_uuid=device,
        footprint_uuid=fp,
        footprint=titles.get(fp),
        library_footprint=component["fp_library_uuid"],
        override=component["fp_override_status"],
    )
    manufacturers = component["part_identity"].get("Manufacturer", [])
    part["manufacturer"] = manufacturers[0] if len(manufacturers) == 1 else ""
    if len(manufacturers) > 1:
        flag("MATERIAL_CONFLICT", field="manufacturer", values=manufacturers)
    for key, attr_key in _CODES.items():
        evidence = component["part_identity"].get(attr_key, [])
        part[key] = evidence[0] if len(evidence) == 1 else ""
        if len(evidence) > 1:
            flag("MATERIAL_CONFLICT", field=key, values=evidence, device=lib.get(attr_key))
        elif status == "fitted" and not part[key]:
            flag("MISSING_MATERIAL", field=key)
    if status == "fitted":
        suppliers = sch.get("Supplier", set()) | pcb.get("Supplier", set())
        if lib.get("Supplier"):
            suppliers.add(_text(lib["Supplier"]))
        if suppliers and any(s.casefold() not in {"lcsc", "立创商城"} for s in suppliers):
            flag("UNVERIFIED_SUPPLIER", suppliers=sorted(suppliers))
        if part["supplier_part"] and not re.fullmatch(r"C[0-9]+", part["supplier_part"]):
            flag("UNVERIFIED_SUPPLIER_PART", value=part["supplier_part"])
        if any(not equivalent_value(v, component["val"]) for v in component["schematic_values"]):
            flag(
                "GRAPH_BOARD_VALUE_MISMATCH",
                schematic=component["schematic_values"],
                pcb=component["val"],
            )
        if library_value and value and not equivalent_value(library_value, value):
            flag("DEVICE_VALUE_MISMATCH", instance=value, device=library_value)
    part["issues"] = [row["issue"] for row in found]
    issues.extend(found)
    return part


def _purchase(parts: dict[str, Row], issues: list[Row]) -> list[Row]:
    by_code: dict[str, list[Row]] = defaultdict(list)
    for part in parts.values():
        if part["assembly"] == "fitted" and part["supplier_part"]:
            by_code[part["supplier_part"]].append(part)
    groups: list[Row] = []
    for code, rows in sorted(by_code.items()):
        brands = {p["manufacturer"].casefold() for p in rows if p["manufacturer"]}
        if len({p["mpn"] for p in rows if p["mpn"]}) > 1 or len(brands) > 1:
            issues.append(
                dict(
                    issue="ORDER_MPN_CONFLICT",
                    supplier_part=code,
                    designators=sorted(p["designator"] for p in rows),
                )
            )
            for p in rows:
                p["issues"].append("ORDER_MPN_CONFLICT")
        # 无库值的相同连接器常用 Value 标注端口用途。跨位号只比较库参数或电气量。
        elif any(p["device_value"] or value_key(p["value"])[0] != "raw" for p in rows) and any(
            not equivalent_value(p["value"], rows[0]["value"]) for p in rows
        ):
            issues.append(
                dict(
                    issue="ORDER_VALUE_CONFLICT",
                    supplier_part=code,
                    designators=sorted(p["designator"] for p in rows),
                )
            )
            for p in rows:
                p["issues"].append("ORDER_VALUE_CONFLICT")
        if any(p["issues"] for p in rows):
            continue
        by_fp: dict[str, list[str]] = defaultdict(list)
        for p in rows:
            by_fp[p["footprint_uuid"]].append(p["designator"])
        groups.append(
            dict(
                supplier_part=code,
                mpn=rows[0]["mpn"],
                quantity=len(rows),
                variants={k: sorted(v) for k, v in sorted(by_fp.items())},
            )
        )
    return groups


def _read_csv(base: Path, path: Any, source: Row) -> list[dict[str, str]]:
    if not isinstance(path, str) or not path.strip():
        raise ValueError("对照 CSV 路径须为非空字符串")
    raw = (base / path).read_bytes()
    text = raw.decode("utf-8-sig")
    # 嘉立创原生 getBomFile(..., "csv") 也可能返回制表符分隔的数据。
    delimiter = "\t" if "\t" in text.partition("\n")[0] else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter, strict=True)
    try:
        fields = reader.fieldnames or []
        if not fields or len(set(fields)) != len(fields):
            raise ValueError("对照 CSV 需要唯一的列名")
        rows = list(reader)
    except csv.Error as exc:
        raise ValueError("对照 CSV 格式无效") from exc
    if not rows or any(None in row or None in row.values() for row in rows):
        raise ValueError("对照 CSV 为空或列数不一致")
    source.update(file=Path(path).name, sha256=hashlib.sha256(raw).hexdigest())
    return [{k: v.strip() for k, v in r.items()} for r in rows]


def _bom_columns(rows: list[dict[str, str]]) -> dict[str, list[str]]:
    """只归一化列名，不改动料号。保留同义列逐行核对，防止后列掩盖前列。"""
    aliases = {
        "designator": ("位号", "Designator"),
        "quantity": ("数量", "Quantity", "Qty"),
        "supplier_part": (
            "立创编号",
            "立创号",
            "立创料号",
            "立创商城编号",
            "嘉立创料号",
            "订货编号",
            "LCSC",
            "LCSC #",
            "LCSC Part",
            "LCSC Part #",
            "LCSC Part Number",
            "LCSC Part No",
            "Supplier Part",
            "Supplier Part #",
            "Supplier Part Number",
            "Supplier Part No",
        ),
        "mpn": (
            "制造商料号或机械项",
            "制造商料号",
            "Manufacturer Part",
            "Manufacturer Part #",
            "Manufacturer Part Number",
            "Manufacturer Part No",
            "Mfr Part #",
            "Mfr Part Number",
        ),
        "value": ("参数值", "Value"),
        "assembly": ("状态",),
    }

    def normalize(name: str) -> str:
        return re.sub(r"[\s._-]+", "", name).casefold()

    keys = {normalize(name): key for key, names in aliases.items() for name in (*names, key)}
    columns: dict[str, list[str]] = defaultdict(list)
    for header in rows[0]:
        token = normalize(header)
        if key := keys.get(token):
            columns[key].append(header)
        elif re.search(r"料号|订货号|立创.*(?:号|编码)|mpn|part(?:#|number|no$)", token) or (
            ("lcsc" in token or "立创" in token)
            and any(re.fullmatch(r"C\d+", row[header], re.IGNORECASE) for row in rows)
        ):
            raise ValueError(f"BOM 料号列 {header!r} 含义不明确，请指定为 supplier_part 或 mpn")
    return columns


def _bom(rows: list[dict[str, str]]) -> list[Row]:
    columns = _bom_columns(rows)
    lines: list[Row] = []
    for row in rows:
        normalized: Row = {}
        for key, names in columns.items():
            values = {row[n] for n in names if row.get(n)}
            if len(values) > 1:
                raise ValueError(f"BOM 的 {key} 出现多个冲突值")
            if values:
                normalized[key] = values.pop()
        refs = re.split(r"[,、，;\s]+", normalized.pop("designator", ""))
        if normalized.pop("quantity", str(len(refs))) != str(len(refs)):
            raise ValueError(f"BOM 数量与位号个数不符：{refs}")
        status = normalized.get("assembly", "装配")
        normalized["assembly"] = {"装配": "fitted", "不装": "dnp", "机械": "mechanical"}.get(
            status, status
        )
        if normalized["assembly"] not in {"dnp", "fitted", "mechanical"}:
            raise ValueError(f"不认识的装配状态：{status}")
        if normalized["assembly"] == "fitted" and not _FIELDS.intersection(normalized):
            raise ValueError("实装明细需提供立创编号、制造商料号或独立 Value 列")
        lines.extend(dict(designator=ref, **normalized) for ref in refs)
    return lines


def _compare(lines: Any, parts: dict[str, Row], scope: Any, *, full: bool) -> list[Row]:
    if not isinstance(lines, list) or not lines:
        raise ValueError("对照需要非空明细数组")
    if scope is not None and (
        not isinstance(scope, list)
        or not scope
        or any(not isinstance(ref, str) or not ref.strip() or ref.strip() != ref for ref in scope)
        or len(set(scope)) != len(scope)
    ):
        raise ValueError("expected_scope 需为不重复的完整位号数组")
    wanted = set(scope) if scope else set()
    seen: set[str] = set()
    changes: list[Row] = []
    fields = _FIELDS | ({"assembly"} if full else set())
    for line in lines:
        if (
            not isinstance(line, dict)
            or set(line) - fields - {"designator"}
            or "designator" not in line
            or not fields.intersection(line)
            or not all(isinstance(v, str) and v.strip() for v in line.values())
        ):
            raise ValueError("逐件对照需唯一位号及非空、受支持的物料字段")
        ref = line["designator"].strip()
        if ref in seen:
            raise ValueError(f"对照位号重复：{ref}")
        seen.add(ref)
        if ref not in parts or (scope and ref not in wanted):
            changes.append(dict(issue="EXTRA_REFERENCE", designator=ref))
            continue
        for key in sorted(fields.intersection(line)):
            old, actual = line[key].strip(), parts[ref][key]
            if old == actual or (key == "value" and equivalent_value(old, actual)):
                continue
            changes.append(
                dict(
                    issue="REFERENCE_MISMATCH",
                    designator=ref,
                    field=key,
                    expected=old,
                    actual=actual,
                )
            )
    for ref in sorted(wanted - seen):
        changes.append(dict(issue="MISSING_REFERENCE", designator=ref))
    return changes


def _variants(rows: list[dict[str, str]], parts: dict[str, Row], issues: list[Row]) -> list[Row]:
    groups: dict[tuple[str, ...], list[str]] = defaultdict(list)
    seen: set[str] = set()
    for row in rows:
        ref = row.get("位号", "")
        key = tuple(row.get(k, "") for k in ("立创号", "当前封装", "公库封装", "保留依据"))
        if not ref or ref in seen or not all(key):
            raise ValueError("差异表需要唯一位号、立创号、当前封装、公库封装及保留依据")
        seen.add(ref)
        part = parts.get(ref)
        if (
            not part
            or part["supplier_part"] != key[0]
            or part["footprint"] != key[1]
            or (row.get("型号") and part["mpn"] != row["型号"])
        ):
            issues.append(dict(issue="STALE_VARIANT", designator=ref))
            continue
        groups[key].append(ref)
    return [
        dict(
            supplier_part=code,
            local=local,
            catalog=catalog,
            reason=reason,
            designators=sorted(refs),
        )
        for (code, local, catalog, reason), refs in sorted(groups.items())
    ]


def audit_materials(archive: Path, data: Row, base: Path | None = None) -> Row:
    """只按归档事实核对采购、装配与外部资料，不写盘，不调用 EDA。"""
    return _audit_materials(BoardRead(archive), data, base)


def _audit_materials(archive: BoardRead, data: Row, base: Path | None) -> Row:
    if not isinstance(data, dict) or set(data) - {"expected", "expected_scope", "bom", "variants"}:
        raise ValueError("只允许 expected、expected_scope、bom、variants")
    if "expected_scope" in data and ("expected" not in data or data["expected_scope"] is None):
        raise ValueError("expected_scope 须与 expected 一起使用")
    if archive.path.suffix.lower() != ".epro2":
        raise ValueError("物料审查需要 .epro2 单一宿主板归档")
    issues: list[Row] = []
    identity, parts = _inventory(archive, issues)
    groups = _purchase(parts, issues)
    by_status = Counter(p["assembly"] for p in parts.values())
    fitted = [ref for ref, p in parts.items() if p["assembly"] == "fitted"]
    base = base or Path.cwd()
    sources: dict[str, Row] = {}
    comparison: dict[str, list[Row]] = {}
    if "bom" in data:
        lines = _bom(_read_csv(base, data["bom"], sources.setdefault("bom", {})))
        comparison["bom"] = _compare(lines, parts, None, full=True)
        # 只有料号列实际有值的位号才算核对过料号，不把纯参数对照说成完整料号对照。
        sources["bom"]["compared_parts"] = dict(
            Counter(
                key
                for row in lines
                if row["designator"] in parts
                for key in ("supplier_part", "mpn", "value")
                if key in row
            )
        )
        listed = {r["designator"] for r in lines}
        comparison["bom"].extend(
            dict(issue="MISSING_REFERENCE", designator=ref) for ref in sorted(set(fitted) - listed)
        )
    if "expected" in data:
        comparison["expected"] = _compare(
            data["expected"], parts, data.get("expected_scope"), full=False
        )
    for key, changes in comparison.items():
        issues.extend(dict(row, source=key) for row in changes)
    catalog: list[Row] = []
    if "variants" in data:
        catalog = _variants(
            _read_csv(base, data["variants"], sources.setdefault("variants", {})), parts, issues
        )
    counts = dict(
        components=len(parts),
        fitted=by_status["fitted"],
        dnp=by_status["dnp"],
        mechanical=by_status["mechanical"],
        purchase_groups=len(groups),
        grouped_quantity=sum(g["quantity"] for g in groups),
        variant_groups=sum(len(g["variants"]) > 1 for g in groups),
        catalog_differences=sum(len(g["designators"]) for g in catalog),
        catalog_groups=len(catalog),
        issues=len(issues),
    )
    return dict(
        schema="xingluoyin.material-audit/1",
        identity=identity,
        ok=not issues,
        status="REVIEW" if issues else "CHECKED",
        counts=counts,
        issues=issues,
        parts=parts,
        purchase_groups=groups,
        sources=sources,
        comparison=comparison,
        catalog_variants=catalog,
        scope="仅核对归档与所给资料。BOM 按位号、装配状态、料号及独立 Value 列检查，不解析自由文本规格。公库差异仅据所给差异表核对。未验证焊盘可替换性、库存、价格或实物。",
    )


def check_added_materials(archive: Path, components: list[Row]) -> Row:
    """复用既有归档审查，单列本次新增件。采购文件、厂商资质与库存仍需另核。"""
    refs = {c["designator"] for c in components}
    expected = [
        {k: c[k] for k in ("designator", "supplier_part", "mpn") if c.get(k)}
        for c in components
        if c.get("supplier_part") or c.get("mpn")
    ]
    scope = sorted(r["designator"] for r in expected)
    wanted = dict(expected=expected, expected_scope=scope) if scope else {}
    try:
        audit = audit_materials(archive, wanted)
    except (KeyError, OSError, ValueError) as exc:
        return dict(status="UNVERIFIED", checked=False, reason=str(exc), requested=sorted(refs))
    problems = [v for v in audit["issues"] if v.get("designator") in refs]
    rows = [
        {
            k: part[k]
            for k in (
                "designator",
                "manufacturer",
                "mpn",
                "supplier_part",
                "device_uuid",
                "assembly",
                "footprint",
                "issues",
            )
        }
        for ref in sorted(refs)
        if (part := audit["parts"].get(ref))
    ]
    mismatches = audit["comparison"].get("expected", [])
    missed = sorted(refs - audit["parts"].keys())
    without_code = sorted(c["designator"] for c in components if not c.get("supplier_part"))
    return dict(
        status="MISMATCH"
        if mismatches or missed
        else "REVIEW"
        if problems or without_code
        else "CHECKED",
        checked=True,
        compared=scope,
        parts=rows,
        issues=problems,
        missing=missed,
        differences=mismatches,
        without_requested_code=without_code,
        note="仅对照新增件及归档里的实例和 Device。未代替原生 BOM、停产与库存核验。",
    )


def compact(report: Row) -> Row:
    """摘要保留问题分类、首批问题及实际核对范围。"""
    return {k: report[k] for k in ("schema", "identity", "status", "ok", "counts", "scope")} | dict(
        sources=list(report["sources"]),
        bom_compared_parts=report["sources"].get("bom", {}).get("compared_parts", {}),
        comparison_counts={k: len(v) for k, v in report["comparison"].items()},
        issue_counts=dict(Counter(v["issue"] for v in report["issues"])),
        issues=report["issues"][:8],
        omitted=max(0, len(report["issues"]) - 8),
    )
