from dataclasses import replace

import pytest

from eda_agent.eco_engine.impact import Impact, Ownership, analyze_removal

BASE = Ownership("g", "p", {"M": ("A", "B"), "K": ("C",)}, ("S",), (), ("X",), False)
NETS = {
    "inside": (("A", "1"), ("B", "1")),
    "signal": (("C", "1"), ("B", "2")),
    "shared": (("S", "1"), ("A", "2"), ("C", "2")),
    "other": (("X", "1"), ("S", "2")),
}


def analyze(
    partition: Ownership = BASE,
    *,
    coverage: bool = True,
    nets: dict[str, tuple[tuple[str, str], ...]] | None = None,
) -> Impact:
    return analyze_removal(
        graph_digest="g",
        expected_partition_digest="p",
        entities=frozenset("ABCSX"),
        ownership=partition,
        selected_modules=frozenset({"M"}),
        nets=NETS if nets is None else nets,
        coverage_complete=coverage,
    )


def test_analysis_preserves_other_shared_and_unassigned() -> None:
    result = analyze()
    assert result.removed == {"A", "B"}
    assert result.protected == {"C", "S", "X"}
    assert result.protected_shared == {"S"}
    assert result.internal_nets == {"inside"}
    assert result.boundary_nets == {"signal", "shared"}
    assert result.isolated_pins == {("C", "1")}


@pytest.mark.parametrize(
    "partition",
    [
        replace(BASE, graph_digest="old"),
        replace(BASE, partition_digest="old"),
        replace(BASE, shared=("A",)),
        replace(BASE, shared=("Y",)),
        replace(BASE, pending=("X",), unassigned=()),
        replace(BASE, requires_confirmation=True),
        replace(BASE, exclusive={"M": ("A", "A"), "K": ("C",)}),
        replace(BASE, exclusive={"K": ("A", "B", "C")}),
    ],
)
def test_invalid_or_unresolved_partition(partition: Ownership) -> None:
    with pytest.raises(ValueError):
        analyze(partition)


def test_bad_coverage_or_duplicate_endpoint() -> None:
    with pytest.raises(ValueError):
        analyze(coverage=False)
    with pytest.raises(ValueError):
        analyze(nets={**NETS, "duplicate": (("C", "1"),)})
    with pytest.raises(ValueError):
        analyze(nets={"empty": ()})
