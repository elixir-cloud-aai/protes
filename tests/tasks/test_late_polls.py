"""Tests of polls that finish what failed at the end of a task.

The polls run as with a broker (`Broker`), and any single operation of MongoDB
fails at the end of a task (`Failure`).
"""

from collections.abc import Callable, Iterator
from datetime import timedelta
import time
from typing import Any

from foca import get_collection
from foca.plugins import PluginHost
from pymongo.collection import Collection
from pymongo.errors import AutoReconnect, OperationFailure
import pytest
import requests
import tes

from pro_tes.accounting import Accounting
from pro_tes.config_models import Polling
from pro_tes.events import source as event_source
from pro_tes.stages import FIRST, hooks
from pro_tes.stages import source as stage_source
from pro_tes.tasks import track_task_progress as tracking
from pro_tes.utils.db import DbDocumentConnector
from tests.conftest import DB, MONGODB_TEST_URI
from tests.events.test_delivery import GOT, Recorder, make_host
from tests.stages.test_stage_event import ANSWERS, CALLS, Stager
from tests.tasks.test_track_task_progress import (
    ARGS,
    OUTPUT,
    START,
    TRACK,
    FakeClient,
    accounting,
    client_class,
    insert_task,
    polling,
    tasks,
)

__all__ = ["accounting", "client_class", "polling", "tasks"]

Tasks = Collection[dict[str, Any]]
# Operations of collections that the polls use
OPERATIONS = ["find", "find_one", "find_one_and_update", "insert_one", "update_one"]
# Exit codes of the executor logs: one that the plugin with stages hides, and the
# user's
HIDDEN, USER = 10, 20
FINISHED = {"start_time": START, "end_time": START + timedelta(hours=1)}


class Lost(BaseException):
    """The worker process is lost (e.g., killed)."""


class Retried(Exception):
    """The poll is retried: raised instead of Celery's `Retry`."""


class Broker:
    """Runs polls as Celery workers do with their broker.

    Attributes:
        messages: Polls to run: arguments, retries, whether delivered again.
        countdowns: Seconds until each scheduled poll, in order.
    """

    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        """Replace the functions of the Celery task that publish messages."""
        self.messages: list[tuple[dict[str, Any], int, bool]] = []
        self.countdowns: list[int] = []
        self._current: tuple[dict[str, Any], int] = ({}, 0)

        def apply_async(kwargs: dict[str, Any], countdown: int = 0) -> None:
            """Publish a poll."""
            self.messages.append((kwargs, 0, False))
            self.countdowns.append(countdown)

        def retry(**_: Any) -> Retried:
            """Publish a retry of the poll."""
            kwargs, retries = self._current
            self.messages.append((kwargs, retries + 1, False))
            return Retried()

        patch.setattr(TRACK, "apply_async", apply_async)
        patch.setattr(TRACK, "retry", retry)

    def step(self) -> None:
        """Run the next poll; a lost worker's is delivered again."""
        kwargs, retries, redelivered = self.messages.pop(0)
        self._current = (kwargs, retries)
        TRACK.push_request(delivery_info={"redelivered": redelivered}, retries=retries)
        try:
            TRACK.run(**kwargs)
        except Lost:
            self.messages.insert(0, (kwargs, retries, True))
        except (Retried, ValueError):
            pass
        finally:
            TRACK.pop_request()

    def drain(self, limit: int = 40) -> int:
        """Run polls until none is left.

        Args:
            limit: Polls after which the test fails.

        Returns:
            Number of polls run.
        """
        polls = 0
        while self.messages:
            assert polls < limit, "tracking doesn't end"
            self.step()
            polls += 1
        return polls


class Failure:
    """Lets one operation of MongoDB fail, by its number.

    Attributes:
        at: Number of the operation (from 0); none fails if `None`.
        applied: Whether it is applied, and only its answer is lost.
        error: What is raised.
        count: Operations so far.
        failed: Whether the operation failed.
    """

    def __init__(self, patch: pytest.MonkeyPatch, tasks: Tasks) -> None:
        """Wrap the operations of all collections."""
        self.reset(None)
        self._nested = False
        for name in OPERATIONS:
            patch.setattr(type(tasks), name, self._wrap(getattr(type(tasks), name)))

    def reset(
        self,
        at: int | None,
        applied: bool = False,
        error: BaseException | None = None,
    ) -> None:
        """Count from 0, and set which operation fails."""
        self.at, self.applied, self.error = at, applied, error
        self.count = 0
        self.failed = False

    def _wrap(self, operation: Callable[..., Any]) -> Callable[..., Any]:
        """Wrap an operation, so that it fails if it is the one to."""

        def wrapped(collection: Any, *args: Any, **kwargs: Any) -> Any:
            """Count, and run or fail."""
            if self._nested:
                return operation(collection, *args, **kwargs)
            fails = self.count == self.at
            self.count += 1
            self._nested = True
            try:
                if fails and not self.applied:
                    self.failed = True
                    assert self.error is not None
                    raise self.error
                result = operation(collection, *args, **kwargs)
            finally:
                self._nested = False
            if fails:
                self.failed = True
                assert self.error is not None
                raise self.error
            return result

        return wrapped


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch) -> Broker:
    """Broker that the polls are published to."""
    return Broker(monkeypatch)


@pytest.fixture
def failure(monkeypatch: pytest.MonkeyPatch, tasks: Tasks) -> Failure:
    """Failure of an operation of MongoDB; none until it is set."""
    return Failure(monkeypatch, tasks)


@pytest.fixture(autouse=True)
def host(tasks: Tasks, monkeypatch: pytest.MonkeyPatch) -> Iterator[PluginHost]:
    """Plugins: one with the event, and one that hides the first executor log."""
    plugin_host = make_host({"a.stager": Stager, "b.recorder": Recorder})
    classes = {key: loaded.cls for key, loaded in plugin_host.plugins.items()}
    for module in (stage_source, event_source):
        monkeypatch.setattr(module, "get_host", lambda: plugin_host)
    for module in (hooks, event_source):
        monkeypatch.setattr(module, "plugin_classes", lambda: (None, classes))
    ANSWERS["a.stager"] = {"keep_executor_logs": [[1]]}
    GOT.clear()
    yield plugin_host
    ANSWERS.clear()
    CALLS.clear()
    GOT.clear()
    plugin_host.close()


@pytest.fixture(autouse=True)
def finished(client_class: type[FakeClient], monkeypatch: pytest.MonkeyPatch) -> None:
    """The backend serves a finished task with two executor logs, in all views."""
    client_class.full_logs = {
        "logs": [
            tes.ExecutorLog(stdout="hidden", exit_code=HIDDEN),
            tes.ExecutorLog(stdout="out", exit_code=USER),
        ],
        **FINISHED,
    }
    client_class.basic_logs = FINISHED
    get_task = client_class.get_task

    def get_with_logs(self: FakeClient, task_id: str, view: str = "BASIC") -> tes.Task:
        """Get the task, without texts of executor logs unless `FULL`."""
        task = get_task(self, task_id, view)
        if view != "FULL":
            (log,) = task.logs
            log.logs = [tes.ExecutorLog(exit_code=code) for code in (HIDDEN, USER)]
        return task

    monkeypatch.setattr(client_class, "get_task", get_with_logs)


def forgotten(self: FakeClient, task_id: str, view: str = "BASIC") -> tes.Task:
    """Answer that the backend no longer has the task."""
    FakeClient.requested.append(task_id)
    response = requests.Response()
    response.status_code = 404
    raise requests.HTTPError("404", response=response)


def create(tasks: Tasks, broker: Broker, stages: bool = False) -> None:
    """Store a running task, instead of any others, and publish its first poll.

    Args:
        tasks: Database collection of the tasks.
        broker: Broker of the polls.
        stages: Whether the task has stages (then its first executor log is
            hidden).
    """
    tasks.delete_many({})
    get_collection(DB, "usage").delete_many({})
    GOT.clear()
    fields: dict[str, Any] = {
        "tes_endpoint": {
            "host": ARGS["remote_host"],
            "base_path": ARGS["remote_base_path"],
            "task_id": ARGS["remote_task_id"],
        },
        "provenance": {"plugins": {"sha256:1": "a.stager"}},
    }
    if stages:
        fields["stages"] = {
            "number": 0,
            "name": FIRST,
            "identity": {},
            "plugins": ["a.stager"],
        }
    insert_task(tasks, state="RUNNING", **fields)
    broker.messages = [({**ARGS, "poll": None, "previous": None}, 0, False)]
    broker.countdowns.clear()
    FakeClient.requested.clear()


def stored(tasks: Tasks) -> dict[str, Any]:
    """Get the stored task."""
    document = tasks.find_one({"worker_id": ARGS["worker_id"]})
    assert document is not None
    return document


def resume(tasks: Tasks) -> int:
    """Resume the tracking, long after the last poll.

    Returns:
        Number of tasks whose tracking is resumed.
    """
    stale = time.time() - 10**6
    tasks.update_many({}, {"$set": {"tracking.polled_at": stale}})
    resumed: int = tracking.task__resume_tracking.run()
    return resumed


def missing(tasks: Tasks) -> str | None:
    """Get what the stored task still misses, if anything."""
    value: str | None = (stored(tasks).get("tracking") or {}).get("missing")
    return value


def check_finished(tasks: Tasks, stages: bool, texts: bool = True) -> None:
    """Check that the task is stored with all that it should have.

    Args:
        tasks: Database collection of the tasks.
        stages: Whether the task has stages.
        texts: Whether the texts of the executor logs must be there (polls whose
            worker was lost are run again without them).
    """
    task = stored(tasks)["task"]
    assert task["state"] == "COMPLETE"
    (log,) = task["logs"]
    assert [output["url"] for output in log["outputs"]] == [OUTPUT.url]
    codes = [item["exit_code"] for item in log["logs"]]
    if texts:
        assert codes == ([USER] if stages else [HIDDEN, USER])
        assert log["logs"][-1]["stdout"] == "out"
    elif stages:
        # none if no plugin could judge them
        assert HIDDEN not in codes
    assert missing(tasks) is None
    assert "late_polls" not in stored(tasks)["tracking"]
    (record,) = get_collection(DB, "usage").find({})
    assert record["state"] == "COMPLETE"
    assert record["wall_seconds"] == 3600


def told_unmarked(tasks: Tasks) -> int:
    """Count the events that plugins got without the task being marked so."""
    marked = "finished_notified" in (stored(tasks).get("tracking") or {})
    return 0 if marked else len(GOT)


@pytest.mark.parametrize("then", ["retried", "redelivered", "resumed", "unavailable"])
@pytest.mark.parametrize("applied", [False, True], ids=["refused", "answer-lost"])
@pytest.mark.parametrize("stages", [False, True], ids=["plain", "stages"])
def test_any_failure_at_the_end(
    tasks: Tasks,
    accounting: Accounting,
    broker: Broker,
    failure: Failure,
    then: str,
    applied: bool,
    stages: bool,
) -> None:
    """Whichever operation of MongoDB fails once, nothing of a task is lost.

    The poll is retried, or delivered again as its worker was lost instead, or its
    retry is lost and the tracking resumed, or the retry gets no answer of the
    backend. The plugins are told once, or again if the failure was between
    telling them and marking the task.
    """
    error: BaseException = Lost() if then == "redelivered" else AutoReconnect("down")
    at = 0
    while True:
        create(tasks, broker, stages)
        failure.reset(at, applied, error)
        broker.step()
        if not failure.failed:
            break
        again = told_unmarked(tasks)
        if then == "resumed":
            broker.messages.clear()
            # nothing to resume if only the last answer was lost
            assert resume(tasks) == 1 or (applied and len(GOT) == 1)
        elif then == "unavailable":
            FakeClient.states = [None, "COMPLETE"]
        broker.drain()
        FakeClient.states = ["COMPLETE"]
        check_finished(tasks, stages, texts=then != "redelivered")
        assert [event.state for _, event, _ in GOT] == ["COMPLETE"] * (1 + again)
        assert GOT[-1][1].run_seconds == 3600
        assert resume(tasks) == 0
        at += 1
    # all operations of the poll failed once
    assert at == failure.count >= 10


@pytest.mark.parametrize("stages", [False, True], ids=["plain", "stages"])
@pytest.mark.parametrize("applied", [False, True], ids=["refused", "answer-lost"])
@pytest.mark.parametrize("recorded", [False, True], ids=["computed", "recorded"])
def test_backend_forgets_finished_task(
    tasks: Tasks,
    accounting: Accounting,
    broker: Broker,
    failure: Failure,
    monkeypatch: pytest.MonkeyPatch,
    stages: bool,
    applied: bool,
    recorded: bool,
) -> None:
    """The plugins are told once if the backend forgot the task after a failure.

    The number of polls is limited, and the task keeps its state. What was
    stored stays; the event has the run time if the task or its record has.
    """
    accounting.enabled = recorded
    at = 0
    outcomes = set()
    while True:
        create(tasks, broker, stages)
        failure.reset(at, applied, AutoReconnect("down"))
        at += 1
        broker.step()
        if not failure.failed:
            break
        if stored(tasks)["task"]["state"] == "RUNNING":
            # tracked on as any unfinished task (cf. `max_gone_time`)
            continue
        again = told_unmarked(tasks)
        results = missing(tasks) != tracking.MISSING_RESULTS
        with monkeypatch.context() as patch:
            patch.setattr(FakeClient, "get_task", forgotten)
            broker.drain()
            assert resume(tasks) == 0
        task = stored(tasks)["task"]
        assert task["state"] == "COMPLETE"
        assert bool(task["logs"][0]["outputs"]) == results
        assert len(GOT) == 1 + again
        assert GOT[-1][1].run_seconds == (3600 if results or recorded else None)
        assert missing(tasks) is None
        outcomes.add(results)
    # tasks with stages are stored in one write
    assert outcomes == ({True} if stages else {True, False})


@pytest.fixture
def without_results(
    tasks: Tasks, broker: Broker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A finished task whose logs and outputs couldn't be stored; its retry waits."""
    create(tasks, broker)
    with monkeypatch.context() as patch:

        def fail(*args: Any, **kwargs: Any) -> None:
            """Fail as while MongoDB elects another primary."""
            raise AutoReconnect("stepped down")

        patch.setattr(DbDocumentConnector, "update_if", fail)
        broker.step()
    assert stored(tasks)["task"]["state"] == "COMPLETE"
    assert not stored(tasks)["task"]["logs"][0]["outputs"]
    assert missing(tasks) == tracking.MISSING_RESULTS
    assert not GOT


@pytest.mark.parametrize("answer", ["unavailable", "RUNNING", "SYSTEM_ERROR"])
@pytest.mark.parametrize("lost", [False, True], ids=["tracked", "polls-lost"])
def test_late_polls_limited(
    tasks: Tasks,
    without_results: None,
    broker: Broker,
    polling: Polling,
    caplog: pytest.LogCaptureFixture,
    answer: str,
    lost: bool,
) -> None:
    """A backend that never serves the finished task isn't polled forever.

    Also not if each poll is lost, and resumed. The task keeps the state that its
    owner has seen, and the plugins are told, without run time.
    """
    FakeClient.states = [None if answer == "unavailable" else answer]
    FakeClient.requested.clear()
    if lost:
        while broker.messages:
            broker.step()
            if broker.messages:
                broker.messages.clear()
                assert resume(tasks) == 1
    else:
        broker.drain()
        assert broker.countdowns[0] == 2 * polling.wait
        assert broker.countdowns[-1] == polling.max_wait
        assert sum(broker.countdowns) < 7200
    assert len(FakeClient.requested) == tracking.MAX_LATE_POLLS
    assert stored(tasks)["task"]["state"] == "COMPLETE"
    ((_, event, _),) = GOT
    assert (event.state, event.run_seconds) == ("COMPLETE", None)
    assert "Logs and outputs of the finished task not stored" in caplog.text
    assert missing(tasks) is None
    assert resume(tasks) == 0


def test_full_view_keeps_disagreeing(
    tasks: Tasks, without_results: None, broker: Broker
) -> None:
    """If only the view `FULL` never fits, its outputs are stored without it."""
    FakeClient.full_state = "RUNNING"
    broker.drain()
    task = stored(tasks)["task"]
    assert task["state"] == "COMPLETE"
    assert task["logs"][0]["outputs"]
    assert "stdout" not in task["logs"][0]["logs"][1]
    assert len(GOT) == 1
    assert missing(tasks) is None


def test_backend_never_returns_logs(
    tasks: Tasks,
    without_results: None,
    broker: Broker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task that its backend serves without logs ends at once."""

    def get_task(self: FakeClient, task_id: str, view: str = "BASIC") -> tes.Task:
        """Get the task without logs."""
        return tes.Task(id=task_id, state="COMPLETE", logs=None)

    monkeypatch.setattr(FakeClient, "get_task", get_task)
    assert broker.drain() == 1
    assert len(GOT) == 1
    assert missing(tasks) is None
    assert resume(tasks) == 0


@pytest.mark.parametrize("known", [False, True])
def test_canceled_task(
    tasks: Tasks,
    broker: Broker,
    failure: Failure,
    monkeypatch: pytest.MonkeyPatch,
    known: bool,
) -> None:
    """A canceled task whose end can't be stored at first ends as `CANCELED`.

    Also if its backend then no longer has it.
    """
    FakeClient.states = ["CANCELED"]
    at = 0
    while True:
        create(tasks, broker)
        tasks.update_one(
            {},
            {
                "$set": {
                    "task.state": "CANCELING",
                    "tracking.canceled_at": time.time(),
                }
            },
        )
        failure.reset(at, error=AutoReconnect("down"))
        at += 1
        broker.step()
        if not failure.failed:
            break
        final = stored(tasks)["task"]["state"] == "CANCELED"
        with monkeypatch.context() as patch:
            if not known:
                patch.setattr(FakeClient, "get_task", forgotten)
            broker.drain()
        assert stored(tasks)["task"]["state"] == "CANCELED"
        # no event if proTES ended the tracking itself
        assert bool(GOT) == (known or final)
        assert missing(tasks) is None
        assert resume(tasks) == 0


@pytest.mark.parametrize(
    "fields",
    [
        # with the event, and without a plugin that gets it
        {"tracking": {"finished_attempts": 1, "finished_notified": 1.0}},
        {"tracking": {"claim": "c", "poll": "p"}},
        # whose logs or event were lost
        {"tracking": {"claim": "c", "poll": "p", "finished_attempts": 1}},
        # with stages
        {
            "stages": {
                "number": 0,
                "name": FIRST,
                "finishing": "remote-1",
                "end": {"state": "COMPLETE", "keep": None, "judged": False},
            }
        },
        # before 0.6.0, or whose tracking proTES ended
        {},
        {"tracking": {"poll": "ended", "finished_at": 1.0}},
    ],
)
def test_finished_by_earlier_version(
    tasks: Tasks, broker: Broker, fields: dict[str, Any]
) -> None:
    """Tasks that 0.11.0 finished are neither polled again nor changed."""
    create(tasks, broker)
    tasks.update_one({}, {"$set": {"task.state": "COMPLETE", **fields}})
    broker.messages.clear()
    before = stored(tasks)
    assert resume(tasks) == 0
    assert not broker.messages
    after = stored(tasks)
    after["tracking"].pop("polled_at")
    assert after == {"tracking": {}, **before}
    assert not GOT


@pytest.mark.parametrize("lost", [False, True], ids=["retried", "resumed"])
@pytest.mark.parametrize("stages", [False, True], ids=["plain", "stages"])
def test_finished_after_tracking_ended(
    tasks: Tasks,
    broker: Broker,
    monkeypatch: pytest.MonkeyPatch,
    stages: bool,
    lost: bool,
) -> None:
    """A late poll finishes a task whose tracking ended also if it is run again.

    A stage that was still marked as being sent doesn't fail the task then.
    """
    create(tasks, broker, stages)

    def ended() -> None:
        """End the tracking, as proTES does after a timeout."""
        FakeClient.on_full = None
        fields: dict[str, Any] = {
            "tracking.poll": tracking.TRACKING_ENDED,
            "tracking.finished_at": time.time(),
            "task.state": "SYSTEM_ERROR",
        }
        if stages:
            fields["stages.sending"] = {"name": "x", "number": 1, "at": 1.0}
        tasks.update_one({}, {"$set": fields})

    FakeClient.on_full = ended

    def fail(*args: Any, **kwargs: Any) -> None:
        """Fail as if MongoDB can't be reached."""
        raise AutoReconnect("down")

    with monkeypatch.context() as patch:
        patch.setattr(tracking, "notify_finished", fail)
        broker.step()
    assert not GOT
    if lost:
        broker.messages.clear()
        assert resume(tasks) == 1
    broker.drain()
    assert stored(tasks)["task"]["state"] == "COMPLETE"
    assert len(GOT) == 1
    assert missing(tasks) is None


@pytest.mark.parametrize("stages", [False, True], ids=["plain", "stages"])
def test_event_refused_forever(
    tasks: Tasks,
    broker: Broker,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stages: bool,
) -> None:
    """If MongoDB always refuses what the event needs, polls give up."""
    refused = []

    def refuse(*args: Any, **kwargs: Any) -> None:
        """Fail as if rights are missing."""
        refused.append(args)
        raise OperationFailure("not authorized", code=13)

    monkeypatch.setattr(event_source, "_record", refuse)
    create(tasks, broker, stages)
    broker.drain()
    # by the poll that finished the task, and by each late one
    assert len(refused) == 1 + tracking.MAX_LATE_POLLS
    assert "Plugins not told that the task finished" in caplog.text
    assert stored(tasks)["task"]["logs"][0]["outputs"]
    assert not GOT
    assert missing(tasks) is None
    assert resume(tasks) == 0


def test_event_kept_during_long_outage(
    tasks: Tasks, broker: Broker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While MongoDB can't be reached, the event isn't given up."""
    tell = tracking.notify_finished
    down = [AutoReconnect("down")] * (tracking.MAX_LATE_POLLS + 3)

    def fail(**kwargs: Any) -> None:
        """Fail until MongoDB can be reached again."""
        if down:
            raise down.pop()
        tell(**kwargs)

    monkeypatch.setattr(tracking, "notify_finished", fail)
    create(tasks, broker)
    broker.drain()
    assert len(GOT) == 1
    assert missing(tasks) is None


def test_usage_moved_after_outage(
    tasks: Tasks, broker: Broker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A poll delivered again is retried if it can't reach MongoDB at first."""
    create(tasks, broker)
    broker.messages = [(broker.messages[0][0], 0, True)]

    def fail(*args: Any, **kwargs: Any) -> None:
        """Fail as if MongoDB can't be reached."""
        raise AutoReconnect("down")

    with monkeypatch.context() as patch:
        patch.setattr(tracking, "_move_usage", fail)
        broker.step()
    assert not GOT
    assert len(broker.messages) == 1
    broker.drain()
    assert len(GOT) == 1
    assert missing(tasks) is None


@pytest.mark.parametrize("applied", [False, True], ids=["refused", "answer-lost"])
def test_results_refused_forever(
    tasks: Tasks,
    without_results: None,
    broker: Broker,
    monkeypatch: pytest.MonkeyPatch,
    applied: bool,
) -> None:
    """If MongoDB always fails to store the results, the backend isn't polled forever.

    Results that were stored although MongoDB didn't say so are kept.
    """
    update_if = DbDocumentConnector.update_if

    def fail(*args: Any, **kwargs: Any) -> None:
        """Fail, before or after the write."""
        if applied:
            update_if(*args, **kwargs)
        raise AutoReconnect("down")

    monkeypatch.setattr(DbDocumentConnector, "update_if", fail)
    FakeClient.requested.clear()
    broker.drain()
    expected = 1 if applied else tracking.MAX_LATE_POLLS
    assert len(FakeClient.requested) == expected
    assert bool(stored(tasks)["task"]["logs"][0]["outputs"]) == applied
    assert len(GOT) == 1
    assert missing(tasks) is None


@pytest.mark.parametrize("state", ["COMPLETE", "CANCELED"])
def test_done_task_run_again(
    tasks: Tasks,
    broker: Broker,
    failure: Failure,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    """A retry of a poll that did all, but lost the last answer, does nothing.

    It neither asks the backend, which may answer something else by now, nor
    replaces what is stored, nor goes on polling.
    """
    FakeClient.states = [state]
    create(tasks, broker)
    failure.reset(None)
    broker.step()
    last = failure.count - 1
    create(tasks, broker)
    failure.reset(last, applied=True, error=AutoReconnect("down"))
    broker.step()
    assert failure.failed
    before = stored(tasks)
    assert before["tracking"]["done"]
    FakeClient.requested.clear()
    FakeClient.states = [None]
    assert broker.drain() == 1
    assert not FakeClient.requested
    assert stored(tasks) == before
    assert len(GOT) == 1


def test_duplicate_run_in_flight(tasks: Tasks, broker: Broker) -> None:
    """A run that finishes a task that another run finished leaves it done.

    The plugins aren't told again, and nothing is resumed.
    """
    create(tasks, broker)
    duplicate = broker.messages[0]

    def other() -> None:
        """Finish the task in another run of the poll."""
        FakeClient.on_full = None
        broker.messages.append(duplicate)
        broker.step()
        TRACK.push_request(delivery_info={"redelivered": False}, retries=0)

    FakeClient.on_full = other
    broker.step()
    tracked = stored(tasks)["tracking"]
    assert tracked["done"]
    assert "missing" not in tracked
    assert len(GOT) == 1
    assert resume(tasks) == 0


def test_results_missing_since_other_run(
    tasks: Tasks, broker: Broker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow run doesn't end a task whose results another run couldn't store."""
    create(tasks, broker)
    message = (broker.messages[0][0], 0, True)
    update_if = DbDocumentConnector.update_if
    get_task = FakeClient.get_task

    def fail(*args: Any, **kwargs: Any) -> None:
        """Fail as if MongoDB can't be reached."""
        raise AutoReconnect("down")

    def slow(self: FakeClient, task_id: str, view: str = "BASIC") -> tes.Task:
        """Get the task, after another run of the poll finished it in part."""
        monkeypatch.setattr(FakeClient, "get_task", get_task)
        with monkeypatch.context() as patch:
            patch.setattr(DbDocumentConnector, "update_if", fail)
            broker.messages.insert(0, message)
            broker.step()
        assert missing(tasks) == tracking.MISSING_RESULTS
        return get_task(self, task_id, view)

    # the first run was lost
    claim = {"poll": message[0]["poll"], "attempt": 0}
    tasks.update_one({}, {"$set": {"tracking.started": claim, "tracking.poll": None}})
    broker.messages = [message]
    monkeypatch.setattr(FakeClient, "get_task", slow)
    broker.step()
    assert DbDocumentConnector.update_if is update_if
    broker.drain()
    assert stored(tasks)["task"]["logs"][0]["outputs"]
    assert stored(tasks)["tracking"]["done"]
    assert len(GOT) == 1


def test_overlapping_late_polls_counted(
    tasks: Tasks, without_results: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runs of a late poll at the same time get numbers of their own.

    So they can't ask the backend more often than allowed together.
    """
    claims = []
    find = type(tasks).find_one_and_update
    poll = stored(tasks)["tracking"]["poll"]

    def claim() -> None:
        """Claim the tracking of the task."""
        claims.append(
            tracking._claim(tasks, str(ARGS["worker_id"]), poll, None, attempt=1)
        )

    def overlapping(self: Tasks, *args: Any, **kwargs: Any) -> Any:
        """Let another run claim it right after the first write of this one."""
        monkeypatch.setattr(type(tasks), "find_one_and_update", find)
        before = find(self, *args, **kwargs)
        claim()
        return before

    monkeypatch.setattr(type(tasks), "find_one_and_update", overlapping)
    claim()
    assert [item.late for item in claims if item is not None] == [1, 2]


def test_done_while_claimed(
    tasks: Tasks, without_results: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run gets no claim if another one finishes the task meanwhile."""
    find = type(tasks).find_one_and_update

    def finished(self: Tasks, *args: Any, **kwargs: Any) -> Any:
        """Finish the task right after the first write."""
        monkeypatch.setattr(type(tasks), "find_one_and_update", find)
        before = find(self, *args, **kwargs)
        tasks.update_one(
            {}, {"$set": {"tracking.done": True}, "$unset": {"tracking.missing": ""}}
        )
        return before

    monkeypatch.setattr(type(tasks), "find_one_and_update", finished)
    poll = stored(tasks)["tracking"]["poll"]
    assert tracking._claim(tasks, str(ARGS["worker_id"]), poll, None, 1) is None
    assert "late_polls" not in stored(tasks)["tracking"]


@pytest.mark.parametrize("told", [False, True], ids=["event-missing", "done"])
@pytest.mark.parametrize("answer", ["SYSTEM_ERROR", "fewer-logs"])
def test_stale_run_keeps_finished_task(
    tasks: Tasks,
    accounting: Accounting,
    broker: Broker,
    monkeypatch: pytest.MonkeyPatch,
    told: bool,
    answer: str,
) -> None:
    """A slow run replaces neither the state nor the logs that another run stored.

    Also not its usage record; fuller logs of the same state are still stored
    (cf. `test_stale_run_stores_final_logs`).
    """
    create(tasks, broker)
    message = broker.messages[0]
    ends: list[Any] = []

    def end() -> list[Any]:
        """Get what the owner sees of the end of the task."""
        return [stored(tasks)["task"], list(get_collection(DB, "usage").find())]

    def fail(*args: Any, **kwargs: Any) -> None:
        """Fail as if MongoDB can't be reached."""
        raise AutoReconnect("down")

    def other() -> None:
        """Finish the task in another run of the poll."""
        FakeClient.on_full = None
        with monkeypatch.context() as patch:
            if not told:
                patch.setattr(tracking, "notify_finished", fail)
            broker.messages.append(message)
            broker.step()
        TRACK.push_request(delivery_info={"redelivered": False}, retries=0)
        ends.append(end())
        if answer == "fewer-logs":
            monkeypatch.setattr(FakeClient, "full_error", requests.HTTPError("503"))
        else:
            FakeClient.full_state = answer

    get_task = FakeClient.get_task

    def slow(self: FakeClient, task_id: str, view: str = "BASIC") -> tes.Task:
        """Get the task, after another run of the poll finished it."""
        monkeypatch.setattr(FakeClient, "get_task", get_task)
        other()
        if answer != "fewer-logs":
            FakeClient.states = [answer]
        return get_task(self, task_id, view)

    monkeypatch.setattr(FakeClient, "get_task", slow)
    broker.step()
    FakeClient.states = ["COMPLETE"]
    FakeClient.full_state = None
    broker.drain()
    assert ends == [end()]
    assert ends[0][0]["state"] == "COMPLETE"
    assert ends[0][0]["logs"][0]["logs"][1]["stdout"] == "out"
    assert len(GOT) == 1
    assert stored(tasks)["tracking"]["done"]


def between(broker: Broker, message: tuple[Any, int, bool]) -> None:
    """Run a poll while another one runs."""
    current = broker._current
    broker.messages.insert(0, message)
    broker.step()
    broker._current = current
    TRACK.push_request(delivery_info={"redelivered": False}, retries=0)


@pytest.mark.parametrize("stages", [False, True], ids=["no-stages", "stages"])
def test_usage_record_of_other_run_kept(
    tasks: Tasks,
    accounting: Accounting,
    broker: Broker,
    monkeypatch: pytest.MonkeyPatch,
    stages: bool,
) -> None:
    """A run that is still computing its usage record doesn't replace another one."""
    create(tasks, broker, stages)
    message = broker.messages[0][0]
    FakeClient.states = ["SYSTEM_ERROR"]
    parameters = tracking._footprint_parameters

    def slow(*args: Any) -> Any:
        """Get the parameters, after another run finished the task."""
        monkeypatch.setattr(tracking, "_footprint_parameters", parameters)
        FakeClient.states = ["COMPLETE"]
        between(broker, (message, 0, True))
        return parameters(*args)

    monkeypatch.setattr(tracking, "_footprint_parameters", slow)
    broker.step()
    broker.drain()
    (record,) = get_collection(DB, "usage").find()
    assert (record["state"], stored(tasks)["task"]["state"]) == ("COMPLETE",) * 2


def test_results_stored_after_other_run_gave_up(
    tasks: Tasks, without_results: None, broker: Broker
) -> None:
    """Results that a run still gets are stored, also without the view `FULL`."""
    tasks.update_one({}, {"$set": {"tracking.late_polls": tracking.MAX_LATE_POLLS - 1}})
    message, attempt, _ = broker.messages[0]

    def give_up() -> None:
        """Let another run give up; then the view `FULL` fails."""
        FakeClient.on_full = None
        between(broker, (message, attempt, True))
        assert stored(tasks)["tracking"]["no_results"]
        FakeClient.full_error = requests.HTTPError("503")

    FakeClient.on_full = give_up
    broker.step()
    assert broker.drain() == 0
    assert stored(tasks)["task"]["logs"][0]["outputs"]
    assert "no_results" not in stored(tasks)["tracking"]
    assert stored(tasks)["tracking"]["done"]
    assert len(GOT) == 1


@pytest.mark.parametrize("stages", [False, True], ids=["no-stages", "stages"])
@pytest.mark.parametrize("full", [False, True], ids=["basic", "full"])
def test_canceled_results_stored_after_other_run_got_404(
    tasks: Tasks,
    accounting: Accounting,
    broker: Broker,
    monkeypatch: pytest.MonkeyPatch,
    stages: bool,
    full: bool,
) -> None:
    """The results of a canceled task are stored if its backend then deletes it."""
    create(tasks, broker, stages)
    tasks.update_one(
        {},
        {"$set": {"task.state": "CANCELING", "tracking.canceled_at": time.time()}},
    )
    message = broker.messages[0][0]
    FakeClient.states = ["CANCELED"]

    def delete() -> None:
        """Let another run find the task deleted."""
        FakeClient.on_full = None
        with monkeypatch.context() as patch:
            patch.setattr(FakeClient, "get_task", forgotten)
            between(broker, (message, 0, True))
        assert stored(tasks)["tracking"]["no_results"]
        if not full:
            FakeClient.full_error = requests.HTTPError("404")

    FakeClient.on_full = delete
    broker.step()
    broker.drain()
    assert stored(tasks)["task"]["state"] == "CANCELED"
    assert "no_results" not in stored(tasks)["tracking"]
    assert stored(tasks)["tracking"]["done"]
    assert stored(tasks)["task"]["logs"][0]["outputs"]
    assert len(GOT) == 1
    assert get_collection(DB, "usage").count_documents({}) == 1


def test_no_stage_started_after_deletion(tasks: Tasks, broker: Broker) -> None:
    """The results stored after a 404 are only those of the current stage."""
    create(tasks, broker, stages=True)
    tasks.update_one(
        {},
        {
            "$set": {
                "task.state": "CANCELED",
                "tracking.no_results": True,
                "tracking.done": True,
                "stages.sending": {"at": time.time(), "name": "next"},
            }
        },
    )
    before = stored(tasks)
    outcome = stage_source.Done(response=tes.Task(state="CANCELED", logs=[]))
    client = DbDocumentConnector(collection=tasks, worker_id=str(ARGS["worker_id"]))
    kwargs = {**ARGS, "poll": None, "previous": None}

    def store(_: Any, query: Any, update: Any) -> bool:
        """Store the end of the task."""
        return client.update_if(query, update)

    assert not stage_source._finishing(kwargs, "stale", outcome, store)
    tasks.update_one({}, {"$unset": {"stages.sending": ""}})
    other = {**kwargs, "remote_task_id": "earlier"}
    assert not stage_source._finishing(other, "stale", outcome, store)
    complete = stage_source.Done(response=tes.Task(state="COMPLETE", logs=[]))
    assert not stage_source._finishing(kwargs, "stale", complete, store)
    assert stored(tasks)["tracking"] == before["tracking"]
    assert stage_source._finishing(kwargs, "stale", outcome, store)


def test_no_results_only_without_any(tasks: Tasks, broker: Broker) -> None:
    """A canceled task whose results are stored isn't marked as having none."""
    logs = [{"logs": [{"exit_code": 0}], "outputs": []}]
    for state, results in (("CANCELED", logs), ("CANCELING", [])):
        create(tasks, broker)
        tasks.update_one({}, {"$set": {"task.state": state, "task.logs": results}})
        tasks.update_one({}, {"$set": {"tracking.claim": "c"}})
        response = requests.Response()
        response.status_code = 404
        assert tracking._deleted_after_cancel(
            collection=tasks,
            worker_id=str(ARGS["worker_id"]),
            exc=requests.HTTPError("404", response=response),
            claim="c",
        )
        assert stored(tasks)["tracking"]["done"]
        assert ("no_results" in stored(tasks)["tracking"]) == (not results)


def test_state_without_results_only_without_any(tasks: Tasks, broker: Broker) -> None:
    """Also not if a poll then gets the task without logs."""
    create(tasks, broker)
    outputs = [{"url": "s3://bucket/out", "path": "/out", "size_bytes": "1"}]
    tasks.update_one(
        {},
        {
            "$set": {
                "task.state": "CANCELED",
                "task.logs": [{"logs": [], "outputs": outputs}],
                "tracking.claim": "c",
            }
        },
    )
    assert tracking._store_state(
        collection=tasks,
        worker_id=str(ARGS["worker_id"]),
        state="CANCELED",
        claim="c",
        keep_canceled=False,
        missing=tracking.MISSING_EVENT,
    )
    assert "no_results" not in stored(tasks)["tracking"]


@pytest.mark.parametrize("answer", ["SYSTEM_ERROR", "basic"])
def test_task_finished_by_earlier_version_kept(
    tasks: Tasks, accounting: Accounting, broker: Broker, answer: str
) -> None:
    """A poll still running changes nothing of a task that 0.11.0 finished.

    Except that it tells the plugins, which that version may not have done.
    """
    create(tasks, broker)
    logs = [{"logs": [{"exit_code": 0, "stdout": "full"}], "outputs": []}]
    tasks.update_one({}, {"$set": {"task.state": "COMPLETE", "task.logs": logs}})
    if answer == "basic":
        FakeClient.full_error = requests.HTTPError("503")
    else:
        FakeClient.states = [answer]
    broker.drain()
    task = stored(tasks)["task"]
    assert (task["state"], task["logs"]) == ("COMPLETE", logs)
    assert get_collection(DB, "usage").count_documents({}) == 0
    assert len(GOT) == (answer == "basic")


@pytest.mark.parametrize(
    ("left", "stages"),
    [
        (tracking.MISSING_RESULTS, False),
        (tracking.MISSING_EVENT, False),
        # tasks with stages keep their state until all is stored
        (tracking.MISSING_EVENT, True),
    ],
)
def test_deleted_task_not_done_while_missing(
    tasks: Tasks,
    broker: Broker,
    monkeypatch: pytest.MonkeyPatch,
    left: str,
    stages: bool,
) -> None:
    """A run that gets a 404 doesn't end a canceled task that misses something."""
    create(tasks, broker, stages)
    tasks.update_one(
        {},
        {"$set": {"task.state": "CANCELING", "tracking.canceled_at": time.time()}},
    )
    message = broker.messages[0][0]
    FakeClient.states = ["CANCELED"]
    get_task = FakeClient.get_task

    def fail(*args: Any, **kwargs: Any) -> None:
        """Fail as if MongoDB can't be reached."""
        raise AutoReconnect("down")

    def slow(self: FakeClient, task_id: str, view: str = "BASIC") -> tes.Task:
        """Find the task deleted, after another run couldn't finish it."""
        monkeypatch.setattr(FakeClient, "get_task", get_task)
        with monkeypatch.context() as patch:
            if left == tracking.MISSING_RESULTS:
                patch.setattr(DbDocumentConnector, "update_if", fail)
            else:
                patch.setattr(tracking, "notify_finished", fail)
            between(broker, (message, 0, True))
        assert missing(tasks) == left
        return forgotten(self, task_id)

    monkeypatch.setattr(FakeClient, "get_task", slow)
    broker.step()
    assert "done" not in stored(tasks)["tracking"]
    broker.drain()
    assert stored(tasks)["task"]["logs"][0]["outputs"]
    assert len(GOT) == 1
    assert missing(tasks) is None
    assert resume(tasks) == 0


@pytest.mark.parametrize(
    "refused", ["_move_usage", "_tell_from_stored", "pending", "notify_finished"]
)
def test_giving_up_refused_forever(
    tasks: Tasks,
    without_results: None,
    broker: Broker,
    monkeypatch: pytest.MonkeyPatch,
    refused: str,
) -> None:
    """Giving up ends also if MongoDB always refuses something of it."""

    def refuse(*args: Any, **kwargs: Any) -> None:
        """Fail as if rights are missing."""
        raise OperationFailure("not authorized", code=13)

    monkeypatch.setattr(tracking, refused, refuse)
    FakeClient.states = [None]
    broker.drain()
    assert stored(tasks)["tracking"]["done"]
    assert stored(tasks)["task"]["state"] == "COMPLETE"
    assert resume(tasks) == 0


def test_results_stored_while_giving_up(
    tasks: Tasks,
    without_results: None,
    broker: Broker,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The event has the run time if another run stored the results just before."""
    tasks.update_one({}, {"$set": {"tracking.late_polls": tracking.MAX_LATE_POLLS - 1}})

    def stored_since(self: FakeClient, task_id: str, view: str = "BASIC") -> tes.Task:
        """Fail, after another run stored the results."""
        times = {key: value.isoformat() for key, value in FINISHED.items()}
        fields = {f"task.logs.0.{key}": value for key, value in times.items()}
        tasks.update_one(
            {}, {"$set": {**fields, "tracking.missing": tracking.MISSING_EVENT}}
        )
        raise requests.HTTPError("503")

    monkeypatch.setattr(FakeClient, "get_task", stored_since)
    broker.drain()
    ((_, event, _),) = GOT
    assert event.run_seconds == 3600
    assert "given up" not in caplog.text
    assert stored(tasks)["tracking"]["done"]


def test_finished_by_other_run_while_giving_up(
    tasks: Tasks,
    without_results: None,
    broker: Broker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing is left to do if another run finished the task just before."""
    tasks.update_one({}, {"$set": {"tracking.late_polls": tracking.MAX_LATE_POLLS - 1}})

    def done_since(self: FakeClient, task_id: str, view: str = "BASIC") -> tes.Task:
        """Fail, after another run finished the task."""
        tasks.update_one(
            {}, {"$set": {"tracking.done": True}, "$unset": {"tracking.missing": ""}}
        )
        raise requests.HTTPError("503")

    monkeypatch.setattr(FakeClient, "get_task", done_since)
    assert broker.drain() == 1
    assert not GOT


@pytest.mark.parametrize("fails", [False, True], ids=["no-failure", "event-failed"])
def test_unjudged_stage_ends_alike(
    tasks: Tasks, broker: Broker, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    """Logs that no plugin could judge aren't waited for, with or without failure.

    Without one, the end is final at once. After one, a late poll may have them
    judged, but the event doesn't wait for a backend that doesn't answer.
    """
    ANSWERS["a.stager"] = RuntimeError("plugin bug")
    create(tasks, broker, stages=True)

    def fail(*args: Any, **kwargs: Any) -> None:
        """Fail as if MongoDB can't be reached."""
        raise AutoReconnect("down")

    with monkeypatch.context() as patch:
        if fails:
            patch.setattr(tracking, "notify_finished", fail)
        broker.step()
    assert stored(tasks)["stages"]["end"]["judged"] is False
    FakeClient.states = [None]
    assert broker.drain() == int(fails)
    assert stored(tasks)["task"]["logs"][0]["logs"] == []
    assert stored(tasks)["tracking"]["done"]
    assert len(GOT) == 1


@pytest.mark.parametrize("unusable", ["none", "refused"])
def test_late_event_of_stage_without_logs(
    tasks: Tasks, broker: Broker, monkeypatch: pytest.MonkeyPatch, unusable: str
) -> None:
    """A late event of a task with stages never has the times of proTES."""
    create(tasks, broker, stages=True)
    times = {"start_time": START.isoformat(), "end_time": START.isoformat()}
    tasks.update_one({}, {"$set": {f"task.logs.0.{k}": v for k, v in times.items()}})
    update_if = DbDocumentConnector.update_if

    def refuse(self: DbDocumentConnector, query: Any, update: Any) -> bool:
        """Refuse any task logs, as if they were too large."""
        if "task.logs" in update["$set"]:
            raise OperationFailure("too large", code=17419)
        return update_if(self, query, update)

    def get_task(self: FakeClient, task_id: str, view: str = "BASIC") -> tes.Task:
        """Get the task without logs."""
        return tes.Task(id=task_id, state="COMPLETE", logs=None)

    def fail(*args: Any, **kwargs: Any) -> None:
        """Fail as if MongoDB can't be reached."""
        raise AutoReconnect("down")

    if unusable == "none":
        monkeypatch.setattr(FakeClient, "get_task", get_task)
    else:
        monkeypatch.setattr(DbDocumentConnector, "update_if", refuse)
    with monkeypatch.context() as patch:
        patch.setattr(tracking, "notify_finished", fail)
        broker.step()
    # the event is sent from what is stored
    tasks.update_one({}, {"$set": {"stages.end.judged": True}})
    broker.drain()
    ((_, event, _),) = GOT
    assert (event.run_seconds, event.start_time) == (None, None)


def test_deleted_canceled_task_run_again(
    tasks: Tasks,
    broker: Broker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task canceled as its backend deleted it isn't polled again."""
    create(tasks, broker)
    tasks.update_one({}, {"$set": {"task.state": "CANCELING"}})
    message = broker.messages[0]
    with monkeypatch.context() as patch:
        patch.setattr(FakeClient, "get_task", forgotten)
        broker.step()
    assert stored(tasks)["task"]["state"] == "CANCELED"
    broker.messages = [(message[0], 1, False)]
    FakeClient.states = [None]
    FakeClient.requested.clear()
    assert broker.drain() == 1
    assert not FakeClient.requested


@pytest.mark.parametrize("fails", [False, True])
def test_event_without_logs(
    tasks: Tasks, broker: Broker, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    """The event of a task without logs has no run time, also if it is sent late.

    The times that proTES stored aren't the task's.
    """

    def get_task(self: FakeClient, task_id: str, view: str = "BASIC") -> tes.Task:
        """Get the task without logs."""
        return tes.Task(id=task_id, state="COMPLETE", logs=None)

    monkeypatch.setattr(FakeClient, "get_task", get_task)
    create(tasks, broker)
    times = {"start_time": START.isoformat(), "end_time": START.isoformat()}
    tasks.update_one({}, {"$set": {f"task.logs.0.{k}": v for k, v in times.items()}})
    with monkeypatch.context() as patch:
        if fails:

            def fail(*args: Any, **kwargs: Any) -> None:
                """Fail as if MongoDB can't be reached."""
                raise AutoReconnect("down")

            patch.setattr(tracking, "notify_finished", fail)
        broker.step()
    broker.drain()
    ((_, event, _),) = GOT
    assert (event.run_seconds, event.start_time) == (None, None)


def test_late_event_with_executor_times(
    tasks: Tasks, broker: Broker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An event sent late has the run time of the executors if the task has none."""
    FakeClient.full_logs = {
        "logs": [tes.ExecutorLog(exit_code=0, **FINISHED)],
        "start_time": None,
        "end_time": None,
    }
    create(tasks, broker)

    def fail(*args: Any, **kwargs: Any) -> None:
        """Fail as if MongoDB can't be reached."""
        raise AutoReconnect("down")

    with monkeypatch.context() as patch:
        patch.setattr(tracking, "notify_finished", fail)
        broker.step()
    FakeClient.requested.clear()
    broker.drain()
    assert not FakeClient.requested
    ((_, event, _),) = GOT
    assert event.run_seconds == 3600


def test_task_deleted_meanwhile(
    tasks: Tasks, without_results: None, broker: Broker
) -> None:
    """A task that the retention deleted isn't polled or stored again."""
    tasks.delete_many({})
    FakeClient.requested.clear()
    assert broker.drain() == 1
    assert not FakeClient.requested
    assert tasks.count_documents({}) == 0
    assert not GOT


@pytest.mark.skipif(not MONGODB_TEST_URI, reason="needs connections to a MongoDB")
@pytest.mark.parametrize("stages", [False, True], ids=["plain", "stages"])
@pytest.mark.parametrize("lost", [False, True], ids=["retried", "resumed"])
def test_connection_lost(  # pragma: no cover
    tasks: Tasks,
    accounting: Accounting,
    broker: Broker,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stages: bool,
    lost: bool,
) -> None:
    """The same with the error that the driver raises if its connection is cut."""
    errors: list[BaseException] = []

    def cut(name: str) -> None:
        """Cut the connections right before the first call of a method."""
        method = getattr(DbDocumentConnector, name)

        def wrapped(*args: Any, **kwargs: Any) -> Any:
            """Close the sockets of the pool, then go on."""
            if errors:
                return method(*args, **kwargs)
            client: Any = tasks.database.client
            for server in client._topology._servers.values():
                for connection in server.pool.conns:
                    connection.conn.sock.close()
            try:
                return method(*args, **kwargs)
            except BaseException as exc:
                errors.append(exc)
                raise

        monkeypatch.setattr(DbDocumentConnector, name, wrapped)

    create(tasks, broker, stages)
    cut("update_if")
    broker.step()
    (error,) = errors
    assert isinstance(error, AutoReconnect)
    assert not GOT
    assert missing(tasks) == (None if stages else tracking.MISSING_RESULTS)
    if lost:
        broker.messages.clear()
        assert resume(tasks) == 1
    broker.drain()
    check_finished(tasks, stages)
    assert len(GOT) == 1
