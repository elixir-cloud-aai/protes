"""Tests of the Celery tasks tracking tasks at TES backends."""

from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import re
import time
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import Mock

from bson.errors import InvalidDocument
from bson.objectid import ObjectId
from celery.exceptions import Reject
from connexion import FlaskApp
from foca import get_collection, get_custom_config
from foca.models.config import Config
from foca.plugins import Backend
from foca.plugins.backends import BackendListConfig, RegistryEntry, ServiceEntry
from foca_plugins.generic.routing.carbon.live import Reading
from kombu.exceptions import OperationalError
import mongomock
from pydantic import ValidationError
from pymongo import MongoClient
from pymongo.collection import Collection
from pymongo.errors import (
    DocumentTooLarge,
    InvalidOperation,
    OperationFailure,
    ServerSelectionTimeoutError,
)
import pytest
import requests
import tes

from pro_tes.accounting import Accounting, Footprint
from pro_tes.app import init_app
from pro_tes.celery_worker import PREFETCH_MULTIPLIER, celery
from pro_tes.config_models import CustomConfig, Polling
from pro_tes.ga4gh.tes import backends
from pro_tes.ga4gh.tes.models import TesExecutorLog, TesTaskLog
from pro_tes.tasks import track_task_progress
from pro_tes.utils.db import DbDocumentConnector
from tests.conftest import DB, MONGODB_TEST_URI, OTHER_DB

# Arguments of the Celery task
ARGS: dict[str, Any] = {
    "worker_id": "worker-1",
    "remote_host": "https://tes.example.org/",
    "remote_base_path": "/api/",
    "remote_task_id": "remote-1",
}
OUTPUT = tes.OutputFileLog(url="s3://bucket/out", path="/out", size_bytes=10)
TRACK = track_task_progress.task__track_task_progress
# Token of the run of a poll, for helpers called directly
CLAIM = "claim-1"


class FakeClient:
    """TES client of a backend serving a task with a sequence of states.

    States are served in turn, the last one repeatedly; `None` stands for a
    failed request.

    Attributes:
        url: URL of the backend.
        backend: Configuration of the backend.
    """

    states: ClassVar[list[str | None]] = ["COMPLETE"]
    outputs: ClassVar[list[tes.OutputFileLog]] = [OUTPUT]
    # Views of the requests; logs of the view `FULL`, and whether it fails or
    # serves another state
    views: ClassVar[list[str]] = []
    full_logs: ClassVar[dict[str, Any]] = {}
    # Fields of the task log of the other views (e.g., its times)
    basic_logs: ClassVar[dict[str, Any]] = {}
    full_error: ClassVar[Exception | None] = None
    full_state: ClassVar[str | None] = None
    # Called when the view `FULL` is requested
    on_full: ClassVar[Callable[[], None] | None] = None
    # Clients created, and requested task identifiers
    clients: ClassVar[list["FakeClient"]] = []
    requested: ClassVar[list[str]] = []
    # Identifiers of tasks whose cancel was requested, and the error of it
    canceled: ClassVar[list[str]] = []
    cancel_error: ClassVar[Exception | None] = None

    def __init__(
        self, url: str, backend: Backend, entry: ServiceEntry | RegistryEntry
    ) -> None:
        """Create the client."""
        self.url = url
        self.backend = backend
        self.entry = entry
        self.clients.append(self)

    def get_task(self, task_id: str, view: str = "BASIC") -> tes.Task:
        """Get the task, in its next state, with one log.

        The view `FULL` is served the last state, with the logs of `full_logs`.

        Raises:
            Exception: The view is `FULL`, and `full_error` is set.
            requests.HTTPError: The state is `None`.
        """
        self.views.append(view)
        if view == "FULL":
            if FakeClient.on_full is not None:
                FakeClient.on_full()
            if self.full_error is not None:
                raise self.full_error
            return tes.Task(
                id=task_id,
                state=self.full_state or self.states[-1],
                logs=[tes.TaskLog(outputs=self.outputs, **self.full_logs)],
            )
        self.requested.append(task_id)
        state = self.states[0]
        if len(self.states) > 1:
            self.states.pop(0)
        if state is None:
            raise requests.HTTPError("503")
        return tes.Task(
            id=task_id,
            state=state,
            logs=[tes.TaskLog(logs=[], outputs=self.outputs, **self.basic_logs)],
        )

    def cancel_task(self, task_id: str) -> None:
        """Record the cancel of a task.

        Raises:
            Exception: `cancel_error` is set.
        """
        self.canceled.append(task_id)
        if self.cancel_error is not None:
            raise self.cancel_error


@pytest.fixture
def client_class(monkeypatch: pytest.MonkeyPatch) -> type[FakeClient]:
    """Fake TES client, whose task is complete."""
    monkeypatch.setattr(FakeClient, "states", ["COMPLETE"])
    monkeypatch.setattr(FakeClient, "outputs", [OUTPUT])
    monkeypatch.setattr(FakeClient, "clients", [])
    monkeypatch.setattr(FakeClient, "requested", [])
    monkeypatch.setattr(FakeClient, "views", [])
    monkeypatch.setattr(FakeClient, "basic_logs", {})
    monkeypatch.setattr(FakeClient, "full_logs", {})
    monkeypatch.setattr(FakeClient, "full_error", None)
    monkeypatch.setattr(FakeClient, "full_state", None)
    monkeypatch.setattr(FakeClient, "on_full", None)
    monkeypatch.setattr(FakeClient, "canceled", [])
    monkeypatch.setattr(FakeClient, "cancel_error", None)
    monkeypatch.setattr(backends, "TesClient", FakeClient)
    return FakeClient


@pytest.fixture
def scheduled(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Polls scheduled by the Celery tasks (not run).

    Each with its arguments (`kwargs`) and `countdown`, in order.
    """
    calls: list[dict[str, Any]] = []

    def apply_async(**kwargs: Any) -> None:
        """Record the scheduled poll."""
        calls.append(kwargs)

    monkeypatch.setattr(TRACK, "apply_async", apply_async)
    return calls


def insert_task(
    collection: Collection[dict[str, Any]],
    worker_id: str = ARGS["worker_id"],
    state: str = "QUEUED",
    **fields: Any,
) -> None:
    """Store a task, by default a queued one, as the controller does.

    Args:
        collection: Database collection of the tasks.
        worker_id: Worker identifier of the task.
        state: State of the task.
        **fields: Further fields of the document.
    """
    collection.insert_one(
        {
            "worker_id": worker_id,
            "task": {
                "id": f"TASK-{worker_id}",
                "state": state,
                "executors": [],
                "logs": [{"logs": [], "outputs": []}],
            },
            **fields,
        }
    )


@pytest.fixture
def tasks(app: FlaskApp) -> Iterator[Collection[dict[str, Any]]]:
    """Collection of the tasks, with a queued task; in an app context."""
    with app.app.app_context():
        collection = get_collection(DB, "tasks")
        insert_task(collection)
        yield collection


@pytest.fixture
def stored_states(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """States stored by the Celery task, in order (changes only)."""
    calls: list[str] = []
    store = track_task_progress._store_state

    def record(
        collection: Collection[dict[str, Any]], worker_id: str, **kwargs: Any
    ) -> None:
        """Store the state, and record it if it was stored."""
        before = collection.find_one({"worker_id": worker_id})
        store(collection=collection, worker_id=worker_id, **kwargs)
        after = collection.find_one({"worker_id": worker_id})
        assert before is not None and after is not None
        if after["task"]["state"] != before["task"]["state"]:
            calls.append(after["task"]["state"])

    store_final = track_task_progress._store_final

    def record_final(
        db_client: DbDocumentConnector, worker_id: str, **kwargs: Any
    ) -> None:
        """Store the final state, and record it if it was stored."""
        before = db_client.collection.find_one({"worker_id": worker_id})
        store_final(db_client=db_client, worker_id=worker_id, **kwargs)
        after = db_client.collection.find_one({"worker_id": worker_id})
        assert before is not None and after is not None
        if after["task"]["state"] != before["task"]["state"]:
            calls.append(after["task"]["state"])

    monkeypatch.setattr(track_task_progress, "_store_state", record)
    monkeypatch.setattr(track_task_progress, "_store_final", record_final)
    return calls


@pytest.fixture
def polling(app: FlaskApp) -> Polling:
    """Polling configuration of the app (changed by tests)."""
    return get_custom_config(CustomConfig).controllers.post_task.polling


def run(**kwargs: Any) -> None:
    """Run one poll of the Celery task (in the current app context).

    Args:
        **kwargs: Arguments that replace those of `ARGS` or are added.
    """
    TRACK.run(**{**ARGS, **kwargs})


def track(scheduled: list[dict[str, Any]], limit: int = 50) -> list[int]:
    """Track the task: run the first poll, and then each scheduled one.

    Args:
        scheduled: Polls scheduled, as recorded by fixture `scheduled`.
        limit: Maximum number of polls.

    Returns:
        Seconds until each scheduled poll (`countdown`), in order.
    """
    countdowns: list[int] = []
    run()
    for _ in range(limit):
        if not scheduled:
            return countdowns
        call = scheduled.pop(0)
        assert not scheduled, "more than one poll scheduled"
        countdowns.append(call["countdown"])
        TRACK.run(**call["kwargs"])
    pytest.fail("tracking didn't end")  # pragma: no cover


def current_poll(collection: Collection[dict[str, Any]]) -> str | None:
    """Get the identifier of the poll tracking the task of `ARGS`.

    Args:
        collection: Database collection of the tasks.

    Returns:
        Identifier, or `None` if there is none.
    """
    document = collection.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    return (document.get("tracking") or {}).get("poll")


@pytest.mark.parametrize("db_name", [None, OTHER_DB])
def test_task_tracked(
    monkeypatch: pytest.MonkeyPatch,
    mongo_client: MongoClient[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    db_name: str | None,
) -> None:
    """The state and outputs are stored in the configured database.

    That is, database `taskStore`, or the database named by environment
    variable `MONGO_DBNAME` (instead of a hard-coded `taskStore`); py-tes
    returns output sizes as integers.
    """
    if db_name is not None:
        monkeypatch.setenv("MONGO_DBNAME", db_name)
    app = init_app()
    collection = mongo_client[db_name or DB]["tasks"]
    insert_task(collection)
    with app.app.app_context():
        run()
    document = collection.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"
    assert document["task"]["logs"][0]["outputs"] == [
        {"url": "s3://bucket/out", "path": "/out", "size_bytes": "10"}
    ]
    assert not scheduled


def stored_log(collection: Collection[dict[str, Any]]) -> dict[str, Any]:
    """Get the first log of the stored task.

    Args:
        collection: Database collection of the tasks.

    Returns:
        The log, as stored.
    """
    document = collection.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    log: dict[str, Any] = document["task"]["logs"][0]
    return log


def test_full_logs_stored(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """A finished task is got once in the view `FULL`, for its logs."""
    client_class.states = ["RUNNING", "COMPLETE"]
    client_class.full_logs = {
        "logs": [tes.ExecutorLog(exit_code=1, stdout="out", stderr="err")],
        "system_logs": ["node failed"],
    }
    run()
    assert client_class.views == ["BASIC"]
    track(scheduled)
    assert client_class.views == ["BASIC", "BASIC", "FULL"]
    log = stored_log(tasks)
    assert log["logs"][0]["stdout"] == "out"
    assert log["logs"][0]["stderr"] == "err"
    assert log["system_logs"] == ["node failed"]


@pytest.mark.parametrize(
    "error", [requests.ReadTimeout("slow"), ValueError("no JSON"), KeyError("x")]
)
def test_full_logs_unavailable(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    error: Exception,
) -> None:
    """A failure to get the logs doesn't lose the final state and the outputs."""
    client_class.full_error = error
    run()
    assert "FULL" in client_class.views
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"
    assert document["task"]["logs"][0]["outputs"][0]["url"] == OUTPUT.url
    assert not scheduled


def test_full_logs_with_final_state(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The final state appears only together with the logs.

    Clients that wait for it may read the logs once, right after it.
    """
    seen: list[str] = []
    update_if = DbDocumentConnector.update_if

    def writes(self: DbDocumentConnector, query: Any, update: Any) -> bool:
        """Check the state before the write, which has it and the logs."""
        document = tasks.find_one({"worker_id": ARGS["worker_id"]})
        assert document is not None
        assert document["task"]["state"] == "QUEUED"
        fields = update["$set"]
        assert fields["task.state"] == "COMPLETE"
        assert fields["task.logs"][0]["logs"][0]["stdout"] == "out"
        assert fields["task.logs"][0]["system_logs"] == ["node failed"]
        return update_if(self, query, update)

    monkeypatch.setattr(DbDocumentConnector, "update_if", writes)

    def record() -> None:
        """Record the stored state when the logs are requested."""
        document = tasks.find_one({"worker_id": ARGS["worker_id"]})
        assert document is not None
        seen.append(document["task"]["state"])

    client_class.on_full = record
    client_class.full_logs = {
        "logs": [tes.ExecutorLog(exit_code=1, stdout="out")],
        "system_logs": ["node failed"],
    }
    run()
    assert seen == ["QUEUED"]
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"


TOO_LARGE = [
    DocumentTooLarge("too large"),
    OperationFailure("too large", code=10334),
    OperationFailure("too large", code=17419),
    # e.g., of output URLs with lone surrogates
    UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed"),
    InvalidDocument("can't be encoded"),
]


@pytest.fixture
def too_large(monkeypatch: pytest.MonkeyPatch) -> Callable[[Exception, int], None]:
    """Make the first attempts to store a final task fail.

    Returns:
        Function to set the error, and the number of attempts that fail.
    """
    update_if = DbDocumentConnector.update_if

    def setup(error: Exception, failures: int) -> None:
        """Set the error, and the number of attempts that fail."""
        left = [error] * failures

        def fail(self: DbDocumentConnector, query: Any, update: Any) -> bool:
            """Fail while errors are left, otherwise store."""
            if left:
                raise left.pop()
            return update_if(self, query, update)

        monkeypatch.setattr(DbDocumentConnector, "update_if", fail)

    return setup


@pytest.mark.parametrize("error", TOO_LARGE)
def test_too_large_without_log_texts(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    too_large: Callable[[Exception, int], None],
    error: Exception,
) -> None:
    """A document that is too large is stored without the text of the logs."""
    client_class.full_logs = {
        "logs": [tes.ExecutorLog(exit_code=1, stdout="out", stderr="err")],
        "system_logs": ["node failed"],
    }
    too_large(error, 1)
    run()
    log = stored_log(tasks)
    assert log["logs"] == [{"exit_code": 1}]
    assert not log.get("system_logs")
    assert log["outputs"][0]["url"] == OUTPUT.url
    assert not scheduled


@pytest.mark.parametrize("error", TOO_LARGE)
def test_too_large_without_logs(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    too_large: Callable[[Exception, int], None],
    error: Exception,
) -> None:
    """If that doesn't help, outputs and executor logs are left out as well."""
    client_class.full_logs = {"logs": [tes.ExecutorLog(exit_code=1, stdout="out")]}
    too_large(error, 2)
    run()
    log = stored_log(tasks)
    assert log["logs"] == []
    assert log["outputs"] == []
    assert not scheduled
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"


def test_too_large_state_kept(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    too_large: Callable[[Exception, int], None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """If nothing can be stored, the state stays, and tracking ends."""
    too_large(DocumentTooLarge("too large"), 3)
    run()
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"
    assert not scheduled
    assert "not stored" in caplog.text


def lost_mid_run(
    collection: Collection[dict[str, Any]], poll: str | None = None, attempt: int = 0
) -> None:
    """Mark a poll as started, as if its worker was lost while it ran.

    Args:
        collection: Database collection of the tasks.
        poll: Identifier of the poll.
        attempt: Number of retries of the poll before the run.
    """
    collection.update_one(
        {"worker_id": ARGS["worker_id"]},
        {
            "$set": {
                track_task_progress.STARTED_FIELD: {"poll": poll, "attempt": attempt}
            }
        },
    )


def test_redelivered_poll_without_full_logs(
    tasks: Collection[dict[str, Any]], client_class: type[FakeClient]
) -> None:
    """A poll delivered again skips the logs, which may have cost its worker.

    That is, a poll that started before, and whose worker was lost.
    """
    lost_mid_run(tasks)
    TRACK.push_request(delivery_info={"redelivered": True})
    try:
        run()
    finally:
        TRACK.pop_request()
    assert client_class.views == ["BASIC"]
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"


@pytest.mark.parametrize(
    ("started", "retries"),
    [
        pytest.param(None, 0, id="field-absent"),
        pytest.param("other", 0, id="other-poll"),
        pytest.param(None, 1, id="retry-of-poll"),
    ],
)
def test_redelivered_poll_never_run(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    started: str | None,
    retries: int,
) -> None:
    """A poll delivered again that never ran stores the task with its logs.

    E.g., a poll that a worker reserved and returned to the broker when it
    shut down; also if an earlier poll of the task started (`started`), or
    an earlier attempt of the same poll, which a retry follows (`retries`).
    """
    client_class.full_logs = {"system_logs": ["node failed"]}
    if started is not None or retries:
        lost_mid_run(tasks, poll=started)
    TRACK.push_request(delivery_info={"redelivered": True}, retries=retries)
    try:
        run()
    finally:
        TRACK.pop_request()
    assert client_class.views == ["BASIC", "FULL"]
    assert stored_log(tasks)["system_logs"] == ["node failed"]


def test_poll_start_stored(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """Polls store that they started, also the first poll (without identifier)."""
    client_class.states = ["RUNNING"]
    run()
    document = tasks.find_one({})
    assert document is not None
    assert document["tracking"]["started"] == {"poll": None, "attempt": 0}
    (call,) = scheduled
    TRACK.run(**call["kwargs"])
    document = tasks.find_one({})
    assert document is not None
    assert document["tracking"]["started"] == {
        "poll": call["kwargs"]["poll"],
        "attempt": 0,
    }


def test_redelivered_poll_keeps_logs(
    tasks: Collection[dict[str, Any]], client_class: type[FakeClient]
) -> None:
    """A poll delivered again after the task was stored doesn't replace its logs."""
    client_class.full_logs = {"system_logs": ["node failed"]}
    run()
    TRACK.push_request(delivery_info={"redelivered": True})
    try:
        run()
    finally:
        TRACK.pop_request()
    assert stored_log(tasks)["system_logs"] == ["node failed"]


def test_full_logs_empty(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A view `FULL` without logs doesn't lose the outputs of the last poll."""
    get_task = client_class.get_task

    def without_logs(self: FakeClient, task_id: str, view: str = "BASIC") -> tes.Task:
        """Get the task, without logs in the view `FULL`."""
        task = get_task(self, task_id=task_id, view=view)
        if view == "FULL":
            task.logs = []
        return task

    monkeypatch.setattr(client_class, "get_task", without_logs)
    run()
    assert client_class.views == ["BASIC", "FULL"]
    assert stored_log(tasks)["outputs"][0]["url"] == OUTPUT.url


def test_final_state_kept_on_failure(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If storing the logs fails, the final state is stored without them."""

    def fail(**kwargs: Any) -> None:
        """Fail."""
        raise ValueError("invalid")

    monkeypatch.setattr(track_task_progress, "_store_final", fail)
    with pytest.raises(ValueError, match="invalid"):
        run()
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"


def test_other_database_errors_not_too_large(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    too_large: Callable[[Exception, int], None],
) -> None:
    """Other errors of MongoDB are left to the retries of the Celery task."""
    too_large(OperationFailure("not primary", code=10107), 1)
    db_client = DbDocumentConnector(collection=tasks, worker_id=str(ARGS["worker_id"]))
    response = tes.Task(id="remote-1", state="COMPLETE", logs=[tes.TaskLog(logs=[])])
    with pytest.raises(OperationFailure):
        track_task_progress._store_final(
            db_client=db_client,
            worker_id=ARGS["worker_id"],
            response=response,
            full=True,
        )


def test_too_many_logs(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """Tracking ends with many short logs, which the size limit doesn't cover.

    The document exceeds the limit of MongoDB; mongomock has no such limit.
    """
    client_class.full_logs = {"system_logs": ["x"] * 1_500_000}
    run()
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"
    assert not scheduled
    log = document["task"]["logs"][0]
    assert log["outputs"][0]["url"] == OUTPUT.url
    if MONGODB_TEST_URI:
        assert not log.get("system_logs")


def test_backend_times_stored(
    tasks: Collection[dict[str, Any]], client_class: type[FakeClient]
) -> None:
    """The times of a finished task are those of its backend, not of proTES.

    proTES stores when it received the task as the start of its log, and when
    it forwarded it as the end (cf.
    :py:class:`pro_tes.ga4gh.tes.task_runs.TaskRuns`); its metadata is kept.
    """
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {
            "$set": {
                "task.logs.0.start_time": "2026-11-27T10:00:00+00:00",
                "task.logs.0.end_time": "2026-11-27T10:00:00.500000+00:00",
                "task.logs.0.metadata": {"key": "value"},
            }
        },
    )
    client_class.full_logs = {
        "start_time": "2026-11-27T10:00:05Z",
        "end_time": "2026-11-27T10:01:05Z",
    }
    run()
    log = stored_log(tasks)
    assert log["start_time"] == "2026-11-27T10:00:05+00:00"
    assert log["end_time"] == "2026-11-27T10:01:05+00:00"
    assert log["metadata"] == {"key": "value"}


@pytest.mark.parametrize(
    "reported", ["2026-11-27T12:00:05+02:00", "2026-11-27T10:00:05"]
)
def test_backend_times_in_utc(
    tasks: Collection[dict[str, Any]], client_class: type[FakeClient], reported: str
) -> None:
    """Times of a backend are stored in UTC; times without offset count as UTC."""
    client_class.full_logs = {
        "start_time": reported,
        "logs": [tes.ExecutorLog(exit_code=0, start_time=reported)],
    }
    run()
    log = stored_log(tasks)
    assert log["start_time"] == "2026-11-27T10:00:05+00:00"
    assert log["logs"][0]["start_time"] == "2026-11-27T10:00:05+00:00"


def test_backend_time_beyond_utc_range(
    tasks: Collection[dict[str, Any]], client_class: type[FakeClient]
) -> None:
    """A time that can't be expressed in UTC is stored as reported."""
    client_class.full_logs = {"end_time": "9999-12-31T23:00:00-05:00"}
    run()
    assert stored_log(tasks)["end_time"] == "9999-12-31T23:00:00-05:00"


def test_backend_without_times(
    tasks: Collection[dict[str, Any]], client_class: type[FakeClient]
) -> None:
    """The times of proTES aren't kept if the backend reports none."""
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {
            "$set": {
                "task.logs.0.start_time": "2026-11-27T10:00:00+00:00",
                "task.logs.0.end_time": "2026-11-27T10:00:00.500000+00:00",
            }
        },
    )
    run()
    log = stored_log(tasks)
    assert "start_time" not in log
    assert "end_time" not in log


def test_backend_without_task_logs(tasks: Collection[dict[str, Any]]) -> None:
    """The times of proTES aren't kept if the backend reports no task log."""
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {"$set": {"task.logs.0.start_time": "2026-11-27T10:00:00+00:00"}},
    )
    db_client = DbDocumentConnector(collection=tasks, worker_id=str(ARGS["worker_id"]))
    track_task_progress._store_final(
        db_client=db_client,
        worker_id=str(ARGS["worker_id"]),
        response=tes.Task(id="remote-1", state="COMPLETE", logs=[]),
        full=True,
    )
    log = stored_log(tasks)
    assert "start_time" not in log


def test_more_logs_than_stored(tasks: Collection[dict[str, Any]]) -> None:
    """Further log entries of a backend (e.g., of retries) are added."""
    db_client = DbDocumentConnector(collection=tasks, worker_id=str(ARGS["worker_id"]))
    response = tes.Task(
        id="remote-1",
        state="COMPLETE",
        logs=[
            tes.TaskLog(logs=[], outputs=[]),
            tes.TaskLog(
                logs=[tes.ExecutorLog(exit_code=1)],
                outputs=[
                    tes.OutputFileLog(
                        url="s3://user:secret@bucket/out", path="/out", size_bytes=1
                    )
                ],
                system_logs=["retried"],
                start_time="2026-11-04T10:00:00Z",
                end_time="2026-11-04T11:00:00Z",
                metadata={"remote": "value"},
            ),
        ],
    )
    track_task_progress._store_final(
        db_client=db_client,
        worker_id=str(ARGS["worker_id"]),
        response=response,
        full=True,
    )
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert len(document["task"]["logs"]) == 2
    log = document["task"]["logs"][1]
    assert log["logs"] == [{"exit_code": 1}]
    assert log["outputs"][0]["url"] == "s3://bucket/out"
    assert log["system_logs"] == ["retried"]
    assert log["start_time"] == "2026-11-04T10:00:00+00:00"
    assert log["end_time"] == "2026-11-04T11:00:00+00:00"
    assert "metadata" not in log


def test_no_log_texts_without_limit() -> None:
    """With a limit of 0, logs that a backend sends anyway aren't stored."""
    logs = [
        TesTaskLog(
            logs=[TesExecutorLog(exit_code=0, stdout="out", stderr="err")],
            outputs=[],
            system_logs=["node failed"],
        )
    ]
    track_task_progress._limit_logs(logs, 0)
    assert logs[0].logs[0].stdout is None
    assert logs[0].logs[0].stderr is None
    assert logs[0].system_logs is None


def test_final_states_disagree(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    stored_states: list[str],
    polling: Polling,
) -> None:
    """A final state that the view `FULL` contradicts isn't stored.

    The task is polled again, and stored once both agree, with its logs
    (e.g., a TESK that briefly reports `SYSTEM_ERROR` for a task whose Job is
    finishing).
    """
    client_class.states = ["SYSTEM_ERROR", "COMPLETE"]
    client_class.full_logs = {"system_logs": ["done"]}
    countdowns = track(scheduled)
    assert client_class.views == ["BASIC", "FULL", "BASIC", "FULL"]
    assert countdowns == [polling.wait]
    assert stored_states == ["COMPLETE"]
    assert stored_log(tasks)["system_logs"] == ["done"]


def test_final_states_keep_disagreeing(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    stored_states: list[str],
) -> None:
    """A task whose final states keep disagreeing still finishes.

    After `MAX_DISAGREEMENTS` polls again, the final state of the last poll is
    stored, without the logs of the view `FULL`.
    """
    client_class.full_state = "RUNNING"
    client_class.full_logs = {"system_logs": ["log"]}
    countdowns = track(scheduled)
    assert len(countdowns) == track_task_progress.MAX_DISAGREEMENTS
    assert client_class.views.count("FULL") == len(countdowns) + 1
    assert stored_states == ["COMPLETE"]
    assert not stored_log(tasks).get("system_logs")


def test_final_states_disagree_tracked_elsewhere(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """A poll that lost the tracking meanwhile neither stores nor schedules."""
    client_class.full_state = "RUNNING"

    def take_over() -> None:
        """Pass the tracking to another chain of polls."""
        tasks.update_one(
            {"worker_id": ARGS["worker_id"]},
            {"$set": {track_task_progress.POLL_FIELD: "other"}},
        )

    client_class.on_full = take_over
    run()
    assert not scheduled
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "QUEUED"


def test_final_states_disagree_after_other_delivery(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """A poll doesn't poll again once another delivery stored a final state.

    E.g., a delivery of the same poll running concurrently, whose views agreed;
    a further poll might store an unfinished state over it.
    """
    client_class.full_state = "RUNNING"

    def store_final() -> None:
        """Store a final state, as another delivery of the poll."""
        tasks.update_one(
            {"worker_id": ARGS["worker_id"]}, {"$set": {"task.state": "COMPLETE"}}
        )

    client_class.on_full = store_final
    run()
    assert not scheduled
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert "disagreements" not in document.get("tracking", {})


def test_disagreements_reset_when_unfinished(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    stored_states: list[str],
) -> None:
    """Contradicted final states count only until an unfinished state.

    A backend that briefly reports a final state more often than
    `MAX_DISAGREEMENTS` over the runtime of a task doesn't finish it.
    """
    episodes = track_task_progress.MAX_DISAGREEMENTS + 1
    states: list[str | None] = ["SYSTEM_ERROR", "RUNNING"] * episodes
    client_class.states = [*states, "COMPLETE"]
    track(scheduled)
    assert stored_states == ["RUNNING", "COMPLETE"]


@pytest.mark.parametrize(("counted_by", "repolled"), [(None, True), ("other", False)])
def test_redelivered_poll_after_disagreement(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    counted_by: str | None,
    repolled: bool,
) -> None:
    """A poll delivered again after it counted a contradicted state polls again.

    E.g., if its worker was lost before the next poll took over; without the
    view `FULL`, which may have cost its worker. A count of an earlier poll
    doesn't keep a poll delivered again (e.g., after its worker ran out of
    memory getting the view `FULL`) from storing the final state.
    """
    client_class.states = ["SYSTEM_ERROR"]
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {
            "$set": {
                track_task_progress.DISAGREEMENTS_FIELD: 1,
                # the poll of `run` has no identifier
                track_task_progress.DISAGREED_POLL_FIELD: counted_by,
            }
        },
    )
    lost_mid_run(tasks)
    TRACK.push_request(delivery_info={"redelivered": True})
    try:
        run()
    finally:
        TRACK.pop_request()
    assert client_class.views == ["BASIC"]
    assert len(scheduled) == int(repolled)
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == ("QUEUED" if repolled else "SYSTEM_ERROR")


def test_full_logs_turned_off(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With `max_log_size: 0`, logs are neither got nor stored."""
    post_task = get_custom_config(CustomConfig).controllers.post_task
    monkeypatch.setattr(post_task, "max_log_size", 0)
    client_class.outputs = [OUTPUT]
    run()
    assert client_class.views == ["BASIC"]
    assert stored_log(tasks)["outputs"]


def test_logs_limited(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Small logs are kept, and long ones keep their end, within the limit."""
    post_task = get_custom_config(CustomConfig).controllers.post_task
    monkeypatch.setattr(post_task, "max_log_size", 1000)
    client_class.full_logs = {
        "logs": [
            tes.ExecutorLog(exit_code=1, stdout="o" * 5000 + "END", stderr="small"),
        ],
        "system_logs": ["é" * 5000 + "END"],
    }
    run()
    log = stored_log(tasks)
    stdout = log["logs"][0]["stdout"]
    system_log = log["system_logs"][0]
    assert log["logs"][0]["stderr"] == "small"
    assert stdout.startswith(track_task_progress.TRUNCATED)
    assert stdout.endswith("END")
    assert system_log.startswith(track_task_progress.TRUNCATED)
    assert system_log.endswith("éEND")
    total = len(stdout.encode()) + len(system_log.encode()) + len("small")
    assert 900 < total <= 1000


@pytest.mark.parametrize(
    ("sizes", "limit", "share"),
    [
        ([], 10, 10),
        ([3, 3], 10, 10),
        ([5, 5], 10, 10),
        ([1, 100], 10, 9),
        ([100, 100], 10, 5),
        ([1, 2, 100, 100], 11, 4),
        ([100], 0, 0),
    ],
)
def test_log_share(sizes: list[int], limit: int, share: int) -> None:
    """Short logs are kept; what they leave is shared among the long ones."""
    assert track_task_progress._log_share(sizes, limit) == share


@pytest.mark.parametrize(
    ("value", "size", "expected"),
    [
        ("abc", 3, "abc"),
        ("abcd", 3, "bcd"),
        ("abcd", 0, ""),
        ("x" * 100, 50, f"{track_task_progress.TRUNCATED}{'x' * 22}"),
        ("é", 1, ""),
        ("a\ud800", 10, "a?"),
    ],
)
def test_cut(value: str, size: int, expected: str) -> None:
    """Logs are cut in bytes, to whole characters, and can be stored."""
    assert track_task_progress._cut(value, size) == expected


def test_output_credentials_removed(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """Credentials in the URLs of outputs that backends log aren't stored.

    E.g., of tasks that earlier versions forwarded with credentials; URLs
    that can't be parsed are stored as logged.
    """
    client_class.outputs = [
        tes.OutputFileLog(url="s3://user:pw@bucket/out", path="/out", size_bytes=1),
        tes.OutputFileLog(url="https://[bad/out", path="/bad", size_bytes=1),
    ]
    run()
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    urls = [output["url"] for output in document["task"]["logs"][0]["outputs"]]
    assert urls == ["s3://bucket/out", "https://[bad/out"]


def test_output_url_queries_removed(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """Queries of HTTP(S) URLs in logs aren't stored (#604).

    E.g., the signatures of presigned URLs of outputs, also of the files of
    directory outputs, and of URLs that system logs quote; object keys of
    other URLs may contain `?`.
    """
    signed = "https://bucket.s3.example.org/dir/{}?X-Amz-Signature=abc"
    client_class.outputs = [
        tes.OutputFileLog(url=signed.format("a.txt"), path="/dir/a.txt", size_bytes=1),
        tes.OutputFileLog(url=signed.format("b.txt"), path="/dir/b.txt", size_bytes=1),
        tes.OutputFileLog(url="s3://bucket/key?x", path="/key", size_bytes=1),
        tes.OutputFileLog(url="https://[bad/out?sig=1", path="/bad", size_bytes=1),
    ]
    client_class.full_logs = {
        "system_logs": [f"upload to {signed.format('a.txt')} failed", "s3://b/k?x"]
    }
    run()
    log = stored_log(tasks)
    assert [output["url"] for output in log["outputs"]] == [
        "https://bucket.s3.example.org/dir/a.txt",
        "https://bucket.s3.example.org/dir/b.txt",
        "s3://bucket/key?x",
        "https://[bad/out",
    ]
    assert log["system_logs"] == [
        "upload to https://bucket.s3.example.org/dir/a.txt?<redacted> failed",
        "s3://b/k?x",
    ]
    assert "Signature" not in str(tasks.find_one({}))


def test_system_logs_redacted_before_cut(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Signed URLs are redacted before system logs are cut (#604).

    A cut may leave a URL without its scheme, which isn't recognised then.
    """
    post_task = get_custom_config(CustomConfig).controllers.post_task
    monkeypatch.setattr(post_task, "max_log_size", 60)
    url = "https://bucket.s3.example.org/out?X-Amz-Signature=" + "s" * 40
    client_class.full_logs = {"system_logs": [f"upload to {url} failed"]}
    run()
    (system_log,) = stored_log(tasks)["system_logs"]
    assert system_log.startswith(track_task_progress.TRUNCATED)
    assert system_log.endswith("out?<redacted> failed")
    assert "Signature" not in system_log


def test_poll_error_without_task_data(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failed polls are logged without the task data that errors quote (#604)."""
    signed = "https://bucket.s3.example.org/out?X-Amz-Signature=abc"

    def unreadable(self: FakeClient, task_id: str, view: str = "BASIC") -> tes.Task:
        raise tes.utils.UnmarshalError(f"{{'url': '{signed}'}} could not be read")

    monkeypatch.setattr(client_class, "get_task", unreadable)
    run()
    assert "Poll 1 of the task at its backend failed: UnmarshalError" in caplog.text
    assert "example.org" not in caplog.text
    assert "Signature" not in caplog.text


@pytest.mark.parametrize(
    "forwards",
    [
        [{"id": "remote-1", "url": "x", "forward_time": "t"}],
        {"id": "remote-1", "url": "x", "forwarded_to": {"id": "r", "url": "y"}},
    ],
)
def test_stored_forwards_tracked(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    forwards: Any,
) -> None:
    """Tasks stored with forwards (before 0.4.0) are tracked (#324).

    Their final logs are stored without the forwards, which are no longer
    served.
    """
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {"$set": {"task.logs.0.metadata": {"forwarded_to": forwards, "a": "b"}}},
    )
    run()
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"
    assert document["task"]["logs"][0]["metadata"] == {"a": "b"}
    assert not scheduled
    # tracked by `tes_endpoint.task_id`, not by the forwards
    assert set(client_class.requested) == {"remote-1"}


def test_backend_client(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """The backend is called at its URL, with its configuration (credentials)."""
    run()
    (cli,) = client_class.clients
    assert cli.url == "https://tes.example.org/api"
    assert cli.backend == Backend(
        id="https://tes.example.org", url="https://tes.example.org", auth="none"
    )
    assert cli.entry.url == "https://tes.example.org"
    assert set(client_class.requested) == {"remote-1"}


@pytest.mark.parametrize("discovered", [False, True])
def test_backend_not_configured(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    stored_states: list[str],
    polling: Polling,
    discovered: bool,
) -> None:
    """Polls of tasks whose backend is unknown fail like other polls.

    E.g., backends no longer configured, or not discovered (yet, or for the
    time being): the task may still run there, so it doesn't fail, and is
    tracked again once its backend is known.
    """
    polling.attempts = 2
    tes_config = get_custom_config(CustomConfig).tes
    tes_config.backends = BackendListConfig.model_validate(
        [
            {
                "type": "ga4gh-service-registry",
                "url": "https://registry.example.org/api",
                "auth": "none",
            }
        ]
        if discovered
        else []
    )
    run()
    run(**scheduled.pop()["kwargs"])
    assert stored_states == ["UNKNOWN"]
    assert not client_class.clients
    (call,) = scheduled
    assert call["kwargs"]["failures"] == 2


class Retried(Exception):
    """Raised instead of retrying the Celery task."""


@pytest.fixture
def retries(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Retries of the Celery task (not run), with their arguments."""
    calls: list[dict[str, Any]] = []

    def retry(**kwargs: Any) -> Retried:
        """Record the retry."""
        calls.append(kwargs)
        return Retried()

    monkeypatch.setattr(TRACK, "retry", retry)
    return calls


@pytest.mark.parametrize("retried, countdown", [(0, 3), (2, 12), (10**6, 600)], ids=str)
def test_database_error_retried(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    retries: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    retried: int,
    countdown: int,
) -> None:
    """Polls are retried if MongoDB is unavailable, with backoff.

    Instead of failing, which would end the tracking of the task.
    """

    def unavailable(**kwargs: Any) -> bool:
        """Fail like an unavailable MongoDB."""
        raise ServerSelectionTimeoutError("unavailable")

    monkeypatch.setattr(track_task_progress, "_claim", unavailable)
    monkeypatch.setattr(TRACK.request, "retries", retried, raising=False)
    with pytest.raises(Retried):
        run()
    (call,) = retries
    assert call["countdown"] == countdown
    assert isinstance(call["exc"], ServerSelectionTimeoutError)
    assert not scheduled


def test_infrastructure_error_not_failed_poll(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    retries: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Errors of MongoDB while polling don't count as failed polls.

    The poll is retried instead.
    """

    def unavailable(self: FakeClient, task_id: str, **kwargs: Any) -> tes.Task:
        """Fail like an unavailable MongoDB."""
        raise ServerSelectionTimeoutError("unavailable")

    monkeypatch.setattr(client_class, "get_task", unavailable)
    with pytest.raises(Retried):
        run()
    assert len(retries) == 1
    assert not scheduled


def test_retry_not_published_requeued(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Polls go back to the broker if their retry can't be published.

    Celery would reject them without requeuing them, which ends the chain.
    """

    def unavailable(**kwargs: Any) -> bool:
        """Fail like an unavailable MongoDB."""
        raise ServerSelectionTimeoutError("unavailable")

    def retry(**kwargs: Any) -> None:
        """Fail to publish the retry, as Celery does."""
        raise Reject(OperationalError("unavailable"), requeue=False)

    monkeypatch.setattr(track_task_progress, "_claim", unavailable)
    monkeypatch.setattr(TRACK, "retry", retry)
    with pytest.raises(Reject) as info:
        run()
    reason, requeue = info.value.args
    assert requeue
    assert isinstance(reason, OperationalError)


def test_broker_error_requeued(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    retries: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Polls go back to the broker if the next poll can't be scheduled.

    As a retry couldn't be published either; the poll then claims the
    tracking again, as it still holds it.
    """
    client_class.states = ["RUNNING"]

    def unavailable(**kwargs: Any) -> None:
        """Fail like an unavailable broker."""
        raise OperationalError("unavailable")

    monkeypatch.setattr(TRACK, "apply_async", unavailable)
    with pytest.raises(Reject) as info:
        run()
    reason, requeue = info.value.args
    assert requeue
    assert isinstance(reason, OperationalError)
    assert not retries
    assert current_poll(tasks) is None


def test_states_tracked(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    stored_states: list[str],
) -> None:
    """Changes of the state are stored until the task is finished.

    Each run of the Celery task polls the backend once, and schedules the
    next poll after the configured interval, instead of blocking a worker
    process for the runtime of the task.
    """
    client_class.states = [
        "QUEUED",
        "QUEUED",
        "RUNNING",
        "RUNNING",
        "EXECUTOR_ERROR",
    ]
    assert track(scheduled) == [3, 3, 3, 3]
    # the task was stored as queued
    assert stored_states == ["RUNNING", "EXECUTOR_ERROR"]
    assert len(client_class.requested) == 5
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "EXECUTOR_ERROR"


def test_preempted_final(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    stored_states: list[str],
) -> None:
    """Tracking ends once the backend reports `PREEMPTED` (TES 1.1).

    The final logs are stored; a state reported after `PREEMPTED` would be
    tracked only if the tracker kept polling.
    """
    client_class.states = ["RUNNING", "RUNNING", "PREEMPTED", "COMPLETE"]
    # the view `FULL` agrees (cf. `test_final_states_disagree`)
    client_class.full_state = "PREEMPTED"
    track(scheduled)
    assert stored_states == ["RUNNING", "PREEMPTED"]
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "PREEMPTED"
    assert document["task"]["logs"][0]["outputs"] == [
        {"url": "s3://bucket/out", "path": "/out", "size_bytes": "10"}
    ]


def test_canceling_tracked(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    stored_states: list[str],
) -> None:
    """Tasks in `CANCELING` (TES 1.1) are tracked until they are `CANCELED`."""
    client_class.states = [
        "RUNNING",
        "RUNNING",
        "CANCELING",
        None,
        "CANCELING",
        "CANCELED",
    ]
    track(scheduled)
    assert stored_states == ["RUNNING", "CANCELING", "CANCELED"]
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "CANCELED"


@pytest.mark.parametrize("stored_state", ["CANCELING", "CANCELED"])
@pytest.mark.parametrize("final", ["CANCELED", "COMPLETE"])
def test_cancelation_kept(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    stored_states: list[str],
    polling: Polling,
    final: str,
    stored_state: str,
) -> None:
    """A stored cancelation is kept until the backend has finished the task.

    Backends cancel tasks asynchronously, and may report them as running (or
    be unreachable) for a while; the final state is stored, also if the task
    completed anyway.
    """
    polling.attempts = 1
    tasks.update_one({}, {"$set": {"task.state": stored_state}})
    client_class.states = ["RUNNING", None, "CANCELING", final]
    track(scheduled)
    assert stored_states == ([] if final == stored_state else [final])
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == final


@pytest.mark.parametrize(
    ("state", "status", "expected", "polls_go_on"),
    [
        ("CANCELING", 404, "CANCELED", False),
        ("CANCELING", 410, "CANCELED", False),
        # may still run
        ("CANCELING", 503, "CANCELING", True),
        ("RUNNING", 404, "RUNNING", True),
    ],
)
def test_canceling_backend_gone(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    status: int,
    expected: str,
    polls_go_on: bool,
) -> None:
    """Tasks being canceled are `CANCELED` once their backend deleted them."""

    def get_task(self: FakeClient, task_id: str, **kwargs: Any) -> tes.Task:
        """Answer with an error."""
        response = requests.Response()
        response.status_code = status
        raise requests.HTTPError(str(status), response=response)

    monkeypatch.setattr(client_class, "get_task", get_task)
    tasks.update_one({}, {"$set": {"task.state": state}})
    run()
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == expected
    assert bool(scheduled) is polls_go_on


def test_max_cancel_time_default() -> None:
    """Tracking of tasks being canceled ends after an hour by default."""
    assert Polling().max_cancel_time == 3600


@pytest.mark.parametrize(
    ("seconds", "valid"), [(0, False), (31536000, True), (31536001, False)]
)
def test_max_cancel_time_limits(seconds: int, valid: bool) -> None:
    """The limit is positive, and at most a year."""
    if valid:
        assert Polling(max_cancel_time=seconds).max_cancel_time == seconds
    else:
        with pytest.raises(ValidationError):
            Polling(max_cancel_time=seconds)


def cancel_expired(tasks: Collection[dict[str, Any]], polling: Polling) -> None:
    """Store the task as canceled longer than `max_cancel_time` ago."""
    canceled_at = time.time() - polling.max_cancel_time - 1
    tasks.update_one(
        {},
        {"$set": {"task.state": "CANCELING", "tracking.canceled_at": canceled_at}},
    )


@pytest.mark.parametrize("state", ["RUNNING", None])
def test_cancel_time_exceeded(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    polling: Polling,
    caplog: pytest.LogCaptureFixture,
    state: str | None,
) -> None:
    """Tasks still being canceled after `max_cancel_time` fail, untracked.

    Whether the backend reports them as unfinished or doesn't answer.
    """
    client_class.states = [state]
    cancel_expired(tasks, polling)
    before = time.time()
    run()
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "SYSTEM_ERROR"
    assert document["tracking"]["finished_at"] >= before
    assert not scheduled
    assert "not canceled within 3600 seconds" in caplog.text


def test_cancel_time_exceeded_redelivered(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    polling: Polling,
) -> None:
    """A poll delivered again after the tracking ended doesn't resume it."""
    client_class.states = ["RUNNING"]
    cancel_expired(tasks, polling)
    run(poll="p1")
    run(poll="p1")
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "SYSTEM_ERROR"
    assert not scheduled


@pytest.mark.parametrize("state", ["RUNNING", None])
def test_cancel_time_not_exceeded(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    polling: Polling,
    state: str | None,
) -> None:
    """Tasks being canceled are tracked until `max_cancel_time` has passed."""
    client_class.states = [state]
    canceled_at = time.time() - polling.max_cancel_time + 60
    tasks.update_one(
        {},
        {"$set": {"task.state": "CANCELING", "tracking.canceled_at": canceled_at}},
    )
    run()
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "CANCELING"
    assert len(scheduled) == 1


@pytest.mark.parametrize("state", ["RUNNING", None])
def test_cancel_time_exceeded_concurrently(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    polling: Polling,
    monkeypatch: pytest.MonkeyPatch,
    state: str | None,
) -> None:
    """A delivery of the poll that runs meanwhile doesn't resume the tracking.

    E.g., a delivery of the same poll that ends the tracking while this one
    waits for the backend: neither its state nor a failure is stored over
    `SYSTEM_ERROR`, and the task is not resumed.
    """
    polling.attempts = 1
    get_task = client_class.get_task

    def ended_meanwhile(self: FakeClient, task_id: str, **kwargs: Any) -> tes.Task:
        """End the tracking, as another delivery would, then answer."""
        tasks.update_one({}, {"$set": {"tracking.claim": "other"}})
        track_task_progress._cancel_timed_out(
            collection=tasks, worker_id=ARGS["worker_id"], claim="other"
        )
        return get_task(self, task_id, **kwargs)

    monkeypatch.setattr(client_class, "get_task", ended_meanwhile)
    client_class.states = [state]
    cancel_expired(tasks, polling)
    run(poll="p1")
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "SYSTEM_ERROR"
    tasks.update_one({}, {"$set": {"tracking.polled_at": 0.0}})
    scheduled.clear()
    assert track_task_progress.task__resume_tracking.run() == 0


def test_cancel_time_backend_gone_wins(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    polling: Polling,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A backend that no longer has the task makes it `CANCELED`, also late."""

    def get_task(self: FakeClient, task_id: str, **kwargs: Any) -> tes.Task:
        """Answer that the task is gone."""
        response = requests.Response()
        response.status_code = 404
        raise requests.HTTPError("404", response=response)

    monkeypatch.setattr(client_class, "get_task", get_task)
    cancel_expired(tasks, polling)
    run()
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "CANCELED"
    assert not scheduled


def test_cancel_time_final_state_wins(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """A final state reported after `max_cancel_time` is stored as usual."""
    client_class.states = ["CANCELED"]
    tasks.update_one(
        {}, {"$set": {"task.state": "CANCELING", "tracking.canceled_at": 0.0}}
    )
    run()
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "CANCELED"


def test_cancel_time_of_other_states(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """Only tasks being canceled are failed after `max_cancel_time`."""
    client_class.states = [None]
    tasks.update_one(
        {}, {"$set": {"task.state": "RUNNING", "tracking.canceled_at": 0.0}}
    )
    run()
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "RUNNING"
    assert len(scheduled) == 1


def test_cancel_time_set_for_earlier_versions(
    tasks: Collection[dict[str, Any]], scheduled: list[dict[str, Any]]
) -> None:
    """Tasks canceled by earlier versions count from when tracking resumes."""
    insert_task(tasks, "legacy", state="CANCELING")
    insert_task(tasks, "current", state="CANCELING", tracking={"canceled_at": 1.0})
    before = time.time()
    track_task_progress.task__resume_tracking.run()
    legacy = tasks.find_one({"worker_id": "legacy"})
    current = tasks.find_one({"worker_id": "current"})
    assert legacy is not None and current is not None
    assert legacy["tracking"]["canceled_at"] >= before
    assert current["tracking"]["canceled_at"] == 1.0


@pytest.mark.parametrize("state", ["RUNNING", "CANCELING"])
def test_ended_tracking_stays_failed(
    tasks: Collection[dict[str, Any]], scheduled: list[dict[str, Any]], state: str
) -> None:
    """Unfinished tasks whose tracking ended are set to `SYSTEM_ERROR` again.

    E.g., if a worker of an earlier version stored a state over the end
    during a rolling upgrade, and the task was canceled again then; their
    tracking isn't resumed.
    """
    endpoint = {"host": ARGS["remote_host"], "base_path": "", "task_id": "remote-1"}
    tasks.update_one(
        {},
        {
            "$set": {
                "task.state": state,
                "tes_endpoint": endpoint,
                "tracking": {"poll": track_task_progress.TRACKING_ENDED},
            }
        },
    )
    before = time.time()
    assert track_task_progress.task__resume_tracking.run() == 0
    assert not scheduled
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "SYSTEM_ERROR"
    assert document["tracking"]["finished_at"] >= before


def test_max_gone_time_default() -> None:
    """Tasks that their backend no longer has end after an hour by default."""
    assert Polling().max_gone_time == 3600


@pytest.mark.parametrize(
    ("seconds", "valid"), [(0, False), (31536000, True), (31536001, False)]
)
def test_max_gone_time_limits(seconds: int, valid: bool) -> None:
    """The limit is positive, and at most a year."""
    if valid:
        assert Polling(max_gone_time=seconds).max_gone_time == seconds
    else:
        with pytest.raises(ValidationError):
            Polling(max_gone_time=seconds)


@pytest.fixture
def answers(
    client_class: type[FakeClient], monkeypatch: pytest.MonkeyPatch
) -> list[int | str]:
    """Answers of the backend to polls, in turn, the last one repeatedly.

    Status codes of errors, or states of the task; `404` by default.
    """
    sequence: list[int | str] = [404]
    get_task = client_class.get_task

    def answer(self: FakeClient, task_id: str, **kwargs: Any) -> tes.Task:
        """Answer with the next state, or the next error."""
        value = sequence[0]
        if len(sequence) > 1:
            sequence.pop(0)
        if isinstance(value, str):
            client_class.states = [value]
            return get_task(self, task_id, **kwargs)
        response = requests.Response()
        response.status_code = value
        raise requests.HTTPError(str(value), response=response)

    monkeypatch.setattr(client_class, "get_task", answer)
    return sequence


def gone_since(collection: Collection[dict[str, Any]]) -> float | None:
    """Get the time since which the backend no longer has the task of `ARGS`.

    Args:
        collection: Database collection of the tasks.

    Returns:
        Seconds since the epoch, or `None` if none is stored.
    """
    document = collection.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    return (document.get("tracking") or {}).get("gone_since")


def gone_expired(tasks: Collection[dict[str, Any]], polling: Polling) -> None:
    """Store the task as gone at its backend for longer than `max_gone_time`.

    Args:
        tasks: Database collection of the tasks.
        polling: Polling configuration of the app.
    """
    since = time.time() - polling.max_gone_time - 1
    tasks.update_one(
        {}, {"$set": {"tracking.gone_since": since, "tracking.claim": CLAIM}}
    )


@pytest.mark.parametrize("status", [404, 410])
@pytest.mark.parametrize("state", ["QUEUED", "RUNNING", "UNKNOWN"])
def test_backend_gone_ends_tracking(
    tasks: Collection[dict[str, Any]],
    answers: list[int | str],
    scheduled: list[dict[str, Any]],
    polling: Polling,
    caplog: pytest.LogCaptureFixture,
    status: int,
    state: str,
) -> None:
    """Tasks gone at their backend for `max_gone_time` fail, untracked.

    With a system log saying why, and no further polls (e.g., of tasks that
    their backend lost, or deleted after a retention time).
    """
    answers[:] = [status]
    tasks.update_one({}, {"$set": {"task.state": state}})
    gone_expired(tasks, polling)
    before = time.time()
    run(poll="p1")
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "SYSTEM_ERROR"
    assert document["tracking"]["poll"] == track_task_progress.TRACKING_ENDED
    assert document["tracking"]["finished_at"] >= before
    (system_log,) = document["task"]["logs"][-1]["system_logs"]
    assert "no longer has the task" in system_log
    assert not scheduled
    assert "no longer has the task" in caplog.text
    # neither another delivery of the poll nor a resume tracks it again
    run(poll="p1")
    tasks.update_one({}, {"$set": {"tracking.polled_at": 0.0}})
    assert track_task_progress.task__resume_tracking.run() == 0
    assert not scheduled


@pytest.mark.parametrize(
    ("logs", "expected"),
    [
        ([], [["GONE"]]),
        (None, [["GONE"]]),
        ([{"system_logs": None}], [["GONE"]]),
        ([{"system_logs": ["first"]}], [["first", "GONE"]]),
        ([{"system_logs": ["a"]}, {"logs": []}], [["a"], ["GONE"]]),
    ],
)
def test_backend_gone_system_log(
    tasks: Collection[dict[str, Any]],
    answers: list[int | str],
    scheduled: list[dict[str, Any]],
    polling: Polling,
    logs: list[dict[str, Any]] | None,
    expected: list[list[str]],
) -> None:
    """The system log is added to the last task log, also if it has none."""
    tasks.update_one({}, {"$set": {"task.logs": logs}})
    gone_expired(tasks, polling)
    run()
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "SYSTEM_ERROR"
    stored = [
        [
            "GONE" if "no longer has the task" in text else text
            for text in log.get("system_logs") or []
        ]
        for log in document["task"]["logs"]
    ]
    assert stored == expected


class AddsLog:
    """Collection to which a task log is added after each read of a task.

    Attributes:
        collection: Database collection of the tasks.
    """

    def __init__(self, collection: Collection[dict[str, Any]]) -> None:
        """Wrap the collection."""
        self.collection = collection

    def find_one(self, *args: Any, **kwargs: Any) -> Any:
        """Read a task, then add a task log to it, as a backend's view would."""
        document = self.collection.find_one(*args, **kwargs)
        self.collection.update_one({}, {"$push": {"task.logs": {"logs": []}}})
        return document

    def update_one(self, *args: Any, **kwargs: Any) -> Any:
        """Update a task."""
        return self.collection.update_one(*args, **kwargs)


def test_backend_gone_log_added_meanwhile(
    tasks: Collection[dict[str, Any]], polling: Polling
) -> None:
    """A task log added meanwhile is neither overwritten nor written to.

    The tracking goes on then, and the next poll ends it.
    """
    gone_expired(tasks, polling)
    collection: Any = AddsLog(tasks)
    assert not track_task_progress._gone_timed_out(
        collection=collection, worker_id=ARGS["worker_id"], poll=None, claim=CLAIM
    )
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "QUEUED"
    assert all(not log.get("system_logs") for log in document["task"]["logs"])
    assert track_task_progress._gone_timed_out(
        collection=tasks, worker_id=ARGS["worker_id"], poll=None, claim=CLAIM
    )


def test_backend_gone_last_log_not_document(
    tasks: Collection[dict[str, Any]], polling: Polling
) -> None:
    """A last task log that isn't a document gets no system log.

    E.g., of a document edited by hand: the tracking ends all the same, and
    no other task log is written to.
    """
    tasks.update_one({}, {"$set": {"task.logs": [{"system_logs": ["a"]}, None]}})
    gone_expired(tasks, polling)
    assert track_task_progress._gone_timed_out(
        collection=tasks, worker_id=ARGS["worker_id"], poll=None, claim=CLAIM
    )
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "SYSTEM_ERROR"
    assert document["task"]["logs"] == [{"system_logs": ["a"]}, None]


def test_backend_gone_canceled_meanwhile(
    tasks: Collection[dict[str, Any]], polling: Polling
) -> None:
    """A task canceled meanwhile is left to the cancel's rules.

    I.e., `CANCELED` with the next poll answered `404`, not `SYSTEM_ERROR`.
    """
    tasks.update_one({}, {"$set": {"task.state": "CANCELING"}})
    gone_expired(tasks, polling)
    assert not track_task_progress._gone_timed_out(
        collection=tasks, worker_id=ARGS["worker_id"], poll=None, claim=CLAIM
    )
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "CANCELING"


def test_backend_gone_other_chain(
    tasks: Collection[dict[str, Any]], polling: Polling
) -> None:
    """A poll whose chain no longer tracks the task doesn't end it.

    E.g., if a newer poll has got another answer meanwhile.
    """
    tasks.update_one({}, {"$set": {"tracking.poll": "newer"}})
    gone_expired(tasks, polling)
    assert not track_task_progress._gone_timed_out(
        collection=tasks, worker_id=ARGS["worker_id"], poll="older", claim=CLAIM
    )
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "QUEUED"


def test_backend_gone_counts_from_first_answer(
    tasks: Collection[dict[str, Any]],
    answers: list[int | str],
    scheduled: list[dict[str, Any]],
    stored_states: list[str],
) -> None:
    """The time counts from the first poll that the backend answers `404`.

    The task stays as it is meanwhile, and is polled on, as a backend may
    answer `404` briefly.
    """
    before = time.time()
    run()
    first = gone_since(tasks)
    assert first is not None and first >= before
    (call,) = scheduled
    scheduled.clear()
    TRACK.run(**call["kwargs"])
    assert gone_since(tasks) == first
    assert len(scheduled) == 1
    assert stored_states == []


def test_backend_gone_not_long_enough(
    tasks: Collection[dict[str, Any]],
    answers: list[int | str],
    scheduled: list[dict[str, Any]],
    polling: Polling,
) -> None:
    """Tasks gone at their backend are tracked until `max_gone_time` passed."""
    since = time.time() - polling.max_gone_time + 60
    tasks.update_one({}, {"$set": {"tracking.gone_since": since}})
    run()
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "QUEUED"
    assert len(scheduled) == 1


@pytest.mark.parametrize("answer", ["RUNNING", 503])
def test_backend_gone_reset(
    tasks: Collection[dict[str, Any]],
    answers: list[int | str],
    scheduled: list[dict[str, Any]],
    polling: Polling,
    answer: int | str,
) -> None:
    """Only consecutive `404` answers count: any other answer resets them."""
    answers[:] = [answer]
    gone_expired(tasks, polling)
    run()
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] != "SYSTEM_ERROR"
    assert gone_since(tasks) is None
    assert len(scheduled) == 1


def test_backend_gone_tracked_elsewhere(
    tasks: Collection[dict[str, Any]],
    answers: list[int | str],
    scheduled: list[dict[str, Any]],
) -> None:
    """A poll that no longer tracks the task stores no time of a `404`.

    I.e., the time is stored together with passing the tracking on.
    """
    run(poll="p1")
    assert gone_since(tasks) is not None
    tasks.update_one(
        {}, {"$set": {"tracking.poll": "other"}, "$unset": {"tracking.gone_since": ""}}
    )
    run(poll="p1", previous="p0")
    assert gone_since(tasks) is None


STUCK_LIMITS = [
    ("QUEUED", "max_queued_time"),
    ("INITIALIZING", "max_initializing_time"),
]


@pytest.mark.parametrize("setting", ["max_queued_time", "max_initializing_time"])
def test_max_stuck_time_default(setting: str) -> None:
    """Tasks stuck in a state at their backend fail after an hour by default."""
    assert getattr(Polling(), setting) == 3600


@pytest.mark.parametrize("setting", ["max_queued_time", "max_initializing_time"])
@pytest.mark.parametrize(
    ("seconds", "valid"),
    [(-1, False), (0, True), (31536000, True), (31536001, False)],
)
def test_max_stuck_time_limits(setting: str, seconds: int, valid: bool) -> None:
    """The limit is at most a year; `0` turns it off."""
    if valid:
        assert getattr(Polling(**{setting: seconds}), setting) == seconds
    else:
        with pytest.raises(ValidationError):
            Polling(**{setting: seconds})


def tracked_state(collection: Collection[dict[str, Any]]) -> tuple[Any, Any]:
    """Get the state last reported for the task of `ARGS`, and since when.

    Args:
        collection: Database collection of the tasks.

    Returns:
        The state and the time (seconds since the epoch); `None` for each
        that is not stored.
    """
    document = collection.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    tracking = document.get("tracking") or {}
    return tracking.get("state"), tracking.get("state_since")


def stuck_since(collection: Collection[dict[str, Any]], seconds: float) -> None:
    """Store that the backend has reported the stored state for some time.

    Args:
        collection: Database collection of the tasks.
        seconds: Seconds since which the state is reported.
    """
    since = time.time() - seconds
    collection.update_one({}, {"$set": {"tracking.state_since": since}})


@pytest.mark.parametrize(("state", "setting"), STUCK_LIMITS)
def test_stuck_task_ends_tracking(
    tasks: Collection[dict[str, Any]],
    answers: list[int | str],
    scheduled: list[dict[str, Any]],
    polling: Polling,
    caplog: pytest.LogCaptureFixture,
    state: str,
    setting: str,
) -> None:
    """Tasks held in a state by their backend for too long fail, untracked.

    They are canceled at the backend, get a system log naming the limit and
    the backend, and are polled no more (e.g., a backend that accepted the
    task but stalled).
    """
    answers[:] = [state]
    run(poll="p1")
    (call,) = scheduled
    scheduled.clear()
    assert tracked_state(tasks)[0] == state
    stuck_since(tasks, getattr(polling, setting) + 1)
    before = time.time()
    TRACK.run(**call["kwargs"])
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "SYSTEM_ERROR"
    assert document["tracking"]["poll"] == track_task_progress.TRACKING_ENDED
    assert document["tracking"]["finished_at"] >= before
    (system_log,) = document["task"]["logs"][-1]["system_logs"]
    assert state in system_log
    assert f"`{setting}`" in system_log
    assert ARGS["remote_host"] in system_log
    assert FakeClient.canceled == [ARGS["remote_task_id"]]
    assert not scheduled
    assert f"`{setting}`" in caplog.text
    # neither another delivery of the poll nor a resume tracks it again
    TRACK.run(**call["kwargs"])
    tasks.update_one({}, {"$set": {"tracking.polled_at": 0.0}})
    assert track_task_progress.task__resume_tracking.run() == 0
    assert not scheduled
    assert FakeClient.canceled == [ARGS["remote_task_id"]]


def test_stuck_task_backend_without_credentials(
    tasks: Collection[dict[str, Any]], polling: Polling
) -> None:
    """The system log names the backend without credentials in its URL."""
    tasks.update_one(
        {},
        {
            "$set": {
                "tracking.poll": "p1",
                "tracking.claim": CLAIM,
                "tracking.state": "INITIALIZING",
            }
        },
    )
    stuck_since(tasks, polling.max_initializing_time + 1)
    cli = Mock()
    assert track_task_progress._stuck_timed_out(
        collection=tasks,
        cli=cli,
        kwargs={
            **ARGS,
            "poll": "p1",
            "remote_host": "https://user:secret@tes.example.org/",
        },
        claim=CLAIM,
        state="INITIALIZING",
    )
    cli.cancel_task.assert_called_once_with(task_id=ARGS["remote_task_id"])
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "SYSTEM_ERROR"
    (system_log,) = document["task"]["logs"][-1]["system_logs"]
    assert system_log == (
        "proTES: the TES instance https://tes.example.org/ reported the task as"
        f" INITIALIZING for more than {polling.max_initializing_time} seconds"
        " (`max_initializing_time`); proTES canceled the task there, and no"
        " longer tracks it"
    )


@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectionError("down"),
        # e.g., a backend of TES 1.0 that has no running pods for the task yet
        requests.HTTPError("400"),
        requests.HTTPError("500"),
    ],
)
def test_stuck_task_cancel_fails(
    tasks: Collection[dict[str, Any]],
    answers: list[int | str],
    scheduled: list[dict[str, Any]],
    polling: Polling,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    """A stuck task whose cancel fails is `CANCELING`, and still tracked.

    As a task that its owner canceled: it may still run at its backend, so
    only a final state of its backend or `max_cancel_time` ends its tracking
    (and it counts against the limits of its owner meanwhile); it isn't
    canceled again.
    """
    answers[:] = ["INITIALIZING"]
    FakeClient.cancel_error = error
    tasks.update_one(
        {},
        {
            "$set": {
                "tracking.state": "INITIALIZING",
                "tracking.state_since": time.time() - polling.max_initializing_time - 1,
            }
        },
    )
    before = time.time()
    run()
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "CANCELING"
    assert document["tracking"]["canceled_at"] >= before
    assert document["tracking"]["poll"] != track_task_progress.TRACKING_ENDED
    assert "finished_at" not in document["tracking"]
    assert FakeClient.canceled == [ARGS["remote_task_id"]]
    assert "not canceled at its backend" in caplog.text
    assert "`max_cancel_time`" in caplog.text
    assert document["tracking"]["stuck"] == "max_initializing_time"
    # still reported as stuck: kept, not canceled again before `max_wait`
    (call,) = scheduled
    scheduled.clear()
    TRACK.run(**call["kwargs"])
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "CANCELING"
    assert FakeClient.canceled == [ARGS["remote_task_id"]]
    # ... then again, once per `max_wait` (best effort)
    tasks.update_one(
        {},
        {"$set": {"tracking.stuck_cancel_at": time.time() - polling.max_wait - 1}},
    )
    (call,) = scheduled
    scheduled.clear()
    before = time.time()
    TRACK.run(**call["kwargs"])
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "CANCELING"
    assert document["tracking"]["stuck_cancel_at"] >= before
    assert FakeClient.canceled == [ARGS["remote_task_id"]] * 2
    # ended once `max_cancel_time` has passed
    tasks.update_one(
        {},
        {"$set": {"tracking.canceled_at": time.time() - polling.max_cancel_time - 1}},
    )
    (call,) = scheduled
    scheduled.clear()
    TRACK.run(**call["kwargs"])
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "SYSTEM_ERROR"
    assert document["tracking"]["poll"] == track_task_progress.TRACKING_ENDED
    assert not scheduled
    system_log = document["task"]["logs"][-1]["system_logs"][-1]
    assert "`max_initializing_time`" in system_log
    assert "`max_cancel_time`" in system_log
    assert "may still run" in system_log


def test_stuck_cancel_timed_out_not_ended(
    tasks: Collection[dict[str, Any]],
    polling: Polling,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stuck task whose tracking can't be ended at `max_cancel_time` stays.

    E.g., as a task log was added meanwhile: the next poll tries again.
    """
    tasks.update_one(
        {},
        {
            "$set": {
                "task.state": "CANCELING",
                "tracking.claim": CLAIM,
                "tracking.canceled_at": time.time() - polling.max_cancel_time - 1,
                "tracking.stuck": "max_queued_time",
            }
        },
    )
    monkeypatch.setattr(track_task_progress, "_end_tracking", lambda **kwargs: False)
    assert not track_task_progress._cancel_timed_out(
        collection=tasks, worker_id=ARGS["worker_id"], claim=CLAIM
    )
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "CANCELING"


def test_stuck_cancel_not_retried_after_timeout(
    tasks: Collection[dict[str, Any]],
    answers: list[int | str],
    scheduled: list[dict[str, Any]],
    polling: Polling,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stuck task past `max_cancel_time` isn't canceled again.

    Also if its tracking can't be ended on that poll (e.g., as a task log was
    added meanwhile), so that it doesn't end `CANCELED` instead of with the
    system log.
    """
    answers[:] = ["RUNNING"]
    tasks.update_one(
        {},
        {
            "$set": {
                "task.state": "CANCELING",
                "tracking.canceled_at": time.time() - polling.max_cancel_time - 1,
                "tracking.stuck": "max_queued_time",
                "tracking.stuck_cancel_at": time.time() - polling.max_wait - 1,
            }
        },
    )
    monkeypatch.setattr(track_task_progress, "_end_tracking", lambda **kwargs: False)
    run()
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "CANCELING"
    assert FakeClient.canceled == []
    assert len(scheduled) == 1


def test_stuck_cancel_retry_succeeds(
    tasks: Collection[dict[str, Any]],
    answers: list[int | str],
    scheduled: list[dict[str, Any]],
    polling: Polling,
) -> None:
    """A retried cancel that succeeds ends as the backend then reports."""
    answers[:] = ["QUEUED", "QUEUED", "QUEUED", "CANCELED"]
    FakeClient.cancel_error = requests.ConnectionError("down")
    tasks.update_one(
        {},
        {
            "$set": {
                "tracking.state": "QUEUED",
                "tracking.state_since": time.time() - polling.max_queued_time - 1,
            }
        },
    )
    run()
    FakeClient.cancel_error = None
    tasks.update_one(
        {},
        {"$set": {"tracking.stuck_cancel_at": time.time() - polling.max_wait - 1}},
    )
    (call,) = scheduled
    scheduled.clear()
    TRACK.run(**call["kwargs"])
    assert FakeClient.canceled == [ARGS["remote_task_id"]] * 2
    (call,) = scheduled
    scheduled.clear()
    TRACK.run(**call["kwargs"])
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "CANCELED"
    assert not scheduled


def test_user_cancel_not_retried(
    tasks: Collection[dict[str, Any]],
    answers: list[int | str],
    scheduled: list[dict[str, Any]],
) -> None:
    """Tasks that their owners canceled are not canceled again by polls."""
    answers[:] = ["RUNNING"]
    tasks.update_one(
        {},
        {
            "$set": {
                "task.state": "CANCELING",
                "tracking.canceled_at": time.time(),
                "tracking.stuck_cancel_at": 0.0,
            }
        },
    )
    run()
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "CANCELING"
    assert FakeClient.canceled == []
    assert len(scheduled) == 1


def test_stuck_task_cancel_fails_then_finishes(
    tasks: Collection[dict[str, Any]],
    answers: list[int | str],
    scheduled: list[dict[str, Any]],
    polling: Polling,
) -> None:
    """A stuck task whose cancel failed gets the final state of its backend.

    E.g., if it ran after all.
    """
    answers[:] = ["QUEUED", "QUEUED", "COMPLETE"]
    FakeClient.cancel_error = requests.HTTPError("400")
    tasks.update_one(
        {},
        {
            "$set": {
                "tracking.state": "QUEUED",
                "tracking.state_since": time.time() - polling.max_queued_time - 1,
            }
        },
    )
    track(scheduled)
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"
    assert FakeClient.canceled == [ARGS["remote_task_id"]]


@pytest.mark.parametrize("cancel_fails", [False, True])
@pytest.mark.parametrize("after", ["RUNNING", "INITIALIZING", "PAUSED"])
def test_stuck_task_moved_on_during_cancel(
    tasks: Collection[dict[str, Any]],
    polling: Polling,
    cancel_fails: bool,
    after: str,
) -> None:
    """A task that its backend reports in another state after the cancel.

    It is tracked on (e.g., it got unstuck as proTES canceled it): in its
    state if the cancel failed, `CANCELING` if the backend accepted it, so
    that `max_cancel_time` applies, and the next poll stores what the
    backend reports then (e.g., that it canceled the task).
    """
    tasks.update_one(
        {},
        {
            "$set": {
                "task.state": "QUEUED",
                "tracking.poll": "p1",
                "tracking.claim": CLAIM,
                "tracking.state": "QUEUED",
            }
        },
    )
    stuck_since(tasks, polling.max_queued_time + 1)
    cli = Mock()
    if cancel_fails:
        cli.cancel_task.side_effect = requests.HTTPError("400")
    cli.get_task.return_value = tes.Task(id="remote-1", state=after)
    before = time.time()
    assert not track_task_progress._stuck_timed_out(
        collection=tasks,
        cli=cli,
        kwargs={**ARGS, "poll": "p1"},
        claim=CLAIM,
        state="QUEUED",
    )
    cli.cancel_task.assert_called_once_with(task_id=ARGS["remote_task_id"])
    document = tasks.find_one({})
    assert document is not None
    assert document["tracking"]["poll"] == "p1"
    # the time in a state starts again (e.g., if the backend reports the
    # task as `QUEUED` again later)
    assert tracked_state(tasks)[0] == after
    assert tracked_state(tasks)[1] >= before
    if cancel_fails:
        assert document["task"]["state"] == "QUEUED"
        assert "canceled_at" not in document["tracking"]
    else:
        assert document["task"]["state"] == "CANCELING"
        assert "canceled_at" in document["tracking"]
        assert document["tracking"]["stuck"] == "max_queued_time"


@pytest.mark.parametrize("cancel_fails", [False, True])
@pytest.mark.parametrize("after", ["QUEUED", "UNKNOWN", None])
def test_stuck_task_after_cancel(
    tasks: Collection[dict[str, Any]],
    polling: Polling,
    cancel_fails: bool,
    after: str | None,
) -> None:
    """A task still stuck (or of unknown state) after the cancel.

    Fails, untracked, if the backend accepted the cancel; is `CANCELING`, and
    tracked on, if not (`None`: the state isn't available).
    """
    tasks.update_one(
        {},
        {
            "$set": {
                "task.state": "QUEUED",
                "tracking.poll": "p1",
                "tracking.claim": CLAIM,
                "tracking.state": "QUEUED",
            }
        },
    )
    stuck_since(tasks, polling.max_queued_time + 1)
    cli = Mock()
    if cancel_fails:
        cli.cancel_task.side_effect = requests.ConnectionError("down")
    if after is None:
        cli.get_task.side_effect = requests.ConnectionError("down")
    else:
        cli.get_task.return_value = tes.Task(id="remote-1", state=after)
    assert (
        track_task_progress._stuck_timed_out(
            collection=tasks,
            cli=cli,
            kwargs={**ARGS, "poll": "p1"},
            claim=CLAIM,
            state="QUEUED",
        )
        is not cancel_fails
    )
    document = tasks.find_one({})
    assert document is not None
    if cancel_fails:
        assert document["task"]["state"] == "CANCELING"
        assert "canceled_at" in document["tracking"]
        assert document["tracking"]["poll"] == "p1"
    else:
        assert document["task"]["state"] == "SYSTEM_ERROR"
        assert document["tracking"]["poll"] == track_task_progress.TRACKING_ENDED


@pytest.mark.parametrize("after", ["CANCELING", "CANCELED"])
def test_stuck_task_canceled_although_cancel_failed(
    tasks: Collection[dict[str, Any]], polling: Polling, after: str
) -> None:
    """A task that its backend cancels although the cancel failed fails, untracked.

    E.g., the cancel timed out, but the backend canceled the task.
    """
    tasks.update_one(
        {},
        {
            "$set": {
                "task.state": "QUEUED",
                "tracking.poll": "p1",
                "tracking.claim": CLAIM,
                "tracking.state": "QUEUED",
            }
        },
    )
    stuck_since(tasks, polling.max_queued_time + 1)
    cli = Mock()
    cli.cancel_task.side_effect = requests.Timeout("slow")
    cli.get_task.return_value = tes.Task(id="remote-1", state=after)
    assert track_task_progress._stuck_timed_out(
        collection=tasks,
        cli=cli,
        kwargs={**ARGS, "poll": "p1"},
        claim=CLAIM,
        state="QUEUED",
    )
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "SYSTEM_ERROR"
    (system_log,) = document["task"]["logs"][-1]["system_logs"]
    # not attributed to proTES' cancel, which failed
    assert "proTES canceled the task there" not in system_log
    assert f"reported it as {after}" in system_log


def test_stuck_task_claimed_during_failed_cancel(
    tasks: Collection[dict[str, Any]], polling: Polling
) -> None:
    """A run whose claim is taken during a failed cancel stores no `CANCELING`.

    The run that claimed it goes on tracking the task.
    """
    tasks.update_one(
        {},
        {
            "$set": {
                "task.state": "QUEUED",
                "tracking.poll": "p1",
                "tracking.claim": CLAIM,
                "tracking.state": "QUEUED",
            }
        },
    )
    stuck_since(tasks, polling.max_queued_time + 1)
    cli = Mock()

    def fail(**kwargs: Any) -> None:
        tasks.update_one({}, {"$set": {"tracking.claim": "other"}})
        raise requests.ConnectionError("down")

    cli.cancel_task.side_effect = fail
    cli.get_task.return_value = tes.Task(id="remote-1", state="QUEUED")
    assert not track_task_progress._stuck_timed_out(
        collection=tasks,
        cli=cli,
        kwargs={**ARGS, "poll": "p1"},
        claim=CLAIM,
        state="QUEUED",
    )
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "QUEUED"
    assert "canceled_at" not in document["tracking"]


def test_stuck_time_restarts_after_outage(
    tasks: Collection[dict[str, Any]],
    answers: list[int | str],
    scheduled: list[dict[str, Any]],
    polling: Polling,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once polls have failed `attempts` times in a row, the time starts again.

    So that the tasks waiting at a backend that was unavailable for longer
    than the limit don't all fail when it answers again.
    """
    monkeypatch.setattr(polling, "attempts", 2)
    answers[:] = ["QUEUED", 503, 503, "QUEUED"]
    run(poll="p1")
    stuck_since(tasks, polling.max_queued_time + 1)
    for _ in range(2):
        (call,) = scheduled
        scheduled.clear()
        TRACK.run(**call["kwargs"])
    assert tracked_state(tasks) == (None, None)
    (call,) = scheduled
    scheduled.clear()
    before = time.time()
    TRACK.run(**call["kwargs"])
    state, since = tracked_state(tasks)
    assert state == "QUEUED"
    assert since >= before
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "QUEUED"
    assert len(scheduled) == 1
    assert FakeClient.canceled == []


def test_progressing_task_unaffected(
    tasks: Collection[dict[str, Any]],
    answers: list[int | str],
    scheduled: list[dict[str, Any]],
    polling: Polling,
) -> None:
    """A task that moves on to another state starts the time again.

    Also from `QUEUED` to `INITIALIZING`; states without a limit (e.g.,
    `RUNNING`) never end the tracking.
    """
    answers[:] = ["QUEUED", "INITIALIZING", "RUNNING", "COMPLETE"]
    run(poll="p1")
    for expected in ("INITIALIZING", "RUNNING"):
        (call,) = scheduled
        scheduled.clear()
        stuck_since(tasks, polling.max_queued_time + polling.max_initializing_time)
        before = time.time()
        TRACK.run(**call["kwargs"])
        state, since = tracked_state(tasks)
        assert state == expected
        assert since >= before
    (call,) = scheduled
    scheduled.clear()
    TRACK.run(**call["kwargs"])
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"
    assert FakeClient.canceled == []


def test_stuck_time_counts_from_first_report(
    tasks: Collection[dict[str, Any]],
    answers: list[int | str],
    scheduled: list[dict[str, Any]],
) -> None:
    """The time counts from the first poll reporting the state.

    Failed polls in between don't start it again.
    """
    answers[:] = ["INITIALIZING", 503, "INITIALIZING"]
    before = time.time()
    run(poll="p1")
    state, first = tracked_state(tasks)
    assert state == "INITIALIZING"
    assert first >= before
    for _ in range(2):
        (call,) = scheduled
        scheduled.clear()
        TRACK.run(**call["kwargs"])
        assert tracked_state(tasks) == ("INITIALIZING", first)
    assert len(scheduled) == 1


@pytest.mark.parametrize(("state", "setting"), STUCK_LIMITS)
def test_stuck_task_not_long_enough(
    tasks: Collection[dict[str, Any]],
    answers: list[int | str],
    scheduled: list[dict[str, Any]],
    polling: Polling,
    state: str,
    setting: str,
) -> None:
    """Tasks are tracked on until the limit of their state has passed."""
    answers[:] = [state]
    tasks.update_one({}, {"$set": {"task.state": state, "tracking.state": state}})
    stuck_since(tasks, getattr(polling, setting) - 60)
    run()
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == state
    assert len(scheduled) == 1
    assert FakeClient.canceled == []


@pytest.mark.parametrize(("state", "setting"), STUCK_LIMITS)
def test_stuck_limit_off(
    tasks: Collection[dict[str, Any]],
    answers: list[int | str],
    scheduled: list[dict[str, Any]],
    polling: Polling,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    setting: str,
) -> None:
    """With a limit of `0`, tasks stay in its state as long as their backend says."""
    monkeypatch.setattr(polling, setting, 0)
    answers[:] = [state]
    tasks.update_one({}, {"$set": {"task.state": state, "tracking.state": state}})
    stuck_since(tasks, 10 * 31536000)
    run()
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == state
    assert len(scheduled) == 1
    assert FakeClient.canceled == []


def test_stuck_task_being_canceled(
    tasks: Collection[dict[str, Any]],
    answers: list[int | str],
    scheduled: list[dict[str, Any]],
    polling: Polling,
) -> None:
    """A task being canceled is left to `max_cancel_time`."""
    answers[:] = ["INITIALIZING"]
    tasks.update_one(
        {},
        {
            "$set": {
                "task.state": "CANCELING",
                "tracking.canceled_at": time.time(),
                "tracking.state": "INITIALIZING",
            }
        },
    )
    stuck_since(tasks, polling.max_initializing_time + 1)
    run()
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "CANCELING"
    assert len(scheduled) == 1
    assert FakeClient.canceled == []


def test_stuck_task_tracked_elsewhere(
    tasks: Collection[dict[str, Any]], polling: Polling
) -> None:
    """A run that no longer holds the tracking doesn't end it or cancel the task.

    E.g., a stale run of a poll, or a poll of a chain that no longer tracks
    the task.
    """
    tasks.update_one(
        {},
        {
            "$set": {
                "tracking.poll": "newer",
                "tracking.claim": "other",
                "tracking.state": "QUEUED",
            }
        },
    )
    stuck_since(tasks, polling.max_queued_time + 1)
    cli = Mock()
    for claim, poll in ((CLAIM, "newer"), ("other", "older")):
        assert not track_task_progress._stuck_timed_out(
            collection=tasks,
            cli=cli,
            kwargs={**ARGS, "poll": poll},
            claim=claim,
            state="QUEUED",
        )
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "QUEUED"
    cli.cancel_task.assert_not_called()


@pytest.mark.parametrize("cancel_fails", [False, True])
@pytest.mark.parametrize(
    ("final", "ends"),
    [("COMPLETE", False), ("EXECUTOR_ERROR", False), ("CANCELED", True)],
)
def test_stuck_task_finished_meanwhile(
    tasks: Collection[dict[str, Any]],
    polling: Polling,
    cancel_fails: bool,
    final: str,
    ends: bool,
) -> None:
    """A task that its backend finished before the cancel keeps tracking.

    So that the next poll stores its final state (e.g., the backend refused
    the cancel as the task had finished); not if the backend reports it as
    canceled, by the cancel of proTES.
    """
    tasks.update_one(
        {},
        {
            "$set": {
                "tracking.poll": "p1",
                "tracking.claim": CLAIM,
                "tracking.state": "QUEUED",
            }
        },
    )
    stuck_since(tasks, polling.max_queued_time + 1)
    cli = Mock()
    if cancel_fails:
        cli.cancel_task.side_effect = requests.HTTPError("400")
    cli.get_task.return_value = tes.Task(id="remote-1", state=final)
    assert (
        track_task_progress._stuck_timed_out(
            collection=tasks,
            cli=cli,
            kwargs={**ARGS, "poll": "p1"},
            claim=CLAIM,
            state="QUEUED",
        )
        is ends
    )
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == ("SYSTEM_ERROR" if ends else "QUEUED")


def test_stuck_task_state_unavailable_after_cancel(
    tasks: Collection[dict[str, Any]], polling: Polling
) -> None:
    """Without the state after the cancel, the tracking ends all the same."""
    tasks.update_one(
        {},
        {
            "$set": {
                "tracking.poll": "p1",
                "tracking.claim": CLAIM,
                "tracking.state": "QUEUED",
            }
        },
    )
    stuck_since(tasks, polling.max_queued_time + 1)
    cli = Mock()
    cli.get_task.side_effect = requests.ConnectionError("down")
    assert track_task_progress._stuck_timed_out(
        collection=tasks,
        cli=cli,
        kwargs={**ARGS, "poll": "p1"},
        claim=CLAIM,
        state="QUEUED",
    )


def test_stuck_task_claimed_during_cancel(
    tasks: Collection[dict[str, Any]], polling: Polling
) -> None:
    """A run whose claim is taken during the cancel doesn't end the tracking.

    The run that claimed it goes on tracking the task (its backend then
    reports it as canceled).
    """
    tasks.update_one(
        {},
        {
            "$set": {
                "tracking.poll": "p1",
                "tracking.claim": CLAIM,
                "tracking.state": "QUEUED",
            }
        },
    )
    stuck_since(tasks, polling.max_queued_time + 1)
    cli = Mock()
    cli.cancel_task.side_effect = lambda **kwargs: tasks.update_one(
        {}, {"$set": {"tracking.claim": "other"}}
    )
    assert not track_task_progress._stuck_timed_out(
        collection=tasks,
        cli=cli,
        kwargs={**ARGS, "poll": "p1"},
        claim=CLAIM,
        state="QUEUED",
    )
    cli.cancel_task.assert_called_once_with(task_id=ARGS["remote_task_id"])
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "QUEUED"
    assert document["tracking"]["poll"] == "p1"


def test_stuck_state_tracked_elsewhere(
    tasks: Collection[dict[str, Any]],
) -> None:
    """A run that no longer holds the tracking stores no reported state."""
    tasks.update_one({}, {"$set": {"tracking.poll": "newer", "tracking.claim": "x"}})
    track_task_progress._track_state(
        collection=tasks,
        kwargs={**ARGS, "poll": "older"},
        claim=CLAIM,
        state="QUEUED",
    )
    assert tracked_state(tasks) == (None, None)


def test_cancelation_not_overwritten(tasks: Collection[dict[str, Any]]) -> None:
    """States of polls don't overwrite a cancelation stored meanwhile.

    E.g., if the task is canceled after the poll read its state; final
    states do.
    """
    tasks.update_one({}, {"$set": {"task.state": "CANCELED", "tracking.claim": "c"}})
    track_task_progress._store_state(
        collection=tasks, worker_id=ARGS["worker_id"], state="RUNNING", claim="c"
    )
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "CANCELED"
    track_task_progress._store_state(
        collection=tasks,
        worker_id=ARGS["worker_id"],
        state="COMPLETE",
        claim="c",
        keep_canceled=False,
    )
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"


def test_first_poll_retried(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    stored_states: list[str],
) -> None:
    """A failed first poll is retried, like the others (no `SYSTEM_ERROR`)."""
    client_class.states = [None, "COMPLETE"]
    assert track(scheduled) == [3]
    assert stored_states == ["COMPLETE"]


def test_consecutive_failures_reset(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    stored_states: list[str],
    polling: Polling,
) -> None:
    """Only consecutive failed polls count: a successful poll resets them.

    More polls fail than `attempts` over the life of the task, but never
    `attempts` in a row, so the state is never `UNKNOWN`, and polls don't
    back off.
    """
    polling.attempts = 3
    client_class.states = [None, None, "RUNNING", None, None, "RUNNING"]
    client_class.states += [None, None, "COMPLETE"]
    assert track(scheduled) == [3] * 8
    assert stored_states == ["RUNNING", "COMPLETE"]
    assert len(client_class.requested) == 9


def test_failures_exceeded(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    stored_states: list[str],
    polling: Polling,
) -> None:
    """After `attempts` consecutive failures, the state is `UNKNOWN`.

    No final state is set, as the task may still run at its backend: polls
    back off, up to `max_wait` seconds apart, and the state is stored again
    once the backend answers; then polls are `wait` seconds apart again.
    """
    polling.attempts = 3
    polling.max_wait = 20
    client_class.states = [None] * 6 + ["RUNNING", "RUNNING", "COMPLETE"]
    assert track(scheduled) == [3, 3, 6, 12, 20, 20, 3, 3]
    assert stored_states == ["UNKNOWN", "RUNNING", "COMPLETE"]


def test_attempts_lowered(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    stored_states: list[str],
) -> None:
    """Tasks become `UNKNOWN` also if `attempts` was lowered meanwhile.

    I.e., below the failures counted by a scheduled poll.
    """
    client_class.states = [None]
    run(failures=200)
    assert stored_states == ["UNKNOWN"]


def test_failures_resumed(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """Resumed polls continue from the stored count of failed polls.

    So that they keep backing off while the backend is unavailable.
    """
    client_class.states = [None]
    endpoint = {"host": ARGS["remote_host"], "base_path": "", "task_id": "remote-1"}
    tasks.update_one({}, {"$set": {"tes_endpoint": endpoint}})
    run(failures=4)
    document = tasks.find_one({})
    assert document is not None
    assert document["tracking"]["failures"] == 5
    tasks.update_one({}, {"$set": {"tracking.polled_at": 0}})
    scheduled.clear()
    track_task_progress.task__resume_tracking.run()
    (call,) = scheduled
    assert call["kwargs"]["failures"] == 5


def stored_since(seconds: float) -> ObjectId:
    """Get the document identifier of a task stored a while ago.

    Args:
        seconds: Seconds since the task was stored.

    Returns:
        A new document identifier with that time, as MongoDB sets them.
    """
    stored = ObjectId.from_datetime(datetime.fromtimestamp(time.time() - seconds, UTC))
    # the time, and the unique rest of a new identifier
    return ObjectId(stored.binary[:4] + ObjectId().binary[4:])


def test_cut_off_creates_failed(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
) -> None:
    """Tasks whose creation was cut off are set to `SYSTEM_ERROR`.

    I.e., tasks still in state `UNKNOWN` without identifier at a backend,
    stored more than `max_create_time` seconds ago (e.g., if proTES stopped
    while forwarding them), also by earlier versions (without creation
    time); not tasks being created, tasks with a remote identifier (also in
    the logs, of earlier versions), or tasks in other states.
    """
    max_create_time = get_custom_config(
        CustomConfig
    ).controllers.post_task.max_create_time
    old = max_create_time + 60
    endpoint = {"host": ARGS["remote_host"], "base_path": "", "task_id": "remote-1"}
    tasks.delete_many({})

    def insert(worker_id: str, stored: float = old, **fields: Any) -> None:
        """Store a task in state `UNKNOWN`.

        Args:
            worker_id: Worker identifier of the task.
            stored: Seconds since the task was stored.
            **fields: Further fields of the document.
        """
        insert_task(
            tasks, worker_id, state="UNKNOWN", _id=stored_since(stored), **fields
        )

    insert("cut-off")
    insert("cut-off-host", tes_endpoint={"host": ARGS["remote_host"], "base_path": ""})
    insert("cut-off-no-remote-id", tes_endpoint={"host": "x", "task_id": None})
    insert("cut-off-empty-forwards")
    tasks.update_one(
        {"worker_id": "cut-off-empty-forwards"},
        {"$set": {"task.logs.0.metadata": {"forwarded_to": []}}},
    )
    insert("being-created", stored=60)
    insert("forwarded", tes_endpoint=endpoint)
    insert("queued")
    tasks.update_one({"worker_id": "queued"}, {"$set": {"task.state": "QUEUED"}})
    legacy = {
        "legacy-forwards": {"forwarded_to": [{"id": "remote-2", "url": "x"}]},
        "legacy-nested": {"forwarded_to": {"id": "remote-3", "url": "x"}},
        "legacy-remote-id": {"remote_task_id": "remote-4"},
    }
    for worker_id, metadata in legacy.items():
        insert(worker_id)
        tasks.update_one(
            {"worker_id": worker_id}, {"$set": {"task.logs.0.metadata": metadata}}
        )
    before = time.time()
    assert track_task_progress.task__resume_tracking.run() == 1
    states = {
        document["worker_id"]: document["task"]["state"] for document in tasks.find()
    }
    # the time they finished, which their retention counts from
    finished = {
        document["worker_id"]
        for document in tasks.find({"tracking.finished_at": {"$gte": before}})
    }
    assert finished == {
        "cut-off",
        "cut-off-host",
        "cut-off-no-remote-id",
        "cut-off-empty-forwards",
    }
    assert states == {
        **dict.fromkeys(
            [
                "cut-off",
                "cut-off-host",
                "cut-off-no-remote-id",
                "cut-off-empty-forwards",
            ],
            "SYSTEM_ERROR",
        ),
        **dict.fromkeys(["being-created", "forwarded", *legacy], "UNKNOWN"),
        "queued": "QUEUED",
    }
    # the task with a remote identifier is resumed instead
    (call,) = scheduled
    assert call["kwargs"]["worker_id"] == "forwarded"


def test_cut_off_create_logged(
    tasks: Collection[dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    """Tasks set to `SYSTEM_ERROR` are counted and logged.

    Not tasks that changed after they were read (e.g., forwarded since, also
    by earlier versions, which log the remote identifier).
    """
    max_create_time = 60
    tasks.delete_many({})
    for worker_id in ("cut-off", "changed", "changed-legacy"):
        insert_task(
            tasks,
            worker_id,
            state="UNKNOWN",
            _id=stored_since(max_create_time + 1),
        )

    class Forwarding:
        """Collection whose tasks `changed*` are forwarded once read.

        Attributes:
            collection: Collection of the tasks.
        """

        def __init__(self, collection: Collection[dict[str, Any]]) -> None:
            """Wrap the collection."""
            self.collection = collection

        def find(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            """Find the tasks, then forward the tasks `changed*`."""
            found = list(self.collection.find(*args, **kwargs))
            self.collection.update_one(
                {"worker_id": "changed"}, {"$set": {"tes_endpoint.task_id": "r-1"}}
            )
            self.collection.update_one(
                {"worker_id": "changed-legacy"},
                {"$set": {"task.logs.0.metadata": {"remote_task_id": "r-2"}}},
            )
            return found

        def update_one(self, *args: Any, **kwargs: Any) -> Any:
            """Update a task."""
            return self.collection.update_one(*args, **kwargs)

    with caplog.at_level("WARNING", logger=track_task_progress.logger.name):
        failed = track_task_progress._fail_cut_off(
            collection=Forwarding(tasks),  # type: ignore[arg-type]
            max_create_time=max_create_time,
        )
    assert failed == 1
    states = {
        document["worker_id"]: document["task"]["state"] for document in tasks.find()
    }
    assert states == {
        "cut-off": "SYSTEM_ERROR",
        "changed": "UNKNOWN",
        "changed-legacy": "UNKNOWN",
    }
    (record,) = [
        record
        for record in caplog.records
        if record.name == track_task_progress.logger.name
    ]
    assert record.getMessage().startswith("[cut-off] SYSTEM_ERROR")
    assert "within 60 seconds" in record.getMessage()


@pytest.mark.parametrize("field", ["wait", "max_wait"])
def test_intervals_below_ack_timeout(field: str) -> None:
    """Intervals are below the broker's acknowledgement timeout.

    Scheduled polls are acknowledged when they run, so RabbitMQ would
    deliver them again before they are due.
    """
    with pytest.raises(ValidationError):
        Polling(**{field: 1800})


def test_backoff_capped(polling: Polling) -> None:
    """Intervals of polls are capped, also after many failures.

    And never shorter than `wait`, even if `max_wait` is.
    """
    assert track_task_progress.backoff(10**6) == polling.max_wait
    polling.max_wait = 1
    assert track_task_progress.backoff(10**6) == polling.wait


def redelivered(**kwargs: Any) -> None:
    """Run one poll of the Celery task, delivered again by the broker.

    Args:
        **kwargs: Arguments that replace those of `ARGS` or are added.
    """
    TRACK.push_request(delivery_info={"redelivered": True})
    try:
        run(**kwargs)
    finally:
        TRACK.pop_request()


@pytest.mark.parametrize("stale_state", ["RUNNING", None])
def test_stale_run_keeps_final_state(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    polling: Polling,
    stale_state: str | None,
) -> None:
    """A stale run of a poll doesn't reopen a task that another run finished.

    E.g., if the broker delivers a poll again after `consumer_timeout` while
    its first run still waits for the backend, and the task finishes in the
    meantime: the run delivered again stores the final state, and the first
    run, which got an unfinished state (or failed), neither stores its state
    over it nor schedules another poll.
    """
    polling.attempts = 1
    get_task = FakeClient.get_task
    stale: list[bool] = []

    def slow_get_task(self: FakeClient, task_id: str, view: str = "BASIC") -> Any:
        """Let the poll run again meanwhile on the first request."""
        if stale:
            return get_task(self, task_id, view)
        stale.append(True)
        redelivered()
        if stale_state is None:
            raise requests.HTTPError("503")
        return tes.Task(id=task_id, state=stale_state, logs=[])

    monkeypatch.setattr(FakeClient, "get_task", slow_get_task)
    run()
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"
    assert not scheduled


def test_stale_run_keeps_later_state(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale run of a poll doesn't replace the state of a later run.

    The later run passes the tracking on; the stale run schedules nothing.
    """
    get_task = FakeClient.get_task
    stale: list[bool] = []

    def slow_get_task(self: FakeClient, task_id: str, view: str = "BASIC") -> Any:
        """Let the poll run again meanwhile on the first request."""
        if stale:
            return get_task(self, task_id, view)
        stale.append(True)
        redelivered()
        return tes.Task(id=task_id, state="INITIALIZING", logs=[])

    client_class.states = ["RUNNING"]
    monkeypatch.setattr(FakeClient, "get_task", slow_get_task)
    run()
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "RUNNING"
    (call,) = scheduled
    assert current_poll(tasks) == call["kwargs"]["poll"]


def test_stale_run_counts_no_disagreement(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """A stale run of a poll counts no contradicted final state.

    Nor does it poll again: the run that claimed the tracking last goes on.
    """
    client_class.full_state = "RUNNING"

    def run_again() -> None:
        """Let the poll run again meanwhile, while it gets the view `FULL`."""
        client_class.on_full = None
        tasks.update_one({}, {"$set": {"tracking.claim": "later"}})

    client_class.on_full = run_again
    run()
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert "disagreements" not in document.get("tracking", {})
    assert not scheduled


def test_stale_run_stores_final_logs(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """A stale run of a poll still stores a final state with its logs.

    Final states don't change at the backend, and the logs of the view `FULL`
    that the stale run got may be fuller than those of a run delivered again,
    which skips that view.
    """
    client_class.full_logs = {"system_logs": ["node failed"]}

    def run_again() -> None:
        """Let the poll run again meanwhile, while it gets the view `FULL`."""
        client_class.on_full = None
        tasks.update_one({}, {"$set": {"tracking.claim": "later"}})

    client_class.on_full = run_again
    run()
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"
    assert stored_log(tasks)["system_logs"] == ["node failed"]
    assert not scheduled


@pytest.mark.parametrize("state", ["COMPLETE", "EXECUTOR_ERROR", "SYSTEM_ERROR"])
def test_final_state_not_reopened(
    tasks: Collection[dict[str, Any]], state: str
) -> None:
    """Unfinished states never replace a stored final state."""
    tasks.update_one({}, {"$set": {"task.state": state, "tracking.claim": "c"}})
    for unfinished in ("RUNNING", "UNKNOWN"):
        track_task_progress._store_state(
            collection=tasks,
            worker_id=ARGS["worker_id"],
            state=unfinished,
            claim="c",
            keep_canceled=False,
        )
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == state


def recover(collection: Collection[dict[str, Any]], **fields: Any) -> None:
    """Set the task to `SYSTEM_ERROR` without a poll, as `_fail_cut_off` does.

    Args:
        collection: Database collection of the tasks.
        **fields: Further fields to set (by dotted path).
    """
    collection.update_one(
        {"worker_id": ARGS["worker_id"]},
        {
            "$set": {
                "task.state": "SYSTEM_ERROR",
                "tracking.finished_at": time.time(),
                **fields,
            }
        },
    )


def test_recovered_final_state_corrected(tasks: Collection[dict[str, Any]]) -> None:
    """Polls correct a final state stored without a poll, once.

    E.g., `SYSTEM_ERROR` of a task whose creation seemed cut off, but whose
    tracking started after all (cf. `_fail_cut_off`). The task is no longer
    recovered then, so a final state that a poll stores later is kept again.
    """
    recover(tasks, **{"tracking.claim": "c"})
    track_task_progress._store_state(
        collection=tasks, worker_id=ARGS["worker_id"], state="RUNNING", claim="c"
    )
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "RUNNING"
    assert "finished_at" not in document["tracking"]
    tasks.update_one({}, {"$set": {"task.state": "COMPLETE"}})
    track_task_progress._store_state(
        collection=tasks, worker_id=ARGS["worker_id"], state="RUNNING", claim="c"
    )
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"


def test_recovered_task_finished_by_poll(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """A poll stores the final state of a recovered task with its logs.

    The task is no longer recovered then (cf. `_unfinished_or_recovered`).
    """
    client_class.full_logs = {"system_logs": ["node failed"]}
    recover(tasks)
    run()
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"
    assert "finished_at" not in document["tracking"]
    assert stored_log(tasks)["system_logs"] == ["node failed"]
    assert not scheduled


def test_recovered_task_polled_again_on_disagreement(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """A recovered task whose views disagree is polled again.

    E.g., a TESK that briefly reports a final state while the Job of the task
    is finishing; the recovered state counts as no final state of a poll.
    """
    client_class.states = ["COMPLETE", "COMPLETE"]
    client_class.full_state = "RUNNING"
    recover(tasks)
    run()
    document = tasks.find_one({})
    assert document is not None
    assert document["tracking"]["disagreements"] == 1
    assert len(scheduled) == 1


def test_stale_run_ends_no_gone_tracking(
    tasks: Collection[dict[str, Any]], polling: Polling
) -> None:
    """A stale run of a poll doesn't end the tracking of a task gone too long.

    E.g., if a later run of the poll got another answer meanwhile.
    """
    gone_expired(tasks, polling)
    assert not track_task_progress._gone_timed_out(
        collection=tasks, worker_id=ARGS["worker_id"], poll=None, claim="stale"
    )
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "QUEUED"


def test_stale_run_ends_no_cancel_tracking(
    tasks: Collection[dict[str, Any]], polling: Polling
) -> None:
    """A stale run of a poll doesn't end the tracking of a cancel timed out.

    E.g., if a later run of the poll got the final state meanwhile.
    """
    cancel_expired(tasks, polling)
    tasks.update_one({}, {"$set": {"tracking.claim": CLAIM}})
    assert not track_task_progress._cancel_timed_out(
        collection=tasks, worker_id=ARGS["worker_id"], claim="stale"
    )
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "CANCELING"


def test_recovered_fallback_final_state_kept(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A final state stored without logs ends the recovery of a task too.

    I.e., if storing the logs fails (cf. `test_final_state_kept_on_failure`).
    """

    def fail(**kwargs: Any) -> None:
        """Fail to store the logs."""
        raise ValueError("no logs")

    recover(tasks)
    monkeypatch.setattr(track_task_progress, "_store_final", fail)
    with pytest.raises(ValueError, match="no logs"):
        run()
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"
    assert "finished_at" not in document["tracking"]


def test_recovered_final_state_kept_while_stored(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No unfinished state replaces the final state of a recovered task.

    Also not one that the run holding the tracking stores right after a stale
    run of the poll stored the final state.
    """
    store_final = track_task_progress._store_final

    def store_then_unfinished(**kwargs: Any) -> None:
        """Store the final state, then an unfinished one as the later run."""
        store_final(**kwargs)
        document = tasks.find_one({})
        assert document is not None
        track_task_progress._store_state(
            collection=tasks,
            worker_id=ARGS["worker_id"],
            state="RUNNING",
            claim=document["tracking"]["claim"],
        )

    recover(tasks)
    monkeypatch.setattr(track_task_progress, "_store_final", store_then_unfinished)
    run()
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"


@pytest.mark.parametrize(("state", "polled"), [("COMPLETE", 0), ("CANCELED", 1)])
def test_no_poll_after_final_state_stored_meanwhile(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    polled: int,
) -> None:
    """No next poll is scheduled for a task that a poll finished meanwhile.

    E.g., a stale run of the poll that got the final state, while this run
    got an unfinished one. Not for `CANCELED`, which versions before 0.6.0
    stored while the task still ran at its backend.
    """

    def finished_meanwhile(
        self: FakeClient, task_id: str, view: str = "BASIC"
    ) -> tes.Task:
        """Store the final state, as another run would, then answer."""
        tasks.update_one({}, {"$set": {"task.state": state}})
        return tes.Task(id=task_id, state="RUNNING", logs=[])

    monkeypatch.setattr(FakeClient, "get_task", finished_meanwhile)
    run()
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == state
    assert len(scheduled) == polled


def test_redelivered_poll_stores_recovered_task(
    tasks: Collection[dict[str, Any]], client_class: type[FakeClient]
) -> None:
    """A poll delivered again stores a recovered task in the same final state.

    Its state was stored without a poll, so its logs are still missing.
    """
    client_class.states = ["SYSTEM_ERROR"]
    recover(tasks)
    redelivered()
    assert stored_log(tasks)["outputs"]
    document = tasks.find_one({})
    assert document is not None
    assert document["task"]["state"] == "SYSTEM_ERROR"
    assert "finished_at" not in document["tracking"]


def test_runs_claim_with_own_tokens(tasks: Collection[dict[str, Any]]) -> None:
    """Each run of a poll claims the tracking with a token of its own.

    Also two runs of the same poll; the token of the earlier one then no
    longer holds the tracking.
    """
    claims = [
        track_task_progress._claim(
            collection=tasks, worker_id=ARGS["worker_id"], poll=None, previous=None
        )
        for _ in range(2)
    ]
    assert claims[0] is not None and claims[1] is not None
    first, second = claims[0].token, claims[1].token
    assert first != second
    assert not claims[0].rerun
    assert claims[1].rerun
    assert not track_task_progress._may_schedule(
        collection=tasks, worker_id=ARGS["worker_id"], claim=first
    )
    assert track_task_progress._may_schedule(
        collection=tasks, worker_id=ARGS["worker_id"], claim=second
    )


def test_superseded_chain_ends(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """Polls whose identifier is no longer current do nothing.

    E.g., of a chain replaced when the tracking was resumed.
    """
    tasks.update_one({}, {"$set": {"tracking.poll": "current"}})
    run(poll="old", previous="older")
    run()
    assert not client_class.requested
    assert not scheduled
    assert current_poll(tasks) == "current"


def test_tracking_passed_on(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """Each poll passes the tracking on to the next, with a new identifier.

    A redelivered message of an earlier poll then does nothing.
    """
    client_class.states = ["RUNNING"]
    run()
    (call,) = scheduled
    successor = call["kwargs"]["poll"]
    assert successor is not None
    assert call["kwargs"]["previous"] is None
    assert current_poll(tasks) == successor
    run()
    assert len(scheduled) == 1
    assert len(client_class.requested) == 1


class Lost(BaseException):
    """Raised when the worker process is lost (e.g., killed)."""


def test_redelivered_after_worker_lost(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Polls whose worker is lost are run again, and one chain remains.

    Messages are acknowledged late, so the broker delivers them again if the
    worker is lost, e.g., between scheduling the next poll and passing the
    tracking on to it. The poll then runs again and schedules another one,
    and the first one it scheduled does nothing.
    """
    client_class.states = ["RUNNING"]
    record = TRACK.apply_async

    def lost(**kwargs: Any) -> None:
        """Schedule the poll, and lose the worker."""
        record(**kwargs)
        raise Lost

    monkeypatch.setattr(TRACK, "apply_async", lost)
    with pytest.raises(Lost):
        run()
    assert current_poll(tasks) is None
    monkeypatch.setattr(TRACK, "apply_async", record)
    # delivered again
    run()
    orphan, current = scheduled
    assert current_poll(tasks) == current["kwargs"]["poll"]
    scheduled.clear()
    TRACK.run(**orphan["kwargs"])
    assert not scheduled
    TRACK.run(**current["kwargs"])
    assert len(scheduled) == 1
    assert len(client_class.requested) == 3


def test_previous_token_claimed(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """A poll takes over from the one that scheduled it.

    If that one didn't pass the tracking on (e.g., it was lost, or the next
    poll ran first).
    """
    client_class.states = ["RUNNING"]
    tasks.update_one({}, {"$set": {"tracking.poll": "previous"}})
    run(poll="next", previous="previous")
    (call,) = scheduled
    assert call["kwargs"]["previous"] == "next"
    assert current_poll(tasks) == call["kwargs"]["poll"]


def test_task_deleted(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """Tracking ends if the task was deleted."""
    tasks.delete_many({})
    run()
    assert not client_class.requested
    assert not scheduled


def test_tracking_resumed(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    polling: Polling,
) -> None:
    """The tracking of stale unfinished tasks with a backend is resumed.

    Each gets a new poll, which takes over from the stored one and ends the
    chain of polls that tracked it before (e.g., of a worker that was lost);
    tasks polled recently, finished tasks, tasks that weren't forwarded and
    tasks without remote identifier (of earlier versions) and tasks whose
    tracking ended (e.g., stored as running again by a worker of an earlier
    version after their cancel timed out) are not resumed.
    """
    endpoint = {"host": ARGS["remote_host"], "base_path": "", "task_id": "remote-1"}
    stale = time.time() - 3 * polling.max_wait - 1
    tasks.update_one(
        {},
        {"$set": {"tes_endpoint": endpoint, "tracking": {"polled_at": stale}}},
    )
    insert_task(
        tasks, "recent", tes_endpoint=endpoint, tracking={"polled_at": time.time()}
    )
    insert_task(tasks, "complete", state="COMPLETE", tes_endpoint=endpoint)
    insert_task(tasks, "not-forwarded", state="UNKNOWN")
    insert_task(
        tasks,
        "legacy",
        state="RUNNING",
        tes_endpoint={"host": ARGS["remote_host"], "base_path": ""},
    )
    insert_task(tasks, "no-host", tes_endpoint={**endpoint, "host": ""})
    insert_task(
        tasks,
        "ended",
        state="RUNNING",
        tes_endpoint=endpoint,
        tracking={"poll": track_task_progress.TRACKING_ENDED, "polled_at": stale},
    )
    assert track_task_progress.task__resume_tracking.run() == 1
    (call,) = scheduled
    assert call["kwargs"] == {
        "worker_id": ARGS["worker_id"],
        "remote_host": ARGS["remote_host"],
        "remote_base_path": "",
        "remote_task_id": "remote-1",
        "poll": current_poll(tasks),
        "previous": None,
        "failures": 0,
    }
    assert call.get("countdown") is None
    # the first poll of the earlier chain does nothing
    scheduled.clear()
    run()
    assert not scheduled
    # the resumed one tracks the task
    TRACK.run(**call["kwargs"])
    assert client_class.requested == ["remote-1"]


def test_resumed_poll_takes_over(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """A resumed poll takes over from the stored one, also if storing fails.

    E.g., if the worker resuming the tracking is lost before it stored the
    new poll; the chain that tracked the task before then ends.
    """
    client_class.states = ["RUNNING"]
    endpoint = {"host": ARGS["remote_host"], "base_path": "", "task_id": "remote-1"}
    tasks.update_one(
        {}, {"$set": {"tes_endpoint": endpoint, "tracking": {"poll": "stored"}}}
    )
    track_task_progress.task__resume_tracking.run()
    (call,) = scheduled
    assert call["kwargs"]["previous"] == "stored"
    # as if the new poll had not been stored
    tasks.update_one({}, {"$set": {"tracking.poll": "stored"}})
    scheduled.clear()
    TRACK.run(**call["kwargs"])
    assert len(scheduled) == 1
    run(poll="stored", previous="older")
    assert len(scheduled) == 1


def test_poll_time_stored(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """Polls store when they claimed the tracking, to find stale tasks."""
    before = time.time()
    run()
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["tracking"]["polled_at"] >= before


class FakeThread:
    """Thread that is not started.

    Attributes:
        kwargs: Arguments of its target.
        started: Whether it was started.
    """

    def __init__(self, target: Any, kwargs: dict[str, Any], **options: Any) -> None:
        """Create the thread."""
        self.kwargs = kwargs
        self.started = False

    def start(self) -> None:
        """Start the thread (do nothing)."""
        self.started = True


def test_tracking_resumed_on_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tracking is resumed when a worker starts, and then periodically.

    Every `polling.max_wait` seconds; also without the custom configuration
    of proTES (the worker doesn't start without it).
    """
    calls: list[bool] = []
    monkeypatch.setattr(
        track_task_progress.task__resume_tracking,
        "delay",
        lambda: calls.append(True),
    )
    monkeypatch.setattr(track_task_progress, "Thread", FakeThread)
    thread = track_task_progress.resume_tracking_on_start(sender=None)
    assert calls == [True]
    assert isinstance(thread, FakeThread)
    assert thread.started
    assert thread.kwargs["interval"] == 600
    monkeypatch.setitem(celery.conf, "foca", Config())
    thread = track_task_progress.resume_tracking_on_start(sender=None)
    assert isinstance(thread, FakeThread)
    assert thread.kwargs["interval"] == Polling().max_wait


class Stop:
    """Event that is set after a number of waits.

    Attributes:
        waits: Intervals waited for.
    """

    def __init__(self, waits: int) -> None:
        """Create the event."""
        self.remaining = waits
        self.waits: list[float] = []

    def wait(self, timeout: float) -> bool:
        """Wait (without waiting).

        Returns:
            Whether the event is set.
        """
        self.waits.append(timeout)
        self.remaining -= 1
        return self.remaining < 0


def test_tracking_resumed_periodically(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The tracking is resumed at the interval until stopped.

    Errors (e.g., of the broker) are logged, and don't end the loop.
    """
    calls: list[bool] = []

    def delay() -> None:
        """Record the call; fail on the first one."""
        calls.append(True)
        if len(calls) == 1:
            raise OperationalError("unavailable")

    monkeypatch.setattr(track_task_progress.task__resume_tracking, "delay", delay)
    stop = Stop(waits=2)
    track_task_progress.resume_tracking_periodically(
        stop=stop,  # type: ignore[arg-type]
        interval=5,
    )
    assert calls == [True, True]
    assert stop.waits == [5, 5, 5]
    assert "Could not resume the tracking" in caplog.text


def test_messages_acknowledged_late() -> None:
    """Polls are acknowledged after they ran.

    So that the broker delivers them again if the worker is lost; retries
    (while MongoDB is unavailable) are not limited.
    """
    assert TRACK.acks_late
    assert TRACK.reject_on_worker_lost
    assert TRACK.max_retries is None


def test_prefetch_sized_for_held_polls() -> None:
    """Each process reserves messages for polls held until they are due.

    With a multiplier of 1, two tasks whose polls backed off stopped the
    polls of all other tasks (cf. issues #543 and #548).
    """
    assert celery.conf.worker_prefetch_multiplier == PREFETCH_MULTIPLIER == 32


def test_logs_missing(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
) -> None:
    """Tasks without logs at the backend fail to update."""
    tasks.update_one({"worker_id": ARGS["worker_id"]}, {"$unset": {"task.logs": ""}})
    with pytest.raises(ValueError, match="Task has no logs"):
        run()


def test_document_missing(app: FlaskApp) -> None:
    """Updates of missing documents fail."""
    with app.app.app_context():
        connector = DbDocumentConnector(
            collection=get_collection(DB, "tasks"), worker_id="none"
        )
        with pytest.raises(ValueError, match="No database document"):
            connector.upsert_fields_in_root_object(root="task", state="QUEUED")


def test_deleted_after_cancel_set_by_other_delivery() -> None:
    """Tracking ends if another delivery of a poll has set `CANCELED`."""
    collection: Any = mongomock.MongoClient().db.tasks
    collection.insert_one(
        {"worker_id": "w", "task": {"state": "CANCELED"}, "tracking": {"claim": "b"}}
    )
    response = requests.Response()
    response.status_code = 404
    error = requests.HTTPError(response=response)
    assert track_task_progress._deleted_after_cancel(collection, "w", error, "a")


def test_deleted_after_cancel_not_by_stale_run() -> None:
    """A stale run of a poll doesn't set a task being canceled to `CANCELED`.

    E.g., if a later run of the poll got an answer that the task still runs.
    """
    collection: Any = mongomock.MongoClient().db.tasks
    collection.insert_one(
        {"worker_id": "w", "task": {"state": "CANCELING"}, "tracking": {"claim": "b"}}
    )
    response = requests.Response()
    response.status_code = 404
    error = requests.HTTPError(response=response)
    assert not track_task_progress._deleted_after_cancel(collection, "w", error, "a")
    document = collection.find_one({})
    assert document is not None
    assert document["task"]["state"] == "CANCELING"
    assert track_task_progress._deleted_after_cancel(collection, "w", error, "b")


START = datetime(2026, 11, 13, 10, 0, tzinfo=UTC)


@pytest.fixture
def accounting(app: FlaskApp) -> Accounting:
    """Accounting of the resources of tasks, enabled."""
    config = get_custom_config(CustomConfig)
    config.accounting = Accounting(enabled=True)
    return config.accounting


def test_usage_recorded(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
) -> None:
    """With accounting, the run time of a finished task is recorded.

    From the log of its backend in the view `FULL`, with the backend's URL
    and the final state.
    """
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {"$set": {"user_id": "alice", "task.resources": {"cpu_cores": 4}}},
    )
    client_class.full_logs = {
        "start_time": START,
        "end_time": START + timedelta(minutes=30),
    }
    run()
    (record,) = get_collection(DB, "usage").find()
    assert record["_id"] == f"TASK-{ARGS['worker_id']}"
    assert record["user_id"] == "alice"
    assert record["backend"] == ARGS["remote_host"]
    assert record["state"] == "COMPLETE"
    assert record["wall_seconds"] == 1800.0
    assert record["cpu_core_seconds"] == 7200.0


def test_usage_not_recorded_by_default(
    tasks: Collection[dict[str, Any]], client_class: type[FakeClient]
) -> None:
    """Without accounting (the default), nothing is recorded."""
    run()
    assert get_collection(DB, "usage").count_documents({}) == 0


@pytest.mark.parametrize("failing", ["finished_usage", "store_usage"])
@pytest.mark.parametrize(
    "error",
    [
        ValueError("bug"),
        OperationFailure("unauthorized", code=13),
        InvalidOperation("client-side error"),
    ],
    ids=str,
)
def test_usage_error_logged(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failing: str,
    error: Exception,
) -> None:
    """Errors of the accounting are logged; the task still finishes.

    Also writes that MongoDB refuses, and other errors of PyMongo than lost
    connections, which retries would not change.
    """

    def fail(*args: Any, **kwargs: Any) -> None:
        """Fail like a bug, or a refused write."""
        raise error

    monkeypatch.setattr(track_task_progress, failing, fail)
    run()
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"
    assert re.search(r"Usage of .* not recorded", caplog.text)


@pytest.mark.parametrize("failing", ["finished_usage", "store_usage"])
def test_usage_database_error_retried(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    retries: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
) -> None:
    """If MongoDB is unavailable, the poll is retried before the final state.

    So that the retry records the task.
    """

    def unavailable(*args: Any, **kwargs: Any) -> None:
        """Fail like an unavailable MongoDB."""
        raise ServerSelectionTimeoutError("unavailable")

    monkeypatch.setattr(track_task_progress, failing, unavailable)
    monkeypatch.setattr(TRACK.request, "retries", 0, raising=False)
    with pytest.raises(Retried):
        run()
    assert len(retries) == 1
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "QUEUED"


def test_usage_recorded_without_full_logs(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With `max_log_size: 0`, the run time is that of the view `BASIC`.

    TES instances serve the times of task logs in all views but `MINIMAL`.
    """
    post_task = get_custom_config(CustomConfig).controllers.post_task
    monkeypatch.setattr(post_task, "max_log_size", 0)
    client_class.basic_logs = {
        "start_time": START,
        "end_time": START + timedelta(minutes=10),
    }
    run()
    assert client_class.views == ["BASIC"]
    (record,) = get_collection(DB, "usage").find()
    assert record["timed"]
    assert record["wall_seconds"] == 600.0


def test_usage_kept_on_redelivery(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A poll delivered again doesn't replace a timed record with an untimed one.

    E.g., if the worker was lost after recording the task, before storing its
    final state; the poll delivered again skips the view `FULL`.
    """
    client_class.full_logs = {
        "start_time": START,
        "end_time": START + timedelta(minutes=30),
    }
    run()
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]}, {"$set": {"task.state": "RUNNING"}}
    )
    TRACK.push_request(delivery_info={"redelivered": True})
    try:
        run()
    finally:
        TRACK.pop_request()
    (record,) = get_collection(DB, "usage").find()
    assert record["timed"]
    assert record["wall_seconds"] == 1800.0


def test_usage_recorded_with_footprint(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
) -> None:
    """With estimates, records hold the energy and emissions of tasks (#593).

    The backend of the test has no labels: the default values, and no
    emissions without a carbon intensity.
    """
    accounting.footprint = Footprint(enabled=True)
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {"$set": {"task.resources": {"cpu_cores": 4}}},
    )
    client_class.full_logs = {
        "start_time": START,
        "end_time": START + timedelta(minutes=30),
    }
    run()
    (record,) = get_collection(DB, "usage").find()
    assert record["footprint"]["estimate"] == "allocation-based"
    # 4 cores x 12 W x 1.56 for half an hour
    assert record["energy_kwh"] == pytest.approx(4 * 12 * 1.56 / 2 / 1000)
    assert record["g_co2e"] is None


def test_usage_recorded_with_backend_labels(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The labels of the client's backend set the values of the estimate."""
    accounting.footprint = Footprint(enabled=True, intensities={"SE": 22.6})
    init = client_class.__init__

    def labelled(
        self: FakeClient,
        url: str,
        backend: Backend,
        entry: ServiceEntry | RegistryEntry,
    ) -> None:
        """Create the client, with a backend that has a grid zone."""
        init(self, url, replace(backend, labels={"carbon.zone": "se"}), entry)

    monkeypatch.setattr(client_class, "__init__", labelled)
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {"$set": {"task.resources": {"cpu_cores": 4}}},
    )
    client_class.full_logs = {
        "start_time": START,
        "end_time": START + timedelta(minutes=30),
    }
    run()
    (record,) = get_collection(DB, "usage").find()
    assert record["footprint"]["parameters"]["zone"] == "SE"
    assert record["g_co2e"] == pytest.approx(4 * 12 * 1.56 / 2 / 1000 * 22.6)


def test_footprint_parameters_from_labels(app: FlaskApp) -> None:
    """The values of a backend come from its labels and the settings."""
    config = get_custom_config(CustomConfig)
    config.accounting = Accounting(
        enabled=True, footprint=Footprint(enabled=True, intensities={"SE": 22.6})
    )
    cli = SimpleNamespace(
        backend=Backend(id="b", url="https://b", labels={"carbon.zone": "se"})
    )
    parameters = track_task_progress._footprint_parameters("w", cli)
    assert parameters is not None
    assert parameters.carbon_intensity == 22.6
    assert track_task_progress._footprint_parameters("w", None) is not None


def test_footprint_parameters_live(
    app: FlaskApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The values of a backend take live carbon intensities of the process.

    From the cache of the settings (cf. `live_intensities`), read only.
    """
    config = get_custom_config(CustomConfig)
    config.accounting = Accounting(
        enabled=True,
        footprint=Footprint.model_validate(
            {"enabled": True, "intensities": {"FI": 75.71}, "live": {"zones": ["FI"]}}
        ),
    )
    fake = SimpleNamespace(
        get=lambda zone: Reading(
            intensity=41.5,
            time=datetime(2026, 12, 15, 11, 0, tzinfo=UTC),
            source="wattnet",
        )
    )
    used: list[Footprint] = []

    def live(footprint: Footprint) -> SimpleNamespace:
        used.append(footprint)
        return fake

    monkeypatch.setattr(track_task_progress, "live_intensities", live)
    cli = SimpleNamespace(
        backend=Backend(id="b", url="https://b", labels={"carbon.zone": "fi"})
    )
    parameters = track_task_progress._footprint_parameters("w", cli)
    assert parameters is not None
    assert parameters.carbon_intensity == 41.5
    assert parameters.carbon_intensity_source == "wattnet"
    assert used == [config.accounting.footprint]


def test_footprint_parameters_off(app: FlaskApp) -> None:
    """Without estimates (the default), there are no values."""
    cli = SimpleNamespace(
        backend=Backend(id="b", url="https://b", labels={"carbon.zone": "SE"})
    )
    assert track_task_progress._footprint_parameters("w", cli) is None


def test_footprint_parameters_invalid_labels(
    app: FlaskApp, caplog: pytest.LogCaptureFixture
) -> None:
    """Invalid labels of discovered backends skip the estimate, with a warning."""
    config = get_custom_config(CustomConfig)
    config.accounting = Accounting(enabled=True, footprint=Footprint(enabled=True))
    cli = SimpleNamespace(
        backend=Backend(id="b", url="https://b", labels={"energy.pue": "0"})
    )
    assert track_task_progress._footprint_parameters("w", cli) is None
    assert "Footprint of the task not estimated" in caplog.text
