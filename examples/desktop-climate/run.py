"""用已安装的硬件助手离线重放 SHT40 扩展接口改版。加 --json 输出复核摘要。"""

from __future__ import annotations

import argparse
import json
from copy import deepcopy
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from eda_agent.eco_engine.revision_workflow import verify_graph_board
from eda_agent.historical_assets.project_parser import parse_layout_board
from eda_agent.local_api import execute_local

Row = dict[str, Any]
J2_PINS = {"1": "GND", "2": "3V3", "3": "SCL", "4": "SDA"}
DIFF_FIELDS = (
    "kept_pin_diffs",
    "missing_removals",
    "missing_additions",
    "unexpected_additions",
    "bidirectional_pcb_missing",
)


def replay(home: Path, directory: Path, spec: Row) -> tuple[Row, Row]:
    """只传案例的设计字段，归档和核验运行号始终由本次离线运行指定。"""
    request = dict(
        archive=str(directory / "before.epro2"),
        intent=spec["intent"],
        keep_components=spec["keep_components"],
        add_subcircuit=spec["add_subcircuit"],
        execute=False,
    )
    plan = execute_local(home, "eco", request, None)
    if not plan.get("ok") or not plan.get("validated"):
        raise ValueError(f"改版计划未通过预检，{plan.get('error') or plan.get('blockers')}")
    check = execute_local(
        home,
        "eco",
        dict(
            plan_run=plan["run"], verify_after_archive=str(directory / "after.epro2"), execute=False
        ),
        None,
    )
    if "passed" not in check:
        raise ValueError(f"归档核验未完成，{check.get('error')}")
    return plan, check


def read_parts(board: Row) -> dict[str, Row]:
    parts = {part["des"]: part for part in board["components"]}
    if not parts or "" in parts or len(parts) != len(board["components"]):
        raise ValueError("归档内的位号缺失或重复")
    return parts


def check_parts(directory: Path, spec: Row, plan: Row, check: Row) -> Row:
    before_path = directory / "before.epro2"
    before = parse_layout_board(before_path)
    baseline = verify_graph_board(before_path, before)
    if not baseline["passed"]:
        raise ValueError(f"改前原理图与 PCB 未通过逐脚核对，{baseline['diffs']}")
    old = read_parts(before)
    new = read_parts(parse_layout_board(directory / "after.epro2"))
    keep = sorted(spec["keep_components"])
    added = {part["designator"]: part["pins"] for part in spec["add_subcircuit"]["components"]}
    if sorted(old) != keep or plan["keep_components"] != keep:
        raise ValueError(f"保留清单与原板不符，原板 {sorted(old)}，清单 {keep}")
    if new.keys() != old.keys() | added.keys():
        raise ValueError(
            f"改后位号与计划不符，差异 {sorted(new.keys() ^ (old.keys() | added.keys()))}"
        )

    # 原件未授权移动。逐项严格检查，不套用新布局的定位容差。
    fields = {
        "uid": "器件身份",
        "mpn": "型号",
        "val": "参数",
        "part_identity": "物料属性",
        "fp_uuid": "封装",
        "x": "横坐标",
        "y": "纵坐标",
        "ang": "角度",
        "side": "板面",
        "locked": "锁定状态",
        "pin_nets": "原有脚网",
    }
    for des in keep:
        for key, title in fields.items():
            if old[des][key] != new[des][key]:
                raise ValueError(f"{des} 的{title}变化，{old[des][key]} → {new[des][key]}")
    observed = {des: dict(sorted(new[des]["pin_nets"].items())) for des in added}
    if observed != added:
        raise ValueError(f"新增器件脚网不符，计划 {added}，归档 {observed}")
    if observed.get("J2") != J2_PINS:
        raise ValueError(f"J2 不符合四针扩展口定义，要求 {J2_PINS}")
    # 两份图板和计划可能同时把新增脚接在孤立的同名网上，逐一列出原有端点。
    endpoints: dict[str, list[str]] = {}
    for pin, net in observed["J2"].items():
        endpoints[net] = sorted(
            f"{des}.{num}"
            for des in keep
            for num, name in old[des]["pin_nets"].items()
            if name == net
        )
        if not endpoints[net]:
            raise ValueError(f"J2.{pin} 的 {net} 没有原板端点")
    after = check["graph_board"]
    if not after["passed"] or after["pcb_pins"] != plan["expected_endpoint_count"]:
        raise ValueError("改后图板核对或引脚覆盖不完整")
    if baseline["pcb_pins"] != plan["before_endpoint_count"]:
        raise ValueError("改前端点表未覆盖全部物理引脚")
    return dict(
        kept=keep,
        added=observed,
        original_endpoints=endpoints,
        graph_board=dict(before=baseline, after=after),
        before_pins=baseline["pcb_pins"],
        expected_pins=plan["expected_endpoint_count"],
        after_pins=after["pcb_pins"],
        verdict=check["verdict"],
    )


def run(directory: Path) -> Row:
    spec = json.loads((directory / "plan.json").read_text(encoding="utf-8-sig"))
    if not isinstance(spec, dict) or not isinstance(spec.get("add_subcircuit"), dict):
        raise ValueError("plan.json 缺少新增子电路 add_subcircuit")
    if any(spec.get(k) for k in ("execute", "remove_components", "remove_modules", "value_edits")):
        raise ValueError("此案例只离线核验新增器件，不支持执行、删除或改值")
    with TemporaryDirectory(prefix="desktop-climate-") as temp:
        # Windows 的 TEMP 可能是 8.3 短路径。执行和复核使用同一个完整路径。
        home = Path(temp).resolve(strict=True)
        plan, check = replay(home, directory, spec)
        if not check["ok"] or not check["passed"] or check["verdict"] != "ECO_VERIFIED":
            diffs = [row for key in (*DIFF_FIELDS, "added_pin_diffs") for row in check[key]]
            diffs.extend(check.get("component_diffs", []))
            diffs.extend(check["graph_board"]["diffs"])
            raise ValueError(f"改前、计划与改后归档不符，{diffs}")
        summary = check_parts(directory, spec, plan, check)

        # 仅在内存中对调预期网络。用原始输入重新生成计划，保持改后归档相同。
        wrong = deepcopy(spec)
        j2 = next(p for p in wrong["add_subcircuit"]["components"] if p["designator"] == "J2")
        pins = j2["pins"]
        pins["3"], pins["4"] = pins["4"], pins["3"]
        _, rejected = replay(home, directory, wrong)
        diffs = rejected["added_pin_diffs"]
        failures = {
            (d["designator"], d["pin"], d["issue"], d.get("expected_net"), d.get("actual_net"))
            for d in diffs
        }
        expected = {("J2", pin, "NET_MISMATCH", pins[pin], J2_PINS[pin]) for pin in ("3", "4")}
        if (
            rejected["passed"] is not False
            or rejected["verdict"] != "ECO_SCOPE_OR_NET_MISMATCH"
            or any(rejected[key] for key in DIFF_FIELDS)
            or not rejected["graph_board"]["passed"]
            or len(diffs) != 2
            or failures != expected
        ):
            raise ValueError(f"反例未准确检出 J2.3 与 J2.4 接反，{rejected}")
        return dict(
            ok=True,
            mode="离线归档复核",
            intent=plan["intent"],
            **summary,
            counterexample=dict(verdict=rejected["verdict"], diffs=diffs),
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="将复核摘要以 JSON 输出到终端")
    args = parser.parse_args()
    try:
        report = run(Path(__file__).resolve().parent)
        report["version"] = version("eda-agent-local")
    except (OSError, ValueError, TypeError, KeyError) as exc:
        report = dict(ok=False, error=str(exc))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif not report["ok"]:
        print(f"离线复核未通过，{report['error']}")
    else:
        print(f"SHT40 温湿度板 · 硬件助手 {report['version']} · 离线归档复核")
        print(report["intent"])
        print(
            f"保留 {len(report['kept'])} 件（{'、'.join(report['kept'])}），物料、位姿和原有脚网未变。"
        )
        for des, pins in report["added"].items():
            if des == "J2":
                print("新增 J2 扩展口，原板对应引脚如下。")
                for pin, net in pins.items():
                    print(f"  J2.{pin}  {net}    {'、'.join(report['original_endpoints'][net])}")
            else:
                print(f"新增 {des}，" + "、".join(f"{pin} 脚 {net}" for pin, net in pins.items()))
        print(
            f"改前 {report['before_pins']} 脚，计划 {report['expected_pins']} 脚，"
            f"改后 {report['after_pins']} 脚。三方核对通过，前后原理图与 PCB 分别逐脚一致。"
        )
        print("反例已拦截。仅在第二份计划里对调 J2 的时钟线与数据线，使用同一份改后归档。")
        for diff in report["counterexample"]["diffs"]:
            print(f"  J2.{diff['pin']}  错误计划 {diff['expected_net']}，归档 {diff['actual_net']}")
        print("未启动 EDA，未写工程或库。此结果不含布线和原生 DRC 验收。")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
