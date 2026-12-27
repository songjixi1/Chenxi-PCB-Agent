"""从已核验的电路快照投影目标板面，复算初排与可见位号。只读，不发起审批。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from eda_agent.historical_assets.project_reader import read_layout_circuit
from eda_agent.module_engine.manual_sources import load_manuals
from eda_agent.pcb_organizer import generic_board as geo
from eda_agent.pcb_organizer.initial_layout import LayoutOptions, _suggestions, audit_initial_layout
from eda_agent.pcb_organizer.layout_preflight import check_circuit, reasons

from .cbb_checkpoint import load_checkpoint
from .cbb_scope import HOST
from .historical_source import read_layout_board
from .stage1_ledger import digest

Row = dict[str, Any]


def resume_layout(
    source: Path,
    checkpoint_file: Path,
    *,
    draft_poses: dict[str, list[float]] | None = None,
    min_clearance_mil: float = 20.0,
    board_margin_mil: float = 25.0,
    supply_declarations: list[Row] | None = None,
) -> Row:
    """无草图时恢复派生成员目标，有草图时仅替换获准新增件的平面坐标和角度。"""
    plan, receipt = load_checkpoint(checkpoint_file, source)
    opts = LayoutOptions.model_validate(
        dict(
            draft_poses=draft_poses,
            min_clearance_mil=min_clearance_mil,
            supply_declarations=supply_declarations,
            board_margin_mil=board_margin_mil,
            max_draft_shift_mil=0.0,
        )
    )
    board = read_layout_board(source)
    proof = receipt["verification"]["endpoints"]
    if (
        board["archive_sha256"] != proof["archive_sha256"]
        or board["pcb_doc_uuid"] != proof["scope"]["pcb_doc_uuid"]
    ):
        raise ValueError("续接主板或归档漂移")
    graph, circuit_members = read_layout_circuit(source)
    if graph.provenance.archive_sha256 != board["archive_sha256"]:
        raise ValueError("续接预检期间电路归档变化")
    declarations = opts.frozen_options().get("supply_declarations")
    preflight, _, _, channels = check_circuit(
        geo.layout_geometry(board),
        graph,
        circuit_members,
        load_manuals(),
        supply_declarations=declarations,
    )
    if preflight["status"] != "READY" or channels is None:
        return dict(
            archive_sha256=board["archive_sha256"],
            pcb_doc_uuid=board["pcb_doc_uuid"],
            preflight=preflight,
            feasible=False,
            hard_passed=False,
            blocking_reasons=reasons(preflight),
            draft_poses={},
            silk_moves=[],
            after=None,
        )
    members = {
        (item.instance_id, m.get("historical_unique_id") or m["source_unique_id"]): m
        for item in plan.instances
        for m in item.members
    }
    # 只按台账中的实例与源身份投影，禁止按位号猜测归属或把实际面直接当目标面。
    links = {r["unique_id"]: r for r in proof["uid_mapping"]}
    targets = {
        r["designator"]: members[(r["instance"], r["source_uid"])]
        for r in links.values()
        if r["instance"] != HOST
    }
    parts = {p["des"]: p for p in board["components"]}
    if (
        len(parts) != len(links)
        or len(targets) != len(members)
        or not set(draft_poses or {}) <= targets.keys()
    ):
        raise ValueError("续接目标缺失或草图越过新增成员范围")
    suggestion = _suggestions(opts, {}, parts, board["archive_sha256"])
    drafts = suggestion.payload.get("draft_poses", {}) if suggestion else {}
    poses = {}
    layers = {}
    protected = []
    silks = {}
    for des, p in parts.items():
        link = links[p["uid"]]
        if (link["designator"], link["primitive_id"]) != (des, p["pid"]):
            raise ValueError("续接身份与重开证据不一致")
        silk = p["silkscreen"]
        if des in targets:
            member = targets[des]
            layer = member["target_layer_id"]
            if type(layer) is not int or layer not in (1, 2) or p["locked"]:
                raise ValueError(f"{des} 目标板面无效或已锁定")
            pose = drafts.get(
                des, [member["target_x_mil"], member["target_y_mil"], member["target_angle_deg"]]
            )
            poses[des] = geo.plan_pose((pose[0], pose[1], pose[2]))
            layers[p["uid"]] = layer
            if p["layer"] != layer:
                # 归档提供未镜像的封装局部坐标。换面后不得沿用原底面的待镜像标记。
                p.update(
                    layer=layer,
                    side="Top" if layer == 1 else "Bottom",
                    local_mirror_pending=layer == 2,
                )
                for pad in p["pads"]:
                    pad.pop("copper_layers", None)
                    pad["copper_layers"] = geo.copper_layers(p, pad)
                if silk:
                    silk["layer"] = layer + 2
        else:
            protected.append(des)
            poses[des] = (p["x"], p["y"], p["ang"])
            if silk and silk["visible"]:
                silks[des] = dict(silk, designator=des, text=silk["text"] or des)
        if p["layer"] == 2:
            geo._orient_bottom(p)
    # 不动宿主丝印。整理时视为同层障碍，审计时仍按原位号逐一检查。
    movable = dict(
        board,
        components=[p if p["des"] in targets else dict(p, silkscreen=None) for p in parts.values()],
        board_strings=[*board.get("board_strings", []), *silks.values()],
    )
    arranged = geo.organize_silkscreen(
        movable, poses, board_margin_mil=max(14.0, opts.board_margin_mil)
    )
    silks.update(arranged["silk_poses"])
    moved = dict(
        board, components=[dict(parts[d], x=x, y=y, ang=a) for d, (x, y, a) in poses.items()]
    )
    audit = audit_initial_layout(
        moved,
        min_clearance_mil=opts.min_clearance_mil,
        board_margin_mil=opts.board_margin_mil,
        silk_poses=silks,
    )
    binding = dict(
        stage="layout",
        checkpoint_file=str(checkpoint_file.absolute()),
        checkpoint_sha256=digest(receipt),
        receipt_id=receipt["approval"]["receipt_id"],
        sync_plan_digest=plan.digest(),
        target_layers=layers,
        protected_designators=sorted(protected),
    )
    return dict(
        archive_sha256=board["archive_sha256"],
        pcb_doc_uuid=board["pcb_doc_uuid"],
        options=dict(
            checkpoint_file=binding["checkpoint_file"],
            draft_poses=opts.draft_poses,
            supply_declarations=declarations,
            min_clearance_mil=opts.min_clearance_mil,
            board_margin_mil=opts.board_margin_mil,
        ),
        continuation=binding,
        layers_preserved=all(
            receipt["verification"]["reopened"]["components"][uid]["layer_id"] == layer
            for uid, layer in layers.items()
        ),
        ai_suggestion=suggestion.model_dump(mode="json") if suggestion else None,
        draft_poses={d: list(pose) for d, pose in poses.items()},
        silk_moves=arranged["silk_moves"],
        after=audit,
        preflight=preflight,
        feasible=audit["hard_passed"],
        hard_passed=audit["hard_passed"],
        blocking_reasons=audit["hard_failure_reasons"],
        constraint_feedback=[],
        constraint_summary={"hard_infeasible": not audit["hard_passed"]},
    )
