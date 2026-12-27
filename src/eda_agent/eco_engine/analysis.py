"""先解析稳定身份，再调用只读变更规划器。"""

import re
from pathlib import Path
from typing import Any

from contracts import ModulePartitionResult, UnifiedCircuitGraph
from eda_agent.eco_planner.additions import AddComponent
from eda_agent.module_engine.hierarchy import module_identities

Edits = tuple[tuple[str, str, str], ...]


def analyze_changes(
    graph: UnifiedCircuitGraph,
    partition: ModulePartitionResult,
    intent: str,
    *,
    remove_modules: tuple[str, ...] | None = None,
    value_edits: Edits | None = None,
    source: Path | None = None,
    add_components: list[AddComponent] | None = None,
    model_edits: Edits = (),
) -> dict[str, Any]:
    from eda_agent.eco_planner.change_record import build_change_record

    ids = module_identities(partition)
    aliases = {v: k for k, v in ids.items()}
    normalized = intent
    if remove_modules is not None:
        remove_modules = tuple(aliases.get(k, k) for k in remove_modules)
    else:
        normalized = re.sub(
            r"(?<![A-Za-z0-9_-])hmt-[0-9a-f]{24}(?![A-Za-z0-9_-])",
            lambda match: aliases.get(match[0], match[0]),
            intent,
        )
    report = build_change_record(
        graph,
        partition,
        normalized,
        remove_modules=remove_modules,
        value_edits=value_edits,
        model_edits=model_edits,
        source=source,
        add_components=add_components,
    )
    report["intent"] = intent
    targets = {row["component_unique_id"] for row in report["affected_components"]}
    report["affected_modules"] = [
        dict(module_id=m.module_id, module_uid=ids[m.module_id])
        for m in partition.modules
        if targets.intersection(m.member_component_ids)
    ]
    return report
