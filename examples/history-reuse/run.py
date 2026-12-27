"""从脱敏工程提取局部布局，验证改位号、换顺序、旋转和歧义。只计算候选。"""

from __future__ import annotations

import argparse
import json
from copy import deepcopy
from pathlib import Path
from typing import Any

from eda_agent.historical_assets.project_parser import parse_layout_board
from eda_agent.pcb_organizer.history_layout import inherit_native_module_layout

Row = dict[str, Any]


def run() -> Row:
    base = Path(__file__).resolve().parents[1] / "desktop-climate"
    source = parse_layout_board(base / "before.epro2")
    target = parse_layout_board(base / "after.epro2")
    renamed = {"U1": "U21", "R1": "R32", "R2": "R31", "C1": "C12", "C2": "C11"}
    parts = target["components"]
    for part in parts:
        if part["des"] in renamed:
            part["des"] = renamed[part["des"]]
            part["uid"] = "demo-" + part["des"]
    # 不借用目标位置推断对应关系。两只 10 kΩ 的上拉分别接时钟与数据。
    original = {p["des"]: p for p in source["components"]}
    anchor = original["U1"]
    goal = (1200.0, 500.0, 90.0)

    def candidate() -> Row:
        return inherit_native_module_layout(target, source, [("U21", "U1", goal)])

    first = candidate()
    parts.reverse()
    second = candidate()
    poses = first["inherited_poses"]
    if poses != second["inherited_poses"] or set(poses) != set(renamed.values()):
        raise ValueError("目标器件顺序影响了继承结果，或存在漏件、额外器件")
    mapping = {m["ref"]: m["target"] for m in first["mappings"]}
    if mapping != {k: v for k, v in renamed.items() if k != "U1"}:
        raise ValueError(f"外围件对应关系不符，实测 {mapping}")
    for old, new in renamed.items():
        p = original[old]
        # 此夹具的源锚点为 0°。独立核对旋转后的每个相对偏移。
        wanted = (
            goal[0] - (p["y"] - anchor["y"]),
            goal[1] + (p["x"] - anchor["x"]),
            (p["ang"] + 90) % 360,
        )
        if any(abs(a - b) > 1e-6 for a, b in zip(poses[new], wanted, strict=True)):
            raise ValueError(f"{new} 的 90° 变换不符")
    duplicate = deepcopy(next(p for p in parts if p["des"] == "R31"))
    duplicate.update(des="R99", uid="demo-R99")
    parts.append(duplicate)
    ambiguous = candidate()
    remaining = ambiguous["inherited_poses"]
    if remaining != {k: v for k, v in poses.items() if k != "R31"}:
        raise ValueError("出现相同接法的第二只上拉后错误强配，或破坏了无歧义的布局")
    skipped = [r for r in ambiguous["skipped"] if r["ref"] == "R2"]
    if len(skipped) != 1 or set(skipped[0]["candidates"]) != {"R31", "R99"}:
        raise ValueError("没有列出造成歧义的两只候选")
    return dict(
        offline=True,
        inherited=len(poses),
        mapping=mapping,
        reversed_order_equal=True,
        angle_deg=90,
        ambiguous=skipped[0],
        remaining=len(remaining),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="输出结构化复核结果")
    args = parser.parse_args()
    result = run()
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print("D · 历史布局复用　仅在内存中变更目标数据，未写工程或库")
        print(f"旋转 90° 后继承 {result['inherited']} 件，逆序一致。逐件映射 {result['mapping']}")
        print(
            f"R2 有两只等价候选 {result['ambiguous']['candidates']}，保留其余 {result['remaining']} 件。"
        )
