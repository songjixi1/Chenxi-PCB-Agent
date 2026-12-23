"""本地 Skill 使用的工程校验与布局支持。"""

from __future__ import annotations

from pathlib import Path


def archive_file(path: Path, payload: bytes) -> None:
    if path.resolve() != path:
        raise ValueError("拒绝归档路径重定向")
    with path.open("xb") as stream:
        stream.write(payload)
