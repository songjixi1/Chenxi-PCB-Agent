"""在临时用户目录用无依赖 wheel 验证 Windows 安装入口。"""

from __future__ import annotations

import hashlib
import json
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import pytest

from scripts.build_local_skill import _copy_support_files

ROOT = Path(__file__).resolve().parents[2]
SKILL = "eda-hardware-agent"
WHEEL = "eda_agent_local-1.0-py3-none-any.whl"
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="需要 Windows PowerShell")


def make_wheel(folder: Path) -> None:
    info = "eda_agent_local-1.0.dist-info"
    files = {
        "eda_agent/__init__.py": "",
        "eda_agent/cli/__init__.py": "",
        "eda_agent/cli/local.py": (
            "import sys\n"
            "assert sys.argv[1:] in (['init', '--install'], ['--help'])\n"
            "print('offline-cli')\n"
        ),
        f"{info}/METADATA": "Metadata-Version: 2.1\nName: eda-agent-local\nVersion: 1.0\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    with ZipFile(folder / WHEEL, "w") as wheel:
        for name, data in files.items():
            wheel.writestr(name, data)
        wheel.writestr(f"{info}/RECORD", "".join(f"{n},,\n" for n in [*files, f"{info}/RECORD"]))


@pytest.fixture
def package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "测试 空间"
    folder = home / "安装 包"
    folder.mkdir(parents=True)
    for key in ("USERPROFILE", "HOME", "TEMP", "TMP", "TMPDIR", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(home))
    for key, sub in (("CODEX_HOME", ".codex"), ("DSH_HOME", ".dsh"), ("EDA_AGENT_HOME", "个人")):
        monkeypatch.setenv(key, str(home / sub))
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.setenv("PIP_CONFIG_FILE", os.devnull)
    monkeypatch.setenv("PIP_NO_CACHE_DIR", "1")
    monkeypatch.delenv("PIP_FIND_LINKS", raising=False)
    _copy_support_files(ROOT, folder, with_examples=True)
    make_wheel(folder)
    return folder


def run_ps(
    folder: Path,
    *args: str | Path,
    fail: bool = False,
    shell: str = "powershell.exe",
    trial: bool = False,
) -> bytes:
    command = [shell, "-NoProfile", "-ExecutionPolicy", "Bypass"]
    # 在启动安装脚本前确认子进程实际使用临时用户目录。
    subprocess.run(
        [*command, "-Command", "if ($HOME -ne $env:USERPROFILE -or $HOME -ne $env:HOME) {exit 1}"],
        check=True,
        cwd=folder,
    )
    script = "try_examples.ps1" if trial else "install.ps1"
    params = [] if trial else ["-PersonalHome", str(folder.parent / "个人")]
    result = subprocess.run(
        [*command, "-File", folder / script, *params, *args],
        cwd=folder,
        capture_output=True,
        timeout=150,
    )
    assert (result.returncode != 0) == fail, (result.stdout, result.stderr)
    return result.stdout + result.stderr


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("examples", [False, True])
def test_build_package(tmp_path: Path, examples: bool) -> None:
    script = ROOT / "scripts/build_local_skill.py"
    target = tmp_path / "打包 结果"
    argv = [str(script), str(target)] + (["--with-examples"] if examples else [])
    with patch.object(sys, "argv", argv), patch("subprocess.run") as pip:
        pip.side_effect = lambda *args, **kwargs: make_wheel(target)
        runpy.run_path(str(script), run_name="__main__")
        pip.assert_called_once()
        assert pip.call_args.args[0][2:4] == ["pip", "wheel"]
    for name in (WHEEL, "第三方声明.md", "安装与调用.md", "install.ps1"):
        assert (target / name).is_file()
    skill = target / SKILL
    source = ROOT / "skill"
    expected = {"SKILL.md": digest(source / "SKILL.md")}
    expected.update(
        {f"references/{p.name}": digest(p) for p in (source / "references").glob("*.md")}
    )
    assert len(expected) > 1
    assert json.loads((skill / "managed-files.json").read_text("utf8")) == expected
    assert all(digest(skill / name) == value for name, value in expected.items())
    assert (target / "try_examples.ps1").is_file() == examples
    assert (target / "examples").exists() == examples
    if examples:
        assert (target / "examples/verify.py").is_file()
        for case in ("check-layout", "power-sense", "desktop-climate", "history-reuse"):
            assert (target / "examples" / case / "run.py").is_file()


def test_install_reuse_upgrade(package: Path) -> None:
    root = package.parent / "技能 集"
    base = package.parent / "指定 解释器"
    subprocess.run([sys.executable, "-I", "-m", "venv", "--without-pip", base], check=True)
    run_ps(package, "-SkillsRoot", root, "-Python", base / "Scripts/python.exe")
    dest = root / SKILL
    state = dest / "runtime.txt"
    exe = state.read_text("utf-8")
    assert exe == state.read_text("utf-8-sig") == exe.strip()
    assert "测试 空间" in exe and Path(exe).is_file()
    result = subprocess.run(
        [exe, "-I", "-m", "eda_agent.cli.local", "--help"],
        check=True,
        capture_output=True,
    )
    assert b"offline-cli" in result.stdout
    state.write_text(f"  {exe} \n", "utf-8-sig")
    run_ps(package, "-SkillsRoot", root)
    assert state.read_bytes() == exe.encode()
    manifest = dest / "managed-files.json"
    old = json.loads(manifest.read_text("utf8"))
    refs = dest / "references"
    for name in ("deprecated.md", "edited_by_user.md"):
        (refs / name).write_text("旧版", "utf8")
        old[f"references/{name}"] = digest(refs / name)
    for custom in (refs / "edited_by_user.md", refs / "my_custom.md", dest / "personal.md"):
        custom.write_text("用户", "utf8")
    old["references/../personal.md"] = digest(dest / "personal.md")
    manifest.write_text(json.dumps(old), "utf8")
    (refs / "local.md").write_text("旧版", "utf8")
    output = run_ps(package, "-SkillsRoot", root)
    assert b"edited_by_user.md" in output
    assert not (refs / "deprecated.md").exists()
    for custom in (refs / "edited_by_user.md", refs / "my_custom.md", dest / "personal.md"):
        assert custom.read_text("utf8") == "用户"
    assert digest(refs / "local.md") == digest(package / SKILL / "references/local.md")
    assert digest(manifest) == digest(package / SKILL / manifest.name)
    assert state.read_bytes() == exe.encode()
    if shutil.which("pwsh.exe"):
        run_ps(package, "-SkillsRoot", root, shell="pwsh.exe")
        assert state.read_bytes() == exe.encode()


def test_all_hosts_preflight(package: Path) -> None:
    home = package.parent
    targets = [home / host / "skills" / SKILL for host in (".codex", ".dsh", ".workbuddy-ai")]
    first, second, last = targets
    first.mkdir(parents=True)
    isolated = home / "预检"
    subprocess.run([sys.executable, "-I", "-m", "venv", "--without-pip", isolated], check=True)
    candidate = str(isolated / "Scripts/python.exe")
    (first / "runtime.txt").write_text(candidate, "utf8")
    (first / "SKILL.md").write_bytes(b"original")
    last.mkdir(parents=True)
    (last / "SKILL.md").write_bytes(b"private")
    for extra in ([], ["-SharedRuntime", candidate]):
        assert b"runtime.txt" in run_ps(package, "-Target", "all", *extra, fail=True)
        assert (last / "SKILL.md").read_bytes() == b"private"
        assert not (last / "runtime.txt").exists()
    (last / "runtime.txt").write_text(str(home / "missing.exe"), "utf8")
    assert b"missing.exe" in run_ps(package, "-Target", "all", fail=True)
    assert (first / "SKILL.md").read_bytes() == b"original"
    assert not second.exists()
    shutil.rmtree(first)
    shutil.rmtree(last)
    output = run_ps(package, "-Target", "all", "-Python", sys.executable)
    for label in (
        b"codex",
        b"dsh",
        b"deepseek",
        b"workbuddy",
        b"-Target claude",
        b"-Target antigravity",
    ):
        assert label in output
    assert all((dest / "SKILL.md").is_file() for dest in targets)
    assert len({(dest / "runtime.txt").read_bytes() for dest in targets}) == 1
    assert not (home / ".claude").exists() and not (home / ".gemini").exists()


def test_invalid_input(package: Path) -> None:
    root = package.parent / "skills"
    invalid = package / "invalid.cmd"
    invalid.write_bytes(b"@exit /b 1\r\n")
    assert b"Python 3.11" in run_ps(package, "-SkillsRoot", root, "-Python", invalid, fail=True)
    assert b"Python 3.11" in run_ps(package, "-Python", invalid, trial=True, fail=True)
    (package / WHEEL).unlink()
    run_ps(package, "-SkillsRoot", root, fail=True)
    assert not root.exists() and not (package / ".trial").exists()
    assert not (package.parent / "个人").exists()
    assert not list(package.parent.glob("eda-runtime-*"))


def test_trial_state(package: Path) -> None:
    (package / "examples/verify.py").write_text(
        "import sys, pathlib\n"
        """pathlib.Path(sys.argv[-1]).write_text('{"passed": true, "cases": {}}', 'utf8')\n""",
        "utf8",
    )
    run_ps(package, "-Python", sys.executable, trial=True)
    state = package / ".trial/trial.txt"
    assert state.read_bytes() == WHEEL.encode()
    run_ps(package, trial=True)


def test_python_fallback(package: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 只替换命令查找。让真实 Python 执行脚本中的探测表达式，模拟不同版本与位数。
    probes = []
    for name in ("install.ps1", "try_examples.ps1"):
        source = (package / name).read_text("utf-8-sig")
        start = source.index("function Find-CompatiblePython")
        probes.append(source[start : source.index("\n}", start) + 2])
    assert probes[0] == probes[1]
    monkeypatch.setenv("TEST_PYTHON", sys.executable)
    harness = r"""
function Get-Command($name, $CommandType, $ErrorAction) {
    $script:launcher = $name
    return @{Source = 'Invoke-ProbeStub'}
}
function Invoke-ProbeStub {
    $version = if ($args[0] -eq '-I') { 'default' } else { $args[0] }
    $script:attempts += "$script:launcher/$version"
    $setup = switch ($version) {
        'default' { 'sys.version_info=(3,13)' }
        '-3.12'   { 'sys.version_info=(3,12); sys.maxsize=2**31-1' }
        '-3.11'   { 'sys.version_info=(3,11); sys.maxsize=2**63-1' }
    }
    & $env:TEST_PYTHON -I -c "import sys; $setup; $($args[-1])"
}
$script:attempts = @()
$choice = Find-CompatiblePython
if ($choice.Flags[0] -ne '-3.11') { exit 1 }
if (($script:attempts -join ',') -ne 'python.exe/default,py.exe/-3.12,py.exe/-3.11') { exit 2 }
"""
    script = package / "probe.ps1"
    script.write_text(probes[0] + harness, "utf-8-sig")
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script],
        cwd=package,
        check=True,
    )
