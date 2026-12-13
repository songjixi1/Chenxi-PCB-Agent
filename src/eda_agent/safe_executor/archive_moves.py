"""案例 A 的离线预检。仅核实源计划，不签发审批、不绑定副本、不执行操作。"""

from collections.abc import Mapping

from eda_agent.eda_adapter.pcb import read_host_pcb
from eda_agent.eda_adapter.routing import board_outline, inspect_routing
from eda_agent.eda_adapter.schematic import inspect_schematic

from .geometry import FootprintBounds, check_geometry
from .guards import check_host
from .move_digest import MoveScope, move_digest
from .move_preflight import LiveState, Move, Placement, check_moves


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
    snapshot = inspect_schematic(payload, max_bytes=max_bytes)
    if snapshot.archive_sha256 != expected_sha256:
        raise ValueError("归档基线不符")
    observed = {doc.uuid: doc.version for doc in snapshot.documents}
    if observed != versions:
        raise ValueError("DOCUMENT_VERSION_CONFLICT")
    host = read_host_pcb(snapshot, board=board, primary_pcb=primary, expected_version=version)
    if host.findings:
        raise ValueError("宿主板元件证据不完整")
    routing = inspect_routing(host)
    if routing.findings:
        raise ValueError("布线证据不完整")
    # 当前仅支持整板未布线。未逐件核实连通性前，不按网名推断目标与走线无关。
    if routing.tracks or routing.vias:
        raise ValueError("宿主板存在走线或过孔")
    placements: dict[str, Placement] = {}
    identities: dict[str, tuple[str, str]] = {}
    for part in host.components:
        if not part.uid or not part.side or not part.footprint or not part.designator:
            raise ValueError("封装身份不完整")
        state = current.get(part.uid)
        origin = Placement(part.x_mil, part.y_mil, part.side, part.angle)
        if (
            state is None
            or not state.placement.valid()
            or state.placement != origin
            or state.locked is not part.locked
            or state.routed is not False
        ):
            raise ValueError("归档与读回不一致或证据不足")
        placements[part.uid] = origin
        identities[part.uid] = (part.source.local_id, part.footprint)
    if any(
        identities.get(step.move.uid) != (step.primitive_id, step.footprint_id)
        for step in scope.steps
    ):
        raise ValueError("移动操作的封装身份不符")
    ops = tuple(step.move for step in scope.steps)
    check_geometry(
        outline=board_outline(host),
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
    if scope.graph_digest != snapshot.design_digest:
        raise ValueError("设计内容与计划基线不符")
    return digest
