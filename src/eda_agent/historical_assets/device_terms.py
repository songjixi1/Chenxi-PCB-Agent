"""历史资产检索词表。格式由程序限定，词表不包含可执行规则。"""

import re
import sys
import tomllib
from pathlib import Path

_SOURCE = Path(__file__).resolve().parents[3] / "knowledge" / "cbb" / "device_families.toml"
_INSTALLED = Path(sys.prefix) / "share" / "eda-agent" / _SOURCE.name
_DATA = tomllib.loads((_SOURCE if _SOURCE.is_file() else _INSTALLED).read_text(encoding="utf-8"))
_SUFFIX = {
    "none": "",
    "two_or_more": r"[A-Z0-9]{2,}",
    "required": r"[A-Z0-9]+",
    "optional": r"[A-Z0-9]*",
    "optional_hyphen": r"[A-Z0-9-]*",
    "starts_with_digit": r"\d+[A-Z0-9]*",
}


def _terms(key: str) -> tuple[str, ...]:
    values = _DATA[key]
    if (
        not isinstance(values, list)
        or not values
        or not all(isinstance(v, str) and v and v == v.strip() for v in values)
    ):
        raise ValueError(f"器件检索词表 {key} 不完整")
    return tuple(values)


MCU_ALIASES = _terms("mcu_aliases")
MCU_TERMS = _terms("mcu_terms")
LOGIC = _terms("logic")
COMMUNICATION = _terms("communication")
_PARTS = _DATA["controller_suffix"]
if (
    not isinstance(_PARTS, dict)
    or not _PARTS
    or any(not re.fullmatch("[A-Z0-9]+", key) for key in _PARTS)
):
    raise ValueError("主控系列词表不完整")
CONTROLLER_FAMILIES = tuple(_PARTS)
CONTROLLER_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])("
    + "|".join(re.escape(prefix) + _SUFFIX[kind] for prefix, kind in _PARTS.items())
    + r")(?![A-Za-z0-9])",
    re.I,
)
