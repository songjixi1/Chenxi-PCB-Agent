"""不接触 EDA。图板、归档和画布一致时才识别纯机械安装孔的空脚占位。"""

import json
from base64 import b64encode
from typing import Any

import pytest

from eda_agent.eda_adapter import batch_move as batch
from eda_agent.eda_adapter.offline import read_live_board
from eda_agent.eda_adapter.records import Atom, Document
from eda_agent.eda_adapter.schematic import SchematicSnapshot
from eda_agent.safe_executor.native_equivalence import verify_native


def _snapshot(monkeypatch: pytest.MonkeyPatch, issue: str) -> batch.LiveBoardSnapshot:
    props = {
        "Unique ID": "hole",
        "Designator": "TP1",
        "Device": "device",
        "Footprint": "fp",
        "Add into BOM": "no",
    }
    pin = dict(name="", number="", net="", pinClass="", pinDifferentialPairClass="")
    pad = dict(
        layerId=12,
        num="",
        netName="",
        plated=False,
        hole=dict(holeType="ROUND", diameter=30),
        defaultPad=dict(padType="ELLIPSE", width=30, height=30),
    )
    pad_net = {"padNet": ""}
    symbol: dict[str, Any] = dict(props=props.copy(), pinInfoMap={})
    pcb: dict[str, Any] = dict(props=props, pinInfoMap={"": pin})
    if issue == "net":
        pin["net"] = "3V3"
    if issue == "missing":
        del pin["net"]
    if issue == "mixed":
        pcb["pinInfoMap"]["1"] = dict(net="")
    if issue == "plated":
        pad["plated"] = True
    if issue == "copper":
        pad["defaultPad"] = dict(padType="ELLIPSE", width=40, height=40)
    if issue == "numbered":
        pad["num"] = "1"
    if issue == "archive_net":
        pad_net["padNet"] = "GND"
    if issue == "symbol_pin":
        symbol["pinInfoMap"] = {"1": dict(net="")}
    if issue == "identity":
        symbol["props"]["Device"] = "other"
    if issue == "bom":
        props["Add into BOM"] = symbol["props"]["Add into BOM"] = "yes"
    head = Atom(1, "DOCHEAD", "doc", {}, {})
    fp = Document(head, "fp", "FOOTPRINT", "v1", (Atom(2, "PAD", "mount", {}, pad),))
    board = Document(
        head,
        "pcb",
        "PCB",
        "v1",
        (
            Atom(3, "COMPONENT", "c", {}, dict(attrs=props)),
            Atom(4, "PAD_NET", '["PAD_NET","c","","mount"]', {}, pad_net),
        ),
    )

    def inspect(payload: bytes, *, max_bytes: int) -> SchematicSnapshot:
        assert payload == b"snapshot" and max_bytes == 1024
        return SchematicSnapshot("fixture", (fp, board), (), ())

    monkeypatch.setattr(batch, "inspect_export", inspect)
    resistor = dict(props=dict(Designator="R1"), pinInfoMap={"1": dict(net="3V3")})
    raw = json.dumps(dict(components=dict(hole=pcb, r=resistor)))
    with pytest.raises(ValueError, match="网表映射"):
        read_live_board(raw, [dict(unique_id="hole"), dict(unique_id="r")])
    ref = batch.BatchCopyRef("p", "test", "b", "pcb", "a", "source")
    snap: dict[str, object] = dict(
        live=[
            ["hole", "z" if issue == "pose" else "c", "TP1", 0, 0, 1, 0, False],
            ["r", "resistor", "R1", 0, 0, 1, 0, False],
        ],
        silkLive=[],
        encoded=b64encode(b"snapshot").decode(),
        pcbNetRaw=raw,
        sch=json.dumps(dict(components=dict(hole=symbol, r=resistor))),
    )
    return batch._decode_snapshot(ref, snap, issue != "no_archive", 1024)


def test_only_confirmed_mechanical_hole_has_no_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _snapshot(monkeypatch, "")
    assert result.pcb_netlist["components"]["hole"]["pinInfoMap"] == {}
    check = verify_native(
        dict(schematic_netlist=result.schematic_netlist, pcb_netlist=result.pcb_netlist)
    )
    assert check["passed"] and check["schematic_pins"] == check["pcb_pins"] == 1


@pytest.mark.parametrize(
    "issue",
    [
        "no_archive",
        "net",
        "missing",
        "mixed",
        "plated",
        "copper",
        "numbered",
        "archive_net",
        "symbol_pin",
        "identity",
        "bom",
        "pose",
    ],
)
def test_unproven_blank_pin_still_blocks(monkeypatch: pytest.MonkeyPatch, issue: str) -> None:
    with pytest.raises(ValueError, match="网表映射"):
        _snapshot(monkeypatch, issue)
