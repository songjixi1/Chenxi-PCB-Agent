"""用非对称封装核对母版和布局入口的坐标系，不依赖本地工程或历史库。"""

from copy import deepcopy
from typing import Any

import pytest

from eda_agent.pcb_organizer.generic_board import layout_geometry
from eda_agent.pcb_organizer.history_match import _package_geometry


@pytest.fixture
def raw() -> dict[str, Any]:
    return dict(
        side="Bottom",
        local_mirror_pending=True,
        des="J1",
        bbox=[-2, -11, 9, 5],
        body_bbox=[-1, -10, 8, 5],
        pad_bbox=[-1, -3, 7, 4],
        holes=[dict(x=1, y=-7, hole_w=1, hole_h=2, pad_angle=45)],
        pin_nets={"1": "A", "2": "B"},
        pads=[
            dict(num="1", net="A", x=1, y=3, pad_angle=30),
            dict(num="2", net="B", x=5, y=-1, pad_angle=90),
        ],
    )


@pytest.mark.parametrize("side", ["Top", "Bottom"])
def test_raw_master_and_projected_connector_use_same_package_coordinates(
    raw: dict[str, Any], side: str
) -> None:
    master = dict(raw, side=side, local_mirror_pending=side == "Bottom")
    target = layout_geometry({"components": [raw]})["components"][0]
    target.update(des="J48", pin_nets={"1": "X", "2": "Y"})
    for pad in target["pads"]:
        pad["net"] = target["pin_nets"][pad["num"]]
    before = deepcopy((master, target))
    assert _package_geometry(master) == _package_geometry(target)
    assert (master, target) == before


@pytest.mark.parametrize("change", ["封装镜像", "脚号互换", "槽孔偏移", "焊盘角度"])
def test_real_package_changes_remain_visible_after_projection(
    raw: dict[str, Any], change: str
) -> None:
    target = layout_geometry({"components": [raw]})["components"][0]
    if change == "封装镜像":
        # 这次目标的原始封装本身就是镜像，不能当作布局入口的显示变换。
        target["local_mirror_pending"] = True
    elif change == "脚号互换":
        for pad, number in zip(target["pads"], ("2", "1"), strict=True):
            pad.update(num=number, net=target["pin_nets"][number])
    elif change == "槽孔偏移":
        target["holes"][0]["y"] += 1
    else:
        target["pads"][0]["pad_angle"] += 90
    assert _package_geometry(raw) != _package_geometry(target)


def test_contradictory_top_side_mirror_flag_is_not_trusted(raw: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="板面"):
        _package_geometry(dict(raw, side="Top"))
