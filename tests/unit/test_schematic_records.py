"""仅使用本地合成记录。完整图页样例可交由 4.1.128 的 format validate 复核。"""

import json
from hashlib import sha256
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from eda_agent.eda_adapter.pcb import HostPcb, read_host_pcb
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


def with_symbol(extra_attributes: bytes = b"") -> bytes:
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
            extra_attributes,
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


def with_pcb() -> bytes:
    """七个关联文档，含底层封装、负角度和一条有名焊盘网络。"""
    board, pcb, footprint, device = "0" * 16, "10" * 8, "20" * 8, "30" * 8
    part, pad = "40" * 8, "50" * 8

    def meta(kind: str, uid: str) -> bytes:
        return atom("DOCHEAD", "", docType=kind, uuid=uid, client="c" * 16, version="1")

    def pcb_attribute(index: int, key: str, value: str) -> bytes:
        return atom(
            "ATTR",
            part + str(index),
            locked=False,
            zIndex=None,
            layerId=4,
            parentId=part,
            x=None,
            y=None,
            key=key,
            value=value,
            keyVisible=False,
            valueVisible=False,
            fontFamily=None,
            fontSize=None,
            strokeWidth=5,
            bold=False,
            italic=False,
            origin="LEFT_BOTTOM",
            angle=0,
            reverse=False,
            expansion=0,
            mirror=True,
        )

    canvas = atom(
        "CANVAS",
        "CANVAS",
        originX=0,
        originY=0,
        unit="mm",
        gridXSize=10,
        gridYSize=10,
        snapXSize=5,
        snapYSize=5,
        gridType="GRID",
        multiGridType="GRID",
        highlightValue=0,
        layerBrightness="NORMAL",
    )
    sch = with_symbol(
        attribute("13" * 8, "2" * 16, "Footprint", footprint)
        + attribute("12" * 8, "2" * 16, "Device", device)
    )
    return b"".join(
        [
            sch,
            meta("DEVICE", device),
            atom(
                "META",
                "META",
                title="合成器件",
                source="",
                tags=[],
                images=[],
                attributes={"Symbol": "d" * 16, "Footprint": footprint},
            ),
            meta("FOOTPRINT", footprint),
            canvas,
            atom("META", "META", title="合成封装", description="", tags=[], source=""),
            atom(
                "PAD",
                pad,
                groupId=0,
                layerId=1,
                locked=False,
                zIndex=None,
                netName="",
                num="1",
                centerX=0,
                centerY=0,
                padAngle=0,
                hole=None,
                defaultPad={"padType": "ELLIPSE", "width": 30, "height": 30},
                specialPad=[],
                padOffsetX=0,
                padOffsetY=0,
                relativeAngle=0,
                plated=False,
                padType="NORMAL",
                topSolderExpansion=None,
                bottomSolderExpansion=None,
                topPasteExpansion=None,
                bottomPasteExpansion=None,
                connectMode=None,
                spokeSpace=None,
                spokeWidth=None,
                spokeAngle=None,
                padLen=0,
            ),
            meta("PCB", pcb),
            canvas,
            atom("META", "META", title="合成主板", board=board, parent="", source="", zIndex=None),
            atom(
                "COMPONENT",
                part,
                groupId=0,
                layerId=2,
                locked=False,
                zIndex=None,
                x=101.125,
                y=-45.25,
                angle=-90,
                footprintPrimitives=True,
                attrs={"DeviceName": "{}", "Devices": "[]", "Footprints": "[]"},
            ),
            pcb_attribute(1, "Designator", "X1"),
            pcb_attribute(2, "Unique ID", "unit-a"),
            pcb_attribute(3, "Footprint", footprint),
            pcb_attribute(4, "Device", device),
            atom(
                "PAD_NET",
                json.dumps(["PAD_NET", part, "1", pad], separators=(",", ":")),
                padNet="测试||信号",
                padLen=0,
            ),
        ]
    )


def test_full_board_archive() -> None:
    result = pcb_sample(with_pcb())
    assert not result.findings
    (part,) = result.components
    assert part.uid == "unit-a" and part.designator == "X1"
    assert (part.x_mil, part.y_mil, part.angle, part.side, part.locked) == (
        101.125,
        -45.25,
        -90,
        "Bottom",
        False,
    )
    (pad,) = part.pad_nets
    assert (pad.component_id, pad.number, pad.pad_id, pad.net) == (
        "40" * 8,
        "1",
        "50" * 8,
        "测试||信号",
    )


def pcb_sample(
    sample: bytes, primary: str = "10" * 8, board: str = "0" * 16, version: str = "1"
) -> HostPcb:
    snapshot = inspect_schematic(archive(sample), max_bytes=100000)
    return read_host_pcb(snapshot, board=board, primary_pcb=primary, expected_version=version)


def test_pcb_refuses_wrong_role_version_or_board() -> None:
    sample = with_pcb()
    for wrong in ("d" * 16, "20" * 8, "unknown"):
        with pytest.raises(ValueError, match="PROJECT_IDENTITY_MISMATCH"):
            pcb_sample(sample, primary=wrong)
    with pytest.raises(ValueError, match="DOCUMENT_VERSION_CONFLICT"):
        pcb_sample(sample, version="2")
    with pytest.raises(ValueError, match="PROJECT_IDENTITY_MISMATCH"):
        pcb_sample(sample, board="other")
    with pytest.raises(ValueError, match="PROJECT_IDENTITY_MISMATCH"):
        pcb_sample(sample.replace(b'"parent":""', b'"parent":"parent"'))


def test_multiple_boards_never_default_to_first_pcb() -> None:
    extra = (
        head("other-board", "BOARD")
        + head("definition", "PCB")
        + atom("META", "META", board="other-board", parent="")
    )
    sample = extra + with_pcb()
    assert pcb_sample(sample).document.uuid == "10" * 8
    with pytest.raises(ValueError, match="PROJECT_IDENTITY_MISMATCH"):
        pcb_sample(sample, primary="definition")
    with pytest.raises(ValueError, match="PROJECT_IDENTITY_MISMATCH"):
        pcb_sample(sample, primary="definition", board="other-board")


def test_explicit_empty_and_unknown_pad_net() -> None:
    sample = with_pcb()
    old = '"padNet":"测试||信号"'.encode()
    empty = pcb_sample(sample.replace(old, b'"padNet":""'))
    unknown = pcb_sample(sample.replace(old, b'"padNet":null'))
    assert empty.components[0].pad_nets[0].net == ""
    assert not empty.findings
    assert unknown.components[0].pad_nets[0].net is None
    assert [issue.code for issue in unknown.findings] == ["PAD_NET_UNKNOWN"]


def test_repeated_pad_number_keeps_independent_pad_ids() -> None:
    sample = with_pcb()
    pad = next(r for r in sample.splitlines(keepends=True) if r.startswith(b'{"type":"PAD"'))
    mapping = sample.splitlines(keepends=True)[-1]
    duplicated = sample.replace(pad, pad + pad.replace(b"50" * 8, b"60" * 8))
    assert [f.code for f in pcb_sample(duplicated).findings] == ["PAD_MAPPING_MISSING"]
    result = pcb_sample(duplicated + mapping.replace(b"50" * 8, b"60" * 8))
    assert not result.findings
    assert [(p.number, p.pad_id) for p in result.components[0].pad_nets] == [
        ("1", "50" * 8),
        ("1", "60" * 8),
    ]


@pytest.mark.parametrize(
    ("old", "new", "diagnostic"),
    [
        (b'"layerId":2', b'"layerId":true', "PCB_SIDE_UNKNOWN"),
        (b'"locked":false', b'"locked":null', "PCB_LOCK_UNKNOWN"),
        (b'"num":"1"', b'"num":"2"', "PAD_NUMBER_CONFLICT"),
        (b'"docType":"FOOTPRINT"', b'"docType":"CONFIG"', "FOOTPRINT_UNRESOLVED"),
        (b'"docType":"DEVICE"', b'"docType":"CONFIG"', "DEVICE_UNRESOLVED"),
        (b'"key":"Unique ID"', b'"key":"other"', "PCB_UID_MISSING"),
    ],
)
def test_missing_board_evidence(old: bytes, new: bytes, diagnostic: str) -> None:
    result = pcb_sample(with_pcb().replace(old, new))
    assert diagnostic in {f.code for f in result.findings}


@pytest.mark.parametrize(
    "identifier",
    ["bad", "{}", '["PAD_NET","c","1"]', '["PAD_NET","c",1,"p"]', '["NET","c","1","index"]'],
)
def test_reject_invalid_pad_mapping_key(identifier: str) -> None:
    with pytest.raises(ValueError, match="焊盘键"):
        pcb_sample(with_pcb() + atom("PAD_NET", identifier, padNet="N"))


def test_blank_pad_id_does_not_match_by_number_alone() -> None:
    sample = with_pcb()
    rows = sample.splitlines(keepends=True)
    rows[-1] = rows[-1].replace(b"50" * 8, b"")
    result = pcb_sample(b"".join(rows))
    assert {issue.code for issue in result.findings} == {
        "PAD_IDENTITY_INCOMPLETE",
        "PAD_MAPPING_MISSING",
    }
    assert result.components[0].pad_nets[0].pad_id == ""


def test_duplicate_normalized_key_is_not_replaced() -> None:
    # 同一个焊盘的键可有不同的 JSON 空格，必须按解码后的身份判重。
    repeated = atom("PAD_NET", json.dumps(["PAD_NET", "40" * 8, "1", "50" * 8]), padNet="different")
    result = pcb_sample(with_pcb() + repeated)
    assert [issue.code for issue in result.findings] == ["PAD_ID_COLLISION"]
    assert len(result.components[0].pad_nets) == 2


def test_unmatched_primitive_and_unknown_attribute_owner() -> None:
    orphan = atom("PAD_NET", json.dumps(["PAD_NET", "other", "1", "50" * 8]), padNet="N")
    attr = atom("ATTR", "unrelated", parentId="40" * 8, key="Designator", value="X2")
    result = pcb_sample(with_pcb() + orphan + attr)
    assert {issue.code for issue in result.findings} == {
        "PAD_COMPONENT_MISSING",
        "PCB_ATTRIBUTE_PARENT_CONFLICT",
    }
    assert result.components[0].designator == "X1"


def test_pad_conflicting_secondary_key() -> None:
    sample = with_pcb().replace(b'"padLen":0', b'"padLen":0,"padId":"different"')
    with pytest.raises(ValueError, match="焊盘键与载荷冲突"):
        pcb_sample(sample)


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


def board_stream() -> bytes:
    def layer(number: int, name: str) -> bytes:
        return atom(
            "LAYER",
            f'["LAYER",{number}]',
            layerId=number,
            layerType=name,
            layerName=name,
            use=True,
            show=True,
            locked=False,
            activeColor="#ff0000",
            activateTransparency=1,
            inactiveColor="#000000",
            inactiveTransparency=0.5,
        )

    return (
        with_pcb()
        + layer(1, "TOP")
        + layer(2, "BOTTOM")
        + atom("BOARD", "BOARD", path=[[0, -100, "L", 250, -100, 250, 100, 0, 100]])
    )


def test_archive_preflight() -> None:
    from dataclasses import replace

    from eda_agent.safe_executor.archive_moves import check_archive_moves
    from eda_agent.safe_executor.geometry import FootprintBounds
    from eda_agent.safe_executor.move_digest import MoveScope, MoveStep, move_digest
    from eda_agent.safe_executor.move_preflight import LiveState, Move, Placement

    before = Placement(101.125, -45.25, "Bottom", -90)
    move = Move("unit-a", before, replace(before, x_mil=150))
    step = MoveStep("op", "once", "40" * 8, "20" * 8, move)
    pcb = "10" * 8
    baseline = inspect_schematic(archive(board_stream()), max_bytes=100_000)
    scope = MoveScope(
        "internal",
        "plan",
        "source",
        "0" * 16,
        pcb,
        tuple((doc.uuid, doc.version or "") for doc in baseline.documents),
        baseline.design_digest,
        "partition",
        frozenset(),
        (step,),
    )
    bounds = FootprintBounds(before, 86.125, -60.25, 116.125, -30.25, "合成读回", True)
    state = LiveState(before, False, False)
    raw = board_stream()

    def check(
        data: bytes = raw,
        plan: MoveScope = scope,
        live: LiveState = state,
        digest: str | None = None,
        kind: str = "HOST_PCB",
    ) -> str:
        payload = archive(data)
        return check_archive_moves(
            payload,
            max_bytes=100_000,
            expected_sha256=digest or sha256(payload).hexdigest(),
            scope=plan,
            project="source",
            board="0" * 16,
            primary=pcb,
            kind=kind,
            version="1",
            current={"unit-a": live},
            planned=(move,),
            bounds={"unit-a": bounds},
            clearance_mil=2,
        )

    assert check() == move_digest(scope)
    with pytest.raises(ValueError, match="设计内容"):
        check(raw.replace(b'"num":"1"', b'"num":"1","custom":"other"'))
    with pytest.raises(ValueError, match="设计内容"):
        check(plan=replace(scope, graph_digest="another"))
    with pytest.raises(ValueError, match="DOCUMENT_VERSION_CONFLICT"):
        check(plan=replace(scope, document_versions=((pcb, "1"),)))
    for kind in ("LINE", "ARC", "VIA"):
        with pytest.raises(ValueError, match="走线或过孔"):
            check(raw + atom(kind, "extra", layerId=1, netName=""))
    with pytest.raises(ValueError, match="布线证据"):
        check(raw + atom("LINE", "extra"))
    with pytest.raises(ValueError, match="板框"):
        check(raw[: raw.rfind(b'{"type":"BOARD"')])
    with pytest.raises(ValueError, match="身份"):
        check(plan=replace(scope, steps=(replace(step, primitive_id="other"),)))
    with pytest.raises(ValueError, match="DOCUMENT_VERSION_CONFLICT"):
        check(plan=replace(scope, document_versions=((pcb, "1"), ("d" * 16, "1"))))
    with pytest.raises(ValueError, match="PROJECT_IDENTITY_MISMATCH"):
        check(kind="CBB_PCB")
    with pytest.raises(ValueError, match="归档基线"):
        check(digest="0" * 64)
    for drift in (
        replace(state, locked=True),
        replace(state, routed=None),
        replace(state, placement=move.after),
    ):
        with pytest.raises(ValueError, match="读回"):
            check(live=drift)
