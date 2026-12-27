"""案例 A 的离线预检。仅核实源计划，不签发审批、不绑定副本、不执行操作。"""

from collections.abc import Mapping

from eda_agent.eda_adapter.routing import board_outline, prohibited_boxes
from eda_agent.eda_adapter.schematic import inspect_export, inspect_schematic

from .archive_inventory import _collect
from .geometry import FootprintBounds, check_geometry
from .guards import check_host
from .move_digest import MoveScope, move_digest
from .move_preflight import LiveState, Move, check_moves


def check_archive_moves(
    payload: bytes,
    *,
    max_bytes: int,
    expected_sha256: str,
    scope: MoveScope,
    project: str,
    board: str,
    primary: str,
    kind: str,
    version: str,
    current: Mapping[str, LiveState],
    planned: tuple[Move, ...],
    bounds: Mapping[str, FootprintBounds],
    clearance_mil: float,
    exported: bool = False,
    effective: Mapping[str, str] | None = None,
) -> str:
    """结合归档、独立读回与原计划核对操作展开，成功时仅返回源计划摘要。"""
    digest = move_digest(scope)
    versions = dict(scope.document_versions)
    check_host(
        project=scope.project,
        board=scope.board,
        primary=scope.host_pcb,
        actual_project=project,
        actual_board=board,
        document=primary,
        kind=kind,
        version=version,
        expected_version=versions[scope.host_pcb],
    )
    reader = inspect_export if exported else inspect_schematic
    snapshot = reader(payload, max_bytes=max_bytes)
    if snapshot.archive_sha256 != expected_sha256:
        raise ValueError("归档基线不符")
    observed = {doc.uuid: doc.version for doc in snapshot.documents}
    if observed != versions:
        raise ValueError("DOCUMENT_VERSION_CONFLICT")
    inventory, host = _collect(
        snapshot,
        project=project,
        board=board,
        primary=primary,
        version=version,
        current=current,
        effective=effective,
    )
    placements = {part.uid: part.state.placement for part in inventory.members}
    identities = {part.uid: (part.primitive, part.footprint) for part in inventory.members}
    if any(
        identities.get(step.move.uid) != (step.primitive_id, step.footprint_id)
        for step in scope.steps
    ):
        raise ValueError("移动操作的封装身份不符")
    ops = tuple(step.move for step in scope.steps)
    check_geometry(
        outline=board_outline(host),
        prohibited=prohibited_boxes(host),
        bounds=bounds,
        placements=placements,
        moves=ops,
        clearance_mil=clearance_mil,
    )
    check_moves(
        entities=frozenset(placements),
        current=current,
        planned=planned,
        operation_moves=ops,
        untouched=scope.protected,
        board_bounds_verified=True,
        clearance_verified=True,
    )
    # 当前预检使用归档构图基线，版本与设计内容分别核对，禁止拿新的文件哈希代替原计划摘要。
    if scope.graph_digest != inventory.graph_digest:
        raise ValueError("设计内容与计划基线不符")
    return digest
