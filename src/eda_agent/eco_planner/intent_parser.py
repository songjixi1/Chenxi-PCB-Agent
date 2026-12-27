"""自然语言 ECO 改版需求确定性结构化解析器（结合可选 AISuggestion 校验，绝不扩权）。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from contracts import (
    AISuggestion,
    AISuggestionKind,
    ModulePartitionResult,
    UnifiedCircuitGraph,
)

# 匹配中文或英文改值表达，支持指定原值和省略原值两种写法。
_CN_VALUE_EDIT_RE = re.compile(
    r"(?:把|将)?\s*([A-Za-z0-9_-]+)\s*(?:的(?:阻值|容值|参数|值))?\s*"
    r"(?:从\s*([0-9A-Za-z.+/_Ωµμ-]+)\s*)?(?:改为|改成|调整为|替换为|修改为)\s*([0-9A-Za-z.+/_Ωµμ-]+)",
    re.I,
)
_EN_VALUE_EDIT_RE = re.compile(
    r"(?:change|set|update)\s+([A-Za-z0-9_-]+)\s*"
    r"(?:from\s+([0-9A-Za-z.+/_Ωµμ-]+)\s+)?to\s+([0-9A-Za-z.+/_Ωµμ-]+)",
    re.I,
)
_EQ_VALUE_EDIT_RE = re.compile(r"\b([A-Za-z][A-Za-z0-9_-]*)\s*=\s*([0-9][0-9A-Za-z.+/_Ωµμ-]*)\b")
_REMOVE_CLAUSE_RE = re.compile(
    r"(?:移除|裁掉|删除|去掉|裁剪|\b(?:remove|delete|drop)\b)[ \t]*([^，。,;；\n]*)",
    re.I,
)

# 禁止 AI 建议中混入越权字段。
_FORBIDDEN_SUGGESTION_KEYS: frozenset[str] = frozenset(
    {"operations", "typed_operations", "script", "code", "approved", "accepted", "cli"}
)


@dataclass(frozen=True, slots=True)
class ParsedValueEdit:
    """结构化后的单个器件参数修改项。"""

    component_unique_id: str
    designator: str
    before_value: str
    after_value: str


@dataclass(frozen=True, slots=True)
class StructuredEcoIntent:
    """确定性结构化后的 ECO 改版需求。"""

    raw_intent: str
    remove_module_ids: tuple[str, ...]
    value_edits: tuple[ParsedValueEdit, ...]
    unresolved_mentions: tuple[str, ...]
    matched_suggestion_ids: tuple[str, ...]


def _resolve_component_token(
    token: str,
    graph: UnifiedCircuitGraph,
) -> str | None:
    matches = [
        uid
        for uid, comp in graph.components.items()
        if uid == token or comp.designator.casefold() == token.casefold()
    ]
    return matches[0] if len(matches) == 1 else None


def _parse_value_edits_from_text(
    text: str,
    graph: UnifiedCircuitGraph,
    unresolved: list[str],
) -> list[ParsedValueEdit]:
    seen_targets: dict[str, str] = {}
    edits: list[ParsedValueEdit] = []

    def _register(token: str, stated_before: str | None, after: str) -> None:
        uid = _resolve_component_token(token, graph)
        if uid is None:
            unresolved.append(f"未定位到唯一器件: {token}")
            return
        after_clean = after.strip()
        comp = graph.components[uid]
        observed = comp.value
        if observed is None or not observed.strip():
            unresolved.append(f"器件 {comp.designator} ({uid}) 缺少当前基线参数值")
            return
        if stated_before is not None and stated_before.strip() != observed.strip():
            raise ValueError(
                f"器件 {comp.designator} 声明原值 {stated_before!r} 与图内实测值 {observed!r} 不一致"
            )
        if uid in seen_targets:
            if seen_targets[uid] != after_clean:
                raise ValueError(
                    f"器件 {comp.designator} ({uid}) 存在冲突的目标参数值: "
                    f"{seen_targets[uid]!r} vs {after_clean!r}"
                )
            return
        seen_targets[uid] = after_clean
        edits.append(
            ParsedValueEdit(
                component_unique_id=uid,
                designator=comp.designator,
                before_value=observed.strip(),
                after_value=after_clean,
            )
        )

    for pattern in (_CN_VALUE_EDIT_RE, _EN_VALUE_EDIT_RE):
        for m in pattern.finditer(text):
            _register(m.group(1), m.group(2), m.group(3))

    for m in _EQ_VALUE_EDIT_RE.finditer(text):
        _register(m.group(1), None, m.group(2))

    return edits


def _parse_removed_modules_from_text(
    text: str,
    partition: ModulePartitionResult,
    unresolved: list[str],
) -> list[str]:
    found: list[str] = []
    # 模块 ID 与名称只接受完整匹配，拒绝同名、前缀命中和只解析出部分目标的列表。
    aliases: dict[str, set[str]] = {}
    for mod in partition.modules:
        for alias in (mod.module_id, mod.name):
            aliases.setdefault(alias, set()).add(mod.module_id)
    for match in _REMOVE_CLAUSE_RE.finditer(text):
        clause = match.group(1).strip().removesuffix(".")
        if re.search(r"(?:不|不要|不用|无需|禁止|别|\bnot)\s*$", text[: match.start()], re.I):
            unresolved.append(f"裁剪描述包含否定语义，请明确指定范围: {clause}")
            continue
        targets = (
            [clause]
            if clause in aliases
            else re.split(r"\s*(?:和|及|与|、|\band\b)\s*", clause, flags=re.I)
        )
        for token in targets:
            if token not in aliases:
                token = re.sub(r"^(?:模块\s*|modules?\s+)", "", token, flags=re.I)
            ids = aliases.get(token, set())
            if len(ids) != 1:
                unresolved.append(f"未能将裁剪描述精确映射到唯一模块: {token or clause}")
            elif (module_id := next(iter(ids))) not in found:
                found.append(module_id)
    return found


def unparsed_intent_fragments(
    text: str, *, explicit_remove: bool, explicit_values: bool
) -> list[str]:
    """仅作原文覆盖披露，保留未识别的要求及显式参数覆盖的自然语言片段。"""
    if not explicit_remove:
        text = _REMOVE_CLAUSE_RE.sub("", text)
    if not explicit_values:
        for pattern in (_CN_VALUE_EDIT_RE, _EN_VALUE_EDIT_RE, _EQ_VALUE_EDIT_RE):
            text = pattern.sub("", text)
    return [
        fragment.strip()
        for fragment in re.split(r"[，。,;；\n]", text)
        if fragment.strip().casefold() not in {"", "并", "同时", "并且", "and"}
    ]


def _validate_eco_suggestions(
    suggestions: list[AISuggestion] | None,
    *,
    remove_modules: tuple[str, ...],
    value_edits: tuple[ParsedValueEdit, ...],
) -> tuple[str, ...]:
    """仅核对合法 ECO_INTENT 建议是否与已确定的结构化意图一致，绝不采纳越权载荷。"""
    if not suggestions:
        return ()
    expected_remove = list(remove_modules)
    expected_values = [
        {"uid": e.component_unique_id, "before": e.before_value, "after": e.after_value}
        for e in value_edits
    ]
    matched: list[str] = []
    seen_ids: set[str] = set()
    for item in suggestions:
        if item.suggestion_id in seen_ids:
            continue
        seen_ids.add(item.suggestion_id)
        if item.kind != AISuggestionKind.ECO_INTENT or not item.schema_valid:
            continue
        if _FORBIDDEN_SUGGESTION_KEYS & set(item.payload.keys()):
            continue
        s_remove = item.payload.get("remove_modules", [])
        s_values = item.payload.get("values", [])
        if s_remove == expected_remove and s_values == expected_values:
            matched.append(item.suggestion_id)
    return tuple(matched)


def parse_eco_intent(
    user_intent: str,
    graph: UnifiedCircuitGraph,
    partition: ModulePartitionResult,
    *,
    explicit_remove_modules: tuple[str, ...] | None = None,
    explicit_value_edits: tuple[tuple[str, str, str], ...] | None = None,
    suggestions: list[AISuggestion] | None = None,
) -> StructuredEcoIntent:
    """将自然语言或显式改版参数结构化为确定性 StructuredEcoIntent。"""
    cleaned_intent = user_intent.strip()
    if not cleaned_intent:
        raise ValueError("改版需求 user_intent 不得为空")

    unresolved: list[str] = []
    mod_ids_valid = {m.module_id for m in partition.modules}

    if explicit_remove_modules is not None:
        remove_list: list[str] = []
        for mid in explicit_remove_modules:
            if mid not in mod_ids_valid:
                unresolved.append(f"指定移除模块不存在: {mid}")
            elif mid not in remove_list:
                remove_list.append(mid)
    else:
        remove_list = _parse_removed_modules_from_text(cleaned_intent, partition, unresolved)

    if explicit_value_edits is not None:
        value_list: list[ParsedValueEdit] = []
        seen_uids: set[str] = set()
        for uid_or_ref, before_val, after_val in explicit_value_edits:
            uid = _resolve_component_token(uid_or_ref, graph)
            if uid is None:
                unresolved.append(f"指定改值器件不存在: {uid_or_ref}")
                continue
            if uid in seen_uids:
                raise ValueError(f"重复指定器件改值目标: {uid}")
            seen_uids.add(uid)
            comp = graph.components[uid]
            value_list.append(
                ParsedValueEdit(
                    component_unique_id=uid,
                    designator=comp.designator,
                    before_value=before_val.strip(),
                    after_value=after_val.strip(),
                )
            )
    else:
        value_list = _parse_value_edits_from_text(cleaned_intent, graph, unresolved)

    remove_tuple = tuple(remove_list)
    value_tuple = tuple(value_list)
    matched_suggestions = _validate_eco_suggestions(
        suggestions,
        remove_modules=remove_tuple,
        value_edits=value_tuple,
    )
    return StructuredEcoIntent(
        raw_intent=cleaned_intent,
        remove_module_ids=remove_tuple,
        value_edits=value_tuple,
        unresolved_mentions=tuple(unresolved),
        matched_suggestion_ids=matched_suggestions,
    )
