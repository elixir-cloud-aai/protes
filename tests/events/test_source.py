"""Tests of the source of the events of finished tasks: the task tracking."""

from collections.abc import Iterator
from datetime import timedelta
import logging
from typing import Any
from unittest.mock import Mock

from foca import get_collection, get_custom_config
from foca.plugins import PluginHost, Store
from pymongo.collection import Collection
from pymongo.errors import OperationFailure, ServerSelectionTimeoutError
import pytest
import tes

from pro_tes.accounting import Accounting, Footprint
from pro_tes.config_models import CustomConfig
from pro_tes.events import TaskFinished, source
from pro_tes.tasks import track_task_progress
from tests.conftest import DB
from tests.events.test_delivery import Failing, Recorder, WithoutHook, make_host
from tests.tasks.test_track_task_progress import (
    ARGS,
    START,
    TRACK,
    FakeClient,
    lost_mid_run,
    run,
    track,
)

TASK_ID = f"TASK-{ARGS['worker_id']}"
# Provenance of a task: plugin identifiers by build key
PROVENANCE = {"plugins": {"sha256:1": "tes.routing.distance", "sha256:2": "foca.x"}}


def use_host(monkeypatch: pytest.MonkeyPatch, plugin_host: PluginHost) -> None:
    """Make a plugin host that of the worker, with its plugin classes.

    Args:
        monkeypatch: Monkeypatch fixture of the test.
        plugin_host: Plugin host.
    """
    classes = {key: loaded.cls for key, loaded in plugin_host.plugins.items()}
    monkeypatch.setattr(source, "get_host", lambda: plugin_host)
    monkeypatch.setattr(source, "plugin_classes", lambda: (None, classes))


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> Iterator[PluginHost]:
    """Plugin host of the worker, with a plugin with the hook and one without."""
    plugin_host = make_host({"rec": Recorder, "none": WithoutHook})
    use_host(monkeypatch, plugin_host)
    yield plugin_host
    plugin_host.close()


def events(got: list[tuple[str, TaskFinished, Store]]) -> list[TaskFinished]:
    """Get the events that the plugin `rec` got.

    Args:
        got: Events got by the fake plugins.

    Returns:
        The events, in order.
    """
    return [event for plugin_id, event, _ in got if plugin_id == "rec"]


def finished_task(
    tasks: Collection[dict[str, Any]], client_class: type[FakeClient]
) -> None:
    """Make the stored task one of `alice` with resources and provenance.

    The backend serves it with a log of 30 minutes.

    Args:
        tasks: Database collection of the tasks.
        client_class: Fake TES client.
    """
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {
            "$set": {
                "user_id": "client-1",
                "acting_for": "alice",
                "task.resources": {"cpu_cores": 4, "ram_gb": 8, "zones": ["eu"]},
                "task.inputs": [{"url": "s3://secret/in", "path": "/in"}],
                "task.executors": [{"image": "ubuntu", "command": ["secret"]}],
                "provenance": PROVENANCE,
            }
        },
    )
    client_class.full_logs = {
        "start_time": START,
        "end_time": START + timedelta(minutes=30),
    }


def test_one_event_per_finished_task(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    got: list[tuple[str, TaskFinished, Store]],
) -> None:
    """Plugins with the hook get one event per finished task, with its fields.

    Not for the polls of unfinished states; plugins without the hook get
    nothing. Nothing of the task but the fields of the event.
    """
    finished_task(tasks, client_class)
    client_class.states = ["QUEUED", "RUNNING", "COMPLETE"]
    track(scheduled)
    (event,) = events(got)
    assert event == TaskFinished.create(
        task_id=TASK_ID,
        user_id="client-1",
        acting_for="alice",
        backend=ARGS["remote_host"],
        state="COMPLETE",
        start_time=START,
        end_time=START + timedelta(minutes=30),
        run_seconds=1800.0,
        resources={"cpu_cores": 4.0, "ram_gb": 8.0},
        plugins=["foca.x", "tes.routing.distance"],
        footprint=None,
        tool={
            "name": "ubuntu",
            "repository": "ubuntu",
            "version": None,
            "package_version": None,
            "identifiers": ["docker://ubuntu"],
        },
    )
    assert "secret" not in repr(event)
    assert [plugin_id for plugin_id, _, _ in got] == ["rec"]
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"
    assert isinstance(document["tracking"]["finished_notified"], float)


def test_event_without_run_time(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    host: PluginHost,
    got: list[tuple[str, TaskFinished, Store]],
) -> None:
    """Without times in the logs, the run time is unknown; no provenance, no plugins."""
    run()
    (event,) = events(got)
    assert event.run_seconds is None
    assert event.start_time is None
    assert event.plugins == ()
    assert event.user_id is None


@pytest.mark.parametrize(
    "provenance", [None, "x", {"plugins": "x"}, {"plugins": {"k": 1}}]
)
def test_event_with_invalid_provenance(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    host: PluginHost,
    got: list[tuple[str, TaskFinished, Store]],
    provenance: Any,
) -> None:
    """Provenance that isn't as stored by FOCA gives no plugins."""
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]}, {"$set": {"provenance": provenance}}
    )
    run()
    (event,) = events(got)
    assert event.plugins == ()


def test_event_with_recorded_footprint(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    host: PluginHost,
    got: list[tuple[str, TaskFinished, Store]],
) -> None:
    """With accounting, the event has the record's times and estimate."""
    accounting.footprint = Footprint(enabled=True)
    finished_task(tasks, client_class)
    run()
    (event,) = events(got)
    (record,) = get_collection(DB, "usage").find()
    assert event.footprint is not None
    assert event.footprint["energy_kwh"] == record["footprint"]["energy_kwh"]
    assert event.footprint["estimate"] == "allocation-based"
    assert event.run_seconds == 1800.0


def test_event_without_record(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    host: PluginHost,
    got: list[tuple[str, TaskFinished, Store]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With accounting, but no record (e.g., it failed), the event has no estimate."""
    accounting.footprint = Footprint(enabled=True)
    finished_task(tasks, client_class)
    monkeypatch.setattr(
        "pro_tes.tasks.track_task_progress.finished_usage", lambda **kwargs: None
    )
    run()
    (event,) = events(got)
    assert event.footprint is None
    assert event.run_seconds == 1800.0


def test_plugin_errors_dont_affect_tracking(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    monkeypatch: pytest.MonkeyPatch,
    got: list[tuple[str, TaskFinished, Store]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Errors of plugins are logged; the task finishes, and the others get it."""
    plugin_host = make_host({"bad": Failing, "rec": Recorder})
    use_host(monkeypatch, plugin_host)
    run()
    plugin_host.close()
    assert len(events(got)) == 1
    assert "'bad' failed" in caplog.text
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"


@pytest.mark.parametrize(
    "target", ["plugin_classes", "get_host", "task_finished", "deliver"]
)
def test_event_errors_dont_affect_tracking(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    target: str,
) -> None:
    """Errors building or delivering the event are logged; the task finishes.

    E.g., plugins that can't be loaded in the worker; the task isn't marked as
    notified.
    """

    def fail(*args: Any, **kwargs: Any) -> None:
        """Fail."""
        raise ValueError("broken")

    monkeypatch.setattr(source, target, fail)
    with caplog.at_level(logging.ERROR, logger="pro_tes.events.source"):
        run()
    assert "Plugins not told" in caplog.text
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"
    assert "finished_notified" not in document["tracking"]


def test_unreachable_database_retries_poll(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If MongoDB can't be reached, the error is raised, so that the poll is retried."""

    def unreachable(*args: Any, **kwargs: Any) -> None:
        """Fail as if MongoDB can't be reached."""
        raise ServerSelectionTimeoutError("unreachable")

    monkeypatch.setattr(source, "_record", unreachable)
    with pytest.raises(ServerSelectionTimeoutError):
        source.notify_finished(
            collection=tasks,
            worker_id=ARGS["worker_id"],
            response=None,
            backend=ARGS["remote_host"],
        )


def test_no_consumers(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without plugins with the hook, nothing is built, called or marked."""
    plugin_host = make_host({"none": WithoutHook})
    use_host(monkeypatch, plugin_host)
    build = Mock()
    monkeypatch.setattr(source, "task_finished", build)
    run()
    plugin_host.close()
    build.assert_not_called()
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"
    assert "finished_notified" not in document["tracking"]


def test_task_not_found(
    tasks: Collection[dict[str, Any]],
    host: PluginHost,
    got: list[tuple[str, TaskFinished, Store]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Tasks that are not stored (or have no identifier) give no event."""
    tasks.update_one({"worker_id": ARGS["worker_id"]}, {"$unset": {"task.id": ""}})
    for worker_id in ("other", ARGS["worker_id"]):
        source.notify_finished(
            collection=tasks,
            worker_id=worker_id,
            response=None,
            backend=ARGS["remote_host"],
        )
    assert not got
    assert caplog.text.count("task not found") == 2


def redeliver() -> None:
    """Run the poll of `ARGS` again, as delivered again by the broker."""
    TRACK.push_request(delivery_info={"redelivered": True})
    try:
        run()
    finally:
        TRACK.pop_request()


def forget_told(tasks: Collection[dict[str, Any]]) -> None:
    """Leave the task as if a worker was lost right after it told the plugins."""
    tasks.update_one(
        {},
        {
            "$set": {source.MISSING_FIELD: source.MISSING_EVENT},
            "$unset": {source.NOTIFIED_FIELD: "", source.DONE_FIELD: ""},
        },
    )


def test_at_least_once_after_lost_worker(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    host: PluginHost,
    got: list[tuple[str, TaskFinished, Store]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A poll delivered again after its worker was lost before telling the plugins.

    That is, after the final state was stored: the plugins get the event
    then, once.
    """
    notify = source.notify_finished
    monkeypatch.setattr(
        "pro_tes.tasks.track_task_progress.notify_finished",
        Mock(side_effect=SystemExit),
    )
    with pytest.raises(SystemExit):
        run()
    assert not got
    monkeypatch.setattr("pro_tes.tasks.track_task_progress.notify_finished", notify)
    lost_mid_run(tasks)
    redeliver()
    assert len(events(got)) == 1
    redeliver()
    assert len(events(got)) == 1


def test_not_told_twice(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    host: PluginHost,
    got: list[tuple[str, TaskFinished, Store]],
) -> None:
    """A poll run again once the plugins were told doesn't tell them again."""
    run()
    run()
    assert [event.task_id for event in events(got)] == [TASK_ID]


def test_attempts_of_overlapping_runs(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    host: PluginHost,
    got: list[tuple[str, TaskFinished, Store]],
) -> None:
    """Runs at the same time don't exceed the attempts together.

    That is, another run used the last attempt after this one checked that one
    is left.
    """
    tasks.update_one({}, {"$set": {source.ATTEMPTS_FIELD: source.MAX_ATTEMPTS}})
    source.notify_finished(
        collection=tasks,
        worker_id=str(ARGS["worker_id"]),
        response=tes.Task(state="COMPLETE", logs=[]),
        backend="https://tes.example.org/",
    )
    assert not events(got)


def test_told_again_if_not_marked(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    host: PluginHost,
    got: list[tuple[str, TaskFinished, Store]],
) -> None:
    """A poll run again tells the plugins again if they weren't marked as told.

    E.g., as MongoDB failed right after they were called. Delivery is at least
    once: plugins must be idempotent.
    """
    run()
    forget_told(tasks)
    run()
    assert [event.task_id for event in events(got)] == [TASK_ID, TASK_ID]


def test_no_plugins_loaded_without_hook_classes(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without plugin classes with the hook, the worker loads no plugins.

    E.g., a plugin whose files (a GeoIP database) only the app has.
    """
    load = Mock()
    monkeypatch.setattr(source, "get_host", load)
    run()
    load.assert_not_called()
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] == "COMPLETE"
    assert "finished_attempts" not in document["tracking"]


def lose_worker_in_hooks(*args: Any, **kwargs: Any) -> None:
    """Lose the worker while the hooks are called."""
    raise SystemExit("worker lost")


def test_again_after_worker_lost_in_hooks(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    host: PluginHost,
    got: list[tuple[str, TaskFinished, Store]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A poll delivered again after its worker was lost calls the plugins again.

    Also if it was lost once the attempt was counted, before any hook ran.
    """
    with monkeypatch.context() as patch:
        patch.setattr(source, "deliver", lose_worker_in_hooks)
        with pytest.raises(SystemExit):
            run()
    assert not got
    lost_mid_run(tasks)
    redeliver()
    assert len(events(got)) == 1
    redeliver()
    assert len(events(got)) == 1


def test_attempts_limited(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    host: PluginHost,
    got: list[tuple[str, TaskFinished, Store]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hook that costs each worker (e.g., out of memory) isn't called forever."""
    with monkeypatch.context() as patch:
        patch.setattr(source, "deliver", lose_worker_in_hooks)
        with pytest.raises(SystemExit):
            run()
        for _ in range(source.MAX_ATTEMPTS - 1):
            lost_mid_run(tasks)
            with pytest.raises(SystemExit):
                redeliver()
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["tracking"]["finished_attempts"] == source.MAX_ATTEMPTS
    assert "finished_notified" not in document["tracking"]
    lost_mid_run(tasks)
    redeliver()
    assert not got


def test_stale_poll_not_stored(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    host: PluginHost,
    got: list[tuple[str, TaskFinished, Store]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale poll that stored no final state tells the plugins nothing.

    The poll that took over the tracking does, once it stored the state.
    """

    def taken_over(**kwargs: Any) -> None:
        """Fail to store the task, while another poll takes over."""
        tasks.update_one(
            {"worker_id": ARGS["worker_id"]}, {"$set": {"tracking.claim": "other"}}
        )
        raise ValueError("not stored")

    monkeypatch.setattr("pro_tes.tasks.track_task_progress._store_final", taken_over)
    with pytest.raises(ValueError, match="not stored"):
        run()
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert document["task"]["state"] != "COMPLETE"
    assert not got


def test_task_without_logs(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    host: PluginHost,
    got: list[tuple[str, TaskFinished, Store]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Plugins are told of tasks without logs too (e.g., canceled before they ran).

    Their state is stored, though the poll fails, and isn't retried.
    """

    def get_task(self: FakeClient, task_id: str, view: str = "BASIC") -> tes.Task:
        """Get a canceled task without logs."""
        return tes.Task(id=task_id, state="CANCELED", logs=None)

    monkeypatch.setattr(client_class, "get_task", get_task)
    with pytest.raises(ValueError, match="Task has no logs"):
        run()
    (event,) = events(got)
    assert event.state == "CANCELED"
    assert event.run_seconds is None


def test_not_told_before_retry(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    host: PluginHost,
    got: list[tuple[str, TaskFinished, Store]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If storing the task fails because of MongoDB, the retry tells the plugins."""
    tracking = "pro_tes.tasks.track_task_progress"
    with monkeypatch.context() as patch:
        patch.setattr(
            f"{tracking}._store_final", Mock(side_effect=OperationFailure("failed"))
        )
        with pytest.raises(OperationFailure):
            track_task_progress._poll({**ARGS, "poll": None, "previous": None})
    assert not got
    run()
    assert len(events(got)) == 1


def test_timeout_from_config(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The calls get the timeout of `custom.task_events`."""
    monkeypatch.setattr(get_custom_config(CustomConfig).task_events, "timeout", 2.0)
    deliver = Mock(return_value=1)
    monkeypatch.setattr(source, "deliver", deliver)
    run()
    assert deliver.call_args.args[2] == 2.0
