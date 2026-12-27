"""M6 离线研究工程上下文自动发现与实时 AI 实验会话记录器。

设计目标：
- 让大模型与工程师彻底告别冗长的证据路径参数：自动发现 `.work/evidence/` 下标准研究数据包，
  自动配套加载 `bottom_pads.json` 与适配器导出的标准化 `prohibited_regions.json`（绝不手写解析 `.epro2`）。
- 真实记录每一次通过受控 CLI 执行的现场实验（时间戳、意图、命令、通过/拒绝状态、指标变化与位姿明细），
  供交互式演示台 `render-demo` 实时展示。
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class EvidenceBundleInfo:
    evidence_dir: str
    bundle_name: str
    project_name: str
    project_uuid: str
    component_count: int
    track_count: int
    via_count: int
    unrouted_benchmark: bool
    has_bottom_pads: bool
    has_prohibited_regions: bool
    is_active: bool


def _workspace_evidence_root(workspace_root: Path | None = None) -> Path:
    base = workspace_root or Path.cwd()
    return base / ".work" / "evidence"


def discover_evidence_bundles(workspace_root: Path | None = None) -> list[EvidenceBundleInfo]:
    """扫描 `.work/evidence/` 下全部有效离线研究包（含 graph.json 与 capture.json）。"""
    ev_root = _workspace_evidence_root(workspace_root)
    if not ev_root.is_dir():
        return []

    active_dir: str | None = None
    active_file = ev_root / "active_workspace.json"
    if active_file.is_file():
        try:
            active_raw = json.loads(active_file.read_text(encoding="utf-8"))
            if isinstance(active_raw, dict) and active_raw.get("evidence_dir"):
                active_dir = str(Path(active_raw["evidence_dir"]).resolve())
        except json.JSONDecodeError:
            active_dir = None

    bundles: list[EvidenceBundleInfo] = []
    for child in sorted(ev_root.iterdir(), reverse=True):
        if not child.is_dir():
            continue
        graph_path = child / "graph.json"
        capture_path = child / "capture.json"
        if not graph_path.is_file() or not capture_path.is_file():
            continue
        try:
            g = json.loads(graph_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        proj = g.get("project") or {}
        routing = g.get("pcb_routing_summary") or {}
        tracks = int(routing.get("track_count", 0))
        vias = int(routing.get("via_count", 0))
        resolved = str(child.resolve())
        bundles.append(
            EvidenceBundleInfo(
                evidence_dir=resolved,
                bundle_name=child.name,
                project_name=str(proj.get("project_name") or child.name),
                project_uuid=str(proj.get("project_uuid") or ""),
                component_count=len(g.get("components") or {}),
                track_count=tracks,
                via_count=vias,
                unrouted_benchmark=(tracks == 0 and vias == 0),
                has_bottom_pads=(child / "bottom_pads.json").is_file(),
                has_prohibited_regions=(child / "prohibited_regions.json").is_file(),
                is_active=(active_dir is not None and resolved == active_dir),
            )
        )

    # 优先顺序：显式激活 > 无布线基准且数据齐全 > 无布线基准 > 时间目录名倒序
    bundles.sort(
        key=lambda b: (
            b.is_active,
            b.unrouted_benchmark and b.has_bottom_pads,
            b.unrouted_benchmark,
            b.bundle_name,
        ),
        reverse=True,
    )
    return bundles


def set_active_evidence_dir(evidence_dir: Path, workspace_root: Path | None = None) -> Path:
    """将指定研究包设为当前默认活跃工程上下文。"""
    resolved = evidence_dir.resolve()
    if not (resolved / "graph.json").is_file() or not (resolved / "capture.json").is_file():
        raise ValueError(f"目录 {resolved} 缺少 graph.json 或 capture.json")
    ev_root = _workspace_evidence_root(workspace_root)
    ev_root.mkdir(parents=True, exist_ok=True)
    active_file = ev_root / "active_workspace.json"
    active_file.write_text(
        json.dumps(
            {
                "evidence_dir": str(resolved),
                "updated_at": datetime.now(UTC).isoformat(),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return resolved


def resolve_evidence_dir(
    explicit: Path | None = None,
    workspace_root: Path | None = None,
) -> Path:
    """若未显式传入 `--evidence`，自动发现并选中默认离线研究工程包。"""
    if explicit is not None:
        return explicit.resolve()
    bundles = discover_evidence_bundles(workspace_root)
    if not bundles:
        raise ValueError(
            "未自动发现有效研究数据包（.work/evidence/*/graph.json + capture.json），请显式传入 --evidence"
        )
    return Path(bundles[0].evidence_dir)


def load_standardized_prohibited_regions(
    evidence_dir: Path,
) -> tuple[tuple[float, float, float, float], ...]:
    """仅读取由权威适配器导出的标准化禁区 JSON（绝不在业务/CLI层重解析 .epro2）。"""
    proh_file = evidence_dir / "prohibited_regions.json"
    if not proh_file.is_file():
        return ()
    raw = json.loads(proh_file.read_text(encoding="utf-8"))
    boxes_raw = raw.get("boxes_mil", []) if isinstance(raw, dict) else []
    boxes: list[tuple[float, float, float, float]] = []
    for item in boxes_raw:
        if isinstance(item, (list, tuple)) and len(item) == 4:
            boxes.append((float(item[0]), float(item[1]), float(item[2]), float(item[3])))
    return tuple(boxes)


def default_session_path(workspace_root: Path | None = None) -> Path:
    return _workspace_evidence_root(workspace_root) / "m4c_demo" / "live_experiments.json"


class SandboxSessionStore:
    """持久化记录本次现场 AI 自主实验会话，供实时刷新到交互式演示台。"""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"schema": "ai-hardware-agent.live-session.v1", "experiments": []}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("experiments"), list):
                return data
        except json.JSONDecodeError:
            pass
        return {"schema": "ai-hardware-agent.live-session.v1", "experiments": []}

    def list_experiments(self) -> list[dict[str, Any]]:
        exps = self.load().get("experiments", [])
        return list(exps) if isinstance(exps, list) else []

    def clear(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(
                {"schema": "ai-hardware-agent.live-session.v1", "experiments": []},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    def append_experiment(
        self,
        *,
        kind: str,
        label: str,
        user_intent: str,
        command: str,
        evidence_dir: str,
        accepted: bool | None,
        summary_text: str,
        result: dict[str, Any],
        moves: list[dict[str, Any]] | None = None,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        doc = self.load()
        exps: list[dict[str, Any]] = doc["experiments"]
        exp_id = f"exp-{len(exps) + 1:02d}"
        entry = {
            "id": exp_id,
            "timestamp": datetime.now(UTC).isoformat(),
            "kind": kind,
            "label": label,
            "user_intent": user_intent,
            "command": command,
            "evidence_dir": evidence_dir,
            "context": context or {},
            "accepted": accepted,
            "summary_text": summary_text,
            "moves": moves or [],
            "result": result,
        }
        exps.append(entry)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        return entry


def build_research_context(
    *,
    project_uuid: str,
    graph_digest: str,
    pad_metric_grade: str,
    verified_pad_count: int,
    prohibited_regions_count: int,
) -> dict[str, Any]:
    """构造用于防口径混用与工程切换过滤的最小研究上下文指纹。"""
    return {
        "project_uuid": project_uuid,
        "graph_digest": graph_digest,
        "pad_metric_grade": pad_metric_grade,
        "verified_pad_count": verified_pad_count,
        "prohibited_regions_count": prohibited_regions_count,
    }


def context_matches(saved: dict[str, Any] | None, current: dict[str, Any]) -> bool:
    """严格校验历史记录/预设与当前研究上下文（工程身份+图摘要+焊盘口径+禁区数）完全一致。"""
    if not isinstance(saved, dict) or not saved:
        return False
    return all(saved.get(k) == current.get(k) for k in current)


def bundles_to_dicts(bundles: list[EvidenceBundleInfo]) -> list[dict[str, Any]]:
    return [asdict(b) for b in bundles]
