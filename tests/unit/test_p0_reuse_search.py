"""历史检索只在完整型号命中且全文为空时返回待核参考。"""

from pathlib import Path

import pytest

from eda_agent.cli.brief import brief
from eda_agent.local_api import execute_local
from eda_agent.safe_executor import local_bindings, module_catalog
from eda_agent.safe_executor.local_design import query_modules
from eda_agent.safe_executor.local_library import _indexed_reuse
from eda_agent.safe_executor.local_skill import get
from eda_agent.safe_executor.reuse_search import match, prefer_complete, terms
from tests.fixtures.historical import _doc, atom
from tests.fixtures.reuse_synthetic import _make_folder_library


@pytest.fixture()
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = _make_folder_library(
        tmp_path,
        "验收库",
        sheets=[
            ("p1", "左前驱动", "B", [("U1", "a", ""), ("R1", "b", "LOCAL-2"), ("C7", "c", "")])
        ],
    )
    # 一件只在 Device 内登记型号和料号，另一件已被实例覆盖，第三件无物料。
    with (path.parent / "SHEET/左前驱动.esch2").open("ab") as stream:
        for index in (1, 2):
            stream.write(
                atom(
                    "ATTR",
                    f"ref{index}",
                    dict(
                        parentId=f"c{index}",
                        key="Device",
                        value="device-id",
                    ),
                )
            )
        stream.write(atom("ATTR", "part", dict(parentId="c2", key="Supplier Part", value="C50012")))
        stream.write(_doc("DEVICE", "device-id"))
        stream.write(
            atom(
                "META",
                "META",
                dict(
                    title="器件",
                    attributes={"Manufacturer Part": "DRV1234", "Supplier Part": "C12345"},
                ),
            )
        )
    marker = dict(
        library_id="mine",
        name="验收库",
        index=str(path),
        account="acct-1",
        boards=list(get(path)["profile"]["boards"]),
    )
    monkeypatch.setattr(local_bindings, "bound_library", lambda _: marker)
    monkeypatch.setattr(module_catalog, "bound_library", lambda _: marker)
    return path


@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize("identifier", ["DRV1234", "C12345"])
def test_partial_description_with_actual_full_identity_requires_selection(
    tmp_path: Path,
    project: Path,
    explicit: bool,
    identifier: str,
) -> None:
    source = {"source": str(project)} if explicit else {}
    output = execute_local(
        tmp_path, "index", dict(query=f"{identifier} 左前轮 电机驱动", **source), None
    )
    assert output["status"] == "REFERENCE_ONLY"
    assert output["match_kind"] == "MATERIAL_REFERENCE"
    (row,) = output["candidates"]
    assert row["suitability"] == "REFERENCE_ONLY"
    assert row["match_kind"] == "MATERIAL_REFERENCE"
    assert row["unmatched_terms"] == ["左前轮"]
    assert "左前轮" not in row["match_basis"] and row["match_fields"][identifier.lower()] == "物料"
    assert row["mpns"] == ["DRV1234", "LOCAL-2"]
    assert row["supplier_parts"] == {"U1": "C12345", "R1": "C50012"}
    assert row["missing_materials"] == ["C7"]
    summary = brief("index", output, tmp_path / "summary.json")
    preview = summary["candidates"][0] if explicit else summary["groups"][0]["sources"][0]
    assert preview["unmatched_terms"] == ["左前轮"]
    assert preview["supplier_parts"] == row["supplier_parts"]
    request = {"index_run": output["run"]}
    with pytest.raises(ValueError, match="candidate_number"):
        _indexed_reuse(tmp_path, request)
    by_number = _indexed_reuse(tmp_path, dict(**request, candidate_number=1))
    by_id = _indexed_reuse(tmp_path, dict(**request, candidate_id=row["candidate_id"]))
    assert by_number["candidate"] == by_id["candidate"] == row


@pytest.mark.parametrize(
    "query",
    [
        "U1 左前轮",
        "AT8 左前轮",
        "DRV123 左前轮",
        "DRV12* 左前轮",
        "C123 左前轮",
        "DRV1234 V2 左前轮",
        "DRV1234 第二版",
        "DRV1234 C99999",
        "DRV1234 12V",
        "DRV1234 未匹配 LF_NET",
        "DRV1234 GND",
        "左前轮",
        "C56789 左前轮",
    ],
)
def test_no_fallback_for_identifiers_values_or_suggested_parts(query: str) -> None:
    card = dict(
        mpns=["DRV1234", "AT8236"],
        members=["U1"],
        supplier_parts={"U1": "C12345"},
        material_proposals={"C7": {"supplier_part": "C56789"}},
    )
    assert match(card, terms(query), material_reference=True) is None


def test_only_qualified_materials_may_produce_a_reference() -> None:
    query = terms("DRV1234 左前轮")
    assert match({"mpns": ["DRV1234"]}, query) is None
    assert match({"title": "DRV1234"}, query, material_reference=True) is None
    assert match({"mpns": ["DRV1234-XYZ"]}, query, material_reference=True) is None
    full = dict(title="左前轮", mpns=["DRV1234"], suitability="INCOMPATIBLE")
    partial = dict(mpns=["DRV1234"], suitability="PARTIAL_ADJUST")
    evidence = match(partial, query, material_reference=True)
    assert evidence and "unmatched_terms" in evidence
    results, info = prefer_complete([dict(partial, **evidence), full])
    assert results == [full] and not info
    refs, info = prefer_complete([dict(partial, **evidence)])
    assert refs[0]["suitability"] == "REFERENCE_ONLY"
    assert info["unmatched_terms"] == ["左前轮"]


def test_condition_conflict_and_recycled_records_stay_out_of_reuse(
    tmp_path: Path,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    revision = query_modules(tmp_path, {})["modules"][0]["revision"]
    execute_local(
        tmp_path, "note", dict(revision=revision, description="5 V", conditions=["5V"]), None
    )
    request = dict(query="DRV1234 左前轮", conditions={"voltage_max_v": 24})
    output = execute_local(tmp_path, "index", request, None)
    assert output["status"] == "INCOMPATIBLE"
    assert output["fallback"] == "INDEPENDENT_DESIGN"
    with pytest.raises(ValueError, match="工况冲突"):
        _indexed_reuse(tmp_path, dict(index_run=output["run"], candidate_number=1))
    cards = [dict(card, trashed=True) for card in module_catalog.list_cards(tmp_path)]
    assert cards
    monkeypatch.setattr(module_catalog, "list_cards", lambda *args, **kwargs: cards)
    assert not query_modules(tmp_path, request)["candidates"]


def test_explicit_miss_does_not_borrow_bound_library(tmp_path: Path, project: Path) -> None:
    other = _make_folder_library(
        tmp_path, "旧工程", sheets=[("p2", "左前", "B", [("Q1", "x", "Q-7")])]
    )
    result = query_modules(tmp_path, dict(source=str(other), query="DRV1234 左前轮"))
    assert result["source_priority"] == "EXPLICIT_SOURCE"
    assert result["status"] == "NO_MATCH" and not result["candidates"]
