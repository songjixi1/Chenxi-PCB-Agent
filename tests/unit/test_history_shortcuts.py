"""历史模块的简短引用、临时换料和版本隔离均可离线核对。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from eda_agent.cli.brief import brief
from eda_agent.local_api import execute_local
from eda_agent.safe_executor import (
    catalog_notes,
    historical_source,
    local_bindings,
    local_design,
    module_catalog,
    reuse_flow,
)
from eda_agent.safe_executor.local_skill import put
from eda_agent.safe_executor.reuse_search import match, rank, terms
from tests.fixtures.historical import TestPart, TestPin, build_epro2

Row = dict[str, Any]


def test_search_hints_preserve_full_parts_and_board_names() -> None:
    card: Row = dict(title="左前驱动", mpns=["AT8236"], members=["U10"])
    for query in ("复用以前的AT8236左前驱动", "电机驱动", "AT8236模块", "motor driver"):
        assert match(card, terms(query)), query
    for query in ("AT823", "U1", "AT8236 右后", "AT8236 复位"):
        assert match(card, terms(query)) is None
    assert match(card, terms("AT82*"))
    assert terms("用户接口") == ["用户接口"]
    for query in ("用以前的四驱板复位按键", "沿用上次的复位电路", "按键复位"):
        assert match(dict(title="四驱板复位按键"), terms(query))


def test_decode_only_identical_bytes_in_one_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def decode(raw: bytes, **kwargs: bool) -> tuple[Any, ...]:
        assert kwargs == dict(exported=True, split_library=True)
        calls.append(raw)
        return ()

    monkeypatch.setattr(historical_source, "read_documents", decode)
    with pytest.raises(RuntimeError), historical_source.reading_library():
        for payload in (b"A", b"B", b"A"):
            historical_source.read_library_documents(payload)
        raise RuntimeError
    historical_source.read_library_documents(b"A")
    with historical_source.reading_library():
        historical_source.read_library_documents(b"A")
    assert calls == [b"A", b"B", b"A", b"A"]


def test_empty_index_returns_visible_choices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    card: Row = dict(
        library_id="lib",
        id="card-test",
        title="开关",
        source_type="EXPLICIT_ARCHIVE",
        members=["S1"],
        status="PARTIAL",
    )
    marker = {"library_id": "lib"}
    monkeypatch.setattr(local_bindings, "bound_library", lambda _: marker)
    monkeypatch.setattr(local_bindings, "library_assets_root", lambda *_: tmp_path)
    monkeypatch.setattr(local_design, "refresh", lambda _: dict(marker, modules=[]))
    monkeypatch.setattr(
        module_catalog,
        "list_cards",
        lambda *a, **kw: [card, dict(card, id="card-hidden", trashed=True)],
    )
    result = local_design.query_modules(tmp_path, {})
    assert result["status"] == "OK" and result["modules"] == []
    assert [c["candidate_id"] for c in result["candidates"]] == ["card-test"]


@pytest.mark.parametrize("legacy", [False, True])
def test_old_reuse_receipt_respects_recycle_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    selected = dict(library_id="lib", candidate_id="card-test", source_type="NATIVE_LIBRARY_PAGE")
    for name in ("idx", "reuse"):
        (tmp_path / "runs" / name).mkdir(parents=True)
    idx = tmp_path / "runs" / "idx"
    put(idx / "request.json", dict(action="index"))
    put(idx / "result.json", dict(candidates=[selected]))
    folder = tmp_path / "runs" / "reuse"
    put(
        folder / "request.json",
        dict(action="reuse", arguments=dict(index_run="idx", candidate_number=1)),
    )
    result: Row = dict(ok=True, synthesize_blueprint=dict(name="plan"))
    if not legacy:
        result["source_reference"] = selected
    put(folder / "result.json", result)
    marker = {"library_id": "lib"}
    note = {"trashed": True}
    monkeypatch.setattr(local_bindings, "bound_library", lambda _: marker)
    monkeypatch.setattr(module_catalog, "_root", lambda *_: tmp_path)
    monkeypatch.setattr(catalog_notes, "read_note", lambda *args: note)
    with pytest.raises(ValueError, match="回收站"):
        reuse_flow.compose(tmp_path, dict(reuse_run="reuse"))
    note["trashed"] = False
    assert reuse_flow.compose(tmp_path, dict(reuse_run="reuse")) == dict(name="plan")
    marker["library_id"] = "other"
    with pytest.raises(ValueError, match="库绑定"):
        reuse_flow.compose(tmp_path, dict(reuse_run="reuse"))


def _reuse_request(src: Path) -> Row:
    src.write_bytes(
        build_epro2(
            [
                TestPart(
                    uid,
                    ref,
                    "10nF",
                    name,
                    (TestPin("1", "1", "RAIL"), TestPin("2", "2", "RET")),
                    placement=(i * 100 + 100, 300, 0, "Top"),
                    attributes={"Supplier Footprint": "0402", "Supplier Part": code},
                )
                for i, (uid, ref, name, code) in enumerate(
                    [("a", "C1_1", "", ""), ("b", "C2", "OLD", "C90001")]
                )
            ],
            with_schematic_wires=True,
        )
    )
    return dict(
        candidate=dict(
            source_project=str(src), source_type="EXPLICIT_ARCHIVE", members=["C1_1", "C2"]
        ),
        shared_nets=["RAIL", "RET"],
        channels=[dict(prefix="A", origin_x=100), dict(prefix="B", origin_x=500)],
    )


@pytest.mark.parametrize(
    ("replacement", "expected"),
    [
        ({"mpn": "NEW"}, ("NEW", "")),
        ({"supplier_part": "C80001"}, ("", "C80001")),
        ({"mpn": "NEW", "supplier_part": "C80001"}, ("NEW", "C80001")),
    ],
)
def test_temporary_replacement_keeps_source_and_actual_targets(
    tmp_path: Path, replacement: Row, expected: tuple[str, str]
) -> None:
    home = tmp_path / "home"
    src = tmp_path / "history.epro2"
    req = _reuse_request(src)
    before = src.read_bytes()
    missing = execute_local(home, "reuse", req, None)["missing_material_bindings"]
    assert missing[0]["source_pins"] == {"1": "RAIL", "2": "RET"}
    assert missing[0]["source_designator"] == "C1_1" and missing[0]["package"] == "0402"
    assert len(missing) == 2
    req["material_bindings"] = {
        "C1": dict(supplier_part="C80000", mpn="ALT", note="复位滤波，同值同封装"),
        "C2": replacement,
        "C99": dict(mpn="UNUSED"),
    }
    result = execute_local(home, "reuse", req, None)
    assert result["ok"] and not result["missing_material_bindings"]
    material = brief("reuse", result, home / "reply.json")["applied_materials"]
    assert set(material) == {"C1_1", "C2"}
    assert material["C1_1"]["note"] == "复位滤波，同值同封装"
    assert material["C1_1"]["targets"] == ["A_C1", "B_C1"]
    assert material["C2"]["previous"]["supplier_part"] == "C90001"
    assert material["C2"]["previous"]["mpn"] == "OLD"
    assert (material["C2"]["mpn"], material["C2"]["supplier_part"]) == expected
    query = dict(reuse_run=result["run"])
    plan = reuse_flow.compose(home, query)
    for c in plan["components"]:
        if c["source_designator"] == "C2":
            assert (c["mpn"], c["supplier_part"]) == expected
    assert src.read_bytes() == before and not (home / "library.json").exists()
    src.write_bytes(before + b"changed")
    with pytest.raises(ValueError, match="来源已变化"):
        reuse_flow.compose(home, query)


def test_binding_list_explains_how_to_use_source_keys(tmp_path: Path) -> None:
    req = _reuse_request(tmp_path / "history.epro2")
    req["material_bindings"] = [{"source_designator": "C1", "mpn": "X"}]
    rejected = execute_local(tmp_path / "home", "reuse", req, None)
    assert not rejected["ok"] and "来源位号" in rejected["error"]


def test_socket_mention_is_not_preferred_for_generic_driver_lookup() -> None:
    socket = dict(
        title="双排插座 · 电机驱动模块",
        mpns=["2.54-1*8P母环保"],
        match_fields={"电机驱动": "名称"},
        suitability="REFERENCE_ONLY",
    )
    driver = dict(
        title="左前驱动",
        mpns=["driver"],
        missing_materials=["C3"],
        match_fields={"电机驱动": "用途线索"},
        suitability="REFERENCE_ONLY",
    )
    assert rank(driver) < rank(socket)
    explicit = dict(socket, match_fields={"插座": "名称"})
    assert rank(explicit) < rank(driver)
    assert rank(socket) < rank(dict(driver, suitability="INCOMPATIBLE"))
