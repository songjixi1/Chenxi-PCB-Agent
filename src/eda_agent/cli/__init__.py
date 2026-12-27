"""本机工具独立启动，使用旧 CLI 入口时才加载 Typer 和规划器。"""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .app import create_cli_app, main

__all__ = ["create_cli_app", "main"]


def __getattr__(name: str) -> Any:
    if name not in __all__:
        raise AttributeError(name)
    from . import app

    return getattr(app, name)
