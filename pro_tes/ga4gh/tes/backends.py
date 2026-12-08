"""TES backends of proTES, and their clients, authenticated as configured.

The backends that tasks may be forwarded to are those of the backend list,
`custom.tes.backends` (cf. :py:mod:`foca.plugins.backends`), in order:
configured ones (`type: ga4gh-tes`), and those that service registries list
as verified (`type: ga4gh-service-registry`), which FOCA discovers and
caches per process. Backends at or below the public URL of proTES
(`server.public_url`) are never used, so that proTES does not forward tasks
to itself.

proTES authenticates at TES backends with credentials of its own, never with
those of its callers (`auth` of each entry; discovered backends get that of
their registry entry):

- `client_credentials`: an access token of proTES, obtained from its identity
  provider with the OAuth 2.0 client credentials grant (RFC 6749, section
  4.4), with the client ID and secret of the environment variables
  `CLIENT_ID_ENV` and `CLIENT_SECRET_ENV`; tokens are cached, and fetched
  anew shortly before they expire; with
  `custom.tes.client_credentials.audience_parameter`, each backend gets a
  token for its own audience (cf. :py:func:`token_audience`), otherwise all
  get the same;
- `basic`: HTTP Basic credentials of the environment variables named in the
  config (a transitional mode, for backends that don't accept tokens yet);
- `api_key`: an API key of proTES at the backend, from the environment
  variable named in the config (`api_key.key_env`, or the file named in
  `<key_env>_FILE`), in `Authorization` as a bearer token or in another
  header (`api_key.header`); for configured backends only (a transitional
  mode, for backends that don't accept proTES' tokens, until users' tokens
  are exchanged per backend);
- `none`: no credentials.

Credentials are looked up for each request, so that long-running Celery
tasks get fresh tokens. Requests get no other credentials: none from a
`.netrc` file of the environment, also not after redirects (cf.
:py:class:`BackendSession`). Requests to discovered backends go through FOCA's
guarded HTTP client (:py:class:`foca.utils.http.GuardedClient`), which
checks the address of each connection itself, so that hosts whose addresses
change between checks (DNS rebinding) can't lead requests to private
addresses (unless allowed, `allow_private_addresses` of the registry entry);
their redirects are not followed. Responses of all backends are read up to
`custom.tes.max_response_size` bytes; larger ones fail, with an error in the
logs (:py:class:`pro_tes.exceptions.BackendResponseTooLarge`). Requests to
configured backends time out after
`custom.tes.timeout` seconds without data, and after `CONNECT_TIMEOUT`
seconds while connecting; requests to discovered backends must end within
`custom.tes.timeout` seconds as a whole, and connecting within FOCA's
`MAX_CONNECT_TIMEOUT` (10) seconds (cf. :py:meth:`TesClient._request`).

Tasks are created and canceled with a single `POST` request each (which
doesn't follow redirects), to the API path of the backend's URL
(`<url>/ga4gh/tes/v1`, or `api_path` of its entry; for discovered backends,
`<url>` itself if their service info is there, cf. :py:class:`ApiPaths`), so
that backends never get a task twice; tasks are got from the same path. If
it is unknown whether the backend processed such a request (e.g., because
the response timed out, or it answered with a server error), the request is
not sent again (cf. :py:class:`pro_tes.exceptions.BackendOutcomeUnknown`).
Server errors that the entry of a backend lists as refusals
(`refusal_statuses`, by default `503 Service Unavailable`, cf.
:py:func:`refusal_statuses`) refuse new tasks instead, which then go to the
next backend; they never count as refusals of cancels.

The TES version of a backend (:py:func:`backend_version`) is the label
`tes.version` of its entry; otherwise, what its service info reports (read
without credentials, unless `custom.tes.probe_with_token` is set), read
leniently and cached per process. Backends of unknown versions count as the
oldest supported version.
"""

from collections.abc import Collection, Iterator
from contextlib import suppress
from dataclasses import dataclass
from http import HTTPStatus
from inspect import signature
import logging
import os
import re
import ssl
import threading
import time
from typing import Any, NamedTuple
from urllib.parse import quote, quote_plus

from foca import get_config, get_custom_config
from foca.config.environment import get_env as foca_get_env
from foca.plugins import Backend, BackendResponse, Headers, OutboundRequest
from foca.plugins import api as plugins_api
from foca.plugins.backends import BackendList, RegistryEntry, ServiceEntry
from foca.utils.http import (
    AddressNotAllowed,
    GuardedClient,
    HostNotResolved,
    HttpResponse,
    RequestMaybeSent,
    RequestNotSent,
    ResponseTooLarge,
)
import requests
from requests.structures import CaseInsensitiveDict
import tes
from tes.utils import camel_to_snake, unmarshal
from urllib3.exceptions import ConnectTimeoutError, HTTPError, NewConnectionError

from pro_tes.config_models import (
    API_KEY_HEADER,
    DEFAULT_API_PATH,
    DEFAULT_REFUSAL_STATUSES,
    ClientCredentials,
    CustomConfig,
    Tes,
    TesRegistryEntry,
    TesServiceEntry,
    split_server_url,
)
from pro_tes.exceptions import (
    ApiKeyNotSet,
    BackendAddressNotAllowed,
    BackendAuthError,
    BackendNotConfigured,
    BackendOutcomeUnknown,
    BackendRequestNotSent,
    BackendResponseTooLarge,
    TaskIncompatible,
)
from pro_tes.ga4gh.tes.versions import (
    OLDEST,
    SUPPORTED,
    TesVersion,
    incompatibilities,
    upgrade_task,
)
from pro_tes.gateway import PLUGINS_PATH

logger = logging.getLogger(__name__)

# Environment variables with the client ID and secret of proTES
CLIENT_ID_ENV = "PROTES_CLIENT_ID"
CLIENT_SECRET_ENV = "PROTES_CLIENT_SECRET"  # noqa: S105 (a variable name)
# Path of OpenID Connect discovery documents, relative to the issuer
# Cf. https://openid.net/specs/openid-connect-discovery-1_0.html
OIDC_CONFIG_PATH = ".well-known/openid-configuration"
# Lifetime (in seconds) assumed for tokens of responses without `expires_in`
DEFAULT_TOKEN_LIFETIME = 60
# Timeout (in seconds) of connecting to TES backends (at most the timeout of
# requests, `custom.tes.timeout`); short, as requests that time out while
# connecting are sent to the next backend
CONNECT_TIMEOUT = 5
# Maximum size of the parts in which responses of configured backends are
# read, in bytes
RESPONSE_CHUNK_SIZE = 64 * 1024
# API keys: visible ASCII only (no spaces or line breaks), as headers carry
# them, also as bearer tokens (RFC 6750, section 2.1)
_API_KEY = re.compile(r"[\x21-\x7e]+")
# Label of a backend with its TES version, which wins over its service info
TES_VERSION_LABEL = "tes.version"
# Timeout of reading the service info of a backend, in seconds; short, as
# requests to create tasks wait for it
PROBE_TIMEOUT = 5
# Seconds until the service info of a backend is read again after a failure
PROBE_RETRY = 60
# Status codes that tell that there is no service info at a URL
API_PATH_NOT_FOUND = frozenset({HTTPStatus.NOT_FOUND, HTTPStatus.GONE})
# Status codes of backends that refuse anonymous reads of their service info
PROBE_REFUSED = frozenset({HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN})
# Models of py-tes that hold objects: the model of each such field
_NESTED_MODELS: dict[type, dict[str, type]] = {
    tes.Task: {
        "inputs": tes.models.Input,
        "outputs": tes.models.Output,
        "resources": tes.models.Resources,
        "executors": tes.models.Executor,
        "logs": tes.models.TaskLog,
    },
    tes.models.TaskLog: {
        "logs": tes.models.ExecutorLog,
        "outputs": tes.models.OutputFileLog,
    },
}


class BackendConnectTimeout(BackendRequestNotSent, requests.ConnectTimeout):
    """Connecting to a discovered backend timed out (not sent)."""


# Errors of `requests` raised before anything is sent
NOT_SENT_ERRORS = (
    BackendRequestNotSent,
    requests.ConnectTimeout,
    requests.exceptions.InvalidHeader,
    requests.exceptions.InvalidSchema,
    requests.exceptions.InvalidURL,
    requests.exceptions.MissingSchema,
)


def get_env(name: str) -> str:
    """Get the value of an environment variable with credentials.

    Args:
        name: Name of the environment variable.

    Returns:
        The value of the environment variable.

    Raises:
        pro_tes.exceptions.BackendAuthError: The variable is not set, or
            empty.
    """
    value = os.environ.get(name)
    if not value:
        raise BackendAuthError(f"Environment variable {name} is not set")
    return value


def read_api_key(name: str) -> str:
    """Read an API key of proTES for a TES backend.

    From the environment variable, or from the file named in `<name>_FILE`
    (e.g., a mounted Secret), as FOCA reads its own credentials (cf.
    :py:func:`foca.config.environment.get_env`); the file is read on each
    call, so that rotated keys are used at once. Messages name neither the
    key nor the variables, as a key pasted as `key_env` by mistake may be a
    valid variable name; callers name the backend.

    Args:
        name: Name of the environment variable (`key_env` of the backend).

    Returns:
        The API key, without a final line break.

    Raises:
        pro_tes.exceptions.ApiKeyNotSet: Neither variable is set (or they
            are empty).
        pro_tes.exceptions.BackendAuthError: Both variables are set, the
            file can't be read, or the key has characters other than visible
            ASCII (e.g., spaces or line breaks, which can't be sent in
            headers).
    """
    if os.environ.get(name) and os.environ.get(f"{name}_FILE"):
        # FOCA's message would name the variables
        raise BackendAuthError(
            "API key: the variable that `key_env` names and its `_FILE`"
            " variable must not both be set"
        )
    try:
        key = foca_get_env(name)
    except ValueError:
        # the file can't be read; FOCA's message would name the variable
        raise BackendAuthError(
            "API key: the file named in the `_FILE` variable of `key_env`"
            " could not be read"
        ) from None
    # without a final line break, also in the variable (e.g., set from a
    # Secret created from a file), as FOCA reads files
    key = (key or "").removesuffix("\n").removesuffix("\r")
    if not key:
        raise ApiKeyNotSet(
            "API key not set (neither the variable that `key_env` names nor"
            " its `_FILE` variable)"
        )
    if not _API_KEY.fullmatch(key):
        raise BackendAuthError("API key: characters other than visible ASCII")
    return key


class ApiKeyAuth(requests.auth.AuthBase):
    """API key of a request to a TES backend, as a `requests` auth object.

    In `Authorization`, as a bearer token (`Bearer <key>`); in other headers,
    as it is. Its representation names the header only. Sessions of
    configured backends drop the header on redirects to other hosts (cf.
    :py:class:`BackendSession`).

    Attributes:
        header: Header that carries the key.
    """

    def __init__(self, header: str, key: str) -> None:
        """Create the auth object.

        Args:
            header: Header that carries the key.
            key: The API key.
        """
        self.header = header
        bearer = header.lower() == API_KEY_HEADER.lower()
        self._value = f"Bearer {key}" if bearer else key

    def __call__(self, request: requests.PreparedRequest) -> requests.PreparedRequest:
        """Set the header of a request.

        Args:
            request: The request.

        Returns:
            The request, with the header.
        """
        request.headers[self.header] = self._value
        return request

    def __eq__(self, other: object) -> bool:
        """Compare with other auth objects by header and value.

        Args:
            other: Another object.

        Returns:
            Whether `other` is an `ApiKeyAuth` with the same header and
            value (headers compared case-insensitively).
        """
        if not isinstance(other, ApiKeyAuth):
            return NotImplemented
        return (self.header.lower(), self._value) == (
            other.header.lower(),
            other._value,
        )

    def __hash__(self) -> int:
        """Hash by header and value, as compared."""
        return hash((self.header.lower(), self._value))

    def __repr__(self) -> str:
        """Represent the auth object without the key."""
        return f"ApiKeyAuth(header={self.header!r})"


class TokenKey(NamedTuple):
    """Key of a cached access token of proTES.

    Attributes:
        endpoint: URL of the token endpoint.
        client_id: Client ID of proTES.
        scope: Requested scope, if any.
        audience_parameter: Parameter of the requested audience, if any.
        audience: Requested audience, if any.
    """

    endpoint: str
    client_id: str
    scope: str | None
    audience_parameter: str | None
    audience: str | None


@dataclass(frozen=True)
class _Token:
    """Cached access token.

    Attributes:
        value: The access token.
        refresh_at: When to fetch a new token (`time.monotonic()`).
        expires_at: When the token expires (`time.monotonic()`).
    """

    value: str
    refresh_at: float
    expires_at: float


class TokenProvider:
    """Access tokens of proTES (client credentials grant), cached.

    Thread-safe; each process (e.g., each Gunicorn or Celery worker) has its
    own cache. Each token (cf. :py:class:`TokenKey`) is fetched by one
    thread at a time, so that threads that need the same new token at the
    same time wait for the same fetch instead of each fetching one; threads
    that need other tokens (e.g., for other audiences) don't wait for it, nor
    do threads that can still use the cached token while it is refreshed.
    """

    def __init__(self) -> None:
        """Create a provider with empty caches."""
        # guards the caches and the fetches in progress; held during token
        # requests never, and during requests of discovery documents only
        # until the first one of the issuer succeeds
        self._lock = threading.Lock()
        # notified whenever a fetch ends
        self._fetched = threading.Condition(self._lock)
        self._tokens: dict[TokenKey, _Token] = {}
        self._fetching: set[TokenKey] = set()
        self._token_endpoints: dict[str, str] = {}

    def clear(self) -> None:
        """Remove all cached tokens and token endpoints."""
        with self._lock:
            self._tokens.clear()
            self._token_endpoints.clear()

    def get_token(self, config: Tes, audience: str | None = None) -> str:
        """Get an access token of proTES.

        A cached token is used until `refresh_before` seconds before it
        expires (at most half its lifetime before), then a new one is
        fetched (meanwhile, other threads use the cached one); if that
        fails, the cached token is used until it expires. Tokens are cached
        per token endpoint, client, scope and audience; expired ones are
        removed whenever a token is fetched.

        Args:
            config: TES backend configuration.
            audience: Audience of the token, requested with
                `client_credentials.audience_parameter` (ignored if that is
                not set); by default, none.

        Returns:
            The access token.

        Raises:
            pro_tes.exceptions.BackendAuthError: The client ID or secret is
                not set, or no token was obtained.
        """
        client_id = get_env(CLIENT_ID_ENV)
        client_secret = get_env(CLIENT_SECRET_ENV)
        idp = config.client_credentials
        if idp.audience_parameter is None:
            audience = None
        with self._fetched:
            endpoint = self._get_token_endpoint(config=config)
            key = TokenKey(
                endpoint, client_id, idp.scope, idp.audience_parameter, audience
            )
            while True:
                token = self._tokens.get(key)
                now = time.monotonic()
                if token is not None and now < token.refresh_at:
                    return token.value
                if key not in self._fetching:
                    self._fetching.add(key)
                    break
                if token is not None and now < token.expires_at:
                    # being refreshed by another thread: use it meanwhile
                    return token.value
                self._fetched.wait()
        try:
            new = self._fetch_token(
                endpoint=endpoint,
                client_id=client_id,
                client_secret=client_secret,
                idp=idp,
                audience=audience,
            )
        except BackendAuthError as exc:
            with self._fetched:
                self._fetching.discard(key)
                self._fetched.notify_all()
            if token is None or time.monotonic() >= token.expires_at:
                raise
            # the messages of BackendAuthError name endpoints, audiences and
            # error types only, never tokens or client secrets
            # nosemgrep  # logger-credential-disclosure: see above
            logger.warning("Using the cached access token until it expires: %s", exc)
            return token.value
        with self._fetched:
            now = time.monotonic()
            for stale in [k for k, v in self._tokens.items() if now >= v.expires_at]:
                del self._tokens[stale]
            self._tokens[key] = new
            self._fetching.discard(key)
            self._fetched.notify_all()
        return new.value

    def _get_token_endpoint(self, config: Tes) -> str:
        """Get the token endpoint, from the config or the issuer's discovery.

        Args:
            config: TES backend configuration.

        Returns:
            URL of the token endpoint.

        Raises:
            pro_tes.exceptions.BackendAuthError: Neither token endpoint nor
                issuer is set, or the discovery document can't be fetched,
                is not of the issuer, or has no token endpoint with an
                allowed URL scheme.
        """
        idp = config.client_credentials
        if idp.token_endpoint is not None:
            return idp.token_endpoint
        issuer = idp.issuer
        if issuer is None:
            raise BackendAuthError("No issuer or token endpoint of proTES' client")
        cached = self._token_endpoints.get(issuer)
        if cached is not None:
            return cached
        url = f"{issuer.rstrip('/')}/{OIDC_CONFIG_PATH}"
        try:
            # no credentials from `.netrc` (cf. `BackendSession`)
            response = requests.get(url, auth=NO_CREDENTIALS, timeout=idp.timeout)
            response.raise_for_status()
            document = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise BackendAuthError(
                f"OpenID Connect discovery document of {issuer!r} unavailable:"
                f" {type(exc).__name__}"
            ) from exc
        if not isinstance(document, dict) or document.get("issuer") != issuer:
            raise BackendAuthError(
                f"OpenID Connect discovery document of {issuer!r} is invalid"
            )
        endpoint = document.get("token_endpoint")
        scheme = None
        if isinstance(endpoint, str):
            with suppress(ValueError):
                scheme = split_server_url(endpoint, "token endpoint").scheme
        if not isinstance(endpoint, str) or scheme not in config.url_schemes:
            raise BackendAuthError(
                f"OpenID Connect discovery document of {issuer!r} has no valid token"
                f" endpoint with an allowed URL scheme ({config.url_schemes}), without"
                " user info"
            )
        self._token_endpoints[issuer] = endpoint
        return endpoint

    @staticmethod
    def _fetch_token(
        endpoint: str,
        client_id: str,
        client_secret: str,
        idp: ClientCredentials,
        audience: str | None = None,
    ) -> _Token:
        """Fetch an access token with the client credentials grant.

        Args:
            endpoint: URL of the token endpoint.
            client_id: Client ID of proTES.
            client_secret: Client secret of proTES.
            idp: Settings of the client of proTES.
            audience: Audience of the token, requested in the parameter
                `idp.audience_parameter`; by default, none.

        Returns:
            The access token, with the time to fetch a new one.

        Raises:
            pro_tes.exceptions.BackendAuthError: No access token was
                obtained.
        """
        data = {"grant_type": "client_credentials"}
        if idp.scope is not None:
            data["scope"] = idp.scope
        # not secret: names the backend in errors
        target = ""
        if audience is not None and idp.audience_parameter is not None:
            data[idp.audience_parameter] = audience
            target = f" for {idp.audience_parameter} {audience!r}"
        # none from `.netrc` besides the client's (cf. `BackendSession`)
        auth: tuple[str, str] | requests.auth.AuthBase = NO_CREDENTIALS
        if idp.auth_method == "client_secret_basic":
            # encoded as per RFC 6749, section 2.3.1
            auth = (quote_plus(client_id), quote_plus(client_secret))
        else:
            data.update(client_id=client_id, client_secret=client_secret)
        start = time.monotonic()
        try:
            response = requests.post(
                endpoint,
                data=data,
                auth=auth,
                headers={"Accept": "application/json"},
                timeout=idp.timeout,
                # the client credentials must not be sent elsewhere
                allow_redirects=False,
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            # without the response body, which may echo the request
            status = exc.response.status_code if exc.response is not None else None
            raise BackendAuthError(
                f"No access token{target} from {endpoint}: {type(exc).__name__}"
                f" (status {status})"
            ) from exc
        try:
            body = response.json()
        except ValueError as exc:
            raise BackendAuthError(
                f"No access token{target} from {endpoint}: invalid response"
            ) from exc
        if not isinstance(body, dict):
            raise BackendAuthError(
                f"No access token{target} from {endpoint}: invalid response"
            )
        value = body.get("access_token")
        token_type = body.get("token_type", "Bearer")
        if not (isinstance(value, str) and value) or (
            not isinstance(token_type, str) or token_type.lower() != "bearer"
        ):
            raise BackendAuthError(
                f"No bearer access token{target} in the response of {endpoint}"
            )
        lifetime = body.get("expires_in")
        if not isinstance(lifetime, int | float) or isinstance(lifetime, bool):
            lifetime = DEFAULT_TOKEN_LIFETIME
        lifetime = max(float(lifetime), 0.0)
        margin = min(float(idp.refresh_before), lifetime / 2)
        return _Token(
            value=value,
            refresh_at=start + lifetime - margin,
            expires_at=start + lifetime,
        )


token_provider = TokenProvider()


def token_audience(
    backend: Backend, entry: ServiceEntry | RegistryEntry, config: Tes
) -> str | None:
    """Get the audience of the access tokens of proTES for a backend.

    Args:
        backend: The backend.
        entry: Entry of the backend in `custom.tes.backends` (the registry
            entry, for discovered backends).
        config: TES backend configuration.

    Returns:
        The `audience` of the backend's entry, or else its URL (for
        discovered backends, always their URL); `None` if audiences are not
        requested (`client_credentials.audience_parameter`).
    """
    if config.client_credentials.audience_parameter is None:
        return None
    if isinstance(entry, TesServiceEntry) and entry.audience is not None:
        return entry.audience
    return backend.url


def get_backend_list(public_url: str | None = None) -> BackendList:
    """Get the backend list of proTES.

    The entries are validated again (a small cost); the backends discovered
    in registries are cached per process. Must be called in an app context.

    Args:
        public_url: Public URL of proTES; by default, `server.public_url`
            of the app's config.

    Returns:
        The backends of `custom.tes.backends`.
    """
    if public_url is None:
        public_url = get_config().server.public_url
    return BackendList(
        get_custom_config(CustomConfig).tes.backends, api="tes", public_url=public_url
    )


def get_backends(refresh: bool = False) -> list[Backend]:
    """Get the TES backends that tasks may be forwarded to, in order.

    Must be called in an app context.

    Args:
        refresh: Whether to read the registries now (rate-limited).

    Returns:
        The configured backends, and those discovered in registries, in the
        order of `custom.tes.backends` (cf.
        :py:meth:`foca.plugins.backends.BackendList.expand`).
    """
    return get_backend_list().expand(refresh=refresh)


def get_backend(url: str) -> tuple[Backend, ServiceEntry | RegistryEntry]:
    """Get a TES backend by its URL, and the entry it comes from.

    If no backend has the URL, the registries are read again (rate-limited),
    as another process (e.g., the one that forwarded a task that the Celery
    worker tracks) may have discovered the backend already. Must be called
    in an app context.

    Args:
        url: Base URL of the backend; URLs are compared normalized (e.g.,
            ignoring trailing slashes and the case of the host).

    Returns:
        The backend, and its entry of `custom.tes.backends` (the registry
        entry, for discovered backends), e.g., with its credentials.

    Raises:
        pro_tes.exceptions.BackendNotConfigured: No backend has the URL.
    """
    backend_list = get_backend_list()
    backend = backend_list.find(url)
    if backend is None:
        raise BackendNotConfigured(f"TES backend not configured: {url}")
    return backend, backend_list.entry_for(backend)


def service_info_fields() -> dict[str, Any]:
    """Get the service info fields with the TES backends of proTES.

    Served with the service info (`service_info.runtime_fields`). Must be
    called in an app context.

    Returns:
        The TES backends (`backends`): identifier, URL, source, group and
        labels of each, without credentials (cf.
        :py:meth:`foca.plugins.backends.BackendList.describe`), unless
        `custom.service_info.list_backends` is false; the backend parameters
        they support, as far as known (cf.
        :py:meth:`BackendVersions.parameters`; the config of the service info
        wins); and what clients may choose per task (`gateway`: the path of
        the plugin listing, whether clients may choose pipelines and backends,
        and the capabilities of the plugins, without plugin identifiers; cf.
        :py:func:`foca.plugins.api.service_info_fields`), unless the
        plugins can't be loaded (then the app doesn't start, with the
        error of the plugins).
    """
    fields: dict[str, Any] = {
        "tesResources_backend_parameters": backend_versions.parameters(),
    }
    if get_custom_config(CustomConfig).service_info.list_backends:
        fields["backends"] = get_backend_list().describe()
    try:
        fields.update(plugins_api.service_info_fields(plugins_url=PLUGINS_PATH))
    except ValueError:
        logger.warning("Plugins not loaded; no gateway fields in the service info")
    return fields


def _causes(exc: BaseException) -> Iterator[BaseException]:
    """Get an exception and the exceptions it was caused by.

    Args:
        exc: Exception, e.g., of `requests`.

    Yields:
        The exception, and the exceptions it was raised from or during, or
        that it wraps (e.g., the `reason` of errors of `urllib3`).
    """
    seen: list[BaseException] = []
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop()
        if current is None or any(current is other for other in seen):
            continue
        seen.append(current)
        yield current
        reason = getattr(current, "reason", None)
        pending.extend(
            [
                current.__cause__,
                current.__context__,
                reason if isinstance(reason, BaseException) else None,
                *(arg for arg in current.args if isinstance(arg, BaseException)),
            ]
        )


def quote_id(task_id: str) -> str:
    """Quote the identifier of a task at a backend, as a path segment.

    Args:
        task_id: Identifier of the task, as the backend set it.

    Returns:
        The identifier, with all characters but unreserved ones
        percent-encoded, also the dots of the identifiers `.` and `..`, so
        that it can't change the path of requests.
    """
    quoted = quote(task_id, safe="")
    if quoted in (".", ".."):
        quoted = quoted.replace(".", "%2E")
    return quoted


def not_sent(exc: requests.RequestException) -> bool:
    """Check whether a failed request was certainly not received.

    Only errors that prevent the connection from being established count:
    the connection was refused, the host was not resolved, the connection
    timed out, or the server's certificate was not accepted; and errors of
    requests that could not be prepared (e.g., invalid headers). For all others
    (e.g., read timeouts, or connections lost after the request was sent),
    the server may have received, and processed, the request.

    Args:
        exc: Error of the request.

    Returns:
        Whether the server certainly did not receive the request.
    """
    if isinstance(exc, NOT_SENT_ERRORS):
        return True
    # `NewConnectionError` (e.g., connection refused, host not resolved) is
    # a subclass of `ConnectTimeoutError`
    return any(
        isinstance(cause, ConnectTimeoutError | ssl.SSLCertVerificationError)
        for cause in _causes(exc)
    )


def known_fields(value: Any, model: type = tes.Task) -> Any:
    """Drop the fields of a task that the models of py-tes don't know.

    py-tes raises on such fields, but backends may add them to what they serve
    (e.g., TESP: `author`). Applies to the task and the objects nested in it
    (`_NESTED_MODELS`); free-form maps (e.g., `tags`) are kept.

    Args:
        value: Task as served by a backend (JSON), or an object or a list of
            objects nested in it; other values are returned as they are.
        model: Model of py-tes of the value.

    Returns:
        The value, without the unknown fields; not changed in place.
    """
    if isinstance(value, list):
        # only objects: lists of lists are invalid, however deep they are
        return [
            known_fields(item, model) if isinstance(item, dict) else item
            for item in value
        ]
    if not isinstance(value, dict):
        return value
    fields = signature(model).parameters
    nested = _NESTED_MODELS.get(model, {})
    known: dict[str, Any] = {}
    for key, item in value.items():
        # py-tes converts the keys of objects
        name = camel_to_snake(key)
        if name not in fields:
            logger.debug("Field %r of a task of a backend ignored", key)
        elif name in nested:
            known[key] = known_fields(item, nested[name])
        else:
            known[key] = item
    return known


class TesClient(tes.HTTPClient):
    """Client of a TES backend, authenticated as configured for the backend.

    Credentials are looked up for each request (cf.
    :py:meth:`TesClient._request_params`). Tasks are created, got and
    canceled with a single request each, to the API path of the backend
    (`api_path` of its entry, or the one found for discovered backends;
    unlike py-tes, which tries other paths too, and so may create a task
    more than once); redirects of `POST` requests are not followed.

    Attributes:
        backend: The backend.
        entry: Entry of the backend in `custom.tes.backends` (the registry
            entry, for discovered backends).
        api_path: Path of the TES API, relative to the URL of the backend;
            read on first use for discovered backends, which may raise
            :py:class:`pro_tes.exceptions.BackendRequestNotSent`.
        max_response_size: Maximum size of each response that is read, in
            bytes (`custom.tes.max_response_size`); larger responses raise
            :py:class:`pro_tes.exceptions.BackendResponseTooLarge`.
    """

    def __init__(
        self,
        url: str,
        backend: Backend,
        entry: ServiceEntry | RegistryEntry,
        timeout: int | None = None,
    ) -> None:
        """Create a client.

        Args:
            url: URL of the backend, possibly with a base path.
            backend: The backend.
            entry: Entry of the backend in `custom.tes.backends` (the
                registry entry, for discovered backends), with its
                credentials.
            timeout: Timeout of requests, in seconds; by default
                `custom.tes.timeout`.
        """
        config = get_custom_config(CustomConfig).tes
        if timeout is None:
            timeout = config.timeout
        super().__init__(url=url, timeout=timeout)
        self.backend = backend
        self.entry = entry
        self.max_response_size = config.max_response_size
        # discovered backends: read on first use
        self._api_path: str | None = None
        if isinstance(entry, TesServiceEntry):
            self._api_path = entry.api_path
        elif not isinstance(entry, RegistryEntry):
            self._api_path = DEFAULT_API_PATH
        # discovered backends: each connection is checked
        self.guarded: GuardedClient | None = None
        if isinstance(entry, RegistryEntry):
            self.guarded = GuardedClient(
                timeout=timeout,
                allow_private_addresses=entry.allow_private_addresses,
                # FOCA discovers `https` services only
                allow_http=False,
                max_response_size=self.max_response_size,
            )

    @property
    def api_path(self) -> str:
        """Path of the TES API, relative to the URL of the backend.

        That of its entry; for discovered backends, read on first use (cf.
        :py:class:`ApiPaths`).

        Raises:
            pro_tes.exceptions.BackendRequestNotSent: The path of a
                discovered backend can't be read now (e.g., it is
                unavailable).
            pro_tes.exceptions.BackendAuthError: No credentials are
                available to read it (`custom.tes.probe_with_token`).
        """
        if self._api_path is None:
            self._api_path = api_paths.get(self)
        return self._api_path

    def forward(
        self,
        outbound: OutboundRequest,
        task: tes.Task,
        connect_timeout: float | None = None,
    ) -> tuple[str, BackendResponse]:
        """Relay a task, with a single request, as the plugins prepared it.

        The request has the method, query and headers of the outbound request
        (cf. :py:meth:`foca.plugins.PipelineRun.attempts`; usually `POST
        /ga4gh/tes/v1/tasks`), its path with the API path of the backend for
        the default one (plugins see the path of the API of proTES, cf.
        :py:func:`pro_tes.gateway.check_outbound`), the task as body, and the
        credentials of the backend (none if the plugins set `outbound.auth`
        to `none`; plugins can't choose other credentials), added after the
        plugins ran.

        Args:
            outbound: Outbound request, after the `forward` phase.
            task: Task to relay (cf. :py:func:`pro_tes.gateway.relayed_task`).
            connect_timeout: Timeout of connecting, in seconds, if shorter
                than `CONNECT_TIMEOUT` (e.g., the time left to forward the
                task).

        Returns:
            Identifier of the task at the backend, and the response of the
            backend.

        Raises:
            requests.RequestException: The backend did not accept the task:
                it was not reached (cf. :py:func:`not_sent`), or it rejected
                the task (e.g., with a client error, or with a server error
                that its entry lists as a refusal, cf.
                :py:func:`refusal_statuses`).
            pro_tes.exceptions.BackendAuthError: No credentials are
                available.
            pro_tes.exceptions.BackendOutcomeUnknown: The backend may have
                accepted the task, but did not confirm it with its
                identifier (e.g., it answered with another server error).
        """
        path = outbound.path
        if path.startswith(f"{DEFAULT_API_PATH}/"):
            if connect_timeout is not None and connect_timeout <= 0:
                raise requests.ConnectTimeout(f"No time left to connect to {self.url}")
            started = time.monotonic()
            if self._api_path is None:
                # discovered backends: read first, within the time left
                self._api_path = api_paths.get(
                    self,
                    timeout=PROBE_TIMEOUT
                    if connect_timeout is None
                    else min(PROBE_TIMEOUT, connect_timeout),
                )
            api_path = self.api_path
            if connect_timeout is not None:
                connect_timeout -= time.monotonic() - started
            path = f"{api_path}{path.removeprefix(DEFAULT_API_PATH)}"
        response = self._send(
            method=outbound.method,
            url=f"{self.url}{path}",
            data=task.as_json(),
            params=outbound.query,
            headers=dict(outbound.headers),
            # plugins may drop the credentials of the backend, but not
            # choose others (e.g., send proTES's token to a backend that
            # gets none)
            auth="none" if outbound.auth == "none" else None,
            connect_timeout=connect_timeout,
            refusals=refusal_statuses(self.entry),
        )
        try:
            body = response.json()
        except (ValueError, RecursionError):
            # e.g., invalid or too deeply nested JSON: the outcome is unknown
            body = None
        task_id = body.get("id") if isinstance(body, dict) else None
        if not isinstance(task_id, str) or not task_id:
            raise BackendOutcomeUnknown(
                f"TES backend {self.url} accepted the task without an identifier",
                reason="no_task_id",
            )
        return task_id, BackendResponse(
            status=response.status_code,
            headers=response_headers(response),
            payload=body,
        )

    def get_task(self, task_id: str, view: str = "BASIC") -> tes.Task:
        """Get a task (`GET /tasks/{id}`), with a single request.

        Args:
            task_id: Identifier of the task at the backend.
            view: View of the task (`MINIMAL`, `BASIC` or `FULL`).

        Returns:
            The task, without the fields that py-tes doesn't know (cf.
            :py:func:`known_fields`).

        Raises:
            requests.RequestException: The request failed, or the backend
                answered with an error.
            pro_tes.exceptions.BackendAuthError: No credentials are
                available.
        """
        kwargs = self._request_params(params={"view": view})
        timeout = kwargs.pop("timeout")
        url = f"{self.url}{self.api_path}/tasks/{quote_id(task_id)}"
        response = self._request(
            "GET", url, timeout=timeout, limited=view == "FULL", **kwargs
        )
        response.raise_for_status()
        body = response.json()
        if isinstance(body, dict):
            # also for any other code that gets tasks from backends
            body = upgrade_task(body, backend_version(self.backend, probe=False))
        task: tes.Task = unmarshal(known_fields(body), tes.Task)
        return task

    def service_info(self, auth: str | None = None) -> Any:
        """Get the service info (`GET /service-info`), with a single request.

        Args:
            auth: Name of the credentials to use (e.g., `none`, as service
                infos are public); `None` for those of the backend.

        Returns:
            The service info, as the backend serves it.

        Raises:
            requests.RequestException: The request failed, or the backend
                answered with an error.
            pro_tes.exceptions.BackendAuthError: No credentials are
                available.
            ValueError: The response is no JSON.
        """
        response = self.get_service_info(
            f"{self.url}{self.api_path}/service-info", auth=auth
        )
        response.raise_for_status()
        return response.json()

    def get_service_info(self, url: str, auth: str | None = None) -> requests.Response:
        """Send a single `GET` request for a service info, whatever the answer.

        Args:
            url: URL of the service info.
            auth: Name of the credentials to use; `None` for those of the
                backend.

        Returns:
            The response, with any status.

        Raises:
            requests.RequestException: The request failed.
            pro_tes.exceptions.BackendAuthError: No credentials are
                available.
        """
        kwargs = self._request_params(auth=auth)
        timeout = kwargs.pop("timeout")
        return self._request("GET", url, timeout=timeout, **kwargs)

    def cancel_task(self, task_id: str) -> None:
        """Cancel a task (`POST /tasks/{id}:cancel`), with a single request.

        Args:
            task_id: Identifier of the task at the backend.

        Raises:
            requests.RequestException: The backend was not reached (cf.
                :py:func:`not_sent`), or it rejected the request.
            pro_tes.exceptions.BackendAuthError: No credentials are
                available.
            pro_tes.exceptions.BackendOutcomeUnknown: The backend may have
                canceled the task, but did not confirm it.
        """
        self._send(
            method="POST",
            url=f"{self.url}{self.api_path}/tasks/{quote_id(task_id)}:cancel",
        )

    def _send(
        self,
        method: str,
        url: str,
        data: str | None = None,
        params: dict[str, list[str]] | None = None,
        headers: dict[str, str] | None = None,
        auth: str | None = None,
        connect_timeout: float | None = None,
        refusals: Collection[int] = (),
    ) -> requests.Response:
        """Send a request once, e.g., a `POST` request to create a task.

        Redirects are not followed.

        Args:
            method: HTTP method.
            url: URL of the request.
            data: JSON body of the request.
            params: Query parameters of the request.
            headers: Headers of the request; credentials and the media type
                of the body are set after them.
            auth: Name of the credentials to use; `None` for those of the
                backend.
            connect_timeout: Timeout of connecting, in seconds, if shorter
                than `CONNECT_TIMEOUT`.
            refusals: Server error statuses (5xx) that count as refusals,
                i.e., answers without processing the request (e.g., `503`
                to requests to create tasks); none by default.

        Returns:
            The response, with a success status (2xx).

        Raises:
            requests.RequestException: The request was certainly not
                processed: it was not received (cf. :py:func:`not_sent`), or
                it was answered with a status other than 2xx and 5xx (e.g.,
                a client error, or a redirect, which is not followed), or
                with one of `refusals`.
            pro_tes.exceptions.BackendAuthError: No credentials are
                available.
            pro_tes.exceptions.BackendOutcomeUnknown: The request may have
                been processed: it failed after it may have been received
                (e.g., the response timed out), or it was answered with a
                server error (5xx) other than `refusals`.
        """
        deadline = (
            None if connect_timeout is None else time.monotonic() + connect_timeout
        )
        # may raise before anything is sent, e.g., without credentials
        kwargs = self._request_params(data=data, params=params, auth=auth)
        connect, read = kwargs.pop("timeout")
        if deadline is not None:
            # getting a token may have taken some of the time
            left = deadline - time.monotonic()
            if left <= 0:
                raise requests.ConnectTimeout(f"No time left to connect to {url}")
            connect = min(connect, left)
        merged = CaseInsensitiveDict(headers or {})
        merged.update(kwargs["headers"])
        kwargs["headers"] = merged
        # e.g., redirects of authentication gateways would turn requests
        # into `GET` requests, whose answers could be taken for confirmations
        kwargs["allow_redirects"] = False
        try:
            response = self._request(method, url, timeout=(connect, read), **kwargs)
        except requests.RequestException as exc:
            if not_sent(exc):
                raise
            reason = "connection_lost"
            if isinstance(exc, requests.ReadTimeout):
                reason = "read_timeout"
            elif isinstance(exc, BackendResponseTooLarge):
                reason = "response_too_large"
            raise BackendOutcomeUnknown(
                f"Outcome of {method} {url} unknown: {type(exc).__name__}",
                reason=reason,
            ) from exc
        if 200 <= response.status_code < 300:
            return response
        if response.status_code >= 500 and response.status_code not in refusals:
            # e.g., gateways answer 502 or 504 also when the backend behind
            # them got the request
            raise BackendOutcomeUnknown(
                f"Outcome of {method} {url} unknown: status {response.status_code}",
                reason=f"http_{response.status_code}",
            )
        raise requests.HTTPError(
            f"{method} {url} failed: status {response.status_code}",
            response=response,
        )

    def _request(
        self,
        method: str,
        url: str,
        timeout: tuple[float, float],
        limited: bool = False,
        **kwargs: Any,
    ) -> requests.Response:
        """Send a request, through the guarded client for discovered backends.

        Discovered backends: the guarded client limits the whole request to
        `custom.tes.timeout` seconds (`timeout` is not used) and connecting
        to FOCA's `MAX_CONNECT_TIMEOUT` seconds; it never follows redirects.

        Args:
            method: HTTP method.
            url: URL of the request.
            timeout: Timeouts of connecting and of reading, in seconds
                (configured backends only).
            limited: Whether the response of a configured backend must be
                read within the timeout as a whole, like all of discovered
                backends (e.g., tasks in the view `FULL`); otherwise the
                timeout counts time without data. The size of responses is
                limited either way (`max_response_size`).
            **kwargs: Other arguments of `requests.request()`; for discovered
                backends, only `params`, `headers`, `data` and `auth`.

        Returns:
            The response, read up to `max_response_size` bytes.

        Raises:
            pro_tes.exceptions.BackendResponseTooLarge: The response is
                larger (logged as an error).
            requests.RequestException: The request failed; for discovered
                backends, :py:class:`pro_tes.exceptions.BackendRequestNotSent`
                (or :py:class:`pro_tes.exceptions.BackendAddressNotAllowed`)
                if it certainly wasn't sent, and `requests.ReadTimeout` or
                `requests.ConnectionError` if it may have been.
        """
        if self.guarded is None:
            if kwargs.get("allow_redirects", True):
                kwargs["hooks"] = {"response": skip_redirect_body}
            return read_limited(
                backend_request(method, url, timeout=timeout, stream=True, **kwargs),
                max_size=self.max_response_size,
                timeout=timeout[1] if limited else None,
            )
        unsupported = set(kwargs) - {
            "params",
            "headers",
            "data",
            "auth",
            "allow_redirects",
        }
        if unsupported:
            raise TypeError(f"Unsupported arguments of guarded requests: {unsupported}")
        try:
            guarded = self.guarded.request(
                method,
                url,
                params=kwargs.get("params"),
                headers=kwargs.get("headers"),
                data=kwargs.get("data"),
                auth=kwargs.get("auth"),
            )
        except (AddressNotAllowed, HostNotResolved) as exc:
            raise BackendAddressNotAllowed(str(exc)) from exc
        except RequestNotSent as exc:
            # FOCA reports errors as not sent only before sending started,
            # also TLS errors and invalid requests
            if any(
                isinstance(cause, ConnectTimeoutError)
                and not isinstance(cause, NewConnectionError)
                for cause in _causes(exc)
            ):
                raise BackendConnectTimeout(str(exc)) from exc
            raise BackendRequestNotSent(str(exc)) from exc
        except ResponseTooLarge as exc:
            raise too_large(url, self.max_response_size) from exc
        except RequestMaybeSent as exc:
            if exc.reason == "read_timeout":
                raise requests.ReadTimeout(str(exc)) from exc
            raise requests.ConnectionError(str(exc)) from exc
        return as_response(guarded, url)

    def _request_params(
        self,
        data: str | None = None,
        params: dict[str, Any] | None = None,
        auth: str | None = None,
    ) -> dict[str, Any]:
        """Compile the parameters of a request, with credentials.

        Args:
            data: JSON body of the request.
            params: Query parameters of the request.
            auth: Name of the credentials to use (`client_credentials`,
                `basic`, `api_key` or `none`); `None` for those of the
                backend.

        Returns:
            Keyword arguments of the request (`requests`), with the timeouts
            of connecting (`CONNECT_TIMEOUT`, at most `timeout`) and of the
            request (`timeout`).

        Raises:
            pro_tes.exceptions.BackendAuthError: No credentials are available.
        """
        kwargs: dict[str, Any] = super()._request_params(data=data, params=params)
        kwargs["timeout"] = (min(CONNECT_TIMEOUT, self.timeout), self.timeout)
        config = get_custom_config(CustomConfig).tes
        if isinstance(self.entry, RegistryEntry):
            # redirects could lead to any address (the guarded client of
            # discovered backends doesn't follow them either)
            kwargs["allow_redirects"] = False
        if auth is None:
            auth = self.backend.auth
        if auth == "client_credentials":
            token = token_provider.get_token(
                config=config,
                audience=token_audience(self.backend, self.entry, config),
            )
            kwargs["headers"]["Authorization"] = f"Bearer {token}"
        elif auth == "basic":
            basic = self.entry.basic if isinstance(self.entry, ServiceEntry) else None
            if basic is None:
                # prevented by the config validation
                raise BackendAuthError(f"No Basic credentials of {self.backend.url}")
            kwargs["auth"] = (get_env(basic.username_env), get_env(basic.password_env))
        elif auth == "api_key":
            api_key = (
                self.entry.api_key if isinstance(self.entry, TesServiceEntry) else None
            )
            if api_key is None:
                # prevented by the config validation (also for other
                # backends, as plugins can't choose credentials)
                raise BackendAuthError(f"No API key of {self.backend.url}")
            try:
                key = read_api_key(api_key.key_env)
            except BackendAuthError as exc:
                # the messages name neither the key nor the variables; both
                # classes take a message only
                raise type(exc)(f"TES backend {self.backend.url}: {exc}") from None
            kwargs["auth"] = ApiKeyAuth(header=api_key.header, key=key)
        elif auth != "none":
            raise BackendAuthError(
                f"Unknown credentials {auth!r} of {self.backend.url}"
            )
        return kwargs


def response_headers(response: requests.Response) -> Headers:
    """Get the headers of a response, for the plugins of the `response` phase.

    Headers that FOCA doesn't accept (e.g., with NUL characters) are left
    out: the backend accepted the task, so they must not fail the attempt.

    Args:
        response: Response of a backend.

    Returns:
        The headers of the response.
    """
    headers = Headers()
    for name, value in response.headers.items():
        try:
            headers[name] = value
        except (TypeError, ValueError):
            logger.warning("Header %r of the response of a backend left out", name)
    return headers


class _NoCredentials(requests.auth.AuthBase):
    """No credentials, so that `requests` takes none from `.netrc`."""

    def __call__(self, request: requests.PreparedRequest) -> requests.PreparedRequest:
        """Leave a request as it is.

        Args:
            request: The request.

        Returns:
            The request.
        """
        return request


# no credentials, also none from `.netrc`
NO_CREDENTIALS = _NoCredentials()


class BackendSession(requests.Session):
    """Session of requests to configured backends, without `.netrc`.

    `requests` takes credentials from a `.netrc` file of the environment
    (`~/.netrc`, or the file of `NETRC`) for requests without credentials of
    their own, instead of proTES' access token, and again after each
    redirect. This session never does: requests get only the credentials of
    their backend. Other settings of the environment, such as proxies and CA
    certificates, still apply. Credentials are dropped on redirects to other
    hosts or ports, and from `https` to `http`, as `requests` does: those in
    `Authorization`, and API keys in other headers (cf.
    :py:class:`ApiKeyAuth`).
    """

    def __init__(self) -> None:
        """Create a session."""
        super().__init__()
        self.auth = NO_CREDENTIALS
        # headers with credentials, dropped on redirects to other hosts;
        # API key headers are added as requests are prepared, so a session
        # is used for one request only (cf. `backend_request`)
        self._credential_headers = {"Authorization"}

    def prepare_request(self, request: requests.Request) -> requests.PreparedRequest:
        """Prepare a request, and note the header of its API key, if any.

        Args:
            request: The request.

        Returns:
            The prepared request.
        """
        if isinstance(request.auth, ApiKeyAuth):
            self._credential_headers.add(request.auth.header)
        return super().prepare_request(request)

    def rebuild_auth(
        self, prepared_request: requests.PreparedRequest, response: requests.Response
    ) -> None:
        """Drop the credentials of a redirect to another host; add none.

        Args:
            prepared_request: The request of the redirect.
            response: The response with the redirect.
        """
        headers = prepared_request.headers
        if self.should_strip_auth(str(response.request.url), str(prepared_request.url)):
            for name in self._credential_headers:
                headers.pop(name, None)


def backend_request(method: str, url: str, **kwargs: Any) -> requests.Response:
    """Send a request to a configured backend (cf. :py:class:`BackendSession`).

    Args:
        method: HTTP method.
        url: URL of the request.
        **kwargs: Other arguments of `requests.request()`.

    Returns:
        The response.
    """
    with BackendSession() as session:
        return session.request(method, url, **kwargs)


def skip_redirect_body(response: requests.Response, **_: Any) -> None:
    """Leave the body of a redirect unread (hook of `requests`).

    `requests` reads the body of each redirect that it follows as a whole
    otherwise, and keeps it in the history of the response; the connection
    is closed instead.

    Args:
        response: A response of a backend.
        **_: Other arguments of the hook.
    """
    if response.is_redirect:
        response._content = b""


def read_limited(
    response: requests.Response, max_size: int, timeout: float | None = None
) -> requests.Response:
    """Read the body of a streamed response, up to a size.

    Bodies of answers with other statuses than 2xx are cut off at the size
    instead, as their status decides how they are handled.

    Args:
        response: Streamed response.
        max_size: Maximum size of the body (decoded), in bytes.
        timeout: Maximum time to read it, in seconds, if any; as a whole, as
            the timeout of requests only counts time without data.

    Returns:
        The response, with its body.

    Raises:
        pro_tes.exceptions.BackendResponseTooLarge: The body of a 2xx answer
            is larger (logged as an error).
        requests.ConnectionError: The body can't be read.
        requests.Timeout: Reading the body takes longer.
    """
    content = bytearray()
    deadline = None if timeout is None else time.monotonic() + timeout
    with response:
        # not `iter_content`, which waits for whole chunks, however long they take
        try:
            # at most a byte more than the limit (decoded)
            while chunk := response.raw.read1(
                min(RESPONSE_CHUNK_SIZE, max_size + 1 - len(content)),
                decode_content=True,
            ):
                content += chunk
                if len(content) > max_size:
                    if not 200 <= response.status_code < 300:
                        # error answers (e.g., pages of gateways): their
                        # status decides, so that refusals stay refusals
                        del content[max_size:]
                        break
                    raise too_large(response.url, max_size)
                if deadline is not None and time.monotonic() >= deadline:
                    raise requests.Timeout(
                        f"Response not read within {timeout} seconds",
                        response=response,
                    )
        except HTTPError as exc:
            raise requests.ConnectionError(str(exc), response=response) from exc
    response._content = bytes(content)
    return response


def too_large(url: str, max_size: int) -> BackendResponseTooLarge:
    """Log that a response is too large, and get the error to raise.

    Args:
        url: URL of the request.
        max_size: Maximum size of responses, in bytes.

    Returns:
        The error.
    """
    logger.error(
        "Response of TES backend larger than %d bytes, not read"
        " (`custom.tes.max_response_size`): %s",
        max_size,
        url,
    )
    return BackendResponseTooLarge(f"Response larger than {max_size} bytes: {url}")


def as_response(guarded: HttpResponse, url: str) -> requests.Response:
    """Get a response of the guarded client as a response of `requests`.

    Args:
        guarded: Response of the guarded client, with its whole body.
        url: URL of the request.

    Returns:
        The response; its encoding is that of its media type, as `requests`
        finds it.
    """
    response = requests.Response()
    response.status_code = guarded.status
    try:
        response.reason = HTTPStatus(guarded.status).phrase
    except ValueError:
        response.reason = ""
    response.headers = CaseInsensitiveDict(guarded.headers)
    # the body, read already (`requests` keeps it in this attribute)
    response._content = guarded.content
    response.url = url
    response.encoding = requests.utils.get_encoding_from_headers(response.headers)
    return response


def create_client(host: str, base_path: str = "") -> TesClient:
    """Create a client of a configured TES backend.

    Args:
        host: Base URL of the backend, as configured.
        base_path: Path to append to `host`, if any.

    Returns:
        Client of the backend.

    Raises:
        pro_tes.exceptions.BackendNotConfigured: The backend is not
            configured.
        ValueError: The URL is invalid.
    """
    backend, entry = get_backend(url=host)
    url = f"{host.rstrip('/')}/{base_path.strip('/')}"
    return TesClient(url=url, backend=backend, entry=entry)


def client_for(
    backend: Backend,
    timeout: int | None = None,
    entry: ServiceEntry | RegistryEntry | None = None,
) -> TesClient:
    """Create a client of a candidate backend, e.g., of a pipeline run.

    Args:
        backend: Backend, as expanded from `custom.tes.backends` (cf.
            :py:func:`get_backends`).
        timeout: Timeout of requests, in seconds; by default
            `custom.tes.timeout`.
        entry: Entry of the backend (cf. :py:func:`backend_entry`), if the
            caller has it already; looked up otherwise.

    Returns:
        Client of the backend, with the credentials of its entry.

    Raises:
        pro_tes.exceptions.BackendNotConfigured: No entry of
            `custom.tes.backends` yields the backend (e.g., the list changed
            meanwhile).
    """
    if entry is None:
        entry = backend_entry(backend)
    return TesClient(url=backend.url, backend=backend, entry=entry, timeout=timeout)


def backend_entry(backend: Backend) -> ServiceEntry | RegistryEntry:
    """Get the entry of `custom.tes.backends` that a candidate backend comes from.

    Args:
        backend: Backend, as expanded from `custom.tes.backends` (cf.
            :py:func:`get_backends`).

    Returns:
        The entry of the backend; the registry entry, for discovered
        backends.

    Raises:
        pro_tes.exceptions.BackendNotConfigured: No entry of
            `custom.tes.backends` yields the backend (e.g., the list changed
            meanwhile).
    """
    try:
        return get_backend_list().entry_for(backend)
    except KeyError as exc:
        raise BackendNotConfigured(
            f"TES backend not configured: {backend.url}"
        ) from exc


def reported_version(service_info: Any) -> TesVersion | None:
    """Get the TES version that a service info reports, read leniently.

    Backends report it in different ways (e.g., tesk-api 1.1.0: artifact `tes`,
    version `1.0`, while TESK's chart has it as artifact `TES` and a number;
    Poiesis: `v1.1.0`), or report none (Funnel 0.11.14: an empty `type.version`).

    Args:
        service_info: Service info, as served by a backend.

    Returns:
        The version; `None` if it reports none that proTES supports.
    """
    if not is_tes(service_info):
        return None
    version = TesVersion.parse(service_info["type"].get("version"))
    return version if version in SUPPORTED else None


def is_tes(service_info: Any) -> bool:
    """Tell whether a service info is that of a TES service.

    Args:
        service_info: Service info, as served by a backend.

    Returns:
        Whether its type is `org.ga4gh` `tes` (ignoring case), of any version.
    """
    service_type = _service_type(service_info)
    return service_type is not None and service_type == ("org.ga4gh", "tes")


def _service_type(service_info: Any) -> tuple[str, str] | None:
    """Get the group and artifact of a GA4GH service info, lowercase.

    Args:
        service_info: Service info, or any other answer of a backend.

    Returns:
        Its `type.group` and `type.artifact`; `None` if it isn't a service
        info (e.g., a JSON page of a gateway in maintenance).
    """
    service_type = service_info.get("type") if isinstance(service_info, dict) else None
    if not isinstance(service_type, dict):
        return None
    group, artifact = service_type.get("group"), service_type.get("artifact")
    if not isinstance(group, str) or not isinstance(artifact, str):
        return None
    return group.lower(), artifact.lower()


class _Probe(NamedTuple):
    """Result of reading the service info of a backend.

    Attributes:
        version: The TES version; `None` if the backend never answered.
        expires_at: When to read it again (`time.monotonic()`).
        parameters: The backend parameters that the backend supports
            (`tesResources_backend_parameters`), as far as it says.
    """

    version: TesVersion | None
    expires_at: float
    parameters: tuple[str, ...] = ()


class BackendVersions:
    """TES versions of backends, from their service info, cached.

    Thread-safe (a lost update only reads a service info once more, and
    failures keep what other threads have read meanwhile); each process (e.g.,
    each Gunicorn or Celery worker) has its own cache.
    """

    def __init__(self) -> None:
        """Create an empty cache."""
        self._cache: dict[str, _Probe] = {}

    def clear(self) -> None:
        """Remove all cached versions."""
        self._cache.clear()

    def get(self, backend: Backend, probe: bool = True) -> TesVersion:
        """Get the TES version of a backend.

        Never raises: tasks can be relayed to backends of unknown versions.

        Args:
            backend: Backend.
            probe: Whether to read the service info of the backend if no
                version is cached, or the cached one expired.

        Returns:
            The version of the label `tes.version` of the backend, else that
            of its service info, else (e.g., if the backend is unavailable)
            the oldest supported version.
        """
        version = TesVersion.parse(backend.labels.get(TES_VERSION_LABEL))
        if version is not None and version in SUPPORTED:
            return version
        cached = self._cache.get(backend.url)
        if probe and (cached is None or time.monotonic() >= cached.expires_at):
            cached = self._probe(backend)
            self._cache[backend.url] = cached
        return (cached.version if cached is not None else None) or OLDEST

    def was_read(self, backend: Backend) -> bool:
        """Tell whether reading the service info of a backend was tried.

        Args:
            backend: Backend.

        Returns:
            Whether this process has tried to read it (and still knows).
        """
        return backend.url in self._cache

    def confirmed(self, backend: Backend) -> bool:
        """Tell whether a backend stated its TES version or answered at all.

        Doesn't read its service info.

        Args:
            backend: Backend.

        Returns:
            Whether the version comes from the label of the backend or an
            answer of the backend, not from having no answer so far.
        """
        version = TesVersion.parse(backend.labels.get(TES_VERSION_LABEL))
        if version is not None and version in SUPPORTED:
            return True
        cached = self._cache.get(backend.url)
        return cached is not None and cached.version is not None

    def parameters(self) -> list[str]:
        """Get the backend parameters that backends support, as far as known.

        Reads neither service infos nor registries, as clients without
        credentials get them through the service info of proTES.

        Returns:
            The keys that the service infos read so far list, sorted.
        """
        return sorted(
            {key for probe in list(self._cache.values()) for key in probe.parameters}
        )

    def _probe(self, backend: Backend) -> _Probe:
        """Read the TES version of a backend from its service info.

        The service info is read without credentials, unless
        `custom.tes.probe_with_token` is set (then with those of the backend),
        so that backends that tasks don't go to don't get proTES' token, and
        probes don't depend on the identity provider. A failure doesn't change
        what is known: a version that was read before stays, so that one
        failed request doesn't make a backend count as another version. An
        answer without a valid version does.

        Args:
            backend: Backend.

        Returns:
            What the service info says, and when to read it again.
        """
        with_token = False
        try:
            # in the `try`, so that failures to get the config count as others
            with_token = get_custom_config(CustomConfig).tes.probe_with_token
            service_info = client_for(backend, timeout=PROBE_TIMEOUT).service_info(
                auth=None if with_token else "none"
            )
            version = reported_version(service_info)
            listed: Any = (
                service_info.get("tesResources_backend_parameters")
                if isinstance(service_info, dict)
                else None
            )
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            hint = ""
            if status in PROBE_REFUSED and not with_token:
                hint = (
                    f" (status {status} without credentials: set its label"
                    f" `{TES_VERSION_LABEL}`{token_hint(backend)})"
                )
            logger.warning(
                "Service info of TES backend %s not available: %s%s",
                backend.url,
                type(exc).__name__,
                hint,
            )
            # as it is now: other threads may have read it meanwhile
            previous = self._cache.get(backend.url)
            return _Probe(
                previous.version if previous is not None else None,
                time.monotonic() + PROBE_RETRY,
                previous.parameters if previous is not None else (),
            )
        # Funnel lists an empty key
        parameters = tuple(
            key
            for key in (listed if isinstance(listed, list) else [])
            if isinstance(key, str) and key
        )
        if version is None:
            logger.warning(
                "TES version of backend %s unknown: taken as %s; set its label"
                " `%s` if it is another one",
                backend.url,
                OLDEST,
                TES_VERSION_LABEL,
            )
            return _Probe(OLDEST, time.monotonic() + PROBE_RETRY, parameters)
        return _Probe(
            version,
            time.monotonic() + get_custom_config(CustomConfig).tes.version_cache_ttl,
            parameters,
        )


backend_versions = BackendVersions()


def token_hint(backend: Backend) -> str:
    """Get the hint at `custom.tes.probe_with_token`, for refused reads.

    The setting doesn't give backends without credentials any.

    Args:
        backend: Backend whose service info was refused without credentials.

    Returns:
        The hint (to append to others), or nothing for `auth: none`.
    """
    return ", or `custom.tes.probe_with_token`" if backend.auth != "none" else ""


class _ApiPath(NamedTuple):
    """API path of a discovered backend, as read.

    Attributes:
        path: The API path, relative to the URL of the backend.
        expires_at: When to read it again (`time.monotonic()`).
        confirmed: Whether the backend's answer settled it.
    """

    path: str
    expires_at: float
    confirmed: bool


class ApiPaths:
    """API paths of discovered backends, read from their URLs, cached.

    Registries list the URL of each TES service, which FOCA lists without
    the API path of the TES specification (`/ga4gh/tes/v1`, cf.
    :py:mod:`foca.plugins.backends`). The TES API of a discovered backend
    is at that URL if its service info is there (`GET <url>/service-info`
    answers with that of a TES service), else at the default API path below
    it, if the answer settles that: `404` or `410`, or another service info.
    Refusals (`401` or `403`) mean the default path too, as before 0.6.0,
    but are read again after `PROBE_RETRY` seconds, and don't replace a
    path settled before. Other answers (e.g., redirects, `429`, server
    errors, pages that aren't JSON) and failed requests leave the path
    unknown: the path read before is kept for `PROBE_RETRY` seconds, if any
    was settled; otherwise, no request is sent
    (no path is guessed, as requests to a wrong path could take a task for
    gone, `404`). The service info is read as for TES versions (cf.
    :py:meth:`BackendVersions._probe`): without credentials, unless
    `custom.tes.probe_with_token` is set, within `PROBE_TIMEOUT` seconds.
    Settled paths are cached per process for `custom.tes.version_cache_ttl`
    seconds. Thread-safe (a lost update only reads a service info once
    more).
    """

    def __init__(self) -> None:
        """Create an empty cache."""
        self._cache: dict[str, _ApiPath] = {}

    def clear(self) -> None:
        """Remove all cached paths."""
        self._cache.clear()

    def get(self, client: TesClient, timeout: float = PROBE_TIMEOUT) -> str:
        """Get the API path of a discovered backend.

        Args:
            client: Client of the backend, at its URL.
            timeout: Time to read the service info, in seconds, as a whole
                (e.g., at most the time left to forward a task).

        Returns:
            The API path, relative to the URL: empty if the TES API is at
            the URL, else `DEFAULT_API_PATH`.

        Raises:
            pro_tes.exceptions.BackendRequestNotSent: The path is unknown
                (e.g., the service info timed out, or the backend answered
                with a server error), and none was settled before.
            pro_tes.exceptions.BackendAuthError: No credentials are
                available (with `custom.tes.probe_with_token`).
        """
        cached = self._cache.get(client.url)
        if cached is not None and time.monotonic() < cached.expires_at:
            return cached.path
        settled = cached if cached is not None and cached.confirmed else None
        try:
            path, confirmed = self._read(client, timeout=timeout)
        except BackendRequestNotSent:
            if settled is None:
                raise
            confirmed = False
        if not confirmed and settled is not None:
            # e.g., a redirect of a gateway in maintenance: keep it a while
            self._cache[client.url] = settled._replace(
                expires_at=time.monotonic() + PROBE_RETRY
            )
            return settled.path
        ttl = (
            get_custom_config(CustomConfig).tes.version_cache_ttl
            if confirmed
            else PROBE_RETRY
        )
        self._cache[client.url] = _ApiPath(path, time.monotonic() + ttl, confirmed)
        return path

    @staticmethod
    def _read(client: TesClient, timeout: float) -> tuple[str, bool]:
        """Read the API path of a discovered backend from its URL.

        Args:
            client: Client of the backend, at its URL.
            timeout: Time to read the service info, in seconds, as a whole.

        Returns:
            The API path, relative to the URL, and whether the answer
            settled it.

        Raises:
            pro_tes.exceptions.BackendRequestNotSent: The answer leaves the
                path unknown.
            pro_tes.exceptions.BackendAuthError: No credentials are
                available.
        """
        with_token = get_custom_config(CustomConfig).tes.probe_with_token
        prober = TesClient(
            url=client.url,
            backend=client.backend,
            entry=client.entry,
            timeout=PROBE_TIMEOUT,
        )
        if prober.guarded is not None:
            # e.g., less than `PROBE_TIMEOUT` left to forward a task
            prober.guarded.timeout = timeout
        try:
            response = prober.get_service_info(
                f"{client.url}/service-info", auth=None if with_token else "none"
            )
        except BackendRequestNotSent:
            raise
        except requests.RequestException as exc:
            raise BackendRequestNotSent(
                f"API path of TES backend {client.url} unknown: {type(exc).__name__}"
            ) from exc
        status = response.status_code
        try:
            service_info = response.json() if 200 <= status < 300 else None
        except (ValueError, RecursionError):
            service_info = None
        service_type = _service_type(service_info)
        if service_type == ("org.ga4gh", "tes"):
            logger.debug("TES API of backend %s at its URL", client.url)
            return "", True
        if service_type is not None or status in API_PATH_NOT_FOUND:
            # e.g., the service info of a gateway in front of the backend
            return DEFAULT_API_PATH, True
        if status in PROBE_REFUSED:
            if not with_token:
                logger.warning(
                    "Service info of TES backend %s refused at its URL (status"
                    " %d without credentials): list it as an entry of its own,"
                    " with its `api_path`%s, if it serves the TES API there",
                    client.url,
                    status,
                    token_hint(client.backend),
                )
            return DEFAULT_API_PATH, False
        raise BackendRequestNotSent(
            f"API path of TES backend {client.url} unknown: status {status}"
        )


api_paths = ApiPaths()


def backend_version(backend: Backend, probe: bool = True) -> TesVersion:
    """Get the TES version of a backend (cf. :py:class:`BackendVersions`).

    Args:
        backend: Backend.
        probe: Whether its service info may be read now.

    Returns:
        The version; the oldest supported one if it is unknown.
    """
    return backend_versions.get(backend, probe=probe)


def eligible_backends(task: Any, backends: list[Backend]) -> list[Backend]:
    """Get the backends that can run a task unchanged; plugins can use it.

    Tasks that every supported version can express can run anywhere, and need
    no service info. For other tasks, no further service info is read once
    `PROBE_TIMEOUT` seconds have passed, so that unavailable backends don't
    keep the request waiting; the remaining backends count with what is
    cached (cf. :py:meth:`BackendVersions.confirmed`). Backends never read
    come first, so that an unavailable one can't keep them from being read.

    Args:
        task: Task of the canonical TES version (JSON).
        backends: Backends, in order.

    Returns:
        The backends that can run the task, in order.
    """
    if not isinstance(task, dict) or not incompatibilities(task):
        return list(backends)
    deadline = time.monotonic() + PROBE_TIMEOUT
    for backend in sorted(backends, key=backend_versions.was_read):
        backend_version(backend, probe=time.monotonic() < deadline)
    return [
        backend
        for backend in backends
        if not incompatibilities(task, backend_version(backend, probe=False))
    ]


# Reason codes of errors of attempts to relay tasks, by error class; the
# first match counts
_REASONS: tuple[tuple[type[Exception], str], ...] = (
    (TaskIncompatible, "incompatible"),
    (BackendAuthError, "no_credentials"),
    (BackendNotConfigured, "unknown_backend"),
    (ValueError, "invalid_backend"),
    (BackendAddressNotAllowed, "address_not_allowed"),
    (requests.ConnectTimeout, "connect_timeout"),
    (BackendRequestNotSent, "connect_error"),
)


def refusal_statuses(entry: ServiceEntry | RegistryEntry) -> frozenset[int]:
    """Get the server error statuses with which a backend refuses new tasks.

    Args:
        entry: Entry of `custom.tes.backends` that the backend comes from
            (the registry entry, for discovered backends).

    Returns:
        The entry's `refusal_statuses`; `DEFAULT_REFUSAL_STATUSES` for
        entries of FOCA's models, which proTES parses into its own (cf.
        :py:meth:`pro_tes.config_models.Tes.parse_tes_instances`), e.g., if
        set in code.
    """
    if isinstance(entry, (TesServiceEntry, TesRegistryEntry)):
        return frozenset(entry.refusal_statuses)
    return frozenset(DEFAULT_REFUSAL_STATUSES)


def forward_reason(exc: Exception) -> str:
    """Get the reason code of a failed attempt to relay a task.

    Args:
        exc: Error of the attempt (cf. :py:meth:`TesClient.forward`).

    Returns:
        Reason code (cf. :py:meth:`foca.plugins.Attempt.failed`), e.g.,
        `no_credentials`, `address_not_allowed`, `connect_timeout`,
        `connect_error`, `http_403`, or that of an unknown outcome (cf.
        :py:class:`pro_tes.exceptions.BackendOutcomeUnknown`).
    """
    if isinstance(exc, BackendOutcomeUnknown):
        return exc.reason
    if isinstance(exc, requests.HTTPError):
        response = exc.response
        return "rejected" if response is None else f"http_{response.status_code}"
    for cls, reason in _REASONS:
        if isinstance(exc, cls):
            return reason
    return "connect_error"
