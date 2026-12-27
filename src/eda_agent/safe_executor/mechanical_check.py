"""3D 审查的只读边界。离线不探测客户端，显式采集只使用白名单内的独立工程。"""

import json
from hashlib import sha256
from pathlib import Path
from typing import Any

from eda_agent.eda_adapter import _live_scope
from eda_agent.pcb_organizer._obj_mesh import OBJ_MAX_BYTES
from eda_agent.pcb_organizer.mechanical_3d import MechanicalLimits, review_mechanical_3d

from .historical_source import MAX_ARCHIVE_BYTES, read_layout_board
from .project_view import validated_local_project


def _apply_plan_poses(board: dict[str, Any], plan_path: Path) -> dict[str, Any]:
    if not plan_path.is_file():
        raise ValueError(f"布局计划文件不存在：{plan_path}")
    data = json.loads(plan_path.read_text(encoding="utf-8-sig"))
    return _apply_candidate(board, data)


def _apply_candidate(board: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(data, dict) or not isinstance(data.get("draft_poses"), dict):
        raise ValueError("布局计划文件缺少有效 draft_poses 字段")
    plan_sha = data.get("source_sha256")
    if isinstance(plan_sha, str) and plan_sha and plan_sha != board.get("archive_sha256"):
        raise ValueError("布局计划的 source_sha256 与当前工程不匹配")
    if data.get("archive_sha256", board.get("archive_sha256")) != board.get("archive_sha256"):
        raise ValueError("候选布局与归档摘要不符")
    layers = data.get("continuation", {}).get("target_layers", {})
    if "continuation" in data and (
        not layers
        or not isinstance(layers, dict)
        or not layers.keys() <= {p["uid"] for p in board["components"]}
        or any(type(v) is not int or v not in (1, 2) for v in layers.values())
        or data.get("pcb_doc_uuid") != board.get("pcb_doc_uuid")
    ):
        raise ValueError("候选布局翻面范围或主板身份不符")
    draft_poses = data["draft_poses"]
    updated_components = []
    for part in board["components"]:
        des = str(part.get("des") or "")
        pose = draft_poses.get(des)
        if part.get("uid") in layers:
            layer = layers[part["uid"]]
            if not isinstance(pose, list) or len(pose) != 3:
                raise ValueError("候选翻面器件缺少位姿")
            part = dict(
                part,
                layer=layer,
                side="Top" if layer == 1 else "Bottom",
                local_mirror_pending=layer == 2,
            )
        if isinstance(pose, (list, tuple)) and len(pose) == 3:
            updated_components.append(
                {**part, "x": float(pose[0]), "y": float(pose[1]), "ang": float(pose[2])}
            )
        else:
            updated_components.append(part)
    return {**board, "components": updated_components}


def check_candidate_3d(source: Path, plan: dict[str, Any]) -> dict[str, Any]:
    """同次初排的内存草图，仅做离线机械检查，不采集真机或调用写入。"""
    board = read_layout_board(source, include_3d=True)
    if (
        plan["archive_sha256"] != board["archive_sha256"]
        or plan["pcb_doc_uuid"] != board["pcb_doc_uuid"]
    ):
        raise RuntimeError("机械审查期间源工程或主板身份漂移")
    candidate = _apply_candidate(board, plan)
    if plan.get("recommended_outline"):
        candidate["outline"] = plan["recommended_outline"]
    return dict(
        review_mechanical_3d(candidate),
        poses_source="GENERATED_PLAN",
        pcb_doc_uuid=board["pcb_doc_uuid"],
        source_sha256=board["archive_sha256"],
    )


def check_3d(
    source: str | Path,
    *,
    obj_zip: str | Path | None = None,
    use_live_obj: bool = False,
    plan_file: str | Path | None = None,
    max_top_height_mm: float | None = None,
    max_bottom_height_mm: float | None = None,
    enclosure_clearance_mm: float = 0.0,
    min_3d_clearance_mm: float = 0.0,
    plug_margin_mm: float = 2.0,
    keepout_zones: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if type(use_live_obj) is not bool or (use_live_obj and obj_zip is not None):
        raise ValueError("use_live_obj 必须是布尔值，真机采集与指定 OBJ 包互斥")
    if plan_file is not None and (use_live_obj or obj_zip is not None):
        raise ValueError("plan_file 仅用于离线候选布局审查，与 obj_zip / use_live_obj 互斥")
    limits = MechanicalLimits.model_validate(
        dict(
            max_top_height_mm=max_top_height_mm,
            max_bottom_height_mm=max_bottom_height_mm,
            enclosure_clearance_mm=enclosure_clearance_mm,
            min_3d_clearance_mm=min_3d_clearance_mm,
            plug_margin_mm=plug_margin_mm,
            keepout_zones=keepout_zones,
        )
    )
    path = validated_local_project(Path(source)) if use_live_obj else Path(source)
    if path.suffix.lower() not in (".epro2", ".eprj3") or not path.is_file():
        raise ValueError("需要 .epro2 归档或完整本地 .eprj3 工程清单")
    if path.stat().st_size > MAX_ARCHIVE_BYTES:
        raise ValueError("工程文件过大")
    board = read_layout_board(path, include_3d=True)
    poses_source = "SOURCE_ARCHIVE"
    if plan_file is not None:
        board = _apply_plan_poses(board, Path(plan_file))
        poses_source = "PLAN_FILE"
    raw = None
    if use_live_obj:
        if not board["outline_verified"] or not board["components"]:
            raise ValueError("仅为已核实且有器件的主板采集 OBJ")
        raw = _live_scope.capture_obj(validated_local_project(path), board["pcb_doc_uuid"])
        if read_layout_board(path)["archive_sha256"] != board["archive_sha256"]:
            raise ValueError("采集期间本地工程已变化，无法绑定 OBJ")
    elif obj_zip is not None:
        with Path(obj_zip).open("rb") as stream:
            raw = stream.read(OBJ_MAX_BYTES + 1)
    report = review_mechanical_3d(board, obj_zip=raw, limits=limits)
    return dict(
        report,
        poses_source=poses_source,
        plan_file=str(plan_file) if plan_file is not None else None,
        pcb_doc_uuid=board["pcb_doc_uuid"],
        source_sha256=board["archive_sha256"],
        obj_zip_sha256=sha256(raw).hexdigest() if raw is not None else None,
    )
