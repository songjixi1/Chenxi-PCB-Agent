"""历史工程递归扫描、哈希去重、增量缓存与扫描报告。"""

from __future__ import annotations

import hashlib
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .models import EXTRACTOR_VERSION, ProjectFormat, ProjectIndex, ProjectParseStatus, ScanReport
from .project_parser import (
    detect_project_candidate,
    parse_project_path,
    project_index_from_mined,
)
from .storage import atomic_write_json, read_json

DEFAULT_EXCLUDES = (
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
    "$RECYCLE.BIN",
    "System Volume Information",
)

MAX_CANDIDATE_BYTES = 512 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class ScanOptions:
    """扫描选项。"""

    library_dir: Path
    excludes: tuple[str, ...] = ()
    force: bool = False
    verify_hashes: bool = False
    max_candidate_bytes: int = MAX_CANDIDATE_BYTES
    include_hidden: bool = False


def _cache_path(library_dir: Path) -> Path:
    return library_dir / "scan_cache.json"


def _projects_path(library_dir: Path) -> Path:
    return library_dir / "projects.json"


def _load_projects(library_dir: Path) -> list[ProjectIndex]:
    raw = read_json(_projects_path(library_dir))
    if not isinstance(raw, dict):
        return []
    items = raw.get("projects")
    if not isinstance(items, list):
        return []
    result: list[ProjectIndex] = []
    for item in items:
        try:
            result.append(ProjectIndex.model_validate(item))
        except Exception:
            continue
    return result


def load_project_index(library_dir: Path) -> list[ProjectIndex]:
    """读取已持久化工程索引，供 mine/report 命令复用。"""
    return _load_projects(library_dir)


def save_scan_report(library_dir: Path, report: ScanReport) -> Path:
    """同时保存最新扫描报告与带时间戳的历史报告。"""
    report_dir = library_dir / "reports"
    latest = report_dir / "latest_scan.json"
    atomic_write_json(latest, report.model_dump(mode="json"))
    stamp = report.finished_at.strftime("%Y%m%dT%H%M%S%fZ")
    atomic_write_json(report_dir / f"scan_{stamp}.json", report.model_dump(mode="json"))
    return latest


def _save_projects(library_dir: Path, projects: list[ProjectIndex]) -> None:
    atomic_write_json(
        _projects_path(library_dir),
        {
            "schema": "historical_project_index_v1",
            "updated_at": datetime.now(UTC).isoformat(),
            "projects": [item.model_dump(mode="json") for item in projects],
        },
    )


def _load_cache(library_dir: Path) -> dict[str, dict[str, Any]]:
    raw = read_json(_cache_path(library_dir))
    if not isinstance(raw, dict):
        return {}
    entries = raw.get("entries")
    if not isinstance(entries, dict):
        return {}
    return {str(key): value for key, value in entries.items() if isinstance(value, dict)}


def _save_cache(library_dir: Path, entries: dict[str, dict[str, Any]]) -> None:
    atomic_write_json(
        _cache_path(library_dir),
        {
            "schema": "historical_scan_cache_v1",
            "updated_at": datetime.now(UTC).isoformat(),
            "entries": entries,
        },
    )


def _signature(path: Path) -> dict[str, int | str]:
    stat = path.stat()
    return {
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "extractor_version": EXTRACTOR_VERSION,
    }


def _excluded(path: Path, root: Path, options: ScanOptions) -> bool:
    name = path.name
    if not options.include_hidden and name.startswith("."):
        return True
    if name in DEFAULT_EXCLUDES:
        return True
    resolved = path.resolve()
    for raw in options.excludes:
        exclusion = Path(raw)
        if exclusion.is_absolute():
            target = exclusion.resolve()
            if resolved == target or target in resolved.parents:
                return True
        elif name == raw:
            return True
    return False


def _iter_candidates(roots: list[Path], options: ScanOptions) -> tuple[list[Path], list[str]]:
    candidates: list[Path] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for root in roots:
        if not root.exists():
            warnings.append(f"扫描根不存在：{root}")
            continue
        if root.is_file():
            paths = [root]
        else:
            paths = []
            try:
                for current, dirnames, filenames in os.walk(root, followlinks=False):
                    current_path = Path(current)
                    dirnames[:] = sorted(
                        name
                        for name in dirnames
                        if not _excluded(current_path / name, root, options)
                    )
                    for filename in sorted(filenames):
                        paths.append(current_path / filename)
            except OSError as exc:
                warnings.append(f"遍历目录失败 {root}：{exc}")
        for path in paths:
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                if path.stat().st_size > options.max_candidate_bytes:
                    warnings.append(f"文件超过扫描上限，已跳过：{path}")
                    continue
            except OSError as exc:
                warnings.append(f"无法读取文件元数据 {path}：{exc}")
                continue
            key = str(path.resolve())
            if key in seen:
                continue
            seen.add(key)
            candidates.append(path)
    return candidates, warnings


def _failure_index(
    path: Path,
    *,
    fmt: ProjectFormat,
    error: str,
    payload_sha: str | None = None,
) -> ProjectIndex:
    digest = payload_sha or "0" * 64
    stat = path.stat()
    return ProjectIndex(
        project_id=f"proj-{hashlib.sha256(str(path.resolve()).encode('utf-8')).hexdigest()[:16]}",
        name=path.stem if path.suffix.lower() != ".eprj3" else path.stem,
        path=str(path),
        format=fmt,
        sha256=digest,
        content_sha256=digest,
        size_bytes=stat.st_size,
        modified_ns=stat.st_mtime_ns,
        parse_status=ProjectParseStatus.FAILED,
        errors=[error],
        parse_diagnostics={"failure": error},
    )


def _mark_duplicates(projects: list[ProjectIndex]) -> list[ProjectIndex]:
    """按内容哈希与设计摘要重新标记重复工程；保留每组首个路径为基准。"""
    content_groups: dict[str, list[int]] = {}
    design_groups: dict[str, list[int]] = {}
    for idx, project in enumerate(projects):
        if project.content_sha256 == "0" * 64:
            continue
        content_groups.setdefault(project.content_sha256, []).append(idx)
        if project.design_digest:
            design_groups.setdefault(project.design_digest, []).append(idx)
    duplicate_of: dict[int, tuple[str, str]] = {}
    for indexes in content_groups.values():
        if len(indexes) < 2:
            continue
        ordered = sorted(indexes, key=lambda i: projects[i].path)
        canonical = projects[ordered[0]].project_id
        for idx in ordered[1:]:
            duplicate_of[idx] = (canonical, "SAME_CONTENT")
    for indexes in design_groups.values():
        if len(indexes) < 2:
            continue
        ordered = sorted(indexes, key=lambda i: projects[i].path)
        canonical = projects[ordered[0]].project_id
        for idx in ordered[1:]:
            if idx not in duplicate_of:
                duplicate_of[idx] = (canonical, "SAME_DESIGN")
    result: list[ProjectIndex] = []
    for idx, project in enumerate(projects):
        if idx in duplicate_of:
            canonical, kind = duplicate_of[idx]
            result.append(
                project.model_copy(update={"duplicate_of": canonical, "duplicate_kind": kind})
            )
        else:
            result.append(project.model_copy(update={"duplicate_of": None, "duplicate_kind": None}))
    return result


def scan_roots(roots: list[Path], options: ScanOptions) -> ScanReport:
    """扫描一个或多个路径；只读源文件，缓存与索引写入库目录。"""
    started = time.perf_counter()
    started_at = datetime.now(UTC)
    library_dir = options.library_dir
    library_dir.mkdir(parents=True, exist_ok=True)
    cache = _load_cache(library_dir)
    existing = _load_projects(library_dir)
    by_path = {str(Path(item.path).resolve()): item for item in existing}
    warnings: list[str] = []
    candidates, walk_warnings = _iter_candidates(roots, options)
    warnings.extend(walk_warnings)

    discovered: list[ProjectIndex] = []
    cache_changed = False
    for path in candidates:
        suffix = path.suffix.lower()
        key = str(path.resolve())
        signature = _signature(path)
        cached = cache.get(key)
        cached_index: ProjectIndex | None = None
        if cached is not None and not options.force:
            cached_signature = cached.get("signature")
            if cached_signature == signature:
                try:
                    cached_index = ProjectIndex.model_validate(cached.get("index"))
                except Exception:
                    cached_index = None
                if cached_index is not None and options.verify_hashes:
                    current = hashlib.sha256(path.read_bytes()).hexdigest()
                    if current != cached_index.sha256:
                        cached_index = None
        if cached_index is not None:
            discovered.append(cached_index.model_copy(update={"cached": True}))
            continue

        detected = detect_project_candidate(path)
        if detected is None:
            continue
        if suffix == ".zip" and detected != ProjectFormat.EPRO2_BACKUP_ZIP:
            continue
        payload_sha: str | None = None
        if detected == ProjectFormat.EPROJ_LEGACY:
            payload_sha = hashlib.sha256(path.read_bytes()).hexdigest()
            index = _failure_index(
                path,
                fmt=detected,
                error="旧版 .eprj/.epro 格式暂未实现解析；请导出 .epro2",
                payload_sha=payload_sha,
            ).model_copy(update={"parse_status": ProjectParseStatus.UNSUPPORTED})
            cache[key] = {
                "signature": signature,
                "format": detected.value,
                "index": index.model_dump(mode="json"),
            }
            cache_changed = True
            discovered.append(index)
            by_path[key] = index
            continue
        try:
            parsed = parse_project_path(path, format_hint=detected)
            index = project_index_from_mined(parsed)
            cache[key] = {
                "signature": signature,
                "format": detected.value,
                "index": index.model_dump(mode="json"),
            }
            cache_changed = True
        except Exception as exc:  # noqa: BLE001 - 单工程失败必须记录并继续
            fmt = detected
            try:
                payload_sha = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                payload_sha = None
            index = _failure_index(
                path,
                fmt=fmt,
                error=f"{type(exc).__name__}: {exc}",
                payload_sha=payload_sha,
            )
            cache[key] = {
                "signature": signature,
                "format": fmt.value,
                "index": index.model_dump(mode="json"),
            }
            cache_changed = True
        discovered.append(index)
        by_path[key] = index

    if cache_changed:
        _save_cache(library_dir, cache)
    # 以路径为自然键合并：同一路径的旧条目被本次结果替换。
    merged = dict(by_path)
    for index in discovered:
        merged[str(Path(index.path).resolve())] = index
    all_projects = _mark_duplicates(list(merged.values()))
    _save_projects(library_dir, all_projects)

    discovered_keys = {str(Path(index.path).resolve()) for index in discovered}
    discovered = [
        project for project in all_projects if str(Path(project.path).resolve()) in discovered_keys
    ]
    # 保留本次发现的顺序。
    order = {str(Path(index.path).resolve()): i for i, index in enumerate(discovered)}
    discovered.sort(key=lambda item: order.get(str(Path(item.path).resolve()), 0))
    duration_ms = int((time.perf_counter() - started) * 1000)
    finished_at = datetime.now(UTC)
    return ScanReport(
        started_at=started_at,
        finished_at=finished_at,
        duration_ms=duration_ms,
        roots=[str(root) for root in roots],
        excluded_dirs=list(options.excludes),
        discovered=discovered,
        total=len(discovered),
        parsed=sum(
            1
            for item in discovered
            if item.parse_status in (ProjectParseStatus.OK, ProjectParseStatus.PARTIAL)
        ),
        partial=sum(1 for item in discovered if item.parse_status == ProjectParseStatus.PARTIAL),
        failed=sum(1 for item in discovered if item.parse_status == ProjectParseStatus.FAILED),
        unsupported=sum(
            1 for item in discovered if item.parse_status == ProjectParseStatus.UNSUPPORTED
        ),
        cached=sum(1 for item in discovered if item.cached),
        duplicates=sum(1 for item in discovered if item.duplicate_of is not None),
        warnings=warnings,
    )
