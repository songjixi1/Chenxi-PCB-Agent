"""只读交付核查的本机参数和报告输出。"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path

from eda_agent import board_audit


def run(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    from .local import _read_json_file

    allowed = {"action", "input_file", "output_file", "brief", "source", "raw_json"}
    if any(v is not None and v is not False for k, v in vars(args).items() if k not in allowed):
        parser.error("board-audit 只读，不接受执行或切换参数")
    if not args.source or not args.output_file or (args.raw_json is not None and args.input_file):
        parser.error("需要 --source、--output-file 新报告.json，可选 --input-file 或 --json")
    try:
        if args.output_file.exists():
            raise ValueError("报告已存在，请另指定新文件")
        conf = (
            _read_json_file(args.input_file)
            if args.input_file
            else json.loads(args.raw_json if args.raw_json is not None else "{}")
        )
        result = board_audit.audit(
            args.source, conf, args.input_file.parent if args.input_file else Path.cwd()
        )
        full = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        with args.output_file.open("x", encoding="utf-8") as out:
            out.write(full)
        sys.stdout.buffer.write(
            (
                (json.dumps(board_audit.compact(result), ensure_ascii=False) + "\n")
                if args.brief
                else full
            ).encode()
        )
    except (ValueError, OSError, KeyError, TypeError, RuntimeError, zipfile.BadZipFile) as exc:
        parser.error(f"只读复核中止，未确认通过。{exc}")
    if result["status"] in {"STALE", "REVIEW"}:
        raise SystemExit(1)
