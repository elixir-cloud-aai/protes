"""Miscellaneous utilities."""

from datetime import UTC, datetime
import re
from urllib.parse import urlsplit, urlunsplit

from pydantic import ValidationError
from tes.utils import UnmarshalError

# Replaces the queries of HTTP(S) URLs in texts (cf. `redact_urls`)
REDACTED = "<redacted>"
# User info of URLs in texts: up to the last `@` of the authority, as in
# `strip_auth`. The scheme isn't matched, so that it doesn't matter what
# precedes it (e.g., a color code, or `\nhttps://` in JSON)
_USER_INFO = re.compile(r"(?P<http>https?)?://(?P<user>[^\s/?#\"<>]*@)", re.IGNORECASE)
# HTTP(S) URLs in texts, wherever they occur, up to the query, and the query;
# also the targets that urllib3 (and so `requests`) quotes in the messages of
# connection errors, without scheme and host (`... with url: /path?query`).
# Whitespace, double quotes and angle brackets end a URL; single quotes
# don't, as URLs may contain them, but one at the end of a query, with the
# punctuation after it, is taken for the end of a quoted URL. The query is
# optional, so that long runs of URLs without one are scanned in linear time
_HTTP_URL = re.compile(
    r"((?:https?://|with url: /)[^\s?#\"<>]*)(\?[^\s#\"<>]+)?",
    re.IGNORECASE,
)
# Punctuation that may follow a URL in single quotes, and the closing quote
_AFTER_URL = "',;:.)]}"
# Parameters of signed URLs (S3, Google Cloud Storage, Azure) with their
# values, for the forms of URLs that `_HTTP_URL` misses (e.g., with escaped
# slashes, or a raw `#` in the path); the short names only in queries
_SIGNATURE = re.compile(
    r"((?:X-(?:Amz|Goog)-(?:Signature|Credential|Security-Token)"
    r"|(?:(?<=[?&])|(?<=\\u0026))(?:Signature|sig))=)[^\s&\"'<>\\]+",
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
    replaced by `?<redacted>`, wherever the URLs occur (e.g., in or directly
    after other text or URLs), and in the messages of connection errors of
    urllib3, which quote URLs without scheme and host. The values of the
    parameters that sign URLs (e.g., `X-Amz-Signature`) are redacted
    everywhere. Other queries, those of other URLs (e.g., `s3://` ones, whose
    object keys may contain `?`) are kept. HTTP(S) URLs lose their user
    info, other URLs only user info with a password (`user:password@`), as,
    e.g., `docker://image@sha256:...` names no user.

    Args:
        text: Text, e.g., a system log of a task.

    Returns:
        The text without queries of HTTP(S) URLs and user info of URLs.
    """

    def without_user(match: re.Match[str]) -> str:
        if match["http"] or ":" in match["user"]:
            return f"{match['http'] or ''}://"
        return match[0]

    def without_query(match: re.Match[str]) -> str:
        if not match[2]:
            return match[0]
        # of the punctuation at the end, what a closing quote starts
        end = match[2][len(match[2].rstrip(_AFTER_URL)) :]
        _, quote, after = end.partition("'")
        return f"{match[1]}?{REDACTED}{quote}{after}"

    text = _HTTP_URL.sub(without_query, _USER_INFO.sub(without_user, text))
    return _SIGNATURE.sub(rf"\g<1>{REDACTED}", text)


def error_text(exc: Exception) -> str:
    """Describe an error without the data of tasks that its message may quote.

    Validation errors are described by the locations and types of their
    errors (messages of validators may quote the values validated),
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
        # by type, not message: messages of validators may quote values
        return f"{name}: " + "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['type']}"
            for error in errors
        )
    return f"{name}: {redact_urls(str(exc))}"


def utc_now() -> str:
    """Get the current time in UTC, in RFC 3339 format, as TES requires.

    Returns:
        The current time, e.g., `2026-10-22T12:34:56.789012+00:00`.
    """
    return datetime.now(UTC).isoformat()
