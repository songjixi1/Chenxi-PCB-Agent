"""重新封装、数字规范化、文档变更及空值语义。"""

from io import BytesIO
from zipfile import ZIP_STORED, ZipFile

import pytest

from eda_agent.eda_adapter.schematic import inspect_schematic

from .test_schematic_records import archive, atom, board_stream, head


def digest(data: bytes) -> str:
    return inspect_schematic(archive(data), max_bytes=100_000).design_digest


def test_repacked_or_reordered_same_design() -> None:
    source = board_stream()
    first = inspect_schematic(archive(source), max_bytes=100_000)
    docs: list[list[bytes]] = []
    for record in source.splitlines(keepends=True):
        if record.startswith(b'{"type":"DOCHEAD"'):
            docs.append([])
        docs[-1].append(record)
    assert len(docs) == 7
    reordered = b"".join(doc[0] + b"".join(reversed(doc[1:])) for doc in reversed(docs))
    file = BytesIO()
    with ZipFile(file, "w", compression=ZIP_STORED) as output:
        output.writestr("其他目录/重打包.epru", reordered)
    second = inspect_schematic(file.getvalue(), max_bytes=100_000)
    assert first.archive_sha256 != second.archive_sha256
    assert first.design_digest == second.design_digest


def test_do_not_strip_body_fields_by_name() -> None:
    original = board_stream()
    amended = (
        original.replace(b'"ticket":1', b'"ticket":64')
        .replace(b'"version":"1"', b'"version":"next","updateTime":77')
        .replace(b'"client":"' + b"c" * 16 + b'"', b'"client":"remote"')
    )
    assert amended != original and digest(amended) == digest(original)
    for name in ("ticket", "version", "client", "updateTime", "path", "value"):
        assert digest(original + atom("EXT", "new", **{name: 1})) != digest(
            original + atom("EXT", "new", **{name: 2})
        )


def test_numeric_tokens_have_precise_and_typed_meanings() -> None:
    prefix = head() + atom("OTHER", "n", value="marker")

    def value(token: bytes) -> str:
        return digest(prefix.replace(b'"marker"', token))

    assert value(b"-0.0") == value(b"0")
    assert value(b"101.1250") == value(b"101125e-3")
    assert value(b"100") == value(b"1e2")
    assert value(b"1.0000000000000000000000000001") != value(b"1")
    assert (
        len(
            {
                value(token)
                for token in (b"null", b"false", b"0", b'""', b'"0"', b'["number",0,"0",0]')
            }
        )
        == 6
    )
    assert value(b'{"a":0,"b":1}') == value(b'{"b":1.0,"a":0.00}')
    assert value(b"[1,2]") != value(b"[2,1]")
    assert value(b"{}") != value(b'{"x":null}')
    for bad in (b"1e999", b"1e-9999", b"NaN", b'"\\ud800"'):
        with pytest.raises(ValueError):
            value(bad)


def test_scope_preserves_local_id_ownership() -> None:
    a, b = head("one"), head("two")
    x, y = atom("OTHER", "id", value="x"), atom("OTHER", "id", value="y")
    assert digest(a + x + b + y) != digest(a + y + b + x)
    assert digest(a + x + b + y) == digest(b + y + a + x)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"x":101.125', '"x":101.126'),
        ('"locked":false', '"locked":true'),
        ('"padNet":"测试||信号"', '"padNet":"另一个网"'),
        ('"angle":-90', '"angle":90'),
        ('"num":"1"', '"num":"2"'),
        ('"layerType":"TOP"', '"layerType":"BOTTOM"'),
        ('"value":"X1"', '"value":"X2"'),
        ("250,-100", "249,-100"),
    ],
)
def test_detect_design_changes(old: str, new: str) -> None:
    raw = board_stream()
    changed = raw.replace(old.encode(), new.encode(), 1)
    assert changed != raw and digest(changed) != digest(raw)
