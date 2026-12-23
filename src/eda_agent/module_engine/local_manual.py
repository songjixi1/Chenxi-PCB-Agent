"""宿主检索原厂链接后，下载与引用页绑定的资料。"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .manual_sources import read_manual_pages


def fetch(folder: Path, data: dict[str, Any]) -> dict[str, Any]:
    url = data["url"]
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("仅接受原厂或可信镜像的 HTTPS 文档直链")
    pdf = folder / "manual.pdf"
    with httpx.stream("GET", url, timeout=35, follow_redirects=False) as r, pdf.open("xb") as f:
        r.raise_for_status()
        for chunk in r.iter_bytes():
            if f.tell() + len(chunk) > 48 << 20:
                raise ValueError("手册超过读取上限")
            f.write(chunk)
    pages = data["pages"]
    info = read_manual_pages(pdf, pages)
    images = []
    tool = shutil.which("pdftoppm")
    if tool:
        for n in pages:
            prefix = folder / ("page-" + str(n))
            subprocess.run(
                [
                    tool,
                    "-scale-to",
                    "1350",
                    "-f",
                    str(n),
                    "-l",
                    str(n),
                    "-singlefile",
                    "-png",
                    str(pdf),
                    str(prefix),
                ],
                check=True,
                timeout=20,
                capture_output=True,
            )
            images.append(str(prefix.with_suffix(".png")))
    return dict(url=url, file=str(pdf), images=images, excerpt=info)
