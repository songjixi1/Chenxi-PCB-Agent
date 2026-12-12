"""验证连接点证据。合成的几何回执只用于检查关联逻辑，不调用客户端。"""

import json
from dataclasses import replace
from hashlib import sha256

import pytest

from eda_agent.eda_adapter.pin_geometry import GeometryReadback, GeometryScope, locate_pins
from eda_agent.eda_adapter.records import read_documents
from eda_agent.eda_adapter.schematic import PageOwner, SchematicSnapshot, read_page
from eda_agent.eda_adapter.symbols import bind_pins

SCOPE = GeometryScope("P", "sch", "page", "1", "component", "symbol", "2")
PIN = {"pinId": "p", "pinNumber": "1", "x": 12, "y": 23}
LIVE = GeometryReadback(SCOPE, "10mil", "up", {"ok": True, "value": [PIN]})


def sample(*, angle: float = 0, mirror: bool = False) -> SchematicSnapshot:
    def atom(kind: str, local_id: str, **data: object) -> str:
        header = {"type": kind}
        if local_id:
            header["id"] = local_id
        return json.dumps(header) + "||" + json.dumps(data) + "|\n"

    stream = "".join(
        [
            atom("DOCHEAD", "", docType="SCH_PAGE", uuid="page", client="test", version="1"),
            atom("CANVAS", "CANVAS", originX=1000, originY=1000),
            atom(
                "COMPONENT",
                "component",
                partId="part",
                x=10,
                y=-20,
                rotation=angle,
                isMirror=mirror,
            ),
            atom("ATTR", "bind", key="Symbol", parentId="component", value="symbol"),
            atom("DOCHEAD", "", docType="SYMBOL", uuid="symbol", client="test", version="2"),
            atom("PART", "part", title="a"),
            atom("PIN", "p", partId="part", x=2, y=3, yAxisDirection="up", rotation=180, length=10),
            atom("ATTR", "attr", key="Pin Number", parentId="p", value="1"),
        ]
    ).encode()
    docs = read_documents(stream)
    return SchematicSnapshot(
        sha256(stream).hexdigest(),
        docs,
        (read_page(docs[0]),),
        (PageOwner("page", "sch", "board", ()),),
    )


@pytest.mark.parametrize(
    ("angle", "expected"),
    [
        (0, (120, 230)),
        (90, (70, 220)),
        (180, (80, 170)),
        (270, (130, 180)),
        (-90, (130, 180)),
        (-180, (80, 170)),
    ],
)
def test_quarter_turns_use_anchor_without_canvas_translation(
    angle: int, expected: tuple[int, int]
) -> None:
    snapshot = sample(angle=angle)
    (binding,) = bind_pins(snapshot)
    (point,) = locate_pins(snapshot, project="P", binding=binding)
    assert point.derived_mil == expected and point.confirmed_mil is None
    assert point.state == "DERIVED"


@pytest.mark.parametrize(("angle", "mirrored"), [(90, True), (45, False)])
def test_no_guessed_transform(angle: int, mirrored: bool) -> None:
    snapshot = sample(angle=angle, mirror=mirrored)
    (binding,) = bind_pins(snapshot)
    (point,) = locate_pins(snapshot, project="P", binding=binding)
    assert point.state == "UNRESOLVED" and point.derived_mil is None
    (measured,) = locate_pins(snapshot, project="P", binding=binding, readback=LIVE)
    assert measured.state == "LIVE_API" and measured.confirmed_mil == (120, 230)


def test_conflicting_evidence_retains_both_positions() -> None:
    snapshot = sample()
    (binding,) = bind_pins(snapshot)
    (agreed,) = locate_pins(snapshot, project="P", binding=binding, readback=LIVE)
    assert agreed.state == "AGREED" and agreed.confirmed_mil == (120, 230)
    other = GeometryReadback(
        SCOPE, "mil", "down", {"ok": True, "value": [dict(PIN, x=120, y=-230.00001)]}
    )
    (conflict,) = locate_pins(snapshot, project="P", binding=binding, readback=other)
    assert conflict.state == "CONFLICT" and conflict.confirmed_mil is None
    assert conflict.derived_mil == (120, 230) and conflict.observed_mil == (120, 230.00001)


@pytest.mark.parametrize(
    "scope",
    [
        replace(SCOPE, project="another"),
        replace(SCOPE, schematic="other"),
        replace(SCOPE, page="elsewhere"),
        replace(SCOPE, page_version="0"),
        replace(SCOPE, primitive="different"),
        replace(SCOPE, symbol="other"),
        replace(SCOPE, symbol_version="1"),
    ],
)
def test_snapshot_mismatch(scope: GeometryScope) -> None:
    snapshot = sample()
    (binding,) = bind_pins(snapshot)
    with pytest.raises(ValueError, match="身份或版本不符"):
        locate_pins(snapshot, project="P", binding=binding, readback=replace(LIVE, scope=scope))


@pytest.mark.parametrize(
    "response",
    [
        {"ok": False, "value": [PIN]},
        {"ok": True, "value": []},
        {"ok": True, "value": [dict(PIN, pinNumber="01")]},
        {"ok": True, "value": [PIN, PIN]},
        {"ok": True, "value": [dict(PIN, pinId="missing")]},
        {"ok": True, "value": [dict(PIN, x=True)]},
        {"ok": True, "value": [dict(PIN, y=float("inf"))]},
    ],
)
def test_unusable_source_geometry(response: dict[str, object]) -> None:
    snapshot = sample()
    (binding,) = bind_pins(snapshot)
    with pytest.raises(ValueError):
        locate_pins(
            snapshot, project="P", binding=binding, readback=replace(LIVE, response=response)
        )


def test_bindings_must_come_from_selected_snapshot() -> None:
    snapshot = sample()
    (binding,) = bind_pins(snapshot)
    with pytest.raises(ValueError):
        locate_pins(sample(), project="P", binding=binding, readback=LIVE)
