"""局部布局的受控入口。所有 EDA 调用只经本地适配器执行。"""

from __future__ import annotations

import json
import os
import secrets
import time
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from typing import Any

from eda_agent.eda_adapter import cbb_live, cbb_local, client, project_paths
from eda_agent.eda_adapter import local_skill as native
from eda_agent.eda_adapter import online_project as projects
from eda_agent.eda_adapter.batch_local import LocalBatchBackend
from eda_agent.eda_adapter.cbb_archive import build_blank_receiver_epro2
from eda_agent.eda_adapter.write_permit import WritePermit, _window

from .historical_source import _meta, folder_snapshot, host_pcbs

Row = dict[str, Any]
NAME = "历史模块复用库"


def put(path: Path, value: Any, *, new: bool = False) -> None:
    temp = path.with_name(secrets.token_hex(12) + ".tmp")
    with temp.open("x", encoding="utf8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    if new:
        temp.rename(path)
    else:
        temp.replace(path)


def get(path: Path) -> Any:
    return json.loads(path.read_text("utf-8-sig"))


def permit(folder: Path, baseline: Row) -> WritePermit:
    def record(what: str) -> None:
        put(
            folder / (secrets.token_hex(8) + ".event.json"),
            dict(time=time.time(), event=what),
            new=True,
        )

    put(folder / "intent.json", baseline, new=True)
    return WritePermit(int(time.time() * 1000) + 600_000, baseline, record, record)


def snapshot(backend: LocalBatchBackend, path: Path, env: Row, out: Path) -> Any:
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
        include_drc=True,
    )
    save_snapshot(live, out)
    return live


def save_snapshot(live: Any, out: Path) -> None:
    if not live.archive_bytes or not live.drc_summary or not live.drc_details:
        raise ValueError("现场归档或原生检查明细不完整")
    out.mkdir(exist_ok=False)
    (out / "board.epro2").write_bytes(live.archive_bytes)
    info = asdict(live)
    info.pop("archive_bytes")
    put(out / "live.json", info)


def library(c: client.Client, home: Path, env: Row, run: Path, data: Row) -> Row:
    marker = home / "library.json"
    known = get(marker) if marker.exists() else {}
    if known and known["account"] != env["account_uuid"]:
        raise ValueError("本地账号发生变化")
    root = Path(known.get("root", data.get("scope", env["roots"][0])))
    if str(root) not in env["roots"]:
        raise ValueError("库作用域必须为已登记的本机目录")
    cbb_local._directory(root)
    index = root / NAME / (NAME + ".eprj3")
    seen = project_paths.observe(home, index)
    if seen["account"] != env["account_uuid"] or seen["roots"] != env["roots"]:
        raise ValueError("工程列表或账号变化")
    entries = [
        e for e in seen["entries"] if not data.get("scope") and not known or e["root"] == str(root)
    ]
    created = False
    if known:
        index = Path(known["index"])
        if not index.is_file() or not set(known["boards"]) <= set(get(index)["profile"]["boards"]):
            candidates = [
                p
                for r in env["roots"]
                for p in Path(r).glob("*/*.eprj3")
                if set(known["boards"]) <= set(get(p)["profile"]["boards"])
            ]
            if len(candidates) != 1:
                raise ValueError("原库身份未唯一找回，禁止覆盖或再建")
            (index,) = candidates
            root = index.parent.parent
        if not set(known["boards"]) <= set(get(index)["profile"]["boards"]):
            raise ValueError("原库身份变化，禁止覆盖或再建")
    elif entries:
        if len(entries) != 1:
            raise ValueError("工程列表中存在多个同名库，请核实后指定已登记的 scope")
        (entry,) = entries
        root = Path(entry["root"])
        if not entry["valid"] or entry["name"] != NAME:
            raise ValueError("同名工程身份未知")
        (index,) = [p for p in root.glob("*/*.eprj3") if entry["id"] in projects.ids(p)]
    else:
        if os.path.lexists(index.parent) or any(root.glob("*/" + index.name)):
            raise ValueError("已有同名目录或未登记的同名库，禁止覆盖")
        stage = home / "first-import" / NAME / index.name
        raw = build_blank_receiver_epro2(
            None,
            friendly_name=NAME,
            include_sheet_frame=False,
            description="每页绘制一组电路，保存后由硬件助手索引。",
            native_outline=True,
            page_names=("模块草图",),
        )
        ticket = permit(
            run,
            dict(
                env,
                local_project_path=str(stage),
                publish=str(index),
                sha256=sha256(raw).hexdigest(),
            ),
        )
        with _window(c, "import_new", ticket):
            native.import_new(c, home, stage, raw)
        native.receiver(c, stage, env)
        if os.path.lexists(index.parent):
            raise ValueError("目标已被占用")
        import shutil

        staging = root / (".eda-local-" + secrets.token_hex(10))
        shutil.copytree(stage.parent, staging)
        if projects.folder_files(staging) != projects.folder_files(stage.parent):
            raise ValueError("发布副本不一致")
        staging.rename(index.parent)
        created = True
    check = native.check_library(c, home, index, env)
    visible = project_paths.observe(home, index)
    hits = [
        e
        for e in visible["entries"]
        if e["root"] == str(root) and e["id"] in projects.ids(index) and e["valid"]
    ]
    info = dict(
        index=str(index),
        root=str(root),
        account=env["account_uuid"],
        boards=known.get("boards") or sorted(get(index)["profile"]["boards"]),
    )
    put(marker, info)
    return dict(**info, created=created, opened=check, visible=len(hits) == 1, entries=hits)


def dispatch(home: Path, action: str, data: Row, confirm: str | None) -> Row:
    home.mkdir(parents=True, exist_ok=True)
    run = home / "runs" / (time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(4))
    run.mkdir(parents=True)
    client.trace.set(run / "cli.jsonl")
    put(run / "request.json", dict(action=action, arguments=data))
    (home / ".work/copy_projects").mkdir(parents=True, exist_ok=True)
    from .local_design import design, record, refresh

    if action == "remember":
        from .local_library import remember

        saved = remember(home, run, data, confirm)
        put(run / "result.json", saved)
        return saved
    if action == "draft":
        return design(home, run, data)
    if action == "cancel":
        prior = record(home, data["draft"])
        target = Path(get(prior / "binding.json")["source"])
        if (prior / "consumed.json").exists():
            raise ValueError("方案已执行，须查看写入状态")
        (prior / "cancelled").touch(exist_ok=False)
        cancelled = dict(
            cancelled=prior.name,
            unchanged=projects.folder_files(target.parent) == get(prior / "binding.json")["disk"],
        )
        put(run / "result.json", cancelled)
        return cancelled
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
            return dict(
                run=run.name,
                status="SEARCH_NEEDED",
                mpn=part["mpn"],
                identity=part["part_identity"],
            )
        data["url"] = url
    if action == "manual":
        from eda_agent.module_engine.local_manual import fetch

        result_manual = dict(run=str(run), **fetch(run, data))
        put(run / "result.json", result_manual)
        return dict(
            run=str(run), sha256=result_manual["excerpt"]["sha256"], images=result_manual["images"]
        )
    client.start_desktop()
    c = client.detect()
    backend = LocalBatchBackend(c, home)
    env = backend.local_environment()
    result: Row = dict(action=action, run=str(run), version=c.version, mode=env["mode"])
    if action == "reconcile":
        from .local_write import reconcile

        result.update(reconcile(home, run, data, backend, env))
    elif action == "mechanical":
        from eda_agent.eda_adapter import _live_scope

        from .layout_workspace import check_local_root
        from .local_write import require_disk, sandbox_owner
        from .mechanical_check import check_3d

        source = record(home, data["record"])
        info = get(source / "result.json")
        if info["action"] not in ("inspect", "apply"):
            raise ValueError("只接受实读或成功重开的回执")
        target = Path(info["source"])
        owner = sandbox_owner(home, target, env)
        check_local_root(target, dict(env, skill_home=str(owner)))
        observed = info["action"] == "inspect"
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
        package = run / "components.zip"
        package.write_bytes(_live_scope.capture_obj(target, ident["pcb_doc_uuid"]))
        require_disk(target, before)
        report = check_3d(archive / "board.epro2", obj_zip=package)
        if report["pcb_doc_uuid"] != ident["pcb_doc_uuid"]:
            raise ValueError("模型与主板不符")
        put(run / "mechanical.json", report)
        result.update(
            project=info["project"],
            evidence=report["evidence_mode"],
            missing=report["missing_height_designators"],
            collisions=report["collisions_3d"],
            count=report["component_count"],
            unchanged=True,
        )
    elif action == "layers":
        from .local_design import ink_check

        path = Path(data["source"])
        result.update(native.fabrication(c, home, path, env, run))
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
            executable=str(c.executable), doctor=client._value(c, "doctor"), roots=env["roots"]
        )
    elif action == "init":
        result.update(library(c, home, env, run, data))
        result["modules"] = refresh(home)["modules"]
    elif action in ("index", "note"):
        result.update(refresh(home, data if action == "note" else None))
    elif action in ("sandbox", "inspect"):
        if not (home / "library.json").exists():
            sub = run / "initialization"
            sub.mkdir()
            try:
                result["library"] = library(c, home, env, sub, data)
                refresh(home)
            except (OSError, ValueError, KeyError) as exc:
                result["library"] = dict(status="UNAVAILABLE", reason=str(exc))
        src = Path(data["source"]).resolve(strict=True)
        if action == "sandbox":
            if src.suffix.lower() != ".epro2":
                raise ValueError("隔离导入仅接收本地工程归档")
            name = "独立验收" + secrets.token_hex(4)
            index = home / "boards" / name / name / (name + ".eprj3")
            ticket = permit(
                run,
                dict(
                    env,
                    local_project_path=str(index),
                    host_archive_path=str(src),
                    host_archive_sha256=sha256(src.read_bytes()).hexdigest(),
                ),
            )
            raw = cbb_live._copy_payload(src, ticket, name)
            with _window(c, "import_new", ticket):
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
        from eda_agent.module_engine.context_rules import build_dynamic_context
        from eda_agent.module_engine.manual_sources import ManualIndex

        path = run / "before/board.epro2"
        put(
            run / "context.json",
            build_dynamic_context(
                path,
                functional_tree=True,
                include_rules=False,
                manual_index=ManualIndex(version="eda-agent/manuals/v1", records=[]),
            ),
        )
        board = parse_layout_board(path)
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
        if projects.folder_files(src.parent) != disk:
            raise ValueError("导出后工程有变化，不能沿用现场")
        result.update(
            source=str(src), project=live.project_uuid, count=len(live.poses), drc=live.drc_summary
        )
    else:
        raise ValueError("操作尚未接通")
    put(run / "result.json", result)
    return result
