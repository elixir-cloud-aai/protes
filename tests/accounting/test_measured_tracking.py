"""Tests of recording measured usage when the Celery worker finishes a task (#633).

With the stage hook of `tes.metrics.usage` (here a fake stage plugin), the
owner sees only the user's executor logs; the values come from the logs as
the backend served them, before the hook hid the added executors' logs.
"""

from datetime import timedelta
from typing import Any

from foca import get_collection
from foca.plugins import PluginHost
from pymongo.collection import Collection
import pytest

from pro_tes.accounting import Accounting
from pro_tes.tasks import track_task_progress as tracking
from tests.accounting.test_measured import (
    PLUGIN,
    document,
    executor_log,
    marker,
)
from tests.conftest import DB
from tests.stages.test_stage_event import ANSWERS, answers
from tests.stages.test_stage_source import TASK_ID, host, staged, stored
from tests.tasks.test_track_task_progress import (
    ARGS,
    START,
    FakeClient,
    accounting,
    client_class,
    run,
    scheduled,
    tasks,
    track,
)

__all__ = [
    "accounting",
    "answers",
    "client_class",
    "host",
    "scheduled",
    "tasks",
]


@pytest.fixture
def plugins(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker reads the markers of `tes.metrics.usage` (its settings)."""
    monkeypatch.setattr(tracking, "marker_plugins", lambda ids: (PLUGIN,))


def wrap(tasks: Collection[dict[str, Any]]) -> None:
    """Make the stored task a wrapped one, with the plugin's provenance call.

    Args:
        tasks: Database collection of the tasks.
    """
    doc = document()
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {
            "$set": {
                "task.executors": doc["task"]["executors"],
                "task.volumes": doc["task"]["volumes"],
                "task.resources": doc["task"]["resources"],
                "provenance.executions": doc["provenance"]["executions"],
            }
        },
    )


def serve(client_class: type[FakeClient]) -> None:
    """Serve the view `FULL` with setup, two wrapped executors and the summary.

    Args:
        client_class: Fake TES client.
    """
    client_class.full_logs = {
        "start_time": START,
        "end_time": START + timedelta(hours=1),
        "logs": [
            executor_log(stdout="setup\n"),
            executor_log(stdout=f"a\n{marker(1)}\n"),
            executor_log(stdout="b\n", stderr=f"\n{marker(2, cpu_seconds=3.0)}\n"),
            executor_log(stdout="\n" + marker(1, "summary") + "\n"),
        ],
    }


def usage_record() -> dict[str, Any]:
    """Get the usage record of the task.

    Returns:
        The record.
    """
    record = get_collection(DB, "usage").find_one({"_id": TASK_ID})
    assert record is not None
    return record


def test_measured_with_hidden_logs(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    accounting: Accounting,
    plugins: None,
) -> None:
    """Values come from the served logs; positions from the logs as stored."""
    staged(tasks)
    wrap(tasks)
    serve(client_class)
    ANSWERS["a.stager"] = {"keep_executor_logs": [[1, 2]]}
    track(scheduled)
    logs = stored(tasks)["task"]["logs"][0]["logs"]
    assert [log["stdout"].split("\n")[0] for log in logs] == ["a", "b"]
    measured = usage_record()["measured"]
    assert [(e["executor"], e["log_index"]) for e in measured["executors"]] == [
        (1, 0),
        (2, 1),
    ]
    assert measured["cpu_seconds"] == 103.25
    assert measured["complete"]


def test_measured_without_stages(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    plugins: None,
) -> None:
    """Without stages, the positions are those of the served logs."""
    wrap(tasks)
    serve(client_class)
    run()
    measured = usage_record()["measured"]
    assert [e["log_index"] for e in measured["executors"]] == [1, 2]


def test_measured_kept_without_full_view(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    plugins: None,
) -> None:
    """Without the view `FULL` (e.g., it failed), the earlier values are kept."""
    wrap(tasks)
    get_collection(DB, "usage").insert_one(
        {"_id": TASK_ID, "timed": True, "measured": {"reported": 2}}
    )
    client_class.basic_logs = {
        "start_time": START,
        "end_time": START + timedelta(hours=1),
    }
    client_class.full_error = RuntimeError("out of memory")
    run()
    assert usage_record()["measured"] == {"reported": 2}
    assert "FULL" in client_class.views


def test_not_measured_without_plugin(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
) -> None:
    """Without the plugin's settings (not listed), markers are not read."""
    wrap(tasks)
    serve(client_class)
    run()
    assert usage_record()["measured"] is None
