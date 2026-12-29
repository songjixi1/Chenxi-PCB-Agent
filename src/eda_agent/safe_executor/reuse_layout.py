"""在同一份已派生的图板映射上选择和调整相对布局，不再派生物料和网络。"""

from __future__ import annotations

import math

from eda_agent.pcb_organizer.generic_board import rot_pt

from .local_skill import Row

_FRAME = {"source_anchor", "pcb_anchor_x_mil", "pcb_anchor_y_mil", "group_rotation_deg"}
_GROUP = _FRAME | {"members", "prefix", "reuse_run"}


def _number(field: str, value: object) -> float:
    if not isinstance(value, (float, int)) or isinstance(value, bool) or not math.isfinite(value):
        raise ValueError(f"{field} 必须是有限数值")
    return float(value)


def _targets(
    channel: Row, adjustment: Row, mapping: Row, explicit: Row, parts: Row, *, auto_fit: bool
) -> Row:
    from .local_live_ops import _normalize_pose_spec

    source = channel["source_poses"]
    stored = channel["target_poses"]
    anchor = adjustment.get("source_anchor", channel["source_anchor"])
    if not isinstance(anchor, str) or anchor not in source:
        raise ValueError(f"source_anchor 须为来源位号，可选 {sorted(source)}")
    angle = _number(
        "group_rotation_deg",
        adjustment.get("group_rotation_deg", channel.get("group_rotation_deg", 0)),
    )
    point = stored.get(channel["source_to_target"][anchor])
    if "pcb_anchor_x_mil" in adjustment or "pcb_anchor_y_mil" in adjustment:
        point = [_number(k, adjustment.get(k)) for k in ("pcb_anchor_x_mil", "pcb_anchor_y_mil")]
    ax, ay = source[anchor][:2]
    if not point and auto_fit:
        point = [ax, ay]
    targets: Row = {}
    for old, des in mapping.items():
        if des in explicit:
            # 单独指定的器件按普通 place 口径解释，其他成员仍继承来源相对位置。
            x, y, a, layer = _normalize_pose_spec(explicit[des], parts[des])
            if layer not in (1, 2) or not all(math.isfinite(v) for v in (x, y, a)):
                raise ValueError(f"{des} 的坐标和角度需为有限数，板面须为顶面或底面")
            targets[des] = [round(x, 3), round(y, 3), round(a, 3) % 360, layer]
        elif not _FRAME.intersection(adjustment) and des in stored:
            targets[des] = stored[des]
        else:
            if not point:
                raise ValueError(
                    f"{channel['prefix']} 未指定位置，可用 auto_fit 试排，或在 place 补 pcb_anchor_x_mil 和 "
                    "pcb_anchor_y_mil，或用 poses 指定单件位置即可"
                )
            px, py, a, layer = source[old]
            dx, dy = rot_pt(px - ax, py - ay, angle)
            targets[des] = [
                round(point[0] + dx, 3),
                round(point[1] + dy, 3),
                round(a + angle, 3) % 360,
                layer,
            ]
    return dict(
        prefix=channel["prefix"],
        source_anchor=anchor,
        group_rotation_deg=angle,
        fixed_anchor="pcb_anchor_x_mil" in adjustment,
        fixed_rotation="group_rotation_deg" in adjustment,
        source_to_target=mapping,
        source_poses={ref: source[ref] for ref in mapping},
        target_poses=targets,
        inherited_targets=sorted(targets.keys() - explicit.keys()),
        overridden_targets=sorted(targets.keys() & explicit.keys()),
    )


def placement_groups(data: Row, records: dict[str, Row], parts: Row) -> dict[str, list[Row]]:
    """多组按派生记录与前缀定位。选择分组时，未选且未显式挪动的器件原地保留。"""
    explicit = data.get("poses", {})
    if not isinstance(explicit, dict):
        raise ValueError("poses 应为目标位号到位姿的映射")
    channels: list[tuple[str, Row]] = []
    known: set[str] = set()
    for key, reuse in records.items():
        layout = reuse.get("layout_evidence") or {}
        if layout.get("status") not in ("READY", "NO_TARGET", "PARTIAL") or not layout.get(
            "channels"
        ):
            raise ValueError(f"{key} 布局来源不完整，请核对：{layout.get('missing')}")
        for ch in layout["channels"]:
            mapping = ch["source_to_target"]
            refs = set(mapping.values())
            if (
                not mapping
                or len(refs) != len(mapping)
                or set(mapping) != set(ch["source_poses"])
                or set(ch["target_poses"]) not in (set(), refs)
                or (layout["status"] == "READY" and not ch["target_poses"])
            ):
                raise ValueError("来源和目标器件无法一一对应")
            if duplicate := known & refs:
                raise ValueError(f"多个历史模块重复指定了 {sorted(duplicate)} 的位姿")
            if absent := refs - parts.keys():
                raise ValueError(f"当前 PCB 缺少 {sorted(absent)}，请先完成接网并同步")
            known.update(refs)
            channels.append((key, ch))

    top = {k: data[k] for k in _GROUP - {"reuse_run"} if k in data}
    if top and "channels" in data:
        raise ValueError("整体位置和分组位置不能同时指定，请把布局参数放入各通道")
    edits = data.get("channels", [top] if top else None)
    selected: dict[int, list[Row]] = {}
    if edits is None and "channels" not in data:
        selected = {i: [{}] for i in range(len(channels))}
    else:
        if not isinstance(edits, list) or not edits:
            raise ValueError("channels 应为非空的布局分组列表")
        for edit in edits:
            if not isinstance(edit, dict) or edit.keys() - _GROUP:
                raise ValueError(
                    "place 的 channels 只指定记录、前缀、成员、锚点和旋转，poses 放在顶层"
                )
            found = [
                i
                for i, (key, ch) in enumerate(channels)
                if edit.get("reuse_run", key) == key
                and edit.get("prefix", ch["prefix"]) == ch["prefix"]
            ]
            if len(found) != 1:
                raise ValueError("请用 prefix 或 reuse_run 唯一指定要调整的历史通道")
            selected.setdefault(found[0], []).append(edit)

    result: dict[str, list[Row]] = {key: [] for key in records}
    for i, (key, ch) in enumerate(channels):
        mapping = ch["source_to_target"]
        refs = set(mapping.values())
        remaining = refs.copy()
        groups: list[tuple[Row, Row]] = []
        for edit in selected.get(i, []):
            members = edit.get("members", sorted(refs))
            if (
                not isinstance(members, list)
                or not members
                or not all(isinstance(x, str) for x in members)
                or len(set(members)) != len(members)
                or not set(members) <= refs
            ):
                raise ValueError(f"members 须为不重复的目标位号，可选 {sorted(refs)}")
            if overlap := set(members) - remaining:
                raise ValueError(f"多个布局分组重复选择目标 {sorted(overlap)}")
            remaining.difference_update(members)
            groups.append((edit, {src: d for src, d in mapping.items() if d in members}))
        # 未被分组覆盖的显式位姿仍要核实对应实板物料、脚网、封装及重开结果。
        other = {src: d for src, d in mapping.items() if d in remaining and d in explicit}
        if other:
            if not groups:
                groups.append(({}, {}))
            groups[0][1].update(other)
        for edit, subset in groups:
            result[key].append(
                _targets(ch, edit, subset, explicit, parts, auto_fit=data.get("auto_fit") is True)
            )
    return result
