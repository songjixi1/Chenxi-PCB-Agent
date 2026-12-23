"""本地 Skill 使用的工程校验与布局支持。"""

import os
import stat
from pathlib import Path


def _directory(path: Path) -> os.stat_result:
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or path.resolve(strict=True) != path
    ):
        raise ValueError("实验目录或路径身份不可信")
    return info
