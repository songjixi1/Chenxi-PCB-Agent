"""比较两次主板实读中的布线图元。接收本地工程、导出归档和单板原生文档。"""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any

from eda_agent.eda_adapter.host_scope import host_pcbs
from eda_agent.eda_adapter.records import Atom, Document, read_documents

from .historical_source import _archive_host, folder_snapshot

Row = dict[str, Any]
# mil。对齐原生坐标，消去重新序列化产生的浮点尾数，不能用元件位姿容差比较细走线。
_SCALE = 1_000_000
_POINT_KEYS = ("startX", "startY", "endX", "endY")
_KINDS = (
    "LINE",
    "ARC",
    "VIA",
    "TEARDROP",
    "FILL",
    "POUR",
    "POURED",
    "REGION",
    "POLY",
)
_Group = tuple[str, str, str]
_Event = tuple[int, int, int, int, int]


def _document(path: Path) -> Document:
    suffix = path.suffix.lower()
    if suffix == ".eprj3":
        docs = folder_snapshot(path).documents
    elif suffix in {".epro2", ".zip"}:
        docs = _archive_host(path).documents
    elif suffix in {".epcb2", ".txt"}:
        docs = read_documents(
            path.read_bytes().replace(b"\r\n", b"\n"), exported=True, split_library=True
        )
    else:
        raise ValueError("走线比对需要 .eprj3、.epro2、.epcb2 或原生 PCB 文档 .txt")
    boards = host_pcbs(docs)
    if len(boards) != 1:
        raise ValueError("缺少唯一的宿主主板，不能比较走线")
    return boards[0]


def _normal(value: Any) -> Any:
    if isinstance(value, float):
        rounded = round(round(value, 9), 6)
        return int(rounded) if rounded.is_integer() else rounded
    if isinstance(value, list):
        return [_normal(v) for v in value]
    if isinstance(value, dict):
        return {k: _normal(v) for k, v in value.items()}
    return value


def _signature(value: Row) -> str:
    raw = json.dumps(_normal(value), sort_keys=True, allow_nan=False, separators=(",", ":"))
    return sha256(raw.encode("utf-8")).hexdigest()


def _number(v: Any) -> int:
    if type(v) not in (float, int) or not math.isfinite(v):
        raise ValueError("缺失有效的走线尺寸或坐标")
    return int(round(round(v, 9) * _SCALE))


@dataclass
class _Routes:
    uuid: str
    counts: Counter[str] = field(default_factory=Counter)
    events: dict[_Group, Counter[_Event]] = field(default_factory=lambda: defaultdict(Counter))
    shapes: dict[_Group, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))
    line_ids: set[str] = field(default_factory=set)
    invalid: list[Row] = field(default_factory=list)
    rounded: int = 0
    max_rounding_mil: float = 0.0
    view_warnings: list[Row] = field(default_factory=list)

    def add_line(self, atom: Atom, row: Row) -> None:
        x, y, u, v = (_number(row.pop(k)) for k in _POINT_KEYS)
        net, layer = str(row.get("netName", "")), row.get("layerId")
        if type(layer) is not int or _number(row.get("width")) <= 0 or (x, y) == (u, v):
            raise ValueError(f"直线 {atom.local_id} 的层、线宽或长度无效")
        if (x, y) > (u, v):
            x, y, u, v = u, v, x, y
        # 方向约分 + 截距唯一标识支撑直线。在同一支撑线上做覆盖次数的差分，
        # 中间分点正负抵消；重叠旧线、重复次数迁移、缺口及不同线宽不会被并集吞掉。
        factor = math.gcd(u - x, v - y)
        dx, dy = (u - x) // factor, (v - y) // factor
        offset = dx * y - dy * x
        width = _number(row.pop("width"))
        group = (net, str(layer), f"{width}:{_signature(row)}")
        events = self.events[group]
        events[dx, dy, offset, x, y] += 1
        events[dx, dy, offset, u, v] -= 1
        self.line_ids.add(atom.local_id)


def _check_teardrop(atom: Atom, row: Row, refs: dict[str, Atom], routes: _Routes) -> None:
    """元件焊盘可能用复合 ID。保留该引用，并核对直接指向的线、过孔网络及层。"""
    ids = row.get("refs")
    if not isinstance(ids, list) or not ids:
        routes.invalid.append(dict(id=atom.local_id, reason="泪滴缺少引用"))
        return
    targets = [refs.get(str(key)) for key in ids]
    bound = [v for v in targets if v and v.kind in ("LINE", "ARC", "VIA", "PAD")]
    if not any(v.kind in ("LINE", "ARC") for v in bound):
        routes.invalid.append(dict(id=atom.local_id, reason="泪滴没有可定位的走线"))
    for target in bound:
        if (
            target.data.get("netName") != row.get("netName")
            or target.kind in ("LINE", "ARC")
            and target.data.get("layerId") != row.get("layerId")
        ):
            routes.invalid.append(dict(id=atom.local_id, reason="泪滴引用的网络或层不符"))
    # 将直接引用的类型一起纳入比对。保留 ID 可检出引用到另一条同网走线的错接。
    row["refKinds"] = [v.kind if v else None for v in targets]


def _shape(atom: Atom) -> Row:
    row: Row = dict(atom.data)
    row.pop("zIndex", None)
    if atom.kind in ("POLY", "FILL"):
        for name in ("specialColor", "partitionId", "preNet"):
            if row.get(name) in (None, ""):
                row.pop(name, None)
        if atom.kind == "FILL" and row.get("refs") in (None, [], [None]):
            row.pop("refs", None)
    if atom.kind in ("FILL", "POUR") and len(row.get("path") or []) == 1:
        ring = row["path"][0]
        # 单闭环无孔的纯直线区域，换向或轮换起点不影响铜形。多环和圆弧仍严格核对。
        if (
            isinstance(ring, list)
            and len(ring) >= 9
            and ring[2] == "L"
            and ring[:2] == ring[-2:]
            and len(ring) % 2 == 1
            and all(type(x) in (int, float) for x in ring[3:])
        ):
            flat = ring[:2] + ring[3:-2]
            points = list(zip(flat[::2], flat[1::2], strict=True))
            at = points.index(min(points))
            cycle = points[at:] + points[:at]
            ordered = min(cycle, cycle[:1] + cycle[:0:-1])
            row["path"] = [[v for pair in ordered for v in pair]]
    return row


def _align(value: Any, observed: Any, routes: _Routes) -> Any:
    if isinstance(value, list) and isinstance(observed, list) and len(value) == len(observed):
        return [_align(v, w, routes) for v, w in zip(value, observed, strict=True)]
    if type(value) in (int, float) and type(observed) in (int, float) and value != observed:
        delta = abs(_number(value) - _number(observed))
        # 原生窗口常只给四位小数，归档保留五位；只接受恰好落在视图栅格的半格误差。
        if delta <= 50 and _number(observed) % 100 == 0:
            routes.rounded += 1
            routes.max_rounding_mil = max(routes.max_rounding_mil, delta / _SCALE)
            return observed
    return value


def _paired_view(
    atom: Atom,
    row: Row,
    reference: Atom,
    source: dict[str, Atom],
    window: dict[str, Atom],
    routes: _Routes,
    *,
    is_window: bool,
) -> None:
    """只对已按身份配对的窗口读数消除数值序列化差异，保留下列不等字段作警告。"""
    other = _shape(reference)
    for key in (*_POINT_KEYS, "width", "centerX", "centerY", "holeDiameter", "viaDiameter", "path"):
        if key in row and key in other and atom.kind != "POURED":
            row[key] = _align(row[key], other[key], routes)
    if not is_window:
        return
    if (
        atom.kind == "POLY"
        and row.get("layerId") == 11
        and row.get("polyType") == "BOARD_OUTLINE"
        and other.get("polyType") == "NORMAL"
    ):
        routes.view_warnings.append(dict(kind="POLY", id=atom.local_id, field="polyType"))
        row["polyType"] = other["polyType"]
    if (
        atom.kind == "POUR"
        and row.get("width") != other.get("width")
        and (row.get("pourType") or {}).get("pourType") == "SOLID"
    ):
        # 实心铜区视图有时返回默认边界线宽。须有同 ID 的完整实铺数据逐项相符。
        pair = json.dumps(["POURED", atom.local_id], separators=(",", ":"))
        if (
            pair in source
            and pair in window
            and source[pair].kind == window[pair].kind == "POURED"
            and source[pair].data.get("pourFill")
            and _signature(_shape(source[pair])) == _signature(_shape(window[pair]))
        ):
            routes.view_warnings.append(
                dict(
                    kind="POUR",
                    id=atom.local_id,
                    field="width",
                    saved=row.get("width"),
                    window=other.get("width"),
                    filled_paths_equal=True,
                )
            )
            row["width"] = other["width"]


def _read(doc: Document, view: Document | None = None, *, is_window: bool = False) -> _Routes:
    routes = _Routes(doc.uuid)
    refs = {v.local_id: v for v in doc.records}
    window = {v.local_id: v for v in view.records} if view else {}
    for atom in doc.records:
        kind = atom.kind
        if kind not in _KINDS:
            continue
        row = _shape(atom)
        peer = window.get(atom.local_id)
        if peer and peer.kind == kind:
            _paired_view(atom, row, peer, refs, window, routes, is_window=is_window)
        routes.counts[kind] += 1
        if kind == "LINE":
            routes.add_line(atom, row)
            continue
        if kind == "TEARDROP":
            _check_teardrop(atom, row, refs, routes)
        if kind in ("POUR", "POURED"):
            row["_id"] = atom.local_id  # 绑定铺铜规则和实铺区域，防止交换参考网络。
        group = (kind, str(row.get("netName", "")), str(row.get("layerId", "")))
        routes.shapes[group][_signature(row)] += 1
    return routes


def route_evidence(path: Path) -> Row:
    """改版前只读一次，先确认基线可用于后续走线等价核验。"""
    try:
        routes = _read(_document(path))
    except (OSError, ValueError, KeyError, TypeError, OverflowError, AttributeError) as exc:
        return dict(checked=False, passed=False, reason=f"走线证据无效：{exc}")
    result: Row = dict(
        checked=True,
        passed=not routes.invalid,
        pcb_doc_uuid=routes.uuid,
        counts=dict(routes.counts),
    )
    if routes.invalid:
        first = routes.invalid[0]
        result.update(
            invalid=routes.invalid[:20],
            reason=f"走线证据无效：{first['id']} {first['reason']}",
        )
    return result


def compare_routes(expected: Path, actual: Path) -> Row:
    """只读。预期可取自计划目标或已核验的内存快照，实际可取自盘或重开归档。

    对直线比较网、层、线宽、锁定等属性及每点的覆盖次数。其余图元保守地按
    字段和数量比对，不将重绘弧线、泪滴或重算铺铜视作等价。不能替代网表及 DRC。
    """
    try:
        first, second = _document(expected), _document(actual)
        ext_a, ext_b = expected.suffix.lower(), actual.suffix.lower()
        # 客户端也可能将个别图元按视图精度回写到磁盘。只在不同来源、同 ID、
        # 同类型间容忍四位小数与更高精度的取整，并公开数量和最大误差。
        a = _read(first, second if ext_a != ext_b else None, is_window=ext_b == ".txt")
        b = _read(second, first if ext_a != ext_b else None, is_window=ext_a == ".txt")
    except (OSError, ValueError, KeyError, TypeError, OverflowError, AttributeError) as exc:
        return dict(checked=False, passed=False, reason=f"走线证据无效：{exc}")
    if a.uuid != b.uuid:
        return dict(checked=False, passed=False, reason="前后 PCB 文档身份不符")
    changed: list[Row] = []
    for group in sorted(a.events.keys() | b.events.keys()):
        left, right = a.events[group], b.events[group]
        if left == right:
            continue
        net, layer, tag = group
        points = sorted(
            (k[3] / _SCALE, k[4] / _SCALE)
            for k in left.keys() | right.keys()
            if left[k] != right[k]
        )
        changed.append(
            dict(
                kind="LINE",
                net=net,
                layer=layer,
                width_mil=int(tag.split(":")[0]) / _SCALE,
                changed_endpoints=len(points),
                examples_mil=points[:4],
            )
        )
    for key in sorted(a.shapes.keys() | b.shapes.keys()):
        old, new = a.shapes[key], b.shapes[key]
        if old != new:
            kind, net, layer = key
            changed.append(
                dict(
                    kind=kind,
                    net=net,
                    layer=layer,
                    missing=(old - new).total(),
                    extra=(new - old).total(),
                )
            )
    return dict(
        checked=True,
        passed=not (changed or a.invalid or b.invalid),
        pcb_doc_uuid=a.uuid,
        expected_counts=dict(a.counts),
        actual_counts=dict(b.counts),
        removed_line_ids=len(a.line_ids - b.line_ids),
        added_line_ids=len(b.line_ids - a.line_ids),
        changed_groups=len(changed),
        differences=changed[:30],
        invalid_expected=a.invalid[:20],
        invalid_actual=b.invalid[:20],
        view_rounding_count=a.rounded + b.rounded,
        max_view_rounding_mil=max(a.max_rounding_mil, b.max_rounding_mil),
        view_warnings=a.view_warnings + b.view_warnings,
        precision_mil=1 / _SCALE,
    )
