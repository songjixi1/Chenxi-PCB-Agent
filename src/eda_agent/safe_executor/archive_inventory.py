"""从一次独立导出的归档与同快照读回建立案例 A 核验清单。"""

from collections.abc import Mapping

from eda_agent.eda_adapter.pcb import HostPcb, read_host_pcb
from eda_agent.eda_adapter.routing import inspect_routing, prohibited_boxes
from eda_agent.eda_adapter.schematic import SchematicSnapshot, inspect_schematic
from eda_agent.eda_adapter.symbols import PinBinding, bind_pins, device_matches, symbol_roles

from .binding import Inventory, Member
from .guards import Scope
from .move_preflight import LiveState, Placement


def _physical(
    snapshot: SchematicSnapshot,
    board: str,
    effective: Mapping[str, str] | None = None,
    *,
    local_flags: frozenset[int] = frozenset(),
) -> dict[str, PinBinding]:
    if any(owner.findings for owner in snapshot.owners):
        raise ValueError("图页归属未核实")
    pages = {owner.page for owner in snapshot.owners if owner.board == board}
    # 在线导出的空属性仅在双网表已核实实例引用时允许，后续仍须对齐库默认值。
    allowed = set()
    for pin in bind_pins(snapshot):
        part = pin.instance
        if effective and part.uid in effective and pin.page in pages:
            for attr in part.attributes:
                if (
                    attr.data.get("key") in ("Footprint", "Channel ID", "Group ID", "Reuse Block")
                    and attr.data.get("value", False) is None
                ):
                    allowed.add(attr.line)
    for sheet in snapshot.sheets:
        if sheet.document.uuid in pages and any(
            f.code != "ATTRIBUTE_VALUE_UNKNOWN" or not f.lines or not set(f.lines) <= allowed
            for f in sheet.findings
        ):
            raise ValueError("图页存在未解决的身份或连线问题")
    roles = symbol_roles(snapshot)
    physical = {}
    for binding in bind_pins(snapshot):
        if binding.page not in pages:
            continue
        instance = binding.instance
        role = roles.get(instance.symbol or "")
        if role == "SHEET_SYMBOL":
            # A title block has a library device but no physical part or pins.
            if (
                instance.uid
                or instance.designator
                or binding.pins
                or any(a.data.get("key") == "Footprint" for a in instance.attributes)
                or [f.code for f in binding.findings] != ["PART_PINS_MISSING"]
            ):
                raise ValueError("图框符号与物理器件身份冲突")
            continue
        if role in ("NETFLAG", "NETPORT", "NONEELEC_SYMBOL"):
            # 仅本地布局会独立核实库网标的非物理身份、唯一引脚和有效网名。
            if role in ("NETFLAG", "NETPORT") and instance.source.line in local_flags:
                continue
            # 非物理图元及其网络属性仍计入完整作用域清单与内容摘要。
            if any(r.data.get("key") in ("Device", "Footprint") for r in instance.attributes):
                raise ValueError("符号角色与物理器件引用冲突")
            continue
        if role != "PART" or binding.findings or not instance.uid or instance.uid in physical:
            raise ValueError("符号角色、引脚或多单元身份未核实")
        physical[instance.uid] = binding
    return physical


def _collect(
    snapshot: SchematicSnapshot,
    *,
    project: str,
    board: str,
    primary: str,
    version: str,
    current: Mapping[str, LiveState],
    effective: Mapping[str, str] | None = None,
) -> tuple[Inventory, HostPcb]:
    host = read_host_pcb(snapshot, board=board, primary_pcb=primary, expected_version=version)
    if host.findings:
        raise ValueError("宿主板元件证据不完整")
    routing = inspect_routing(host)
    if routing.findings:
        raise ValueError("布线证据不完整")
    if routing.tracks or routing.vias or routing.teardrops or routing.copper:
        raise ValueError("宿主板存在走线或过孔")
    if routing.regions:
        prohibited_boxes(host)
    physical = _physical(snapshot, board, effective)
    if set(physical) != {p.uid for p in host.components} or current.keys() != physical.keys():
        raise ValueError("图页、宿主板与读回的物理实体不一致")
    documents = {doc.uuid: doc for doc in snapshot.documents}
    members = []
    indexed: set[tuple[str, str]] = set()
    for part in host.components:
        if (
            not part.uid
            or not part.side
            or not part.footprint
            or not part.designator
            or not part.device
        ):
            raise ValueError("封装身份不完整")
        binding = physical[part.uid]
        instance = binding.instance
        attrs = {a.data.get("key"): a.data.get("value") for a in instance.attributes}
        if effective is not None:
            refs = [r for r in instance.attributes if r.data.get("key") == "Footprint"]
            if len(refs) != 1 or effective.get(part.uid) != part.footprint:
                raise ValueError("实例封装引用未唯一核实")
            if refs[0].data.get("value", False) is None:
                attrs["Footprint"] = effective[part.uid]
        if (
            instance.designator != part.designator
            or attrs.get("Device") != part.device
            or attrs.get("Footprint") != part.footprint
            or not device_matches(
                documents.get(part.device), symbol=instance.symbol, footprint=part.footprint
            )
            or {p.number for p in binding.pins} != {p.number for p in part.pad_nets}
        ):
            raise ValueError("器件、符号、封装或引脚编号不一致")
        state = current[part.uid]
        origin = Placement(part.x_mil, part.y_mil, part.side, part.angle)
        if (
            not state.placement.valid()
            or state.placement != origin
            or state.locked is not part.locked
            or state.routed is not False
        ):
            raise ValueError("归档与读回不一致或证据不足")
        indexed.update(((binding.page, instance.source.local_id), (primary, part.source.local_id)))
        members.append(
            Member(
                part.uid,
                binding.page,
                instance.source.local_id,
                part.source.local_id,
                part.device,
                part.footprint,
                state,
            )
        )
    versions = []
    additional = set()
    for doc in snapshot.documents:
        if not doc.version:
            raise ValueError("DOCUMENT_VERSION_CONFLICT")
        versions.append((doc.uuid, doc.version))
        # 文档类型也必须一致。保留其他板卡和符号、焊盘、导线的独立作用域。
        additional.add(Scope(project, doc.uuid, "DOC_TYPE/" + doc.kind, doc.uuid))
        for row in doc.records:
            if (doc.uuid, row.local_id) in indexed:
                continue
            additional.add(Scope(project, doc.uuid, "ATOM/" + row.kind, row.local_id))
    result = Inventory(
        project,
        board,
        primary,
        "HOST_PCB",
        tuple(sorted(versions)),
        snapshot.design_digest,
        snapshot.archive_sha256,
        tuple(sorted(members, key=lambda m: m.uid)),
        frozenset(additional),
        True,
    )
    result.objects()
    return result, host


def inspect_inventory(
    payload: bytes,
    *,
    max_bytes: int,
    project: str,
    board: str,
    primary: str,
    version: str,
    current: Mapping[str, LiveState],
) -> Inventory:
    """独立重建源端或副本清单，不复用对端对象列表。"""
    snapshot = inspect_schematic(payload, max_bytes=max_bytes)
    inventory, _ = _collect(
        snapshot, project=project, board=board, primary=primary, version=version, current=current
    )
    return inventory
