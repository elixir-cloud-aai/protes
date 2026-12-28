"""Tests of the records of the resources that finished tasks used."""

from datetime import UTC, datetime, timedelta, timezone
from importlib.metadata import version
from types import SimpleNamespace
from typing import Any

import mongomock
from pymongo import MongoClient
from pymongo.collection import Collection
import pytest
import tes

from pro_tes.accounting import Accounting, record_usage, usage_record
from pro_tes.accounting.notes import served_notes, store_notes
from tests.accounting.test_transfer import estimate, provenance

NOW = datetime(2026, 11, 13, 12, 0, tzinfo=UTC)
START = datetime(2026, 11, 13, 10, 0, tzinfo=UTC)
DOCUMENT: dict[str, Any] = {
    "user_id": "alice@example.org",
    "task": {
        "id": "TASK01",
        "resources": {
            "cpu_cores": 2,
            "ram_gb": 4.0,
            "disk_gb": 10,
            "preemptible": True,
        },
    },
}


def record(logs: list[Any], document: dict[str, Any] = DOCUMENT) -> dict[str, Any]:
    """Get the record of a task with logs.

    Args:
        logs: Task logs of the TES instance.
        document: Stored task.

    Returns:
        The record.
    """
    return usage_record(
        document=document,
        logs=logs,
        backend="https://tes.example.org",
        state="COMPLETE",
        now=NOW,
    )


def test_config_default() -> None:
    """Accounting is off by default, and unknown keys are errors."""
    assert not Accounting().enabled
    with pytest.raises(ValueError, match="extra"):
        Accounting(retention_days=1)  # type: ignore[call-arg]


def test_record_from_task_log() -> None:
    """The run time is that of the task log; resources are times run time."""
    usage = record([tes.TaskLog(start_time=START, end_time=START + timedelta(hours=1))])
    assert usage == {
        "_id": "TASK01",
        "task_id": "TASK01",
        "user_id": "alice@example.org",
        "acting_for": None,
        "backend": "https://tes.example.org",
        "state": "COMPLETE",
        "start_time": START,
        "end_time": START + timedelta(hours=1),
        "finished_at": START + timedelta(hours=1),
        "recorded_at": NOW,
        "timed": True,
        "wall_seconds": 3600.0,
        "preemptible": True,
        "cpu_cores": 2.0,
        "cpu_core_seconds": 7200.0,
        "ram_gb": 4.0,
        "ram_gb_seconds": 14400.0,
        "disk_gb": 10.0,
        "disk_gb_seconds": 36000.0,
        "footprint": None,
        "energy_kwh": None,
        "g_co2e": None,
        # the task has no provenance with sizes of its inputs
        "input_transfer_estimate": None,
        "tool": None,
        "attempts": [
            {
                "start_time": START,
                "end_time": START + timedelta(hours=1),
                "outputs_bytes": None,
            }
        ],
        "protes_version": version("pro-tes"),
        # nothing reported
        "measured": None,
        "measured_cpu_seconds": None,
    }


def test_record_for_reports() -> None:
    """Records hold the tool, and the times and output sizes per attempt.

    For execution reports: the tool of the image of the first executor (not
    the commands, environment, inputs, outputs or other tags of the task),
    and per attempt (task log) its times, if known, and the total size of its
    outputs, if logged; not the URLs or paths of the outputs.
    """
    document = {
        "user_id": "alice@example.org",
        "task": {
            "id": "TASK01",
            "executors": [
                {
                    "image": "quay.io/biocontainers/bwa:0.7.18--he4a0461_1",
                    "command": ["bwa", "mem", "/data/alice.fq"],
                    "env": {"TOKEN": "secret"},
                }
            ],
            "tags": {"biotools_id": "bwa", "owner": "alice"},
        },
    }
    outputs = [
        tes.OutputFileLog(url="s3://bucket/alice.bam", path="/out/a", size_bytes="100"),
        tes.OutputFileLog(url="s3://bucket/alice.bai", path="/out/b", size_bytes="23"),
    ]
    usage = record(
        [
            tes.TaskLog(start_time=START),
            tes.TaskLog(
                start_time=START + timedelta(hours=1),
                end_time=START + timedelta(hours=2),
                outputs=outputs,
            ),
        ],
        document=document,
    )
    assert usage["tool"] == {
        "name": "bwa",
        "repository": "quay.io/biocontainers/bwa",
        "version": "0.7.18",
        "package_version": "0.7.18--he4a0461_1",
        "identifiers": [
            "https://bio.tools/bwa",
            "docker://quay.io/biocontainers/bwa",
        ],
    }
    text = repr(usage)
    for detail in (
        "mem",
        "/data/alice.fq",
        "TOKEN",
        "secret",
        "s3://",
        "/out/",
        "owner",
    ):
        assert detail not in text
    assert usage["attempts"] == [
        {"start_time": START, "end_time": None, "outputs_bytes": None},
        {
            "start_time": START + timedelta(hours=1),
            "end_time": START + timedelta(hours=2),
            "outputs_bytes": 123,
        },
    ]


def test_record_for_reports_digest() -> None:
    """Records hold no version of images given with a digest.

    Container runtimes pull such images by digest and don't check the tag,
    which could hold any text (e.g., the name of a user).
    """
    document = {
        "user_id": "alice@example.org",
        "task": {
            "id": "TASK01",
            "executors": [
                {
                    "image": f"quay.io/biocontainers/bwa:alice--1@sha256:{'a' * 64}",
                    "command": ["bwa"],
                }
            ],
        },
    }
    usage = record([tes.TaskLog(start_time=START)], document=document)
    assert usage["tool"]["version"] is None
    assert usage["tool"]["package_version"] is None
    assert "alice" not in repr(usage["tool"])


@pytest.mark.parametrize(
    ("log", "start", "end"),
    [
        (SimpleNamespace(start_time=START), START, None),
        (SimpleNamespace(end_time=START), None, START),
        (
            SimpleNamespace(logs=[SimpleNamespace(start_time=START), object()]),
            START,
            None,
        ),
        (
            SimpleNamespace(
                start_time=START,
                logs=[SimpleNamespace(end_time=START - timedelta(hours=1))],
            ),
            None,
            None,
        ),
    ],
)
def test_record_attempt_endpoints(
    log: Any, start: datetime | None, end: datetime | None
) -> None:
    """A known start or end of an attempt is kept without the other.

    Of the task log, or else of its executors; neither if the end is before
    the start. The run time counts only attempts with both.
    """
    usage = record([log])
    assert usage["attempts"][0]["start_time"] == start
    assert usage["attempts"][0]["end_time"] == end
    assert usage["wall_seconds"] == 0


@pytest.mark.parametrize(
    ("outputs", "total"),
    [
        (None, None),
        ([], None),
        ([tes.OutputFileLog(size_bytes=None)], None),
        ([tes.OutputFileLog(size_bytes="-1"), SimpleNamespace(size_bytes="x")], None),
        ([tes.OutputFileLog(size_bytes="5"), SimpleNamespace(size_bytes="1e3")], None),
        ([SimpleNamespace(size_bytes="7"), SimpleNamespace(size_bytes=True)], None),
        ([object(), tes.OutputFileLog(size_bytes=0)], None),
        ([tes.OutputFileLog(size_bytes=0)], 0),
        ([SimpleNamespace(size_bytes="7"), tes.OutputFileLog(size_bytes=5)], 12),
        ([SimpleNamespace(size_bytes=str(2**63 - 1))], 2**63 - 1),
        ([SimpleNamespace(size_bytes=str(2**63))], None),
        ([SimpleNamespace(size_bytes="9" * 5000)], None),
        ([SimpleNamespace(size_bytes=2**63 - 1), SimpleNamespace(size_bytes=1)], None),
    ],
)
def test_record_outputs_size(outputs: Any, total: int | None) -> None:
    """The output size of an attempt is the sum of the valid logged sizes.

    Sizes (`size_bytes`) are integers, as py-tes converts them, or strings
    of digits. The size is unknown without outputs, if any size is missing,
    negative or no number (the sum would be partial), and if a size or the
    sum is too large for MongoDB (64-bit integers).
    """
    usage = record([SimpleNamespace(start_time=START, outputs=outputs)])
    assert usage["attempts"][0]["outputs_bytes"] == total


def test_record_from_executor_logs() -> None:
    """Without times of the task log, those of its executors count.

    From the earliest start to the latest end; times without time zone are
    UTC, others are converted to UTC.
    """
    plus_one = timezone(timedelta(hours=1))
    executors = [
        tes.ExecutorLog(
            start_time=START.replace(tzinfo=None),
            end_time=START.replace(tzinfo=None) + timedelta(minutes=10),
        ),
        tes.ExecutorLog(
            start_time=(START + timedelta(minutes=10)).astimezone(plus_one),
            end_time=(START + timedelta(minutes=30)).astimezone(plus_one),
        ),
        tes.ExecutorLog(),
    ]
    usage = record([tes.TaskLog(start_time=START, logs=executors)])
    assert usage["start_time"] == START
    assert usage["end_time"] == START + timedelta(minutes=30)
    assert usage["wall_seconds"] == 1800.0


def test_record_attempts_summed() -> None:
    """The times of several attempts (task logs) add up."""
    usage = record(
        [
            tes.TaskLog(start_time=START, end_time=START + timedelta(minutes=5)),
            tes.TaskLog(
                start_time=START + timedelta(hours=1),
                end_time=START + timedelta(hours=1, minutes=10),
            ),
        ]
    )
    assert usage["wall_seconds"] == 900.0
    assert usage["start_time"] == START
    assert usage["end_time"] == START + timedelta(hours=1, minutes=10)


@pytest.mark.parametrize(
    "logs",
    [
        [],
        [tes.TaskLog()],
        [tes.TaskLog(start_time=START)],
        [tes.TaskLog(start_time=START, end_time=START - timedelta(seconds=1))],
        [object()],
    ],
)
def test_record_untimed(logs: list[Any]) -> None:
    """Tasks without known run time count 0 seconds, as of their recording."""
    usage = record(logs)
    assert not usage["timed"]
    assert usage["wall_seconds"] == 0
    assert usage["cpu_core_seconds"] == 0
    assert usage["start_time"] is None
    assert usage["end_time"] is None
    assert usage["finished_at"] == NOW


@pytest.mark.parametrize(
    "resources",
    [
        None,
        {},
        {"cpu_cores": None, "ram_gb": True, "disk_gb": -1, "preemptible": "yes"},
        {"cpu_cores": "2"},
        {"cpu_cores": float("inf"), "ram_gb": float("nan"), "disk_gb": 1e306},
    ],
)
def test_record_without_resources(resources: dict[str, Any] | None) -> None:
    """Resources that are not requested (or invalid) are not accounted.

    Also amounts that are not finite, or whose resource-seconds would not be.
    """
    document = {"task": {"id": "TASK01", "resources": resources}}
    usage = record(
        [tes.TaskLog(start_time=START, end_time=START + timedelta(hours=1))],
        document=document,
    )
    assert usage["user_id"] is None
    assert usage["wall_seconds"] == 3600.0
    for name in ("cpu_cores", "ram_gb", "disk_gb"):
        assert usage[name] is None
    for field in ("cpu_core_seconds", "ram_gb_seconds", "disk_gb_seconds"):
        assert usage[field] == 0.0
    assert usage["preemptible"] is False


@pytest.fixture
def collections() -> tuple[Collection[dict[str, Any]], Collection[dict[str, Any]]]:
    """Collections of the tasks (with a task) and of the records."""
    client: MongoClient[dict[str, Any]] = mongomock.MongoClient()
    db = client["taskStore"]
    db["tasks"].insert_one({"worker_id": "worker-1", **DOCUMENT})
    return db["tasks"], db["usage"]


def test_record_usage(
    collections: tuple[Collection[dict[str, Any]], Collection[dict[str, Any]]],
) -> None:
    """The record of a task is stored once, by task identifier."""
    tasks, usage = collections
    response = tes.Task(
        state="COMPLETE",
        logs=[tes.TaskLog(start_time=START, end_time=START + timedelta(hours=1))],
    )
    for _ in range(2):
        record_usage(
            tasks=tasks,
            usage=usage,
            worker_id="worker-1",
            response=response,
            backend="https://tes.example.org",
        )
    records = list(usage.find())
    assert len(records) == 1
    assert records[0]["_id"] == "TASK01"
    assert records[0]["user_id"] == "alice@example.org"
    assert records[0]["state"] == "COMPLETE"
    assert records[0]["wall_seconds"] == 3600.0


def test_record_usage_acting_for(
    collections: tuple[Collection[dict[str, Any]], Collection[dict[str, Any]]],
) -> None:
    """Records of tasks run for a named user hold that user (`acting_for`).

    The task belongs to the service client that created it (`user_id`).
    """
    tasks, usage = collections
    tasks.update_one(
        {"worker_id": "worker-1"},
        {"$set": {"user_id": "client:engine", "acting_for": "alice@example.org"}},
    )
    record_usage(
        tasks=tasks,
        usage=usage,
        worker_id="worker-1",
        response=tes.Task(state="COMPLETE", logs=[]),
        backend="https://tes.example.org",
    )
    (stored,) = usage.find()
    assert stored["user_id"] == "client:engine"
    assert stored["acting_for"] == "alice@example.org"


def test_record_usage_tool(
    collections: tuple[Collection[dict[str, Any]], Collection[dict[str, Any]]],
) -> None:
    """The stored record has the tool of the stored task."""
    tasks, usage = collections
    tasks.update_one(
        {"worker_id": "worker-1"},
        {
            "$set": {
                "task.executors": [{"image": "bwa:0.7.18", "command": ["bwa"]}],
                "task.tags": {"rrid": "SCR_010910", "other": "x"},
            }
        },
    )
    record_usage(
        tasks=tasks,
        usage=usage,
        worker_id="worker-1",
        response=tes.Task(state="COMPLETE", logs=[tes.TaskLog(start_time=START)]),
        backend="https://tes.example.org",
    )
    (stored,) = usage.find()
    assert stored["tool"] == {
        "name": "bwa",
        "repository": "bwa",
        "version": "0.7.18",
        "package_version": None,
        "identifiers": [
            "https://identifiers.org/RRID/RRID:SCR_010910",
            "docker://bwa",
        ],
    }


def test_record_usage_without_task(
    collections: tuple[Collection[dict[str, Any]], Collection[dict[str, Any]]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Tasks that are gone (or have no identifier) are not recorded."""
    tasks, usage = collections
    tasks.insert_one({"worker_id": "worker-2", "task": {}})
    for worker_id in ("worker-0", "worker-2"):
        record_usage(
            tasks=tasks,
            usage=usage,
            worker_id=worker_id,
            response=tes.Task(state="COMPLETE"),
            backend="https://tes.example.org",
        )
    assert usage.count_documents({}) == 0
    assert "Usage not recorded: task not found" in caplog.text


def test_record_usage_untimed_keeps_timed(
    collections: tuple[Collection[dict[str, Any]], Collection[dict[str, Any]]],
) -> None:
    """An untimed record doesn't replace a timed one, but a timed one does.

    E.g., a poll delivered again, which gets the task without its full logs.
    """
    tasks, usage = collections
    timed = tes.Task(
        state="COMPLETE",
        logs=[tes.TaskLog(start_time=START, end_time=START + timedelta(hours=1))],
    )
    untimed = tes.Task(state="COMPLETE")
    for response in (untimed, timed, untimed):
        record_usage(
            tasks=tasks,
            usage=usage,
            worker_id="worker-1",
            response=response,
            backend="https://tes.example.org",
        )
    (stored,) = usage.find()
    assert stored["timed"]
    assert stored["wall_seconds"] == 3600.0


class NotedMeanwhile:
    """Records whose notes another run of the poll stores before each write."""

    def __init__(self, usage: Collection[dict[str, Any]]) -> None:
        """Wrap the collection of the records."""
        self.usage = usage

    def __getattr__(self, name: str) -> Any:
        """Get a method of the collection, noting first if it writes."""
        if not name.startswith("find"):
            store_notes(self.usage, "TASK01", {"label": '{"grade":"C"}'})
        return getattr(self.usage, name)


@pytest.mark.parametrize("timed", [True, False])
def test_record_usage_keeps_notes_stored_meanwhile(
    collections: tuple[Collection[dict[str, Any]], Collection[dict[str, Any]]],
    timed: bool,
) -> None:
    """A note stored while a task is recorded again isn't lost.

    E.g., by another run of the poll that finishes the task: the record of the
    later run replaces all but the notes.
    """
    tasks, usage = collections
    hour = START + timedelta(hours=1)
    logs = [tes.TaskLog(start_time=START, end_time=hour)] if timed else []
    noted: Any = NotedMeanwhile(usage)
    for collection, state in ((usage, "SYSTEM_ERROR"), (noted, "COMPLETE")):
        record_usage(
            tasks=tasks,
            usage=collection,
            worker_id="worker-1",
            response=tes.Task(state=state, logs=logs),
            backend="https://tes.example.org",
        )
    (stored,) = usage.find()
    assert stored["state"] == "COMPLETE"
    assert served_notes(stored) == {"label": {"grade": "C"}}


def test_record_input_transfer_estimate() -> None:
    """Records hold the estimate of moved input data from the provenance."""
    document = {**DOCUMENT, "provenance": provenance(accepted="tes-b")}
    usage = record([], document=document)
    assert usage["input_transfer_estimate"] == estimate(200)


def test_record_usage_input_transfer_estimate(
    collections: tuple[Collection[dict[str, Any]], Collection[dict[str, Any]]],
) -> None:
    """The stored record has the estimate from the stored provenance.

    Only the parts of the provenance that the estimate needs are read.
    """
    tasks, usage = collections
    tasks.update_one({"worker_id": "worker-1"}, {"$set": {"provenance": provenance()}})
    record_usage(
        tasks=tasks,
        usage=usage,
        worker_id="worker-1",
        response=tes.Task(state="COMPLETE", logs=[]),
        backend="https://tes.example.org",
    )
    (stored,) = usage.find()
    assert stored["input_transfer_estimate"] == estimate(600)
