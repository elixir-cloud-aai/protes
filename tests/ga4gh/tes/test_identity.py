"""Tests of the identity of submitters, as passed on to TES backends.

TES backends are faked (cf. :py:class:`tests.ga4gh.tes.conftest.FakeBackend`);
the identity provider is mocked (cf. :py:func:`tests.conftest.mock_get`).
Users and service clients are those of the tests of service clients (cf.
:py:mod:`tests.ga4gh.tes.test_service_clients`).
"""

from pathlib import Path
from typing import Any

from connexion import FlaskApp
from flask.testing import FlaskClient
from foca import get_custom_config
from foca.plugins import Principal
from foca.plugins.backends import BackendListConfig, ServiceEntry
from pydantic import ValidationError
from pymongo import MongoClient
import pytest
import tes

from pro_tes.app import init_app
from pro_tes.config_models import (
    CustomConfig,
    PostTask,
    Tes,
    TesRegistryEntry,
    TesServiceEntry,
)
from pro_tes.gateway import relayed_task
from pro_tes.identity import (
    PREFIX,
    ActingFor,
    identity_tags,
    sends_identity,
    strip_identity_tags,
)
from pro_tes.stages import source as stage_source
from tests.conftest import (
    DB,
    ISSUER,
    OTHER_USER,
    USER,
    make_headers,
    subject,
)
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
    CLIENT_OWNER,
    OTHER_CLIENT,
    client_headers,
    create,
    listed,
    service_overlay,
    use_overlay,
)

# Header of the tests naming the users that service clients act for
HEADER = "X-On-Behalf-Of"
# Client of the users' tokens (e.g., a web portal)
PORTAL = "portal"
# Tags of clients under the prefix, which are never relayed
FORGED = {f"{PREFIX}sub": "mallory", f"{PREFIX}client_id": "evil"}


def identity_backends(*flags: bool, registry: bool | None = None) -> BackendListConfig:
    """Get a backend list of the fake backends, with `identity_tags`.

    Args:
        *flags: `identity_tags` of the backends `BACKENDS`, in order.
        registry: `identity_tags` of a registry after them, if any.

    Returns:
        The backend list (`custom.tes.backends`), parsed as proTES parses it.
    """
    entries: list[dict[str, Any]] = [
        {"type": "ga4gh-tes", "url": url, "auth": "none", "identity_tags": flag}
        for url, flag in zip(BACKENDS, flags, strict=False)
    ]
    if registry is not None:
        entries.append(
            {
                "type": "ga4gh-service-registry",
                "url": "https://registry.example.org",
                "auth": "none",
                "identity_tags": registry,
            }
        )
    return Tes.model_validate({"backends": entries}).backends


def use_backends(app: FlaskApp, *flags: bool) -> None:
    """Use the fake backends with `identity_tags`.

    Args:
        app: App.
        *flags: `identity_tags` of the backends `BACKENDS`, in order.
    """
    with app.app.app_context():
        get_custom_config(CustomConfig).tes.backends = identity_backends(*flags)


def relayed_tags(backend: type[FakeBackend]) -> list[dict[str, str]]:
    """Get the tags of the tasks relayed to the fake backends, in order.

    Args:
        backend: Fake backends.

    Returns:
        The tags of each task (none for tasks without tags).
    """
    return [dict(task.tags or {}) for _, task in relayed(backend)]


def on_behalf_overlay(**post_task: Any) -> dict[str, Any]:
    """Get a config overlay in which `CLIENT` may act for users.

    Args:
        **post_task: Settings of `custom.controllers.post_task`; by default,
            the header `HEADER`.

    Returns:
        Config overlay.
    """
    overlay = service_overlay(
        service_clients=[
            {"client_id": CLIENT, "issuer": ISSUER, "on_behalf_of": True},
            {"client_id": OTHER_CLIENT, "issuer": ISSUER},
        ]
    )
    overlay["custom"] = {
        "controllers": {"post_task": {"on_behalf_of_header": HEADER, **post_task}}
    }
    return overlay


@pytest.fixture
def on_behalf_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, app_env: None
) -> FlaskApp:
    """App in which `CLIENT` may name the users it acts for."""
    use_overlay(monkeypatch, tmp_path, on_behalf_overlay())
    return init_app()


@pytest.fixture
def on_behalf_client(
    on_behalf_app: FlaskApp, backend: type[FakeBackend]
) -> FlaskClient:
    """Test client of `on_behalf_app`, with fake backends that get identities."""
    use_backends(on_behalf_app, True, True)
    return on_behalf_app.app.test_client()


# Config


def test_off_by_default() -> None:
    """Backends, registries and the header are off by default."""
    entry = TesServiceEntry(type="ga4gh-tes", url="https://tes.example.org")
    registry = TesRegistryEntry(
        type="ga4gh-service-registry", url="https://registry.example.org"
    )
    assert entry.identity_tags is False
    assert registry.identity_tags is False
    assert PostTask().on_behalf_of_header is None
    assert not sends_identity(entry)
    assert not sends_identity(registry)


def test_entries_parsed() -> None:
    """TES instances and registries are parsed with `identity_tags`."""
    first, second, registry = identity_backends(True, False, registry=True).root
    assert isinstance(first, TesServiceEntry)
    assert isinstance(registry, TesRegistryEntry)
    assert sends_identity(first)
    assert not sends_identity(second)
    assert sends_identity(registry)


def test_registry_entry_dumped() -> None:
    """The setting of registries is kept in dumps of the config."""
    dumped = Tes.model_validate(
        {
            "backends": [
                {
                    "type": "ga4gh-service-registry",
                    "url": "https://registry.example.org",
                    "auth": "none",
                    "identity_tags": True,
                }
            ]
        }
    ).model_dump()
    assert dumped["backends"][0]["identity_tags"] is True


def test_sends_identity_other_entries() -> None:
    """Entries of FOCA's models (e.g., set in code) get no identity."""
    entry = ServiceEntry(type="ga4gh-tes", url="https://tes.example.org")
    assert not sends_identity(entry)


@pytest.mark.parametrize(
    "header", ["X-On-Behalf-Of", "On-Behalf-Of", "x-acting-for"], ids=str
)
def test_header_valid(header: str) -> None:
    """Valid header names are accepted, as given."""
    assert PostTask(on_behalf_of_header=header).on_behalf_of_header == header


@pytest.mark.parametrize(
    "header",
    ["Authorization", "cookie", "Host", "X On Behalf", "", "X_On_Behalf_Of"],
    ids=["authorization", "cookie", "host", "space", "empty", "underscore"],
)
def test_header_invalid(header: str) -> None:
    """Headers of credentials, of requests themselves and invalid names are refused."""
    with pytest.raises(ValidationError, match="header"):
        PostTask(on_behalf_of_header=header)


# Tags


def test_identity_tags_user() -> None:
    """A user's own token gives the issuer, subject and client."""
    principal = Principal(
        subject=subject(USER),
        issuer=ISSUER,
        claims={"iss": ISSUER, "sub": USER, "client_id": PORTAL},
    )
    assert identity_tags(principal) == {
        "submitter.iss": ISSUER,
        "submitter.sub": USER,
        "submitter.sub_source": "token",
        "submitter.client_id": PORTAL,
    }


def test_identity_tags_azp() -> None:
    """The client is read from `azp` if the token has no `client_id`."""
    principal = Principal(claims={"iss": ISSUER, "sub": USER, "azp": PORTAL})
    assert identity_tags(principal)["submitter.client_id"] == PORTAL


def test_identity_tags_service_client() -> None:
    """A service client acting for nobody gives its issuer and ID only."""
    principal = Principal(
        subject=CLIENT,
        subject_type="client",
        claims={"iss": ISSUER, "sub": CLIENT, "client_id": CLIENT},
    )
    assert identity_tags(principal) == {
        "submitter.iss": ISSUER,
        "submitter.client_id": CLIENT,
    }


def test_identity_tags_acting_for() -> None:
    """A service client acting for a user gives the user it names."""
    principal = Principal(
        subject=CLIENT,
        subject_type="client",
        claims={"iss": ISSUER, "sub": CLIENT, "client_id": CLIENT},
    )
    acting_for = ActingFor(sub=USER, user=subject(USER))
    assert identity_tags(principal, acting_for) == {
        "submitter.iss": ISSUER,
        "submitter.sub": USER,
        "submitter.sub_source": "service_client",
        "submitter.client_id": CLIENT,
    }


def test_identity_tags_no_token() -> None:
    """Requests without a token give no tags."""
    assert identity_tags(Principal()) == {}


@pytest.mark.parametrize(
    "claims",
    [
        {"iss": ISSUER, "sub": "x" * 1025},
        {"iss": ISSUER, "sub": 42},
        {"iss": ISSUER, "sub": ""},
    ],
    ids=["too long", "no string", "empty"],
)
def test_identity_tags_left_out(claims: dict[str, Any]) -> None:
    """Values that are no strings, empty or too long are left out, not cut.

    Without a subject, there is no source either.
    """
    assert identity_tags(Principal(claims=claims)) == {"submitter.iss": ISSUER}


def test_identity_tags_size_limit() -> None:
    """Values of up to 1024 bytes (UTF-8) are kept."""
    sub = "ü" * 512
    assert identity_tags(Principal(claims={"sub": sub}))["submitter.sub"] == sub


def test_strip_identity_tags() -> None:
    """Tags under the prefix are removed, others kept."""
    assert strip_identity_tags({**FORGED, "project": "x", "submitters": "y"}) == {
        "project": "x",
        "submitters": "y",
    }
    assert strip_identity_tags(None) == {}


def test_relayed_task_strips_identity_tags() -> None:
    """Relayed tasks carry no tags of clients under the prefix."""
    task = relayed_task({**TASK, "tags": {**FORGED, "project": "x"}}, prefix="gateway.")
    assert isinstance(task, tes.Task)
    assert task.tags == {"project": "x"}


# Relaying


def test_not_sent_by_default(client: FlaskClient, backend: type[FakeBackend]) -> None:
    """Backends get no identity unless their entry says so."""
    response = client.post(
        f"{BASE_PATH}/tasks", json={**TASK, "tags": {"project": "x"}}
    )
    assert response.status_code == 200
    assert relayed_tags(backend) == [{"project": "x"}]


def test_sent_to_opted_in_backend(app: FlaskApp, backend: type[FakeBackend]) -> None:
    """Backends with `identity_tags` get the identity of the user."""
    use_backends(app, True)
    client = app.app.test_client()
    headers = make_headers(claims={"client_id": PORTAL})
    response = client.post(
        f"{BASE_PATH}/tasks", json={**TASK, "tags": {"project": "x"}}, headers=headers
    )
    assert response.status_code == 200
    assert relayed_tags(backend) == [
        {
            "project": "x",
            "submitter.iss": ISSUER,
            "submitter.sub": USER,
            "submitter.sub_source": "token",
            "submitter.client_id": PORTAL,
        }
    ]


def test_kept_for_later_stages(
    app: FlaskApp,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tasks with stages keep the identity tags sent, for later stages."""
    monkeypatch.setattr(stage_source, "stage_plugins", lambda: ["a.stager"])
    use_backends(app, True)
    client = app.app.test_client()
    headers = make_headers(claims={"client_id": PORTAL})
    response = client.post(f"{BASE_PATH}/tasks", json=TASK, headers=headers)
    assert response.status_code == 200
    document = mongo_client[DB]["tasks"].find_one(
        {"task.id": response.get_json()["id"]}
    )
    assert document is not None
    assert document["stages"]["identity"] == relayed_tags(backend)[0]
    assert document["stages"]["identity"]["submitter.sub"] == USER


def test_sent_per_backend(app: FlaskApp, backend: type[FakeBackend]) -> None:
    """Only the backends with `identity_tags` get the identity.

    The first backend (with it) fails, so the task goes to the second
    (without it).
    """
    use_backends(app, True, False)
    backend.failing.add(BACKENDS[0])
    response = app.app.test_client().post(
        f"{BASE_PATH}/tasks", json=TASK, headers=make_headers()
    )
    assert response.status_code == 200
    ((url, task),) = relayed(backend)
    assert url == BACKENDS[1]
    assert not any(key.startswith(PREFIX) for key in task.tags or {})


@pytest.mark.parametrize("flag", [True, False], ids=["opted in", "default"])
def test_forged_tags_never_relayed(
    app: FlaskApp,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    flag: bool,
) -> None:
    """Tags of clients under the prefix are never relayed, but stored."""
    use_backends(app, flag)
    response = app.app.test_client().post(
        f"{BASE_PATH}/tasks",
        json={**TASK, "tags": {**FORGED, "project": "x"}},
        headers=make_headers(),
    )
    assert response.status_code == 200
    (tags,) = relayed_tags(backend)
    assert tags.get("submitter.sub") == (USER if flag else None)
    assert "submitter.client_id" not in tags
    task_id = response.get_json()["id"]
    assert stored(mongo_client, task_id)["task"]["tags"]["submitter.sub"] == "mallory"


class TestServiceClients:
    """Tasks of service clients, without the header naming users."""

    @pytest.fixture
    def app(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, app_env: None
    ) -> FlaskApp:
        """App of the fixtures of fake backends: the one with service clients."""
        use_overlay(monkeypatch, tmp_path, service_overlay())
        return init_app()

    def test_sent_for_service_client(
        self, app: FlaskApp, backend: type[FakeBackend]
    ) -> None:
        """Tasks of service clients acting for nobody name the client only."""
        use_backends(app, True)
        create(app.app.test_client(), client_headers())
        assert relayed_tags(backend) == [
            {"submitter.iss": ISSUER, "submitter.client_id": CLIENT}
        ]

    def test_header_ignored_without_setting(
        self,
        app: FlaskApp,
        backend: type[FakeBackend],
        mongo_client: MongoClient[dict[str, Any]],
    ) -> None:
        """Without the setting, the header is ignored (as before)."""
        use_backends(app, True)
        task_id = create(app.app.test_client(), {**client_headers(), HEADER: USER})
        assert "submitter.sub" not in relayed_tags(backend)[0]
        assert stored(mongo_client, task_id).get("acting_for") is None


# On behalf of users


class TestOnBehalfOf:
    """Service clients that name the users they act for."""

    @pytest.fixture
    def app(self, on_behalf_app: FlaskApp) -> FlaskApp:
        """App of the fixtures of fake backends: the one acting for users."""
        return on_behalf_app

    def test_on_behalf_of(
        self,
        on_behalf_client: FlaskClient,
        backend: type[FakeBackend],
        mongo_client: MongoClient[dict[str, Any]],
    ) -> None:
        """A service client allowed to act for users names the user.

        The user is stored with the task and passed on; the client stays the
        owner: it lists the task, the user doesn't.
        """
        headers = {**client_headers(), HEADER: USER}
        task_id = create(on_behalf_client, headers)
        assert relayed_tags(backend) == [
            {
                "submitter.iss": ISSUER,
                "submitter.sub": USER,
                "submitter.sub_source": "service_client",
                "submitter.client_id": CLIENT,
            }
        ]
        document = stored(mongo_client, task_id)
        assert document["user_id"] == CLIENT_OWNER
        assert document["acting_for"] == subject(USER)
        assert listed(on_behalf_client, client_headers()) == [task_id]
        assert listed(on_behalf_client, make_headers()) == []
        response = on_behalf_client.get(
            f"{BASE_PATH}/tasks/{task_id}", headers=make_headers()
        )
        assert response.status_code == 403

    def test_on_behalf_of_not_listing_users(
        self, on_behalf_client: FlaskClient, backend: type[FakeBackend]
    ) -> None:
        """Naming a user on other requests lists no task of the user."""
        user_task = create(on_behalf_client, make_headers())
        client_task = create(on_behalf_client, client_headers())
        headers = {**client_headers(), HEADER: USER}
        assert listed(on_behalf_client, headers) == [client_task]
        response = on_behalf_client.get(
            f"{BASE_PATH}/tasks/{user_task}", headers=headers
        )
        assert response.status_code == 403

    def test_on_behalf_of_without_user(
        self,
        on_behalf_client: FlaskClient,
        backend: type[FakeBackend],
        mongo_client: MongoClient[dict[str, Any]],
    ) -> None:
        """Service clients allowed to act for users may also act for nobody."""
        task_id = create(on_behalf_client, client_headers())
        assert "submitter.sub" not in relayed_tags(backend)[0]
        assert stored(mongo_client, task_id).get("acting_for") is None

    @pytest.mark.parametrize("caller", ["user", "client not allowed"])
    def test_on_behalf_of_refused(
        self,
        on_behalf_client: FlaskClient,
        backend: type[FakeBackend],
        caller: str,
    ) -> None:
        """Callers not allowed to act for users can't name them (`403`).

        The tokens are made in the test, not when tests are collected, so
        that they don't expire in long test runs.
        """
        headers = make_headers() if caller == "user" else client_headers(OTHER_CLIENT)
        response = on_behalf_client.post(
            f"{BASE_PATH}/tasks", json=TASK, headers={**headers, HEADER: OTHER_USER}
        )
        assert response.status_code == 403
        assert relayed(backend) == []

    @pytest.mark.parametrize(
        "user",
        ["", " alice", "x" * 1025, "jöe"],
        ids=["empty", "whitespace", "too long", "not ASCII"],
    )
    def test_on_behalf_of_invalid(
        self, on_behalf_client: FlaskClient, backend: type[FakeBackend], user: str
    ) -> None:
        """Invalid users are refused (`400`), without the user in the answer."""
        response = on_behalf_client.post(
            f"{BASE_PATH}/tasks", json=TASK, headers={**client_headers(), HEADER: user}
        )
        assert response.status_code == 400
        assert relayed(backend) == []
        if user.strip():
            assert user.strip() not in response.get_data(as_text=True)


# Startup


@pytest.mark.parametrize(
    "config, message",
    [
        (
            on_behalf_overlay(on_behalf_of_header=None),
            "no header names the users",
        ),
        (
            {
                **service_overlay(),
                "custom": {
                    "controllers": {"post_task": {"on_behalf_of_header": HEADER}}
                },
            },
            "no service client may act for users",
        ),
        (
            {"custom": {"controllers": {"post_task": {"on_behalf_of_header": HEADER}}}},
            "no service client may act for users",
        ),
    ],
    ids=["no header", "no client", "no service clients"],
)
def test_refused(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_env: None,
    config: dict[str, Any],
    message: str,
) -> None:
    """The app refuses a header without clients, and clients without header."""
    use_overlay(monkeypatch, tmp_path, config)
    with pytest.raises(RuntimeError, match=message):
        init_app()


def test_logged(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_env: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The clients that may name users are logged on startup."""
    use_overlay(monkeypatch, tmp_path, on_behalf_overlay())
    init_app()
    assert f"{CLIENT} (issuer {ISSUER}, may name the users" in capsys.readouterr().err
