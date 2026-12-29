"""ECO、物料审查、历史复用共用的电气值比较。保留单位、倍率大小写及额外规格。"""

import re
from decimal import Decimal

_SCALE = {"": 0, "R": 0, "k": 3, "K": 3, "M": 6, "G": 9, "m": -3, "u": -6, "n": -9, "p": -12}


def _quantity(value: str) -> tuple[str, Decimal] | None:
    text = value.replace("µ", "u").replace("μ", "u")
    embedded = re.fullmatch(r"(\d+)([RkKMGmunp])(\d+)(Ω|F|H)?", text)
    if embedded:
        whole, prefix, fraction, unit = embedded.groups()
        number = f"{whole}.{fraction}"
    else:
        match = re.fullmatch(r"(\d+(?:\.\d+)?|\.\d+)\s*([RkKMGmunp]?)(Ω|F|H)?", text)
        if not match:
            return None
        number, prefix, unit = match.groups()
    return unit or "Ω", Decimal(number).scaleb(_SCALE[prefix])


def value_key(value: str | None) -> tuple[str, Decimal | str | None]:
    """仅折叠可完整解析的标量。未知单位、精度与额定值不可静默丢弃。"""
    if value is None:
        return ("raw", None)
    text = value.strip()
    return _quantity(text) or ("raw", text)


def equivalent_value(left: str, right: str) -> bool:
    return value_key(left) == value_key(right)
