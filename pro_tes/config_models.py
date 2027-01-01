"""Custom app config models."""

from collections import Counter
import re
from typing import Annotated, Any, Literal, Self
from urllib.parse import SplitResult, urlsplit

from foca.plugins.backends import BackendListConfig, RegistryEntry, ServiceEntry
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    SerializationInfo,
    field_serializer,
    field_validator,
    model_validator,
)

from pro_tes.accounting.config import Accounting
from pro_tes.accounting.footprint import check_labels
from pro_tes.events.config import TaskEvents
from pro_tes.ga4gh.tes.versions import SUPPORTED, TesVersion
from pro_tes.limits.config import TaskLimits
from pro_tes.retention.config import Retention
from pro_tes.stages.config import TaskStages


class ConfigModel(BaseModel):
    """Base of the models of the custom configuration: unknown keys are errors.

    So that misspelled or removed keys (e.g., in config overlays) stop the
    app and the Celery worker on startup, instead of being ignored.
    """

    model_config = ConfigDict(extra="forbid")


class DB(ConfigModel):
    """DB config for post_task.

    Args:
        insert_attempts: Number of attempts to insert a new task in DB.

    Attributes:
        insert_attempts: Number of attempts to insert a new task in DB.
    """

    insert_attempts: int = 10


class TaskID(ConfigModel):
    """Task ID config.

    Args:
        charset: Characters to use when generating task IDs.
        length: Length of the generated task ID.

    Attributes:
        charset: Characters to use when generating task IDs.
        length: Length of the generated task ID.
    """

    charset: str = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    length: int = 6


# RabbitMQ's default acknowledgement timeout (`consumer_timeout`), in
# seconds: scheduled polls are held unacknowledged until they are due
CONSUMER_TIMEOUT = 1800
# Upper limit of settings of seconds after events (a year; cut-offs before the
# Unix epoch are invalid)
MAX_SECONDS = 31536000


class Polling(ConfigModel):
    """How tasks are tracked at their TES backends.

    Args:
        wait: Seconds between polls of the state of a task.
        attempts: Consecutive failed polls (the count is reset by a
            successful one) after which the state of the task is set to
            `UNKNOWN`, and polls back off.
        max_wait: Maximum number of seconds between polls while they back
            off (values below `wait` count as `wait`); below RabbitMQ's
            default acknowledgement timeout (`consumer_timeout`, 30 minutes),
            as are those of `wait`.
        max_cancel_time: Seconds after a cancel at which a task that is
            still being canceled (`CANCELING`: its backend has neither
            reported a final state nor that it no longer has the task) is set
            to `SYSTEM_ERROR`, and no longer tracked; at most a year.
        max_gone_time: Seconds after the first of consecutive polls that the
            backend answers with `404 Not Found` or `410 Gone` (it no longer
            has the task) at which an unfinished task is set to
            `SYSTEM_ERROR`, and no longer tracked; any other answer resets
            the time; at most a year.
        max_queued_time: Seconds for which the backend may report a task
            as `QUEUED` in a row (counted from the first poll that reports
            it so), after which the task is canceled there, set to
            `SYSTEM_ERROR`, and no longer tracked (if the cancel fails while the
            backend still reports the task as stuck, or the backend accepts
            it but reports the task as moved on, it is `CANCELING`
            instead, until its backend reports a final state or
            `max_cancel_time` passes); `0` turns the limit off; at most a
            year.
        max_initializing_time: Seconds for which the backend may report a
            task as `INITIALIZING` in a row, as `max_queued_time`.

    Attributes:
        wait: Seconds between polls of the state of a task.
        attempts: Consecutive failed polls (the count is reset by a
            successful one) after which the state of the task is set to
            `UNKNOWN`, and polls back off.
        max_wait: Maximum number of seconds between polls while they back
            off (values below `wait` count as `wait`); below RabbitMQ's
            default acknowledgement timeout (`consumer_timeout`, 30 minutes),
            as are those of `wait`.
        max_cancel_time: Seconds after a cancel at which a task that is
            still being canceled is set to `SYSTEM_ERROR`, and no longer
            tracked.
        max_gone_time: Seconds after the first of consecutive polls that the
            backend answers that it no longer has the task at which the task
            is set to `SYSTEM_ERROR`, and no longer tracked.
        max_queued_time: Seconds for which the backend may report a task as
            `QUEUED` in a row before it is canceled there and set to
            `SYSTEM_ERROR` (or `CANCELING`, until a final state or
            `max_cancel_time`, if the cancel fails while the task is still
            stuck, or the backend reports it as moved on after the cancel);
            `0` turns the limit off.
        max_initializing_time: Seconds for which the backend may report a
            task as `INITIALIZING` in a row, as `max_queued_time`.
    """

    wait: Annotated[int, Field(gt=0, lt=CONSUMER_TIMEOUT)] = 3
    attempts: PositiveInt = 100
    max_wait: Annotated[int, Field(gt=0, lt=CONSUMER_TIMEOUT)] = 600
    max_cancel_time: Annotated[int, Field(gt=0, le=MAX_SECONDS)] = 3600
    max_gone_time: Annotated[int, Field(gt=0, le=MAX_SECONDS)] = 3600
    max_queued_time: Annotated[int, Field(ge=0, le=MAX_SECONDS)] = 3600
    max_initializing_time: Annotated[int, Field(ge=0, le=MAX_SECONDS)] = 3600


class ServiceClientRef(ConfigModel):
    """Service client, by the issuer and client ID of its service tokens.

    Args:
        issuer: Issuer of the client's service tokens, as in
            `security.auth.service_clients`.
        client_id: Client ID.

    Attributes:
        issuer: Issuer of the client's service tokens.
        client_id: Client ID.
    """

    issuer: Annotated[str, Field(min_length=1)]
    client_id: Annotated[str, Field(min_length=1)]


class SingleAttempt(ConfigModel):
    """Service clients whose tasks go to one TES instance per request.

    Cf. :py:mod:`pro_tes.ga4gh.tes.single_attempt`. Off (no clients) by
    default.

    Args:
        clients: Service clients whose tasks are relayed to the first
            candidate of the `route` phase only; a refusal is answered with
            `503`, without failover.
        task_tag: Tag of the tasks of these clients that names the same task
            across the client's retries (e.g., the client's own task
            identifier); the TES instances that refused a task with the same
            client and tag value are skipped on the next request. `None`
            (default): no TES instance is skipped.

    Attributes:
        clients: Service clients whose tasks go to one TES instance per
            request.
        task_tag: Tag naming the same task across the client's retries, if
            any.
    """

    clients: list[ServiceClientRef] = []
    task_tag: Annotated[str, Field(min_length=1, max_length=256)] | None = None

    @field_validator("task_tag")
    @classmethod
    def check_task_tag(cls, value: str | None) -> str | None:
        """Check that the tag name has no null characters.

        Args:
            value: Name of the tag, if any.

        Returns:
            The name of the tag.

        Raises:
            ValueError: The name has null characters.
        """
        if value is not None and "\x00" in value:
            raise ValueError("Tag names can't contain null characters")
        return value

    def listed(self, issuer: str | None, client_id: str | None) -> bool:
        """Check whether a service client is listed.

        Args:
            issuer: Issuer of the client's token.
            client_id: Client ID.

        Returns:
            Whether both match an entry exactly.
        """
        return any(
            client.issuer == issuer and client.client_id == client_id
            for client in self.clients
        )


class PostTask(ConfigModel):
    """Configuration for POST /task.

    Args:
        db: DB insert behavior.
        task_id: Task ID generation settings.
        polling: Polling behavior.
        url_credentials: What happens to tasks with credentials in the URLs
            of their inputs or outputs (`https://user:password@host/...`):
            they are rejected (`reject`), or the credentials are removed
            (`strip`); credentials are never stored or forwarded.
        max_inline_content: Maximum size of the inline contents of the
            inputs of a task (`inputs[].content`), together, in bytes
            (UTF-8); tasks with larger contents are rejected.
        max_create_time: Seconds after which tasks still being created
            (in state `UNKNOWN`, without identifier at a TES instance; e.g.,
            if proTES stopped while forwarding them) are set to
            `SYSTEM_ERROR`; longer than creating a task may take, and at
            most a year.
        max_log_size: Maximum size of the logs of a TES instance that are
            stored per task (standard output and error of executors and
            system logs together), in bytes (UTF-8); longer ones are cut,
            keeping their end. `0` stores none, without getting them. At most
            8 MiB, as documents in MongoDB have at most 16 MB.
        limits: Limits of the tasks per user (cf. :py:mod:`pro_tes.limits`);
            off by default.
        on_behalf_of_header: Header in which service clients allowed to act
            for users (`on_behalf_of` of `security.auth.service_clients`)
            name the user that a task is for (cf.
            :py:mod:`pro_tes.identity`); off (`None`) by default. The client
            stays the owner of the task; its routing choices need the named
            user's grants too (cf. :py:mod:`pro_tes.forwarded_choices`).
        single_attempt: Service clients whose tasks go to one TES instance
            per request (cf. :py:mod:`pro_tes.ga4gh.tes.single_attempt`);
            off by default.

    Attributes:
        db: DB insert behavior.
        task_id: Task ID generation settings.
        polling: Polling behavior.
        url_credentials: What happens to tasks with credentials in the URLs
            of their inputs or outputs (`https://user:password@host/...`):
            they are rejected (`reject`), or the credentials are removed
            (`strip`); credentials are never stored or forwarded.
        max_inline_content: Maximum size of the inline contents of the
            inputs of a task, together, in bytes (UTF-8).
        max_create_time: Seconds after which tasks still being created are
            set to `SYSTEM_ERROR`.
        max_log_size: Maximum size of the logs of a TES instance that are
            stored per task, in bytes (UTF-8).
        limits: Limits of the tasks per user.
        on_behalf_of_header: Header in which service clients allowed to act
            for users name the user that a task is for, if any.
        single_attempt: Service clients whose tasks go to one TES instance
            per request.
    """

    db: DB = DB()
    task_id: TaskID = TaskID()
    polling: Polling = Polling()
    url_credentials: Literal["reject", "strip"] = "reject"
    max_inline_content: PositiveInt = 131072
    max_create_time: Annotated[int, Field(gt=0, le=MAX_SECONDS)] = 3600
    max_log_size: Annotated[int, Field(ge=0, le=8388608)] = 1048576
    limits: TaskLimits = TaskLimits()
    on_behalf_of_header: str | None = None
    single_attempt: SingleAttempt = SingleAttempt()

    @field_validator("on_behalf_of_header")
    @classmethod
    def check_on_behalf_of_header(cls, value: str | None) -> str | None:
        """Check that the header can name users.

        Args:
            value: Name of the header, if any.

        Returns:
            The name of the header.

        Raises:
            ValueError: The name is not a valid header name, that of a
                header that requests set themselves, or of credentials, or
                has underscores, which many proxies drop.
        """
        if value is None:
            return value
        if not _HEADER_NAME.fullmatch(value):
            raise ValueError(f"Invalid header name: {value!r}")
        if value.lower() in _RESERVED_HEADERS | {"authorization"}:
            raise ValueError(f"Header {value!r} can't name users")
        # many proxies and servers drop them, so users would not arrive
        if "_" in value:
            raise ValueError(f"Header {value!r} can't name users: has '_'")
        return value


class ListTasks(ConfigModel):
    """Configuration for GET /tasks.

    Defaults are those of the TES specification (pages of fewer than 2048
    tasks).

    Args:
        default_page_size: Number of tasks per page if the request sets no
            page size.
        max_page_size: Maximum number of tasks per page, at most 2047;
            larger requested page sizes are reduced to it.
        max_page_size_full: Maximum number of tasks per page of the view
            `FULL` (with the logs and the contents of inputs); larger page
            sizes are reduced to it (and to `max_page_size`).
        max_page_bytes_full: Maximum size of the tasks of a page of the view
            `FULL`, in bytes of the response body; a page ends before the task that
            would exceed it, but has at least one task.

    Attributes:
        default_page_size: Number of tasks per page if the request sets no
            page size.
        max_page_size: Maximum number of tasks per page; larger requested
            page sizes are reduced to it.
        max_page_size_full: Maximum number of tasks per page of the view
            `FULL`.
        max_page_bytes_full: Maximum size of the tasks of a page of the view
            `FULL`, in bytes of the response body.
    """

    default_page_size: PositiveInt = 256
    # the TES specification allows pages of fewer than 2048 tasks
    max_page_size: PositiveInt = Field(default=2047, le=2047)
    # full tasks may be large (e.g., with inline contents of inputs)
    max_page_size_full: PositiveInt = 64
    # full tasks may be large also in few numbers (e.g., with long logs)
    max_page_bytes_full: PositiveInt = 10485760

    @model_validator(mode="after")
    def check_default_page_size(self) -> "ListTasks":
        """Check that the default page size is at most the maximum.

        Returns:
            The validated configuration.

        Raises:
            ValueError: The default page size exceeds the maximum.
        """
        if self.default_page_size > self.max_page_size:
            raise ValueError(
                f"default_page_size ({self.default_page_size}) exceeds"
                f" max_page_size ({self.max_page_size})"
            )
        return self


class Controllers(ConfigModel):
    """Controller configurations.

    Args:
        post_task: Settings for POST /task.
        list_tasks: Settings for GET /tasks.

    Attributes:
        post_task: Settings for POST /task.
        list_tasks: Settings for GET /tasks.
    """

    post_task: PostTask = PostTask()
    list_tasks: ListTasks = ListTasks()


def split_server_url(url: str, name: str) -> SplitResult:
    """Split the URL of a server, checking its scheme, host and port.

    Refuses user info, as FOCA does for backends, since URLs are logged. Error
    messages leave out the URL, as it may contain credentials, and FOCA shows
    them.

    Args:
        url: URL, e.g., of a TES backend or an identity provider.
        name: What the URL is of, for error messages.

    Returns:
        Parts of the URL.

    Raises:
        ValueError: The URL is malformed, has no scheme or host, has an
            invalid port, or has user info.
    """
    try:
        parts = urlsplit(url)
        # `port` raises for ports that are not numbers in the valid range
        _ = parts.port
    except ValueError as exc:
        raise ValueError(f"Invalid {name}") from exc
    if not (parts.scheme and parts.hostname):
        raise ValueError(f"{name} without scheme or host")
    if parts.username is not None or parts.password is not None:
        raise ValueError(f"{name} must not contain user info")
    return parts


class ClientCredentials(ConfigModel):
    """Client of proTES at its identity provider (OAuth 2.0 client credentials).

    proTES gets its own access tokens with the client credentials grant (RFC
    6749, section 4.4) for the TES backends with `auth: client_credentials`.
    The client ID and secret are read from the environment variables
    `PROTES_CLIENT_ID` and `PROTES_CLIENT_SECRET`, never from the config.

    Args:
        issuer: Issuer of the identity provider; its token endpoint is taken
            from its OpenID Connect discovery document unless
            `token_endpoint` is set.
        token_endpoint: Token endpoint of the identity provider.
        scope: Scope of the requested tokens (space-separated), if any.
        audience_parameter: Parameter of token requests that names the TES
            backend that a token is for, so that each backend gets a token
            of its own, which the others don't accept: `resource` (RFC 8707,
            resource indicators) or `audience` (as some identity providers
            name it); the value is the `audience` of the backend's entry, or
            else its URL. By default, no backend is named, and all backends
            get the same token.
        auth_method: How the client authenticates at the token endpoint:
            with HTTP Basic (`client_secret_basic`) or in the request body
            (`client_secret_post`).
        refresh_before: Seconds before the expiry of a token at which a new
            one is fetched (at most half its lifetime).
        timeout: Timeout of requests to the identity provider, in seconds.

    Attributes:
        issuer: Issuer of the identity provider; its token endpoint is taken
            from its OpenID Connect discovery document unless
            `token_endpoint` is set.
        token_endpoint: Token endpoint of the identity provider.
        scope: Scope of the requested tokens (space-separated), if any.
        audience_parameter: Parameter of token requests that names the TES
            backend that a token is for (`resource` or `audience`), if any.
        auth_method: How the client authenticates at the token endpoint:
            with HTTP Basic (`client_secret_basic`) or in the request body
            (`client_secret_post`).
        refresh_before: Seconds before the expiry of a token at which a new
            one is fetched (at most half its lifetime).
        timeout: Timeout of requests to the identity provider, in seconds.
    """

    issuer: str | None = None
    token_endpoint: str | None = None
    scope: str | None = None
    audience_parameter: Literal["resource", "audience"] | None = None
    auth_method: Literal["client_secret_basic", "client_secret_post"] = (
        "client_secret_basic"
    )
    refresh_before: PositiveInt = 60
    timeout: PositiveInt = 10


# Hint of the startup error for the keys replaced by `custom.tes.backends`
BACKENDS_HINT = (
    "list the TES backends in `custom.tes.backends` instead: first the"
    " entries of `service_list`, in order, each with `type: ga4gh-tes` (and"
    " its `url`, `auth` and `basic`), then the registry of `discovery`, if"
    " any, as one entry with `type: ga4gh-service-registry`, `url` set to"
    " its `registry_url` and its other settings; entries with `http` URLs"
    " need `url_schemes: [https, http]` (see Upgrading in the docs)"
)


DEFAULT_API_PATH = "/ga4gh/tes/v1"
"""Path of the TES API, relative to the URL of a backend, as the TES
specification has it; that of the API of proTES too."""

RefusalStatus = Annotated[int, Field(ge=500, le=599)]
"""Server error status (5xx) that counts as a refusal of a new task."""

DEFAULT_REFUSAL_STATUSES: tuple[int, ...] = (503,)
"""Statuses with which backends refuse new tasks by default: `503 Service
Unavailable` (RFC 9110, section 15.6.4), which reverse proxies without a
ready backend, maintenance pages and backends that shed load answer."""


def _unique_statuses(statuses: list[int]) -> list[int]:
    """Check that no refusal status is listed twice.

    As the chart's schema has it (`uniqueItems`), so that the config and the
    chart accept the same values.

    Args:
        statuses: Refusal statuses of an entry.

    Returns:
        The statuses, unchanged.

    Raises:
        ValueError: A status is listed more than once.
    """
    # one pass over the statuses
    twice = sorted(status for status, n in Counter(statuses).items() if n > 1)
    if twice:
        listed = ", ".join(str(status) for status in twice)
        raise ValueError(f"statuses listed more than once: {listed}")
    return statuses


RefusalStatuses = Annotated[list[RefusalStatus], AfterValidator(_unique_statuses)]
"""Server error statuses that count as refusals of new tasks, each once."""


def _default_refusal_statuses() -> list[int]:
    """Get the refusal statuses of entries by default.

    Returns:
        A new list of `DEFAULT_REFUSAL_STATUSES`.
    """
    return list(DEFAULT_REFUSAL_STATUSES)


# Absolute URIs without query and fragment (RFC 3986, sections 3 and 4.3):
# a scheme, then unreserved, reserved (but `?`, `#`) and percent-encoded
# characters only
_RESOURCE = re.compile(
    r"[A-Za-z][A-Za-z0-9+.-]*:(?:[A-Za-z0-9._~!$&'()*+,;=:@/\[\]-]|%[0-9A-Fa-f]{2})+"
)


def _is_resource(value: str) -> bool:
    """Check whether a value is a resource indicator (RFC 8707, section 2).

    Args:
        value: The value.

    Returns:
        Whether it is an absolute URI without query and fragment, with a
        host or path, and a valid port, if any.
    """
    if not _RESOURCE.fullmatch(value):
        return False
    parts = urlsplit(value)
    try:
        parts.port  # noqa: B018 (raises on invalid ports)
    except ValueError:
        return False
    return bool(parts.netloc or parts.path)


API_KEY_HEADER = "Authorization"
"""Header of API keys by default, which carries them as bearer tokens."""

TesAuth = Literal["client_credentials", "basic", "api_key", "none"]
"""Credentials of proTES for TES instances (`auth` of their entries)."""

# Names of environment variables, as POSIX shells accept them (a string, as
# pydantic's `Field(pattern=...)` takes it)
_ENV_NAME = r"^[A-Za-z_][A-Za-z0-9_]*$"
# Header names (RFC 9110, section 5.6.2: tokens)
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
# Headers that can't carry API keys: those that plugins can't set either
# (`pro_tes.gateway.RESERVED_HEADERS`, which imports this module), as they
# change where or how requests are sent; headers that `requests` or proTES
# set for the request itself; and cookies
_RESERVED_HEADERS = frozenset(
    {
        "connection",
        "content-length",
        "content-type",
        "cookie",
        "expect",
        "host",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)


class ApiKey(ConfigModel):
    """API key of proTES for a TES backend (`auth: api_key`).

    The key itself is never part of the config: it is read for each request
    from the environment variable `key_env`, or from the file named in the
    variable `<key_env>_FILE` (e.g., a mounted Secret), cf.
    :py:func:`pro_tes.ga4gh.tes.backends.read_api_key`.

    Args:
        key_env: Name of the environment variable with the key.
        header: Header that carries the key: `Authorization` (the default),
            as a bearer token (`Bearer <key>`), or another header (e.g.,
            `X-API-Key`), as it is.

    Attributes:
        key_env: Name of the environment variable with the key.
        header: Header that carries the key.
    """

    key_env: str = Field(pattern=_ENV_NAME)
    header: str = API_KEY_HEADER

    @field_validator("header")
    @classmethod
    def check_header(cls, value: str) -> str:
        """Check that the header can carry an API key.

        Args:
            value: Name of the header.

        Returns:
            The name of the header.

        Raises:
            ValueError: The name is not a valid header name, or that of a
                header that requests set themselves, or of other credentials.
        """
        if not _HEADER_NAME.fullmatch(value):
            raise ValueError(f"Invalid header name: {value!r}")
        if value.lower() in _RESERVED_HEADERS:
            raise ValueError(f"Header {value!r} can't carry API keys")
        return value


class TesServiceEntry(ServiceEntry):
    """TES instance of `custom.tes.backends`, with the settings of proTES.

    Args:
        api_path: Path of the TES API, relative to `url`, for TES instances
            that serve it elsewhere than the TES specification says; `/` if
            it is at `url` itself.
        audience: Audience of the access tokens of proTES for the TES
            instance, requested with `client_credentials.audience_parameter`
            (e.g., the client ID of the TES instance); by default, its URL.
        auth: Credentials for the TES instance, as of
            :py:class:`foca.plugins.backends.ServiceEntry`, or an API key of
            proTES (`api_key`, cf. `api_key`).
        api_key: API key of proTES for the TES instance; set if, and only
            if, `auth` is `api_key`.
        identity_tags: Whether tasks relayed to the TES instance carry the
            identity of their submitter (tags `submitter.*`, cf.
            :py:mod:`pro_tes.identity`); off by default.
        refusal_statuses: Server error statuses (5xx), each once, with which the TES
            instance refuses new tasks, so that they go to the next backend
            (`503` by default); other server errors leave the outcome
            unknown (cf. :py:meth:`pro_tes.ga4gh.tes.backends.TesClient.forward`).
            Empty for gateways that answer `503` also after they forwarded
            a request, which would otherwise run tasks twice.
        **data: Other fields of
            :py:class:`foca.plugins.backends.ServiceEntry`.

    Attributes:
        api_path: Path of the TES API, relative to `url`, without trailing
            slash (empty if it is at `url` itself).
        audience: Audience of the access tokens of proTES for the TES
            instance, requested with `client_credentials.audience_parameter`
            (e.g., the client ID of the TES instance); by default, its URL.
        auth: Credentials for the TES instance.
        api_key: API key of proTES for the TES instance, if any.
        identity_tags: Whether tasks relayed to the TES instance carry the
            identity of their submitter.
        refusal_statuses: Server error statuses with which the TES instance
            refuses new tasks.
    """

    api_path: str = DEFAULT_API_PATH
    audience: str | None = Field(default=None, min_length=1)
    # FOCA's values, and API keys of TES instances (not of registries, whose
    # TES instances would all get the same key)
    auth: TesAuth = "client_credentials"  # type: ignore[assignment]
    api_key: ApiKey | None = None
    identity_tags: bool = False
    refusal_statuses: RefusalStatuses = Field(default_factory=_default_refusal_statuses)

    @model_validator(mode="after")
    def check_api_key(self) -> Self:
        """Check that `api_key` is set with, and only with, `auth: api_key`.

        Returns:
            The entry.

        Raises:
            ValueError: `api_key` is missing for `auth: api_key`, or set
                otherwise.
        """
        if (self.auth == "api_key") != (self.api_key is not None):
            raise ValueError(
                f"Backend {self.id!r}: `api_key` is needed with, and only with,"
                " `auth: api_key`"
            )
        return self

    @field_validator("api_path")
    @classmethod
    def check_api_path(cls, value: str) -> str:
        """Check the API path, and remove trailing slashes.

        FOCA's `ServiceEntry` checks its characters and segments before
        (since FOCA 0.23); it also allows an empty path, proTES doesn't.

        Args:
            value: API path, as given.

        Returns:
            The API path.

        Raises:
            ValueError: The path is not absolute.
        """
        if not value.startswith("/"):
            raise ValueError("API path must be absolute")
        return value.removesuffix("/")


class TesRegistryEntry(RegistryEntry):
    """Service registry of `custom.tes.backends`, with the settings of proTES.

    Args:
        identity_tags: Whether tasks relayed to the TES instances discovered
            in the registry carry the identity of their submitter (tags
            `submitter.*`, cf. :py:mod:`pro_tes.identity`); off by default.
        refusal_statuses: Server error statuses (5xx), each once, with which the TES
            instances discovered in the registry refuse new tasks (`503` by
            default; cf. :py:class:`TesServiceEntry`).
        **data: Fields of :py:class:`foca.plugins.backends.RegistryEntry`.

    Attributes:
        identity_tags: Whether tasks relayed to the TES instances discovered
            in the registry carry the identity of their submitter.
        refusal_statuses: Server error statuses with which the TES instances
            discovered in the registry refuse new tasks.
    """

    identity_tags: bool = False
    refusal_statuses: RefusalStatuses = Field(default_factory=_default_refusal_statuses)


_ENTRY_MODELS: dict[str, type[BaseModel]] = {
    "ga4gh-tes": TesServiceEntry,
    "ga4gh-service-registry": TesRegistryEntry,
}
"""Models of proTES for the entries of `custom.tes.backends`, by `type`."""


class Tes(ConfigModel):
    """TES backend configuration.

    Args:
        backends: TES backends that tasks may be forwarded to, in order:
            configured ones (`type: ga4gh-tes`) and service registries whose
            verified TES services are used (`type: ga4gh-service-registry`;
            cf. :py:mod:`foca.plugins.backends`; TES instances also with
            `api_path`, cf. :py:class:`TesServiceEntry`, and both with
            `identity_tags` and `refusal_statuses`, cf.
            :py:class:`TesRegistryEntry`).
        url_schemes: URL schemes allowed for the identity provider of
            `client_credentials` (those of backends and registries are set
            per entry, `url_schemes`).
        client_credentials: Client of proTES at its identity provider, for
            the backends with `auth: client_credentials`.
        timeout: Timeout of requests to TES backends, in seconds (of
            connecting, at most 5 seconds); requests to create or cancel
            tasks are not sent again after timeouts, so it should be long
            enough for slow backends, but short enough that requests to
            create tasks (which may try several backends) stay below the
            read timeout of a reverse proxy in front of proTES.
        version_cache_ttl: Seconds that the TES version of a backend, as read
            from its service info, is cached (per process); also the API
            path of each discovered backend.
        probe_with_token: Whether the service info of a backend is read for
            its TES version (and API path, if discovered) with the
            credentials of the backend (e.g., proTES' access token); by
            default, it is read without credentials, as service infos are
            public, so that backends that tasks don't go to don't get them.
        max_response_size: Maximum size of each response of a backend that
            proTES reads, in bytes (1 MiB to 256 MiB); larger responses fail,
            with an error in the logs. Bounds the memory of each request
            (e.g., tasks in the view `FULL`, whose logs can be of any size,
            which take a Celery worker process about 7 times their size).

    Attributes:
        backends: TES backends that tasks may be forwarded to, in order.
        url_schemes: URL schemes allowed for the identity provider of
            `client_credentials`.
        client_credentials: Client of proTES at its identity provider, for
            the backends with `auth: client_credentials`.
        timeout: Timeout of requests to TES backends, in seconds.
        version_cache_ttl: Seconds that the TES version of a backend, as read
            from its service info, is cached (per process); also the API
            path of each discovered backend.
        probe_with_token: Whether the service info of a backend is read for
            its TES version (and API path, if discovered) with the
            credentials of the backend.
        max_response_size: Maximum size of each response of a backend that
            proTES reads, in bytes.
    """

    backends: BackendListConfig = BackendListConfig([])
    url_schemes: list[Literal["https", "http"]] = Field(default=["https"], min_length=1)
    client_credentials: ClientCredentials = ClientCredentials()
    timeout: PositiveInt = 15
    version_cache_ttl: PositiveInt = 3600
    probe_with_token: bool = False
    max_response_size: Annotated[int, Field(ge=1048576, le=268435456)] = 10485760

    @field_serializer("backends")
    def dump_backends(
        self, value: BackendListConfig, info: SerializationInfo
    ) -> list[dict[str, Any]]:
        """Dump the backend list with the models of its entries.

        The field has FOCA's type, whose entries don't know the settings of
        proTES (e.g., `auth: api_key`): Pydantic would dump them as FOCA's
        entries, without these settings, and warn
        (`PydanticSerializationUnexpectedValue`), e.g., when FOCA dumps the
        config on startup.

        Args:
            value: Backend list.
            info: Settings of the dump; those of nested fields (`include`,
                `exclude`) and `serialize_as_any` don't apply to the
                entries, so nested excludes can't leave out fields of
                entries (e.g., `api_key`).

        Returns:
            The entries, each dumped with its own model.
        """
        return [
            entry.model_dump(
                mode=info.mode,
                by_alias=bool(info.by_alias),
                exclude_unset=info.exclude_unset,
                exclude_defaults=info.exclude_defaults,
                exclude_none=info.exclude_none,
                round_trip=info.round_trip,
                context=info.context,
            )
            for entry in value.root
        ]

    @field_validator("backends", mode="before")
    @classmethod
    def parse_tes_instances(cls, value: object) -> object:
        """Parse TES instances with the settings of proTES.

        FOCA's backend list keeps entries that are instances of its models as
        they are (also :py:class:`foca.plugins.backends.BackendList`), so the
        settings are available from the entries of its candidates. Dumps
        keep them, too (cf. :py:meth:`dump_backends`).

        Args:
            value: Backend list, as given.

        Returns:
            The backend list, with entries of TES instances and registries
            parsed.
        """
        if not isinstance(value, list):
            return value
        return [
            _ENTRY_MODELS[entry["type"]].model_validate(entry)
            if isinstance(entry, dict)
            and isinstance(entry.get("type"), str)
            and entry["type"] in _ENTRY_MODELS
            else entry
            for entry in value
        ]

    @model_validator(mode="after")
    def check_version_labels(self) -> Self:
        """Refuse labels `tes.version` of versions that proTES doesn't support.

        Returns:
            The configuration.

        Raises:
            ValueError: An entry has such a label.
        """
        for entry in self.backends.root:
            label = entry.labels.get("tes.version")
            if label is not None and TesVersion.parse(label) not in SUPPORTED:
                raise ValueError(
                    f"Label `tes.version` of {entry.url}: {label!r} is none of the"
                    f" supported TES versions ({sorted(map(str, SUPPORTED))})"
                )
        return self

    @model_validator(mode="after")
    def check_audiences(self) -> Self:
        """Check the audiences of the entries of TES instances.

        Returns:
            The configuration.

        Raises:
            ValueError: An entry has an audience, but audiences are not
                requested (`client_credentials.audience_parameter`); or one
                requested as `resource` is not an absolute URI without query
                and fragment (RFC 8707, section 2). FOCA's `ServiceEntry`
                checks before (since FOCA 0.23) that entries with an
                audience have `auth: client_credentials` and that audiences
                have no surrounding whitespace.
        """
        parameter = self.client_credentials.audience_parameter
        for entry in self.backends.root:
            audience = getattr(entry, "audience", None)
            if audience is None:
                continue
            if parameter is None:
                raise ValueError(
                    f"`audience` of {entry.url} needs"
                    " `client_credentials.audience_parameter`"
                )
            if parameter == "resource" and not _is_resource(audience):
                raise ValueError(
                    f"`audience` of {entry.url} must be an absolute URI"
                    " without query and fragment, for `audience_parameter:"
                    " resource` (RFC 8707)"
                )
        return self

    @property
    def uses_tokens(self) -> bool:
        """Whether a backend has, or discovered ones get, proTES' token."""
        return any(entry.auth == "client_credentials" for entry in self.backends.root)

    @model_validator(mode="before")
    @classmethod
    def check_removed_keys(cls, data: object) -> object:
        """Refuse the keys replaced by `backends`, with the mapping.

        Args:
            data: TES backend configuration, as given.

        Returns:
            The configuration, unchanged.

        Raises:
            ValueError: The configuration has `service_list` or `discovery`.
        """
        if isinstance(data, dict):
            removed = [key for key in ("service_list", "discovery") if key in data]
            if removed:
                keys = " and ".join(f"`custom.tes.{key}`" for key in removed)
                raise ValueError(f"{keys} removed: {BACKENDS_HINT}")
        return data

    @model_validator(mode="after")
    def check_urls(self) -> "Tes":
        """Check the URLs of the identity provider if it is needed.

        Returns:
            The validated configuration.

        Raises:
            ValueError: A URL of the identity provider is invalid or has a
                scheme that is not allowed; or a backend has (or discovered
                backends get) `auth: client_credentials`, but neither the
                issuer nor the token endpoint is set.
        """
        idp = self.client_credentials
        for name, value in (
            ("issuer", idp.issuer),
            ("token endpoint", idp.token_endpoint),
        ):
            if value is None:
                continue
            setting = f"URL of the {name} of `client_credentials`"
            parts = split_server_url(value, setting)
            if parts.scheme not in self.url_schemes:
                raise ValueError(
                    f"Scheme of the {setting} not allowed (`url_schemes`:"
                    f" {self.url_schemes})"
                )
        if self.uses_tokens and idp.issuer is None and idp.token_endpoint is None:
            raise ValueError(
                "TES backends with `auth: client_credentials` need"
                " `client_credentials.issuer` or `token_endpoint`"
            )
        return self


class ServiceInfo(ConfigModel):
    """What the service info tells about the TES backends.

    Args:
        list_backends: Whether the service info, which anyone can read, lists
            the TES backends (`backends`); its field `gateway` stays either
            way.

    Attributes:
        list_backends: Whether the service info lists the TES backends.
    """

    list_backends: bool = True


class CustomConfig(ConfigModel):
    """Custom app configuration.

    Args:
        controllers: All controller-related config.
        tes: TES backends and how proTES calls them.
        service_info: What the service info tells about the TES backends.
        retention: Retention of finished tasks (cf.
            :py:mod:`pro_tes.retention`); off by default.
        accounting: Accounting of the resources that tasks used (cf.
            :py:mod:`pro_tes.accounting`); off by default.
        task_events: Events that tell plugins that tasks finished (cf.
            :py:mod:`pro_tes.events`).
        task_stages: Stages of tasks, which plugins may add (cf.
            :py:mod:`pro_tes.stages`).

    Attributes:
        controllers: All controller-related config.
        tes: TES backends and how proTES calls them.
        service_info: What the service info tells about the TES backends.
        retention: Retention of finished tasks.
        accounting: Accounting of the resources that tasks used.
        task_events: Events that tell plugins that tasks finished.
        task_stages: Stages of tasks, which plugins may add.
    """

    controllers: Controllers = Controllers()
    tes: Tes = Tes()
    service_info: ServiceInfo = ServiceInfo()
    retention: Retention = Retention()
    accounting: Accounting = Accounting()
    task_events: TaskEvents = TaskEvents()
    task_stages: TaskStages = TaskStages()

    @model_validator(mode="after")
    def check_footprint_labels(self) -> Self:
        """Check the labels `carbon.*` and `energy.*` of TES instances.

        Only with estimates of energy and emissions
        (`accounting.footprint.enabled`), which read them (cf.
        :py:mod:`pro_tes.accounting.footprint`); carbon routing plugins
        check them on their own.

        Returns:
            The configuration.

        Raises:
            ValueError: An entry has such a label with an invalid value.
        """
        if not self.accounting.footprint.enabled:
            return self
        for entry in self.tes.backends.root:
            try:
                check_labels(entry.labels)
            except ValueError as exc:
                raise ValueError(f"Labels of {entry.url}: {exc}") from None
        return self

    @model_validator(mode="before")
    @classmethod
    def check_removed_keys(cls, data: object) -> object:
        """Refuse removed keys, naming what replaces them.

        Args:
            data: Custom config, as given.

        Returns:
            The custom config, unchanged.

        Raises:
            ValueError: The config has `access_control`, whose only setting
                (`require_admin`) moved to FOCA's
                `security.access_control.require_admin`, or `storeLogs`,
                whose only setting (`execution_trace`) set whether forwards
                were recorded in `logs[].metadata.forwarded_to`, which is
                no longer served (cf. the gateway tags of tasks), or
                `accounting.min_aggregate_tasks`, the minimum number of
                tasks of the totals over all tasks, which `GET /usage` no
                longer gives.
        """
        if isinstance(data, dict) and "access_control" in data:
            raise ValueError(
                "`custom.access_control` was removed: set "
                "`security.access_control.require_admin` instead of "
                "`custom.access_control.require_admin` (see Upgrading in the "
                "docs)"
            )
        if isinstance(data, dict) and "storeLogs" in data:
            raise ValueError(
                "`custom.storeLogs` was removed: forwards are no longer "
                "recorded in `logs[].metadata.forwarded_to`; tasks have the "
                "gateway tags `gateway.backend` and `gateway.backend_task_id` "
                "instead (see Upgrading in the docs)"
            )
        accounting = data.get("accounting") if isinstance(data, dict) else None
        if isinstance(accounting, dict) and "min_aggregate_tasks" in accounting:
            raise ValueError(
                "`custom.accounting.min_aggregate_tasks` was removed: "
                "`GET /usage` no longer gives admins totals over all tasks; "
                "remove the setting, and get such totals from the database "
                "instead (see Upgrading in the docs)"
            )
        return data
