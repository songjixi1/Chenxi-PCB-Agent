"""合成记录只验证已声明范围的裁切，原生校验在本机单独运行。"""

from dataclasses import replace
from hashlib import sha256

import pytest

from eda_agent.eda_adapter.extract import DerivedRecords, Selection, WireCut, derive_records
from eda_agent.eda_adapter.pcb import read_host_pcb
from eda_agent.eda_adapter.pin_geometry import GeometryReadback, GeometryScope
from eda_agent.eda_adapter.schematic import inspect_schematic
from eda_agent.safe_executor import extraction

from .test_schematic_records import archive, atom, board_stream


def pair_stream() -> bytes:
    source = board_stream().splitlines(keepends=True)

    def doubled(line: bytes) -> bytes:
        for old, new in (
            (b"4040404040404040", b"4141414141414141"),
            (b"2222222222222222", b"2323232323232323"),
            (b"1111111111111111", b"1414141414141414"),
            (b"3333333333333333", b"3434343434343434"),
            (b"4444444444444444", b"4545454545454545"),
            (b"5555555555555555", b"5656565656565656"),
            (b"6666666666666666", b"6767676767676767"),
            (b"7777777777777777", b"7878787878787878"),
            (b"1313131313131313", b"1515151515151515"),
            (b"1212121212121212", b"1616161616161616"),
            (b"unit-a", b"unit-b"),
            (b'"X1"', b'"X2"'),
            ("测试||信号".encode(), b"OTHER"),
            (b'"x":101.125', b'"x":200'),
            (b'"x":5,', b'"x":10,'),
            (b'"endX":5,', b'"endX":10,'),
            (b'"startX":-1.25', b'"startX":8'),
        ):
            line = line.replace(old, new)
        return line

    out = []
    for line in source:
        out.append(line)
        if any(
            line.startswith(b'{"type":"' + kind + b'"')
            for kind in (b"WIRE", b"LINE", b"ATTR", b"COMPONENT", b"PAD_NET")
        ) and (b'"parentId":"eeeeeeeeeeeeeeee"' not in line):
            out.append(doubled(line))
    out.append(
        atom(
            "LINE",
            "6" * 16,
            groupId=0,
            layerId=1,
            locked=False,
            zIndex=None,
            netName="OTHER",
            startX=10,
            startY=20,
            endX=80,
            endY=80,
            width=6,
        )
    )
    return b"".join(out)


PAGE = "a" * 16
LIMIT = 100000
WIRE = WireCut(
    PAGE,
    "1" * 16,
    frozenset({"3" * 16}),
    frozenset({("unit-a", "1")}),
    "测试||信号",
    '模块"甲||信号',
)
SCOPE = GeometryScope("synthetic", "b" * 16, PAGE, "1", "2" * 16, "d" * 16, "2")
POINT = GeometryReadback(
    SCOPE, "mil", "up", dict(ok=True, value=[dict(pinId="e" * 16, pinNumber="1", x=50, y=-20)])
)


def selection(data: bytes, wire: WireCut = WIRE) -> Selection:
    snapshot = inspect_schematic(data, max_bytes=LIMIT)
    return Selection(
        "synthetic",
        "0" * 16,
        "10" * 8,
        "1",
        snapshot.archive_sha256,
        snapshot.design_digest,
        frozenset({"unit-a"}),
        (wire,),
    )


def crop(raw: bytes, wire: WireCut = WIRE, point: GeometryReadback = POINT) -> DerivedRecords:
    data = archive(raw)
    return derive_records(
        data, max_bytes=LIMIT, selection=selection(data, wire), geometry={"unit-a": point}
    )


@pytest.mark.parametrize("missing", [False, True])
def test_graph_and_pad_names_in_selected_subcircuit(missing: bool) -> None:
    raw = pair_stream()
    if missing:
        raw = b"".join(
            row
            for row in raw.splitlines(keepends=True)
            if not (b'"key":"NET"' in row and b'"parentId":"1111111111111111"' in row)
        )
    before = sha256(raw).digest()
    result = crop(raw)
    assert crop(raw) == result and sha256(raw).digest() == before
    assert result.dropped_records > 10 and result.explicit_nets == 1
    assert result.sha256 == sha256(result.content).hexdigest()
    assert b"unit-b" not in result.content and b"OTHER" not in result.content
    snapshot = inspect_schematic(archive(result.content), max_bytes=LIMIT)
    assert len(snapshot.documents) == 7
    (sheet,) = snapshot.sheets
    assert not sheet.findings and len(sheet.instances) == len(sheet.groups) == 1
    (group,) = sheet.groups
    assert group.net == WIRE.output_net and len(group.attributes) == 1
    host = read_host_pcb(snapshot, board="0" * 16, primary_pcb="10" * 8, expected_version="1")
    assert not host.findings and not {a.kind for a in host.document.records} & {
        "BOARD",
        "VIA",
        "LINE",
    }
    (part,) = host.components
    assert part.uid == "unit-a" and part.pad_nets[0].net == group.net
    assert (part.x_mil, part.y_mil, part.angle, part.side) == (101.125, -45.25, -90, "Bottom")


def test_renaming_only_changes_the_requested_top_level_string() -> None:
    src = board_stream().replace(
        b'"padNet":', b'"nested":{"padNet":"other"},"n":2.345678912345678912345,"padNet":'
    )
    result = crop(src)
    assert b'"nested":{"padNet":"other"},"n":2.345678912345678912345,' in result.content
    assert "测试||信号".encode() not in result.content


@pytest.mark.parametrize(
    "wire",
    [
        replace(WIRE, page="other"),
        replace(WIRE, wire="missing"),
        replace(WIRE, segments=frozenset({"bad"})),
        replace(WIRE, segments=frozenset()),
        replace(WIRE, pins=frozenset({("unit-b", "1")})),
        replace(WIRE, pins=frozenset()),
        replace(WIRE, output_net="\n"),
        replace(WIRE, source_net="wrong"),
    ],
)
def test_invalid_cut_or_contact(wire: WireCut) -> None:
    with pytest.raises(ValueError):
        crop(pair_stream(), wire)


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "duplicate",
        "project",
        "board",
        "host",
        "version",
        "digest",
        "sha",
        "extra",
        "empty",
    ],
)
def test_scope_is_bound(change: str) -> None:
    data = archive(pair_stream())
    spec = selection(data)
    bad = {
        "missing": replace(spec, wires=()),
        "duplicate": replace(spec, wires=(WIRE, WIRE)),
        "project": replace(spec, project="copy"),
        "board": replace(spec, board="foreign"),
        "host": replace(spec, host="definition"),
        "version": replace(spec, host_version="0"),
        "digest": replace(spec, design_digest="old"),
        "sha": replace(spec, archive_sha256="old"),
        "extra": replace(spec, members=spec.members | {"unit-b"}),
        "empty": replace(spec, members=frozenset()),
    }[change]
    with pytest.raises(ValueError):
        derive_records(data, max_bytes=LIMIT, selection=bad, geometry={"unit-a": POINT})


def test_refuse_missing_or_contradictory_geometry() -> None:
    with pytest.raises(ValueError):
        crop(board_stream(), point=replace(POINT, scope=replace(SCOPE, page_version="stale")))
    stale = replace(
        POINT, response=dict(ok=True, value=[dict(pinId="e" * 16, pinNumber="1", x=55, y=-20)])
    )
    with pytest.raises(ValueError):
        crop(board_stream(), point=stale)
    with pytest.raises(ValueError, match="中部"):
        crop(board_stream().replace(b'"endX":5,', b'"endX":6,'))
    with pytest.raises(ValueError, match="焊盘"):
        crop(board_stream().replace(b'"padNet":"', b'"padNet":"different-'))


def test_unknown_reference_and_asset_dependencies() -> None:
    with pytest.raises(ValueError, match="图像"):
        crop(board_stream().replace(b'"images":[]', b'"images":["missing"]'))
    with pytest.raises(ValueError, match="分组"):
        crop(board_stream().replace(b'"groupId":0,"layerId":2', b'"groupId":"foreign","layerId":2'))


def test_native_failure_must_stop_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    data = archive(pair_stream())

    def reject(payload: bytes) -> None:
        assert b"unit-b" not in payload
        raise ValueError("格式校验拒绝")

    monkeypatch.setattr(extraction, "check_format", reject)
    with pytest.raises(ValueError, match="格式校验拒绝"):
        extraction.check_extraction(
            data, max_bytes=LIMIT, selection=selection(data), geometry={"unit-a": POINT}
        )


def pair_selection(data: bytes) -> tuple[Selection, dict[str, GeometryReadback]]:
    second = WireCut(
        PAGE, "14" * 8, frozenset({"34" * 8}), frozenset({("unit-b", "1")}), "OTHER", "端口乙"
    )
    spec = replace(selection(data), members=frozenset({"unit-a", "unit-b"}), wires=(WIRE, second))
    point = replace(
        POINT,
        scope=replace(SCOPE, primitive="23" * 8),
        response=dict(ok=True, value=[dict(pinId="e" * 16, pinNumber="1", x=100, y=-20)]),
    )
    return spec, {"unit-a": POINT, "unit-b": point}


def test_two_members_keep_relative_layout_and_independent_nets() -> None:
    data = archive(pair_stream())
    spec, reads = pair_selection(data)
    result = derive_records(data, max_bytes=LIMIT, selection=spec, geometry=reads)
    snapshot = inspect_schematic(archive(result.content), max_bytes=LIMIT)
    board = read_host_pcb(
        snapshot, board=spec.board, primary_pcb=spec.host, expected_version=spec.host_version
    )
    first, second = board.components
    assert (second.x_mil - first.x_mil, second.y_mil - first.y_mil) == (98.875, 0)
    assert [p.pad_nets[0].net for p in board.components] == [w.output_net for w in spec.wires]
    assert [g.net for g in snapshot.sheets[0].groups] == [w.output_net for w in spec.wires]
    assert result.explicit_nets == 2
    merged = replace(spec.wires[1], output_net=WIRE.output_net)
    with pytest.raises(ValueError, match="合并"):
        derive_records(
            data, max_bytes=LIMIT, selection=replace(spec, wires=(WIRE, merged)), geometry=reads
        )


def test_disconnected_subset_of_a_single_group_is_rejected() -> None:
    raw = pair_stream()
    pos = raw.index(b'{"type":"DOCHEAD"', raw.index(b'"docType":"SCH_PAGE"'))
    extra = atom("LINE", "7a" * 8, lineGroup=WIRE.wire, startX=80, startY=2, endX=90, endY=2)
    with pytest.raises(ValueError, match="分裂"):
        crop(raw[:pos] + extra + raw[pos:], replace(WIRE, segments=WIRE.segments | {"7a" * 8}))
