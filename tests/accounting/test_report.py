"""Tests of the totals of the resources that tasks used: own, or anonymous."""

from datetime import UTC, datetime, timedelta, timezone
import sys
from typing import Any
from unittest.mock import Mock

from pymongo import MongoClient
from pymongo.collection import Collection
import pytest
import tes

from pro_tes.accounting import (
    aggregate_totals,
    own_usage_totals,
    usage_record,
    usage_totals,
)
from pro_tes.accounting.footprint import FootprintParameters
from pro_tes.accounting.report import SUMMED, task_usage, withhold_below
from pro_tes.accounting.transfer import input_transfer_estimate
from tests.accounting.test_transfer import provenance
from tests.conftest import DB

START = datetime(2026, 11, 1, tzinfo=UTC)
# Totals of the estimates of tasks without estimates
NO_ESTIMATES = {
    "energy_kwh": 0,
    "g_co2e": 0,
    "energy_tasks": 0,
    "g_co2e_tasks": 0,
    "g_co2e_live_tasks": 0,
}
# Fields of totals with the estimates of moved input data, without estimates
NO_TRANSFER = {
    "transfer_tasks": 0,
    "sized_inputs": 0,
    "unsized_inputs": 0,
    "input_bytes": 0,
    "located_input_bytes": 0,
    "transfer_site_tasks": 0,
    "local_input_bytes": 0,
    "cross_site_input_bytes": 0,
}
# Fields of totals with measured usage, without measured usage
NO_MEASURED = {"measured_tasks": 0, "measured_cpu_tasks": 0, "measured_cpu_seconds": 0}


def add(
    usage: Collection[dict[str, Any]],
    task_id: str,
    user_id: str | None,
    hours: float | None,
    day: int = 0,
    acting_for: str | None = None,
) -> None:
    """Store the record of a task with 1 CPU core, 2 GB RAM and 3 GB disk.

    Args:
        usage: Collection of the records.
        task_id: Identifier of the task.
        user_id: Owner of the task.
        hours: Run time of the task; `None` if unknown.
        day: Day after `START` on which the task started.
        acting_for: User that the service client owning the task ran it for.
    """
    start = START + timedelta(days=day)
    end = None if hours is None else start + timedelta(hours=hours)
    document = {
        "user_id": user_id,
        "acting_for": acting_for,
        "task": {
            "id": task_id,
            "resources": {"cpu_cores": 1, "ram_gb": 2, "disk_gb": 3},
        },
    }
    usage.insert_one(
        usage_record(
            document=document,
            logs=[tes.TaskLog(start_time=start, end_time=end)],
            backend="https://tes.example.org",
            state="COMPLETE",
            now=start + timedelta(days=1),
        )
    )


@pytest.fixture
def usage(mongo_client: MongoClient[dict[str, Any]]) -> Collection[dict[str, Any]]:
    """Collection of records of tasks of two users and one without owner."""
    collection = mongo_client[DB]["usage"]
    add(collection, "A1", "alice", 1)
    add(collection, "A2", "alice", 2, day=10)
    add(collection, "A3", "alice", None, day=20)
    add(collection, "B1", "bob", 0.5)
    add(collection, "X1", None, 1)
    return collection


def test_totals(usage: Collection[dict[str, Any]]) -> None:
    """Records are summed up per user, in the order of the users."""
    totals = usage_totals(usage)
    assert [total["user_id"] for total in totals] == [None, "alice", "bob"]
    alice = totals[1]
    assert alice == {
        "user_id": "alice",
        "tasks": 3,
        "untimed_tasks": 1,
        "wall_seconds": 3 * 3600.0,
        "cpu_core_seconds": 3 * 3600.0,
        "ram_gb_seconds": 6 * 3600.0,
        "disk_gb_seconds": 9 * 3600.0,
        **NO_ESTIMATES,
        **NO_TRANSFER,
        **NO_MEASURED,
    }
    assert totals[2]["wall_seconds"] == 1800.0


def test_totals_of_estimates(usage: Collection[dict[str, Any]]) -> None:
    """Estimates of energy and emissions are summed, with their tasks (#593).

    Records without estimates (e.g., of earlier versions, or with estimates
    off) count 0, and are not counted as estimated tasks; records without a
    carbon intensity count for the energy only.
    """
    base = {
        "user_id": "erin",
        "timed": True,
        "finished_at": START,
        **dict.fromkeys(SUMMED, 0.0),
    }
    usage.insert_one({**base, "_id": "E1", "energy_kwh": 0.5, "g_co2e": 20.0})
    usage.insert_one({**base, "_id": "E2", "energy_kwh": 0.25, "g_co2e": None})
    usage.insert_one({"_id": "E3", "user_id": "erin", "timed": True})
    (total,) = usage_totals(usage, user_id="erin")
    assert total["tasks"] == 3
    assert total["energy_kwh"] == 0.75
    assert total["energy_tasks"] == 2
    assert total["g_co2e"] == 20.0
    assert total["g_co2e_tasks"] == 1


def test_totals_of_live_estimates(usage: Collection[dict[str, Any]]) -> None:
    """Estimates of emissions with live carbon intensities are counted (#626).

    Those whose intensity came from a live provider (Wattnet); static values
    (labels, `intensities`) and records of earlier versions are not.
    """
    base = {
        "user_id": "erin",
        "timed": True,
        "finished_at": START,
        **dict.fromkeys(SUMMED, 0.0),
    }

    def footprint(source: str | None) -> dict[str, Any]:
        return {"parameters": {"carbon_intensity_source": source}}

    usage.insert_many(
        [
            {**base, "_id": "L1", "g_co2e": 2.0, "footprint": footprint("wattnet")},
            {**base, "_id": "L2", "g_co2e": 3.0, "footprint": footprint("settings")},
            {**base, "_id": "L3", "g_co2e": 4.0, "footprint": footprint("label")},
            {**base, "_id": "L4", "g_co2e": 5.0, "footprint": {"parameters": {}}},
            # no emissions: not counted, whatever the source says
            {**base, "_id": "L5", "g_co2e": None, "footprint": footprint("wattnet")},
        ]
    )
    (total,) = usage_totals(usage, user_id="erin")
    assert total["g_co2e_tasks"] == 4
    assert total["g_co2e_live_tasks"] == 1
    aggregate = aggregate_totals(usage, min_tasks=1)
    assert aggregate["g_co2e_live_tasks"] == 1


def test_aggregate_live_tasks_withheld(usage: Collection[dict[str, Any]]) -> None:
    """The anonymous count of live estimates follows the minimum (#626).

    It is withheld if fewer tasks than the minimum have a live estimate, or
    if between 1 and the minimum minus 1 estimates are static (the
    difference to `g_co2e_tasks` would tell); owners' totals keep it.
    """
    base = {"user_id": "erin", "timed": True, "finished_at": START}
    live = {"parameters": {"carbon_intensity_source": "wattnet"}}
    static = {"parameters": {"carbon_intensity_source": "settings"}}
    usage.insert_many(
        [
            *(
                {**base, "_id": f"L{n}", "g_co2e": 1.0, "footprint": live}
                for n in range(3)
            ),
            {**base, "_id": "S1", "g_co2e": 1.0, "footprint": static},
        ]
    )
    # 9 tasks, 4 with emissions, 3 of them live
    assert aggregate_totals(usage, min_tasks=4)["g_co2e_live_tasks"] is None
    assert aggregate_totals(usage, min_tasks=3)["g_co2e_live_tasks"] is None
    assert aggregate_totals(usage, min_tasks=1)["g_co2e_live_tasks"] == 3
    usage.insert_one({**base, "_id": "S2", "g_co2e": 1.0, "footprint": static})
    assert aggregate_totals(usage, min_tasks=2)["g_co2e_live_tasks"] == 3
    (own,) = usage_totals(usage, user_id="erin")
    assert own["g_co2e_live_tasks"] == 3


def test_totals_of_user(usage: Collection[dict[str, Any]]) -> None:
    """The totals may be limited to one user."""
    totals = usage_totals(usage, user_id="bob")
    assert [total["user_id"] for total in totals] == ["bob"]
    assert usage_totals(usage, user_id="carol") == []


def test_totals_in_time_range(usage: Collection[dict[str, Any]]) -> None:
    """The totals may be limited to tasks that finished in a time range.

    The start is included, the end is not; untimed tasks count by the time
    they were recorded.
    """
    since = START + timedelta(days=10, hours=2)
    until = START + timedelta(days=22)
    totals = usage_totals(usage, user_id="alice", since=since, until=until)
    assert totals[0]["tasks"] == 2
    assert totals[0]["untimed_tasks"] == 1
    assert totals[0]["wall_seconds"] == 2 * 3600.0
    totals = usage_totals(usage, user_id="alice", until=since)
    assert totals[0]["tasks"] == 1
    assert usage_totals(usage, since=START + timedelta(days=30)) == []


@pytest.mark.parametrize("field", SUMMED)
def test_totals_overflow(usage: Collection[dict[str, Any]], field: str) -> None:
    """Sums too large for a float are the largest float, which JSON can hold."""
    for task in ("TASK01", "TASK02"):
        record = dict.fromkeys(SUMMED, 1.0)
        record[field] = 1e308
        usage.insert_one(
            {
                "_id": task,
                "user_id": "carol",
                "timed": True,
                "finished_at": datetime(2026, 11, 13, tzinfo=UTC),
                **record,
            }
        )
    (total,) = usage_totals(usage, user_id="carol")
    assert total[field] == sys.float_info.max
    assert all(total[name] == 2.0 for name in SUMMED if name != field)
    assert total["tasks"] == 2


@pytest.fixture
def client_usage(usage: Collection[dict[str, Any]]) -> Collection[dict[str, Any]]:
    """Records of the tasks above, and of a service client for two users."""
    add(usage, "C1", "client:engine", 1, acting_for="alice")
    add(usage, "C2", "client:engine", 2, day=10, acting_for="alice")
    add(usage, "C3", "client:engine", 4, acting_for="carol")
    add(usage, "C4", "client:engine", 8)
    return usage


def test_totals_ungrouped_by_default(client_usage: Collection[dict[str, Any]]) -> None:
    """By default, the tasks of a service client are totalled under it.

    Whoever it ran them for, and without `acting_for` in the totals.
    """
    totals = usage_totals(client_usage, user_id="client:engine")
    assert len(totals) == 1
    assert totals[0]["tasks"] == 4
    assert "acting_for" not in totals[0]


def test_totals_per_acting_for(client_usage: Collection[dict[str, Any]]) -> None:
    """The totals may be split by the users that service clients ran tasks for.

    Per owner and named user, in that order; `None` for tasks run for no
    one (e.g., of users, or of the client itself).
    """
    totals = usage_totals(client_usage, group_by="acting_for")
    assert [(total["user_id"], total["acting_for"]) for total in totals] == [
        (None, None),
        ("alice", None),
        ("bob", None),
        ("client:engine", None),
        ("client:engine", "alice"),
        ("client:engine", "carol"),
    ]
    assert totals[4]["tasks"] == 2
    assert totals[4]["wall_seconds"] == 3 * 3600.0
    assert totals[5]["cpu_core_seconds"] == 4 * 3600.0


def test_totals_per_acting_for_without_field(
    usage: Collection[dict[str, Any]],
) -> None:
    """Records without `acting_for` (of earlier versions) count as for no one."""
    usage.update_many({}, {"$unset": {"acting_for": ""}})
    totals = usage_totals(usage, user_id="alice", group_by="acting_for")
    assert [(total["user_id"], total["acting_for"]) for total in totals] == [
        ("alice", None)
    ]


def test_totals_of_acting_for(client_usage: Collection[dict[str, Any]]) -> None:
    """The totals may be limited to the tasks run for one named user.

    Not the tasks that the user owns (`user_id`).
    """
    totals = usage_totals(client_usage, acting_for="alice")
    assert [total["user_id"] for total in totals] == ["client:engine"]
    assert totals[0]["tasks"] == 2
    since = START + timedelta(days=5)
    totals = usage_totals(
        client_usage, acting_for="alice", group_by="acting_for", since=since
    )
    assert [(total["acting_for"], total["tasks"]) for total in totals] == [("alice", 1)]
    assert usage_totals(client_usage, acting_for="bob") == []


def test_totals_grouped_by_user_id(client_usage: Collection[dict[str, Any]]) -> None:
    """Grouping by owner (`user_id`) is the default."""
    assert usage_totals(client_usage, group_by="user_id") == usage_totals(client_usage)


def test_totals_grouped_by_unknown(usage: Collection[dict[str, Any]]) -> None:
    """Other groupings are errors."""
    with pytest.raises(ValueError, match="group_by"):
        usage_totals(usage, group_by="state")


def test_own_totals(client_usage: Collection[dict[str, Any]]) -> None:
    """Own tasks first, then per service client those it ran for the owner."""
    totals = own_usage_totals(client_usage, owner="alice")
    assert [(total["user_id"], total.get("acting_for")) for total in totals] == [
        ("alice", None),
        ("client:engine", "alice"),
    ]
    assert totals[0]["tasks"] == 3
    assert totals[1]["tasks"] == 2


@pytest.mark.parametrize(
    ("include_owned", "include_acted_for", "expected"),
    [
        (True, True, [("alice", None), ("client:engine", "alice")]),
        (True, False, [("alice", None)]),
        (False, True, [("client:engine", "alice")]),
        (False, False, []),
    ],
)
def test_own_totals_parts(
    client_usage: Collection[dict[str, Any]],
    include_owned: bool,
    include_acted_for: bool,
    expected: list[tuple[str, str | None]],
) -> None:
    """The caller's own tasks and those run for the caller can be left out."""
    totals = own_usage_totals(
        client_usage,
        owner="alice",
        include_owned=include_owned,
        include_acted_for=include_acted_for,
    )
    assert [(total["user_id"], total.get("acting_for")) for total in totals] == (
        expected
    )


def test_own_totals_of_client(client_usage: Collection[dict[str, Any]]) -> None:
    """Service clients get their own totals, also per named user.

    Tasks of other service clients for the same users are not included.
    """
    add(client_usage, "D1", "client:other", 1, acting_for="alice")
    (total,) = own_usage_totals(client_usage, owner="client:engine")
    assert (total["user_id"], total["tasks"]) == ("client:engine", 4)
    totals = own_usage_totals(
        client_usage, owner="client:engine", group_by="acting_for"
    )
    assert [(total["user_id"], total["acting_for"]) for total in totals] == [
        ("client:engine", None),
        ("client:engine", "alice"),
        ("client:engine", "carol"),
    ]


def test_own_totals_not_counted_twice(usage: Collection[dict[str, Any]]) -> None:
    """Tasks that an owner ran for itself count once, with its own tasks."""
    add(usage, "S1", "client:engine", 1, acting_for="client:engine")
    totals = own_usage_totals(usage, owner="client:engine")
    assert [(total["user_id"], total["tasks"]) for total in totals] == [
        ("client:engine", 1)
    ]


def test_own_totals_grouped_by_unknown(usage: Collection[dict[str, Any]]) -> None:
    """Unknown groupings are errors."""
    with pytest.raises(ValueError, match="group_by"):
        own_usage_totals(usage, owner="alice", group_by="state")
    with pytest.raises(ValueError, match="group_by"):
        own_usage_totals(usage, owner="alice", group_by="state", include_owned=False)


def test_own_totals_none(usage: Collection[dict[str, Any]]) -> None:
    """Callers without records get no totals."""
    assert own_usage_totals(usage, owner="dave") == []


@pytest.mark.parametrize(
    ("minimum", "withheld", "few"),
    [(4, False, False), (5, False, True), (6, True, True)],
)
def test_aggregate_totals(
    usage: Collection[dict[str, Any]], minimum: int, withheld: bool, few: bool
) -> None:
    """Totals over all tasks are given from the minimum number of tasks on.

    The sums only if enough of them (here 4 of 5) have a run time (#652).
    """
    aggregate = aggregate_totals(usage, min_tasks=minimum)
    if withheld:
        assert aggregate == {"withheld": True}
    else:
        assert aggregate == {
            "withheld": False,
            "tasks": 5,
            "untimed_tasks": 1,
            "wall_seconds": None if few else 4.5 * 3600.0,
            "cpu_core_seconds": None if few else 4.5 * 3600.0,
            "ram_gb_seconds": None if few else 9 * 3600.0,
            "disk_gb_seconds": None if few else 13.5 * 3600.0,
            **NO_ESTIMATES,
            # withheld: no task has estimates
            "energy_kwh": None,
            "g_co2e": None,
            "g_co2e_live_tasks": None,
            # sums over fewer tasks with an estimate than the minimum
            **NO_TRANSFER,
            **dict.fromkeys(
                [key for key in NO_TRANSFER if not key.startswith("transfer_")]
            ),
            # withheld: no task has checked CPU time
            **NO_MEASURED,
            "measured_cpu_seconds": None,
        }


def test_aggregate_totals_estimates_withheld(
    usage: Collection[dict[str, Any]],
) -> None:
    """Sums of estimates over fewer tasks than the minimum are withheld (#593).

    Also if the totals cover enough tasks: they would tell what single
    tasks emitted.
    """
    usage.update_one({"_id": "A1"}, {"$set": {"energy_kwh": 0.5, "g_co2e": 2.0}})
    for task_id in ("A2", "B1", "X1"):
        usage.update_one({"_id": task_id}, {"$set": {"energy_kwh": 0.25}})
    aggregate = aggregate_totals(usage, min_tasks=3)
    assert aggregate["withheld"] is False
    assert aggregate["tasks"] == 5
    assert aggregate["energy_kwh"] == 1.25
    assert aggregate["energy_tasks"] == 4
    assert aggregate["g_co2e"] is None
    assert aggregate["g_co2e_tasks"] == 1


def test_aggregate_totals_time_range(usage: Collection[dict[str, Any]]) -> None:
    """Only tasks that finished in the time range count."""
    aggregate = aggregate_totals(usage, min_tasks=1, since=START + timedelta(days=5))
    assert aggregate["tasks"] == 2


def test_aggregate_totals_empty(mongo_client: MongoClient[dict[str, Any]]) -> None:
    """Without records, the totals are withheld."""
    assert aggregate_totals(mongo_client[DB]["usage"], min_tasks=1) == {
        "withheld": True
    }


@pytest.mark.parametrize("field", SUMMED)
def test_aggregate_totals_overflow(
    mongo_client: MongoClient[dict[str, Any]], field: str
) -> None:
    """Sums too large for a float are the largest float."""
    usage = mongo_client[DB]["usage"]
    for task in ("TASK01", "TASK02"):
        record = dict.fromkeys(SUMMED, 1.0)
        record[field] = 1e308
        usage.insert_one(
            {
                "_id": task,
                "user_id": "carol",
                "timed": True,
                "finished_at": datetime(2026, 11, 13, tzinfo=UTC),
                **record,
            }
        )
    aggregate = aggregate_totals(usage, min_tasks=1)
    assert aggregate[field] == sys.float_info.max


def test_task_usage_times(usage: Collection[dict[str, Any]]) -> None:
    """Times of a record are date-times of RFC 3339, in UTC (#593).

    Naive times as PyMongo reads them, times with a time zone (e.g., read by
    a client with `tz_aware`) and invalid ones.
    """
    usage.update_one({"_id": "A1"}, {"$set": {"end_time": "unknown"}})
    served = task_usage(usage, "A1")
    assert served is not None
    assert served["start_time"] == "2026-11-01T00:00:00Z"
    assert served["end_time"] is None
    assert task_usage(usage, "NONE") is None
    zone = timezone(timedelta(hours=2))
    aware = Mock()
    aware.find_one.return_value = {"start_time": datetime(2026, 11, 1, 2, tzinfo=zone)}
    served = task_usage(aware, "A1")
    assert served is not None
    assert served["start_time"] == "2026-11-01T00:00:00Z"


def measure(usage: Collection[dict[str, Any]], task_id: str, accepted: str) -> None:
    """Add the estimate of moved input data to the record of a task.

    The task's 1000 input bytes, 800 of them located, ran at `accepted`
    (cf. `tests.accounting.test_transfer.ANNOTATIONS`: 600 bytes near
    `tes-a`, 200 near `tes-b`, `tes-c` without location).

    Args:
        usage: Collection of the records.
        task_id: Identifier of the task.
        accepted: The backend that ran the task.
    """
    estimate = input_transfer_estimate(provenance(accepted=accepted))
    usage.update_one({"_id": task_id}, {"$set": {"input_transfer_estimate": estimate}})


def test_totals_input_transfer(usage: Collection[dict[str, Any]]) -> None:
    """Totals sum up the estimates of moved input data, where measured.

    Local and cross-site bytes over the tasks whose site is known; tasks
    without estimate (e.g., routed without the distance plugin) count in no
    sum; totals without such tasks have 0 (with 0 tasks).
    """
    measure(usage, "A1", "tes-a")
    measure(usage, "A2", "tes-b")
    measure(usage, "A3", "tes-c")
    totals = usage_totals(usage)
    alice = totals[1]
    assert alice["tasks"] == 3
    assert {key: alice[key] for key in NO_TRANSFER} == {
        "transfer_tasks": 3,
        "sized_inputs": 9,
        "unsized_inputs": 3,
        "input_bytes": 3000,
        "located_input_bytes": 2400,
        "transfer_site_tasks": 2,
        "local_input_bytes": 800,
        "cross_site_input_bytes": 1200,
    }
    assert {key: totals[0][key] for key in NO_TRANSFER} == NO_TRANSFER


def test_totals_input_transfer_site_unknown(usage: Collection[dict[str, Any]]) -> None:
    """Site sums cover only tasks whose site is known: 0 without such tasks."""
    measure(usage, "B1", "tes-c")
    (bob,) = usage_totals(usage, user_id="bob")
    assert bob["transfer_tasks"] == 1
    assert bob["input_bytes"] == 1000
    assert bob["transfer_site_tasks"] == 0
    assert bob["local_input_bytes"] == 0
    assert bob["cross_site_input_bytes"] == 0


def test_own_totals_input_transfer(client_usage: Collection[dict[str, Any]]) -> None:
    """Callers get the sums of the estimates of their own tasks.

    And of those that service clients ran for them.
    """
    measure(client_usage, "A1", "tes-a")
    measure(client_usage, "C1", "tes-b")
    measure(client_usage, "C3", "tes-b")
    totals = own_usage_totals(client_usage, owner="alice")
    assert [total["transfer_tasks"] for total in totals] == [1, 1]
    assert totals[1]["cross_site_input_bytes"] == 800


@pytest.mark.parametrize(("minimum", "withheld"), [(3, False), (4, True)])
def test_aggregate_totals_input_transfer(
    usage: Collection[dict[str, Any]], minimum: int, withheld: bool
) -> None:
    """Anonymous sums of estimates over fewer tasks than the minimum are `None`.

    Also when the totals themselves cover enough tasks; the numbers of
    tasks are kept.
    """
    for task_id in ("A1", "B1", "X1"):
        measure(usage, task_id, "tes-a")
    aggregate = aggregate_totals(usage, min_tasks=minimum)
    assert aggregate["withheld"] is False
    assert aggregate["tasks"] == 5
    sums = {
        "sized_inputs": 9,
        "unsized_inputs": 3,
        "input_bytes": 3000,
        "located_input_bytes": 2400,
        "local_input_bytes": 1800,
        "cross_site_input_bytes": 1200,
    }
    expected = {
        "transfer_tasks": 3,
        "transfer_site_tasks": 3,
        **(dict.fromkeys(sums) if withheld else sums),
    }
    assert {key: aggregate[key] for key in NO_TRANSFER} == expected


def test_aggregate_totals_site_withheld(usage: Collection[dict[str, Any]]) -> None:
    """Anonymous site sums are `None` below the minimum of site-known tasks.

    The other sums of estimates are given, if enough tasks have one.
    """
    measure(usage, "A1", "tes-a")
    measure(usage, "B1", "tes-a")
    measure(usage, "X1", "tes-c")
    aggregate = aggregate_totals(usage, min_tasks=3)
    assert aggregate["transfer_tasks"] == 3
    assert aggregate["input_bytes"] == 3000
    assert aggregate["transfer_site_tasks"] == 2
    assert aggregate["local_input_bytes"] is None
    assert aggregate["cross_site_input_bytes"] is None


def test_aggregate_totals_without_input_transfer(
    usage: Collection[dict[str, Any]],
) -> None:
    """Anonymous totals without measured tasks have 0 tasks and `None` sums."""
    aggregate = aggregate_totals(usage, min_tasks=1)
    assert aggregate["transfer_tasks"] == 0
    assert aggregate["transfer_site_tasks"] == 0
    assert aggregate["input_bytes"] is None
    assert aggregate["cross_site_input_bytes"] is None


def test_withhold_below_copies() -> None:
    """Withholding returns a copy; the totals are left as they are."""
    total = {"transfer_tasks": 1, "input_bytes": 5, "tasks": 9}
    assert withhold_below(total, 2, {"transfer_tasks": ("input_bytes",)}) == {
        "transfer_tasks": 1,
        "input_bytes": None,
        "tasks": 9,
    }
    assert total["input_bytes"] == 5


def test_totals_input_transfer_overflow(usage: Collection[dict[str, Any]]) -> None:
    """Byte sums too large for a float are capped, as the other totals."""
    for task_id in ("A1", "A2"):
        usage.update_one(
            {"_id": task_id},
            {
                "$set": {
                    "input_transfer_estimate": {
                        "sized_inputs": 1,
                        "input_bytes": 1e308,
                        "local_input_bytes": 1e308,
                    }
                }
            },
        )
    (alice,) = usage_totals(usage, user_id="alice")
    assert alice["input_bytes"] == sys.float_info.max
    assert alice["local_input_bytes"] == sys.float_info.max


@pytest.mark.parametrize(("unknown", "withheld"), [(1, True), (0, False)])
def test_aggregate_totals_site_complement_withheld(
    usage: Collection[dict[str, Any]], unknown: int, withheld: bool
) -> None:
    """Site sums are `None` if too few tasks have an unknown site.

    Otherwise `input_bytes` minus the site sums would give the bytes of the
    few tasks whose site is unknown (here 5 site-known tasks and 1 without,
    at a minimum of 5).
    """
    add(usage, "Y1", "yves", 1)
    task_ids = ["A1", "A2", "A3", "B1", "X1", "Y1"]
    for index, task_id in enumerate(task_ids[: 5 + unknown]):
        measure(usage, task_id, "tes-c" if index == 5 else "tes-a")
    aggregate = aggregate_totals(usage, min_tasks=5)
    assert aggregate["transfer_tasks"] == 5 + unknown
    assert aggregate["transfer_site_tasks"] == 5
    assert aggregate["input_bytes"] == (5 + unknown) * 1000
    if withheld:
        assert aggregate["local_input_bytes"] is None
        assert aggregate["cross_site_input_bytes"] is None
    else:
        assert aggregate["local_input_bytes"] == 3000
        assert aggregate["cross_site_input_bytes"] == 2000


@pytest.mark.parametrize(("without_co2e", "withheld"), [(1, True), (0, False)])
def test_aggregate_totals_emissions_complement_withheld(
    usage: Collection[dict[str, Any]], without_co2e: int, withheld: bool
) -> None:
    """Emissions are `None` if too few tasks have energy but no emissions.

    Otherwise `energy_kwh` minus `g_co2e` over the carbon intensity would
    give the energy of the few tasks without emissions (here 5 tasks with
    both estimates and 1 with energy only, at a minimum of 5).
    """
    if without_co2e:
        add(usage, "Y1", "yves", 1)
    task_ids = ["A1", "A2", "A3", "B1", "X1", "Y1"]
    for index, task_id in enumerate(task_ids[: 5 + without_co2e]):
        # only tasks with run time have estimates
        estimates: dict[str, float] = {
            "wall_seconds": 3600.0,
            "cpu_core_seconds": 3600.0,
            "ram_gb_seconds": 7200.0,
            "energy_kwh": 0.5,
        }
        if index < 5:
            estimates["g_co2e"] = 2.0
        usage.update_one({"_id": task_id}, {"$set": estimates})
    aggregate = aggregate_totals(usage, min_tasks=5)
    assert aggregate["energy_tasks"] == 5 + without_co2e
    assert aggregate["g_co2e_tasks"] == 5
    assert aggregate["energy_kwh"] == (5 + without_co2e) * 0.5
    assert aggregate["g_co2e"] == (None if withheld else 10.0)


def request(
    usage: Collection[dict[str, Any]],
    task_id: str,
    cpu_cores: float | None = 1,
    ram_gb: float | None = 2,
    footprint: FootprintParameters | None = None,
    hours: float = 1,
) -> None:
    """Store the record of a task that ran for some time, with its estimate.

    Args:
        usage: Collection of the records.
        task_id: Identifier of the task.
        cpu_cores: CPU cores that the task requested.
        ram_gb: RAM that the task requested.
        footprint: Values of the TES instance; no estimate if `None`.
        hours: Run time of the task.
    """
    resources = {"cpu_cores": cpu_cores, "ram_gb": ram_gb}
    log = tes.TaskLog(start_time=START, end_time=START + timedelta(hours=hours))
    usage.insert_one(
        usage_record(
            document={
                "user_id": "alice",
                "task": {"id": task_id, "resources": resources},
            },
            logs=[log],
            backend="https://tes.example.org",
            state="COMPLETE",
            now=START,
            footprint=footprint,
        )
    )


def factors(**values: Any) -> FootprintParameters:
    """Get the values of a TES instance for estimates.

    Args:
        **values: Values that differ from the defaults of the tests.

    Returns:
        The values.
    """
    return FootprintParameters(
        **{
            "power_per_core": 10.0,
            "power_per_gb": 0.5,
            "pue": 1.5,
            "carbon_intensity": 100.0,
            **values,
        }
    )


@pytest.fixture
def records(mongo_client: MongoClient[dict[str, Any]]) -> Collection[dict[str, Any]]:
    """Collection of the records of 6 tasks with the same estimate factors."""
    collection = mongo_client[DB]["usage"]
    for number in range(6):
        request(collection, f"T{number}", footprint=factors())
    return collection


@pytest.mark.parametrize(("without", "withheld"), [(0, False), (1, True), (5, False)])
def test_aggregate_totals_resources_complement_withheld(
    records: Collection[dict[str, Any]], without: int, withheld: bool
) -> None:
    """Estimates are `None` if too few tasks have none (#652).

    Otherwise, admins, who know the power values, would get the RAM that
    those tasks requested, from the resource-seconds and the energy.
    """
    for number in range(without):
        request(records, f"N{number}", cpu_cores=4, ram_gb=64)
    aggregate = aggregate_totals(records, min_tasks=5)
    assert aggregate["energy_tasks"] == aggregate["g_co2e_tasks"] == 6
    assert aggregate["ram_gb_seconds"] == (12 + without * 64) * 3600.0
    if withheld:
        assert aggregate["energy_kwh"] is None
        assert aggregate["g_co2e"] is None
    else:
        assert aggregate["energy_kwh"] == pytest.approx(6 * 0.0165)
        assert aggregate["g_co2e"] == pytest.approx(6 * 1.65)
    # callers' own totals keep them
    (own,) = usage_totals(records, user_id="alice")
    assert own["energy_kwh"] == pytest.approx(6 * 0.0165)


def test_aggregate_totals_untimed_without_estimates(
    records: Collection[dict[str, Any]],
) -> None:
    """Tasks without run time withhold no estimates: they add no resources."""
    add(records, "U1", "bob", None)
    aggregate = aggregate_totals(records, min_tasks=5)
    assert aggregate["untimed_tasks"] == 1
    assert aggregate["energy_kwh"] == pytest.approx(6 * 0.0165)


def test_aggregate_totals_untimed_complement(
    records: Collection[dict[str, Any]],
) -> None:
    """Tasks without run time don't hide few tasks without estimate (#652)."""
    for number in range(4):
        add(records, f"U{number}", "bob", None)
    request(records, "N0", ram_gb=64)
    aggregate = aggregate_totals(records, min_tasks=5)
    assert aggregate["tasks"] - aggregate["energy_tasks"] == 5
    assert aggregate["energy_kwh"] is None
    assert aggregate["g_co2e"] is None


@pytest.mark.parametrize(
    ("changed", "energy", "emissions"),
    [
        # what the other task requested follows from the energy, and from the
        # emissions over the intensity
        ({"power_per_core": 20.0}, None, None),
        ({"power_per_gb": 1.0}, None, None),
        ({"pue": 1.2}, None, None),
        # its energy follows from the energy and the emissions
        ({"carbon_intensity": 50.0}, 7, None),
        ({"carbon_intensity": None}, 7, None),
        # the same energy and emissions per resource-second
        ({"power_per_core": 7.5, "power_per_gb": 0.375, "pue": 2.0}, 7, 7),
    ],
)
def test_aggregate_totals_other_factors_withheld(
    records: Collection[dict[str, Any]],
    changed: dict[str, Any],
    energy: int | None,
    emissions: int | None,
) -> None:
    """Estimates are `None` if few tasks used other values than the rest (#652).

    Admins know the values, and could solve for what these tasks requested.
    """
    request(records, "S0", footprint=factors(**changed))
    aggregate = aggregate_totals(records, min_tasks=5)
    assert aggregate["energy_tasks"] == 7
    assert aggregate["energy_kwh"] == (
        None if energy is None else pytest.approx(energy * 0.0165)
    )
    assert aggregate["g_co2e"] == (
        None if emissions is None else pytest.approx(emissions * 1.65)
    )


def test_aggregate_totals_many_factors(
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Estimates with a value each, as live intensities, are given."""
    usage = mongo_client[DB]["usage"]
    for number in range(7):
        request(usage, f"T{number}", footprint=factors(carbon_intensity=100.0 + number))
    aggregate = aggregate_totals(usage, min_tasks=5)
    assert aggregate["g_co2e"] == pytest.approx(0.0165 * 721)


def test_aggregate_totals_few_shares_withheld(
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Sums that only few tasks add to are `None`, those of none 0 (#652)."""
    usage = mongo_client[DB]["usage"]
    for number in range(6):
        request(usage, f"T{number}", ram_gb=8 if number < 4 else None)
    aggregate = aggregate_totals(usage, min_tasks=5)
    assert aggregate["cpu_core_seconds"] == 6 * 3600.0
    assert aggregate["ram_gb_seconds"] is None
    assert aggregate["disk_gb_seconds"] == 0
    assert aggregate_totals(usage, min_tasks=4)["ram_gb_seconds"] == 32 * 3600.0


@pytest.mark.parametrize(("with_ram", "withheld"), [(2, True), (0, False), (6, False)])
def test_aggregate_totals_few_ram_not_derived(
    mongo_client: MongoClient[dict[str, Any]], with_ram: int, withheld: bool
) -> None:
    """The estimates don't tell the RAM of few tasks that is withheld (#652).

    With known power values, the energy minus that of the CPU cores would.
    """
    usage = mongo_client[DB]["usage"]
    for number in range(10):
        ram = 8 if number < with_ram else None
        request(usage, f"T{number}", ram_gb=ram, footprint=factors())
    aggregate = aggregate_totals(usage, min_tasks=5)
    assert aggregate["cpu_core_seconds"] == 10 * 3600.0
    for field in ("ram_gb_seconds", "energy_kwh", "g_co2e"):
        assert (aggregate[field] is None) == withheld


@pytest.mark.parametrize(
    ("instances", "energy", "emissions"),
    [
        # three unknown numbers of core-seconds, and three sums
        ([(10, 10.0, 100.0), (8, 20.0, 50.0), (1, 5.0, 200.0)], True, False),
        ([(10, 10.0, 100.0), (8, 20.0, 50.0), (5, 5.0, 200.0)], True, True),
        # one unknown number more than sums
        (
            [(10, 10.0, 100.0), (8, 20.0, 50.0), (6, 7.0, 70.0), (1, 5.0, 200.0)],
            True,
            True,
        ),
        # a mix of only two tasks is left without the two large instances
        (
            [(10, 10.0, 100.0), (8, 20.0, 50.0), (1, 7.0, 70.0), (1, 5.0, 200.0)],
            True,
            False,
        ),
        # an intensity of 0 and an unknown one add the same to the emissions
        (
            [(6, 5.0, 0.0), (6, 5.0, None), (9, 12.0, 100.0), (1, 20.0, 0.0)],
            True,
            False,
        ),
    ],
)
def test_aggregate_totals_solvable_instances(
    mongo_client: MongoClient[dict[str, Any]],
    instances: list[tuple[int, float, float | None]],
    energy: bool,
    emissions: bool,
) -> None:
    """Sums that could be solved for the few tasks of an instance are `None`."""
    usage = mongo_client[DB]["usage"]
    for index, (tasks, core, intensity) in enumerate(instances):
        values = factors(power_per_core=core, carbon_intensity=intensity)
        for number in range(tasks):
            request(usage, f"T{index}-{number}", ram_gb=None, footprint=values)
    aggregate = aggregate_totals(usage, min_tasks=5)
    assert (aggregate["energy_kwh"] is not None) == energy
    assert (aggregate["g_co2e"] is not None) == emissions


def test_aggregate_totals_same_emissions_without_ram(
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Few tasks with other emissions per core-second than the rest show (#652)."""
    usage = mongo_client[DB]["usage"]
    for index, (tasks, core, intensity, ram) in enumerate(
        [
            (9, 10.0, 100.0, 0.5),
            (6, 5.0, 200.0, 0.5),
            (5, 20.0, 50.0, 1.0),
            (2, 20.0, 200.0, 0.5),
            (1, 12.0, 100.0, 0.5),
        ]
    ):
        values = factors(
            power_per_core=core, carbon_intensity=intensity, power_per_gb=ram
        )
        for number in range(tasks):
            request(usage, f"T{index}-{number}", ram_gb=None, footprint=values)
    aggregate = aggregate_totals(usage, min_tasks=5)
    assert aggregate["energy_kwh"] is not None
    assert aggregate["g_co2e"] is None


@pytest.mark.parametrize("others", [[20.0], [20.0, 30.0]])
def test_aggregate_totals_solvable_without_ram(
    mongo_client: MongoClient[dict[str, Any]], others: list[float]
) -> None:
    """Other values for RAM don't hide few tasks if none requested RAM (#652)."""
    usage = mongo_client[DB]["usage"]
    for index, (tasks, values) in enumerate(
        [
            (10, factors()),
            (8, factors(power_per_gb=1.0)),
            *((1, factors(power_per_core=core)) for core in others),
        ]
    ):
        for number in range(tasks):
            request(usage, f"T{index}-{number}", ram_gb=None, footprint=values)
    aggregate = aggregate_totals(usage, min_tasks=5)
    assert aggregate["energy_kwh"] is None
    assert aggregate["g_co2e"] is None


@pytest.mark.parametrize(
    ("cores", "withheld"),
    [([8], True), ([None], True), ([8, None], True), ([], False), ([8] * 5, False)],
)
def test_aggregate_totals_few_multicore(
    mongo_client: MongoClient[dict[str, Any]], cores: list[int | None], withheld: bool
) -> None:
    """The run time is `None` if it differs from the CPU for few tasks (#652)."""
    usage = mongo_client[DB]["usage"]
    for number, requested in enumerate([*[1] * 20, *cores]):
        request(usage, f"T{number}", cpu_cores=requested)
    aggregate = aggregate_totals(usage, min_tasks=5)
    assert (aggregate["wall_seconds"] is None) == withheld
    assert aggregate["cpu_core_seconds"] is not None


def transfer(
    size: int, located: int, local: int | None, sized: int = 1
) -> dict[str, int | None]:
    """Get an estimate of moved input data.

    Args:
        size: Bytes of the inputs.
        located: Bytes of the located inputs.
        local: Bytes near the TES instance; `None` if its site is unknown.
        sized: Number of inputs with a size.

    Returns:
        The estimate.
    """
    return {
        "sized_inputs": sized,
        "unsized_inputs": 0,
        "input_bytes": size,
        "located_input_bytes": located,
        "local_input_bytes": local,
        "cross_site_input_bytes": None if local is None else size - local,
    }


SITES = {"local_input_bytes", "cross_site_input_bytes"}


@pytest.mark.parametrize(
    ("common", "others", "withheld"),
    [
        (transfer(100, 80, 60), [], set()),
        # one task with sized inputs and unknown site, among unsized ones
        (
            transfer(100, 80, 60),
            [transfer(700, 700, None), *[transfer(0, 0, None, sized=0)] * 4],
            SITES,
        ),
        # one task with inputs that were not located
        (transfer(100, 100, 60), [transfer(900, 100, 60)], {"located_input_bytes"}),
        # one task that moved data, or that didn't move all
        (transfer(100, 100, 100), [transfer(100, 100, 30)], SITES),
        (transfer(100, 100, 0), [transfer(100, 100, 30)], SITES),
        # one task that moved located data, all others only data not located
        (transfer(100, 80, 80), [transfer(100, 80, 30)], SITES),
        # one task with sized inputs
        (
            transfer(0, 0, None, sized=0),
            [transfer(100, 80, 60)],
            {"sized_inputs", "input_bytes", "located_input_bytes", *SITES},
        ),
    ],
)
def test_aggregate_totals_transfer_differences(
    mongo_client: MongoClient[dict[str, Any]],
    common: dict[str, int | None],
    others: list[dict[str, int | None]],
    withheld: set[str],
) -> None:
    """Sums of moved data whose difference shows few tasks are `None` (#652)."""
    usage = mongo_client[DB]["usage"]
    for number, estimate in enumerate([*[common] * 6, *others]):
        request(usage, f"T{number}")
        usage.update_one(
            {"_id": f"T{number}"}, {"$set": {"input_transfer_estimate": estimate}}
        )
    aggregate = aggregate_totals(usage, min_tasks=5)
    assert aggregate["transfer_tasks"] == 6 + len(others)
    assert {
        field
        for field in NO_TRANSFER
        if not field.startswith("transfer_") and aggregate[field] is None
    } == withheld


def test_aggregate_totals_measured_shares(
    records: Collection[dict[str, Any]],
) -> None:
    """The checked CPU time is `None` if only few tasks used any (#652)."""
    for number in range(6):
        records.update_one(
            {"_id": f"T{number}"},
            {"$set": {"measured_cpu_seconds": 5.0 if number == 0 else 0.0}},
        )
    aggregate = aggregate_totals(records, min_tasks=5)
    assert aggregate["measured_cpu_tasks"] == 6
    assert aggregate["measured_cpu_seconds"] is None
