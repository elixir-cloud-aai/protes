"""Tests of the creation of tasks with stages, up to their end (#650).

A plugin with the hook `on_stage_finished` runs for each task, and the first
stage has finished at its TES instance when proTES reads its state back right
after it sent it. The polls of the task tracking are run in turn, as the Celery
worker does.
"""

from collections.abc import Iterator
from copy import deepcopy
import itertools
import json
from typing import Any

from flask.testing import FlaskClient
from foca.plugins import Plugin, Rejected
from pymongo import MongoClient
import pytest
import requests
import tes

from pro_tes.ga4gh.tes.states import States
from pro_tes.stages import StageFinished
from pro_tes.tasks import track_task_progress as tracking
from pro_tes.utils.db import DbDocumentConnector
from tests.conftest import DB, USER, subject
from tests.ga4gh.tes.conftest import (
    BASE_PATH,
    TASK,
    FakeBackend,
    PluginClient,
    relayed,
    stored,
)

NEXT = {"next_stage": {"name": "normal", "task": TASK}}
SIGNED_URL = "https://data.example.org/o?X-Amz-Signature=5ec2e7"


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


class Marker(Plugin[Any, Any]):
    """Changes each task sent to a TES instance, and keeps what it saw."""

    seen: list[dict[str, Any]]
    # what the first stage keeps in the plugin's state, and what the `forward`
    # phase of later stages raises, if anything
    state: Any = "first"
    error: Exception | None = None

    def on_forward(self, outbound: Any, ctx: Any) -> None:
        """Tag the task and add a header, or fail in later stages."""
        type(self).seen.append(
            {
                "stage": ctx.stage and (ctx.stage.name, ctx.stage.number),
                "task_id": ctx.task_id,
                "subject": ctx.principal.subject,
                "token": ctx.principal.token,
                "state": deepcopy(ctx.state),
                "urls": [
                    item.get("url") for item in outbound.payload.get("inputs", [])
                ],
            }
        )
        if ctx.stage is not None and self.error is not None:
            raise self.error
        ctx.state.setdefault("kept", self.state)
        tags = outbound.payload.get("tags") or {}
        outbound.payload["tags"] = {**tags, "marked": ctx.state["kept"]}
        outbound.headers["X-Marked"] = "yes"


@pytest.fixture
def marked(
    with_plugins: PluginClient,
    backend: type[FakeBackend],
    polls: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> FlaskClient:
    """Client of an app that runs `Marker` and `Stager`, which wants a next stage."""
    monkeypatch.setattr(Stager, "events", [], raising=False)
    monkeypatch.setattr(Stager, "answer", NEXT)
    monkeypatch.setattr(Marker, "seen", [], raising=False)
    serve(monkeypatch, backend, "EXECUTOR_ERROR")
    return with_plugins(
        {"stager": Stager, "marker": Marker},
        pipeline=[
            {"id": "stage", "alternatives": [{"plugin": "stager"}]},
            {"id": "mark", "alternatives": [{"plugin": "marker"}]},
        ],
    )


def create(client: FlaskClient) -> str:
    """Create a task.

    Args:
        client: Test client of the app.

    Returns:
        Its identifier.
    """
    return str(client.post(f"{BASE_PATH}/tasks", json=TASK).get_json()["id"])


def snapshot_of(
    mongo_client: MongoClient[dict[str, Any]], task_id: str
) -> dict[str, Any] | None:
    """Get the stored snapshot of the `forward` phase of a task.

    Args:
        mongo_client: Client of the test database.
        task_id: Identifier of the task.

    Returns:
        The snapshot, or `None` if there is none.
    """
    text = stored(mongo_client, task_id)["stages"].get("forward")
    return None if text is None else json.loads(text)


def ends_as_first_stage(
    client: FlaskClient,
    backend: type[FakeBackend],
    polls: list[dict[str, Any]],
    task_id: str,
) -> None:
    """Check that the task finishes as its first stage did, the only one sent.

    Args:
        client: Test client of the app.
        backend: The fake backend.
        polls: Arguments of the scheduled polls.
        task_id: Identifier of the task.
    """
    assert list(run_polls(client, polls, task_id)) == ["EXECUTOR_ERROR"]
    assert len(relayed(backend)) == 1
    assert [name for name, _ in Stager.events] == ["first"]


def test_forward_phase_of_next_stage(
    marked: FlaskClient,
    backend: type[FakeBackend],
    polls: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The next stage has the changes that `forward` plugins make (#635).

    Their hooks get the stage, the task's identifier, their state of the
    first stage and the caller, without token; credentials in URLs of the
    plugin's answer are gone before.
    """
    url = "https://user:secret@data.example.org/in"
    monkeypatch.setattr(
        Stager,
        "answer",
        {
            "next_stage": {
                "name": "normal",
                "task": {**TASK, "inputs": [{"url": url, "path": "/in"}]},
            }
        },
    )
    task_id = create(marked)
    assert list(run_polls(marked, polls, task_id)) == ["RUNNING", "COMPLETE"]
    assert [task.tags["marked"] for _, task in relayed(backend)] == ["first", "first"]
    assert [outbound.headers["X-Marked"] for outbound in backend.outbound] == [
        "yes"
    ] * 2
    first, second = Marker.seen
    assert (first["stage"], first["state"]) == (None, {})
    assert first["token"] is not None
    assert second == {
        "stage": ("normal", 1),
        "task_id": task_id,
        "subject": first["subject"],
        "token": None,
        "state": {"kept": "first"},
        "urls": ["https://data.example.org/in"],
    }


@pytest.mark.parametrize(
    "error", [Rejected("not for later stages"), RuntimeError(f"broken: {SIGNED_URL}")]
)
def test_next_stage_not_forwarded(
    marked: FlaskClient,
    backend: type[FakeBackend],
    polls: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    """If the phase rejects or fails, the task finishes as its last stage did."""
    monkeypatch.setattr(Marker, "error", error)
    task_id = create(marked)
    ends_as_first_stage(marked, backend, polls, task_id)
    assert f"Task '{task_id}': stage 'normal' not started" in caplog.text


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (Rejected("alice-data", title="alice-data"), "with status 400"),
        (RuntimeError("alice-data"), "PipelineFailed: Plugin step failed: mark"),
        # refused by proTES, whose message quotes the plugin's request
        ({"path": "/alice-data"}, "ValueError"),
        ({"payload": {"executors": "alice-data"}}, "Error"),
        (
            {
                "payload": {
                    **TASK,
                    "inputs": [{"url": "http://[alice-data", "path": "/i"}],
                }
            },
            "BadRequest",
        ),
    ],
)
def test_error_without_data_of_plugin(
    marked: FlaskClient,
    backend: type[FakeBackend],
    polls: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    change: Exception | dict[str, Any],
    reason: str,
) -> None:
    """Why a stage isn't sent is logged without what the plugin wrote."""
    on_forward = Marker.on_forward

    def change_later_stages(self: Marker, outbound: Any, ctx: Any) -> None:
        """Fail, or change the request, in later stages."""
        on_forward(self, outbound, ctx)
        if ctx.stage is None:
            return
        if isinstance(change, Exception):
            raise change
        for name, value in change.items():
            setattr(outbound, name, value)

    monkeypatch.setattr(Marker, "on_forward", change_later_stages)
    ends_as_first_stage(marked, backend, polls, create(marked))
    (message,) = [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("pro_tes") and "not started" in record.getMessage()
    ]
    assert reason in message
    assert "alice-data" not in message


def test_no_snapshot_after_resumed_poll_finished(
    marked: FlaskClient,
    backend: type[FakeBackend],
    polls: list[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task that finished while its creation hung gets no snapshot.

    Its tracking was resumed as stale while a plugin's `response` phase ran.
    """

    def on_response(self: Marker, response: Any, ctx: Any) -> None:
        """Resume the tracking, and run its polls to the end of the task."""
        mongo_client[DB]["tasks"].update_one({}, {"$set": {"tracking.polled_at": 0}})
        assert tracking.task__resume_tracking.run() == 1
        while polls:
            tracking.task__track_task_progress.run(**polls.pop(0))

    monkeypatch.setattr(Marker, "on_response", on_response, raising=False)
    task_id = create(marked)
    assert stored(mongo_client, task_id)["task"]["state"] == "EXECUTOR_ERROR"
    assert snapshot_of(mongo_client, task_id) is None


def test_snapshot_stored_for_the_worker_only(
    marked: FlaskClient,
    polls: list[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """The snapshot has no token, isn't served, and goes once the task ends."""
    task_id = create(marked)
    snapshot = snapshot_of(mongo_client, task_id)
    assert snapshot is not None
    assert [step["id"] for step in snapshot["pipeline"]["steps"]] == ["stage", "mark"]
    assert snapshot["states"]["marker"] == {"kept": "first"}
    assert snapshot["task_id"] == task_id
    text = json.dumps(snapshot)
    assert marked.environ_base["HTTP_AUTHORIZATION"].split()[1] not in text
    assert TASK["executors"][0]["image"] not in text
    for view in ("MINIMAL", "BASIC", "FULL"):
        response = marked.get(f"{BASE_PATH}/tasks/{task_id}?view={view}")
        assert "stages" not in response.get_json()
        response = marked.get(f"{BASE_PATH}/tasks?view={view}")
        assert '"stages"' not in response.text
    list(run_polls(marked, polls, task_id))
    assert snapshot_of(mongo_client, task_id) is None


@pytest.mark.parametrize("max_stages", [1, 2])
def test_no_snapshot_with_one_stage(
    with_plugins: PluginClient,
    polls: list[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    max_stages: int,
) -> None:
    """No snapshot is stored if `max_stages` allows no later stage."""
    monkeypatch.setattr(Stager, "events", [], raising=False)
    client = with_plugins(
        {"stager": Stager},
        pipeline=[{"id": "stage", "alternatives": [{"plugin": "stager"}]}],
        config_overlay={"custom": {"task_stages": {"max_stages": max_stages}}},
    )
    task_id = create(client)
    assert (snapshot_of(mongo_client, task_id) is None) is (max_stages == 1)


def test_no_snapshot_without_stage_plugin(
    with_plugins: PluginClient,
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No snapshot is stored if no plugin has the hook for finished stages."""
    monkeypatch.setattr(Marker, "seen", [], raising=False)
    client = with_plugins(
        {"marker": Marker},
        pipeline=[{"id": "mark", "alternatives": [{"plugin": "marker"}]}],
    )
    assert "stages" not in stored(mongo_client, create(client))


@pytest.mark.parametrize(
    "state",
    [
        "the token",
        SIGNED_URL,
        "see s3://user:secret@bucket/o",
        {"nested": [SIGNED_URL]},
        ("no", "JSON"),
        "x" * 70_000,
    ],
)
def test_unfit_state_not_stored(
    marked: FlaskClient,
    backend: type[FakeBackend],
    polls: list[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    state: Any,
) -> None:
    """States with tokens, signed URLs or credentials, or no JSON, aren't stored.

    The task runs, but gets no later stage: it finishes as its first did.
    """
    token = marked.environ_base["HTTP_AUTHORIZATION"].split()[1]
    monkeypatch.setattr(Marker, "state", token if state == "the token" else state)
    # not in a tag, as the first stage's task is relayed
    monkeypatch.setattr(Marker, "on_forward", _keep_state)
    task_id = create(marked)
    document = str(stored(mongo_client, task_id))
    assert snapshot_of(mongo_client, task_id) is None
    for secret in (token, "5ec2e7", "secret"):
        assert secret not in document
        assert secret not in caplog.text
    assert f"Task '{task_id}' gets no later stages" in caplog.text
    assert "plugin" in caplog.text
    ends_as_first_stage(marked, backend, polls, task_id)


def _keep_state(self: Marker, outbound: Any, ctx: Any) -> None:
    """Keep the plugin's `state` in its state, and change nothing."""
    ctx.state["kept"] = self.state


@pytest.mark.parametrize("snapshot", [None, "{}", "not JSON"])
def test_no_or_invalid_snapshot(
    marked: FlaskClient,
    backend: type[FakeBackend],
    polls: list[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
    snapshot: str | None,
) -> None:
    """Without a valid snapshot (e.g., created by 0.11.0), no stage is sent.

    Sent without the `forward` phase, it would miss what plugins do there.
    """
    task_id = create(marked)
    mongo_client[DB]["tasks"].update_one(
        {"task.id": task_id},
        {"$unset": {"stages.forward": ""}}
        if snapshot is None
        else {"$set": {"stages.forward": snapshot}},
    )
    ends_as_first_stage(marked, backend, polls, task_id)
    assert f"Task '{task_id}': stage 'normal' not started" in caplog.text


def test_snapshot_keeps_user_and_roles(
    marked: FlaskClient, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """The snapshot names the caller, for plugins that act per user."""
    snapshot = snapshot_of(mongo_client, create(marked))
    assert snapshot is not None
    principal = snapshot["principal"]
    assert principal["subject"] == subject(USER)
    assert set(principal) == {
        "subject",
        "subject_type",
        "acting_for",
        "issuer",
        "groups",
    }


def test_snapshot_of_retried_attempt(
    marked: FlaskClient,
    backend: type[FakeBackend],
    polls: list[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused task is retried without a plugin's change, if it asks for that.

    The snapshot then has the state of the accepted attempt.
    """
    response = requests.Response()
    response.status_code = 400

    def on_forward(self: Marker, outbound: Any, ctx: Any) -> None:
        """Change the task, unless it was refused with the change."""
        ctx.state["retried"] = ctx.refusal_retry
        if not ctx.refusal_retry:
            ctx.retry_on_refusal()
            outbound.payload["tags"] = {"marked": "yes"}

    monkeypatch.setattr(Marker, "on_forward", on_forward)
    sent: list[Any] = []
    forward = backend.forward

    def refuse_first(self: Any, outbound: Any, task: Any, **kwargs: Any) -> Any:
        """Refuse the first request, as the TES instance."""
        sent.append((outbound.backend.url, dict(task.tags or {})))
        if len(sent) == 1:
            raise requests.HTTPError(response=response)
        return forward(self, outbound, task=task, **kwargs)

    monkeypatch.setattr(backend, "forward", refuse_first)
    task_id = create(marked)
    (first_url, first_tags), (second_url, second_tags) = sent
    assert first_url == second_url
    assert first_tags["marked"] == "yes"
    assert "marked" not in second_tags
    snapshot = snapshot_of(mongo_client, task_id)
    assert snapshot is not None
    assert snapshot["states"]["marker"] == {"retried": True}
