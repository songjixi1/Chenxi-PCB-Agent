"""局部布局的受控入口。所有 EDA 调用只经本地适配器执行。"""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
import time
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from typing import Any

from eda_agent.eda_adapter import cbb_live, client
from eda_agent.eda_adapter import local_skill as native
from eda_agent.eda_adapter import online_project as projects
from eda_agent.eda_adapter.batch_local import LocalBatchBackend

from .historical_source import _meta, folder_snapshot, host_pcbs
from .stage1_execution import local_call, local_intent

Row = dict[str, Any]
NAME = "历史模块复用库"
run_trace = client.trace

# 缺省值只供执行器读取，不回填请求。部分动作还会根据字段是否存在选择流程。
_SWITCH_DEFAULTS = dict(
    execute=False,
    sync_pcb=True,
    allow_hard_warnings=False,
    auto_silk=True,
    all_labels=False,
    auto_fit=False,
    allow_silk_font_shrink=True,
    strict_electrical=False,
    check_3d=False,
    verify_gerber_silk=False,
    include_sheet_frame=True,
    place_net_flags=True,
    arrange_internal=True,
    inspect_only=False,
    switch_project=False,
    switch_library=False,
    select_library=False,
    auto_create=True,
    install=False,
    list_libraries=False,
    complete_onboarding=False,
    refresh=False,
    from_draft=False,
    save_card=False,
    save_material_proposals=False,
    use_material_proposals=False,
    save_reuse_constraints=False,
    auto_schematic_layout=True,
    require_complete=False,
    routing=True,
    routing_select=False,
)


def _strict_bool(name: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} 必须是布尔值（true 或 false）")
    return value


def parse_switches(data: Row) -> dict[str, bool]:
    """在工作台、执行器和可独立调用的写入入口统一检查请求开关。"""
    switches = {
        key: _strict_bool(key, data.get(key, default)) for key, default in _SWITCH_DEFAULTS.items()
    }
    for group, key in (
        ("routing_probe", "enabled"),
        ("routing_capacity", "enabled"),
        ("routing_capacity", "probe_order"),
    ):
        options = data.get(group)
        name = f"{group}.{key}"
        value = options.get(key, True) if isinstance(options, dict) else True
        switches[name] = _strict_bool(name, value)
    channels = data.get("channels")
    if isinstance(channels, list):
        for index, channel in enumerate(channels):
            if isinstance(channel, dict) and "keep_identity" in channel:
                _strict_bool(f"channels[{index}].keep_identity", channel["keep_identity"])
    return switches


def library_name(label: str = "") -> str:
    """演练库只允许受限后缀，禁止路径、原库别名和任意工程名。"""
    if label == "":
        return NAME
    if not re.fullmatch(r"验收[0-9]{2,8}", label):
        raise ValueError("独立演练库仅支持验收和二至八位数字")
    return NAME + "-" + label


def put(path: Path, value: Any, *, new: bool = False) -> None:
    temp = path.with_name(secrets.token_hex(12) + ".tmp")
    stream = temp.open("x", encoding="utf8")
    try:
        with stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        if not new:
            temp.replace(path)
        elif os.name == "nt":
            temp.rename(path)
        else:
            # POSIX rename 会覆盖目标，硬链接只在目标不存在时发布完整文件。
            os.link(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def get(path: Path) -> Any:
    return json.loads(path.read_text("utf-8-sig"))


def approve(run: Path, action: str, target: Path, details: str, binding: Row) -> None:
    """由现场用户直接决定。命令行摘要只用于定位已展示的方案。"""
    from .human_signer import _windows_dialog
    from .stage1_ledger import digest

    key = digest(binding)
    text = f"{action}\n{target}\n{details}\n方案摘要 {key}\n仅本次有效。确认执行？"
    if _windows_dialog(text) != 6:
        raise ValueError("用户未确认本次操作")
    put(
        run / "authorization.json",
        dict(
            action=action,
            target=str(target),
            binding=binding,
            digest=key,
            actor="现场用户",
            intent=digest(get(run / "intent.json")) if (run / "intent.json").is_file() else None,
            run=run.name,
            method="Windows 原生确认",
            time=time.time(),
        ),
        new=True,
    )


def snapshot(
    backend: LocalBatchBackend,
    path: Path,
    env: Row,
    out: Path,
    *,
    include_drc: bool = True,
    retain_incomplete_drc: bool = False,
) -> Any:
    backend.ensure_closed(path)
    current = folder_snapshot(path)
    (pcb,) = host_pcbs(current.documents)
    board = _meta(pcb)["board"]
    owners = [o for o in current.owners if o.board == board]
    (sch,) = {o.schematic for o in owners}
    if not sch:
        raise ValueError("缺少原理图标识")
    live = backend.read_designated(
        path,
        env,
        board=board,
        schematic=sch,
        pcb=pcb.uuid,
        pages=tuple(sorted(o.page for o in owners)),
        source=current.archive_sha256,
        include_drc=include_drc,
    )
    # 写后即使缺少原生明细也要留存现场，交最终验收标为未通过并维持冻结。
    save_snapshot(live, out, require_drc=include_drc and not retain_incomplete_drc)
    return live


def save_snapshot(live: Any, out: Path, *, require_drc: bool = True) -> None:
    if not live.archive_bytes or (require_drc and (not live.drc_summary or not live.drc_details)):
        raise ValueError("现场归档或原生检查明细不完整")
    out.mkdir(exist_ok=False)
    (out / "board.epro2").write_bytes(live.archive_bytes)
    info = asdict(live)
    info.pop("archive_bytes")
    put(out / "live.json", info)


def _verify_drawings(result: Row, receipt: Row) -> None:
    from eda_agent.eda_adapter.schematic_annotations import verify_drawings

    check = verify_drawings(receipt)
    result["reopened_drawings"] = check
    if not check["verified"]:
        result["ok"] = False


def _reusable_before_from_scan(home: Path, data: Row) -> tuple[Path | None, dict[str, str] | None]:
    """若请求携带 scan 运行号且归档与磁盘指纹完备，供受控真机执行在磁盘未变时跳过重复采集。"""
    from .local_design import record

    if data.get("reopened_run"):
        previous = record(home, str(data["reopened_run"]))
        result = get(previous / "result.json")
        source = (result.get("live_execution") or {}).get("source")
        if (
            not source
            or not result.get("ok")
            or not data.get("source")
            or (Path(source).resolve(strict=True) != Path(data["source"]).resolve(strict=True))
        ):
            raise ValueError("重开记录未通过或工程身份不符")
        disk = get(previous / "post.json")
        if data.get("_scope_disk") is not None and disk != data["_scope_disk"]:
            raise ValueError("独立重开后工程已变，请实读后重算")
        return previous / "reopened" / "board.epro2", disk
    if not data.get("scan"):
        return None, data.get("_scope_disk")

    scan_dir = record(home, str(data["scan"]))
    arch = scan_dir / "before" / "board.epro2"
    disk_file = scan_dir / "disk.json"
    if arch.is_file() and disk_file.is_file():
        disk = get(disk_file)
        if data.get("_scope_disk") is not None and disk != data["_scope_disk"]:
            raise ValueError("扫描后工程已变，请实读后重算")
        return arch, disk
    if data.get("scope"):
        raise ValueError("扫描记录缺少基线，请重新实读")
    return None, None


def dispatch(home: Path, action: str, data: Row, confirm: str | None) -> Row:
    switches = parse_switches(data)
    home.mkdir(parents=True, exist_ok=True)
    if action == "apply" or (
        action in {"place", "synthesize", "schematic", "eco"} and switches["execute"]
    ):
        from .local_bindings import selection_lock

        with selection_lock(home):
            return _dispatch(home, action, data, confirm, switches)
    return _dispatch(home, action, data, confirm, switches)


def _dispatch(
    home: Path, action: str, data: Row, confirm: str | None, switches: dict[str, bool]
) -> Row:
    run = home / "runs" / (time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(4))
    run.mkdir(parents=True)
    client.trace.set(run / "cli.jsonl")
    put(run / "request.json", dict(action=action, arguments=data))
    (home / ".work/copy_projects").mkdir(parents=True, exist_ok=True)
    from .local_design import design, record, refresh

    if action == "review" and Path(data["source"]).suffix.lower() == ".epro2":
        from .local_audit import archive_review

        return archive_review(home, run, data)
    if action == "legacy":
        from .module_catalog import legacy_action

        legacy_result = dict(legacy_action(home, data), run=run.name)
        put(run / "result.json", legacy_result)
        return legacy_result
    if action == "remember":
        from .local_library import remember

        saved = remember(home, run, data, confirm)
        put(run / "result.json", saved)
        return saved
    if action == "reuse":
        from .local_library import derive_reuse_plan
        from .reuse_context import derive_context, revision
        from .reuse_flow import register_extraction

        data = revision(home, data)
        reused = derive_reuse_plan(home, run, data)
        derive_context(run, data, reused)
        register_extraction(home, reused, data)
        put(run / "result.json", reused)
        return reused
    if action == "create":
        from eda_agent.eda_adapter.cbb_archive import build_blank_receiver_epro2

        proj_name = str(data.get("name") or "").strip()
        if not proj_name:
            raise ValueError("create 动作需要指定工程名称 name")
        width_mm = float(data.get("width_mm", 83.0))
        height_mm = float(data.get("height_mm", 63.0))
        page_names = tuple(str(p).strip() for p in (data.get("pages") or ["P1"]) if str(p).strip())
        if not page_names:
            page_names = ("P1",)
        c_new = client.start_desktop_client()
        backend_new = LocalBatchBackend(c_new, home)
        env_new = backend_new.local_environment()
        if data.get("project_root"):
            target_root = Path(str(data["project_root"])).resolve()
            in_reg = str(target_root) in [
                str(Path(r).resolve()) for r in (env_new.get("roots") or []) if r
            ]
        else:
            roots_new = env_new.get("roots") or []
            if not roots_new:
                raise ValueError("客户端未配置本地工程目录，无法创建空白工程")
            target_root = Path(str(roots_new[0])).resolve(strict=True)
            in_reg = True
        target_index = target_root / proj_name / f"{proj_name}.eprj3"
        if target_index.parent.exists():
            raise ValueError(f"同名工程目录已存在，拒绝覆盖：{target_index.parent}")

        tpl_epro2: Path | None = None
        if data.get("template_archive"):
            tpl_epro2 = Path(str(data["template_archive"])).resolve(strict=True)
        elif data.get("template_source"):
            tpl_src = Path(str(data["template_source"])).resolve(strict=True)
            if tpl_src.suffix.lower() == ".epro2":
                tpl_epro2 = tpl_src
            else:
                backend_new.ensure_closed(tpl_src)
                snapshot(backend_new, tpl_src, env_new, run / "template_snap", include_drc=False)
                tpl_epro2 = run / "template_snap" / "board.epro2"

        include_sheet_frame = tpl_epro2 is not None and switches["include_sheet_frame"]
        raw_blank = build_blank_receiver_epro2(
            tpl_epro2,
            friendly_name=proj_name,
            description=str(data.get("description") or "嘉立创 EDA AI 硬件助手新建本地工程"),
            board_width_mil=round(width_mm / 0.0254, 3),
            board_height_mil=round(height_mm / 0.0254, 3),
            page_names=page_names,
            include_sheet_frame=include_sheet_frame,
            native_outline=True,
        )
        ticket = local_intent(
            run,
            dict(
                env_new,
                local_project_path=str(target_index),
                action="create_blank_project",
            ),
        )
        with local_call(run, c_new, "import_new", ticket):
            native.import_new(c_new, home, target_index, raw_blank, into_registered_root=in_reg)
        opened_info = native.check_library(c_new, home, target_index, env_new, first_open=True)
        out_create: Row = dict(
            ok=True,
            action="create",
            run=run.name,
            name=proj_name,
            source=str(target_index),
            width_mm=width_mm,
            height_mm=height_mm,
            pages=list(page_names),
            sheet_frame_included=include_sheet_frame,
            opened=opened_info,
        )
        put(run / "result.json", out_create)
        return out_create
    if action == "place":
        from .local_bindings import resolve_source
        from .local_live_ops import execute_pcb_placement_and_reopen
        from .place_context import continue_preview
        from .reuse_context import inherit_layout

        data = inherit_layout(home, continue_preview(home, data))
        if (
            data.get("reopened_run")
            and not data.get("source")
            and not (home / "current-project.json").is_file()
        ):
            reopened = get(record(home, str(data["reopened_run"])) / "result.json")
            data = dict(data, source=(reopened.get("live_execution") or {}).get("source"))
        target_proj = resolve_source(home, action, data)
        data = dict(data, source=str(target_proj))
        reuse_arch, reuse_disk = _reusable_before_from_scan(home, data)
        if data.get("place_run") and not reuse_arch and reuse_disk is not None:
            # 由 continue_preview 绑定工程、归档和磁盘指纹，可复用预演的实读。
            reuse_arch = record(home, str(data["place_run"])) / "before" / "board.epro2"
        out_place = execute_pcb_placement_and_reopen(
            home,
            run,
            target_proj,
            data,
            reusable_before_archive=reuse_arch,
            reusable_before_disk=reuse_disk,
        )
        put(run / "result.json", out_place)
        return out_place
    if action == "synthesize":
        from eda_agent.circuit_composer.circuit_synthesis import (
            build_subcircuit_blueprint,
            design_voltage_divider,
            verify_synthesized_readback,
        )
        from eda_agent.eda_adapter.cbb_archive import schematic_pin_connections
        from eda_agent.eda_adapter.schematic_synthesis import write_synthesis_script
        from eda_agent.historical_assets.project_parser import parse_layout_board

        from .reuse_context import _board, compose_for_host, host_parts, port_report

        out_synth: Row = dict(ok=True, action="synthesize", run=run.name)
        data = dict(data)
        if data.get("reuse_run") or data.get("reuse_runs"):
            data, host_comps, host_nets, synth_context = compose_for_host(home, data)
        elif data.get("blueprint"):
            synth_baseline, synth_context = _board(
                home, data, live=bool(data.get("source") or switches["execute"])
            )
            host_comps, host_nets = host_parts(synth_baseline)
        if data.get("divider"):
            calc = design_voltage_divider(data["divider"])
            out_synth["divider"] = calc
            put(run / "divider.json", calc)
        if data.get("blueprint"):
            out_synth["host_context"] = synth_context
            has_host = synth_context["kind"] != "RECIPE_ONLY"
            bp = build_subcircuit_blueprint(
                data["blueprint"],
                host_components=host_comps,
                host_nets=host_nets,
                origin_x=data.get("origin_x"),
                origin_y=data.get("origin_y"),
            )
            bp["host_checked"] = has_host
            out_synth["blueprint"] = bp
            out_synth["can_commit"] = bool(bp["validated"] and has_host)
            if not has_host:
                out_synth["notice"] = (
                    "仅核对配方，未核宿主。传目标 scan 或 source 预演接网、重名及位号。"
                )
            out_synth["ports"] = port_report(data["blueprint"], bp, host_checked=has_host)
            put(run / "blueprint.json", bp)
            if bp["validated"]:
                script_file = write_synthesis_script(
                    bp,
                    run / "synthesize.js",
                    project_uuid=str(data.get("project_uuid") or ""),
                    board_uuid=str(data.get("board_uuid") or ""),
                    page_uuid=str(data.get("page_uuid") or ""),
                    page_name=str(data.get("page_name") or ""),
                    sync_pcb=switches["sync_pcb"],
                    place_net_flags=switches["place_net_flags"],
                    frame_spec={**data, **data["blueprint"]},
                )
                out_synth["script_file"] = str(script_file)
                if switches["execute"]:
                    from .local_bindings import resolve_source
                    from .local_live_ops import execute_script_with_backup_and_reopen

                    target_proj = resolve_source(home, action, data)
                    reuse_arch, reuse_disk = _reusable_before_from_scan(home, data)
                    live_receipt = execute_script_with_backup_and_reopen(
                        home,
                        run,
                        target_proj,
                        script_file,
                        action_label="synthesize",
                        reusable_before_archive=reuse_arch,
                        reusable_before_disk=reuse_disk,
                        include_reopen_drc=switches["sync_pcb"],
                    )
                    out_synth["live_execution"] = live_receipt
                    _verify_drawings(out_synth, live_receipt)
                    # 自动对重开归档做独立原理图+PCB 接网核对
                    data["verify_archive"] = live_receipt["reopened_archive"]
                    data["expected_pin_nets"] = bp["expected_pin_nets"]
            else:
                out_synth["ok"] = False
        if data.get("verify_archive") and data.get("expected_pin_nets"):
            arch_path = Path(str(data["verify_archive"])).resolve(strict=True)
            raw_arch = arch_path.read_bytes()
            sch_pins = schematic_pin_connections(raw_arch)
            sync_requested = switches["sync_pcb"]
            pcb_pins: dict[tuple[str, str], str] | None = None
            unrouted_nets = list(data.get("pcb_unrouted_nets") or [])
            if sync_requested:
                pcb_board = parse_layout_board(arch_path)
                pcb_pins = {}
                for comp in pcb_board.get("components", []):
                    for pad in comp.get("pads", []):
                        pin_id = (str(comp["des"]), str(pad.get("num")))
                        net_name = str(pad.get("net") or "")
                        if pcb_pins.setdefault(pin_id, net_name).casefold() != net_name.casefold():
                            # 同号多焊盘必须一致，末个焊盘不能覆盖先前的异网证据。
                            pcb_pins[pin_id] = ""
                if not unrouted_nets and not any((pcb_board.get("routing_summary") or {}).values()):
                    unrouted_nets = sorted(
                        {
                            net
                            for pins_map in data["expected_pin_nets"].values()
                            for net in pins_map.values()
                            if net
                        }
                    )
            verification = verify_synthesized_readback(
                data["expected_pin_nets"],
                actual_schematic_pins=sch_pins,
                actual_pcb_pins=pcb_pins,
                pcb_unrouted_nets=unrouted_nets,
            )
            if sync_requested and switches["execute"]:
                from eda_agent.eco_engine.revision_workflow import verify_graph_board

                from .native_equivalence import after_reopen

                pairing = verify_graph_board(arch_path, pcb_board)
                pairing["native"] = after_reopen(run)
                pairing["passed"] = pairing["passed"] and pairing["native"]["passed"]
                verification["graph_board"] = pairing
                if "blueprint" in out_synth:
                    from eda_agent.material_audit import check_added_materials

                    materials = check_added_materials(
                        arch_path, out_synth["blueprint"]["components"]
                    )
                    out_synth["materials"] = materials
                    if materials["status"] == "MISMATCH":
                        # 请求的实物身份明确不符，不能用接线通过代替换料成功。
                        out_synth["ok"] = False
                if not pairing["passed"]:
                    verification.update(ok=False, pcb_sync_passed=False)
            if "blueprint" in out_synth:
                out_synth["ports"] = port_report(
                    data["blueprint"],
                    out_synth["blueprint"],
                    host_checked=True,
                    schematic=sch_pins,
                    pcb=pcb_pins,
                )
            out_synth["verification"] = verification
            put(run / "verification.json", verification)
            if (
                not verification["schematic_wiring_passed"]
                or verification["pcb_sync_passed"] is False
            ):
                out_synth["ok"] = False
        if "live_execution" in out_synth:
            from .write_verification import finish_live_write

            finish_live_write(home, run, out_synth)
        put(run / "result.json", out_synth)
        return out_synth
    if action == "schematic":
        from eda_agent.eda_adapter.schematic_organizer import (
            inspect_schematic_quality,
            plan_and_apply_schematic_organization,
            render_before_after_schematic_svgs,
            render_native_schematic_move_script,
        )

        if data.get("archive"):
            arch = Path(str(data["archive"])).resolve(strict=True)
        elif data.get("scan"):
            arch = record(home, str(data["scan"])) / "before/board.epro2"
        elif data.get("source"):
            arch = Path(str(data["source"])).resolve(strict=True)
        else:
            raise ValueError("schematic 动作需要 archive (.epro2)、scan 运行号或本地 .eprj3 source")

        if not switches["inspect_only"] and not any(
            data.get(k) for k in ("mode", "sections", "frames", "placements")
        ):
            from eda_agent.eda_adapter.schematic_rewire import infer_framed_rewire

            data = {**data, **infer_framed_rewire(arch, data)}
        if not switches["inspect_only"] and (
            data.get("mode") == "rewire" or data.get("placements") or data.get("frames")
        ):
            from eda_agent.eda_adapter.schematic_rewire import (
                plan_schematic_rewire,
                render_schematic_rewire_script,
                verify_rewire_equivalence,
            )

            rw_plan = plan_schematic_rewire(arch, data)
            put(run / "rewire-plan.json", rw_plan)
            script_path = run / "rewire_schematic.js"
            script_path.write_text(render_schematic_rewire_script(rw_plan), encoding="utf-8")
            rw_out: Row = dict(run=run.name, script_file=str(script_path), **rw_plan)
            if switches["execute"]:
                from .local_bindings import resolve_source
                from .local_live_ops import execute_script_with_backup_and_reopen

                target_proj = resolve_source(home, action, data)
                reuse_arch, reuse_disk = _reusable_before_from_scan(home, data)
                live_receipt = execute_script_with_backup_and_reopen(
                    home,
                    run,
                    target_proj,
                    script_path,
                    action_label="schematic_rewire",
                    reusable_before_archive=reuse_arch,
                    reusable_before_disk=reuse_disk,
                    include_reopen_drc=False,
                )
                reopened_eq = verify_rewire_equivalence(
                    Path(live_receipt["before_archive"]),
                    Path(live_receipt["reopened_archive"]),
                    generated_auto_nets=list(rw_plan.get("generated_auto_nets") or []),
                    plan=rw_plan,
                )
                from eda_agent.eda_adapter.schematic_lint import lint_schematic

                lint_before = lint_schematic(Path(live_receipt["before_archive"]))
                lint_after = lint_schematic(Path(live_receipt["reopened_archive"]))
                rw_out["live_execution"] = live_receipt
                _verify_drawings(rw_out, live_receipt)
                from .native_equivalence import after_reopen

                reopened_eq["native"] = after_reopen(run)
                reopened_eq["equivalent"] = (
                    reopened_eq["equivalent"] and reopened_eq["native"]["passed"]
                )
                rw_out["reopened_netlist_equivalence"] = reopened_eq
                rw_out["visual_lint"] = dict(before=lint_before, after=lint_after)
                if not reopened_eq.get("equivalent"):
                    rw_out["ok"] = False
                from .write_verification import finish_live_write

                finish_live_write(home, run, rw_out)
            put(run / "result.json", rw_out)
            return rw_out

        raw_bytes = arch.read_bytes() if arch.suffix.lower() != ".eprj3" else b""
        if switches["inspect_only"]:
            from eda_agent.eda_adapter.schematic_lint import lint_schematic

            from .local_text_maps import build_schematic_page_maps

            target_src: Path | bytes = arch if arch.suffix.lower() == ".eprj3" else raw_bytes
            diag = inspect_schematic_quality(target_src)
            diag["visual_lint"] = lint_schematic(target_src)
            diag["page_maps"] = build_schematic_page_maps(
                target_src,
                page_name=str(data.get("page_name") or "") or None,
            )
            put(run / "schematic-quality.json", diag)
            put(run / "result.json", diag)
            return diag
        if not raw_bytes:
            raise ValueError("schematic 离线整理模式需要 archive (.epro2) 或 scan 运行号")
        after_bytes, sch_report = plan_and_apply_schematic_organization(
            raw_bytes,
            sections=data.get("sections"),
            paper=str(data.get("paper") or "A3"),
            arrange_internal=switches["arrange_internal"],
            title=str(data.get("title") or "原理图整理方案"),
            page_name=str(data.get("page_name") or ""),
            page_uuid=str(data.get("page_uuid") or ""),
        )
        out_arch = run / "organized.epro2"
        out_arch.write_bytes(after_bytes)
        svgs = render_before_after_schematic_svgs(
            raw_bytes,
            after_bytes,
            sch_report,
            run,
            zoom_module_members=data.get("zoom_members"),
        )
        from eda_agent.eda_adapter.schematic_annotations import page_frames
        from eda_agent.eda_adapter.schematic_frames import verify_title_blocks_preserved
        from eda_agent.eda_adapter.schematic_organizer import _load_snapshot

        organized = _load_snapshot(after_bytes)
        current = next(sh for sh in organized.sheets if sh.document.uuid == sch_report["page_uuid"])
        partition_frames = page_frames(organized, current, data, sch_report.get("regions"))
        script_path = run / "organize_schematic.js"
        script_path.write_text(
            render_native_schematic_move_script(
                sch_report,
                page_uuid=str(data.get("page_uuid") or ""),
                page_name=str(data.get("page_name") or ""),
                partition_frames=partition_frames,
            ),
            encoding="utf-8",
        )
        sch_out: Row = dict(
            run=run.name,
            organized_archive=str(out_arch),
            script_file=str(script_path),
            partition_frames=partition_frames,
            previews=svgs,
            **sch_report,
        )
        if switches["execute"]:
            if sch_report.get("pagination_needed"):
                raise ValueError("图纸容量不足，请分区分页或调整纸张后再整理")
            from eda_agent.eda_adapter.cbb_sch_layout import verify_schematic_netlist_equivalence

            from .local_bindings import resolve_source
            from .local_live_ops import execute_script_with_backup_and_reopen

            target_proj = resolve_source(home, action, data)
            reuse_arch, reuse_disk = _reusable_before_from_scan(home, data)
            live_receipt = execute_script_with_backup_and_reopen(
                home,
                run,
                target_proj,
                script_path,
                action_label="schematic",
                reusable_before_archive=reuse_arch,
                reusable_before_disk=reuse_disk,
                include_reopen_drc=False,
            )
            before_snap = _load_snapshot(Path(live_receipt["before_archive"]))
            reopened_snap = _load_snapshot(Path(live_receipt["reopened_archive"]))
            reopened_eq = verify_schematic_netlist_equivalence(
                before_snap,
                reopened_snap,
                allow_dangling_line_groups=True,
            )
            tb_check = verify_title_blocks_preserved(before_snap, reopened_snap)
            sch_out["live_execution"] = live_receipt
            _verify_drawings(sch_out, live_receipt)
            from .native_equivalence import after_reopen

            reopened_eq["native"] = after_reopen(run)
            reopened_eq["equivalent"] = (
                reopened_eq["equivalent"] and reopened_eq["native"]["passed"]
            )
            sch_out["reopened_netlist_equivalence"] = reopened_eq
            sch_out["title_block_preservation"] = tb_check
            if not reopened_eq.get("equivalent") or not tb_check.get("preserved"):
                sch_out["ok"] = False
            from .write_verification import finish_live_write

            finish_live_write(home, run, sch_out)
        put(run / "result.json", sch_out)
        return sch_out
    if action == "eco":
        from eda_agent.eco_engine.revision_workflow import (
            plan_eco_revision,
            render_native_eco_script,
            verify_eco_archive,
        )

        if data.get("verify_after_archive") and data.get("plan_run"):
            plan_dir = record(home, str(data["plan_run"]))
            saved_plan = get(plan_dir / "eco-plan.json")
            ver = verify_eco_archive(
                saved_plan, Path(str(data["verify_after_archive"])).resolve(strict=True)
            )
            put(run / "eco-verify.json", ver)
            ver_out: Row = dict(run=run.name, **ver)
            if not ver["passed"]:
                ver_out["ok"] = False
            put(run / "result.json", ver_out)
            return ver_out

        if data.get("archive"):
            arch = Path(str(data["archive"])).resolve(strict=True)
        elif data.get("scan"):
            arch = record(home, str(data["scan"])) / "before/board.epro2"
        else:
            raise ValueError("eco 动作需要 archive (.epro2) 或 scan 运行号")
        inherited_zones: list[Row] = []
        if data.get("base_draft"):
            base_design = get(record(home, str(data["base_draft"])) / "design.json")
            inherited_zones = list(base_design.get("reserved_zones") or [])
        plan = plan_eco_revision(arch, data, inherited_reserved_zones=inherited_zones)
        put(run / "eco-plan.json", plan)
        eco_out: Row = dict(run=run.name, **plan)
        eco_out.pop("protected_parts")  # 逐件快照只存入计划，避免反复送给模型。
        if plan["validated"]:
            script_path = run / "eco_apply.js"
            add_sub_page = str((data.get("add_subcircuit") or {}).get("page_name") or "")
            script_path.write_text(
                render_native_eco_script(
                    plan,
                    page_uuid=str(data.get("page_uuid") or ""),
                    page_name=str(data.get("page_name") or add_sub_page),
                    sync_pcb=switches["sync_pcb"],
                ),
                encoding="utf-8",
            )
            eco_out["script_file"] = str(script_path)
            if switches["execute"]:
                from .local_bindings import resolve_source
                from .local_live_ops import execute_script_with_backup_and_reopen

                target_proj = resolve_source(home, action, data, plan)
                reuse_arch, reuse_disk = _reusable_before_from_scan(home, data)
                live_receipt = execute_script_with_backup_and_reopen(
                    home,
                    run,
                    target_proj,
                    script_path,
                    action_label="eco",
                    eco_plan=plan,
                    reusable_before_archive=reuse_arch,
                    reusable_before_disk=reuse_disk,
                    include_reopen_drc=switches["sync_pcb"],
                )
                eco_out["live_execution"] = live_receipt
                _verify_drawings(eco_out, live_receipt)
                reopened_ver = verify_eco_archive(plan, Path(live_receipt["reopened_archive"]))
                graph_check = reopened_ver["graph_board"]
                from .native_equivalence import after_reopen

                graph_check["native"] = after_reopen(run)
                graph_check["passed"] = graph_check["passed"] and graph_check["native"]["passed"]
                if not graph_check["passed"]:
                    reopened_ver.update(ok=False, passed=False, verdict="GRAPH_BOARD_MISMATCH")
                put(run / "eco-verify.json", reopened_ver)
                eco_out["reopened_verification"] = reopened_ver
                # 保留计划和图纸检查结果，由最终核验区分待选料与写入异常。
                from .write_verification import finish_live_write

                finish_live_write(home, run, eco_out)
        put(run / "result.json", eco_out)
        return eco_out
    if action in ("compare", "undo", "explore"):
        from .local_explore import explore

        result_explore = explore(home, run, action, data)
        put(run / "result.json", result_explore)
        return result_explore
    if action == "draft":
        if any(k in data for k in ("targets", "translate", "rotate", "align", "array")):
            from .local_explore import explore

            result_transform = explore(home, run, "explore", data)
            put(run / "result.json", result_transform)
            return result_transform
        return design(home, run, data)
    if action == "cancel":
        prior = record(home, data["draft"])
        scan = record(home, get(prior / "design.json")["scan"])
        target = Path(get(scan / "result.json")["source"])
        if (prior / "consumed.json").exists():
            raise ValueError("方案已执行，须查看写入状态")
        (prior / "cancelled").touch(exist_ok=False)
        cancelled = dict(
            cancelled=prior.name,
            unchanged=projects.folder_files(target.parent) == get(scan / "disk.json"),
        )
        put(run / "result.json", cancelled)
        return cancelled
    if action == "apply":
        if set(data) != {"draft"}:
            raise ValueError("只可提交明确草案，不能追加范围")
        draft = record(home, data["draft"])
        if not (draft / "binding.json").exists():
            raise ValueError("仅供研究的草案不可提交，请查看 audit.json")
        from .local_bindings import resolve_source

        resolve_source(home, action, data)
    if action == "manual" and data.get("reuse"):
        from .local_design import manual_proof

        prior = record(home, data["reuse"])
        proof = manual_proof(home, prior.name)
        if (
            not set(data["pages"]) <= set(proof["pages"])
            or data.get("url", proof["url"]) != proof["url"]
        ):
            raise ValueError("缓存页码或地址不符")
        result_cached = dict(run=prior.name, cached=True, **proof)
        put(run / "result.json", result_cached)
        return result_cached
    if action == "manual" and "url" not in data:
        path = record(home, data["scan"]) / "geometry.json"
        (part,) = [p for p in get(path)["components"] if p["des"] == data["part"]]
        candidates = part["part_identity"].get("Datasheet", [])
        url = next(
            (
                u
                for u in candidates
                if u.startswith("https://") and u.lower().split("?")[0].endswith(".pdf")
            ),
            None,
        )
        if not url:
            missing = dict(
                run=run.name,
                status="SEARCH_NEEDED",
                mpn=part["mpn"],
                identity=part["part_identity"],
            )
            put(run / "result.json", missing)
            return missing
        data["url"] = url
    if action == "manual":
        from eda_agent.module_engine.local_manual import fetch

        put(run / "request.json", dict(action=action, arguments=data))

        result_manual = dict(run=str(run), **fetch(run, data))
        put(run / "result.json", result_manual)
        return dict(
            run=str(run), sha256=result_manual["excerpt"]["sha256"], images=result_manual["images"]
        )
    if action in ("inspect", "review", "layers"):
        from .local_bindings import resolve_source

        data["source"] = str(resolve_source(home, action, data))
    target_note = "当前修改目标未改变；如需切换请再次执行 inspect 并传 switch_project=true"
    if (
        action == "inspect"
        and not switches["refresh"]
        and not switches["switch_project"]
        and (home / "current-project.json").is_file()
    ):
        from .circuit_info import cached_query
        from .local_bindings import selected

        cached = cached_query(home, data, Path(data["source"]))
        if cached is not None:
            result_cached = dict(
                action=action,
                run=str(run),
                source=data["source"],
                **cached,
            )
            result_cached["target_selected"] = Path(selected(home)["source"]) == Path(
                data["source"]
            )
            if not result_cached["target_selected"]:
                result_cached["target_note"] = target_note
            put(run / "request.json", dict(action=action, arguments=data))
            put(run / "result.json", result_cached)
            return result_cached
    if action == "init":
        from eda_agent.eda_adapter.cbb_archive import build_blank_receiver_epro2

        from .local_bindings import (
            initialize_library,
            install_pin,
            list_available_libraries,
            onboarding_summary,
            save_preferences,
        )

        if switches["list_libraries"]:
            available = list_available_libraries(home)
            result_list: Row = dict(
                status="LISTED",
                libraries=available,
                count=len(available),
                onboarding=onboarding_summary(home),
            )
            put(run / "result.json", result_list)
            return result_list

        is_install = switches["install"]
        switch_req = switches["switch_library"] or switches["select_library"]
        lib_mode = str(data.get("library_mode") or data.get("mode") or "").strip().lower()
        explicit_source = data.get("source")
        # 安装阶段、手选模式、显式路径或关闭 auto_create 时绝不抢建默认库。
        want_auto_create = (
            not is_install
            and not switch_req
            and not explicit_source
            and lib_mode not in ("manual", "none")
            and switches["auto_create"]
        )

        explicit_root_raw = data.get("project_root")
        roots_override = [Path(str(explicit_root_raw)).resolve()] if explicit_root_raw else None

        def _create_blank_library() -> Path:
            c_init = client.start_desktop_client()
            backend_init = LocalBatchBackend(c_init, home)
            env_init = backend_init.local_environment()
            if roots_override is not None:
                target_root = roots_override[0]
                in_registered = str(target_root) in [
                    str(Path(r).resolve()) for r in (env_init.get("roots") or []) if r
                ]
            else:
                roots_init = env_init.get("roots") or []
                if not roots_init:
                    raise ValueError("客户端未配置本地工程目录，无法创建空白历史模块复用库")
                target_root = Path(str(roots_init[0])).resolve(strict=True)
                in_registered = True
            target_index = target_root / NAME / (NAME + ".eprj3")
            if target_index.parent.exists():
                raise ValueError(f"目录 {target_index.parent} 已存在，请先核对已有文件再决定")
            raw_blank = build_blank_receiver_epro2(
                None,
                friendly_name=NAME,
                description="嘉立创 EDA AI 硬件助手默认历史模块复用库",
                board_width_mil=3500.0,
                board_height_mil=2400.0,
                include_sheet_frame=False,
                native_outline=True,
            )
            ticket = local_intent(
                run,
                dict(
                    env_init,
                    local_project_path=str(target_index),
                    action="create_blank_library",
                ),
            )
            with local_call(run, c_init, "import_new", ticket):
                if in_registered:
                    native.import_new(
                        c_init, home, target_index, raw_blank, into_registered_root=True
                    )
                else:
                    # 隔离目录建库：用临时空槽导入后再验证身份，绝不改写真实用户工程目录与 config.json
                    native.import_new(
                        c_init,
                        home,
                        target_index,
                        raw_blank,
                        into_registered_root=False,
                    )
            native.check_library(c_init, home, target_index, env_init, first_open=True)
            return target_index

        try:
            result_init = initialize_library(
                home,
                explicit_source,
                switch=switch_req,
                auto_create=want_auto_create,
                create_callback=_create_blank_library if want_auto_create else None,
                roots_override=roots_override,
            )
        except Exception as exc:
            if (
                want_auto_create
                and not switch_req
                and not explicit_source
                and "多个同名" not in str(exc)
            ):
                result_init = dict(
                    status="CLIENT_UNAVAILABLE",
                    bound=False,
                    created=False,
                    reason=f"无法连接嘉立创客户端自动创建空白库（{exc}）；可稍后重试、手动选择已有库或直接独立设计",
                )
            else:
                raise

        if is_install:
            saved_library: Row | None = (
                {
                    str(k): result_init[k]
                    for k in ("index", "root", "account", "boards", "name", "library_id")
                    if k in result_init
                }
                if result_init.get("bound")
                else None
            )
            install_pin(home, saved_library)
            result_init["installPin"] = str(Path(sys.prefix) / "eda-local-install.json")
        else:
            effective_mode = lib_mode or (
                "manual"
                if (switch_req or explicit_source)
                else ("auto" if result_init.get("bound") else "none")
            )
            if effective_mode not in ("auto", "manual", "none"):
                effective_mode = "auto"
            if (
                "preferences" in data
                or "library_mode" in data
                or "mode" in data
                or switches["complete_onboarding"]
                or result_init.get("bound")
            ):
                result_init["preferences"] = save_preferences(
                    home,
                    data.get("preferences"),
                    library_mode=effective_mode,
                    initialized=True,
                )
        if result_init.get("bound"):
            try:
                refreshed = refresh(home)
                result_init["modules"] = refreshed["modules"]
                result_init["module_count"] = len(refreshed["modules"])
            except (OSError, ValueError, KeyError):
                result_init["modules"] = []
                result_init["module_count"] = 0
        else:
            result_init["modules"] = []
            result_init["module_count"] = 0
        result_init["onboarding"] = onboarding_summary(home)
        put(run / "result.json", result_init)
        return result_init
    if action == "index":
        from .local_design import query_modules
        from .reuse_flow import search_cards

        limit = data.get("preview_limit", 0)
        if type(limit) is not int or not 0 <= limit <= 3:
            raise ValueError("preview_limit 只接受 0 到 3 的整数")
        from .historical_source import reading_library

        with reading_library():
            result_index = search_cards(home, data) or query_modules(home, data)
            if limit:
                from .reuse_search import check_sources

                check_sources(home, result_index.get("candidates", []), limit)
        result_index["run"] = run.name
        for number, item in enumerate(result_index.get("candidates", []), 1):
            item["candidate_number"] = number
        put(run / "result.json", result_index)
        return result_index
    if action == "note":
        try:
            result_note = refresh(home, data)
            result_note = {
                k: result_note[k]
                for k in ("library_id", "library_name", "source", "version", "modules")
                if k in result_note
            }
            put(run / "result.json", result_note)
            return result_note
        except (OSError, ValueError, KeyError) as exc:
            result_note = dict(
                action=action, run=str(run), status="UNAVAILABLE", error=str(exc), modules=[]
            )
            put(run / "result.json", result_note)
            return result_note
    c = client.start_desktop_client()
    backend = LocalBatchBackend(c, home)
    env = backend.local_environment()
    result: Row = dict(action=action, run=str(run), version=c.version, mode=env["mode"])
    if action == "reconcile":
        from .local_write import reconcile

        if get(record(home, data["receipt"]) / "request.json")["action"] == "append":
            from .local_library import reconcile_append

            result.update(reconcile_append(home, run, data, c, env))
        else:
            result.update(reconcile(home, run, data, backend, env))
    elif action == "mechanical":
        from eda_agent.eda_adapter import _live_scope

        from .layout_workspace import check_local_root
        from .local_write import require_disk, sandbox_owner
        from .mechanical_check import check_3d

        source = record(home, data["record"])
        info = get(source / "result.json")
        if info["action"] not in ("review", "sandbox", "inspect", "apply"):
            raise ValueError("只接受实读或成功重开的回执")
        target = Path(info["source"])
        owner = sandbox_owner(home, target, env)
        check_local_root(target, dict(env, skill_home=str(owner)))
        observed = info["action"] != "apply"
        before = get(source / ("disk.json" if observed else "post.json"))
        archive = source / ("before" if observed else "reopened")
        ident = get(archive / "live.json")
        if (
            ident["account_uuid"] != env["account_uuid"]
            or ident["project_uuid"] != projects.ids(target)[1]
        ):
            raise ValueError("机械核查工程或账号不符")
        backend.ensure_closed(target)
        require_disk(target, before)
        cache_key = sha256(
            json.dumps([before, ident["pcb_doc_uuid"]], sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        cache_file = home / "cache" / "mechanical" / (cache_key + ".json")
        if cache_file.is_file():
            report = get(cache_file)
            if report.get("pcb_doc_uuid") != ident["pcb_doc_uuid"]:
                raise ValueError("机械缓存主板身份不符")
            result["cached"] = True
        else:
            package = run / "components.zip"
            package.write_bytes(_live_scope.capture_obj(target, ident["pcb_doc_uuid"]))
            require_disk(target, before)
            report = check_3d(archive / "board.epro2", obj_zip=package)
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            put(cache_file, report)
        if report["pcb_doc_uuid"] != ident["pcb_doc_uuid"]:
            raise ValueError("模型与主板不符")
        put(run / "mechanical.json", report)
        result.update(
            project=info["project"],
            evidence=report["evidence_mode"],
            missing=report["missing_height_designators"],
            collisions=report["collisions_3d"],
            connector_access=report.get("connector_access"),
            height_violations=report.get("height_violations"),
            keepout_violations=report.get("keepout_violations"),
            count=report["component_count"],
            unchanged=True,
        )
    elif action == "layers":
        import shutil

        from .local_design import ink_check

        path = Path(data["source"])
        source_key = sha256(
            json.dumps(
                projects.folder_files(path.parent), sort_keys=True, ensure_ascii=False
            ).encode()
        ).hexdigest()
        cache = home / "cache" / "layers" / source_key
        if cache.is_dir() and (cache / "result.json").is_file():
            for name in ("all.zip", "letters.zip"):
                if not (cache / name).is_file():
                    raise ValueError("图层缓存不完整，须重新导出")
                shutil.copyfile(cache / name, run / name)
            result.update(get(cache / "result.json"))
            result["cached"] = True
        else:
            exported = native.fabrication(c, home, path, env, run)
            cache.mkdir(parents=True, exist_ok=True)
            for name in ("all.zip", "letters.zip"):
                shutil.copyfile(run / name, cache / name)
            put(cache / "result.json", exported)
            result.update(exported)
        result["silk"] = ink_check(run, path)["clear"]
    elif action == "append":
        from .local_library import append_module

        result.update(append_module(home, run, data, confirm, c, env))
    elif action == "example":
        from .local_library import example

        result.update(example(home, run, data, confirm, c, env))
    elif action == "restore":
        from .local_write import restore

        result.update(restore(home, run, data, confirm, backend, env))
    elif action == "apply":
        from .local_write import apply

        result.update(apply(home, run, data, confirm, backend, env))
    elif action == "doctor":
        result.update(
            executable=str(c.executable),
            connected=True,
            mode=env["mode"],
            version=c.version,
            roots=env["roots"],
        )
    elif action in ("sandbox", "inspect", "review"):
        src = Path(data["source"]).resolve(strict=True)
        if action == "sandbox":
            if src.suffix.lower() != ".epro2":
                raise ValueError("隔离导入仅接收本地工程归档")
            name = "独立验收" + secrets.token_hex(4)
            index = home / "boards" / name / name / (name + ".eprj3")
            ticket = local_intent(
                run,
                dict(
                    env,
                    local_project_path=str(index),
                    host_archive_path=str(src),
                    host_archive_sha256=sha256(src.read_bytes()).hexdigest(),
                ),
            )
            approve(run, "导入新的隔离工作副本", index, f"来源 {src}", get(run / "intent.json"))
            raw = cbb_live._copy_payload(src, ticket, name)
            with local_call(run, c, "import_new", ticket):
                native.import_new(c, home, index, raw)
            src = index
        if action == "sandbox":
            # 首开时专业版会补写工程清单。只在本次刚创建的工程完成首开并核实板卡。
            native.check_library(c, home, src, env, first_open=True)
        disk = projects.folder_files(src.parent)
        live = snapshot(backend, src, env, run / "before")
        if projects.folder_files(src.parent) != disk:
            raise ValueError("读取前后现场不一致")
        put(run / "disk.json", disk)
        from eda_agent.historical_assets.project_parser import parse_layout_board

        from .local_audit import baseline, context, return_path_review

        path = run / "before/board.epro2"
        board = parse_layout_board(path)
        ctx = context(path, board=board)
        put(run / "context.json", ctx)
        put(run / "geometry.json", board)
        from .local_design import search

        search_report, _ = search(home, run, path, board)
        result["history"] = search_report["status"]
        result["questions"] = [
            p["question"] for p in search_report.get("pages", []) if p["question"]
        ]
        result["layers"] = native.fabrication(c, home, src, env, run)
        from .local_design import ink_check

        result["silk"] = ink_check(run, path)["clear"]
        from .circuit_info import build_and_save, query_index

        result["return_paths"] = return_path_review(run, board, "before", path)
        circuit = build_and_save(
            home,
            src,
            board,
            ctx,
            search_report,
            return_paths=result["return_paths"],
            scan=run.name,
        )
        result["scan"] = run.name
        result["circuit"] = query_index(circuit, data, home)
        from eda_agent.pcb_organizer.generic_board import layout_geometry

        result["audit"] = baseline(
            home,
            run,
            layout_geometry(board),
            get(run / "context.json"),
            {
                k: data[k]
                for k in (
                    "targets",
                    "critical",
                    "checks",
                    "parameter_examples",
                    "judgments",
                    "pairs",
                )
                if k in data
            },
            search_report,
        )
        if projects.folder_files(src.parent) != disk:
            raise ValueError("导出后工程有变化，不能沿用现场")
        result.update(
            source=str(src),
            project=live.project_uuid,
            count=len(live.poses),
            drc=live.drc_summary,
            target_selected=False,
        )
        if action == "inspect":
            from .local_bindings import select_verified
            from .local_live_ops import mechanical_evidence

            if (run / "audit.json").is_file():
                baseline_report = get(run / "audit.json")
                result["audit"].update(
                    geometry=baseline_report.get("geometry"),
                    gerber_silk_clear=(baseline_report.get("ink") or {}).get("clear"),
                    drc_summary=live.drc_summary,
                )
            if (run / "mechanical.json").is_file():
                result["audit"]["mechanical_3d"] = mechanical_evidence(get(run / "mechanical.json"))

            def save_inspection(selection: str | None) -> None:
                if selection:
                    result.update(target_selected=True, selection=selection)
                else:
                    result["target_note"] = target_note
                put(run / "result.json", result)

            select_verified(
                home,
                action,
                data,
                src,
                dict(
                    account_uuid=live.account_uuid,
                    project_uuid=live.project_uuid,
                    board_uuid=live.board_uuid,
                    pcb_doc_uuid=live.pcb_doc_uuid,
                ),
                env,
                save_result=save_inspection,
            )
            return result
        if action == "review":
            from eda_agent.module_engine.manual_sources import ManualIndex
            from eda_agent.pcb_organizer import initial_layout, routing_analysis

            from .fact_check import build_facts

            evidence: Row = {
                "plan": str(run / "routing-plan.json"),
                "summary": str(run / "routing-summary.json"),
                "priorities": str(run / "routing-priorities.json"),
            }
            try:
                plan = initial_layout.generate_initial_layout(
                    path,
                    manual_snapshot=ManualIndex(
                        version="eda-agent/manuals/v1", records=[]
                    ).model_dump(),
                    fixed_designators=sorted(p["des"] for p in board["components"]),
                    draft_poses={p["des"]: [p["x"], p["y"], p["ang"]] for p in board["components"]},
                    max_draft_shift_mil=0.0,
                    keep_fixed_labels=True,
                    design_policy="advisory",
                    ownership_policy="bounded",
                )
                pose_state = routing_analysis.pose_state(
                    None,
                    plan.get("draft_poses") if plan.get("feasible") else None,
                    {p["des"]: [p["x"], p["y"], p["ang"]] for p in board["components"]},
                    effective="reopened",
                )
                cells = (plan.get("metrics") or {}).get("congestion_cells")
                if cells is not None:
                    put(run / "congestion-cells.json", cells)
                evidence["congestion_cells"] = (
                    str(run / "congestion-cells.json") if cells is not None else None
                )
                base_routing = routing_analysis.compact(
                    plan, board=board, pose_state=pose_state, evidence=evidence
                )
                probe_options = dict(data.get("routing_probe") or {})
                probes = []
                if switches["routing_probe.enabled"] and plan.get("feasible"):
                    try:
                        probes = routing_analysis.probe_priorities(
                            board,
                            plan.get("draft_poses") or {},
                            base_routing["highest_priority"],
                            limit=int(probe_options.get("limit", 3)),
                            budget=int(probe_options.get("budget", 20000)),
                            options=probe_options,
                        )
                    except Exception as exc:
                        base_routing["probe_error"] = str(exc)
                put(run / "routing-probes.json", probes)
                evidence["probes"] = str(run / "routing-probes.json") if probes else None
                routing = routing_analysis.compact(
                    plan, board=board, pose_state=pose_state, evidence=evidence, probes=probes
                )
                if base_routing.get("probe_error"):
                    routing["probe_error"] = base_routing["probe_error"]
                capacity_options = dict(data.get("routing_capacity") or {})
                capacity_full: Row | None = None
                if switches["routing_capacity.enabled"] and plan.get("feasible"):
                    try:
                        from eda_agent.pcb_organizer import routing_capacity

                        capacity_full = routing_capacity.analyze(
                            board,
                            plan.get("draft_poses") or {},
                            plan,
                            limit=int(capacity_options.get("limit", 6)),
                            order_probe=switches["routing_capacity.probe_order"],
                            order_limit=int(capacity_options.get("order_limit", 2)),
                            order_budget=int(capacity_options.get("order_budget", 10000)),
                            order_time_s=float(capacity_options.get("order_time_s", 1.0)),
                        )
                        put(run / "routing-capacity.json", capacity_full)
                        evidence["capacity"] = str(run / "routing-capacity.json")
                        routing["capacity"] = routing_capacity.brief(capacity_full)
                        routing["evidence"] = evidence
                    except Exception as exc:
                        routing["capacity"] = {"status": "UNKNOWN", "reason": str(exc)}
                else:
                    routing["capacity"] = {"status": "NOT_RUN"}
                try:
                    from eda_agent.pcb_organizer.routing_svg import render_routing_svg

                    congestion = (plan.get("metrics") or {}).get("congestion", {}) or {}
                    svg_path = render_routing_svg(
                        board,
                        plan.get("draft_poses")
                        or {p["des"]: [p["x"], p["y"], p["ang"]] for p in board["components"]},
                        run / "routing.svg",
                        probes=probes,
                        congestion_cells=cells if isinstance(cells, list) else None,
                        cell_mil=congestion.get("cell_mil"),
                        capacity=capacity_full,
                    )
                    evidence["svg"] = svg_path
                    routing["evidence"] = evidence
                except Exception as exc:
                    routing["svg_error"] = str(exc)
                put(run / "routing-plan.json", plan)
                put(run / "routing-priorities.json", routing_analysis.priorities(plan))
                put(run / "routing-summary.json", routing)
            except Exception as exc:
                routing = {
                    "status": "UNKNOWN",
                    "reason": str(exc),
                    "evidence": evidence,
                    "limitations": [
                        "可布线性分析失败，未把结果当成零风险",
                        "其他独立检查继续，不以此替代几何、资料、DRC 或 3D 检查",
                    ],
                }
                put(run / "routing-summary.json", routing)
            routing_payload = routing_analysis.brief_routing(routing)
            result["routing"] = routing_payload

            mechanical_report = (
                get(run / "mechanical.json") if (run / "mechanical.json").exists() else None
            )
            if isinstance(mechanical_report, dict) and "error" in mechanical_report:
                three_d_error = str(mechanical_report.get("error"))
                mechanical_report = None
            else:
                three_d_error = None
            result["facts"] = build_facts(
                board,
                data=data,
                ink=get(run / "ink.json"),
                mechanical=mechanical_report,
                drc=live.drc_summary,
                layers=result.get("layers"),
                routing=routing_payload,
                three_d_attempted=True,
                three_d_error=three_d_error,
            )
            if three_d_error:
                result["mechanical_error"] = three_d_error
            result.pop("audit", None)
            result["status"] = "只读事实检查"
    else:
        raise ValueError("操作尚未接通")
    put(run / "result.json", result)
    return result
