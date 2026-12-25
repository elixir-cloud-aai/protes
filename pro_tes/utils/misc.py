"""Miscellaneous utilities."""

from datetime import UTC, datetime
import re
from urllib.parse import urlsplit, urlunsplit

from pydantic import ValidationError
from tes.utils import UnmarshalError

# Replaces the queries of HTTP(S) URLs in texts (cf. `redact_urls`)
REDACTED = "<redacted>"
# URLs in texts: scheme, user info (up to the last `@` of the authority, as
# in `strip_auth`), host and path, and query; quotes and angle brackets end a
# URL, as texts quote them. Without a word boundary before the scheme, as
# texts may escape what precedes it (e.g., `\nhttps://` in JSON, matched as
# scheme `nhttps`), but only at the start of a run of scheme characters, so
# that long runs (e.g., of hex digits) are scanned in linear time
_URL = re.compile(
    r"(?<![a-z0-9+.-])([a-z][a-z0-9+.-]*://)([^\s/?#\"'<>]*@)?"
    r"([^\s?#\"'<>]*)(\?[^\s#\"'<>]+)?",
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
    if url.lstrip().lower().startswith(("http://", "https://")):
        # by hand, not with `urlsplit`, which refuses malformed URLs (e.g.,
        # with unbalanced brackets), whose queries must go as well
        rest, hash_sign, fragment = url.lstrip().partition("#")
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
    """Remove the queries of HTTP(S) URLs and the user info of URLs in a text.

    Queries of HTTP(S) URLs (e.g., the signatures of presigned URLs) are
    replaced by `?<redacted>`; those of other URLs (e.g., `s3://` ones, whose
    object keys may contain `?`) are kept. HTTP(S) URLs lose their user
    info, other URLs only user info with a password (`user:password@`), as,
    e.g., `docker://image@sha256:...` names no user.

    Args:
        text: Text, e.g., a system log of a task.

    Returns:
        The text without queries of HTTP(S) URLs and user info of URLs.
    """

    def redacted(match: re.Match[str]) -> str:
        scheme, user_info, rest = match[1], match[2] or "", match[3]
        query = match[4] or ""
        # also, e.g., `nhttps://` after an escaped line break
        if scheme.lower().endswith(("http://", "https://")):
            user_info = ""
            if query:
                query = f"?{REDACTED}"
        elif ":" in user_info:
            user_info = ""
        return f"{scheme}{user_info}{rest}{query}"

    return _URL.sub(redacted, text)


def error_text(exc: Exception) -> str:
    """Describe an error without the data of tasks that its message may quote.

    Validation errors are described without the values validated (messages
    of validators are kept, redacted as by :py:func:`redact_urls`),
    and errors of py-tes (which quote the objects that they couldn't read,
    e.g., the output logs of a task) are only named; other messages are kept
    without queries of HTTP(S) URLs and credentials in URLs (cf.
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
