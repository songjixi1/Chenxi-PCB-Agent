"""只读物料审查，所有改动均在温湿度样例的临时副本内。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest

from eda_agent.material_audit import _purchase, audit_materials, compact

SOURCE = Path(__file__).resolve().parents[2] / "examples/desktop-climate/before.epro2"


def _fixture(tmp_path: Path, **edits: str) -> Path:
    """分别改 R1 图页属性或 PCB 属性，保留共享 Device 库记录。"""
    dest = tmp_path / "copy.epro2"
    with ZipFile(SOURCE) as src, ZipFile(dest, "w") as out:
        for file in src.namelist():
            payload = src.read(file)
            if file.endswith(".epru"):
                lines = []
                for line in payload.decode().splitlines(keepends=True):
                    if (
                        line.startswith('{"type":"ATTR"')
                        and '"parentId":"477d324bea6124fd"' in line
                    ):
                        head, body = line.split("||", 1)
                        obj = json.loads(body.rstrip().removesuffix("|"))
                        if obj["key"] in edits:
                            obj["value"] = edits[obj["key"]]
                            line = (
                                head
                                + "||"
                                + json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
                                + "|\n"
                            )
                    if line.startswith('{"type":"COMPONENT"') and '"id":"abd7c3601f67953c"' in line:
                        head, body = line.split("||", 1)
                        obj = json.loads(body.rstrip().removesuffix("|"))
                        for key in ("Value", "Add into BOM", "Designator"):
                            if "pcb." + key in edits:
                                obj["attrs"][key] = edits["pcb." + key]
                        line = (
                            head
                            + "||"
                            + json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
                            + "|\n"
                        )
                        if "attr.Value" in edits:
                            attr = dict(
                                parentId="abd7c3601f67953c", key="Value", value=edits["attr.Value"]
                            )
                            line += (
                                '{"type":"ATTR","ticket":204712,"id":"testval"}||'
                                + json.dumps(attr, ensure_ascii=False, separators=(",", ":"))
                                + "|\n"
                            )
                    lines.append(line)
                payload = "".join(lines).encode()
            out.writestr(file, payload)
    return dest


def test_inventory_reads_inherited_library_and_preserves_source() -> None:
    before = hashlib.sha256(SOURCE.read_bytes()).hexdigest()
    report = audit_materials(SOURCE, {"expected": [{"designator": "R1", "value": "10kΩ"}]})
    assert report["ok"] and report["status"] == "CHECKED" and not report["issues"]
    assert (
        report["identity"]["archive_sha256"]
        == before
        == hashlib.sha256(SOURCE.read_bytes()).hexdigest()
    )
    assert report["counts"]["components"] == report["counts"]["grouped_quantity"] == 6
    assert report["counts"]["purchase_groups"] == 5
    r = report["parts"]["R1"]
    assert r["device_value"] == "10kΩ" and r["pcb_value"] == "10k"
    assert r["mpn"] == "0603WAF1002T5E" and r["supplier_part"] == "C25804"
    group = next(g for g in report["purchase_groups"] if g["supplier_part"] == "C25804")
    assert group["variants"] == {r["footprint_uuid"]: ["R1", "R2"]}
    assert "parts" not in compact(report)
    json.dumps(report, allow_nan=False)


@pytest.mark.parametrize(
    ("edits", "code"),
    [
        ({"Value": "4k7", "pcb.Value": "4.7kΩ"}, "DEVICE_VALUE_MISMATCH"),
        ({"Value": "4k7"}, "GRAPH_BOARD_VALUE_MISMATCH"),
        ({"Supplier Part": "C23162"}, "MATERIAL_CONFLICT"),
        ({"Manufacturer Part": "OTHER"}, "MATERIAL_CONFLICT"),
        ({"Footprint": "other"}, "FOOTPRINT_MISMATCH"),
        ({"Device": "other"}, "DEVICE_MISMATCH"),
        ({"pcb.Add into BOM": "unknown"}, "ASSEMBLY_CONFLICT"),
    ],
)
def test_material_conflicts_are_not_grouped(
    tmp_path: Path, edits: dict[str, str], code: str
) -> None:
    report = audit_materials(_fixture(tmp_path, **edits), {})
    assert not report["ok"] and report["status"] == "REVIEW"
    assert code in report["parts"]["R1"]["issues"]
    assert code in compact(report)["issue_counts"]
    assert not any(
        "R1" in refs for g in report["purchase_groups"] for refs in g["variants"].values()
    )
    if "Supplier Part" in edits:
        row = next(row for row in report["issues"] if row["issue"] == code)
        assert row["device"] == "C25804" and row["values"] == ["C23162", "C25804"]


def test_order_groups_distinguish_connector_labels_from_electrical_values() -> None:
    parts = audit_materials(SOURCE, {})["parts"]
    parts["J2"] = dict(parts["J1"], designator="J2", value="OLED_I2C", issues=[])
    issues: list[dict[str, Any]] = []
    groups = _purchase(parts, issues)
    assert not issues
    assert next(g for g in groups if g["supplier_part"] == "C2691448")["quantity"] == 2
    parts["R1"].update(device_value="", value="4.7k")
    parts["R2"].update(device_value="", value="10k")
    groups = _purchase(parts, issues)
    assert [i["issue"] for i in issues] == ["ORDER_VALUE_CONFLICT"]
    assert not any(g["supplier_part"] == "C25804" for g in groups)


@pytest.mark.parametrize(
    ("field", "edits", "values"),
    [
        ("Designator", {"pcb.Designator": "R8"}, ["R1", "R8"]),
        ("Value", {"pcb.Value": "4.7k", "attr.Value": "10k"}, ["10k", "4.7k"]),
    ],
)
def test_pcb_visible_attributes_cannot_mask_conflicting_instance(
    tmp_path: Path, field: str, edits: dict[str, str], values: list[str]
) -> None:
    report = audit_materials(_fixture(tmp_path, **edits), {})
    assert not report["ok"] and report["status"] == "REVIEW"
    assert report["issues"] == [
        dict(designator="R1", issue="PCB_ATTRIBUTE_CONFLICT", field=field, values=values)
    ]
    assert not any(g["supplier_part"] == "C25804" for g in report["purchase_groups"])


def test_equivalent_pcb_value_attributes_are_accepted(tmp_path: Path) -> None:
    path = _fixture(tmp_path, **{"pcb.Designator": "R1", "attr.Value": "10000Ω"})
    report = audit_materials(path, {})
    assert report["ok"] and report["counts"]["grouped_quantity"] == 6


def test_not_fitted_override_is_per_instance(tmp_path: Path) -> None:
    report = audit_materials(_fixture(tmp_path, **{"pcb.Add into BOM": "no"}), {})
    assert report["ok"] and report["counts"]["dnp"] == 1
    assert report["counts"]["grouped_quantity"] == 5
    assert report["parts"]["R1"]["assembly"] == "dnp"
    assert report["parts"]["R2"]["assembly"] == "fitted"


def test_scoped_list_distinguishes_old_missing_extra_and_supplier_change() -> None:
    data = {
        "expected": [
            {"designator": "R1", "value": "1k", "supplier_part": "C999"},
            {"designator": "C2", "value": "1uF"},
        ],
        "expected_scope": ["R1", "C1"],
    }
    report = audit_materials(SOURCE, data)
    changes = report["comparison"]["expected"]
    assert [(c["issue"], c["designator"], c.get("field")) for c in changes] == [
        ("REFERENCE_MISMATCH", "R1", "supplier_part"),
        ("REFERENCE_MISMATCH", "R1", "value"),
        ("EXTRA_REFERENCE", "C2", None),
        ("MISSING_REFERENCE", "C1", None),
    ]
    assert report["status"] == "REVIEW"
    assert all(r["source"] == "expected" for r in report["issues"])


def test_bom_and_catalog_are_bound_and_checked(tmp_path: Path) -> None:
    bom = tmp_path / "物料.csv"
    bom.write_text(
        "位号,立创编号,数量\nC1,C14663,1\nC2,C14445,1\nJ1,C2691448,1\nR1 R2,C25804,2\nU1,C2909890,1\n",
        "utf-8-sig",
    )
    variants = tmp_path / "差异.csv"
    variants.write_text(
        "位号,立创号,当前封装,公库封装,保留依据\nR1,C25804,R0603,R0603-B,焊盘不同\nR2,C25804,R0603,R0603-B,焊盘不同\n",
        "utf8",
    )
    config = {"bom": bom.name, "variants": variants.name}
    report = audit_materials(SOURCE, config, tmp_path)
    assert report["ok"], report["issues"]
    assert report["counts"]["catalog_groups"] == 1
    assert report["counts"]["catalog_differences"] == 2
    assert report["sources"]["bom"]["sha256"] == hashlib.sha256(bom.read_bytes()).hexdigest()
    assert compact(report)["bom_compared_parts"] == {"supplier_part": 6}
    bom.write_text("位号,立创编号,数量\nR1 R2,C900,2\n", "utf8")
    variants.write_text(variants.read_text("utf8").replace("R0603,", "wrong,"), "utf8")
    stale = audit_materials(SOURCE, config, tmp_path)
    assert compact(stale)["issue_counts"] == {
        "STALE_VARIANT": 2,
        "MISSING_REFERENCE": 4,
        "REFERENCE_MISMATCH": 2,
    }
    bom.write_text("位号,立创编号,数量\nR1,C25804,2\n", "utf8")
    with pytest.raises(ValueError, match="数量"):
        audit_materials(SOURCE, config, tmp_path)


@pytest.mark.parametrize(
    "header", ["LCSC Part #", " LCSC Part Number ", "lcsc_part_no.", "立创料号", "Supplier Part #"]
)
def test_bom_checks_order_codes_even_when_all_values_match(tmp_path: Path, header: str) -> None:
    bom = tmp_path / "BOM.csv"
    parts = audit_materials(SOURCE, {})["parts"]
    body = "".join(
        f"{ref},1,{part['value']},{part['supplier_part']}\n" for ref, part in parts.items()
    )
    csv = f"Designator,Quantity,Value,{header}\n" + body
    bom.write_text(csv, "utf8")
    config = {"bom": bom.name}
    assert audit_materials(SOURCE, config, tmp_path)["ok"]
    bom.write_text(csv.replace("C25804", "C99999999"), "utf8")
    report = audit_materials(SOURCE, config, tmp_path)
    assert not report["ok"]
    assert compact(report)["bom_compared_parts"] == {"supplier_part": 6, "value": 6}
    assert sorted((row["designator"], row["field"]) for row in report["comparison"]["bom"]) == [
        ("R1", "supplier_part"),
        ("R2", "supplier_part"),
    ]


@pytest.mark.parametrize(
    ("header", "reason"), [("LCSC Part #", "冲突"), ("LCSC Code (custom)", "料号列")]
)
def test_bom_rejects_ambiguous_order_columns(tmp_path: Path, header: str, reason: str) -> None:
    bom = tmp_path / "BOM.csv"
    bom.write_text(f"Designator,Value,立创编号,{header}\nR1,10k,C25804,C99999999\n", "utf8")
    with pytest.raises(ValueError, match=reason):
        audit_materials(SOURCE, {"bom": bom.name}, tmp_path)


@pytest.mark.parametrize(
    "cfg",
    [
        {"execute": False},
        {"expected": []},
        {"expected": [{"designator": "R1", "part": "10k"}]},
        {"expected": [{"designator": "R1", "value": "10k"}] * 2},
        {"expected": [{"designator": "R1", "value": "10k"}], "expected_scope": ["R1", "R1"]},
        {"expected_scope": ["R1"]},
    ],
)
def test_reject_ambiguous_input(cfg: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        audit_materials(SOURCE, cfg)


def test_added_material_readback_is_scoped_and_reports_wrong_code(tmp_path: Path) -> None:
    from eda_agent.material_audit import check_added_materials

    part = audit_materials(SOURCE, {})["parts"]["R1"]
    spec = {k: part[k] for k in ("designator", "supplier_part", "mpn")}
    result = check_added_materials(SOURCE, [spec])
    assert result["status"] == "CHECKED" and result["compared"] == ["R1"]
    assert len(result["parts"]) == 1 and result["parts"][0]["device_uuid"]
    wrong = check_added_materials(SOURCE, [dict(spec, supplier_part="C0000")])
    assert (
        wrong["status"] == "MISMATCH" and wrong["differences"][0]["actual"] == spec["supplier_part"]
    )
    assert check_added_materials(SOURCE, [dict(spec, designator="ABSENT")])["missing"] == ["ABSENT"]
    assert check_added_materials(SOURCE, [dict(spec, supplier_part="")])["status"] == "REVIEW"
    conflicted = _fixture(tmp_path, Value="1k")
    assert check_added_materials(conflicted, [spec])["status"] == "REVIEW"
