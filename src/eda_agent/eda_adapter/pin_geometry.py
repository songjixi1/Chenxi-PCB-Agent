"""引脚连接点证据。归档推算与同快照几何读回分开保存，不用图形近邻代替身份。"""

import math
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from .records import Atom
from .schematic import SchematicSnapshot
from .symbols import PinBinding

Point = tuple[float, float]


@dataclass(frozen=True, slots=True)
class GeometryScope:
    project: str
    schematic: str
    page: str
    page_version: str
    primitive: str
    symbol: str
    symbol_version: str


@dataclass(frozen=True, slots=True)
class GeometryReadback:
    scope: GeometryScope
    # 坐标系由采集入口独立核实。连接点已含图页旋转和镜像，不再应用器件变换。
    unit: Literal["mil", "10mil"]
    y_axis: Literal["up", "down"]
    response: dict[str, object]


@dataclass(frozen=True, slots=True)
class PinPoint:
    pin_id: str
    number: str | None
    derived_mil: Point | None
    observed_mil: Point | None
    state: Literal["UNRESOLVED", "DERIVED", "LIVE_API", "AGREED", "CONFLICT"]

    @property
    def confirmed_mil(self) -> Point | None:
        return self.observed_mil if self.state in ("LIVE_API", "AGREED") else None


def _number(value: object) -> Decimal:
    if type(value) not in (int, float):
        raise ValueError("引脚几何缺少有限数值")
    number = Decimal(str(value))
    if not number.is_finite() or not math.isfinite(float(number)):
        raise ValueError("引脚几何数值越界")
    return number


def _pair(x: Decimal, y: Decimal) -> Point:
    result = float(x), float(y)
    if not all(math.isfinite(n) for n in result):
        raise ValueError("引脚坐标换算越界")
    return result


def _xy(row: Atom) -> tuple[Decimal, Decimal]:
    axis = row.data.get("yAxisDirection", "down")
    if axis not in ("up", "down"):
        raise ValueError("引脚坐标方向不明")
    return _number(row.data.get("x")) * 10, _number(row.data.get("y")) * (
        10 if axis == "up" else -10
    )


def _candidate(component: Atom, pin: Atom) -> Point | None:
    if component.data.get("isMirror") is not False:
        return None
    if any(key not in row.data for row in (component, pin) for key in ("x", "y")):
        return None
    if "rotation" not in component.data:
        return None
    angle = _number(component.data["rotation"])
    if abs(angle) > 360 or angle % 90:
        return None
    x, y = _xy(component)
    dx, dy = _xy(pin)
    for _ in range((int(angle) // 90) % 4):
        dx, dy = -dy, dx
    return _pair(x + dx, y + dy)


def _observed(
    readback: GeometryReadback, expected: GeometryScope, pin_numbers: dict[str, str | None]
) -> dict[str, Point]:
    if readback.scope != expected:
        raise ValueError("引脚几何身份或版本不符")
    if readback.unit not in ("mil", "10mil") or readback.y_axis not in ("up", "down"):
        raise ValueError("无法核实引脚单位或坐标轴")
    result = readback.response
    rows = result.get("value")
    if result.get("ok") is not True or not isinstance(rows, list):
        raise ValueError("CLI_BUSINESS_ERROR")
    scale = 10 if readback.unit == "10mil" else 1
    sign = 1 if readback.y_axis == "up" else -1
    values: dict[str, Point] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("引脚几何记录类型错误")
        key = row.get("pinId")
        if (
            not isinstance(key, str)
            or key not in pin_numbers
            or key in values
            or not pin_numbers[key]
            or row.get("pinNumber") != pin_numbers[key]
        ):
            raise ValueError("引脚身份、编号或唯一性不符")
        values[key] = _pair(_number(row.get("x")) * scale, _number(row.get("y")) * scale * sign)
    if values.keys() != pin_numbers.keys():
        raise ValueError("引脚几何读回覆盖不足")
    return values


def locate_pins(
    snapshot: SchematicSnapshot,
    *,
    project: str,
    binding: PinBinding,
    readback: GeometryReadback | None = None,
) -> tuple[PinPoint, ...]:
    """只为作用域、模板及编号可追溯的引脚出具位置证据。无独立读回时只给候选。"""
    part = binding.instance
    documents = {doc.uuid: doc for doc in snapshot.documents}
    sheet = next((s for s in snapshot.sheets if s.document.uuid == binding.page), None)
    owner = next((o for o in snapshot.owners if o.page == binding.page), None)
    symbol = documents.get(part.symbol or "")
    if (
        not project.strip()
        or not sheet
        or not owner
        or not owner.schematic
        or not owner.board
        or not sheet.document.version
        or not symbol
        or symbol.kind != "SYMBOL"
        or not symbol.version
        or binding.findings
        or not binding.pins
        or not part.part
        or not any(instance is part for instance in sheet.instances)
    ):
        raise ValueError("图页或符号绑定缺证")
    template = {
        r.local_id: r
        for r in symbol.records
        if r.kind == "PIN" and r.data.get("partId") == part.part
    }
    numbers = {pin.source.local_id: pin.number for pin in binding.pins}
    if (
        len(numbers) != len(binding.pins)
        or template.keys() != numbers.keys()
        or any(template[pin.source.local_id] is not pin.source for pin in binding.pins)
        or any(not n or count != 1 for n, count in Counter(numbers.values()).items())
    ):
        raise ValueError("符号引脚集合不唯一或不完整")
    expected = GeometryScope(
        project,
        owner.schematic,
        binding.page,
        sheet.document.version,
        part.source.local_id,
        symbol.uuid,
        symbol.version,
    )
    observed = _observed(readback, expected, numbers) if readback is not None else {}
    points = []
    for key in sorted(numbers):
        derived = _candidate(part.source, template[key])
        measured = observed.get(key)
        if measured is None:
            state: Literal["UNRESOLVED", "DERIVED", "LIVE_API", "AGREED", "CONFLICT"] = (
                "UNRESOLVED" if derived is None else "DERIVED"
            )
        elif derived is None:
            state = "LIVE_API"
        else:
            state = "AGREED" if derived == measured else "CONFLICT"
        points.append(PinPoint(key, numbers[key], derived, measured, state))
    return tuple(points)
