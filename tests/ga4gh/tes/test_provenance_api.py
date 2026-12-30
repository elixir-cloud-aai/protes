"""Tests of serving the provenance of tasks (#322).

`GET /tasks/{id}/provenance` serves the provenance stored with a task, with
the plugin builds and pipelines that it refers to expanded, to the task's
owner only, not to admins (#568); tasks have the gateway tags of FOCA
(`gateway.*`) that summarize it (and replace `forwarded_to`, removed in
0.4.0, cf. #324).
"""

import json
from pathlib import Path
from typing import Any

from flask.testing import FlaskClient
from pymongo import MongoClient
import pytest
import tes
import yaml

from pro_tes import app as app_module
from pro_tes.app import init_app
from pro_tes.exceptions import BackendOutcomeUnknown
from pro_tes.ga4gh.tes import task_runs
from pro_tes.tasks.track_task_progress import _store_final
from pro_tes.utils.db import DbDocumentConnector
from tests.conftest import (
    ADMIN,
    ADMIN_USER,
    DB,
    OTHER_USER,
    OUTSIDER,
    USER,
    make_headers,
    reset_gateway,
    set_overlays,
)
from tests.ga4gh.tes.conftest import (
    BACKENDS,
    BASE_PATH,
    TASK,
    FakeBackend,
    relayed,
    stored,
)

BASE_CONFIG = Path(app_module.__file__).parent / "config.yaml"


def provenance_path(task_id: str) -> str:
    """Get the path of the provenance of a task.

    Args:
        task_id: Identifier of the task.

    Returns:
        The path.
    """
    return f"{BASE_PATH}/tasks/{task_id}/provenance"


def test_get_provenance(
    client: FlaskClient,
    task_id: str,
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Owners get the provenance, with its references expanded."""
    response = client.get(provenance_path(task_id))
    assert response.status_code == 200
    provenance = response.get_json()
    record = stored(mongo_client, task_id)["provenance"]
    assert provenance["request_id"] == record["request_id"]
    assert provenance["attempts"] == record["attempts"]
    assert (
        provenance["pipeline"]["resolved_hash"] == (record["pipeline"]["resolved_hash"])
    )
    assert provenance["pipeline"]["resolved"][0]["id"] == "route"
    assert set(provenance["builds"]) == set(provenance["plugins"])
    for key, build in provenance["builds"].items():
        assert "_id" not in build
        assert build["id"] == provenance["plugins"][key]


def test_head_provenance(client: FlaskClient, task_id: str) -> None:
    """Owners may send `HEAD` requests for the provenance."""
    assert client.head(provenance_path(task_id)).status_code == 200


@pytest.mark.parametrize("user", [OTHER_USER, OUTSIDER, ADMIN, ADMIN_USER])
@pytest.mark.parametrize("method", ["get", "head"])
def test_get_provenance_forbidden(
    client: FlaskClient, task_id: str, user: str, method: str
) -> None:
    """Everyone but the owner gets `403`, admins included (#568).

    The same response as `GET /tasks/{id}` gives them.
    """
    headers = make_headers(user)
    response = getattr(client, method)(provenance_path(task_id), headers=headers)
    assert response.status_code == 403
    task = client.get(f"{BASE_PATH}/tasks/{task_id}", headers=headers)
    assert task.status_code == 403


@pytest.mark.parametrize("user", [USER, OTHER_USER, ADMIN, ADMIN_USER])
def test_get_provenance_unknown(client: FlaskClient, user: str) -> None:
    """Unknown tasks give `403` to everyone, admins included.

    So that responses don't tell which tasks exist, as for `GET /tasks/{id}`.
    """
    path = provenance_path("NOTASK")
    assert client.get(path, headers=make_headers(user)).status_code == 403


def test_get_provenance_no_token(anonymous_client: FlaskClient, task_id: str) -> None:
    """Requests without an access token get `401`."""
    assert anonymous_client.get(provenance_path(task_id)).status_code == 401


def test_get_provenance_none(
    client: FlaskClient, task_id: str, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """Tasks without provenance (created by earlier versions) give `404`."""
    mongo_client[DB]["tasks"].update_one(
        {"task.id": task_id}, {"$unset": {"provenance": ""}}
    )
    response = client.get(provenance_path(task_id))
    assert response.status_code == 404
    assert response.get_json()["detail"] == "No provenance was recorded for the task."


def test_get_provenance_inline(
    client: FlaskClient, task_id: str, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """Records that kept their builds and pipeline are served as they are.

    References that can't be resolved are left out.
    """
    tasks = mongo_client[DB]["tasks"]
    record = stored(mongo_client, task_id)["provenance"]
    record["pipeline"]["resolved"] = [{"id": "inline"}]
    record["builds"] = {"sha256:kept": {"id": "kept"}}
    record["plugins"]["sha256:missing"] = "missing"
    tasks.update_one({"task.id": task_id}, {"$set": {"provenance": record}})
    provenance = client.get(provenance_path(task_id)).get_json()
    assert provenance["pipeline"]["resolved"] == [{"id": "inline"}]
    assert provenance["builds"]["sha256:kept"] == {"id": "kept"}
    assert "sha256:missing" not in provenance["builds"]
    assert set(provenance["builds"]) == (
        set(record["plugins"]) - {"sha256:missing"}
    ) | {"sha256:kept"}


def test_get_provenance_no_pipeline(
    client: FlaskClient, task_id: str, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """Records whose pipeline isn't stored (or has no hash) are served as is."""
    mongo_client[DB]["pipelines"].delete_many({})
    provenance = client.get(provenance_path(task_id)).get_json()
    assert "resolved" not in provenance["pipeline"]


def test_gateway_tags(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Tasks have FOCA's gateway tags; the relayed task has none.

    The client's tags are kept.
    """
    task = {**TASK, "tags": {"project": "x"}}
    response = client.post(f"{BASE_PATH}/tasks", json=task)
    assert response.status_code == 200
    task_id = response.get_json()["id"]
    tags = stored(mongo_client, task_id)["task"]["tags"]
    record = stored(mongo_client, task_id)["provenance"]
    assert tags["project"] == "x"
    assert tags["gateway.pipeline_source"] == "default"
    assert tags["gateway.pipeline_hash"] == record["pipeline"]["resolved_hash"]
    assert tags["gateway.plugins"].startswith("foca.routing.ordered@")
    assert tags["gateway.provenance"] == provenance_path(task_id)
    assert tags["gateway.backend"] == BACKENDS[0]
    assert tags["gateway.backend_task_id"] == "remote-1"
    assert tags["gateway.forwarded_at"] == record["attempts"][0]["started_at"]
    assert tags["gateway.attempts"] == "1"
    assert json.loads(tags["gateway.route"]) == [
        {"url": BACKENDS[0], "outcome": "accepted"}
    ]
    ((_, relayed_task),) = relayed(backend)
    assert relayed_task.tags == {"project": "x"}
    for view in ("BASIC", "FULL"):
        served = client.get(f"{BASE_PATH}/tasks/{task_id}?view={view}").get_json()
        assert served["tags"] == tags


def test_gateway_tags_failover(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """The route lists the attempts, also of backends that didn't accept."""
    backend.failing.add(BACKENDS[0])
    task_id = client.post(f"{BASE_PATH}/tasks", json=TASK).get_json()["id"]
    tags = stored(mongo_client, task_id)["task"]["tags"]
    assert tags["gateway.attempts"] == "2"
    assert tags["gateway.backend"] == BACKENDS[1]
    route = json.loads(tags["gateway.route"])
    assert [entry["outcome"] for entry in route] == ["not_accepted", "accepted"]


def test_gateway_tags_outcome_unknown(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tasks that a backend may have accepted have its URL, no remote ID."""

    def create_task(self: FakeBackend, task: tes.Task) -> str:
        """Fail as if the response timed out."""
        raise BackendOutcomeUnknown("timed out")

    monkeypatch.setattr(backend, "create_task", create_task)
    assert client.post(f"{BASE_PATH}/tasks", json=TASK).status_code == 502
    (document,) = mongo_client[DB]["tasks"].find()
    tags = document["task"]["tags"]
    assert tags["gateway.backend"] == BACKENDS[0]
    assert "gateway.backend_task_id" not in tags
    assert json.loads(tags["gateway.route"])[0]["outcome"] == "unknown"


def test_gateway_tags_tracked(
    client: FlaskClient,
    task_id: str,
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tracking of a task keeps its gateway tags when it stores the task.

    Also tags written after the tracking read the task (e.g., the routing
    tags of a task that a resumed poll found finished while it was created).
    """
    document = stored(mongo_client, task_id)
    connector = DbDocumentConnector(
        collection=mongo_client[DB]["tasks"], worker_id=document["worker_id"]
    )
    read = connector.get_document()
    tags = {**document["task"]["tags"], "gateway.attempts": "9"}
    mongo_client[DB]["tasks"].update_one(
        {"task.id": task_id}, {"$set": {"task.tags": tags}}
    )
    monkeypatch.setattr(connector, "get_document", lambda: read)
    response = tes.Task(
        id="remote-1",
        state="COMPLETE",
        executors=[],
        logs=[tes.TaskLog(logs=[], outputs=[])],
    )
    _store_final(
        db_client=connector,
        worker_id=document["worker_id"],
        response=response,
        full=True,
    )
    document = stored(mongo_client, task_id)
    assert document["task"]["state"] == "COMPLETE"
    assert document["task"]["tags"] == tags


def test_admins_provenance_not_configured() -> None:
    """The base config gives admins no rule for the provenance (#568)."""
    config = yaml.safe_load(BASE_CONFIG.read_text(encoding="utf-8"))
    policies = config["security"]["access_control"]["policies"]
    assert "admins-get-provenance" not in policies
    provenance_rules = [
        rule for rule in policies.values() if rule[2].endswith("/provenance")
    ]
    assert provenance_rules == [
        ["p", "owner", "/ga4gh/tes/v1/tasks/:id/provenance", "(GET)|(HEAD)"]
    ]


def _app_with_policies(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    policies: dict[str, Any],
    **access_control: Any,
) -> FlaskClient:
    """Start the app with an overlay of access control rules.

    Args:
        monkeypatch: Pytest's monkeypatch fixture.
        tmp_path: Directory for the overlay.
        policies: Rules of the overlay, by name.
        **access_control: Other settings of `security.access_control`.

    Returns:
        A test client of the app, with the token of the default user.
    """
    overlay = tmp_path / "policies.yaml"
    overlay.write_text(
        yaml.safe_dump(
            {"security": {"access_control": {"policies": policies, **access_control}}}
        ),
        encoding="utf-8",
    )
    set_overlays(monkeypatch, overlay)
    reset_gateway()
    client = init_app().app.test_client()
    client.environ_base["HTTP_AUTHORIZATION"] = make_headers()["Authorization"]
    return client


# The rule of earlier versions that gave admins the provenance; under another
# name, as proTES refuses the removed name (#577)
OLD_RULE = {
    "legacy-admins-provenance": [
        "p",
        "admin",
        "/ga4gh/tes/v1/tasks/:id/provenance",
        "(GET)|(HEAD)",
    ]
}


def test_admins_provenance_upgrade(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_env: None,
    backend: type[FakeBackend],
) -> None:
    """The stored rule of earlier versions stops applying on upgrade (#568).

    An app with the former rule (as stored by 0.8.0, without revision) lets
    admins read the provenance; the app started next without it replaces
    the stored rules, so that admins get `403`. The fixtures started an app
    of this version already, so the first app forces its rules
    (`policies_force`), as if 0.8.0 had stored them.
    """
    client = _app_with_policies(
        monkeypatch, tmp_path, OLD_RULE, policies_revision=None, policies_force=True
    )
    task_id = client.post(f"{BASE_PATH}/tasks", json=TASK).get_json()["id"]
    path = provenance_path(task_id)
    assert client.get(path, headers=make_headers(ADMIN)).status_code == 200
    client = _app_with_policies(monkeypatch, tmp_path, {})
    assert client.get(path).status_code == 200
    assert client.get(path, headers=make_headers(ADMIN)).status_code == 403


def test_old_instance_restart_keeps_rules(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_env: None,
    backend: type[FakeBackend],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Instances of earlier versions that restart don't restore their rules.

    During a rolling upgrade, an instance of 0.8.0 (rules without revision)
    that (re)starts after one of this version keeps the stored rules, which
    have a revision (`policies_revision`), with a warning; all instances
    keep enforcing them (#577). A rollback sets `policies_force`.
    """
    client = _app_with_policies(monkeypatch, tmp_path, {})
    task_id = client.post(f"{BASE_PATH}/tasks", json=TASK).get_json()["id"]
    path = provenance_path(task_id)
    old = _app_with_policies(monkeypatch, tmp_path, OLD_RULE, policies_revision=None)
    assert "Configured policy rules not replaced" in capsys.readouterr().err
    for app_client in (client, old):
        assert app_client.get(path, headers=make_headers(ADMIN)).status_code == 403
        assert app_client.get(path).status_code == 200
    rollback = _app_with_policies(
        monkeypatch, tmp_path, OLD_RULE, policies_revision=None, policies_force=True
    )
    for app_client in (client, rollback):
        assert app_client.get(path, headers=make_headers(ADMIN)).status_code == 200


@pytest.mark.parametrize(
    "suffix", ["/provenance/", "//provenance", "%2Fprovenance", "/PROVENANCE"]
)
def test_get_provenance_path_variants(
    client: FlaskClient, task_id: str, suffix: str
) -> None:
    """Variants of the provenance path never give admins the provenance.

    Redirects (e.g., of double slashes) are followed.
    """
    path = f"{BASE_PATH}/tasks/{task_id}{suffix}"
    response = client.get(path, headers=make_headers(ADMIN), follow_redirects=True)
    assert response.status_code in {403, 404}


def test_admins_provenance_removed_null(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_env: None,
) -> None:
    """Overlays removing the former rule `admins-get-provenance` stop the start.

    The rule is no longer in the base config, and FOCA refuses to remove
    unknown rules (see the upgrade notes).
    """
    with pytest.raises(ValueError, match="admins-get-provenance"):
        _app_with_policies(monkeypatch, tmp_path, {"admins-get-provenance": None})


def test_gateway_tags_not_built(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tasks are created if their creation tags can't be built."""

    def creation_tags(*args: Any, **kwargs: Any) -> dict[str, str]:
        """Fail to build the tags."""
        raise RuntimeError("not built")

    monkeypatch.setattr(task_runs, "creation_tags", creation_tags)
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    assert response.status_code == 200
    tags = stored(mongo_client, response.get_json()["id"])["task"]["tags"]
    assert "gateway.pipeline_source" not in tags
    assert tags["gateway.backend"] == BACKENDS[0]


def test_routing_tags_not_built(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The attempts are stored if the routing tags can't be built."""

    def routing_tags(*args: Any, **kwargs: Any) -> dict[str, str]:
        """Fail to build the tags."""
        raise RuntimeError("not built")

    monkeypatch.setattr(task_runs, "routing_tags", routing_tags)
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    assert response.status_code == 200
    document = stored(mongo_client, response.get_json()["id"])
    assert "gateway.backend" not in document["task"]["tags"]
    assert "gateway.pipeline_source" in document["task"]["tags"]
    (attempt,) = document["provenance"]["attempts"]
    assert attempt["backend"] == BACKENDS[0]
