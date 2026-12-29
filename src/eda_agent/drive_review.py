"""按需复核驱动板。接受嘉立创直接导出的归档，不打开会话、不生成设计方案。"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zipfile import BadZipFile

if TYPE_CHECKING:
    from .safe_executor.historical_source import BoardRead

Row = dict[str, Any]
_SECTIONS = ("compatibility", "parameters", "paths")


def _hash(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _measure(key: str, archive: BoardRead, request: Row, base: Path) -> Row:
    # 仅导入请求的工具。外部脚本也可以独立调用每个测量函数。
    if key == "compatibility":
        from .power_compatibility import _audit_compatibility

        return _audit_compatibility(archive, request, base)
    if key == "parameters":
        from .drive_parameters import _audit_parameters

        return _audit_parameters(archive, request)
    from .drive_paths import _audit_paths

    return _audit_paths(archive, request)


def review(archive: Path, config: Row, base: Path | None = None) -> Row:
    """只计算显式请求的项目。测量资料不足时保留其他项目的结果。"""
    from .safe_executor.historical_source import BoardRead

    return _review(BoardRead(archive), config, base)


def _review(source: BoardRead, config: Row, base: Path | None) -> Row:
    archive = source.path
    if archive.suffix.lower() != ".epro2" or not archive.is_file():
        raise ValueError("驱动板复核请用本次导出的 .epro2")
    if not isinstance(config, dict) or not config or set(config) - set(_SECTIONS):
        raise ValueError("请任选 compatibility、parameters、paths，可组合使用")
    request = json.dumps(config, allow_nan=False, sort_keys=True, separators=(",", ":"))
    before = _hash(archive)
    sections: dict[str, Row] = {}
    for key in _SECTIONS:
        if key not in config:
            continue
        try:
            if not isinstance(config[key], dict) or not config[key]:
                raise ValueError(f"{key} 需要非空的核对条件")
            result = _measure(key, source, config[key], base or Path.cwd())
        except (ValueError, OSError, KeyError, TypeError, ArithmeticError, BadZipFile) as exc:
            # 不将无法执行的检查显示为已测，更不让它吞掉其他部分的实测。
            result = dict(
                status="UNAVAILABLE", ok=False, issues=[dict(issue="NO_RESULT", reason=str(exc))]
            )
        if result.get("identity", {}).get("archive_sha256", before) != before:
            raise ValueError("分项读取的工程与本次归档不一致")
        sections[key] = result
    pair = sections.get("compatibility", {}).get("details")
    if pair:
        if pair["reference"]["archive_sha256"] != before:
            raise ValueError("功率器件来源与当前归档不符")
        candidate = config["compatibility"].get("candidate_archive")
        if (
            candidate
            and _hash((base or Path.cwd()) / candidate) != pair["candidate"]["archive_sha256"]
        ):
            raise ValueError("复核期间候选归档已变化")
    if _hash(archive) != before:
        raise ValueError("读取期间工程归档已变化，结果作废")
    done = any(section["status"] != "UNAVAILABLE" for section in sections.values())
    ok = all(
        section["status"] == "CHECKED" and section["ok"] is True for section in sections.values()
    )
    return dict(
        schema="xingluoyin.drive-review/1",
        status="CHECKED" if ok else "REVIEW" if done else "UNAVAILABLE",
        ok=ok,
        identity=dict(
            archive_sha256=before, request_sha256=hashlib.sha256(request.encode()).hexdigest()
        ),
        sections=sections,
        scope="只复核给定对象和条件。CHECKED 仅指已测项目，不能据此认定换料、保护时序、温升或生产合格。",
    )


def _parameter_readings(rows: list[Row]) -> list[Row]:
    """合并读数完全相同的通道。完整回执始终保留逐件明细。"""
    metrics = ("gain", "bias_v", "slope_v_per_a", "low_trip_a", "high_trip_a")
    groups: list[Row] = []
    for row in rows:
        readings = {
            k: {m: row[k][m] for m in metrics if m in row.get(k, {})} for k in ("nominal", "ranges")
        }
        key = row.get("channel", {}).get("amp") or row["index"]
        group = next(
            (g for g in groups if g["status"] == row["status"] and g["readings"] == readings), None
        )
        if group is None:
            group = dict(status=row["status"], amps=[], readings=readings)
            groups.append(group)
        group["amps"].append(key)
    return groups


def _summary(key: str, result: Row) -> Row:
    issues = result["issues"]
    item: Row = dict(
        status=result["status"],
        issue_counts=dict(Counter(row["issue"] for row in issues)),
        first=issues[:3],
        omitted=max(0, len(issues) - 3),
    )
    if result.get("unverified"):
        item["unverified"] = result["unverified"][:4]
    if result["status"] == "UNAVAILABLE":
        return item
    details = result["details"]
    if key == "compatibility":
        for role in ("reference", "candidate"):
            part = details[role]
            item[role] = {
                k: part[k]
                for k in (
                    "designator",
                    "mpn",
                    "supplier_part",
                    "pad_count",
                    "multiple_pad_pins",
                    "exposed_pad_labels",
                )
            }
        item["rating_summary"] = result["rating_summary"]
        item["same_net_labels"] = details["same_net_labels"]
    elif key == "parameters":
        groups = _parameter_readings(details)
        item.update(channels=len(details), groups=groups[:6], more_groups=max(0, len(groups) - 6))
        item["inputs"] = {
            k: result["assumptions"][k]
            for k in ("supply_v", "peak_a")
            if k in result.get("assumptions", {})
        }
    elif key == "paths":
        item["counts"] = dict(Counter(row["kind"] for row in details))
        item["connected"] = sum(row.get("connected") is True for row in details)
        item["isolated_sense"] = sum(
            row.get("branch", {}).get("isolated") is True for row in details
        )
        item["via_links"] = sum(bool(row.get("via_count")) for row in details)
        item["via_count_unmeasured"] = sum("via_count" not in row for row in details)
        item["fill_dependent_links"] = sum(
            row.get("connected_without_fill") is False for row in details
        )
        item["shared_trace_links"] = sum(bool(row.get("shared_traces")) for row in details)
        samples = sorted(details, key=lambda row: not row.get("issues"))[:3]
        item["links"] = [
            {
                k: row[k]
                for k in (
                    "name",
                    "kind",
                    "source_net",
                    "target_net",
                    "connected",
                    "evidence",
                    "connected_without_fill",
                    "unmeasured",
                    "branch",
                    "length_mm",
                    "via_count",
                    "issues",
                )
                if k in row
            }
            for row in samples
        ]
        item["more_links"] = len(details) - len(samples)
    item["scope"] = result.get("scope")
    return item


def compact(report: Row) -> Row:
    return dict(
        status=report["status"],
        ok=report["ok"],
        archive=report["identity"]["archive_sha256"][:16],
        sections={key: _summary(key, result) for key, result in report["sections"].items()},
        scope=report["scope"],
    )
