"""Search for sums of the anonymous totals that tell what a few tasks used (#652).

The totals are linear equations for the resource-seconds of the tasks, with
the values of the TES instances, which admins know, as coefficients. So the
sums that are given tell something about a few tasks only if a combination of
them has coefficients other than 0 for these tasks alone.
"""

from collections.abc import Callable
from fractions import Fraction
import itertools
import random
from typing import Any, NamedTuple

import mongomock
from pymongo import MongoClient
import pytest

from pro_tes.accounting import report
from pro_tes.accounting.report import aggregate_totals, usage_totals
from tests.accounting.test_report import factors, request

MIN_TASKS = 5
SUMS = ("cpu_core_seconds", "ram_gb_seconds", "energy_kwh", "g_co2e")

Totals = Callable[..., dict[str, Any]]


class Group(NamedTuple):
    """Tasks with the same values of their TES instance.

    Attributes:
        tasks: Number of tasks.
        core: Power per CPU core; `None` without estimate.
        ram: Power per GB of RAM.
        intensity: Carbon intensity; `None` if unknown.
        with_ram: Whether the tasks requested RAM.
    """

    tasks: int
    core: int | None
    ram: float
    intensity: int | None
    with_ram: bool


def rank(rows: list[list[Fraction]]) -> int:
    """Get the rank of a matrix, exactly.

    Args:
        rows: Rows of the matrix.

    Returns:
        The rank.
    """
    rows, found = [list(row) for row in rows], 0
    for column in range(len(SUMS)):
        pivot = next((i for i in range(found, len(rows)) if rows[i][column]), None)
        if pivot is None:
            continue
        rows[found], rows[pivot] = rows[pivot], rows[found]
        for index in range(found + 1, len(rows)):
            factor = rows[index][column] / rows[found][column]
            rows[index] = [
                a - factor * b for a, b in zip(rows[index], rows[found], strict=True)
            ]
        found += 1
    return found


def solvable(groups: list[Group], totals: dict[str, Any]) -> list[Group] | None:
    """Find few tasks that a combination of the given sums is about.

    Args:
        groups: Groups of tasks.
        totals: Their totals.

    Returns:
        Groups with fewer than `MIN_TASKS` tasks in total; `None` if none.
    """
    # per group, what a core-second and a GB-second add to the sums given
    added: list[list[list[Fraction]]] = []
    for group in groups:
        core, ram = Fraction(group.core or 0), Fraction(group.ram if group.core else 0)
        intensity = group.intensity or 0
        rows = [[Fraction(1), Fraction(0), core, core * intensity]]
        if group.with_ram:
            rows.append([Fraction(0), Fraction(1), ram, ram * intensity])
        added.append(
            [
                [
                    value if totals[name] is not None else Fraction(0)
                    for name, value in zip(SUMS, row, strict=True)
                ]
                for row in rows
            ]
        )
    every = rank([row for rows in added for row in rows])
    for size in range(1, len(groups) + 1):
        for few in itertools.combinations(range(len(groups)), size):
            others = [r for i, rows in enumerate(added) if i not in few for r in rows]
            if (
                sum(groups[i].tasks for i in few) < MIN_TASKS
                and rank(others) < every  # a combination is 0 for the others only
            ):
                return [groups[i] for i in few]
    return None


def totals_of(groups: list[Group], totals: Totals = aggregate_totals) -> dict[str, Any]:
    """Get the anonymous totals of groups of tasks.

    Args:
        groups: Groups of tasks.
        totals: Function that gets the totals.

    Returns:
        The totals.
    """
    client: MongoClient[dict[str, Any]] = mongomock.MongoClient()
    usage = client.db.usage
    for index, group in enumerate(groups):
        values = group.core and factors(
            power_per_core=group.core,
            power_per_gb=group.ram,
            pue=1.0,
            carbon_intensity=group.intensity,
        )
        for number in range(group.tasks):
            request(
                usage,
                f"T{index}-{number}",
                # not one core each: the run time would be withheld, too
                cpu_cores=2 + 2 * (number % 2),
                ram_gb=8 if group.with_ram else None,
                footprint=values or None,
            )
    return totals(usage, min_tasks=MIN_TASKS)


def random_groups(rnd: random.Random) -> list[Group]:
    """Get random groups of tasks, with few different values.

    Args:
        rnd: Random number generator.

    Returns:
        Up to 6 groups with at least `MIN_TASKS` tasks in total.
    """
    # often the same core power, and RAM power in proportion to it
    cores = rnd.choice([[10], [5, 10, 12, 20]])
    intensities: list[int | None] = [100, 200]
    if rnd.random() < 0.5:
        intensities += [None, 0, 50]
    proportional = rnd.random() < 0.5
    requested = rnd.choice([[False], [True], [False, True]])
    groups: list[Group] = []
    while sum(group.tasks for group in groups) < MIN_TASKS:
        groups = []
        for _ in range(rnd.randint(1, 6)):
            core = rnd.choice(cores)
            same_ratio = proportional and rnd.random() < 0.75
            groups.append(
                Group(
                    tasks=rnd.choice([1, 1, 2, 3, 5, 6, 9, 12]),
                    core=core if rnd.random() < 0.75 else None,
                    ram=core / 16 if same_ratio else rnd.choice([0.5, 1.0]),
                    intensity=rnd.choice(intensities),
                    with_ram=rnd.choice(requested),
                )
            )
    return groups


@pytest.mark.parametrize("latest", [1000, 7])
def test_sums_not_solvable(monkeypatch: pytest.MonkeyPatch, latest: int) -> None:
    """No combination of the given sums is about a few tasks only."""
    monkeypatch.setattr(report, "LATEST", latest)
    rnd = random.Random(652)  # noqa: S311
    given = 0
    for _ in range(200):
        groups = random_groups(rnd)
        totals = totals_of(groups)
        assert solvable(groups, totals) is None, groups
        given += totals["g_co2e"] is not None
    # the rules don't just withhold everything
    assert given > 40


def test_search_finds_solvable_sums() -> None:
    """The search finds sums that can be solved if none are withheld."""

    def all_given(usage: Any, min_tasks: int) -> dict[str, Any]:
        """Get the totals without withholding any."""
        return usage_totals(usage)[0]

    rnd = random.Random(652)  # noqa: S311
    scenarios = [random_groups(rnd) for _ in range(100)]
    found = [solvable(groups, totals_of(groups, all_given)) for groups in scenarios]
    assert sum(few is not None for few in found) > 30


@pytest.mark.parametrize(
    "groups",
    [
        # the same values for CPU cores, but not for RAM
        [
            Group(12, 8, 0.5, 100, True),
            Group(5, 16, 1.0, 200, True),
            Group(3, 16, 0.5, 200, True),
        ],
        # only two tasks with these values requested RAM
        [
            Group(2, 12, 0.5, 200, True),
            Group(3, 12, 0.5, 200, False),
            Group(12, 12, 1.0, 100, True),
        ],
    ],
)
def test_few_tasks_with_other_ram_values(groups: list[Group]) -> None:
    """Few tasks with other values for RAM can't be solved for."""
    assert solvable(groups, totals_of(groups)) is None


def test_timed_tasks_without_estimate_dont_hide_others() -> None:
    """Tasks without estimate don't count as tasks with other values."""
    groups = [
        Group(10, 10, 0.5, 100, True),
        Group(5, None, 0.5, None, True),
        Group(1, 20, 0.5, 100, True),
    ]
    totals = totals_of(groups)
    assert totals["energy_tasks"] == 11
    assert totals["energy_kwh"] is None
    assert totals["g_co2e"] is None


@pytest.mark.parametrize(
    ("rule", "groups"),
    [
        (
            "core_energy",
            [
                Group(5, 5, 0.5, 100, False),
                Group(9, 5, 0.3125, 0, False),
                Group(3, 10, 0.625, 100, False),
            ],
        ),
        (
            "core_values",
            [
                Group(5, 10, 0.5, 100, False),
                Group(5, 10, 1.0, 100, False),
                Group(8, 16, 0.5, 50, False),
                Group(1, 4, 0.5, 150, False),
            ],
        ),
        (
            "intensity",
            [
                Group(6, 10, 0.625, 100, False),
                Group(12, 5, 1.0, 100, False),
                Group(3, 10, 0.5, 200, False),
                Group(6, None, 0.5, 200, False),
            ],
        ),
        (
            "ram_energy",
            [
                Group(2, 10, 0.5, 100, True),
                Group(5, 10, 1.0, 100, True),
                Group(3, 10, 0.5, 200, False),
            ],
        ),
        (
            "ram_emissions",
            [
                Group(10, 10, 0.5, 100, True),
                Group(6, 5, 0.5, 200, False),
                Group(2, 5, 0.5, 200, True),
            ],
        ),
    ],
)
def test_rules_needed(
    monkeypatch: pytest.MonkeyPatch, rule: str, groups: list[Group]
) -> None:
    """Sums could be solved for a few tasks without the rule, but not with it."""
    assert solvable(groups, totals_of(groups)) is None
    others = {name: value for name, value in report.LEFT.items() if name != rule}
    monkeypatch.setattr(report, "LEFT", others)
    assert solvable(groups, totals_of(groups)) is not None
