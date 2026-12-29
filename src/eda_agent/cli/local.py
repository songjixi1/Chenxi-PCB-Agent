"""查料、单脚查询和少量图元操作优先用嘉立创原生 CLI，无需初始化历史库。
按任务选用下面的工具。用 <动作> --help 查看示例，帮助不会启动工程。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from contextlib import ExitStack
from pathlib import Path
from typing import Any


def _read_json_file(path: Path) -> Any:
    """宽容读取 JSON 请求文件：依次尝试 utf-8-sig、utf-16（PowerShell Out-File 默认）与 gb18030。"""
    raw = path.read_bytes()
    last_err: Exception | None = None
    for enc in ("utf-8-sig", "utf-16", "gb18030"):
        try:
            text = raw.decode(enc)
            return json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            last_err = exc
    raise ValueError(
        f"无法将 {path} 解析为合法 JSON（已尝试 utf-8-sig/utf-16/gb18030）：{last_err}"
    )


def _normalize_request_aliases(action: str, data: dict[str, Any]) -> dict[str, Any]:
    """容忍弱工具调用模型常见的无害字段别名，不改变任何公共契约。"""
    out = dict(data)
    if "source" not in out:
        for alias in ("project", "project_path", "eprj3"):
            if out.get(alias):
                out["source"] = out.pop(alias)
                break
    if "archive" not in out:
        for alias in ("board_archive", "epro2"):
            if out.get(alias):
                out["archive"] = out.pop(alias)
                break
    if "page_name" not in out and out.get("page"):
        out["page_name"] = out.pop("page")
    if action == "explore" and "targets" not in out and isinstance(out.get("target"), str):
        out["targets"] = [out.pop("target")]
    if (
        action == "synthesize"
        and "blueprint" not in out
        # 有派生号时 components 表示追加件，不能先把它改写成另一份完整蓝图。
        and "reuse_run" not in out
        and "reuse_runs" not in out
        and isinstance(out.get("components"), list)
    ):
        bp: dict[str, Any] = {
            "name": str(out.get("name") or "新增子电路"),
            "components": out.pop("components"),
        }
        for key in (
            "allowed_host_nets",
            "host_pin_links",
            "notes",
            "preserved_wires",
            "external_ports",
            "private_nets",
        ):
            if key in out:
                bp[key] = out.pop(key)
        out["blueprint"] = bp
    return out


def _default_home() -> Path:
    return Path(os.environ.get("EDA_AGENT_HOME", str(Path.home() / "Documents" / "EDA-Assistant")))


def _routers_cli(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    import sqlite3

    from eda_agent.pcb_organizer.router_profiles import export_grid, list_routers, manage_router
    from eda_agent.safe_executor.local_bindings import installed_home

    allowed = {"action", "router", "router_config", "router_action", "export_grid"}
    if any(v for k, v in vars(args).items() if k not in allowed):
        parser.error("routers 只管理本机受信配置，不接受工程或试布请求")
    try:
        if args.export_grid is not None:
            if args.router is not None or args.router_config is not None:
                parser.error("导出不会注册布线器，请单独使用 --export-grid")
            export_grid(args.export_grid)
            result = dict(ok=True, exported=["grid_router.py", "router.json"])
        else:
            home = installed_home(_default_home())
            action = args.router_action
            if args.router_config is not None or action or args.router is not None:
                if not args.router:
                    parser.error("请用 --router 指定布线器标识")
                needs_config = action not in {"remove", "default"}
                if needs_config != (args.router_config is not None):
                    parser.error("新增与替换需指定 --router-config，移除与设默认时不可指定")
                profile = _read_json_file(args.router_config) if args.router_config else None
                manage_router(home, args.router, action or "add", profile)
            result = dict(ok=True, routers=list_routers(home))
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(f"本机布线器管理失败：{exc}")
    sys.stdout.buffer.write((json.dumps(result, ensure_ascii=False) + "\n").encode("utf-8"))


def _trial_cli(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    from eda_agent.pcb_organizer.router_profiles import resolve_router
    from eda_agent.pcb_organizer.trial_engine import compact
    from eda_agent.pcb_organizer.trial_run import run_trials

    allowed = {
        "action",
        "input_file",
        "output_file",
        "brief",
        "router_config",
        "router",
        "raw_json",
    }
    if any(v for k, v in vars(args).items() if k not in allowed):
        parser.error("trial-route 仅离线试布，不支持执行、切换工程或其他动作参数")
    if args.router is not None and (not args.router or args.router_config is not None):
        parser.error("请给 --router 指定标识，不能同时传 --router-config")
    if not args.output_file or bool(args.input_file) == bool(args.raw_json):
        parser.error("需要 --output-file 新回执.json 和一个输入请求")
    try:
        if args.output_file.exists() or args.output_file.is_symlink():
            raise ValueError("试布回执已存在，请指定新文件")
        req = _read_json_file(args.input_file) if args.input_file else json.loads(args.raw_json)
        if args.router_config:
            profile = _read_json_file(args.router_config)
        else:
            from eda_agent.safe_executor.local_bindings import installed_home

            profile = resolve_router(installed_home(_default_home()), args.router or "")
        if not isinstance(profile, dict) or not isinstance(req, dict):
            raise ValueError("引擎配置与试布请求均须为对象")
        result = run_trials(req, profile, args.output_file.absolute())
    except (KeyError, OSError, ValueError, TypeError, IndexError, OverflowError) as exc:
        parser.error(f"离线试布失败：{exc}")
    sys.stdout.buffer.write((compact(result) + "\n").encode("utf-8"))


def main() -> None:
    from eda_agent import __version__

    from .local_help import GUIDES, ActionHelp

    parser = argparse.ArgumentParser(
        description=__doc__,
        usage="%(prog)s 动作 [参数]",
        add_help=False,
        formatter_class=argparse.RawTextHelpFormatter,
    )
    names = "\n".join(f"{name:<12} {guide[0]}" for name, guide in GUIDES.items())
    parser.add_argument("--version", action="version", version=f"星罗引 {__version__}")
    parser.add_argument("action", choices=tuple(GUIDES), metavar="动作", help=names)
    parser.add_argument("-h", "--help", action=ActionHelp, nargs=0, help="查看总览或指定动作")
    parser.add_argument("--brief", action="store_true", help="配合 --output-file 显示摘要")
    for flag, hint in (("field", "字段路径"), ("ref", "器件位号"), ("net", "网络名")):
        parser.add_argument(
            "--" + flag, action="append", nargs="?", const="", help=f"show {hint}，可重复"
        )
    parser.add_argument("--input-file", type=Path)
    parser.add_argument("--json", dest="raw_json", help="内联 JSON 对象")
    parser.add_argument("--output-file", type=Path, help="完整 UTF-8 回执")
    parser.add_argument("--source", type=Path)
    parser.add_argument("--actor", help="接续会话名")
    parser.add_argument("--scope", help="工作台草稿标识")
    parser.add_argument("--base-revision", type=int, help="依据的草稿版本")
    parser.add_argument("--port", type=int, help="工作台端口，默认自动")
    parser.add_argument("--from-draft", action="store_true", help="沿用草稿位姿和约束")
    parser.add_argument("--view", help="草稿图页标识")
    parser.add_argument("--page", dest="page_name", help="原理图页名")
    parser.add_argument("--inspect-only", action="store_true", help="schematic 只读诊断")
    parser.add_argument("--execute", action="store_true", help="执行已授权写入")
    parser.add_argument("--dry-run", action="store_true", help="仅支持预演的动作设 execute=false")
    parser.add_argument("--confirm", help="入库或恢复等操作的确认值")
    parser.add_argument("--switch-project", action="store_true", help="inspect 切换修改目标")
    parser.add_argument("--switch-library", action="store_true", help="init 指定历史库")
    parser.add_argument("--list-libraries", action="store_true", help="init 列出可选库")
    parser.add_argument("--install", action="store_true", help="安装器登记个人目录并绑定唯一已有库")
    parser.add_argument("--router-config", type=Path, help="本机受信布线器配置")
    parser.add_argument("--router", help="本机布线器标识")
    management = parser.add_mutually_exclusive_group()
    for name, hint in (("default", "设为默认"), ("replace", "替换登记"), ("remove", "移除登记")):
        management.add_argument(
            "--" + name, action="store_const", const=name, dest="router_action", help=hint
        )
    management.add_argument("--export-grid", type=Path, help="导出可编辑的内置布线器至空目录")
    args = parser.parse_args()
    if args.execute and args.dry_run:
        parser.error("--execute 和 --dry-run 不能同时使用")
    queries = args.field or args.ref or args.net
    if queries and args.action != "show":
        parser.error("--field、--ref 和 --net 仅用于 show，不触发任何工程动作")
    if args.action in ("board-audit", "material-audit", "drive-review"):
        from .board_audit import run

        run(parser, args)
        return
    if args.action == "routers":
        _routers_cli(parser, args)
        return
    if args.action == "trial-route":
        _trial_cli(parser, args)
        return
    if any(
        v is not None
        for v in (args.router_config, args.router, args.router_action, args.export_grid)
    ):
        parser.error("布线器参数仅适用于 routers 或 trial-route")
    if args.action == "show":
        from .receipt_lookup import lookup_receipt

        allowed = {"action", "input_file", "field", "ref", "net", "brief"}
        if any(v is not None and v is not False for k, v in vars(args).items() if k not in allowed):
            parser.error("show 只读已保存的 JSON，不能同时指定工程、执行或输出参数")
        if not args.input_file or not queries:
            parser.error("show 需要 --input-file 和至少一个 --field、--ref 或 --net")
        try:
            fields = lookup_receipt(
                _read_json_file(args.input_file), fields=args.field, refs=args.ref, nets=args.net
            )
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        separators = (",", ":") if args.ref or args.net else None
        payload = json.dumps(fields, ensure_ascii=False, separators=separators)
        sys.stdout.buffer.write((payload + "\n").encode())
        return
    if args.brief and not args.output_file:
        parser.error("--brief 须指定 --output-file 保留完整证据")

    with ExitStack() as stack:
        _execute(args, stack)


def _execute(args: argparse.Namespace, stack: ExitStack) -> None:
    from eda_agent.local_api import execute_local, parse_switches
    from eda_agent.safe_executor.local_text_maps import (
        build_error_fix_hint,
        build_llm_guidance,
    )

    default_home = _default_home()
    data: dict[str, Any] = {}
    receipt = None
    try:
        from eda_agent.safe_executor.local_bindings import installed_home

        # 先占用回执路径，执行后只写入同一文件句柄。
        if args.output_file:
            target = Path(args.output_file).absolute()
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_dir():
                raise ValueError("输出文件路径指向目录，尚未执行请求")
            try:
                receipt = stack.enter_context(target.open("x", encoding="utf-8"))
            except FileExistsError as exc:
                raise ValueError("回执已存在，请指定新文件，尚未执行请求") from exc

        home = installed_home(default_home)
        if args.input_file:
            loaded = _read_json_file(args.input_file)
            if not isinstance(loaded, dict):
                raise ValueError("请求须为 JSON 对象")
            parse_switches(loaded)
            data.update(loaded)
        if args.raw_json:
            inline = json.loads(args.raw_json)
            if not isinstance(inline, dict):
                raise ValueError("--json 参数须为 JSON 对象")
            parse_switches(inline)
            data.update(inline)
        data = _normalize_request_aliases(args.action, data)
        if args.source:
            # 旧库入口须保留用户输入的路径，交给目录校验拦截重定向。
            data["source"] = str(
                args.source if args.action == "legacy" else args.source.resolve(strict=True)
            )
        if args.from_draft:
            data["from_draft"] = True
        for field in ("actor", "scope", "base_revision", "port", "view"):
            if getattr(args, field) is not None:
                data[field] = getattr(args, field)
        if args.page_name:
            data["page_name"] = args.page_name
        if args.inspect_only:
            data["inspect_only"] = True
        if args.dry_run:
            data["execute"] = False
        elif args.execute:
            data["execute"] = True
        if args.switch_project:
            data["switch_project"] = True
        if args.switch_library:
            data["switch_library"] = True
        if args.list_libraries:
            data["list_libraries"] = True
        if args.install:
            data["install"] = True
        result = execute_local(home.resolve(), args.action, data, args.confirm)
    except Exception as exc:
        result = dict(
            ok=False,
            error=str(exc),
            action=args.action,
            fix_hint=build_error_fix_hint(args.action, str(exc), data),
        )
    else:
        if isinstance(result, dict) and "llm_guidance" not in result:
            # 提示生成失败不能把已完成的操作改判为失败，更不能触发重发。
            try:
                guidance = build_llm_guidance(args.action, result)
            except (AttributeError, IndexError, KeyError, TypeError, ValueError):
                guidance = dict(summary="请以原始回执中的状态和证据为准。")
            result = dict(result, llm_guidance=guidance)
            if result.get("phase") == "preflight" and "fix_hint" in guidance:
                result.setdefault("fix_hint", guidance["fix_hint"])
    failed = result.get("ok") is False
    payload = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if receipt is not None:
        try:
            with receipt:
                receipt.write(payload)
        except OSError as exc:
            # 操作已经返回，保留原始结果与退出状态，不把输出故障解释成操作失败。
            result["output_warning"] = f"回执文件写入失败，以下为原始操作结果，请勿自动重发。{exc}"
            payload = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
        else:
            if args.brief:
                from .brief import brief

                try:
                    payload = (
                        json.dumps(
                            brief(args.action, result, target),
                            ensure_ascii=False,
                            separators=(",", ":"),
                        )
                        + "\n"
                    )
                except (TypeError, AttributeError, KeyError, ValueError):
                    # 新结构无法精简时仍显示完整原文，绝不重复执行工程动作。
                    pass
    stream = sys.stderr if failed else sys.stdout
    stream.buffer.write(payload.encode())
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
