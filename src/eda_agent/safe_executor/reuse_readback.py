"""对照接收工程已审批范围，核验 CBB 实例读回。只处理独立对齐后的事实，不推断分类或生成布局。"""

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
from typing import Literal

from .move_preflight import Placement


@dataclass(frozen=True, slots=True)
class EndpointKey:
    member: str
    kind: Literal["PIN", "PAD"]
    local_id: str


@dataclass(frozen=True, slots=True)
class NetworkRule:
    category: Literal[
        "PRIVATE", "GLOBAL_POWER", "ISOLATED_DOMAIN", "INSTANCE_PORT", "USER_SPECIFIED"
    ]
    expected_name: str
    domain: str | None = None
    # 同一个显式共享组要求各实例有一致的域、名称和确认依据。
    share_group: str | None = None
    confirmed: bool = False
    allow_auto_merge: bool = False
    allowed_external: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class InstanceExpectation:
    namespace: str
    page: str
    # 由已核实的源到副本映射得到，定位使用副本实际 UID。
    members: Mapping[str, str]
    placements: Mapping[str, Placement]
    networks: Mapping[str, NetworkRule]


@dataclass(frozen=True, slots=True)
class EndpointRead:
    namespace: str
    source: EndpointKey
    document: str
    target_uid: str
    target_local_id: str
    # 工程内经原理图及 PCB 映射核实的连接身份，不以网名代替。
    connection_id: str | None
    name: str | None
    mapping_verified: bool


@dataclass(frozen=True, slots=True)
class ReceiptFacts:
    project: str
    board: str
    host: str
    host_kind: str
    placements: Mapping[str, Placement]
    endpoints: tuple[EndpointRead, ...]
    # 各实际网络的实例外端点全集，空集合与缺失严格区分。
    outside: Mapping[str, frozenset[str]]
    coverage_verified: bool
    new_violations: bool | None


def _same(left: Placement, right: Placement) -> bool:
    return (
        left.valid()
        and right.valid()
        and left.side == right.side
        and left.angle == right.angle
        and all(
            abs(Fraction(str(a)) - Fraction(str(b))) <= Fraction(1, 10000)
            for a, b in ((left.x_mil, right.x_mil), (left.y_mil, right.y_mil))
        )
    )


def _rule_ok(rule: NetworkRule) -> bool:
    isolated = rule.category in ("INSTANCE_PORT", "PRIVATE")
    if rule.category not in (
        "PRIVATE",
        "INSTANCE_PORT",
        "GLOBAL_POWER",
        "ISOLATED_DOMAIN",
        "USER_SPECIFIED",
    ):
        return False
    if (
        not rule.expected_name.strip()
        or any(not key.strip() for key in rule.allowed_external)
        or type(rule.allow_auto_merge) is not bool
        or type(rule.confirmed) is not bool
    ):
        return False
    if rule.category != "GLOBAL_POWER" and rule.allow_auto_merge:
        return False
    if rule.category == "PRIVATE" and rule.allowed_external:
        return False
    if rule.share_group is not None and (isolated or not rule.share_group.strip()):
        return False
    if rule.share_group is not None or rule.category == "USER_SPECIFIED" or rule.allow_auto_merge:
        if rule.confirmed is not True or not rule.domain or not rule.domain.strip():
            return False
    if rule.allowed_external and rule.confirmed is not True:
        return False
    return True


def reuse_blockers(
    *,
    project: str,
    board: str,
    host: str,
    template: Mapping[EndpointKey, str],
    instances: tuple[InstanceExpectation, ...],
    actual: ReceiptFacts,
) -> frozenset[str]:
    """覆盖一个或多个实例。空网以空串表示，缺证、网名分裂和跨实例短接分别记录。"""
    errors: set[str] = set()
    if not all(v.strip() for v in (project, board, host)) or (
        actual.project,
        actual.board,
        actual.host,
        actual.host_kind,
    ) != (project, board, host, "HOST_PCB"):
        errors.add("宿主板身份不符")
    if actual.coverage_verified is not True or actual.new_violations is not False:
        errors.add("覆盖未核实或新增违规")
    members = {k.member for k in template}
    nets = {net for net in template.values() if net}
    if (
        not instances
        or not template
        or any(
            not key.member.strip()
            or not key.local_id.strip()
            or key.kind not in ("PIN", "PAD")
            or not isinstance(net, str)
            or (net and not net.strip())
            for key, net in template.items()
        )
    ):
        raise ValueError("实例或模板端点范围无效")
    endpoint_kinds: dict[tuple[str, str], set[str]] = defaultdict(set)
    for pin, net in template.items():
        endpoint_kinds[pin.member, net].add(pin.kind)
    if any(kinds != {"PIN", "PAD"} for kinds in endpoint_kinds.values()):
        raise ValueError("模板缺少引脚或焊盘")
    expected: dict[tuple[str, EndpointKey], tuple[str, str, str]] = {}
    rules: dict[tuple[str, str], NetworkRule] = {}
    placed: dict[str, Placement] = {}
    namespaces: set[str] = set()
    for item in instances:
        if (
            not item.namespace.strip()
            or item.namespace in namespaces
            or not item.page.strip()
            or item.page == host
            or item.members.keys() != members
            or item.placements.keys() != members
            or item.networks.keys() != nets
        ):
            raise ValueError("实例命名空间或覆盖范围无效")
        namespaces.add(item.namespace)
        for member_key, uid in item.members.items():
            if not uid.strip() or uid in placed:
                raise ValueError("实例物理件身份重复或缺失")
            placed[uid] = item.placements[member_key]
        for net, rule in item.networks.items():
            if not _rule_ok(rule):
                errors.add("网络映射未授权")
            rules[item.namespace, net] = rule
        for pin, net in template.items():
            doc = item.page if pin.kind == "PIN" else host
            expected[item.namespace, pin] = (doc, item.members[pin.member], net)
    if actual.placements.keys() != placed.keys() or any(
        not _same(value, actual.placements[uid]) for uid, value in placed.items()
    ):
        errors.add("位置、板面、角度或实体范围不符")
    seen: set[tuple[str, EndpointKey]] = set()
    physical: set[tuple[str, str, str, str]] = set()
    connections: dict[tuple[str, str], set[str]] = defaultdict(set)
    for row in actual.endpoints:
        keypair = (row.namespace, row.source)
        target = (row.document, row.target_uid, row.source.kind, row.target_local_id)
        if (
            keypair not in expected
            or keypair in seen
            or target in physical
            or row.mapping_verified is not True
            or not row.target_local_id.strip()
        ):
            errors.add("端点多解、缺证或范围不符")
            continue
        seen.add(keypair)
        physical.add(target)
        doc, uid, net = expected[keypair]
        if (row.document, row.target_uid) != (doc, uid):
            errors.add("端点跨页或归属错误")
        if not net:
            if row.name != "" or row.connection_id != "":
                errors.add("显式空网变化或缺证")
            continue
        rule = rules[row.namespace, net]
        if row.name != rule.expected_name or not row.connection_id or not row.connection_id.strip():
            errors.add("网络名称不符或缺少连接身份")
            continue
        connections[row.namespace, net].add(row.connection_id)
    if seen != expected.keys():
        errors.add("端点覆盖不足")
    # 同一共享组应只有一个连接身份，其他每一条网应拥有独立的连接身份。
    by_group: dict[tuple[str, ...], set[str]] = defaultdict(set)
    by_connection: dict[str, set[tuple[str, ...]]] = defaultdict(set)
    definitions: dict[tuple[str, ...], NetworkRule] = {}
    names: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for key, rule in rules.items():
        names[rule.expected_name].add(key)
        ids = connections[key]
        if len(ids) != 1:
            errors.add("实例网络分裂或缺证")
        group = ("share", rule.share_group) if rule.share_group else ("local", *key)
        if definitions.setdefault(group, rule) != rule:
            errors.add("共享组域或确认范围冲突")
        by_group[group].update(ids)
        for net_id in ids:
            by_connection[net_id].add(group)
            if actual.outside.get(net_id) != rule.allowed_external:
                errors.add("外部连接范围漂移或缺证")
    if any(
        len(keys) > 1 and any(rules[k].category == "INSTANCE_PORT" for k in keys)
        for keys in names.values()
    ):
        errors.add("实例端口命名冲突")
    if any(len(ids) > 1 for ids in by_group.values()):
        errors.add("已确认共享网络分裂")
    if any(len(groups) > 1 for groups in by_connection.values()):
        errors.add("存在未批准的网络合并")
    external: dict[str, str] = {}
    for network, end_keys in actual.outside.items():
        if any(external.setdefault(endpoint, network) != network for endpoint in end_keys):
            errors.add("外部端点同时属于不同网络")
    if actual.outside.keys() != by_connection.keys():
        errors.add("网络覆盖不足或超出核验范围")
    return frozenset(errors)
