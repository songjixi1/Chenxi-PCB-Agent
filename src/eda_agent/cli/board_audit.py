"""只读交付核查的本机参数和报告输出。"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from eda_agent import board_audit


def run(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    from .local import _read_json_file

    allowed = {"action", "input_file", "output_file", "brief", "source", "raw_json"}
    if any(v is not None and v is not False for k, v in vars(args).items() if k not in allowed):
        parser.error(f"{args.action} 只读，不接受执行或切换参数")
    if args.action == "drive-review":
        if not args.source or (args.raw_json is not None) == bool(args.input_file):
            parser.error("请给 --source 工程.epro2 和 --json 或 --input-file")
    elif not args.source or not args.output_file or (args.raw_json is not None and args.input_file):
        parser.error("需要 --source、--output-file 新报告.json，可选 --input-file 或 --json")
    try:
        conf = (
            _read_json_file(args.input_file)
            if args.input_file
            else json.loads(args.raw_json if args.raw_json is not None else "{}")
        )
        base = args.input_file.parent if args.input_file else Path.cwd()
        with ExitStack() as stack:
            # 制造复核先预占文件，避免白读大归档。其余动作先验证输入，避免空报告。
            summarize: Callable[[board_audit.Row], board_audit.Row]
            dst = None
            if args.action == "board-audit":
                dst = stack.enter_context(args.output_file.open("x", encoding="utf-8"))
                result = board_audit.audit(args.source, conf, base)
                summarize = board_audit.compact
            elif args.action == "material-audit":
                from eda_agent import material_audit

                result = material_audit.audit_materials(args.source, conf, base)
                summarize = material_audit.compact
            else:
                from eda_agent import drive_review

                result = drive_review.review(args.source, conf, base)
                summarize = drive_review.compact
            if dst is None and args.output_file:
                dst = stack.enter_context(args.output_file.open("x", encoding="utf-8"))
            if dst or not args.brief:
                full = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
                if dst:
                    dst.write(full)
        if args.brief:
            full = json.dumps(summarize(result), ensure_ascii=False, allow_nan=False) + "\n"
        sys.stdout.buffer.write(full.encode())
    except (ValueError, OSError, KeyError, TypeError, RuntimeError, zipfile.BadZipFile) as exc:
        parser.error(f"只读复核中止，未确认通过。{exc}")
    # 独立测量的 REVIEW 返回数据，交付和物料审查仍以非零退出码提示待核。
    if args.action == "drive-review":
        if result["status"] == "UNAVAILABLE":
            raise SystemExit(2)
    elif result["status"] in {"STALE", "REVIEW"}:
        raise SystemExit(1)
