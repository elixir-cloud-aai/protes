"""Tests of the event of finished tasks and its delivery to plugins."""

from collections.abc import Iterator, Mapping
import dataclasses
from datetime import UTC, datetime, timedelta, timezone
import logging
from pathlib import Path
import threading
import time
from typing import Any
from unittest.mock import Mock

from foca.plugins import Plugin, PluginHost, Store, StoreError
from foca.plugins.config import PluginsConfig
from foca.plugins.loader import LoadedPlugin
from pydantic import ValidationError
import pytest
import yaml

from pro_tes.config_models import CustomConfig
from pro_tes.events import (
    HOOK,
    MEASURED_EXECUTOR_FIELDS,
    MEASURED_FIELDS,
    RESOURCE_FIELDS,
    TaskEvents,
    TaskFinished,
    consumers,
    deliver,
    delivery,
)

START = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
END = datetime(2026, 12, 15, 10, 30, tzinfo=UTC)
# Events got by the fake plugins, with the plugin and its store
GOT: list[tuple[str, TaskFinished, Store]] = []


def make_event(**fields: Any) -> TaskFinished:
    """Create an event of a finished task.

    Args:
        **fields: Fields that replace the defaults.

    Returns:
        The event.
    """
    defaults: dict[str, Any] = {
        "task_id": "TASK01",
        "user_id": "alice",
        "acting_for": None,
        "backend": "https://tes.example.org/",
        "state": "COMPLETE",
        "start_time": START,
        "end_time": END,
        "run_seconds": 1800.0,
        "resources": {"cpu_cores": 2, "ram_gb": 4.0},
        "plugins": ["b.plugin", "a.plugin", "a.plugin"],
        "footprint": None,
    }
    return TaskFinished.create(**{**defaults, **fields})


class Recorder(Plugin[Any, Any]):
    """Records the events it gets, and writes to its store."""

    def on_request(self, request: Any, ctx: Any) -> None:
        """Do nothing (plugins need a hook of a phase)."""

    def on_task_finished(self, event: TaskFinished, store: Store) -> str:
        """Record the event, and count it in the store."""
        GOT.append((self.id, event, store))
        store.set(f"seen:{event.task_id}", True, ttl=60)
        return "ignored"


class Failing(Recorder):
    """Fails on finished tasks."""

    def on_task_finished(self, event: TaskFinished, store: Store) -> str:
        """Fail."""
        raise RuntimeError("plugin bug")


class Mutating(Recorder):
    """Tries to change the event."""

    def on_task_finished(self, event: TaskFinished, store: Store) -> str:
        """Try to change the event and its data."""
        GOT.append((self.id, event, store))
        event.state = "SYSTEM_ERROR"  # type: ignore[misc]
        return "unreachable"


class Slow(Recorder):
    """Doesn't return in time."""

    release = threading.Event()

    def on_task_finished(self, event: TaskFinished, store: Store) -> str:
        """Wait until released."""
        self.release.wait(5)
        return "late"


class WithoutHook(Plugin[Any, Any]):
    """Has no hook for finished tasks."""

    def on_request(self, request: Any, ctx: Any) -> None:
        """Record that it was called (never on finished tasks)."""
        GOT.append((self.id, None, None))  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def got() -> Iterator[list[tuple[str, TaskFinished, Store]]]:
    """Events got by the fake plugins of a test."""
    GOT.clear()
    yield GOT
    GOT.clear()
    Slow.release.set()
    Slow.release = threading.Event()
    delivery._calls.forget()


def make_host(plugins: Mapping[str, type[Plugin[Any, Any]]]) -> PluginHost:
    """Create a plugin host with plugins, in the given order.

    Args:
        plugins: Plugin classes, by identifier.

    Returns:
        The host, with memory stores.
    """
    first = next(iter(plugins))
    conf = PluginsConfig.model_validate(
        {
            "available": {plugin_id: {} for plugin_id in plugins},
            "pipeline": [{"id": "step", "plugin": first}],
        }
    )
    loaded = {
        plugin_id: LoadedPlugin(
            id=plugin_id,
            cls=cls,
            instance=cls(plugin_id, cls.Config()),
            distribution=None,
            version=None,
            entry_point=f"tests:{cls.__name__}",
            record_digest=None,
            available=conf.available[plugin_id],
        )
        for plugin_id, cls in plugins.items()
    }
    return PluginHost(conf, api="tes", plugins=loaded)


def test_event_fields() -> None:
    """Events hold exactly the fields of the issue, nothing of the task else."""
    names = [field.name for field in dataclasses.fields(TaskFinished)]
    assert names == [
        "task_id",
        "user_id",
        "acting_for",
        "backend",
        "state",
        "start_time",
        "end_time",
        "run_seconds",
        "resources",
        "plugins",
        "footprint",
        "tool",
        "measured",
    ]


def test_event_create() -> None:
    """Requested resources are limited and completed; plugins sorted, unique."""
    event = make_event(
        resources={"cpu_cores": 2, "zones": ["eu"], "backend_parameters": {"a": 1}}
    )
    assert dict(event.resources) == {
        "cpu_cores": 2,
        "ram_gb": None,
        "disk_gb": None,
        "preemptible": False,
    }
    assert tuple(event.resources) == RESOURCE_FIELDS
    assert event.plugins == ("a.plugin", "b.plugin")
    assert event.footprint is None


def test_event_read_only() -> None:
    """Events and their data can't be changed, at any level."""
    event = make_event(
        footprint={"energy_kwh": 1.0, "parameters": {"pue": 1.2, "zones": ["SE"]}}
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        event.state = "SYSTEM_ERROR"  # type: ignore[misc]
    with pytest.raises(TypeError):
        event.resources["cpu_cores"] = 64  # type: ignore[index]
    assert event.footprint is not None
    with pytest.raises(TypeError):
        event.footprint["parameters"]["pue"] = 1.0
    assert event.footprint["parameters"]["zones"] == ("SE",)


def test_direct_event_read_only() -> None:
    """Events created without `create` are read-only copies too."""
    resources = {"cpu_cores": 2, "zones": ["eu"]}
    footprint = {"inputs": {"pue": 1.2}}
    created = make_event()
    event = dataclasses.replace(created, resources=resources, footprint=footprint)
    resources["cpu_cores"] = 8
    footprint["inputs"]["pue"] = 2
    assert dict(event.resources) == {
        "cpu_cores": 2,
        "ram_gb": None,
        "disk_gb": None,
        "preemptible": False,
    }
    assert event.footprint is not None
    assert event.footprint["inputs"]["pue"] == 1.2
    with pytest.raises(TypeError):
        event.resources["cpu_cores"] = 8  # type: ignore[index]


def test_event_data_copied() -> None:
    """Data is copied: changing the original doesn't change the event."""
    footprint: dict[str, Any] = {"a": [1, {"b": 2}], "c": "text"}
    event = make_event(footprint=footprint)
    footprint["a"][1]["b"] = 3
    assert event.footprint is not None
    assert event.footprint["a"][1]["b"] == 2
    assert event.footprint["c"] == "text"


def test_event_measured_fields() -> None:
    """Measured usage is limited to its fields, and a read-only copy.

    Values that an executor lacks stay unknown: they aren't added as `None`.
    """
    measured: dict[str, Any] = {
        "source": "task",
        "complete": False,
        "via": "marker",
        "collector": "1.0.0",
        "cpu_seconds": 90.0,
        "executors": [
            {
                "executor": 1,
                "checked": True,
                "method": "cgroup2",
                "exit_code": 0,
                "wall_seconds": 60.5,
                "cpu_seconds": 90.0,
                "memory_peak_bytes": 2**33,
                "max_rss_bytes": 2**32,
                "oom_kills": 0,
                "log_index": 0,
                "io_read_bytes": 4096,
                "stdout": "secret",
            },
            {"executor": 2, "checked": False, "method": "rusage", "exit_code": 1},
        ],
    }
    event = make_event(measured=measured)
    measured["executors"][0]["cpu_seconds"] = 1.0
    assert event.measured is not None
    assert set(event.measured) == set(MEASURED_FIELDS)
    assert event.measured["source"] == "task"
    assert event.measured["complete"] is False
    first, second = event.measured["executors"]
    assert dict(first) == {
        "executor": 1,
        "checked": True,
        "method": "cgroup2",
        "exit_code": 0,
        "wall_seconds": 60.5,
        "cpu_seconds": 90.0,
        "memory_peak_bytes": 2**33,
        "max_rss_bytes": 2**32,
        "oom_kills": 0,
    }
    assert tuple(first) == MEASURED_EXECUTOR_FIELDS
    assert dict(second) == {
        "executor": 2,
        "checked": False,
        "method": "rusage",
        "exit_code": 1,
    }
    with pytest.raises(TypeError):
        first["cpu_seconds"] = 1.0


@pytest.mark.parametrize("measured", [None, "x", {}, {"executors": None}])
def test_event_without_measured(measured: Any) -> None:
    """Without values of executors, the event has no measured usage."""
    assert make_event(measured=measured).measured is None
    assert make_event().measured is None


def test_event_fields_checked() -> None:
    """Missing or unknown fields are errors."""
    with pytest.raises(TypeError):
        make_event(owner="alice")
    with pytest.raises(TypeError):
        TaskFinished.create(task_id="TASK01")  # type: ignore[call-arg]


def test_consumers() -> None:
    """Only loaded plugins that define the hook get events, in config order."""
    host = make_host({"z.rec": Recorder, "none": WithoutHook, "a.rec": Recorder})
    assert consumers(host) == ["z.rec", "a.rec"]
    host.close()


def test_one_event_per_plugin(got: list[tuple[str, TaskFinished, Store]]) -> None:
    """Each plugin with the hook gets the event once, with its own store.

    Plugins without the hook are not called; return values are ignored.
    """
    host = make_host({"rec.one": Recorder, "none": WithoutHook, "rec.two": Recorder})
    event = make_event()
    assert deliver(host, event, timeout=5) == 2
    assert [(plugin_id, item) for plugin_id, item, _ in got] == [
        ("rec.one", event),
        ("rec.two", event),
    ]
    assert host.store("rec.one").get("seen:TASK01") is True
    assert host.store("rec.two").get("seen:TASK01") is True
    host.close()


def test_errors_isolated(
    got: list[tuple[str, TaskFinished, Store]], caplog: pytest.LogCaptureFixture
) -> None:
    """Errors of a plugin are logged, without the event; the others still get it."""
    host = make_host({"bad": Failing, "rec": Recorder})
    with caplog.at_level(logging.WARNING, logger="pro_tes.events.delivery"):
        assert deliver(host, make_event(), timeout=5) == 1
    assert [plugin_id for plugin_id, _, _ in got] == ["rec"]
    (message,) = [
        record.getMessage()
        for record in caplog.records
        if record.name == "pro_tes.events.delivery"
    ]
    assert "'bad'" in message and "RuntimeError: plugin bug" in message
    assert "alice" not in message
    host.close()


def test_store_errors_isolated(
    got: list[tuple[str, TaskFinished, Store]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A store that can't be created is logged; other plugins get the event."""
    host = make_host({"bad": Recorder, "rec": Recorder})
    create = host.store

    def store(plugin_id: str, **kwargs: Any) -> Store:
        """Create the store of a plugin, but not that of `bad`."""
        if plugin_id == "bad":
            raise StoreError("no store")
        return create(plugin_id, **kwargs)

    monkeypatch.setattr(host, "store", store)
    assert deliver(host, make_event(), 5) == 1
    host.close()
    assert [plugin_id for plugin_id, _, _ in got] == ["rec"]
    assert "'bad' failed" in caplog.text


def test_read_only_event_isolated(got: list[tuple[str, TaskFinished, Store]]) -> None:
    """A plugin that tries to change the event fails; the next gets it unchanged."""
    host = make_host({"mutating": Mutating, "rec": Recorder})
    assert deliver(host, make_event(), timeout=5) == 1
    assert [(plugin_id, item.state) for plugin_id, item, _ in got] == [
        ("mutating", "COMPLETE"),
        ("rec", "COMPLETE"),
    ]
    host.close()


def test_timeout(
    got: list[tuple[str, TaskFinished, Store]], caplog: pytest.LogCaptureFixture
) -> None:
    """Calls are abandoned after the timeout, logged; the next plugin gets it."""
    host = make_host({"slow": Slow, "rec": Recorder})
    with caplog.at_level(logging.WARNING, logger="pro_tes.events.delivery"):
        assert deliver(host, make_event(), timeout=0.5) == 1
    assert [plugin_id for plugin_id, _, _ in got] == ["rec"]
    assert "'slow'" in caplog.text
    Slow.release.set()
    host.close()


def test_store_bounded_by_deadline(
    got: list[tuple[str, TaskFinished, Store]],
) -> None:
    """The store of a plugin is bounded by the deadline of its call."""
    host = make_host({"rec": Recorder})
    deliver(host, make_event(), timeout=0.5)
    ((_, _, store),) = got
    time.sleep(0.6)
    with pytest.raises(StoreError, match="deadline"):
        store.get("seen:TASK01")
    host.close()


@pytest.mark.parametrize("timeout", [0, -1, 61])
def test_timeout_setting_bounds(timeout: float) -> None:
    """The timeout is more than 0 and at most 60 seconds."""
    with pytest.raises(ValidationError):
        TaskEvents(timeout=timeout)


def test_timeout_setting_default() -> None:
    """Calls take at most 5 seconds by default; unknown keys are errors."""
    assert TaskEvents().timeout == 5.0
    with pytest.raises(ValidationError):
        TaskEvents.model_validate({"enabled": True})


def test_timeout_setting_in_config() -> None:
    """The setting is read from `custom.task_events`, 5 seconds in the base config."""
    path = Path(__file__).resolve().parents[2] / "pro_tes" / "config.yaml"
    base = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert CustomConfig.model_validate(base["custom"]).task_events.timeout == 5
    custom = CustomConfig.model_validate({"task_events": {"timeout": 2}})
    assert custom.task_events.timeout == 2
    with pytest.raises(ValidationError):
        CustomConfig.model_validate({"task_events": {"timeout": 2, "retries": 1}})


def test_hook_name() -> None:
    """The hook is `on_task_finished`."""
    assert HOOK == "on_task_finished"


def test_hanging_plugin_skipped(
    got: list[tuple[str, TaskFinished, Store]], caplog: pytest.LogCaptureFixture
) -> None:
    """A plugin whose earlier call still runs is skipped; the others get events.

    Hanging calls don't use up a shared pool: after many, the other plugin
    still gets each event, and the plugin gets events again once its call
    ended.
    """
    host = make_host({"slow": Slow, "rec": Recorder})
    for number in range(20):
        assert deliver(host, make_event(task_id=f"T{number}"), timeout=0.5) == 1
    assert len(got) == 20
    assert caplog.text.count("StillRunning") == 19
    Slow.release.set()
    for _ in range(100):
        if not delivery._calls.abandoned:
            break
        time.sleep(0.01)
    assert not delivery._calls.abandoned
    assert deliver(host, make_event(), timeout=5) == 2
    host.close()


class Exiting(Recorder):
    """Raises `SystemExit` on finished tasks."""

    def on_task_finished(self, event: TaskFinished, store: Store) -> str:
        """Exit."""
        raise SystemExit(1)


def test_base_exceptions_isolated(caplog: pytest.LogCaptureFixture) -> None:
    """Exceptions that aren't `Exception` (e.g., `SystemExit`) are logged too."""
    host = make_host({"exiting": Exiting})
    assert deliver(host, make_event(), timeout=5) == 0
    assert "hook raised SystemExit" in caplog.text
    host.close()


def test_calls_forgotten_after_fork() -> None:
    """A forked process forgets the calls of its parent, whose threads it lacks."""
    calls = delivery._Calls()
    calls.abandoned[threading.Event()] = "slow"
    calls.forget()
    assert not calls.abandoned


def test_event_times_in_utc() -> None:
    """Times are in UTC, with time zone; times without one are taken as UTC.

    E.g., as read from MongoDB, whose clients return times without zone.
    """
    naive = make_event(start_time=START.replace(tzinfo=None), end_time=None)
    assert naive.start_time == START
    assert naive.start_time is not None and naive.start_time.tzinfo is UTC
    assert naive.end_time is None
    other = make_event(start_time=START.astimezone(timezone(timedelta(hours=2))))
    assert other.start_time == START
    assert other.start_time is not None and other.start_time.tzinfo is UTC


def test_concurrent_calls() -> None:
    """Concurrent calls of a plugin (e.g., of threaded workers) aren't skipped."""
    barrier = threading.Barrier(3, timeout=5)
    returned: list[bool] = []

    def call() -> None:
        """Call a hook that returns once all three calls run."""
        delivery._call("rec", barrier.wait, timeout=5)
        returned.append(True)

    threads = [threading.Thread(target=call) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(returned) == 3


def test_call_ended_at_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """A call that ends right when it times out doesn't count as abandoned."""
    wait = threading.Event.wait

    def late(event: threading.Event, timeout: float | None = None) -> bool:
        """Wait for the event, but report that it timed out."""
        wait(event, 5)
        return False

    function = Mock()
    with monkeypatch.context() as patch:
        patch.setattr(delivery.threading.Event, "wait", late)
        # `Thread.start` waits for an event too, and ignores the result
        with pytest.raises(TimeoutError):
            delivery._call("rec", function, timeout=5)
    function.assert_called_once()
    assert not delivery._calls.abandoned


def test_thread_not_started(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """If no thread can be started, only that event is missed."""
    host = make_host({"rec": Recorder})
    with monkeypatch.context() as patch:
        patch.setattr(
            delivery.threading.Thread,
            "start",
            Mock(side_effect=RuntimeError("can't start new thread")),
        )
        assert deliver(host, make_event(), timeout=5) == 0
    assert "can't start new thread" in caplog.text
    assert deliver(host, make_event(), timeout=5) == 1
    host.close()
