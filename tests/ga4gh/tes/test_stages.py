"""Tests of the creation of tasks with stages, up to their end (#650).

A plugin with the hook `on_stage_finished` runs for each task, and the first
stage has finished at its TES instance when proTES reads its state back right
after it sent it. The polls of the task tracking are run in turn, as the Celery
worker does.
"""

from collections.abc import Iterator
import itertools
from typing import Any

from flask.testing import FlaskClient
from foca.plugins import Plugin
from pymongo import MongoClient
import pytest
import tes

from pro_tes.ga4gh.tes.states import States
from pro_tes.stages import StageFinished
from pro_tes.tasks import track_task_progress as tracking
from pro_tes.utils.db import DbDocumentConnector
from tests.conftest import DB
from tests.ga4gh.tes.conftest import (
    BASE_PATH,
    TASK,
    FakeBackend,
    PluginClient,
    relayed,
    stored,
)

NEXT = {"next_stage": {"name": "normal", "task": TASK}}


class Stager(Plugin[Any, Any]):
    """Answers the first stage as `answer` says, and keeps the events."""

    answer: Any = None
    events: list[tuple[str, str]]

    def on_request(self, request: Any, ctx: Any) -> None:
        """Do nothing (the plugin has to run for the task)."""

    def on_stage_finished(self, event: StageFinished, store: Any) -> Any:
        """Record the stage and its state, and answer if it is the first."""
        type(self).events.append((event.stage, event.remote["state"]))
        return self.answer if event.number == 0 else None


@pytest.fixture
def polls(
    backend: type[FakeBackend], monkeypatch: pytest.MonkeyPatch
) -> list[dict[str, Any]]:
    """Arguments of the polls scheduled, not run (cf. :py:func:`run_polls`)."""
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        tracking.task__track_task_progress,
        "apply_async",
        lambda args=None, kwargs=None, countdown=None: calls.append(kwargs),
    )
    return calls


@pytest.fixture
def client(
    with_plugins: PluginClient,
    polls: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> FlaskClient:
    """Test client of an app whose pipeline runs `Stager` for each task."""
    monkeypatch.setattr(Stager, "events", [], raising=False)
    return with_plugins(
        {"stager": Stager},
        pipeline=[{"id": "stage", "alternatives": [{"plugin": "stager"}]}],
    )


def serve(
    monkeypatch: pytest.MonkeyPatch, backend: type[FakeBackend], first: str
) -> None:
    """Have the fake backend report all stages as finished from the start.

    Args:
        monkeypatch: Fixture that patches the backend.
        backend: The fake backend.
        first: Final state of the first stage; later ones are `COMPLETE`.
    """

    def get_task(self: FakeBackend, task_id: str, **kwargs: Any) -> tes.Task:
        """Get a finished task, with logs that name it."""
        return tes.Task(
            id=task_id,
            state=first if task_id == "remote-1" else "COMPLETE",
            executors=[],
            logs=[
                tes.TaskLog(
                    logs=[tes.ExecutorLog(exit_code=0, stdout=task_id)], outputs=[]
                )
            ],
        )

    monkeypatch.setattr(backend, "get_task", get_task)


def run_polls(
    client: FlaskClient, polls: list[dict[str, Any]], task_id: str
) -> Iterator[str]:
    """Run the scheduled polls in turn, until none is left.

    Args:
        client: Test client of the app.
        polls: Arguments of the scheduled polls.
        task_id: Identifier of the task.

    Yields:
        The state that the owner sees after each poll.
    """
    while polls:
        with client.application.app_context():
            tracking.task__track_task_progress.run(**polls.pop(0))
        yield client.get(f"{BASE_PATH}/tasks/{task_id}").get_json()["state"]


@pytest.mark.parametrize("first", ["COMPLETE", "EXECUTOR_ERROR", "SYSTEM_ERROR"])
def test_first_stage_finished_at_once(
    client: FlaskClient,
    backend: type[FakeBackend],
    polls: list[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    first: str,
) -> None:
    """The next stage runs if the first one has finished when it is read back.

    The owner doesn't see the final state of the first stage, and gets the
    logs of the last one.
    """
    serve(monkeypatch, backend, first)
    monkeypatch.setattr(Stager, "answer", NEXT)
    task_id = client.post(f"{BASE_PATH}/tasks", json=TASK).get_json()["id"]
    state = client.get(f"{BASE_PATH}/tasks/{task_id}").get_json()["state"]
    assert state not in States.FINISHED
    assert list(itertools.islice(run_polls(client, polls, task_id), 5)) == [
        "RUNNING",
        "COMPLETE",
    ]
    assert Stager.events == [("first", first), ("normal", "COMPLETE")]
    assert len(relayed(backend)) == 2
    assert backend.canceled == []
    document = stored(mongo_client, task_id)
    assert document["task"]["logs"][0]["logs"][0]["stdout"] == "remote-2"
    assert [stage["name"] for stage in document["provenance"]["stages"]] == ["normal"]


@pytest.mark.parametrize("state", ["COMPLETE", "EXECUTOR_ERROR"])
def test_only_stage_finished_at_once(
    client: FlaskClient,
    backend: type[FakeBackend],
    polls: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    """Without a next stage, the first poll finishes the task."""
    serve(monkeypatch, backend, state)
    task_id = client.post(f"{BASE_PATH}/tasks", json=TASK).get_json()["id"]
    assert list(itertools.islice(run_polls(client, polls, task_id), 5)) == [state]
    assert Stager.events == [("first", state)]
    assert len(relayed(backend)) == 1


def test_tracking_not_resumed_while_created(
    client: FlaskClient,
    backend: type[FakeBackend],
    polls: list[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tracking of a task isn't resumed while the task is still created.

    Its creation would write over what the resumed polls stored (the logs and
    the stages in the provenance). The task has its stages from the same write
    on, for a creation that is cut off and resumed later.
    """
    serve(monkeypatch, backend, "COMPLETE")
    monkeypatch.setattr(Stager, "answer", NEXT)
    upsert = DbDocumentConnector.upsert_fields_in_root_object
    resumed: list[int] = []
    staged: list[int] = []

    def upsert_and_resume(self: DbDocumentConnector, root: str, **kwargs: Any) -> Any:
        """Try to resume the tracking right after the TES instance is stored."""
        document = upsert(self, root, **kwargs)
        if root == "tes_endpoint":
            staged.append(
                mongo_client[DB]["tasks"].count_documents({"stages.number": 0})
            )
            resumed.append(tracking.task__resume_tracking.run())
            while polls:
                tracking.task__track_task_progress.run(**polls.pop(0))
        return document

    monkeypatch.setattr(
        DbDocumentConnector, "upsert_fields_in_root_object", upsert_and_resume
    )
    task_id = client.post(f"{BASE_PATH}/tasks", json=TASK).get_json()["id"]
    assert staged == [1]
    states = list(itertools.islice(run_polls(client, polls, task_id), 5))
    document = stored(mongo_client, task_id)
    assert document["task"]["logs"][0]["logs"][0]["stdout"] == "remote-2"
    assert [stage["name"] for stage in document["provenance"]["stages"]] == ["normal"]
    assert resumed == [0]
    assert states == ["RUNNING", "COMPLETE"]
    assert Stager.events == [("first", "COMPLETE"), ("normal", "COMPLETE")]
    assert len(relayed(backend)) == 2
