"""公开样板及内存派生归档，无客户端、联网或实际换料。"""

import json
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest

from eda_agent.power_compatibility import audit_compatibility

SOURCE = Path(__file__).resolve().parents[2] / "examples/desktop-climate/before.epro2"
FP = "3bbf22bf88bbcd0d"
SYMBOL = "6413918f86d4da3c"


def _derive(path: Path, mode: str) -> Path:
    """只改 R1/R2 共用库的特定字段。原文件、其它器件和网络保持只读。"""
    with ZipFile(SOURCE) as old, ZipFile(path, "w") as new:
        for name in old.namelist():
            data = old.read(name)
            if name.endswith(".epru"):
                current = ""
                lines = []
                for line in data.decode().splitlines(keepends=True):
                    raw_head, raw_data = line.split("||", 1)
                    head = json.loads(raw_head)
                    kind = head["type"]
                    if kind == "DOCHEAD":
                        current = json.loads(raw_data.strip()[:-1])["uuid"]
                    if current == FP and kind == "PAD":
                        pad = json.loads(raw_data.strip()[:-1])
                        if mode == "mapping":
                            pad["num"] = {"1": "2", "2": "1"}[pad["num"]]
                        elif pad["num"] == "1":
                            if mode == "geometry":
                                pad.update(padOffsetX=2, layerId=2, padAngle=90)
                                pad["defaultPad"].update(padType="ELLIPSE", width=25)
                            if mode in ("extra", "fixed", "shift"):
                                # 同脚第二盘不能覆盖原引脚。固定耳不冒充编号引脚。
                                extra = dict(pad, centerX=-1 if mode == "shift" else 0)
                                extra["defaultPad"] = dict(pad["defaultPad"], width=120, height=80)
                                if mode == "fixed":
                                    extra["num"] = ""
                                lines.append(
                                    json.dumps(dict(head, id="extra"))
                                    + "||"
                                    + json.dumps(extra)
                                    + "|\n"
                                )
                        line = raw_head + "||" + json.dumps(pad) + "|\n"
                    if current == SYMBOL and kind == "ATTR":
                        attr = json.loads(raw_data.strip()[:-1])
                        if mode == "mapping" and attr["key"] == "Pin Number":
                            attr["value"] = {"1": "2", "2": "1"}[attr["value"]]
                        if mode == "function" and attr["key"] == "Pin Name":
                            attr["value"] = "GATE"
                        line = raw_head + "||" + json.dumps(attr) + "|\n"
                    if mode == "pose" and kind == "COMPONENT" and head["id"] == "abd7c3601f67953c":
                        part = json.loads(raw_data.strip()[:-1])
                        part.update(x=321, angle=90, layerId=2)
                        line = raw_head + "||" + json.dumps(part) + "|\n"
                    lines.append(line)
                data = "".join(lines).encode()
                if mode == "uuid":
                    data = data.replace(FP.encode(), b"a1b2c3d4e5f60718")
            new.writestr(name, data)
    return path


def _pair(path: Path, **fields: Any) -> dict[str, Any]:
    spec = dict(reference="R1", candidate="R1", candidate_archive=path.name, **fields)
    return audit_compatibility(SOURCE, spec, path.parent)


def test_same_board_reports_ep_and_missing_ratings() -> None:
    before = SOURCE.read_bytes()
    result = audit_compatibility(SOURCE, dict(reference="R1", candidate="R2"), SOURCE.parent)
    assert result["ok"] and result["status"] == "CHECKED"
    assert result["unverified"] and result["details"]["ratings"] == []
    assert result["rating_summary"]["compared"] == 0
    diff = audit_compatibility(SOURCE, dict(reference="R1", candidate="U1"), SOURCE.parent)
    assert not diff["ok"] and diff["status"] == "REVIEW"
    assert diff["details"]["same_net_labels"] is None
    assert diff["details"]["candidate"]["exposed_pad_labels"] == ["5"]
    assert any(i["issue"] == "CANDIDATE_ONLY" and i["candidate_pin"] == "5" for i in diff["issues"])
    assert SOURCE.read_bytes() == before
    json.dumps(diff, allow_nan=False)


@pytest.mark.parametrize("mode", ["uuid", "pose"])
def test_local_geometry_ignores_world_pose_and_library_uuid(tmp_path: Path, mode: str) -> None:
    result = _pair(_derive(tmp_path / "candidate.epro2", mode))
    details = result["details"]
    assert result["ok"] and not result["issues"]
    assert result["details"]["same_net_labels"] is True
    key = "footprint" if mode == "uuid" else "placement"
    assert details["reference"][key] != details["candidate"][key]


def test_same_uuid_does_not_hide_layer_offset_or_shape(tmp_path: Path) -> None:
    result = _pair(_derive(tmp_path / "candidate.epro2", "geometry"))
    assert not result["ok"]
    diff = next(i for i in result["issues"] if i["issue"] == "PAD_GEOMETRY")
    assert diff["reference_pin"] == "1"
    assert {"padOffsetX", "layerId", "padAngle", "defaultPad.padType"} <= diff["fields"].keys()
    assert diff["fields"]["defaultPad.width"]["candidate"] == 25


def test_duplicate_pad_and_fixed_tab_are_not_lost(tmp_path: Path) -> None:
    first = _derive(tmp_path / "before.epro2", "extra")
    assert any(i["issue"] == "PAD_COUNT" for i in _pair(first)["issues"])
    second = _derive(tmp_path / "after.epro2", "shift")
    result = audit_compatibility(
        first, dict(reference="R1", candidate="R1", candidate_archive=second.name), tmp_path
    )
    assert result["details"]["candidate"]["multiple_pad_pins"] == ["1"]
    assert len(result["issues"]) == 1
    diff = result["issues"][0]
    assert diff["reference_id"] == diff["candidate_id"] == "extra"
    assert diff["fields"]["centerX"] == {"reference": 0, "candidate": -1}
    fixed = _pair(_derive(tmp_path / "tab.epro2", "fixed"))
    assert not fixed["ok"] and fixed["details"]["candidate"]["pads"][""][0]["id"] == "extra"


def test_symbol_function_and_explicit_number_translation(tmp_path: Path) -> None:
    changed = _pair(_derive(tmp_path / "function.epro2", "function"))
    assert any(i["issue"] == "PIN_FUNCTION" and i["candidate"] == "GATE" for i in changed["issues"])
    swapped = _derive(tmp_path / "mapped.epro2", "mapping")
    assert not _pair(swapped)["ok"]
    result = _pair(swapped, pin_map={"1": "2", "2": "1"})
    assert result["ok"] and any("映射" in u for u in result["unverified"])


def test_only_explicit_rating_values_are_compared(tmp_path: Path) -> None:
    spec = dict(
        reference="R1",
        candidate="R2",
        ratings=[
            dict(name="A", unit="V", minimum=10, value=10, source="合成测试", conditions="示例"),
            dict(name="B", unit="W", minimum=2, value=1, source="合成测试"),
            dict(name="C", unit="nC", maximum=30, value=20),
        ],
    )
    result = audit_compatibility(SOURCE, spec, tmp_path)
    assert not result["ok"] and result["issues"][0]["issue"] == "RATING_LIMIT"
    assert result["rating_summary"] == dict(
        requested=3, compared=2, outside_limits=1, unknown=["C"]
    )
    assert [r["status"] for r in result["details"]["ratings"]] == [
        "WITHIN_INPUT_LIMITS",
        "OUTSIDE_INPUT_LIMITS",
        "UNKNOWN",
    ]


def test_unverified_ratings_do_not_count_as_compared(tmp_path: Path) -> None:
    ratings = [
        dict(name="X", unit="V", value=None, source="示例", minimum=5),
        dict(name="Y", unit="V", value=9, minimum=5),
        dict(name="Z", unit="V", value=9, source="示例"),
    ]
    config = dict(reference="R1", candidate="R2", ratings=ratings)
    report = audit_compatibility(SOURCE, config, tmp_path)
    assert report["rating_summary"] == dict(
        requested=3, compared=0, outside_limits=0, unknown=["X", "Y", "Z"]
    )
    assert all(r["status"] == "UNKNOWN" and r["missing"] for r in report["details"]["ratings"])


@pytest.mark.parametrize(
    "extra",
    [
        dict(candidate="R1"),
        dict(candidate="NO_SUCH"),
        dict(pin_map={"1": "2"}),
        dict(pin_map={"3": "1"}),
        dict(ratings=[dict(name="X", unit="V", maximum=True)]),
        dict(ratings=[dict(name="X", unit="V", maximum=float("nan"))]),
        dict(candidate_archive="missing.epro2"),
        dict(execute=True),
    ],
)
def test_invalid_inputs_are_rejected(tmp_path: Path, extra: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        audit_compatibility(SOURCE, dict({"reference": "R1", "candidate": "R2"}, **extra), tmp_path)
