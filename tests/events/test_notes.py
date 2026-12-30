"""Tests of the notes that plugins answer events of finished tasks with (#639).

Plugins may answer `on_task_finished` with a small JSON object, which proTES
keeps in the usage record of the task (`plugin_notes`), with accounting
on, and serves to the task's owner only. The event has the tool of the
task. Plugins that learn from the finished tasks of all users and keep data
need a keyed store.
"""

from collections.abc import Iterator
import dataclasses
import logging
from typing import Any, ClassVar

from foca import get_collection, get_custom_config
from foca.plugins import Plugin, PluginHost, Store
from foca.plugins.config import PluginsConfig
from pymongo.collection import Collection
from pymongo.errors import OperationFailure, ServerSelectionTimeoutError
import pytest

from pro_tes.accounting import Accounting, ExecutionReports
from pro_tes.accounting.notes import (
    NOTES_FIELD,
    note_key,
    served_notes,
    store_notes,
)
from pro_tes.accounting.report import task_usage
from pro_tes.accounting.reports import shared_tool
from pro_tes.accounting.tool import task_tool
from pro_tes.config_models import CustomConfig
from pro_tes.events import (
    HOOK,
    TaskEvents,
    TaskFinished,
    check_store_key_secret,
    deliver,
    note_json,
    source,
)
from pro_tes.events.delivery import LEARNING_HOOKS
from pro_tes.stages.hooks import HOOK as STAGE_HOOK
from tests.conftest import DB
from tests.events.test_delivery import (
    Failing,
    Recorder,
    WithoutHook,
    make_event,
    make_host,
)
from tests.events.test_source import TASK_ID, finished_task, forget_told, use_host
from tests.tasks.test_track_task_progress import ARGS, FakeClient, run

# Marker in notes that must never be logged
MARKER = "note-content-4711"
TOOL: dict[str, Any] = {
    "name": "bwa",
    "repository": "quay.io/biocontainers/bwa",
    "version": "0.7.17",
    "package_version": None,
    "identifiers": ["https://bio.tools/bwa", "docker://quay.io/biocontainers/bwa"],
}


class Noting(Recorder):
    """Answers with the note of the class (`ANSWER`)."""

    ANSWER: ClassVar[Any] = {"grade": "C", "secret": MARKER}

    def on_task_finished(self, event: TaskFinished, store: Store) -> Any:
        """Record the event, and answer with the note."""
        super().on_task_finished(event, store)
        return type(self).ANSWER


class Other(Noting):
    """Answers with another note."""

    ANSWER: ClassVar[Any] = {"other": True}


class Keeping(Noting):
    """Declares stored data."""

    data_stored: ClassVar[tuple[str, ...]] = ("values per tool and owner (hashed)",)


class KeepingWithoutHook(WithoutHook):
    """Declares stored data, without the hook."""

    data_stored: ClassVar[tuple[str, ...]] = ("geolocations",)


class KeepingStages(KeepingWithoutHook):
    """Declares stored data, and defines only the hook `on_stage_finished`."""

    def on_stage_finished(self, event: Any, store: Store) -> None:
        """Finish the task as it is."""


@pytest.fixture(autouse=True)
def answer() -> Iterator[None]:
    """Reset the answers of the fake plugins."""
    yield
    Noting.ANSWER = {"grade": "C", "secret": MARKER}
    Other.ANSWER = {"other": True}


@pytest.fixture
def noting(monkeypatch: pytest.MonkeyPatch) -> Iterator[PluginHost]:
    """Plugin host of the worker, with plugins that answer with notes.

    The identifier of one has dots, as those of distributions do.
    """
    plugin_host = make_host(
        {"generic.metrics.label": Noting, "other": Other, "bad": Failing}
    )
    use_host(monkeypatch, plugin_host)
    yield plugin_host
    plugin_host.close()


def protes_logs(caplog: pytest.LogCaptureFixture) -> str:
    """Get the messages that proTES logged in a test.

    Not those of libraries (e.g., pymongo's command logs, which may hold
    documents, at level DEBUG).

    Args:
        caplog: Log capture fixture of the test.

    Returns:
        The messages, one per line.
    """
    return "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("pro_tes")
    )


def events(got: list[tuple[str, TaskFinished, Store]]) -> list[TaskFinished]:
    """Get the events that the plugin `generic.metrics.label` got.

    Args:
        got: Events got by the fake plugins.

    Returns:
        The events, in order.
    """
    return [
        event for plugin_id, event, _ in got if plugin_id == "generic.metrics.label"
    ]


def usage() -> Collection[dict[str, Any]]:
    """Get the collection of the usage records (in an app context).

    Returns:
        The collection.
    """
    return get_collection(DB, "usage")


def notes() -> dict[str, Any]:
    """Get the notes of the usage record of the task, as served.

    Returns:
        The notes, by plugin identifier.
    """
    served = task_usage(usage(), TASK_ID)
    assert served is not None
    return served[NOTES_FIELD]


# Event


def test_event_tool() -> None:
    """Events have the tool of the task, read-only; `None` if unknown."""
    event = make_event(tool=TOOL)
    assert event.tool is not None
    assert event.tool["identifiers"] == tuple(TOOL["identifiers"])
    with pytest.raises(TypeError):
        event.tool["version"] = "1.0"  # type: ignore[index]
    assert make_event().tool is None
    assert make_event(tool="bwa").tool is None


def test_direct_event_tool_copied() -> None:
    """The tool of events created without `create` is a read-only copy."""
    tool = {**TOOL, "identifiers": list(TOOL["identifiers"])}
    event = dataclasses.replace(make_event(), tool=tool)
    tool["identifiers"].append("changed")
    assert event.tool is not None
    assert len(event.tool["identifiers"]) == 2


# Delivery


def test_answers_collected() -> None:
    """Answers of hooks that returned in time, `None` included, by plugin."""
    Other.ANSWER = None
    host = make_host({"note": Noting, "other": Other, "bad": Failing})
    answers: dict[str, Any] = {}
    assert deliver(host, make_event(), timeout=5, answers=answers) == 2
    host.close()
    assert answers == {"note": Noting.ANSWER, "other": None}


@pytest.mark.parametrize(
    ("answer", "note"),
    [
        ({}, "{}"),
        ({"a": [1, 2.5, None, True], "b": "ü"}, '{"a":[1,2.5,null,true],"b":"ü"}'),
        (None, None),
    ],
)
def test_note_json(answer: Any, note: str | None) -> None:
    """Notes are compact JSON, not ASCII-escaped; `None` gives none."""
    assert note_json("p", "T", answer, 2048) == note


def test_note_json_size(caplog: pytest.LogCaptureFixture) -> None:
    """Notes may have at most the maximum size, in bytes of UTF-8."""
    # 8 bytes for `{"a":""}`, 2 bytes per "ü"
    assert note_json("p", "T", {"a": "ü" * 4}, 16) == '{"a":"üüüü"}'
    assert note_json("p", "T", {"a": "ü" * 5}, 17) is None
    assert "18 bytes, more than 17" in caplog.text
    assert "ü" not in caplog.text


@pytest.mark.parametrize(
    "answer",
    [
        [MARKER],
        MARKER,
        42,
        {"a": {MARKER}},
        {"a": float("nan")},
        {"a": object()},
        {"a": "\ud800"},
    ],
)
def test_note_json_invalid(answer: Any, caplog: pytest.LogCaptureFixture) -> None:
    """Answers other than JSON objects are logged, without content, and dropped."""
    with caplog.at_level(logging.DEBUG, logger="pro_tes"):
        assert note_json("plugin.x", "TASK9", answer, 2048) is None
    assert "Note of plugin 'plugin.x' on finished task 'TASK9' dropped" in caplog.text
    assert MARKER not in protes_logs(caplog)


def test_note_json_recursive(caplog: pytest.LogCaptureFixture) -> None:
    """Answers that refer to themselves are invalid."""
    answer: dict[str, Any] = {}
    answer["self"] = answer
    assert note_json("p", "T", answer, 2048) is None
    assert "dropped: not JSON" in caplog.text


def test_max_note_size_config() -> None:
    """The maximum size of notes is 2 KiB by default, configurable."""
    assert TaskEvents().max_note_size == 2048
    assert TaskEvents(max_note_size=65536).max_note_size == 65536
    for invalid in (1, 65537):
        with pytest.raises(ValueError, match="max_note_size"):
            TaskEvents(max_note_size=invalid)


# Store


def test_store_notes(app: Any) -> None:
    """Notes replace those of the same plugins; `None` removes; others stay.

    One entry per plugin, under the hexadecimal UTF-8 of its identifier.
    """
    with app.app.app_context():
        collection = usage()
        collection.insert_one({"_id": "T1", "user_id": "alice"})
        store_notes(collection, "T1", {"a.b": '{"x":1}', "c": '{"y":2}'})
        store_notes(collection, "T1", {"a.b": '{"x":3}', "d": None})
        record = collection.find_one({"_id": "T1"})
        assert record is not None
        assert record[NOTES_FIELD] == {
            "612e62": {"plugin": "a.b", "note": '{"x":3}'},
            "63": {"plugin": "c", "note": '{"y":2}'},
        }
        assert served_notes(record) == {"a.b": {"x": 3}, "c": {"y": 2}}
        store_notes(collection, "T1", {"c": None})
        record = collection.find_one({"_id": "T1"})
        assert record is not None
        assert served_notes(record) == {"a.b": {"x": 3}}
        store_notes(collection, "T1", {})
        store_notes(collection, "NONE", {"a.b": "{}"})
        assert collection.find_one({"_id": "NONE"}) is None


def test_note_key() -> None:
    """Keys of notes have no dots or `$`, and differ per plugin."""
    keys = {note_key(plugin_id) for plugin_id in ("a.b", "a_b", "$a", "ü")}
    assert len(keys) == 4
    assert not any("." in key or "$" in key for key in keys)


def test_served_notes_invalid(caplog: pytest.LogCaptureFixture) -> None:
    """Invalid entries are left out."""
    record = {
        "_id": "T1",
        NOTES_FIELD: {
            note_key("a"): {"plugin": "a", "note": '{"n":2}'},
            note_key("b"): {"plugin": "b", "note": f"{MARKER}"},
            note_key("c"): {"plugin": "c", "note": "[1]"},
            note_key("e"): {"plugin": "other", "note": "{}"},
            "31": {"plugin": 1, "note": "{}"},
            note_key("d"): {"plugin": "d", "note": {}},
            "x": "entry",
        },
    }
    assert served_notes(record) == {"a": {"n": 2}}
    assert "Invalid note of plugin 'b'" in caplog.text
    assert MARKER not in protes_logs(caplog)
    assert served_notes({}) == {}
    assert served_notes({NOTES_FIELD: ["x"]}) == {}


# Source


def test_notes_kept(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    noting: PluginHost,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With accounting, notes are kept in the record, under the plugin's id.

    Failing plugins give none; nothing of the notes is logged.
    """
    finished_task(tasks, client_class)
    with caplog.at_level(logging.DEBUG, logger="pro_tes"):
        run()
    assert notes() == {"generic.metrics.label": Noting.ANSWER, "other": Other.ANSWER}
    assert MARKER not in protes_logs(caplog)


def test_notes_replaced_on_redelivery(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    noting: PluginHost,
) -> None:
    """An event delivered again replaces the notes; `None` removes one.

    Invalid answers keep the earlier note. The record is replaced too (the
    poll is run again), and keeps the notes until the plugins answer.
    """
    finished_task(tasks, client_class)
    run()
    Noting.ANSWER = {"grade": "D"}
    Other.ANSWER = [1]
    # as if MongoDB failed right after the plugins were called
    forget_told(tasks)
    run()
    assert notes() == {
        "generic.metrics.label": {"grade": "D"},
        "other": {"other": True},
    }
    record = usage().find_one({"_id": TASK_ID})
    assert record is not None
    assert sorted(entry["plugin"] for entry in record[NOTES_FIELD].values()) == [
        "generic.metrics.label",
        "other",
    ]
    Noting.ANSWER = None
    forget_told(tasks)
    run()
    assert notes() == {"other": {"other": True}}


def test_notes_kept_when_record_replaced(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    noting: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A record replaced without telling the plugins again keeps the notes."""
    finished_task(tasks, client_class)
    run()
    monkeypatch.setattr(source, "deliver", lambda *args, **kwargs: 0)
    # as if the results still had to be stored
    tasks.update_one(
        {},
        {
            "$set": {source.MISSING_FIELD: source.MISSING_RESULTS},
            "$unset": {source.DONE_FIELD: ""},
        },
    )
    usage().update_one({}, {"$set": {"state": "replaced"}})
    run()
    record = usage().find_one({"_id": TASK_ID})
    assert record is not None
    assert record["state"] == "COMPLETE"
    assert notes() == {"generic.metrics.label": Noting.ANSWER, "other": Other.ANSWER}


def test_notes_size_from_config(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    noting: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Notes larger than `custom.task_events.max_note_size` are dropped."""
    monkeypatch.setattr(
        get_custom_config(CustomConfig).task_events, "max_note_size", 14
    )
    finished_task(tasks, client_class)
    run()
    # `{"other":true}` has 14 bytes
    assert notes() == {"other": {"other": True}}
    assert "Note of plugin 'generic.metrics.label'" in caplog.text
    assert MARKER not in protes_logs(caplog)


def test_notes_not_kept_without_accounting(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    noting: PluginHost,
    got: list[tuple[str, TaskFinished, Store]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without accounting, there is no record, and notes aren't kept."""
    store: list[Any] = []
    monkeypatch.setattr(source, "store_notes", lambda *args: store.append(args))
    finished_task(tasks, client_class)
    run()
    assert len(events(got)) == 1
    assert not store
    assert usage().count_documents({}) == 0


def test_notes_not_kept_without_record(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    noting: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With accounting, but no record (e.g., it failed), notes aren't kept."""
    finished_task(tasks, client_class)
    monkeypatch.setattr(
        "pro_tes.tasks.track_task_progress.finished_usage", lambda **kwargs: None
    )
    store: list[Any] = []
    monkeypatch.setattr(source, "store_notes", lambda *args: store.append(args))
    run()
    assert not store
    assert usage().count_documents({}) == 0


def test_notes_database_error(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    noting: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Errors of MongoDB when keeping notes are logged; the task is notified."""
    finished_task(tasks, client_class)

    def fail(*args: Any) -> None:
        """Fail as MongoDB would."""
        raise OperationFailure(f"failed {MARKER}")

    monkeypatch.setattr(source, "store_notes", fail)
    run()
    assert "Notes of plugins not kept: OperationFailure" in caplog.text
    assert MARKER not in protes_logs(caplog)
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    assert isinstance(document["tracking"]["finished_notified"], float)


def test_notes_unreachable_database(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    noting: PluginHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If MongoDB can't be reached when keeping notes, the poll is retried."""
    finished_task(tasks, client_class)

    def fail(*args: Any) -> None:
        """Fail as an unreachable MongoDB would."""
        raise ServerSelectionTimeoutError("unreachable")

    run()
    tasks.update_one({}, {"$unset": {source.NOTIFIED_FIELD: ""}})
    monkeypatch.setattr(source, "store_notes", fail)
    with pytest.raises(ServerSelectionTimeoutError):
        source.notify_finished(
            collection=tasks,
            worker_id=ARGS["worker_id"],
            response=None,
            backend=ARGS["remote_host"],
        )


@pytest.mark.parametrize("recorded", [True, False])
def test_event_tool_of_record(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    app: Any,
    noting: PluginHost,
    got: list[tuple[str, TaskFinished, Store]],
    recorded: bool,
) -> None:
    """The event has the tool of the usage record, stored or computed."""
    get_custom_config(CustomConfig).accounting = Accounting(enabled=recorded)
    finished_task(tasks, client_class)
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {
            "$set": {
                "task.executors": [{"image": "quay.io/biocontainers/bwa:0.7.17--h1"}],
                "task.tags": {"biotools_id": "bwa"},
            }
        },
    )
    run()
    (event,) = events(got)
    assert event.tool is not None
    assert event.tool["identifiers"][0] == "https://bio.tools/bwa"
    assert event.tool["version"] == "0.7.17"


@pytest.mark.parametrize("recorded", [True, False])
def test_event_tool_untrusted_image(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    app: Any,
    noting: PluginHost,
    got: list[tuple[str, TaskFinished, Store]],
    recorded: bool,
) -> None:
    """Tools of images outside the trusted namespaces aren't in events.

    As in execution reports: their names and tags may name users.
    """
    get_custom_config(CustomConfig).accounting = Accounting(enabled=recorded)
    finished_task(tasks, client_class)
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {
            "$set": {
                "task.executors": [{"image": "ghcr.io/alice/cohort-x:run-1"}],
                "task.tags": {"biotools_id": "bwa"},
            }
        },
    )
    run()
    (event,) = events(got)
    assert event.tool is None


def test_event_tool_identifiers_of_listed_tags(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    noting: PluginHost,
    got: list[tuple[str, TaskFinished, Store]],
) -> None:
    """Events have the identifiers of the tags listed for reports only."""
    accounting.reports.tags = []
    finished_task(tasks, client_class)
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {
            "$set": {
                "task.executors": [{"image": "quay.io/biocontainers/bwa:0.7.17--h1"}],
                "task.tags": {"biotools_id": "bwa"},
            }
        },
    )
    run()
    (event,) = events(got)
    assert event.tool is not None
    assert event.tool["identifiers"] == ("docker://quay.io/biocontainers/bwa",)


@pytest.mark.parametrize("state", ["EXECUTOR_ERROR", "SYSTEM_ERROR"])
def test_event_tool_completed_only(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    accounting: Accounting,
    noting: PluginHost,
    got: list[tuple[str, TaskFinished, Store]],
    state: str,
) -> None:
    """Tasks that didn't complete give events without tool.

    Their image may not exist, with any text in its name, also in a trusted
    namespace.
    """
    finished_task(tasks, client_class)
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]},
        {"$set": {"task.executors": [{"image": "ubuntu:alice-smith"}]}},
    )
    client_class.states = [state]
    run()
    (event,) = events(got)
    assert event.state == state
    assert event.tool is None


def test_shared_tool_without_name() -> None:
    """Recorded tools without name or identifiers are not shared."""
    tool = task_tool({"executors": [{"image": "ubuntu:24.04"}]})
    assert tool is not None
    config = ExecutionReports()
    assert shared_tool(tool, config) is not None
    assert shared_tool({**tool, "name": None}, config) is None
    assert shared_tool({**tool, "identifiers": None}, config) is None
    assert shared_tool("ubuntu", config) is None


def test_event_without_tool(
    tasks: Collection[dict[str, Any]],
    client_class: type[FakeClient],
    noting: PluginHost,
    got: list[tuple[str, TaskFinished, Store]],
) -> None:
    """Tasks whose tool is unknown give events without tool."""
    finished_task(tasks, client_class)
    tasks.update_one(
        {"worker_id": ARGS["worker_id"]}, {"$unset": {"task.executors": ""}}
    )
    run()
    (event,) = events(got)
    assert event.tool is None


# Key secret of the store


def plugins_config(store: dict[str, Any] | None = None, **available: Any) -> Any:
    """Get a plugin configuration.

    Args:
        store: Defaults of the store, if any.
        **available: Entries of `plugins.available`, by identifier.

    Returns:
        The configuration.
    """
    return PluginsConfig.model_validate(
        {
            "defaults": {"store": store or {}},
            "available": available,
            "pipeline": [{"id": "step", "plugin": next(iter(available))}],
        }
    )


CLASSES: dict[str, type[Plugin[Any, Any]]] = {
    "keep": Keeping,
    "geo": KeepingWithoutHook,
    "note": Noting,
}


@pytest.fixture
def no_env_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """No key secret in the environment."""
    monkeypatch.delenv("FOCA_PLUGINS_STORE_KEY_SECRET", raising=False)


def test_key_secret_required(no_env_secret: None) -> None:
    """Plugins with the hook and stored data need a key secret.

    Not those without the hook, or without stored data.
    """
    conf = plugins_config(keep={}, geo={}, note={})
    with pytest.raises(RuntimeError, match=r"Plugins keep learn from") as error:
        check_store_key_secret(conf, CLASSES)
    assert "geo" not in str(error.value)
    assert "FOCA_PLUGINS_STORE_KEY_SECRET" in str(error.value)
    check_store_key_secret(plugins_config(geo={}, note={}), {"geo": CLASSES["geo"]})


def test_key_secret_required_stages(no_env_secret: None) -> None:
    """Plugins with only the hook of finished stages need one, too (#652).

    They see the tasks of all users, with their owners.
    """
    conf = plugins_config(stages={}, geo={})
    classes = {"stages": KeepingStages, "geo": KeepingWithoutHook}
    with pytest.raises(RuntimeError, match=r"Plugins stages learn from"):
        check_store_key_secret(conf, classes)
    check_store_key_secret(
        plugins_config(stages={"store": {"enabled": False}}),
        {"stages": KeepingStages},
    )


def test_learning_hooks() -> None:
    """The check knows both hooks by the names that proTES calls them by."""
    assert LEARNING_HOOKS == (HOOK, STAGE_HOOK)


def test_key_secret_set(no_env_secret: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """A key secret in the config or the environment will do."""
    check_store_key_secret(
        plugins_config({"key_secret": "s3cr3t"}, keep={}), {"keep": Keeping}
    )
    with pytest.raises(RuntimeError):
        check_store_key_secret(
            plugins_config({"key_secret": ""}, keep={}), {"keep": Keeping}
        )
    monkeypatch.setenv("FOCA_PLUGINS_STORE_KEY_SECRET", "s3cr3t")
    check_store_key_secret(plugins_config(keep={}), {"keep": Keeping})


def test_key_secret_store_off(no_env_secret: None) -> None:
    """Plugins whose store is turned off need none."""
    check_store_key_secret(
        plugins_config(keep={"store": {"enabled": False}}), {"keep": Keeping}
    )
    check_store_key_secret(
        plugins_config({"enabled": False}, keep={}), {"keep": Keeping}
    )
    with pytest.raises(RuntimeError):
        check_store_key_secret(
            plugins_config({"enabled": False}, keep={"store": {"enabled": True}}),
            {"keep": Keeping},
        )


def test_check_task_event_stores(
    no_env_secret: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check gets the configuration and classes without loading plugins."""
    monkeypatch.setattr(
        source, "plugin_classes", lambda: (plugins_config(keep={}), {"keep": Keeping})
    )
    with pytest.raises(RuntimeError, match="keep"):
        source.check_task_event_stores()
