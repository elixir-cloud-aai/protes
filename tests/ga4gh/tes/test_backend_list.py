"""Tests of the backend list of proTES: configured and discovered TES backends.

Discovery itself (registry reads, selection, caching) is FOCA's
(:py:mod:`foca.plugins.backends`) and tested there; these tests cover how
proTES uses it, with a fake registry and fake DNS.
"""

from collections.abc import Iterator
import json
import socket
import ssl
import threading
from typing import Any
from urllib.parse import urlsplit

from connexion import FlaskApp
from flask.testing import FlaskClient
from foca import get_config, get_custom_config
from foca.plugins import OutboundRequest
from foca.plugins.backends import BackendListConfig, registry
from foca.utils import http
from foca.utils.http import AddressNotAllowed, HostNotResolved
from pydantic import ValidationError
import pytest
import requests
import tes
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError

from pro_tes.config_models import (
    DEFAULT_API_PATH,
    ClientCredentials,
    CustomConfig,
    Tes,
)
from pro_tes.exceptions import (
    BackendAddressNotAllowed,
    BackendAuthError,
    BackendNotConfigured,
    BackendOutcomeUnknown,
    BackendRequestNotSent,
    BackendResponseTooLarge,
)
from pro_tes.ga4gh.tes import backends
from pro_tes.ga4gh.tes.versions import TesVersion
from tests.conftest import USER, make_headers
from tests.ga4gh.tes.conftest import BASE_PATH, TASK, FakeBackend, relayed

REGISTRY = "https://registry.example.org/ga4gh/registry/v1"
TES_TYPE = {"group": "org.ga4gh", "artifact": "tes", "version": "1.1.0"}
STATIC = "https://static.example.org"
# Public address of the fake DNS (documentation addresses are not public)
PUBLIC_IPV4 = "93.184.215.14"


class FakeRegistry:
    """Fake service registry, with fake DNS for the hosts of its services.

    Attributes:
        services: Services listed (`GET /services`).
        verifications: Verifications listed (`GET /verifications`).
        hosts: Addresses of host names.
        reads: URLs read.
    """

    def __init__(self) -> None:
        """Create a registry without services."""
        self.services: list[dict[str, Any]] = []
        self.verifications: list[dict[str, Any]] = []
        self.hosts: dict[str, list[str]] = {}
        self.reads: list[str] = []

    def add(self, service_id: str, url: str, verified: bool = True) -> None:
        """Register a TES service, with a public address for its host.

        Args:
            service_id: Identifier of the service.
            url: URL of the service.
            verified: Whether the service is verified.
        """
        self.services.append(
            {"id": service_id, "name": service_id, "url": url, "type": TES_TYPE}
        )
        if verified:
            self.verifications.append(
                {
                    "service_id": service_id,
                    "url": url,
                    "type": TES_TYPE,
                    "verified_at": "2026-10-29T12:34:56.789Z",
                }
            )
        self.hosts.setdefault(urlsplit(url).hostname or "", [PUBLIC_IPV4])

    def fetch_json(self, url: str, timeout: float, **kwargs: Any) -> Any:
        """Serve the services or verifications.

        Args:
            url: URL.
            timeout: Timeout; ignored.
            **kwargs: Options of the request; ignored.

        Returns:
            The services or verifications.
        """
        self.reads.append(url)
        if url == f"{REGISTRY}/services":
            return self.services
        assert url == f"{REGISTRY}/verifications"
        return self.verifications

    def check_public_host(self, url: str, timeout: float = 5) -> None:
        """Check that a host has public addresses only, with the fake DNS.

        Args:
            url: URL.
            timeout: Timeout; ignored.

        Raises:
            foca.utils.http.HostNotResolved: The host is unknown.
            foca.utils.http.AddressNotAllowed: An address is not public.
        """
        host = urlsplit(url).hostname or ""
        if host not in self.hosts:
            raise HostNotResolved(f"Host of {url} not resolved")
        if self.hosts[host] != [PUBLIC_IPV4]:
            raise AddressNotAllowed(f"Host of {url} has an address that is not public")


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
def fake_registry(monkeypatch: pytest.MonkeyPatch) -> FakeRegistry:
    """Fake registry and DNS, with a fake clock of the registry caches."""
    fake = FakeRegistry()
    monkeypatch.setattr(registry, "fetch_json", fake.fetch_json)
    monkeypatch.setattr(registry, "check_public_host", fake.check_public_host)
    return fake


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Fake clock of the registry caches."""
    fake = Clock()
    monkeypatch.setattr(registry.time, "monotonic", fake)
    return fake


def backend_list(**registry_settings: Any) -> BackendListConfig:
    """Get a backend list: a configured backend, then the fake registry.

    Args:
        **registry_settings: Settings of the registry entry; by default,
            `auth: none`.

    Returns:
        Backend list (`custom.tes.backends`).
    """
    return BackendListConfig.model_validate(
        [
            {"type": "ga4gh-tes", "url": f"{STATIC}/", "auth": "none"},
            {
                "type": "ga4gh-service-registry",
                "id": "registry",
                "url": REGISTRY,
                "auth": "none",
                **registry_settings,
            },
        ]
    )


@pytest.fixture
def discovering(
    app: FlaskApp, fake_registry: FakeRegistry, clock: Clock
) -> Iterator[FakeRegistry]:
    """App context with a configured backend and the fake registry."""
    with app.app.app_context():
        get_custom_config(CustomConfig).tes.backends = backend_list()
        yield fake_registry


def test_get_backends(discovering: FakeRegistry) -> None:
    """Backends come in the order of the list; configured ones take precedence."""
    discovering.add("a", f"{STATIC.upper()}/ga4gh/tes/v1")
    discovering.add("b", "https://tes1.example.org")
    discovering.add("u", "https://unverified.example.org", verified=False)
    found = backends.get_backends()
    assert [backend.url for backend in found] == [STATIC, "https://tes1.example.org"]
    assert [backend.source for backend in found] == ["configured", "discovered"]
    assert found[1].group == "registry"
    # Discovered TES instances have their URL as identifier: clients pin them by URL
    assert found[1].id == "https://tes1.example.org"


def test_get_backends_public_url(
    discovering: FakeRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Backends at or below the public URL of proTES are never used."""
    discovering.add("self", "https://protes.example.org/tes/ga4gh/tes/v1")
    discovering.add("b", "https://tes1.example.org")
    monkeypatch.setattr(
        get_config().server, "public_url", "https://protes.example.org/tes"
    )
    assert [backend.url for backend in backends.get_backends()] == [
        STATIC,
        "https://tes1.example.org",
    ]
    assert backends.get_backend_list(public_url=STATIC).public_url == STATIC


def test_get_backend(discovering: FakeRegistry) -> None:
    """Backends are looked up by normalized URL, with their entries."""
    discovering.add("a", "https://tes1.example.org")
    backend, entry = backends.get_backend("https://TES1.example.org/")
    assert backend.url == "https://tes1.example.org"
    assert entry.id == "registry"
    backend, entry = backends.get_backend(STATIC)
    assert backend.source == "configured"
    assert entry.url == STATIC


def test_get_backend_refresh(discovering: FakeRegistry, clock: Clock) -> None:
    """Backends that are not in the cache are looked up in the registry again.

    E.g., backends that another process discovered already; at most every
    `MIN_REFRESH_INTERVAL` seconds.
    """
    assert len(backends.get_backends()) == 1
    discovering.add("a", "https://tes1.example.org")
    clock.now += registry.MIN_REFRESH_INTERVAL
    assert backends.get_backend("https://tes1.example.org")[0].url == (
        "https://tes1.example.org"
    )
    discovering.add("b", "https://tes2.example.org")
    with pytest.raises(BackendNotConfigured, match="tes2"):
        backends.get_backend("https://tes2.example.org")
    assert len(discovering.reads) == 4


def test_get_backend_no_registry(app: FlaskApp, fake_registry: FakeRegistry) -> None:
    """Without registries, unknown backends are not looked up."""
    with app.app.app_context(), pytest.raises(BackendNotConfigured):
        backends.get_backend("https://other.example.org")
    assert not fake_registry.reads


def test_service_info_fields(discovering: FakeRegistry) -> None:
    """The service info lists the configured and discovered backends."""
    discovering.add("a", "https://tes1.example.org")
    fields = backends.service_info_fields()
    assert fields.pop("gateway")["plugins_url"] == "/ga4gh/tes/v1/plugins"
    assert fields == {
        "backends": [
            {
                "id": STATIC,
                "url": STATIC,
                "source": "configured",
                "group": None,
                "labels": {},
            },
            {
                "id": "https://tes1.example.org",
                "url": "https://tes1.example.org",
                "source": "discovered",
                "group": "registry",
                "labels": {},
            },
        ],
        "tesResources_backend_parameters": [],
    }


def test_service_info_fields_hidden(
    discovering: FakeRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hidden backends are left out, `gateway` stays, no registry is read."""
    discovering.add("a", "https://tes1.example.org")
    monkeypatch.setattr(
        get_custom_config(CustomConfig).service_info, "list_backends", False
    )
    fields = backends.service_info_fields()
    assert set(fields) == {"gateway", "tesResources_backend_parameters"}
    assert not discovering.reads


def test_service_info(client: FlaskClient) -> None:
    """`GET /service-info` lists the backends of the test overlay."""
    response = client.get(f"{BASE_PATH}/service-info")
    assert response.status_code == 200
    assert [backend["url"] for backend in response.get_json()["backends"]] == [
        "https://tes.example.org"
    ]


def test_service_info_hidden(
    app: FlaskApp, client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`GET /service-info` hides the backends, and keeps the rest."""
    with app.app.app_context():
        monkeypatch.setattr(
            get_custom_config(CustomConfig).service_info, "list_backends", False
        )
    response = client.get(f"{BASE_PATH}/service-info")
    assert response.status_code == 200
    body = response.get_json()
    assert "backends" not in body
    assert "gateway" in body
    assert "https://tes.example.org" not in response.get_data(as_text=True)


def test_service_info_config_default() -> None:
    """Backends are listed by default; unknown keys are refused."""
    assert CustomConfig().service_info.list_backends is True
    with pytest.raises(ValidationError):
        CustomConfig.model_validate({"service_info": {"backends": False}})


def test_client_discovered(discovering: FakeRegistry) -> None:
    """Requests to discovered backends don't follow redirects.

    With `auth: none`, they get no credentials.
    """
    discovering.add("a", "https://tes1.example.org")
    kwargs = backends.create_client(host="https://tes1.example.org")._request_params()
    assert kwargs["allow_redirects"] is False
    assert "Authorization" not in kwargs["headers"]


class Listener:
    """Local TCP server that counts and closes the connections it accepts.

    Attributes:
        port: Port.
        accepted: Number of connections accepted.
    """

    def __init__(self) -> None:
        """Listen on a free port of `127.0.0.1`."""
        self._sock = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._sock.getsockname()[1]
        self.accepted = 0
        self.connected = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        """Accept and close connections until closed."""
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            self.accepted += 1
            self.connected.set()
            conn.close()

    def close(self) -> None:
        """Stop listening."""
        self._sock.close()


@pytest.fixture
def rebinding(
    discovering: FakeRegistry, loopback: None, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[str, Listener]]:
    """A discovered backend whose host gets a private address after discovery.

    Discovery saw a public address (the fake DNS of the registry); connections
    resolve the host to `127.0.0.1`, where a local server listens.

    Yields:
        URL of the backend, and the local server.
    """
    listener = Listener()
    resolve = socket.getaddrinfo

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        """Resolve the backend's host to the local address."""
        if host == "tes1.example.org":
            host = "127.0.0.1"
        return resolve(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    url = f"https://tes1.example.org:{listener.port}"
    discovering.add("a", url)
    try:
        yield url, listener
    finally:
        listener.close()


def test_client_connection_checked(rebinding: tuple[str, Listener]) -> None:
    """Each connection to a discovered backend is checked (DNS rebinding).

    Neither the task nor the request for it reaches a private address: no
    connection is made.
    """
    url, listener = rebinding
    client = backends.create_client(host=url)
    assert client.guarded is not None
    assert not client.guarded.allow_private_addresses
    assert not client.guarded.allow_http
    assert client.guarded.max_response_size == 10 * 1024 * 1024
    assert client.guarded.timeout == client.timeout
    with pytest.raises(BackendAddressNotAllowed, match="not public"):
        client.get_task("r1")
    request = OutboundRequest(
        backend=client.backend, method="POST", path="/ga4gh/tes/v1/tasks"
    )
    with pytest.raises(BackendAddressNotAllowed) as info:
        client.forward(request, tes.Task(executors=[]))
    assert backends.not_sent(info.value)
    assert backends.forward_reason(info.value) == "address_not_allowed"
    assert listener.accepted == 0


def test_client_private_allowed(rebinding: tuple[str, Listener]) -> None:
    """Discovered backends may have private addresses if allowed.

    The local server isn't a TES backend (no TLS), so the request fails
    after connecting.
    """
    url, listener = rebinding
    get_custom_config(CustomConfig).tes.backends = backend_list(
        allow_private_addresses=True
    )
    client = backends.create_client(host=url)
    assert client.guarded is not None
    assert client.guarded.allow_private_addresses
    # the TLS handshake fails, a TLS error of unknown outcome
    with pytest.raises(requests.ConnectionError):
        client.get_task("r1")
    assert listener.connected.wait(5)
    assert listener.accepted == 1


def seed_api_path(client: backends.TesClient) -> None:
    """Take the API path of a discovered backend as read: the default one.

    So that requests go to the backend at once.
    """
    client._api_path = DEFAULT_API_PATH


@pytest.mark.parametrize(
    "error, expected, reason",
    [
        (
            HostNotResolved("x not resolved"),
            BackendAddressNotAllowed,
            "address_not_allowed",
        ),
        (http.RequestNotSent("x not reached"), BackendRequestNotSent, "connect_error"),
        (
            http.InvalidRequest("x", reason="invalid_header"),
            BackendRequestNotSent,
            "connect_error",
        ),
        (http.InvalidRequestURL("x"), BackendRequestNotSent, "connect_error"),
        (
            http.RequestMaybeSent("x", reason="read_timeout"),
            requests.ReadTimeout,
            "connect_error",
        ),
        (http.RequestMaybeSent("x lost"), requests.ConnectionError, "connect_error"),
        (http.ResponseTooLarge("x large"), BackendResponseTooLarge, "connect_error"),
    ],
)
def test_client_guarded_errors(
    discovering: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    expected: type[Exception],
    reason: str,
) -> None:
    """Errors of the guarded client are those of `requests`, as classified."""
    discovering.add("a", "https://tes1.example.org")
    client = backends.create_client(host="https://tes1.example.org")

    def fail(*args: Any, **kwargs: Any) -> Any:
        """Fail as the guarded client does."""
        raise error

    assert client.guarded is not None
    monkeypatch.setattr(client.guarded, "request", fail)
    seed_api_path(client)
    with pytest.raises(expected) as info:
        client.get_task("r1")
    assert isinstance(info.value, requests.RequestException)
    assert backends.not_sent(info.value) is issubclass(expected, BackendRequestNotSent)
    assert backends.forward_reason(info.value) == reason


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_client_guarded_too_large_logged(
    discovering: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    method: str,
) -> None:
    """Answers over the limit of discovered backends are logged as errors."""
    discovering.add("a", "https://tes1.example.org")
    client = backends.create_client(host="https://tes1.example.org")

    def fail(*args: Any, **kwargs: Any) -> Any:
        """Fail as the guarded client does."""
        raise http.ResponseTooLarge("too large")

    assert client.guarded is not None
    monkeypatch.setattr(client.guarded, "request", fail)
    with pytest.raises(BackendResponseTooLarge):
        client._request(method, "https://tes1.example.org/x", timeout=(1, 1))
    (record,) = [r for r in caplog.records if r.levelname == "ERROR"]
    assert "custom.tes.max_response_size" in record.getMessage()
    assert "https://tes1.example.org/x" in record.getMessage()


@pytest.mark.parametrize(
    "cause", [ssl.SSLCertVerificationError("bad certificate"), ssl.SSLError()]
)
def test_client_guarded_tls_error(
    discovering: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
    cause: Exception,
) -> None:
    """TLS errors that FOCA reports as not sent allow trying other backends.

    FOCA tells them from those after sending, which are `RequestMaybeSent`.
    """
    discovering.add("a", "https://tes1.example.org")
    client = backends.create_client(host="https://tes1.example.org")

    def fail(*args: Any, **kwargs: Any) -> Any:
        """Fail with a TLS error, as the guarded client does."""
        raise http.RequestNotSent("TLS error", reason="tls_error") from cause

    assert client.guarded is not None
    monkeypatch.setattr(client.guarded, "request", fail)
    seed_api_path(client)
    request = OutboundRequest(
        backend=client.backend, method="POST", path="/ga4gh/tes/v1/tasks"
    )
    with pytest.raises(BackendRequestNotSent):
        client.forward(request, tes.Task(executors=[]))


def test_client_guarded_tls_error_after_sending(
    discovering: FakeRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TLS errors after sending leave the outcome unknown."""
    discovering.add("a", "https://tes1.example.org")
    client = backends.create_client(host="https://tes1.example.org")

    def fail(*args: Any, **kwargs: Any) -> Any:
        """Fail with a TLS error, as the guarded client does after sending."""
        raise http.RequestMaybeSent("lost") from ssl.SSLError()

    assert client.guarded is not None
    monkeypatch.setattr(client.guarded, "request", fail)
    seed_api_path(client)
    request = OutboundRequest(
        backend=client.backend, method="POST", path="/ga4gh/tes/v1/tasks"
    )
    with pytest.raises(BackendOutcomeUnknown):
        client.forward(request, tes.Task(executors=[]))


@pytest.mark.parametrize(
    "cause, reason",
    [
        (ConnectTimeoutError("timed out"), "connect_timeout"),
        (NewConnectionError(None, "refused"), "connect_error"),  # type: ignore[arg-type]
    ],
)
def test_client_guarded_connect_errors(
    discovering: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
    cause: Exception,
    reason: str,
) -> None:
    """Connect timeouts of discovered backends are reported as such."""
    discovering.add("a", "https://tes1.example.org")
    client = backends.create_client(host="https://tes1.example.org")

    def fail(*args: Any, **kwargs: Any) -> Any:
        """Fail as the guarded client does when connecting fails."""
        raise http.RequestNotSent("not reached") from cause

    assert client.guarded is not None
    monkeypatch.setattr(client.guarded, "request", fail)
    seed_api_path(client)
    with pytest.raises(BackendRequestNotSent) as info:
        client.get_task("r1")
    assert backends.not_sent(info.value)
    assert backends.forward_reason(info.value) == reason


def test_client_guarded_arguments(discovering: FakeRegistry) -> None:
    """Guarded requests take the arguments that the guarded client supports."""
    discovering.add("a", "https://tes1.example.org")
    client = backends.create_client(host="https://tes1.example.org")
    with pytest.raises(TypeError, match="stream"):
        client._request("GET", "https://tes1.example.org", (1, 1), stream=True)


@pytest.mark.parametrize(
    "status, reason, encoding",
    [(200, "OK", "utf-8"), (299, "", None)],
)
def test_as_response(status: int, reason: str, encoding: str | None) -> None:
    """Responses of the guarded client keep status, reason and media type."""
    headers = {"content-type": "application/json; charset=utf-8"} if encoding else {}
    response = backends.as_response(
        http.HttpResponse(status=status, headers=headers, content=b"{}"), "https://x"
    )
    assert (response.status_code, response.reason) == (status, reason)
    assert response.encoding == encoding
    assert response.json() == {}


def test_client_guarded_size_limit(discovering: FakeRegistry) -> None:
    """Responses of discovered backends are limited as configured."""
    get_custom_config(CustomConfig).tes.max_response_size = 2 * 1024 * 1024
    discovering.add("a", "https://tes1.example.org")
    client = backends.create_client(host="https://tes1.example.org")
    assert client.guarded is not None
    assert client.guarded.max_response_size == 2 * 1024 * 1024


def test_client_configured_not_checked(discovering: FakeRegistry) -> None:
    """Configured backends are not guarded (e.g., internal ones)."""
    client = backends.create_client(host=STATIC)
    assert client.guarded is None
    assert "allow_redirects" not in client._request_params()


def test_client_discovered_token(
    discovering: FakeRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Discovered backends with `auth: client_credentials` get proTES' token."""
    tes = get_custom_config(CustomConfig).tes
    tes.backends = backend_list(auth="client_credentials")
    tes.client_credentials = ClientCredentials(
        token_endpoint="https://idp.example.org/token"  # noqa: S106 (a URL)
    )
    discovering.add("a", "https://tes1.example.org")
    monkeypatch.setattr(
        backends.token_provider,
        "get_token",
        lambda config, audience=None: "token-of-protes",
    )
    client = backends.create_client(host="https://tes1.example.org")
    assert client._request_params()["headers"]["Authorization"] == (
        "Bearer token-of-protes"
    )


def test_client_discovered_token_audience(
    discovering: FakeRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With `audience_parameter`, discovered backends get tokens for their URLs.

    So that one discovered backend can't use its token at the others.
    """
    tes = get_custom_config(CustomConfig).tes
    tes.backends = backend_list(auth="client_credentials")
    tes.client_credentials = ClientCredentials(
        token_endpoint="https://idp.example.org/token",  # noqa: S106 (a URL)
        audience_parameter="resource",
    )
    discovering.add("a", "https://tes1.example.org")
    discovering.add("b", "https://tes2.example.org")
    audiences: list[str | None] = []

    def get_token(config: Any, audience: str | None = None) -> str:
        """Record the audience of the token."""
        audiences.append(audience)
        return f"token-for-{audience}"

    monkeypatch.setattr(backends.token_provider, "get_token", get_token)
    for url in ("https://tes1.example.org", "https://tes2.example.org"):
        client = backends.create_client(host=url)
        assert client._request_params()["headers"]["Authorization"] == (
            f"Bearer token-for-{url}"
        )
    assert audiences == ["https://tes1.example.org", "https://tes2.example.org"]


def test_task_relayed_to_discovered_backend(
    client: FlaskClient,
    backend: type[FakeBackend],
    fake_registry: FakeRegistry,
    clock: Clock,
    app: FlaskApp,
) -> None:
    """Tasks are relayed to discovered backends, with no config change.

    Within one refresh interval of their verification; never to unverified
    services or those with internal addresses.
    """
    with app.app.app_context():
        get_custom_config(CustomConfig).tes.backends = BackendListConfig.model_validate(
            [{"type": "ga4gh-service-registry", "url": REGISTRY, "auth": "none"}]
        )
    fake_registry.add("u", "https://unverified.example.org", verified=False)
    fake_registry.add("i", "https://internal.example.org")
    fake_registry.hosts["internal.example.org"] = ["10.0.0.1"]
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    assert response.status_code == 503
    fake_registry.add("a", "https://tes1.example.org/ga4gh/tes/v1")
    clock.now += 300
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    assert response.status_code == 200
    assert [url for url, _ in relayed(backend)] == ["https://tes1.example.org"]
    (discovered,) = backend.clients
    assert discovered.source == "discovered"
    assert discovered.group == REGISTRY


@pytest.mark.parametrize("flag", [True, False], ids=["opted in", "default"])
def test_task_relayed_to_discovered_backend_identity(
    backend: type[FakeBackend],
    fake_registry: FakeRegistry,
    clock: Clock,
    app: FlaskApp,
    flag: bool,
) -> None:
    """Discovered backends get the identity of users as their registry says."""
    with app.app.app_context():
        get_custom_config(CustomConfig).tes.backends = Tes.model_validate(
            {
                "backends": [
                    {
                        "type": "ga4gh-service-registry",
                        "url": REGISTRY,
                        "auth": "none",
                        "identity_tags": flag,
                    }
                ]
            }
        ).backends
    fake_registry.add("a", "https://tes1.example.org/ga4gh/tes/v1")
    response = app.app.test_client().post(
        f"{BASE_PATH}/tasks", json=TASK, headers=make_headers()
    )
    assert response.status_code == 200
    ((_, task),) = relayed(backend)
    tags = task.tags or {}
    assert (tags.get("submitter.sub") == USER) is flag
    assert any(key.startswith("submitter.") for key in tags) is flag


def test_backend_entry_not_configured(discovering: FakeRegistry) -> None:
    """Backends of no entry (e.g., after a config change) are not configured."""
    discovering.add("a", "https://tes1.example.org")
    backend, _ = backends.get_backend("https://tes1.example.org")
    get_custom_config(CustomConfig).tes.backends = BackendListConfig.model_validate(
        [{"type": "ga4gh-tes", "url": "https://other.example.org", "auth": "none"}]
    )
    with pytest.raises(BackendNotConfigured, match=r"tes1\.example\.org"):
        backends.backend_entry(backend)


def test_client_guarded_response(
    discovering: FakeRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Responses of the guarded client are used as those of `requests`."""
    discovering.add("a", "https://tes1.example.org")
    client = backends.create_client(host="https://tes1.example.org")
    sent: list[tuple[str, str, dict[str, Any]]] = []

    def answer(method: str, url: str, **kwargs: Any) -> http.HttpResponse:
        """Record the request, and answer with a task."""
        sent.append((method, url, kwargs))
        return http.HttpResponse(
            status=200,
            headers={"content-type": "application/json"},
            content=b'{"id": "r1", "state": "RUNNING"}',
        )

    assert client.guarded is not None
    monkeypatch.setattr(client.guarded, "request", answer)
    seed_api_path(client)
    assert client.get_task("r1").state == "RUNNING"
    request = OutboundRequest(
        backend=client.backend,
        method="POST",
        path="/ga4gh/tes/v1/tasks",
        query={"x": ["1"]},
    )
    task_id, response = client.forward(request, tes.Task(executors=[]))
    assert task_id == "r1"
    assert response.headers["Content-Type"] == "application/json"
    (_, get_url, _), (method, post_url, kwargs) = sent
    assert get_url == "https://tes1.example.org/ga4gh/tes/v1/tasks/r1"
    assert (method, post_url) == ("POST", "https://tes1.example.org/ga4gh/tes/v1/tasks")
    assert kwargs["params"] == {"x": ["1"]}
    assert kwargs["data"] == tes.Task(executors=[]).as_json()
    assert "allow_redirects" not in kwargs


SERVICE_INFO = {"id": "tes1", "type": TES_TYPE}
TASK_BODY = {"id": "r1", "state": "RUNNING"}


def json_response(body: Any, status: int = 200) -> http.HttpResponse:
    """Get a JSON response of the guarded client."""
    return http.HttpResponse(
        status=status,
        headers={"content-type": "application/json"},
        content=json.dumps(body).encode(),
    )


class FakeTes:
    """Discovered TES instances, answering guarded requests by URL.

    Attributes:
        answers: Responses, or errors to raise, by URL; others are `404`.
        sent: Method, URL and options of the requests.
        timeouts: Timeouts of the guarded clients that sent them.
    """

    def __init__(self) -> None:
        """Answer all requests with `404`."""
        self.answers: dict[str, http.HttpResponse | Exception] = {}
        self.sent: list[tuple[str, str, dict[str, Any]]] = []
        self.timeouts: list[float] = []

    def request(self, method: str, url: str, **kwargs: Any) -> http.HttpResponse:
        """Record a request and answer it.

        Raises:
            Exception: The error to raise for the URL.
        """
        self.sent.append((method, url, kwargs))
        answer = self.answers.get(url, http.HttpResponse(status=404))
        if isinstance(answer, Exception):
            raise answer
        return answer

    @property
    def urls(self) -> list[str]:
        """Get the URLs of the requests, in order."""
        return [url for _, url, _ in self.sent]


@pytest.fixture
def fake_tes(discovering: FakeRegistry, monkeypatch: pytest.MonkeyPatch) -> FakeTes:
    """Fake discovered TES instances, behind the guarded client."""
    fake = FakeTes()

    def request(
        self: http.GuardedClient, method: str, url: str, **kwargs: Any
    ) -> http.HttpResponse:
        """Send a guarded request to the fake."""
        fake.timeouts.append(self.timeout)
        return fake.request(method, url, **kwargs)

    monkeypatch.setattr(http.GuardedClient, "request", request)
    return fake


def test_api_path_discovered_at_url(
    discovering: FakeRegistry, fake_tes: FakeTes
) -> None:
    """Discovered TES instances serve the TES API at the URL that is listed.

    If their service info is there; read without credentials.
    """
    url = "https://tes1.example.org/v1"
    discovering.add("a", url)
    fake_tes.answers[f"{url}/service-info"] = json_response(SERVICE_INFO)
    fake_tes.answers[f"{url}/tasks/r1"] = json_response(TASK_BODY)
    fake_tes.answers[f"{url}/tasks"] = json_response({"id": "r1"})
    client = backends.create_client(host=url)
    assert client.get_task("r1").state == "RUNNING"
    request = OutboundRequest(
        backend=client.backend, method="POST", path="/ga4gh/tes/v1/tasks"
    )
    assert client.forward(request, tes.Task(executors=[]))[0] == "r1"
    assert fake_tes.urls == [f"{url}/service-info", f"{url}/tasks/r1", f"{url}/tasks"]
    assert fake_tes.sent[0][0] == "GET"
    assert fake_tes.sent[0][2]["auth"] is None
    assert "Authorization" not in fake_tes.sent[0][2]["headers"]


@pytest.mark.parametrize(
    "statuses, refused",
    [(None, True), ([], False), ([502], False)],
    ids=["default", "none", "other"],
)
def test_forward_discovered_refusal_statuses(
    discovering: FakeRegistry,
    fake_tes: FakeTes,
    statuses: list[int] | None,
    refused: bool,
) -> None:
    """Discovered backends refuse as their registry entry says (#575)."""
    settings: dict[str, Any] = (
        {} if statuses is None else {"refusal_statuses": statuses}
    )
    get_custom_config(CustomConfig).tes.backends = Tes.model_validate(
        {
            "backends": [
                {
                    "type": "ga4gh-service-registry",
                    "url": REGISTRY,
                    "auth": "none",
                    **settings,
                }
            ]
        }
    ).backends
    url = "https://tes1.example.org/v1"
    discovering.add("a", url)
    fake_tes.answers[f"{url}/service-info"] = json_response(SERVICE_INFO)
    fake_tes.answers[f"{url}/tasks"] = http.HttpResponse(status=503)
    client = backends.create_client(host=url)
    request = OutboundRequest(
        backend=client.backend, method="POST", path="/ga4gh/tes/v1/tasks"
    )
    expected = requests.HTTPError if refused else BackendOutcomeUnknown
    with pytest.raises(expected, match="status 503"):
        client.forward(request, tes.Task(executors=[]))


@pytest.mark.parametrize(
    "answer",
    [
        http.HttpResponse(status=404),
        http.HttpResponse(status=410),
        json_response({"type": {**TES_TYPE, "artifact": "service-registry"}}),
        json_response({"type": {"group": "org.example", "artifact": "gateway"}}),
    ],
)
def test_api_path_discovered_default(
    discovering: FakeRegistry, fake_tes: FakeTes, answer: http.HttpResponse
) -> None:
    """Otherwise, they serve it at the API path of the TES specification.

    If the answer settles that there is no TES service info at the URL.
    Registries list the default path as part of the URL; FOCA removes it,
    so the service info is looked for at the URL without it first.
    """
    discovering.add("a", "https://tes1.example.org/ga4gh/tes/v1")
    base = "https://tes1.example.org"
    fake_tes.answers[f"{base}/service-info"] = answer
    fake_tes.answers[f"{base}/ga4gh/tes/v1/tasks/r1"] = json_response(TASK_BODY)
    client = backends.create_client(host=base)
    assert client.get_task("r1").state == "RUNNING"
    assert fake_tes.urls == [
        f"{base}/service-info",
        f"{base}/ga4gh/tes/v1/tasks/r1",
    ]


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("auth, hint", [("none", False), ("client_credentials", True)])
def test_api_path_discovered_refused(
    discovering: FakeRegistry,
    fake_tes: FakeTes,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
    status: int,
    auth: str,
    hint: bool,
) -> None:
    """Refusals mean the default path, with a hint; read again after a minute.

    The hint names `probe_with_token` only for TES instances with
    credentials.
    """
    get_custom_config(CustomConfig).tes.backends = backend_list(auth=auth)
    discovering.add("a", "https://tes1.example.org")
    fake_tes.answers["https://tes1.example.org/service-info"] = http.HttpResponse(
        status=status
    )
    assert backends.create_client(host="https://tes1.example.org").api_path == (
        "/ga4gh/tes/v1"
    )
    assert f"status {status} without credentials" in caplog.text
    assert "api_path" in caplog.text
    assert ("probe_with_token" in caplog.text) is hint
    clock.now += backends.PROBE_RETRY
    backends.create_client(host="https://tes1.example.org").api_path  # noqa: B018
    assert len(fake_tes.sent) == 2


def test_api_path_discovered_refused_with_token(
    discovering: FakeRegistry,
    fake_tes: FakeTes,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Refusals of reads with credentials get no hint at reading without."""
    config = get_custom_config(CustomConfig).tes
    config.backends = backend_list(auth="client_credentials")
    config.client_credentials = ClientCredentials(
        token_endpoint="https://idp.example.org/token"  # noqa: S106 (a URL)
    )
    config.probe_with_token = True
    monkeypatch.setattr(
        backends.token_provider,
        "get_token",
        lambda config, audience=None: "token-of-protes",
    )
    discovering.add("a", "https://tes1.example.org")
    fake_tes.answers["https://tes1.example.org/service-info"] = http.HttpResponse(
        status=401
    )
    assert backends.create_client(host="https://tes1.example.org").api_path == (
        "/ga4gh/tes/v1"
    )
    assert fake_tes.sent[0][2]["headers"]["Authorization"] == "Bearer token-of-protes"
    assert "refused" not in caplog.text


def test_api_path_discovered_cached(
    discovering: FakeRegistry, fake_tes: FakeTes, clock: Clock
) -> None:
    """The API path is read once per `custom.tes.version_cache_ttl` seconds."""
    url = "https://tes1.example.org/v1"
    discovering.add("a", url)
    fake_tes.answers[f"{url}/service-info"] = json_response(SERVICE_INFO)
    client = backends.create_client(host=url)
    assert client.api_path == ""
    assert backends.create_client(host=url).api_path == ""
    assert len(fake_tes.sent) == 1
    clock.now += get_custom_config(CustomConfig).tes.version_cache_ttl
    del fake_tes.answers[f"{url}/service-info"]
    # each client keeps the path it read
    assert client.api_path == ""
    assert backends.create_client(host=url).api_path == "/ga4gh/tes/v1"
    assert len(fake_tes.sent) == 2


UNKNOWN_ANSWERS = [
    (http.HttpResponse(status=503), "status 503"),
    (http.HttpResponse(status=500), "status 500"),
    (http.HttpResponse(status=429), "status 429"),
    (http.HttpResponse(status=408), "status 408"),
    (http.HttpResponse(status=405), "status 405"),
    (http.HttpResponse(status=302, headers={"location": "https://x"}), "status 302"),
    (http.HttpResponse(status=200, content=b"<html></html>"), "status 200"),
    (json_response({"status": "maintenance"}), "status 200"),
    (json_response({"type": {"group": "org.ga4gh"}}), "status 200"),
    (json_response([]), "status 200"),
    (http.RequestMaybeSent("lost"), "ConnectionError"),
    (http.RequestMaybeSent("slow", reason="read_timeout"), "ReadTimeout"),
    (http.ResponseTooLarge("large"), "BackendResponseTooLarge"),
    (http.RequestNotSent("not reached"), "not reached"),
]


@pytest.mark.parametrize("answer, message", UNKNOWN_ANSWERS)
def test_api_path_discovered_unknown(
    discovering: FakeRegistry,
    fake_tes: FakeTes,
    answer: http.HttpResponse | Exception,
    message: str,
) -> None:
    """Requests are not sent while the API path is unknown; it isn't cached.

    So that tasks go to other TES instances, and are not taken for gone
    (`404`) at a wrong path.
    """
    discovering.add("a", "https://tes1.example.org")
    base = "https://tes1.example.org"
    fake_tes.answers[f"{base}/service-info"] = answer
    client = backends.create_client(host=base)
    with pytest.raises(BackendRequestNotSent, match=message) as info:
        client.get_task("r1")
    assert backends.not_sent(info.value)
    request = OutboundRequest(
        backend=client.backend, method="POST", path="/ga4gh/tes/v1/tasks"
    )
    with pytest.raises(BackendRequestNotSent):
        client.forward(request, tes.Task(executors=[]))
    assert fake_tes.urls == [f"{base}/service-info"] * 2
    fake_tes.answers[f"{base}/service-info"] = json_response(SERVICE_INFO)
    assert backends.create_client(host=base).api_path == ""


def test_api_path_discovered_not_public(
    discovering: FakeRegistry, fake_tes: FakeTes
) -> None:
    """Hosts that turn out not to be public are reported as such."""
    discovering.add("a", "https://tes1.example.org")
    fake_tes.answers["https://tes1.example.org/service-info"] = AddressNotAllowed(
        "not public"
    )
    client = backends.create_client(host="https://tes1.example.org")
    with pytest.raises(BackendAddressNotAllowed):
        client.get_task("r1")


@pytest.mark.parametrize("answer, message", UNKNOWN_ANSWERS)
def test_api_path_discovered_kept(
    discovering: FakeRegistry,
    fake_tes: FakeTes,
    clock: Clock,
    answer: http.HttpResponse | Exception,
    message: str,
) -> None:
    """A path that was settled is kept while it is unknown, for a minute each.

    E.g., if a gateway in front of the TES instance redirects for a while.
    """
    url = "https://tes1.example.org/v1"
    discovering.add("a", url)
    fake_tes.answers[f"{url}/service-info"] = json_response(SERVICE_INFO)
    assert backends.create_client(host=url).api_path == ""
    clock.now += get_custom_config(CustomConfig).tes.version_cache_ttl
    fake_tes.answers[f"{url}/service-info"] = answer
    assert backends.create_client(host=url).api_path == ""
    assert backends.create_client(host=url).api_path == ""
    assert len(fake_tes.sent) == 2
    clock.now += backends.PROBE_RETRY
    fake_tes.answers[f"{url}/service-info"] = http.HttpResponse(status=404)
    assert backends.create_client(host=url).api_path == "/ga4gh/tes/v1"


def test_api_path_discovered_refusal_keeps_path(
    discovering: FakeRegistry, fake_tes: FakeTes, clock: Clock
) -> None:
    """Refusals don't replace a path that was settled; read again in a minute."""
    url = "https://tes1.example.org/v1"
    discovering.add("a", url)
    fake_tes.answers[f"{url}/service-info"] = json_response(SERVICE_INFO)
    assert backends.create_client(host=url).api_path == ""
    clock.now += get_custom_config(CustomConfig).tes.version_cache_ttl
    fake_tes.answers[f"{url}/service-info"] = http.HttpResponse(status=403)
    assert backends.create_client(host=url).api_path == ""
    assert backends.create_client(host=url).api_path == ""
    assert len(fake_tes.sent) == 2
    clock.now += backends.PROBE_RETRY
    fake_tes.answers[f"{url}/service-info"] = http.HttpResponse(status=404)
    assert backends.create_client(host=url).api_path == "/ga4gh/tes/v1"


@pytest.mark.parametrize("probe_with_token", [False, True])
def test_api_path_discovered_token(
    discovering: FakeRegistry,
    fake_tes: FakeTes,
    monkeypatch: pytest.MonkeyPatch,
    probe_with_token: bool,
) -> None:
    """The service info is read with credentials only with `probe_with_token`."""
    config = get_custom_config(CustomConfig).tes
    config.backends = backend_list(auth="client_credentials")
    config.client_credentials = ClientCredentials(
        token_endpoint="https://idp.example.org/token"  # noqa: S106 (a URL)
    )
    config.probe_with_token = probe_with_token
    monkeypatch.setattr(
        backends.token_provider,
        "get_token",
        lambda config, audience=None: "token-of-protes",
    )
    discovering.add("a", "https://tes1.example.org")
    client = backends.create_client(host="https://tes1.example.org")
    assert client.api_path == "/ga4gh/tes/v1"
    headers = fake_tes.sent[0][2]["headers"]
    assert ("Authorization" in headers) is probe_with_token


def test_api_path_discovered_no_token(
    discovering: FakeRegistry, fake_tes: FakeTes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a token for `probe_with_token`, the path is unknown, uncached."""
    config = get_custom_config(CustomConfig).tes
    config.backends = backend_list(auth="client_credentials")
    config.client_credentials = ClientCredentials(
        token_endpoint="https://idp.example.org/token"  # noqa: S106 (a URL)
    )
    config.probe_with_token = True

    def no_token(config: Any, audience: str | None = None) -> str:
        """Fail to get a token."""
        raise BackendAuthError("no token")

    monkeypatch.setattr(backends.token_provider, "get_token", no_token)
    discovering.add("a", "https://tes1.example.org")
    with pytest.raises(BackendAuthError):
        backends.create_client(host="https://tes1.example.org").api_path  # noqa: B018
    assert not fake_tes.sent
    assert not backends.api_paths._cache


def test_api_path_discovered_time_left(
    discovering: FakeRegistry, fake_tes: FakeTes, clock: Clock
) -> None:
    """Reading the API path while forwarding takes from the time left."""
    discovering.add("a", "https://tes1.example.org")
    base = "https://tes1.example.org"
    answer = fake_tes.request

    def slow(method: str, url: str, **kwargs: Any) -> http.HttpResponse:
        """Answer after 3 seconds."""
        clock.now += 3
        return answer(method, url, **kwargs)

    fake_tes.request = slow  # type: ignore[method-assign]
    client = backends.create_client(host=base)
    request = OutboundRequest(
        backend=client.backend, method="POST", path="/ga4gh/tes/v1/tasks"
    )
    with pytest.raises(requests.ConnectTimeout) as info:
        client.forward(request, tes.Task(executors=[]), connect_timeout=2)
    assert backends.not_sent(info.value)
    assert fake_tes.urls == [f"{base}/service-info"]
    assert fake_tes.timeouts == [2]


def test_api_path_discovered_no_time_left(
    discovering: FakeRegistry, fake_tes: FakeTes
) -> None:
    """Without time left to forward, the API path isn't read either."""
    discovering.add("a", "https://tes1.example.org")
    client = backends.create_client(host="https://tes1.example.org")
    request = OutboundRequest(
        backend=client.backend, method="POST", path="/ga4gh/tes/v1/tasks"
    )
    with pytest.raises(requests.ConnectTimeout) as info:
        client.forward(request, tes.Task(executors=[]), connect_timeout=0)
    assert backends.not_sent(info.value)
    assert not fake_tes.sent


def test_api_path_discovered_version(
    discovering: FakeRegistry, fake_tes: FakeTes
) -> None:
    """The TES version of a discovered TES instance is read below its path.

    Its service info is read twice the first time: for the path, then for
    the version (cached separately).
    """
    url = "https://tes1.example.org/v1"
    discovering.add("a", url)
    fake_tes.answers[f"{url}/service-info"] = json_response(
        {"type": {**TES_TYPE, "version": "1.0.1"}}
    )
    (backend,) = [b for b in backends.get_backends() if b.url == url]
    assert backends.backend_version(backend) == TesVersion(1, 0)
    assert fake_tes.urls == [f"{url}/service-info"] * 2
    assert backends.backend_version(backend) == TesVersion(1, 0)
    assert len(fake_tes.sent) == 2


def test_api_path_configured_not_read(
    discovering: FakeRegistry, fake_tes: FakeTes
) -> None:
    """Configured TES instances use the API path of their entry, unread."""
    assert backends.create_client(host=STATIC).api_path == "/ga4gh/tes/v1"
    assert not fake_tes.sent
