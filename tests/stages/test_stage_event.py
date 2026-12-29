"""Tests of the event of finished stages, the answers, and the hooks."""

from collections.abc import Iterator
import dataclasses
import logging
import threading
from typing import Any

from foca.plugins import Plugin, Store
from pydantic import ValidationError
import pytest

from pro_tes.config_models import CustomConfig
from pro_tes.events import delivery
from pro_tes.stages import (
    FIRST,
    HOOK,
    Finish,
    InvalidAnswer,
    NextStage,
    StageFinished,
    TaskStages,
    hooks,
)
from pro_tes.stages.event import parse_answer
from tests.events.test_delivery import WithoutHook, make_host

# Finished remote task with two task logs, of three and one executor logs
REMOTE: dict[str, Any] = {
    "id": "remote-1",
    "state": "EXECUTOR_ERROR",
    "logs": [
        {"logs": [{"exit_code": 0}, {"exit_code": 1}, {"exit_code": 0}]},
        {"logs": [{"exit_code": 0}]},
    ],
}
# Answers given by the fake plugins, by plugin identifier, and their calls
ANSWERS: dict[str, Any] = {}
CALLS: list[tuple[str, StageFinished, Store]] = []


def make_event(**fields: Any) -> StageFinished:
    """Create an event of a finished stage.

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
        "stage": FIRST,
        "number": 0,
        "task": {"executors": [{"image": "alpine", "command": ["true"]}]},
        "remote": REMOTE,
        "full": True,
        "plugins": ["b.stager", "a.stager", "a.stager"],
    }
    return StageFinished(**{**defaults, **fields})


class Stager(Plugin[Any, Any]):
    """Answers finished stages as `ANSWERS` says."""

    def on_request(self, request: Any, ctx: Any) -> None:
        """Do nothing (plugins need a hook of a phase)."""

    def on_stage_finished(self, event: StageFinished, store: Store) -> Any:
        """Record the call, and answer as `ANSWERS` says."""
        CALLS.append((self.id, event, store))
        answer = ANSWERS.get(self.id)
        if isinstance(answer, BaseException):
            raise answer
        return answer


class SlowStager(Stager):
    """Doesn't answer in time."""

    release = threading.Event()

    def on_stage_finished(self, event: StageFinished, store: Store) -> Any:
        """Wait until released."""
        self.release.wait(5)
        return {"keep_executor_logs": [[0], [0]]}


@pytest.fixture(autouse=True)
def answers() -> Iterator[dict[str, Any]]:
    """Answers of the fake plugins of a test."""
    ANSWERS.clear()
    CALLS.clear()
    yield ANSWERS
    ANSWERS.clear()
    CALLS.clear()
    SlowStager.release.set()
    SlowStager.release = threading.Event()
    delivery._calls.forget()


def test_event_read_only() -> None:
    """Events and their data can't be changed; plugins are sorted, unique."""
    task: dict[str, Any] = {"executors": [{"image": "alpine"}]}
    event = make_event(task=task)
    task["executors"][0]["image"] = "evil"
    assert event.task["executors"][0]["image"] == "alpine"
    assert event.plugins == ("a.stager", "b.stager")
    with pytest.raises(dataclasses.FrozenInstanceError):
        event.stage = "other"  # type: ignore[misc]
    with pytest.raises(TypeError):
        event.remote["state"] = "COMPLETE"  # type: ignore[index]


def test_answer_none() -> None:
    """`None` finishes the task as the backend reports it."""
    assert parse_answer(None, REMOTE) == Finish()


def test_answer_keep() -> None:
    """Executor logs to keep, per task log, increasing."""
    answer = parse_answer({"keep_executor_logs": [[1, 2], []]}, REMOTE)
    assert answer == Finish(keep=((1, 2), ()))


@pytest.mark.parametrize(
    "keep",
    [
        "0",
        {"0": [0]},
        [[0]],
        [[0], [0], [0]],
        [[0, 3], [0]],
        [[-1], [0]],
        [[1, 0], [0]],
        [[0, 0], [0]],
        [[True], [0]],
        [["0"], [0]],
        [[0.0], [0]],
        [7, [0]],
        ["01", [0]],
    ],
)
def test_answer_keep_invalid(keep: Any) -> None:
    """Edits other than removing executor logs are refused."""
    with pytest.raises(InvalidAnswer):
        parse_answer({"keep_executor_logs": keep}, REMOTE)


def test_answer_next_stage() -> None:
    """Another stage, with its name and a writable copy of its task."""
    task = {"executors": [{"image": "alpine", "command": ["true"]}]}
    answer = parse_answer({"next_stage": {"name": "normal", "task": task}}, REMOTE)
    assert answer == NextStage(name="normal", task=task)
    assert isinstance(answer, NextStage)
    assert answer.task is not task


@pytest.mark.parametrize(
    "answer",
    [
        "next",
        [],
        {},
        {"keep_executor_logs": [[0], [0]], "next_stage": {}},
        {"other": 1},
        {"next_stage": "normal"},
        {"next_stage": {"name": "normal"}},
        {"next_stage": {"name": "normal", "task": {}, "x": 1}},
        {"next_stage": {"name": FIRST, "task": {}}},
        {"next_stage": {"name": "Normal", "task": {}}},
        {"next_stage": {"name": "n" * 33, "task": {}}},
        {"next_stage": {"name": 1, "task": {}}},
        {"next_stage": {"name": "normal", "task": []}},
    ],
)
def test_answer_invalid(answer: Any) -> None:
    """Answers of other forms are refused."""
    with pytest.raises(InvalidAnswer):
        parse_answer(answer, REMOTE)


def test_ask_first_answer_wins() -> None:
    """Plugins are asked in turn, sorted, until one answers other than `None`.

    Plugins without the hook, and those that didn't run, aren't asked; each
    gets its own store.
    """
    host = make_host(
        {
            "c.stager": Stager,
            "b.stager": Stager,
            "a.stager": Stager,
            "none": WithoutHook,
        }
    )
    ANSWERS["b.stager"] = {"keep_executor_logs": [[0], [0]]}
    ANSWERS["c.stager"] = {"keep_executor_logs": [[1], [0]]}
    asked = hooks.ask(
        host, ["c.stager", "b.stager", "a.stager", "none"], make_event(), 5
    )
    assert asked == hooks.Asked(Finish(keep=((0,), (0,))))
    assert [plugin_id for plugin_id, _, _ in CALLS] == ["a.stager", "b.stager"]
    assert CALLS[0][2] is not CALLS[1][2]
    host.close()


def test_ask_without_answer() -> None:
    """Without an answer other than `None`, the task finishes."""
    host = make_host({"a.stager": Stager})
    assert hooks.ask(host, ["a.stager"], make_event(), 5) == hooks.Asked(Finish())
    assert hooks.ask(host, [], make_event(), 5) == hooks.Asked(Finish(), asked=False)
    host.close()


def test_ask_plugin_without_hook(caplog: pytest.LogCaptureFixture) -> None:
    """A plugin without the hook isn't asked; it fails if it had the hook before."""
    host = make_host({"none": WithoutHook})
    asked = hooks.ask(host, ["none"], make_event(), 5)
    assert asked == hooks.Asked(Finish(), asked=False)
    assert "no longer defines" not in caplog.text
    asked = hooks.ask(host, ["none"], make_event(), 5, hooked=True)
    assert asked == hooks.Asked(Finish(), failed=True)
    assert "Plugin 'none' no longer defines" in caplog.text
    host.close()


def test_ask_plugin_not_loaded(caplog: pytest.LogCaptureFixture) -> None:
    """A plugin that isn't loaded counts as failed, as it can't answer."""
    host = make_host({"a.stager": Stager})
    asked = hooks.ask(host, ["a.stager", "x"], make_event(), 5)
    assert asked == hooks.Asked(Finish(), failed=True)
    assert "Plugin 'x' not loaded" in caplog.text
    host.close()


@pytest.mark.parametrize(
    "answer", [RuntimeError("plugin bug"), SystemExit(1), {"keep_executor_logs": "x"}]
)
def test_ask_errors_isolated(answer: Any, caplog: pytest.LogCaptureFixture) -> None:
    """Errors and invalid answers are logged, without the event; the next is asked."""
    host = make_host({"a.stager": Stager, "b.stager": Stager})
    ANSWERS["a.stager"] = answer
    ANSWERS["b.stager"] = {"next_stage": {"name": "normal", "task": {}}}
    with caplog.at_level(logging.WARNING, logger="pro_tes.stages.hooks"):
        result = hooks.ask(host, ["a.stager", "b.stager"], make_event(), 5)
    assert result == hooks.Asked(NextStage(name="normal", task={}), failed=True)
    assert "'a.stager' failed on stage 'first'" in caplog.text
    assert "alice" not in caplog.text
    host.close()


def test_ask_timeout(caplog: pytest.LogCaptureFixture) -> None:
    """Calls are abandoned after the timeout; their late answer is ignored."""
    host = make_host({"a.slow": SlowStager, "b.stager": Stager})
    with caplog.at_level(logging.WARNING, logger="pro_tes.stages.hooks"):
        asked = hooks.ask(host, ["a.slow", "b.stager"], make_event(), 0.2)
    assert asked == hooks.Asked(Finish(), failed=True)
    assert "'a.slow' failed" in caplog.text
    assert [plugin_id for plugin_id, _, _ in CALLS] == ["b.stager"]
    SlowStager.release.set()
    host.close()


def test_stage_plugins(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tasks get stages only if a plugin class defines the hook."""
    monkeypatch.setattr(hooks, "plugin_classes", lambda: (None, {"x": Stager}))
    assert hooks.stage_plugins() == ["x"]
    monkeypatch.setattr(hooks, "plugin_classes", lambda: (None, {"x": WithoutHook}))
    assert not hooks.stage_plugins()
    assert hooks.has_hook(Stager) and HOOK == "on_stage_finished"


def test_stage_plugins_without_classes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Plugin classes that can't be read give no stages, logged."""

    def fail() -> Any:
        raise RuntimeError("bad config")

    monkeypatch.setattr(hooks, "plugin_classes", fail)
    assert not hooks.stage_plugins()
    assert "tasks get no stages" in caplog.text


def test_config() -> None:
    """Two stages and 5 seconds by default; limits and unknown keys checked."""
    assert CustomConfig().task_stages == TaskStages(max_stages=2, timeout=5.0)
    for invalid in ({"max_stages": 0}, {"max_stages": 11}, {"timeout": 0}, {"x": 1}):
        with pytest.raises(ValidationError):
            TaskStages.model_validate(invalid)
