"""Tests of the TES API endpoints, with fake TES backends."""

import base64
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import time
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import ANY

from connexion import FlaskApp
from flask.testing import FlaskClient
from foca import get_custom_config
from foca.plugins import Principal
from foca.plugins.backends import BackendListConfig
from pydantic import ValidationError
from pymongo import MongoClient
from pymongo.errors import DuplicateKeyError, PyMongoError
import pytest
import requests
import tes

from pro_tes import gateway
from pro_tes.config_models import CustomConfig, ListTasks, PostTask
from pro_tes.exceptions import (
    BackendAuthError,
    BackendNotConfigured,
    BackendOutcomeUnknown,
    BadRequest,
    TaskIncompatible,
)
from pro_tes.ga4gh.tes import backends, ownership, server, task_runs
from pro_tes.ga4gh.tes.models import DbDocument, TesTask
from pro_tes.ga4gh.tes.task_runs import TaskRuns
from pro_tes.ga4gh.tes.versions import TesVersion
from pro_tes.stages import source as stage_source
from pro_tes.tasks import track_task_progress
from pro_tes.utils.db import DbDocumentConnector
from tests.conftest import DB, MONGODB_TEST_URI, OTHER_USER, USER
from tests.ga4gh.tes.conftest import (
    BACKENDS,
    BASE_PATH,
    TASK,
    TASK_FILES,
    AddContent,
    AddCredentials,
    FakeBackend,
    PluginClient,
    make_inbound,
    relayed,
    set_state,
    stored,
)


def test_create_task(
    task_id: str,
    backend: type[FakeBackend],
    tracked: list[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Tasks are relayed with `ignore_error` of their executors (#176).

    The backend is stored, and a Celery task tracks the task.
    """
    ((url, task),) = relayed(backend)
    assert task.executors[0].ignore_error is True
    document = stored(mongo_client, task_id)
    assert document["tes_endpoint"] == {
        "host": url,
        "base_path": "",
        "task_id": "remote-1",
        "tes_version": "1.1",
    }
    assert tracked == [
        {
            "worker_id": document["worker_id"],
            "remote_host": url,
            "remote_base_path": "",
            "remote_task_id": "remote-1",
        }
    ]
    assert "basic_auth" not in document


@pytest.mark.parametrize("task", [{}, {"executors": [{"command": ["true"]}]}])
def test_create_task_invalid(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    task: dict[str, Any],
) -> None:
    """Invalid tasks are rejected (`400`), and neither stored nor relayed."""
    response = client.post(f"{BASE_PATH}/tasks", json=task)
    assert response.status_code == 400
    assert response.get_json()["status"] == 400
    assert not relayed(backend)
    assert mongo_client[DB]["tasks"].count_documents({}) == 0


def test_create_task_long_path(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Tasks with paths over the limit are rejected (`400`), and not kept."""
    task = {
        "executors": [{"image": "alpine", "command": ["true"]}],
        "outputs": [{"url": "s3://a/b", "path": "/" + "[" * 4096}],
    }
    response = client.post(f"{BASE_PATH}/tasks", json=task)
    assert response.status_code == 400
    assert response.get_json()["status"] == 400
    assert not relayed(backend)
    assert mongo_client[DB]["tasks"].count_documents({}) == 0


@pytest.mark.parametrize("unusable", ["invalid", "failing"])
def test_create_task_next_backend(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    unusable: str,
) -> None:
    """Tasks go to the next backend if a backend is invalid or rejects them."""
    getattr(backend, unusable).add(BACKENDS[0])
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    assert response.status_code == 200
    assert [url for url, _ in relayed(backend)] == [BACKENDS[1]]
    document = stored(mongo_client, response.get_json()["id"])
    assert document["tes_endpoint"]["host"] == BACKENDS[1]
    assert document["task"]["tags"]["gateway.backend"] == BACKENDS[1]


def test_create_task_no_backend(
    client: FlaskClient,
    backend: type[FakeBackend],
    tracked: list[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Tasks that no backend accepts fail (`503`); they are not kept.

    Neither the task nor the owner's roles on it.
    """
    backend.failing.update(BACKENDS)
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    assert response.status_code == 503
    problem = response.get_json()
    assert problem["status"] == 503
    assert problem["problem_type"].endswith("#no-backend-available")
    assert not tracked
    assert mongo_client[DB]["tasks"].count_documents({}) == 0
    assert mongo_client[DB]["policy_rules"].count_documents({"ptype": "g2"}) == 0


def test_create_task_no_backend_selected(
    app: FlaskApp,
    client: FlaskClient,
    backend: type[FakeBackend],
    tracked: list[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tasks without backends fail (`503`) as if none accepted them.

    They are rejected before they are stored, so no task, no owner's roles
    and no task in a state such as `SYSTEM_ERROR` are left.
    """
    stores: list[Any] = []
    monkeypatch.setattr(
        task_runs.TaskRuns,
        "_update_task",
        lambda self, **kwargs: stores.append(kwargs),
    )
    with app.app.app_context():
        get_custom_config(CustomConfig).tes.backends = BackendListConfig([])
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    assert response.status_code == 503
    assert response.get_json()["detail"] == "No TES backend available"
    assert not stores
    assert not relayed(backend)
    assert not tracked
    assert mongo_client[DB]["tasks"].count_documents({}) == 0
    assert mongo_client[DB]["policy_rules"].count_documents({"ptype": "g2"}) == 0


@pytest.mark.parametrize("served", ["none", "invalid"])
def test_create_task_state_unavailable(
    client: FlaskClient,
    backend: type[FakeBackend],
    tracked: list[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    served: str,
) -> None:
    """Tasks are tracked even if the backend doesn't serve them right away.

    Also if it serves them with an invalid state. They are stored as
    `UNKNOWN`, with their backend, and can be canceled.

    Args:
        client: Client of the app.
        backend: Fake backends.
        tracked: Arguments of the Celery tasks started.
        mongo_client: Client of the database.
        monkeypatch: Pytest fixture.
        served: Whether the backend serves no tasks (`none`), or tasks with
            an invalid state (`invalid`).
    """
    if served == "none":
        backend.no_tasks.update(BACKENDS)
    else:
        monkeypatch.setattr(
            backend,
            "get_task",
            lambda self, task_id, **kwargs: tes.Task(id=task_id, state="DONE"),
        )
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    assert response.status_code == 200
    task_id = response.get_json()["id"]
    document = stored(mongo_client, task_id)
    assert document["task"]["state"] == "UNKNOWN"
    assert document["tes_endpoint"]["task_id"] == "remote-1"
    assert len(tracked) == 1
    assert client.post(f"{BASE_PATH}/tasks/{task_id}:cancel").status_code == 200
    assert backend.canceled == ["remote-1"]


def test_create_task_logs_no_urls(
    client: FlaskClient,
    backend: type[FakeBackend],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The URLs of a task's inputs and outputs are logged at no level (#604).

    Neither when the task is stored, nor in errors of the TES instance that
    quote the task (e.g., of py-tes, if the task it serves is invalid).
    """
    signed = "https://bucket.s3.example.org/out?X-Amz-Signature=abc"
    task = {**TASK_FILES, "outputs": [{"url": signed, "path": "/out"}]}

    def unreadable(self: FakeBackend, task_id: str, **kwargs: Any) -> tes.Task:
        raise tes.utils.UnmarshalError(f"{{'url': '{signed}'}} could not be read")

    monkeypatch.setattr(backend, "get_task", unreadable)
    caplog.set_level("DEBUG")
    response = client.post(f"{BASE_PATH}/tasks", json=task)
    assert response.status_code == 200
    task_id = response.get_json()["id"]
    # not the debug logs of libraries (e.g., PyMongo's commands)
    text = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("pro_tes")
    )
    assert f"Task '{task_id}' inserted to database" in text
    assert "could not be retrieved" in text
    assert "UnmarshalError" in text
    assert "example.org/out" not in text
    assert "Signature" not in text
    assert "s3://bucket/in" not in text


def test_create_task_files(client: FlaskClient, backend: type[FakeBackend]) -> None:
    """Backends get the inputs and outputs as they are."""
    response = client.post(f"{BASE_PATH}/tasks", json=TASK_FILES)
    assert response.status_code == 200
    ((_, task),) = relayed(backend)
    assert [(item.url, item.path, item.content) for item in task.inputs] == [
        ("s3://bucket/in", "/in", None),
        (None, "/greeting", "hello"),
    ]
    assert [(item.url, item.path) for item in task.outputs] == [
        ("s3://bucket/out", "/out")
    ]


def test_create_task_backend_config(
    client: FlaskClient, backend: type[FakeBackend]
) -> None:
    """Clients get the configuration of their backend (for its credentials)."""
    assert client.post(f"{BASE_PATH}/tasks", json=TASK).status_code == 200
    assert [config.url for config in backend.clients] == [BACKENDS[0]]


def test_create_task_unknown_backend(
    client: FlaskClient,
    backend: type[FakeBackend],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Backends that are no longer configured are skipped.

    E.g., if the backend list changed meanwhile: proTES has no credentials
    for them.
    """
    client_for = task_runs.client_for

    def unknown_first(candidate: Any, **kwargs: Any) -> Any:
        """Fail for the first backend, as if it was not configured."""
        if candidate.url == BACKENDS[0]:
            raise BackendNotConfigured(candidate.url)
        return client_for(candidate, **kwargs)

    monkeypatch.setattr(task_runs, "client_for", unknown_first)
    assert client.post(f"{BASE_PATH}/tasks", json=TASK).status_code == 200
    assert [url for url, _ in relayed(backend)] == [BACKENDS[1]]


def test_create_task_backend_auth_error(
    client: FlaskClient,
    backend: type[FakeBackend],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tasks go to the next backend if there are no credentials for a backend."""

    def create_task(self: FakeBackend, task: tes.Task) -> str:
        """Fail for the first backend, as if no token was obtained."""
        if self.url == BACKENDS[0]:
            raise BackendAuthError("no token")
        return "remote-1"

    monkeypatch.setattr(backend, "create_task", create_task)
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    assert response.status_code == 200
    assert [config.url for config in backend.clients] == BACKENDS


def test_create_task_backend_unavailable(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tasks go to the next backend if a backend answers `503` (#575).

    As backends' clients refuse tasks with `503` (cf.
    :py:meth:`pro_tes.ga4gh.tes.backends.TesClient.forward`); the attempt
    is recorded as not accepted, with the reason `http_503`.
    """

    def create_task(self: FakeBackend, task: tes.Task) -> str:
        """Refuse at the first backend, as an unavailable one does."""
        if self.url == BACKENDS[0]:
            response = requests.Response()
            response.status_code = 503
            raise requests.HTTPError("status 503", response=response)
        return "remote-1"

    monkeypatch.setattr(backend, "create_task", create_task)
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    assert response.status_code == 200
    document = stored(mongo_client, response.get_json()["id"])
    assert document["tes_endpoint"]["host"] == BACKENDS[1]
    attempts = document["provenance"]["attempts"]
    assert [
        (attempt["backend"], attempt["outcome"], attempt["reason"])
        for attempt in attempts
    ] == [(BACKENDS[0], "not_accepted", "http_503"), (BACKENDS[1], "accepted", None)]


def test_create_task_outcome_unknown(
    client: FlaskClient,
    backend: type[FakeBackend],
    tracked: list[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tasks that a backend may have accepted are not sent elsewhere (`502`).

    They are stored as `SYSTEM_ERROR`, with the backend, without remote
    identifier, and are not tracked.
    """

    def create_task(self: FakeBackend, task: tes.Task) -> str:
        """Fail as if the response timed out."""
        raise BackendOutcomeUnknown("timed out")

    monkeypatch.setattr(backend, "create_task", create_task)
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    assert response.status_code == 502
    assert "may have processed it" in response.get_json()["detail"]
    assert [config.url for config in backend.clients] == [BACKENDS[0]]
    assert not tracked
    (document,) = mongo_client[DB]["tasks"].find()
    assert document["task"]["state"] == "SYSTEM_ERROR"
    assert document["tes_endpoint"] == {
        "host": BACKENDS[0],
        "base_path": "",
        "tes_version": "1.1",
    }


def test_task_original_unchanged(
    app: FlaskApp,
    client: FlaskClient,
    backend: type[FakeBackend],
    tracked: list[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The task as received is stored once, and never changed (#142).

    Neither by the plugins, nor by the tracking of the task, nor by its
    cancellation.
    """
    request = deepcopy(TASK_FILES)
    response = client.post(f"{BASE_PATH}/tasks", json=request)
    assert response.status_code == 200
    assert request == TASK_FILES
    task_id = response.get_json()["id"]
    expected = TesTask(**TASK_FILES).model_dump(mode="json", exclude_none=True)
    (document,) = mongo_client[DB]["tasks"].find()
    assert document["task_original"] == expected

    # tracked until complete, then canceled (no-op)
    def complete(self: FakeBackend, task_id: str, **kwargs: Any) -> tes.Task:
        """Get a complete task."""
        return tes.Task(id=task_id, state="COMPLETE", logs=[tes.TaskLog(logs=[])])

    monkeypatch.setattr(backend, "get_task", complete)
    with app.app.app_context():
        track_task_progress.task__track_task_progress.run(**tracked[0])
    assert client.post(f"{BASE_PATH}/tasks/{task_id}:cancel").status_code == 200
    (document,) = mongo_client[DB]["tasks"].find()
    assert document["task"]["state"] == "COMPLETE"
    assert document["task_original"] == expected


def test_finished_while_created(
    app: FlaskApp,
    client: FlaskClient,
    backend: type[FakeBackend],
    tracked: list[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task that finishes at once keeps its results if its first poll fails.

    Its creation leaves the final state to the polls, which store it with the
    outputs.
    """
    available = True
    output = tes.OutputFileLog(url="s3://bucket/out", path="/out", size_bytes=1)

    def complete(self: FakeBackend, task_id: str, **kwargs: Any) -> tes.Task:
        """Get a complete task, unless the TES instance is unavailable."""
        if not available:
            raise requests.ConnectionError("unavailable")
        log = tes.TaskLog(logs=[], outputs=[output])
        return tes.Task(id=task_id, state="COMPLETE", logs=[log])

    monkeypatch.setattr(backend, "get_task", complete)
    assert client.post(f"{BASE_PATH}/tasks", json=TASK_FILES).status_code == 200
    (document,) = mongo_client[DB]["tasks"].find()
    assert document["task"]["state"] == "UNKNOWN"
    polls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        track_task_progress.task__track_task_progress,
        "apply_async",
        lambda kwargs, **_: polls.append(kwargs),
    )
    with app.app.app_context():
        available = False
        track_task_progress.task__track_task_progress.run(**tracked[0])
        available = True
        track_task_progress.task__track_task_progress.run(**polls.pop())
    assert not polls
    (document,) = mongo_client[DB]["tasks"].find()
    assert document["task"]["state"] == "COMPLETE"
    assert document["task"]["logs"][0]["outputs"][0]["url"] == "s3://bucket/out"


def test_list_tasks(client: FlaskClient, task_id: str) -> None:
    """Tasks are listed."""
    response = client.get(f"{BASE_PATH}/tasks", query_string={"view": "MINIMAL"})
    assert response.status_code == 200
    (task,) = response.get_json()["tasks"]
    assert set(task) == {"id", "state"}
    assert task["id"] == task_id


@pytest.mark.parametrize("view", ["BASIC", "FULL"])
def test_list_tasks_views(client: FlaskClient, task_id: str, view: str) -> None:
    """Tasks are listed with their executors in views `BASIC` and `FULL`."""
    response = client.get(f"{BASE_PATH}/tasks", query_string={"view": view})
    assert response.status_code == 200
    (task,) = response.get_json()["tasks"]
    assert task["id"] == task_id
    assert task["executors"][0]["image"] == "alpine"


def test_get_task(client: FlaskClient, task_id: str) -> None:
    """Tasks are served with their executors and backend, without forwards.

    The backend is in the gateway tags; `forwarded_to` was removed (#324).
    """
    response = client.get(f"{BASE_PATH}/tasks/{task_id}", query_string={"view": "FULL"})
    assert response.status_code == 200
    task = response.get_json()
    assert task["name"] == "hello"
    assert task["executors"][0]["ignore_error"] is True
    assert task["tags"]["gateway.backend_task_id"] == "remote-1"
    assert task["logs"][0]["metadata"] == {}


def test_get_task_views(client: FlaskClient, backend: type[FakeBackend]) -> None:
    """`MINIMAL` (the default) has the ID and state, `BASIC` no input contents."""
    task_id = client.post(f"{BASE_PATH}/tasks", json=TASK_FILES).get_json()["id"]
    url = f"{BASE_PATH}/tasks/{task_id}"
    minimal = client.get(url, query_string={"view": "MINIMAL"}).get_json()
    assert set(minimal) == {"id", "state"}
    assert minimal["id"] == task_id
    assert client.get(url).get_json() == minimal
    basic = client.get(url, query_string={"view": "BASIC"}).get_json()
    assert [item.get("content") for item in basic["inputs"]] == [None, None]
    full = client.get(url, query_string={"view": "FULL"}).get_json()
    assert [item.get("content") for item in full["inputs"]] == [None, "hello"]


def test_cancel_task(
    client: FlaskClient,
    task_id: str,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Tasks are canceled at their backend."""
    set_state(mongo_client, task_id, "QUEUED")
    response = client.post(f"{BASE_PATH}/tasks/{task_id}:cancel")
    assert response.status_code == 200
    assert backend.canceled == ["remote-1"]
    response = client.get(
        f"{BASE_PATH}/tasks/{task_id}", query_string={"view": "MINIMAL"}
    )
    assert response.get_json()["state"] == "CANCELING"


def test_cancel_time_stored(
    client: FlaskClient,
    task_id: str,
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """The time of a cancel is stored, so that its tracking can end."""
    set_state(mongo_client, task_id, "QUEUED")
    before = time.time()
    client.post(f"{BASE_PATH}/tasks/{task_id}:cancel")
    assert stored(mongo_client, task_id)["tracking"]["canceled_at"] >= before


def test_create_task_state_stored(
    task_id: str, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """New tasks are stored with the state their backend reported."""
    assert stored(mongo_client, task_id)["task"]["state"] == "QUEUED"


def test_cancel_task_after_create(
    client: FlaskClient, task_id: str, backend: type[FakeBackend]
) -> None:
    """Tasks are canceled at their backend right after creation."""
    response = client.post(f"{BASE_PATH}/tasks/{task_id}:cancel")
    assert response.status_code == 200
    assert backend.canceled == ["remote-1"]
    response = client.get(f"{BASE_PATH}/tasks/{task_id}")
    assert response.get_json()["state"] == "CANCELING"


def test_cancel_task_unknown_state(
    client: FlaskClient,
    task_id: str,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Tasks in state `UNKNOWN` (e.g., state unavailable) are canceled too."""
    set_state(mongo_client, task_id, "UNKNOWN")
    assert client.post(f"{BASE_PATH}/tasks/{task_id}:cancel").status_code == 200
    assert backend.canceled == ["remote-1"]
    assert stored(mongo_client, task_id)["task"]["state"] == "CANCELING"


def test_create_task_with_stages(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a plugin that sees finished stages, tasks are stored with stages."""
    monkeypatch.setattr(stage_source, "stage_plugins", lambda: ["a.stager"])
    task_id = client.post(f"{BASE_PATH}/tasks", json=TASK).get_json()["id"]
    stages = stored(mongo_client, task_id)["stages"]
    # the snapshot of the `forward` phase (cf. `tests/ga4gh/tes/test_stages.py`)
    assert isinstance(stages.pop("forward"), str)
    assert stages == {
        "number": 0,
        "name": "first",
        "identity": {},
        "plugins": ["a.stager"],
    }


def test_create_task_without_stages(
    task_id: str, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """Without such a plugin, tasks are stored as before."""
    assert "stages" not in stored(mongo_client, task_id)


def test_cancel_task_with_stages(
    client: FlaskClient,
    task_id: str,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cancel of a task with stages is stored before its backend is asked.

    Then the current stage is canceled, also if the tracking started another
    one meanwhile.
    """
    set_state(mongo_client, task_id, "RUNNING")
    tasks = mongo_client[DB]["tasks"]
    tasks.update_one({"task.id": task_id}, {"$set": {"stages": {"number": 0}}})
    find = TaskRuns._find_task
    calls: list[str] = []

    def find_task(self: TaskRuns, id: str) -> Any:
        """Find the task; the tracking starts the next stage after the first."""
        calls.append(id)
        if len(calls) == 2:
            assert isinstance(
                stored(mongo_client, task_id)["tracking"]["cancel_requested"], float
            )
            tasks.update_one(
                {"task.id": task_id}, {"$set": {"tes_endpoint.task_id": "remote-2"}}
            )
        return find(self, id=id)

    monkeypatch.setattr(TaskRuns, "_find_task", find_task)
    before = time.time()
    assert client.post(f"{BASE_PATH}/tasks/{task_id}:cancel").status_code == 200
    assert backend.canceled == ["remote-2"]
    document = stored(mongo_client, task_id)
    assert document["tracking"]["cancel_requested"] >= before
    assert document["task"]["state"] == "CANCELING"


def test_cancel_task_without_stages(
    client: FlaskClient,
    task_id: str,
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Tasks without stages get no stored cancel request."""
    set_state(mongo_client, task_id, "RUNNING")
    client.post(f"{BASE_PATH}/tasks/{task_id}:cancel")
    assert "cancel_requested" not in stored(mongo_client, task_id)["tracking"]


@pytest.mark.parametrize("state", ["COMPLETE", "EXECUTOR_ERROR", "CANCELED"])
def test_cancel_task_finished(
    client: FlaskClient,
    task_id: str,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    state: str,
) -> None:
    """Finished tasks are left as they are."""
    set_state(mongo_client, task_id, state)
    response = client.post(f"{BASE_PATH}/tasks/{task_id}:cancel")
    assert response.status_code == 200
    assert not backend.canceled
    assert stored(mongo_client, task_id)["task"]["state"] == state


@pytest.mark.parametrize(
    "forwards",
    [
        [
            {"id": "upstream-1", "url": "https://upstream.example.org"},
            {"id": "remote-1", "url": "https://tes.example.org", "forward_time": "t"},
        ],
        {
            "id": "upstream-1",
            "url": "https://upstream.example.org",
            "forwarded_to": {"id": "remote-1", "url": "https://tes.example.org"},
        },
    ],
    ids=["list", "nested"],
)
@pytest.mark.parametrize("view", ["BASIC", "FULL"])
def test_stored_forwards(
    client: FlaskClient,
    task_id: str,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    forwards: Any,
    view: str,
) -> None:
    """Tasks stored with forwards are served without them, and canceled.

    Versions before 0.4.0 stored the forwards in `forwarded_to` (before
    0.3.0 nested, and without `tes_endpoint.task_id`; 0.2 also the remote
    identifier and the backend as strings); tasks are served without these
    backend references and canceled at the last forward (#324).
    """
    mongo_client[DB]["tasks"].update_one(
        {"task.id": task_id},
        {
            "$set": {
                "task.logs.0.metadata": {
                    "forwarded_to": forwards,
                    "remote_task_id": "remote-0",
                    "tes_uri": "https://tes.example.org",
                    "attempts": 2,
                    "host": "h",
                }
            },
            "$unset": {"tes_endpoint.task_id": ""},
        },
    )
    for path in (f"/tasks/{task_id}", "/tasks"):
        response = client.get(f"{BASE_PATH}{path}", query_string={"view": view})
        tasks = response.get_json().get("tasks") or [response.get_json()]
        assert tasks[0]["logs"][0]["metadata"] == {"host": "h"}
    set_state(mongo_client, task_id, "RUNNING")
    response = client.post(f"{BASE_PATH}/tasks/{task_id}:cancel")
    assert response.status_code == 200
    assert backend.canceled == ["remote-1"]


@pytest.mark.parametrize(
    "forwards",
    [
        [],
        [{"url": "x"}],
        [{"id": 1, "url": "x"}],
        "remote-1",
        {"url": "x"},
        {"id": "remote-1", "url": "x", "forwarded_to": "remote-2"},
        {"id": "remote-1", "url": "x", "forwarded_to": {"url": "y"}},
    ],
)
def test_stored_forwards_invalid(
    client: FlaskClient,
    task_id: str,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    forwards: Any,
) -> None:
    """Stored forwards without identifier are no remote identifier (`409`).

    Neither a `remote_task_id` that they may have replaced, nor the
    identifier of an outer forward, is used instead.
    """
    mongo_client[DB]["tasks"].update_one(
        {"task.id": task_id},
        {
            "$set": {
                "task.logs.0.metadata": {
                    "forwarded_to": forwards,
                    "remote_task_id": "remote-0",
                }
            },
            "$unset": {"tes_endpoint.task_id": ""},
        },
    )
    set_state(mongo_client, task_id, "RUNNING")
    assert client.post(f"{BASE_PATH}/tasks/{task_id}:cancel").status_code == 409
    assert not backend.canceled


# Listing (#165), name prefixes, relay to backends, timestamps (#208)


def create_tasks(client: FlaskClient, names: list[str]) -> list[str]:
    """Create tasks with names, in order.

    Returns:
        The task identifiers, newest first (as listed).
    """
    ids = []
    for name in names:
        response = client.post(f"{BASE_PATH}/tasks", json={**TASK, "name": name})
        assert response.status_code == 200
        ids.append(response.get_json()["id"])
    return list(reversed(ids))


def list_tasks(client: FlaskClient, **query: Any) -> dict[str, Any]:
    """List tasks (view `MINIMAL`), checking the status."""
    response = client.get(
        f"{BASE_PATH}/tasks", query_string={"view": "MINIMAL", **query}
    )
    assert response.status_code == 200
    body: dict[str, Any] = response.get_json()
    return body


def test_list_tasks_empty(client: FlaskClient) -> None:
    """Without tasks, an empty page is listed, without next page (#165)."""
    assert list_tasks(client) == {"tasks": [], "next_page_token": ""}


@pytest.mark.parametrize("page_size", [1, 2, 5, 6])
def test_list_tasks_pages(
    client: FlaskClient, backend: type[FakeBackend], page_size: int
) -> None:
    """Paging lists all tasks once, newest first, and ends (#165).

    Only the last page has an empty `next_page_token`.
    """
    ids = create_tasks(client, [f"task{index}" for index in range(5)])
    listed: list[str] = []
    tokens: list[str] = []
    token = None
    while True:
        query = {"page_size": page_size}
        if token is not None:
            query["page_token"] = token
        page = list_tasks(client, **query)
        assert 0 < len(page["tasks"]) <= page_size
        listed.extend(task["id"] for task in page["tasks"])
        token = page["next_page_token"]
        tokens.append(token)
        if not token:
            break
        assert len(tokens) <= 5
    assert listed == ids
    assert len(tokens) == -(-5 // page_size)


def test_list_tasks_empty_token(client: FlaskClient, task_id: str) -> None:
    """An empty page token (of a last page) lists the first page."""
    assert [task["id"] for task in list_tasks(client, page_token="")["tasks"]] == [
        task_id
    ]


@pytest.mark.parametrize("token", ["invalid", "0" * 23, "g" * 24])
def test_list_tasks_invalid_token(client: FlaskClient, token: str) -> None:
    """Invalid page tokens are rejected (`400`)."""
    response = client.get(f"{BASE_PATH}/tasks", query_string={"page_token": token})
    assert response.status_code == 400
    assert response.get_json()["status"] == 400


@pytest.mark.parametrize("page_size", [0, -1])
def test_list_tasks_invalid_page_size(client: FlaskClient, page_size: int) -> None:
    """Page sizes must be positive (`400`)."""
    response = client.get(f"{BASE_PATH}/tasks", query_string={"page_size": page_size})
    assert response.status_code == 400


def test_list_tasks_page_sizes(
    app: FlaskApp, client: FlaskClient, backend: type[FakeBackend]
) -> None:
    """Pages have the default size, and at most the maximum size."""
    with app.app.app_context():
        config = get_custom_config(CustomConfig).controllers.list_tasks
        config.default_page_size = 2
        config.max_page_size = 3
    create_tasks(client, ["a", "b", "c", "d"])
    assert len(list_tasks(client)["tasks"]) == 2
    assert len(list_tasks(client, page_size=100)["tasks"]) == 3


def test_list_tasks_page_sizes_full(
    app: FlaskApp, client: FlaskClient, backend: type[FakeBackend]
) -> None:
    """Pages of the view `FULL` have at most their own maximum size.

    Also by default, and at most the maximum size of all views.
    """
    with app.app.app_context():
        config = get_custom_config(CustomConfig).controllers.list_tasks
        config.default_page_size = 3
        config.max_page_size = 4
        config.max_page_size_full = 2
    ids = create_tasks(client, ["a", "b", "c", "d", "e"])
    page = list_tasks(client, view="FULL")
    assert [task["id"] for task in page["tasks"]] == ids[:2]
    assert len(list_tasks(client, view="FULL", page_size=100)["tasks"]) == 2
    assert len(list_tasks(client, view="BASIC", page_size=100)["tasks"]) == 4
    assert len(list_tasks(client, view="MINIMAL")["tasks"]) == 3
    next_page = list_tasks(client, view="FULL", page_token=page["next_page_token"])
    assert [task["id"] for task in next_page["tasks"]] == ids[2:4]
    with app.app.app_context():
        config.max_page_size_full = 10
    assert len(list_tasks(client, view="FULL", page_size=100)["tasks"]) == 4


def test_list_tasks_last_page_full(client: FlaskClient, task_id: str) -> None:
    """Pages that hold the remaining tasks have no next page token."""
    page = list_tasks(client, view="FULL")
    assert [task["id"] for task in page["tasks"]] == [task_id]
    assert page["next_page_token"] == ""


def full_size(task: dict[str, Any]) -> int:
    """Get the size of a task as counted against `max_page_bytes_full`.

    Args:
        task: Task, as served.

    Returns:
        Size of the task in the response body, in bytes.
    """
    return task_runs.served_size(task)


def test_list_tasks_served_size(
    client: FlaskClient, backend: type[FakeBackend]
) -> None:
    """Tasks are counted with their size in the response body.

    The body is indented JSON; the tasks, with non-ASCII characters, take
    the body less the envelope of the page and the separators of the tasks.
    """
    create_tasks(client, ["\u00e9t\u00e9", "b" * 100])
    empty = client.get(
        f"{BASE_PATH}/tasks", query_string={"view": "FULL", "state": "COMPLETE"}
    )
    response = client.get(f"{BASE_PATH}/tasks", query_string={"view": "FULL"})
    tasks = response.get_json()["tasks"]
    envelope = len(empty.data) + len("\n    ") + len("\n  ")
    separators = len(",\n    ") * (len(tasks) - 1)
    assert len(response.data) == envelope + separators + sum(
        full_size(task) for task in tasks
    )


def test_list_tasks_full_batches(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tasks of the view `FULL` are fetched one at a time.

    So that the driver loads no task beyond the end of a page.
    """
    create_tasks(client, ["a", "b"])
    cursor_class = type(mongo_client[DB]["tasks"].find())
    batch_sizes: list[int] = []
    batch_size = cursor_class.batch_size

    def spy(cursor: Any, size: int) -> Any:
        batch_sizes.append(size)
        return batch_size(cursor, size)

    monkeypatch.setattr(cursor_class, "batch_size", spy)
    list_tasks(client, view="BASIC")
    assert batch_sizes == []
    assert len(list_tasks(client, view="FULL")["tasks"]) == 2
    assert batch_sizes == [1]


def test_list_tasks_page_bytes_full(
    app: FlaskApp, client: FlaskClient, backend: type[FakeBackend]
) -> None:
    """Pages of the view `FULL` end before their tasks exceed a size in bytes.

    The next page continues after the last task served; the number of tasks
    is still limited by `max_page_size_full`, and other views by count
    only.
    """
    # the newest task is larger than the others, which are of equal size: a
    # page of it and two others fits the bound exactly, a third would not
    ids = create_tasks(client, ["e", "d", "c", "b", "a" * 100])
    first, *others = list_tasks(client, view="FULL")["tasks"]
    assert first["id"] == ids[0]
    size = full_size(others[0])
    assert all(full_size(task) == size for task in others[1:])
    with app.app.app_context():
        config = get_custom_config(CustomConfig).controllers.list_tasks
        config.max_page_bytes_full = full_size(first) + 2 * size
    page = list_tasks(client, view="FULL")
    assert [task["id"] for task in page["tasks"]] == ids[:3]
    page = list_tasks(client, view="FULL", page_token=page["next_page_token"])
    assert [task["id"] for task in page["tasks"]] == ids[3:]
    assert page["next_page_token"] == ""
    with app.app.app_context():
        config.max_page_size_full = 2
    page = list_tasks(client, view="FULL")
    assert [task["id"] for task in page["tasks"]] == ids[:2]
    assert len(list_tasks(client, view="BASIC")["tasks"]) == 5


def test_list_tasks_page_bytes_one_task(
    app: FlaskApp, client: FlaskClient, backend: type[FakeBackend]
) -> None:
    """Pages of the view `FULL` hold at least one task, however large."""
    ids = create_tasks(client, ["a", "b"])
    with app.app.app_context():
        config = get_custom_config(CustomConfig).controllers.list_tasks
        config.max_page_bytes_full = 1
    page = list_tasks(client, view="FULL")
    assert [task["id"] for task in page["tasks"]] == [ids[0]]
    page = list_tasks(client, view="FULL", page_token=page["next_page_token"])
    assert [task["id"] for task in page["tasks"]] == [ids[1]]
    assert page["next_page_token"] == ""


def test_page_size_config() -> None:
    """The default page size must not exceed the maximum."""
    assert ListTasks().default_page_size == 256
    assert ListTasks().max_page_size == 2047
    assert ListTasks().max_page_size_full == 64
    assert ListTasks().max_page_bytes_full == 10485760
    with pytest.raises(ValidationError):
        ListTasks(max_page_bytes_full=0)
    with pytest.raises(ValidationError):
        ListTasks(max_page_size_full=0)
    with pytest.raises(ValidationError, match="exceeds max_page_size"):
        ListTasks(default_page_size=10, max_page_size=5)
    assert ListTasks(default_page_size=5, max_page_size=5).max_page_size == 5
    with pytest.raises(ValidationError):
        ListTasks(default_page_size=0)
    with pytest.raises(ValidationError):
        ListTasks(max_page_size=0)
    with pytest.raises(ValidationError):
        ListTasks(max_page_size=2048)


def test_post_task_config() -> None:
    """Inline contents are limited to 128 KiB by default (cf. TES).

    Tasks still being created are set to `SYSTEM_ERROR` after an hour by
    default, and after at most a year.
    """
    assert PostTask().max_inline_content == 131072
    assert PostTask().max_create_time == 3600
    with pytest.raises(ValidationError):
        PostTask(max_inline_content=0)
    for max_create_time in (0, 31536001):
        with pytest.raises(ValidationError):
            PostTask(max_create_time=max_create_time)


def test_default_view(client: FlaskClient, task_id: str) -> None:
    """Without a `view`, tasks are returned in the `MINIMAL` view."""
    minimal = {"id": task_id, "state": ANY}
    assert client.get(f"{BASE_PATH}/tasks/{task_id}").get_json() == minimal
    assert client.get(f"{BASE_PATH}/tasks").get_json()["tasks"] == [minimal]


@pytest.mark.parametrize(
    "prefix, names",
    [
        ("a.b", ["a.bc", "a.b"]),
        (".*", [".*x"]),
        ("[", ["[x"]),
        ("(", []),
        ("b", ["b"]),
        ("", ["b", "[x", ".*x", "axb", "a.bc", "a.b"]),
    ],
)
def test_list_tasks_name_prefix(
    client: FlaskClient, backend: type[FakeBackend], prefix: str, names: list[str]
) -> None:
    """Names match the prefix literally, not as a regular expression."""
    ids = create_tasks(client, ["a.b", "a.bc", "axb", ".*x", "[x", "b"])
    by_id = dict(zip(ids, ["b", "[x", ".*x", "axb", "a.bc", "a.b"], strict=True))
    tasks = list_tasks(client, name_prefix=prefix, page_size=10)["tasks"]
    assert [by_id[task["id"]] for task in tasks] == names


def test_list_tasks_name_prefix_null(client: FlaskClient) -> None:
    """Name prefixes with null characters are rejected."""
    response = client.get(f"{BASE_PATH}/tasks", query_string={"name_prefix": "a\x00"})
    assert response.status_code == 400


@pytest.mark.parametrize(
    "contents, accepted",
    [
        (["a" * 16, "b" * 16], True),
        (["a" * 16, "b" * 17], False),
        # bytes, not characters
        (["\u00e4" * 8], True),
        (["\u00e4" * 8 + "x"], False),
    ],
)
def test_create_task_inline_content(
    app: FlaskApp,
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    contents: list[str],
    accepted: bool,
) -> None:
    """Tasks with larger inline contents than the limit are rejected (`413`).

    The content of each input counts, in bytes (UTF-8); rejected tasks are
    neither stored nor relayed.

    Args:
        app: The app.
        client: Client of the app.
        backend: Fake backends.
        mongo_client: Client of the database.
        contents: Inline contents of the inputs.
        accepted: Whether the task is accepted.
    """
    with app.app.app_context():
        get_custom_config(CustomConfig).controllers.post_task.max_inline_content = 16
    task = {
        **TASK,
        "inputs": [
            {"content": content, "path": f"/in{index}", "type": "FILE"}
            for index, content in enumerate(contents)
        ]
        + [{"url": "s3://bucket/in", "path": "/in", "type": "FILE"}],
    }
    response = client.post(f"{BASE_PATH}/tasks", json=task)
    if accepted:
        assert response.status_code == 200
        return
    assert response.status_code == 413
    assert "inline content" in response.get_json()["detail"]
    assert not relayed(backend)
    assert mongo_client[DB]["tasks"].count_documents({}) == 0


def test_create_task_inline_content_plugin(
    with_plugins: PluginClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Inline contents that plugins add count, too; the task isn't kept."""
    client = with_plugins(
        {"test.add-content": AddContent},
        pipeline=[{"id": "content", "alternatives": [{"plugin": "test.add-content"}]}],
    )
    get_custom_config(CustomConfig).controllers.post_task.max_inline_content = 16
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    assert response.status_code == 413
    assert not relayed(backend)
    assert mongo_client[DB]["tasks"].count_documents({}) == 0
    assert mongo_client[DB]["policy_rules"].count_documents({"ptype": "g2"}) == 0


@pytest.mark.parametrize("view", ["BASIC", "FULL"])
def test_views_logs(
    client: FlaskClient,
    task_id: str,
    mongo_client: MongoClient[dict[str, Any]],
    view: str,
) -> None:
    """`BASIC` has no system logs and executor outputs, `FULL` has them."""
    mongo_client[DB]["tasks"].update_one(
        {"task.id": task_id},
        {
            "$set": {
                "task.logs.0.system_logs": ["started"],
                "task.logs.0.logs": [
                    {"exit_code": 0, "stdout": "out", "stderr": "err"}
                ],
            }
        },
    )
    for task in (
        client.get(
            f"{BASE_PATH}/tasks/{task_id}", query_string={"view": view}
        ).get_json(),
        list_tasks(client, view=view)["tasks"][0],
    ):
        (log,) = task["logs"]
        (executor_log,) = log["logs"]
        assert executor_log["exit_code"] == 0
        if view == "BASIC":
            assert "system_logs" not in log
            assert "stdout" not in executor_log
            assert "stderr" not in executor_log
        else:
            assert log["system_logs"] == ["started"]
            assert (executor_log["stdout"], executor_log["stderr"]) == ("out", "err")


# Inputs with credentials in URLs
TASK_CREDENTIALS: dict[str, Any] = {
    **TASK_FILES,
    "inputs": [
        {"url": "ftp://user:secret@ftp.example.org/in", "path": "/in", "type": "FILE"},
        {"content": "hello", "path": "/greeting", "type": "FILE"},
    ],
}


@pytest.mark.parametrize(
    "task",
    [
        TASK_CREDENTIALS,
        {**TASK, "outputs": [{"url": "s3://key@bucket/out", "path": "/out"}]},
    ],
)
def test_create_task_url_credentials_rejected(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    task: dict[str, Any],
) -> None:
    """Tasks with credentials in URLs are rejected (`400`), not stored (S10)."""
    response = client.post(f"{BASE_PATH}/tasks", json=task)
    assert response.status_code == 400
    assert not relayed(backend)
    assert mongo_client[DB]["tasks"].count_documents({}) == 0


def test_create_task_url_credentials_stripped(
    app: FlaskApp,
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Credentials in URLs are removed (`strip`): never stored or relayed.

    Inputs with content are kept.
    """
    with app.app.app_context():
        get_custom_config(CustomConfig).controllers.post_task.url_credentials = "strip"
    response = client.post(f"{BASE_PATH}/tasks", json=TASK_CREDENTIALS)
    assert response.status_code == 200
    ((_, task),) = relayed(backend)
    assert [(item.url, item.path, item.content) for item in task.inputs] == [
        ("ftp://ftp.example.org/in", "/in", None),
        (None, "/greeting", "hello"),
    ]
    assert [(item.url, item.path) for item in task.outputs] == [
        ("s3://bucket/out", "/out")
    ]
    document = stored(mongo_client, response.get_json()["id"])
    for field in ("task", "task_original"):
        assert document[field]["inputs"][0]["url"] == "ftp://ftp.example.org/in"
    assert "secret" not in str(document)


def test_create_task_url_credentials_plugin(
    with_plugins: PluginClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Credentials that plugins add to URLs are removed, too."""
    client = with_plugins(
        {"test.add-credentials": AddCredentials},
        pipeline=[
            {"id": "credentials", "alternatives": [{"plugin": "test.add-credentials"}]}
        ],
    )
    response = client.post(f"{BASE_PATH}/tasks", json=TASK_FILES)
    assert response.status_code == 200
    ((_, task),) = relayed(backend)
    assert task.inputs[0].url == "s3://bucket/in"
    assert "secret" not in str(stored(mongo_client, response.get_json()["id"]))


@pytest.mark.parametrize("mode", ["reject", "strip"])
def test_handle_url_credentials_malformed(mode: Literal["reject", "strip"]) -> None:
    """Tasks with malformed URLs are rejected (`400`).

    The API's request validation rejects them first.
    """
    payload = {"inputs": [{"url": "https://[invalid/in", "path": "/in"}]}
    with pytest.raises(BadRequest, match="Malformed URL in `inputs`"):
        gateway.handle_url_credentials(payload=payload, mode=mode)


def test_handle_url_credentials_skipped() -> None:
    """Inputs and outputs that are not objects with URLs are left as they are.

    They are rejected by the validation of the task.
    """
    payload: dict[str, Any] = {
        "inputs": [None, {"url": 1}, {"content": "hello"}],
        "outputs": {"url": "https://user@example.org"},
    }
    expected = deepcopy(payload)
    gateway.handle_url_credentials(payload=payload, mode="reject")
    assert payload == expected


def test_create_task_payload_per_backend(
    client: FlaskClient,
    backend: type[FakeBackend],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each backend gets the task as validated, without changes for others.

    The first backend changes the task it gets, and rejects it; the next one
    gets it unchanged.
    """
    create = backend.create_task

    def create_task(self: FakeBackend, task: tes.Task) -> str:
        """Change the task, and reject it, at the first backend."""
        if self.url == BACKENDS[0]:
            task.inputs[0].url = "s3://changed/in"
            raise requests.HTTPError("500")
        return create(self, task)

    monkeypatch.setattr(backend, "create_task", create_task)
    response = client.post(f"{BASE_PATH}/tasks", json=TASK_FILES)
    assert response.status_code == 200
    ((url, task),) = relayed(backend)
    assert url == BACKENDS[1]
    assert task.inputs[0].url == "s3://bucket/in"


def test_timestamps(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Times are set by proTES, in UTC, in RFC 3339 format.

    Also the creation time, which clients can't set (`400`).
    """
    response = client.post(
        f"{BASE_PATH}/tasks",
        json={**TASK, "creation_time": "2000-01-01T00:00:00Z"},
    )
    assert response.status_code == 400
    # so are the logs
    response = client.post(f"{BASE_PATH}/tasks", json={**TASK, "logs": [{}]})
    assert response.status_code == 400
    before = datetime.now(UTC)
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    after = datetime.now(UTC)
    task = stored(mongo_client, response.get_json()["id"])["task"]
    (log,) = task["logs"]
    times = [task["creation_time"], log["start_time"], log["end_time"]]
    for value in times:
        parsed = datetime.fromisoformat(value)
        assert parsed.utcoffset() == timedelta(0)
        assert before <= parsed <= after
    ((_, relayed_task),) = relayed(backend)
    # the TES instance sets its own creation time
    assert relayed_task.creation_time is None


def test_cancel_task_without_forwards(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """New tasks have no forwards in their logs, and are canceled (#324)."""
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    task_id = response.get_json()["id"]
    assert stored(mongo_client, task_id)["task"]["logs"][0]["metadata"] == {}
    set_state(mongo_client, task_id, "RUNNING")
    assert client.post(f"{BASE_PATH}/tasks/{task_id}:cancel").status_code == 200
    assert backend.canceled == ["remote-1"]


def test_cancel_task_legacy(
    client: FlaskClient,
    task_id: str,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Tasks stored by earlier versions are canceled at their last forward."""
    mongo_client[DB]["tasks"].update_one(
        {"task.id": task_id},
        {
            "$set": {
                "task.logs.0.metadata.forwarded_to": [
                    {"id": "remote-1", "url": "https://tes.example.org"}
                ]
            },
            "$unset": {"tes_endpoint.task_id": ""},
        },
    )
    set_state(mongo_client, task_id, "RUNNING")
    assert client.post(f"{BASE_PATH}/tasks/{task_id}:cancel").status_code == 200
    assert backend.canceled == ["remote-1"]
    # stored by 0.2: the remote identifier in `remote_task_id`
    mongo_client[DB]["tasks"].update_one(
        {"task.id": task_id},
        {
            "$set": {
                "task.logs.0.metadata": {"remote_task_id": "remote-2"},
                "task.state": "RUNNING",
            }
        },
    )
    assert client.post(f"{BASE_PATH}/tasks/{task_id}:cancel").status_code == 200
    assert backend.canceled == ["remote-1", "remote-2"]


@pytest.mark.parametrize("state", ["RUNNING", "UNKNOWN"])
def test_cancel_task_no_remote_id(
    client: FlaskClient,
    task_id: str,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    state: str,
) -> None:
    """Unfinished tasks without a remote identifier can't be canceled (`409`).

    E.g., tasks that are being forwarded.
    """
    mongo_client[DB]["tasks"].update_one(
        {"task.id": task_id},
        {
            "$unset": {"tes_endpoint.task_id": ""},
            "$set": {"task.logs.0.metadata": {}, "task.state": state},
        },
    )
    response = client.post(f"{BASE_PATH}/tasks/{task_id}:cancel")
    assert response.status_code == 409
    assert "identifier at its TES instance" in response.get_json()["detail"]
    assert backend.canceled == []
    assert stored(mongo_client, task_id)["task"]["state"] == state


def test_cancel_task_remote_id_stored_meanwhile(
    client: FlaskClient,
    task_id: str,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tasks are read again before they are refused to be canceled.

    E.g., if forwarding stored their remote identifier since they were read.
    """
    set_state(mongo_client, task_id, "UNKNOWN")
    find_task = task_runs.TaskRuns._find_task
    calls: list[str] = []

    def find_task_forwarding(
        self: task_runs.TaskRuns, id: str
    ) -> tuple[dict[str, Any], DbDocument]:
        """Serve the task without its remote identifier first."""
        calls.append(id)
        document, db_document = find_task(self, id=id)
        if len(calls) == 1:
            document["tes_endpoint"].pop("task_id")
            document["task"]["logs"][0]["metadata"] = {}
            db_document = DbDocument(**document)
        return document, db_document

    monkeypatch.setattr(task_runs.TaskRuns, "_find_task", find_task_forwarding)
    response = client.post(f"{BASE_PATH}/tasks/{task_id}:cancel")
    assert response.status_code == 200
    assert calls == [task_id, task_id]
    assert len(backend.canceled) == 1
    assert stored(mongo_client, task_id)["task"]["state"] == "CANCELING"


@pytest.mark.parametrize(
    "state, expected",
    [
        ("COMPLETE", "COMPLETE"),
        ("EXECUTOR_ERROR", "EXECUTOR_ERROR"),
        ("SYSTEM_ERROR", "SYSTEM_ERROR"),
        ("PREEMPTED", "PREEMPTED"),
        ("CANCELED", "CANCELED"),
        # the backend confirmed the cancel: tracking stores the final state
        ("CANCELING", "CANCELING"),
    ],
)
def test_cancel_task_finished_meanwhile(
    client: FlaskClient,
    task_id: str,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    expected: str,
) -> None:
    """Final states stored while tasks are canceled at their backend are kept.

    E.g., if a poll stored the final state reported by the backend after the
    task was read, and the backend accepts cancels of finished tasks.
    """
    set_state(mongo_client, task_id, "RUNNING")
    cancel_task = backend.cancel_task
    finished_id = task_id

    def cancel_task_finishing(self: FakeBackend, task_id: str) -> None:
        """Cancel the task after a poll stored a new state.

        Args:
            self: Fake backend.
            task_id: Identifier of the task at the backend.
        """
        set_state(mongo_client, task_id=finished_id, state=state)
        cancel_task(self, task_id=task_id)

    monkeypatch.setattr(backend, "cancel_task", cancel_task_finishing)
    response = client.post(f"{BASE_PATH}/tasks/{task_id}:cancel")
    assert response.status_code == 200
    assert response.get_json() == {}
    assert backend.canceled == ["remote-1"]
    assert stored(mongo_client, task_id)["task"]["state"] == expected


def test_cancel_task_backend_not_configured(
    app: FlaskApp,
    client: FlaskClient,
    task_id: str,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Tasks of backends that are no longer configured can't be canceled."""
    set_state(mongo_client, task_id, "RUNNING")
    with app.app.app_context():
        get_custom_config(CustomConfig).tes.backends = BackendListConfig([])
    response = client.post(f"{BASE_PATH}/tasks/{task_id}:cancel")
    assert response.status_code == 500
    assert response.get_json()["detail"] == (
        "The TES instance of the task is not configured."
    )
    assert backend.canceled == []
    assert stored(mongo_client, task_id)["task"]["state"] == "RUNNING"


def test_cancel_task_backend_auth_error(
    client: FlaskClient,
    task_id: str,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tasks can't be canceled without credentials for their backend."""

    def cancel_task(self: FakeBackend, task_id: str) -> None:
        """Fail, as if no token was obtained."""
        raise BackendAuthError("no token")

    monkeypatch.setattr(backend, "cancel_task", cancel_task)
    set_state(mongo_client, task_id, "RUNNING")
    response = client.post(f"{BASE_PATH}/tasks/{task_id}:cancel")
    assert response.status_code == 500
    assert "No credentials" in response.get_json()["detail"]
    assert stored(mongo_client, task_id)["task"]["state"] == "RUNNING"


@pytest.mark.parametrize(
    "error, status",
    [
        (BackendOutcomeUnknown("timed out"), 502),
        (requests.HTTPError("400"), 502),
        (requests.ConnectionError("refused"), 502),
    ],
)
def test_cancel_task_backend_error(
    client: FlaskClient,
    task_id: str,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    status: int,
) -> None:
    """Tasks stay as they are if their backend doesn't confirm the cancel.

    If the backend may have canceled the task, the request fails with `502`.
    """

    def cancel_task(self: FakeBackend, task_id: str) -> None:
        """Fail."""
        raise error

    monkeypatch.setattr(backend, "cancel_task", cancel_task)
    set_state(mongo_client, task_id, "RUNNING")
    response = client.post(f"{BASE_PATH}/tasks/{task_id}:cancel")
    assert response.status_code == status
    assert stored(mongo_client, task_id)["task"]["state"] == "RUNNING"


def http_error(status: int) -> requests.HTTPError:
    """Get the error of a response of a TES instance.

    Args:
        status: Status code of the response.

    Returns:
        The error.
    """
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(str(status), response=response)


@pytest.fixture
def cancel_refused(
    backend: type[FakeBackend], monkeypatch: pytest.MonkeyPatch
) -> Callable[[int, str | Exception], None]:
    """Make the backend refuse to cancel tasks.

    Returns:
        Function to set the status of the refusal, and the state that the
        backend then reports, or the error of that request.
    """

    def setup(status: int, state: str | Exception) -> None:
        """Set the status of the refusal and the state of the task."""

        def cancel_task(self: FakeBackend, task_id: str) -> None:
            """Refuse."""
            raise http_error(status)

        def get_task(self: FakeBackend, task_id: str, **kwargs: Any) -> tes.Task:
            """Serve the state, or fail."""
            if isinstance(state, Exception):
                raise state
            return tes.Task(id=task_id, state=state, executors=[])

        monkeypatch.setattr(backend, "cancel_task", cancel_task)
        monkeypatch.setattr(backend, "get_task", get_task)

    return setup


@pytest.mark.parametrize("state", ["COMPLETE", "EXECUTOR_ERROR", "CANCELED"])
def test_cancel_task_finished_at_backend(
    client: FlaskClient,
    task_id: str,
    mongo_client: MongoClient[dict[str, Any]],
    cancel_refused: Callable[[int, str | Exception], None],
    state: str,
) -> None:
    """A refusal for a task that has finished at its backend is no error.

    Its state is left to tracking, which stores it with logs and outputs.
    """
    cancel_refused(400, state)
    set_state(mongo_client, task_id, "RUNNING")
    assert client.post(f"{BASE_PATH}/tasks/{task_id}:cancel").status_code == 200
    assert stored(mongo_client, task_id)["task"]["state"] == "RUNNING"


@pytest.mark.parametrize("state", ["RUNNING", requests.ConnectionError("refused")])
def test_cancel_task_refused(
    client: FlaskClient,
    task_id: str,
    mongo_client: MongoClient[dict[str, Any]],
    cancel_refused: Callable[[int, str | Exception], None],
    state: str | Exception,
) -> None:
    """A refusal for a task that hasn't finished at its backend is reported."""
    cancel_refused(403, state)
    set_state(mongo_client, task_id, "RUNNING")
    assert client.post(f"{BASE_PATH}/tasks/{task_id}:cancel").status_code == 502
    assert stored(mongo_client, task_id)["task"]["state"] == "RUNNING"


def test_cancel_task_server_error(
    client: FlaskClient,
    task_id: str,
    mongo_client: MongoClient[dict[str, Any]],
    cancel_refused: Callable[[int, str | Exception], None],
) -> None:
    """A server error is no refusal: the task isn't read, and may still run."""
    cancel_refused(503, "COMPLETE")
    set_state(mongo_client, task_id, "RUNNING")
    assert client.post(f"{BASE_PATH}/tasks/{task_id}:cancel").status_code == 502
    assert stored(mongo_client, task_id)["task"]["state"] == "RUNNING"


@pytest.mark.parametrize("status", [404, 410])
def test_cancel_task_gone_at_backend(
    client: FlaskClient,
    task_id: str,
    mongo_client: MongoClient[dict[str, Any]],
    cancel_refused: Callable[[int, str | Exception], None],
    status: int,
) -> None:
    """A task that its backend no longer has is canceled: tracking ends it."""
    cancel_refused(status, http_error(status))
    set_state(mongo_client, task_id, "RUNNING")
    assert client.post(f"{BASE_PATH}/tasks/{task_id}:cancel").status_code == 200
    assert stored(mongo_client, task_id)["task"]["state"] == "CANCELING"


def test_cancel_task_refused_and_hidden(
    client: FlaskClient,
    task_id: str,
    mongo_client: MongoClient[dict[str, Any]],
    cancel_refused: Callable[[int, str | Exception], None],
) -> None:
    """A `404` of the read alone doesn't show that a refused task is gone."""
    cancel_refused(403, http_error(404))
    set_state(mongo_client, task_id, "RUNNING")
    assert client.post(f"{BASE_PATH}/tasks/{task_id}:cancel").status_code == 502
    assert stored(mongo_client, task_id)["task"]["state"] == "RUNNING"


def test_cancel_task_route_not_found(
    client: FlaskClient,
    task_id: str,
    mongo_client: MongoClient[dict[str, Any]],
    cancel_refused: Callable[[int, str | Exception], None],
) -> None:
    """A `404` of a task that its backend still has is no cancel (e.g., a proxy)."""
    cancel_refused(404, "RUNNING")
    set_state(mongo_client, task_id, "RUNNING")
    assert client.post(f"{BASE_PATH}/tasks/{task_id}:cancel").status_code == 502
    assert stored(mongo_client, task_id)["task"]["state"] == "RUNNING"


def test_cancel_task_being_canceled_at_backend(
    client: FlaskClient,
    task_id: str,
    mongo_client: MongoClient[dict[str, Any]],
    cancel_refused: Callable[[int, str | Exception], None],
) -> None:
    """A refusal for a task that its backend is canceling already is no error."""
    cancel_refused(409, "CANCELING")
    set_state(mongo_client, task_id, "RUNNING")
    assert client.post(f"{BASE_PATH}/tasks/{task_id}:cancel").status_code == 200
    assert stored(mongo_client, task_id)["task"]["state"] == "CANCELING"


@pytest.mark.parametrize("state", [http_error(404), "COMPLETE"])
def test_cancel_task_refused_untracked(
    client: FlaskClient,
    task_id: str,
    mongo_client: MongoClient[dict[str, Any]],
    cancel_refused: Callable[[int, str | Exception], None],
    state: str | Exception,
) -> None:
    """Refusals for tasks of early versions, which nothing tracks, are reported.

    Tracking wouldn't end their cancelation, or store their final state.
    """
    cancel_refused(404, state)
    set_state(mongo_client, task_id, "RUNNING")
    mongo_client[DB]["tasks"].update_one(
        {"task.id": task_id},
        {
            "$unset": {"tes_endpoint.task_id": ""},
            "$set": {
                "task.logs.0.metadata.forwarded_to": {
                    "id": "remote-1",
                    "url": "https://tes.example.org",
                }
            },
        },
    )
    assert client.post(f"{BASE_PATH}/tasks/{task_id}:cancel").status_code == 502
    assert stored(mongo_client, task_id)["task"]["state"] == "RUNNING"


def test_cancel_refused_message(
    client: FlaskClient,
    task_id: str,
    mongo_client: MongoClient[dict[str, Any]],
    cancel_refused: Callable[[int, str | Exception], None],
) -> None:
    """A refusal isn't reported as a request that may have been processed."""
    cancel_refused(403, "RUNNING")
    set_state(mongo_client, task_id, "RUNNING")
    response = client.post(f"{BASE_PATH}/tasks/{task_id}:cancel")
    assert response.status_code == 502
    assert "refused" in response.get_json()["detail"]


def test_create_task_no_basic_auth(
    client: FlaskClient, backend: type[FakeBackend], tracked: list[dict[str, Any]]
) -> None:
    """Basic credentials of callers are rejected, never stored or queued (#213)."""
    credentials = base64.b64encode(b"user:secret").decode()
    response = client.post(
        f"{BASE_PATH}/tasks",
        json=TASK,
        headers={"Authorization": f"Basic {credentials}"},
    )
    assert response.status_code == 401
    assert client.post(f"{BASE_PATH}/tasks", json=TASK).status_code == 200
    ((tracked_task),) = tracked
    assert set(tracked_task) == {
        "worker_id",
        "remote_host",
        "remote_base_path",
        "remote_task_id",
    }


def test_create_task_resources(client: FlaskClient, backend: type[FakeBackend]) -> None:
    """Resources are relayed."""
    task = {**TASK, "resources": {"cpu_cores": 2, "ram_gb": 4.0}}
    assert client.post(f"{BASE_PATH}/tasks", json=task).status_code == 200
    ((_, relayed_task),) = relayed(backend)
    assert relayed_task.resources.cpu_cores == 2


def test_create_task_not_relayable(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tasks that py-tes can't represent fail (`400`); they are not kept."""

    def task(**kwargs: Any) -> tes.Task:
        """Reject the task, as py-tes does with unknown fields."""
        raise TypeError("unexpected keyword argument")

    monkeypatch.setattr(gateway.tes, "Task", task)
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    assert response.status_code == 400
    assert not relayed(backend)
    assert mongo_client[DB]["tasks"].count_documents({}) == 0
    assert mongo_client[DB]["policy_rules"].count_documents({"ptype": "g2"}) == 0


@pytest.mark.parametrize("field", ["inputs", "executors"])
def test_create_task_unknown_field(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    field: str,
) -> None:
    """Tasks with fields that py-tes doesn't know fail (`400`); not kept."""
    task = deepcopy(TASK)
    task.setdefault(field, [{"url": "s3://bucket/x", "path": "/x", "type": "FILE"}])
    task[field][0]["unknown"] = 1
    response = client.post(f"{BASE_PATH}/tasks", json=task)
    assert response.status_code == 400
    assert not relayed(backend)
    assert mongo_client[DB]["tasks"].count_documents({}) == 0
    assert mongo_client[DB]["policy_rules"].count_documents({"ptype": "g2"}) == 0


def test_create_task_not_discarded(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tasks that can't be deleted fail as `SYSTEM_ERROR`, with their error."""

    def delete_one(*args: Any, **kwargs: Any) -> None:
        """Fail to delete the task."""
        raise PyMongoError("unavailable")

    monkeypatch.setattr(type(mongo_client[DB]["tasks"]), "delete_one", delete_one)
    backend.failing.update(BACKENDS)
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    assert response.status_code == 503
    assert response.get_json()["detail"] == "No backend accepted the request"
    (document,) = mongo_client[DB]["tasks"].find()
    assert document["task"]["state"] == "SYSTEM_ERROR"


@pytest.mark.parametrize("view", ["MINIMAL", "BASIC", "FULL"])
def test_list_tasks_no_original(
    client: FlaskClient,
    task_id: str,
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    view: str,
) -> None:
    """Listings don't read the original tasks (e.g., with inline contents)."""
    collection = type(mongo_client[DB]["tasks"])
    find = collection.find
    projections: list[Any] = []

    def find_spied(self: Any, *args: Any, **kwargs: Any) -> Any:
        """Record the projections of the queries."""
        if self.name == "tasks":
            projections.append(kwargs.get("projection"))
        return find(self, *args, **kwargs)

    monkeypatch.setattr(collection, "find", find_spied)
    response = client.get(f"{BASE_PATH}/tasks?view={view}")
    assert response.status_code == 200
    (projection,) = projections
    monkeypatch.undo()
    (document,) = mongo_client[DB]["tasks"].find({}, projection)
    assert "task" in document
    assert "task_original" not in document


def test_create_task_no_body(app: FlaskApp, backend: type[FakeBackend]) -> None:
    """Requests without a JSON body are rejected (connexion rejects them first)."""
    with (
        app.app.test_request_context(),
        pytest.raises(BadRequest, match="body is missing"),
    ):
        task_runs.TaskRuns().create_task(
            task=None,
            collection=f"{BASE_PATH}/tasks",
            inbound=make_inbound(None),
            principal=Principal(subject=USER),
        )


def test_controllers_pass_request_data(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The controllers pass the task and the request path to `TaskRuns`.

    The owner's policies are on the request path of the task, and tasks are
    listed from the request path, too.
    """
    collections: list[str] = []
    for method in ("create_task", "list_tasks"):
        original = getattr(task_runs.TaskRuns, method)

        def record(
            self: task_runs.TaskRuns,
            *args: Any,
            original: Any = original,
            **kwargs: Any,
        ) -> Any:
            """Record the collection, then call the method."""
            collections.append(kwargs["collection"])
            return original(self, *args, **kwargs)

        monkeypatch.setattr(task_runs.TaskRuns, method, record)
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    assert response.status_code == 200
    task_id = response.get_json()["id"]
    assert stored(mongo_client, task_id)["task"]["name"] == TASK["name"]
    rules = mongo_client[DB]["policy_rules"].find({"ptype": "g2"})
    assert {rule["v2"] for rule in rules} == {
        f"{BASE_PATH}/tasks/{task_id}",
        f"{BASE_PATH}/tasks/{task_id}:cancel",
    }
    assert [task["id"] for task in list_tasks(client)["tasks"]] == [task_id]
    assert collections == [f"{BASE_PATH}/tasks"] * 2


def test_controllers_pass_request_path(
    app: FlaskApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The controllers pass the path of the request, whatever it is."""
    calls: list[tuple[str, Any, str]] = []

    def record(method: str) -> Any:
        """Get a stand-in for a method of `TaskRuns` that records its call."""

        def recorded(
            self: task_runs.TaskRuns, task: Any = None, *, collection: str, **_: Any
        ) -> Any:
            """Record the call."""
            calls.append((method, task, collection))
            return ({}, {}) if method == "create_task" else {}

        return recorded

    for method in ("create_task", "list_tasks"):
        monkeypatch.setattr(task_runs.TaskRuns, method, record(method))
    path = "/other/base/tasks"
    with app.app.test_request_context(path, method="POST", json=TASK):
        server.CreateTask(body=TASK)
    with app.app.test_request_context(path):
        server.ListTasks()
    assert calls == [("create_task", TASK, path), ("list_tasks", None, path)]


def test_controller_no_body(
    client: FlaskClient,
    app: FlaskApp,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Requests without a body are rejected (`400`), also by the controller.

    Connexion rejects them first; the controller passes no task then.
    """
    response = client.post(f"{BASE_PATH}/tasks")
    assert response.status_code == 400
    assert not relayed(backend)
    assert mongo_client[DB]["tasks"].count_documents({}) == 0
    with (
        app.app.test_request_context(f"{BASE_PATH}/tasks", method="POST"),
        pytest.raises(BadRequest, match="body is missing"),
    ):
        server.CreateTask()


def test_create_task_body_unchanged(
    app: FlaskApp, backend: type[FakeBackend], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The task of the request is not changed, e.g., by the sanitation."""
    monkeypatch.setattr(task_runs, "get_owner", lambda: USER)
    task = deepcopy(TASK_CREDENTIALS)
    with app.app.test_request_context():
        get_custom_config(CustomConfig).controllers.post_task.url_credentials = "strip"
        inbound = make_inbound(task)
        task_runs.TaskRuns().create_task(
            task=task,
            collection=f"{BASE_PATH}/tasks",
            inbound=inbound,
            principal=Principal(subject=USER),
        )
    assert task == TASK_CREDENTIALS
    assert inbound.payload == TASK_CREDENTIALS


def test_invalid_view(app: FlaskApp) -> None:
    """Invalid views are rejected (connexion rejects them first)."""
    with app.app.app_context(), pytest.raises(BadRequest):
        task_runs.TaskRuns()._set_projection(view="ALL")


def test_task_id_taken(
    app: FlaskApp,
    monkeypatch: pytest.MonkeyPatch,
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Task identifiers are generated until one is unused, or attempts run out."""
    with app.app.test_request_context():
        runs = task_runs.TaskRuns()
        attempts = runs.custom_config.controllers.post_task.db.insert_attempts
        inserted: list[str] = []

        def insert_one(document: dict[str, Any]) -> None:
            """Insert the document; all but the last attempt fail."""
            inserted.append(document["task"]["id"])
            if len(inserted) < attempts:
                raise DuplicateKeyError("taken")

        def insert_none(document: dict[str, Any]) -> None:
            """Fail to insert the document."""
            raise DuplicateKeyError("taken")

        monkeypatch.setattr(runs.db_client, "insert_one", insert_one)
        task_id, _ = runs._write_doc_to_db(
            document=DbDocument(), owner=USER, collection=f"{BASE_PATH}/tasks"
        )
        assert inserted[-1] == task_id
        assert len(inserted) == attempts
        # only the stored task keeps its owner
        rules = mongo_client[DB]["policy_rules"].find({"ptype": "g2"})
        assert sorted(rule["v2"] for rule in rules) == [
            f"{BASE_PATH}/tasks/{task_id}",
            f"{BASE_PATH}/tasks/{task_id}:cancel",
        ]
        monkeypatch.setattr(runs.db_client, "insert_one", insert_none)
        with pytest.raises(DuplicateKeyError, match="unused task identifier"):
            runs._write_doc_to_db(
                document=DbDocument(), owner=USER, collection=f"{BASE_PATH}/tasks"
            )


@pytest.mark.parametrize("other_owner", [OTHER_USER, USER])
def test_task_id_taken_concurrently(
    app: FlaskApp,
    monkeypatch: pytest.MonkeyPatch,
    mongo_client: MongoClient[dict[str, Any]],
    other_owner: str,
) -> None:
    """Tasks are not stored under identifiers stored concurrently (#248).

    Another request stores a task with the same identifier after the
    identifier was checked: the unique index rejects the task, which gets
    another identifier. Its owner never gets a role on the first
    identifier, also not while the task is stored.
    """
    ids = iter(["TAKEN1", "UNUSED"])
    monkeypatch.setattr(task_runs, "generate_id", lambda **kwargs: next(ids))
    tasks = mongo_client[DB]["tasks"]
    rules = mongo_client[DB]["policy_rules"]
    resources = {
        task: [f"{BASE_PATH}/tasks/{task}", f"{BASE_PATH}/tasks/{task}:cancel"]
        for task in ("TAKEN1", "UNUSED")
    }
    owners_at_insert: list[list[str]] = []

    with app.app.test_request_context():
        runs = task_runs.TaskRuns()
        insert_one = runs.db_client.insert_one

        def insert_one_raced(document: dict[str, Any]) -> Any:
            """Store another task with the identifier first, then the task.

            Args:
                document: Document to insert.

            Returns:
                Result of the insert.
            """
            task_id = document["task"]["id"]
            if task_id == "TAKEN1":
                insert_one(
                    {"task": {"id": task_id}, "user_id": other_owner, "worker_id": "w"}
                )
                ownership.add_task_owner(
                    collection=f"{BASE_PATH}/tasks", task_id=task_id, owner=other_owner
                )
            query = {"ptype": "g2", "v2": resources[task_id][0]}
            owners_at_insert.append([rule["v0"] for rule in rules.find(query)])
            return insert_one(document)

        monkeypatch.setattr(runs.db_client, "insert_one", insert_one_raced)
        task_id, _ = runs._write_doc_to_db(
            document=DbDocument(user_id=USER),
            owner=USER,
            collection=f"{BASE_PATH}/tasks",
        )
    assert task_id == "UNUSED"
    assert owners_at_insert == [[f"user:{other_owner}"], []]
    assert sorted(
        (document["task"]["id"], document["user_id"]) for document in tasks.find()
    ) == [("TAKEN1", other_owner), ("UNUSED", USER)]
    assert sorted(
        (rule["v0"], rule["v2"]) for rule in rules.find({"ptype": "g2"})
    ) == sorted(
        (f"user:{owner}", resource)
        for owner, task in [(other_owner, "TAKEN1"), (USER, "UNUSED")]
        for resource in resources[task]
    )


def test_forward_stored_no_logs(app: FlaskApp) -> None:
    """Forwards of tasks without logs can't be stored."""
    connector = SimpleNamespace(
        upsert_fields_in_root_object=lambda **kwargs: DbDocument()
    )
    with app.app.app_context(), pytest.raises(ValueError, match="has no logs"):
        task_runs.TaskRuns()._update_doc_in_db(
            db_connector=connector,  # type: ignore[arg-type]
            tes_url=BACKENDS[0],
            remote_task_id="remote-1",
            tes_version="1.1",
        )


def test_forward_state_changed(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """States of the backend don't replace states set in the meantime.

    E.g., of a request that canceled the task after it was stored with its
    backend, while its state was got.

    Args:
        client: Client of the app.
        backend: Fake backends.
        mongo_client: Client of the database.
        monkeypatch: Pytest fixture.
    """

    def get_task(self: FakeBackend, task_id: str, **kwargs: Any) -> tes.Task:
        """Serve the task as queued, after it was canceled meanwhile."""
        (document,) = mongo_client[DB]["tasks"].find()
        assert document["tes_endpoint"]["task_id"] == task_id
        set_state(mongo_client, document["task"]["id"], "CANCELED")
        return tes.Task(id=task_id, state="QUEUED")

    monkeypatch.setattr(backend, "get_task", get_task)
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    assert response.status_code == 200
    document = stored(mongo_client, response.get_json()["id"])
    assert document["task"]["state"] == "CANCELED"


def test_forward_state_changed_while_stored(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Storing forwarded tasks doesn't replace states set in the meantime.

    E.g., of a request that canceled the task after its backend was stored,
    before its logs were.

    Args:
        client: Client of the app.
        backend: Fake backends.
        mongo_client: Client of the database.
        monkeypatch: Pytest fixture.
    """
    upsert = DbDocumentConnector.upsert_fields_in_root_object

    def upsert_and_cancel(
        self: DbDocumentConnector, root: str, **kwargs: Any
    ) -> DbDocument:
        """Cancel the task after its backend was stored."""
        document = upsert(self, root, **kwargs)
        if root == "tes_endpoint":
            set_state(mongo_client, str(document.task.id), "CANCELED")
        return document

    monkeypatch.setattr(
        DbDocumentConnector, "upsert_fields_in_root_object", upsert_and_cancel
    )
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    assert response.status_code == 200
    document = stored(mongo_client, response.get_json()["id"])
    assert document["task"]["state"] == "CANCELED"


def test_task_not_stored(
    app: FlaskApp,
    monkeypatch: pytest.MonkeyPatch,
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """The owner is revoked if the task can't be stored."""

    def insert_one(document: dict[str, Any]) -> None:
        """Fail to insert the document.

        Raises:
            pymongo.errors.PyMongoError: Always.
        """
        raise PyMongoError("unavailable")

    with app.app.test_request_context():
        runs = task_runs.TaskRuns()
        monkeypatch.setattr(runs.db_client, "insert_one", insert_one)
        with pytest.raises(PyMongoError, match="unavailable"):
            runs._write_doc_to_db(
                document=DbDocument(), owner=USER, collection=f"{BASE_PATH}/tasks"
            )
    assert mongo_client[DB]["policy_rules"].count_documents({"ptype": "g2"}) == 0


def test_task_owner_partly_granted(
    app: FlaskApp,
    monkeypatch: pytest.MonkeyPatch,
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Owner roles granted partly are revoked, and the task is not stored."""
    add_owner = ownership.add_owner
    granted: list[str] = []

    def add_owner_once(
        resource: str, subject: str, subject_type: Literal["user", "client"]
    ) -> None:
        """Grant the first owner role only.

        Args:
            resource: Resource of the role.
            subject: Owner.
            subject_type: Type of the owner.

        Raises:
            pymongo.errors.PyMongoError: For the second role.
        """
        if granted:
            raise PyMongoError("unavailable")
        granted.append(resource)
        add_owner(resource=resource, subject=subject, subject_type=subject_type)

    monkeypatch.setattr(ownership, "add_owner", add_owner_once)
    with app.app.test_request_context():
        runs = task_runs.TaskRuns()
        with pytest.raises(PyMongoError, match="unavailable"):
            runs._write_doc_to_db(
                document=DbDocument(), owner=USER, collection=f"{BASE_PATH}/tasks"
            )
    assert granted
    assert mongo_client[DB]["policy_rules"].count_documents({"ptype": "g2"}) == 0
    assert mongo_client[DB]["tasks"].count_documents({}) == 0


@pytest.mark.parametrize(
    ("keys", "values", "conditions"),
    [
        ([], [], None),
        (["a"], [], [{"$eq": [{"$type": "TAG"}, "string"]}]),
        (["a"], [""], [{"$eq": [{"$type": "TAG"}, "string"]}]),
        (["a"], ["$b"], [{"$eq": ["TAG", {"$literal": "$b"}]}]),
    ],
)
def test_tags_filter(
    keys: list[str], values: list[str], conditions: list[dict[str, Any]] | None
) -> None:
    """Tag filters are zipped, literal, and match any value without a value."""
    tag = {"$getField": {"field": {"$literal": "a"}, "input": "$task.tags"}}
    built = task_runs.tags_filter(keys, values)
    if conditions is None:
        assert built == {}
        return
    expected = str(conditions).replace("'TAG'", str(tag))
    assert str(built["$expr"]["$and"]) == expected


@pytest.mark.parametrize(
    "query",
    [
        {"tag_value": "a"},
        {"tag_key": ["a"], "tag_value": ["b", "c"]},
        {"tag_key": "a\x00"},
        {"tag_key": "a", "tag_value": "b\x00"},
        {"state": "NOT_A_STATE"},
    ],
)
def test_list_tasks_invalid_filters(client: FlaskClient, query: dict[str, Any]) -> None:
    """Invalid filters of task lists are rejected."""
    response = client.get(f"{BASE_PATH}/tasks", query_string=query)
    assert response.status_code == 400


def test_list_tasks_filters_literal(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tag filters reach the database as sent, with commas and empty values."""
    calls: list[tuple[list[str], list[str]]] = []

    def tags_filter(keys: list[str], values: list[str]) -> dict[str, Any]:
        """Record the arguments."""
        calls.append((keys, values))
        return {}

    monkeypatch.setattr(task_runs, "tags_filter", tags_filter)
    list_tasks(client, tag_key=["a,b", "c"], tag_value=["", "1,2"])
    assert calls == [(["a,b", "c"], ["", "1,2"])]


def test_list_tasks_state(
    client: FlaskClient, task_id: str, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """Tasks are filtered by their state."""
    assert list_tasks(client, state="QUEUED")["tasks"][0]["id"] == task_id
    assert list_tasks(client, state="RUNNING")["tasks"] == []
    set_state(mongo_client, task_id, "PREEMPTED")
    assert list_tasks(client, state="PREEMPTED")["tasks"][0]["id"] == task_id


@pytest.mark.skipif(
    not MONGODB_TEST_URI, reason="mongomock doesn't implement `$getField`"
)
@pytest.mark.parametrize(
    ("query", "names"),
    [
        ({"tag_key": "a"}, ["both", "only-a", "empty"]),
        ({"tag_key": "a", "tag_value": ""}, ["both", "only-a", "empty"]),
        ({"tag_key": "a", "tag_value": "1"}, ["both", "only-a"]),
        ({"tag_key": "a", "tag_value": "2"}, []),
        ({"tag_key": ["a", "b.c"], "tag_value": ["1", "2"]}, ["both"]),
        ({"tag_key": ["b.c", "a"], "tag_value": ["2"]}, ["both"]),
        ({"tag_key": "$a"}, ["dollar"]),
        ({"tag_key": "$a", "tag_value": "$a"}, ["dollar"]),
        ({"tag_key": "$a", "tag_value": "$task.name"}, []),
        ({"tag_key": "gateway.backend", "tag_value": "none"}, []),
    ],
)
def test_list_tasks_tags(
    client: FlaskClient,
    backend: type[FakeBackend],
    query: dict[str, Any],
    names: list[str],
) -> None:
    """Tags match as in the table of the specification, with literal keys."""
    tasks = {
        "both": {"a": "1", "b.c": "2"},
        "only-a": {"a": "1"},
        "empty": {"a": ""},
        "dollar": {"$a": "$a"},
        "no-tags": None,
    }
    for name, tags in tasks.items():
        task = {**TASK, "name": name, **({} if tags is None else {"tags": tags})}
        assert client.post(f"{BASE_PATH}/tasks", json=task).status_code == 200
    listed = list_tasks(client, view="BASIC", **query)["tasks"]
    assert sorted(task["name"] for task in listed) == sorted(names)


NEEDS_11 = {
    "executors": [{"image": "alpine", "command": ["true"], "ignore_error": True}]
}
PLAIN_11 = {
    "inputs": [{"url": "s3://b/a", "path": "/a", "streamable": True}],
    "outputs": [{"url": "s3://b/c", "path": "/c", "path_prefix": "/"}],
    "resources": {"backend_parameters": {"VmSize": "small"}},
    "executors": [{"image": "alpine", "command": ["true"], "ignore_error": False}],
}


def test_task_adapted_for_older_backend(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Backends of TES 1.0 get no fields of TES 1.1; proTES keeps them."""
    backend.versions[BACKENDS[0]] = "1.0"
    backend.versions[BACKENDS[1]] = "1.0"
    response = client.post(f"{BASE_PATH}/tasks", json=PLAIN_11)
    assert response.status_code == 200
    ((_, task),) = relayed(backend)
    body = task.as_dict()
    assert "ignore_error" not in body["executors"][0]
    assert "streamable" not in body["inputs"][0]
    assert body["inputs"][0]["type"] == "FILE"
    assert "path_prefix" not in body["outputs"][0]
    assert "resources" not in body or not body["resources"].get("backend_parameters")
    document = stored(mongo_client, response.get_json()["id"])
    assert document["tes_endpoint"]["tes_version"] == "1.0"
    assert document["task"]["inputs"][0]["streamable"] is True
    assert document["task"]["outputs"][0]["path_prefix"] == "/"


def test_task_unchanged_for_newer_backend(
    client: FlaskClient, backend: type[FakeBackend]
) -> None:
    """Backends of TES 1.1 get the fields of TES 1.1."""
    assert client.post(f"{BASE_PATH}/tasks", json=PLAIN_11).status_code == 200
    ((_, task),) = relayed(backend)
    assert task.executors[0].ignore_error is False
    assert task.inputs[0].streamable is True
    assert task.outputs[0].path_prefix == "/"
    assert task.resources.backend_parameters == {"VmSize": "small"}


def test_task_only_for_eligible_backends(
    client: FlaskClient, backend: type[FakeBackend]
) -> None:
    """Tasks that TES 1.0 can't express go to backends of TES 1.1 only."""
    backend.versions[BACKENDS[0]] = "1.0"
    for _ in range(5):
        assert client.post(f"{BASE_PATH}/tasks", json=NEEDS_11).status_code == 200
    assert {url for url, _ in relayed(backend)} == {BACKENDS[1]}


def test_task_no_eligible_backend(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Tasks that no backend can run are rejected, and not stored."""
    backend.versions[BACKENDS[0]] = "1.0"
    backend.versions[BACKENDS[1]] = "1.0"
    response = client.post(f"{BASE_PATH}/tasks", json=NEEDS_11)
    assert response.status_code == 400
    assert "/executors/0/ignore_error" in response.get_json()["detail"]
    assert not relayed(backend)
    assert mongo_client[DB]["tasks"].count_documents({}) == 0


def test_task_no_answer_from_backends(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clients can retry if backends didn't answer: `503`, not `400`."""

    def service_info(self: FakeBackend, auth: str | None = None) -> dict[str, Any]:
        """Fail as if the backend was down."""
        raise requests.ConnectionError("down")

    monkeypatch.setattr(backend, "service_info", service_info)
    response = client.post(f"{BASE_PATH}/tasks", json=NEEDS_11)
    assert response.status_code == 503
    assert not relayed(backend)
    assert mongo_client[DB]["tasks"].count_documents({}) == 0


def test_task_only_ineligible_backend_selected(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Clients that choose only backends that can't run a task get `400`.

    The task isn't stored, as for any pin that fails before it is relayed.
    """
    backend.versions[BACKENDS[0]] = "1.0"
    selection = '{"type": "allow", "backends": ["' + BACKENDS[0] + '"]}'
    response = client.post(
        f"{BASE_PATH}/tasks",
        json={**NEEDS_11, "tags": {"gateway.backends": selection}},
    )
    assert response.status_code == 400
    assert "ignore_error" in response.get_json()["detail"]
    assert not relayed(backend)
    assert mongo_client[DB]["tasks"].count_documents({}) == 0


def test_task_incompatible_after_forward_phase(
    app: FlaskApp, backend: type[FakeBackend]
) -> None:
    """Relaying refuses tasks that the version can't express, e.g., of plugins."""
    with pytest.raises(TaskIncompatible, match="ignore_error"):
        gateway.relayed_task(NEEDS_11, prefix="gateway.", version=TesVersion(1, 0))
    assert backends.forward_reason(TaskIncompatible("x")) == "incompatible"


def test_service_info_backend_parameters(
    client: FlaskClient, backend: type[FakeBackend]
) -> None:
    """The service info lists the parameters of the backends read so far."""
    assert (
        client.get(f"{BASE_PATH}/service-info").get_json()[
            "tesResources_backend_parameters"
        ]
        == []
    )
    assert client.post(f"{BASE_PATH}/tasks", json=NEEDS_11).status_code == 200
    assert client.get(f"{BASE_PATH}/service-info").get_json()[
        "tesResources_backend_parameters"
    ] == ["VmSize"]
