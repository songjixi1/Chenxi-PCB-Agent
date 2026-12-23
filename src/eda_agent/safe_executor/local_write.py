"""一次确认，整目录备份，原生移动，独立重开及恢复。"""

from __future__ import annotations

import os
import shutil
import stat
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

from eda_agent.eda_adapter import online_project as projects
from eda_agent.eda_adapter.batch_local import LocalBatchBackend
from eda_agent.eda_adapter.cbb_live import _copy_signature
from eda_agent.eda_adapter.write_permit import _window
from eda_agent.historical_assets.project_parser import parse_layout_board
from eda_agent.historical_assets.quality_gate import analyze_native_drc
from eda_agent.pcb_organizer.generic_board import layout_geometry
from eda_agent.pcb_organizer.initial_layout import audit_initial_layout
from eda_agent.pcb_organizer.layout_preview import render_layout_preview_svg

from . import batch_local_executor as batch
from . import layout_netlists, stage1_ledger
from .layout_workspace import check_local_root
from .local_design import initial_placement, manual_proof, measures, poses, record
from .local_skill import Row, get, permit, put, save_snapshot, snapshot
from .stage1_ledger import digest


def sandbox_owner(home: Path, index: Path, env: Row) -> Path:
    """换个人数据目录后，仅凭原导入回执复接同一隔离工程，沿用原互斥锁。"""
    origin = os.environ.get("EDA_AGENT_SANDBOX_RECEIPT")
    if (
        not origin
        or str(index.parent.parent) in env["roots"]
        or index.parent.parent.parent == home / "boards"
    ):
        return home
    owner = index.parents[3]
    saved = record(owner, origin)
    request = get(saved / "request.json")
    ticket = get(saved / "intent.json")
    if (
        index.parent.parent.parent != owner / "boards"
        or index.parent.parent.name != index.stem
        or request["action"] != "sandbox"
        or ticket["local_project_path"] != str(index)
        or ticket["account_uuid"] != env["account_uuid"]
        or ticket["host_archive_path"] != request["arguments"]["source"]
        or not any(get(p)["event"] == projects.ids(index)[1] for p in saved.glob("*.event.json"))
    ):
        raise ValueError("导入回执不属于当前用户及指定隔离工程")
    return owner


def require_disk(index: Path, expected: Row) -> None:
    if projects.folder_files(index.parent) != expected:
        raise ValueError("目标文件变化，禁止使用旧确认或覆盖后续编辑")


def backup(home: Path, index: Path, run: Path, disk: Row) -> Path:
    require_disk(index, disk)
    dest = home / "backups" / run.name / index.stem
    if dest.is_relative_to(index.parent) or dest.resolve() != dest:
        raise ValueError("备份目录不可位于目标内或经由重定向")
    shutil.copytree(index.parent, dest)
    for name in disk:
        (dest / name).chmod(stat.S_IREAD)
    if projects.folder_files(dest) != disk:
        raise ValueError("整目录备份不完整，未写入")
    require_disk(index, disk)
    put(run / "backup.json", dict(source=str(index), backup=str(dest), files=disk), new=True)
    return dest


@contextmanager
def exclusive(home: Path, index: Path, run: Path, recovery: Path | None = None) -> Iterator[None]:
    folder = home / "locks"
    folder.mkdir(exist_ok=True)
    lock = folder / (projects.ids(index)[1] + ".json")
    guard = lock if recovery is None else lock.with_suffix(".recovering")
    put(guard, dict(run=run.name, source=str(index)), new=True)
    try:
        if recovery is not None and get(lock) != dict(run=recovery.name, source=str(index)):
            raise ValueError("冻结状态与对账不符，禁止恢复")
        yield
    finally:
        if not (run / "writing").exists() or (run / "verified.json").exists():
            if recovery is not None and (run / "verified.json").exists():
                lock.unlink()
            guard.unlink()


def drc(live: Any, board: Row) -> Row:
    report = analyze_native_drc(
        live.drc_details,
        board=board,
        routing_summary=board["routing_summary"],
        previous_summary=live.drc_summary,
    )
    batch._check_drc_evidence(live, report)
    if report["classification"] != "PASSED" and not stage1_ledger.expected_unrouted(report):
        raise ValueError("存在未解释的原生检查错误")
    return report


def violations(live: Row) -> Counter[str]:
    return Counter(
        digest({k: v for k, v in row.items() if k not in ("position", "globalIndex")})
        for row in live["drc_details"]["violations"]
    )


def verify(run: Path, doc: Row, live: Any, design: Row, initial: Path) -> Row:
    old = get(initial / "live.json")
    fresh = get(run / "reopened/live.json")
    report = layout_netlists.review(
        doc,
        [old["schematic_netlist"], old["pcb_netlist"]],
        [live.schematic_netlist, live.pcb_netlist],
    )
    put(run / "netlists.json", report)
    from .layout_pose_evidence import save_pose_evidence

    proof = save_pose_evidence(run / "poses.json", doc, live)
    put(run / "pose-summary.json", proof)
    if design.get("board_sections"):
        audit_rows = get(run / "poses.json")["components"]
        planned = {d: g for g in design["board_sections"] for d in g["members"]}
        if len(planned) != len(audit_rows) or len(planned) != len(live.poses):
            raise ValueError("整板分区与重开数量不一致")
        put(
            run / "board-actual.json",
            [
                dict(
                    group=planned[r["target"]["designator"]]["group"],
                    fixed=r["target"]["designator"] in design["fixed"],
                    **r,
                )
                for r in audit_rows
            ],
        )
    board = layout_geometry(parse_layout_board(run / "reopened/board.epro2"))
    render_layout_preview_svg(board, poses(board), run / "actual.svg")
    opts = doc["options"]
    audit = audit_initial_layout(
        board,
        advisory=True,
        min_clearance_mil=opts["min_clearance_mil"],
        board_margin_mil=opts["board_margin_mil"],
    )
    put(run / "geometry.json", audit)
    checks = drc(live, board)
    delta = dict(
        added=sum((violations(fresh) - violations(old)).values()),
        removed=sum((violations(old) - violations(fresh)).values()),
    )
    put(run / "drc.json", dict(analysis=checks, delta=delta))
    measured = measures(board, poses(board), design["pairs"])
    put(run / "measurements.json", measured)
    if (
        proof["issue_count"]
        or proof["archive_issue"]
        or not report["passed"]
        or not audit["hard_passed"]
        or delta["added"]
        or any(board["routing_summary"].values())
    ):
        raise ValueError("重开核对存在差异，查阅位姿、网表、几何和原生检查报告")
    endpoints = batch.layout_proof(doc, live, asdict(live), final=True)
    put(run / "endpoints.json", endpoints)
    return dict(
        poses=proof,
        netlists=report["passed"],
        hard_passed=audit["hard_passed"],
        drc=live.drc_summary,
        delta=delta,
        measurements=measured,
    )


def check_manual(home: Path, draft: Path, design: Row, binding: Row) -> None:
    if ref_source := design.get("reference_source"):
        from hashlib import sha256

        if sha256(Path(ref_source["archive"]).read_bytes()).hexdigest() != ref_source["sha256"]:
            raise ValueError("历史工程已变化，须重新预览")

    proof = get(draft / "manual-proof.json")
    if (
        digest(proof) != binding.get("proof")
        or proof["primary"] != manual_proof(home, design["manual"])
        or proof["primary"]["sha256"] != binding["manual"]
        or any(manual_proof(home, k) != v for k, v in proof["supplements"].items())
    ):
        raise ValueError("手册、实读图页或补充文档已变化，须重新核查")


def apply(
    home: Path, run: Path, data: Row, confirm: str | None, backend: LocalBatchBackend, env: Row
) -> Row:
    draft = record(home, data["draft"])
    binding = get(draft / "binding.json")
    design = get(draft / "design.json")
    if (
        confirm != digest(binding)
        or time.time() > binding["expires"]
        or digest(design) != binding["design"]
        or (draft / "cancelled").exists()
    ):
        raise ValueError("未确认当前草案、方案过期或内容变化")
    check_manual(home, draft, design, binding)
    index = Path(binding["source"])
    owner = sandbox_owner(home, index, env)
    env = dict(env, skill_home=str(owner))
    check_local_root(index, env)
    if (home / "library.json").exists() and index == Path(get(home / "library.json")["index"]):
        raise ValueError("不得向模块库套用工作板布局")
    with exclusive(owner, index, run):
        disk = binding["disk"]
        backend.ensure_closed(index)
        require_disk(index, disk)
        scan = record(home, design["scan"])
        archive = scan / "before/board.epro2"
        initial_ink = get(scan / "ink.json")
        if digest(initial_ink) != binding["ink"] or (
            not get(scan / "result.json")["silk"]
            and not initial_placement(
                layout_geometry(parse_layout_board(archive)), design, initial_ink
            )
        ):
            raise ValueError("原生图层核查缺失或发生变化")
        layout = get(draft / "plan.json")
        if (
            digest(layout) != binding["plan"]
            or not layout["options"].get("keep_fixed_labels")
            or digest(batch._generate(archive, layout["options"])) != binding["plan"]
        ):
            raise ValueError("草案与实读归档重算结果不符")
        plan = batch._plan(
            archive,
            layout,
            index.parent.parent.name,
            index.stem,
            writeback_target=index,
            local_environment=env,
        )
        doc = batch.layout_manifest(plan, env)
        base = doc["baseline"]
        base["compare_drc"] = True
        if (
            base["writeback"]["project_uuid"] != binding["project"]
            or not plan.moves
            or set(design["poses"]) - set(design["members"])
            or set(design["fixed"]) & set(design["poses"])
            or any(m.designator not in design["poses"] for m in plan.moves)
            or any(s.designator not in design["poses"] for s in plan.silkscreen_moves)
        ):
            raise ValueError("目标身份或移动范围变化")
        put(run / "plan.json", doc)
        ticket = permit(run, base)
        with _window(backend, "bind_local_project", ticket):
            ref = backend.bind_local_project(friendly_name=index.stem)
        before = backend.read_snapshot(copy_ref=ref, final=False)
        save_snapshot(before, run / "before")
        proof = batch.layout_proof(doc, before, asdict(ref), final=False)
        put(run / "initial-proof.json", proof)
        put(run / "initial-drc.json", drc(before, parse_layout_board(run / "before/board.epro2")))
        backend.ensure_closed(index)
        dest = backup(home, index, run, disk)
        if (draft / "cancelled").exists() or time.time() > binding["expires"]:
            raise ValueError("草案已取消或过期")
        check_manual(home, draft, design, binding)
        put(draft / "consumed.json", dict(run=run.name, confirmation=confirm), new=True)
        (run / "writing").touch(exist_ok=False)
        with _window(backend, "apply_batch_moves_and_save", ticket):
            backend.apply_batch_moves_and_save(
                copy_ref=ref, moves=plan.moves, silk_moves=plan.silkscreen_moves, before=before
            )
        post = projects.folder_files(index.parent)
        if not any(post.get(p) != h for p, h in disk.items() if p.lower().endswith(".epcb2")):
            raise ValueError("保存后主板文件未变化，须对账")
        put(run / "post.json", post, new=True)
        if post.keys() != disk.keys() or any(
            post[k] != h and not k.lower().endswith((".eprj3", ".epcb2")) for k, h in disk.items()
        ):
            raise ValueError("保存后目录结构或非 PCB 文件变化，须对账")
        after = backend.read_snapshot(copy_ref=ref, final=True)
        save_snapshot(after, run / "reopened")
        require_disk(index, post)
        verification = verify(run, doc, after, design, run / "before")
        from eda_agent.eda_adapter.local_skill import fabrication

        from .local_design import ink_check
        from .mechanical_check import check_3d

        actual_path = run / "reopened/board.epro2"
        actual_3d = check_3d(actual_path)
        put(run / "mechanical.json", actual_3d)
        if (
            actual_3d["collisions_3d"]
            or actual_3d["oob_count"]
            or actual_3d["keepout_violations"]
            or actual_3d["height_violations"]
        ):
            raise ValueError("重开后出现机械冲突，须对账")
        layers = fabrication(backend._client, home, index, env, run)
        put(run / "layers.json", layers)
        ink = ink_check(run, actual_path)
        require_disk(index, post)
        if (
            not ink["clear"]
            or layers["regions"]
            or layers["rules"]
            or layers["pcb"] != after.pcb_doc_uuid
        ):
            raise ValueError("原生丝印或区域约束不符合预期，须对账")
        for k, v in ink["sides"].items():
            base_layer = initial_ink["sides"][k]
            if (
                v["visible"] != base_layer["visible"]
                or v["graphics_contacts"] != base_layer["graphics_contacts"]
                or abs(v["mask_graphics_area_mm2"] - base_layer["mask_graphics_area_mm2"]) > 1e-6
            ):
                raise ValueError("原生丝印数量或图形与阻焊开窗交叠变化")
        verification["ink"] = dict(text_clear=ink["clear"], graphics_contacts_unchanged=True)
        result = dict(
            **verification,
            run=run.name,
            backup=str(dest),
            source=str(index),
            project=after.project_uuid,
            changes=[asdict(m) for m in plan.moves],
            restore=digest([run.name, str(index), disk, post]),
        )
        put(run / "verified.json", result, new=True)
        return result


def restore(
    home: Path, run: Path, data: Row, confirm: str | None, backend: LocalBatchBackend, env: Row
) -> Row:
    previous = record(home, data["receipt"])
    entry = get(previous / "backup.json")
    recovery = None
    if (previous / "verified.json").exists():
        verified = get(previous / "verified.json")
    else:
        recovery = previous
        report = record(home, data["reconciliation"])
        verified = get(report / "result.json")
        if (
            verified.get("action") != "reconcile"
            or verified.get("receipt") != previous.name
            or not verified.get("restore")
        ):
            raise ValueError("写后冻结须凭符合条件的独立对账记录恢复")
    index = Path(entry["source"])
    before = entry["files"]
    after = get(previous / "post.json")
    dest = home / "backups" / previous.name / index.stem
    owner = sandbox_owner(home, index, env)
    check_local_root(index, dict(env, skill_home=str(owner)))
    key = digest([previous.name, str(index), before, after])
    if (
        key != verified["restore"]
        or confirm != key
        or str(dest) != entry["backup"]
        or verified["project"] != projects.ids(index)[1]
        or verified["source"] != str(index)
        or projects.folder_files(dest) != before
        or get(index)["owner_uuid"] != env["account_uuid"]
    ):
        raise ValueError("恢复目标、确认或备份校验失败")
    if before.keys() != after.keys() or (previous / "restore-consumed.json").exists():
        raise ValueError("目录结构已变化或已恢复，须先人工对账")
    with exclusive(owner, index, run, recovery):
        backend.ensure_closed(index)
        require_disk(index, after)
        rollback = backup(home, index, run, after)
        # 在同一文件系统逐项原子替换，保留路径、目录身份及全部未改动的文件。
        backend.ensure_closed(index)
        require_disk(index, after)
        put(previous / "restore-consumed.json", dict(run=run.name), new=True)
        (run / "writing").touch(exist_ok=False)
        current = after.copy()
        for name, expected in before.items():
            if after[name] == expected:
                continue
            require_disk(index, current)
            file = index.parent / name
            temp = file.with_name("." + run.name + ".restore")
            with temp.open("xb") as f:
                f.write((dest / name).read_bytes())
                f.flush()
                os.fsync(f.fileno())
            from hashlib import sha256

            if (
                sha256(temp.read_bytes()).hexdigest() != expected
                or sha256(file.read_bytes()).hexdigest() != after[name]
            ):
                raise ValueError("恢复期间文件发生变化")
            temp.replace(file)
            current[name] = expected
        require_disk(index, before)
        live = snapshot(backend, index, env, run / "reopened")
        initial = previous / "before"
        old = get(initial / "live.json")
        now = get(run / "reopened/live.json")
        fields = (
            "poses",
            "silk_poses",
            "pcb_netlist",
            "schematic_netlist",
            "board_uuid",
            "project_uuid",
            "page_uuids",
            "schematic_uuid",
            "pcb_doc_uuid",
            "account_uuid",
            "drc_summary",
        )
        same = {k: old[k] == now[k] for k in fields}
        same["drc_items"] = violations(old) == violations(now)
        same["archive"] = _copy_signature(
            (initial / "board.epro2").read_bytes()
        ) == _copy_signature(live.archive_bytes)
        same["disk"] = projects.folder_files(index.parent) == before
        put(run / "comparison.json", same)
        if not all(same.values()):
            raise ValueError("已恢复文件，独立重开存在差异，须对账")
        result = dict(
            run=run.name,
            source=str(index),
            original=previous.name,
            restored=True,
            comparison=same,
            rollback_backup=str(rollback),
        )
        put(run / "verified.json", result, new=True)
        return result


def reconcile(home: Path, run: Path, data: Row, backend: LocalBatchBackend, env: Row) -> Row:
    """只读对账，不重试、不恢复、不自动解锁。"""
    previous = record(home, data["receipt"])
    if (previous / "consumed.json").exists():
        previous = record(home, get(previous / "consumed.json")["run"])
    if not (previous / "backup.json").exists():
        if (previous / "writing").exists():
            raise ValueError("缺失写入前备份记录，禁止继续")
        return dict(run=run.name, receipt=previous.name, phase="preflight", write_started=False)
    entry = get(previous / "backup.json")
    path = Path(entry["source"])
    owner = sandbox_owner(home, path, env)
    check_local_root(path, dict(env, skill_home=str(owner)))
    live = snapshot(backend, path, env, run / "actual")
    disk = projects.folder_files(path.parent)
    result: Row = dict(
        run=run.name,
        source=str(path),
        same_as_before=disk == entry["files"],
        project=live.project_uuid,
        unchanged_after_save=(previous / "post.json").exists()
        and disk == get(previous / "post.json"),
        frozen=(owner / "locks" / (live.project_uuid + ".json")).exists(),
    )
    result["receipt"] = previous.name
    if (previous / "plan.json").exists():
        from .layout_pose_evidence import pose_rows

        rows = pose_rows(get(previous / "plan.json"), live, final=True)
        put(run / "comparison.json", rows)
        result["mismatches"] = sum(
            bool(item["issues"]) for rows_by_kind in rows.values() for item in rows_by_kind
        )
        lock = owner / "locks" / (live.project_uuid + ".json")
        dest = home / "backups" / previous.name / path.stem
        if (
            result["unchanged_after_save"]
            and not result["same_as_before"]
            and result["frozen"]
            and get(lock) == dict(run=previous.name, source=str(path))
            and not (previous / "verified.json").exists()
            and (previous / "error.json").exists()
            and get(previous / "error.json")["phase"] == "post-save"
            and (previous / "writing").exists()
            and (previous / "before/live.json").exists()
            and get(previous / "before/live.json")["project_uuid"] == live.project_uuid
            and str(dest) == entry["backup"]
            and projects.folder_files(dest) == entry["files"]
            and disk.keys() == entry["files"].keys()
            and all(
                disk[k] == h or k.lower().endswith((".epcb2", ".eprj3"))
                for k, h in entry["files"].items()
            )
        ):
            result["restore"] = digest([previous.name, str(path), entry["files"], disk])
    return result
