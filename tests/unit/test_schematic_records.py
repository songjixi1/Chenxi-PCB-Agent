"""仅使用本地合成记录。完整图页样例可交由 4.1.128 的 format validate 复核。"""

import json
from hashlib import sha256
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from eda_agent.eda_adapter.records import read_documents
from eda_agent.eda_adapter.schematic import inspect_schematic, read_page
from eda_agent.eda_adapter.symbols import bind_pins


def atom(kind: str, uid: str, **body: object) -> bytes:
    header: dict[str, object] = {"type": kind, "ticket": 1}
    if kind != "DOCHEAD":
        header["id"] = uid
    return (
        json.dumps(header, ensure_ascii=False, separators=(",", ":"))
        + "||"
        + json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        + "|\n"
    ).encode()


def attribute(uid: str, owner: str, key: str, value: str) -> bytes:
    return atom(
        "ATTR",
        uid,
        parentId=owner,
        key=key,
        value=value,
        zIndex=None,
        keyVisible=False,
        valueVisible=True,
        x=None,
        y=None,
        rotation=0,
        color=None,
        fillColor=None,
        fontFamily=None,
        fontSize=None,
        underline=None,
        italic=None,
        fontWeight=None,
        align="LEFT_BOTTOM",
    )


def example() -> bytes:
    wire = "1" * 16
    component = "2" * 16
    return b"".join(
        [
            atom("DOCHEAD", "", uuid="a" * 16, docType="SCH_PAGE", client="c" * 16, version="1"),
            atom("CANVAS", "CANVAS", originX=0, originY=0),
            atom("META", "META", schematic="b" * 16, title="合成图页", source="", zIndex=None),
            atom("WIRE", wire, zIndex=None),
            atom(
                "LINE",
                "3" * 16,
                lineGroup=wire,
                startX=-1.25,
                startY=2,
                endX=5,
                endY=2,
                strokeColor=None,
                strokeStyle=None,
                fillColor=None,
                strokeWidth=None,
                fillStyle=None,
            ),
            attribute("4" * 16, wire, "NET", "测试||信号"),
            atom(
                "COMPONENT",
                component,
                zIndex=None,
                partId="-1",
                x=5,
                y=2,
                rotation=0,
                isMirror=False,
                attrs={
                    k: ("[]" if k.endswith("s") else "{}")
                    for k in (
                        "Devices",
                        "Symbols",
                        "Footprints",
                        "DeviceName",
                        "SymbolName",
                        "FootprintName",
                    )
                },
            ),
            attribute("5" * 16, component, "Unique ID", "unit-a"),
            attribute("6" * 16, component, "Designator", "X1"),
        ]
    )


def with_symbol() -> bytes:
    symbol = "d" * 16
    pin = "e" * 16
    return b"".join(
        [
            atom("DOCHEAD", "", docType="BOARD", uuid="0" * 16, client="c" * 16, version="1"),
            atom("META", "META", title="合成板卡", zIndex=-1),
            atom("DOCHEAD", "", docType="SCH", uuid="b" * 16, client="c" * 16, version="1"),
            atom("META", "META", board="0" * 16, title="合成原理图", source="", zIndex=None),
            example(),
            attribute("7" * 16, "2" * 16, "Symbol", symbol),
            atom("DOCHEAD", "", docType="SYMBOL", uuid=symbol, client="c" * 16, version="2"),
            atom("CANVAS", "CANVAS", originX=0, originY=0),
            atom("META", "META", title="合成符号", description="", tags=[], source="", docType=2),
            atom("PART", "-1", title="单元甲"),
            atom(
                "PIN",
                pin,
                partId="-1",
                locked=False,
                zIndex=None,
                display=True,
                x=0,
                y=0,
                length=10,
                rotation=180,
                color=None,
                pinShape="NONE",
            ),
            attribute("8" * 16, pin, "Pin Number", "1"),
            attribute("9" * 16, pin, "Pin Name", "SENSE"),
            attribute("f" * 16, pin, "Pin Type", "IN"),
        ]
    )


def archive(payload: bytes) -> bytes:
    stream = BytesIO()
    with ZipFile(stream, "w", ZIP_DEFLATED) as container:
        container.writestr("工程/样例.epru", payload)
    return stream.getvalue()


def head(uid: str = "sheet", kind: str = "SCH_PAGE") -> bytes:
    return atom("DOCHEAD", "", docType=kind, client="c", uuid=uid, version="v")


def test_validated_page_and_scoped_ids() -> None:
    second = example().replace(b'"aaaaaaaaaaaaaaaa"', b'"second"').replace(b"unit-a", b"unit-b")
    data = archive(example() + second + head("pcb", "PCB") + atom("LINE", "3" * 16))
    result = inspect_schematic(data, max_bytes=100_000)
    assert result.archive_sha256 == sha256(data).hexdigest()
    assert len(result.documents) == 3
    assert len(result.sheets) == 2
    left, right = result.sheets
    assert not left.findings and not right.findings
    assert left.instances[0].uid == "unit-a"
    assert right.instances[0].uid == "unit-b"
    assert right.instances[0].part == "-1"
    assert left.instances[0].symbol is None
    assert left.groups[0].net == right.groups[0].net == "测试||信号"
    segment = left.groups[0].segments[0]
    assert (segment.start_mil, segment.end_mil) == ((-12.5, -20), (50, -20))
    assert segment.source.line == 5 and right.groups[0].segments[0].source.line == 14
    with pytest.raises(ValueError):
        read_page(result.documents[-1])


def test_page_owner_requires_two_typed_links() -> None:
    sample = with_symbol()
    (owner,) = inspect_schematic(archive(sample), max_bytes=20000).owners
    assert (owner.page, owner.schematic, owner.board) == ("a" * 16, "b" * 16, "0" * 16)
    assert not owner.findings
    for broken, code in [
        (sample.replace(b'"BOARD"', b'"PCB"'), "BOARD_UNRESOLVED"),
        (sample.replace(b'"SCH"', b'"CONFIG"'), "SCHEMATIC_UNRESOLVED"),
        (example(), "SCHEMATIC_UNRESOLVED"),
    ]:
        (missing,) = inspect_schematic(archive(broken), max_bytes=20000).owners
        assert missing.board is None and missing.findings[0].code == code


def test_pin_binding_by_symbol_and_part() -> None:
    data = with_symbol() + atom("PART", "-2", title="单元乙") + atom("PIN", "other", partId="-2")
    (binding,) = bind_pins(inspect_schematic(archive(data), max_bytes=20000))
    assert binding.page == "a" * 16 and binding.instance.uid == "unit-a"
    assert not binding.findings
    (pin,) = binding.pins
    assert (pin.number, pin.name, pin.pin_type) == ("1", "SENSE", "IN")
    assert pin.source.local_id == "e" * 16 and len(pin.attributes) == 3


def test_no_implicit_singleton_binding() -> None:
    for sample, code in [
        (example(), "SYMBOL_UNRESOLVED"),
        (with_symbol().replace(b'"partId":"-1"', b'"partId":"no-such-part"', 1), "PART_UNRESOLVED"),
        (with_symbol().replace(b'"SYMBOL"', b'"FOOTPRINT"'), "SYMBOL_UNRESOLVED"),
    ]:
        (binding,) = bind_pins(inspect_schematic(archive(sample), max_bytes=20000))
        assert not binding.pins and binding.findings[0].code == code


def test_unscoped_and_duplicate_pins_preserve_evidence() -> None:
    data = with_symbol() + atom("PIN", "orphan") + atom("PIN", "second", partId="-1")
    data += atom("ATTR", "attr", parentId="second", key="Pin Number", value="1")
    (binding,) = bind_pins(inspect_schematic(archive(data), max_bytes=20000))
    assert [p.number for p in binding.pins] == ["1", "1"]
    assert [f.code for f in binding.findings] == ["PIN_PART_UNKNOWN", "PIN_NUMBER_AMBIGUOUS"]


def test_reference_order_and_same_named_nets() -> None:
    data = head()
    for k in ("w1", "w2", "bus"):
        data += atom("ATTR", "attr" + k, parentId=k, key="NET", value="N")
        data += atom(
            "LINE", "line" + k, lineGroup=k, startX=0, startY=1, endX=1, endY=1, yAxisDirection="up"
        )
        data += atom("BUS" if k == "bus" else "WIRE", k)
    page = read_page(read_documents(data)[0])
    assert [g.source.kind for g in page.groups] == ["WIRE", "WIRE", "BUS"]
    assert [g.net for g in page.groups] == ["N", "N", "N"]
    assert all(g.segments[0].start_mil == (0, 10) for g in page.groups)
    assert not page.findings


def test_native_dangling_line_and_cross_page_isolation() -> None:
    data = example().replace(b'"lineGroup":"1111111111111111"', b'"lineGroup":"9999999999999999"')
    data += head("other") + atom("WIRE", "9" * 16)
    first, second = inspect_schematic(archive(data), max_bytes=20000).sheets
    assert [(f.code, f.lines) for f in first.findings] == [
        ("LINE_GROUP_DANGLING", (5,)),
        ("LINE_GROUP_EMPTY", (4,)),
    ]
    assert first.document.records[3].data["lineGroup"] == "9" * 16
    assert not second.groups[0].segments


def test_no_overwrite_or_guess() -> None:
    data = head() + atom("COMPONENT", "a") + atom("COMPONENT", "b")
    data += atom("ATTR", "u1", parentId="a", key="Unique ID", value="U")
    data += atom("ATTR", "u2", parentId="b", key="Unique ID", value="U")
    data += atom("ATTR", "orphan", parentId="x", key="NET", value="P")
    data += atom("WIRE", "wire") + atom("ATTR", "one", parentId="wire", key="NET", value="N")
    data += atom("ATTR", "two", parentId="wire", key="NET", value="M")
    page = read_page(read_documents(data)[0])
    assert len(page.instances) == 2 and len(page.groups[0].attributes) == 2
    assert page.groups[0].net is None
    assert {f.code: f.lines for f in page.findings} == {
        "COMPONENT_UID_AMBIGUOUS": (2, 3),
        "ATTRIBUTE_PARENT_MISSING": (6,),
        "ATTRIBUTE_AMBIGUOUS": (8, 9),
        "LINE_GROUP_EMPTY": (7,),
    }


def test_empty_net_distinct_from_unknown() -> None:
    data = (
        head()
        + atom("WIRE", "a")
        + atom("WIRE", "b")
        + atom("ATTR", "k", parentId="a", key="NET", value="")
    )
    page = read_page(read_documents(data)[0])
    assert [g.net for g in page.groups] == ["", None]


def test_keyed_id_payload_delimiters_and_bom() -> None:
    key = json.dumps(["PAD_NET", "c", "1", "a||b"])
    data = b"\xef\xbb\xbf" + head("b", "PCB") + atom("PAD_NET", key, padNet="N|\n||\u2028")
    record = read_documents(data)[0].records[0]
    assert record.local_id == key
    assert record.data["padNet"] == "N|\n||\u2028"


def test_version_cannot_be_invented() -> None:
    data = atom("DOCHEAD", "", docType="SCH_PAGE", uuid="s", client="c", updateTime=1)
    page = read_page(read_documents(data)[0])
    assert page.document.version is None
    assert page.findings[0].code == "DOCUMENT_VERSION_MISSING"


@pytest.mark.parametrize(
    "bad",
    [
        b"",
        b"{}\n",
        head()[:-1],
        head() + head(),
        atom("WIRE", "w"),
        head() + atom("LINE", "l") * 2,
        head() + b'{"type":"WIRE","id":"w"}||null|\n',
        head() + b'{"type":"WIRE","id":"w"}||{"x":1,"x":2}|\n',
        head() + b'{"type":"WIRE","id":"w"}||{"x":NaN}|\n',
        head() + b'{"type":"WIRE","id":"w"}||{}{}|\n',
        head() + b'{"type":"WIRE","id":"w"}|{}|\n',
        head() + b'{"type":"WIRE","id":"w"}||{"x":"\xff"}|\n',
        head() + b'{"type":"WIRE","id":"w","id":"other"}||{}|\n',
        head() + b'{"type":"DOCHEAD","id":"unexpected"}||{}|\n',
        head() + atom("WIRE", " "),
        head() + atom("LINE", "line"),
        head() + atom("WIRE", "w") + atom("LINE", "l", lineGroup="w", startX=True),
        head() + atom("WIRE", "w") + atom("LINE", "l", lineGroup="w", yAxisDirection="unknown"),
        head("pcb", "PCB"),
    ],
)
def test_refuse_incomplete_or_conflicting_input(bad: bytes) -> None:
    with pytest.raises(ValueError):
        inspect_schematic(archive(bad), max_bytes=100_000)
