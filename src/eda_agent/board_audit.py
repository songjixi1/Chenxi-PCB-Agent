"""只读交付索引，区分原生 DRC、几何核对和外部证据的关联。"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any

from eda_agent import __version__

if TYPE_CHECKING:
    from .safe_executor.historical_source import BoardRead

Row = dict[str, Any]
SCHEMA = "xingluoyin.board-audit/1"


def _sha(path: Path) -> str:
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def _drc(body: Row) -> Row:
    groups = body.get("groups")
    counts = body.get("totalCount"), body.get("failedItems")
    passed = (
        body.get("state") == "passed"
        and body.get("violations") == []
        and all(type(n) is int and n == 0 for n in counts)
        and isinstance(groups, list)
        and bool(groups)
        and all(
            isinstance(g, dict)
            and g.get("name")
            and type(g.get("count")) is int
            and g["count"] == 0
            for g in groups
        )
    )
    return dict(
        state=body.get("state"),
        groups=len(groups) if isinstance(groups, list) else 0,
        violations=counts[0],
        failed=counts[1],
        clean=passed,
    )


def _evidence(items: Any, identity: Row, base: Path) -> list[Row]:
    if not isinstance(items, list):
        raise ValueError("evidence 必须是列表")
    results: list[Row] = []
    kinds: set[str] = set()
    for row in items:
        if not isinstance(row, dict) or set(row) - {
            "kind",
            "path",
            "sha256",
            "archive_sha256",
            "gerber_sha256",
        }:
            raise ValueError("证据需指定 kind、path 及已有的摘要")
        kind = row.get("kind")
        if not isinstance(kind, str) or not kind.strip() or kind in kinds:
            raise ValueError("证据 kind 不能为空或重复")
        kinds.add(kind)
        path = _file(base, row.get("path"))
        sha = _sha(path)
        keys = ["sha256", "archive_sha256"]
        if kind != "drc" or row.get("gerber_sha256"):
            keys.append("gerber_sha256")
        hashes = dict(identity, sha256=sha)
        stale = [k for k in keys if row.get(k) and row[k] != hashes[k]]
        unproven = [k for k in keys if not row.get(k) or not hashes[k]]
        entry: Row = dict(
            kind=kind,
            file=path.name,
            sha256=sha,
            status="STALE" if stale else "UNBOUND" if unproven else "MATCHED",
            changed=stale,
            missing=unproven,
        )
        if kind == "drc":
            body = json.loads(path.read_text("utf-8-sig"))
            if not isinstance(body, dict) or sha != _sha(path):
                raise ValueError("DRC 不是对象或读取中发生变化")
            entry["summary"] = _drc(body)
        results.append(entry)
    return results


def _file(base: Path, name: Any) -> Path:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("文件路径须为非空字符串")
    path = base / name
    if not path.is_file():
        raise ValueError(f"找不到输入文件 {path.name}")
    return path


def _materials(source: Path | BoardRead, config: Row, identity: Row, base: Path) -> Row:
    from eda_agent.material_audit import _audit_materials, compact

    from .safe_executor.historical_source import BoardRead

    read = BoardRead(source) if isinstance(source, Path) else source
    result = _audit_materials(read, config, base)
    key = result["identity"]
    if (
        key["archive_sha256"] != identity["archive_sha256"]
        or key["pcb_doc_uuid"] != identity["pcb_doc_uuid"]
        or key["board_uuid"] != identity["board_id"]
    ):
        raise ValueError("物料与制造核查的工程快照或主板不一致")
    summary = compact(result)
    summary["sources"] = result["sources"]
    if "expected" in config:
        expected = {k: config[k] for k in ("expected", "expected_scope") if k in config}
        raw = json.dumps(expected, sort_keys=True, separators=(",", ":")).encode()
        summary["expected_sha256"] = hashlib.sha256(raw).hexdigest()
    return summary


def _delivery(report: Row, required: Any) -> None:
    if (
        not isinstance(required, list)
        or any(not isinstance(k, str) or not k or k.strip() != k for k in required)
        or len(set(required)) != len(required)
    ):
        raise ValueError("required_evidence 需要不重复的证据类别数组")
    # 同名附件不能代替实际读取的制造包、物料清单或封装差异表。
    sources = report.get("materials", {}).get("sources", {})
    actual = {k: v["sha256"] for k, v in sources.items()}
    if report["identity"]["gerber_sha256"]:
        actual["gerber"] = report["identity"]["gerber_sha256"]
    provided = set(actual)
    report["quote_status"] = "NOT_PROVIDED"
    for row in report["evidence"]:
        kind = row["kind"]
        if kind not in {"gerber", "bom", "variants"}:
            provided.add(kind)
        if (required or "materials" in report) and kind in actual and actual[kind] != row["sha256"]:
            row["status"] = "STALE"
            row["changed"].append("input_sha256")
        if kind == "quote":
            report["quote_status"] = row["status"]
    report["required_evidence"] = required
    report["missing_evidence"] = sorted(set(required) - provided)


def _delta(old: Row, new: Row) -> Row:
    if old.get("schema") != SCHEMA or not isinstance(old.get("identity"), dict):
        raise ValueError("previous 须是完整的 board-audit 报告")
    identity = [k for k, v in new["identity"].items() if old["identity"].get(k) != v]

    def stamps(r: Row) -> dict[str, str]:
        return {e["kind"]: e["sha256"] for e in r["evidence"]}

    before, after = stamps(old), stamps(new)
    changed = [k for k in sorted(set(before) | set(after)) if before.get(k) != after.get(k)]

    def materials(r: Row) -> Row:
        if "materials" not in r:
            return {}
        info = r["materials"]
        if not isinstance(info, dict) or not isinstance(info.get("sources"), dict):
            raise ValueError("previous 的物料核查摘要无效")
        return dict(
            {k: v["sha256"] for k, v in info["sources"].items()},
            expected=info.get("expected_sha256"),
            schema=info["schema"],
        )

    a, b = materials(old), materials(new)
    changed_materials = [k for k in sorted(a.keys() | b.keys()) if a.get(k) != b.get(k)]
    counts = {
        k: [old.get("counts", {}).get(k), v]
        for k, v in new["counts"].items()
        if type(v) is int and old.get("counts", {}).get(k) != v
    }
    return dict(
        identity=identity,
        changed_evidence=changed,
        changed_materials=changed_materials,
        counts=counts,
        outdated=bool(identity or changed or changed_materials or counts),
    )


def audit(source: Path, config: Row, base: Path) -> Row:
    """从同一快照读图，输出与工作台一致的层序、拓扑、风险和制造层对照。"""
    from eda_agent.eda_adapter.schematic_organizer import _load_snapshot
    from eda_agent.historical_assets.project_parser import layout_primitives
    from eda_agent.pcb_organizer.archive_copper import copper_shapes
    from eda_agent.pcb_organizer.copper_audit import inspect_copper
    from eda_agent.pcb_organizer.trial_source import copper_profile
    from eda_agent.safe_executor.historical_source import BoardRead
    from eda_agent.safe_executor.route_equivalence import compare_routes
    from eda_agent.workbench.geometry import read_views
    from eda_agent.workbench.route_rules import plan_rules

    allowed = {
        "evidence",
        "expected",
        "previous",
        "gerber",
        "materials",
        "required_evidence",
        "drive",
    }
    if not isinstance(config, dict) or set(config) - allowed:
        raise ValueError(
            "只允许 gerber、expected、evidence、previous、materials、required_evidence、drive"
        )
    if source.suffix.lower() not in (".epro2", ".eprj3"):
        raise ValueError("请指定 .epro2 或 .eprj3 工程")
    paths = {k: _file(base, config[k]) for k in ("expected", "gerber", "previous") if k in config}
    hashes = {k: _sha(v) for k, v in paths.items()}
    source_read = BoardRead(source)
    b, stream = layout_primitives(source_read)
    rows = [(k, v) for k, v, footprint in stream if not footprint]
    g = read_views(source)
    view = g["views"][0]
    layers = [item[0] for item in copper_profile(rows)]
    if (
        not layers
        or layers != g["stackup"]["codes"]
        or g["pcb_id"] != b["pcb_doc_uuid"]
        or g["baseline"] != b["archive_sha256"]
    ):
        raise ValueError("层序或工程版本不一致，请检查源文件")
    plan = plan_rules(view, g["power"], {})
    identity = dict(
        project_uuid=b.get("project_uuid") or None,
        board_id=g["board_id"],
        pcb_doc_uuid=g["pcb_id"],
        archive_sha256=g["baseline"],
        gerber_sha256=hashes.get("gerber"),
        expected_sha256=hashes.get("expected"),
    )
    pins = b["logical_pins"]
    conflicts = [k for k, v in pins.items() if v["conflict"]]
    counts = dict(
        b["copper_summary"],
        components=b["component_count"],
        logical_pins=len(pins),
        multi_pad_pins=sum(len(v["pads"]) > 1 and not v["conflict"] for v in pins.values()),
        bridge_legs=len(plan["bridge_legs"]),
        kelvin_pairs=len(plan["kelvin_pairs"]),
    )
    copper_view = view.get("copper", {})
    risks = copper_view.get("risks", [])
    report: Row = dict(
        schema=SCHEMA,
        runtime_version=__version__,
        identity=identity,
        files={"source": source.name, **{k: p.name for k, p in paths.items()}},
        layers=layers,
        counts=counts,
        pin_conflicts=conflicts,
        bridge_warnings=plan["bridge_warnings"],
        blocked_pour_nets=plan.get("blocked_pour_nets", []),
        bridge_legs=plan["bridge_legs"],
        kelvin_pairs=plan["kelvin_pairs"],
        risks=risks,
        risk_summary=dict(Counter(q["kind"] for q in risks)),
        risk_scope=copper_view.get("scope"),
        risk_groups=copper_view.get("risk_groups", []),
        archive_issues=copper_view.get("issues", []),
        evidence=_evidence(config.get("evidence", []), identity, base),
        scope="几何筛查和文件一致性。外部证据需采集时记录输入和摘要，摘要吻合不证明来源或仿真正确。"
        "不合并前次结论，不代替原生 DRC、可制造性、热与 EMC 实测。",
    )
    if "materials" in config:
        report["materials"] = _materials(source_read, config["materials"], identity, base)
    if "drive" in config:
        from .drive_review import _review as review_drive

        report["drive"] = review_drive(source_read, config["drive"], base)
        if report["drive"]["identity"]["archive_sha256"] != identity["archive_sha256"]:
            raise ValueError("驱动板与制造核查的工程归档不一致")
    _delivery(report, config.get("required_evidence", []))
    review = bool(
        report["archive_issues"]
        or conflicts
        or plan["bridge_warnings"]
        or counts["orphan_poured"]
        or report["missing_evidence"]
        or report.get("drive", {}).get("ok", True) is not True
        or report.get("materials", {}).get("status", "CHECKED") != "CHECKED"
    )
    stale = False
    if "expected" in paths:
        # 对目录工程必须绑定实际 PCB 快照，主索引自身不包含走线。
        if paths["expected"].samefile(source) or paths["expected"].suffix.lower() == ".eprj3":
            raise ValueError("expected 请用独立 PCB 文档或 .epro2 完整快照")
        report["routes"] = compare_routes(paths["expected"], source)
        review |= not report["routes"]["passed"]
    if "gerber" in paths:
        snap = source_read.snapshot
        if snap.archive_sha256 != g["baseline"]:
            raise ValueError("取出图几何时归档已变化")
        host = next(d for d in snap.documents if d.uuid == g["pcb_id"])
        report["copper"] = inspect_copper(
            paths["gerber"], b, rows, layers, plan["kelvin_pairs"], copper_shapes(host, set(layers))
        )
        review |= report["copper"]["status"] != "CHECKED"
    for evidence in report["evidence"]:
        stale |= evidence["status"] == "STALE"
        review |= evidence["status"] != "MATCHED" or not evidence.get("summary", {}).get(
            "clean", True
        )
    if "previous" in paths:
        report["delta"] = _delta(json.loads(paths["previous"].read_text("utf-8-sig")), report)
        stale |= report["delta"]["outdated"]
    for item, record in zip(config.get("evidence", []), report["evidence"], strict=True):
        if _sha(_file(base, item["path"])) != record["sha256"]:
            raise ValueError("核查期间证据已变化，请按新版本重新采集")
    for kind, info in report.get("materials", {}).get("sources", {}).items():
        if _sha(_file(base, config["materials"][kind])) != info["sha256"]:
            raise ValueError("核查期间物料输入发生变化，本次结果已作废")
    if (
        any(_sha(v) != hashes[k] for k, v in paths.items())
        or _load_snapshot(source).archive_sha256 != identity["archive_sha256"]
    ):
        raise ValueError("核查期间输入发生变化，本次结果已作废")
    report["status"] = (
        "STALE"
        if stale
        else "REVIEW"
        if review
        else "CHECKED"
        if "gerber" in paths
        else "ARCHIVE_ONLY"
    )
    return report


def compact(r: Row) -> Row:
    from .drive_review import compact as drive_compact

    copper = r.get("copper", {})
    issues = copper.get("issues", [])
    return dict(
        status=r["status"],
        runtime_version=__version__,
        layers=r["layers"],
        archive=r["identity"]["archive_sha256"][:16],
        counts={k: v for k, v in r["counts"].items() if type(v) is int},
        equal_routes=r.get("routes", {}).get("passed"),
        copper=copper.get("status"),
        issues=len(issues),
        first=issues[:2],
        risk_count=len(r["risks"]),
        risk_groups=len(r["risk_groups"]),
        blocked_pour_nets=r["blocked_pour_nets"],
        risk_summary=r["risk_summary"],
        archive_issues=r["archive_issues"][:2],
        evidence={e["kind"]: e["status"] for e in r["evidence"]},
        materials=r.get("materials"),
        **({"drive": drive_compact(r["drive"])} if "drive" in r else {}),
        required_evidence=r.get("required_evidence", []),
        missing_evidence=r.get("missing_evidence", []),
        quote_status=r.get("quote_status", "NOT_PROVIDED"),
        drc=next((e["summary"] for e in r["evidence"] if e["kind"] == "drc"), None),
        delta=r.get("delta"),
    )
