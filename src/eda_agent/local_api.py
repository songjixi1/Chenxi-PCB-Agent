"""本机工具公开边界。仅暴露受控动作、只读摘要与规划请求。"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from .safe_executor.layout_pin_sync import PinSplit as PinSplit
from .safe_executor.local_skill import parse_switches as parse_switches
from .safe_executor.pose_checks import PlacementLimit as PlacementLimit
from .safe_executor.pose_checks import diagnostic as diagnostic

Row = dict[str, Any]


def execute_local(home: Path, action: str, data: Row, confirm: str | None) -> Row:
    parse_switches(data)
    if action in {"workbench", "continue", "collaborate"}:
        from .workbench.actions import command

        return command(home, action, data)
    if data.get("scope"):
        from .workbench.actions import begin, finish

        data = dict(data)
        ctx = begin(home, action, data)
        if not ctx["ok"]:
            return ctx
        try:
            result = _execute(home, action, data, confirm)
        except Exception as exc:
            finish(home, ctx, dict(ok=False, error=str(exc), reconcile=ctx["writing"]))
            raise
        finish(home, ctx, result)
        return result
    return _execute(home, action, data, confirm)


def _execute(home: Path, action: str, data: Row, confirm: str | None) -> Row:
    from .eda_adapter import client as native_client
    from .safe_executor.local_skill import dispatch, put, run_trace

    start = time.perf_counter()
    native_client.reset_cache()
    run_trace.set(None)
    try:
        result = dispatch(home, action, data, confirm)
    except Exception as exc:
        if log := run_trace.get():
            run = log.parent
            writing = (run / "writing").exists()
            phase = (
                "post-save"
                if (run / "post.json").exists()
                else ("writing" if writing else "preflight")
            )
            unknown = writing and not (run / "verified.json").exists()
            error = dict(
                ok=False,
                error=str(exc),
                action=action,
                run=run.name,
                phase=phase,
                reconcile=unknown,
            )
            if unknown:
                error["status"] = "RECONCILE_REQUIRED" if action == "eco" else "TIMEOUT_UNKNOWN"
            try:
                put(run / "error.json", error)
                if unknown and action == "apply":
                    try:
                        error["comparison"] = dispatch(
                            home, "reconcile", dict(receipt=run.name), None
                        )
                    except Exception as failure:
                        error["comparison_error"] = str(failure)
                    finally:
                        run_trace.set(log)
                    put(run / "error.json", error)
            except OSError:
                pass
            return error
        raise
    finally:
        if log := run_trace.get():
            try:
                put(
                    log.parent / "timing.json",
                    dict(action=action, seconds=time.perf_counter() - start),
                )
            except OSError:
                pass
    return result


def project_digest(source: Path) -> str:
    from .safe_executor.historical_source import folder_snapshot

    return folder_snapshot(source).archive_sha256


def check_candidate_3d(source: Path, plan: Row) -> Row:
    from .safe_executor.mechanical_check import check_candidate_3d as check

    return check(source, plan)


def layout_templates(
    root: Path, materials: set[tuple[str, str]]
) -> tuple[list[Row], list[dict[str, str]]]:
    from .safe_executor.standalone import layout_templates as templates

    return templates(root, materials)


def registered_notes(root: Path, card: Row) -> Row | None:
    from .safe_executor.catalog_sheet import registered_notes as notes

    return notes(root, card)


def register(root: Path, module_id: str, revision: int) -> Row:
    from .safe_executor.catalog_registration import register as submit

    return submit(root, module_id, revision)


def link_project(
    root: Path, module_id: str, revision: int, receipt_id: str, instance_id: str
) -> Row:
    from .safe_executor.standalone import link_project as link

    return link(root, module_id, revision, receipt_id, instance_id, register_visible=True)


def catalog_plan(
    source: Path, key: str, documentation: Row | None = None, *, export: bool = False
) -> Row:
    from .safe_executor import catalog_sheet
    from .safe_executor.batch_local_executor import _publish_plan

    source = source.resolve(strict=True)
    if documentation is None:
        return _publish_plan(catalog_sheet.detach_plan(source, key, preflight=True))
    spec = catalog_sheet.Documentation.model_validate(documentation)
    if export:
        return catalog_sheet.export_sheet(source, key, spec)
    plan = catalog_sheet.build(source, key, spec)
    catalog_sheet.probe(source, key, spec)
    return _publish_plan(plan)
