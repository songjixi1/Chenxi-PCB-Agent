"""局部布局 Skill 的独立命令，使用现有执行器和专业工具。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def main() -> None:
    from eda_agent.safe_executor.local_skill import dispatch

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "doctor",
            "init",
            "layers",
            "mechanical",
            "inspect",
            "sandbox",
            "index",
            "note",
            "example",
            "append",
            "manual",
            "draft",
            "cancel",
            "apply",
            "restore",
            "remember",
            "reconcile",
        ),
    )
    parser.add_argument("--input-file", type=Path)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--confirm", help="仅在用户确认后传入已展示的方案摘要")
    args = parser.parse_args()
    home = Path(os.environ.get("EDA_AGENT_HOME", str(Path.home() / "Documents" / "EDA-Assistant")))
    try:
        data = json.loads(args.input_file.read_text("utf-8-sig")) if args.input_file else {}
        if args.source:
            data["source"] = str(args.source.resolve(strict=True))
        result = dispatch(home.resolve(), args.action, data, args.confirm)
        sys.stdout.buffer.write((json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode())
    except Exception as exc:
        from eda_agent.eda_adapter.client import trace
        from eda_agent.safe_executor.local_skill import put

        error = dict(ok=False, error=str(exc), action=args.action)
        log = trace.get()
        if log:
            run = log.parent
            writing = (run / "writing").exists()
            phase = (
                "post-save"
                if (run / "post.json").exists()
                else ("writing" if writing else "preflight")
            )
            error.update(
                run=run.name,
                phase=phase,
                reconcile=writing and not (run / "verified.json").exists(),
            )
            try:
                put(run / "error.json", error)
            except OSError:
                pass
        if os.environ.get("EDA_DEBUG"):
            raise
        sys.stderr.buffer.write((json.dumps(error, ensure_ascii=False) + "\n").encode())
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
