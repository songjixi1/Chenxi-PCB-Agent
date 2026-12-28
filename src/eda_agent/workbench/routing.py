"""工作台的离线布线任务。只接收本机登记名和试验预算，按草稿版本留存结果。"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import threading
from pathlib import Path
from time import time
from typing import Any

from eda_agent.pcb_organizer.router_profiles import list_routers, resolve_router
from eda_agent.pcb_organizer.trial_engine import GRID_NAME
from eda_agent.pcb_organizer.trial_pour import reference_segments
from eda_agent.pcb_organizer.trial_run import run_trials

from .review import route_snapshot
from .route_context import territory
from .route_diagnosis import diagnose
from .route_handoff import handoff
from .route_rules import plan_rules
from .store import event, latest, pending, resolve, transaction

Row = dict[str, Any]
_LABELS = {"running": "进行中", "failed": "失败", "done": "完成", "warning": "待核"}


def _last(con: sqlite3.Connection, scope: str) -> Row | None:
    row = con.execute(
        "SELECT event FROM events WHERE scope=? AND json_extract(event,'$.route.id') IS NOT NULL "
        "ORDER BY id DESC LIMIT 1",
        (scope,),
    ).fetchone()
    if not row:
        return None
    info: Row = json.loads(row[0])["route"]
    return info


def _record(con: sqlite3.Connection, scope: str, route: Row) -> None:
    info: Row = {}
    if route["status"] == "running":
        info.update(done=route["steps"], total=3)
        if batch := route.get("batch"):
            info.update(done=batch["completed"], total=batch["total"])
    elif route.get("total"):
        info.update(done=route["connected"], total=route["total"])
    text = f"{route['engine']} · {route['stage']} · {route['detail']}"
    event(
        con,
        scope,
        route["revision"],
        "本机试布",
        text,
        [],
        "布线",
        _LABELS[route["status"]],
        route=route,
        action=route["stage"],
        **info,
    )


def _request(project: Row, draft: Row, budget: Row) -> Row:
    if project.get("busy") or project.get("write_status") in {
        "已写入待核",
        "结果待核",
        "写入状态待核",
        "已写入待复核",
    }:
        raise ValueError("工程正忙或写入结果待核，请核对后再试布")
    if any(
        zone.get("view", "pcb") == "pcb"
        for zone in [
            *draft.get("zones", []),
            *project.get("verified_zones", []),
            *project.get("constraints", []),
        ]
    ):
        raise ValueError("当前试布尚未建模 PCB 预留区，不能忽略这些约束")
    pcb = next(v for v in project["views"] if v["id"] == "pcb")
    poses = {}
    for part in pcb["components"]:
        pos = draft["state"][part["id"]]
        if pos["side"] != part["base"]["side"]:
            raise ValueError(f"{part['ref']} 已换面，当前试布不支持换面草稿")
        if any(pos[k] != part["base"][k] for k in ("x", "y", "angle")):
            if part["fixed"]:
                raise ValueError("存在固定器件位姿变化，请先复核")
            poses[part["ref"]] = [pos["x"], pos["y"], pos["angle"]]
    return dict(
        archive=project["source"],
        budget=budget,
        protect_smd=True,
        cases=[dict(name="当前草稿", poses=poses)],
    )


class Routing:
    def __init__(self, home: Path, scope: str) -> None:
        self.home, self.scope = home, scope

    def _file(self, job: str) -> Path:
        if not re.fullmatch("[0-9a-f]{24}", job):
            raise ValueError("试布记录无效")
        return self.home / "routing" / (job + ".json")

    def read(self, *, paths: bool = False) -> Row:
        with transaction(self.home) as con:
            rev, _ = latest(con, self.scope)
            info = _last(con, self.scope)
            if info:
                info = route_snapshot(info, rev)
            project = resolve(con, dict(scope=self.scope))
        if not paths:
            plan = plan_rules(project["views"][0], project.get("power", {}), {})
            return dict(
                ok=True,
                routers=list_routers(self.home),
                route=info,
                widths=plan["widths"],
                bridge_legs=plan["bridge_legs"],
                kelvin_pairs=plan["kelvin_pairs"],
                bridge_warnings=plan["bridge_warnings"],
                blocked_pour_nets=plan["blocked_pour_nets"],
                stackup=project.get("stackup", {}),
            )
        if not info or info["stale"] or info["status"] not in {"done", "warning"}:
            raise ValueError("当前版本还没有可预览的试布结果")
        document = (
            self._file(info["id"]).with_suffix(".trial")
            / str(info.get("case_index", 0))
            / "result.json"
        )
        if info.get("corners") is not None:
            document = document.with_name("preview.json")
        data = json.loads(document.read_text("utf-8"))
        # 仅输出已经独立核验过的走线和过孔，不暴露程序参数、文件路径或外部日志。
        if data["id"] != info["input_id"]:
            raise ValueError("试布结果与任务不匹配")
        result = {k: data["paths"][k] for k in ("tracks", "vias")}
        if info.get("pour"):
            result["fills"] = json.loads(document.with_name("fills.json").read_text("utf-8"))
            result["gaps"] = reference_segments(result, info["pour"])
        return dict(ok=True, route=info, paths=result)

    def comparison(self, query: dict[str, list[str]]) -> bytes:
        with transaction(self.home) as con:
            rev, _ = latest(con, self.scope)
            item = _last(con, self.scope) or {}
            feedback = item.get("feedback", {})
            job = feedback.get("job")
            if (
                not job
                or not feedback.get("comparisons")
                or feedback.get("running")
                or item.get("revision") != rev
                or query != {"route": [item["id"]], "job": [job]}
            ):
                raise ValueError("该对照图与当前草稿或试布任务不符，请刷新")
            document = self._file(job).with_suffix(".trial") / "view.html"
            return document.read_bytes()

    def feedback(self, data: Row) -> Row:
        if not isinstance(data, dict) or set(data) != {"base_revision", "route_id"}:
            raise ValueError("优化请求只接受当前草稿和试布编号")
        from .route_feedback import request_feedback

        return request_feedback(self, data)

    def start(self, data: Row) -> Row:
        if not isinstance(data, dict) or set(data) - {
            "ground_plane",
            "settings",
            "territory",
            "via_mil",
        } != {
            "router",
            "base_revision",
            "seconds",
            "grid_mil",
        }:
            raise ValueError("仅可指定已登记的布线器、当前草稿版本、时间和网格")
        if type(data.get("ground_plane", True)) is not bool or not isinstance(
            data.get("settings", {}), dict
        ):
            raise ValueError("请核对 GND 试铺选项及功能线宽参数")
        for field, limit in (("seconds", 120), ("grid_mil", 20)):
            if type(data[field]) is not int or not 1 <= data[field] <= limit:
                raise ValueError(f"{field} 必须是 1 到 {limit} 的整数")
        key = data["router"]
        via = data.get("via_mil", "24/12")
        if not isinstance(via, str) or via not in {"24/12", "20/10", "18/8"}:
            raise ValueError("请核对试布过孔外径与钻径，单位 mil")
        diameter, drill = map(int, via.split("/"))
        if not isinstance(key, str) or not key or len(key) > 80:
            raise ValueError("请选择已登记的本机布线器")
        profile = resolve_router(self.home, key)
        name = {"grid": GRID_NAME, "trouting": "Trouting"}.get(profile["engine"]) or profile["name"]
        with transaction(self.home) as con:
            project = resolve(con, dict(scope=self.scope))
            rev, draft = latest(con, self.scope)
            if type(data["base_revision"]) is not int or data["base_revision"] != rev:
                raise ValueError("草稿已更新，请刷新后核对当前版本")
            old = _last(con, self.scope)
            if (
                old
                and old["revision"] == rev
                and route_snapshot(old, rev).get("feedback", {}).get("running")
            ):
                raise ValueError("已有布局复试正在进行")
            if (pending(con, self.scope) or {}).get("route_id"):
                raise ValueError("请先处理试布布局建议再进行新一轮试布")
            if old and old["status"] == "running":
                previous = route_snapshot(old, rev)
                if previous["status"] == "running":
                    raise ValueError("这个工程已有试布在进行，请等待结果")
                _record(con, self.scope, previous)
            budget = {k: data[k] for k in ("seconds", "grid_mil")}
            if profile["engine"] == "grid":
                budget.update(rounds=4, patience=3)
            req = _request(project, draft, budget)
            settings = data.get("settings", {})
            plan = plan_rules(project["views"][0], project.get("power", {}), settings)
            ground = data.get("ground_plane", True)
            if project.get("stackup", {}).get("count") == 4:
                if profile["engine"] != "grid" or not ground:
                    raise ValueError("四层试布需内置 Grid 和 L2 整面 GND")
                if not plan["power_nets"]:
                    raise ValueError("尚未确认 L3 直流电源网，请先在功能线宽中将对应网络指定为电源")
            req.update(
                ground_plane=ground,
                rules=dict(net_rules=plan["net_rules"], via_d_mil=diameter, via_drill_mil=drill),
                power_nets=plan["power_nets"],
                priority_groups=plan["priority_groups"],
                watch_nets=list(plan["net_rules"]),
            )
            route: Row = dict(
                id=secrets.token_hex(12),
                router=key,
                engine=name,
                status="running",
                stage="核对草稿",
                detail=f"v{rev} · 检查板框、焊盘及布线规则",
                revision=rev,
                steps=0,
                stale=False,
                **budget,
                settings=settings,
                via_mil=via,
                territory=territory(data.get("territory"), project.get("power", {})),
                sense_taps=plan["sense_taps"] if profile["engine"] == "grid" else {},
                bridge_legs=plan["bridge_legs"],
                kelvin_pairs=plan["kelvin_pairs"],
                bridge_warnings=plan["bridge_warnings"],
                blocked_pour_nets=plan["blocked_pour_nets"],
                ground_plane=ground,
                widths=plan["widths"],
                stackup=project.get("stackup", {}),
                deadline=time() + budget["seconds"] + 300,
            )
            _record(con, self.scope, route)
        worker = threading.Thread(
            target=self._run,
            args=(route.copy(), project, req, profile),
            daemon=True,
            name="trial-" + route["id"],
        )
        worker.start()
        return dict(ok=True, route=route)

    def _run(self, route: Row, project: Row, req: Row, profile: Row) -> None:
        def save() -> bool:
            with transaction(self.home) as con:
                current = _last(con, self.scope)
                if not current or current["id"] != route["id"] or time() >= current["deadline"]:
                    return False
                rev, _ = latest(con, self.scope)
                route["stale"] = rev != route["revision"]
                _record(con, self.scope, route)
                return True

        def stage(label: str) -> None:
            route.pop("batch", None)
            route.update(
                stage=label,
                steps=route["steps"] + 1,
                detail=f"{route['grid_mil']} mil 网格 · {route['seconds']} 秒预算 · 仅离线试布",
            )
            if not save():
                raise ValueError("任务已过期")

        file = self._file(route["id"])

        def batch(row: Row) -> None:
            names = "、".join(row["nets"][:6])
            route.update(
                stage=f"第 {row['attempt']} 轮 · 第 {row['batch']} 批",
                detail=f"已尝试 {names} · 等待独立核验",
                batch=row,
            )
            if not save():
                raise ValueError("试布任务已过期")

        try:
            run_trials(
                req,
                profile,
                file,
                on_stage=stage,
                on_batch=batch,
                sense_taps=route.get("sense_taps"),
                bridge_plan=route,
                expected_source=(project["baseline"], project["pcb_id"]),
            )
            case = json.loads(file.read_text("utf-8"))["cases"][0]
            route.update(summarize_case(file, 0, case, project, route["widths"]))
        except Exception as exc:
            route.pop("batch", None)
            route.update(status="failed", stage="试布失败", detail=str(exc)[:280] or "未获得结果")
        save()


def summarize_case(
    file: Path, index: int, case: Row, project: Row, widths: list[Row] | None = None
) -> Row:
    report = case["report"]
    path = file.with_suffix(".trial") / str(index) / "result.json"
    if "corners" in case:
        path = path.with_name("preview.json")
    paths = json.loads(path.read_text("utf-8"))["paths"]
    if case.get("pour", {}).get("reference_gaps"):
        paths["fills"] = json.loads(path.with_name("fills.json").read_text("utf-8"))
    opened, issues = report["unconnected"], report["violations"]
    warnings = []
    if case["timeout"] or case["stalled"]:
        warnings.append("超时" if case["timeout"] else "停滞")
    if case["layout"]["hard_failure_reasons"]:
        warnings.append("布局待核")
    if opened:
        warnings.append(f"未通 {len(opened)} 网")
    if issues:
        warnings.append(f"几何冲突 {issues} 处")
    if any(case.get("corners", {}).get(k) for k in ("remaining", "other")):
        warnings.append("走线角度待核")
    return dict(
        status="warning" if warnings else "done",
        steps=3,
        case_index=index,
        stage="试布待核" if warnings else "试布完成",
        detail="、".join(warnings) + (" · " if warnings else "") + "未写入原板",
        connected=report["connected_nets"],
        total=report["total_nets"],
        length_mm=report["length_mm"],
        vias=report["vias"],
        issues=issues,
        open=opened[:20],
        tracks=len(paths["tracks"]),
        corners=case.get("corners"),
        stitched=case.get("stitched", 0),
        input_id=case["input_id"],
        layout=case["layout"]["hard_failure_reasons"][:3],
        trial_notes=case.get("trial_notes", []),
        fixed_overhang=case.get("fixed_overhang", []),
        elapsed_s=case["elapsed_s"],
        version=case["engine"]["version"],
        feedback=diagnose(case, project["views"][0]),
        handoff=handoff(dict(case, widths=widths or []), project, paths),
        pour=case.get("pour"),
        sequence=case.get("sequence", []),
        timeout=case["timeout"],
    )
