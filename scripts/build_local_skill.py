"""从公开版仓库构建本地安装目录。"""

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def build(target: Path, with_examples: bool) -> None:
    target = target.resolve()
    target.mkdir(parents=True, exist_ok=False)
    subprocess.run(
        [sys.executable, "-m", "pip", "wheel", ".", "--no-deps", "--wheel-dir", str(target)],
        check=True,
        cwd=ROOT,
    )
    out = target / "eda-hardware-agent"
    out.mkdir()
    for notice in ("LICENSE", "NOTICE.md", "THIRD_PARTY_NOTICES.md"):
        shutil.copyfile(ROOT / notice, target / notice)
        shutil.copyfile(ROOT / notice, out / notice)
    shutil.copyfile(ROOT / "skill/SKILL.md", out / "SKILL.md")
    (out / "references").mkdir()
    for file in (ROOT / "skill/references").glob("*.md"):
        shutil.copyfile(file, out / "references" / file.name)
    guide = (ROOT / "skill/安装与调用.md").read_text("utf-8")
    guide = guide.replace("](SKILL.md)", "](eda-hardware-agent/SKILL.md)")
    guide = guide.replace("](references/", "](eda-hardware-agent/references/")
    (target / "安装与调用.md").write_text(guide, "utf-8")
    shutil.copyfile(ROOT / "scripts/install_local_skill.ps1", target / "install.ps1")
    shutil.copyfile(ROOT / "THIRD_PARTY_NOTICES.md", target / "第三方声明.md")
    if with_examples:
        shutil.copyfile(ROOT / "scripts/try_examples.ps1", target / "try_examples.ps1")
        names = ["README.md", "verify.py", "同题复核.md"]
        for folder in ("check-layout", "power-sense", "desktop-climate", "history-reuse"):
            names.extend([f"{folder}/README.md", f"{folder}/run.py"])
        names.extend(
            f"desktop-climate/{name}" for name in ("before.epro2", "after.epro2", "plan.json")
        )
        for name in names:
            src = ROOT / "examples" / name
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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path, help="尚不存在的输出目录")
    parser.add_argument("--with-examples", action="store_true", help="附加四例与离线检查脚本")
    args = parser.parse_args()
    build(args.target, args.with_examples)
