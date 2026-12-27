"""客观电路图差异计算引擎（纯函数、无副作用，严禁判定执行成败）。"""

from .engine import GraphDiffEngine, diff

__all__ = ["GraphDiffEngine", "diff"]
