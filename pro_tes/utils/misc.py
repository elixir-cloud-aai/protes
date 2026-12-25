"""Miscellaneous utilities."""

from datetime import UTC, datetime
import re
from urllib.parse import urlsplit, urlunsplit

from pydantic import ValidationError
from tes.utils import UnmarshalError

# Replaces the queries of HTTP(S) URLs in texts (cf. `redact_urls`)
REDACTED = "<redacted>"
# HTTP(S) URLs in texts: scheme, user info (up to the last `@` of the
# authority, as in `strip_auth`), host and path, and query; quotes and angle
# brackets end a URL, as texts quote them
_HTTP_URL = re.compile(
    r"\b(https?://)(?:[^\s/?#\"'<>]*@)?([^\s?#\"'<>]*)(\?[^\s#\"'<>]+)?",
    re.IGNORECASE,
)


def has_credentials(url: str) -> bool:
    """Check whether a URL has credentials (user information).

    Args:
        url: URL.

    Returns:
        Whether the URL has a user name or password (also empty ones, as in
        `https://@host/path`).

    Raises:
        ValueError: The URL is malformed.
    """
    parts = urlsplit(url)
    return parts.username is not None or parts.password is not None


def strip_auth(url: str) -> str:
    """Remove basic authentication information from URI, if present.

    Expected URI format: scheme://user:password@host:port/path?query#fragment
    After removal: scheme://host:port/path?query#fragment

    Args:
        url: URI.

    Returns:
        URI without basic auth.
    """
    elements = list(urlsplit(url))
    elements[1] = elements[1][elements[1].rfind("@") + 1 :]
    return urlunsplit(elements)


def stored_output_url(url: str) -> str:
    """Get the URL of an output as proTES stores it in the logs of a task.

    HTTP(S) URLs lose their query (e.g., the signature of a presigned URL)
    and user info, also if they are malformed; other URLs lose only their
    user info (object keys, e.g., of `s3://` URLs, may contain `?`), and are
    kept as they are if malformed.

    Args:
        url: URL of an output, as a TES instance logged it.

    Returns:
        The URL to store.
    """
    if url[:8].lower().startswith(("http://", "https://")):
        rest, hash_sign, fragment = url.partition("#")
        scheme, _, rest = rest.split("?", 1)[0].partition("://")
        authority, slash, path = rest.partition("/")
        authority = authority[authority.rfind("@") + 1 :]
        return f"{scheme}://{authority}{slash}{path}{hash_sign}{fragment}"
    try:
        found = has_credentials(url)
    except ValueError:
        return url
    return strip_auth(url) if found else url


def redact_urls(text: str) -> str:
    """Remove the queries and user info of HTTP(S) URLs in a text.

    Queries (e.g., the signatures of presigned URLs) are replaced by
    `?<redacted>`; other URLs (e.g., `s3://` ones, whose object keys may
    contain `?`) are kept.

    Args:
        text: Text, e.g., a system log of a task.

    Returns:
        The text without queries and user info of HTTP(S) URLs.
    """
    return _HTTP_URL.sub(
        lambda match: f"{match[1]}{match[2]}{f'?{REDACTED}' if match[3] else ''}",
        text,
    )


def error_text(exc: Exception) -> str:
    """Describe an error without the data of tasks that its message may quote.

    Validation errors are described without the values validated (messages
    of validators are kept, without queries and user info of HTTP(S) URLs),
    and errors of py-tes (which quote the objects that they couldn't read,
    e.g., the output logs of a task) are only named; other messages are kept
    without queries and user info of HTTP(S) URLs (cf.
    :py:func:`redact_urls`).

    Args:
        exc: Error, e.g., of reading a task that a TES instance served.

    Returns:
        Name of the error, and a description, if safe.
    """
    name = type(exc).__name__
    if isinstance(exc, UnmarshalError):
        return name
    if isinstance(exc, ValidationError):
        errors = exc.errors(include_url=False, include_input=False)
        # messages of custom validators may quote values
        return f"{name}: " + "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}:"
            f" {redact_urls(error['msg'])}"
            for error in errors
        )
    return f"{name}: {redact_urls(str(exc))}"


def utc_now() -> str:
    """Get the current time in UTC, in RFC 3339 format, as TES requires.

    Returns:
        The current time, e.g., `2026-10-22T12:34:56.789012+00:00`.
    """
    return datetime.now(UTC).isoformat()
