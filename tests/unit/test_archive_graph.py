"""按执行器入口从合成导出收集图证据，覆盖缺证、跨页重号和不同来源冲突。"""

from dataclasses import replace
from hashlib import sha256

import pytest

from eda_agent.circuit_graph.contacts import ContactState
from eda_agent.circuit_graph.evidence import Terminal
from eda_agent.circuit_graph.identity import Issue
from eda_agent.safe_executor.archive_graph import GraphInspection, LivePins, inspect_graph

from .test_extraction import LIMIT, PAGE, POINT, pair_selection, pair_stream
from .test_schematic_records import archive, atom, attribute, board_stream

PIN = Terminal(PAGE, "unit-a", "e" * 16)
LIVE = LivePins("synthetic", ((PAGE, "1"),), (POINT,))
RAW = board_stream()
HOST = "10" * 8


def inspect(raw: bytes = RAW, supplement: LivePins | None = LIVE) -> GraphInspection:
    return inspect_graph(
        archive(raw),
        max_bytes=LIMIT,
        project="synthetic",
        board="0" * 16,
        primary=HOST,
        version="1",
        supplement=supplement,
    )


def test_archive_candidates_are_independent_of_confirmed_connections() -> None:
    data = archive(RAW)
    base = inspect_graph(
        data, max_bytes=LIMIT, project="synthetic", board="0" * 16, primary=HOST, version="1"
    )
    assert base.archive_sha256 == sha256(data).hexdigest()
    assert len(base.versions) == 7 and not base.live_versions
    assert not base.findings and base.tracks == base.vias == 0
    assert base.outline_mil and len(base.outline_mil) == 4
    assert base.host.components[0].x_mil == 101.125
    assert base.candidate_contacts[0][1].branches[0].pins == {PIN}
    assert base.symbols[0].pins[0].state == "DERIVED"
    assert base.graph.pins[0].contact.state == ContactState.NOT_LOCATED
    assert base.graph.coverage.missing_networks == (PIN,)
    assert base.graph.coverage.electrical_counts == (("缺证", 1),)
    full = inspect()
    assert base.design_digest == full.design_digest
    assert full.live_versions == LIVE.versions
    assert full.graph.pages[0][1].branches[0].pins == {PIN}
    assert full.graph.coverage.electrical_counts == (("同网", 1),)
    assert full.graph.pins[0].resolved_net == "测试||信号"


def test_preserve_disagreement_between_wire_live_pin_and_pad() -> None:
    wrong_pad = inspect(RAW.replace(b'"padNet":"', b'"padNet":"other-'))
    assert wrong_pad.graph.coverage.electrical_counts == (("冲突", 1),)
    assert wrong_pad.graph.board.connections.checks[0].schematic_net == "测试||信号"
    assert wrong_pad.graph.board.connections.checks[0].pcb_net == "other-测试||信号"
    wrong_live = inspect(supplement=replace(LIVE, nets=((PIN, "external"),)))
    assert wrong_live.graph.coverage.conflicts == (PIN,)
    assert wrong_live.graph.pins[0].resolved_net is None
    wrong_point = replace(
        POINT, response=dict(ok=True, value=[dict(pinId=PIN.local_id, pinNumber="1", x=51, y=-20)])
    )
    clash = inspect(supplement=replace(LIVE, geometry=(wrong_point,)))
    assert clash.graph.coverage.conflicts == (PIN,)
    assert clash.graph.pins[0].contact.state == ContactState.NOT_LOCATED
    assert clash.symbols[0].pins[0].state == "CONFLICT"


def test_explicit_empty_net_and_data_missing_are_distinct() -> None:
    live = replace(LIVE, geometry=(), nets=((PIN, ""),))
    raw = RAW.replace("测试||信号".encode(), b"")
    assert inspect(raw, live).graph.coverage.electrical_counts == (("均空", 1),)
    assert inspect(raw, None).graph.coverage.electrical_counts == (("缺证", 1),)


def test_shared_template_two_components_and_local_routing() -> None:
    raw = pair_stream()
    _, readings = pair_selection(archive(raw))
    evidence = inspect(raw, replace(LIVE, geometry=tuple(reversed(readings.values()))))
    assert evidence.tracks == 1 and evidence.vias == 0
    assert evidence.graph.coverage.electrical_counts == (("同网", 2),)
    assert {branch.pins for branch in evidence.graph.pages[0][1].branches} == {
        frozenset({PIN}),
        frozenset({replace(PIN, uid="unit-b")}),
    }


def repeated_page() -> bytes:
    start = RAW.index(b'{"type":"DOCHEAD"', RAW.index(b'"docType":"SCH"'))
    end = RAW.index(b'{"type":"DOCHEAD"', start + 1)
    page = (
        RAW[start:end]
        .replace(PAGE.encode(), b"9" * 16)
        .replace(b"unit-a", b"unit-b")
        .replace(b'"X1"', b'"X2"')
    )
    pair = pair_stream()
    boundary = b'{"type":"DOCHEAD","ticket":1}||{"docType":"PCB"'
    return (
        RAW[:start]
        + page
        + RAW[start : RAW.index(boundary)]
        + pair[pair.index(boundary) :].replace(b"OTHER", "测试||信号".encode())
    )


def test_reused_primitive_pin_label_and_wire_ids_do_not_join_pages() -> None:
    second = "9" * 16
    live = replace(
        LIVE,
        versions=(*LIVE.versions, (second, "1")),
        geometry=(POINT, replace(POINT, scope=replace(POINT.scope, page=second))),
    )
    result = inspect(repeated_page(), live)
    assert len(result.versions) == 8
    assert result.graph.coverage.electrical_counts == (("同网", 2),)
    assert {page: trace.branches[0].pins for page, trace in result.graph.pages} == {
        PAGE: {PIN},
        second: {replace(PIN, doc=second, uid="unit-b")},
    }


def test_library_reference_conflict_cannot_count_as_matched() -> None:
    raw = RAW.replace(b'"Symbol":"dddd', b'"Symbol":"xxxx')
    data = inspect(raw, None)
    assert any(f.code == "DEVICE_REFERENCE_UNVERIFIED" for f in data.findings)
    assert data.graph.board.identities[0].issues == (Issue.LIBRARY_UNVERIFIED,)
    assert data.graph.coverage.entities_matched == 0
    assert data.graph.coverage.pins_excluded == data.graph.coverage.pads_excluded == 1
    with pytest.raises(ValueError, match="未消歧"):
        inspect(raw)


def test_flag_keeps_semantics_without_becoming_component() -> None:
    index = RAW.index(b'{"type":"DOCHEAD"', RAW.index(b'"docType":"SCH_PAGE"'))
    extra = (
        atom("COMPONENT", "flag", partId="-1")
        + attribute("f1", "flag", "Symbol", "flag-symbol")
        + attribute("f2", "flag", "NET", "supply")
    )
    definition = atom(
        "DOCHEAD", "", docType="SYMBOL", uuid="flag-symbol", client="c", version="1"
    ) + atom("META", "META", docType=18)
    evidence = inspect(RAW[:index] + extra + RAW[index:] + definition)
    assert len(evidence.graph.board.identities) == 1
    flag = next(s for s in evidence.symbols if s.role == "NETFLAG")
    assert ("NET", "supply") in flag.attributes


@pytest.mark.parametrize(
    "live",
    [
        replace(LIVE, project="other"),
        replace(LIVE, versions=()),
        replace(LIVE, versions=((PAGE, "stale"),)),
        replace(LIVE, versions=LIVE.versions * 2),
        replace(LIVE, geometry=LIVE.geometry * 2),
        replace(LIVE, geometry=(replace(POINT, scope=replace(POINT.scope, primitive="unknown")),)),
        replace(
            LIVE, geometry=(replace(POINT, scope=replace(POINT.scope, symbol_version="stale")),)
        ),
        replace(LIVE, nets=((PIN, "a"), (PIN, "a"))),
        replace(LIVE, nets=((replace(PIN, doc=HOST), "a"),)),
        replace(LIVE, nets=((PIN, " "),)),
    ],
)
def test_foreign_or_repeated_live_evidence_is_rejected(live: LivePins) -> None:
    with pytest.raises(ValueError):
        inspect(supplement=live)


def test_cross_page_net_and_geometry_conflicts_stay_isolated() -> None:
    second = "9" * 16
    pin_b = replace(PIN, doc=second, uid="unit-b")
    point_b = replace(POINT, scope=replace(POINT.scope, page=second))
    # 第二页实时网络与导线冲突，不应污染第一页已确认连接。
    net_clash = inspect(
        repeated_page(),
        replace(
            LIVE,
            versions=(*LIVE.versions, (second, "1")),
            geometry=(POINT, point_b),
            nets=((pin_b, "conflict-net"),),
        ),
    )
    assert net_clash.graph.coverage.conflicts == (pin_b,)
    assert net_clash.graph.coverage.electrical_counts == (("同网", 1), ("缺证", 1))
    by_terminal = {item.terminal: item for item in net_clash.graph.pins}
    assert by_terminal[PIN].resolved_net == "测试||信号"
    assert by_terminal[pin_b].resolved_net is None
    assert by_terminal[pin_b].net_conflict is True

    # 第二页引脚几何读回与归档推算冲突，第一页仍应正常定位并闭合导线接触。
    bad_point_b = replace(
        point_b,
        response=dict(ok=True, value=[dict(pinId=PIN.local_id, pinNumber="1", x=99, y=-20)]),
    )
    geom_clash = inspect(
        repeated_page(),
        replace(
            LIVE,
            versions=(*LIVE.versions, (second, "1")),
            geometry=(POINT, bad_point_b),
        ),
    )
    assert geom_clash.graph.coverage.conflicts == (pin_b,)
    geom_pins = {item.terminal: item for item in geom_clash.graph.pins}
    assert geom_pins[PIN].contact.state == ContactState.ENDPOINT
    assert geom_pins[pin_b].contact.state == ContactState.NOT_LOCATED
    assert geom_pins[pin_b].geometry_conflict is True


@pytest.mark.parametrize(
    "mutated",
    [
        RAW.replace(b'"Footprint":"2020', b'"Footprint":"9999'),
        RAW.replace(
            b'"docType":"DEVICE","uuid":"' + b"30" * 8 + b'"',
            b'"docType":"DEVICE","uuid":"' + b"99" * 8 + b'"',
        ),
    ],
)
def test_footprint_or_missing_device_doc_marks_library_unverified(mutated: bytes) -> None:
    data = inspect(mutated, None)
    assert any(f.code == "DEVICE_REFERENCE_UNVERIFIED" for f in data.findings)
    assert data.graph.board.identities[0].issues == (Issue.LIBRARY_UNVERIFIED,)
    assert data.graph.coverage.entities_matched == 0


def test_non_part_with_device_attr_or_geometry_readback_is_flagged_or_rejected() -> None:
    index = RAW.index(b'{"type":"DOCHEAD"', RAW.index(b'"docType":"SCH_PAGE"'))
    extra = (
        atom("COMPONENT", "flag", partId="-1")
        + attribute("f1", "flag", "Symbol", "flag-symbol")
        + attribute("f2", "flag", "Device", "30" * 8)
    )
    definition = atom(
        "DOCHEAD", "", docType="SYMBOL", uuid="flag-symbol", client="c", version="1"
    ) + atom("META", "META", docType=18)
    raw = RAW[:index] + extra + RAW[index:] + definition
    evidence = inspect(raw, None)
    assert any(f.code == "ROLE_UNRESOLVED" for f in evidence.findings)
    bad_geo = replace(POINT, scope=replace(POINT.scope, primitive="flag"))
    with pytest.raises(ValueError, match="未核实"):
        inspect(raw, replace(LIVE, geometry=(bad_geo,)))


def test_part_without_uid_rejects_geometry_readback() -> None:
    raw = RAW.replace(b'"Unique ID","value":"unit-a"', b'"Note","value":"unit-a"')
    no_live = inspect(raw, None)
    assert any(Issue.UID_MISSING in item.issues for item in no_live.graph.board.identities)
    with pytest.raises(ValueError, match="缺少物理实体身份"):
        inspect(raw, LIVE)


def test_missing_page_version_for_geometry_readback_is_rejected() -> None:
    second = "9" * 16
    point_b = replace(POINT, scope=replace(POINT.scope, page=second))
    with pytest.raises(ValueError, match="缺少几何读回页版本"):
        inspect(repeated_page(), replace(LIVE, geometry=(POINT, point_b)))
