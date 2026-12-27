"""历史模块提取与原生 CBB 复用规划引擎（案例 B：只出声明式规范与计划，不触碰归档或 CLI）。"""

from .planner import (
    InstancePlacementRequest,
    build_cbb_manifest,
    build_cbb_reuse_plan,
    classify_module_ports,
)

__all__ = [
    "InstancePlacementRequest",
    "build_cbb_manifest",
    "build_cbb_reuse_plan",
    "classify_module_ports",
]
