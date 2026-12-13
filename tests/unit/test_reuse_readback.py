"""合成双实例读回。网络标识均为测试内的作用域键。"""

from dataclasses import replace

import pytest

from eda_agent.safe_executor.move_preflight import Placement
from eda_agent.safe_executor.reuse_readback import (
    EndpointKey,
    EndpointRead,
    InstanceExpectation,
    NetworkRule,
    ReceiptFacts,
    reuse_blockers,
)

TEMPLATE = {
    EndpointKey("device", "PIN", "s"): "signal",
    EndpointKey("device", "PAD", "s1"): "signal",
    EndpointKey("device", "PAD", "s2"): "signal",
    EndpointKey("device", "PIN", "p"): "power",
    EndpointKey("device", "PAD", "p"): "power",
    EndpointKey("device", "PIN", "unused"): "",
    EndpointKey("device", "PAD", "unused"): "",
}
GLOBAL = NetworkRule(
    "GLOBAL_POWER", "common", "domain", "approved", True, True, frozenset({"supply"})
)


def instance(namespace: str, x: float) -> InstanceExpectation:
    return InstanceExpectation(
        namespace,
        "page-" + namespace,
        {"device": "unit-" + namespace},
        {"device": Placement(x, -10, "Bottom", 90)},
        {"signal": NetworkRule("INSTANCE_PORT", namespace + "-data"), "power": GLOBAL},
    )


FIRST = instance("first", 10)
SECOND = instance("second", 110)
BOTH = (FIRST, SECOND)


def observe() -> ReceiptFacts:
    rows = []
    outside = {"bus": frozenset({"supply"})}
    positions = {}
    for item in BOTH:
        uid = item.members["device"]
        positions[uid] = item.placements["device"]
        for key, net in TEMPLATE.items():
            code = {"signal": "net-" + item.namespace, "power": "bus", "": ""}[net]
            if net == "signal":
                outside[code] = frozenset()
            rows.append(
                EndpointRead(
                    item.namespace,
                    key,
                    item.page if key.kind == "PIN" else "pcb",
                    uid,
                    key.local_id,
                    code,
                    item.networks[net].expected_name if net else "",
                    True,
                )
            )
    return ReceiptFacts(
        "target", "board", "pcb", "HOST_PCB", positions, tuple(rows), outside, True, False
    )


READ = observe()


def errors(
    actual: ReceiptFacts = READ, instances: tuple[InstanceExpectation, ...] = BOTH
) -> frozenset[str]:
    return reuse_blockers(
        project="target",
        board="board",
        host="pcb",
        template=TEMPLATE,
        instances=instances,
        actual=actual,
    )


def reroute(index: int, new: EndpointRead) -> ReceiptFacts:
    rows = list(READ.endpoints)
    rows[index] = new
    return replace(READ, endpoints=tuple(rows))


def test_two_instances_and_one_shared_domain() -> None:
    assert not errors()
    assert not errors(replace(READ, endpoints=READ.endpoints[::-1]), BOTH[::-1])


def test_one_instance_cannot_prove_two() -> None:
    limited = replace(
        READ,
        endpoints=READ.endpoints[: len(TEMPLATE)],
        outside={k: v for k, v in READ.outside.items() if k != "net-second"},
        placements={"unit-first": READ.placements["unit-first"]},
    )
    assert not errors(limited, (FIRST,))
    assert "端点覆盖不足" in errors(limited)


def test_same_name_split_and_distinct_name_short() -> None:
    split = reroute(2, replace(READ.endpoints[2], connection_id="other"))
    assert "实例网络分裂或缺证" in errors(split)
    short = tuple(
        replace(row, connection_id="net-first") if row.connection_id == "net-second" else row
        for row in READ.endpoints
    )
    assert "存在未批准的网络合并" in errors(replace(READ, endpoints=short))
    separated = tuple(
        replace(row, connection_id="other")
        if row.namespace == "first" and row.connection_id == "bus"
        else row
        for row in READ.endpoints
    )
    assert "已确认共享网络分裂" in errors(replace(READ, endpoints=separated))


@pytest.mark.parametrize(
    "row",
    [
        replace(READ.endpoints[0], document="definition"),
        replace(READ.endpoints[0], target_uid="unit-second"),
        replace(READ.endpoints[0], mapping_verified=False),
        replace(READ.endpoints[0], name=None),
        replace(READ.endpoints[0], connection_id=None),
        replace(READ.endpoints[0], name="net-first"),
    ],
)
def test_invalid_endpoint(row: EndpointRead) -> None:
    assert errors(reroute(0, row))


def test_pad_cannot_cover_another_or_replace_empty_evidence() -> None:
    assert errors(reroute(2, replace(READ.endpoints[2], target_local_id="s1")))
    assert errors(reroute(2, READ.endpoints[1]))
    assert errors(reroute(5, replace(READ.endpoints[5], name=None)))
    assert errors(reroute(6, replace(READ.endpoints[6], connection_id="bus")))


@pytest.mark.parametrize(
    "bad",
    [
        replace(READ, host_kind="CBB_PCB_DEF"),
        replace(READ, project="source"),
        replace(READ, board="other"),
        replace(READ, host="another"),
        replace(READ, new_violations=True),
        replace(READ, coverage_verified=False),
        replace(READ, new_violations=None),
        replace(READ, outside={**READ.outside, "bus": frozenset()}),
        replace(READ, outside={**READ.outside, "net-first": frozenset({"unexpected"})}),
    ],
)
def test_wrong_target_or_outside_connection(bad: ReceiptFacts) -> None:
    assert errors(bad)


@pytest.mark.parametrize(
    "changed",
    [
        Placement(10, -10, "Top", 90),
        Placement(10, -10, "Bottom", 0),
        Placement(10.000101, -10, "Bottom", 90),
        Placement(10, 10, "Bottom", 90),
    ],
)
def test_relative_placement_after_transform(changed: Placement) -> None:
    assert errors(replace(READ, placements={**READ.placements, "unit-first": changed}))
    assert not errors(
        replace(
            READ,
            placements={
                **READ.placements,
                "unit-first": replace(changed, x_mil=10.0001, y_mil=-10, side="Bottom", angle=90),
            },
        )
    )


@pytest.mark.parametrize(
    "rule",
    [
        replace(GLOBAL, confirmed=False),
        replace(GLOBAL, domain=""),
        replace(GLOBAL, category="PRIVATE"),
        replace(GLOBAL, category="INSTANCE_PORT"),
        replace(GLOBAL, category="ISOLATED_DOMAIN"),
        replace(GLOBAL, category="USER_SPECIFIED"),
    ],
)
def test_reject_automatic_sharing(rule: NetworkRule) -> None:
    altered = tuple(replace(i, networks={**i.networks, "power": rule}) for i in BOTH)
    assert "网络映射未授权" in errors(instances=altered)


def test_explicit_user_mapping_and_domain_conflicts() -> None:
    mapped = replace(GLOBAL, category="USER_SPECIFIED", allow_auto_merge=False)
    altered = tuple(replace(i, networks={**i.networks, "power": mapped}) for i in BOTH)
    assert not errors(instances=altered)
    wrong = replace(SECOND, networks={**SECOND.networks, "power": replace(GLOBAL, domain="other")})
    assert "共享组域或确认范围冲突" in errors(instances=(FIRST, wrong))
    same = replace(SECOND, networks=FIRST.networks)
    assert "实例端口命名冲突" in errors(instances=(FIRST, same))


@pytest.mark.parametrize(
    "second",
    [
        FIRST,
        replace(SECOND, page="pcb"),
        replace(SECOND, members=FIRST.members),
        replace(SECOND, placements={}),
        replace(SECOND, networks={}),
    ],
)
def test_incomplete_or_overlapping_instances(second: InstanceExpectation) -> None:
    with pytest.raises(ValueError):
        errors(instances=(FIRST, second))


def test_partial_pin_to_pad_coverage_in_template() -> None:
    missing = {
        pin: net for pin, net in TEMPLATE.items() if not (pin.kind == "PAD" and net == "signal")
    }
    with pytest.raises(ValueError, match="引脚或焊盘"):
        reuse_blockers(
            project="target",
            board="board",
            host="pcb",
            template=missing,
            instances=BOTH,
            actual=READ,
        )


def test_same_external_terminal_cannot_belong_to_independent_ports() -> None:
    outside = {**READ.outside, "net-first": frozenset({"supply"})}
    first = replace(
        FIRST,
        networks={
            **FIRST.networks,
            "signal": replace(
                FIRST.networks["signal"], confirmed=True, allowed_external=frozenset({"supply"})
            ),
        },
    )
    assert "外部端点同时属于不同网络" in errors(replace(READ, outside=outside), (first, SECOND))
