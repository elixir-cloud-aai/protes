"""Tests of the source of finished stages: the task tracking."""

from collections.abc import Iterator
from datetime import timedelta
import json
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import bson
from celery.exceptions import Retry
from foca import get_collection, get_custom_config
from foca.plugins import ForwardSnapshot, PluginHost, Rejected
from foca.plugins.config import PluginsConfig
from foca.plugins.loader import LoadedPlugin
from foca_plugins.tes.data.placement import (
    Placement,
    PlacementConfig,
    owner_segment,
)
import mongomock
from pymongo.collection import Collection
from pymongo.errors import AutoReconnect, OperationFailure
import pytest
import requests
import tes

from pro_tes.accounting import Accounting
from pro_tes.config_models import CustomConfig
from pro_tes.events import source as event_source
from pro_tes.gateway import GATEWAY
from pro_tes.stages import FIRST, StageFinished, history, hooks, source
from pro_tes.tasks import track_task_progress as tracking
from pro_tes.utils.db import DbDocumentConnector
from tests.conftest import DB
from tests.events.test_delivery import GOT, Recorder, WithoutHook, make_host
from tests.stages.test_stage_event import ANSWERS, CALLS, Stager
from tests.tasks.test_track_task_progress import (
    ARGS,
    START,
    FakeClient,
    redelivered,
    run,
    track,
)

TASK_ID = f"TASK-{ARGS['worker_id']}"
TRACKING = tracking.__name__
HASH_LINE = "TESCACHE1 n0nce in=abc stop=0\n"
# Identity tags that the first stage was sent with
IDENTITY = {"submitter.iss": "https://issuer.example.org", "submitter.sub": "alice"}
# Task of the next stage, with a gateway tag, a forged identity tag and
# credentials in a URL, which proTES removes
NEXT_TASK: dict[str, Any] = {
    "executors": [{"image": "alpine", "command": ["echo", "hi"]}],
    "inputs": [{"url": "https://user:secret@data.example.org/in", "path": "/in"}],
    "tags": {"project": "x", "gateway.backend": "evil", **dict.fromkeys(IDENTITY, "x")},
}
NEXT = {"next_stage": {"name": "normal", "task": NEXT_TASK}}
ISSUER = "https://issuer.example.org"


def snapshot(*plugins: str) -> str:
    """Get a stored snapshot of the `forward` phase of a task of `alice`.

    Args:
        *plugins: Plugins of the task's pipeline, one per step.

    Returns:
        The snapshot, as JSON text.
    """
    return json.dumps(
        {
            "version": 1,
            "request_id": "request-1",
            "task_id": TASK_ID,
            "method": "POST",
            "path": "/ga4gh/tes/v1/tasks",
            "via": None,
            "pipeline": {
                "source": "default",
                "preset": None,
                "steps": [
                    {
                        "id": f"step-{i}",
                        "origin": "pipeline",
                        "alternatives": [{"plugin": plugin, "params": {}}],
                        "timeout": 5,
                        "on_failure": "fail",
                    }
                    for i, plugin in enumerate(plugins)
                ],
            },
            "principal": {
                "subject": "alice",
                "subject_type": "user",
                "acting_for": None,
                "issuer": ISSUER,
                "groups": [],
            },
            "states": {},
        }
    )


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> Iterator[PluginHost]:
    """Plugin host of the worker, with a plugin with the hook and one without."""
    plugin_host = make_host({"a.stager": Stager, "none": WithoutHook})
    classes = {key: loaded.cls for key, loaded in plugin_host.plugins.items()}
    monkeypatch.setattr(source, "get_host", lambda: plugin_host)
    monkeypatch.setattr(hooks, "plugin_classes", lambda: (None, classes))
    yield plugin_host
    plugin_host.close()


@pytest.fixture
def forwarded(
    monkeypatch: pytest.MonkeyPatch, client_class: type[FakeClient]
) -> SimpleNamespace:
    """Requests that send stages to the fake backend, and how it answers.

    The backend accepts the next stage as `remote-2`, and serves it with the
    states `states` (`QUEUED`, `RUNNING`, `COMPLETE` by default); `error` is
    raised instead, if set; `during` is called while sending, if set.
    """
    sent = SimpleNamespace(
        requests=[], states=["QUEUED", "RUNNING", "COMPLETE"], error=None, during=None
    )

    def forward(self: FakeClient, outbound: Any, task: tes.Task, **kwargs: Any) -> Any:
        """Record the request, and serve the next stage."""
        sent.requests.append((outbound, task))
        if sent.during is not None:
            sent.during()
        if sent.error is not None:
            raise sent.error
        client_class.states = list(sent.states)
        return f"remote-{len(sent.requests) + 1}", None

    monkeypatch.setattr(client_class, "forward", forward, raising=False)
    return sent


def staged(
    tasks: Collection[dict[str, Any]], plugins: dict[str, str] | None = None
) -> None:
    """Make the stored task one with stages, of `alice`, run by `a.stager`.

    Args:
        tasks: Database collection of the tasks.
        plugins: Plugin identifiers of the provenance, by build key; the
            snapshot of the `forward` phase has a step for each.
    """
    plugins = {"sha256:1": "a.stager"} if plugins is None else plugins
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {
            "$set": {
                "user_id": "alice",
                "tes_endpoint": {
                    "host": ARGS["remote_host"],
                    "base_path": ARGS["remote_base_path"],
                    "task_id": ARGS["remote_task_id"],
                    "tes_version": "1.1",
                },
                "task.executors": [{"image": "alpine", "command": ["true"]}],
                "provenance": {"plugins": plugins},
                "stages": {
                    "number": 0,
                    "name": FIRST,
                    "identity": IDENTITY,
                    "forward": snapshot(*plugins.values()),
                },
            }
        },
    )


def stored(tasks: Collection[dict[str, Any]]) -> dict[str, Any]:
    """Get the stored task.

    Args:
        tasks: Database collection of the tasks.

    Returns:
        Its document.
    """
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    return document


def events() -> list[StageFinished]:
    """Get the events that the plugin `a.stager` got, in order.

    Returns:
        The events.
    """
    return [event for plugin_id, event, _ in CALLS if plugin_id == "a.stager"]


def hash_logs(client_class: type[FakeClient]) -> None:
    """Serve the view `FULL` with the hash step's log and the user's.

    Args:
        client_class: Fake TES client.
    """
    client_class.full_logs = {
        "logs": [
            tes.ExecutorLog(stdout=HASH_LINE, exit_code=0),
            tes.ExecutorLog(stdout="user\n", exit_code=0),
        ]
    }


def test_finish_unchanged(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
) -> None:
    """Without an answer, the task finishes as its backend reports it.

    The plugin sees the owner's task (without identifier, state and logs),
    and the backend's finished task in the view `FULL`, logs included.
    """
    staged(tasks)
    hash_logs(client_class)
    track(scheduled)
    (event,) = events()
    assert (event.task_id, event.user_id, event.stage, event.number) == (
        TASK_ID,
        "alice",
        FIRST,
        0,
    )
    assert event.full
    assert event.plugins == ("a.stager",)
    assert set(event.task) == {"executors"}
    assert event.remote["logs"][0]["logs"][0]["stdout"] == HASH_LINE
    document = stored(tasks)
    assert document["task"]["state"] == "COMPLETE"
    assert len(document["task"]["logs"][0]["logs"]) == 2


def test_keep_executor_logs(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
) -> None:
    """The owner sees only the executor logs that the plugin keeps."""
    staged(tasks)
    hash_logs(client_class)
    ANSWERS["a.stager"] = {"keep_executor_logs": [[1]]}
    track(scheduled)
    (log,) = stored(tasks)["task"]["logs"][0]["logs"]
    assert log["stdout"] == "user\n"
    assert stored(tasks)["task"]["state"] == "COMPLETE"


def test_invalid_keep_ignored(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
) -> None:
    """An edit that would add logs is no answer: the owner sees no executor logs."""
    staged(tasks)
    hash_logs(client_class)
    ANSWERS["a.stager"] = {"keep_executor_logs": [[0, 1, 2]]}
    track(scheduled)
    task = stored(tasks)["task"]
    assert task["state"] == "COMPLETE"
    assert task["logs"][0]["logs"] == []


def test_not_asked_without_stages(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
) -> None:
    """Tasks created without stages aren't seen."""
    track(scheduled)
    assert not CALLS
    assert stored(tasks)["task"]["state"] == "COMPLETE"


def test_not_asked_without_plugin(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
) -> None:
    """Tasks for which no plugin with the hook ran aren't seen.

    Their logs are shown, also if a plugin without the hook isn't loaded now.
    """
    staged(tasks, plugins={"sha256:2": "none", "sha256:3": "gone"})
    tasks.update_one({}, {"$set": {"stages.plugins": ["a.stager"]}})
    hash_logs(client_class)
    track(scheduled)
    assert not CALLS
    task = stored(tasks)["task"]
    assert task["state"] == "COMPLETE"
    assert len(task["logs"][0]["logs"]) == 2


def test_plugins_not_loaded(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """If the plugins can't be loaded, the task finishes without executor logs."""

    def fail() -> Any:
        raise RuntimeError("no GeoIP database")

    monkeypatch.setattr(source, "get_host", fail)
    staged(tasks)
    hash_logs(client_class)
    track(scheduled)
    task = stored(tasks)["task"]
    assert task["state"] == "COMPLETE"
    assert task["logs"][0]["logs"] == []
    assert "Plugins not loaded" in caplog.text
    assert "Executor logs not shown to the owner" in caplog.text


def test_next_stage(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plugin starts another stage at the same backend, tracked to its end.

    The task is relayed as the first was (without gateway tags, forged
    identity tags and URL credentials), with the first stage's identity tags.
    The owner sees `RUNNING` while the next stage is queued; the plugin sees
    each stage; earlier stages are kept in the history and the provenance.
    """
    staged(tasks)
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]}, {"$set": {"provenance.builds": {}}}
    )
    client_class.states = ["RUNNING", "EXECUTOR_ERROR"]
    ANSWERS["a.stager"] = NEXT
    states: list[str] = []

    def answer(self: Stager, event: StageFinished, store: Any) -> Any:
        """Answer the first stage only, and record the stored state."""
        CALLS.append((self.id, event, store))
        states.append(stored(tasks)["task"]["state"])
        return NEXT if event.number == 0 else None

    monkeypatch.setattr(Stager, "on_stage_finished", answer)
    client_class.on_full = None
    track(scheduled)
    ((outbound, task),) = forwarded.requests
    assert (outbound.method, outbound.path) == ("POST", "/ga4gh/tes/v1/tasks")
    assert outbound.backend == client_class.clients[0].backend
    assert task.tags == {"project": "x", **IDENTITY}
    assert task.inputs[0].url == "https://data.example.org/in"
    assert [(event.stage, event.number) for event in events()] == [
        (FIRST, 0),
        ("normal", 1),
    ]
    assert events()[1].remote["id"] == "remote-2"
    assert states == ["RUNNING", "RUNNING"]
    document = stored(tasks)
    assert document["task"]["state"] == "COMPLETE"
    assert document["tes_endpoint"]["task_id"] == "remote-2"
    assert document["stages"]["number"] == 1
    assert document["stages"]["name"] == "normal"
    assert "sending" not in document["stages"]
    (history,) = document["stages"]["history"]
    assert (history["name"], history["remote_task_id"], history["state"]) == (
        FIRST,
        "remote-1",
        "EXECUTOR_ERROR",
    )
    assert document["provenance"]["stages"] == [
        {"name": "normal", "number": 1, "remote_task_id": "remote-2"}
    ]
    assert client_class.requested[-1] == "remote-2"


def test_later_stage_shown_running(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
) -> None:
    """The owner never sees a later stage queued or initializing."""
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    forwarded.states = ["QUEUED", "INITIALIZING", "QUEUED"]
    run()
    assert stored(tasks)["task"]["state"] == "RUNNING"
    for _ in range(3):
        call = scheduled.pop(0)
        run(**call["kwargs"])
        assert stored(tasks)["task"]["state"] == "RUNNING"
    assert stored(tasks)["tracking"]["state"] == "QUEUED"


def test_max_stages(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No stage beyond `max_stages`: the task finishes as the last one did."""
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    track(scheduled)
    assert len(forwarded.requests) == 1
    assert len(events()) == 2
    assert stored(tasks)["task"]["state"] == "COMPLETE"
    assert "at most 2 stages per task" in caplog.text


def test_unrelayable_stage(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
) -> None:
    """A next stage that can't be relayed is ignored: the task finishes."""
    staged(tasks)
    ANSWERS["a.stager"] = {
        "next_stage": {"name": "normal", "task": {"inputs": [{"url": "http://["}]}}
    }
    track(scheduled)
    assert not forwarded.requests
    assert stored(tasks)["task"]["state"] == "COMPLETE"


# Settings of the data placement plugin: the logical work dir and two Nodes
PLACEMENT = {
    "prefix": "s3://work/",
    "nodes": {
        "node-a": {"prefix": "s3://node-a-work/"},
        "node-b": {"prefix": "s3://node-b-work/"},
    },
    "default_node": "node-b",
}
# Provenance of a task for which the stager and the placement plugin ran
PLACEMENT_RAN = {"sha256:1": "a.stager", "sha256:2": "tes.data.placement"}


@pytest.fixture
def placement_host(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[PluginHost]:
    """Plugin host of the worker with a stager and the data placement plugin.

    The plugin has the settings `PLACEMENT`, updated by those of an indirect
    parameter, if any.
    """
    settings = {**PLACEMENT, **getattr(request, "param", {})}
    conf = PluginsConfig.model_validate(
        {
            "available": {"a.stager": {}, "tes.data.placement": {}},
            "pipeline": [{"id": "step", "plugin": "a.stager"}],
        }
    )
    plugins: dict[str, tuple[type[Any], Any]] = {
        "a.stager": (Stager, Stager.Config()),
        "tes.data.placement": (Placement, PlacementConfig.model_validate(settings)),
    }
    loaded = {
        plugin_id: LoadedPlugin(
            id=plugin_id,
            cls=cls,
            instance=cls(plugin_id, config),
            distribution=None,
            version=None,
            entry_point=f"tests:{cls.__name__}",
            record_digest=None,
            available=conf.available[plugin_id],
        )
        for plugin_id, (cls, config) in plugins.items()
    }
    plugin_host = PluginHost(
        conf, api="tes", plugins=loaded, validate_outbound=GATEWAY.validate_outbound
    )
    classes = {key: loaded.cls for key, loaded in plugin_host.plugins.items()}
    monkeypatch.setattr(source, "get_host", lambda: plugin_host)
    monkeypatch.setattr(hooks, "plugin_classes", lambda: (None, classes))
    yield plugin_host
    plugin_host.close()


def files(name: str, url: str) -> dict[str, Any]:
    """Get a next stage with an input or output.

    Args:
        name: `inputs` or `outputs`.
        url: URL of the file.

    Returns:
        The plugin's answer.
    """
    task = {**NEXT_TASK, "inputs": [], name: [{"url": url, "path": "/file"}]}
    return {"next_stage": {"name": "normal", "task": task}}


@pytest.mark.parametrize(
    ("name", "url", "path"),
    [
        ("inputs", "s3://work/run1/a.bam", "s3://node-b-work/{owner}/run1/a.bam"),
        (
            "inputs",
            "s3://key:secret@node-a-work/run1/a.bam",
            "s3://node-a-work/{owner}/run1/a.bam",
        ),
        (
            "outputs",
            "s3://node-a-work/run1/b.bam",
            "s3://node-a-work/{owner}/run1/b.bam",
        ),
        ("outputs", "s3://results/run1/b.bam", "s3://results/run1/b.bam"),
    ],
)
def test_next_stage_placed(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    placement_host: PluginHost,
    forwarded: SimpleNamespace,
    name: str,
    url: str,
    path: str,
) -> None:
    """The data placement plugin maps the URLs of a next stage (#617, #632).

    Logical inputs to a Node's storage, and URLs there into the directory of
    the task's owner, as in the first stage.
    """
    staged(tasks, plugins=PLACEMENT_RAN)
    ANSWERS["a.stager"] = files(name, url)
    track(scheduled)
    ((_, task),) = forwarded.requests
    (file,) = getattr(task, name)
    assert file.url == path.format(owner=owner_segment((ISSUER, "user", "alice", "")))
    assert stored(tasks)["task"]["state"] == "COMPLETE"


@pytest.mark.parametrize(
    ("placement_host", "path"),
    [
        ({}, "s3://node-a-work/{owner}/{owner}/run1/a.bam"),
        ({"owner_qualified_urls": True}, "s3://node-a-work/{owner}/run1/a.bam"),
    ],
    indirect=["placement_host"],
)
def test_next_stage_with_mapped_url(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    placement_host: PluginHost,
    forwarded: SimpleNamespace,
    path: str,
) -> None:
    """URLs that the plugin mapped before are kept only if it is set so."""
    owner = owner_segment((ISSUER, "user", "alice", ""))
    staged(tasks, plugins=PLACEMENT_RAN)
    ANSWERS["a.stager"] = files("inputs", f"s3://node-a-work/{owner}/run1/a.bam")
    track(scheduled)
    ((_, task),) = forwarded.requests
    assert task.inputs[0].url == path.format(owner=owner)


@pytest.mark.parametrize(
    ("name", "url"),
    [
        # outputs in the logical work dir, unsafe paths, other spellings
        ("outputs", "s3://work/run1/b.bam"),
        ("inputs", "s3://work/run1/../../x"),
        ("inputs", "s3://node-a-work/run1/../../x"),
        ("inputs", "s3:///node-a-work/run1/a.bam"),
    ],
)
def test_next_stage_rejected_by_placement(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    placement_host: PluginHost,
    forwarded: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
    name: str,
    url: str,
) -> None:
    """A next stage that the data placement plugin rejects isn't sent.

    The task's system logs say so; neither they nor the logs of the worker
    name the URL.
    """
    staged(tasks, plugins=PLACEMENT_RAN)
    ANSWERS["a.stager"] = files(name, url)
    track(scheduled)
    assert not forwarded.requests
    task = stored(tasks)["task"]
    assert task["state"] == "COMPLETE"
    assert "stage 'normal' was not started" in task["logs"][-1]["system_logs"][-1]
    assert "rejected in step 'step-1' with status 4" in caplog.text
    assert "run1" not in caplog.text


class Forwarder(Stager):
    """A stager whose `forward` phase calls `during`."""

    during: Any = None

    def on_forward(self, outbound: Any, ctx: Any) -> None:
        """Call `during`, once."""
        during, type(self).during = type(self).during, None
        if during is not None:
            during()


@pytest.fixture
def forwarder(
    host: PluginHost, monkeypatch: pytest.MonkeyPatch
) -> Iterator[type[Forwarder]]:
    """The plugin `a.stager` of the worker, with a hook of the `forward` phase."""
    plugin_host = make_host({"a.stager": Forwarder})
    monkeypatch.setattr(source, "get_host", lambda: plugin_host)
    monkeypatch.setattr(Forwarder, "during", None)
    yield Forwarder
    plugin_host.close()


def test_takeover_in_forward_phase(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    forwarder: type[Forwarder],
    forwarded: SimpleNamespace,
) -> None:
    """Of two workers with the same finished stage, one sends the next stage.

    The poll is delivered again while the `forward` phase runs in the first
    worker; the second one runs the phase, too, and sends the stage. The
    first then changes nothing.
    """
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    after: list[dict[str, Any]] = []

    def during() -> None:
        """Run the poll in another worker."""
        redelivered()
        after.append(stored(tasks))

    forwarder.during = during
    run()
    assert len(forwarded.requests) == 1
    assert after[0]["tes_endpoint"]["task_id"] == "remote-2"
    assert stored(tasks) == after[0]
    while scheduled:
        run(**scheduled.pop(0)["kwargs"])
    assert stored(tasks)["task"]["state"] == "COMPLETE"
    assert stored(tasks)["tes_endpoint"]["task_id"] == "remote-2"


def test_other_worker_finishes_in_forward_phase(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    forwarder: type[Forwarder],
    forwarded: SimpleNamespace,
) -> None:
    """No stage is sent if another worker finished the task meanwhile.

    There, the phase rejects the stage.
    """
    staged(tasks)
    ANSWERS["a.stager"] = NEXT

    def reject() -> None:
        """Reject the stage in the other worker."""
        raise Rejected("no")

    def during() -> None:
        """Run the poll in another worker."""
        forwarder.during = reject
        redelivered()

    forwarder.during = during
    run()
    assert not forwarded.requests
    assert not scheduled
    document = stored(tasks)
    assert document["task"]["state"] == "COMPLETE"
    assert "forward" not in document["stages"]


def test_cancel_in_forward_phase(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    forwarder: type[Forwarder],
    forwarded: SimpleNamespace,
) -> None:
    """A task canceled while the phase runs gets no further stage."""
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    forwarder.during = lambda: tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {"$set": {"tracking.cancel_requested": time.time()}},
    )
    track(scheduled)
    assert not forwarded.requests
    assert stored(tasks)["task"]["state"] == "CANCELED"


def test_cancel_in_rejecting_forward_phase(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    forwarder: type[Forwarder],
    forwarded: SimpleNamespace,
) -> None:
    """A cancel while the phase runs counts also if the phase then rejects."""
    staged(tasks)
    ANSWERS["a.stager"] = NEXT

    def during() -> None:
        """Request the cancel, then reject the stage."""
        tasks.update_one(
            {"worker_id": ARGS["worker_id"]},
            {"$set": {"tracking.cancel_requested": time.time()}},
        )
        raise Rejected("no")

    forwarder.during = during
    track(scheduled)
    assert not forwarded.requests
    assert stored(tasks)["task"]["state"] == "CANCELED"


def test_cancel_before_task_marked(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    forwarder: type[Forwarder],
    forwarded: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancel counts until the task is marked as finishing (#635).

    Here, it is requested after the rejected stage was found not canceled.
    """
    staged(tasks)
    ANSWERS["a.stager"] = NEXT

    def reject() -> None:
        """Reject the stage."""
        raise Rejected("no")

    finishing = source._finishing

    def cancel_first(*args: Any, **kwargs: Any) -> bool:
        """Request the cancel right before the task is marked."""
        tasks.update_one(
            {"worker_id": ARGS["worker_id"]},
            {"$set": {"tracking.cancel_requested": 1.0}},
        )
        return finishing(*args, **kwargs)

    monkeypatch.setattr(source, "_finishing", cancel_first)
    forwarder.during = reject
    track(scheduled)
    assert not forwarded.requests
    document = stored(tasks)
    assert document["task"]["state"] == "CANCELED"
    assert "not started" not in str(document["task"]["logs"])
    assert "forward" not in document["stages"]


def test_no_stage_sent_after_tracking_ended(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    forwarder: type[Forwarder],
    forwarded: SimpleNamespace,
) -> None:
    """No stage is sent if proTES gave the task up while the phase ran."""
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    after: list[dict[str, Any]] = []

    def during() -> None:
        """End the tracking (e.g., as the task's time is up)."""
        assert tracking._end_tracking(
            collection=tasks, query={"worker_id": ARGS["worker_id"]}, message="why"
        )
        after.append(stored(tasks))

    forwarder.during = during
    track(scheduled)
    assert not forwarded.requests
    assert stored(tasks) == after[0]


@pytest.mark.parametrize("reduced", [0, 1, 2])
@pytest.mark.parametrize(
    ("limit", "logs"),
    [(1_000_000, True), (0, True), (4, True), (1_000_000, False), (1_000_000, None)],
)
def test_note_kept_whatever_the_limit(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    forwarder: type[Forwarder],
    forwarded: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    limit: int,
    logs: bool | None,
    reduced: int,
) -> None:
    """A note of proTES is kept whole, whatever is kept of the backend's logs.

    Also if MongoDB refuses the task with them, or the backend has none.
    """
    post_task = get_custom_config(CustomConfig).controllers.post_task
    monkeypatch.setattr(post_task, "max_log_size", limit)
    client_class.full_logs = {"system_logs": ["node failed"]}
    if not logs:

        def get_task(self: FakeClient, task_id: str, view: str = "BASIC") -> tes.Task:
            """Get a finished task without task logs."""
            return tes.Task(
                id=task_id, state="COMPLETE", logs=logs if logs is None else []
            )

        monkeypatch.setattr(client_class, "get_task", get_task)

    def reject() -> None:
        """Reject the stage."""
        raise Rejected("no")

    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    forwarder.during = reject
    refused = [OperationFailure("too large", code=10334)] * reduced
    update_if = DbDocumentConnector.update_if

    def refuse(self: DbDocumentConnector, *args: Any) -> bool:
        """Refuse the first tries to store the task, as too large."""
        if refused:
            raise refused.pop()
        return update_if(self, *args)

    monkeypatch.setattr(DbDocumentConnector, "update_if", refuse)
    track(scheduled)
    task = stored(tasks)["task"]
    assert task["state"] == "COMPLETE"
    *others, note = task["logs"][-1]["system_logs"]
    assert "stage 'normal' was not started" in note
    assert note.endswith("may be incomplete")
    if limit == 1_000_000 and logs and not reduced:
        assert others == ["node failed"]
    elif limit != 4 or reduced:
        assert not others


def snapshot_run() -> Any:
    """Get a pipeline run that only has a snapshot.

    Returns:
        The run.
    """
    text = snapshot("a.stager")
    return SimpleNamespace(
        forward_snapshot=lambda: ForwardSnapshot.model_validate_json(text)
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"stages.finishing": ARGS["remote_task_id"]},
        {"tracking.poll": "ended"},
        {"task.state": "COMPLETE"},
        {"task.state": "CANCELED"},
    ],
)
def test_no_snapshot_once_finished(
    tasks: Collection[dict[str, Any]], fields: dict[str, Any]
) -> None:
    """A task that finished while it was created gets no snapshot anymore."""
    staged(tasks)
    query = {"worker_id": ARGS["worker_id"]}
    tasks.update_one(query, {"$set": fields, "$unset": {"stages.forward": ""}})
    source.store_snapshot(tasks, ARGS["worker_id"], TASK_ID, snapshot_run())
    assert "forward" not in stored(tasks)["stages"]


@pytest.mark.parametrize(
    "fields",
    [
        {"task.state": "UNKNOWN"},
        # its creation seemed cut off; the polls recover it
        {"task.state": "SYSTEM_ERROR", "tracking.finished_at": 1.0},
    ],
)
def test_snapshot_stored_while_tracked(
    tasks: Collection[dict[str, Any]], fields: dict[str, Any]
) -> None:
    """A task that is still tracked gets its snapshot."""
    staged(tasks)
    query = {"worker_id": ARGS["worker_id"]}
    tasks.update_one(query, {"$set": fields, "$unset": {"stages.forward": ""}})
    source.store_snapshot(tasks, ARGS["worker_id"], TASK_ID, snapshot_run())
    assert "forward" in stored(tasks)["stages"]


@pytest.mark.parametrize("failing", ["_move_usage", "store_usage", "notify_finished"])
@pytest.mark.parametrize("rerun", [run, redelivered])
@pytest.mark.parametrize("canceled", [False, True])
def test_end_kept_by_later_runs(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    forwarder: type[Forwarder],
    forwarded: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
    rerun: Any,
    canceled: bool,
) -> None:
    """If the run that decided the end of the task fails, the next one stores it.

    The note isn't lost, and a cancel requested after the decision doesn't
    change it (one before does, whatever the plugin answers now).
    """
    monkeypatch.setattr(get_custom_config(CustomConfig).accounting, "enabled", True)
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    query = {"worker_id": ARGS["worker_id"]}
    cancel = {"$set": {"tracking.cancel_requested": 1.0}}

    def reject() -> None:
        """Reject the stage, canceled meanwhile or not."""
        if canceled:
            tasks.update_one(query, cancel)
        raise Rejected("no")

    def fail(*args: Any, **kwargs: Any) -> None:
        """Lose the connection to MongoDB (retried), or the worker."""
        raise AutoReconnect("stepped down") if rerun is run else KeyboardInterrupt

    forwarder.during = reject
    with monkeypatch.context() as patch:
        patch.setattr(f"{TRACKING}.{failing}", fail)
        with pytest.raises((AutoReconnect, Retry, KeyboardInterrupt)):
            run()
    if canceled:
        ANSWERS.pop("a.stager")
    else:
        tasks.update_one(query, cancel)
    rerun()
    task = stored(tasks)["task"]
    notes = [text for log in task["logs"] for text in log.get("system_logs") or []]
    assert task["state"] == ("CANCELED" if canceled else "COMPLETE")
    assert ["not started" in note for note in notes] == [True] * (not canceled)
    assert not forwarded.requests


def test_same_end_by_two_runs(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    forwarder: type[Forwarder],
    forwarded: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two runs store the same end, also with a cancel between them."""
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    states: list[str] = []
    store_end = tracking._store_end

    def reject() -> None:
        """Reject the stage."""
        raise Rejected("no")

    def store_late(*args: Any, **kwargs: Any) -> bool:
        """Store the end; then another run finishes the task, after a cancel."""
        monkeypatch.setattr(tracking, "_store_end", store_end)
        matched = store_end(*args, **kwargs)
        tasks.update_one(
            {"worker_id": ARGS["worker_id"]},
            {"$set": {"tracking.cancel_requested": 1.0}},
        )
        redelivered()
        states.append(stored(tasks)["task"]["state"])
        return matched

    monkeypatch.setattr(tracking, "_store_end", store_late)
    forwarder.during = reject
    run()
    assert [*states, stored(tasks)["task"]["state"]] == ["COMPLETE"] * 2


def test_note_without_stored_logs(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    forwarder: type[Forwarder],
    forwarded: SimpleNamespace,
) -> None:
    """The note is also stored for a task that has no task logs."""
    staged(tasks)
    ANSWERS["a.stager"] = NEXT

    def reject() -> None:
        """Reject the stage."""
        raise Rejected("no")

    forwarder.during = reject
    tasks.update_one({"worker_id": ARGS["worker_id"]}, {"$unset": {"task.logs": ""}})
    track(scheduled)
    task = stored(tasks)["task"]
    assert task["state"] == "COMPLETE"
    assert "not started" in task["logs"][-1]["system_logs"][-1]


def test_cancel_with_max_stages(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
) -> None:
    """A canceled task that a plugin wants to go on ends as `CANCELED`.

    Also if it has as many stages as it may have.
    """
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {"$set": {"stages.number": 1, "tracking.cancel_requested": 1.0}},
    )
    track(scheduled)
    assert not forwarded.requests
    assert stored(tasks)["task"]["state"] == "CANCELED"


@pytest.mark.parametrize(
    ("error", "logged"),
    [
        (requests.exceptions.InvalidHeader("value: alice-data"), "InvalidHeader"),
        (RuntimeError("alice-data"), "RuntimeError"),
        (requests.ConnectionError("refused"), "ConnectionError: refused"),
    ],
)
def test_send_error_without_data_of_plugin(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    logged: str,
) -> None:
    """Errors of sending a stage don't quote its request (e.g., its headers)."""
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    forwarded.error = error
    track(scheduled)
    assert stored(tasks)["task"]["state"] == "SYSTEM_ERROR"
    assert f"Stage 'normal' not sent: {logged}" in caplog.text
    assert "alice-data" not in caplog.text


@pytest.mark.parametrize("failing", ["_move_usage", "store_usage", "notify_finished"])
@pytest.mark.parametrize("late", [False, True])
def test_hidden_logs_stay_hidden(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
    late: bool,
) -> None:
    """The logs stored with the end of a task aren't stored again.

    Also if the backend serves others then, or proTES ended the tracking
    meanwhile. The plugin isn't asked again.
    """
    monkeypatch.setattr(get_custom_config(CustomConfig).accounting, "enabled", True)
    staged(tasks)
    hash_logs(client_class)
    ANSWERS["a.stager"] = {"keep_executor_logs": [[1]]}
    with monkeypatch.context() as patch:
        patch.setattr(f"{TRACKING}.{failing}", lose_mongodb)
        with pytest.raises((AutoReconnect, Retry)):
            run()
    ANSWERS.pop("a.stager")
    client_class.full_logs = {
        "logs": [tes.ExecutorLog(stdout=text) for text in ("more\n", HASH_LINE)]
    }
    if late:
        # by a run that claimed the tracking before
        finished = source.finished

        def end_first(**kwargs: Any) -> source.Outcome:
            """End the tracking, then see what follows the stage."""
            tasks.update_one(
                {"worker_id": ARGS["worker_id"]}, {"$set": {"tracking.poll": "ended"}}
            )
            return finished(**kwargs)

        monkeypatch.setattr(source, "finished", end_first)
    run()
    task = stored(tasks)["task"]
    assert task["state"] == "COMPLETE"
    assert [log["stdout"] for log in task["logs"][0]["logs"]] == ["user\n"]
    assert len(events()) == 1


def lose_mongodb(*args: Any, **kwargs: Any) -> None:
    """Lose the connection to MongoDB."""
    raise AutoReconnect("stepped down")


def lose_worker(*args: Any, **kwargs: Any) -> None:
    """Lose the worker."""
    raise KeyboardInterrupt


# How a run of a poll sees a finished stage: in the view `FULL`, without it (the
# request failed, or the poll is delivered again), or in the view `FULL` when the
# plugin can't answer
VIEWS = ["full", "no-full", "redelivered", "error", "timeout", "not-loaded"]
ANSWERED = VIEWS[:3]
# Where a first run fails: before or after the end is stored (then MongoDB doesn't
# answer), when the usage record is moved, or when the plugins are told
FAILING = ["before-end", "after-end", "store_usage", "notify_finished"]


@pytest.fixture
def two_logs(
    client_class: type[FakeClient], monkeypatch: pytest.MonkeyPatch
) -> type[FakeClient]:
    """Serve two executor logs in all views, one to hide (exit code 10)."""
    times = {"start_time": START, "end_time": START + timedelta(hours=1)}
    client_class.full_logs = {
        "logs": [
            tes.ExecutorLog(stdout=HASH_LINE, exit_code=10),
            tes.ExecutorLog(stdout="user\n", exit_code=20),
        ],
        **times,
    }
    client_class.basic_logs = times
    get_task = client_class.get_task

    def get_with_logs(self: FakeClient, task_id: str, view: str = "BASIC") -> tes.Task:
        """Get the finished task, without texts of executor logs unless `FULL`."""
        task = get_task(self, task_id, view)
        if view != "FULL":
            (log,) = task.logs
            log.logs = [tes.ExecutorLog(exit_code=code) for code in (10, 20)]
        return task

    monkeypatch.setattr(client_class, "get_task", get_with_logs)
    return client_class


def poll(patch: pytest.MonkeyPatch, view: str) -> None:
    """Run the poll, which sees the finished stage as `view` says.

    Args:
        patch: Patches that end with the run.
        view: One of `VIEWS`.
    """

    def error(*args: Any) -> Any:
        """Fail to answer."""
        raise TimeoutError if view == "timeout" else RuntimeError("bug")

    if view == "no-full":
        patch.setattr(FakeClient, "full_error", requests.ConnectionError("x"))
    elif view in ("error", "timeout"):
        patch.setattr(Stager, "on_stage_finished", error)
    elif view == "not-loaded":
        patch.setattr(source, "get_host", lambda: SimpleNamespace(plugins={}))
    (redelivered if view == "redelivered" else run)()


def failing_poll(monkeypatch: pytest.MonkeyPatch, view: str, failing: str) -> None:
    """Run the poll, which loses MongoDB.

    Args:
        monkeypatch: Pytest's fixture.
        view: One of `VIEWS`.
        failing: One of `FAILING`.
    """
    if view == "redelivered":
        # a run before it was lost before it decided anything
        with monkeypatch.context() as patch:
            patch.setattr(tracking, "_full_task", lose_worker)
            with pytest.raises(KeyboardInterrupt):
                run()
    store_end = tracking._store_end

    def store_and_lose(*args: Any, **kwargs: Any) -> None:
        """Store the end, but lose MongoDB before its answer."""
        assert store_end(*args, **kwargs)
        lose_mongodb()

    with monkeypatch.context() as patch:
        if failing == "after-end":
            patch.setattr(tracking, "_store_end", store_and_lose)
        else:
            name = "_store_end" if failing == "before-end" else failing
            patch.setattr(tracking, name, lose_mongodb)
        with pytest.raises((AutoReconnect, Retry)):
            poll(patch, view)


def shown(tasks: Collection[dict[str, Any]]) -> list[int]:
    """Get the exit codes of the executor logs that the owner sees.

    Args:
        tasks: Database collection of the tasks.

    Returns:
        The exit codes.
    """
    return [log["exit_code"] for log in stored(tasks)["task"]["logs"][0]["logs"]]


def recorded_once(tasks: Collection[dict[str, Any]], state: str) -> None:
    """Check that a finished task has its state and one usage record.

    Args:
        tasks: Database collection of the tasks.
        state: Final state.
    """
    document = stored(tasks)
    assert document["task"]["state"] == state
    assert "usage" not in document["stages"]
    (record,) = get_collection(DB, "usage").find({})
    assert record["state"] == state


@pytest.mark.parametrize("first", VIEWS)
@pytest.mark.parametrize("second", VIEWS)
@pytest.mark.parametrize("failing", FAILING)
@pytest.mark.parametrize("without_full", [None, {"keep_executor_logs": [[]]}])
def test_executor_logs_shown(
    tasks: Collection[dict[str, Any]],
    two_logs: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
    first: str,
    second: str,
    failing: str,
    without_full: Any,
) -> None:
    """The owner sees what a plugin judged in the view `FULL`, or no executor logs.

    Whatever fails in the first run of the poll, and however the second one sees
    the task: never the log that the plugin hides, and the owner's own one if
    either run could judge, and stored it.
    """
    monkeypatch.setattr(get_custom_config(CustomConfig).accounting, "enabled", True)
    staged(tasks)

    def answer(self: Stager, event: StageFinished, store: Any) -> Any:
        """Hide the first log, if the view tells which one."""
        return {"keep_executor_logs": [[1]]} if event.full else without_full

    monkeypatch.setattr(Stager, "on_stage_finished", answer)
    failing_poll(monkeypatch, first, failing)
    if failing != "before-end":
        assert stored(tasks)["task"]["state"] == "COMPLETE"
    with monkeypatch.context() as patch:
        poll(patch, second)
    judged = second == "full" or (first == "full" and failing != "before-end")
    assert shown(tasks) == ([20] if judged else [])
    recorded_once(tasks, "COMPLETE")
    assert not scheduled


@pytest.mark.parametrize("first", [*ANSWERED, "error"])
@pytest.mark.parametrize("second", [*ANSWERED, "error"])
@pytest.mark.parametrize("failing", ["before-end", "after-end"])
@pytest.mark.parametrize("why", ["canceled", "no-snapshot", "rejected", "max-stages"])
def test_executor_logs_shown_without_next_stage(
    tasks: Collection[dict[str, Any]],
    two_logs: type[FakeClient],
    scheduled: list[dict[str, Any]],
    forwarder: type[Forwarder],
    forwarded: SimpleNamespace,
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
    first: str,
    second: str,
    failing: str,
    why: str,
) -> None:
    """If a next stage isn't started, the owner sees judged executor logs only.

    That is, all of them if the plugin asked for the stage in the view `FULL`. A
    later run judges only the logs again: the state and the note stay.
    """
    monkeypatch.setattr(get_custom_config(CustomConfig).accounting, "enabled", True)
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    query = {"worker_id": ARGS["worker_id"]}

    def reject() -> None:
        """Reject the stage."""
        raise Rejected("no")

    if why == "canceled":
        tasks.update_one(query, {"$set": {"tracking.cancel_requested": 1.0}})
    elif why == "no-snapshot":
        tasks.update_one(query, {"$unset": {"stages.forward": ""}})
    elif why == "rejected":
        forwarder.during = reject
    else:
        monkeypatch.setattr(
            get_custom_config(CustomConfig).task_stages, "max_stages", 1
        )
    failing_poll(monkeypatch, first, failing)
    if why == "rejected":
        forwarder.during = reject
    with monkeypatch.context() as patch:
        poll(patch, second)
    asked = (second if failing == "before-end" else first) in ANSWERED
    judged = second == "full" or (first == "full" and failing != "before-end")
    assert shown(tasks) == ([10, 20] if judged else [])
    recorded_once(tasks, "CANCELED" if asked and why == "canceled" else "COMPLETE")
    notes = stored(tasks)["task"]["logs"][0].get("system_logs") or []
    noted = asked and why in ("no-snapshot", "rejected")
    assert ["not started" in note for note in notes] == [True] * noted
    assert not forwarded.requests


@pytest.mark.parametrize("view", ANSWERED)
def test_next_stage_started_in_any_view(
    tasks: Collection[dict[str, Any]],
    two_logs: type[FakeClient],
    scheduled: list[dict[str, Any]],
    forwarded: SimpleNamespace,
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
    view: str,
) -> None:
    """A plugin may start the next stage without the view `FULL`, too.

    Nothing of the finished stage is stored for the owner.
    """
    monkeypatch.setattr(get_custom_config(CustomConfig).accounting, "enabled", True)
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    if view == "redelivered":
        with monkeypatch.context() as patch:
            patch.setattr(tracking, "_full_task", lose_worker)
            with pytest.raises(KeyboardInterrupt):
                run()
    with monkeypatch.context() as patch:
        poll(patch, view)
    document = stored(tasks)
    assert len(forwarded.requests) == 1
    assert document["stages"]["number"] == 1
    assert document["task"]["state"] not in ("COMPLETE", "CANCELED")
    assert "end" not in document["stages"]
    assert "usage" not in document["stages"]
    assert not shown(tasks)


@pytest.mark.parametrize("later", ["retry", "redelivered", "resume"])
def test_usage_moved_without_backend(
    tasks: Collection[dict[str, Any]],
    two_logs: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
    later: str,
) -> None:
    """The usage record isn't lost if the run that stored the end is.

    Though the backend doesn't answer later runs, or no poll runs anymore.
    """
    monkeypatch.setattr(get_custom_config(CustomConfig).accounting, "enabled", True)
    staged(tasks)
    with monkeypatch.context() as patch:
        patch.setattr(tracking, "_move_usage", lose_worker)
        with pytest.raises(KeyboardInterrupt):
            run()
    document = stored(tasks)
    assert document["task"]["state"] == "COMPLETE"
    assert document["stages"]["usage"]["full"]
    assert not get_collection(DB, "usage").count_documents({})
    monkeypatch.setattr(two_logs, "states", [None])
    first_poll = {"poll": None, "previous": None, "failures": 0}
    if later == "retry":
        tracking._poll({**ARGS, **first_poll}, attempt=1)
    elif later == "redelivered":
        redelivered()
    else:
        tracking.task__resume_tracking.run()
    (record,) = get_collection(DB, "usage").find({})
    assert record["state"] == "COMPLETE"
    assert record["wall_seconds"] == 3600
    assert "usage" not in stored(tasks)["stages"]


def test_usage_of_later_run_kept(
    tasks: Collection[dict[str, Any]],
    two_logs: type[FakeClient],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that moves a usage record keeps one that another run stored since."""
    monkeypatch.setattr(get_custom_config(CustomConfig).accounting, "enabled", True)
    staged(tasks)
    store_usage = tracking.store_usage

    def store_then_later(*args: Any, **kwargs: Any) -> None:
        """Store the record, then let another run store a later one."""
        store_usage(*args, **kwargs)
        tasks.update_one({}, {"$set": {"stages.usage.record.recorded_at": START}})

    with monkeypatch.context() as patch:
        patch.setattr(tracking, "store_usage", store_then_later)
        run()
    assert "usage" in stored(tasks)["stages"]
    tracking._move_usage(tasks, ARGS["worker_id"])
    assert "usage" not in stored(tasks)["stages"]


def test_usage_not_made(
    tasks: Collection[dict[str, Any]],
    two_logs: type[FakeClient],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A usage record that can't be made doesn't keep a task unfinished."""
    monkeypatch.setattr(get_custom_config(CustomConfig).accounting, "enabled", True)
    staged(tasks)
    monkeypatch.setattr(tracking, "finished_usage", Mock(side_effect=ValueError("bug")))
    run()
    document = stored(tasks)
    assert document["task"]["state"] == "COMPLETE"
    assert "usage" not in document["stages"]
    assert "Usage of the task not recorded" in caplog.text


def test_usage_moved_once_accepted(
    tasks: Collection[dict[str, Any]],
    two_logs: type[FakeClient],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A usage record that MongoDB refuses is kept, and tried again on each resume."""
    monkeypatch.setattr(get_custom_config(CustomConfig).accounting, "enabled", True)
    staged(tasks)
    with monkeypatch.context() as patch:
        refuse = Mock(side_effect=OperationFailure("time limit", code=50))
        patch.setattr(tracking, "store_usage", refuse)
        run()
        assert stored(tasks)["task"]["state"] == "COMPLETE"
        for _ in range(2):
            caplog.clear()
            tracking.task__resume_tracking.run()
            (error,) = [r for r in caplog.records if r.levelname == "ERROR"]
            assert TASK_ID in error.getMessage()
    assert "usage" in stored(tasks)["stages"]
    tracking.task__resume_tracking.run()
    recorded_once(tasks, "COMPLETE")


@pytest.mark.parametrize("error", [AutoReconnect("x"), OperationFailure("x")])
def test_failing_usage_record_stops_no_other(
    tasks: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    """The resume moves the other usage records, and resumes tasks, if one fails."""
    template = stored(tasks)
    tasks.delete_many({})
    for name in ("a", "b", "c"):
        record = {
            "_id": name,
            "task_id": name,
            "timed": True,
            "recorded_at": START,
            "measured": None,
        }
        tasks.insert_one(
            {
                **template,
                "_id": name,
                "worker_id": name,
                "task": {**template["task"], "id": name, "state": "COMPLETE"},
                "stages": {"usage": {"record": record, "full": True}},
            }
        )
    store_usage = tracking.store_usage

    def fail_once(usage: Any, record: dict[str, Any], full: bool) -> None:
        """Fail for one of the records."""
        if record["_id"] == "b":
            raise error
        store_usage(usage, record, full=full)

    monkeypatch.setattr(tracking, "store_usage", fail_once)
    assert tracking.task__resume_tracking.run() == 0
    moved = {record["_id"] for record in get_collection(DB, "usage").find({})}
    assert moved == {"a", "c"}
    (left,) = tasks.find({"stages.usage": {"$exists": True}})
    assert left["worker_id"] == "b"
    (logged,) = [r for r in caplog.records if r.levelname == "ERROR"]
    assert "'b'" in logged.getMessage()


@pytest.mark.parametrize("name", ["finished_usage", "store_usage"])
def test_usage_recorded_once_mongodb_is_back(
    tasks: Collection[dict[str, Any]],
    two_logs: type[FakeClient],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    """If MongoDB can't be reached for the usage record, the poll is retried."""
    monkeypatch.setattr(get_custom_config(CustomConfig).accounting, "enabled", True)
    staged(tasks)
    with monkeypatch.context() as patch:
        patch.setattr(tracking, name, lose_mongodb)
        with pytest.raises((AutoReconnect, Retry)):
            run()
    run()
    recorded_once(tasks, "COMPLETE")


@pytest.mark.parametrize("refused", [{"task.logs"}, {"task.logs", "stages.usage"}])
@pytest.mark.parametrize("failing", [None, "store_usage", "_move_usage"])
def test_usage_of_task_too_large(
    tasks: Collection[dict[str, Any]],
    two_logs: type[FakeClient],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
    refused: set[str],
    failing: str | None,
) -> None:
    """The usage record isn't lost if MongoDB refuses the task with logs, or with it.

    Also not if MongoDB can't be reached right after.
    """
    monkeypatch.setattr(get_custom_config(CustomConfig).accounting, "enabled", True)
    staged(tasks)
    update_if = DbDocumentConnector.update_if

    def refuse(self: DbDocumentConnector, query: Any, update: Any) -> bool:
        """Refuse the task with some fields."""
        if refused & set(update["$set"]):
            raise OperationFailure("too large", code=10334)
        return update_if(self, query, update)

    monkeypatch.setattr(DbDocumentConnector, "update_if", refuse)
    if failing is not None:
        with monkeypatch.context() as patch:
            patch.setattr(tracking, failing, lose_mongodb)
            with pytest.raises((AutoReconnect, Retry)):
                run()
    run()
    recorded_once(tasks, "COMPLETE")


@pytest.mark.parametrize("accounting", [True, False])
def test_keep_too_large(
    tasks: Collection[dict[str, Any]],
    two_logs: type[FakeClient],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
    accounting: bool,
) -> None:
    """A task ends without executor logs if even the ones to keep are too many."""
    monkeypatch.setattr(
        get_custom_config(CustomConfig).accounting, "enabled", accounting
    )
    staged(tasks)
    ANSWERS["a.stager"] = {"keep_executor_logs": [[1]]}
    update_if = DbDocumentConnector.update_if

    def refuse(self: DbDocumentConnector, query: Any, update: Any) -> bool:
        """Refuse an end with executor logs to keep."""
        if update["$set"]["stages.end"]["keep"]:
            raise OperationFailure("too large", code=17419)
        return update_if(self, query, update)

    monkeypatch.setattr(DbDocumentConnector, "update_if", refuse)
    run()
    document = stored(tasks)
    assert document["task"]["state"] == "COMPLETE"
    assert document["stages"]["end"]["keep"] == []
    assert not shown(tasks)
    assert get_collection(DB, "usage").count_documents({}) == accounting


def test_usage_not_encodable(
    tasks: Collection[dict[str, Any]],
    two_logs: type[FakeClient],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A usage record that BSON can't express doesn't cost the task its logs."""
    monkeypatch.setattr(get_custom_config(CustomConfig).accounting, "enabled", True)
    staged(tasks)
    ANSWERS["a.stager"] = {"keep_executor_logs": [[1]]}
    record = {"_id": TASK_ID, "outputs_bytes": 2**64}
    monkeypatch.setattr(tracking, "finished_usage", Mock(return_value=record))
    encode_updates(monkeypatch)
    run()
    assert shown(tasks) == [20]
    assert "usage" not in stored(tasks)["stages"]


def encode_updates(monkeypatch: pytest.MonkeyPatch) -> None:
    """Encode updates of documents as BSON, as PyMongo does and mongomock doesn't.

    Args:
        monkeypatch: Pytest's fixture.
    """
    for name in ("update_one", "find_one_and_update"):
        update = getattr(mongomock.Collection, name)

        def encoded(
            self: Any, query: Any, change: Any, *args: Any, _to: Any = update, **kw: Any
        ) -> Any:
            """Encode the update, then run it."""
            bson.encode({"query": query, "update": change})
            return _to(self, query, change, *args, **kw)

        monkeypatch.setattr(mongomock.Collection, name, encoded)


@pytest.mark.parametrize("with_stages", [True, False])
@pytest.mark.parametrize("accounting", [True, False])
@pytest.mark.parametrize("bad", ["exit_code", "size_bytes", "surrogate", "url"])
def test_logs_not_encodable(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
    with_stages: bool,
    accounting: bool,
    bad: str,
) -> None:
    """Logs that BSON can't express don't keep a task from its final state."""
    monkeypatch.setattr(
        get_custom_config(CustomConfig).accounting, "enabled", accounting
    )
    if with_stages:
        staged(tasks)
    client_class.full_logs = {
        "logs": [
            tes.ExecutorLog(
                stdout="\ud800" if bad == "surrogate" else "x",
                exit_code=2**64 if bad == "exit_code" else 0,
            )
        ],
        "system_logs": ["node 1"],
    }
    output = tes.OutputFileLog(
        url="s3://b/\ud800" if bad == "url" else "s3://b/o",
        path="/o",
        size_bytes=2**70 if bad == "size_bytes" else 1,
    )
    monkeypatch.setattr(client_class, "outputs", [output])
    encode_updates(monkeypatch)
    run()
    assert stored(tasks)["task"]["state"] == "COMPLETE"
    assert not scheduled


@pytest.mark.parametrize(
    "error", [RecursionError("x"), ValueError("x"), TypeError("x")]
)
def test_logs_not_storable(
    tasks: Collection[dict[str, Any]],
    two_logs: type[FakeClient],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    """Any other error of storing logs doesn't keep a task unfinished either."""
    staged(tasks)
    update_if = DbDocumentConnector.update_if

    def fail(self: DbDocumentConnector, query: Any, update: Any) -> bool:
        """Fail for logs."""
        if "task.logs" in update["$set"]:
            raise error
        return update_if(self, query, update)

    monkeypatch.setattr(DbDocumentConnector, "update_if", fail)
    run()
    assert stored(tasks)["task"]["state"] == "COMPLETE"


def test_next_stage_after_huge_output(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stage is tracked though the size of an earlier output isn't encodable."""
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    output = tes.OutputFileLog(url="s3://b/o", path="/o", size_bytes=2**70)
    monkeypatch.setattr(client_class, "outputs", [output])
    encode_updates(monkeypatch)
    run()
    document = stored(tasks)
    assert document["tes_endpoint"]["task_id"] == "remote-2"
    (entry,) = document["stages"]["history"]
    assert entry["logs"][0]["outputs"] == [{"size_bytes": None}]


def test_mongodb_lost_before_end(
    tasks: Collection[dict[str, Any]],
    two_logs: type[FakeClient],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If MongoDB is lost while the end is prepared, nothing is stored yet."""
    staged(tasks)
    ANSWERS["a.stager"] = {"keep_executor_logs": [[1]]}
    with monkeypatch.context() as patch:
        patch.setattr(tracking, "_final_task", lose_mongodb)
        with pytest.raises((AutoReconnect, Retry)):
            run()
    assert "end" not in stored(tasks)["stages"]
    run()
    assert shown(tasks) == [20]


def test_event_after_other_task_logs(
    tasks: Collection[dict[str, Any]],
    two_logs: type[FakeClient],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later run may get another number of task logs: the stored ones stay."""
    staged(tasks)
    ANSWERS["a.stager"] = {"keep_executor_logs": [[1]]}
    failing_poll(monkeypatch, "full", "notify_finished")
    monkeypatch.setattr(
        two_logs,
        "get_task",
        lambda self, task_id, view="BASIC": tes.Task(
            id=task_id, state="COMPLETE", logs=[tes.TaskLog(logs=[]) for _ in range(2)]
        ),
    )
    run()
    assert shown(tasks) == [20]


def test_logs_filled_in_without_hook(
    tasks: Collection[dict[str, Any]],
    two_logs: type[FakeClient],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later run fills in the logs if no plugin with the hook ran, too."""
    staged(tasks, plugins={"sha256:2": "none"})
    failing_poll(monkeypatch, "no-full", "notify_finished")
    assert shown(tasks) == [10, 20]
    run()
    logs = stored(tasks)["task"]["logs"][0]["logs"]
    assert [log["stdout"] for log in logs] == [HASH_LINE, "user\n"]


def test_plugin_lost_its_hook(
    tasks: Collection[dict[str, Any]],
    two_logs: type[FakeClient],
    host: PluginHost,
) -> None:
    """If a plugin had the hook when the task was created, it counts as failed now."""
    staged(tasks, plugins={"sha256:2": "none"})
    tasks.update_one({}, {"$set": {"stages.plugins": ["none"]}})
    run()
    assert stored(tasks)["task"]["state"] == "COMPLETE"
    assert not shown(tasks)


@pytest.mark.parametrize("provenance", [{"error": "internal", "stored": False}, None])
def test_plugins_unknown(
    tasks: Collection[dict[str, Any]],
    two_logs: type[FakeClient],
    host: PluginHost,
    provenance: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """If it isn't known which plugins ran, the owner sees no executor logs."""
    staged(tasks)
    tasks.update_one({}, {"$set": {"provenance": provenance}})
    run()
    assert not CALLS
    assert stored(tasks)["task"]["state"] == "COMPLETE"
    assert not shown(tasks)
    assert "Plugins of the task unknown" in caplog.text


@pytest.mark.parametrize("logs", [None, []])
def test_note_stored_once(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    forwarder: type[Forwarder],
    forwarded: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    logs: list[Any] | None,
) -> None:
    """A poll that runs again doesn't add its note again."""

    def get_task(self: FakeClient, task_id: str, view: str = "BASIC") -> tes.Task:
        """Get a finished task without task logs."""
        return tes.Task(id=task_id, state="COMPLETE", logs=logs)

    def reject() -> None:
        """Reject the stage."""
        raise Rejected("no")

    def fail(*args: Any, **kwargs: Any) -> None:
        """Lose the connection to MongoDB."""
        raise AutoReconnect("stepped down")

    monkeypatch.setattr(client_class, "get_task", get_task)
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    forwarder.during = reject
    with monkeypatch.context() as patch:
        patch.setattr(tracking, "notify_finished", fail)
        with pytest.raises((AutoReconnect, Retry)):
            run()
    run()
    (note,) = stored(tasks)["task"]["logs"][-1]["system_logs"]
    assert "not started" in note


def test_poll_of_finishing_stage_gets_no_notice(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
) -> None:
    """A run after one that was finishing the task starts no stage, silently.

    The first run was lost before it stored the end; its plugin answered to
    finish the task, that of the second run (without the view `FULL`) asks
    for a next stage.
    """
    staged(tasks)
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {
            "$set": {"stages.finishing": ARGS["remote_task_id"]},
            "$unset": {"stages.forward": ""},
        },
    )
    ANSWERS["a.stager"] = NEXT
    track(scheduled)
    assert not forwarded.requests
    task = stored(tasks)["task"]
    assert task["state"] == "COMPLETE"
    assert "not started" not in str(task["logs"])


def test_snapshot_removed_if_cancel_timed_out(
    tasks: Collection[dict[str, Any]],
) -> None:
    """The snapshot goes when the cancel of an owner takes too long."""
    staged(tasks)
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {
            "$set": {
                "task.state": "CANCELING",
                "tracking.claim": "claim",
                tracking.CANCELED_AT_FIELD: 0,
            }
        },
    )
    assert tracking._cancel_timed_out(
        collection=tasks, worker_id=ARGS["worker_id"], claim="claim"
    )
    assert stored(tasks)["task"]["state"] == "SYSTEM_ERROR"
    assert "forward" not in stored(tasks)["stages"]


def test_snapshot_removed_with_tracking(tasks: Collection[dict[str, Any]]) -> None:
    """The snapshot goes when proTES ends the tracking itself."""
    staged(tasks)
    assert tracking._end_tracking(
        collection=tasks, query={"worker_id": ARGS["worker_id"]}, message="why"
    )
    assert "forward" not in stored(tasks)["stages"]


def test_snapshot_removed_if_deleted(tasks: Collection[dict[str, Any]]) -> None:
    """The snapshot goes when the backend deleted a task being canceled."""
    staged(tasks)
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {"$set": {"task.state": "CANCELING", "tracking.claim": "claim"}},
    )
    response = requests.Response()
    response.status_code = 404
    assert tracking._deleted_after_cancel(
        collection=tasks,
        worker_id=ARGS["worker_id"],
        exc=requests.HTTPError(response=response),
        claim="claim",
    )
    assert "forward" not in stored(tasks)["stages"]


def test_cancel_before_next_stage(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
) -> None:
    """A task whose cancel was requested ends as `CANCELED`, without next stage."""
    staged(tasks)
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {"$set": {"tracking.cancel_requested": time.time()}},
    )
    ANSWERS["a.stager"] = NEXT
    track(scheduled)
    assert not forwarded.requests
    assert stored(tasks)["task"]["state"] == "CANCELED"


def test_cancel_while_sending(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
) -> None:
    """A cancel requested while the next stage is sent cancels that stage."""
    staged(tasks)
    ANSWERS["a.stager"] = NEXT

    def cancel() -> None:
        """Request the cancel, as the API does."""
        tasks.update_one(
            {"worker_id": ARGS["worker_id"]},
            {"$set": {"tracking.cancel_requested": time.time()}},
        )

    forwarded.during = cancel
    forwarded.states = ["RUNNING", "CANCELED"]
    track(scheduled)
    assert client_class.canceled == ["remote-2"]
    document = stored(tasks)
    assert document["task"]["state"] == "CANCELED"
    assert document["tes_endpoint"]["task_id"] == "remote-2"


def test_cancel_of_sent_stage_fails(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    host: PluginHost,
    scheduled: list[dict[str, Any]],
    forwarded: SimpleNamespace,
) -> None:
    """A stage that can't be canceled at once is `CANCELING`, still tracked."""
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    forwarded.during = lambda: tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {"$set": {"tracking.cancel_requested": time.time()}},
    )
    client_class.cancel_error = requests.ConnectionError("down")
    run()
    document = stored(tasks)
    assert document["task"]["state"] == "CANCELING"
    assert isinstance(document["tracking"]["canceled_at"], float)
    (call,) = scheduled
    assert call["kwargs"]["remote_task_id"] == "remote-2"


@pytest.mark.parametrize(
    "error", [requests.HTTPError("400"), requests.ConnectionError("down")]
)
def test_next_stage_not_sent(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
    error: Exception,
) -> None:
    """A next stage that the backend doesn't accept ends as `SYSTEM_ERROR`."""
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    forwarded.error = error
    track(scheduled)
    document = stored(tasks)
    assert document["task"]["state"] == "SYSTEM_ERROR"
    assert document["tracking"]["poll"] == "ended"
    assert (
        "couldn't send stage 'normal'"
        in document["task"]["logs"][-1]["system_logs"][-1]
    )


def test_lost_while_sending(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
) -> None:
    """A stage being sent by a lost run: its outcome is unknown, `SYSTEM_ERROR`.

    Not before `SENDING_GRACE` seconds, while another run may still send it:
    the poll then changes nothing, and the plugins aren't asked again, but
    the task is polled again, so that a lost run is noticed.
    """
    staged(tasks)
    sending = {"name": "normal", "number": 1, "at": time.time()}
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]}, {"$set": {"stages.sending": sending}}
    )
    run()
    assert stored(tasks)["task"]["state"] == "QUEUED"
    assert not CALLS
    (call,) = scheduled
    scheduled.clear()
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {"$set": {"stages.sending.at": time.time() - source.SENDING_GRACE - 1}},
    )
    run(**call["kwargs"])
    document = stored(tasks)
    assert document["task"]["state"] == "SYSTEM_ERROR"
    assert "identifier there is unknown" in str(document["task"]["logs"])
    assert not forwarded.requests
    assert not CALLS


def test_late_poll_of_earlier_stage(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
) -> None:
    """A late or repeated poll of an earlier stage changes nothing.

    It can't claim the tracking, which a later poll holds; the later poll
    tracks the current stage, also if it names the earlier one (cf.
    `test_poll_of_earlier_stage_polls_current`).
    """
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    run()
    assert stored(tasks)["tes_endpoint"]["task_id"] == "remote-2"
    before = stored(tasks)
    client_class.states = ["EXECUTOR_ERROR"]
    redelivered()
    after = stored(tasks)
    assert after["task"] == before["task"]
    assert after["stages"] == before["stages"]
    assert len(forwarded.requests) == 1
    assert len(events()) == 1


def test_stale_run_sends_nothing(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run whose claim was taken over doesn't send the next stage."""
    staged(tasks)

    def answer(self: Stager, event: StageFinished, store: Any) -> Any:
        """Let another run claim the tracking meanwhile."""
        tasks.update_one(
            {"worker_id": ARGS["worker_id"]}, {"$set": {"tracking.claim": "other"}}
        )
        return NEXT

    monkeypatch.setattr(Stager, "on_stage_finished", answer)
    run()
    assert not forwarded.requests
    assert stored(tasks)["task"]["state"] == "QUEUED"


def test_sent_but_not_stored(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
) -> None:
    """A stage sent after the tracking ended is canceled: it never runs untracked."""
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    forwarded.during = lambda: tasks.update_one(
        {"worker_id": ARGS["worker_id"]}, {"$set": {"tracking.poll": "ended"}}
    )
    run()
    assert client_class.canceled == ["remote-2"]
    assert stored(tasks)["tes_endpoint"]["task_id"] == "remote-1"
    assert "sending" not in stored(tasks)["stages"]
    assert not scheduled


def test_redelivered_poll_not_full(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
) -> None:
    """A poll delivered again after it started tells that the view isn't `FULL`."""
    staged(tasks)
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {"$set": {"tracking.started": {"poll": None, "attempt": 0}}},
    )
    redelivered()
    (event,) = events()
    assert not event.full


def test_usage_of_all_stages(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
    accounting: Accounting,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The usage record sums the run times of all stages."""
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    client_class.full_logs = {
        "start_time": START,
        "end_time": START + timedelta(minutes=10),
    }
    forwarded.states = ["COMPLETE"]

    def answer(self: Stager, event: StageFinished, store: Any) -> Any:
        """Go on after the first stage; the second runs 20 minutes."""
        client_class.full_logs = {
            "start_time": START + timedelta(hours=1),
            "end_time": START + timedelta(hours=1, minutes=20),
        }
        return NEXT if event.number == 0 else None

    monkeypatch.setattr(Stager, "on_stage_finished", answer)
    track(scheduled)
    record = get_collection(DB, "usage").find_one({"_id": TASK_ID})
    assert record is not None
    assert record["wall_seconds"] == 1800
    assert get_custom_config(CustomConfig).accounting.enabled


def test_start_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    """New tasks get stages only if a plugin class defines the hook."""
    monkeypatch.setattr(source, "stage_plugins", list)
    assert source.start_fields(IDENTITY) == {}
    monkeypatch.setattr(source, "stage_plugins", lambda: ["a.stager"])
    assert source.start_fields(IDENTITY) == {
        "stages": {
            "number": 0,
            "name": FIRST,
            "identity": IDENTITY,
            "plugins": ["a.stager"],
        }
    }


def test_no_plugin_ran(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
) -> None:
    """A task for which no plugin ran finishes without asking any."""
    staged(tasks, plugins={})
    track(scheduled)
    assert not CALLS
    assert stored(tasks)["task"]["state"] == "COMPLETE"


@pytest.mark.parametrize("state", ["RUNNING", "COMPLETE", "CANCELED"])
@pytest.mark.parametrize("answers", [True, False])
def test_finishing_by_earlier_version(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    answers: bool,
) -> None:
    """A task that an earlier version was finishing keeps its state, if stored.

    So do its logs, which a plugin may have reduced, unless one judges now.
    """
    staged(tasks)
    log = {"logs": [{"stdout": "kept\n", "exit_code": 0}], "outputs": []}
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {
            "$set": {
                "stages.finishing": ARGS["remote_task_id"],
                "task.state": state,
                "task.logs": [log],
            }
        },
    )
    hash_logs(client_class)
    ANSWERS["a.stager"] = (
        {"keep_executor_logs": [[1]]} if answers else RuntimeError("bug")
    )
    run()
    task = stored(tasks)["task"]
    assert task["state"] == ("COMPLETE" if state == "RUNNING" else state)
    texts = [entry["stdout"] for entry in task["logs"][0]["logs"]]
    if answers:
        assert texts == ["user\n"]
    else:
        assert texts == ([] if state == "RUNNING" else ["kept\n"])


def test_state_only_by_earlier_version(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
) -> None:
    """Outputs and system logs aren't lost if an earlier version stored none.

    Only the executor logs are in doubt if no plugin can judge them.
    """
    staged(tasks)
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {
            "$set": {
                "stages.finishing": ARGS["remote_task_id"],
                "task.state": "COMPLETE",
                "task.logs": [{"logs": [], "outputs": []}],
            }
        },
    )
    hash_logs(client_class)
    client_class.full_logs["system_logs"] = ["node 1"]
    ANSWERS["a.stager"] = RuntimeError("bug")
    run()
    (log,) = stored(tasks)["task"]["logs"]
    assert log["logs"] == []
    assert log["system_logs"] == ["node 1"]
    assert len(log["outputs"]) == 1


def test_late_poll_while_sending(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late poll finishes a task that ended while a stage was being sent."""
    staged(tasks)
    sending = {"name": "normal", "number": 1, "at": time.time()}

    def ended() -> None:
        """End the tracking."""
        tasks.update_one(
            {"worker_id": ARGS["worker_id"]},
            {
                "$set": {
                    "tracking.poll": "ended",
                    "tracking.finished_at": 1.0,
                    "task.state": "SYSTEM_ERROR",
                    "stages.sending": sending,
                }
            },
        )

    monkeypatch.setattr(client_class, "on_full", ended)
    run()
    document = stored(tasks)
    assert document["task"]["state"] == "COMPLETE"
    assert "finished_at" not in document["tracking"]
    assert not scheduled


def test_unusable_logs(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Logs that proTES can't use don't keep a task from finishing."""
    staged(tasks)
    convert = Mock(side_effect=ValueError("bad log"))
    monkeypatch.setattr(tracking, "TaskModelConverter", convert)
    track(scheduled)
    document = stored(tasks)
    assert document["task"]["state"] == "COMPLETE"
    assert document["stages"]["end"]["state"] == "COMPLETE"
    assert "can't be used: ValueError" in caplog.text


def test_finished_task_gone(
    tasks: Collection[dict[str, Any]], client_class: type[FakeClient]
) -> None:
    """A stage of a task that is no longer stored changes nothing."""
    tasks.delete_many({})
    outcome = source.finished(
        collection=tasks,
        cli=None,
        kwargs=dict(ARGS),
        claim="claim",
        response=None,
        full=True,
        store=lambda *_: True,
    )
    assert outcome == source.Stale()


def test_without_earlier_stages(tasks: Collection[dict[str, Any]]) -> None:
    """The final view of a task without earlier stages is used as it is."""
    staged(tasks)
    response = SimpleNamespace(state="COMPLETE", logs=[])
    assert history.with_earlier_stages(tasks, ARGS["worker_id"], response) is response


class _Unserializable:
    """A task of a backend that can't be converted to JSON."""

    def as_json(self) -> str:
        """Fail to convert.

        Raises:
            ValueError: Always.
        """
        raise ValueError("no JSON")


@pytest.mark.parametrize("value", [None, 1, "not a time"])
def test_invalid_stored_times(value: Any) -> None:
    """Missing or invalid times of earlier stages count as unknown."""
    assert history.parsed_time(value) is None


def test_unserializable_remote_task() -> None:
    """A remote task that can't be converted is seen as empty."""
    assert source._json(_Unserializable()) == {}
    assert source._json(SimpleNamespace(as_json=lambda: "[]")) == {}


def test_task_finished_once(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    forwarded: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Plugins learn that the task finished once, after its last stage."""
    plugin_host = make_host({"a.stager": Stager, "b.recorder": Recorder})
    classes = {key: loaded.cls for key, loaded in plugin_host.plugins.items()}
    monkeypatch.setattr(source, "get_host", lambda: plugin_host)
    monkeypatch.setattr(hooks, "plugin_classes", lambda: (None, classes))
    monkeypatch.setattr(event_source, "get_host", lambda: plugin_host)
    monkeypatch.setattr(event_source, "plugin_classes", lambda: (None, classes))
    GOT.clear()
    staged(tasks)
    forwarded.states = ["COMPLETE"]

    def answer(self: Stager, event: StageFinished, store: Any) -> Any:
        """Go on after the first stage only."""
        return NEXT if event.number == 0 else None

    monkeypatch.setattr(Stager, "on_stage_finished", answer)
    try:
        track(scheduled)
    finally:
        plugin_host.close()
    assert len(forwarded.requests) == 1
    finished = [event for plugin_id, event, _ in GOT if plugin_id == "b.recorder"]
    assert [event.state for event in finished] == ["COMPLETE"]
    assert stored(tasks)["stages"]["number"] == 1


@pytest.mark.parametrize("failing", FAILING)
@pytest.mark.parametrize("second", ["full", "redelivered"])
def test_task_finished_once_after_failure(
    tasks: Collection[dict[str, Any]],
    two_logs: type[FakeClient],
    scheduled: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
    second: str,
) -> None:
    """Plugins learn once that a task finished, with its usage, if a run failed."""
    monkeypatch.setattr(get_custom_config(CustomConfig).accounting, "enabled", True)
    plugin_host = make_host({"a.stager": Stager, "b.recorder": Recorder})
    classes = {key: loaded.cls for key, loaded in plugin_host.plugins.items()}
    for module in (source, event_source):
        monkeypatch.setattr(module, "get_host", lambda: plugin_host)
    monkeypatch.setattr(event_source, "plugin_classes", lambda: (None, classes))
    GOT.clear()
    staged(tasks)
    try:
        failing_poll(monkeypatch, "full", failing)
        with monkeypatch.context() as patch:
            poll(patch, second)
        redelivered()
    finally:
        plugin_host.close()
    ((_, event, _),) = [got for got in GOT if got[0] == "b.recorder"]
    assert (event.state, event.run_seconds) == ("COMPLETE", 3600)
    recorded_once(tasks, "COMPLETE")


def test_task_finished_all_stages_without_accounting(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    forwarded: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without accounting, the event of a staged task covers all stages too.

    As with accounting (cf. `test_usage_of_all_stages`): the start of the
    first stage, and the run times of both summed.
    """
    plugin_host = make_host({"a.stager": Stager, "b.recorder": Recorder})
    classes = {key: loaded.cls for key, loaded in plugin_host.plugins.items()}
    monkeypatch.setattr(source, "get_host", lambda: plugin_host)
    monkeypatch.setattr(hooks, "plugin_classes", lambda: (None, classes))
    monkeypatch.setattr(event_source, "get_host", lambda: plugin_host)
    monkeypatch.setattr(event_source, "plugin_classes", lambda: (None, classes))
    GOT.clear()
    staged(tasks)
    client_class.full_logs = {
        "start_time": START,
        "end_time": START + timedelta(minutes=10),
    }
    forwarded.states = ["COMPLETE"]

    def answer(self: Stager, event: StageFinished, store: Any) -> Any:
        """Go on after the first stage; the second runs 20 minutes."""
        client_class.full_logs = {
            "start_time": START + timedelta(hours=1),
            "end_time": START + timedelta(hours=1, minutes=20),
        }
        return NEXT if event.number == 0 else None

    monkeypatch.setattr(Stager, "on_stage_finished", answer)
    try:
        track(scheduled)
    finally:
        plugin_host.close()
    assert not get_custom_config(CustomConfig).accounting.enabled
    (event,) = [event for plugin_id, event, _ in GOT if plugin_id == "b.recorder"]
    assert event.start_time == START
    assert event.end_time == START + timedelta(hours=1, minutes=20)
    assert event.run_seconds == 1800


class Lost(BaseException):
    """The worker is lost (e.g., killed), not an error of the poll."""


def test_lost_after_hook(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker lost after the hook, before sending: the next run asks again.

    Nothing was stored or sent, so the next stage is sent once, by the run
    that resumes the tracking; the hook sees the stage twice.
    """
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    start = source._start

    def lost(**kwargs: Any) -> Any:
        """Be lost once, then send."""
        monkeypatch.setattr(source, "_start", start)
        raise Lost

    monkeypatch.setattr(source, "_start", lost)
    with pytest.raises(Lost):
        run()
    assert not forwarded.requests
    assert "sending" not in stored(tasks)["stages"]
    redelivered()
    assert len(forwarded.requests) == 1
    assert [event.number for event in events()] == [0, 0]
    assert stored(tasks)["stages"]["number"] == 1


def test_tracking_fields() -> None:
    """The stages use the field names of the tracking, which they can't import."""
    assert (
        source.CLAIM_FIELD,
        source.POLL_FIELD,
        source.CANCELED_AT_FIELD,
        source.TRACKING_ENDED,
    ) == (
        tracking.CLAIM_FIELD,
        tracking.POLL_FIELD,
        tracking.CANCELED_AT_FIELD,
        tracking.TRACKING_ENDED,
    )
    # what the tracking knows of the current stage starts again with the next
    assert set(source.STAGE_TRACKING) == {
        tracking.STATE_FIELD,
        tracking.STATE_SINCE_FIELD,
        tracking.GONE_SINCE_FIELD,
        tracking.DISAGREEMENTS_FIELD,
        tracking.DISAGREED_POLL_FIELD,
        tracking.STUCK_FIELD,
        tracking.STUCK_CANCEL_AT_FIELD,
    }


def test_lost_before_hook(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker lost before the hook: the next run asks it, and sends once."""
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    ask = source._ask

    def lost(*args: Any) -> Any:
        """Be lost once, then ask."""
        monkeypatch.setattr(source, "_ask", ask)
        raise Lost

    monkeypatch.setattr(source, "_ask", lost)
    with pytest.raises(Lost):
        run()
    assert not CALLS
    assert stored(tasks)["stages"]["number"] == 0
    redelivered()
    assert len(forwarded.requests) == 1
    assert [event.number for event in events()] == [0]


def test_stale_run_finishes_nothing(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run taken over while the plugins are asked doesn't end the task.

    Another run of the poll (e.g., delivered again) sent the next stage
    meanwhile: the end of the first stage is no longer the task's, and the
    next stage stays tracked.
    """
    staged(tasks)
    forwarded.states = ["RUNNING", "COMPLETE"]
    numbers: list[int] = []

    def answer(self: Stager, event: StageFinished, store: Any) -> Any:
        """Let another run go on while the first is asked, then finish."""
        numbers.append(event.number)
        if len(numbers) == 1:
            run()
            return None
        return NEXT if event.number == 0 else None

    monkeypatch.setattr(Stager, "on_stage_finished", answer)
    run()
    document = stored(tasks)
    assert document["task"]["state"] == "RUNNING"
    assert document["tes_endpoint"]["task_id"] == "remote-2"
    (call,) = scheduled
    assert call["kwargs"]["remote_task_id"] == "remote-2"
    track(scheduled)
    assert stored(tasks)["task"]["state"] == "COMPLETE"
    assert len(forwarded.requests) == 1


def test_canceling_sends_no_stage(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
) -> None:
    """A task being canceled without a stored request gets no further stage.

    As when proTES cancels a stuck task itself, or an API instance without
    stages canceled it.
    """
    staged(tasks)
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {"$set": {"task.state": "CANCELING", "tracking.canceled_at": time.time()}},
    )
    client_class.states = ["CANCELED"]
    ANSWERS["a.stager"] = NEXT
    run()
    assert not forwarded.requests
    assert stored(tasks)["task"]["state"] == "CANCELED"


def test_canceling_while_sending(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
) -> None:
    """A task set to `CANCELING` while the next stage is sent cancels it."""
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    forwarded.during = lambda: tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {"$set": {"task.state": "CANCELING", "tracking.canceled_at": time.time()}},
    )
    forwarded.states = ["RUNNING", "CANCELED"]
    track(scheduled)
    assert client_class.canceled == ["remote-2"]
    assert stored(tasks)["task"]["state"] == "CANCELED"


def test_takeover_before_final_store(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that decided to finish a stage keeps another from sending a next one.

    Another run of the poll takes over after the first decided to finish the
    stage, but before it stored the end: it sends no further stage, and the
    task ends as the first run stores it.
    """
    staged(tasks)
    forwarded.states = ["RUNNING", "COMPLETE"]
    numbers: list[int] = []

    def answer(self: Stager, event: StageFinished, store: Any) -> Any:
        """Finish in the first run; go on in the one that takes over."""
        numbers.append(event.number)
        return None if len(numbers) == 1 else NEXT

    monkeypatch.setattr(Stager, "on_stage_finished", answer)
    store_end = tracking._store_end

    def taken_over(*args: Any, **kwargs: Any) -> bool:
        """Store the end, then let another run of the poll take over."""
        monkeypatch.setattr(tracking, "_store_end", store_end)
        matched = store_end(*args, **kwargs)
        run()
        return matched

    monkeypatch.setattr(tracking, "_store_end", taken_over)
    run()
    assert not forwarded.requests
    document = stored(tasks)
    assert document["task"]["state"] == "COMPLETE"
    assert document["tes_endpoint"]["task_id"] == "remote-1"
    assert not scheduled


def test_takeover_while_sending(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A poll that took over while a stage was sent goes on with that stage.

    The poll is delivered again while the next stage is sent, and the
    backend fails it once, so it schedules a poll of the earlier stage: that
    poll tracks the stage that was sent, which finishes the task.
    """
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    get_task = client_class.get_task

    def during() -> None:
        """Deliver the poll again; the backend fails it once."""

        def failing(self: FakeClient, task_id: str, view: str = "BASIC") -> Any:
            monkeypatch.setattr(client_class, "get_task", get_task)
            raise requests.HTTPError("502")

        monkeypatch.setattr(client_class, "get_task", failing)
        redelivered()

    forwarded.during = during
    forwarded.states = ["RUNNING", "COMPLETE"]
    run()
    for _ in range(10):
        if not scheduled:
            break
        call = scheduled.pop(0)
        run(**call["kwargs"])
    document = stored(tasks)
    assert document["task"]["state"] == "COMPLETE"
    assert document["tes_endpoint"]["task_id"] == "remote-2"
    assert len(forwarded.requests) == 1


def test_poll_of_earlier_stage_while_sending(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A poll of the earlier stage that runs while a stage is sent waits.

    The run that sends the stage takes the tracking back and passes it on:
    the stage is tracked until the task finishes, by one chain of polls.
    """
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    get_task = client_class.get_task

    def during() -> None:
        """Take over, failing once, and run the poll scheduled meanwhile."""

        def failing(self: FakeClient, task_id: str, view: str = "BASIC") -> Any:
            monkeypatch.setattr(client_class, "get_task", get_task)
            raise requests.HTTPError("502")

        monkeypatch.setattr(client_class, "get_task", failing)
        redelivered()
        (call,) = scheduled
        scheduled.clear()
        run(**call["kwargs"])

    forwarded.during = during
    forwarded.states = ["RUNNING", "COMPLETE"]
    run()
    for _ in range(10):
        if not scheduled:
            break
        call = scheduled.pop(0)
        run(**call["kwargs"])
    document = stored(tasks)
    assert document["task"]["state"] == "COMPLETE"
    assert document["tes_endpoint"]["task_id"] == "remote-2"


def test_poll_of_earlier_stage_polls_current(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A poll of an earlier stage that holds the tracking polls the current one.

    Not the earlier one, which its backend may no longer have.
    """
    staged(tasks)
    ANSWERS["a.stager"] = NEXT
    forwarded.states = ["RUNNING", "COMPLETE"]
    run()
    (call,) = scheduled
    scheduled.clear()
    get_task = client_class.get_task
    polled: list[str] = []

    def only_current(self: FakeClient, task_id: str, view: str = "BASIC") -> Any:
        """Serve the current stage only."""
        polled.append(task_id)
        if task_id != "remote-2":
            raise requests.HTTPError("404")
        return get_task(self, task_id, view=view)

    monkeypatch.setattr(client_class, "get_task", only_current)
    run(**{**call["kwargs"], "remote_task_id": "remote-1"})
    assert "remote-1" not in polled
    assert "gone_since" not in stored(tasks)["tracking"]
    (call,) = scheduled
    assert call["kwargs"]["remote_task_id"] == "remote-2"


def test_cancel_while_asked(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancel requested while the plugins are asked sends no next stage."""
    staged(tasks)

    def answer(self: Stager, event: StageFinished, store: Any) -> Any:
        """Go on, while the owner cancels the task."""
        tasks.update_one(
            {"worker_id": ARGS["worker_id"]},
            {"$set": {"tracking.cancel_requested": time.time()}},
        )
        return NEXT

    monkeypatch.setattr(Stager, "on_stage_finished", answer)
    run()
    assert not forwarded.requests
    assert stored(tasks)["task"]["state"] == "CANCELED"


@pytest.mark.parametrize(
    ("stages", "endpoint", "expected"),
    [
        ({}, {"task_id": "remote-2"}, source.Started(remote_task_id="remote-2")),
        ({"sending": {"at": time.time()}}, {"task_id": "remote-2"}, source.Stale()),
        ({}, {}, source.Stale()),
    ],
)
def test_blocked_poll_of_earlier_stage(
    stages: dict[str, Any], endpoint: dict[str, Any], expected: Any
) -> None:
    """A poll of an earlier stage goes on with the current one, if there is one.

    Unless the next stage is being sent; polls hardly get here, as they poll
    the current stage from the start (cf. `source.current_stage`).
    """
    document = {"stages": stages, "tes_endpoint": endpoint}
    assert source._blocked(document, {**ARGS, "remote_task_id": "remote-1"}) == expected


def test_no_credentials_for_plugins(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Plugins never see credentials in URLs that the backend reports."""
    staged(tasks)
    monkeypatch.setattr(
        client_class,
        "outputs",
        [tes.OutputFileLog(url="https://u:p@data.example.org/o", path="/o")],
    )
    track(scheduled)
    (event,) = events()
    assert event.remote["logs"][0]["outputs"][0]["url"] == (
        "https://data.example.org/o"
    )


def test_full_view_not_got(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Plugins learn that the view `FULL` couldn't be got."""
    staged(tasks)
    monkeypatch.setattr(client_class, "full_error", requests.ConnectionError("x"))
    track(scheduled)
    (event,) = events()
    assert not event.full


def test_late_final_state_after_tracking_ended(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    host: PluginHost,
    forwarded: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late poll stores the final state after the tracking ended.

    As for tasks without stages; it starts no further stage.
    """
    staged(tasks)
    ANSWERS["a.stager"] = NEXT

    def ended() -> None:
        """End the tracking, as proTES does after a timeout."""
        tasks.update_one(
            {"worker_id": ARGS["worker_id"]},
            {"$set": {"tracking.poll": "ended", "task.state": "SYSTEM_ERROR"}},
        )

    monkeypatch.setattr(client_class, "on_full", ended)
    run()
    assert not forwarded.requests
    assert len(events()) == 1
    assert stored(tasks)["task"]["state"] == "COMPLETE"


def test_late_poll_of_earlier_stage_after_tracking_ended(
    tasks: Collection[dict[str, Any]], client_class: type[FakeClient]
) -> None:
    """A late poll of an earlier stage stores nothing after the tracking ended."""
    staged(tasks)
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {"$set": {"tracking.poll": "ended", "tes_endpoint.task_id": "remote-2"}},
    )
    outcome = source.finished(
        collection=tasks,
        cli=None,
        kwargs=dict(ARGS),
        claim="claim",
        response=None,
        full=True,
        store=lambda *_: True,
    )
    assert outcome == source.Stale()


def test_without_credentials() -> None:
    """URLs of inputs and outputs lose their credentials; others are kept.

    Logs lose signed URLs as well, as proTES stores them (#604).
    """
    remote = {
        "inputs": [{"content": "x"}, {"url": "http://[bad"}],
        "outputs": [{"url": "https://u:p@data.example.org/o"}],
        "logs": [
            {"outputs": [{"url": "s3://bucket/o?k"}]},
            {
                "outputs": [{"url": "https://data.example.org/o?sig=1"}, {}],
                "system_logs": ["see https://data.example.org/o?sig=1", 1],
            },
            "not a log",
        ],
    }
    assert source._without_credentials(remote) == {
        "inputs": [{"content": "x"}, {"url": "http://[bad"}],
        "outputs": [{"url": "https://data.example.org/o"}],
        "logs": [
            {"outputs": [{"url": "s3://bucket/o?k"}]},
            {
                "outputs": [{"url": "https://data.example.org/o"}, {}],
                "system_logs": ["see https://data.example.org/o?<redacted>", 1],
            },
            "not a log",
        ],
    }


def test_replayed_end_with_other_logs() -> None:
    """Another run of the poll that gets other task logs shows no executor logs.

    E.g., one that ran at the same time: which logs the plugin hides is unknown.
    """
    log = tes.TaskLog(logs=[tes.ExecutorLog(stdout="hidden", exit_code=0)])
    response = tes.Task(state="COMPLETE", logs=[log, log])
    end = {"state": "COMPLETE", "keep": [[0]], "judged": True, "note": None}
    done = source._replayed(response, end)
    assert [item.logs for item in done.response.logs] == [[], []]
