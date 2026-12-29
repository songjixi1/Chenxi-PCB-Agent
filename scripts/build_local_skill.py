"""从公开版仓库构建本地安装目录。"""

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _copy_support_files(repo: Path, target: Path, *, with_examples: bool) -> None:
    """按安装包目录结构复制说明、受管清单、安装器及可选案例。"""
    out = target / "eda-hardware-agent"
    out.mkdir(parents=True, exist_ok=True)
    for notice in ("LICENSE", "NOTICE.md", "THIRD_PARTY_NOTICES.md"):
        shutil.copyfile(repo / notice, target / notice)
        shutil.copyfile(repo / notice, out / notice)
    shutil.copyfile(repo / "skill/SKILL.md", out / "SKILL.md")
    (out / "references").mkdir(exist_ok=True)
    for file in sorted((repo / "skill/references").glob("*.md")):
        shutil.copyfile(file, out / "references" / file.name)
    managed = {
        path.relative_to(out).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in [out / "SKILL.md", *sorted((out / "references").glob("*.md"))]
    }
    (out / "managed-files.json").write_text(
        json.dumps(managed, ensure_ascii=False, indent=2) + "\n", "utf-8"
    )
    guide = (repo / "skill/安装与调用.md").read_text("utf-8")
    guide = guide.replace("](SKILL.md)", "](eda-hardware-agent/SKILL.md)")
    guide = guide.replace("](references/", "](eda-hardware-agent/references/")
    (target / "安装与调用.md").write_text(guide, "utf-8")
    (target / "install.ps1").write_text(
        (repo / "scripts/install_local_skill.ps1").read_text("utf-8-sig"), "utf-8-sig"
    )
    shutil.copyfile(repo / "THIRD_PARTY_NOTICES.md", target / "第三方声明.md")
    if with_examples:
        shutil.copyfile(repo / "scripts/try_examples.ps1", target / "try_examples.ps1")
        names = ["README.md", "verify.py", "同题复核.md"]
        names.extend(["workbench-demo/README.md", "workbench-demo/run.py"])
        for folder in ("check-layout", "power-sense", "desktop-climate", "history-reuse"):
            names.extend([f"{folder}/README.md", f"{folder}/run.py"])
        names.extend(
            f"desktop-climate/{name}" for name in ("before.epro2", "after.epro2", "plan.json")
        )
        for name in names:
            src = repo / "examples" / name
            dest = target / "examples" / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            if name == "README.md":
                dest.write_text(
                    src.read_text("utf-8").replace(
                        "](../skill/安装与调用.md)", "](../安装与调用.md)"
                    ),
                    "utf-8",
                )
            else:
                shutil.copyfile(src, dest)


def build(target: Path, with_examples: bool) -> None:
    target = target.resolve()
    target.mkdir(parents=True, exist_ok=False)
    subprocess.run(
        [sys.executable, "-m", "pip", "wheel", ".", "--no-deps", "--wheel-dir", str(target)],
        check=True,
        cwd=ROOT,
    )
    _copy_support_files(ROOT, target, with_examples=with_examples)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path, help="尚不存在的输出目录")
    parser.add_argument("--with-examples", action="store_true", help="附加四例与离线检查脚本")
    args = parser.parse_args()
    build(args.target, args.with_examples)
