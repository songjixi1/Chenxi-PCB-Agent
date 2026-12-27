"""通用功能模块识别引擎（内部使用 NetworkX，跨模块仅经契约输出 ModulePartitionResult）。"""

from .analysis import (
    AmbiguityAnalysisItem,
    AnchorCouplingPath,
    CandidateModuleEvidence,
    FamilyCouplingTrace,
    LocalWireRelation,
    ModuleFamilySummary,
    ModuleSubgraph,
    PinNetEvidence,
    SubgraphEdge,
    SubgraphNode,
    analyze_ambiguous_components,
    extract_module_subgraphs,
    trace_family_coupling_paths,
)
from .clustering import (
    apply_ambiguity_resolution,
    apply_ambiguity_resolutions,
    build_confirmation_checklist,
    partition_modules,
    verify_partition_conservation,
)
from .net_classifier import NetClassification, classify_nets

__all__ = [
    "AmbiguityAnalysisItem",
    "AnchorCouplingPath",
    "CandidateModuleEvidence",
    "FamilyCouplingTrace",
    "LocalWireRelation",
    "ModuleFamilySummary",
    "ModuleSubgraph",
    "NetClassification",
    "PinNetEvidence",
    "SubgraphEdge",
    "SubgraphNode",
    "analyze_ambiguous_components",
    "apply_ambiguity_resolution",
    "apply_ambiguity_resolutions",
    "build_confirmation_checklist",
    "classify_nets",
    "extract_module_subgraphs",
    "partition_modules",
    "trace_family_coupling_paths",
    "verify_partition_conservation",
]
