"""Tests of routing choices that service clients forward for users (#616).

A service client that names the user it acts for (`on_behalf_of`) may choose
a pipeline (tag `gateway.pipeline`) or backends (tag `gateway.backends`) only
if both the client and the named user may choose them. The named user's
roles are those that global role rules (`g`) grant to the user; roles from
group claims need the user's token, which proTES doesn't get.
"""

from collections.abc import Iterator
from contextlib import contextmanager
import json
from typing import Any

from flask.testing import FlaskClient
from foca import get_config
from foca.plugins import Principal
from pymongo import MongoClient
import pytest

from pro_tes import forwarded_choices
from pro_tes.forwarded_choices import acting_for_roles, user_principal
from tests.conftest import DB, USER, make_headers, subject
from tests.ga4gh.tes.conftest import (
    BACKENDS,
    BASE_PATH,
    TASK,
    FakeBackend,
    PluginClient,
    relayed,
)
from tests.ga4gh.tes.test_identity import HEADER, on_behalf_overlay
from tests.ga4gh.tes.test_plugins import Rename, step
from tests.ga4gh.tes.test_service_clients import CLIENT, client_headers

# Role that the restricted choices of the tests need
ROLE = "green"
# Plugins of the tests, by identifier
PLUGINS = {"test.rename": Rename}
# Rules granting `ROLE` to the service client and to the named user
CLIENT_GRANT = ["g", f"client:{CLIENT}", ROLE]
USER_GRANT = ["g", f"user:{subject(USER)}", ROLE]


def overlay(*grants: list[str]) -> dict[str, Any]:
    """Get a config overlay in which `CLIENT` may act for users.

    Args:
        *grants: Global role rules to add.

    Returns:
        Config overlay.
    """
    conf = on_behalf_overlay()
    conf["security"]["access_control"]["policies"] = {
        f"test-grant-{index}": grant for index, grant in enumerate(grants)
    }
    return conf


def submit(client: FlaskClient, headers: dict[str, str], **tags: str) -> Any:
    """Submit `TASK` with tags.

    Args:
        client: Test client.
        headers: Request headers.
        **tags: Tags of the task, with `__` for `.` in the keys.

    Returns:
        The response.
    """
    task = {**TASK, "tags": {key.replace("__", "."): val for key, val in tags.items()}}
    return client.post(f"{BASE_PATH}/tasks", json=task, headers=headers)


def headers_of(caller: str) -> dict[str, str]:
    """Get the request headers of a caller.

    Args:
        caller: `client naming user`, `client naming nobody`, or `user`.

    Returns:
        Request headers, with the caller's token and, for a client naming a
        user, proTES' header naming `USER`.
    """
    if caller == "user":
        return make_headers()
    headers = client_headers()
    if caller == "client naming user":
        headers[HEADER] = USER
    return headers


def problem(response: Any) -> tuple[int, Any, Any, Any]:
    """Get what clients see of a refusal.

    Args:
        response: Response.

    Returns:
        Status, problem type, title and detail.
    """
    body = response.get_json()
    return response.status_code, body["problem_type"], body["title"], body["detail"]


# Settings of `plugins` with a preset whose plugin needs `ROLE`
RESTRICTED_PRESET: dict[str, Any] = {
    "available": {"test.rename": {"roles": [ROLE]}},
    "presets": {"green": [step("test.rename")]},
    "client_pipelines": {"enabled": True, "allowed": ["presets"]},
}
# Settings of `plugins` in which only `ROLE` may choose pipelines
RESTRICTED_CHOOSERS: dict[str, Any] = {
    "presets": {"renamed": [step("test.rename")]},
    "client_pipelines": {"enabled": True, "roles": [ROLE]},
}
# Settings of `plugins` with a plugin for inline pipelines that needs `ROLE`
RESTRICTED_PLUGIN: dict[str, Any] = {
    "available": {"test.rename": {"roles": [ROLE]}},
    "client_pipelines": {"enabled": True, "allowed": ["inline"]},
}


@pytest.mark.parametrize(
    ("settings", "pipeline", "detail"),
    [
        (RESTRICTED_PRESET, "green", "Preset not available"),
        (RESTRICTED_CHOOSERS, "renamed", "Choosing pipelines is not allowed"),
        (
            RESTRICTED_PLUGIN,
            json.dumps([step("test.rename")]),
            "Plugin not available in step 0",
        ),
    ],
    ids=["preset", "choosers", "inline"],
)
@pytest.mark.parametrize(
    ("caller", "grants", "allowed"),
    [
        ("client naming user", [CLIENT_GRANT, USER_GRANT], True),
        ("client naming user", [CLIENT_GRANT], False),
        ("client naming user", [USER_GRANT], False),
        ("client naming user", [], False),
        ("client naming nobody", [CLIENT_GRANT], True),
        ("client naming nobody", [USER_GRANT], False),
        ("user", [USER_GRANT], True),
        ("user", [], False),
    ],
    ids=[
        "both granted",
        "client only",
        "user only",
        "neither",
        "no user, client granted",
        "no user, client not granted",
        "direct, granted",
        "direct, not granted",
    ],
)
def test_forwarded_pipeline(
    with_plugins: PluginClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    settings: dict[str, Any],
    pipeline: str,
    detail: str,
    caller: str,
    grants: list[list[str]],
    allowed: bool,
) -> None:
    """Pipelines forwarded for a user need the grants of client and user.

    Without a named user, the client's grants apply, as before; refusals
    are those of direct requests (`400`, `invalid-pipeline`), before the
    task is stored or relayed.
    """
    client = with_plugins(PLUGINS, config_overlay=overlay(*grants), **settings)
    response = submit(client, headers_of(caller), gateway__pipeline=pipeline)
    if allowed:
        assert response.status_code == 200, response.get_json()
        ((_, task),) = relayed(backend)
        assert task.name == "renamed"
        return
    assert response.status_code == 400
    body = response.get_json()
    assert body["problem_type"].endswith("#invalid-pipeline")
    assert body["detail"] == detail
    assert not relayed(backend)
    assert mongo_client[DB]["tasks"].count_documents({}) == 0


def test_forwarded_refusal_as_direct(
    with_plugins: PluginClient, backend: type[FakeBackend]
) -> None:
    """A forwarded choice is refused as the same choice of the user directly."""
    client = with_plugins(
        PLUGINS, config_overlay=overlay(CLIENT_GRANT), **RESTRICTED_PRESET
    )
    forwarded = submit(
        client, headers_of("client naming user"), gateway__pipeline="green"
    )
    direct = submit(client, headers_of("user"), gateway__pipeline="green")
    assert problem(forwarded) == problem(direct)
    assert not relayed(backend)


@pytest.mark.parametrize("caller", ["client naming user", "client naming nobody"])
def test_forwarded_backends(
    with_plugins: PluginClient, backend: type[FakeBackend], caller: str
) -> None:
    """Backends forwarded for a user are chosen as the client's own.

    Backends have no roles (FOCA lets every authenticated caller choose
    them), so a named user may choose those the client may.
    """
    client = with_plugins({}, config_overlay=overlay())
    selection = {"type": "allow", "backends": [BACKENDS[1]]}
    response = submit(
        client, headers_of(caller), gateway__backends=json.dumps(selection)
    )
    assert response.status_code == 200, response.get_json()
    ((url, _),) = relayed(backend)
    assert url == BACKENDS[1]


def test_forwarded_backends_restricted_default(
    with_plugins: PluginClient, backend: type[FakeBackend]
) -> None:
    """Backend choices don't check the roles of the default pipeline's plugins.

    Roles limit what callers choose; the default pipeline is the admin's,
    so a named user without the role of one of its plugins may still
    choose backends.
    """
    client = with_plugins(
        PLUGINS,
        pipeline=[
            step("test.rename", step_id="rename"),
            {"id": "route", "alternatives": [{"plugin": "foca.routing.ordered"}]},
        ],
        config_overlay=overlay(),
        available={"test.rename": {"roles": [ROLE]}},
    )
    selection = {"type": "allow", "backends": [BACKENDS[1]]}
    response = submit(
        client,
        headers_of("client naming user"),
        gateway__backends=json.dumps(selection),
    )
    assert response.status_code == 200, response.get_json()
    ((url, task),) = relayed(backend)
    assert url == BACKENDS[1]
    assert task.name == "renamed"


def test_forwarded_without_choice(
    with_plugins: PluginClient,
    backend: type[FakeBackend],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tasks without choices are relayed for named users without grants.

    The user's roles are not resolved for them.
    """

    def unexpected(user: str) -> tuple[str, ...]:
        raise AssertionError("roles resolved for a task without choices")

    monkeypatch.setattr(forwarded_choices, "acting_for_roles", unexpected)
    client = with_plugins(PLUGINS, config_overlay=overlay(), **RESTRICTED_PRESET)
    response = submit(client, headers_of("client naming user"))
    assert response.status_code == 200, response.get_json()
    ((_, task),) = relayed(backend)
    assert task.name == TASK["name"]


def test_acting_for_roles_transitive(with_plugins: PluginClient) -> None:
    """Roles of named users include roles granted to their roles."""
    client = with_plugins({}, config_overlay=overlay(USER_GRANT, ["g", ROLE, "blue"]))
    with client.application.app_context():
        assert acting_for_roles(subject(USER)) == (ROLE, "blue")
        assert acting_for_roles("unknown") == ()


def test_acting_for_roles_no_access_control(with_plugins: PluginClient) -> None:
    """Without access control, named users have no roles."""
    client = with_plugins({}, config_overlay=overlay(USER_GRANT))
    with client.application.app_context():
        conf = get_config().security.access_control
        conf.enabled = False
        try:
            assert acting_for_roles(subject(USER)) == ()
        finally:
            conf.enabled = True


class NoGlobalRoles:
    """Enforcer of a model without global roles (`g`)."""

    def get_model(self) -> Any:
        """Get the model, without role definitions."""
        return type("Model", (), {"model": {}})()


def test_acting_for_roles_no_global_roles(
    with_plugins: PluginClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a model without global roles, named users have no roles."""

    @contextmanager
    def locked() -> Iterator[NoGlobalRoles]:
        yield NoGlobalRoles()

    monkeypatch.setattr(forwarded_choices, "locked_enforcer", locked)
    client = with_plugins({}, config_overlay=overlay(USER_GRANT))
    with client.application.app_context():
        assert acting_for_roles(subject(USER)) == ()


def test_user_principal(with_plugins: PluginClient) -> None:
    """The named user is a caller of its own, with its own roles only."""
    client = with_plugins({}, config_overlay=overlay(CLIENT_GRANT, USER_GRANT))
    caller = Principal(
        subject=CLIENT,
        subject_type="client",
        acting_for=subject(USER),
        issuer="https://login.example.org/oidc/",
        groups=("user", ROLE),
        claims={"sub": CLIENT},
        token="not-a-secret",  # noqa: S106 (fake bearer token, must not carry over)
    )
    with client.application.app_context():
        user = user_principal(caller)
    assert user == Principal(
        subject=subject(USER),
        subject_type="user",
        issuer="https://login.example.org/oidc/",
        groups=(ROLE,),
    )
    assert user.token is None
    assert user_principal(Principal(subject=CLIENT, subject_type="client")) is None
