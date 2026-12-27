"""在自制四驱板接口上演示电池采样计算与接网预检。全程离线。"""

import argparse
import json
import sys
from copy import deepcopy
from math import isclose
from pathlib import Path
from tempfile import TemporaryDirectory

from eda_agent.local_api import execute_local

# 示例给定工况，不能据此认定任何具体主控的额定值或采样配置。
SPEC = {
    "vin_min_v": 9.0,
    "vin_nom_v": 11.1,
    "vin_max_v": 12.6,
    "adc_vref_v": 2.46,
    "adc_max_input_v": 2.46,
    "adc_resolution_bits": 12,
    "r_top_ohm": 47000,
    "r_bottom_ohm": 10000,
    "resistor_tolerance_pct": 1,
    "rated_power_w": 0.1,
    "adc_sample_cap_pf": 3.3,
    "adc_switch_ohm": 500,
    "sample_time_ns": 500,
    "filter_cap_value": "100nF",
    "filter_cap_rated_v": 50,
}


def calculate(home: Path, top: int) -> dict:
    spec = {**SPEC, "r_top_ohm": top}
    result = execute_local(home, "synthesize", {"divider": spec}, None)
    if not result.get("ok"):
        raise RuntimeError(result.get("error", "分压计算失败"))
    divider = result["divider"]
    # 独立复算最坏分压上界。低侧电阻取正偏差，高侧取负偏差。
    tol = spec["resistor_tolerance_pct"] / 100
    lower = spec["r_bottom_ohm"] * (1 + tol)
    upper_v = spec["vin_max_v"] * lower / (lower + top * (1 - tol))
    if not isclose(divider["results"]["v_adc_worst_max_v"], upper_v, abs_tol=0.00005):
        raise RuntimeError("最坏输入电压与独立复算不符")
    return divider


def check_wiring(home: Path, divider: dict) -> dict:
    selected = divider["selection"]
    values = (
        selected["r_top_value"],
        selected["r_bottom_value"],
        divider["filter_cap_check"]["value"],
    )
    if values != ("47k", "10k", "100nF"):
        raise RuntimeError("参数改变后须先核对物料绑定")
    blueprint = {
        "name": "四驱板电池采样",
        "allowed_host_nets": ["12V", "GND"],
        "host_pin_links": [{"designator": "U_MCU", "pin": "47", "net": "VBAT_ADC"}],
        "components": [
            {
                "designator": "R_VS1",
                "value": values[0],
                "supplier_part": "C25819",
                "pins": {"1": "12V", "2": "VBAT_ADC"},
            },
            {
                "designator": "R_VS2",
                "value": values[1],
                "supplier_part": "C25804",
                "pins": {"1": "VBAT_ADC", "2": "GND"},
            },
            {
                "designator": "C_VS1",
                "value": values[2],
                "supplier_part": "C14663",
                "pins": {"1": "VBAT_ADC", "2": "GND"},
            },
        ],
    }
    # 漏接负例只改滤波电容地端，确认预检能指出具体引脚。
    broken = deepcopy(blueprint)
    broken["components"][2]["pins"]["2"] = ""
    invalid = execute_local(home, "synthesize", {"blueprint": broken}, None)
    if invalid.get("ok") or invalid.get("script_file") or invalid["blueprint"]["validated"]:
        raise RuntimeError("漏接蓝图意外通过")
    (reason,) = invalid["blueprint"]["wiring_issues"]
    if "C_VS1.2" not in reason:
        raise RuntimeError("未定位到漏接的电容地端")

    checked = execute_local(home, "synthesize", {"blueprint": blueprint}, None)
    if not checked.get("ok") or not checked["blueprint"]["validated"]:
        raise RuntimeError(checked.get("error") or checked["blueprint"]["blockers"])
    if checked.get("live_execution") or not Path(checked["script_file"]).is_file():
        raise RuntimeError("蓝图预检结果异常")
    nets = checked["blueprint"]["expected_net_endpoints"]
    if {net: sorted(pins) for net, pins in nets.items()} != {
        "12V": ["R_VS1.1"],
        "GND": ["C_VS1.2", "R_VS2.2"],
        "VBAT_ADC": ["C_VS1.1", "R_VS1.2", "R_VS2.1", "U_MCU.47"],
    }:
        raise RuntimeError("三条网络的预期端点不符")
    return {"rejected": reason, "expected_net_endpoints": nets}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="输出 JSON 摘要")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="power-sense-") as folder:
        home = Path(folder)
        bad = calculate(home, 39000)
        if bad["passed"] or not bad["blockers"] or bad["results"]["headroom_below_limit_v"] >= 0:
            raise RuntimeError("错误阻值未触发 ADC 超限")
        good = calculate(home, SPEC["r_top_ohm"])
        sample = good["sampling_check"]
        if (
            not good["passed"]
            or good["warnings"]
            or good["unknowns"]
            or sample["status"] != "PASS"
            or good["results"]["headroom_below_limit_v"] <= 0
            or good["filter_cap_check"]["voltage_margin_status"] != "PASS"
        ):
            raise RuntimeError("推荐组合仍有风险或缺少计算条件")
        wiring = check_wiring(home, good)

    result = good["results"]
    if args.json:
        print(
            json.dumps(
                {
                    "offline": True,
                    "inputs": SPEC,
                    "rejected": bad["blockers"],
                    "results": result,
                    "selection": good["selection"],
                    "sampling": sample,
                    "wiring": wiring,
                },
                ensure_ascii=False,
            )
        )
        return
    print("B · 四驱板电池采样  |  离线计算与蓝图预检，未写板")
    print(
        f"输入范围    {SPEC['vin_min_v']} 至 {SPEC['vin_max_v']} V，电阻容差 ±{SPEC['resistor_tolerance_pct']}%"
    )
    print(f"39k / 10k   {bad['blockers'][0]}")
    print(
        f"47k / 10k   最坏 {result['v_adc_worst_max_v']:.4f} V，余量 {result['headroom_below_limit_v']:.4f} V"
    )
    print(
        f"采样估算    需 {sample['required_half_lsb_settling_ns']:.2f} ns，给定 {sample['configured_sample_time_ns']:g} ns"
    )
    print(f"漏接定位    {wiring['rejected']}")
    print("修正后预检  VBAT_ADC 接 " + "、".join(wiring["expected_net_endpoints"]["VBAT_ADC"]))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
