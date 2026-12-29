"""按需电路信息：建立一次索引，按整板、模块、器件、网络和区域查询。

事实字段来自实读 PCB 与图板映射；模块只是候选划分，允许模型纠正。
缓存键是源工程磁盘指纹与归档摘要，原生修改落盘后自动失效。
"""

from __future__ import annotations

import json
import math
import time
from collections import defaultdict
from hashlib import sha256
from pathlib import Path
from typing import Any

from eda_agent.eda_adapter import online_project as projects
from eda_agent.pcb_organizer.generic_board import rot_pt

Row = dict[str, Any]


def _root(home: Path) -> Path:
    path = home / "circuits"
    path.mkdir(parents=True, exist_ok=True)
    return path


def index_file(home: Path, source: Path) -> Path:
    key = sha256(str(source).encode("utf-8")).hexdigest()
    return _root(home) / (key + ".json")


def _fingerprint(source: Path) -> Row:
    if source.suffix.lower() == ".epro2":
        return dict(archive_sha256=sha256(source.read_bytes()).hexdigest())
    return dict(disk=projects.folder_files(source.parent))


def _identity(part: Row) -> Row:
    values = part.get("part_identity", {})
    return {
        key: values.get(key, [])
        for key in (
            "Manufacturer",
            "Manufacturer Part",
            "Supplier Part",
            "Supplier Footprint",
            "Datasheet",
        )
    }


def _module_map(nodes: Row, des: str) -> Row:
    for anchor, node in nodes.items():
        if des == anchor or des in node.get("members", []):
            return dict(anchor=anchor, **node)
    return {}


def build_index(board: Row, context: Row, history: Row, source: Path) -> Row:
    nodes = context.get("functional_tree", {}).get("nodes", {})
    pins: Row = {}
    for instance in context.get("manual_review", {}).get("instances", []):
        pins[instance["des"]] = instance

    uid_to_des = {part["uid"]: part["des"] for part in board["components"]}
    components: Row = {}
    for part in board["components"]:
        des = part["des"]
        instance = pins.get(des, {})
        if not instance.get("pins"):
            # 没有逐脚图板映射时，仍用功能树的引脚名与实际焊盘给出可核对线索，
            # 明确标为 TREE_ONLY，不能冒充完整的图板连接证据。
            tree_pins = context.get("functional_tree", {}).get("pinouts", {}).get(des, [])
            instance = {
                "kind": None,
                "pins": [
                    dict(
                        number=row[0],
                        name=row[1],
                        schematic_net=row[2] or "",
                        resolved_net=row[2] or "",
                        status="TREE_ONLY",
                        pads=[
                            dict(
                                id=pad.get("id"),
                                number=pad.get("num"),
                                pcb_net=pad.get("net") or "",
                                state="TREE_ONLY",
                            )
                            for pad in part.get("pads", [])
                            if str(pad.get("num")) == str(row[0])
                        ],
                    )
                    for row in tree_pins
                    if isinstance(row, list) and len(row) >= 3
                ],
            }
        pins[des] = instance
        node = _module_map(nodes, des)
        module_id = node.get("module")
        module = next(
            (item for item in context.get("modules", []) if item["module_id"] == module_id), None
        )
        component_pins = []
        pad_by_id = {str(pad.get("id")): pad for pad in part.get("pads", [])}
        for pin in instance.get("pins", []):
            matches = []
            for mapping in pin.get("pads", []):
                pad = pad_by_id.get(str(mapping.get("id")))
                if not pad:
                    continue
                center = rot_pt(pad["x"], pad["y"], part["ang"])
                matches.append(
                    dict(
                        pad_id=mapping.get("id"),
                        pad_number=pad.get("num"),
                        pcb_net=pad.get("net", ""),
                        state=mapping.get("state"),
                        x_mil=round(part["x"] + center[0], 4),
                        y_mil=round(part["y"] + center[1], 4),
                        pad_angle_deg=pad.get("pad_angle"),
                        shape=pad.get("shape"),
                        through_hole=pad.get("through_hole"),
                    )
                )
            component_pins.append(
                dict(
                    number=pin.get("number"),
                    name=pin.get("name"),
                    schematic_net=pin.get("schematic_net", ""),
                    resolved_net=pin.get("resolved_net", ""),
                    status=pin.get("status"),
                    net_keys=pin.get("net_keys", []),
                    pads=matches,
                )
            )
        identity = _identity(part)
        components[des] = dict(
            unique_id=part.get("uid"),
            designator=des,
            mpn=part.get("mpn") or (identity.get("Manufacturer Part") or [""])[0],
            manufacturer=(identity.get("Manufacturer") or [""])[0],
            package=(identity.get("Supplier Footprint") or [""])[0],
            value=part.get("val"),
            x_mil=part["x"],
            y_mil=part["y"],
            angle_deg=part["ang"],
            side=part.get("side"),
            layer=part.get("layer"),
            locked=bool(part.get("locked")),
            footprint_verified=bool(part.get("fp_verified")),
            footprint_conflict=bool(part.get("fp_reference_conflict")),
            pads=part.get("pads", []),
            pins=component_pins,
            module_id=module_id,
            module_anchor=node.get("anchor"),
            family=node.get("family"),
            datasheets=identity.get("Datasheet") or [],
            part_identity=identity,
        )

    endpoints: dict[str, list[Row]] = defaultdict(list)
    for part in board["components"]:
        des = part["des"]
        instance = pins.get(des, {})
        pin_by_pad: dict[str, list[Row]] = defaultdict(list)
        for pin in instance.get("pins", []):
            for mapping in pin.get("pads", []):
                pin_by_pad[str(mapping.get("id"))].append(pin)
        for pad in part.get("pads", []):
            net = pad.get("net") or ""
            center = rot_pt(pad["x"], pad["y"], part["ang"])
            rows = pin_by_pad.get(str(pad.get("id")), [])
            if not rows:
                endpoints[net].append(
                    dict(
                        designator=des,
                        pin_number=pad.get("num"),
                        pin_name=None,
                        schematic_net=None,
                        pcb_net=net,
                        pad_id=pad.get("id"),
                        x_mil=round(part["x"] + center[0], 4),
                        y_mil=round(part["y"] + center[1], 4),
                        side=part.get("side"),
                        state="UNMAPPED",
                    )
                )
            for pin in rows:
                endpoints[net].append(
                    dict(
                        designator=des,
                        pin_number=pin.get("number"),
                        pin_name=pin.get("name"),
                        schematic_net=pin.get("schematic_net", ""),
                        pcb_net=net,
                        pad_id=pad.get("id"),
                        x_mil=round(part["x"] + center[0], 4),
                        y_mil=round(part["y"] + center[1], 4),
                        side=part.get("side"),
                        state="MATCHED",
                    )
                )

    power = set(context.get("board", {}).get("power_rails", []))
    ground = set(context.get("board", {}).get("ground_nets", []))
    copper = sorted(
        {
            layer
            for part in board["components"]
            for pad in part.get("pads", [])
            for layer in (pad.get("copper_layers") or ())
        }
    )

    modules: Row = {}
    module_by_anchor: Row = {}
    for module in context.get("modules", []):
        mid = module["module_id"]
        anchor = module.get("anchor_designator")
        family = next(
            (node.get("family") for node in nodes.values() if node.get("module") == mid),
            None,
        )
        roles = {
            role: sorted(uid_to_des[uid] for uid in ids if uid in uid_to_des)
            for role, ids in module.get("sub_groups", {}).items()
        }
        tree = (
            nodes.get(anchor, {})
            if anchor
            else next((node for node in nodes.values() if node.get("module") == mid), {})
        )
        shared = [
            dict(
                designator=item.get("des"),
                status=item.get("ownership_status"),
                evidence=item.get("evidence", {}),
            )
            for item in context.get("shared_resources", [])
            if item.get("module_uid") == module.get("module_uid")
            or item.get("partition_module_uid") == module.get("module_uid")
        ]
        ports = module.get("boundary_ports", {})
        info = dict(
            module_id=mid,
            module_uid=module.get("module_uid"),
            anchor=anchor,
            category=module.get("category"),
            family=family,
            hint=module.get("function_evidence", {}).get("hint", "待核实"),
            roles=roles,
            shared=shared,
            inputs_outputs={
                role: [item.get("net") for item in rows]
                for role, rows in ports.items()
                if role != "GROUND"
            },
            power_rails=sorted(
                {item.get("net") for item in ports.get("POWER", []) if item.get("net")}
                | power.intersection(module.get("function_evidence", {}).get("rails", []))
            ),
            ground_nets=sorted(
                {item.get("net") for item in ports.get("GROUND", []) if item.get("net")}
                | ground.intersection(module.get("function_evidence", {}).get("references", []))
            ),
            private_nets=module.get("private_nets", []),
            peers=sorted(tree.get("peers", [])) if tree else [],
            related_modules=[],
            evidence=dict(
                tree_anchor=anchor,
                core=module.get("function_evidence", {}).get("anchor_part"),
                hint=module.get("function_evidence", {}).get("hint"),
                roles=module.get("function_evidence", {}).get("roles", {}),
                category=module.get("category"),
            ),
            ambiguity=sorted(
                {
                    value
                    for value in (
                        "核心或归属待核"
                        if module.get("function_evidence", {}).get("design", {}).get("pending")
                        else "",
                        "共享件归属未判定"
                        if any(
                            item.get("ownership_status") != "RESOLVED_TOPOLOGY" for item in shared
                        )
                        else "",
                        tree.get("review", "") if tree else "",
                    )
                    if value
                }
            ),
        )
        modules[mid] = info
        if anchor:
            module_by_anchor[anchor] = mid

    # 只按信号网络寻找相邻模块；共享电源和公共地不构成功能关联。
    nets_by_module: dict[str, set[str]] = defaultdict(set)
    for net, ends in endpoints.items():
        if net in power or net in ground or not net:
            continue
        for end in ends:
            mod = components.get(end["designator"], {}).get("module_id")
            if mod:
                nets_by_module[mod].add(net)
    for mid, nets in nets_by_module.items():
        related = sorted(
            other
            for other, other_nets in nets_by_module.items()
            if other != mid and nets & other_nets
        )
        modules[mid]["related_modules"] = related
        modules[mid]["related_nets"] = sorted(nets)[:24]

    families: dict[str, list[str]] = defaultdict(list)
    for mid, module in modules.items():
        if module.get("family"):
            families[module["family"]].append(mid)
    channels = [
        dict(family=family, modules=sorted(ids), count=len(ids))
        for family, ids in families.items()
        if len(ids) > 1
    ]

    mounting = [
        dict(
            designator=part["des"],
            candidate=True,
            basis="单焊盘、未接电气网络、通孔且焊盘尺寸较大",
            reason="需按实际安装孔规格和装配要求确认",
        )
        for part in board["components"]
        if len(part.get("pads", [])) == 1
        and not (part["pads"][0].get("net") or "")
        and part["pads"][0].get("through_hole")
    ]
    interfaces = []
    for part in board["components"]:
        instance = pins.get(part["des"], {})
        through = all(pad.get("through_hole") for pad in part.get("pads", []))
        reasons = []
        if instance.get("kind") == "connector":
            reasons.append("图板器件类型为 connector")
        if through and len(part.get("pads", [])) >= 2:
            reasons.append("全部焊盘为通孔")
        if reasons:
            interfaces.append(
                dict(
                    designator=part["des"],
                    candidate=True,
                    basis=reasons,
                    pins=len(part.get("pads", [])),
                    pad_nets=[pad.get("net") for pad in part.get("pads", [])],
                )
            )
    regulators = []
    for des, component in components.items():
        names = {str(pin.get("name") or "").upper() for pin in component.get("pins", [])}
        if ({"VIN", "VOUT"} <= names) or (names & {"SW", "PH", "LX", "BOOT"}):
            regulators.append(
                dict(
                    designator=des,
                    basis="引脚名出现电源输入/输出或开关节点的候选",
                    hint=next(
                        (
                            module.get("hint")
                            for module in modules.values()
                            if module.get("anchor") == des
                        ),
                        "待核实",
                    ),
                )
            )
    unidentified = sorted(
        {
            des
            for des, component in components.items()
            if not component.get("module_id")
            or (
                component.get("module_id") in modules
                and modules[component["module_id"]].get("hint") == "待核实"
            )
        }
    )
    return dict(
        version=1,
        source=str(source),
        source_kind=source.suffix.lower(),
        archive_sha256=board.get("archive_sha256"),
        board=dict(
            name=board.get("project_name"),
            outline=board.get("outline"),
            outline_verified=board.get("outline_verified"),
            component_count=len(components),
            net_count=len([net for net in endpoints if net]),
            layers=copper,
            side_counts={
                side: sum(1 for item in components.values() if item.get("side") == side)
                for side in sorted(
                    {item.get("side") for item in components.values() if item.get("side")}
                )
            },
            locked=sum(1 for item in components.values() if item.get("locked")),
            routing=board.get("routing_summary", {}),
        ),
        components=components,
        nets={
            net: dict(
                net=net,
                is_power=net in power,
                is_ground=net in ground,
                endpoints=rows,
                modules=sorted(
                    {
                        components.get(row["designator"], {}).get("module_id")
                        for row in rows
                        if components.get(row["designator"], {}).get("module_id")
                    }
                ),
            )
            for net, rows in sorted(endpoints.items())
        },
        modules=modules,
        module_by_anchor=module_by_anchor,
        channels=channels,
        power=dict(rails=sorted(power), ground=sorted(ground), regulators=regulators),
        interfaces=interfaces,
        mounting=mounting,
        unidentified=unidentified,
        schematic_pages=_collect_schematic_pages(source),
        ic_unused_pins=_ic_unused_pins(components, endpoints),
        history=dict(
            status=history.get("status"),
            matches=history.get("matches", []),
            library_version=history.get("library_version"),
        ),
        built_at=time.time(),
    )


def _collect_schematic_pages(source: Path) -> list[Row]:
    """为大模型补充每张原理图页的器件分布、分区标题与推荐空闲落点坐标。"""
    if not source.is_file() or source.suffix.lower() != ".eprj3":
        return []
    try:
        from .historical_source import _meta, folder_snapshot

        snap = folder_snapshot(source)
    except Exception:
        return []
    pages_out: list[Row] = []
    for sheet in snap.sheets:
        title = str(_meta(sheet.document).get("title") or sheet.document.uuid)
        comps = [i for i in sheet.instances if i.designator]
        xs: list[float] = []
        ys: list[float] = []
        for inst in comps:
            xv = inst.source.data.get("x")
            yv = inst.source.data.get("y")
            if isinstance(xv, (int, float)) and not isinstance(xv, bool):
                xs.append(float(xv))
            if isinstance(yv, (int, float)) and not isinstance(yv, bool):
                ys.append(float(yv))
        texts = [
            str(r.data.get("value") or "").strip()
            for r in sheet.document.records
            if r.kind == "TEXT" and str(r.data.get("value") or "").strip()
        ]
        bbox = (
            [round(min(xs), 1), round(min(ys), 1), round(max(xs), 1), round(max(ys), 1)]
            if xs and ys
            else None
        )
        open_anchor = (
            [round((max(xs) + 160.0) / 10.0) * 10.0, round((min(ys) + 80.0) / 10.0) * 10.0]
            if xs and ys
            else [200.0, 200.0]
        )
        pages_out.append(
            dict(
                page_uuid=sheet.document.uuid,
                title=title,
                component_count=len(comps),
                designators=sorted(str(i.designator) for i in comps),
                section_labels=texts[:15],
                content_bbox=bbox,
                suggested_open_anchor=open_anchor,
            )
        )
    return pages_out


def _ic_unused_pins(components: Row, endpoints: dict[str, list[Row]] | None = None) -> list[Row]:
    """列出多引脚器件（≥8 脚，如 MCU/驱动）的未连接脚与单端悬空短线脚，供新增电路选脚。"""
    net_counts = {net: len(rows) for net, rows in (endpoints or {}).items()}
    rows: list[Row] = []
    for des, comp in sorted(components.items()):
        pins = comp.get("pins") or []
        if len(pins) < 8:
            continue
        unused = []
        single_endpoint = []
        for pin in pins:
            snet = str(pin.get("resolved_net") or pin.get("schematic_net") or "").strip()
            pnets = [
                str(p.get("pcb_net") or "").strip()
                for p in (pin.get("pads") or [])
                if str(p.get("pcb_net") or "").strip()
            ]
            if not snet and not pnets:
                unused.append(
                    dict(number=str(pin.get("number") or ""), name=str(pin.get("name") or ""))
                )
            else:
                net_name = snet or (pnets[0] if pnets else "")
                if net_name and net_counts.get(net_name, 0) <= 1:
                    single_endpoint.append(
                        dict(
                            number=str(pin.get("number") or ""),
                            name=str(pin.get("name") or ""),
                            stub_net=net_name,
                        )
                    )
        if unused or single_endpoint:
            rows.append(
                dict(
                    designator=des,
                    mpn=comp.get("mpn") or "",
                    total_pins=len(pins),
                    unused_count=len(unused),
                    unused_pins=unused,
                    single_endpoint_count=len(single_endpoint),
                    single_endpoint_pins=single_endpoint,
                    available_count=len(unused) + len(single_endpoint),
                )
            )
    return rows


def build_and_save(
    home: Path,
    source: Path,
    board: Row,
    context: Row,
    history: Row,
    *,
    return_paths: Row | None = None,
    scan: str | None = None,
) -> Row:
    index = build_index(board, context, history, source)
    if scan:
        index["scan"] = scan
    if return_paths is not None:
        index["return_paths"] = return_paths
    saved = dict(index, **_fingerprint(source))
    path = index_file(home, source)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(saved, ensure_ascii=False, indent=2), "utf8")
    temp.replace(path)
    return saved


def load_index(home: Path, source: Path) -> Row | None:
    path = index_file(home, source)
    if not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_text("utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(loaded, dict):
        return None
    index: Row = loaded
    if index.get("source") != str(source):
        return None
    try:
        current = _fingerprint(source)
    except (OSError, ValueError):
        return None
    if any(index.get(key) != value for key, value in current.items()):
        return None
    return index


def _pcb_ascii_from_index(index: Row) -> str:
    from .local_text_maps import render_pcb_ascii_map

    comps = list((index.get("components") or {}).values())
    if not comps:
        return "PCB空间图：无器件"
    outline = (index.get("board") or {}).get("outline") or {}
    bbox_raw = outline.get("bbox_mil")
    if isinstance(bbox_raw, (list, tuple)) and len(bbox_raw) == 4:
        bbox = (float(bbox_raw[0]), float(bbox_raw[1]), float(bbox_raw[2]), float(bbox_raw[3]))
    else:
        xs = [float(c.get("x_mil", 0.0)) for c in comps]
        ys = [float(c.get("y_mil", 0.0)) for c in comps]
        bbox = (min(xs), min(ys), max(xs), max(ys))
    return render_pcb_ascii_map(bbox, comps)


def _summary(index: Row) -> Row:
    board = index["board"]
    outline = board.get("outline") or {}
    return dict(
        source=index["source"],
        board=dict(
            name=board.get("name"),
            size_mm=[outline.get("width_mm"), outline.get("height_mm")],
            outline_verified=board.get("outline_verified"),
            layers=board.get("layers", []),
            components=board.get("component_count"),
            nets=board.get("net_count"),
            sides=board.get("side_counts", {}),
            locked=board.get("locked"),
            routing=board.get("routing", {}),
        ),
        pcb_ascii_map=_pcb_ascii_from_index(index),
        modules=[
            dict(
                module_id=item["module_id"],
                anchor=item.get("anchor"),
                hint=item.get("hint"),
                family=item.get("family"),
                members=sum(len(ids) for ids in item.get("roles", {}).values()),
            )
            for item in index["modules"].values()
        ],
        repeated_channels=index.get("channels", []),
        interfaces=index.get("interfaces", []),
        mounting_holes=index.get("mounting", []),
        power=index.get("power", {}),
        schematic_pages=index.get("schematic_pages", []),
        ic_unused_pins=index.get("ic_unused_pins", []),
        unidentified=index.get("unidentified", []),
        history=index.get("history", {}).get("status"),
    )


def _history_refs(home: Path | None, mpns: set[str]) -> Row:
    if home is None:
        return dict(status="UNKNOWN", matches=[])
    from .local_bindings import bound_library, library_index_file

    try:
        marker = bound_library(home)
    except ValueError:
        return dict(status="UNAVAILABLE", matches=[])
    index_file_path = library_index_file(home, marker)
    if not index_file_path.is_file():
        legacy = home / "index.json"
        if legacy.is_file():
            try:
                legacy_data = json.loads(legacy.read_text("utf-8-sig"))
                if legacy_data.get("source") == marker.get("index"):
                    index_file_path = legacy
            except (OSError, ValueError):
                return dict(status="UNAVAILABLE", matches=[])
        else:
            return dict(status="EMPTY_LIBRARY", matches=[])
    try:
        data = json.loads(index_file_path.read_text("utf-8-sig"))
    except (OSError, ValueError):
        return dict(status="UNAVAILABLE", matches=[])
    if data.get("source") and data.get("source") != marker.get("index"):
        return dict(status="UNAVAILABLE", matches=[])
    matches = []
    for module in data.get("modules", []):
        models = {
            str(
                part.get("attrs", {}).get("Manufacturer Part")
                or part.get("attrs", {}).get("Device")
                or ""
            )
            for part in module.get("parts", [])
        }
        core = [value for value in models if value in mpns]
        if core:
            matches.append(
                dict(
                    library=marker.get("name"),
                    board=module.get("board"),
                    title=module.get("title"),
                    revision=module.get("revision"),
                    usage=module.get("usage"),
                    matched_models=sorted(core),
                )
            )
    if not data.get("modules"):
        return dict(status="EMPTY_LIBRARY", matches=[])
    return dict(status="MATCHED" if matches else "NO_MATCH", matches=matches[:5])


def _module_detail(index: Row, home: Path | None, key: str) -> Row | None:
    mid = None
    if key in index["modules"]:
        mid = key
    elif key in index["module_by_anchor"]:
        mid = index["module_by_anchor"][key]
    else:
        for candidate, module in index["modules"].items():
            if key in {d for ids in module.get("roles", {}).values() for d in ids}:
                mid = candidate
                break
    if not mid:
        return None
    module = index["modules"][mid]
    members = sorted(
        (
            {des for ids in module.get("roles", {}).values() for des in ids}
            | ({module["anchor"]} if module.get("anchor") else set())
            | {item["designator"] for item in module.get("shared", [])}
        )
        - {None, ""}
    )
    parts = []
    for des in members:
        part = index["components"].get(des)
        if not part:
            continue
        parts.append(
            dict(
                designator=des,
                unique_id=part["unique_id"],
                mpn=part["mpn"],
                value=part["value"],
                package=part["package"],
                x_mil=part["x_mil"],
                y_mil=part["y_mil"],
                angle_deg=part["angle_deg"],
                side=part["side"],
                locked=part["locked"],
                datasheets=part["datasheets"],
                datasheet=part["datasheets"][0] if part["datasheets"] else None,
                pins=[
                    dict(
                        number=pin["number"],
                        name=pin["name"],
                        schematic_net=pin["schematic_net"],
                        resolved_net=pin["resolved_net"],
                        status=pin["status"],
                        pads=pin["pads"],
                    )
                    for pin in part["pins"]
                ],
            )
        )
    mpns = {part["mpn"] for part in parts if part.get("mpn")}
    return dict(
        module=module,
        components=parts,
        nets=sorted(
            {
                net
                for part in parts
                for pin in part["pins"]
                for net in (pin["schematic_net"], pin["resolved_net"])
                if net
            }
        ),
        history=_history_refs(home, set(mpns)),
        unavailable=[] if parts else ["模块成员缺少实读器件"],
    )


def _power_detail(index: Row) -> Row:
    """供电入口、稳压候选、旁路及回地关系。只给实读连接，不替代布线判断。"""
    ground = set(index.get("power", {}).get("ground", []))
    rails = []
    for candidate in index.get("power", {}).get("regulators", []):
        part = index["components"].get(candidate["designator"])
        if not part:
            continue
        connections: dict[str, list[Row]] = {}
        for pin in part.get("pins", []):
            net = pin.get("resolved_net")
            if not net:
                continue
            connections.setdefault(net, []).append(
                dict(
                    pin=pin.get("number"),
                    name=pin.get("name"),
                    pads=pin.get("pads", []),
                )
            )
        nets = set(connections)
        bypass = []
        for des, other in index["components"].items():
            if des == part["designator"]:
                continue
            other_nets = {
                pin.get("resolved_net") for pin in other.get("pins", []) if pin.get("resolved_net")
            }
            shared = sorted((other_nets & nets) - ground)
            if shared and other_nets & ground:
                bypass.append(
                    dict(
                        designator=des,
                        value=other.get("value"),
                        mpn=other.get("mpn"),
                        shared_nets=shared,
                        ground_nets=sorted(other_nets & ground),
                        x_mil=other.get("x_mil"),
                        y_mil=other.get("y_mil"),
                    )
                )
        for item in bypass:
            other = index["components"].get(item["designator"], {})
            distances = []
            for net in item["shared_nets"]:
                left = [
                    pad
                    for pin in part.get("pins", [])
                    if pin.get("resolved_net") == net
                    for pad in pin.get("pads", [])
                ]
                right = [
                    pad
                    for pin in other.get("pins", [])
                    if pin.get("resolved_net") == net
                    for pad in pin.get("pads", [])
                ]
                if not left or not right:
                    continue
                value = min(
                    math.hypot(a["x_mil"] - b["x_mil"], a["y_mil"] - b["y_mil"])
                    for a in left
                    for b in right
                )
                distances.append(dict(net=net, min_pad_distance_mil=round(value, 4)))
            item["supply_distances"] = distances
            left = [
                pad
                for pin in part.get("pins", [])
                if pin.get("resolved_net") in ground
                for pad in pin.get("pads", [])
            ]
            right = [
                pad
                for pin in other.get("pins", [])
                if pin.get("resolved_net") in ground
                for pad in pin.get("pads", [])
            ]
            if left and right:
                item["ground_min_pad_distance_mil"] = round(
                    min(
                        math.hypot(a["x_mil"] - b["x_mil"], a["y_mil"] - b["y_mil"])
                        for a in left
                        for b in right
                    ),
                    4,
                )
        rails.append(
            dict(
                designator=part["designator"],
                mpn=part.get("mpn"),
                hint=candidate.get("hint"),
                pins=connections,
                bypass_caps=bypass,
                modules=sorted(
                    {
                        index["components"][end["designator"]].get("module_id")
                        for net in nets
                        for end in index["nets"].get(net, {}).get("endpoints", [])
                        if end["designator"] in index["components"]
                        and index["components"][end["designator"]].get("module_id")
                    }
                ),
            )
        )
    return dict(
        rails=index.get("power", {}).get("rails", []),
        ground=index.get("power", {}).get("ground", []),
        regulator_candidates=rails,
        note="未布线时只核对预期供电、旁路和回流路径，不能据此判断实物温升、纹波或回流完整性。",
    )


def _component_detail(index: Row, key: str) -> Row | None:
    part = index["components"].get(key)
    if not part:
        return None
    module = index["modules"].get(part.get("module_id") or "")
    return dict(
        **{
            k: part[k]
            for k in (
                "unique_id",
                "designator",
                "mpn",
                "manufacturer",
                "package",
                "value",
                "x_mil",
                "y_mil",
                "angle_deg",
                "side",
                "layer",
                "locked",
                "footprint_verified",
                "footprint_conflict",
                "datasheets",
                "part_identity",
            )
        },
        datasheet=part["datasheets"][0] if part["datasheets"] else None,
        module=dict(
            module_id=part.get("module_id"),
            anchor=part.get("module_anchor"),
            hint=module.get("hint") if module else None,
        ),
        pins=part["pins"],
        nets=sorted(
            {
                net
                for pin in part["pins"]
                for net in (pin["schematic_net"], pin["resolved_net"])
                if net
            }
        ),
        pad_nets=sorted({pad.get("net") for pad in part["pads"] if pad.get("net")}),
    )


def _net_detail(index: Row, key: str) -> Row | None:
    net = index["nets"].get(key)
    if not net:
        return None
    return dict(
        net=net["net"],
        is_power=net["is_power"],
        is_ground=net["is_ground"],
        endpoints=net["endpoints"],
        modules=net["modules"],
        count=len(net["endpoints"]),
        inconsistency=[
            {
                "designator": row["designator"],
                "pin": row["pin_number"],
                "schematic_net": row["schematic_net"],
                "pcb_net": row["pcb_net"],
            }
            for row in net["endpoints"]
            if row.get("schematic_net") not in (None, net["net"])
        ],
    )


def query_index(index: Row, data: Row, home: Path | None = None) -> Row:
    result: Row = dict(
        index=dict(
            source=index["source"],
            archive_sha256=index.get("archive_sha256"),
            built_at=index.get("built_at"),
        )
    )
    found = False
    for key in ("component", "components", "part"):
        if key in data:
            value = data[key]
            keys = value if isinstance(value, list) else [value]
            result["components"] = [
                item for item in (_component_detail(index, str(v)) for v in keys) if item
            ]
            result["missing_components"] = [
                v for v in keys if _component_detail(index, str(v)) is None
            ]
            found = True
    for key in ("net", "nets"):
        if key in data:
            value = data[key]
            keys = value if isinstance(value, list) else [value]
            result["nets"] = [item for item in (_net_detail(index, str(v)) for v in keys) if item]
            result["missing_nets"] = [v for v in keys if _net_detail(index, str(v)) is None]
            found = True
    for key in ("module", "channel"):
        if key in data:
            value = data[key]
            keys = value if isinstance(value, list) else [value]
            result["modules"] = [
                item for item in (_module_detail(index, home, str(v)) for v in keys) if item
            ]
            result["missing_modules"] = [
                v for v in keys if _module_detail(index, home, str(v)) is None
            ]
            requested_ids = {item["module"]["module_id"] for item in result["modules"]}
            coverage = []
            for channel in index.get("channels", []):
                covered = sorted(set(channel["modules"]) & requested_ids)
                if covered and len(covered) < channel["count"]:
                    coverage.append(
                        dict(
                            family=channel["family"],
                            total=channel["count"],
                            requested=covered,
                            missing=sorted(set(channel["modules"]) - requested_ids),
                        )
                    )
            if coverage:
                result["channel_coverage"] = coverage
            found = True
    if data.get("power"):
        result["power"] = _power_detail(index)
        found = True
    if "region" in data:
        region = data["region"] or {}
        x = float(region.get("x_mil", region.get("x", 0)))
        y = float(region.get("y_mil", region.get("y", 0)))
        radius = float(region.get("radius_mil", region.get("radius", 0)))
        if radius <= 0:
            raise ValueError("区域查询需要正数半径")
        hits = [
            _component_detail(index, des)
            for des, part in index["components"].items()
            if math.hypot(part["x_mil"] - x, part["y_mil"] - y) <= radius
        ]
        result["region"] = dict(
            x_mil=x, y_mil=y, radius_mil=radius, components=[h for h in hits if h]
        )
        found = True
    if data.get("expand"):
        expand = data["expand"]
        names = expand if isinstance(expand, list) else [expand]
        summary = _summary(index)
        for name in names:
            if name == "power":
                result[name] = _power_detail(index)
            elif name in ("mounting", "mounting_holes"):
                result[name] = summary["mounting_holes"]
            elif name in (
                "modules",
                "channels",
                "interfaces",
                "unidentified",
                "history",
                "schematic_pages",
                "ic_unused_pins",
                "pcb_ascii_map",
            ):
                result[name] = summary.get("repeated_channels" if name == "channels" else name)
            elif name == "board":
                result["board"] = summary["board"]
            else:
                raise ValueError(f"不支持的展开项：{name}")
        found = True
    if not found:
        result["summary"] = _summary(index)
    return result


def cached_query(home: Path, data: Row, source: Path) -> Row | None:
    """只读缓存查询；没有索引或源工程已变时返回 None，由上层重建。"""
    if not any(
        key in data
        for key in (
            "component",
            "components",
            "part",
            "net",
            "nets",
            "module",
            "channel",
            "region",
            "expand",
            "power",
        )
    ):
        return None
    if data.get("refresh"):
        return None
    index = load_index(home, source)
    if index is None:
        return None
    result = query_index(index, data, home)
    if "power" in result and "return_paths" in index:
        result["return_paths"] = index["return_paths"]
    if index.get("scan"):
        result["scan"] = index["scan"]
    result["cached"] = True
    return result


def catalog_note(_: Row) -> None:
    """保留可扩展的查询说明入口，避免为每个字段修改调用方。"""
    return None
