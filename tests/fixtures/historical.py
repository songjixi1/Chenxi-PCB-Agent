"""历史工程挖掘测试夹具：以最小合法记录构造可被真实 `.epro2` 解码器读取的归档。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO
from itertools import pairwise
from zipfile import ZIP_DEFLATED, ZipFile


def _uid(seed: str) -> str:
    return sha256(seed.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class TestPin:
    __test__ = False

    number: str
    name: str
    net: str
    pin_type: str = "BIDIR"


@dataclass(frozen=True, slots=True)
class TestPart:
    __test__ = False

    uid: str
    designator: str
    value: str
    mpn: str
    pins: tuple[TestPin, ...]
    tags: tuple[str, ...] = ()
    attributes: dict[str, str] = field(default_factory=dict)
    description: str = ""
    placement: tuple[float, float, float, str] = (0.0, 0.0, 0.0, "Top")


def atom(kind: str, local_id: str | None, body: dict[str, object]) -> bytes:
    header: dict[str, object] = {"type": kind, "ticket": 1}
    if kind != "DOCHEAD":
        header["id"] = local_id
    return (
        json.dumps(header, ensure_ascii=False, separators=(",", ":"))
        + "||"
        + json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        + "|\n"
    ).encode("utf-8")


def _doc(kind: str, uuid: str) -> bytes:
    return atom(
        "DOCHEAD",
        None,
        {
            "docType": kind,
            "client": _uid("client"),
            "uuid": uuid,
            "version": "1",
            "editVersion": "4.1.128",
            "user": {},
        },
    )


def _attr(uid: str, parent: str, key: str, value: str, **extra: object) -> bytes:
    body: dict[str, object] = {
        "parentId": parent,
        "key": key,
        "value": value,
        "x": None,
        "y": None,
        "rotation": 0,
        "zIndex": None,
        "keyVisible": False,
        "valueVisible": True,
    }
    body.update(extra)
    return atom("ATTR", uid, body)


def _pin_attr(uid: str, parent: str, key: str, value: str) -> bytes:
    return atom(
        "ATTR",
        uid,
        {
            "parentId": parent,
            "key": key,
            "value": value,
            "x": None,
            "y": None,
            "rotation": 0,
            "zIndex": None,
            "keyVisible": False,
            "valueVisible": True,
        },
    )


def _symbol(part: TestPart) -> tuple[str, bytes]:
    uuid = _uid("sym:" + part.uid)
    records = [
        _doc("SYMBOL", uuid),
        atom(
            "META",
            "META",
            {"title": part.designator, "description": "", "tags": [], "source": "", "docType": 2},
        ),
        atom("PART", "part-1", {"title": "unit"}),
    ]
    for index, pin in enumerate(part.pins):
        pin_id = _uid(f"pin:{part.uid}:{pin.number}")
        records.append(
            atom(
                "PIN",
                pin_id,
                {
                    "partId": "part-1",
                    "locked": False,
                    "zIndex": None,
                    "display": True,
                    "x": index * 20,
                    "y": 0,
                    "length": 0,
                    "rotation": 0,
                    "color": None,
                    "pinShape": "NONE",
                },
            )
        )
        records.append(
            _pin_attr(_uid(f"pin-number:{part.uid}:{index}"), pin_id, "Pin Number", pin.number)
        )
        records.append(
            _pin_attr(_uid(f"pin-name:{part.uid}:{index}"), pin_id, "Pin Name", pin.name)
        )
        records.append(
            _pin_attr(_uid(f"pin-type:{part.uid}:{index}"), pin_id, "Pin Type", pin.pin_type)
        )
    return uuid, b"".join(records)


def _footprint(part: TestPart) -> tuple[str, dict[str, str], bytes]:
    uuid = _uid("fp:" + part.uid)
    records = [
        _doc("FOOTPRINT", uuid),
        atom("META", "META", {"title": part.designator, "zIndex": None}),
    ]
    pad_ids: dict[str, str] = {}
    columns = 2 if len(part.pins) > 2 else max(1, len(part.pins))
    for index, pin in enumerate(part.pins):
        pad_id = _uid(f"pad:{part.uid}:{pin.number}")
        pad_ids[pin.number] = pad_id
        # 用紧凑双列封装，避免合成夹具因一排焊盘横跨数百 mil 而互相碰撞。
        col = index % columns
        row = index // columns
        records.append(
            atom(
                "PAD",
                pad_id,
                {
                    "centerX": round((col - (columns - 1) / 2.0) * 20.0, 4),
                    "centerY": round(-row * 20.0, 4),
                    "defaultPad": {"width": 20.0, "height": 16.0},
                    "num": pin.number,
                    "relativeAngle": 0.0,
                    "padAngle": 0.0,
                    "hole": None,
                },
            )
        )
    return uuid, pad_ids, b"".join(records)


def _device(part: TestPart, symbol_uuid: str, footprint_uuid: str) -> tuple[str, bytes]:
    uuid = _uid("dev:" + part.uid)
    attributes: dict[str, str] = {
        "Footprint": footprint_uuid,
        "Symbol": symbol_uuid,
        "Manufacturer Part": part.mpn,
        "LCSC Part Name": part.attributes.get("LCSC Part Name", part.mpn or part.value),
        "Value": part.value,
        "Description": part.description,
    }
    attributes.update(part.attributes)
    return uuid, b"".join(
        [
            _doc("DEVICE", uuid),
            atom(
                "META",
                "META",
                {
                    "title": part.mpn or part.designator,
                    "tags": list(part.tags),
                    "attributes": attributes,
                    "description": part.description,
                },
            ),
        ]
    )


def schematic_origin(part: TestPart, index: int) -> tuple[float, float]:
    # 合成符号的引脚沿 X 轴展开。独立分行，防止借用 PCB 坐标造成不同器件的脚位重合。
    return part.placement[0], float(index * 100)


def _schematic_wires(parts: list[TestPart]) -> list[bytes]:
    """命名网使用短引线，匿名网按端点物理连接，不把临时编号写成固定网名。"""
    records: list[bytes] = []
    unnamed: dict[str, list[tuple[float, float]]] = {}

    def draw(key: str, points: list[tuple[float, float]], net: str = "") -> None:
        wire = _uid(f"wire:{key}")
        records.append(atom("WIRE", wire, {}))
        for index, ((x, y), (u, v)) in enumerate(pairwise(points)):
            if (x, y) == (u, v):
                continue
            records.append(
                atom(
                    "LINE",
                    _uid(f"line:{key}:{index}"),
                    dict(lineGroup=wire, startX=x, startY=y, endX=u, endY=v),
                )
            )
        if net:
            records.append(_attr(_uid(f"net:{key}"), wire, "NET", net))

    for row, part in enumerate(parts):
        sx, sy = schematic_origin(part, row)
        for index, pin in enumerate(part.pins):
            x = sx + index * 20
            if pin.net.startswith("$"):
                unnamed.setdefault(pin.net, []).append((x, sy))
            elif pin.net:
                draw(f"{part.uid}:{pin.number}", [(x, sy), (x, sy + 10)], pin.net)
    for net, pins in unnamed.items():
        for k, ((x, y), (u, v)) in enumerate(pairwise(pins)):
            mid = (y + v) / 2 if y != v else y - 20
            draw(f"{net}:{k}", [(x, y), (x, mid), (u, mid), (u, v)])
    return records


def build_epro2(
    parts: list[TestPart], *, project_name: str = "合成历史工程", with_schematic_wires: bool = False
) -> bytes:
    """返回一个可被严格 `.epro2` 解码器（inspect_export）读取的最小工程归档。"""
    board_uuid = _uid("board:" + project_name)
    sch_uuid = _uid("sch:" + project_name)
    page_uuid = _uid("page:" + project_name)
    pcb_uuid = _uid("pcb:" + project_name)
    board_group = [
        _doc("BOARD", board_uuid),
        atom("META", "META", {"title": "Board1", "zIndex": 1}),
    ]
    sch_group = [
        _doc("SCH", sch_uuid),
        atom(
            "META",
            "META",
            {"title": "Schematic1", "board": board_uuid, "source": "", "zIndex": None},
        ),
    ]
    page_records: list[bytes] = [
        _doc("SCH_PAGE", page_uuid),
        atom(
            "META",
            "META",
            {"title": "P1", "schematic": sch_uuid, "source": "", "zIndex": 1},
        ),
    ]
    pcb_records: list[bytes] = []
    doc_groups: list[bytes] = []
    for row, part in enumerate(parts):
        sx, sy = schematic_origin(part, row)
        symbol_uuid, symbol_bytes = _symbol(part)
        footprint_uuid, pad_ids, footprint_bytes = _footprint(part)
        device_uuid, device_bytes = _device(part, symbol_uuid, footprint_uuid)
        doc_groups.extend([symbol_bytes, footprint_bytes, device_bytes])

        sch_component = _uid("schcomp:" + part.uid)
        page_records.extend(
            [
                atom(
                    "COMPONENT",
                    sch_component,
                    {
                        "partId": "part-1",
                        "x": sx,
                        "y": sy,
                        "rotation": 0,
                        "isMirror": False,
                        "attrs": {},
                        "zIndex": None,
                    },
                ),
                _pin_attr(_uid("sch-uid:" + part.uid), sch_component, "Unique ID", part.uid),
                _pin_attr(
                    _uid("sch-des:" + part.uid), sch_component, "Designator", part.designator
                ),
                _pin_attr(_uid("sch-sym:" + part.uid), sch_component, "Symbol", symbol_uuid),
                _pin_attr(_uid("sch-dev:" + part.uid), sch_component, "Device", device_uuid),
                _pin_attr(_uid("sch-val:" + part.uid), sch_component, "Value", part.value),
                _pin_attr(
                    _uid("sch-mpn:" + part.uid), sch_component, "Manufacturer Part", part.mpn
                ),
            ]
        )
        pcb_pid = _uid("pcbcomp:" + part.uid)
        pcb_records.append(
            atom(
                "COMPONENT",
                pcb_pid,
                {
                    "x": part.placement[0],
                    "y": part.placement[1],
                    "rotation": part.placement[2],
                    "layerId": 1 if part.placement[3] == "Top" else 2,
                    "locked": False,
                    "attrs": {},
                },
            )
        )
        pcb_records.append(
            atom(
                "ATTR",
                _uid("pcb-des:" + part.uid),
                {
                    "parentId": pcb_pid,
                    "key": "Designator",
                    "value": part.designator,
                    "x": part.placement[0],
                    "y": part.placement[1],
                    "angle": 0,
                    "layerId": 3,
                    "valueVisible": True,
                    "fontSize": 40,
                    "strokeWidth": 6,
                    "origin": "CENTER_MIDDLE",
                },
            )
        )
        pcb_records.append(_pin_attr(_uid("pcb-uid:" + part.uid), pcb_pid, "Unique ID", part.uid))
        pcb_records.append(
            _pin_attr(
                _uid("pcb-devname:" + part.uid),
                pcb_pid,
                "DeviceName",
                json.dumps(
                    {"uuid": device_uuid, "name": part.mpn or part.value}, ensure_ascii=False
                ),
            )
        )
        pcb_records.append(_pin_attr(_uid("pcb-value:" + part.uid), pcb_pid, "Value", part.value))
        pcb_records.append(
            _pin_attr(_uid("pcb-footprint:" + part.uid), pcb_pid, "Footprint", footprint_uuid)
        )
        pcb_records.append(
            _pin_attr(_uid("pcb-mpn:" + part.uid), pcb_pid, "Manufacturer Part", part.mpn)
        )
        for pin in part.pins:
            pcb_records.append(
                atom(
                    "PAD_NET",
                    json.dumps(["PAD_NET", pcb_pid, pin.number, pad_ids[pin.number]]),
                    {"padNet": pin.net},
                )
            )
    if with_schematic_wires:
        page_records.extend(_schematic_wires(parts))
    pcb_group = [
        _doc("PCB", pcb_uuid),
        atom(
            "META",
            "META",
            {"title": "PCB1", "parent": "", "source": "", "board": board_uuid, "zIndex": None},
        ),
        *pcb_records,
    ]
    stream = b"".join([*board_group, *sch_group, *page_records, *pcb_group, *doc_groups])
    container = BytesIO()
    with ZipFile(container, "w", ZIP_DEFLATED) as archive:
        archive.writestr(f"{project_name}.epru", stream)
        archive.writestr(
            "project2.json",
            json.dumps(
                {
                    "title": project_name,
                    "cbb_project": False,
                    "editorVersion": "4.1.128",
                    "introduction": "",
                    "description": "",
                    "custom_tags": "",
                },
                ensure_ascii=False,
            ),
        )
    return container.getvalue()


def sample_lm2596_power_board() -> list[TestPart]:
    """最小 LM2596SX-5.0 降压模块夹具，用于跨工程电源组合与版本一致性测试。"""
    return [
        TestPart(
            uid="u4",
            designator="U4",
            value="LM2596SX-5.0",
            mpn="LM2596SX-5.0/NOPB",
            tags=("电源管理", "DC-DC电源芯片"),
            attributes={
                "Function": "降压型",
                "Topology": "降压式",
                "Input Voltage": "4.5V~40V",
                "Output Voltage": "5V",
                "Output Current": "3A",
                "Output Type": "固定",
                "Description": "降压型 3A 4.5V~40V;输出电压:5V;输出电流:3A;输出类型:固定",
            },
            pins=(
                TestPin("1", "VIN", "12V", "POWER"),
                TestPin("2", "OUTPUT", "SW_NODE", "POWER_OUT"),
                TestPin("3", "GND", "GND", "GROUND"),
                TestPin("4", "FB", "5V"),
                TestPin("5", "ON/OFF", "GND"),
            ),
            placement=(0.0, 0.0, 0.0, "Top"),
        ),
        TestPart(
            uid="l1",
            designator="L1",
            value="33uH",
            mpn="PCR0650-330-M",
            tags=("电感", "功率电感"),
            pins=(TestPin("1", "1", "SW_NODE"), TestPin("2", "2", "5V")),
            placement=(300.0, 0.0, 0.0, "Top"),
        ),
        TestPart(
            uid="d1",
            designator="D1",
            value="SS34",
            mpn="SS34",
            tags=("二极管", "肖特基二极管"),
            pins=(TestPin("1", "1", "SW_NODE"), TestPin("2", "2", "GND")),
            placement=(350.0, 0.0, 0.0, "Top"),
        ),
        TestPart(
            uid="c1",
            designator="C1",
            value="100uF",
            mpn="100uF-25V",
            tags=("电容", "贴片电容(MLCC)"),
            pins=(TestPin("1", "1", "5V"), TestPin("2", "2", "GND")),
            placement=(400.0, 0.0, 0.0, "Top"),
        ),
        TestPart(
            uid="j1",
            designator="J1",
            value="Power Input",
            mpn="XH2.54-2P",
            tags=("连接器", "接线端子"),
            pins=(TestPin("1", "1", "12V"), TestPin("2", "2", "GND")),
            placement=(500.0, 0.0, 0.0, "Top"),
        ),
    ]


def sample_robot_board(*, mcu_part: str = "STM32G474VET6") -> list[TestPart]:
    """包含 MCU、电机驱动、Buck、LDO、TVS 与 USB-UART 的真实拓扑夹具。"""
    return [
        # 主控最小系统
        TestPart(
            uid="u1",
            designator="U1",
            value=mcu_part,
            mpn=mcu_part,
            tags=("单片机/微控制器", "单片机(MCU/MPU/SOC)"),
            attributes={
                "Manufacturer Part": mcu_part,
                "LCSC Part Name": "混合信号微控制器",
                "Description": "Cortex-M4 微控制器，支持 CAN-FD 与 ADC",
            },
            pins=(
                TestPin("1", "VDD", "3V3", "POWER"),
                TestPin("2", "VSS", "GND", "GROUND"),
                TestPin("3", "NRST", "NRST", "RESET"),
                TestPin("4", "SWDIO", "SWDIO", "BIDIR"),
                TestPin("5", "SWCLK", "SWCLK", "BIDIR"),
                TestPin("6", "OSC_IN", "OSC_IN", "CLOCK"),
                TestPin("7", "OSC_OUT", "OSC_OUT", "CLOCK"),
                TestPin("8", "PA0", "MOTOR_IN1", "BIDIR"),
                TestPin("9", "PA1", "MOTOR_IN2", "BIDIR"),
                TestPin("10", "PA2", "UART_TX", "BIDIR"),
                TestPin("11", "PA3", "UART_RX", "BIDIR"),
                TestPin("12", "PA4", "CAN_TX", "BIDIR"),
                TestPin("13", "PA5", "IS_M1", "BIDIR"),
            ),
            placement=(0.0, 0.0, 0.0, "Top"),
        ),
        TestPart(
            uid="r1",
            designator="R1",
            value="10K",
            mpn="10K-1%",
            tags=("电阻", "贴片电阻"),
            pins=(TestPin("1", "1", "3V3"), TestPin("2", "2", "NRST")),
            placement=(200.0, 0.0, 0.0, "Top"),
        ),
        TestPart(
            uid="c1",
            designator="C1",
            value="100nF",
            mpn="100nF-50V",
            tags=("电容", "贴片电容(MLCC)"),
            pins=(TestPin("1", "1", "NRST"), TestPin("2", "2", "GND")),
            placement=(250.0, 0.0, 0.0, "Top"),
        ),
        TestPart(
            uid="y1",
            designator="Y1",
            value="8MHz",
            mpn="HC-49S-8MHz",
            tags=("晶振/晶体振荡器", "谐振器"),
            pins=(TestPin("1", "1", "OSC_IN"), TestPin("2", "2", "OSC_OUT")),
            placement=(300.0, 0.0, 0.0, "Top"),
        ),
        TestPart(
            uid="c2",
            designator="C2",
            value="22pF",
            mpn="22pF-50V",
            tags=("电容",),
            pins=(TestPin("1", "1", "OSC_IN"), TestPin("2", "2", "GND")),
            placement=(350.0, 0.0, 0.0, "Top"),
        ),
        TestPart(
            uid="c3",
            designator="C3",
            value="22pF",
            mpn="22pF-50V",
            tags=("电容",),
            pins=(TestPin("1", "1", "OSC_OUT"), TestPin("2", "2", "GND")),
            placement=(400.0, 0.0, 0.0, "Top"),
        ),
        # 单通道有刷直流电机驱动 + 电流采样
        TestPart(
            uid="u2",
            designator="U2",
            value="AT8236",
            mpn="AT8236",
            tags=("电机驱动芯片", "有刷直流电机驱动芯片"),
            attributes={
                "Manufacturer Part": "AT8236",
                "Number of H-bridges": "1",
                "Output Current": "3A",
                "Peak Current": "6A",
                "Description": "单通道直流有刷电机驱动芯片",
            },
            pins=(
                TestPin("1", "IN1", "MOTOR_IN1"),
                TestPin("2", "IN2", "MOTOR_IN2"),
                TestPin("3", "OUT1", "MOTOR_OUT1", "POWER_OUT"),
                TestPin("4", "OUT2", "MOTOR_OUT2", "POWER_OUT"),
                TestPin("5", "VM", "12V", "POWER"),
                TestPin("6", "GND", "GND", "GROUND"),
                TestPin("7", "ISEN", "IS_M1"),
                TestPin("8", "VCC", "3V3", "POWER"),
            ),
            placement=(1000.0, 0.0, 0.0, "Top"),
        ),
        TestPart(
            uid="r2",
            designator="R2",
            value="200mΩ",
            mpn="HoLRT1206-1W-200mR-1%",
            tags=("电阻", "电流采样电阻/分流器"),
            attributes={"Type": "采样电阻", "Value": "200mΩ", "Power(Watts)": "1W"},
            pins=(TestPin("1", "1", "IS_M1"), TestPin("2", "2", "GND")),
            placement=(1050.0, 0.0, 0.0, "Top"),
        ),
        TestPart(
            uid="j1",
            designator="J1",
            value="Motor Connector",
            mpn="XH2.54-2P",
            tags=("连接器", "接线端子"),
            pins=(
                TestPin("1", "1", "MOTOR_OUT1"),
                TestPin("2", "2", "MOTOR_OUT2"),
                TestPin("3", "3", "GND"),
            ),
            placement=(1300.0, 0.0, 0.0, "Top"),
        ),
        # 同步整流 Buck：12V -> 5V
        TestPart(
            uid="u3",
            designator="U3",
            value="TPS5430DDAR",
            mpn="TPS5430DDAR",
            tags=(),
            attributes={
                "Function": "降压型",
                "Topology": "降压式",
                "Input Voltage": "5.5V~36V",
                "Output Voltage": "1.221V~32.04V",
                "Output Current": "3A",
                "Switching Frequency": "500kHz",
            },
            pins=(
                TestPin("1", "VIN", "12V", "POWER"),
                TestPin("2", "SW", "SW_NODE", "POWER_OUT"),
                TestPin("3", "GND", "GND", "GROUND"),
                TestPin("4", "FB", "FB_NODE"),
                TestPin("5", "BOOT", "BOOT_NODE"),
                TestPin("6", "EN", "3V3"),
            ),
            placement=(2000.0, 0.0, 0.0, "Top"),
        ),
        TestPart(
            uid="l1",
            designator="L1",
            value="10uH",
            mpn="FXL0630-100-M",
            tags=("电感", "功率电感"),
            pins=(TestPin("1", "1", "SW_NODE"), TestPin("2", "2", "5V")),
            placement=(2100.0, 0.0, 0.0, "Top"),
        ),
        TestPart(
            uid="d1",
            designator="D1",
            value="SS36",
            mpn="SS36",
            tags=("二极管", "肖特基二极管"),
            pins=(TestPin("1", "1", "SW_NODE"), TestPin("2", "2", "GND")),
            placement=(2150.0, 0.0, 0.0, "Top"),
        ),
        TestPart(
            uid="r3",
            designator="R3",
            value="10K",
            mpn="10K-1%",
            tags=("电阻",),
            pins=(TestPin("1", "1", "5V"), TestPin("2", "2", "FB_NODE")),
            placement=(2200.0, 0.0, 0.0, "Top"),
        ),
        TestPart(
            uid="r4",
            designator="R4",
            value="3.24K",
            mpn="3.24K-1%",
            tags=("电阻",),
            pins=(TestPin("1", "1", "FB_NODE"), TestPin("2", "2", "GND")),
            placement=(2250.0, 0.0, 0.0, "Top"),
        ),
        TestPart(
            uid="c4",
            designator="C4",
            value="100nF",
            mpn="100nF-50V",
            tags=("电容",),
            pins=(TestPin("1", "1", "SW_NODE"), TestPin("2", "2", "BOOT_NODE")),
            placement=(2050.0, 0.0, 0.0, "Top"),
        ),
        # LDO：5V -> 3.3V
        TestPart(
            uid="u4",
            designator="U4",
            value="AMS1117-3.3",
            mpn="AMS1117-3.3",
            tags=("电源管理", "线性稳压器(LDO)"),
            attributes={
                "Output Voltage": "3.3V",
                "Output Current": "1A",
                "Voltage - Supply": "15V",
                "Output Type": "固定",
            },
            pins=(
                TestPin("1", "VIN", "5V", "POWER"),
                TestPin("2", "GND", "GND", "GROUND"),
                TestPin("3", "VOUT", "3V3", "POWER_OUT"),
            ),
            placement=(3000.0, 0.0, 0.0, "Top"),
        ),
        # 输入保护：TVS + 开关
        TestPart(
            uid="d2",
            designator="D2",
            value="SMBJ15CA",
            mpn="SMBJ15CA",
            tags=("静电和浪涌保护(TVS/ESD)", "瞬态抑制二极管"),
            attributes={
                "Type": "TVS",
                "Reverse Stand-Off Voltage (Vrwm)": "15V",
                "Clamping Voltage": "24.4V",
                "Peak Pulse Current (Ipp)": "24.6A",
            },
            pins=(TestPin("1", "1", "12V"), TestPin("2", "2", "GND")),
            placement=(4000.0, 0.0, 0.0, "Top"),
        ),
        TestPart(
            uid="sw1",
            designator="SW1",
            value="Power Switch",
            mpn="KCD1-101",
            tags=("开关", "轻触开关"),
            pins=(TestPin("1", "1", "IN_PLUS"), TestPin("2", "2", "12V")),
            placement=(4100.0, 0.0, 0.0, "Top"),
        ),
        TestPart(
            uid="j2",
            designator="J2",
            value="Power Input",
            mpn="WJ126V-5.0-2P",
            tags=("连接器", "接线端子"),
            pins=(TestPin("1", "1", "GND"), TestPin("2", "2", "IN_PLUS")),
            placement=(4200.0, 0.0, 0.0, "Top"),
        ),
        # 通信：USB-UART 桥
        TestPart(
            uid="u5",
            designator="U5",
            value="CH340E",
            mpn="CH340E",
            tags=("接口芯片", "USB芯片"),
            attributes={
                "LCSC Part Name": "USB转串口芯片 CH340",
                "Description": "USB 转串口芯片",
            },
            pins=(
                TestPin("1", "TXD", "UART_TX"),
                TestPin("2", "RXD", "UART_RX"),
                TestPin("3", "D+", "USB_DP"),
                TestPin("4", "D-", "USB_DM"),
                TestPin("5", "VCC", "5V", "POWER"),
                TestPin("6", "GND", "GND", "GROUND"),
            ),
            placement=(5000.0, 0.0, 0.0, "Top"),
        ),
    ]
