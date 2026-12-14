"""Identity of the submitter of a task, as passed on to TES backends.

proTES relays tasks with its own credentials, so TES backends see proTES,
not the user. Backends that opt in (`identity_tags: true` of their entry of
`custom.tes.backends`, or of the registry they are discovered in) get the
identity of the submitter as task tags (:py:data:`PREFIX`), for accounting
and audit, never for authorization:

- `submitter.iss`: issuer of the user (of the token; for users named by a
  service client, the client's issuer);
- `submitter.sub`: the user's subject (the `sub` claim, or the user named by
  a service client allowed to act for users); none for service clients that
  act for nobody;
- `submitter.sub_source`: `token` (from the user's own token) or
  `service_client` (named by a service client), with `submitter.sub`;
- `submitter.client_id`: the client that the token was issued to (e.g., a
  web portal or a workflow engine), if it names one.

Values are strings of at most :py:data:`MAX_VALUE_SIZE` bytes, as the
gateway's tags (cf. :py:mod:`foca.plugins.tags`); longer ones are left out,
not cut. Tags of clients under the prefix are never relayed, to any backend,
so that callers can't forge them (cf. :py:func:`strip_identity_tags`).

Service clients allowed to act for users (`on_behalf_of` of
`security.auth.service_clients`) name the user in the header
`custom.controllers.post_task.on_behalf_of_header` of requests that create
tasks (cf. :py:func:`get_acting_for`). The user is recorded with the task
(`acting_for`), passed on, and passed to the plugins as the caller's
`acting_for` (cf. :py:class:`foca.plugins.Principal`); the client stays the
owner of the task.
"""

from collections.abc import Mapping
from typing import Any, Literal, NamedTuple, cast

from foca import get_custom_config
from foca.context import current_request
from foca.plugins import Principal
from foca.plugins.backends import RegistryEntry, ServiceEntry
from foca.plugins.tags import MAX_VALUE_SIZE
from foca.security.access_control import get_on_behalf_of_user
from foca.security.auth import get_token_client

from pro_tes.config_models import CustomConfig, TesRegistryEntry, TesServiceEntry
from pro_tes.exceptions import BadRequest

PREFIX = "submitter."
"""Prefix of the tags with the identity of the submitter of a task."""

Source = Literal["token", "service_client"]
"""Where the user of `submitter.sub` comes from."""


class ActingFor(NamedTuple):
    """User named by a service client allowed to act for users.

    Attributes:
        sub: The user's subject, as named (of the client's issuer).
        user: The user's identifier as proTES stores users (namespaced by
            the client's issuer, cf.
            :py:func:`foca.security.access_control.get_on_behalf_of_user`).
    """

    sub: str
    user: str


def _size(value: str) -> int:
    """Get the size of a value.

    Args:
        value: Value.

    Returns:
        Size in UTF-8 bytes (lone surrogates count as `?`).
    """
    return len(value.encode("utf-8", errors="replace"))


def get_acting_for() -> ActingFor | None:
    """Get the user that the service client of the current request acts for.

    Only requests that create tasks name users, in the header
    `custom.controllers.post_task.on_behalf_of_header` (off by default);
    FOCA checks that the caller may (cf.
    :py:func:`foca.security.access_control.get_on_behalf_of_user`). Must be
    called in a request context.

    Returns:
        The named user; `None` if no header is configured, or the request
        doesn't have it.

    Raises:
        foca.errors.Forbidden: The caller names a user, but is not a service
            client allowed to act for users (`on_behalf_of`), e.g., a user.
        foca.errors.RequestValidationProblem: The named user is empty, has
            surrounding whitespace, or can't be stored, e.g., is longer than
            :py:data:`MAX_VALUE_SIZE` characters (cf.
            :py:func:`foca.security.access_control.get_on_behalf_of_user`).
        pro_tes.exceptions.BadRequest: The named user is not ASCII.
    """
    header = get_custom_config(CustomConfig).controllers.post_task.on_behalf_of_header
    if header is None:
        return None
    value = current_request().headers.get(header)
    if value is None:
        return None
    # FOCA returns the users it is given, or raises
    user = cast(str, get_on_behalf_of_user(value))
    # servers decode header values as Latin-1, which garbles other encodings;
    # FOCA's limit of rule values (1024 characters) is then one of bytes, too,
    # as that of tags (`MAX_VALUE_SIZE`)
    if not value.isascii():
        raise BadRequest(
            f"The user acted for (header {header}) must be ASCII, as sent verbatim"
        )
    return ActingFor(sub=value, user=user)


def identity_tags(
    principal: Principal, acting_for: ActingFor | None = None
) -> dict[str, str]:
    """Get the tags with the identity of the submitter of a task.

    The issuer is that of the caller's token: service clients have an
    explicit issuer, that of their service tokens (cf.
    :py:func:`foca.security.auth.get_service_client`), which is also that
    of the users they name.

    Args:
        principal: Caller of the request that creates the task (cf.
            :py:func:`foca.plugins.adapter.current_principal`).
        acting_for: User that the caller (a service client) acts for, if
            any (cf. :py:func:`get_acting_for`).

    Returns:
        The tags (cf. the module), without those whose values are not
        strings, are empty or exceed :py:data:`MAX_VALUE_SIZE` bytes, and
        without `submitter.sub_source` if there is no `submitter.sub`; none
        for requests without a token.
    """
    claims = dict(principal.claims)
    if not claims:
        return {}
    source: Source
    if principal.subject_type == "client":
        client_id: Any = principal.subject
        sub: Any = None if acting_for is None else acting_for.sub
        source = "service_client"
    else:
        client_id = get_token_client(claims)
        sub = claims.get("sub")
        source = "token"
    values = {"iss": claims.get("iss"), "sub": sub, "client_id": client_id}
    tags = {
        f"{PREFIX}{key}": value
        for key, value in values.items()
        if isinstance(value, str) and value and _size(value) <= MAX_VALUE_SIZE
    }
    if f"{PREFIX}sub" in tags:
        tags[f"{PREFIX}sub_source"] = source
    return tags


def strip_identity_tags(tags: Mapping[str, str] | None) -> dict[str, str]:
    """Remove the tags under :py:data:`PREFIX`, e.g., those of the client.

    Args:
        tags: Tags of a task, if any.

    Returns:
        The tags without keys under the prefix.
    """
    return {
        key: value
        for key, value in (tags or {}).items()
        if not str(key).startswith(PREFIX)
    }


def sends_identity(entry: ServiceEntry | RegistryEntry) -> bool:
    """Check whether a backend gets the identity of submitters.

    Args:
        entry: Entry of `custom.tes.backends` that the backend comes from
            (the registry entry, for discovered backends).

    Returns:
        The entry's `identity_tags`; `False` for entries of FOCA's models,
        which proTES parses into its own (cf.
        :py:meth:`pro_tes.config_models.Tes.parse_tes_instances`), e.g., if
        set in code.
    """
    if isinstance(entry, (TesServiceEntry, TesRegistryEntry)):
        return entry.identity_tags
    return False
