"""在项目根目录运行离线检查，任一环节失败即停止。"""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    scratch = ROOT / ".work" / "temp"
    scratch.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update(
        TEMP=str(scratch),
        TMP=str(scratch),
        TMPDIR=str(scratch),
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUTF8="1",
        PIP_DISABLE_PIP_VERSION_CHECK="1",
    )
    targets = [ROOT / "src", ROOT / "tests", ROOT / "scripts"]
    contracts = ROOT / "contracts"
    if contracts.is_dir():
        targets.append(contracts)
    else:
        print("公共契约目录尚未建立，本次只检查现有源码、测试及脚本。", flush=True)
    commands = [
        ("pip", "check"),
        ("ruff", "check", str(ROOT)),
        ("ruff", "format", "--check", str(ROOT)),
        ("mypy", *map(str, targets)),
        ("pytest", "-q", str(ROOT / "tests" / "unit")),
    ]
    for module, *args in commands:
        print(f"正在运行 {module} …", flush=True)
        result = subprocess.run(
            [sys.executable, "-B", "-m", module, *args], cwd=ROOT, env=env, check=False
        )
        if result.returncode:
            return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
