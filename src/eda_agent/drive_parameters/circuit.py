"""识别一组明确指派的差分通道。不按器件顺序、位号前缀或网名推测电源和正负极性。"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from pathlib import Path

from eda_agent.material_audit import _inventory
from eda_agent.material_values import value_key
from eda_agent.safe_executor.historical_source import BoardRead, _meta

from .model import Channel, Review, Row


class Circuit:
    def __init__(self, path: Path | BoardRead):
        source = BoardRead(path) if isinstance(path, Path) else path
        # 物料、引脚来自同一快照，参数核对结束时仍独立复核磁盘摘要。
        self.identity, self.parts = _inventory(source, [])
        snap, board = source.snapshot, source.board
        self.pins = board["logical_pins"]
        self.nets = {p["des"]: p["pin_nets"] for p in board["components"]}
        self.by_net: dict[str, set[str]] = defaultdict(set)
        for pin, evidence in self.pins.items():
            self.by_net[evidence["net"]].add(pin)
        self.devices = {
            d.uuid: _meta(d).get("attributes") or {} for d in snap.documents if d.kind == "DEVICE"
        }
        self.symbols = {d.uuid: d for d in snap.documents if d.kind == "SYMBOL"}

    def _part(self, ref: str) -> Row:
        if ref not in self.parts:
            raise Review("MISSING_COMPONENT", ref)
        p = self.parts[ref]
        if p["assembly"] != "fitted":
            raise Review("NOT_FITTED", ref)
        if any(
            i not in ("MISSING_MATERIAL", "UNVERIFIED_SUPPLIER", "UNVERIFIED_SUPPLIER_PART")
            for i in p["issues"]
        ):
            raise Review("PART_CONFLICT", f"{ref}: {p['issues']}")
        return self.devices.get(p["device_uuid"], {})

    def _net(self, pin: str, detail: Row) -> str:
        ref, sep, num = pin.rpartition(".")
        if not sep or not num or not ref:
            raise Review("INVALID_INPUT", f"指定物理引脚 位号.脚号: {pin}")
        self._part(ref)
        ev = self.pins.get(pin)
        if not ev or ev["conflict"] or not ev["net"]:
            raise Review("CONNECTION_MISMATCH", pin)
        detail["endpoints"][pin] = ev["net"]
        return str(ev["net"])

    def _unit(self, token: str, detail: Row) -> tuple[str, str, str, str, str]:
        ref, sep, unit = token.rpartition(":")
        if not sep or not ref or not unit:
            raise Review("INVALID_INPUT", f"指定符号单元 位号:通道: {token}")
        device = self._part(ref)
        symbol = self.symbols.get(str(device.get("Symbol", "")))
        if not symbol:
            raise Review("MISSING_SYMBOL", ref)
        attrs: dict[str, dict[str, str]] = defaultdict(dict)
        for a in symbol.records:
            if (
                not a.deleted
                and a.kind == "ATTR"
                and a.data.get("key") in ("Pin Name", "Pin Number")
            ):
                pin = attrs[str(a.data["parentId"])]
                key = str(a.data["key"])
                value = str(a.data.get("value") or "").strip()
                if pin.setdefault(key, value) != value:
                    raise Review("PIN_ROLE_UNRESOLVED", f"{token} 引脚属性冲突")

        def resolve(*aliases: str) -> str:
            pins = [p.get("Pin Number") for p in attrs.values() if p.get("Pin Name") in aliases]
            if len(pins) != 1 or not pins[0]:
                raise Review("PIN_ROLE_UNRESOLVED", f"{token} {aliases}")
            return self._net(f"{ref}.{pins[0]}", detail)

        detail["devices"][ref] = self.parts[ref]["mpn"]
        return (
            resolve(f"+IN{unit}", f"IN{unit}+"),
            resolve(f"-IN{unit}", f"IN{unit}-"),
            resolve(f"OUT{unit}"),
            resolve("V+", "VCC", "VDD"),
            resolve("V-", "VSS", "GND"),
        )

    def _pair(self, ref: str, detail: Row) -> tuple[str, str]:
        if len(self.nets[ref]) != 2:
            raise Review("CONNECTION_MISMATCH", f"{ref} 需两个端子")
        a, b = (self._net(f"{ref}.{num}", detail) for num in self.nets[ref])
        if a == b:
            raise Review("CONNECTION_MISMATCH", f"{ref} 两端同网")
        return a, b

    def _resistor(self, ref: str, role: str, detail: Row) -> None:
        device = self._part(ref)
        value = self.parts[ref]["pcb_value"]
        if not value:
            raise Review("MISSING_VALUE", ref)
        unit, number = value_key(value)
        if unit != "Ω" or not re.search(r"[ΩRkKMG]", value) or number is None:
            raise Review("UNIT_AMBIGUOUS", f"{ref} {value}")
        ohm = float(number)
        if not math.isfinite(ohm) or ohm <= 0:
            raise Review("INVALID_RANGE", f"{ref} {value}")
        match = re.fullmatch(
            r"(?:±|\+/-)?\s*(\d+(?:\.\d+)?)\s*%", str(device.get("Tolerance", "")).strip()
        )
        tol = float(match[1]) if match else None
        if tol is not None and not 0 <= tol < 100:
            raise Review("INVALID_RANGE", f"{ref} Tolerance")
        if any(v["ref"] == ref for v in detail["resistors"].values()):
            raise Review("CONNECTION_MISMATCH", f"重复支路 {ref}")
        detail["resistors"][role] = dict(
            ref=ref, value=value, ohm=ohm, tolerance_pct=tol, mpn=self.parts[ref]["mpn"]
        )

    def _link(self, a: str, b: str, role: str, detail: Row) -> None:
        edges = [
            ref
            for ref, nets in self.nets.items()
            if len(nets) == 2 and set(nets.values()) == {a, b}
        ]
        if a == b or len(edges) != 1:
            raise Review("CONNECTION_MISMATCH", f"{role}: {a} ↔ {b} {edges}")
        self._pair(edges[0], detail)
        self._resistor(edges[0], role, detail)

    def trace(self, channel: Channel, detail: Row) -> None:
        positive, negative, out, vdd, gnd = self._unit(channel.amp, detail)
        divider, inv, mid, sv, sg = self._unit(channel.buffer, detail)
        hot = self._net(channel.shunt, detail)
        shunt = channel.shunt.rsplit(".", 1)[0]
        cold = next(net for net in self._pair(shunt, detail) if net != hot)
        if (
            (sv, sg, inv) != (vdd, gnd, mid)
            or len({positive, negative, out, vdd, gnd, divider, mid, hot}) != 8
            or cold in {positive, negative, out, vdd, divider, mid}
        ):
            raise Review("CONNECTION_MISMATCH", "参考缓冲、供电或采样节点错误")
        self._resistor(shunt, "shunt", detail)
        for a, b, k in [
            (hot, positive, "plus"),
            (cold, negative, "minus"),
            (out, negative, "feedback"),
            (mid, positive, "reference"),
            (vdd, divider, "top"),
            (divider, gnd, "bottom"),
        ]:
            self._link(a, b, k, detail)
        for node in (positive, negative, divider):
            if len(self.by_net[node]) != 3:
                raise Review("CONNECTION_MISMATCH", f"{node} 有额外支路")
        detail["rails"] = dict(supply=vdd, ground=gnd, shunt_return=cold)
        signal = self._net(channel.adc, detail) if channel.adc else None
        if channel.window:
            high, upper, fh, hv, hg = self._unit(channel.window[0], detail)
            lower, low, fl, lv, lg = self._unit(channel.window[1], detail)
            if (
                (hv, hg) != (vdd, gnd)
                or (lv, lg) != (vdd, gnd)
                or upper != lower
                or (signal and upper != signal)
            ):
                raise Review("CONNECTION_MISMATCH", "窗口比较器极性、供电或输入网络不一致")
            signal = upper
            forbidden = {vdd, gnd, divider, mid, positive, negative, hot, cold, out}
            if (
                len({high, low, signal}) != 3
                or {high, low} & forbidden
                or {fh, fl} & (forbidden | {signal, high, low})
            ):
                raise Review("CONNECTION_MISMATCH", "比较器输出或上下窗短接")

            def other(node: str) -> set[str]:
                return {
                    n
                    for pair in self.nets.values()
                    if len(pair) == 2 and node in pair.values()
                    for n in pair.values()
                    if n != node
                }

            hi_neighbors, lo_neighbors = other(high), other(low)
            common = hi_neighbors & lo_neighbors
            if (
                len(hi_neighbors) != 2
                or len(lo_neighbors) != 2
                or len(common) != 1
                or common & (forbidden | {signal, fh, fl})
            ):
                raise Review("CONNECTION_MISMATCH", "不能确认独立四电阻门限链")
            (center,) = common
            if len(self.by_net[center]) != 2:
                raise Review("CONNECTION_MISMATCH", f"{center} 有额外支路")
            for a, b, k in [
                (vdd, high, "high"),
                (high, center, "upper"),
                (center, low, "lower"),
                (low, gnd, "low"),
            ]:
                self._link(a, b, k, detail)
        if signal and signal != out:
            self._link(out, signal, "series", detail)
