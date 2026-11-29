"""Tests of authentication and access control of the TES API."""

from pathlib import Path
from typing import Any

from connexion import FlaskApp
from cryptography.hazmat.primitives.asymmetric import rsa
from flask.testing import FlaskClient
from foca.plugins import Principal
from pymongo import MongoClient
import pytest
import yaml

from pro_tes.app import init_app
from pro_tes.exceptions import Unauthorized
from pro_tes.ga4gh.tes import ownership, task_runs
from tests.conftest import (
    ADMIN,
    ADMIN_USER,
    DB,
    ISSUER,
    OTHER_USER,
    OUTSIDER,
    PERMISSIONS_API_OVERLAY,
    USER,
    make_headers,
    reset_gateway,
    set_overlays,
    subject,
)
from tests.ga4gh.tes.conftest import (
    BACKENDS,
    BASE_PATH,
    TASK,
    FakeBackend,
    make_inbound,
    stored,
)


def task_item_operations(task_id: str) -> list[tuple[str, str]]:
    """Get the operations on a task (reading and canceling it).

    Args:
        task_id: Identifier of the task.

    Returns:
        Method and path of each operation.
    """
    return [
        ("GET", f"{BASE_PATH}/tasks/{task_id}"),
        ("POST", f"{BASE_PATH}/tasks/{task_id}:cancel"),
    ]


def task_operations(task_id: str) -> list[tuple[str, str]]:
    """Get the operations on tasks, with the path of a task.

    Args:
        task_id: Identifier of the task.

    Returns:
        Method and path of each operation: creating and listing tasks, and
        those of :py:func:`task_item_operations`.
    """
    return [
        ("POST", f"{BASE_PATH}/tasks"),
        ("GET", f"{BASE_PATH}/tasks"),
        *task_item_operations(task_id),
    ]


def body(method: str, path: str) -> dict[str, Any] | None:
    """Get the request body of an operation on tasks.

    Args:
        method: HTTP method.
        path: Request path.

    Returns:
        A task for `POST /tasks`, else none.
    """
    return TASK if (method, path) == ("POST", f"{BASE_PATH}/tasks") else None


def create_task(client: FlaskClient, user: str) -> str:
    """Create a task as a user.

    Args:
        client: Test client.
        user: User creating the task.

    Returns:
        Identifier of the task.
    """
    response = client.post(f"{BASE_PATH}/tasks", json=TASK, headers=make_headers(user))
    assert response.status_code == 200
    return str(response.get_json()["id"])


def mark_rules_changed(client: FlaskClient) -> None:
    """Apply rules changed in the database directly, as operators do.

    FOCA's enforcer is kept up to date with the changes recorded by its
    adapter only, so changes in the database directly need `mark_changed()`
    (or a restart).

    Args:
        client: Test client of the app.
    """
    client.application.config["casbin_adapter"].mark_changed()


def list_ids(client: FlaskClient, user: str) -> list[str]:
    """List the identifiers of the tasks a user sees.

    Args:
        client: Test client.
        user: User listing the tasks.

    Returns:
        Identifiers of the listed tasks, newest first.
    """
    response = client.get(f"{BASE_PATH}/tasks", headers=make_headers(user))
    assert response.status_code == 200
    return [task["id"] for task in response.get_json()["tasks"]]


@pytest.mark.usefixtures("backend")
def test_allowed(client: FlaskClient, task_id: str) -> None:
    """Users may create tasks, and list, read and cancel their own."""
    for method, path in task_operations(task_id):
        response = client.open(path, method=method, json=body(method, path))
        assert response.status_code == 200, (method, path)


@pytest.mark.parametrize("user", [OUTSIDER, ADMIN])
def test_forbidden(client: FlaskClient, task_id: str, user: str) -> None:
    """Users without the role `user`, also admins, can't create tasks (`403`).

    Nor read or cancel those of others. Errors are problem details. Listing
    is allowed, but shows only their own tasks (none here).
    """
    listing = ("GET", f"{BASE_PATH}/tasks")
    for method, path in [op for op in task_operations(task_id) if op != listing]:
        response = client.open(
            path, method=method, json=body(method, path), headers=make_headers(user)
        )
        assert response.status_code == 403, (method, path)
        assert response.get_json()["status"] == 403
    assert list_ids(client, user) == []


@pytest.mark.parametrize("user", [OTHER_USER, ADMIN_USER])
def test_forbidden_others(client: FlaskClient, task_id: str, user: str) -> None:
    """Only owners may read and cancel tasks; other users get `403`.

    Also admins, so that nobody but the owner sees a task's inputs and logs.
    """
    assert task_id not in list_ids(client, user)
    for method, path in task_item_operations(task_id):
        response = client.open(path, method=method, headers=make_headers(user))
        assert response.status_code == 403, (method, path)
        assert response.get_json()["status"] == 403


def test_owner_without_role(
    client: FlaskClient, task_id: str, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """Owners keep access to their tasks without the role `user`.

    They read, cancel and list them (as former members, whose group was
    revoked), but can't create tasks.
    """
    # the owner roles are given to a user without role (as for an owner who
    # left the groups with the role `user`)
    rules = mongo_client[DB]["policy_rules"]
    rules.update_many({"ptype": "g2"}, {"$set": {"v0": f"user:{subject(OUTSIDER)}"}})
    mark_rules_changed(client)
    headers = make_headers(OUTSIDER)
    for method, path in task_item_operations(task_id):
        response = client.open(path, method=method, headers=headers)
        assert response.status_code == 200, (method, path)
    assert list_ids(client, OUTSIDER) == [task_id]
    response = client.post(f"{BASE_PATH}/tasks", json=TASK, headers=headers)
    assert response.status_code == 403


def test_operator_grants_owner(
    client: FlaskClient, task_id: str, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """Operators make users owners in the database, as the docs describe.

    For tasks without owner; the permissions API is off (cf.
    `docs/operations.md`).
    """
    rules = mongo_client[DB]["policy_rules"]
    rules.insert_many(
        [
            {
                "ptype": "g2",
                "v0": f"user:{subject(OTHER_USER)}",
                "v1": "owner",
                "v2": resource,
            }
            for resource in (
                f"{BASE_PATH}/tasks/{task_id}",
                f"{BASE_PATH}/tasks/{task_id}:cancel",
            )
        ]
    )
    mark_rules_changed(client)
    assert list_ids(client, OTHER_USER) == [task_id]
    for method, path in task_item_operations(task_id):
        response = client.open(path, method=method, headers=make_headers(OTHER_USER))
        assert response.status_code == 200, (method, path)


@pytest.mark.usefixtures("backend")
def test_task_id_reused(
    client: FlaskClient,
    monkeypatch: pytest.MonkeyPatch,
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Identifiers of stored tasks, or with owners left, are not used again.

    So that users don't get access to the tasks of others with the same
    identifier.
    """
    ids = iter(["SAMEID", "SAMEID", "OTHER1", "SAMEID", "OTHER2"])
    monkeypatch.setattr(task_runs, "generate_id", lambda **kwargs: next(ids))
    assert create_task(client, USER) == "SAMEID"
    assert create_task(client, OTHER_USER) == "OTHER1"
    # owners are left after deleting the task
    mongo_client[DB]["tasks"].delete_one({"task.id": "SAMEID"})
    assert create_task(client, OTHER_USER) == "OTHER2"
    assert list_ids(client, OTHER_USER) == ["OTHER2", "OTHER1"]


@pytest.mark.usefixtures("backend")
@pytest.mark.parametrize("suffix", ["", ":cancel"])
@pytest.mark.parametrize("subject", [f"user:{USER}", "group:team", "user"])
def test_task_id_roles_left(
    client: FlaskClient,
    monkeypatch: pytest.MonkeyPatch,
    mongo_client: MongoClient[dict[str, Any]],
    suffix: str,
    subject: str,
) -> None:
    """Identifiers with any role left, of any subject, are not used again.

    Also roles only on the cancellation, and roles of roles (e.g., `user`).
    """
    mongo_client[DB]["policy_rules"].insert_one(
        {
            "ptype": "g2",
            "v0": subject,
            "v1": "owner",
            "v2": f"{BASE_PATH}/tasks/SAMEID{suffix}",
        }
    )
    ids = iter(["SAMEID", "OTHER1"])
    monkeypatch.setattr(task_runs, "generate_id", lambda **kwargs: next(ids))
    assert create_task(client, OTHER_USER) == "OTHER1"


@pytest.mark.usefixtures("backend")
def test_own_tasks(client: FlaskClient) -> None:
    """Users, also admins, list only their own tasks."""
    alice = [create_task(client, USER) for _ in range(2)]
    bob = create_task(client, OTHER_USER)
    carol = create_task(client, ADMIN_USER)
    assert list_ids(client, USER) == alice[::-1]
    assert list_ids(client, OTHER_USER) == [bob]
    assert list_ids(client, ADMIN_USER) == [carol]
    response = client.get(f"{BASE_PATH}/tasks/{carol}", headers=make_headers(USER))
    assert response.status_code == 403


@pytest.mark.usefixtures("backend")
def test_own_tasks_pages(client: FlaskClient) -> None:
    """Pages hold only the tasks of the user."""
    alice = [create_task(client, USER) for _ in range(3)]
    create_task(client, OTHER_USER)
    response = client.get(f"{BASE_PATH}/tasks", query_string={"page_size": 2})
    first = response.get_json()
    assert [task["id"] for task in first["tasks"]] == alice[:0:-1]
    response = client.get(
        f"{BASE_PATH}/tasks",
        query_string={"page_size": 2, "page_token": first["next_page_token"]},
    )
    last = response.get_json()
    assert [task["id"] for task in last["tasks"]] == alice[:1]
    assert last["next_page_token"] == ""


def test_owner_stored(
    client: FlaskClient, task_id: str, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """The owner is stored with the task, and as roles on the task.

    The roles are on the task and on its cancellation, which is not a
    sub-path of the task.
    """
    assert stored(mongo_client, task_id)["user_id"] == subject(USER)
    rules = mongo_client[DB]["policy_rules"].find({"ptype": "g2"})
    assert sorted((rule["v0"], rule["v1"], rule["v2"]) for rule in rules) == [
        (f"user:{subject(USER)}", "owner", f"{BASE_PATH}/tasks/{task_id}"),
        (f"user:{subject(USER)}", "owner", f"{BASE_PATH}/tasks/{task_id}:cancel"),
    ]


def test_owner_stored_bare(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_env: None,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """With the issuer's `namespace: ""`, owners are stored bare.

    As before FOCA 0.23, so that single-issuer deployments keep the owners of
    their stored tasks (see the upgrade notes of 0.7.0).
    """
    overlay = tmp_path / "bare.yaml"
    overlay.write_text(
        yaml.safe_dump(
            {"security": {"auth": {"issuers": [{"issuer": ISSUER, "namespace": ""}]}}}
        ),
        encoding="utf-8",
    )
    set_overlays(monkeypatch, overlay)
    reset_gateway()
    client = init_app().app.test_client()
    response = client.post(f"{BASE_PATH}/tasks", json=TASK, headers=make_headers())
    assert response.status_code == 200
    task_id = response.get_json()["id"]
    assert stored(mongo_client, task_id)["user_id"] == USER
    rules = mongo_client[DB]["policy_rules"].find({"ptype": "g2"})
    assert {rule["v0"] for rule in rules} == {f"user:{USER}"}
    assert list_ids(client, USER) == [task_id]


def test_owner_failed_task(client: FlaskClient, backend: type[FakeBackend]) -> None:
    """Tasks that could not be forwarded are not kept, so users don't own them."""
    backend.failing.update(BACKENDS)
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    assert response.status_code == 503
    assert list_ids(client, USER) == []


def test_unknown_task(client: FlaskClient) -> None:
    """Unknown tasks are forbidden (`403`), as tasks of others are.

    So, responses don't tell which tasks exist.
    """
    for path in (f"{BASE_PATH}/tasks/UNKNWN", f"{BASE_PATH}/tasks/UNKNWN:cancel"):
        response = client.open(path, method="POST" if "cancel" in path else "GET")
        assert response.status_code == 403, path


@pytest.mark.parametrize("user", [USER, ADMIN_USER])
def test_tasks_without_owner(
    client: FlaskClient,
    task_id: str,
    mongo_client: MongoClient[dict[str, Any]],
    user: str,
) -> None:
    """Tasks without owner, e.g., of earlier versions, are visible to nobody.

    Also not to admins.
    """
    mongo_client[DB]["policy_rules"].delete_many({"ptype": "g2"})
    mark_rules_changed(client)
    tasks = mongo_client[DB]["tasks"]
    tasks.update_one({"task.id": task_id}, {"$unset": {"user_id": ""}})
    # as in the docs for operators
    assert [
        doc["task"]["id"] for doc in tasks.find({"user_id": {"$exists": False}})
    ] == [task_id]
    assert list_ids(client, user) == []
    for method, path in task_item_operations(task_id):
        response = client.open(path, method=method, headers=make_headers(user))
        assert response.status_code == 403, (method, path)


def test_purged_task(
    client: FlaskClient, task_id: str, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """Owners get `404` for tasks deleted from the database."""
    mongo_client[DB]["tasks"].delete_one({"task.id": task_id})
    assert list_ids(client, USER) == []
    for method, path in task_item_operations(task_id):
        response = client.open(path, method=method)
        assert response.status_code == 404, (method, path)
        assert response.get_json() == {
            "title": "Not found",
            "status": 404,
            "detail": "The requested task wasn't found.",
        }


def test_owner_unidentified(app: FlaskApp, monkeypatch: pytest.MonkeyPatch) -> None:
    """Tasks are not created if the user can't be identified (`401`)."""
    monkeypatch.setattr(ownership, "get_current_subject", lambda: None)
    with (
        app.app.test_request_context(),
        pytest.raises(Unauthorized, match="could not be identified"),
    ):
        task_runs.TaskRuns().create_task(
            task=TASK,
            collection="/tasks",
            inbound=make_inbound(TASK),
            principal=Principal(),
        )


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer invalid"},
        make_headers(
            key=rsa.generate_private_key(public_exponent=65537, key_size=2048)
        ),
        make_headers(issuer="https://other.example.org/oidc/"),
        make_headers(audience="other-client"),
        make_headers(typ="JWT"),
    ],
    ids=["no token", "malformed", "signature", "issuer", "audience", "ID token"],
)
def test_unauthorized(
    anonymous_client: FlaskClient,
    task_id: str,
    tracked: list[dict[str, Any]],
    headers: dict[str, str],
) -> None:
    """Requests without a valid token get `401`, with a Bearer challenge.

    Only access tokens (RFC 9068; not, e.g., ID tokens) of the trusted
    issuers, for the configured audiences, are valid; rejected tasks are not
    relayed.
    """
    tracked.clear()
    for method, path in task_operations(task_id):
        response = anonymous_client.open(
            path, method=method, json=body(method, path), headers=headers
        )
        assert response.status_code == 401, (method, path)
        assert response.get_json()["status"] == 401
        challenge = response.headers["WWW-Authenticate"]
        if headers:
            assert challenge.startswith('Bearer error="invalid_token"')
        else:
            assert challenge == "Bearer"
    assert not tracked


@pytest.mark.parametrize(
    "claims, status",
    [
        ({"client_id": "portal"}, 200),
        ({"azp": "portal"}, 200),
        ({"client_id": "other-portal"}, 401),
        ({}, 401),
    ],
    ids=["listed client", "listed party", "other client", "no client"],
)
def test_clients(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_env: None,
    claims: dict[str, Any],
    status: int,
) -> None:
    """With `security.auth.clients`, only tokens of these clients are valid.

    The client is the `client_id` claim, or the authorized party (`azp`).
    """
    overlay = tmp_path / "clients.yaml"
    overlay.write_text(
        yaml.safe_dump({"security": {"auth": {"clients": ["portal"]}}}),
        encoding="utf-8",
    )
    set_overlays(monkeypatch, overlay)
    reset_gateway()
    client = init_app().app.test_client()
    response = client.get(f"{BASE_PATH}/tasks", headers=make_headers(claims=claims))
    assert response.status_code == status


@pytest.mark.parametrize(
    "rule", ["admins-list-add-permissions", "admins-manage-permissions"]
)
def test_removed_rules_null(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, app_env: None, rule: str
) -> None:
    """Overlays that remove the rules of the permissions API stop the start.

    The rules are no longer in the base config, and FOCA refuses to remove
    unknown rules (see the upgrade notes).
    """
    overlay = tmp_path / "policies.yaml"
    overlay.write_text(
        yaml.safe_dump({"security": {"access_control": {"policies": {rule: None}}}}),
        encoding="utf-8",
    )
    set_overlays(monkeypatch, overlay)
    reset_gateway()
    with pytest.raises(ValueError, match=rule):
        init_app()


def test_named_policies(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_env: None,
    backend: type[FakeBackend],
) -> None:
    """Overlays change single policy rules by name.

    Here, owners may no longer get or cancel tasks, but users still create
    and list them.
    """
    overlay = tmp_path / "policies.yaml"
    overlay.write_text(
        yaml.safe_dump(
            {
                "security": {
                    "access_control": {"policies": {"owners-get-cancel-tasks": None}}
                }
            }
        ),
        encoding="utf-8",
    )
    set_overlays(monkeypatch, overlay)
    reset_gateway()
    client = init_app().app.test_client()
    client.environ_base["HTTP_AUTHORIZATION"] = make_headers()["Authorization"]
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    assert response.status_code == 200
    assert client.get(f"{BASE_PATH}/tasks").status_code == 200
    task_id = response.get_json()["id"]
    assert client.get(f"{BASE_PATH}/tasks/{task_id}").status_code == 403


@pytest.mark.usefixtures("backend")
def test_list_for_users_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_env: None,
) -> None:
    """The overlay of the docs keeps listing for the role `user` only.

    Callers without the role then get `403` on `GET /tasks`, users `200`.
    """
    overlay = tmp_path / "policies.yaml"
    overlay.write_text(
        yaml.safe_dump(
            {
                "security": {
                    "access_control": {
                        "policies": {
                            "authenticated-list-tasks": None,
                            "users-list-tasks": [
                                "p",
                                "user",
                                "/ga4gh/tes/v1/tasks",
                                "(GET)|(HEAD)",
                            ],
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    set_overlays(monkeypatch, overlay)
    reset_gateway()
    client = init_app().app.test_client()
    path = f"{BASE_PATH}/tasks"
    assert client.get(path, headers=make_headers(OUTSIDER)).status_code == 403
    assert client.get(path, headers=make_headers(USER)).status_code == 200
    response = client.post(path, json=TASK, headers=make_headers(USER))
    assert response.status_code == 200


@pytest.mark.usefixtures("backend")
def test_old_rule_name_refused(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_env: None,
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """A rule under the old name `users-create-list-tasks` stops startup.

    It would be added next to the new rules, not replace them: the overlay
    documented before 0.8.0 to stop task creation (listing only) would let
    users create tasks again. Startup stops before any rule is stored, so
    that running instances keep theirs.
    """
    overlay = tmp_path / "policies.yaml"
    rule = ["p", "user", "/ga4gh/tes/v1/tasks", "(GET)|(HEAD)"]
    overlay.write_text(
        yaml.safe_dump(
            {
                "security": {
                    "access_control": {"policies": {"users-create-list-tasks": rule}}
                }
            }
        ),
        encoding="utf-8",
    )
    set_overlays(monkeypatch, overlay)
    reset_gateway()
    stored = _stored(mongo_client)  # by the app of the fixture `backend`
    with pytest.raises(
        RuntimeError,
        match="renamed to `users-create-tasks` and `authenticated-list-tasks`",
    ):
        init_app()
    assert _stored(mongo_client) == stored


def _stored(client: MongoClient[dict[str, Any]]) -> list[dict[str, Any]]:
    """Get all documents of all databases.

    Args:
        client: The MongoDB client.

    Returns:
        The documents.
    """
    return [
        document
        for name in client.list_database_names()
        for collection in client[name].list_collection_names()
        for document in client[name][collection].find()
    ]


def test_old_rule_name_removed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_env: None,
) -> None:
    """Removing the old rule (`users-create-list-tasks: null`) stops startup.

    FOCA refuses to remove unknown rules, so a deployment that removed the
    old rule (e.g., to stop task creation) doesn't start with task creation
    enabled again.
    """
    overlay = tmp_path / "policies.yaml"
    overlay.write_text(
        yaml.safe_dump(
            {
                "security": {
                    "access_control": {"policies": {"users-create-list-tasks": None}}
                }
            }
        ),
        encoding="utf-8",
    )
    set_overlays(monkeypatch, overlay)
    reset_gateway()
    with pytest.raises(ValueError, match="users-create-list-tasks"):
        init_app()


def test_public(anonymous_client: FlaskClient) -> None:
    """The service info and the Swagger UI are public."""
    assert anonymous_client.get(f"{BASE_PATH}/service-info").status_code == 200
    assert anonymous_client.get(f"{BASE_PATH}/ui/").status_code == 200


PERMISSIONS = "/admin/access-control/permissions"


@pytest.fixture
def api_client(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_env: None,
    backend: type[FakeBackend],
) -> FlaskClient:
    """Test client of an app with the permissions API on, sending `USER`'s token."""
    overlay = tmp_path / "permissions-api.yaml"
    overlay.write_text(yaml.safe_dump(PERMISSIONS_API_OVERLAY), encoding="utf-8")
    set_overlays(monkeypatch, overlay)
    reset_gateway()
    client = init_app().app.test_client()
    client.environ_base["HTTP_AUTHORIZATION"] = make_headers()["Authorization"]
    return client


@pytest.mark.parametrize("user", [USER, OUTSIDER, ADMIN, None])
@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", PERMISSIONS),
        ("POST", PERMISSIONS),
        ("GET", f"{PERMISSIONS}/some-id"),
        ("PUT", f"{PERMISSIONS}/some-id"),
        ("DELETE", f"{PERMISSIONS}/some-id"),
    ],
)
def test_permissions_api_off(
    anonymous_client: FlaskClient, user: str | None, method: str, path: str
) -> None:
    """The permissions API is off by default (`404`), also for admins."""
    headers = make_headers(user) if user else {}
    response = anonymous_client.open(path, method=method, headers=headers)
    assert response.status_code == 404


def test_admin_cant_take_tasks(client: FlaskClient, task_id: str) -> None:
    """Admins can't make themselves owners of the tasks of others.

    The permissions API is off, so they can't add owner roles (`g2` rules),
    and can't list, read or cancel the task.
    """
    headers = make_headers(ADMIN_USER)
    for resource in (
        f"{BASE_PATH}/tasks/{task_id}",
        f"{BASE_PATH}/tasks/{task_id}:cancel",
    ):
        response = client.post(
            PERMISSIONS,
            json={
                "policy_type": "g2",
                "rule": {
                    "v0": f"user:{subject(ADMIN_USER)}",
                    "v1": "owner",
                    "v2": resource,
                },
            },
            headers=headers,
        )
        assert response.status_code == 404
    assert task_id not in list_ids(client, ADMIN_USER)
    for method, path in task_item_operations(task_id):
        response = client.open(path, method=method, headers=headers)
        assert response.status_code == 403, (method, path)


@pytest.mark.parametrize("user, status", [(USER, 403), (OUTSIDER, 403), (ADMIN, 200)])
def test_permissions_api(api_client: FlaskClient, user: str, status: int) -> None:
    """With the API on, only admins may use it."""
    response = api_client.get(PERMISSIONS, headers=make_headers(user))
    assert response.status_code == status


def test_permissions_api_unauthorized(api_client: FlaskClient) -> None:
    """With the API on, it requires an access token."""
    del api_client.environ_base["HTTP_AUTHORIZATION"]
    assert api_client.get(PERMISSIONS).status_code == 401


def test_admin_grants_owner(api_client: FlaskClient) -> None:
    """With the API on, admins can make users owners, and revoke it.

    This is why it is off by default: admins could make themselves owners
    of the tasks of others.
    """
    # created by `USER`, whose token the client sends by default
    response = api_client.post(f"{BASE_PATH}/tasks", json=TASK)
    assert response.status_code == 200
    task_id = response.get_json()["id"]
    headers = make_headers(ADMIN)
    ids = []
    for resource in (
        f"{BASE_PATH}/tasks/{task_id}",
        f"{BASE_PATH}/tasks/{task_id}:cancel",
    ):
        response = api_client.post(
            PERMISSIONS,
            json={
                "policy_type": "g2",
                "rule": {
                    "v0": f"user:{subject(OTHER_USER)}",
                    "v1": "owner",
                    "v2": resource,
                },
            },
            headers=headers,
        )
        assert response.status_code == 200
        ids.append(response.get_json())
    assert list_ids(api_client, OTHER_USER) == [task_id]
    for rule_id in ids:
        response = api_client.delete(f"{PERMISSIONS}/{rule_id}", headers=headers)
        assert response.status_code == 200
    assert list_ids(api_client, OTHER_USER) == []


def test_head(client: FlaskClient, task_id: str) -> None:
    """Users may send `HEAD` requests for tasks."""
    assert client.head(f"{BASE_PATH}/tasks").status_code == 200
    assert client.head(f"{BASE_PATH}/tasks/{task_id}").status_code == 200


def test_permissions_api_keeps_configured_rules(api_client: FlaskClient) -> None:
    """With the API on, admins can't delete the configured rules."""
    headers = make_headers(ADMIN)
    rules = api_client.get(PERMISSIONS, headers=headers).get_json()["results"]
    assert rules
    for rule in rules:
        response = api_client.delete(f"{PERMISSIONS}/{rule['id']}", headers=headers)
        assert response.status_code == 409
    assert api_client.get(PERMISSIONS, headers=headers).status_code == 200
    assert api_client.get(f"{BASE_PATH}/tasks").status_code == 200
