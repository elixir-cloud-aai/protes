"""Tests of the totals of the resources that tasks used, per owner."""

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
import re
import sys
from typing import Any
from unittest.mock import Mock

from bson import json_util
from pymongo import MongoClient
from pymongo.collection import Collection
import pytest
import tes

from pro_tes.accounting import (
    own_usage_totals,
    usage_record,
    usage_totals,
)
from pro_tes.accounting.report import SUMMED, task_usage
from pro_tes.accounting.transfer import input_transfer_estimate
from tests.accounting.test_transfer import provenance
from tests.conftest import DB

# Docs with the command for totals over all tasks
OPERATIONS = Path(__file__).parents[2] / "docs" / "operations.md"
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


def documented_pipeline(per_month: bool = False) -> list[dict[str, Any]]:
    """Get the pipeline of the command of the docs for totals over all tasks.

    Args:
        per_month: Whether to group per month, as the docs tell.

    Returns:
        The pipeline (JSON, but for the dates of `mongosh`).
    """
    section = OPERATIONS.read_text().split("### Totals over all tasks\n")[1]
    command = section.split("db.usage.aggregate(")[1].split(").toArray()")[0]
    if per_month:
        replaced = re.search(r"replace `(.+?)` by\s+`(.+?)`\.", section, re.DOTALL)
        assert replaced is not None
        assert replaced[1] in command
        command = command.replace(replaced[1], replaced[2])
    pipeline: list[dict[str, Any]] = json_util.loads(
        re.sub(r"ISODate\((.+?)\)", r'{"$date": \1}', command)
    )
    return pipeline


@pytest.fixture
def year(usage: Collection[dict[str, Any]]) -> Collection[dict[str, Any]]:
    """Records with and without estimates, in and out of the docs' period."""
    usage.delete_many({})
    for number, finished_at in enumerate(
        [
            datetime(2025, 12, 31, 23, 59, 59, tzinfo=UTC),
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 1, 31, tzinfo=UTC),
            datetime(2026, 3, 1, tzinfo=UTC),
            datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC),
            datetime(2027, 1, 1, tzinfo=UTC),
        ]
    ):
        # the run time of one task in the period is unknown
        add(usage, f"T{number}", f"user-{number}", None if number == 3 else 2)
        usage.update_one({"_id": f"T{number}"}, {"$set": {"finished_at": finished_at}})
    usage.update_one({"_id": "T1"}, {"$set": {"energy_kwh": 0.5, "g_co2e": 20.0}})
    # no emissions (unknown carbon intensity)
    usage.update_one({"_id": "T2"}, {"$set": {"energy_kwh": 0.25, "g_co2e": None}})
    # recorded before there were estimates
    usage.update_one({"_id": "T4"}, {"$unset": {"energy_kwh": "", "g_co2e": ""}})
    return usage


def test_documented_totals(year: Collection[dict[str, Any]]) -> None:
    """The command of the docs gives the totals of a period (#659).

    Missing values count as in the totals of callers: the sums and numbers of
    tasks are those of all users together.
    """
    pipeline = documented_pipeline()
    assert list(year.aggregate(pipeline)) == [
        {
            "_id": None,
            "tasks": 4,
            "untimed_tasks": 1,
            "wall_hours": 6.0,
            "cpu_core_hours": 6.0,
            "ram_gb_hours": 12.0,
            "energy_kwh": 0.75,
            "energy_tasks": 2,
            "g_co2e": 20.0,
            "g_co2e_tasks": 1,
        }
    ]
    (total,) = year.aggregate(pipeline)
    owned = usage_totals(
        year,
        since=datetime(2026, 1, 1, tzinfo=UTC),
        until=datetime(2027, 1, 1, tzinfo=UTC),
    )
    for field in ("tasks", "untimed_tasks", *NO_ESTIMATES):
        if field != "g_co2e_live_tasks":
            assert total[field] == sum(row[field] for row in owned)
    for hours, seconds in (
        ("wall_hours", "wall_seconds"),
        ("cpu_core_hours", "cpu_core_seconds"),
        ("ram_gb_hours", "ram_gb_seconds"),
    ):
        assert total[hours] * 3600 == sum(row[seconds] for row in owned)


def test_documented_totals_per_month(year: Collection[dict[str, Any]]) -> None:
    """With the change that the docs name, the command gives a row per month."""
    rows = list(year.aggregate(documented_pipeline(per_month=True)))
    assert [(row["_id"], row["tasks"], row["energy_kwh"]) for row in rows] == [
        ("2026-01", 2, 0.75),
        ("2026-03", 1, 0),
        ("2026-12", 1, 0),
    ]
