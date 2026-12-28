"""显示主板真实铜层，独立于试布器是否支持当前板上全部几何。"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from zipfile import BadZipFile

from eda_agent.eda_adapter.host_scope import host_pcbs
from eda_agent.eda_adapter.schematic import SchematicSnapshot
from eda_agent.eda_adapter.schematic_organizer import _load_snapshot
from eda_agent.pcb_organizer.trial_source import copper_profile, stack_issue, stack_names


def stackup(source: Path, snapshot: SchematicSnapshot | None = None) -> dict[str, Any]:
    """工作台传入现成快照。层数为零表示未核实，不能自动代入双层。"""
    try:
        snap = snapshot if snapshot is not None else _load_snapshot(source)
        boards = host_pcbs(snap.documents)
        if len(boards) != 1:
            raise ValueError("没有唯一的主板")
        profile = copper_profile(
            (r.kind, dict(r.data, _record_id=r.local_id))
            for r in boards[0].records
            if r.kind in {"LAYER", "LAYER_PHYS"} and not getattr(r, "deleted", False)
        )
    except (OSError, BadZipFile):
        return dict(layers=[], count=0, detail="铜层未核实，工程文件无法读取")
    except (KeyError, TypeError, ValueError) as exc:
        return dict(layers=[], count=0, detail=f"铜层未核实，{exc}")
    roles = {"TOP": "顶层", "BOTTOM": "底层", "PLANE": "内电层", "SIGNAL": "内信号层"}
    detail = " → ".join(f"{roles.get(role, '内层')}（{code}）" for code, role, _ in profile)
    # https://prodocs.lceda.cn/cn/format/primitives/footprint/layer_phys/
    # 某些归档的材质标注与按文档换算的厚度矛盾，不能把原始值当成成品铜厚。
    if any(raw is not None for _, _, raw in profile):
        values = " / ".join(f"{raw:g}" if raw is not None else "未知" for _, _, raw in profile)
        detail += f"。厚度原值 {values}，单位与成品铜厚待核，未代入线宽计算"
    if issue := stack_issue(profile):
        detail += "。" + issue
    return dict(
        layers=stack_names(profile),
        count=len(profile),
        codes=[code for code, _, _ in profile],
        roles=[role for _, role, _ in profile],
        detail=detail,
    )
