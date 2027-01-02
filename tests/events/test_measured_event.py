"""Tests of the measured usage in the event of finished tasks (#675).

The event has the values that the usage record keeps, and nothing without a
stored record (cf. `tests/accounting/test_measured_tracking.py`).
"""

from collections.abc import Iterator
from typing import Any

from foca import get_collection
from foca.plugins import PluginHost, Store
from pymongo.collection import Collection
from pymongo.errors import OperationFailure
import pytest

from pro_tes.accounting import Accounting
from pro_tes.events import MEASURED_EXECUTOR_FIELDS, MEASURED_FIELDS, TaskFinished
from pro_tes.tasks import track_task_progress as tracking
from tests.accounting.test_measured import executor_log, marker
from tests.accounting.test_measured_tracking import plugins, serve, wrap
from tests.conftest import DB
from tests.events.test_delivery import Recorder, make_host
from tests.events.test_source import events, forget_told, use_host
from tests.tasks.test_track_task_progress import FakeClient, run

__all__ = ["plugins"]


@pytest.fixture(autouse=True)
def host(
    tasks: Collection[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> Iterator[PluginHost]:
    """Plugin host of the worker, with a plugin with the hook."""
    plugin_host = make_host({"rec": Recorder})
    use_host(monkeypatch, plugin_host)
    yield plugin_host
    plugin_host.close()


def test_measured_of_record(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    plugins: None,
    got: list[tuple[str, TaskFinished, Store]],
) -> None:
    """The event has the listed fields of the record, without other details."""
    wrap(tasks)
    serve(client_class)
    run()
    (event,) = events(got)
    (record,) = get_collection(DB, "usage").find()
    assert event.measured is not None
    assert set(event.measured) == set(MEASURED_FIELDS)
    assert event.measured["source"] == "task"
    assert event.measured["complete"] is True
    assert [dict(executor) for executor in event.measured["executors"]] == [
        {key: executor[key] for key in MEASURED_EXECUTOR_FIELDS if key in executor}
        for executor in record["measured"]["executors"]
    ]
    assert [e["cpu_seconds"] for e in event.measured["executors"]] == [100.25, 3.0]


def test_implausible_values_left_out(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    plugins: None,
    got: list[tuple[str, TaskFinished, Store]],
) -> None:
    """Values that fail the checks of the record aren't in the event either."""
    wrap(tasks)
    serve(client_class)
    client_class.full_logs["logs"][1] = executor_log(
        stdout=f"a\n{marker(1, wall_seconds=1e6, cpu_seconds=1e9)}\n"
    )
    run()
    (event,) = events(got)
    assert event.measured is not None
    first = event.measured["executors"][0]
    assert first["executor"] == 1
    assert "wall_seconds" not in first
    assert "cpu_seconds" not in first


def test_measured_told_again(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    plugins: None,
    got: list[tuple[str, TaskFinished, Store]],
) -> None:
    """An event sent again has the same values, also without the view `FULL`."""
    wrap(tasks)
    serve(client_class)
    run()
    forget_told(tasks)
    client_class.full_error = RuntimeError("out of memory")
    run()
    first, second = events(got)
    assert first.measured is not None
    assert second.measured == first.measured


def test_not_measured(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    got: list[tuple[str, TaskFinished, Store]],
) -> None:
    """Without measured usage in the record (no markers read), there is none."""
    wrap(tasks)
    serve(client_class)
    run()
    (event,) = events(got)
    assert event.measured is None


@pytest.mark.parametrize("enabled", [True, False])
def test_nothing_without_record(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    plugins: None,
    got: list[tuple[str, TaskFinished, Store]],
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
) -> None:
    """Values that proTES didn't keep aren't in the event.

    That is, without accounting, or if MongoDB refused the record; also if the
    TES instance reports values, which the computed record has.
    """
    accounting.enabled = enabled

    def refuse(*args: Any, **kwargs: Any) -> None:
        """Fail as if MongoDB refuses the record."""
        raise OperationFailure("refused")

    monkeypatch.setattr(tracking, "store_usage", refuse)
    wrap(tasks)
    serve(client_class)
    client_class.full_logs["metadata"] = {
        "usage.v1.source": "backend",
        "usage.v1.executor.1.method": "cgroup2",
        "usage.v1.executor.1.exit_code": "0",
    }
    run()
    (event,) = events(got)
    assert event.run_seconds == 3600.0
    assert event.measured is None
