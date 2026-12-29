"""本机共享草稿。仅开放本工程草稿动作和经预览的历史模块收藏。"""

from __future__ import annotations

import json
import math
import os
import secrets
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from time import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .store import dump, edit, latest, resolve, state, transaction


class _StateTags:
    """只保存本次服务的验证标签，不缓存草稿或完整响应。"""

    def __init__(self, home: Path):
        self.path = (home / "drafts.sqlite3").absolute()
        self.identity = self.path.stat()
        self.lock = Lock()
        self.db: sqlite3.Connection | None = None
        self.closed = False
        self.version: int | None = None
        self.epoch = (-math.inf, math.inf)
        self.tag: str | None = None

    def _version(self) -> int | None:
        # data_version 仅能比较同一连接的前后值，所有实际写入都在其他连接。
        try:
            if (
                self.closed
                or not self.identity.st_ino
                or not os.path.samestat(self.identity, self.path.stat())
            ):
                return None
            if self.db is None:
                self.db = sqlite3.connect(
                    self.path.as_uri() + "?mode=ro",
                    uri=True,
                    timeout=0.05,
                    check_same_thread=False,
                    isolation_level=None,
                )
            return int(self.db.execute("PRAGMA data_version").fetchone()[0])
        except (OSError, sqlite3.Error):
            return None

    def read(self) -> tuple[int | None, str | None]:
        with self.lock:
            version = self._version()
            if (
                version is None
                or version != self.version
                or not self.epoch[0] <= time() < self.epoch[1]
            ):
                self.tag = None
            return version, self.tag

    def publish(self, version: int | None, start: float, result: dict[str, Any]) -> str | None:
        # 超时状态由读取时钟推导，无需写库也能变化。跨越到期时刻的响应不打标签。
        lower, upper = -math.inf, math.inf
        for event in result["events"]:
            route = event.get("route") or {}
            feedback = route.get("feedback") or {}
            for item, active in (
                (route, route.get("status") == "running"),
                (feedback, feedback.get("running")),
            ):
                if not active:
                    continue
                deadline = item.get("deadline")
                if not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
                    return None
                if deadline <= start:
                    lower = max(lower, deadline)
                else:
                    upper = min(upper, deadline)
        with self.lock:
            if version is None or version != self._version() or not lower <= time() < upper:
                return None
            if not self.tag or version != self.version or (lower, upper) != self.epoch:
                self.tag = f'"{secrets.token_hex(16)}"'
                self.version = version
                self.epoch = (lower, upper)
            return self.tag

    def close(self) -> None:
        with self.lock:
            self.closed = True
            if self.db is not None:
                self.db.close()
                self.db = None


def create_server(
    home: Path, scope: str, port: int = 0, obj_zip: Path | None = None
) -> ThreadingHTTPServer:
    from functools import lru_cache

    from .history import History
    from .routing import Routing

    history = History(home, scope)
    routing = Routing(home, scope)
    with transaction(home) as con:
        initial = resolve(con, dict(scope=scope))["baseline"]
    tags = _StateTags(home)

    class Server(ThreadingHTTPServer):
        def server_close(self) -> None:
            try:
                super().server_close()
            finally:
                tags.close()

    @lru_cache(maxsize=1)
    def scene(baseline: str) -> dict[str, Any]:

        from .models import load_scene

        with transaction(home) as con:
            project = resolve(con, dict(scope=scope))
        archive = obj_zip if baseline == initial else None
        if project.get("readback_run"):
            from eda_agent.safe_executor.local_design import record

            current = record(home, project["readback_run"]) / "components.zip"
            if current.is_file():
                archive = current
        if not archive or baseline != project["baseline"]:
            return dict(ok=False, error="未关联当前版本的原生 OBJ")
        return load_scene(archive, project)

    class Handler(BaseHTTPRequestHandler):
        def reply(
            self,
            payload: Any,
            status: int = 200,
            mime: str = "application/json",
            *,
            comparison: bool = False,
            etag: str | None = None,
        ) -> None:
            body = payload if isinstance(payload, bytes) else dump(payload).encode()
            self.send_response(status)
            if status != 304:
                self.send_header(
                    "Content-Type", mime if mime == "image/png" else mime + "; charset=utf-8"
                )
                self.send_header("Content-Length", str(len(body)))
            if etag:
                self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "Content-Security-Policy",
                "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
                if comparison
                else "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'",
            )
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if status != 304:
                self.wfile.write(body)

        def _drain_small_body(self) -> None:
            # Windows 上提前关闭仍有未读 POST 请求体的连接会触发 TCP RST，导致客户端丢失 403 响应。
            try:
                size = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return
            if 0 < size <= 65536:
                self.rfile.read(size)

        def valid_write(self, host: str, action: str) -> bool:
            return (
                self.headers.get("Origin") == "http://" + host
                and self.headers.get("X-Workbench") == action
                and self.headers.get("Sec-Fetch-Site") in ("same-origin", None)
            )

        def handle_request(self, post: bool) -> None:
            host = f"127.0.0.1:{self.connection.getsockname()[1]}"
            if (
                self.headers.get("Host") != host
                or self.headers.get("Origin", "http://" + host) != "http://" + host
                or self.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}
            ):
                if post:
                    self._drain_small_body()
                self.reply(dict(ok=False, error="只允许本机工作台访问"), 403)
                return
            uri = urlsplit(self.path)
            try:
                if uri.path == "/api/routing/comparison" and not post:
                    self.reply(
                        routing.comparison(parse_qs(uri.query)), mime="text/html", comparison=True
                    )
                elif uri.path in {"/api/routing", "/api/routing/feedback"}:
                    if not post:
                        if uri.path.endswith("/feedback"):
                            raise ValueError("请在工作台提交优化请求")
                        self.reply(routing.read(paths=parse_qs(uri.query).get("paths") == ["1"]))
                        return
                    if not self.valid_write(host, "routing"):
                        self._drain_small_body()
                        self.reply(dict(ok=False, error="请从当前工作台启动试布"), 403)
                        return
                    size = int(self.headers.get("Content-Length", "0"))
                    if (
                        self.headers.get_content_type() != "application/json"
                        or not 0 < size <= 65536
                    ):
                        raise ValueError("仅接受本机试布选项")
                    payload = json.loads(self.rfile.read(size))
                    if uri.path.endswith("/feedback"):
                        self.reply(routing.feedback(payload))
                    else:
                        self.reply(routing.start(payload), 202)
                elif post and uri.path == "/api/history":
                    if not self.valid_write(host, "history"):
                        self._drain_small_body()
                        self.reply(dict(ok=False, error="请从当前工作台打开历史模块"), 403)
                        return
                    size = int(self.headers.get("Content-Length", "0"))
                    if (
                        self.headers.get_content_type() != "application/json"
                        or not 0 < size <= 8192
                    ):
                        raise ValueError("只接受历史模块操作参数")
                    try:
                        reply = history.handle(json.loads(self.rfile.read(size)))
                    except (OSError, RuntimeError) as exc:
                        self.reply(
                            dict(ok=False, error=f"历史模块操作异常，请核对后再操作。{exc}"), 409
                        )
                        return
                    self.reply(reply, 200 if reply.get("ok") else 409)
                elif post and uri.path == "/api/edit":
                    if not self.valid_write(host, "edit"):
                        self._drain_small_body()
                        self.reply(dict(ok=False, error="请从当前工作台编辑草稿"), 403)
                        return
                    size = int(self.headers.get("Content-Length", "0"))
                    if (
                        self.headers.get_content_type() != "application/json"
                        or not 0 < size <= 1048576
                    ):
                        raise ValueError("仅接受 1 MiB 以内 JSON 草稿")
                    b = json.loads(self.rfile.read(size))
                    with transaction(home) as con:
                        result = edit(con, resolve(con, dict(scope=scope)), b, manual=True)
                    self.reply(result, 409 if result.get("conflict") else 200)
                elif not post and uri.path == "/api/handoff":
                    from .handoff import instruction

                    with transaction(home) as con:
                        project = resolve(con, dict(scope=scope))
                        current, _ = latest(con, scope)
                        result = instruction(
                            home, project, current, self.connection.getsockname()[1]
                        )
                    self.reply(result)
                elif not post and uri.path == "/api/modules":
                    from eda_agent.safe_executor.module_catalog import display_group, list_cards

                    try:
                        rows = [
                            dict(c, display_group=display_group(c))
                            for c in list_cards(home, include_trashed=True)
                        ]
                    except OSError:
                        self.reply(
                            dict(ok=False, error="无法读取本地历史模块，请检查个人目录。"), 500
                        )
                        return
                    self.reply(
                        dict(
                            ok=True,
                            cards=[c for c in rows if not c.get("trashed")],
                            trash=[c for c in rows if c.get("trashed")],
                        )
                    )
                elif not post and uri.path == "/api/scene":
                    with transaction(home) as con:
                        project = resolve(con, dict(scope=scope))
                    self.reply(scene(project["baseline"]))
                elif not post and uri.path == "/api/state":
                    query = parse_qs(uri.query)
                    revision = int(query["revision"][0]) if "revision" in query else None
                    version, tag = tags.read() if revision is None else (None, None)
                    candidates = self.headers.get("If-None-Match", "").split(",")
                    if tag and any(token.strip().removeprefix("W/") == tag for token in candidates):
                        self.reply(b"", 304, etag=tag)
                        return
                    start = time()
                    with transaction(home) as con:
                        result = state(con, resolve(con, dict(scope=scope)), revision)
                    body = dump(result).encode()
                    etag = tags.publish(version, start, result) if version is not None else None
                    self.reply(body, etag=etag)
                elif not post and uri.path.count("/") == 1:
                    name = uri.path[1:] or "index.html"
                    root = Path(__file__).parent / "static"
                    mime = {
                        ".html": "text/html",
                        ".js": "text/javascript",
                        ".css": "text/css",
                        ".png": "image/png",
                    }
                    if name == "mark.svg":
                        mime[".svg"] = "image/svg+xml"
                    if name not in {f.name for f in root.iterdir() if f.suffix in mime}:
                        self.send_error(404)
                        return
                    path = root / name
                    self.reply(path.read_bytes(), mime=mime[path.suffix])
                else:
                    self.send_error(404)
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError) as exc:
                self.reply(dict(ok=False, error=str(exc)), 400)

        def do_POST(self) -> None:
            self.handle_request(True)

        def do_GET(self) -> None:
            self.handle_request(False)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    return Server(("127.0.0.1", port), Handler)
