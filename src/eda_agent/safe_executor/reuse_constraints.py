"""历史图页逐路映射。端口、供电范围、取样端与保护网各自保留证据。"""

from __future__ import annotations

import math
from typing import Any

Row = dict[str, Any]


def _name(value: Any) -> str:
    if not isinstance(value, str) or not value or not value.isprintable() or value != value.strip():
        raise ValueError("共享网、端口及工况标识须为无首尾空白的非空字符串")
    return value


def _nets(names: Any, available: set[str]) -> set[str]:
    if not isinstance(names, list):
        raise ValueError("网络清单须为网名数组，空数组表示不共享")
    normalized = {_name(n).upper() for n in names}
    if len(normalized) != len(names) or normalized - available:
        raise ValueError("网络清单有重复项或来源不明的网络，请逐一核对")
    return normalized


def shared_nets(data: Row, named: set[str], multi: bool) -> set[str]:
    """返回显式共享网或单页预览沿用的端口名，后者不授予连接权限。"""
    if "shared_nets" in data:
        return _nets(data["shared_nets"], named)
    # 没有任何宿主或其他通道时，仅保留旧版单页预览中的电源端口名称。
    # 真正跨通道或跨板合网均须显式指定，空列表也不会退回默认值。
    if multi or data.get("host_archive") or data.get("scan"):
        return set()
    return named & {"GND", "AGND", "DGND", "PGND", "3V3", "5V", "12V", "24V", "VCC", "VDD", "VBAT"}


def port_mapping(channel: Row, available: set[str]) -> dict[str, str]:
    if "port_map" in channel and "net_map" in channel:
        raise ValueError("port_map 与 net_map 不能同时指定")
    raw = channel.get("port_map", channel.get("net_map", {}))
    if not isinstance(raw, dict):
        raise ValueError("端口映射须为来源网到目标网的字典")
    result = {_name(k).upper(): _name(v) for k, v in raw.items()}
    if len(result) != len(raw) or result.keys() - available:
        raise ValueError("端口映射有重复项或未知来源网，请检查端口和大小写")
    return result


def _rails(raw: Any) -> Row:
    if not isinstance(raw, dict):
        raise ValueError("供电工况须按网络给出")
    rails: Row = {}
    for name, spec in raw.items():
        net = _name(name).upper()
        if (
            net in rails
            or not isinstance(spec, dict)
            or set(spec) != {"return_net", "min_v", "max_v", "evidence"}
        ):
            raise ValueError(f"{name} 供电工况重复或缺少 return_net、min_v、max_v、evidence")
        lo, hi = spec["min_v"], spec["max_v"]
        if (
            not all(type(v) in (int, float) and math.isfinite(v) for v in (lo, hi))
            or lo > hi
            or _name(spec["return_net"]).upper() == net
        ):
            raise ValueError(f"{name} 供电范围或回流网无效")
        _name(spec["evidence"])
        rails[net] = dict(spec)
    return rails


def checked_constraints(parts: list[Row], raw: Any) -> Row:
    """只允许在完整来源图页中能逐脚核实的取样起止点和保护网。"""
    if (
        not isinstance(raw, dict)
        or not raw
        or raw.keys() - {"rails", "protection_nets", "kelvin_pairs"}
    ):
        raise ValueError("历史约束支持 rails、protection_nets 和 kelvin_pairs")
    pins = {f"{c['source_designator']}.{p}": n.upper() for c in parts for p, n in c["pins"].items()}
    names = set(pins.values())
    rails = _rails(raw.get("rails", {}))
    for name, spec in rails.items():
        if name not in names or spec["return_net"].upper() not in names:
            raise ValueError(f"{name} 供电及回流网须在历史来源中有端点")
    protection = _nets(raw.get("protection_nets", []), names)
    pairs = raw.get("kelvin_pairs", [])
    if not isinstance(pairs, list) or not (protection or rails or pairs):
        raise ValueError("历史约束为空或取样端对格式无效")
    saved: list[Row] = []
    used: set[str] = set()
    for pair in pairs:
        if not isinstance(pair, dict):
            raise ValueError("取样端对格式无效")
        item: Row = {}
        for key in ("positive", "negative"):
            tap = pair.get(key)
            if not isinstance(tap, dict) or set(tap) != {"net", "source", "target"}:
                raise ValueError("取样两端须同时提供 net、source 和 target")
            net = _name(tap["net"]).upper()
            for k in ("source", "target"):
                pin = _name(tap[k])
                if pin in used or pins.get(pin) != net:
                    raise ValueError(f"{pin} 取样端点重复、缺失或网络不符")
                used.add(pin)
            item[key] = dict(tap)
        a, b = item["positive"], item["negative"]
        if (
            a["source"].rsplit(".", 1)[0] != b["source"].rsplit(".", 1)[0]
            or a["net"].upper() == b["net"].upper()
        ):
            raise ValueError("开尔文两端须从同一分流器的不同网络引出")
        saved.append(item)
    return dict(rails=rails, protection_nets=sorted(protection), kelvin_pairs=saved)


def channel_constraints(
    constraints: Row,
    refs: dict[str, str],
    nets: dict[str, str],
    targets: Row,
) -> Row:
    """旧板约束只随来源映射，不把工况记录或端点清单视为新板电气或铜面通过。"""
    mapped = []
    for pair in constraints.get("kelvin_pairs", []):
        item: Row = {}
        for key, tap in pair.items():
            points = {}
            for field in ("source", "target"):
                ref, pin = tap[field].rsplit(".", 1)
                points[field] = f"{refs[ref]}.{pin}"
            item[key] = dict(net=nets[tap["net"].upper()], **points)
        mapped.append(item)
    checks = []
    actual = _rails(targets)
    for name, required in constraints.get("rails", {}).items():
        rail = nets[name]
        ground = nets[required["return_net"].upper()]
        target = actual.get(rail.upper())
        if target and (
            target["return_net"].upper() != ground.upper()
            or target["min_v"] < required["min_v"]
            or target["max_v"] > required["max_v"]
        ):
            raise ValueError(f"{rail} 的目标电压或回流网与 {name} 历史约束冲突")
        checks.append(
            dict(
                source=name,
                net=rail,
                return_net=ground,
                required=required,
                target=target,
                status="RANGE_MATCH" if target else "UNKNOWN",
            )
        )
    return dict(
        kelvin_pairs=mapped,
        protection_nets=[nets[k] for k in constraints.get("protection_nets", [])],
        rail_checks=checks,
        verified=False,
    )


def review_mapping(
    channels: list[Row],
    shared: set[str],
    standalone: list[Row],
    targets: Row,
    explicit: bool,
) -> Row:
    """各通道同一来源网可以主动共用一个端口，不允许端口与私网撞名。"""
    seen: dict[str, tuple[str, str, bool]] = {}
    shared_targets: dict[str, str] = {}
    prefixes: set[str] = set()
    usage: dict[str, list[str]] = {}
    for ch in channels:
        prefix = _name(ch["prefix"])
        if prefix.upper() in prefixes:
            raise ValueError("通道前缀重复，不能确定各路私网")
        prefixes.add(prefix.upper())
        for src, dst in ch["net_map"].items():
            if src in shared and shared_targets.setdefault(src, dst) != dst:
                raise ValueError(f"{src} 已明确共享，不可映射到不同通道的独立网络")
            deliberate = (explicit and src in shared) or src in ch["port_map"]
            key = dst.upper()
            if key in seen and (not deliberate or seen[key] != (src, dst, True)):
                raise ValueError(f"{dst} 跨通道私网串接或不同来源端口意外合网")
            seen[key] = (src, dst, deliberate)
            if deliberate:
                usage.setdefault(dst, []).append(prefix)
    checked = {row["net"].upper() for ch in channels for row in ch["constraints"]["rail_checks"]}
    if _rails(targets).keys() - checked:
        raise ValueError("目标供电网缺少对应的历史约束，不能将相似网名当成电压证据")
    terminal_risks = [
        dict(
            source=p["net"],
            id=p.get("id"),
            targets=[ch["net_map"][p["net"].upper()] for ch in channels],
        )
        for p in standalone
        if p.get("net") and p["net"].upper() in channels[0]["net_map"]
    ]
    warnings = []
    if any(len(users) > 1 and net.upper() not in checked for net, users in usage.items()):
        warnings.append("共享端口已核对名称与通道，电气兼容性及各路回流仍须逐一核对")
    if any(ch["constraints"].get("protection_nets") for ch in channels):
        warnings.append("保护网仅映射引脚，触发极性、过流门限及关断路径须重新验证")
    if not explicit and shared:
        warnings.append("单路预览沿用默认端口名，接入宿主或多路共享须显式声明")
    if terminal_risks:
        warnings.append("独立板级焊盘不随器件派生，须逐个恢复端子并核对载流与连接")
    if any(c["status"] == "UNKNOWN" for ch in channels for c in ch["constraints"]["rail_checks"]):
        warnings.append("目标电压范围或回流资料缺失，请逐轨核对")
    return dict(
        explicit=explicit,
        shared_nets=sorted(shared) if explicit else [],
        mapped_ports=usage,
        standalone_pads=terminal_risks,
        warnings=warnings,
        verified=False,
    )
