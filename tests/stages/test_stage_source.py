"""Tests of the source of finished stages: the task tracking."""

from collections.abc import Iterator
from datetime import timedelta
import itertools
import time
from types import SimpleNamespace
from typing import Any

from foca import get_collection, get_custom_config
from foca.plugins import PluginHost, Principal
from foca.plugins.config import PluginsConfig
from foca.plugins.errors import PipelineRejected
from foca.plugins.loader import LoadedPlugin
from foca.plugins.testing import PluginHarness, make_backend, make_inbound
from foca_plugins.tes.data.placement import Placement, PlacementConfig
from pymongo.collection import Collection
import pytest
import requests
import tes

from pro_tes.accounting import Accounting
from pro_tes.config_models import CustomConfig
from pro_tes.events import source as event_source
from pro_tes.exceptions import BadRequest
from pro_tes.gateway import relayed_task
from pro_tes.stages import FIRST, StageFinished, history, hooks, source
from pro_tes.tasks import track_task_progress as tracking
from pro_tes.utils.misc import strip_auth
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
        plugins: Plugin identifiers of the provenance, by build key.
    """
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
                "provenance": {
                    "plugins": {"sha256:1": "a.stager"} if plugins is None else plugins
                },
                "stages": {"number": 0, "name": FIRST, "identity": IDENTITY},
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
    """An edit that would add logs is ignored: the task finishes unchanged."""
    staged(tasks)
    hash_logs(client_class)
    ANSWERS["a.stager"] = {"keep_executor_logs": [[0, 1, 2]]}
    track(scheduled)
    assert len(stored(tasks)["task"]["logs"][0]["logs"]) == 2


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
    """Tasks for which no plugin with the hook ran aren't seen."""
    staged(tasks, plugins={"sha256:2": "none"})
    track(scheduled)
    assert not CALLS
    assert stored(tasks)["task"]["state"] == "COMPLETE"


def test_plugins_not_loaded(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """If the plugins can't be loaded, the task finishes as reported, logged."""

    def fail() -> Any:
        raise RuntimeError("no GeoIP database")

    monkeypatch.setattr(source, "get_host", fail)
    staged(tasks)
    track(scheduled)
    assert stored(tasks)["task"]["state"] == "COMPLETE"
    assert "Plugins not loaded" in caplog.text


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
}


# Settings of the data placement plugin that keep the layout of its 0.1.0
SHARED = {"shared_work_dir": True}
# URLs of a Node's storage, as the plugin matches them (also with another case
# of scheme and host, or with credentials that proTES removes)
AT_NODE = [
    {"inputs": [{"url": "s3://node-a-work/run1/a.bam", "path": "/in/a.bam"}]},
    {"inputs": [{"url": "S3://NODE-A-WORK/run1/a.bam", "path": "/in/a.bam"}]},
    {"inputs": [{"url": "s3://key:secret@node-b-work/run1/a.bam", "path": "/in"}]},
    {"outputs": [{"url": "s3://node-a-work/run1/b.bam", "path": "/out/b.bam"}]},
]
# URLs that the plugin refuses in any mode: unsafe paths at a Node's storage,
# and other spellings of URLs at a storage host (that clients may read as
# URLs below a prefix)
MISSPELLED = [
    {"inputs": [{"url": "s3://node-a-work/run1/../../x", "path": "/in/x"}]},
    {"inputs": [{"url": "s3:/node-a-work/run1/a.bam", "path": "/in/a.bam"}]},
    {"inputs": [{"url": "s3:///work/run1/a.bam", "path": "/in/a.bam"}]},
    {"outputs": [{"url": "s3://node-a-work./run1/b.bam", "path": "/out/b.bam"}]},
]


# Provenance of a task for which the stager and the placement plugin ran
PLACEMENT_RAN = {"sha256:1": "a.stager", "sha256:2": "tes.data.placement"}


@pytest.fixture
def placement_host(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[PluginHost]:
    """Plugin host of the worker with a stager and the data placement plugin.

    The plugin has the settings `PLACEMENT`, updated by those of an indirect
    parameter, if any (e.g., `SHARED`).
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
    plugin_host = PluginHost(conf, api="tes", plugins=loaded)
    classes = {key: loaded.cls for key, loaded in plugin_host.plugins.items()}
    monkeypatch.setattr(source, "get_host", lambda: plugin_host)
    monkeypatch.setattr(hooks, "plugin_classes", lambda: (None, classes))
    yield plugin_host
    plugin_host.close()


@pytest.mark.parametrize(
    "files",
    [
        {"inputs": [{"url": "s3://work/run1/a.bam", "path": "/in/a.bam"}]},
        # the logical prefix as the plugin normalizes it, and with credentials
        # that proTES removes
        {"inputs": [{"url": "S3://Work/run1/a.bam", "path": "/in/a.bam"}]},
        {"inputs": [{"url": "s3://key:secret@work/run1/a.bam", "path": "/in"}]},
        {"outputs": [{"url": "s3://work/run1/b.bam", "path": "/out/b.bam"}]},
        # below the logical prefix, but with a path the plugin refuses
        {"inputs": [{"url": "s3://work/run1/../../x", "path": "/in/x"}]},
    ],
)
def test_next_stage_with_logical_urls_refused(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    placement_host: PluginHost,
    forwarded: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
    files: dict[str, Any],
) -> None:
    """A next stage with URLs in the logical work dir isn't sent (#625).

    The pipeline, and so the data placement plugin, doesn't run for later
    stages: their logical URLs would reach the backend unresolved, and
    their outputs wouldn't be indexed. The task ends as `SYSTEM_ERROR`, as
    its owner would otherwise get the first stage's result.
    """
    staged(tasks, plugins=PLACEMENT_RAN)
    ANSWERS["a.stager"] = {
        "next_stage": {"name": "normal", "task": {**NEXT_TASK, **files}}
    }
    track(scheduled)
    assert not forwarded.requests
    document = stored(tasks)
    assert document["task"]["state"] == "SYSTEM_ERROR"
    assert document["tracking"]["poll"] == "ended"
    message = document["task"]["logs"][-1]["system_logs"][-1]
    assert "refused stage 'normal'" in message
    assert "logical work dir" in message
    assert "secret" not in message
    assert "secret" not in caplog.text


def test_next_stage_without_placement_sent(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    placement_host: PluginHost,
    forwarded: SimpleNamespace,
) -> None:
    """A next stage of a task for which the placement plugin didn't run is sent.

    E.g., a task that chose a preset without it: its first stage went out
    with the same URLs, unresolved.
    """
    staged(tasks)
    files = {"inputs": [{"url": "s3://work/run1/a.bam", "path": "/in/a.bam"}]}
    ANSWERS["a.stager"] = {
        "next_stage": {"name": "normal", "task": {**NEXT_TASK, **files}}
    }
    track(scheduled)
    assert len(forwarded.requests) == 1
    assert stored(tasks)["task"]["state"] == "COMPLETE"


def sent_urls(forwarded: SimpleNamespace) -> list[str]:
    """Get the input and output URLs of the only stage sent.

    Args:
        forwarded: Requests that sent stages (cf. `forwarded`).

    Returns:
        The URLs, inputs first, as sent.
    """
    ((_, task),) = forwarded.requests
    items = [*(task.inputs or []), *(task.outputs or [])]
    return [item.url for item in items if item.url is not None]


def refused(tasks: Collection[dict[str, Any]], reason: str) -> None:
    """Check that the next stage was refused, and the task ended.

    Args:
        tasks: Database collection of the tasks.
        reason: Part of the message, which names why.
    """
    document = stored(tasks)
    assert document["task"]["state"] == "SYSTEM_ERROR"
    assert document["tracking"]["poll"] == "ended"
    message = document["task"]["logs"][-1]["system_logs"][-1]
    assert "refused stage 'normal'" in message
    assert reason in message
    assert "secret" not in message


@pytest.mark.parametrize("files", AT_NODE)
def test_next_stage_with_node_urls_refused(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    placement_host: PluginHost,
    forwarded: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
    files: dict[str, Any],
) -> None:
    """A next stage with URLs of a Node's storage isn't sent (#632).

    The plugin maps such URLs into the owner's directory at the Node, but
    it doesn't run for later stages: they would reach the backend unmapped,
    and could read or write other owners' directories.
    """
    staged(tasks, plugins=PLACEMENT_RAN)
    ANSWERS["a.stager"] = {
        "next_stage": {"name": "normal", "task": {**NEXT_TASK, **files}}
    }
    track(scheduled)
    assert not forwarded.requests
    refused(tasks, source._NODE_URLS)
    assert "secret" not in caplog.text


@pytest.mark.parametrize("placement_host", [{}, SHARED], indirect=True)
@pytest.mark.parametrize("files", MISSPELLED)
def test_next_stage_with_misspelled_urls_refused(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    placement_host: PluginHost,
    forwarded: SimpleNamespace,
    files: dict[str, Any],
) -> None:
    """A next stage with URLs that the plugin refuses isn't sent (#632).

    Unsafe paths at a Node's storage, and other spellings of URLs at a
    storage host, which the plugin refuses in any mode (400).
    """
    staged(tasks, plugins=PLACEMENT_RAN)
    ANSWERS["a.stager"] = {
        "next_stage": {"name": "normal", "task": {**NEXT_TASK, **files}}
    }
    track(scheduled)
    assert not forwarded.requests
    refused(tasks, source._MISSPELLED_URLS)


@pytest.mark.parametrize("placement_host", [{"max_task_urls": 2}], indirect=True)
def test_next_stage_with_too_many_urls_refused(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    placement_host: PluginHost,
    forwarded: SimpleNamespace,
) -> None:
    """A next stage with more URLs than the plugin's `max_task_urls` isn't sent."""
    staged(tasks, plugins=PLACEMENT_RAN)
    files = {
        "inputs": [
            {"url": f"https://data.example.org/{i}", "path": f"/in/{i}"}
            for i in range(3)
        ]
    }
    ANSWERS["a.stager"] = {
        "next_stage": {"name": "normal", "task": {**NEXT_TASK, **files}}
    }
    track(scheduled)
    assert not forwarded.requests
    refused(tasks, "more than 2 input and output URLs")


@pytest.mark.parametrize("placement_host", [SHARED], indirect=True)
@pytest.mark.parametrize("files", AT_NODE)
def test_next_stage_with_node_urls_sent_if_shared(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    placement_host: PluginHost,
    forwarded: SimpleNamespace,
    files: dict[str, Any],
) -> None:
    """With `shared_work_dir`, a next stage with URLs of a Node's storage is sent.

    The plugin doesn't map them either: all owners share one layout.
    """
    staged(tasks, plugins=PLACEMENT_RAN)
    ANSWERS["a.stager"] = {
        "next_stage": {
            "name": "normal",
            "task": {
                **NEXT_TASK,
                **files,
                "inputs": [
                    *files.get("inputs", []),
                    {"content": "inline", "path": "/in/inline.txt"},
                ],
            },
        }
    }
    track(scheduled)
    # as sent: credentials removed (cf. `strip_auth`), other URLs unchanged
    urls = [
        item["url"] for item in [*files.get("inputs", []), *files.get("outputs", [])]
    ]
    expected = [strip_auth(url) if "@" in url else url for url in urls]
    assert sent_urls(forwarded) == expected
    assert stored(tasks)["task"]["state"] == "COMPLETE"


@pytest.mark.parametrize("placement_host", [SHARED], indirect=True)
def test_next_stage_with_logical_urls_refused_if_shared(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    placement_host: PluginHost,
    forwarded: SimpleNamespace,
) -> None:
    """With `shared_work_dir`, a next stage with logical URLs is still refused."""
    staged(tasks, plugins=PLACEMENT_RAN)
    files = {"inputs": [{"url": "s3://work/run1/a.bam", "path": "/in/a.bam"}]}
    ANSWERS["a.stager"] = {
        "next_stage": {"name": "normal", "task": {**NEXT_TASK, **files}}
    }
    track(scheduled)
    assert not forwarded.requests
    refused(tasks, source._LOGICAL_URLS)


def test_next_stage_with_other_urls_sent(
    tasks: Collection[dict[str, Any]],
    scheduled: list[dict[str, Any]],
    placement_host: PluginHost,
    forwarded: SimpleNamespace,
) -> None:
    """A next stage with URLs neither in the work dir nor at a Node is sent.

    Also URLs at a storage host whose path is outside the prefixes.
    """
    staged(tasks, plugins=PLACEMENT_RAN)
    files = {
        "inputs": [
            {"url": "https://data.example.org/run1/a.bam", "path": "/in/a.bam"},
            {"url": "s3://node-a-work-2/run1/a.bam", "path": "/in/b.bam"},
            {"content": "inline", "path": "/in/inline.txt"},
        ],
        "outputs": [{"url": "s3://results/run1/b.bam", "path": "/out/b.bam"}],
    }
    ANSWERS["a.stager"] = {
        "next_stage": {"name": "normal", "task": {**NEXT_TASK, **files}}
    }
    track(scheduled)
    assert sent_urls(forwarded) == [
        "https://data.example.org/run1/a.bam",
        "s3://node-a-work-2/run1/a.bam",
        "s3://results/run1/b.bam",
    ]
    assert stored(tasks)["task"]["state"] == "COMPLETE"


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
    monkeypatch.setattr(source, "enabled", lambda: False)
    assert source.start_fields(IDENTITY) == {}
    monkeypatch.setattr(source, "enabled", lambda: True)
    assert source.start_fields(IDENTITY) == {
        "stages": {"number": 0, "name": FIRST, "identity": IDENTITY}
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
    store_final = tracking._store_final

    def taken_over(**kwargs: Any) -> None:
        """Let another run of the poll take over, then store the end."""
        monkeypatch.setattr(tracking, "_store_final", store_final)
        run()
        store_final(**kwargs)

    monkeypatch.setattr(tracking, "_store_final", taken_over)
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


def test_late_poll_after_refused_stage(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    scheduled: list[dict[str, Any]],
    placement_host: PluginHost,
    forwarded: SimpleNamespace,
) -> None:
    """A late poll keeps a task whose next stage was refused `SYSTEM_ERROR`.

    Unlike after a timeout (cf. `test_late_final_state_after_tracking_ended`),
    it doesn't store the first stage as final, which the plugin didn't
    mean to be the task's last.
    """
    staged(tasks, plugins=PLACEMENT_RAN)
    files = {"inputs": [{"url": "s3://work/run1/a.bam", "path": "/in/a.bam"}]}
    ANSWERS["a.stager"] = {
        "next_stage": {"name": "normal", "task": {**NEXT_TASK, **files}}
    }
    run()
    assert stored(tasks)["task"]["state"] == "SYSTEM_ERROR"
    outcome = source.finished(
        collection=tasks,
        cli=None,
        kwargs=dict(ARGS),
        claim="other-claim",
        response=SimpleNamespace(state="COMPLETE", logs=[]),
        full=True,
    )
    assert outcome == source.Stale()
    assert not forwarded.requests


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


# Spellings of the hosts and paths of storage URLs (cf. the plugin's
# `StorageMap.check_spelling()`), against settings with a Node at an `s3`
# prefix and one at an `https` prefix
DIFF_PLACEMENT = {
    "prefix": "s3://work/",
    "nodes": {
        "fi": {"prefix": "s3://fi-work/"},
        "cz": {"prefix": "https://cz.example.org/work/"},
    },
    "default_node": "cz",
}
DIFF_HOSTS = [
    *("s3://fi-work", "S3://FI-WORK", "s3://fi-work.", "s3:/fi-work"),
    *("s3:fi-work", "s3:///fi-work", "s3://u:p@fi-work", "s3://fi-work:9000"),
    *("https://cz.example.org", "https://cz.example.org:443"),
    *("http://cz.example.org", "https://cz.example.org.", "HTTPS://CZ.EXAMPLE.ORG"),
    *("https:\\\\cz.example.org", "https://cz%2eexample.org"),
    *("https://cz.example.org:8443", "ftp://cz.example.org"),
    *("s3://work", "s3://WORK", "s3://work.", "s3:/work", "gs://fi-work"),
]
DIFF_PATHS = [
    *("/x", "/work/x", "/work", "/work/", "//work/x", "/./work/x"),
    *("/work/../x", "/workx/x", "/work%2fx", "/WORK/x", "/", ""),
    *("/a/../work/x", "/work/x?sig=1", "/work;p/x", "/%77ork/x", "/../fi-work/x"),
]


@pytest.mark.parametrize("shared", [False, True])
def test_guard_matches_plugin(shared: bool) -> None:
    """The guard refuses exactly the URLs that the plugin rewrites or rejects.

    Each URL, as proTES relays it, goes through the plugin's `forward` step
    and the guard of later stages (`_acted_on`), so that a plugin release
    that acts on other URLs fails this test.
    """
    settings = {**DIFF_PLACEMENT, "shared_work_dir": shared}
    config = PlacementConfig.model_validate(settings)
    harness = PluginHarness(Placement, config=settings, plugin_id="tes.data.placement")
    owner = Principal(subject="alice", issuer="https://issuer.example.org")
    differences = []
    checked = 0
    for host, path, kind in itertools.product(
        DIFF_HOSTS, DIFF_PATHS, ("inputs", "outputs")
    ):
        task: dict[str, Any] = {
            "executors": [{"image": "alpine", "command": ["true"]}],
            kind: [{"url": f"{host}{path}", "path": "/p"}],
        }
        try:
            relayed = relayed_task(task, prefix="gateway.")
        except (BadRequest, ValueError):
            # not relayed at all (e.g., credentials that can't be removed)
            continue
        url = [*(relayed.inputs or []), *(relayed.outputs or [])][0].url
        task[kind] = [{"url": url, "path": "/p"}]
        try:
            outbound = harness.run_forward(
                make_backend("b", labels={"node": "fi"}), make_inbound(task), owner
            )
            acts = outbound is None or outbound.payload[kind][0]["url"] != url
        except PipelineRejected:
            acts = True
        checked += 1
        if acts != (source._acted_on([url], config) is not None):
            differences.append((kind, url, acts))
    assert differences == []
    assert checked > len(DIFF_HOSTS) * len(DIFF_PATHS)
