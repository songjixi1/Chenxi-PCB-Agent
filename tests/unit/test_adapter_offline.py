from hashlib import sha256
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from eda_agent.eda_adapter.offline import (
    MAX_CODE_BYTES,
    check_outcome,
    code_size,
    read_epro2,
    read_pin_maps,
)


def test_utf8_limit() -> None:
    exact = "电" + "x" * (MAX_CODE_BYTES - 3)
    assert code_size(exact) == MAX_CODE_BYTES
    with pytest.raises(ValueError, match="CODE_TOO_LARGE"):
        code_size(exact + "x")


@pytest.mark.parametrize(
    ("exit_code", "outer", "inner", "reason"),
    [
        (1, True, True, "CLI_TRANSPORT_ERROR"),
        (0, False, True, "CLI_TRANSPORT_ERROR"),
        (0, True, False, "CLI_BUSINESS_ERROR"),
        (0, True, None, "CLI_BUSINESS_ERROR"),
        (0, True, 1, "CLI_BUSINESS_ERROR"),
    ],
)
def test_both_layers(exit_code: int, outer: object, inner: object, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        check_outcome(exit_code, outer, inner)
    check_outcome(0, True, True)


def test_pin_map() -> None:
    payload = '{"components":{"A":{"pinInfoMap":{"1":"","2":null,"3":"信号"}}}}'
    assert read_pin_maps(payload.encode("utf-8-sig")) == {"A": {"1": "", "2": None, "3": "信号"}}


@pytest.mark.parametrize(
    "raw",
    [
        "null",
        '{"components":{"A":{"pins":{}}}}',
        '{"components":{"A":{},"A":{}}}',
        '{"components":{"A":{"pinInfoMap":{"1":1,"1":2}}}}',
        '{"components":{"A":{"pinInfoMap":{"1":NaN}}}}',
        '{"components":{"A":{"pinInfoMap":{"1":1e999}}}}',
        '{"components":{"":{"pinInfoMap":{}}}}',
    ],
)
def test_no_guess_or_overwrite(raw: str) -> None:
    with pytest.raises(ValueError):
        read_pin_maps(raw.encode())


def pack(*names: str) -> bytes:
    stream = BytesIO()
    with ZipFile(stream, "w", ZIP_DEFLATED) as archive:
        for name in names:
            archive.writestr(name, b"record")
    return stream.getvalue()


def test_archive_digest_covers_original_bytes() -> None:
    data = pack("图 纸/样例.epru", "预览.png")
    result = read_epro2(data, max_bytes=6)
    assert result.archive_sha256 == sha256(data).hexdigest()
    assert result.member == "图 纸/样例.epru"
    assert result.content == b"record"


@pytest.mark.parametrize("data", [b"broken", pack("a"), pack("a.epru", "b.epru"), pack("a.epru")])
def test_bad_or_oversize(data: bytes) -> None:
    with pytest.raises(ValueError):
        read_epro2(data, max_bytes=5)
