"""案例 C 的目标读回检查。仅接受同一个已绑定工作副本的前后两次导出，不创建变更。"""

from collections.abc import Mapping
from dataclasses import dataclass

from eda_agent.eda_adapter.pcb import HostPcb, read_host_pcb
from eda_agent.eda_adapter.pin_geometry import GeometryReadback, Point, locate_pins
from eda_agent.eda_adapter.records import Atom
from eda_agent.eda_adapter.schematic import SchematicSnapshot, connected_vertices, inspect_schematic
from eda_agent.eda_adapter.symbols import PinBinding, device_matches

from .archive_inventory import _physical
from .readback import CheckKey, Observation, OnlineEvidence, Readback, readback_blockers

Key = tuple[str, str]


@dataclass(frozen=True, slots=True)
class ExpectedValue:
    uid: str
    before: str
    after: str


@dataclass(frozen=True, slots=True)
class EcoExpectation:
    copy_project: str
    board: str
    host: str
    baseline_design: str
    versions: tuple[tuple[str, str], ...]
    removed: frozenset[str]
    edits: tuple[ExpectedValue, ...]
    untouched: frozenset[str]
    # 共享和归属未确认的对象必须属于完全不变的保护集。
    protected: frozenset[str]
    # 显式列出需要清理的图页及其整条导线，不按网络名批量删除。
    cleared_wires: frozenset[Key]
    disclosed_dangling: frozenset[Key]
    preexisting: frozenset[str]


@dataclass(frozen=True, slots=True)
class EcoFacts:
    project: str
    diff_id: str
    left_design: str
    right_design: str
    status: Readback
    online: OnlineEvidence
    observations: tuple[Observation, ...]
    dangling: frozenset[Key]
    preexisting: frozenset[str]
    resolved_without_approval: frozenset[str]
    synchronized: bool
    residual_objects: frozenset[Key]


def _inspect(
    snapshot: SchematicSnapshot, plan: EcoExpectation
) -> tuple[HostPcb, dict[str, PinBinding]]:
    versions = {doc.uuid: doc.version for doc in snapshot.documents}
    version = versions.get(plan.host)
    if not version or not all(versions.values()):
        raise ValueError("缺少文档版本")
    pcb = read_host_pcb(snapshot, board=plan.board, primary_pcb=plan.host, expected_version=version)
    physical = _physical(snapshot, plan.board)
    if pcb.findings or physical.keys() != {part.uid for part in pcb.components}:
        raise ValueError("宿主板与原理图元件未同步或身份未核实")
    docs = {doc.uuid: doc for doc in snapshot.documents}
    for part in pcb.components:
        if not part.uid or not part.designator:
            raise ValueError("器件标识缺失")
        bound = physical[part.uid]
        attrs = {a.data.get("key"): a.data.get("value") for a in bound.instance.attributes}
        if (
            bound.instance.designator != part.designator
            or not device_matches(
                docs.get(part.device or ""), symbol=bound.instance.symbol, footprint=part.footprint
            )
            or attrs.get("Device") != part.device
            or attrs.get("Footprint") != part.footprint
            or {p.number for p in bound.pins} != {p.number for p in part.pad_nets}
        ):
            raise ValueError("图页与主板器件引用不符")
    return pcb, physical


def _index(snapshot: SchematicSnapshot) -> dict[Key, Atom]:
    return {
        (doc.uuid, row.local_id): row
        for doc in snapshot.documents
        for row in (doc.head, *doc.records)
    }


def _contact_points(
    snapshot: SchematicSnapshot,
    plan: EcoExpectation,
    physical: dict[str, PinBinding],
    pcb: HostPcb,
    geometry: Mapping[str, GeometryReadback],
) -> dict[str, list[tuple[str, Point, str | None]]]:
    pages = {page for page, _ in plan.cleared_wires}
    points: dict[str, list[tuple[str, Point, str | None]]] = {}
    for part in pcb.components:
        uid = part.uid
        if not uid or physical[uid].page not in pages:
            continue
        if uid not in geometry:
            raise ValueError("清理范围缺少引脚读回")
        binding = physical[uid]
        for pin in locate_pins(
            snapshot, project=plan.copy_project, binding=binding, readback=geometry[uid]
        ):
            nets = {pad.net for pad in part.pad_nets if pad.number == pin.number}
            if pin.confirmed_mil is None or len(nets) != 1 or None in nets:
                raise ValueError("引脚位置或焊盘网络缺证")
            points.setdefault(binding.page, []).append((uid, pin.confirmed_mil, nets.pop()))
    return points


def _expectations(
    snapshot: SchematicSnapshot, plan: EcoExpectation, geometry: Mapping[str, GeometryReadback]
) -> tuple[frozenset[CheckKey], set[Key], dict[Key, ExpectedValue]]:
    pcb, physical = _inspect(snapshot, plan)
    versions = dict(plan.versions)
    if (
        not plan.copy_project.strip()
        or not plan.board.strip()
        or not plan.host.strip()
        or snapshot.design_digest != plan.baseline_design
        or len(versions) != len(plan.versions)
        or versions != {doc.uuid: doc.version for doc in snapshot.documents}
    ):
        raise ValueError("ECO 基线不符")
    edited = {item.uid: item for item in plan.edits}
    if (
        not (plan.removed or edited)
        or len(edited) != len(plan.edits)
        or plan.removed & edited.keys()
        or plan.untouched & (plan.removed | edited.keys())
        or not plan.protected <= plan.untouched
        or plan.untouched | plan.removed | edited.keys() != physical.keys()
    ):
        raise ValueError("变更和保护范围不守恒")
    if plan.cleared_wires and not plan.removed:
        raise ValueError("单纯改值不得清理导线")
    deleted: set[Key] = set()
    changes: dict[Key, ExpectedValue] = {}
    required: set[CheckKey] = set()
    for part in pcb.components:
        uid = part.uid
        if not uid:
            raise ValueError("器件标识缺失")
        binding = physical[uid]
        instance = binding.instance
        action = "remove" if uid in plan.removed else "value" if uid in edited else "protect"
        required.add(
            CheckKey(action, binding.page, "INSTANCE", instance.source.local_id, "attributes")
        )
        required.add(
            CheckKey(action, plan.host, "COMPONENT", part.source.local_id, "footprint_and_pads")
        )
        if uid in plan.removed:
            deleted.update(
                (binding.page, r.local_id) for r in (instance.source, *instance.attributes)
            )
            deleted.update((plan.host, r.local_id) for r in (part.source, *part.attributes))
            deleted.update((plan.host, pad.source.local_id) for pad in part.pad_nets)
        if uid in edited:
            change = edited[uid]
            if (
                not change.before.strip()
                or not change.after.strip()
                or change.before == change.after
            ):
                raise ValueError("参数预期无效")
            for doc, attrs in ((binding.page, instance.attributes), (plan.host, part.attributes)):
                values = [row for row in attrs if row.data.get("key") == "Value"]
                if not values and doc == plan.host:
                    continue
                if len(values) != 1 or values[0].data.get("value") != change.before:
                    raise ValueError("原参数缺证或与修改前值不一致")
                changes[doc, values[0].local_id] = change
    pages = {owner.page for owner in snapshot.owners if owner.board == plan.board}
    groups = {
        (sheet.document.uuid, g.source.local_id): g
        for sheet in snapshot.sheets
        if sheet.document.uuid in pages
        for g in sheet.groups
        if g.source.kind == "WIRE"
    }
    points = _contact_points(snapshot, plan, physical, pcb, geometry)
    for key in plan.cleared_wires:
        if key not in groups:
            raise ValueError("待清理导线的作用域错误")
        group = groups[key]
        vertices = connected_vertices(group.segments)
        attached = False
        for uid, point, net in points.get(key[0], []):
            if point not in vertices:
                if any(segment.contains(point) for segment in group.segments):
                    raise ValueError("导线中部存在未核实的引脚接触")
                continue
            if uid not in plan.removed:
                raise ValueError("清理导线触及保留元件")
            if not net or group.net not in (None, "", net):
                raise ValueError("待清理导线与焊盘网络不符")
            attached = True
        if not attached:
            raise ValueError("待清理导线与删除范围无可核实连接")
        deleted.add(key)
        deleted.update((key[0], s.source.local_id) for s in group.segments)
        deleted.update((key[0], a.local_id) for a in group.attributes)
        required.add(CheckKey("remove", key[0], "WIRE", key[1], "segments_and_labels"))
    return frozenset(required), deleted, changes


def eco_expectations(
    payload: bytes,
    plan: EcoExpectation,
    *,
    max_bytes: int,
    geometry: Mapping[str, GeometryReadback],
) -> frozenset[CheckKey]:
    """从修改前范围生成必核项。检查项独立于差异报告。"""
    return _expectations(inspect_schematic(payload, max_bytes=max_bytes), plan, geometry)[0]


def eco_blockers(
    before: bytes,
    reopened: bytes,
    *,
    max_bytes: int,
    plan: EcoExpectation,
    facts: EcoFacts,
    geometry: Mapping[str, GeometryReadback],
) -> frozenset[str]:
    """只核验批准清单的必要条件，不把跨版本报告或可分析的变更当作执行授权。"""
    left = inspect_schematic(before, max_bytes=max_bytes)
    required, deleted, changes = _expectations(left, plan, geometry)
    errors = set(
        readback_blockers(
            required=required, actual=facts.observations, facts=facts.status, online=facts.online
        )
    )
    if (
        not facts.diff_id.strip()
        or facts.project != plan.copy_project
        or facts.left_design != plan.baseline_design
        or facts.synchronized is not True
    ):
        errors.add("副本、报告或同步证据不符")
    if facts.residual_objects:
        errors.add("差异报告存在清理残留")
    if facts.dangling != plan.disclosed_dangling:
        errors.add("悬空端点与披露范围不符")
    if facts.preexisting != plan.preexisting or facts.resolved_without_approval:
        errors.add("既有问题缺报或未经批准修复")
    right = inspect_schematic(reopened, max_bytes=max_bytes)
    if facts.right_design != right.design_digest:
        errors.add("重开内容与报告不一致")
    try:
        _inspect(right, plan)
    except ValueError:
        errors.add("重开后同步或身份未核实")
    previous, observed = _index(left), _index(right)
    if deleted & observed.keys():
        errors.add("批准删除范围仍有残留")
    remaining = previous.keys() - deleted
    if observed.keys() - remaining - deleted:
        errors.add("计划外新增对象")
    if remaining - observed.keys():
        errors.add("计划外删除对象")
    for key in remaining & observed.keys():
        old, new = previous[key], observed[key]
        if key in changes:
            if (
                old.value_context is None
                or old.value_context != new.value_context
                or new.data.get("value") != changes[key].after
            ):
                errors.add("参数读回不符或属性上下文漂移")
        elif old.content_hash != new.content_hash:
            errors.add("非目标对象、封装或网络漂移")
    return frozenset(errors)
