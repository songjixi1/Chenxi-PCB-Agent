"""母版库到原生实例化计划的离线通道。发布计划不授予写工程的权限。"""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from eda_agent.eco_planner.additions import EcoBinding, review_addition
from eda_agent.eda_adapter.board_ingest import extract_generic_board_from_snapshot
from eda_agent.eda_adapter.cbb_instantiate import instantiate_cbb_from_master
from eda_agent.eda_adapter.cbb_live import LivePcbComponentState
from eda_agent.eda_adapter.cbb_sch_layout import plan_cbb_schematic_placements
from eda_agent.eda_adapter.records import Document
from eda_agent.eda_adapter.schematic import inspect_export
from eda_agent.historical_assets.module_check import digest
from eda_agent.historical_assets.module_review import apply_gaps, review_summary
from eda_agent.pcb_organizer.generic_board import world_bbox

from . import lab_approval
from .cbb_executor import CbbInstancePlanItem, CbbInstantiationPlan
from .cbb_scope import HOST, cbb_expected, host_power_review, verify_instance_review
from .historical_source import _meta, host_pcbs
from .materials import selection
from .standalone import load_master_package

Box = tuple[float, float, float, float]


@dataclass(frozen=True, slots=True)
class HostBaseline:
    """只读接收归档的主板基线。坐标为板上绝对 mil。"""

    archive_path: str
    archive_sha256: str
    outline: Box
    components: tuple[LivePcbComponentState, ...]
    bboxes: dict[str, tuple[float, ...]]


def _number(value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("板框、位姿和坐标必须是有限数值")
    return float(value)


def _outline_spec(path: Any) -> tuple[list[tuple[float, float]], float]:
    if not isinstance(path, (list, tuple)) or not path:
        raise ValueError("板框路径缺失")
    if path[0] == "R":
        if len(path) not in (5, 6, 7) or (len(path) >= 6 and _number(path[5]) != 0):
            raise ValueError("矩形板框参数或旋转无效")
        radius = _number(path[6]) if len(path) == 7 else 0.0
        x, y, w, h = map(_number, path[1:5])
        if w <= 0 or h <= 0 or not 0 <= radius <= min(w, h) / 2:
            raise ValueError("矩形板框尺寸无效")
        right, bottom = _number(x + w), _number(y - h)
        return [(x, y), (right, y), (right, bottom), (x, bottom)], radius
    values = [_number(n) for n in path if n != "L"]
    points = list(zip(values[::2], values[1::2], strict=True))
    if points and points[0] == points[-1]:
        points.pop()
    return points, 0.0


def _rectangle_spec(pcb: Document) -> tuple[Box, float]:
    """仅接受可证明的单一正交矩形。不得用器件分布或凹板包围框假冒板框。"""
    edges: list[tuple[tuple[float, float], tuple[float, float]]] = []
    radius = shape_radius = 0.0
    shape = None
    for row in pcb.records:
        d = row.data
        if row.kind == "BOARD":
            contours = d.get("path")
            if shape is not None or not isinstance(contours, (list, tuple)) or len(contours) != 1:
                raise ValueError("宿主板形不唯一或包含内切槽")
            shape, shape_radius = _outline_spec(contours[0])
            continue
        if d.get("layerId", d.get("layer")) != 11 and d.get("polyType") != "BOARD_OUTLINE":
            continue
        if row.kind == "LINE":
            edges.append(
                (
                    (_number(d["startX"]), _number(d["startY"])),
                    (_number(d["endX"]), _number(d["endY"])),
                )
            )
        elif row.kind == "POLY":
            points, radius = _outline_spec(d["path"])
            if len(points) != 4:
                raise ValueError("板框多边形应有四个顶点")
            edges.extend(zip(points, points[1:] + points[:1], strict=True))
        elif row.kind not in ("LAYER", "LAYER_PHYS"):
            raise ValueError("宿主板框包含暂不支持的边界")
    if len(edges) != 4:
        raise ValueError("需要明确的矩形宿主板框")
    xs, ys = zip(*(p for edge in edges for p in edge), strict=True)
    a, b, c, d_y = min(xs), min(ys), max(xs), max(ys)
    corners = [(a, b), (c, b), (c, d_y), (a, d_y)]
    sides = {frozenset((corners[i - 1], corner)) for i, corner in enumerate(corners)}
    if a >= c or b >= d_y or {frozenset(e) for e in edges} != sides:
        raise ValueError("宿主板框无法证明为完整矩形")
    if shape is not None and (
        shape_radius != radius
        or len(shape) != 4
        or {frozenset((shape[i - 1], point)) for i, point in enumerate(shape)} != sides
    ):
        raise ValueError("宿主板形与板框不一致")
    return (a, b, c, d_y), radius


def _rectangle(pcb: Document) -> Box:
    """写回宿主只允许尖角矩形。"""
    bounds, radius = _rectangle_spec(pcb)
    if radius:
        raise ValueError("写回暂不支持圆角宿主板框")
    return bounds


def read_host_baseline(archive_path: Path) -> HostBaseline:
    """从独立归档解析唯一宿主，拒绝按元件数猜测或用默认封装占位。"""
    path = archive_path.absolute()
    if path.resolve(strict=True) != path:
        raise ValueError("拒绝重定向宿主路径")
    snap = inspect_export(path.read_bytes(), max_bytes=64 << 20)
    pcbs = host_pcbs(snap.documents)
    if len(pcbs) != 1 or _meta(pcbs[0]).get("parent") != "":
        raise ValueError("宿主主板不唯一或归属不明")
    pcb = pcbs[0]
    board = extract_generic_board_from_snapshot(
        snap, archive_sha256=snap.archive_sha256, target_pcb_uuid=pcb.uuid
    )
    records = {r.local_id: r.data for r in pcb.records if r.kind == "COMPONENT"}
    states = []
    boxes: dict[str, tuple[float, ...]] = {}
    for part in board["components"]:
        pid, uid = part["pid"], part["uid"]
        raw = records[pid]
        locked = raw.get("locked")
        if (
            uid in boxes
            or not uid
            or not part["pin_nets"]
            or not part["fp_verified"]
            or type(locked) is not bool
            or raw.get("layerId") not in (1, 2)
        ):
            raise ValueError("非空宿主基线缺少唯一身份、网络、锁或封装证据")
        x, y = _number(raw["x"]), _number(raw["y"])
        angle = _number(raw.get("angle", raw.get("rotation")))
        local = part["bbox"]
        if part["layer"] == 2:
            local = [local[0], -local[3], local[2], -local[1]]
        boxes[uid] = world_bbox(local, x, y, angle)
        states.append(
            LivePcbComponentState(
                uid,
                pid,
                part["des"],
                part["dev_name"],
                x,
                y,
                part["layer"],
                angle,
                part["pin_nets"],
                locked,
            )
        )
    if len(states) != len(records):
        raise ValueError("宿主副本缺少既有器件")
    return HostBaseline(str(path), snap.archive_sha256, _rectangle(pcb), tuple(states), boxes)


def _check_geometry(
    items: Sequence[CbbInstancePlanItem], outline: Box, host: HostBaseline | None
) -> None:
    obstacles = list(host.bboxes.items()) if host else []
    for item in items:
        current = []
        for m in item.members:
            box = tuple(_number(n) for n in m["target_bbox_mil"])
            name = f"{item.instance_id}/{m['source_designator']}"
            if not (
                outline[0] <= box[0] < box[2] <= outline[2]
                and outline[1] <= box[1] < box[3] <= outline[3]
            ):
                raise ValueError(f"{name} 旋转后封装越出板框")
            for other, bounds in obstacles:
                if (
                    box[0] < bounds[2]
                    and box[2] > bounds[0]
                    and box[1] < bounds[3]
                    and box[3] > bounds[1]
                ):
                    raise ValueError(f"{name} 与 {other} 封装重叠")
            current.append((name, box))
        # 不将母版内部既有的装配层包围框交叠误判为两个实例碰撞。
        obstacles.extend(current)


def _check_nets(
    items: Sequence[CbbInstancePlanItem], classes: dict[str, list[str]], host: HostBaseline | None
) -> None:
    used = set(classes)
    if host:
        used.update(net for p in host.components for net in p.pin_nets.values() if net)
    for item in items:
        conflict = used.intersection(item.private_nets)
        if conflict:
            raise ValueError(f"{item.instance_id} 发生内部私网冲突 {sorted(conflict)}")
        used.update(item.private_nets)
    for name, roles in classes.items():
        if len(roles) > 1 and (len(set(roles)) != 1 or roles[0] not in {"POWER", "GROUND"}):
            raise ValueError(f"端口映射冲突，禁止不同电源类型或独立信号共用 {name}")


def plan_standalone_instantiation(
    *,
    library_root: Path,
    instances_spec: Sequence[dict[str, Any]],
    output_dir: Path,
    plan_id: str,
    receiver_friendly_name: str,
    board_width_mil: float | None = None,
    board_height_mil: float | None = None,
    host_baseline: HostBaseline | Path | None = None,
    host_connections: dict[str, str] | None = None,
    local_path: Path | None = None,
    local_mode: str = "",
    label: str = "脱源母版实例化",
    description: str = "",
    arrange_silkscreen: bool = True,
    auto_schematic_layout: bool = False,
    require_complete: bool = False,
) -> CbbInstantiationPlan:
    """全量预检后一次发布实例目录。无本地路径时走独立真人审批的在线接收。"""
    out = output_dir.absolute()
    if (
        out.resolve() != out
        or out.exists()
        or out.is_symlink()
        or out.is_relative_to(library_root.resolve() / "standalone_modules")
    ):
        raise ValueError("实例目录必须为未占用、未重定向且独立于母版的目录")
    if not instances_spec or not plan_id.strip() or not receiver_friendly_name.strip():
        raise ValueError("实例、计划身份或接收工程名为空")
    if local_path is None:
        if local_mode not in ("", "ONLINE"):
            raise ValueError("本地模式必须绑定本地实验或副本路径")
        local_mode = ""
    elif local_mode not in ("HALF_OFFLINE", "OFFLINE") or not local_path.is_absolute():
        raise ValueError("仅限明确的本地模式与绝对工程路径")
    else:
        if local_path.stem != receiver_friendly_name:
            raise ValueError("接收工程名和本地路径不符")
        lab_approval.local_parent(local_path, copy=host_baseline is not None)
        if out.is_relative_to(local_path.parent.parent):
            raise ValueError("派生归档不得占用接收工程目录")
    host = None
    if host_baseline is not None:
        host = read_host_baseline(
            host_baseline if isinstance(host_baseline, Path) else Path(host_baseline.archive_path)
        )
        if isinstance(host_baseline, HostBaseline) and host != host_baseline:
            raise ValueError("宿主归档与给定基线不一致")
        if not host.components:
            raise ValueError("非空宿主必须有既有器件，不能将空工程作为副本基线")
        outline = host.outline
        width, height = outline[2] - outline[0], outline[3] - outline[1]
        if (board_width_mil is not None or board_height_mil is not None) and (
            board_width_mil,
            board_height_mil,
        ) != (width, height):
            raise ValueError("宿主板框与给定尺寸不一致")
    else:
        width, height = round(_number(board_width_mil), 4), round(_number(board_height_mil), 4)
        if width <= 0 or height <= 0:
            raise ValueError("目标板框尺寸应为正")
        outline = (0.0, 0.0, width, height)
    items = []
    archives: dict[str, bytes] = {}
    seen = {HOST}
    refs = {c.designator.casefold() for c in host.components} if host else set()
    masters: dict[tuple[str, int], tuple[bytes, dict[str, Any]]] = {}
    reviews: dict[tuple[str, int], dict[str, Any]] = {}
    checks: dict[str, dict[str, Any]] = {}
    if type(require_complete) is not bool:
        raise ValueError("完整功能要求必须为布尔值")
    classes: dict[str, list[str]] = defaultdict(list)
    fixed: dict[str, tuple[float, float]] = {}
    eco_counts: Counter[str] = Counter()
    if any(spec.get("eco") is not None for spec in instances_spec):
        if not host or any(spec.get("eco") is None for spec in instances_spec):
            raise ValueError("补件须独立成单并指定非空宿主")
        from .historical_source import read_layout_board

        board = read_layout_board(Path(host.archive_path))
        if board["archive_sha256"] != host.archive_sha256:
            raise ValueError("宿主归档摘要漂移")
        eco_counts.update(p["net"] for c in board["components"] for p in c["pads"] if p["net"])
    for spec in instances_spec:
        iid = spec["instance_id"]
        if not isinstance(iid, str) or iid.casefold() in seen:
            raise ValueError("实例 ID 重复或占用宿主保留名")
        seen.add(iid.casefold())
        key = (spec["module_id"], spec["revision"])
        if type(key[1]) is not int or not isinstance(key[0], str):
            raise ValueError("必须明确指定母版及版本")
        if key not in masters:
            reviews[key] = {}
            masters[key] = load_master_package(library_root, *key, review=reviews[key])
        raw, card = masters[key]
        materials = {}
        requested = spec.get("material_bindings") or {}
        changes = spec.get("value_overrides") or {}
        if not isinstance(requested, dict) or not requested.keys() <= changes.keys():
            raise ValueError("物料绑定必须对应改值位号")
        for ref, code in requested.items():
            source = next((c for c in card["components"] if c["designator"] == ref), None)
            if not source or len(changes[ref]) != 2:
                raise ValueError("待选型器件或改值对不完整")
            grounds = {p["name"] for p in card["ports"] if p["net_class"] == "GROUND"}
            materials[ref] = selection(code, changes[ref][1], source["pin_nets"], grounds)
        report = reviews[key]
        check = review_summary(report)
        check.update(card_digest=card["card_digest"], anchor_uid=report["anchor_uid"])
        if spec.get("value_overrides"):
            check = apply_gaps(check, [*check["source_gaps"], "value_overrides"])
        if require_complete and not check["complete_for_reuse"]:
            reasons = [check["status"], *check["blocking_missing_codes"], *check["source_gaps"]]
            raise ValueError(f"实例 {iid} 不满足完整功能复用，需复核 " + "、".join(reasons))
        if spec.get("eco") is not None and host:
            declaration = EcoBinding.model_validate(spec["eco"])
            addition = review_addition(card, spec, declaration, host.archive_sha256, eco_counts)
            if declaration.review_digest != digest(addition):
                raise ValueError("补件核验摘要已变化，须重新分析")
            check["eco"] = addition
            check["review_digest"] = declaration.review_digest
        target = spec.get("target_designator")
        derived = check.get("eco", {}).get("cbb_designator")
        if derived is not None:
            if derived.casefold() in refs:
                raise ValueError("派生 CBB 位号与宿主或其他实例冲突")
            refs.add(derived.casefold())
        if target is not None:
            if not isinstance(target, str) or target.casefold() in refs:
                raise ValueError("目标位号与宿主或其他实例冲突")
            refs.add(target.casefold())
            check["target_designator"] = target
        if spec.get("value_overrides"):
            check["value_overrides"] = {k: list(v) for k, v in spec["value_overrides"].items()}
        if materials:
            check["material_bindings"] = materials
        checks[iid] = check
        x, y = (round(_number(spec[k]), 4) for k in ("pcb_anchor_x_mil", "pcb_anchor_y_mil"))
        xy = spec.get("schematic_xy")
        if xy is not None:
            sx, sy = map(_number, xy)
            fixed[iid] = sx, sy
        elif not auto_schematic_layout and any(
            spec.get(k) is not None for k in ("schematic_x_10mil", "schematic_y_10mil")
        ):
            sx, sy = (
                round(_number(spec.get(k)), 4) for k in ("schematic_x_10mil", "schematic_y_10mil")
            )
            fixed[iid] = sx, sy
        else:
            sx = sy = 0.0
        rotation = _number(spec.get("group_rotation_deg", 0.0))
        instance = instantiate_cbb_from_master(
            raw,
            card,
            instance_id=iid,
            port_net_map=spec["port_net_map"],
            pcb_anchor_x_mil=x,
            pcb_anchor_y_mil=y,
            group_rotation_deg=rotation,
            value_overrides=spec.get("value_overrides"),
            materials=materials,
            target_designator=derived or target,
        )
        # 归档成员保留派生位号，宿主同步和重开严格匹配另行声明的最终位号。
        members = instance.members
        if derived is not None:
            members = tuple(dict(m, target_designator=target) for m in members)
        filename = instance.cbb_name + ".epro2"
        if filename in archives:
            raise ValueError("派生文档身份冲突")
        archives[filename] = instance.archive_bytes
        shared = []
        for p in card["ports"]:
            name = instance.net_renames[p["name"]]
            classes[name].append(p["net_class"])
            if p["net_class"] in ("POWER", "GROUND"):
                shared.append(name)
        items.append(
            CbbInstancePlanItem(
                instance_id=iid,
                cbb_name=instance.cbb_name,
                archive_path=str(out / filename),
                archive_sha256=instance.archive_sha256,
                schematic_x_10mil=sx,
                schematic_y_10mil=sy,
                pcb_anchor_x_mil=x,
                pcb_anchor_y_mil=y,
                net_renames=instance.net_renames,
                shared_power_nets=tuple(sorted(shared)),
                members=members,
                group_rotation_deg=rotation,
                module_id=key[0],
                revision=key[1],
                master_cbb_sha256=card["master_cbb_sha256"],
                private_nets=instance.private_nets,
            )
        )
        verify_instance_review(items[-1], instance.archive_bytes, check, require_complete)
    pages: tuple[str, ...] = ("P1",)
    if host or len(fixed) < len(items):
        names = {i.instance_id: masters[i.module_id, i.revision][1]["name"] for i in items}
        layout = plan_cbb_schematic_placements(
            {item.instance_id: archives[Path(item.archive_path).name] for item in items},
            fixed=fixed,
            template=Path(host.archive_path) if host else None,
            protect_existing=bool(host),
            groups={
                s["instance_id"]: s.get("group") or names[s["instance_id"]] for s in instances_spec
            },
            names=names,
            ports={s["instance_id"]: s["port_net_map"] for s in instances_spec},
            overrides={s["instance_id"]: s.get("value_overrides") or {} for s in instances_spec},
        )
        if layout.overflow_warning:
            raise ValueError(layout.overflow_warning)
        if host and layout.overlap_count:
            raise ValueError("新增模块原理图位置重叠")
        pages = tuple(dict.fromkeys(p.page_name for p in layout.placements))
        anchors = {p.instance_id: p for p in layout.placements}
        items = [
            replace(
                item,
                schematic_x_10mil=anchors[item.instance_id].schematic_x,
                schematic_y_10mil=anchors[item.instance_id].schematic_y,
                page_name=anchors[item.instance_id].page_name,
                schematic_frame_box=anchors[item.instance_id].frame_box,
                schematic_title=anchors[item.instance_id].title_text,
                schematic_summary=anchors[item.instance_id].summary_text,
            )
            for item in items
        ]
    _check_nets(items, classes, host)
    for net, role in (host_connections or {}).items():
        if net not in classes or set(classes[net]) != {role}:
            raise ValueError("宿主接入网络与母版端口类型冲突或未使用")
    _check_geometry(items, outline, host)
    plan = CbbInstantiationPlan(
        plan_id=plan_id,
        label=label,
        receiver_friendly_name=receiver_friendly_name,
        description=description,
        instances=tuple(items),
        schematic_pages=pages,
        board_width_mil=width,
        board_height_mil=height,
        standalone=True,
        local_mode=local_mode,
        local_path=str(local_path or ""),
        arrange_silkscreen=arrange_silkscreen,
        preexisting_components=host.components if host else (),
        host_bboxes=host.bboxes if host else {},
        host_archive_path=host.archive_path if host else "",
        host_archive_sha256=host.archive_sha256 if host else "",
        host_connections=dict(host_connections or {}),
    )
    cbb_expected(plan)
    plan = replace(
        plan,
        reuse_review={
            "require_complete": require_complete,
            "instances": checks,
            "host_power": host_power_review(plan),
            "electrical_compatibility": "UNKNOWN",
        },
    )
    from .cbb_presign import audit_sources

    plan.reuse_review["presign"] = audit_sources(plan, archives)
    payload = {
        **plan.canonical_payload(),
        "plan_digest": plan.digest(),
        "instances": [{**i.canonical_dict(), "archive_path": i.archive_path} for i in items],
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent, prefix=".instances-") as folder:
        stage = Path(folder)
        for name, content in archives.items():
            (stage / name).write_bytes(content)
        (stage / "cbb_instantiation_plan.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        if out.resolve() != out or out.exists() or out.is_symlink():
            raise ValueError("派生期间输出目录被占用或重定向")
        stage.rename(out)
    return plan
