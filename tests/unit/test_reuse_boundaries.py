"""验证取样端点、共享回流和器件工况。"""

from typing import Any

import pytest

from eda_agent.safe_executor.catalog_notes import checked_proposals
from eda_agent.safe_executor.reuse_constraints import checked_constraints, review_mapping

Row = dict[str, Any]


def _limits() -> Row:
    return dict(
        rails={"V3V3": dict(min_v=3.05, max_v=3.3, return_net="PGND", evidence="来源端口说明")},
        protection_nets=["TRIP"],
        kelvin_pairs=[
            dict(
                positive=dict(source="P1.3", target="P2.3", net="SENSE"),
                negative=dict(source="P1.2", target="P2.2", net="PGND"),
            )
        ],
    )


def test_endpoint_evidence_and_standalone_warning() -> None:
    limits = _limits()
    parts = [
        dict(source_designator=r, pins={"1": "V3V3", "2": "PGND", "3": "SENSE", "4": "TRIP"})
        for r in ("P1", "P2")
    ]
    assert checked_constraints(parts, limits) == limits
    limits["kelvin_pairs"][0]["positive"]["target"] = "P2.2"
    with pytest.raises(ValueError, match="取样端"):
        checked_constraints(parts, limits)
    channels = [
        dict(prefix=k, net_map={"PH": k + "_PH"}, port_map={}, constraints=dict(rail_checks=[]))
        for k in "AB"
    ]
    report = review_mapping(channels, set(), [dict(id="pad7", net="PH")], {}, True)
    assert report["warnings"] and report["standalone_pads"][0]["targets"] == ["A_PH", "B_PH"]


def test_material_ratings_need_explicit_evidence() -> None:
    parts = [dict(source_designator="P1", package="0603", value="1kΩ")]
    ratings = dict(
        role="差分增益", tolerance_pct=0.1, power_rating_w=0.1, evidence="制造商规格表 2"
    )
    item = dict(value="1kΩ", supplier_part="C123", mpn="TEST", package="0603", constraints=ratings)
    assert checked_proposals(parts, {"P1": item})["P1"]["constraints"] == ratings
    for bad in (
        dict(tolerance_pct=0),
        dict(evidence=""),
        dict(power_rating_w=True),
        dict(unknown="x"),
    ):
        with pytest.raises(ValueError):
            checked_proposals(parts, {"P1": dict(item, constraints=dict(ratings, **bad))})


@pytest.mark.parametrize(
    "value,key,lower",
    [
        ("1kΩ ±0.1%", "tolerance_pct", 1),
        ("7.5mΩ 2W 1%", "power_rating_w", 0.25),
        ("4.7Ω 500mW", "power_rating_w", 0.1),
        ("10µF 50V", "voltage_rating_v", 25),
    ],
)
def test_material_proposal_must_not_undercut_marked_rating(
    value: str, key: str, lower: float
) -> None:
    parts = [dict(source_designator="P1", package="1206", value=value)]
    ratings = dict(role="已查额定值", evidence="规格表", **{key: lower})
    item = dict(value=value, supplier_part="C123", mpn="TEST", package="1206", constraints=ratings)
    with pytest.raises(ValueError, match="低于原件"):
        checked_proposals(parts, {"P1": item})


def test_apply_rail_and_loop_constraints() -> None:
    from eda_agent.safe_executor.reuse_constraints import channel_constraints

    refs = {"P1": "U10", "P2": "U11"}
    nets = {"V3V3": "VDD", "PGND": "RTN", "TRIP": "LOCK", "SENSE": "S"}
    cfg = _limits()
    unknown = channel_constraints(cfg, refs, nets, {})
    assert unknown["rail_checks"][0]["status"] == "UNKNOWN"
    assert unknown["kelvin_pairs"][0]["positive"]["source"].startswith("U10.")
    assert not unknown["verified"]
    target = dict(cfg["rails"]["V3V3"], return_net="RTN")
    assert (
        channel_constraints(cfg, refs, nets, {"VDD": target})["rail_checks"][0]["status"]
        == "RANGE_MATCH"
    )
    for bad in (dict(target, return_net="GND"), dict(target, max_v=30)):
        with pytest.raises(ValueError):
            channel_constraints(cfg, refs, nets, {"VDD": bad})
