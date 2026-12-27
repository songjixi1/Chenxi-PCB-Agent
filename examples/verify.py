"""用实际安装的解释器离线复核四例。可选核对同一套题的宿主作答。"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import subprocess
import sys
from importlib.metadata import distribution
from pathlib import Path
from typing import Any
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parent
CASES = dict(A="check-layout", B="power-sense", C="desktop-climate", D="history-reuse")
EXPECTED = {
    "A": dict(overlap_pairs=[2, 0], power_mm=2.159),
    "B": dict(top_ohm=47000, max_v=2.2472, missing="C_VS1.2"),
    "C": dict(pins=[17, 21], wrong=["J2.3", "J2.4"]),
    "D": dict(inherited=5, resistors=["R32", "R31"], ambiguous=["R31", "R99"], remaining=4),
}


def digest(files: dict[str, bytes]) -> str:
    hashes = {key: hashlib.sha256(data).hexdigest() for key, data in files.items()}
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()


def identify() -> dict[str, str]:
    """用安装文件及实际输入辨认版本，不依赖本地 Git 状态或压缩包时间戳。"""
    dist = distribution("eda-agent-local")
    entries = {
        str(f): Path(dist.locate_file(f)).read_bytes()
        for f in dist.files or []
        if str(f).startswith(("eda_agent/", "contracts/")) and f.suffix != ".pyc"
    }
    if "eda_agent/cli/local.py" not in entries or "contracts/__init__.py" not in entries:
        raise ValueError("请用安装包 runtime.txt 的 Python 运行，未检测到完整安装。")
    wheels = list(ROOT.parent.glob("eda_agent_local-*.whl"))
    if wheels:
        if len(wheels) != 1:
            raise ValueError("同目录存在多个安装包，无法确认复测版本。")
        with ZipFile(wheels[0]) as wheel:
            packaged = {
                name: wheel.read(name)
                for name in wheel.namelist()
                if name.startswith(("eda_agent/", "contracts/")) and not name.endswith("/")
            }
        if packaged != entries:
            raise ValueError("实际安装与随附安装包内容不同，请核实 runtime.txt。")
    files = [ROOT / "verify.py", ROOT / "同题复核.md"]
    files.extend(ROOT / name / "run.py" for name in CASES.values())
    files.extend(ROOT / "desktop-climate" / f for f in ("before.epro2", "after.epro2", "plan.json"))
    return dict(
        version=dist.version,
        code=digest(entries),
        inputs=digest({f.relative_to(ROOT).as_posix(): f.read_bytes() for f in files}),
    )


def facts(case: str, row: dict[str, Any]) -> dict[str, Any]:
    if case == "A":
        return dict(
            overlap_pairs=[len(row[k]["pad_overlaps"]) for k in ("before", "after")],
            power_mm=round(row["after"]["bypass"]["pwr_center_mm"], 3),
        )
    if case == "B":
        return dict(
            top_ohm=row["inputs"]["r_top_ohm"],
            max_v=round(row["results"]["v_adc_worst_max_v"], 4),
            missing="C_VS1.2" if "C_VS1.2" in str(row["wiring"]["rejected"]) else None,
        )
    if case == "C":
        return dict(
            pins=[row["before_pins"], row["after_pins"]],
            wrong=sorted(f"{x['designator']}.{x['pin']}" for x in row["counterexample"]["diffs"]),
        )
    return dict(
        inherited=row["inherited"],
        resistors=[row["mapping"][k] for k in ("R1", "R2")],
        ambiguous=sorted(row["ambiguous"]["candidates"]),
        remaining=row["remaining"],
    )


def agrees(want: Any, got: Any) -> bool:
    if isinstance(want, dict):
        return (
            isinstance(got, dict)
            and want.keys() == got.keys()
            and all(agrees(v, got[k]) for k, v in want.items())
        )
    if isinstance(want, list):
        return (
            isinstance(got, list)
            and len(want) == len(got)
            and all(agrees(a, b) for a, b in zip(want, got, strict=True))
        )
    if type(want) in (float, int):
        return type(got) in (float, int) and math.isclose(want, got, rel_tol=0, abs_tol=1e-7)
    return want is not None and want == got


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, help="保存不含本机路径的复测记录，须为新文件")
    parser.add_argument("--answer", type=Path, help="另核对模型答卷，不据此自动认定厂商")
    parser.add_argument("--identity", action="store_true", help="仅查看版本、程序和输入指纹")
    args = parser.parse_args()
    if not sys.flags.isolated:
        parser.error("使用安装的 Python，并加 -I 隔离本地源码。")
    identity = identify()
    if args.identity:
        print(json.dumps(identity))
        return 0
    answers = None
    if args.answer:
        data = json.loads(args.answer.read_text("utf-8-sig"))
        if data.get("identity") != identity:
            parser.error("答卷对应不同的程序或样例，不能合并评分。")
        answers = data.get("answers")
        if not isinstance(answers, dict) or set(answers) != set(CASES):
            parser.error("答卷必须包含 A 至 D 四题。")
    if args.report and args.report.exists():
        parser.error("记录已存在，请另取新文件名。")
    runs = {}
    for case, name in CASES.items():
        script = ROOT / name / "run.py"
        cmd = ["-I", "-X", "utf8", str(script), "--json"]
        record: dict[str, Any] = dict(
            command=f"python -I -X utf8 examples/{name}/run.py --json",
            expected_exit=0,
            passed=False,
        )
        runs[case] = record
        try:
            result = subprocess.run([sys.executable, *cmd], capture_output=True, timeout=90)
            record["exit"] = result.returncode
            if not result.returncode:
                observed = facts(case, json.loads(result.stdout))
                record["observed"] = observed
                record["tool_matches"] = agrees(EXPECTED[case], observed)
                if answers is not None:
                    record["answer_matches"] = agrees(EXPECTED[case], answers[case])
                record["passed"] = record["tool_matches"] and record.get("answer_matches", True)
        except (ValueError, TypeError, KeyError, OSError, subprocess.TimeoutExpired) as exc:
            record["error"] = type(exc).__name__
        if not record["passed"]:
            print(f"{case} 未通过，单项复查请运行 {record['command']}", file=sys.stderr)
    report = dict(
        identity=identity,
        offline=True,
        native_write=False,
        mode="离线工具复测" if answers is None else "答卷对照，厂商身份未核验",
        cases=runs,
        passed=all(item["passed"] for item in runs.values()),
    )
    encoded = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report:
        with args.report.open("x", encoding="utf-8") as output:
            output.write(encoded + "\n")
    print(encoded)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
