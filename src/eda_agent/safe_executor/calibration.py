"""校准板独立初始化与证据核验，不授予任何已有工程写权限。"""

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from secrets import token_hex
from typing import Any

import contracts as c
from eda_agent.eda_adapter.calibration import _initialize, catalog
from eda_agent.eda_adapter.client import detect
from eda_agent.eda_adapter.offline import _unique
from eda_agent.eda_adapter.schematic import inspect_export

from .diagnostics import _ROOT
from .inspection import Inspection, read_project, save_inspection
from .pcb_evidence import pcb_evidence, physical_geometry, project_shape


def inspect_catalog() -> dict[str, object]:
    return catalog(detect(), _ROOT)


def digest(value: object) -> str:
    return sha256(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def recipe(catalogue: dict[str, Any], token: str, expires: str) -> dict[str, Any]:
    """只允许个人空间、系统库指定料号、固定板框和两个指定初始位置。"""
    if (
        catalogue.get("version") != "4.1.128"
        or not catalogue.get("user")
        or not any(t["same"] and t["id"] == catalogue["user"] for t in catalogue["teams"])
        or not catalogue["projects"]
        or catalogue["uuid"] != "a6891bcc3aea4fbaa00989f6aebb15ca"
        or catalogue["shape"]["uuid"] != "14a08379d3874582bdd84020bde81eba"
        or len(token) != 12
        or any(c not in "0123456789abcdef" for c in token)
    ):
        raise ValueError("个人空间、系统库或初始化标识未核实")
    positions = [[400, 500], [1200, 500]]
    return dict(
        purpose="CALIBRATION_INIT_ONLY",
        version="4.1.128.eafc08c8",
        mode="ONLINE",
        token=token,
        expires=expires,
        baseline=digest(catalogue),
        source="首移校准源板-" + token,
        copy="首移校准副本-" + token,
        account=catalogue["user"],
        library=catalogue["lib"],
        device=catalogue["uuid"],
        part="C1523",
        top=1,
        angle=0,
        positions=positions,
        designators=[f"C{idx}" for idx in range(1, len(positions) + 1)],
        schematic=[[200, 200], [400, 200]],
        outline=["R", 0, 1000, 1600, 1000, 0, 0],
        width=10,
        actions=[
            "个人根目录新建空工程",
            "创建一对原理图和主板及一个图页",
            "放置两颗同料号原理图器件并配对位号和唯一标识",
            "保存原理图",
            "创建板框和两个初始顶层封装并同步身份",
            "保存主板",
            "重开只读核对与原生零错误检查",
            "仅复制一次本次新建且通过验收的源板",
            "重开只读核验双方",
        ],
    )


def _folder(token: str) -> Path:
    if not re.fullmatch("[0-9a-f]{12}", token):
        raise ValueError("初始化标识无效")
    folder = _ROOT / ".work" / "evidence" / token
    if folder.resolve() != folder:
        raise ValueError("初始化目录越界")
    return folder


def prepare() -> str:
    catalogue = inspect_catalog()
    plan = recipe(catalogue, token_hex(6), (datetime.now(UTC) + timedelta(minutes=30)).isoformat())
    target = _folder(plan["token"])
    target.mkdir()
    for name, value in (("baseline", catalogue), ("plan", plan)):
        (target / (name + ".json")).write_text(
            json.dumps(value, ensure_ascii=False, indent=2), encoding="utf8"
        )
    return digest(plan)


def _load(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_bytes(), object_pairs_hook=_unique)
    if not isinstance(value, dict):
        raise ValueError("证据格式错误")
    return value


def _append(path: Path, event: str, data: dict[str, Any]) -> None:
    with path.open("a", encoding="utf8") as stream:
        stream.write(
            json.dumps(
                dict(at=datetime.now(UTC).isoformat(), event=event, data=data), ensure_ascii=False
            )
            + "\n"
        )
        stream.flush()
        os.fsync(stream.fileno())


def _check_recipe(plan: dict[str, Any], base: dict[str, Any], approval: dict[str, Any]) -> None:
    token = plan["token"]
    if (
        digest(recipe(base, token, plan["expires"])) != digest(plan)
        or approval.get("purpose") != "CALIBRATION_INIT_ONLY"
        or not approval.get("approver")
        or not approval.get("approval_id")
        or approval.get("digest") != digest(plan)
        or approval.get("response")
        != f"本人批准本次初始化 {token}，限上述计划和个人空间，不批准移动"
    ):
        raise ValueError("初始化审批或计划不匹配")
    start = datetime.fromisoformat(approval["recorded_at"])
    end = datetime.fromisoformat(plan["expires"])
    if not start <= datetime.now(UTC) < end or end - start > timedelta(minutes=30):
        raise ValueError("初始化审批过期")
    if (
        len(set(base["projects"])) != len(base["projects"])
        or base["footprint"]["uuid"] != base["shape"]["uuid"]
        or base["symbol"]["uuid"] != base["sch"]["uuid"]
        or len(base["sch"]["pins"]) != 2
    ):
        raise ValueError("初始化库引用缺证")
    for i, (x, y) in enumerate(plan["positions"]):
        shape = project_shape(
            base["shape"],
            c.PcbPlacement(
                component_unique_id=str(i),
                doc_uuid="预检",
                primitive_id=str(i),
                x_mil=x,
                y_mil=y,
                angle_deg=0,
                side=c.BoardSide.TOP,
            ),
        )
        box = shape.full
        if (
            shape.through_hole
            or len(shape.pads) != 2
            or not (
                x - 100 < box.min_x_mil < box.max_x_mil < x + 100
                and y - 100 < box.min_y_mil < box.max_y_mil < y + 100
            )
        ):
            raise ValueError("校准器件非小型双焊盘贴片")


@dataclass(frozen=True)
class Initialization:
    """审批只由受信宿主读取。无命令行批准入口，业务计划无法进入本通道。"""

    trusted_lookup: Callable[[str], dict[str, Any] | None]

    def create(self, token: str) -> dict[str, Any]:
        folder = _folder(token)
        plan = _load(folder / "plan.json")
        base = _load(folder / "baseline.json")
        approval = self.trusted_lookup(digest(plan))
        if not approval or plan["token"] != token:
            raise ValueError("无本人审批")
        _check_recipe(plan, base, approval)
        path = folder / "init.jsonl"
        path.touch(exist_ok=False)

        def log(event: str, data: dict[str, Any]) -> None:
            _append(path, event, data)

        log("初始化审批已占用", approval)
        try:
            result = _initialize(detect(), _ROOT, plan, base, log)
            log("已关闭新建会话待只读复核", result)
            return result
        except BaseException:
            log("TIMEOUT_UNKNOWN", {"冻结": True, "要求": "只读对账，禁止重放"})
            raise


def reconcile_new(token: str) -> dict[str, Any]:
    from eda_agent.eda_adapter.calibration import _inspect_new

    folder = _folder(token)
    plan = _load(folder / "plan.json")
    base = _load(folder / "baseline.json")
    events = [
        json.loads(s) for s in (folder / "init.jsonl").read_text(encoding="utf8").splitlines()
    ]
    (new,) = [
        e["data"]["uuid"] for e in events if e["event"] == "新建回执" and e["data"]["ok"] is True
    ]
    if new in base["projects"] or plan != recipe(base, token, plan["expires"]):
        raise ValueError("非本次新建")
    result = _inspect_new(detect(), _ROOT, new, plan["source"])
    if "archive" in result:
        from collections import Counter

        raw = result.pop("archive")
        (folder / ("reconcile-" + result["session"] + ".epro2")).write_bytes(raw)
        snapshot = inspect_export(raw, max_bytes=64 << 20)
        result.update(
            design=snapshot.design_digest,
            versions={d.uuid: d.version for d in snapshot.documents},
            records={d.uuid: dict(Counter(r.kind for r in d.records)) for d in snapshot.documents},
        )
    _append(folder / "reconcile.jsonl", "独立会话只读对账", result)
    return result


def _continuation(
    folder: Path, gate: Initialization
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    plan = _load(folder / "plan.json")
    finish = _load(folder / "finish.json")
    base = _load(folder / "baseline.json")
    first = gate.trusted_lookup(digest(plan))
    second = gate.trusted_lookup(digest(finish))
    if first is None or second is None:
        raise ValueError("缺少初始化或续办授权")
    _check_recipe(plan, base, first)
    events = [
        json.loads(line) for line in (folder / "init.jsonl").read_text(encoding="utf8").splitlines()
    ]
    (new,) = [
        e["data"]["uuid"] for e in events if e["event"] == "新建回执" and e["data"]["ok"] is True
    ]
    if (
        finish["parent"] != digest(plan)
        or finish["project"] != new
        or new in base["projects"]
        or finish["purpose"] != "CALIBRATION_FINISH_NEW_ONLY"
        or finish["expires"] != plan["expires"]
        or second["digest"] != digest(finish)
        or second["approver"] != first["approver"]
        or second["purpose"] != finish["purpose"]
        or second["approval_id"] == first["approval_id"]
        or second["response"]
        != f"本人批准 {digest(finish)[:8]} 仅续办本次新板初始化及条件复制，禁止移动"
        or not datetime.fromisoformat(first["recorded_at"])
        <= datetime.fromisoformat(second["recorded_at"])
        <= datetime.now(UTC)
        or finish["actions"] != plan["actions"][2:]
        or folder.name != plan["token"]
    ):
        raise ValueError("续办范围或审批不符")
    base["projects"] = sorted([*base["projects"], new])
    if digest(base) != finish["baseline"]:
        raise ValueError("工程清单不符")
    return plan, finish, base, second


def finish_new(token: str, gate: Initialization) -> dict[str, Any]:
    """仅接续已独立对账的新空板，不借旧审批重试。"""
    folder = _folder(token)
    plan, finish, base, second = _continuation(folder, gate)
    entries = [
        json.loads(line)["data"]
        for line in (folder / "reconcile.jsonl").read_text(encoding="utf8").splitlines()
    ]
    last = entries[-1]
    board = last["boards"][0]
    if (
        last["info"]["uuid"] != finish["project"]
        or len(last["boards"]) != 1
        or board["uuid"] != finish["board"]
        or board["pcb"]["uuid"] != finish["pcb"]
        or board["schematic"]["page"][0]["uuid"] != finish["page"]
        or last["design"] != finish["design"]
        or last["versions"] != finish["versions"]
        or last["baseline"] != base
        or set(last["records"][finish["page"]]) != {"META"}
        or not set(last["records"][finish["pcb"]])
        <= {
            "META",
            "PRIMITIVE",
            "CANVAS",
            "LAYER",
            "LAYER_PHYS",
            "ACTIVE_LAYER",
            "RULE_TEMPLATE",
            "RULE",
            "SILK_OPTS",
            "D3_ATTRIBUTE",
            "PREFERENCE",
            "PANELIZE",
        }
    ):
        raise ValueError("只读对账未证实本次新建空板")
    path = folder / "finish.jsonl"
    path.touch(exist_ok=False)

    def log(event: str, data: dict[str, Any]) -> None:
        _append(path, event, data)

    log("续办审批已占用", second)
    try:
        result = _initialize(detect(), _ROOT, plan, base, log, finish=finish)
        log("已关闭初始化会话待只读复核", result)
        return result
    except BaseException:
        log("TIMEOUT_UNKNOWN", {"冻结": True, "要求": "只读对账，禁止重放"})
        raise


def verify_fixture(
    data: Inspection, plan: dict[str, Any], base: dict[str, Any], *, before_sync: bool = False
) -> None:
    """校准板专用准入。空网逐端核实，拒绝缺失字段和多余图元。"""
    graph = data.graph
    expected = {f"cal{plan['token']}{i}" for i in range(2)}
    routing = graph.pcb_routing_summary
    if (
        graph.graph_digest != c.canonical_digest(graph)
        or set(graph.components) != expected
        or set(graph.pcb_placements) != expected
        or len(graph.pins) != 4
        or len(graph.pads) != 4
        or any(
            not part.library_verified or part.attributes.get("Supplier Part") != "C1523"
            for part in graph.components.values()
        )
        or any(
            p.pcb_net != ""
            or p.match_state != c.EndpointMatchState.BOTH_EMPTY
            or len(p.matched_pin_keys) != 1
            for p in graph.pads.values()
        )
        or any(p.resolved_net != "" or p.geometry_conflict for p in graph.pins.values())
        or graph.coverage.missing_items
        or graph.coverage.preexisting_issues
        or graph.pcb_routing_primitives != []
        or not routing.outline_verified
        or routing.track_count
        or routing.via_count
        or [(xy.x_mil, xy.y_mil) for xy in routing.board_outline_mil]
        != [(0, 1000), (1600, 1000), (1600, 0), (0, 0)]
    ):
        raise ValueError("校准板器件、布线、板框、身份或空网不符")
    raw = data.evidence.supplement["pcb_check"]
    facts = pcb_evidence(graph, raw)
    if facts.violations != ({"Netlist Error": 1} if before_sync else {}):
        raise ValueError("原生检查与预期不符", facts.violations)
    shapes = physical_geometry(graph, raw)
    for i, (x, y) in enumerate(plan["positions"]):
        uid = f"cal{plan['token']}{i}"
        place = graph.pcb_placements[uid]
        if (
            graph.components[uid].designator != plan["designators"][i]
            or (place.x_mil, place.y_mil, place.angle_deg, place.side) != (x, y, 0, c.BoardSide.TOP)
            or place.locked is not False
            or place.routed is not False
            or uid not in shapes
            or shapes[uid] != project_shape(base["shape"], place)
            or shapes[uid].through_hole
            or not place.bbox_mil
            or not place.bbox_mil.verified
        ):
            raise ValueError("校准器件位姿或系统库几何不符")
    snap = inspect_export(data.evidence.archive, max_bytes=64 << 20)
    (host,) = [d for d in snap.documents if d.uuid == graph.project.primary_pcb_doc_uuid]
    (outline,) = [r for r in host.records if r.kind == "POLY"]
    if (
        snap.design_digest != data.design_digest
        or outline.data.get("width") != plan["width"]
        or outline.data.get("path") != plan["outline"]
        or any(r.kind == "NET" and json.loads(r.local_id) != ["NET", ""] for r in host.records)
        or any(
            r.kind
            in {
                "REGION",
                "PROHIBIT",
                "POUR",
                "POURED",
                "LAYER_FILL",
                "FILL",
                "VIA",
                "TEARDROP",
                "LINE",
                "ARC",
            }
            for r in host.records
        )
    ):
        raise ValueError("校准板归档包含非预期内容")


def _sync_scope(
    token: str, gate: Initialization
) -> tuple[Path, dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    folder = _folder(token)
    plan, finish, base, previous = _continuation(folder, gate)
    sync = _load(folder / "sync.json")
    approval = gate.trusted_lookup(digest(sync))
    if (
        not approval
        or approval["purpose"] != "SYNC_NEW_CALIBRATION_ONLY"
        or approval["digest"] != digest(sync)
        or sync["parent"] != digest(finish)
        or approval["approver"] != previous["approver"]
        or approval["approval_id"] == previous["approval_id"]
        or approval["response"]
        != f"本人批准 {digest(sync)[:8]} 仅一次新板原生同步及条件复制，禁止移动"
        or approval["purpose"] != sync["purpose"]
        or not datetime.fromisoformat(previous["recorded_at"])
        <= datetime.fromisoformat(approval["recorded_at"])
        <= datetime.now(UTC)
        or any(
            sync[k] != finish[k] for k in ("project", "board", "pcb", "page", "expires", "baseline")
        )
    ):
        raise ValueError("同步审批缺失或范围变化")
    return folder, plan, sync, base, approval


def _read_fixture(scope: dict[str, Any]) -> Inspection:
    return read_project(
        scope["project"],
        c.GraphLoadOptions(
            expected_board_uuid=scope["board"],
            expected_primary_pcb_doc_uuid=scope["pcb"],
            include_routing_primitives=True,
        ),
        check_pcb=True,
    )


def sync_new(token: str, gate: Initialization) -> dict[str, Any]:
    folder, plan, sync, base, approval = _sync_scope(token, gate)
    _confirmed(folder / "finish.jsonl", "已关闭初始化会话待只读复核")
    path = folder / "sync.jsonl"
    if path.exists():
        raise ValueError("同步已占用，禁止重放")
    before = _read_fixture(sync)
    verify_fixture(before, plan, base, before_sync=True)
    if (
        before.design_digest != sync["design"]
        or before.versions != sync["versions"]
        or before.graph.project.project_name != plan["source"]
    ):
        raise ValueError("同步前基线变化")
    saved = save_inspection(before)
    path.touch(exist_ok=False)

    def log(event: str, data: dict[str, Any]) -> None:
        _append(path, event, data)

    log("同步审批已占用", dict(approval=approval, before=saved.name))
    try:
        result = _initialize(detect(), _ROOT, plan, base, log, finish=sync)
        log("已关闭同步会话待只读复核", result)
        return result
    except BaseException:
        log("TIMEOUT_UNKNOWN", {"冻结": True, "要求": "只读对账，禁止重放"})
        raise


def _confirmed(path: Path, last: str) -> list[dict[str, Any]]:
    rows = [
        json.loads(line, object_pairs_hook=_unique)
        for line in path.read_text(encoding="utf8").splitlines()
    ]
    if not rows or rows[-1]["event"] != last or any(r["event"] == "TIMEOUT_UNKNOWN" for r in rows):
        raise ValueError("前序结果未确认，须先只读对账")
    return rows


def verify_sync(before: Inspection, after: Inspection) -> None:
    """仅接受实测的两个 Channel ID 从空值同步成对应原理图通道。"""
    left, right = before.graph, after.graph
    if (
        left.project != right.project
        or before.evidence.session == after.evidence.session
        or left.pcb_placements != right.pcb_placements
        or left.pads != right.pads
        or left.components != right.components
        or left.pins != right.pins
    ):
        raise ValueError("原生同步发生计划外漂移")
    host = left.project.primary_pcb_doc_uuid

    def records(item: Inspection) -> dict[tuple[str, str, str], dict[str, Any]]:
        snapshot = inspect_export(item.evidence.archive, max_bytes=64 << 20)
        return {
            (d.uuid, r.kind, r.local_id): dict(r.data)
            for d in snapshot.documents
            for r in d.records
        }

    original = records(before)
    current = records(after)
    channels = (
        json.loads(after.evidence.supplement["sch"])["components"]
        if isinstance(after.evidence.supplement["sch"], str)
        else {}
    )
    for uid, place in right.pcb_placements.items():
        attrs = original[place.doc_uuid, "COMPONENT", place.primitive_id]["attrs"]
        channel = channels[uid]["props"]["Channel ID"]
        if not channel or attrs.get("Channel ID") != "":
            raise ValueError("通道标识缺证")
        attrs["Channel ID"] = channel
    if original != current or {k: v for k, v in before.versions.items() if k != host} != {
        k: v for k, v in after.versions.items() if k != host
    }:
        raise ValueError("存在通道标识之外的差异")


def reconcile_copy(token: str) -> dict[str, Any]:
    from eda_agent.eda_adapter.calibration import _discover_copies

    folder = _folder(token)
    base = _load(folder / "baseline.json")
    source = _load(folder / "finish.json")["project"]
    result = _discover_copies(detect(), _ROOT, [*base["projects"], source])
    _append(folder / "copy-reconcile.jsonl", "副本只读对账", result)
    return result


def import_clean(token: str, gate: Initialization) -> dict[str, Any]:
    """仅执行另行批准的归档导入。原复制请求的冻结状态不变。"""
    from eda_agent.eda_adapter.calibration import _import_snapshot

    from .copy_audit import reread

    folder, plan, sync, base, previous = _sync_scope(token, gate)
    job = _load(folder / "import.json")
    approval = gate.trusted_lookup(digest(job))
    path = folder / "import.jsonl"
    if (
        not approval
        or path.exists()
        or not approval["approval_id"]
        or approval["approval_id"] == previous["approval_id"]
        or approval["approver"] != previous["approver"]
        or approval["digest"] != digest(job)
        or approval["purpose"] != "NEW_PROJECT_FROM_VERIFIED_ARCHIVE"
        or job["purpose"] != approval["purpose"]
        or approval["response"]
        != f"本人批准 {digest(job)[:8]} 仅一次独立归档导入并只读核验，禁止移动"
        or not datetime.fromisoformat(previous["recorded_at"])
        <= datetime.fromisoformat(approval["recorded_at"])
        <= datetime.now(UTC)
        or job["parent"] != digest(sync)
        or job["target"] != "首移校准归档副本-" + token
        or any(job[k] != sync[k] for k in ("project", "expires", "baseline"))
        or job["operation"] != "New Project"
        or job["importOption"] != "ImportDocument"
    ):
        raise ValueError("归档导入审批无效或已占用")
    checked = _confirmed(folder / "sync.jsonl", "已关闭同步会话待只读复核")
    if checked[0]["data"]["approval"] != previous:
        raise ValueError("同步回执与审批不符")
    if (folder / "copy.jsonl").exists():
        checks = [
            json.loads(line)
            for line in (folder / "copy-reconcile.jsonl").read_text(encoding="utf8").splitlines()
        ]
        old = [
            json.loads(line)
            for line in (folder / "copy.jsonl").read_text(encoding="utf8").splitlines()
        ]
        if (
            old[-1]["event"] != "TIMEOUT_UNKNOWN"
            or job["evidence"] != old[0]["data"]["source"]
            or len({r["data"]["session"] for r in checks}) < 2
            or any(
                r["data"]["baseline"] != base
                or r["data"]["items"] != []
                or r["at"] <= old[-1]["at"]
                for r in checks
            )
        ):
            raise ValueError("原复制未知且缺少独立对账")
    source = reread(folder.parent / job["evidence"])
    before = reread(folder.parent / checked[0]["data"]["before"])
    if before.design_digest != sync["design"] or before.versions != sync["versions"]:
        raise ValueError("同步基线不符")
    verify_sync(before, source)
    clean = _read_fixture(sync)
    for item in (source, clean):
        verify_fixture(item, plan, base)
        if (
            item.design_digest != job["design"]
            or item.versions != job["versions"]
            or item.graph.project.project_uuid != job["project"]
        ):
            raise ValueError("源板基线变化")
    data = source.evidence.archive
    if sha256(data).hexdigest() != job["archive"]:
        raise ValueError("归档摘要不符")
    path.touch(exist_ok=False)

    def log(event: str, details: dict[str, Any]) -> None:
        _append(path, event, details)

    log("独立导入审批已占用", dict(approval=approval, archive=job["archive"]))
    try:
        result = _import_snapshot(detect(), _ROOT, plan, base, job["target"], data, log)
        log("已关闭归档导入会话待只读复核", result)
        return result
    except BaseException:
        log("TIMEOUT_UNKNOWN", {"冻结": True, "要求": "只读对账，禁止重放"})
        raise


def inspect_import(token: str) -> dict[str, Any]:
    """导入后从独立会话发现实际板卡与主板，绝不沿用源板文档 ID 作为目标。"""
    from eda_agent.eda_adapter.calibration import _inspect_new

    folder = _folder(token)
    job = _load(folder / "import.json")
    receipt = _confirmed(folder / "import.jsonl", "已关闭归档导入会话待只读复核")[-1]["data"]
    base = _load(folder / "baseline.json")
    new = receipt["uuid"]
    if new in [*base["projects"], job["project"]] or receipt["friendlyName"] != job["target"]:
        raise ValueError("副本身份不符")
    observed = _inspect_new(detect(), _ROOT, new, job["target"])
    base["projects"] = sorted([*base["projects"], job["project"], new])
    if (
        observed["baseline"] != base
        or len(observed["boards"]) != 1
        or observed["info"]["teamUuid"] != base["user"]
    ):
        raise ValueError("副本清单、账号或板卡不唯一")
    raw = observed.pop("archive")
    (folder / ("copy-" + observed["session"] + ".epro2")).write_bytes(raw)
    _append(folder / "import-read.jsonl", "导入后独立会话复查", observed)
    board = observed["boards"][0]
    return dict(project=new, board=board["uuid"], pcb=board["pcb"]["uuid"])


def prepare_stage(token: str, stage: str) -> str:
    """从实读生成下阶段不可覆盖的审批对象。准备不占用审批，不执行写入。"""
    folder = _folder(token)
    plan = _load(folder / "plan.json")
    base = _load(folder / "baseline.json")
    if plan != recipe(base, token, plan["expires"]):
        raise ValueError("初始计划变化")
    job: dict[str, Any]
    if stage == "finish":
        result = reconcile_new(token)
        (board,) = result["boards"]
        (page,) = board["schematic"]["page"]
        job = dict(
            parent=digest(plan),
            purpose="CALIBRATION_FINISH_NEW_ONLY",
            project=result["info"]["uuid"],
            board=board["uuid"],
            pcb=board["pcb"]["uuid"],
            page=page["uuid"],
            baseline=digest(result["baseline"]),
            design=result["design"],
            versions=result["versions"],
            expires=plan["expires"],
            actions=plan["actions"][2:],
        )
    elif stage == "sync":
        done = _confirmed(folder / "finish.jsonl", "已关闭初始化会话待只读复核")
        finish = _load(folder / "finish.json")
        observed = _read_fixture(finish)
        verify_fixture(observed, plan, base, before_sync=True)
        save_inspection(observed)
        sch = observed.evidence.board["schematic"]
        if not isinstance(sch, dict) or done[-1]["data"]["project"] != finish["project"]:
            raise ValueError("无法核对原理图")
        job = dict(
            parent=digest(finish),
            purpose="SYNC_NEW_CALIBRATION_ONLY",
            project=finish["project"],
            board=finish["board"],
            pcb=finish["pcb"],
            page=finish["page"],
            schematic=sch["uuid"],
            baseline=finish["baseline"],
            design=observed.design_digest,
            versions=observed.versions,
            expires=finish["expires"],
            actions=[
                "仅对新板执行一次关联原理图原生网表同步",
                "保存后重开核对身份、相同位姿、空网和全部原生检查",
                "仅零错误且全部符合时复制一次",
                "只读复核两侧",
            ],
        )
    elif stage == "import":
        from .copy_audit import reread

        sync = _load(folder / "sync.json")
        rows = _confirmed(folder / "sync.jsonl", "已关闭同步会话待只读复核")
        before = reread(folder.parent / rows[0]["data"]["before"])
        clean = _read_fixture(sync)
        verify_fixture(clean, plan, base)
        verify_sync(before, clean)
        saved = save_inspection(clean)
        job = dict(
            purpose="NEW_PROJECT_FROM_VERIFIED_ARCHIVE",
            parent=digest(sync),
            project=sync["project"],
            design=clean.design_digest,
            archive=clean.graph.provenance.archive_sha256,
            versions=clean.versions,
            baseline=sync["baseline"],
            target="首移校准归档副本-" + token,
            expires=sync["expires"],
            operation="New Project",
            importOption="ImportDocument",
            evidence=saved.name,
        )
    else:
        raise ValueError("未知初始化阶段")
    with (folder / (stage + ".json")).open("x", encoding="utf8") as stream:
        json.dump(job, stream, ensure_ascii=False, indent=2)
    return digest(job)
