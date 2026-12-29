"""公开版历史复用、试排和丝印测试使用的合成夹具，全部在测试目录内生成。"""

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tests.fixtures.historical import atom


def _contact(num: str, x: int) -> dict[str, Any]:
    return dict(
        num=num,
        x=x,
        y=0,
        layer_id=12,
        through_hole=True,
        shape="ELLIPSE",
        copper_w=66,
        copper_h=66,
        hole_w=42,
        hole_h=42,
        hole_type="ROUND",
        pad_angle=0,
    )


def _make_folder_library(
    root: Path,
    name: str,
    *,
    account: str = "acct-1",
    sheets: list[tuple[str, str, str, list[tuple[str, str, str]]]] | None = None,
) -> Path:
    """构造可被 folder_snapshot 解析的本地 .eprj3 目录工程。

    sheets: [(page_uuid, title, board_title, [(des, uid, mpn), ...])]
    """
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    index = folder / f"{name}.eprj3"
    boards: dict[str, dict[str, str]] = {}
    schematics: dict[str, dict[str, str]] = {}
    sheets_meta: dict[str, dict[str, str]] = {}
    pcbs: dict[str, dict[str, str]] = {}
    sheet_list = sheets if sheets is not None else [("p1", "P1", "Board1", [])]
    b_uuid = f"b-{name}"
    s_uuid = f"s-{name}"
    pcb_uuid = f"pcb-{name}"
    boards[b_uuid] = {"uuid": b_uuid, "title": "Board1"}
    schematics[s_uuid] = {"uuid": s_uuid, "title": "Schematic1", "board": b_uuid}
    pcbs[pcb_uuid] = {"uuid": pcb_uuid, "title": "PCB1", "board": b_uuid}
    sch_dir = folder / "SHEET"
    sch_dir.mkdir(exist_ok=True)
    head_base = {
        "client": "test-client",
        "updateTime": 1700000000000,
        "version": "1",
        "editVersion": "4.1.128",
        "user": {"uuid": account},
    }
    sch_head = bytearray()
    sch_head.extend(atom("DOCHEAD", None, {**head_base, "docType": "SCH", "uuid": s_uuid}))
    sch_head.extend(atom("META", "META", {"title": "Schematic1", "board": b_uuid}))
    (sch_dir / "Schematic1.esch2").write_bytes(bytes(sch_head))

    pcb_stream = bytearray()
    pcb_stream.extend(atom("DOCHEAD", None, {**head_base, "docType": "PCB", "uuid": pcb_uuid}))
    pcb_stream.extend(atom("META", "META", {"title": "PCB1", "board": b_uuid, "parent": ""}))
    (folder / "PCB1.epcb2").write_bytes(bytes(pcb_stream))

    for idx, (page_uuid, title, _board_title, parts) in enumerate(sheet_list, 1):
        sheets_meta[page_uuid] = {"uuid": page_uuid, "title": title, "schematic_uuid": s_uuid}
        stream = bytearray()
        stream.extend(
            atom("DOCHEAD", None, {**head_base, "docType": "SCH_PAGE", "uuid": page_uuid})
        )
        stream.extend(
            atom(
                "META",
                "META",
                {"title": title, "schematic": s_uuid, "zIndex": idx},
            )
        )
        for p_idx, (des, uid, mpn) in enumerate(parts, 1):
            cid = f"c{p_idx}"
            stream.extend(
                atom(
                    "COMPONENT",
                    cid,
                    {"x": p_idx * 100, "y": 100, "rotation": 0, "partId": "p1"},
                )
            )
            stream.extend(
                atom("ATTR", f"{cid}_d", {"parentId": cid, "key": "Designator", "value": des})
            )
            stream.extend(
                atom("ATTR", f"{cid}_u", {"parentId": cid, "key": "Unique ID", "value": uid})
            )
            stream.extend(
                atom(
                    "ATTR",
                    f"{cid}_m",
                    {"parentId": cid, "key": "Manufacturer Part", "value": mpn},
                )
            )
        (sch_dir / f"{title}.esch2").write_bytes(bytes(stream))

    index.write_text(
        json.dumps(
            {
                "format": "folder",
                "name": name,
                "owner_uuid": account,
                "profile": {
                    "boards": boards,
                    "schematics": schematics,
                    "sheets": sheets_meta,
                    "pcbs": pcbs,
                },
            },
            ensure_ascii=False,
        ),
        "utf-8",
    )
    return index


def _synthetic_board() -> dict[str, Any]:
    """构造最小合成双件板卡用于无外部文件依赖的丝印冲突与焊盘测距验证。"""
    return {
        "schema": "generic_board_v1",
        "project_uuid": "11111111111111112222222222222222",
        "project_name": "合成双件电源测试",
        "pcb_doc_uuid": "3333333333333333",
        "archive_sha256": "ab" * 32,
        "outline": {
            "min_x": 0.0,
            "max_x": 1200.0,
            "min_y": 0.0,
            "max_y": 1000.0,
            "width_mil": 1200.0,
            "height_mil": 1000.0,
            "width_mm": 30.48,
            "height_mm": 25.4,
        },
        "routing_summary": {"lines": 0, "arcs": 0, "vias": 0, "pours": 0},
        "component_count": 2,
        "footprint_count": 2,
        "verified_footprint_components": 2,
        "visible_silkscreen_count": 2,
        "net_count": 2,
        "nets": {"VIN": ["C1.1", "U1.1"], "GND": ["C1.2", "U1.2"]},
        "components": [
            {
                "pid": "pid-u1",
                "uid": "uid-u1",
                "des": "U1",
                "dev_name": "TPS5430",
                "mpn": "TPS5430",
                "val": "",
                "fp_uuid": "fp-u1",
                "fp_verified": True,
                "x": 100.0,
                "y": -200.0,
                "ang": 0.0,
                "layer": 1,
                "side": "Top",
                "locked": False,
                "bbox": [-100.0, -80.0, 100.0, 80.0],
                "w": 200.0,
                "h": 160.0,
                "pads": [
                    {
                        "id": "p1",
                        "num": "1",
                        "x": -70.0,
                        "y": 40.0,
                        "w": 40.0,
                        "h": 25.0,
                        "net": "VIN",
                    },
                    {
                        "id": "p2",
                        "num": "2",
                        "x": 70.0,
                        "y": -40.0,
                        "w": 40.0,
                        "h": 25.0,
                        "net": "GND",
                    },
                ],
                "pin_nets": {"1": "VIN", "2": "GND"},
                "silkscreen": {
                    "attr_id": "attr-u1",
                    "parent_pid": "pid-u1",
                    "text": "U1",
                    "x": 100.0,
                    "y": -200.0,
                    "angle": 0.0,
                    "layer": 3,
                    "visible": True,
                    "font_size": 45.0,
                    "stroke_width": 6.0,
                    "origin": "LEFT_BOTTOM",
                    "local_dx": 0.0,
                    "local_dy": 0.0,
                    "local_angle_offset": 0.0,
                },
            },
            {
                "pid": "pid-c1",
                "uid": "uid-c1",
                "des": "C1",
                "dev_name": "CAP_0805",
                "mpn": "CAP_0805",
                "val": "10uF",
                "fp_uuid": "fp-c1",
                "fp_verified": True,
                "x": 800.0,
                "y": -200.0,
                "ang": 0.0,
                "layer": 1,
                "side": "Top",
                "locked": False,
                "bbox": [-70.0, -45.0, 70.0, 45.0],
                "w": 140.0,
                "h": 90.0,
                "pads": [
                    {
                        "id": "p1",
                        "num": "1",
                        "x": -40.0,
                        "y": 0.0,
                        "w": 40.0,
                        "h": 50.0,
                        "net": "VIN",
                    },
                    {
                        "id": "p2",
                        "num": "2",
                        "x": 40.0,
                        "y": 0.0,
                        "w": 40.0,
                        "h": 50.0,
                        "net": "GND",
                    },
                ],
                "pin_nets": {"1": "VIN", "2": "GND"},
                "silkscreen": {
                    "attr_id": "attr-c1",
                    "parent_pid": "pid-c1",
                    "text": "C1",
                    "x": 800.0,
                    "y": -200.0,
                    "angle": 0.0,
                    "layer": 3,
                    "visible": True,
                    "font_size": 45.0,
                    "stroke_width": 6.0,
                    "origin": "LEFT_BOTTOM",
                    "local_dx": 0.0,
                    "local_dy": 0.0,
                    "local_angle_offset": 0.0,
                },
            },
        ],
    }


def part(
    d: str,
    x: float,
    y: float,
    nets: Sequence[str] = (),
    *,
    size: float = 60,
    val: str = "",
    side: str = "Top",
    pad_size: float = 10,
) -> dict[str, Any]:
    pads = [
        dict(
            id=str(i),
            num=str(i),
            x=(i - (len(nets) - 1) / 2) * 12,
            y=0,
            w=pad_size,
            h=pad_size,
            net=net,
        )
        for i, net in enumerate(nets)
    ]
    return dict(
        des=d,
        uid=d,
        x=x,
        y=y,
        ang=0,
        side=side,
        val=val,
        bbox=[-size / 2] * 2 + [size / 2] * 2,
        pads=pads,
        locked=False,
        layer=1 if side == "Top" else 2,
        mpn="",
        dev_name="",
    )


def board(*parts: dict[str, Any]) -> dict[str, Any]:
    return dict(components=list(parts), outline=dict(min_x=0, min_y=0, max_x=2000, max_y=1500))
