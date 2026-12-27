"""单次适配器写许可。只有执行器持久化意图后才进入调用窗口。"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import time_ns
from typing import Any


@dataclass(frozen=True, slots=True)
class WritePermit:
    expires_ms: int
    baseline: dict[str, Any]
    register: Callable[[str], None]
    intent: Callable[[str], None]


@dataclass(slots=True)
class _Window:
    backend: object
    operation: str
    permit: WritePermit
    active: bool = True


_current: ContextVar[_Window | None] = ContextVar("stage1_write", default=None)


@contextmanager
def _window(backend: object, operation: str, permit: WritePermit) -> Iterator[None]:
    if _current.get() is not None:
        raise ValueError("禁止嵌套写入")
    window = _Window(backend, operation, permit)
    token = _current.set(window)
    try:
        yield
    finally:
        window.active = False
        _current.reset(token)


def require_write(backend: object, operation: str) -> WritePermit:
    window = _current.get()
    if (
        not window
        or not window.active
        or window.backend is not backend
        or window.operation != operation
    ):
        raise ValueError("缺少执行器登记的一次性写入许可")
    window.active = False
    if time_ns() // 1_000_000 >= window.permit.expires_ms:
        raise ValueError("写入许可已过期")
    return window.permit
