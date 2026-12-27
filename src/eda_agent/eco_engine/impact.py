"""从已裁定分区的内部投影分析移除通道的影响，绝不产生删除指令。"""

from collections.abc import Mapping
from dataclasses import dataclass, field

from contracts import ModulePartitionResult
from eda_agent.module_engine.hierarchy import module_identities


@dataclass(frozen=True)
class Ownership:
    graph_digest: str
    partition_digest: str
    exclusive: Mapping[str, tuple[str, ...]]
    shared: tuple[str, ...]
    pending: tuple[str, ...]
    unassigned: tuple[str, ...]
    requires_confirmation: bool

    module_uids: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_partition(cls, partition: ModulePartitionResult) -> "Ownership":
        return cls(
            partition.graph_digest,
            partition.partition_digest,
            {m.module_id: tuple(m.member_component_ids) for m in partition.modules},
            tuple(partition.shared_component_ids),
            tuple(a.component_unique_id for a in partition.ambiguous_components),
            tuple(partition.unassigned_component_ids),
            partition.requires_user_confirmation,
            module_identities(partition),
        )

    def resolve(self, keys: frozenset[str]) -> frozenset[str]:
        aliases = {uid: k for k, uid in self.module_uids.items()}
        if len(aliases) != len(self.module_uids) or aliases.keys() & self.exclusive.keys():
            raise ValueError("模块身份冲突")
        result = frozenset(aliases.get(k, k) for k in keys)
        if len(result) != len(keys):
            raise ValueError("模块重复")
        return result

    def check(self, entities: frozenset[str]) -> None:
        if not entities or any(not key.strip() for key in entities):
            raise ValueError("缺少物理实体")
        if any(not name.strip() for name in self.exclusive):
            raise ValueError("模块身份为空")
        seen: set[str] = set()
        for group in (*self.exclusive.values(), self.shared, self.pending, self.unassigned):
            members = set(group)
            if len(group) != len(members) or members & seen:
                raise ValueError("归属重复")
            seen.update(members)
        if seen != entities:
            raise ValueError("归属与实体全集不一致")
        if self.requires_confirmation is not False or self.pending:
            raise ValueError("存在待裁定项或保护范围不清")


@dataclass(frozen=True)
class Impact:
    removed: frozenset[str]
    protected: frozenset[str]
    protected_shared: frozenset[str]
    internal_nets: frozenset[str]
    boundary_nets: frozenset[str]
    isolated_pins: frozenset[tuple[str, str]]
    module_uids: tuple[str, ...] = ()


def analyze_removal(
    *,
    graph_digest: str,
    expected_partition_digest: str,
    entities: frozenset[str],
    ownership: Ownership,
    selected_modules: frozenset[str],
    nets: Mapping[str, tuple[tuple[str, str], ...]],
    coverage_complete: bool,
) -> Impact:
    """网络键为已消歧网络身份，端点为物理件及作用域引脚键。仅报告单端残余。"""
    if not selected_modules:
        raise ValueError("未明确选择有效模块")
    return _analyze_scope(
        graph_digest=graph_digest,
        expected_partition_digest=expected_partition_digest,
        entities=entities,
        ownership=ownership,
        selected_modules=selected_modules,
        nets=nets,
        coverage_complete=coverage_complete,
    )


def _analyze_scope(
    *,
    graph_digest: str,
    expected_partition_digest: str,
    entities: frozenset[str],
    ownership: Ownership,
    selected_modules: frozenset[str],
    nets: Mapping[str, tuple[tuple[str, str], ...]],
    coverage_complete: bool,
) -> Impact:
    if (
        not graph_digest.strip()
        or not expected_partition_digest.strip()
        or graph_digest != ownership.graph_digest
        or expected_partition_digest != ownership.partition_digest
    ):
        raise ValueError("图或分区摘要不一致")
    ownership.check(entities)
    selected_modules = ownership.resolve(selected_modules)
    if coverage_complete is not True:
        raise ValueError("网络覆盖不足")
    if any(not k.strip() or not ownership.exclusive.get(k) for k in selected_modules):
        raise ValueError("未明确选择有效模块")
    removed = frozenset(uid for key in selected_modules for uid in ownership.exclusive[key])
    internal: set[str] = set()
    boundary: set[str] = set()
    isolated: set[tuple[str, str]] = set()
    seen: set[tuple[str, str]] = set()
    for net, endpoints in nets.items():
        if not net.strip() or not endpoints:
            raise ValueError("网络身份或端点缺失")
        for uid, pin in endpoints:
            if uid not in entities or not pin.strip() or (uid, pin) in seen:
                raise ValueError("端点缺失或重复")
            seen.add((uid, pin))
        remaining = [endpoint for endpoint in endpoints if endpoint[0] not in removed]
        if len(remaining) == len(endpoints):
            continue
        if remaining:
            boundary.add(net)
            if len(remaining) == 1:
                isolated.add(remaining[0])
        else:
            internal.add(net)
    return Impact(
        removed,
        entities - removed,
        frozenset(ownership.shared),
        frozenset(internal),
        frozenset(boundary),
        frozenset(isolated),
        tuple(
            sorted(ownership.module_uids[k] for k in selected_modules if k in ownership.module_uids)
        ),
    )
