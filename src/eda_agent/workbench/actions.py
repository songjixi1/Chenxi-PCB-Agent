"""聊天接续和本机工具事件。网页与模型均只改草稿，正式操作沿用原入口。"""

from __future__ import annotations

import sys
from pathlib import Path

from .geometry import Row
from .store import (
    STAGES,
    attach_readback,
    components,
    conflict,
    dump,
    edit,
    event,
    latest,
    resolve,
    resume,
    start,
    state,
    transaction,
)


def command(home: Path, action: str, args: Row) -> Row:
    if action == "collaborate" and "route_feedback" in args:
        from .route_feedback import compare_layouts

        return compare_layouts(home, args)
    if action == "workbench":
        from .server import create_server

        scope = start(home, Path(args["source"]))
        if args.get("reopened_run"):
            attach_readback(home, scope, args["reopened_run"])
        if args.get("serve", True):
            obj_zip = Path(args["obj_zip"]).resolve(strict=True) if args.get("obj_zip") else None
            with create_server(home, scope, int(args.get("port", 0)), obj_zip) as server:
                url = f"http://127.0.0.1:{server.server_port}/"
                sys.stdout.buffer.write((dump(dict(url=url, scope=scope)) + "\n").encode())
                sys.stdout.flush()
                if args.get("open"):
                    import webbrowser

                    webbrowser.open(url)
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
        return dict(ok=True, scope=scope)
    if (
        not args.get("scope")
        and not args.get("source")
        and (home / "current-project.json").is_file()
    ):
        from eda_agent.safe_executor.local_bindings import selected

        args = dict(args, source=selected(home)["source"])
    with transaction(home) as con:
        if action == "continue" and not (args.get("scope") or args.get("source")):
            targets = con.execute("SELECT DISTINCT source FROM projects LIMIT 2").fetchall()
            if len(targets) == 1:
                args = dict(args, source=targets[0][0])
        project = resolve(con, args)
        if action == "continue":
            from eda_agent.eda_adapter.schematic_organizer import _load_snapshot

            # 同一工程可留有多次存盘的草稿。接手按实读基线定位，不能直接取最后插入的行。
            if not project.get("busy"):
                actual = _load_snapshot(Path(project["source"])).archive_sha256
                if project["baseline"] != actual:
                    match = con.execute(
                        "SELECT scope FROM projects WHERE source=? AND baseline=?",
                        (project["source"], actual),
                    ).fetchone()
                    if args.get("scope") or not match:
                        raise ValueError(
                            "工程已在草稿外变化，请先重新读取工作台并核对差异，旧草稿已保留"
                        )
                    project = resolve(con, dict(scope=match[0]))
            return resume(con, project, args, str(args.get("actor") or "模型"))
        if args.get("details"):
            if any(
                k in args
                for k in (
                    "changes",
                    "updates",
                    "note",
                    "zone",
                    "selection",
                    "evidence",
                    "propose",
                    "accept",
                    "reject",
                    "restore",
                )
            ):
                raise ValueError(
                    "details=true 仅供读取，本次未提交修改。请移除 details，按当前版本提交草稿动作。"
                )
            return state(con, project)
        return edit(con, project, args)


def draft_place(project: Row, draft: Row) -> Row:
    """只输出相对原板发生过变化的位姿，保留草稿中用户定下的最终位置。"""
    pcb = project["views"][0]
    poses = {}
    for part in pcb["components"]:
        pose = draft["state"][part["id"]]
        if any(pose[k] != v for k, v in part["base"].items()):
            poses[part["ref"]] = dict(
                x_mil=pose["x"], y_mil=pose["y"], angle_deg=pose["angle"], side=pose["side"]
            )
    zones = []
    for zone in draft["zones"]:
        if zone["view"] == "pcb":
            x, y, r, t = zone["rect"]
            zones.append(
                dict(
                    anchor="point",
                    x_mil=x - pcb["bbox"][0],
                    y_mil=y - pcb["bbox"][1],
                    width_mil=r - x,
                    height_mil=t - y,
                    side="Both",
                    name=zone["text"],
                )
            )
    return dict(poses=poses, reserved_zones=zones)


def begin(home: Path, action: str, data: Row) -> Row:
    from eda_agent.eda_adapter.schematic_organizer import _load_snapshot

    with transaction(home) as con:
        project = resolve(con, data)
        scope = project["scope"]
        rev, draft = latest(con, scope)
        base = data.get("base_revision")
        if type(base) is not int or rev != base:
            return conflict(con, project, base, rev, draft)
        writing = bool(
            data.get("execute") and action in {"place", "schematic", "synthesize", "eco"}
        ) or action in {"apply", "restore", "append", "remember", "create", "layers", "mechanical"}
        stage = {
            "manual": STAGES[1],
            "review": STAGES[3],
            "inspect": STAGES[0],
            "compare": STAGES[3],
        }.get(action, STAGES[2])
        if writing or data.get("from_draft"):
            if action not in ("place", "schematic", "synthesize", "eco"):
                raise ValueError("请使用相应的原生入口处理此操作")
            source = Path(project["source"])
            if (
                source.suffix.lower() != ".eprj3"
                or _load_snapshot(source).archive_sha256 != project["baseline"]
            ):
                raise ValueError("当前草稿来自归档或工程已变化，请实读后重新关联")
            data["source"] = str(source)
            if writing:
                from eda_agent.eda_adapter.online_project import folder_files
                from eda_agent.safe_executor.local_design import record

                data["_scope_disk"] = folder_files(source.parent)
                if data.get("reopened_run") or data.get("scan"):
                    run = record(home, str(data.get("reopened_run") or data.get("scan")))
                    archive = (
                        run / ("reopened" if data.get("reopened_run") else "before") / "board.epro2"
                    )
                    if action in ("schematic", "eco"):
                        data.setdefault("archive", str(archive))
                    for field in ("archive", "host_archive"):
                        if data.get(field) and Path(data[field]).resolve(
                            strict=True
                        ) != archive.resolve(strict=True):
                            raise ValueError("请求的归档与当前基线不符")
                elif data.get("archive") or data.get("host_archive"):
                    raise ValueError("从归档写回需关联同一工程的 scan 或 reopened_run")

            def inherited(zones: list[Row]) -> list[Row]:
                result = list(zones)
                for zone in project.get("constraints", []):
                    if zone in result:
                        continue
                    if any(z.get("id") and z.get("id") == zone.get("id") for z in result):
                        raise ValueError("请求与已保留区域不一致，请核对区域边界")
                    result.append(zone)
                return result

            if action == "place":
                if (
                    data.get("from_draft")
                    and project.get("readback_run")
                    and not (data.get("scan") or data.get("reopened_run"))
                ):
                    data["reopened_run"] = project["readback_run"]
                plan = draft_place(project, draft)
                if data.get("from_draft"):
                    data["poses"] = plan["poses"]
                data["reserved_zones"] = inherited(
                    list(data.get("reserved_zones") or []) + plan["reserved_zones"]
                )
                for c in project["views"][0]["components"]:
                    p = draft["state"][c["id"]]
                    if (
                        (p["locked"] or c["ref"] in plan["poses"])
                        and c["ref"] in data.get("poses", {})
                        and data["poses"][c["ref"]] != plan["poses"].get(c["ref"])
                    ):
                        raise ValueError(f"{c['ref']} 位置与固定项或最新手调冲突")
            elif action == "schematic" and data.get("from_draft"):
                page = next((v for v in project["views"][1:] if v["id"] == data.get("view")), None)
                if not page:
                    raise ValueError("请选择目标图页")
                data.update(
                    page_uuid=page["id"][4:], page_name=page["name"], mode="rewire", placements={}
                )
                for c in page["components"]:
                    p = draft["state"][c["id"]]
                    if any(p[k] != v for k, v in c["base"].items()):
                        data["placements"][c["ref"]] = dict(x=p["x"], y=p["y"], rotation=p["angle"])
                if not data["placements"]:
                    raise ValueError("目标图页尚无手调位姿")
            elif action == "schematic" and any(
                draft["state"][c["id"]]["locked"]
                or any(draft["state"][c["id"]][k] != v for k, v in c["base"].items())
                for page in project["views"][1:]
                for c in page["components"]
            ):
                raise ValueError("请使用 from_draft 保留图纸锁定和手调")
            elif action == "eco":
                protected = {
                    c["ref"]
                    for c in components(project).values()
                    if draft["state"][c["id"]]["locked"]
                    or any(draft["state"][c["id"]][k] != v for k, v in c["base"].items())
                }
                data["protected_components"] = sorted(
                    protected | set(data.get("protected_components", []))
                )
                data["inherited_reserved_zones"] = inherited(
                    list(data.get("inherited_reserved_zones") or [])
                    + draft_place(project, draft)["reserved_zones"]
                )
            if writing:
                stage = "保存重开"
                if project.get("busy"):
                    raise ValueError("该草稿有写入结果待核")
                project.update(busy=True, stages=[*STAGES, stage])
                con.execute("UPDATE projects SET data=? WHERE scope=?", (dump(project), scope))
        actor = str(data.get("actor") or "Skill")
        ids = draft["selection"]["ids"]
        label = {
            "inspect": "实读图板",
            "review": "核对工程",
            "manual": "查阅手册",
            "place": "PCB 布局" if writing else "PCB 布局预检",
            "eco": "工程改版",
            "schematic": "原理图整理",
            "synthesize": "电路设计",
            "explore": "试排与出线检查",
            "reuse": "派生历史模块",
        }.get(action, action)
        event(con, scope, rev, actor, label, ids, stage, "进行中")
        return dict(
            ok=True,
            scope=scope,
            rev=rev,
            actor=actor,
            label=label,
            ids=ids,
            stage=stage,
            writing=writing,
        )


def finish(home: Path, ctx: Row, result: Row) -> None:
    with transaction(home) as con:
        scope = ctx["scope"]
        project = resolve(con, dict(scope=scope))
        ok = result.get("ok") is not False
        status = "完成" if ok else "失败"
        message = ctx["label"]
        if ctx["writing"]:
            written = bool(
                result.get("live_execution")
                or result.get("reopened_verification")
                or result.get("verification", {}).get("passed")
            )
            project["busy"] = bool(result.get("reconcile")) or bool(result.get("live_execution"))
            if result.get("reconcile"):
                project["write_status"] = "结果待核"
                status = "待核"
            elif written:
                project["write_status"] = "实读已核对" if ok else "已写入待核"
            con.execute("UPDATE projects SET data=? WHERE scope=?", (dump(project), scope))
        if not ctx["writing"] and ok:
            cautions = []
            if result.get("planned_zones") and not result["planned_zones"]["passed"]:
                cautions.append("预留区被占用")
            if result.get("planned_audit", {}).get("hard_passed") is False:
                cautions.append("几何或装配检查未通过")
            if result.get("planned_electrical_audit", {}).get("electrical_passed") is False:
                cautions.append("电气距离待核")
            if cautions:
                status = "待核"
                message += " · " + "，".join(cautions)
        if not ok:
            message += " · " + str(result.get("error") or "复核未通过")[:250]
        event(
            con,
            scope,
            ctx["rev"],
            ctx["actor"],
            message,
            ctx["ids"],
            ctx["stage"],
            status,
            run=result.get("run"),
        )
    if ctx["writing"] and result.get("live_execution") and result.get("run"):
        try:
            result["workbench"] = attach_readback(home, scope, result["run"])
        except (ValueError, OSError, KeyError) as exc:
            result.update(ok=False, workbench_error=str(exc))
