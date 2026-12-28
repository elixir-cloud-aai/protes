"""Tests of the miscellaneous utilities."""

import time

from pydantic import BaseModel, ValidationError
import pytest
import requests
from tes.utils import UnmarshalError

from pro_tes.utils.misc import (
    REDACTED,
    error_text,
    has_credentials,
    redact_urls,
    stored_output_url,
    strip_auth,
)

SIGNED = "https://bucket.s3.example.org/out?X-Amz-Signature=abc&X-Amz-Credential=k"


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://tes.example.org/path", "https://tes.example.org/path"),
        (
            "ftp://user:secret@ftp.example.org:21/in?q=1#f",
            "ftp://ftp.example.org:21/in?q=1#f",
        ),
        ("s3://user@bucket/key", "s3://bucket/key"),
        ("https://user:p@ss@host.example.org/", "https://host.example.org/"),
        ("/data/file", "/data/file"),
    ],
)
def test_strip_auth(url: str, expected: str) -> None:
    """User names and passwords are removed from URLs."""
    assert strip_auth(url) == expected


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://tes.example.org/path@x", False),
        ("s3://bucket/key", False),
        ("/data/file", False),
        ("https://user@example.org/", True),
        ("https://:secret@example.org/", True),
        ("https://@example.org/", True),
        ("ftp://user:secret@ftp.example.org/in", True),
    ],
)
def test_has_credentials(url: str, expected: bool) -> None:
    """URLs with user names or passwords are recognized."""
    assert has_credentials(url) is expected


def test_has_credentials_malformed() -> None:
    """Malformed URLs are reported."""
    with pytest.raises(ValueError):
        has_credentials("https://[invalid/x")


@pytest.mark.parametrize(
    "url, expected",
    [
        (SIGNED, "https://bucket.s3.example.org/out"),
        (
            "HTTPS://user:p@ss@host.example.org/dir/file.txt?sig=1#part",
            "HTTPS://host.example.org/dir/file.txt#part",
        ),
        ("http://host.example.org?token=x", "http://host.example.org"),
        (" https://host.example.org/o?sig=1", "https://host.example.org/o"),
        ("https://host.example.org/out", "https://host.example.org/out"),
        ("https://[bad/out?sig=1", "https://[bad/out"),
        ("https://[bad/out", "https://[bad/out"),
        # object keys may contain `?`
        ("s3://bucket/key?with?marks", "s3://bucket/key?with?marks"),
        ("s3://bucket/key?", "s3://bucket/key?"),
        ("s3://user:pw@bucket/key?x", "s3://bucket/key?x"),
        ("ftp://[bad/out?x", "ftp://[bad/out?x"),
        ("/data/out", "/data/out"),
    ],
)
def test_stored_output_url(url: str, expected: str) -> None:
    """HTTP(S) URLs lose query and user info, others only user info."""
    assert stored_output_url(url) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        (
            f"upload to {SIGNED} failed",
            f"upload to https://bucket.s3.example.org/out?{REDACTED} failed",
        ),
        (
            "GET 'http://user:pw@host.example.org/p?q=1#f': 403",
            f"GET 'http://host.example.org/p?{REDACTED}#f': 403",
        ),
        (
            'see "HTTPS://host.example.org/a?b=c", and https://h.example.org/x?y',
            f'see "HTTPS://host.example.org/a?{REDACTED}",'
            f" and https://h.example.org/x?{REDACTED}",
        ),
        ("https://user:p@ss@host.example.org/x", "https://host.example.org/x"),
        ("https://host.example.org/x?", "https://host.example.org/x?"),
        ("s3://bucket/key?x and /data/out", "s3://bucket/key?x and /data/out"),
        # escaped line breaks, e.g., in JSON or in reprs
        (
            '{"msg": "failed\\nhttps://h.example.org/o?sig=1"}',
            f'{{"msg": "failed\\nhttps://h.example.org/o?{REDACTED}"}}',
        ),
        ("x_https://h.example.org/o?sig=1", f"x_https://h.example.org/o?{REDACTED}"),
        ("s3://AKIA:secret@bucket/k?x", "s3://bucket/k?x"),
        ("ftp://u:pw@h.example.org/p", "ftp://h.example.org/p"),
        # names no user
        ("docker://ubuntu@sha256:abc", "docker://ubuntu@sha256:abc"),
        ("https://token@h.example.org/p", "https://h.example.org/p"),
        ("no URL here", "no URL here"),
        # directly after a color code, a digit, `-`, `.` or `+` (#652)
        (
            "\x1b[31mhttps://h.example.org/o?sig=1",
            f"\x1b[31mhttps://h.example.org/o?{REDACTED}",
        ),
        ("1https://h.example.org/o?sig=1", f"1https://h.example.org/o?{REDACTED}"),
        ("-https://h.example.org/o?sig=1", f"-https://h.example.org/o?{REDACTED}"),
        (".http://h.example.org/o?sig=1", f".http://h.example.org/o?{REDACTED}"),
        ("+http://t@h.example.org/o?sig=1", f"+http://h.example.org/o?{REDACTED}"),
        ("\x1b[31mftp://u:pw@h.example.org/p", "\x1b[31mftp://h.example.org/p"),
        # single quotes in the path, the query and the password (#652)
        ("https://h.example.org/o'b?sig=1", f"https://h.example.org/o'b?{REDACTED}"),
        (
            "https://h.example.org/o?name=o'b&sig=1 x",
            f"https://h.example.org/o?{REDACTED} x",
        ),
        ("https://u:p'w@h.example.org/o", "https://h.example.org/o"),
        ("ftp://u:p'w@h.example.org/o", "ftp://h.example.org/o"),
        # around URLs, they are kept with the punctuation after them
        (
            "{'url': 'https://h.example.org/o?sig=1', 'n': 1}",
            f"{{'url': 'https://h.example.org/o?{REDACTED}', 'n': 1}}",
        ),
        (
            "GET 'https://h.example.org/o?sig=1': 403",
            f"GET 'https://h.example.org/o?{REDACTED}': 403",
        ),
        # in or directly after other URLs (#652)
        (
            "s3://b/k?u=https://h.example.org/o?sig=1",
            f"s3://b/k?u=https://h.example.org/o?{REDACTED}",
        ),
        (
            "docker://ubuntu,https://t@h.example.org/o?sig=1",
            f"docker://ubuntu,https://h.example.org/o?{REDACTED}",
        ),
        (
            "https://h.example.org/a,https://t@h.example.org/b?sig=1",
            f"https://h.example.org/a,https://h.example.org/b?{REDACTED}",
        ),
        # targets without scheme and host, as urllib3 quotes them
        (
            "Max retries exceeded with url: /b/in?token=abc (Caused by X)",
            f"Max retries exceeded with url: /b/in?{REDACTED} (Caused by X)",
        ),
        # signatures that the pattern of URLs misses
        (
            'https://h/a#b?X-Amz-Signature=abc&X-Amz-Date=1 "c"?sig=d%2B&Signature=e',
            f"https://h/a#b?X-Amz-Signature={REDACTED}&X-Amz-Date=1 "
            f'"c"?sig={REDACTED}&Signature={REDACTED}',
        ),
        (
            r'{"url": "https:\/\/h\/o?x-goog-signature=abc"}',
            rf'{{"url": "https:\/\/h\/o?x-goog-signature={REDACTED}"}}',
        ),
        (r"o\u0026sig=abc\u0026x=1", rf"o\u0026sig={REDACTED}\u0026x=1"),
        # no parameters of URLs
        ("killed by signal, sig=9", "killed by signal, sig=9"),
        ("s3://b/run/sig=1/x.txt", "s3://b/run/sig=1/x.txt"),
    ],
)
def test_redact_urls(text: str, expected: str) -> None:
    """Queries of HTTP(S) URLs and credentials in URLs in texts are removed."""
    assert redact_urls(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "a" * 200_000,
        "a." * 100_000,
        "deadbeef" * 25_000,
        "a:" * 100_000,
        "https://" * 25_000,
        "https://" + "a:" * 100_000,
        "://" + "a:" * 100_000,
    ],
)
def test_redact_urls_long_runs(text: str) -> None:
    """Long runs of characters or schemes are scanned in linear time.

    They took minutes before (a scheme was tried at each character).
    """
    started = time.monotonic()
    assert redact_urls(text) == text
    assert time.monotonic() - started < 5


def test_redact_urls_long_query() -> None:
    """Queries with many single quotes are redacted in linear time (#652)."""
    started = time.monotonic()
    text = redact_urls("https://h.example.org/o?" + "'" * 200_000 + "x")
    assert text == f"https://h.example.org/o?{REDACTED}"
    assert time.monotonic() - started < 5


class _Model(BaseModel):
    count: int


def test_error_text_validation_error() -> None:
    """Validation errors are described without the values validated."""
    with pytest.raises(ValidationError) as info:
        _Model(count=SIGNED)  # type: ignore[arg-type]
    text = error_text(info.value)
    assert text == "ValidationError: count: int_parsing"
    assert "example.org" not in text


def test_error_text_unmarshal_error() -> None:
    """Errors of py-tes, which quote the objects read, are named only."""
    error = UnmarshalError(f"{{'url': '{SIGNED}'}} could not be unmarshalled")
    assert error_text(error) == "UnmarshalError"


def test_error_text_other_errors() -> None:
    """Other errors keep their message, with URL queries redacted."""
    text = error_text(ValueError(f"bad {SIGNED}"))
    assert text == f"ValueError: bad https://bucket.s3.example.org/out?{REDACTED}"


def test_error_text_of_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Connection errors of `requests` quote no signatures (#652)."""

    def refuse(*args: object, **kwargs: object) -> None:
        """Refuse to connect."""
        raise ConnectionRefusedError("refused")

    # below urllib3, which writes the message
    monkeypatch.setattr("urllib3.util.connection.create_connection", refuse)
    with requests.Session() as session:
        session.trust_env = False  # no proxy
        with pytest.raises(requests.ConnectionError) as info:
            session.get(
                "https://h.example.org/b/in?X-Amz-Signature=5ec2e7&token=70cen",
                timeout=5,
            )
    assert "5ec2e7" in str(info.value)
    text = error_text(info.value)
    assert f"/b/in?{REDACTED}" in text
    assert "5ec2e7" not in text
    assert "70cen" not in text
