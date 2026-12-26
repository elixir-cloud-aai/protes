"""Tests of one TES instance per request for listed service clients (#638).

The service client `CLIENT` is listed (cf. :py:func:`single_overlay`), with
the tag `TAG` naming its tasks across retries; `OTHER_CLIENT` is not. TES
backends are faked (cf. :py:class:`tests.ga4gh.tes.conftest.FakeBackend`),
and tried in the order of `BACKENDS` (`foca.routing.ordered`).
"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from connexion import FlaskApp
from flask.testing import FlaskClient
from foca.plugins import Backend, Principal
from pydantic import ValidationError
from pymongo import MongoClient
from pymongo.errors import PyMongoError
import pytest
import yaml

from pro_tes.app import init_app
from pro_tes.config_models import SingleAttempt
from pro_tes.exceptions import BackendNotConfigured, BackendOutcomeUnknown
from pro_tes.ga4gh.tes import single_attempt, task_runs
from pro_tes.ga4gh.tes.single_attempt import (
    SKIP_COLLECTION,
    SKIP_TTL,
    SingleAttemptRun,
    skip_key,
)
from pro_tes.utils.db import TASK_DB
from tests.conftest import DB, ISSUER, make_headers
from tests.ga4gh.tes.conftest import (
    BACKENDS,
    BASE_PATH,
    TASK,
    FakeBackend,
    relayed,
    stored,
)
from tests.ga4gh.tes.test_service_clients import (
    CLIENT,
    OTHER_CLIENT,
    client_headers,
    service_overlay,
    use_overlay,
)

CONFIG = Path(__file__).parents[3] / "pro_tes" / "config.yaml"
# Tag that names the tasks of `CLIENT` across its retries
TAG = "engine_task_id"


def single_overlay(**setting: Any) -> dict[str, Any]:
    """Get a config overlay with the service clients, `CLIENT` listed.

    Args:
        **setting: Settings of `single_attempt` replacing those of the
            overlay.

    Returns:
        Config overlay.
    """
    return {
        **service_overlay(),
        "custom": {
            "controllers": {
                "post_task": {
                    "single_attempt": {
                        "clients": [{"issuer": ISSUER, "client_id": CLIENT}],
                        "task_tag": TAG,
                        **setting,
                    }
                }
            }
        },
    }


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, app_env: None) -> FlaskApp:
    """App with the service clients, `CLIENT` listed."""
    use_overlay(monkeypatch, tmp_path, single_overlay())
    return init_app()


@pytest.fixture
def service_client(app: FlaskApp) -> FlaskClient:
    """Test client of the app, without access token."""
    return app.app.test_client()


def post(
    client: FlaskClient,
    value: str | None = "task-1",
    client_id: str = CLIENT,
    headers: dict[str, str] | None = None,
) -> Any:
    """Create a task, as a service client.

    Args:
        client: Test client.
        value: Value of the tag `TAG`; none if `None`.
        client_id: Service client.
        headers: Request headers, instead of the client's.

    Returns:
        The response.
    """
    task = {**TASK, "tags": {TAG: value}} if value is not None else TASK
    return client.post(
        f"{BASE_PATH}/tasks",
        json=task,
        headers=client_headers(client_id) if headers is None else headers,
    )


def record(
    mongo_client: MongoClient[dict[str, Any]],
    value: str = "task-1",
    client_id: str = CLIENT,
) -> dict[str, Any] | None:
    """Get the record of the TES instances that refused a task."""
    return mongo_client[DB][SKIP_COLLECTION].find_one(
        {"_id": skip_key(ISSUER, client_id, TAG, value)}
    )


# Relaying


def test_refusal_no_failover(
    service_client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """A listed client's task whose first TES instance refuses gets `503`.

    No other TES instance sees it, the task is not kept, and the refusal is
    recorded.
    """
    backend.failing.add(BACKENDS[0])
    response = post(service_client)
    assert response.status_code == 503
    assert relayed(backend) == []
    assert [outbound.backend.id for outbound in backend.outbound] == [BACKENDS[0]]
    assert mongo_client[DB]["tasks"].count_documents({}) == 0
    document = record(mongo_client)
    assert document is not None
    assert document["refused"] == [BACKENDS[0]]
    assert "updated_at" in document


def test_retry_skips_refusing(
    service_client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """A retry of the same task skips the TES instance that refused it.

    The record is cleared once a TES instance accepted the task, and the
    provenance has the single attempt, and the single candidate.
    """
    backend.failing.add(BACKENDS[0])
    assert post(service_client).status_code == 503
    response = post(service_client)
    assert response.status_code == 200
    assert [url for url, _ in relayed(backend)] == [BACKENDS[1]]
    assert record(mongo_client) is None
    provenance = stored(mongo_client, response.get_json()["id"])["provenance"]
    assert [
        (attempt["backend"], attempt["outcome"]) for attempt in provenance["attempts"]
    ] == [(BACKENDS[1], "accepted")]
    assert provenance["route"]["candidates_out"] == [BACKENDS[1]]


def test_all_refused_starts_over(
    service_client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """When all TES instances refused the task, the next retry starts over."""
    backend.failing.update(BACKENDS)
    sent: list[str] = []
    for _ in range(3):
        assert post(service_client).status_code == 503
        sent.append(backend.outbound[-1].backend.id)
    assert sent == [BACKENDS[0], BACKENDS[1], BACKENDS[0]]
    document = record(mongo_client)
    assert document is not None
    assert document["refused"] == [BACKENDS[0]]
    # a recovered instance is tried again
    backend.failing.clear()
    assert post(service_client).status_code == 200
    assert [url for url, _ in relayed(backend)] == [BACKENDS[1]]
    assert record(mongo_client) is None


def test_not_sent_recorded(
    service_client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TES instances that the task could not be sent to are skipped, too.

    E.g., one that is no longer configured: recorded as not accepted.
    """
    client_for = task_runs.client_for

    def not_configured(backend: Backend, **kwargs: Any) -> Any:
        if backend.id == BACKENDS[0]:
            raise BackendNotConfigured("gone")
        return client_for(backend, **kwargs)

    monkeypatch.setattr(task_runs, "client_for", not_configured)
    assert post(service_client).status_code == 503
    assert relayed(backend) == []
    document = record(mongo_client)
    assert document is not None
    assert document["refused"] == [BACKENDS[0]]
    assert post(service_client).status_code == 200
    assert [url for url, _ in relayed(backend)] == [BACKENDS[1]]


def test_accepted_first(
    service_client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """A task accepted by its first TES instance leaves no record."""
    response = post(service_client)
    assert response.status_code == 200
    assert [url for url, _ in relayed(backend)] == [BACKENDS[0]]
    assert mongo_client[DB][SKIP_COLLECTION].count_documents({}) == 0
    provenance = stored(mongo_client, response.get_json()["id"])["provenance"]
    assert provenance["route"]["candidates_in"] == BACKENDS
    assert provenance["route"]["candidates_out"] == [BACKENDS[0]]
    assert len(provenance["attempts"]) == 1


def test_records_separate(
    service_client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Records are per task tag value: another task is not skipped."""
    backend.failing.add(BACKENDS[0])
    assert post(service_client, value="task-1").status_code == 503
    assert post(service_client, value="task-2").status_code == 503
    assert [outbound.backend.id for outbound in backend.outbound] == [
        BACKENDS[0],
        BACKENDS[0],
    ]
    assert mongo_client[DB][SKIP_COLLECTION].count_documents({}) == 2


def test_no_tag(
    service_client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Tasks without the tag go to one TES instance, without records."""
    backend.failing.add(BACKENDS[0])
    for _ in range(2):
        assert post(service_client, value=None).status_code == 503
    assert [outbound.backend.id for outbound in backend.outbound] == [
        BACKENDS[0],
        BACKENDS[0],
    ]
    assert mongo_client[DB][SKIP_COLLECTION].count_documents({}) == 0


@pytest.mark.parametrize(
    "client_id, user",
    [(OTHER_CLIENT, False), (CLIENT, True), (None, True)],
    ids=["unlisted client", "user token of the client", "user"],
)
def test_others_fail_over(
    service_client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    client_id: str | None,
    user: bool,
) -> None:
    """Tasks of other callers keep the failover, without records.

    Also tokens of users issued to the listed client: only its service
    tokens count.
    """
    backend.failing.add(BACKENDS[0])
    if user:
        headers = (
            make_headers(claims={"client_id": client_id})
            if client_id
            else make_headers()
        )
        response = post(service_client, headers=headers)
    else:
        response = post(service_client, client_id=str(client_id))
    assert response.status_code == 200, response.get_json()
    assert [outbound.backend.id for outbound in backend.outbound] == BACKENDS
    assert mongo_client[DB][SKIP_COLLECTION].count_documents({}) == 0


def test_outcome_unknown_not_recorded(
    service_client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A TES instance that may have accepted the task is not recorded."""

    def create_task(self: FakeBackend, task: Any) -> str:
        """Fail as if the response timed out."""
        raise BackendOutcomeUnknown("timed out")

    monkeypatch.setattr(backend, "create_task", create_task)
    response = post(service_client)
    assert response.status_code == 502
    assert mongo_client[DB][SKIP_COLLECTION].count_documents({}) == 0


# Records


class FailingCollection:
    """Collection whose operations all fail."""

    def __getattr__(self, name: str) -> Any:
        """Get an operation that fails."""

        def fail(*args: Any, **kwargs: Any) -> None:
            raise PyMongoError("down")

        return fail


def test_store_errors(
    service_client: FlaskClient,
    backend: type[FakeBackend],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Without the records, tasks still go to one TES instance only."""
    monkeypatch.setattr(
        single_attempt, "get_collection", lambda *args: FailingCollection()
    )
    backend.failing.add(BACKENDS[0])
    assert post(service_client).status_code == 503
    assert [outbound.backend.id for outbound in backend.outbound] == [BACKENDS[0]]
    backend.failing.clear()
    assert post(service_client).status_code == 200
    messages = [record.getMessage() for record in caplog.records]
    assert any("not read" in message for message in messages)
    assert any("not recorded" in message for message in messages)
    assert any("not deleted" in message for message in messages)


def test_invalid_record(mongo_client: MongoClient[dict[str, Any]]) -> None:
    """Records with other values skip nothing they don't name as strings."""
    collection = mongo_client[DB][SKIP_COLLECTION]
    collection.insert_many(
        [{"_id": "a", "refused": "x"}, {"_id": "b", "refused": [1, BACKENDS[1]]}]
    )
    assert SingleAttemptRun(collection=collection, key="a")._read_refused() == set()
    assert SingleAttemptRun(collection=collection, key="b")._read_refused() == {
        BACKENDS[1]
    }
    assert SingleAttemptRun(collection=collection, key="c")._read_refused() == set()


def test_no_key_no_record(mongo_client: MongoClient[dict[str, Any]]) -> None:
    """Without key, nothing is read or written."""
    collection = FailingCollection()
    handling = SingleAttemptRun(collection=collection, key=None)  # type: ignore[arg-type]
    assert handling._read_refused() == set()
    handling.clear()


def test_skip_key() -> None:
    """Keys differ for each of the values, also if they look alike."""
    keys = {
        skip_key("i", "c", "t", "v"),
        skip_key("i", "c", "t", "w"),
        skip_key("i", "d", "t", "v"),
        skip_key("j", "c", "t", "v"),
        skip_key("i", "c", "u", "v"),
        skip_key("i,c", "", "t", "v"),
        skip_key("i", "c", "t", "v", "user-1"),
        skip_key("i", "c", "t", "v", "user-2"),
    }
    assert len(keys) == 8
    assert all(len(key) == 64 for key in keys)


def test_choose_records_route() -> None:
    """The kept candidate is the run's route."""
    run: Any = SimpleNamespace(candidates_out=[])
    backends = [Backend(id=url, url=url) for url in BACKENDS]
    handling = SingleAttemptRun(collection=FailingCollection(), key=None)  # type: ignore[arg-type]
    assert handling.choose(run, backends) == backends[:1]
    assert run.candidates_out == BACKENDS[:1]


# Configuration


def test_collection_config() -> None:
    """The records expire an hour after the last refusal (TTL index)."""
    config = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    collections = config["db"]["dbs"][TASK_DB]["collections"]
    assert collections[SKIP_COLLECTION] == {
        "indexes": [
            {"keys": {"updated_at": 1}, "options": {"expireAfterSeconds": SKIP_TTL}}
        ]
    }
    assert config["custom"]["controllers"]["post_task"]["single_attempt"] == {
        "clients": [],
        "task_tag": None,
    }


def test_ttl_index(app: FlaskApp, mongo_client: MongoClient[dict[str, Any]]) -> None:
    """The app creates the TTL index of the records."""
    indexes = mongo_client[DB][SKIP_COLLECTION].index_information()
    (ttl,) = (index for index in indexes.values() if "expireAfterSeconds" in index)
    assert ttl["key"] == [("updated_at", 1)]
    assert ttl["expireAfterSeconds"] == SKIP_TTL


def test_default_off() -> None:
    """No client is listed by default."""
    config = SingleAttempt()
    assert config.clients == []
    assert config.task_tag is None
    assert not config.listed(ISSUER, CLIENT)


@pytest.mark.parametrize(
    "setting",
    [
        {"task_tag": ""},
        {"task_tag": "a\x00b"},
        {"clients": [{"issuer": ISSUER}]},
        {"clients": [{"issuer": "", "client_id": CLIENT}]},
        {"clients": [{"issuer": ISSUER, "client_id": CLIENT, "other": 1}]},
    ],
    ids=["empty tag", "null character", "no client ID", "empty issuer", "unknown"],
)
def test_invalid_setting(setting: dict[str, Any]) -> None:
    """Invalid settings are refused."""
    with pytest.raises(ValidationError):
        SingleAttempt.model_validate(setting)


@pytest.mark.parametrize(
    "clients",
    [
        [{"issuer": ISSUER, "client_id": "unknown"}],
        [{"issuer": "https://other.example.org/", "client_id": CLIENT}],
    ],
    ids=["no service client", "other issuer"],
)
def test_refused_unknown_client(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_env: None,
    clients: list[dict[str, str]],
) -> None:
    """The app refuses to start with listed clients that would never match."""
    use_overlay(monkeypatch, tmp_path, single_overlay(clients=clients))
    with pytest.raises(RuntimeError, match="no service client"):
        init_app()


@pytest.mark.parametrize("tag", [TAG, None])
def test_logged(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_env: None,
    capsys: pytest.CaptureFixture[str],
    tag: str | None,
) -> None:
    """The listed clients are logged on startup."""
    use_overlay(monkeypatch, tmp_path, single_overlay(task_tag=tag))
    init_app()
    lines = capsys.readouterr().err.splitlines()
    (line,) = (line for line in lines if "one TES instance per request" in line)
    assert f"{CLIENT} (issuer {ISSUER})" in line
    assert (f"tag '{TAG}'" if tag else "no `task_tag`") in line


def test_same_client_id_other_issuer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Listed clients match service clients by client ID and issuer together.

    Client IDs are unique per issuer only.
    """
    other = "https://other.example.org/"
    auth = SimpleNamespace(
        service_clients=[
            SimpleNamespace(client_id=CLIENT, issuer=ISSUER),
            SimpleNamespace(client_id=CLIENT, issuer=other),
        ]
    )
    monkeypatch.setattr(
        single_attempt,
        "get_config",
        lambda: SimpleNamespace(security=SimpleNamespace(auth=auth)),
    )
    for issuer in (ISSUER, other):
        setting = SingleAttempt.model_validate(
            {"clients": [{"issuer": issuer, "client_id": CLIENT}]}
        )
        monkeypatch.setattr(
            single_attempt,
            "get_custom_config",
            lambda model, setting=setting: SimpleNamespace(
                controllers=SimpleNamespace(
                    post_task=SimpleNamespace(single_attempt=setting)
                )
            ),
        )
        single_attempt.check_single_attempt()


def test_records_per_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tasks that a client names different users for never share records."""
    monkeypatch.setattr(single_attempt, "get_collection", lambda *args: None)
    config = SingleAttempt.model_validate(
        {"clients": [{"issuer": ISSUER, "client_id": CLIENT}], "task_tag": TAG}
    )
    keys = set()
    for user in (None, "user-1", "user-2"):
        principal = Principal(
            subject=CLIENT, subject_type="client", issuer=ISSUER, acting_for=user
        )
        handling = single_attempt.single_attempt_run(config, principal, {TAG: "task-1"})
        assert handling is not None
        keys.add(handling.key)
    assert len(keys) == 3
