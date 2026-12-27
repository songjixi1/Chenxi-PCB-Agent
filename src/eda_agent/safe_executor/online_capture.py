"""仅列出本人工程，按精确身份从临时副本采集单主板证据。"""

import contracts as c
from eda_agent.eda_adapter import online_project as adapter

from .inspection import Inspection, inspect_capture
from .stage1_ledger import ROOT


def catalog() -> list[dict[str, str]]:
    return [{"id": item["id"], "name": item["name"]} for item in adapter.catalog(ROOT)]


def acquire(uid: str) -> Inspection:
    """实时重查登记，不接收调用方传入的工程路径、账号或脚本。"""
    matches = [item for item in adapter.catalog(ROOT) if item["id"] == uid]
    if len(matches) != 1:
        raise ValueError("请选择当前账号目录中的唯一工程")
    ref = adapter.locate(matches[0])
    files = adapter.fingerprint(ref)
    data = adapter.capture_folder(ROOT, ref, files)
    board = data.board
    pcb = board.get("pcb")
    if (
        data.mode != "HALF_OFFLINE"
        or data.name != ref["name"]
        or not isinstance(pcb, dict)
        or not data.final_archive
    ):
        raise ValueError("工程身份或末次归档缺失")
    options = c.GraphLoadOptions(
        expected_board_uuid=str(board["uuid"]),
        expected_primary_pcb_doc_uuid=pcb["uuid"],
        include_routing_primitives=True,
        include_live_supplement=True,
        max_archive_bytes=64 << 20,
    )
    return inspect_capture(data, str(board["parentProjectUuid"]), options)
