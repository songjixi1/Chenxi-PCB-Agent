from collections import Counter

import pytest

from eda_agent.circuit_graph.evidence import (
    Terminal,
    compare_connections,
    local_branches,
    require_snapshot,
)


def test_versions() -> None:
    require_snapshot({"S": "1", "B": "2"}, {"B": "2"}, archive_project="P", live_project="P")
    for live in ({"S": "2"}, {"other": "1"}):
        with pytest.raises(ValueError, match="DOCUMENT_VERSION_CONFLICT"):
            require_snapshot({"S": "1"}, live, archive_project="P", live_project="P")
    with pytest.raises(ValueError):
        require_snapshot({"S": ""}, {}, archive_project="P", live_project="P")


def test_reused_ids_do_not_prove_same_project() -> None:
    with pytest.raises(ValueError, match="PROJECT_IDENTITY_MISMATCH"):
        require_snapshot({"B": "1"}, {"B": "1"}, archive_project="P", live_project="Q")


def test_local_connectivity_is_not_global_net() -> None:
    a, b, c = Terminal("S", "A", "1"), Terminal("S", "B", "1"), Terminal("T", "A", "1")
    pins = frozenset((a, b, c))
    rows = [("S", "w", "g", a), ("S", "w", "g", b), ("T", "w", "g", c), ("S", "w", "h", a)]
    branches = local_branches(rows + rows, pins)
    assert [b.pins for b in branches] == [{a, b}, {a}, {c}]
    assert branches == local_branches(reversed(rows), pins)
    with pytest.raises(ValueError):
        local_branches([("S", "w", "g", c)], pins)


def test_one_to_many_and_empty_missing_conflict() -> None:
    a, b, c = (Terminal("S", "U", i) for i in "123")
    p, q, r, s, t = (Terminal("B", "U", i) for i in "pqrst")
    report = compare_connections(
        [(a, "N"), (b, ""), (c, None)],
        [(p, "N"), (q, "n"), (r, ""), (s, ""), (t, None)],
        [(a, p), (a, q), (b, r), (c, s)],
    )
    assert [x.state for x in report.checks] == ["同网", "冲突", "均空", "缺证", "无映射"]
    assert not report.unmatched_pins


def test_one_pad_multiple_candidates_kept() -> None:
    a, b, p = Terminal("S", "U", "1"), Terminal("T", "U", "1"), Terminal("B", "U", "p")
    result = compare_connections([(a, "N"), (b, "N")], [(p, "N")], [(a, p), (b, p)])
    assert result.checks[0].state == "多解"
    assert result.checks[0].candidates == result.unmatched_pins == (a, b)
    with pytest.raises(ValueError):
        compare_connections([(a, "N"), (a, "N")], [], [])
    with pytest.raises(ValueError):
        compare_connections([(a, "N")], [(p, "N")], [(b, p)])
    with pytest.raises(ValueError):
        compare_connections([(a, "  ")], [], [])


def test_synthetic_counts_only() -> None:
    """按索引的计数合成，验证统计口径。未使用真实拓扑或标识。"""
    pins = [Terminal("S", "U", str(i)) for i in range(287)]
    pads = [Terminal("B", "U", str(i)) for i in range(287)]
    left = ["N"] * 277 + [""] * 8 + ["X"] * 2
    right = ["N"] * 277 + [""] * 8 + ["Y"] * 2
    result = compare_connections(
        zip(pins, left, strict=True), zip(pads, right, strict=True), zip(pins, pads, strict=True)
    )
    assert Counter(x.state for x in result.checks) == {"同网": 277, "均空": 8, "冲突": 2}
