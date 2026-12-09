"""Tests of the clients of TES backends and their credentials."""

from collections.abc import Callable, Iterator
from copy import deepcopy
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import ssl
import threading
import time
from typing import Any, ClassVar, get_args, get_type_hints

from connexion import FlaskApp
from foca import get_custom_config
from foca.plugins import Backend, Headers, OutboundRequest
from foca.plugins.backends import BackendListConfig, ServiceEntry
from foca.utils.misc import describe_validation_error
import pydantic
import pytest
import requests
import tes
from urllib3.exceptions import (
    MaxRetryError,
    NameResolutionError,
    NewConnectionError,
    ProtocolError,
    ReadTimeoutError,
    SSLError,
)

from pro_tes.config_models import (
    ClientCredentials,
    CustomConfig,
    Tes,
    TesRegistryEntry,
    TesServiceEntry,
)
from pro_tes.exceptions import (
    BackendAddressNotAllowed,
    BackendAuthError,
    BackendNotConfigured,
    BackendOutcomeUnknown,
    BackendResponseTooLarge,
)
from pro_tes.ga4gh.tes import backends
from tests.ga4gh.tes.conftest import tes_backends

ISSUER = "https://idp.example.org/oidc/"
TOKEN_ENDPOINT = "https://idp.example.org/oidc/token"  # noqa: S105 (a URL)
DISCOVERY_URL = "https://idp.example.org/oidc/.well-known/openid-configuration"
BACKEND_URL = "https://tes.example.org"
# Fictitious client of proTES
CLIENT_ID = "protes client"
CLIENT_SECRET = "s3cret:&"  # noqa: S105 (fictitious)


class FakeRaw:
    """Raw body of a fake response, read in parts.

    Attributes:
        data: The rest of the body.
    """

    def __init__(self, data: bytes) -> None:
        """Hold a body."""
        self.data = data

    def read1(self, size: int, decode_content: bool = False) -> bytes:
        """Read a part of the body."""
        part, self.data = self.data[:size], self.data[size:]
        return part


class FakeResponse:
    """Response of the fake identity provider, or of a fake backend.

    Streamed, as proTES reads the responses of backends (cf.
    :py:func:`pro_tes.ga4gh.tes.backends.read_limited`).

    Attributes:
        body: JSON body, or `None` for an invalid body.
        status_code: HTTP status code.
        url: URL of the request.
        raw: The body, as sent.
    """

    def __init__(self, body: Any, status_code: int = 200) -> None:
        """Create a response."""
        self.body = body
        self.status_code = status_code
        self.headers: dict[str, str] = {}
        self.url = BACKEND_URL
        self.raw = FakeRaw(b"invalid" if body is None else json.dumps(body).encode())

    def __enter__(self) -> "FakeResponse":
        """Use the response."""
        return self

    def __exit__(self, *args: object) -> None:
        """Release the response (nothing to do)."""

    def raise_for_status(self) -> None:
        """Raise an error for error status codes, as `requests` does.

        Raises:
            requests.HTTPError: The status code is 400 or higher.
        """
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code), response=self)  # type: ignore[arg-type]

    def json(self) -> Any:
        """Get the JSON body.

        Raises:
            ValueError: The body is invalid.
        """
        if self.body is None:
            raise ValueError("invalid JSON")
        return self.body


class FakeIdp:
    """Fake identity provider: discovery and token endpoint.

    Attributes:
        discovery: Discovery document served.
        token: Token response served.
        token_status: Status of token responses.
        requests: Requests to the token endpoint (keyword arguments).
        discoveries: Number of requests of the discovery document.
        discovery_auth: Credentials of the requests of the discovery
            document.
    """

    def __init__(self) -> None:
        """Create the identity provider, issuing tokens for 300 seconds."""
        self.discovery: Any = {"issuer": ISSUER, "token_endpoint": TOKEN_ENDPOINT}
        self.token: Any = {
            "access_token": "token-1",
            "token_type": "Bearer",
            "expires_in": 300,
        }
        self.token_status = 200
        self.requests: list[dict[str, Any]] = []
        self.discoveries = 0
        self.discovery_auth: list[Any] = []

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        """Serve the discovery document.

        Raises:
            requests.ConnectionError: The URL is not the discovery document.
        """
        if url != DISCOVERY_URL:
            raise requests.ConnectionError(url)
        self.discoveries += 1
        self.discovery_auth.append(kwargs.get("auth"))
        return FakeResponse(self.discovery)

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        """Serve the token endpoint; valid tokens are numbered.

        Raises:
            requests.ConnectionError: The URL is not the token endpoint.
        """
        if url != TOKEN_ENDPOINT:
            raise requests.ConnectionError(url)
        self.requests.append(kwargs)
        body = self.token
        if isinstance(body, dict) and body.get("access_token") == "token-1":
            body = {**body, "access_token": f"token-{len(self.requests)}"}
        return FakeResponse(body, status_code=self.token_status)


class Clock:
    """Fake monotonic clock.

    Attributes:
        now: Current time.
    """

    def __init__(self) -> None:
        """Start at 1000."""
        self.now = 1000.0

    def __call__(self) -> float:
        """Get the current time."""
        return self.now


@pytest.fixture
def idp(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeIdp]:
    """Fake identity provider, with the client of proTES in the environment.

    The token cache is empty.
    """
    fake = FakeIdp()
    monkeypatch.setattr(backends.requests, "get", fake.get)
    monkeypatch.setattr(backends.requests, "post", fake.post)
    monkeypatch.setenv(backends.CLIENT_ID_ENV, CLIENT_ID)
    monkeypatch.setenv(backends.CLIENT_SECRET_ENV, CLIENT_SECRET)
    backends.token_provider.clear()
    yield fake
    backends.token_provider.clear()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Fake clock of the token cache."""
    fake = Clock()
    monkeypatch.setattr(backends.time, "monotonic", fake)
    return fake


def tes_config(**idp: Any) -> Tes:
    """Get a TES config with a backend with token authentication.

    Args:
        **idp: Settings of the client of proTES; by default, the issuer.

    Returns:
        TES configuration.
    """
    return Tes(
        backends=tes_backends(BACKEND_URL, auth="client_credentials"),
        client_credentials=ClientCredentials(**(idp or {"issuer": ISSUER})),
    )


def get_token(config: Tes | None = None) -> str:
    """Get a token of proTES from the shared provider.

    Args:
        config: TES configuration; by default, with the issuer.

    Returns:
        Access token.
    """
    return backends.token_provider.get_token(config=config or tes_config())


def test_token_discovered(idp: FakeIdp, clock: Clock) -> None:
    """Tokens are fetched from the issuer's token endpoint, as the client.

    The client authenticates with HTTP Basic (RFC 6749, section 2.3.1); the
    request is not redirected.
    """
    assert get_token() == "token-1"
    (request,) = idp.requests
    assert request["data"] == {"grant_type": "client_credentials"}
    assert request["auth"] == ("protes+client", "s3cret%3A%26")
    assert request["allow_redirects"] is False
    assert request["timeout"] == 10
    # none from `.netrc` either
    assert idp.discovery_auth == [backends.NO_CREDENTIALS]


def test_token_cached(idp: FakeIdp, clock: Clock) -> None:
    """Tokens are cached, and fetched anew `refresh_before` seconds early."""
    assert get_token() == "token-1"
    clock.now += 239
    assert get_token() == "token-1"
    clock.now += 1
    assert get_token() == "token-2"
    assert len(idp.requests) == 2
    # the discovery document is fetched once
    assert idp.discoveries == 1


def test_token_refresh_failed(idp: FakeIdp, clock: Clock) -> None:
    """If a new token can't be fetched, the cached one is used until it expires."""
    assert get_token() == "token-1"
    idp.token_status = 503
    clock.now += 240
    assert get_token() == "token-1"
    clock.now += 59
    assert get_token() == "token-1"
    clock.now += 1
    with pytest.raises(BackendAuthError, match="status 503"):
        get_token()
    idp.token_status = 200
    assert get_token() == "token-5"


def test_token_short_lifetime(idp: FakeIdp, clock: Clock) -> None:
    """Short-lived tokens are fetched anew after half their lifetime."""
    idp.token["expires_in"] = 20
    assert get_token() == "token-1"
    clock.now += 9
    assert get_token() == "token-1"
    clock.now += 1
    assert get_token() == "token-2"


@pytest.mark.parametrize("expires_in", [None, "300", True])
def test_token_lifetime_unknown(idp: FakeIdp, clock: Clock, expires_in: Any) -> None:
    """Tokens without a valid lifetime are taken to expire after 60 seconds."""
    idp.token["expires_in"] = expires_in
    assert get_token() == "token-1"
    clock.now += 29
    assert get_token() == "token-1"
    clock.now += 1
    assert get_token() == "token-2"


def test_token_endpoint_configured(idp: FakeIdp, clock: Clock) -> None:
    """A configured token endpoint is used without discovery; with a scope.

    The client authenticates in the request body (`client_secret_post`).
    """
    config = tes_config(
        token_endpoint=TOKEN_ENDPOINT,
        scope="tes",
        auth_method="client_secret_post",
    )
    assert get_token(config) == "token-1"
    assert idp.discoveries == 0
    (request,) = idp.requests
    assert request["data"] == {
        "grant_type": "client_credentials",
        "scope": "tes",
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
    }
    # no HTTP Basic credentials from `.netrc` besides the client's
    assert request["auth"] is backends.NO_CREDENTIALS


@pytest.mark.parametrize("parameter", ["resource", "audience"])
def test_token_audience(idp: FakeIdp, clock: Clock, parameter: str) -> None:
    """Tokens are requested and cached per audience, in the configured parameter.

    Requests without an audience name none, and get a token of their own.
    """
    config = tes_config(issuer=ISSUER, scope="tes", audience_parameter=parameter)
    get = backends.token_provider.get_token
    assert get(config=config, audience="https://tes1.example.org") == "token-1"
    assert get(config=config, audience="https://tes2.example.org") == "token-2"
    assert get(config=config, audience="https://tes1.example.org") == "token-1"
    assert get(config=config) == "token-3"
    assert [request["data"] for request in idp.requests] == [
        {
            "grant_type": "client_credentials",
            "scope": "tes",
            parameter: "https://tes1.example.org",
        },
        {
            "grant_type": "client_credentials",
            "scope": "tes",
            parameter: "https://tes2.example.org",
        },
        {"grant_type": "client_credentials", "scope": "tes"},
    ]


def test_token_audience_parameters_apart(idp: FakeIdp, clock: Clock) -> None:
    """Tokens for the same audience in other parameters are cached apart."""
    get = backends.token_provider.get_token
    for parameter in ("resource", "audience"):
        config = tes_config(issuer=ISSUER, audience_parameter=parameter)
        get(config=config, audience="https://tes1.example.org")
    assert [list(request["data"]) for request in idp.requests] == [
        ["grant_type", "resource"],
        ["grant_type", "audience"],
    ]


def test_token_audience_refused(idp: FakeIdp, clock: Clock) -> None:
    """Errors of token requests name the requested audience."""
    idp.token_status = 400
    config = tes_config(issuer=ISSUER, audience_parameter="resource")
    with pytest.raises(
        BackendAuthError,
        match=r"No access token for resource 'https://tes1\.example\.org' from",
    ):
        backends.token_provider.get_token(
            config=config, audience="https://tes1.example.org"
        )


def test_token_audiences_concurrent(
    idp: FakeIdp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow token request for one audience doesn't hold up the others.

    Threads that need the same token wait for the same request.
    """
    config = tes_config(issuer=ISSUER, audience_parameter="resource")
    get = backends.token_provider.get_token
    assert get(config=config, audience="https://fast.example.org") == "token-1"
    started = threading.Event()
    release = threading.Event()
    post = idp.post

    def slow_post(url: str, **kwargs: Any) -> FakeResponse:
        """Hold the request for the slow audience until released."""
        if kwargs["data"].get("resource") == "https://slow.example.org":
            started.set()
            assert release.wait(timeout=10)
        return post(url, **kwargs)

    monkeypatch.setattr(backends.requests, "post", slow_post)
    results: list[str] = []

    def fetch_slow() -> None:
        """Get the token of the slow audience."""
        results.append(get(config=config, audience="https://slow.example.org"))

    threads = [threading.Thread(target=fetch_slow) for _ in range(2)]
    for thread in threads:
        thread.start()
    assert started.wait(timeout=10)
    # cached, while the other request is pending
    assert get(config=config, audience="https://fast.example.org") == "token-1"
    release.set()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()
    assert results == ["token-2", "token-2"]
    assert len(idp.requests) == 2


def test_token_refresh_pending(
    idp: FakeIdp, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While one thread refreshes a token, the others use the cached one.

    Instead of waiting for the identity provider, e.g., while it is slow.
    """
    assert get_token() == "token-1"
    clock.now += 240
    started = threading.Event()
    release = threading.Event()
    post = idp.post

    def slow_post(url: str, **kwargs: Any) -> FakeResponse:
        """Hold the request until released."""
        started.set()
        assert release.wait(timeout=10)
        return post(url, **kwargs)

    monkeypatch.setattr(backends.requests, "post", slow_post)
    results: list[str] = []
    thread = threading.Thread(target=lambda: results.append(get_token()))
    thread.start()
    assert started.wait(timeout=10)
    assert get_token() == "token-1"
    release.set()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert results == ["token-2"]
    assert get_token() == "token-2"


def test_token_audience_not_requested(idp: FakeIdp, clock: Clock) -> None:
    """Without `audience_parameter`, audiences are not requested: one token."""
    get = backends.token_provider.get_token
    assert get(config=tes_config(), audience="https://tes1.example.org") == "token-1"
    assert get(config=tes_config(), audience="https://tes2.example.org") == "token-1"
    (request,) = idp.requests
    assert request["data"] == {"grant_type": "client_credentials"}


def test_token_expired_removed(idp: FakeIdp, clock: Clock) -> None:
    """Expired tokens are removed from the cache when a token is fetched.

    So that the tokens of backends that are gone (e.g., no longer verified
    by a registry) don't stay in the cache.
    """
    config = tes_config(issuer=ISSUER, audience_parameter="resource")
    get = backends.token_provider.get_token
    get(config=config, audience="https://tes1.example.org")
    clock.now += 300
    get(config=config, audience="https://tes2.example.org")
    assert [key[-1] for key in backends.token_provider._tokens] == [
        "https://tes2.example.org"
    ]


@pytest.mark.parametrize("name", [backends.CLIENT_ID_ENV, backends.CLIENT_SECRET_ENV])
def test_token_client_missing(
    idp: FakeIdp, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Without the client ID or secret, there are no tokens."""
    monkeypatch.setenv(name, "")
    with pytest.raises(BackendAuthError, match=name):
        get_token()
    assert not idp.requests


@pytest.mark.parametrize(
    "token, status, match",
    [
        ({"error": "invalid_client"}, 401, "HTTPError \\(status 401\\)"),
        (None, 200, "invalid response"),
        (["token"], 200, "invalid response"),
        ({"token_type": "Bearer"}, 200, "No bearer access token"),
        ({"access_token": ""}, 200, "No bearer access token"),
        ({"access_token": "x", "token_type": "DPoP"}, 200, "No bearer access"),
        ({"access_token": "x", "token_type": 1}, 200, "No bearer access token"),
    ],
)
def test_token_invalid(idp: FakeIdp, token: Any, status: int, match: str) -> None:
    """Errors and invalid responses of the token endpoint give no token."""
    idp.token = token
    idp.token_status = status
    with pytest.raises(BackendAuthError, match=match):
        get_token()


def test_token_endpoint_unreachable(
    idp: FakeIdp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unreachable token endpoints give no token."""

    def post(url: str, **kwargs: Any) -> FakeResponse:
        """Fail to connect."""
        raise requests.ConnectionError(url)

    monkeypatch.setattr(backends.requests, "post", post)
    with pytest.raises(BackendAuthError, match="ConnectionError \\(status None\\)"):
        get_token()


@pytest.mark.parametrize(
    "discovery, match",
    [
        (None, "unavailable"),
        (["document"], "invalid"),
        ({"issuer": "https://other.example.org/"}, "invalid"),
        ({"issuer": ISSUER}, "no valid token endpoint"),
        ({"issuer": ISSUER, "token_endpoint": 1}, "no valid token endpoint"),
        (
            {"issuer": ISSUER, "token_endpoint": "http://idp.example.org/token"},
            "no valid token endpoint with an allowed URL scheme",
        ),
        (
            {"issuer": ISSUER, "token_endpoint": "https:///token"},
            "no valid token endpoint",
        ),
        (
            {"issuer": ISSUER, "token_endpoint": "https://u:hunter2@idp.example.org/t"},
            "no valid token endpoint",
        ),
        (
            {"issuer": ISSUER, "token_endpoint": "https://[idp.example.org/token"},
            "no valid token endpoint",
        ),
    ],
)
def test_discovery_invalid(idp: FakeIdp, discovery: Any, match: str) -> None:
    """Invalid discovery documents give no token, and are not cached."""
    idp.discovery = discovery
    with pytest.raises(BackendAuthError, match=match):
        get_token()
    with pytest.raises(BackendAuthError, match=match) as exc_info:
        get_token()
    assert "hunter2" not in str(exc_info.value)
    assert idp.discoveries == 2
    assert not idp.requests


def test_no_issuer(idp: FakeIdp) -> None:
    """Without issuer and token endpoint, there are no tokens.

    The config validation prevents this for backends with tokens.
    """
    config = Tes(client_credentials=ClientCredentials())
    with pytest.raises(BackendAuthError, match="No issuer or token endpoint"):
        get_token(config)


@pytest.fixture
def configured(app: FlaskApp) -> Iterator[None]:
    """App context with backends of each authentication mode."""
    with app.app.app_context():
        conf = get_custom_config(CustomConfig).tes
        conf.backends = BackendListConfig.model_validate(
            [
                {"type": "ga4gh-tes", "url": f"{BACKEND_URL}/token/"},
                {
                    "type": "ga4gh-tes",
                    "url": f"{BACKEND_URL}/basic",
                    "auth": "basic",
                    "basic": {
                        "username_env": "TES_BASIC_USERNAME",
                        "password_env": "TES_BASIC_PASSWORD",
                    },
                },
                {"type": "ga4gh-tes", "url": f"{BACKEND_URL}/none", "auth": "none"},
            ]
        )
        conf.client_credentials = ClientCredentials(issuer=ISSUER)
        yield


def request_kwargs(host: str) -> dict[str, Any]:
    """Get the keyword arguments of a request of the client of a backend.

    Args:
        host: Base URL of the backend.

    Returns:
        Keyword arguments of the request (`requests`).
    """
    return backends.create_client(host=host)._request_params(data="{}")


def test_client_token(configured: None, idp: FakeIdp) -> None:
    """Backends with `auth: client_credentials` get proTES' bearer token.

    The configured URL is found with or without a trailing slash.
    """
    for host in (f"{BACKEND_URL}/token", f"{BACKEND_URL}/token/"):
        kwargs = request_kwargs(host)
        assert kwargs["headers"]["Authorization"] == "Bearer token-1"
        assert "auth" not in kwargs
        assert kwargs["data"] == "{}"
        assert kwargs["timeout"] == (5, 15)


def test_client_token_audience(configured: None, idp: FakeIdp) -> None:
    """With `audience_parameter`, each backend gets a token for its own URL.

    Or for the `audience` of its entry; requests that use proTES' token for
    a backend with other credentials get one for that backend's URL, too.
    """
    conf = get_custom_config(CustomConfig).tes
    conf.client_credentials = ClientCredentials(
        issuer=ISSUER, audience_parameter="resource"
    )
    conf.backends = BackendListConfig.model_validate(
        [
            *conf.backends.root,
            TesServiceEntry(
                type="ga4gh-tes",
                url=f"{BACKEND_URL}/named",
                audience="urn:example:tes",
            ),
        ]
    )
    token = request_kwargs(f"{BACKEND_URL}/token")
    named = request_kwargs(f"{BACKEND_URL}/named")
    chosen = backends.create_client(host=f"{BACKEND_URL}/none")._request_params(
        auth="client_credentials"
    )
    assert token["headers"]["Authorization"] == "Bearer token-1"
    assert named["headers"]["Authorization"] == "Bearer token-2"
    assert chosen["headers"]["Authorization"] == "Bearer token-3"
    assert [request["data"]["resource"] for request in idp.requests] == [
        f"{BACKEND_URL}/token",
        "urn:example:tes",
        f"{BACKEND_URL}/none",
    ]


def test_client_basic(
    configured: None, idp: FakeIdp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Backends with `auth: basic` get the credentials of the environment."""
    monkeypatch.setenv("TES_BASIC_USERNAME", "protes")
    monkeypatch.setenv("TES_BASIC_PASSWORD", "secret")
    kwargs = request_kwargs(f"{BACKEND_URL}/basic")
    assert kwargs["auth"] == ("protes", "secret")
    assert "Authorization" not in kwargs["headers"]
    assert not idp.requests
    monkeypatch.delenv("TES_BASIC_PASSWORD")
    with pytest.raises(BackendAuthError, match="TES_BASIC_PASSWORD"):
        request_kwargs(f"{BACKEND_URL}/basic")


def test_client_basic_unset(configured: None) -> None:
    """Backends with `auth: basic`, but no `basic` (not validated), get none."""
    backend = Backend(id=BACKEND_URL, url=BACKEND_URL, auth="basic")
    entry = ServiceEntry.model_construct(
        type="ga4gh-tes", url=BACKEND_URL, auth="basic", basic=None
    )
    client = backends.TesClient(url=BACKEND_URL, backend=backend, entry=entry)
    with pytest.raises(BackendAuthError, match="No Basic credentials"):
        client._request_params()


def test_client_auth_unknown(configured: None) -> None:
    """Backends with credentials of another name get none."""
    backend = Backend(id=BACKEND_URL, url=BACKEND_URL, auth="other")
    entry = ServiceEntry(type="ga4gh-tes", url=BACKEND_URL, auth="none")
    client = backends.TesClient(url=BACKEND_URL, backend=backend, entry=entry)
    with pytest.raises(BackendAuthError, match="Unknown credentials 'other'"):
        client._request_params()


def test_client_none(configured: None, idp: FakeIdp) -> None:
    """Backends with `auth: none` get no credentials."""
    kwargs = request_kwargs(f"{BACKEND_URL}/none")
    assert "auth" not in kwargs
    assert "Authorization" not in kwargs["headers"]
    assert not idp.requests


def test_client_url(configured: None) -> None:
    """Clients get the URL of the backend, with the base path."""
    client = backends.create_client(host=f"{BACKEND_URL}/none/", base_path="/api/")
    assert client.url == f"{BACKEND_URL}/none/api"
    assert client.backend.auth == "none"


def test_client_not_configured(configured: None) -> None:
    """Backends that are not configured get no client (and no credentials)."""
    with pytest.raises(BackendNotConfigured, match=r"other\.example\.org"):
        backends.create_client(host="https://other.example.org")


def test_client_token_request(
    configured: None, idp: FakeIdp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requests of py-tes carry the token."""
    sent: list[dict[str, Any]] = []

    def fake_request(method: str, url: str, **kwargs: Any) -> FakeResponse:
        """Record the request, and serve a task."""
        sent.append({"method": method, "url": url, **kwargs})
        return FakeResponse({"id": "remote-1", "state": "QUEUED"})

    monkeypatch.setattr(backends, "backend_request", fake_request)
    task = backends.create_client(host=f"{BACKEND_URL}/token").get_task("remote-1")
    assert task.state == "QUEUED"
    # before the service info, for the version of the backend
    request = sent[0]
    assert request["method"] == "GET"
    assert request["url"] == f"{BACKEND_URL}/token/ga4gh/tes/v1/tasks/remote-1"
    assert request["headers"]["Authorization"] == "Bearer token-1"


@pytest.mark.parametrize(
    "backend",
    [
        {"url": "tes.example.org"},
        {"url": "https://"},
        {"url": "https://[invalid"},
        {"url": "https://tes.example.org:bad"},
        {"url": "https://tes.example.org:65536"},
        {"url": "https://user:secret@tes.example.org"},
        {"url": "https://tes.example.org", "auth": "basic"},
        {
            "url": "https://tes.example.org",
            "basic": {"username_env": "USER", "password_env": "PASSWORD"},
        },
        {
            "url": "https://tes.example.org",
            "auth": "basic",
            "basic": {"username_env": "", "password_env": "PASSWORD"},
        },
    ],
)
def test_backend_config_invalid(backend: dict[str, Any]) -> None:
    """Backends need a URL without credentials, and `basic` for Basic auth."""
    with pytest.raises(pydantic.ValidationError):
        Tes(
            backends=[{"type": "ga4gh-tes", **backend}],  # type: ignore[arg-type]
            client_credentials=ClientCredentials(issuer=ISSUER),
        )


def test_backend_config_default() -> None:
    """Backends get proTES' token by default; URLs are normalized."""
    config = Tes(
        backends=[{"type": "ga4gh-tes", "url": f"{BACKEND_URL}/"}],  # type: ignore[arg-type]
        client_credentials=ClientCredentials(issuer=ISSUER),
    )
    (entry,) = config.backends.root
    assert entry.auth == "client_credentials"
    assert entry.url == BACKEND_URL
    assert config.uses_tokens
    assert not Tes().uses_tokens
    # one token for all backends
    assert Tes().client_credentials.audience_parameter is None
    assert Tes().max_response_size == 10 * 1024 * 1024


@pytest.mark.parametrize(
    "config, match",
    [
        (
            {"backends": [{"type": "ga4gh-tes", "url": "http://tes.example.org"}]},
            "scheme",
        ),
        (
            {
                "backends": [{"type": "ga4gh-tes", "url": BACKEND_URL, "auth": "none"}],
                "client_credentials": {"issuer": "http://idp.example.org/"},
            },
            "not allowed",
        ),
        (
            {"client_credentials": {"token_endpoint": "http://idp.example.org/t"}},
            "not allowed",
        ),
        (
            {"backends": [{"type": "ga4gh-tes", "url": BACKEND_URL}]},
            "need `client_credentials",
        ),
        (
            {
                "backends": [
                    {"type": "ga4gh-service-registry", "url": BACKEND_URL},
                ]
            },
            "need `client_credentials",
        ),
        (
            {
                "backends": [
                    {"type": "ga4gh-tes", "url": BACKEND_URL, "auth": "none"},
                    {"type": "ga4gh-tes", "url": f"{BACKEND_URL}/", "auth": "none"},
                ]
            },
            "same id",
        ),
        (
            {"client_credentials": {"issuer": "https:///realms/protes"}},
            "issuer of `client_credentials` without scheme or host",
        ),
        (
            {"client_credentials": {"token_endpoint": "https://idp.example.org:x/t"}},
            "Invalid URL of the token endpoint",
        ),
        (
            {
                "backends": [
                    {"type": "ga4gh-tes", "url": BACKEND_URL, "audience": "tes"},
                ],
                "client_credentials": {"issuer": ISSUER},
            },
            "`audience` of https://tes.example.org needs"
            " `client_credentials.audience_parameter`",
        ),
        (
            {
                "backends": [
                    {"type": "ga4gh-tes", "url": BACKEND_URL, "audience": "tes"},
                ],
                "client_credentials": {
                    "issuer": ISSUER,
                    "audience_parameter": "resource",
                },
            },
            "`audience` of https://tes.example.org must be an absolute URI",
        ),
        (
            {
                "backends": [
                    {
                        "type": "ga4gh-tes",
                        "url": BACKEND_URL,
                        "audience": "https://tes.example.org/#tes",
                    },
                ],
                "client_credentials": {
                    "issuer": ISSUER,
                    "audience_parameter": "resource",
                },
            },
            "without query and fragment",
        ),
        (
            {
                "backends": [
                    {"type": "ga4gh-tes", "url": BACKEND_URL, "audience": "urn:x#"},
                ],
                "client_credentials": {
                    "issuer": ISSUER,
                    "audience_parameter": "resource",
                },
            },
            "without query and fragment",
        ),
        (
            {"backends": [{"type": "ga4gh-tes", "url": BACKEND_URL, "audience": ""}]},
            "at least 1 character",
        ),
        (
            {"client_credentials": {"issuer": ISSUER, "audience_parameter": "aud"}},
            "'resource' or 'audience'",
        ),
        (
            {
                "backends": [
                    {
                        "type": "ga4gh-tes",
                        "url": BACKEND_URL,
                        "audience": " https://tes.example.org",
                    },
                ],
                "client_credentials": {
                    "issuer": ISSUER,
                    "audience_parameter": "audience",
                },
            },
            "surrounding whitespace",
        ),
        (
            {
                "backends": [
                    {
                        "type": "ga4gh-tes",
                        "url": BACKEND_URL,
                        "audience": "https://tes.example.org?q=1",
                    },
                ],
                "client_credentials": {
                    "issuer": ISSUER,
                    "audience_parameter": "resource",
                },
            },
            "without query",
        ),
        (
            {
                "backends": [
                    {"type": "ga4gh-tes", "url": BACKEND_URL, "audience": "tes:"},
                ],
                "client_credentials": {
                    "issuer": ISSUER,
                    "audience_parameter": "resource",
                },
            },
            "absolute URI",
        ),
        (
            {
                "backends": [
                    {
                        "type": "ga4gh-tes",
                        "url": BACKEND_URL,
                        "auth": "none",
                        "audience": "tes",
                    },
                ],
                "client_credentials": {"audience_parameter": "audience"},
            },
            "needs `auth: client_credentials`",
        ),
        (
            {
                "backends": [
                    {"type": "ga4gh-tes", "url": BACKEND_URL, "audience": "https://"},
                ],
                "client_credentials": {
                    "issuer": ISSUER,
                    "audience_parameter": "resource",
                },
            },
            "absolute URI",
        ),
        (
            {
                "backends": [
                    {
                        "type": "ga4gh-tes",
                        "url": BACKEND_URL,
                        "audience": "https://tes.example.org:port",
                    },
                ],
                "client_credentials": {
                    "issuer": ISSUER,
                    "audience_parameter": "resource",
                },
            },
            "absolute URI",
        ),
        (
            {
                "backends": [
                    {
                        "type": "ga4gh-tes",
                        "url": BACKEND_URL,
                        "audience": "https://tes example.org",
                    },
                ],
                "client_credentials": {
                    "issuer": ISSUER,
                    "audience_parameter": "resource",
                },
            },
            "absolute URI",
        ),
        (
            {
                "backends": [
                    {
                        "type": "ga4gh-tes",
                        "url": BACKEND_URL,
                        "audience": "https://tes.example.org/%zz",
                    },
                ],
                "client_credentials": {
                    "issuer": ISSUER,
                    "audience_parameter": "resource",
                },
            },
            "absolute URI",
        ),
        ({"url_schemes": []}, "at least 1"),
        ({"url_schemes": ["ftp"]}, "https"),
        ({"max_response_size": 1024 * 1024 - 1}, "greater than or equal"),
        ({"max_response_size": 256 * 1024 * 1024 + 1}, "less than or equal"),
    ],
)
def test_tes_config_invalid(config: dict[str, Any], match: str) -> None:
    """Backend URLs need allowed schemes; token backends need an issuer."""
    with pytest.raises(pydantic.ValidationError, match=match):
        Tes(**config)


@pytest.mark.parametrize(
    "parameter, audience",
    [
        ("resource", "urn:example:tes"),
        ("resource", "https://[::1]:8443/tes%20api"),
        ("audience", "tes-client"),
    ],
)
def test_tes_config_audience(parameter: str, audience: str) -> None:
    """Entries may set the audience of their tokens, if audiences are requested.

    For `resource`, as an absolute URI (RFC 8707, section 2); otherwise as
    any string (e.g., a client ID).
    """
    config = Tes(
        backends=[  # type: ignore[arg-type]
            {"type": "ga4gh-tes", "url": BACKEND_URL, "audience": audience}
        ],
        client_credentials={  # type: ignore[arg-type]
            "issuer": ISSUER,
            "audience_parameter": parameter,
        },
    )
    (entry,) = config.backends.root
    assert isinstance(entry, TesServiceEntry)
    assert entry.audience == audience


def test_tes_config_http() -> None:
    """URLs with scheme `http` can be allowed (e.g., for local tests).

    For each backend, and for the identity provider.
    """
    config = Tes(
        backends=[  # type: ignore[arg-type]
            {
                "type": "ga4gh-tes",
                "url": "http://tes.example.org",
                "url_schemes": ["http"],
            }
        ],
        url_schemes=["http"],
        client_credentials={"issuer": "http://idp.example.org/"},  # type: ignore[arg-type]
    )
    assert config.backends.root[0].url == "http://tes.example.org"


@pytest.mark.parametrize(
    "config, match",
    [
        ({"service_list": []}, "`custom.tes.service_list` removed"),
        (
            {"discovery": {"registry_url": None}},
            "`custom.tes.discovery` removed",
        ),
        (
            {"service_list": [], "discovery": {}},
            "`custom.tes.service_list` and `custom.tes.discovery` removed",
        ),
    ],
)
def test_tes_config_removed(config: dict[str, Any], match: str) -> None:
    """The keys replaced by the backend list are refused, with the mapping."""
    with pytest.raises(pydantic.ValidationError, match=match) as error:
        Tes.model_validate(config)
    assert "`type: ga4gh-service-registry`" in str(error.value)


NONE_URL = f"{BACKEND_URL}/none"
TASK = tes.Task(executors=[tes.Executor(image="alpine", command=["true"])])


def create_task(client: backends.TesClient, **outbound: Any) -> str:
    """Create a task, as the default outbound request of `POST /tasks` does.

    Args:
        client: Client of the backend.
        **outbound: Fields of the outbound request to change.

    Returns:
        Identifier of the task at the backend.
    """
    request = OutboundRequest(
        backend=client.backend, method="POST", path="/ga4gh/tes/v1/tasks"
    )
    task_id, _ = client.forward(replace(request, **outbound), TASK)
    return task_id


class FakePost:
    """Fake `backend_request`: records requests, and answers or fails.

    Attributes:
        sent: URLs and keyword arguments of the requests.
        methods: Methods of the requests.
        answer: Response to serve, or exception to raise.
    """

    def __init__(self, answer: FakeResponse | Exception) -> None:
        """Create the fake."""
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.methods: list[str] = []
        self.answer = answer

    def __call__(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        """Record the request, and serve the answer.

        Raises:
            Exception: The answer is an exception.
        """
        self.methods.append(method)
        self.sent.append((url, kwargs))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def post(
    configured: None, monkeypatch: pytest.MonkeyPatch
) -> Callable[[FakeResponse | Exception], FakePost]:
    """Factory of fake `backend_request`s (installed when created)."""

    def install(answer: FakeResponse | Exception) -> FakePost:
        """Install a fake `backend_request` with an answer."""
        fake = FakePost(answer)
        monkeypatch.setattr(backends, "backend_request", fake)
        return fake

    return install


def wrapped(reason: Exception, error: type[requests.RequestException]) -> Exception:
    """Get an error of `requests`, as raised for a reason of `urllib3`.

    Args:
        reason: Error of `urllib3`.
        error: Class of the error of `requests`.

    Returns:
        The error, wrapping `MaxRetryError` with the reason, as `requests`
        raises it.
    """
    return error(MaxRetryError(None, "/", reason=reason))  # type: ignore[arg-type]


@pytest.fixture
def api_path_backend(configured: None) -> str:
    """Set a backend with an API path of its own, parsed as in the config."""
    conf = get_custom_config(CustomConfig).tes
    conf.backends = Tes.model_validate(
        {
            "backends": [
                {
                    "type": "ga4gh-tes",
                    "url": NONE_URL,
                    "auth": "none",
                    "api_path": "/v1/",
                }
            ]
        }
    ).backends
    return NONE_URL


def test_api_path(
    api_path_backend: str, post: Callable[[FakeResponse | Exception], FakePost]
) -> None:
    """All requests to a backend use the API path of its entry."""
    fake = post(FakeResponse({"id": "remote-1", "state": "RUNNING"}))
    client = backends.create_client(host=api_path_backend)
    create_task(client)
    client.get_task("remote-1")
    client.cancel_task("remote-1")
    client.service_info()
    assert [url for url, _ in fake.sent] == [
        f"{api_path_backend}/v1/tasks",
        f"{api_path_backend}/v1/tasks/remote-1",
        f"{api_path_backend}/v1/tasks/remote-1:cancel",
        f"{api_path_backend}/v1/service-info",
    ]


def test_api_path_candidates(api_path_backend: str) -> None:
    """Clients of candidates of FOCA's backend list get the API path."""
    [backend] = backends.get_backends()
    assert backends.client_for(backend).api_path == "/v1"


def test_api_path_at_root(
    configured: None, post: Callable[[FakeResponse | Exception], FakePost]
) -> None:
    """The path `/` means that the TES API is at the URL of the backend."""
    conf = get_custom_config(CustomConfig).tes
    conf.backends = Tes.model_validate(
        {
            "backends": [
                {"type": "ga4gh-tes", "url": NONE_URL, "auth": "none", "api_path": "/"}
            ]
        }
    ).backends
    fake = post(FakeResponse({}))
    backends.create_client(host=NONE_URL).service_info()
    assert fake.sent[0][0] == f"{NONE_URL}/service-info"


def test_api_path_default(
    configured: None, post: Callable[[FakeResponse | Exception], FakePost]
) -> None:
    """Other backends use the path of the TES specification."""
    fake = post(FakeResponse({"id": "remote-1"}))
    create_task(backends.create_client(host=NONE_URL))
    assert fake.sent[0][0] == f"{NONE_URL}/ga4gh/tes/v1/tasks"


@pytest.mark.parametrize(
    "path",
    [
        "",
        "v1",
        "/v1?a=b",
        "/v1#a",
        "/v1/../tasks",
        "/./v1",
        "/v 1",
        "//v1",
        "/v1\n",
        "//",
        "///",
        "/v1//",
    ],
)
def test_api_path_invalid(path: str) -> None:
    """API paths must be absolute, and can't change anything but the path."""
    entry = {"type": "ga4gh-tes", "url": NONE_URL, "auth": "none", "api_path": path}
    with pytest.raises(pydantic.ValidationError):
        Tes.model_validate({"backends": [entry]})


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("api/v1", "must be absolute"),
        ("/v1?a=b", "unreserved characters"),
        ("/v1/../tasks", "unreserved characters"),
    ],
)
def test_api_path_reason_survives_foca(path: str, reason: str) -> None:
    """FOCA hides messages that quote the input, so these must not."""
    entry = {"type": "ga4gh-tes", "url": NONE_URL, "auth": "none", "api_path": path}
    with pytest.raises(pydantic.ValidationError) as exc_info:
        Tes.model_validate({"backends": [entry]})
    assert reason in describe_validation_error(exc_info.value)


@pytest.mark.parametrize(
    ("client_credentials", "reason"),
    [
        ({"issuer": "http://hunter2.example.org/"}, "not allowed"),
        ({"issuer": "https://user:hunter2@idp.example.org:x/"}, "Invalid URL"),
        ({"token_endpoint": "http://hunter2.example.org/t"}, "not allowed"),
        ({"token_endpoint": "hunter2"}, "without scheme or host"),
        ({"issuer": "https://user:hunter2@idp.example.org/"}, "user info"),
        ({"issuer": "http://user:hunter2@idp.example.org/"}, "user info"),
        ({"issuer": "https://@idp.example.org/"}, "user info"),
        ({"token_endpoint": "https://user:hunter2@idp.example.org/t"}, "user info"),
    ],
)
def test_identity_provider_errors_hide_urls(
    client_credentials: dict[str, str], reason: str
) -> None:
    """Messages of the model's validators, which FOCA shows, have no URLs."""
    with pytest.raises(pydantic.ValidationError) as exc_info:
        Tes.model_validate({"client_credentials": client_credentials})
    message = describe_validation_error(exc_info.value)
    assert reason in message
    assert "hunter2" not in message


def test_api_path_only_of_tes_instances() -> None:
    """Registries have no API path: discovered backends use the default one."""
    entry = {
        "type": "ga4gh-service-registry",
        "url": "https://registry.example.org",
        "auth": "none",
        "api_path": "/v1",
    }
    with pytest.raises(pydantic.ValidationError, match="api_path"):
        Tes.model_validate({"backends": [entry]})


def test_client_timeout(configured: None) -> None:
    """Requests to backends time out after `custom.tes.timeout` seconds.

    Connecting times out after 5 seconds, at most.
    """
    get_custom_config(CustomConfig).tes.timeout = 120
    assert request_kwargs(NONE_URL)["timeout"] == (5, 120)
    entry = ServiceEntry(type="ga4gh-tes", url=BACKEND_URL, auth="none")
    client = backends.TesClient(
        url=BACKEND_URL, backend=entry.backend(), entry=entry, timeout=3
    )
    assert client._request_params()["timeout"] == (3, 3)


def test_create_task_once(post: Callable[..., FakePost]) -> None:
    """Tasks are created with a single request, to the API path."""
    fake = post(FakeResponse({"id": "remote-1"}))
    client = backends.create_client(host=f"{NONE_URL}/")
    assert create_task(client) == "remote-1"
    ((url, kwargs),) = fake.sent
    assert url == f"{NONE_URL}/ga4gh/tes/v1/tasks"
    assert kwargs["data"] == TASK.as_json()
    assert kwargs["timeout"] == (5, 15)
    assert kwargs["allow_redirects"] is False


def test_cancel_task_once(post: Callable[..., FakePost]) -> None:
    """Tasks are canceled with a single request; their identifier is quoted."""
    fake = post(FakeResponse({}))
    backends.create_client(host=NONE_URL).cancel_task("remote/1?x")
    ((url, kwargs),) = fake.sent
    assert url == f"{NONE_URL}/ga4gh/tes/v1/tasks/remote%2F1%3Fx:cancel"
    assert "data" not in kwargs
    assert kwargs["allow_redirects"] is False


class RedirectingHandler(BaseHTTPRequestHandler):
    """Handler of a local server that redirects `POST` requests.

    `GET` requests (e.g., of followed redirects) get a list of tasks, as if
    they were confirmations.

    Attributes:
        methods: Methods of the requests received.
    """

    methods: ClassVar[list[str]] = []

    def do_POST(self) -> None:
        """Redirect."""
        self.methods.append("POST")
        self.send_response(302)
        self.send_header("Location", "/login")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        """Answer with an empty list of tasks."""
        self.methods.append("GET")
        body = b'{"id": "login", "tasks": []}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        """Log nothing."""


def test_post_redirect_not_followed(
    configured: None, loopback: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Redirects of `POST` requests are not followed, but are rejections.

    E.g., of authentication gateways, whose login page would be taken for
    a confirmation.
    """
    monkeypatch.setattr(RedirectingHandler, "methods", [])
    server = ThreadingHTTPServer(("127.0.0.1", 0), RedirectingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}"
        conf = get_custom_config(CustomConfig).tes
        conf.backends = BackendListConfig(
            [
                *conf.backends.root,
                ServiceEntry(
                    type="ga4gh-tes", url=url, url_schemes=["http"], auth="none"
                ),
            ]
        )
        client = backends.create_client(host=url)
        with pytest.raises(requests.HTTPError, match="status 302"):
            create_task(client)
        with pytest.raises(requests.HTTPError, match="status 302"):
            client.cancel_task("remote-1")
    finally:
        server.shutdown()
        server.server_close()
    assert RedirectingHandler.methods == ["POST", "POST"]


class TaskHandler(BaseHTTPRequestHandler):
    """Handler of a local server that serves a large task."""

    def do_GET(self) -> None:
        """Serve the task."""
        body = json.dumps(
            {"id": "remote-1", "state": "COMPLETE", "name": "x" * 5000}
        ).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        """Accept a task, with a large answer."""
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.do_GET()

    def log_message(self, format: str, *args: Any) -> None:
        """Log nothing."""


@pytest.fixture
def task_server(configured: None, loopback: None) -> Iterator[str]:
    """URL of a local server with a large task, configured as a backend."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), TaskHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    conf = get_custom_config(CustomConfig).tes
    conf.backends = BackendListConfig(
        [
            *conf.backends.root,
            ServiceEntry(type="ga4gh-tes", url=url, url_schemes=["http"], auth="none"),
        ]
    )
    yield url
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("view", ["MINIMAL", "BASIC", "FULL"])
def test_response_size_limit(
    task_server: str, caplog: pytest.LogCaptureFixture, view: str
) -> None:
    """Responses are not read beyond `custom.tes.max_response_size` bytes.

    E.g., tasks in the view `FULL`, which hold logs of any size; the request
    fails, with an error in the logs.
    """
    client = backends.create_client(host=task_server)
    assert client.get_task("remote-1", view=view).name == "x" * 5000
    # below the minimum of the setting, so that the task is too large (the
    # config of each test is new)
    get_custom_config(CustomConfig).tes.max_response_size = 1000
    client = backends.create_client(host=task_server)
    with pytest.raises(BackendResponseTooLarge, match="larger than 1000 bytes"):
        client.get_task("remote-1", view=view)
    assert not backends.not_sent(BackendResponseTooLarge("x"))
    (record,) = [r for r in caplog.records if r.levelname == "ERROR"]
    assert "custom.tes.max_response_size" in record.getMessage()
    assert task_server in record.getMessage()


def test_response_size_limit_post(
    task_server: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Tasks whose creation is answered with too much are of unknown outcome."""
    get_custom_config(CustomConfig).tes.max_response_size = 1000
    client = backends.create_client(host=task_server)
    with pytest.raises(BackendOutcomeUnknown) as info:
        create_task(client)
    assert info.value.reason == "response_too_large"
    assert isinstance(info.value.__cause__, BackendResponseTooLarge)
    (record,) = [r for r in caplog.records if r.levelname == "ERROR"]
    assert "larger than 1000 bytes" in record.getMessage()


def test_read_limited_stops() -> None:
    """Bodies are read up to the limit and a part more, not to their end."""
    response = FakeResponse({"name": "x" * 10 * backends.RESPONSE_CHUNK_SIZE})
    with pytest.raises(BackendResponseTooLarge):
        backends.read_limited(response, max_size=1000)  # type: ignore[arg-type]
    size = len(json.dumps(response.body))
    assert len(response.raw.data) == size - 1001


@pytest.mark.parametrize("status", [302, 400, 404, 413, 500])
def test_read_limited_error_status(status: int) -> None:
    """Large answers with error statuses are cut off; their status decides.

    E.g., error pages of gateways, so that refusals stay refusals.
    """
    response = FakeResponse({"error": "x" * 5000}, status_code=status)
    read = backends.read_limited(response, max_size=1000)  # type: ignore[arg-type]
    assert read is response
    assert len(response._content) == 1000  # type: ignore[attr-defined]


class LargeRedirectHandler(BaseHTTPRequestHandler):
    """Handler of a local server that redirects with a large body."""

    def do_GET(self) -> None:
        """Redirect to the task, or serve it."""
        if self.path == "/final":
            body = json.dumps({"id": "remote-1", "state": "COMPLETE"}).encode()
            self.send_response(200)
        else:
            body = b"x" * 5000
            self.send_response(302)
            self.send_header("Location", "/final")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        """Log nothing."""


def test_response_size_limit_redirect(
    configured: None, loopback: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bodies of redirects that are followed are not read.

    `requests` reads them as a whole before it follows them, and keeps them.
    """
    server = ThreadingHTTPServer(("127.0.0.1", 0), LargeRedirectHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}"
        conf = get_custom_config(CustomConfig).tes
        conf.backends = BackendListConfig(
            [
                *conf.backends.root,
                ServiceEntry(
                    type="ga4gh-tes", url=url, url_schemes=["http"], auth="none"
                ),
            ]
        )
        conf.max_response_size = 1000
        client = backends.create_client(host=url)
        response = client._request("GET", f"{url}/start", timeout=(5, 5))
    finally:
        server.shutdown()
        server.server_close()
    assert response.json() == {"id": "remote-1", "state": "COMPLETE"}
    (redirect,) = response.history
    assert redirect.status_code == 302
    assert redirect.content == b""


class AuthRecordingHandler(BaseHTTPRequestHandler):
    """Handler of a local server that records the credentials it gets."""

    received: ClassVar[list[tuple[str, str | None]]] = []

    def do_GET(self) -> None:
        """Record the credentials; redirect, or serve a task."""
        self.received.append((self.path, self.headers.get("Authorization")))
        if self.path == "/redirect":
            body = b""
            self.send_response(302)
            self.send_header("Location", "/final")
        else:
            body = json.dumps({"id": "remote-1", "state": "COMPLETE"}).encode()
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        """Log nothing."""


@pytest.fixture
def netrc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A `.netrc` file with credentials for all hosts of the tests.

    The local test servers, and the hosts of redirects.
    """
    path = tmp_path / ".netrc"
    path.write_text(
        "machine 127.0.0.1 login netrc password secret\n"
        "machine a.example.org login netrc password secret\n"
        "machine b.example.org login netrc password secret\n"
    )
    path.chmod(0o600)
    monkeypatch.setenv("NETRC", str(path))
    assert requests.utils.get_netrc_auth("http://127.0.0.1/") == ("netrc", "secret")


@pytest.mark.parametrize(
    "credentials, expected",
    [
        ({}, None),
        ({"headers": {"Authorization": "Bearer token-1"}}, "Bearer token-1"),
        ({"auth": ("user", "pass")}, "Basic dXNlcjpwYXNz"),
    ],
)
def test_netrc_ignored(
    configured: None,
    loopback: None,
    netrc: None,
    monkeypatch: pytest.MonkeyPatch,
    credentials: dict[str, Any],
    expected: str | None,
) -> None:
    """Requests get no credentials of `.netrc`, also not after redirects.

    Neither without credentials nor instead of their own.
    """
    monkeypatch.setattr(AuthRecordingHandler, "received", [])
    server = ThreadingHTTPServer(("127.0.0.1", 0), AuthRecordingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}"
        conf = get_custom_config(CustomConfig).tes
        conf.backends = BackendListConfig(
            [
                *conf.backends.root,
                ServiceEntry(
                    type="ga4gh-tes", url=url, url_schemes=["http"], auth="none"
                ),
            ]
        )
        client = backends.create_client(host=url)
        response = client._request(
            "GET", f"{url}/redirect", timeout=(5, 5), **credentials
        )
    finally:
        server.shutdown()
        server.server_close()
    assert response.status_code == 200
    assert AuthRecordingHandler.received == [
        ("/redirect", expected),
        ("/final", expected),
    ]


A_URL = "https://a.example.org/x"


@pytest.mark.parametrize(
    "source, target, sent, expected",
    [
        (A_URL, "https://a.example.org/final", "Bearer token-1", "Bearer token-1"),
        (
            "http://a.example.org/x",
            "https://a.example.org/final",
            "Bearer token-1",
            "Bearer token-1",
        ),
        (A_URL, "https://b.example.org/final", "Bearer token-1", None),
        (A_URL, "https://a.example.org:8443/final", "Bearer token-1", None),
        (A_URL, "http://a.example.org/final", "Bearer token-1", None),
        (A_URL, "https://a.example.org/final", None, None),
        (A_URL, "https://b.example.org/final", None, None),
    ],
)
def test_session_redirect_credentials(
    netrc: None, source: str, target: str, sent: str | None, expected: str | None
) -> None:
    """Redirects keep credentials on the same host and port, and add none.

    Also from `http` to `https` on the default ports; never from `.netrc`,
    which has credentials for all of these hosts.
    """
    response = requests.Response()
    response.request = requests.Request("GET", source).prepare()
    headers = {} if sent is None else {"Authorization": sent}
    prepared = requests.Request("GET", target, headers=headers).prepare()
    backends.BackendSession().rebuild_auth(prepared, response)
    assert prepared.headers.get("Authorization") == expected


def test_no_credentials_netrc(netrc: None) -> None:
    """Requests with `NO_CREDENTIALS` get none from `.netrc` (e.g., of the IdP)."""
    assert backends.NO_CREDENTIALS
    for method in ("GET", "POST"):
        request = requests.Request(
            method, "http://127.0.0.1/token", auth=backends.NO_CREDENTIALS
        )
        assert (
            "Authorization" not in requests.Session().prepare_request(request).headers
        )


def test_session_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Proxies and CA certificates of the environment still apply."""
    for name in ("https_proxy", "HTTPS_PROXY"):
        monkeypatch.setenv(name, "http://proxy.example.org:3128")
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/etc/ssl/ca.pem")
    settings = backends.BackendSession().merge_environment_settings(
        "https://tes.example.org/", proxies={}, stream=None, verify=None, cert=None
    )
    assert settings["proxies"]["https"] == "http://proxy.example.org:3128"
    assert settings["verify"] == "/etc/ssl/ca.pem"


class DrippingHandler(BaseHTTPRequestHandler):
    """Handler of a local server that sends its answer slowly."""

    def do_GET(self) -> None:
        """Send a byte at a time, within the timeout of reading."""
        self.send_response(200)
        self.send_header("Content-Length", "1000000")
        self.end_headers()
        try:
            for _ in range(1000):
                self.wfile.write(b"x")
                self.wfile.flush()
                time.sleep(0.01)
        except OSError:
            return

    def log_message(self, format: str, *args: Any) -> None:
        """Log nothing."""


def test_read_limited_deadline(loopback: None) -> None:
    """Responses that take too long as a whole are not read to their end."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), DrippingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        response = requests.get(
            f"http://127.0.0.1:{server.server_address[1]}", stream=True, timeout=5
        )
        started = time.monotonic()
        with pytest.raises(requests.Timeout, match=r"0\.1 seconds"):
            backends.read_limited(response, max_size=1 << 20, timeout=0.1)
        assert time.monotonic() - started < 2
    finally:
        server.shutdown()
        server.server_close()


def test_read_limited_connection_lost(
    task_server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Errors while reading are those of `requests`, as for other requests."""
    response = requests.request("GET", task_server, stream=True, timeout=5)

    def fail(*args: Any, **kwargs: Any) -> bytes:
        """Fail."""
        raise ProtocolError("lost")

    monkeypatch.setattr(response.raw, "read1", fail)
    with pytest.raises(requests.ConnectionError, match="lost"):
        backends.read_limited(response, max_size=1 << 20, timeout=5)


def test_get_task_once(
    configured: None, idp: FakeIdp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tasks are got with a single request; their identifier is quoted."""
    sent: list[str] = []

    def fake_request(method: str, url: str, **kwargs: Any) -> FakeResponse:
        """Record the request, and fail."""
        sent.append(url)
        return FakeResponse({}, status_code=404)

    monkeypatch.setattr(backends, "backend_request", fake_request)
    with pytest.raises(requests.HTTPError):
        backends.create_client(host=NONE_URL).get_task("remote/1")
    assert sent == [f"{NONE_URL}/ga4gh/tes/v1/tasks/remote%2F1"]


def test_get_task_unknown_fields(
    configured: None, idp: FakeIdp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fields that py-tes doesn't know are dropped, at all levels of a task."""
    body = {
        "id": "remote-1",
        "state": "COMPLETE",
        "author": None,
        "inputs": [{"url": "s3://a/b", "path": "/b", "extra": 1}],
        "outputs": [{"url": "s3://a/c", "path": "/c", "extra": 1}],
        "resources": {"cpu_cores": 1, "extra": 1},
        "executors": [{"image": "alpine", "command": ["true"], "extra": 1}],
        "tags": {"extra": "kept"},
        "logs": [
            {
                "extra": 1,
                "metadata": {"extra": "kept"},
                "logs": [{"exit_code": 0, "stdout": "out", "extra": 1}],
                "outputs": [
                    {"url": "s3://a/c", "path": "/c", "size_bytes": "1", "x": 1}
                ],
                "system_logs": ["log"],
            }
        ],
    }

    def fake_request(method: str, url: str, **kwargs: Any) -> FakeResponse:
        """Serve the task."""
        return FakeResponse(body)

    monkeypatch.setattr(backends, "backend_request", fake_request)
    task = backends.create_client(host=NONE_URL).get_task("remote-1")
    assert task.state == "COMPLETE"
    assert task.tags == {"extra": "kept"}
    assert task.inputs[0].url == "s3://a/b"
    assert task.outputs[0].path == "/c"
    assert task.resources.cpu_cores == 1
    assert task.executors[0].image == "alpine"
    log = task.logs[0]
    assert log.metadata == {"extra": "kept"}
    assert log.system_logs == ["log"]
    assert log.logs[0].stdout == "out"
    assert log.outputs[0].size_bytes == 1


@pytest.mark.parametrize("value", [None, "task", 1])
def test_known_fields_no_object(value: Any) -> None:
    """Values that are no objects are left to py-tes."""
    assert backends.known_fields(value) == value


def test_known_fields_nested_lists() -> None:
    """Lists of lists, which are invalid, are not searched, however deep."""
    nested: list[Any] = []
    for _ in range(100_000):
        nested = [nested]
    assert backends.known_fields({"inputs": nested}) == {"inputs": nested}


def test_known_fields_not_changed() -> None:
    """The task as served is not changed."""
    body = {"id": "remote-1", "author": None, "logs": [{"extra": 1}]}
    expected = deepcopy(body)
    assert backends.known_fields(body) == {"id": "remote-1", "logs": [{}]}
    assert body == expected


@pytest.mark.parametrize("model", [tes.Task, tes.models.TaskLog])
def test_nested_models_complete(model: type) -> None:
    """All fields of py-tes's models that hold objects are mapped."""
    nested = {}
    for name, hint in get_type_hints(model).items():
        for arg in get_args(hint):
            found = [arg, *get_args(arg)]
            classes = [item for item in found if isinstance(item, type)]
            for cls in classes:
                if issubclass(cls, tes.models.Base):
                    nested[name] = cls
    assert backends._NESTED_MODELS[model] == nested


def test_get_task_camel_case(
    configured: None, idp: FakeIdp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fields in camel case, which py-tes converts, are kept."""

    def fake_request(method: str, url: str, **kwargs: Any) -> FakeResponse:
        """Serve the task."""
        return FakeResponse(
            {
                "id": "remote-1",
                "state": "COMPLETE",
                "creationTime": "2026-11-04T12:00:00+00:00",
                "logs": None,
            }
        )

    monkeypatch.setattr(backends, "backend_request", fake_request)
    task = backends.create_client(host=NONE_URL).get_task("remote-1")
    assert task.creation_time is not None
    assert task.logs is None


@pytest.mark.parametrize("status", [500, 502, 504, 599])
def test_post_server_error(post: Callable[..., FakePost], status: int) -> None:
    """Server errors leave the outcome unknown; requests aren't sent again."""
    fake = post(FakeResponse({"id": "remote-1"}, status_code=status))
    client = backends.create_client(host=NONE_URL)
    with pytest.raises(BackendOutcomeUnknown, match=f"status {status}") as info:
        create_task(client)
    assert info.value.reason == f"http_{status}"
    with pytest.raises(BackendOutcomeUnknown):
        client.cancel_task("remote-1")
    assert len(fake.sent) == 2


def test_create_task_unavailable(post: Callable[..., FakePost]) -> None:
    """`503` to a new task is a refusal by default (#575); sent once.

    So that the next backend is tried; the reason is `http_503`.
    """
    fake = post(FakeResponse({"id": "remote-1"}, status_code=503))
    with pytest.raises(requests.HTTPError, match="status 503") as info:
        create_task(backends.create_client(host=NONE_URL))
    assert backends.forward_reason(info.value) == "http_503"
    assert len(fake.sent) == 1


def test_cancel_task_unavailable(post: Callable[..., FakePost]) -> None:
    """`503` to a cancel leaves its outcome unknown, as before (#575)."""
    post(FakeResponse({}, status_code=503))
    with pytest.raises(BackendOutcomeUnknown, match="status 503"):
        backends.create_client(host=NONE_URL).cancel_task("remote-1")


def use_refusal_statuses(statuses: list[int] | None) -> None:
    """Configure the backend `NONE_URL` with refusal statuses, if given.

    Args:
        statuses: `refusal_statuses` of its entry; `None` to leave it out.
    """
    entry: dict[str, Any] = {"type": "ga4gh-tes", "url": NONE_URL, "auth": "none"}
    if statuses is not None:
        entry["refusal_statuses"] = statuses
    get_custom_config(CustomConfig).tes.backends = Tes.model_validate(
        {"backends": [entry]}
    ).backends


@pytest.mark.parametrize(
    "statuses, status, refused",
    [
        (None, 503, True),
        (None, 502, False),
        ([], 503, False),
        ([502, 503], 502, True),
        ([502, 503], 503, True),
        ([502], 503, False),
        ([500, 504], 504, True),
    ],
)
def test_create_task_refusal_statuses(
    post: Callable[..., FakePost],
    statuses: list[int] | None,
    status: int,
    refused: bool,
) -> None:
    """The refusal statuses of a backend's entry are refusals of new tasks."""
    use_refusal_statuses(statuses)
    fake = post(FakeResponse({"id": "remote-1"}, status_code=status))
    client = backends.create_client(host=NONE_URL)
    expected = requests.HTTPError if refused else BackendOutcomeUnknown
    with pytest.raises(expected, match=f"status {status}"):
        create_task(client)
    # never for cancels
    with pytest.raises(BackendOutcomeUnknown):
        client.cancel_task("remote-1")
    assert len(fake.sent) == 2


def test_refusal_statuses_entries() -> None:
    """Entries of proTES have their setting (default `503`); FOCA's the default."""
    entry = ServiceEntry(type="ga4gh-tes", url="https://tes.example.org")
    assert backends.refusal_statuses(entry) == frozenset({503})
    service = TesServiceEntry(
        type="ga4gh-tes", url="https://tes.example.org", refusal_statuses=[]
    )
    assert backends.refusal_statuses(service) == frozenset()
    registry = TesRegistryEntry(
        type="ga4gh-service-registry",
        url="https://registry.example.org",
        refusal_statuses=[502, 503],
    )
    assert backends.refusal_statuses(registry) == frozenset({502, 503})
    assert TesServiceEntry(
        type="ga4gh-tes", url="https://tes.example.org"
    ).refusal_statuses == [503]


@pytest.mark.parametrize("status", [200, 404, 499, 600, True])
@pytest.mark.parametrize("model", [TesServiceEntry, TesRegistryEntry])
def test_refusal_statuses_invalid(model: type[Any], status: Any) -> None:
    """Only server errors (5xx) can be refusals; others are refusals anyway."""
    entry_type = "ga4gh-tes" if model is TesServiceEntry else "ga4gh-service-registry"
    with pytest.raises(pydantic.ValidationError, match="refusal_statuses"):
        model(type=entry_type, url="https://tes.example.org", refusal_statuses=[status])


@pytest.mark.parametrize("model", [TesServiceEntry, TesRegistryEntry])
def test_refusal_statuses_duplicates(model: type[Any]) -> None:
    """Statuses listed twice are rejected, as the chart's schema does."""
    entry_type = "ga4gh-tes" if model is TesServiceEntry else "ga4gh-service-registry"
    with pytest.raises(pydantic.ValidationError, match="more than once: 503"):
        model(
            type=entry_type,
            url="https://tes.example.org",
            refusal_statuses=[503, 502, 503],
        )


def create(client: backends.TesClient) -> None:
    """Create a task."""
    create_task(client)


def cancel(client: backends.TesClient) -> None:
    """Cancel a task."""
    client.cancel_task("remote-1")


@pytest.mark.parametrize("status", [302, 400, 401, 403, 404])
@pytest.mark.parametrize("action", [create, cancel])
def test_post_rejected(
    post: Callable[..., FakePost],
    status: int,
    action: Callable[[backends.TesClient], None],
) -> None:
    """Other errors (and redirects) are rejections; requests aren't sent again."""
    fake = post(FakeResponse({}, status_code=status))
    with pytest.raises(requests.HTTPError, match=f"status {status}") as info:
        action(backends.create_client(host=NONE_URL))
    assert info.value.response.status_code == status
    assert len(fake.sent) == 1


@pytest.mark.parametrize("status", [400, 413])
@pytest.mark.parametrize("action", [create, cancel])
def test_post_rejected_large(
    post: Callable[..., FakePost],
    status: int,
    action: Callable[[backends.TesClient], None],
) -> None:
    """Refusals with bodies over the limit are refusals, not unknown outcomes."""
    get_custom_config(CustomConfig).tes.max_response_size = 1000
    post(FakeResponse({"error": "x" * 5000}, status_code=status))
    with pytest.raises(requests.HTTPError, match=f"status {status}"):
        action(backends.create_client(host=NONE_URL))


@pytest.mark.parametrize("body", [None, [], {}, {"id": ""}, {"id": 1}])
def test_create_task_no_id(post: Callable[..., FakePost], body: Any) -> None:
    """Tasks accepted without an identifier have an unknown outcome."""
    post(FakeResponse(body))
    with pytest.raises(BackendOutcomeUnknown, match="without an identifier"):
        create_task(backends.create_client(host=NONE_URL))


@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectTimeout("connect timeout"),
        wrapped(NewConnectionError(None, "refused"), requests.ConnectionError),  # type: ignore[arg-type]
        wrapped(
            NameResolutionError("tes.example.org", None, socket.gaierror()),  # type: ignore[arg-type]
            requests.ConnectionError,
        ),
        wrapped(
            SSLError(ssl.SSLCertVerificationError("certificate verify failed")),
            requests.exceptions.SSLError,
        ),
        requests.exceptions.InvalidHeader("invalid header"),
    ],
)
@pytest.mark.parametrize("action", [create, cancel])
def test_post_not_sent(
    post: Callable[..., FakePost],
    error: Exception,
    action: Callable[[backends.TesClient], None],
) -> None:
    """Requests that certainly weren't received fail as they are."""
    fake = post(error)
    with pytest.raises(type(error)):
        action(backends.create_client(host=NONE_URL))
    assert len(fake.sent) == 1


@pytest.mark.parametrize(
    "error",
    [
        requests.ReadTimeout("read timeout"),
        wrapped(
            ReadTimeoutError(None, "/", "read timed out"),  # type: ignore[arg-type]
            requests.ConnectionError,
        ),
        requests.ConnectionError(
            ProtocolError("Connection aborted.", ConnectionResetError())
        ),
        wrapped(SSLError("EOF occurred"), requests.exceptions.SSLError),
        requests.exceptions.ChunkedEncodingError("incomplete"),
    ],
)
def test_post_maybe_received(post: Callable[..., FakePost], error: Exception) -> None:
    """Requests that may have been received have an unknown outcome."""
    fake = post(error)
    with pytest.raises(BackendOutcomeUnknown, match=type(error).__name__) as info:
        create_task(backends.create_client(host=NONE_URL))
    assert info.value.__cause__ is error
    assert len(fake.sent) == 1


def test_post_no_credentials(post: Callable[..., FakePost]) -> None:
    """Without credentials, nothing is sent."""
    fake = post(FakeResponse({"id": "remote-1"}))
    with pytest.raises(BackendAuthError):
        create_task(backends.create_client(host=f"{BACKEND_URL}/basic"))
    assert not fake.sent


def test_not_sent_refused(loopback: None) -> None:
    """Refused connections are recognized, as `requests` raises them.

    The port is free, unless another process took it in the meantime.
    """
    with socket.socket() as sock:
        # a port that nothing listens on
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        with pytest.raises(requests.ConnectionError, match="refused") as info:
            requests.post(f"http://127.0.0.1:{port}/", timeout=5)
    assert backends.not_sent(info.value)


@pytest.mark.parametrize(
    "task_id, quoted",
    [
        ("remote-1", "remote-1"),
        ("a/b?c#d", "a%2Fb%3Fc%23d"),
        (".", "%2E"),
        ("..", "%2E%2E"),
        ("...", "..."),
    ],
)
def test_quote_id(task_id: str, quoted: str) -> None:
    """Identifiers of tasks can't change the path of requests."""
    assert backends.quote_id(task_id) == quoted


def test_not_sent_cyclic() -> None:
    """Exceptions whose causes form a cycle are checked once each."""
    first = requests.ConnectionError("first")
    second = ValueError("second")
    first.__cause__ = second
    second.__context__ = first
    assert not backends.not_sent(first)


def test_forward_outbound(
    post: Callable[..., FakePost], idp: FakeIdp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tasks are relayed as the plugins prepared the request.

    With its method, path, query and headers; credentials are added after
    the plugins, and connecting times out within the time left.
    """
    fake = post(FakeResponse({"id": "remote-1"}))
    fake.answer.headers = {"X-Remote": "yes"}  # type: ignore[union-attr]
    client = backends.create_client(host=f"{BACKEND_URL}/token")
    request = OutboundRequest(
        backend=client.backend,
        method="PUT",
        path="/other/tasks",
        query={"x": ["1"]},
        headers=Headers({"X-Plugin": "a", "Authorization": "Bearer plugin"}),
    )
    task_id, response = client.forward(request, TASK, connect_timeout=2)
    assert task_id == "remote-1"
    assert response.status == 200
    assert response.headers["x-remote"] == "yes"
    assert response.payload == {"id": "remote-1"}
    ((url, kwargs),) = fake.sent
    assert fake.methods == ["PUT"]
    assert url == f"{BACKEND_URL}/token/other/tasks"
    assert kwargs["params"] == {"x": ["1"]}
    assert kwargs["headers"]["X-Plugin"] == "a"
    assert kwargs["headers"]["Authorization"] == "Bearer token-1"
    assert kwargs["timeout"] == (pytest.approx(2, abs=0.5), 15)


def test_forward_auth_chosen(post: Callable[..., FakePost], idp: FakeIdp) -> None:
    """Plugins may drop the credentials of a backend, but not choose others.

    Without credentials of proTES, the plugin's `Authorization` is sent.
    """
    fake = post(FakeResponse({"id": "remote-1"}))
    plugin_header = Headers({"Authorization": "Bearer plugin"})
    client = backends.create_client(host=f"{BACKEND_URL}/token")
    assert create_task(client, auth="none", headers=plugin_header) == "remote-1"
    none = backends.create_client(host=NONE_URL)
    for auth in ("client_credentials", "basic", "other"):
        assert create_task(none, auth=auth, headers=plugin_header) == "remote-1"
    assert [kwargs["headers"]["Authorization"] for _, kwargs in fake.sent] == [
        "Bearer plugin"
    ] * 4
    assert not any(kwargs.get("auth") for _, kwargs in fake.sent)


def test_request_params_unknown_auth() -> None:
    """Credentials that aren't configured are refused before anything is sent."""
    client = backends.create_client(host=NONE_URL)
    with pytest.raises(BackendAuthError, match="No Basic credentials"):
        client._request_params(auth="basic")
    with pytest.raises(BackendAuthError, match="Unknown credentials"):
        client._request_params(auth="other")


def test_forward_no_time_left(post: Callable[..., FakePost]) -> None:
    """Without time left to connect, nothing is sent (not accepted)."""
    fake = post(FakeResponse({"id": "remote-1"}))
    client = backends.create_client(host=NONE_URL)
    request = OutboundRequest(
        backend=client.backend, method="POST", path="/ga4gh/tes/v1/tasks"
    )
    with pytest.raises(requests.ConnectTimeout, match="No time left"):
        client.forward(request, TASK, connect_timeout=0)
    assert not fake.sent
    assert backends.forward_reason(requests.ConnectTimeout()) == "connect_timeout"


def test_forward_token_takes_time(
    post: Callable[..., FakePost], idp: FakeIdp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Time taken to get a token counts: without time left, nothing is sent."""
    fake = post(FakeResponse({"id": "remote-1"}))
    times = [100.0]

    def monotonic() -> float:
        """Get the time; getting the token takes 3 seconds."""
        now = times[0]
        times[0] += 3
        return now

    monkeypatch.setattr(backends.time, "monotonic", monotonic)
    client = backends.create_client(host=f"{BACKEND_URL}/token")
    request = OutboundRequest(
        backend=client.backend, method="POST", path="/ga4gh/tes/v1/tasks"
    )
    with pytest.raises(requests.ConnectTimeout, match="No time left"):
        client.forward(request, TASK, connect_timeout=2)
    assert not fake.sent


def test_forward_bad_response_header(post: Callable[..., FakePost]) -> None:
    """Headers of an accepted task that FOCA refuses are left out, not fatal."""
    fake = post(FakeResponse({"id": "remote-1"}))
    fake.answer.headers = {"X-Bad": "a\x00b", "X-Good": "yes"}  # type: ignore[union-attr]
    client = backends.create_client(host=NONE_URL)
    request = OutboundRequest(
        backend=client.backend, method="POST", path="/ga4gh/tes/v1/tasks"
    )
    task_id, response = client.forward(request, TASK)
    assert task_id == "remote-1"
    assert response.headers["x-good"] == "yes"
    assert "x-bad" not in response.headers


def test_client_for_unknown(configured: None) -> None:
    """Backends without entry (e.g., after a config change) have no client."""
    entry = ServiceEntry(type="ga4gh-tes", url="https://unknown.example.org")
    with pytest.raises(BackendNotConfigured, match="unknown"):
        backends.client_for(entry.backend())
    known = backends.get_backends()[0]
    assert backends.client_for(known).backend == known


def _http_error(status: int | None) -> requests.HTTPError:
    """Get an HTTP error, with a response of a status if given."""
    if status is None:
        return requests.HTTPError("rejected")
    return requests.HTTPError(
        "rejected",
        response=FakeResponse({}, status_code=status),  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    "error, reason",
    [
        (BackendOutcomeUnknown("x", reason="read_timeout"), "read_timeout"),
        (BackendOutcomeUnknown("x"), "outcome_unknown"),
        (_http_error(403), "http_403"),
        (_http_error(None), "rejected"),
        (BackendAuthError("x"), "no_credentials"),
        (BackendNotConfigured("x"), "unknown_backend"),
        (ValueError("x"), "invalid_backend"),
        (BackendAddressNotAllowed("x"), "address_not_allowed"),
        (requests.ConnectTimeout("x"), "connect_timeout"),
        (requests.ConnectionError("x"), "connect_error"),
    ],
)
def test_forward_reason(error: Exception, reason: str) -> None:
    """Failed attempts get reason codes for the plugin engine."""
    assert backends.forward_reason(error) == reason


@pytest.mark.parametrize(
    "error, reason",
    [
        (requests.ReadTimeout("read timeout"), "read_timeout"),
        (requests.exceptions.ChunkedEncodingError("incomplete"), "connection_lost"),
    ],
)
def test_outcome_unknown_reason(
    post: Callable[..., FakePost], error: Exception, reason: str
) -> None:
    """Unknown outcomes have the reason of the error."""
    post(error)
    with pytest.raises(BackendOutcomeUnknown) as info:
        create_task(backends.create_client(host=NONE_URL))
    assert info.value.reason == reason


def test_forward_nested_response(
    post: Callable[..., FakePost], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Too deeply nested JSON of an accepted task leaves the outcome unknown."""
    fake = post(FakeResponse({"id": "remote-1"}))

    def nested() -> Any:
        """Fail as `json` does for too deeply nested documents."""
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(fake.answer, "json", nested)
    client = backends.create_client(host=NONE_URL)
    with pytest.raises(BackendOutcomeUnknown) as info:
        create_task(client)
    assert info.value.reason == "no_task_id"
