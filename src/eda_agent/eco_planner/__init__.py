"""ECO 规划引擎（契约层）：只读复用 Codex eco_engine 内核，输出完整六要素 ECOPlan。"""

from .electrical import (
    ComponentOperatingCondition,
    ElectricalMarginCheck,
    MarginStatus,
    ParsedEngineeringValue,
    evaluate_electrical_margin,
    parse_engineering_value,
)
from .intent_parser import ParsedValueEdit, StructuredEcoIntent, parse_eco_intent
from .planner import (
    EcoPlanningOptions,
    EcoPlanningResult,
    build_eco_plan,
    compute_eco_intent_digest,
)

__all__ = [
    "ComponentOperatingCondition",
    "EcoPlanningOptions",
    "EcoPlanningResult",
    "ElectricalMarginCheck",
    "MarginStatus",
    "ParsedEngineeringValue",
    "ParsedValueEdit",
    "StructuredEcoIntent",
    "build_eco_plan",
    "compute_eco_intent_digest",
    "evaluate_electrical_margin",
    "parse_eco_intent",
    "parse_engineering_value",
]
