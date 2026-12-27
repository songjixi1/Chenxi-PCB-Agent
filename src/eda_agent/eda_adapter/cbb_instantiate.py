"""脱源母版的确定性实例化。仅处理入参字节，不访问卡片记录的来源路径。"""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

from .board_ingest import _rot_pt, extract_generic_board_from_snapshot
from .cbb_archive import (
    _det_uuid,
    _extract_attr_uuid,
    module_symbol_identity,
    schematic_pin_connections,
    verify_pin_groups,
)
from .cbb_revision import _attrs, _device, _rewrite_cbb
from .pcb import PadNet, _number, _pad_net
from .records import Document
from .schematic import Finding, SchematicSnapshot

Row = dict[str, Any]


@dataclass(frozen=True, slots=True)
class InstantiatedCbb:
    """归档保存 CBB 定义，目标位姿只应用于同步产生的主板新成员。"""

    cbb_name: str
    cbb_uuid: str
    board_uuid: str
    sch_uuid: str
    page_uuid: str
    pcb_uuid: str
    module_symbol_uuid: str
    archive_bytes: bytes
    archive_sha256: str
    members: tuple[Row, ...]
    net_renames: dict[str, str]
    private_nets: tuple[str, ...]
    topology_only_nets: tuple[str, ...]


def _canonical(value: object) -> str:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value.strip() == value and value.isprintable()


def _network_map(
    card: Row,
    instance_id: str,
    ports: Mapping[str, str | None],
) -> dict[str, str]:
    boundary = {p["name"] for p in card["ports"]}
    private = set(card["private_nets"])
    anonymous = set(card["readback"]["topology_only_nets"])
    if (
        not isinstance(ports, Mapping)
        or ports.keys() != boundary
        or boundary & private
        or not anonymous <= private
    ):
        raise ValueError("须逐一指定全部外部端口，禁止覆盖私网或缺省映射")
    renames = {key: key if value is None else value for key, value in ports.items()}
    if any(
        not _text(name) or re.fullmatch(r"\$[0-9]+N[0-9]+", name) or name in private
        for name in renames.values()
    ):
        raise ValueError("端口网名无效或与内部私网冲突")
    # 无网标的纯线组只更换定义板临时编号，不向原理图添加 ATTR。
    # 重开须按实际连接的端点集合比较，不能要求编辑器保留这一编号。
    for net in sorted(private):
        tag = _det_uuid(_canonical([instance_id, net]), 24)
        renames[net] = f"$1N{int(tag, 16)}" if net in anonymous else f"PRIVATE_{tag}"
    if len(set(renames.values())) != len(renames):
        raise ValueError("端口映射造成网络合并或引入私网冲突")
    return renames


def _project(
    part: Row,
    footprint: Document,
    dx: float,
    dy: float,
    anchor: tuple[float, float],
    rotation: float,
) -> Row:
    # 与母版封装外框和 project_shape 相同，Bottom 先翻转局部 Y，再旋转到板坐标。
    # 整体旋转左乘在这个变换之外，因此两面器件的原生角度都增加同一角度。
    for _ in range(int(rotation // 90)):
        dx, dy = -dy, dx
    x, y = round(anchor[0] + dx, 4), round(anchor[1] + dy, 4)
    angle = round((part["ang"] + rotation) % 360, 4) % 360
    layer = part["layer"]

    def point(u: float, v: float) -> tuple[float, float]:
        a, b = _rot_pt(u, -v if layer == 2 else v, angle)
        return round(x + a, 10), round(y + b, 10)

    left, bottom, right, top = part["bbox"]
    corners = [point(u, v) for u in (left, right) for v in (bottom, top)]
    xs, ys = zip(*corners, strict=True)
    return dict(
        dx_mil=dx,
        dy_mil=dy,
        angle_deg=angle,
        layer_id=layer,
        side=part["side"],
        target_x_mil=x,
        target_y_mil=y,
        target_angle_deg=angle,
        target_layer_id=layer,
        target_bbox_mil=[min(xs), min(ys), max(xs), max(ys)],
        # 保留原生 PAD 的中心精度。通用板展示坐标会在 0.01 mil 处舍入。
        target_pad_centers_mil={
            pad.local_id: list(point(_number(pad, "centerX"), _number(pad, "centerY")))
            for pad in footprint.records
            if pad.kind == "PAD"
        },
    )


def _members(
    snapshot: SchematicSnapshot,
    card: Row,
    renames: dict[str, str],
    anonymous: set[str],
    changes: dict[str, tuple[str, str]],
    anchor: tuple[float, float],
    rotation: float,
    target_designator: str | None,
    materials: dict[str, Row],
) -> tuple[Row, ...]:
    board = extract_generic_board_from_snapshot(snapshot, archive_sha256=snapshot.archive_sha256)
    parts = {p["uid"]: p for p in board["components"]}
    layout = card["pcb_layout"]
    poses = {p["uid"]: p for p in layout["members"]}
    if (
        parts.keys() != poses.keys()
        or len(parts) != board["component_count"]
        or len(parts) != len(card["components"])
        or parts.keys() != {c["uid"] for c in card["components"]}
        or layout["anchor_uid"] not in parts
    ):
        raise ValueError("实例器件与母版 UID 无法逐一对应")
    origin = parts[layout["anchor_uid"]]
    page = snapshot.sheets[0].document
    docs = {doc.uuid: doc for doc in snapshot.documents}
    findings: list[Finding] = []
    pad_nets: dict[str, list[PadNet]] = defaultdict(list)
    for record in docs[board["pcb_doc_uuid"]].records:
        if record.kind == "PAD_NET":
            raw_pad = _pad_net(record, findings)
            pad_nets[raw_pad.component_id].append(raw_pad)
    if findings:
        raise ValueError("派生实例存在不完整的焊盘身份或网表")
    members: list[Row] = []
    for component in card["components"]:
        uid, ref = component["uid"], component["designator"]
        part, pose = parts[uid], poses[uid]
        dx, dy = round(part["x"] - origin["x"], 4), round(part["y"] - origin["y"], 4)
        pins = {num: renames.get(net, net) for num, net in component["pin_nets"].items()}
        original = ref
        ref = target_designator or original
        _, attrs = _attrs(page, ref)
        device = _device(attrs)
        modified = original in changes
        material = materials.get(original)
        props = material["properties"] if material else {}
        value = changes[original][1] if modified else component["value"] or ""
        if (
            part["des"] != ref
            or (dx, dy, part["ang"], part["side"])
            != (pose["dx_mil"], pose["dy_mil"], pose["angle_deg"], pose["side"])
            or part["layer"] not in (1, 2)
            or part["pin_nets"] != pins
            or part["fp_uuid"] != component["footprint_uuid"]
            or _extract_attr_uuid(attrs, "Symbol", "SymbolName") != component["symbol_uuid"]
            or (device != component["device_uuid"]) != modified
            or part["val"] != value
        ):
            raise ValueError(f"{ref} 派生后的图板、封装、参数或网表与预期冲突")
        pads: dict[str, list[str]] = defaultdict(list)
        for pad in pad_nets[part["pid"]]:
            if pins.get(pad.number) != pad.net:
                raise ValueError(f"{ref} 的同号物理焊盘网表冲突")
            pads[pad.number].append(pad.pad_id)
        if pads.keys() != pins.keys():
            raise ValueError(f"{ref} 的焊盘编号与引脚编号不一致")
        members.append(
            dict(
                source_designator=ref,
                **(
                    {"master_designator": original, "target_designator": ref}
                    if target_designator
                    else {}
                ),
                **({"value_override": [component["value"], value]} if modified else {}),
                source_unique_id=uid,
                historical_unique_id=uid,
                source_primitive_id=part["pid"],
                device_uuid=device,
                symbol_uuid=component["symbol_uuid"],
                footprint_uuid=part["fp_uuid"],
                value=value,
                mpn=props.get("Manufacturer Part", "") if modified else component["mpn"] or "",
                selection_pending=modified and not material,
                expected_properties={"Value": value, **props} if modified else {},
                **({"material": material} if material else {}),
                expected_pin_nets=pins,
                expected_pads={n: sorted(ids) for n, ids in pads.items()},
                topology_only_nets=sorted(anonymous.intersection(pins.values())),
                **_project(part, docs[part["fp_uuid"]], dx, dy, anchor, rotation),
            )
        )
    return tuple(members)


def instantiate_cbb_from_master(
    master: bytes,
    module_card: Row,
    *,
    instance_id: str,
    port_net_map: Mapping[str, str | None],
    pcb_anchor_x_mil: float = 0.0,
    pcb_anchor_y_mil: float = 0.0,
    group_rotation_deg: float = 0.0,
    value_overrides: dict[str, tuple[str, str]] | None = None,
    target_designator: str | None = None,
    materials: dict[str, Row] | None = None,
) -> InstantiatedCbb:
    """端口值 None 明确保留原名。改值表按母版位号绑定 (原值, 新值)。"""
    card = module_card
    master_sha = sha256(master).hexdigest()
    if (
        card.get("schema") != "standalone_module_v1"
        or card.get("master_cbb_sha256") != master_sha
        or card.get("card_digest")
        != _det_uuid(_canonical({k: v for k, v in card.items() if k != "card_digest"}), 64)
    ):
        raise ValueError("母版摘要或卡片身份不符")
    if not _text(instance_id):
        raise ValueError("实例标识不能为空或带首尾空白")
    anchor = (pcb_anchor_x_mil, pcb_anchor_y_mil)
    if any(
        type(n) not in (float, int) or not math.isfinite(n) for n in (*anchor, group_rotation_deg)
    ) or group_rotation_deg not in (0, 90, 180, 270):
        raise ValueError("锚点必须有限，整体旋转只接受 0/90/180/270 度")
    changes = {} if value_overrides is None else value_overrides
    bom = {c["designator"]: c for c in card["components"]}
    if not isinstance(changes, dict) or any(
        ref not in bom
        or len(bom[ref]["pin_nets"]) != 2
        or not isinstance(pair, (list, tuple))
        or len(pair) != 2
        or not all(_text(v) for v in pair)
        or pair[0] == pair[1]
        or pair[0] != bom[ref]["value"]
        or pair[1].startswith("=")
        for ref, pair in changes.items()
    ):
        raise ValueError("参数改版须绑定明确的双端件位号、原值与新值")
    renames = _network_map(card, instance_id, port_net_map)
    boundary = [renames[p["name"]] for p in card["ports"]]
    private = {renames[n] for n in card["private_nets"]}
    anonymous = {renames[n] for n in card["readback"]["topology_only_nets"]}
    identity = [master_sha, instance_id, dict(port_net_map), changes]
    if target_designator is not None:
        if len(bom) != 1 or not _text(target_designator) or re.search(r"[\s/=]", target_designator):
            raise ValueError("指定目标位号需要单件母版和有效位号")
        identity.append(target_designator)
    if materials:
        if not materials.keys() <= changes.keys():
            raise ValueError("选型必须绑定本次改值双端件")
        identity.append(materials)
    seed = _canonical(identity)
    payload, snapshot = _rewrite_cbb(
        master,
        changes,
        max_bytes=64 << 20,
        seed=seed,
        net_renames=renames,
        target_designator=target_designator,
        materials=materials,
    )
    symbol, names = module_symbol_identity(snapshot)
    design = {
        d.kind: d for d in snapshot.documents if d.kind in {"BOARD", "SCH", "SCH_PAGE", "PCB"}
    }
    owner = snapshot.owners[0]
    if (
        names != boundary
        or symbol != _det_uuid(seed + card["module_symbol_uuid"])
        or owner.schematic != design["SCH"].uuid
        or owner.board != design["BOARD"].uuid
        or [r.data.get("board") for r in design["PCB"].records if r.kind == "META"] != [owner.board]
    ):
        raise ValueError("派生实例模块符号、端口或图板归属冲突")
    members = _members(
        snapshot,
        card,
        renames,
        anonymous,
        changes,
        anchor,
        group_rotation_deg,
        target_designator,
        materials or {},
    )
    expected = {
        (m["source_designator"], pin): net
        for m in members
        for pin, net in m["expected_pin_nets"].items()
    }
    evidence = verify_pin_groups(schematic_pin_connections(payload), expected, anonymous)
    if {r["net"] for r in evidence if r["kind"] == "同页同组"} != anonymous or set(
        expected.values()
    ) - {""} != private | set(boundary):
        raise ValueError("派生实例纯导线拓扑或网络范围变化")
    return InstantiatedCbb(
        cbb_name="CBB-" + _det_uuid(seed, 12),
        cbb_uuid=_det_uuid("cbb-proj-" + seed, 32),
        board_uuid=design["BOARD"].uuid,
        sch_uuid=design["SCH"].uuid,
        page_uuid=design["SCH_PAGE"].uuid,
        pcb_uuid=design["PCB"].uuid,
        module_symbol_uuid=symbol,
        archive_bytes=payload,
        archive_sha256=sha256(payload).hexdigest(),
        members=members,
        net_renames=renames,
        private_nets=tuple(sorted(private)),
        topology_only_nets=tuple(sorted(anonymous)),
    )
