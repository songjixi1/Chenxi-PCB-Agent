"""在同一目标和基线上继续布局。复用候选坐标，写入时仍走完整预检。"""

from __future__ import annotations

import math
from hashlib import sha256
from pathlib import Path

from eda_agent.eda_adapter import online_project as projects
from eda_agent.pcb_organizer import generic_board as geo
from eda_agent.pcb_organizer.reuse_fit import Move, Pose, fit_positions

from .local_design import poses as board_poses
from .local_design import record
from .local_skill import Row, get, put
from .stage1_ledger import digest

_FRAME = {
    "source_anchor",
    "group_rotation_deg",
    "members",
    "prefix",
    "channels",
    "pcb_anchor_x_mil",
    "pcb_anchor_y_mil",
}
_BINDINGS = {"scan", "reopened_run", "reuse_run", "reuse_runs"}


def keep_preview(run: Path, data: Row, disk: dict[str, str], out: Row, targets: Move) -> None:
    """可从任一未执行的预演微调。请求里的临时授权、内部上下文、来源路径不接续。"""
    options = {
        k: v
        for k, v in data.items()
        if not k.startswith("_")
        and k
        not in {
            "place_run",
            "source",
            "execute",
            "scope",
            "switch_project",
            "switch_library",
            "confirm",
        }
    }
    snapshot = dict(
        source=out["source"],
        scope=data.get("scope"),
        disk=disk,
        options=options,
        poses=targets,
        fit=(out.get("placement") or {}).get("fit"),
        before_sha256=sha256((run / "before/board.epro2").read_bytes()).hexdigest(),
    )
    put(run / "layout-input.json", snapshot)
    out["preview_sha256"] = digest(get(run / "layout-input.json"))
    out["resume"] = dict(
        place_run=run.name,
        hint=(
            "可只传 poses 中的改动项。预演合适后用 place_run 和 execute:true，写前仍会完整复检。"
            if out.get("can_commit")
            else "按冲突提示只修改 poses 中的相关项即可再预演。"
        ),
    )


def continue_preview(home: Path, data: Row) -> Row:
    """继承可见的初始请求，不使用上次的执行权限或过期基线。"""
    if not data.get("place_run"):
        return data
    previous = record(home, str(data["place_run"]))
    result = get(previous / "result.json")
    if (
        result.get("action") != "place"
        or result.get("executed") is not False
        or not result.get("preview_sha256")
    ):
        raise ValueError("place_run 需要未执行的布局预演记录，写后请改用新的重开基线")
    saved = get(previous / "layout-input.json")
    if (
        result["preview_sha256"] != digest(saved)
        or saved["before_sha256"]
        != sha256((previous / "before/board.epro2").read_bytes()).hexdigest()
    ):
        raise ValueError("预演内容已变化，请重新预演")
    if saved.get("scope") and saved["scope"] != data.get("scope"):
        raise ValueError("此预演属于工作台草稿，请从原作用域接续")
    source = Path(saved["source"]).resolve(strict=True)
    if data.get("source") and Path(data["source"]).resolve(strict=True) != source:
        raise ValueError("布局预演与指定工程不符")
    if (home / "current-project.json").is_file():
        from .local_bindings import selected

        if Path(selected(home)["source"]).resolve(strict=True) != source:
            raise ValueError("当前工程与布局预演不符")
    if projects.folder_files(source.parent) != saved["disk"] or (
        data.get("_scope_disk") is not None and data["_scope_disk"] != saved["disk"]
    ):
        raise ValueError("预演后工程已变化，请实读后重算")
    options = saved["options"]
    if any(k in data and data[k] != options.get(k) for k in _BINDINGS):
        raise ValueError("接续布局不能替换工程基线或历史记录，请重新预演")
    merged = {**options, **data, "source": str(source), "_scope_disk": saved["disk"]}
    if not data.get("execute"):
        merged.pop("execute", None)
    if _FRAME & data.keys() or data.get("auto_fit") is True:
        # 修改分组时重新计算相对位置。旧试排坐标不得盖过新锚点。
        if "channels" in data:
            for key in _FRAME - {"channels"}:
                merged.pop(key, None)
        elif (_FRAME - {"channels"}) & data.keys():
            merged.pop("channels", None)
        return merged
    poses = dict(saved["poses"])
    edits = data.get("poses", {})
    if not isinstance(edits, dict):
        raise ValueError("poses 应为目标位号到位姿的映射")
    from .local_live_ops import _normalize_pose_spec

    for ref, spec in edits.items():
        if ref in poses:
            x, y, a, z = poses[ref]
            current = dict(x=x, y=y, ang=a, side="Bottom" if z == 2 else "Top")
            poses[ref] = _normalize_pose_spec(spec, current)
        else:
            poses[ref] = spec
    return dict(merged, poses=poses, auto_fit=False)


def _additions(home: Path, data: Row, known: set[str]) -> set[str]:
    """只有本次已核验落图时明确追加的新器件，才可与完整历史模块一起参与试排。"""
    if not data.get("reopened_run") or (
        "members" in data or "channels" in data or "prefix" in data
    ):
        return set()
    from .reuse_flow import _keys

    folder = record(home, str(data["reopened_run"]))
    request = get(folder / "request.json")
    args = request.get("arguments") or {}
    if request.get("action") != "synthesize" or not args.get("components"):
        return set()
    if not (args.get("reuse_run") or args.get("reuse_runs")) or set(_keys(args)) != set(
        _keys(data)
    ):
        return set()
    result = get(folder / "result.json")
    verification = result.get("verification") or {}
    if not result.get("ok") or verification.get("pcb_sync_passed") is not True:
        return set()
    planned = set(result["blueprint"]["expected_pin_nets"])
    return {c["designator"] for c in args["components"]} & planned - known


def _normalize(spec: object, comp: Row) -> Pose:
    from .local_live_ops import _normalize_pose_spec

    x, y, a, z = _normalize_pose_spec(spec, comp)
    if z not in (1, 2) or not all(math.isfinite(v) for v in (x, y, a)):
        raise ValueError("位姿应为有限坐标、角度及有效板面")
    return round(x, 3), round(y, 3), round(a, 3) % 360, z


def _position(board: Row, moves: Move) -> Row:
    return dict(
        board,
        components=[
            geo.apply_component_pose(c, *moves[c["des"]]) if c["des"] in moves else c
            for c in board["components"]
        ],
    )


def _choose(
    board: Row,
    options: list[Row],
    manual: Move,
    data: Row,
    switches: dict[str, bool],
    margin: float,
    gap: float,
) -> tuple[Row, Row | None, int]:
    """对异位候选使用同一套位号和写前审计，冲突时再试其它位置。"""
    from eda_agent.pcb_organizer.initial_layout import audit_initial_layout

    from .write_verification import evaluate_layout_acceptance

    if not switches["auto_silk"]:
        return options[0], None, 1
    moved = set(options[0]["poses"]) | manual.keys()
    fixed_labels = {
        c["des"]
        for c in board["components"]
        if c.get("locked") or (c["des"] not in moved and not switches["all_labels"])
    }
    before = audit_initial_layout(
        board, advisory=True, min_clearance_mil=gap, board_margin_mil=margin
    )
    attempts = 0
    best = None
    regions = set()
    for candidate in options:
        label_sites = tuple(
            (k, round(x / 120), round(y / 120))
            for k, (x, y, _, _) in sorted(candidate["poses"].items())
        )
        if label_sites in regions:
            continue
        regions.add(label_sites)
        attempts += 1
        trial = _position(board, {**candidate["poses"], **manual})
        silk = geo.organize_silkscreen(
            trial,
            board_poses(trial),
            min_silk_gap_mil=float(data.get("min_silk_gap_mil", 14.0)),
            board_margin_mil=margin,
            allow_font_shrink=switches["allow_silk_font_shrink"],
            fixed_labels=fixed_labels,
        )
        audit = audit_initial_layout(
            trial,
            advisory=True,
            min_clearance_mil=gap,
            board_margin_mil=margin,
            silk_poses=silk["silk_poses"],
        )
        review = evaluate_layout_acceptance(before, audit, moved_refs=moved, changed_labels=moved)
        issues = len(review["commit_blockers"])
        if best is None or issues < best[0]:
            best = issues, candidate, silk
        if not issues or attempts >= 4:
            break
    assert best is not None
    return best[1], best[2], attempts


def suggest(
    home: Path, data: Row, board: Row, raw: Row, proofs: list[Row], switches: dict[str, bool]
) -> tuple[Row, Row, Row | None]:
    """在现有映射中试排；已有绝对锚点、单件位姿和显式的刚性小组优先。"""
    if not proofs:
        raise ValueError("auto_fit 需指定 reuse_run 或落图后的 reopened_run。普通微调直接传 poses")
    components = {p["des"]: p for p in board["components"]}
    groups: list[Move] = []
    rotations: set[str] = set()
    auto: set[str] = set()
    for group in proofs:
        if group.get("fixed_anchor"):
            continue
        cluster = {ref: _normalize(raw[ref], components[ref]) for ref in group["inherited_targets"]}
        if cluster:
            groups.append(cluster)
            auto.update(cluster)
            if group.get("fixed_rotation"):
                rotations.update(cluster)
    extras = _additions(home, data, set(raw))
    for ref in sorted(extras):
        c = components[ref]
        groups.append({ref: (c["x"], c["y"], c["ang"], c["layer"])})
    if not groups:
        return raw, dict(status="EXPLICIT", preserved=[]), None
    if missing := raw.keys() - components.keys():
        raise ValueError(f"当前 PCB 中不存在位号 {sorted(missing)}")
    manual = {ref: _normalize(raw[ref], components[ref]) for ref in raw.keys() - auto}
    margin = float(data.get("board_margin_mil", 12.0))
    gap = float(data.get("min_clearance_mil", 15.0))
    options = fit_positions(
        _position(board, manual),
        groups,
        margin=margin,
        gap=gap,
        fixed_groups="members" in data or "channels" in data,
        zones=data.get("reserved_zones"),
        hold_rotation=rotations,
    )
    if not options:
        raise ValueError(
            "自动试排在当前分组和间距下未找到候选，可按 members 拆组或用 poses/锚点单独定位。未写入"
        )
    best, silk, attempts = _choose(board, options, manual, data, switches, margin, gap)
    targets = {**best["poses"], **manual}
    kept = {ref for refs in best["preserved"] for ref in refs}
    for group in proofs:
        fitted = sorted(auto.intersection(group["target_poses"]))
        group["fitted_targets"] = fitted
        group["inherited_targets"] = sorted(set(group["inherited_targets"]) - (set(fitted) - kept))
        for ref in fitted:
            group["target_poses"][ref] = targets[ref]
    report = dict(
        status="CANDIDATE",
        count=len(options),
        tried=attempts,
        preserved=best["preserved"],
        detached=sorted(auto - kept),
        additions=sorted(extras),
        explicit=sorted(manual),
        intact_found=any(
            all(len(g) == 1 or sorted(g) in o["preserved"] for g in groups) for o in options
        ),
        note="仅代表本次试排的候选。未找到整组摆法不代表几何无解，可调整分组、锚点或单件坐标。",
    )
    return targets, report, silk
