"""Windows CI contract and offline kit contents."""

import hashlib
import importlib
import json
import re
import runpy
import sys
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = Path(".github/workflows/windows-ci.yml")


def test_windows_workflow() -> None:
    repo = ROOT
    source = (repo / WORKFLOW).read_text("utf-8")
    assert "\t" not in source
    assert not re.search(r"(?i)[a-z]:[\\/]|\\\\|/(?:home|Users|tmp)/\w", source)
    assert not re.search(
        r"(?i)secrets\s*(?:\.|\[)|api[_-]?key|password|token\s*[:=]|gh[pousr]_|sk-\w{16}", source
    )
    if find_spec("yaml"):
        workflow = importlib.import_module("yaml").safe_load(source)
        assert set(workflow["on"]) == {"push", "pull_request", "workflow_dispatch"}
        job = workflow["jobs"]["offline"]
        assert job["runs-on"] == "windows-latest"
        assert job["strategy"]["matrix"]["python-version"] == ["3.11", "3.12"]
        assert all("run" in step or "uses" in step for step in job["steps"])
        for item in job["steps"]:
            if item.get("shell") == "python":
                compile(item["run"], item["name"], "exec")

    assert (
        '"on":\n  push:\n    branches: [main]\n  pull_request:\n    branches: [main]\n  workflow_dispatch:'
        in source
    )
    assert "jobs:\n  offline:\n    runs-on: windows-latest" in source
    assert '      matrix:\n        python-version: ["3.11", "3.12"]' in source
    gates = ["python scripts/check.py"]
    steps = [
        "uses: actions/checkout@v4",
        "uses: actions/setup-python@v5",
        "architecture: x64",
        "$env:RUNNER_TEMP",
        "TEMP=$root/",
        "TMP=$root/",
        "EDA_AGENT_HOME=$root/",
        "python -m pip install --upgrade pip",
        'python -m pip install -e ".[dev]"',
        *gates,
        "python scripts/build_local_skill.py --with-examples",
        "eda_agent_local-*.whl",
        "managed-files.json",
        "python -m venv",
        'pip install "$env:WHEEL"',
        "-I -X utf8 examples/verify.py --report",
        'report["passed"] is True',
    ]
    active = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
    for step in steps:
        _, found, active = active.partition(step)
        assert found, f"Missing or out of order: {step}"
    for notice in ("LICENSE", "NOTICE.md", "THIRD_PARTY_NOTICES.md"):
        assert notice in source


def test_kit_with_examples(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kit = tmp_path / "kit"
    script = ROOT / "scripts/build_local_skill.py"
    monkeypatch.setattr(sys, "argv", [str(script), "--with-examples", str(kit)])
    # Keep pytest offline. CI builds and installs the wheel in a separate step.
    with patch("subprocess.run") as build_wheel:
        runpy.run_path(str(script), run_name="__main__")
    build_wheel.assert_called_once()
    command = build_wheel.call_args.args[0]
    assert command[1:4] == ["-m", "pip", "wheel"]
    assert Path(command[command.index("--wheel-dir") + 1]) == kit

    skill = kit / "eda-hardware-agent"
    refs = list((ROOT / "skill/references").glob("*.md"))
    assert refs
    docs = [ROOT / "skill/SKILL.md", *refs]
    expected = {}
    for doc in docs:
        relative = doc.relative_to(ROOT / "skill")
        assert (skill / relative).read_bytes() == doc.read_bytes()
        expected[relative.as_posix()] = hashlib.sha256(doc.read_bytes()).hexdigest()
    assert json.loads((skill / "managed-files.json").read_text("utf-8")) == expected
    for name in ("install.ps1", "try_examples.ps1", "第三方声明.md", "安装与调用.md"):
        assert (kit / name).read_bytes()
    inputs = [
        "verify.py",
        "desktop-climate/before.epro2",
        "desktop-climate/after.epro2",
        "desktop-climate/plan.json",
        "workbench-demo/README.md",
        "workbench-demo/run.py",
    ]
    for case in ("check-layout", "power-sense", "desktop-climate", "history-reuse"):
        inputs.extend([f"{case}/run.py", f"{case}/README.md"])
    for name in inputs:
        assert (kit / "examples" / name).read_bytes() == (ROOT / "examples" / name).read_bytes()
