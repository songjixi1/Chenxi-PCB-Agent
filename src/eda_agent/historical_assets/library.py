"""个人硬件设计资产库：本地 JSON 持久化、检索、版本、审核、删除与重复建议。"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from pydantic import Field

from . import device_terms
from .miner import compute_content_digest
from .models import (
    AssetCategory,
    AssetManifest,
    AssetManifestEntry,
    AssetMatch,
    AssetProvenance,
    CircuitAsset,
    QualityLevel,
    ReviewRecord,
    SearchResult,
    ValidationStatus,
    utc_now,
)
from .storage import atomic_write_json, ensure_safe_name, library_layout, read_json

_QUALITY_ORDER: dict[QualityLevel, int] = {
    QualityLevel.UNVERIFIED: 0,
    QualityLevel.PARSED: 1,
    QualityLevel.REVIEWED: 2,
    QualityLevel.ELECTRICALLY_VERIFIED: 3,
    QualityLevel.BOARD_TESTED: 4,
}
_AI_REVIEWER_PREFIXES = (
    "ai-",
    "ai_",
    "agent-",
    "agent_",
    "llm-",
    "llm_",
    "codex",
    "antigravity",
    "gemini",
    "gpt",
    "bot-",
    "bot_",
    "auto-",
    "auto_",
)
_CATEGORY_ALIASES: dict[AssetCategory, tuple[str, ...]] = {
    AssetCategory.MCU: device_terms.MCU_ALIASES,
    AssetCategory.POWER: ("电源", "供电", "降压", "buck", "ldo", "稳压", "dc-dc", "dcdc"),
    AssetCategory.MOTOR_DRIVER: ("电机", "电机驱动", "四轮", "pwm", "h桥", "步进", "驱动"),
    AssetCategory.COMMUNICATION: (
        "rs485",
        "rs-485",
        "通信",
        "串口",
        "can",
        "usb",
        "uart",
        "i2c",
        "spi",
    ),
    AssetCategory.SIGNAL_ACQUISITION: ("采集", "采样", "电流", "电压", "监测", "传感"),
    AssetCategory.PROTECTION: ("保护", "过流", "过压", "反接", "esd", "tvs", "浪涌"),
    AssetCategory.ANALOG: ("运放", "模拟", "滤波", "信号调理", "比较器"),
    AssetCategory.LOGIC: ("逻辑", "缓冲", "反相", "电平转换", "门电路"),
}


def _normalize_component_label(asset: CircuitAsset, index: int) -> str:
    component = asset.components[index]
    label = (
        component.mpn
        or component.part_name
        or component.value
        or component.device_uuid
        or component.unique_id
    )
    return re.sub(r"\s+", " ", label.strip().lower())


def _asset_signature(asset: CircuitAsset) -> set[str]:
    labels = {_normalize_component_label(asset, index) for index in range(len(asset.components))}
    return labels


def _jaccard(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    union = left | right
    if not union:
        return 0.0
    return len(left & right) / len(union)


def _tokenize_query(query: str) -> list[str]:
    lowered = query.strip().lower()
    tokens = [
        token
        for token in re.split(r"[\s,，;；、/|()（）\[\]【】]+", lowered)
        if token and not token.isdigit()
    ]
    # 中文查询常连写，补充长度 >=2 的子串命中由全文包含判断兜底。
    return tokens or ([lowered] if lowered else [])


class _LegacyProvenance(AssetProvenance):
    # 旧提取器没有归属字段。按当时的字段集重算摘要，不能为旧记录补造绑定。
    ownership: None = Field(default=None, exclude=True)


class _LegacySnapshot(CircuitAsset):
    provenance: _LegacyProvenance


def _require_current_asset(asset: CircuitAsset) -> None:
    if asset.provenance.extractor_version == "0.1.0" and asset.provenance.ownership is None:
        raise ValueError("旧版资产缺少归属绑定，仅供历史查看，请重新挖掘")


def _read_snapshot(path: Path, asset_id: str, *, allow_legacy: bool = False) -> CircuitAsset:
    raw = json.loads(path.read_text(encoding="utf-8"))
    asset = CircuitAsset.model_validate(raw)
    if not allow_legacy:
        _require_current_asset(asset)
    elif (
        asset.provenance.extractor_version == "0.1.0"
        and "ownership" not in asset.provenance.model_fields_set
    ):
        asset = _LegacySnapshot.model_validate(raw)
    if asset.asset_id != asset_id or asset.content_digest != compute_content_digest(asset):
        raise ValueError(f"资产 {asset_id} 的身份或内容摘要不符，不能沿用旧证据")
    return asset


def _has_review(asset: CircuitAsset) -> bool:
    return (
        bool(asset.review_history)
        or asset.quality_level not in (QualityLevel.UNVERIFIED, QualityLevel.PARSED)
        or asset.validation_status
        not in (ValidationStatus.UNVERIFIED, ValidationStatus.NEEDS_REVIEW)
    )


class AssetLibrary:
    """轻量本地资产库。所有写入使用原子替换并保留版本/审核痕迹。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.paths = library_layout(root)
        self.load_errors: list[str] = []

    def list_standalone_modules(self) -> list[dict[str, Any]]:
        """逐包验证，列出全部独立版本。"""
        from .extraction import list_standalone_modules

        return list_standalone_modules(self.root)

    def load_standalone_module(self, module_id: str, revision: int | None = None) -> dict[str, Any]:
        """省略版本时读取最新版本，损坏时不静默降级。"""
        from .extraction import load_standalone_module

        return load_standalone_module(self.root, module_id, revision)

    def search_standalone_modules(self, query: str = "") -> list[dict[str, Any]]:
        """按用途、适用条件、端口、型号和元件等卡片字段检索。"""
        terms = _tokenize_query(query)
        results = []
        for card in self.list_standalone_modules():
            fields = [
                card[k]
                for k in (
                    "module_id",
                    "name",
                    "summary",
                    "applicable_conditions",
                    "ports",
                    "components",
                    "maturity",
                )
            ]
            content = json.dumps(fields, ensure_ascii=False).lower()
            if all(term in content for term in terms):
                results.append(card)
        return results

    def _asset_path(self, asset_id: str) -> Path:
        return self.paths["assets"] / f"{ensure_safe_name(asset_id)}.json"

    def _history_dir(self, asset_id: str) -> Path:
        return self.paths["asset_history"] / ensure_safe_name(asset_id)

    def _archive_revision(self, asset: CircuitAsset, *, prefix: str = "v") -> None:
        directory = self._history_dir(asset.asset_id)
        target = directory / f"{prefix}{asset.revision}.json"
        if prefix == "v" and target.exists():
            # 旧库在首次审核前已占用 vN.json。保留原件，单独保存最终审核快照。
            prior = _read_snapshot(target, asset.asset_id, allow_legacy=True)
            if prior.revision != asset.revision or prior.content_digest != asset.content_digest:
                raise ValueError("归档中已有相同版本号的不同内容")
            if prior == asset:
                return
            target = directory / f"final_v{asset.revision}.json"
        if target.exists():
            if _read_snapshot(target, asset.asset_id, allow_legacy=True) != asset:
                raise ValueError("同一归档位置已有不同快照，拒绝覆盖")
            return
        atomic_write_json(target, asset.model_dump(mode="json"))

    def _next_revision(self, asset_id: str) -> int:
        # 删除后同名重新入库也不能复用旧收藏的版本号。
        revisions = (
            int(match[1])
            for path in self._history_dir(asset_id).glob("*.json")
            if (match := re.fullmatch(r"(?:deleted_|final_)?v([0-9]+)", path.stem))
        )
        return max(revisions, default=0) + 1

    def get_revision(self, asset_id: str, revision: int, *, content_digest: str) -> CircuitAsset:
        """只读回查精确版本。历史记录仅用于溯源与比较，不能据此沿用审核或授权。"""
        if type(revision) is not int or revision < 1:
            raise ValueError("资产版本号必须为正整数")
        directory = self._history_dir(asset_id)
        for path in (
            self._asset_path(asset_id),
            directory / f"deleted_v{revision}.json",
            directory / f"final_v{revision}.json",
            directory / f"v{revision}.json",
        ):
            if not path.exists():
                continue
            asset = _read_snapshot(path, asset_id, allow_legacy=True)
            if path.parent == self.paths["assets"] and asset.revision != revision:
                continue
            if asset.revision != revision or asset.content_digest != content_digest:
                raise ValueError("资产版本或内容摘要与收藏不符")
            return asset
        raise FileNotFoundError(f"未找到资产 {asset_id} 的版本 {revision}")

    def list_assets(self) -> list[CircuitAsset]:
        assets: list[CircuitAsset] = []
        self.load_errors = []
        for path in sorted(self.paths["assets"].glob("*.json")):
            try:
                assets.append(_read_snapshot(path, path.stem))
            except Exception as exc:  # noqa: BLE001 - 单文件损坏不得拖垮整个库
                self.load_errors.append(f"{path.name}: {type(exc).__name__}: {exc}")
        return assets

    def get_asset(self, asset_id: str) -> CircuitAsset:
        return _read_snapshot(self._asset_path(asset_id), asset_id)

    def has_asset(self, asset_id: str) -> bool:
        return self._asset_path(asset_id).exists()

    def _write_asset(self, asset: CircuitAsset) -> None:
        atomic_write_json(self._asset_path(asset.asset_id), asset.model_dump(mode="json"))

    def _write_manifest(self, assets: list[CircuitAsset] | None = None) -> AssetManifest:
        items = assets if assets is not None else self.list_assets()
        entries = [
            AssetManifestEntry(
                asset_id=asset.asset_id,
                name=asset.name,
                category=asset.category,
                source_project=asset.source_project,
                source_sha256=asset.source_sha256,
                content_digest=asset.content_digest,
                revision=asset.revision,
                quality_level=asset.quality_level,
                validation_status=asset.validation_status,
                updated_at=asset.updated_at,
            )
            for asset in sorted(items, key=lambda item: item.asset_id)
        ]
        # 清单摘要也用于固定计划基线。同内容重扫不应单因生成时间变化而失效。
        raw = read_json(self.paths["manifest"])
        if raw is not None:
            try:
                previous = AssetManifest.model_validate(raw)
            except ValueError:
                pass
            else:
                if previous.asset_count == len(entries) and previous.assets == entries:
                    return previous
        manifest = AssetManifest(asset_count=len(entries), assets=entries)
        atomic_write_json(self.paths["manifest"], manifest.model_dump(mode="json"))
        return manifest

    def manifest(self) -> AssetManifest:
        raw = read_json(self.paths["manifest"])
        if raw is not None:
            try:
                return AssetManifest.model_validate(raw)
            except Exception:
                pass
        return self._write_manifest()

    def manifest_digest(self) -> str:
        manifest = self.manifest()
        payload = json.dumps(
            manifest.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def upsert_assets(self, incoming: list[CircuitAsset]) -> list[CircuitAsset]:
        """逐份重算内容摘要，审核只属于本库中已复核的那个版本。"""
        stored: list[CircuitAsset] = []
        now = utc_now()
        for asset in incoming:
            # model_copy(update=...) 不执行字段或成员一致性校验，且可能仍携带旧摘要。
            current = CircuitAsset.model_validate(asset.model_dump())
            _require_current_asset(current)
            digest = compute_content_digest(current)
            path = self._asset_path(current.asset_id)
            existing = (
                _read_snapshot(path, current.asset_id, allow_legacy=True) if path.exists() else None
            )
            if existing is not None and existing.content_digest == digest:
                # 仅允许无审核、无待核标记的记录升级为已解析。重扫也不能撤销拒绝。
                if (
                    not _has_review(existing)
                    and not _has_review(current)
                    and existing.quality_level == QualityLevel.UNVERIFIED
                    and current.quality_level == QualityLevel.PARSED
                    and existing.validation_status == ValidationStatus.UNVERIFIED
                    and current.validation_status == ValidationStatus.UNVERIFIED
                ):
                    existing = existing.model_copy(
                        update={"quality_level": QualityLevel.PARSED, "updated_at": now}
                    )
                    self._write_asset(existing)
                stored.append(existing)
                continue
            if existing is not None:
                self._archive_revision(existing)
            old_reviewed = existing is not None and _has_review(existing)
            needs_review = old_reviewed or _has_review(current)
            known_issues = list(current.known_issues)
            if old_reviewed:
                known_issues.append("源内容在人工审核后发生变化，历史审核结论不再适用，需重新审核")
            elif needs_review:
                known_issues.append("入库数据携带外部审核结论，需重新审核")
            stored_asset = current.model_copy(
                update={
                    "content_digest": digest,
                    "revision": (
                        existing.revision + 1 if existing else self._next_revision(current.asset_id)
                    ),
                    "created_at": existing.created_at if existing else now,
                    "updated_at": now,
                    "quality_level": (
                        QualityLevel.UNVERIFIED if needs_review else current.quality_level
                    ),
                    "validation_status": (
                        ValidationStatus.NEEDS_REVIEW if needs_review else current.validation_status
                    ),
                    "review_history": [],
                    "known_issues": sorted(dict.fromkeys(known_issues)),
                    "duplicate_suggestions": [],
                }
            )
            self._write_asset(stored_asset)
            stored.append(stored_asset)
        all_assets = self.reindex_duplicates()
        self._write_manifest(all_assets)
        by_id = {asset.asset_id: asset for asset in all_assets}
        return [by_id.get(asset.asset_id, asset) for asset in stored]

    def upsert_asset(self, asset: CircuitAsset) -> CircuitAsset:
        return self.upsert_assets([asset])[0]

    def reindex_duplicates(self) -> list[CircuitAsset]:
        """跨工程为同类别且成员器件签名高度相似的历史资产生成合并建议。"""
        assets = self.list_assets()
        signatures = {asset.asset_id: _asset_signature(asset) for asset in assets}
        by_category: dict[AssetCategory, list[CircuitAsset]] = {}
        for asset in assets:
            by_category.setdefault(asset.category, []).append(asset)
        suggestions: dict[str, list[str]] = {asset.asset_id: [] for asset in assets}
        for group in by_category.values():
            for i, left in enumerate(group):
                scored: list[tuple[float, str]] = []
                for right in group[i + 1 :]:
                    if left.source_project == right.source_project:
                        continue
                    similarity = _jaccard(signatures[left.asset_id], signatures[right.asset_id])
                    if left.subcategory != right.subcategory:
                        similarity -= 0.15
                    if similarity >= 0.5:
                        scored.append((similarity, right.asset_id))
                for right in group[:i]:
                    if left.source_project == right.source_project:
                        continue
                    similarity = _jaccard(signatures[left.asset_id], signatures[right.asset_id])
                    if left.subcategory != right.subcategory:
                        similarity -= 0.15
                    if similarity >= 0.5:
                        scored.append((similarity, right.asset_id))
                scored.sort(key=lambda item: (-item[0], item[1]))
                suggestions[left.asset_id] = [asset_id for _score, asset_id in scored[:8]]
        changed = False
        updated: list[CircuitAsset] = []
        for asset in assets:
            new_value = suggestions.get(asset.asset_id, [])
            if new_value != asset.duplicate_suggestions:
                asset = asset.model_copy(update={"duplicate_suggestions": new_value})
                self._write_asset(asset)
                changed = True
            updated.append(asset)
        if changed:
            self._write_manifest(updated)
        return updated

    def refresh_manifest(self) -> AssetManifest:
        return self._write_manifest(self.list_assets())

    @staticmethod
    def _validate_reviewer(reviewer: str) -> str:
        cleaned = reviewer.strip()
        if not cleaned or cleaned.lower().startswith(_AI_REVIEWER_PREFIXES):
            raise ValueError("严禁空白或 AI/Agent 标识代替工程师进行人工审核")
        return cleaned

    def review_asset(
        self,
        asset_id: str,
        *,
        decision: str,
        reviewer: str,
        note: str = "",
        evidence: list[str] | None = None,
    ) -> CircuitAsset:
        """人工审核：仅 REVIEWED / ELECTRICALLY_VERIFIED / BOARD_TESTED / REJECTED。"""
        cleaned_reviewer = self._validate_reviewer(reviewer)
        normalized = decision.strip().upper()
        allowed = {
            "REVIEWED": (QualityLevel.REVIEWED, ValidationStatus.REVIEWED),
            "ELECTRICALLY_VERIFIED": (
                QualityLevel.ELECTRICALLY_VERIFIED,
                ValidationStatus.ELECTRICALLY_VERIFIED,
            ),
            "BOARD_TESTED": (QualityLevel.BOARD_TESTED, ValidationStatus.BOARD_TESTED),
        }
        if normalized not in allowed and normalized != "REJECTED":
            raise ValueError("审核决定必须为 REVIEWED/ELECTRICALLY_VERIFIED/BOARD_TESTED/REJECTED")
        if normalized in ("ELECTRICALLY_VERIFIED", "BOARD_TESTED") and not (evidence or []):
            raise ValueError("电气验证/板级测试等级必须提供可追溯测试证据引用")
        asset = self.get_asset(asset_id)
        previous_quality = asset.quality_level
        if normalized == "REJECTED":
            new_quality = QualityLevel.UNVERIFIED
            validation = ValidationStatus.NEEDS_REVIEW
            issues = sorted(
                dict.fromkeys([*asset.known_issues, f"人工审核拒绝：{note or '未提供说明'}"])
            )
        else:
            new_quality, validation = allowed[normalized]
            issues = list(asset.known_issues)
        record = ReviewRecord(
            reviewer=cleaned_reviewer,
            reviewed_at=utc_now(),
            decision=normalized,
            note=note,
            previous_quality=previous_quality,
            new_quality=new_quality,
            evidence=list(evidence or []),
        )
        self._archive_revision(asset, prefix=f"before_review_{len(asset.review_history) + 1}_v")
        updated = asset.model_copy(
            update={
                "quality_level": new_quality,
                "validation_status": validation,
                "known_issues": issues,
                "review_history": [*asset.review_history, record],
                "updated_at": utc_now(),
            }
        )
        updated = updated.model_copy(update={"content_digest": compute_content_digest(updated)})
        self._write_asset(updated)
        self._write_manifest()
        return updated

    def delete_asset(self, asset_id: str) -> None:
        asset = self.get_asset(asset_id)
        self._archive_revision(asset, prefix="deleted_v")
        path = self._asset_path(asset_id)
        path.unlink()
        assets = self.reindex_duplicates()
        self._write_manifest(assets)

    def search(
        self,
        query: str = "",
        *,
        category: AssetCategory | None = None,
        limit: int = 20,
    ) -> SearchResult:
        """轻量关键词 + 功能类别别名检索，不虚构语义匹配分数。"""
        assets = self.list_assets()
        tokens = _tokenize_query(query)
        scored: list[tuple[float, CircuitAsset, list[str], list[str], list[str]]] = []
        for asset in assets:
            if category is not None and asset.category != category:
                continue
            haystack_parts = [
                asset.name,
                asset.category.value,
                asset.subcategory or "",
                asset.source_project_name,
                " ".join(asset.tags),
                " ".join(asset.known_issues),
                " ".join(port.net_name for port in asset.external_ports),
                " ".join(
                    f"{component.designator} {component.mpn or ''} {component.part_name or ''} "
                    f"{component.value or ''} {' '.join(component.device_tags)}"
                    for component in asset.components
                ),
                json.dumps(asset.electrical_params, ensure_ascii=False),
            ]
            haystack = " ".join(haystack_parts).lower()
            score = 0.0
            text_hit = False
            alias_hit = False
            matched: list[str] = []
            if query.strip() and query.strip().lower() in haystack:
                score += 5.0
                text_hit = True
                matched.append(query.strip())
            for token in tokens:
                if token and token in haystack:
                    score += 2.0
                    text_hit = True
                    matched.append(token)
            if category is None and query.strip():
                for alias_category, aliases in _CATEGORY_ALIASES.items():
                    if (
                        any(alias in query.lower() for alias in aliases)
                        and asset.category == alias_category
                    ):
                        score += 4.0
                        alias_hit = True
                        matched.append(f"category:{alias_category.value}")
            if not query.strip() and score == 0:
                score = 1.0
            if score <= 0:
                continue
            reasons = []
            if matched:
                reasons.append("命中检索词：" + "、".join(dict.fromkeys(matched)))
            if asset.evidence:
                reasons.append(asset.evidence[0].summary)
            caveats = list(asset.known_issues[:3])
            if asset.validation_status == ValidationStatus.NEEDS_REVIEW:
                caveats.insert(0, "确定性发现阶段标记 NEEDS_REVIEW")
            if alias_hit and not text_hit:
                caveats.insert(0, "仅按功能类别别名召回，尚未证明具体协议、电压、电流与接口兼容")
            scored.append(
                (
                    score
                    + 0.2 * _QUALITY_ORDER.get(asset.quality_level, 0)
                    + 0.05 * asset.confidence,
                    asset,
                    list(dict.fromkeys(matched)),
                    reasons,
                    caveats,
                )
            )
        scored.sort(
            key=lambda row: (-row[0], -_QUALITY_ORDER.get(row[1].quality_level, 0), row[1].asset_id)
        )
        matches = [
            AssetMatch(
                asset_id=asset.asset_id,
                name=asset.name,
                category=asset.category,
                score=round(score, 3),
                quality_level=asset.quality_level,
                matched_terms=matched,
                reasons=reasons,
                caveats=caveats,
            )
            for score, asset, matched, reasons, caveats in scored[:limit]
        ]
        return SearchResult(
            query=query,
            category=category,
            total=len(scored),
            matches=matches,
        )


def category_aliases() -> dict[AssetCategory, tuple[str, ...]]:
    return dict(_CATEGORY_ALIASES)


def library_statistics(root: Path) -> dict[str, Any]:
    library = AssetLibrary(root)
    assets = library.list_assets()
    by_category: dict[str, int] = {}
    by_quality: dict[str, int] = {}
    by_project: dict[str, int] = {}
    for asset in assets:
        by_category[asset.category.value] = by_category.get(asset.category.value, 0) + 1
        by_quality[asset.quality_level.value] = by_quality.get(asset.quality_level.value, 0) + 1
        by_project[asset.source_project] = by_project.get(asset.source_project, 0) + 1
    return {
        "asset_count": len(assets),
        "by_category": dict(sorted(by_category.items())),
        "by_quality": dict(sorted(by_quality.items())),
        "by_project": dict(sorted(by_project.items())),
        "load_errors": library.load_errors,
        "manifest_digest": library.manifest_digest(),
    }
