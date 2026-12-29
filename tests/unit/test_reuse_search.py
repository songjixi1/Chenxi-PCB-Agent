"""复用检索只在同一来源内求交集，预检信息与工况判断各自独立。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from eda_agent.cli.brief import brief
from eda_agent.safe_executor import historical_source, module_catalog, reuse_flow
from eda_agent.safe_executor.reuse_search import check_sources, group_options, match, rank, terms
from eda_agent.workbench import module_extract

Row = dict[str, Any]


def test_words_and_materials_keep_identifier_boundaries() -> None:
    card: Row = dict(
        title="左侧驱动",
        members=["U10", "U1A", "R_U1"],
        mpns=["TPS5430DDAR"],
        signal_names=["LF_NET1", "5V"],
        supplier_parts={"U10": "C12345"},
    )
    assert match(card, terms("U1")) is None
    assert match(card, terms("Tps5430")) is None
    assert match(card, terms("5430*")) is None
    assert match(card, terms("Ｕ１０ 5 V TPS5430* C12345 LF_NET1"))
    assert match(card, terms("沿用上次的左路电机驱动"))
    assert match(card, terms("左路驱动 右侧")) is None
    assert match(card, terms("5V C123")) is None
    card["material_proposals"] = {"U10": {"supplier_part": "C7777"}}
    assert (match(card, terms("C7777")) or {})["match_fields"] == {"c7777": "补料建议"}


def test_keep_native_group_identity_without_sibling_nets_or_page_notes() -> None:
    mod: Row = dict(
        title="双路",
        parts=[dict(des="U1"), dict(des="U2")],
        nets=[dict(net="N2")],
        usage="整页用途",
        experience={"conditions": ["5V"]},
        subcircuits=[
            dict(title="左侧驱动", designators=["U1"], subcircuit_id="a"),
            dict(title="右侧驱动", designators=["U2"], subcircuit_id="b"),
        ],
    )
    scopes = group_options(mod, [dict(id="card-l", members=["U1"], title="左侧驱动")])
    assert len(scopes) == 2
    left, right = [r for r, _ in scopes]
    assert left["scope_id"] == "card-l" and right["scope_id"] == "b"
    assert left["parts"] == [dict(des="U1")] and right["parts"] == [dict(des="U2")]
    assert not left["nets"] and not left["experience"] and not left["usage"]
    assert [scope["scope_id"] for scope, _ in group_options(mod, [])] == ["a", "b"]


def test_fragment_cannot_borrow_frame_title_and_conflict_always_ranks_last() -> None:
    full: Row = dict(
        title="电源",
        frame_title="5V 降压",
        frame_count=2,
        members=["U1", "R1"],
        suitability="REFERENCE_ONLY",
    )
    piece = dict(full, members=["U1"])
    assert match(full, terms("5V 降压"))
    assert match(piece, terms("5V 降压")) is None
    assert rank(full) < rank(piece) < rank(dict(full, suitability="INCOMPATIBLE"))


@pytest.mark.parametrize("blocked", [True, False])
def test_preview_classification_and_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, blocked: bool
) -> None:
    calls = []

    def preview(home: Path, path: Path, probe: Row, title: str) -> Row:
        calls.append(probe["anchor"])
        return dict(
            ports={"V": {"kind": "EXTERNAL"}, "FB": {"kind": "INTERNAL"}},
            result={"missing_material_bindings": [{"source_designator": "R1"}]},
            blocking_missing=["引脚冲突"] if blocked else [],
            card={"pin_details": {"R1": [{}, {}]}},
        )

    monkeypatch.setattr(module_extract, "preview", preview)
    candidate: Row = dict(
        suitability="REFERENCE_ONLY",
        source_type="EXPLICIT_ARCHIVE",
        source_project="source.epro2",
        source_sha256="v",
        title="电源",
        members=["U1", "R1"],
    )
    rows = [candidate, dict(candidate)]
    check_sources(tmp_path, rows, 1)
    assert calls == ["U1"] and "source_check" not in rows[1]
    check = candidate["source_check"]
    assert check["status"] == ("BLOCKED" if blocked else "NEEDS_MATERIALS")
    assert check["missing_materials"] == ["R1"]
    assert (
        check["external_ports"] == ["V"]
        and check["internal_net_count"] == 1
        and check["pin_count"] == 2
    )
    assert candidate["suitability"] == "REFERENCE_ONLY"


def test_explicit_master_id_does_not_skip_condition_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def cards(home: Path, *, render: bool) -> list[Row]:
        assert render is False
        return [
            dict(
                id="card-x",
                source_type="STANDALONE",
                status="COMPLETE",
                applicable_conditions=["5V"],
            )
        ]

    monkeypatch.setattr(module_catalog, "list_cards", cards)
    result = reuse_flow.search_cards(
        tmp_path, dict(card_id="card-x", conditions={"voltage_max_v": 9})
    )
    assert result and result["status"] == "INCOMPATIBLE"
    check_sources(tmp_path, result["candidates"], 1)
    assert result["candidates"][0]["source_check"]["status"] == "SKIPPED"


def test_compact_readout_preserves_selected_source_and_omissions(tmp_path: Path) -> None:
    data: Row = dict(
        candidates=[
            dict(
                display_group="same",
                candidate_number=i,
                members=[f"R{n}" for n in range(16)],
                source_check={"status": "NEEDS_MATERIALS", "missing_materials": ["R2"]},
                material_proposals={"R2": {"mpn": "替补"}},
            )
            for i in range(1, 7)
        ]
    )
    group = brief("index", data, tmp_path / "result.json")["groups"][0]
    assert group["members"]["omitted"] == 4
    assert group["omitted_sources"] == 2 and len(group["sources"]) == 4
    row = group["sources"][0]
    assert row["candidate_number"] == 1 and row["source_check"]["missing_materials"] == ["R2"]
    assert row["proposed_refs"] == ["R2"]
    assert data["candidates"][0]["material_proposals"]["R2"]["mpn"] == "替补"


def test_native_page_uses_definition_pcb_and_rejects_mismatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    file = tmp_path / "模块库.eprj3"
    candidate: Row = {"page": "definition", "source_sha256": "verified"}
    page = SimpleNamespace(document=SimpleNamespace(uuid="definition"))
    snapshot = SimpleNamespace(sheets=[page], archive_sha256="verified")
    pcb = SimpleNamespace(uuid="child")
    board: Row = {"pcb_doc_uuid": "child", "components": [{"des": "U1"}]}

    def resolve(snap: Any, page_id: str, pcbs: Row, path: Path) -> tuple[Any, Any, Row]:
        assert snap is snapshot and path == file
        assert page_id == "definition" and "child" in pcbs
        return snap, pcb, board

    monkeypatch.setattr(historical_source, "folder_snapshot", lambda path: snapshot)
    monkeypatch.setattr(
        module_extract, "get", lambda path: {"profile": {"pcbs": {"host": {}, "child": {}}}}
    )
    monkeypatch.setattr(module_extract, "_page_source", resolve)
    assert module_extract._preview_board(file, candidate) is board
    board["pcb_doc_uuid"] = "host"
    with pytest.raises(ValueError, match="身份不一致"):
        module_extract._preview_board(file, candidate)
    board.clear()
    with pytest.raises(ValueError, match="已装配"):
        module_extract._preview_board(file, candidate)
    snapshot.archive_sha256 = "newer"
    with pytest.raises(ValueError, match="来源已变化"):
        module_extract._preview_board(file, candidate)
