"""Tests that logs of plugin rejections and failures hold no signed URLs (#652).

Plugins may quote the URLs of a task's inputs and outputs in their errors.
proTES logs the rejections, and FOCA's plugin engine the failures.
"""

from collections.abc import Iterator
import logging
from pathlib import Path
import re
from typing import Any

import foca.plugins
from foca.plugins import Backend, Context, InboundRequest, Plugin, Rejected
import pytest

from pro_tes.utils.logs import FOCA_LOGGERS, REDACT_URLS, redact_foca_logs
from tests.ga4gh.tes.conftest import BASE_PATH, TASK, FakeBackend, PluginClient
from tests.ga4gh.tes.test_plugins import step

SIGNATURE = "X-Amz-Signature=5ec2e7"
SIGNED = f"https://user:pa55@bucket.example.org/in?{SIGNATURE}"
REDACTED = "https://bucket.example.org/in?<redacted>"


class RejectUrl(Plugin[Any, Any]):
    """Rejects tasks, quoting a signed URL."""

    def on_request(self, request: InboundRequest, ctx: Context) -> None:
        """Reject the task."""
        raise Rejected(f"Input {SIGNED} is not allowed", status=403)


class FailUrl(Plugin[Any, Any]):
    """Fails with an error that quotes a signed URL."""

    def on_request(self, request: InboundRequest, ctx: Context) -> None:
        """Fail."""
        raise RuntimeError(f"GET {SIGNED} by the plugin failed")


class FailRouteUrl(Plugin[Any, Any]):
    """Fails to route, with an error that quotes a signed URL."""

    def on_route(self, candidates: list[Backend], ctx: Context) -> list[Backend]:
        """Fail."""
        raise RuntimeError(f"HEAD {SIGNED} by the plugin failed")


@pytest.fixture(autouse=True)
def without_filter() -> Iterator[None]:
    """Remove the filter that earlier apps of the process set (and this one)."""

    def remove() -> None:
        """Remove the filter from FOCA's loggers."""
        for name in FOCA_LOGGERS:
            logging.getLogger(name).removeFilter(REDACT_URLS)

    remove()
    yield
    remove()


@pytest.mark.parametrize(
    ("plugin", "status", "logger", "message"),
    [
        (RejectUrl, 403, "pro_tes.ga4gh.tes.server", f"Input {REDACTED} is not"),
        (FailUrl, 500, "foca.plugins.engine", f"RuntimeError: GET {REDACTED} by"),
        (
            FailRouteUrl,
            500,
            "foca.plugins.engine",
            f"RuntimeError: HEAD {REDACTED} by",
        ),
    ],
)
def test_plugin_errors_redacted(
    with_plugins: PluginClient,
    backend: type[FakeBackend],
    caplog: pytest.LogCaptureFixture,
    plugin: type[Plugin[Any, Any]],
    status: int,
    logger: str,
    message: str,
) -> None:
    """Signed URLs in errors of plugins are logged without their queries."""
    client = with_plugins({"test.plugin": plugin}, pipeline=[step("test.plugin")])
    # creating the app sets up logging, which removes the handlers of pytest
    root = logging.getLogger()
    root.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.DEBUG):
            response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    finally:
        root.removeHandler(caplog.handler)
    assert response.status_code == status
    messages = [r.getMessage() for r in caplog.records if r.name == logger]
    assert any(message in text for text in messages)
    assert SIGNATURE not in caplog.text
    assert "pa55" not in caplog.text


def test_filter_keeps_other_records(caplog: pytest.LogCaptureFixture) -> None:
    """Records without such URLs are left as they are, also malformed ones."""
    redact_foca_logs()
    logger = logging.getLogger(FOCA_LOGGERS[0])
    assert logger.filters.count(REDACT_URLS) == 1
    redact_foca_logs()
    assert logger.filters.count(REDACT_URLS) == 1
    record = logger.makeRecord(logger.name, 30, "f", 1, "At %s", ("s3://b/k",), None)
    assert REDACT_URLS.filter(record)
    assert record.args == ("s3://b/k",)
    malformed = logger.makeRecord(logger.name, 30, "f", 1, "%s %s", ("x",), None)
    assert REDACT_URLS.filter(malformed)
    assert malformed.args == ("x",)


def test_foca_loggers_complete() -> None:
    """The filter covers each module of FOCA that logs messages of plugin errors."""
    root = Path(foca.plugins.__file__).parent
    modules = {
        "foca.plugins." + ".".join(path.relative_to(root).with_suffix("").parts)
        for path in root.rglob("*.py")
        if re.search(r"logger\.\w+\([^()]*\bdescribe_error\(", path.read_text())
    }
    assert modules == set(FOCA_LOGGERS)
