"""案例 A 的分区规划、严格只读布局检查与离线研究多策略沙盒优化。"""

from .constraints import LayoutEvidence
from .layout_board import build_unrouted_layout_graph_from_board
from .layout_bundle import (
    LayoutBundle,
    LayoutEvidenceDocument,
    load_layout_bundle,
    write_layout_bundle,
)
from .layout_quality import LayoutQualityGate, LayoutQualityMetrics
from .layout_request import LayoutRequest, parse_layout_request
from .layout_service import LayoutPlanOutcome, plan_layout, plan_layout_from_bundle
from .optimizer import LayoutPlan, optimize_layout
from .planner import OrganizeOptions, build_pcb_organize_plan
from .sandbox import (
    DEFAULT_STRATEGIES,
    HypothesisResult,
    LayoutMetrics,
    LayoutStrategy,
    MoveRecord,
    Pose,
    SafetyDisclosure,
    SandboxCandidate,
    SandboxWorkspace,
)

__all__ = [
    "DEFAULT_STRATEGIES",
    "HypothesisResult",
    "LayoutBundle",
    "LayoutEvidence",
    "LayoutEvidenceDocument",
    "LayoutMetrics",
    "LayoutPlan",
    "LayoutPlanOutcome",
    "LayoutQualityGate",
    "LayoutQualityMetrics",
    "LayoutRequest",
    "LayoutStrategy",
    "MoveRecord",
    "OrganizeOptions",
    "Pose",
    "SafetyDisclosure",
    "SandboxCandidate",
    "SandboxWorkspace",
    "build_pcb_organize_plan",
    "build_unrouted_layout_graph_from_board",
    "load_layout_bundle",
    "optimize_layout",
    "parse_layout_request",
    "plan_layout",
    "plan_layout_from_bundle",
    "write_layout_bundle",
]
