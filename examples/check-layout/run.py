"""用自制 PCB 离线归档复核旁路电容位置。只调用安装包的归档审查与电气测距。"""

import argparse
import json
import sys
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from eda_agent.local_api import execute_local
from eda_agent.pcb_organizer.electrical_layout_audit import audit_electrical_layout


def make_input(path: Path, capacitor_x: int) -> None:
    """构造最小归档记录流，单位为 mil。原理图页留空，仅演示 PCB 端审查。"""
    rows = []

    def emit(kind: str, key: str = "", **data: object) -> None:
        header = {"type": kind}
        if key:
            header["id"] = key
        rows.append(json.dumps(header) + "||" + json.dumps(data) + "|\n")

    def document(kind: str, uid: str, **meta: str) -> None:
        emit("DOCHEAD", docType=kind, uuid=uid, client="offline-example", version="1")
        emit("META", "META", title=uid, **meta)

    document("BOARD", "demo")
    document("SCH", "diagram", board="demo")
    document("SCH_PAGE", "page", schematic="diagram")
    # 各焊盘按编号依次给出封装内偏移和网络，U1.1、U1.2 分别为电源和地。
    parts = {
        "U1": (
            260,
            "负载",
            [(60, 30, "12V"), (60, -30, "GND"), (-60, 30, "EN"), (-60, -30, "OUT")],
        ),
        "J1": (900, "电源输入", [(0, 30, "12V"), (0, -30, "GND")]),
        "J2": (80, "控制接口", [(0, 30, "EN"), (0, -30, "OUT")]),
        "C1": (capacitor_x, "100nF", [(0, 30, "12V"), (0, -30, "GND")]),
    }
    for ref, (_, _, pads) in parts.items():
        document("FOOTPRINT", "fp-" + ref)
        for number, (dx, dy, _) in enumerate(pads, 1):
            emit(
                "PAD",
                f"p{number}",
                num=str(number),
                centerX=dx,
                centerY=dy,
                layerId=1,
                defaultPad={"width": 40, "height": 36, "padType": "RECT"},
            )

    document("PCB", "layout", board="demo", parent="")
    emit("POLY", "edge", layerId=11, path=["R", 0, 600, 1000, 600])
    for ref, (x, value, pads) in parts.items():
        emit(
            "COMPONENT",
            ref,
            x=x,
            y=300,
            layerId=1,
            locked=ref != "C1",
            attrs={"Designator": ref, "Footprint": "fp-" + ref, "Value": value},
        )
        for number, (_, _, net) in enumerate(pads, 1):
            pad_id = json.dumps(["PAD_NET", ref, str(number), f"p{number}"])
            emit("PAD_NET", pad_id, padNet=net)
    with ZipFile(path, "x") as archive:
        archive.writestr("sample.epru", "".join(rows))


def review(home: Path, name: str, x: int) -> tuple[dict, Path]:
    path = home / f"{name}.epro2"
    make_input(path, x)
    report = execute_local(home, "review", {"source": str(path)}, None)
    if report.get("action") != "archive_review" or not report.get("unchanged"):
        raise RuntimeError(report.get("error", "离线审查失败"))
    run = home / "runs" / report["run"]
    board = json.loads((run / "geometry.json").read_text(encoding="utf-8"))
    (bypass,) = audit_electrical_layout(board)["decoupling_checks"]
    geometry = report["facts"]["geometry"]
    if not geometry["outline_verified"] or geometry["bounds"]["count"]:
        raise RuntimeError("板框无法核实或存在越界")
    if (bypass["cap_pwr_pad"], bypass["target_ic_pad"], bypass["target_ic_gnd_pad"]) != (
        "C1.1",
        "U1.1",
        "U1.2",
    ):
        raise RuntimeError("旁路端点与夹具定义不符")
    return {
        "x_mil": {part["des"]: part["x"] for part in board["components"]},
        "pad_overlaps": geometry["pad_overlaps"],
        "geometry_passed": geometry["hard_passed"],
        "bypass": bypass,
    }, run / "before.svg"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="在指定的新目录中保留前后 SVG")
    parser.add_argument("--json", action="store_true", help="输出 JSON 摘要")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="layout-") as folder:
        before, old_svg = review(Path(folder), "before", 878)
        after, new_svg = review(Path(folder), "after", 405)
        if before["x_mil"] != {"U1": 260, "J1": 900, "J2": 80, "C1": 878} or (
            after["x_mil"] != {**before["x_mil"], "C1": 405}
        ):
            raise RuntimeError("器件坐标与输入不符")
        pairs = [
            sorted([f"{row['a']}.{row['a_pad']}", f"{row['b']}.{row['b_pad']}"])
            for row in before["pad_overlaps"]
        ]
        if sorted(pairs) != [["C1.1", "J1.1"], ["C1.2", "J1.2"]] or before["geometry_passed"]:
            raise RuntimeError("未定位到预置的两处焊盘重叠")
        if after["pad_overlaps"] or not after["geometry_passed"]:
            raise RuntimeError("调整后仍有几何冲突")
        far, near = before["bypass"], after["bypass"]
        if (far["status"], near["status"]) != ("CRITICAL", "OK") or any(
            near[k] >= far[k] for k in ("pwr_center_mm", "gnd_center_mm")
        ):
            raise RuntimeError("旁路焊盘距离未按预期改善")
        if args.output:
            args.output.mkdir(parents=True)
            copyfile(old_svg, args.output / "before.svg")
            copyfile(new_svg, args.output / "after.svg")
        if args.json:
            print(
                json.dumps({"offline": True, "before": before, "after": after}, ensure_ascii=False)
            )
            return
        print("A · 小电源板离线复核  |  自制夹具，未写板、未布线")
        print("调整前重叠  " + "、".join(" 与 ".join(p) for p in pairs))
        print(f"只移 C1     x = {before['x_mil']['C1']:g} → {after['x_mil']['C1']:g} mil")
        print(f"焊盘重叠    {len(pairs)} → {len(after['pad_overlaps'])} 对")
        print(
            f"电源中心距  C1.1 至 U1.1  {far['pwr_center_mm']:.3f} → {near['pwr_center_mm']:.3f} mm"
        )
        print(
            f"接地中心距  C1.2 至 U1.2  {far['gnd_center_mm']:.3f} → {near['gnd_center_mm']:.3f} mm"
        )
        if args.output:
            print(f"两份预览图  {args.output}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
