"""proTES' source of finished stages: its task tracking.

A task gets stages only if a plugin of the configuration defines the hook
`on_stage_finished` when it is created (cf. :py:func:`start_fields`). Its
stored document then has the field `stages`:

- `number`, `name`: the current stage (0, `first` for the task as it was
  forwarded);
- `identity`: the gateway's identity tags of the submitter that the first
  stage was sent with, if its backend gets them, added to later stages too;
- `forward`: snapshot of the `forward` phase (JSON text, cf.
  :py:func:`store_snapshot`), from which it runs for the next stage; removed
  once no further stage can follow;
- `history`: the finished earlier stages (name, number, remote identifier,
  final state, times of their task logs and sizes of their outputs);
- `finishing`: the remote identifier of the stage that a run of the poll
  decided to finish the task with: no run sends a next stage after it;
- `end`: how that run decided to finish it: the final `state`, the `note` of
  proTES, if any, the executor logs to `keep`, and whether they are `judged`
  (cf. :py:func:`_judge`). Stored in one write with `finishing`, the final
  state and logs, and `usage`, so that later runs of the poll (e.g., as the
  first one was lost) only finish what is left: moving the usage record, and
  the event of the finished task;
- `usage`: the usage record of the finished task, only until it is moved to
  the records (cf. `_move_usage` of the tracking);
- `plugins`: the plugins of the configuration with the hook when the task was
  created (missing in tasks of earlier versions);
- `sending`: present while the next stage is sent (name, number, time): if
  a poll of the same remote task finds it older than `SENDING_GRACE`
  seconds, the outcome of sending is unknown, and the task ends as
  `SYSTEM_ERROR` (before, another run of the poll may still be sending it,
  and the poll does nothing; the tracking is resumed later if that run was
  lost);

and `tracking.cancel_requested`, the time of the first request to cancel it
(stored before its backend is asked, cf.
:py:meth:`pro_tes.ga4gh.tes.task_runs.TaskRuns.cancel_task`), checked before
the next stage is sent and again once it was accepted.

When a poll finds the current stage finished, the plugins that ran for the
task and define the hook are asked what follows, before anything is stored
(cf. :py:func:`finished`): the task finishes (optionally with fewer executor
logs), or the next stage is sent to the same backend, after the `forward`
phase of the task's pipeline ran for it, with proTES' credentials for the
backend, and tracked by the same chain of polls. Each poll names the remote
task that it polls: polls of an earlier stage change nothing.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
import json
import logging
import time
from typing import Any

import attr
from foca import get_custom_config
from foca.plugins import (
    Backend,
    ForwardSnapshot,
    OutboundRequest,
    PipelineRun,
    StageInfo,
)
from foca.plugins.errors import PipelineFailed, PipelineRejected
from foca.plugins.runtime import PluginHost, get_host
from pydantic import ValidationError
from pymongo import ReturnDocument
from pymongo.collection import Collection
import requests
import tes

from pro_tes.config_models import CustomConfig
from pro_tes.events.source import (
    DONE_FIELD,
    MISSING_EVENT,
    MISSING_FIELD,
    NO_RESULTS_FIELD,
    _plugins,
)
from pro_tes.exceptions import (
    BackendAuthError,
    BackendOutcomeUnknown,
    BackendRefused,
    BadRequest,
    InlineContentTooLarge,
    TaskIncompatible,
)
from pro_tes.ga4gh.tes.models import TesState
from pro_tes.ga4gh.tes.states import States
from pro_tes.ga4gh.tes.versions import CANONICAL, TesVersion
from pro_tes.gateway import TASKS_PATH, relayed_task, sanitize_task
from pro_tes.stages.event import FIRST, Finish, NextStage, StageFinished
from pro_tes.stages.history import HISTORY_FIELD, history_entry
from pro_tes.stages.hooks import Asked, ask, stage_plugins
from pro_tes.utils.misc import (
    error_text,
    has_credentials,
    redact_urls,
    stored_output_url,
    strip_auth,
)

logger = logging.getLogger(__name__)

STAGES_FIELD = "stages"
SENDING_FIELD = "stages.sending"
FINISHING_FIELD = "stages.finishing"
END_FIELD = "stages.end"
FORWARD_FIELD = "stages.forward"
CANCEL_REQUESTED_FIELD = "tracking.cancel_requested"
# as in the tracking (cf. :py:mod:`pro_tes.tasks.track_task_progress`)
CLAIM_FIELD = "tracking.claim"
POLL_FIELD = "tracking.poll"
CANCELED_AT_FIELD = "tracking.canceled_at"
FINISHED_AT_FIELD = "tracking.finished_at"
TRACKING_ENDED = "ended"
# Fields of the tracking of a stage, which start again with the next one
STAGE_TRACKING = (
    "tracking.state",
    "tracking.state_since",
    "tracking.gone_since",
    "tracking.disagreements",
    "tracking.disagreed_poll",
    "tracking.stuck",
    "tracking.stuck_cancel_at",
)
# Seconds after which a stage being sent is taken as lost (its worker, e.g.);
# before, another run of the poll may still send it
SENDING_GRACE = 300
# States of tasks whose cancel was requested (also by proTES itself, cf.
# `_stuck_canceling` of the tracking, or by an API instance without stages):
# no further stage is sent
CANCEL_STATES = (TesState.CANCELING.value, TesState.CANCELED.value)
# Conditions of tasks whose cancel wasn't requested (cf. `_cancel_requested`)
NOT_CANCELED = {
    CANCEL_REQUESTED_FIELD: {"$exists": False},
    "task.state": {"$nin": list(CANCEL_STATES)},
}
# Errors of a stage that can't be sent whose messages (cf.
# :py:func:`pro_tes.utils.misc.error_text`) have no values of the task: they
# name the failed step, the field, sizes or types
SAFE_ERRORS = (
    BadRequest,
    InlineContentTooLarge,
    PipelineFailed,
    TaskIncompatible,
    ValidationError,
)
# Errors of requests that failed (cf. :py:meth:`TesClient.forward`), whose
# messages name the backend and its answer
REQUEST_ERRORS = (
    BackendAuthError,
    BackendOutcomeUnknown,
    BackendRefused,
    requests.RequestException,
)
# States of later stages that the owner sees as `RUNNING`
EARLY_STATES = frozenset({TesState.QUEUED.value, TesState.INITIALIZING.value})
PROJECTION = {
    "_id": False,
    "task": True,
    "user_id": True,
    "acting_for": True,
    "provenance.plugins": True,
    "tes_endpoint": True,
    STAGES_FIELD: True,
    CANCEL_REQUESTED_FIELD: True,
    POLL_FIELD: True,
    FINISHED_AT_FIELD: True,
}


def start_fields(identity: dict[str, str]) -> dict[str, Any]:
    """Get the fields of a new task that tell that it has stages.

    Args:
        identity: Identity tags of the submitter that the task was sent with
            (empty if its backend gets none).

    Returns:
        The fields to set (`stages`), or none if no plugin of the
        configuration defines the hook.
    """
    plugins = stage_plugins()
    if not plugins:
        return {}
    return {
        STAGES_FIELD: {
            "number": 0,
            "name": FIRST,
            "identity": dict(identity),
            "plugins": plugins,
        }
    }


def store_snapshot(
    collection: Collection[dict[str, Any]],
    worker_id: str,
    task_id: str,
    run: PipelineRun,
) -> None:
    """Store what the `forward` phase needs to run for later stages of a task.

    Called for tasks with stages only (cf. :py:func:`start_fields`), once a
    backend accepted the first stage; nothing is stored if tasks can't have
    a second one (`custom.task_stages.max_stages`). The snapshot (cf.
    :py:class:`foca.plugins.ForwardSnapshot`) has the resolved pipeline, the
    caller without token and the plugins' states. It is stored as JSON text,
    as the plugins choose the keys and numbers of their states, which MongoDB
    may refuse or change.

    States that hold signed URLs or credentials (whatever
    :py:func:`pro_tes.utils.misc.redact_urls` would remove from logs) aren't
    stored: proTES keeps them nowhere else. Errors are logged, not raised, as
    the backend has the task already. Without a snapshot, no later stage is
    sent (cf. :py:func:`_outbound`).

    Only while the task is tracked: if its creation takes long (e.g., the
    `response` phase), its tracking may be resumed as stale and end before,
    and nothing would remove the snapshot anymore.

    Args:
        collection: Database collection of the tasks.
        worker_id: Worker identifier of the task.
        task_id: Identifier of the task, as its owner knows it, for the logs.
        run: Pipeline run of the request that created the task, with the
            accepted attempt.
    """
    if get_custom_config(CustomConfig).task_stages.max_stages <= 1:
        return
    try:
        snapshot = run.forward_snapshot()
        for plugin_id, state in snapshot.states.items():
            text = json.dumps(state, ensure_ascii=False)
            if redact_urls(text) != text:
                raise ValueError(
                    f"State of plugin {plugin_id} holds signed URLs or credentials"
                )
        collection.update_one(
            {
                "worker_id": worker_id,
                STAGES_FIELD: {"$type": "object"},
                FINISHING_FIELD: {"$exists": False},
                POLL_FIELD: {"$ne": TRACKING_ENDED},
                "$or": [
                    {"task.state": {"$nin": States.FINISHED}},
                    # its creation seemed cut off: recovered by its polls (cf.
                    # `_unfinished_or_recovered` of the tracking)
                    {FINISHED_AT_FIELD: {"$exists": True}},
                ],
            },
            {"$set": {FORWARD_FIELD: snapshot.model_dump_json()}},
        )
    except Exception as exc:
        logger.warning(
            "Task '%s' gets no later stages: its `forward` phase can't be stored: %s",
            task_id,
            error_text(exc),
        )


@dataclass(frozen=True)
class Done:
    """Finish the task with this view of its backend (possibly with fewer logs).

    Attributes:
        response: The task, with its final state and the executor logs of
            `keep`.
        keep: Per task log, the indexes of the executor logs that `response`
            has of those of the backend; `None` for all.
        judged: Whether `keep` binds later runs of the poll (cf.
            :py:func:`_judge`).
        unless_canceled: Whether the task finishes as `CANCELED` instead if a
            cancel is requested before it is marked as finishing (cf.
            :py:func:`_finishing`), as a further stage was asked for.
        note: System log of proTES to add to the task, if any; not one of the
            logs of the backend, whose size is limited
            (`post_task.max_log_size`).
        logs: Whether the logs of `response` are stored; else the stored ones
            are kept.
    """

    response: Any
    keep: Sequence[Sequence[int]] | None = None
    judged: bool = True
    unless_canceled: bool = False
    note: str | None = None
    logs: bool = True


@dataclass(frozen=True)
class Stale:
    """Do nothing: the poll is of an earlier stage, or another run took over."""


@dataclass(frozen=True)
class Waiting:
    """Poll again: another run sends the next stage, or was lost doing so."""


@dataclass(frozen=True)
class Failed:
    """End the tracking as `SYSTEM_ERROR`.

    Attributes:
        query: Conditions under which the tracking ends.
        message: System log saying why.
    """

    query: dict[str, Any]
    message: str


@dataclass(frozen=True)
class Started:
    """The next stage was sent: track it.

    Attributes:
        remote_task_id: Identifier of the task of the next stage.
    """

    remote_task_id: str


Outcome = Done | Stale | Waiting | Failed | Started
# Stores the end of a task with all of it if the query matches, in one write (cf.
# `_store_end` of the tracking)
Store = Callable[[Done, dict[str, Any], dict[str, Any]], bool]


def _json(response: Any) -> dict[str, Any]:
    """Get a task of a backend as JSON.

    Args:
        response: The task (`tes.Task`).

    Returns:
        The task as JSON, empty if it can't be converted.
    """
    try:
        value = json.loads(response.as_json())
    except Exception:
        return {}
    return value if isinstance(value, dict) else {}


def _strip_url(item: Any) -> None:
    """Remove credentials from the URL of an input or output, if any.

    Args:
        item: Input or output (JSON); changed in place.
    """
    url = item.get("url") if isinstance(item, dict) else None
    if not isinstance(url, str):
        return
    try:
        found = has_credentials(url)
    except ValueError:
        return
    if found:
        item["url"] = strip_auth(url)


def _without_credentials(remote: dict[str, Any]) -> dict[str, Any]:
    """Remove credentials from the URLs of a remote task, as proTES stores it.

    Of its inputs and outputs, and of the outputs in its logs, whose HTTP(S)
    URLs also lose their queries, as do those that its system logs quote (cf.
    :py:func:`pro_tes.tasks.track_task_progress._store_final`), so that
    plugins never see credentials or signed URLs that backends report.

    Args:
        remote: Remote task (JSON); changed in place.

    Returns:
        The task.
    """
    for item in [*(remote.get("inputs") or []), *(remote.get("outputs") or [])]:
        _strip_url(item)
    for log in remote.get("logs") or []:
        if not isinstance(log, dict):
            continue
        for output in log.get("outputs") or []:
            url = output.get("url") if isinstance(output, dict) else None
            if isinstance(url, str):
                output["url"] = stored_output_url(url)
        system_logs = log.get("system_logs")
        if isinstance(system_logs, list):
            log["system_logs"] = [
                redact_urls(text) if isinstance(text, str) else text
                for text in system_logs
            ]
    return remote


def _owner_task(document: dict[str, Any]) -> dict[str, Any]:
    """Get the task of a stored document as its owner created it.

    Args:
        document: Stored task.

    Returns:
        The task, without identifier, state, logs and creation time.
    """
    task = dict(document.get("task") or {})
    for key in ("id", "state", "logs", "creation_time"):
        task.pop(key, None)
    return task


def _with_executor_logs(response: Any, keep: Sequence[Sequence[int]]) -> Any:
    """Get a copy of a finished task with fewer executor logs.

    Another view of the task than the one that the plugin answered for (cf.
    :py:func:`_replayed`) may have other logs: then none that the plugin may
    have hidden are kept.

    Args:
        response: The task (`tes.Task`).
        keep: Per task log, the indexes of the executor logs to keep.

    Returns:
        The copy.
    """
    logs = response.logs or []
    if len(logs) != len(keep):
        keep = [()] * len(logs)
    logs = [
        attr.evolve(
            log,
            logs=[
                executor_log
                for index, executor_log in enumerate(log.logs or [])
                if index in indexes
            ],
        )
        for log, indexes in zip(logs, keep, strict=True)
    ]
    return attr.evolve(response, logs=logs)


def _not_started(name: str) -> str:
    """Get the system log of a task whose next stage wasn't started.

    Args:
        name: Name of the stage.

    Returns:
        The message, without the reason: the logs of the worker name the
        error, or the step and status of a rejection.
    """
    return (
        f"proTES: stage {name!r} was not started, as its request couldn't be"
        " prepared; the task finished with its previous stage, so its results"
        " may be incomplete"
    )


def current_stage(
    collection: Collection[dict[str, Any]], worker_id: str, remote_id: str
) -> str | None:
    """Get the current stage of a task whose poll names an earlier one.

    E.g., a poll scheduled by a run of the poll that took over while the
    next stage was sent: it polls the current stage instead, as the backend
    may no longer have the earlier one.

    Args:
        collection: Database collection of the tasks.
        worker_id: Worker identifier of the task.
        remote_id: Identifier of the remote task that the poll names.

    Returns:
        The identifier of the remote task of the current stage, if the task
        has stages, that is another one, and no next stage is being sent.
    """
    document = collection.find_one(
        {
            "worker_id": worker_id,
            STAGES_FIELD: {"$type": "object"},
            "tes_endpoint.task_id": {"$nin": [remote_id, None]},
            SENDING_FIELD: {"$exists": False},
        },
        projection={"_id": False, "tes_endpoint.task_id": True},
    )
    if document is None:
        return None
    current = document["tes_endpoint"]["task_id"]
    return current if isinstance(current, str) else None


def later_stage(collection: Collection[dict[str, Any]], worker_id: str) -> bool:
    """Check whether a task is in a later stage (not its first).

    Args:
        collection: Database collection of the tasks.
        worker_id: Worker identifier of the task.

    Returns:
        Whether its stage number is above 0.
    """
    return (
        collection.find_one(
            {"worker_id": worker_id, "stages.number": {"$gt": 0}},
            projection={"_id": True},
        )
        is not None
    )


def _canceled(done: Done) -> Done:
    """Finish a task as `CANCELED`, with the logs of its last stage.

    Args:
        done: How the task would finish otherwise.

    Returns:
        The outcome.
    """
    response = attr.evolve(done.response, state=TesState.CANCELED.value)
    return replace(done, response=response, unless_canceled=False, note=None)


def _judge(worker_id: str, asked: Asked, response: Any, full: bool) -> Done:
    """Get the view of a finished task that its owner may see.

    If a plugin that might hide executor logs couldn't judge them, the owner
    sees none: it failed, or it named none to keep without the view `FULL` (it
    needs the logs, whatever else it answered). A task whose plugins don't
    define the hook is not affected.

    Args:
        worker_id: Worker identifier of the task.
        asked: What the plugins answered.
        response: The finished remote task.
        full: Whether `response` is in the view `FULL`.

    Returns:
        The task as its stage finished, with the executor logs to show;
        `judged` if a later run of the poll needn't ask again.
    """
    answer = asked.answer
    keep = answer.keep if isinstance(answer, Finish) else None
    logs = response.logs or []
    if asked.failed or (asked.asked and not full and keep is None):
        keep = ((),) * len(logs)
        if any(log.logs for log in logs):
            logger.warning(
                "[%s] Executor logs not shown to the owner: no plugin could tell"
                " which ones to hide",
                worker_id,
            )
    if keep is not None:
        response = _with_executor_logs(response, keep)
    # without `FULL` also if there was no plugin to ask: a later run may get the
    # texts of the logs
    return Done(response, keep=keep, judged=full and not asked.failed)


def _replayed(response: Any, end: dict[str, Any]) -> Done:
    """Get the end of a task whose logs an earlier run of the poll stored.

    Args:
        response: The finished remote task.
        end: Stored end (`stages.end`).

    Returns:
        The outcome, with the logs stored already.
    """
    keep = end.get("keep")
    if keep is not None:
        response = _with_executor_logs(response, keep)
    return Done(
        attr.evolve(response, state=end["state"]),
        keep=keep,
        judged=bool(end.get("judged")),
        note=end.get("note"),
        logs=False,
    )


def _ended_by_earlier_version(document: dict[str, Any], done: Done) -> Done:
    """Finish a task that a run of an earlier version was finishing.

    It marked the stage (`finishing`), but not how it ends (`end`). If it also
    stored the final state, that is kept, and so are the logs that it stored
    unless they are judged now, as a plugin may have hidden some.

    Args:
        document: Stored task.
        done: How the task would finish otherwise.

    Returns:
        The outcome.
    """
    task = document.get("task") or {}
    recovered = (document.get("tracking") or {}).get("finished_at") is not None
    if task.get("state") not in States.FINISHED or recovered:
        return done
    # it may have stored the state only, as MongoDB failed meanwhile
    stored = any(
        log.get(name)
        for log in task.get("logs") or []
        for name in ("logs", "outputs", "system_logs")
    )
    response = attr.evolve(done.response, state=task["state"])
    return replace(done, response=response, logs=done.judged or not stored)


def finished(
    collection: Collection[dict[str, Any]],
    cli: Any,
    kwargs: dict[str, Any],
    claim: str,
    response: Any,
    full: bool,
    store: Store,
) -> Outcome:
    """Ask the plugins what follows a finished stage, and start the next one.

    Called for tasks with stages only (cf. :py:func:`start_fields`), before
    anything of the finished stage is stored. Any error of a plugin counts as
    `Finish()` (cf. :py:func:`pro_tes.stages.hooks.ask`).

    If the task finishes, its final state and logs are stored with the mark that
    it does, in one write. A later run of the poll finds all, and changes the
    logs only if no plugin could judge them before (cf. :py:func:`_judge`) and
    one can now.

    A late poll finishes the task also after proTES ended the tracking (e.g.,
    as `SYSTEM_ERROR` after a timeout), but starts no further stage.

    Args:
        collection: Database collection of the tasks.
        cli: Client of the backend.
        kwargs: Arguments of the poll (cf.
            :py:func:`pro_tes.tasks.track_task_progress.task__track_task_progress`).
        claim: Token of the run of the poll.
        response: The finished remote task.
        full: Whether `response` is in the view `FULL`.
        store: Stores the end of the task with its state and logs.

    Returns:
        What to do: nothing more than telling the plugins (`Done`, with the
        finished task, which is stored), nothing (`Stale`), end it as
        `SYSTEM_ERROR` (`Failed`), or track the next stage (`Started`).
    """
    document = collection.find_one(
        {"worker_id": kwargs["worker_id"]}, projection=PROJECTION
    )
    if document is None:
        return Stale()
    blocked = _blocked(document, kwargs)
    if blocked is not None:
        return blocked
    late = _tracking_ended(document)
    stages = document.get(STAGES_FIELD) or {}
    finishing = stages.get("finishing") == kwargs["remote_task_id"]
    end = stages.get("end") if finishing else None
    if end is not None and (end.get("judged") or not full):
        return _replayed(response, end)
    asked = _ask(document, kwargs, response, full)
    done = _judge(kwargs["worker_id"], asked, response, full)
    outcome: Outcome = done
    if end is not None:
        if not done.judged:
            return _replayed(response, end)
        # only the logs are judged again
        outcome = replace(
            done,
            response=attr.evolve(done.response, state=end["state"]),
            note=end.get("note"),
        )
    elif not late and isinstance(asked.answer, NextStage):
        outcome = _go_on(
            collection=collection,
            cli=cli,
            kwargs=kwargs,
            claim=claim,
            done=done,
            document=document,
            answer=asked.answer,
        )
    if not isinstance(outcome, Done):
        return outcome
    if finishing and end is None:
        outcome = _ended_by_earlier_version(document, outcome)
    return _last(collection, kwargs, None if late else claim, outcome, store)


def _last(
    collection: Collection[dict[str, Any]],
    kwargs: dict[str, Any],
    claim: str | None,
    outcome: Done,
    store: Store,
) -> Done | Stale:
    """Finish the task with the current stage, if the run may still do so.

    Args:
        collection: Database collection of the tasks.
        kwargs: Arguments of the poll.
        claim: Token of the run of the poll; `None` if the tracking ended.
        outcome: How to finish the task.
        store: Stores the end of the task with its state and logs.

    Returns:
        The outcome, as `CANCELED` if a cancel was requested meanwhile and
        counts (`Done.unless_canceled`); `Stale` if the stage is no longer
        the task's.
    """
    if _finishing(kwargs, claim, outcome, store):
        return outcome
    if outcome.unless_canceled and _cancel_requested(collection, kwargs["worker_id"]):
        canceled = _canceled(outcome)
        if _finishing(kwargs, claim, canceled, store):
            return canceled
    # another run took over while the plugins were asked, and may have sent
    # the next stage: the end of this one is no longer the task's
    logger.debug("[%s] Stage no longer current: not finished", kwargs["worker_id"])
    return Stale()


def _finishing(
    kwargs: dict[str, Any], claim: str | None, outcome: Done, store: Store
) -> bool:
    """Mark the stage that a run of a poll polled as the task's last.

    Only while the run holds the tracking (or the tracking ended, or another
    run ended the task in the same state without results), the stage is current
    and no next stage is being sent; from then on, no run sends a next stage
    after it (cf. :py:func:`_start`). The final state and logs of the task are
    stored in the same write, so that a run that is lost, or fails later,
    leaves nothing to decide again; so is how it ends, for later runs. The
    snapshot of the `forward` phase is no longer needed, and removed.
    `MISSING_FIELD` says that the plugins still have to be told, by a later
    poll if this one can't.

    Args:
        kwargs: Arguments of the poll.
        claim: Token of the run of the poll; `None` if the tracking ended.
        outcome: How to finish the task; if `unless_canceled`, the stage is
            marked only if no cancel was requested, checked in the same write.
        store: Stores the end of the task with its state and logs.

    Returns:
        Whether the stage is marked.
    """
    remote_id = kwargs["remote_task_id"]
    state = str(outcome.response.state)
    query = {
        "tes_endpoint.task_id": remote_id,
        # not once a run stored logs that a plugin judged
        "stages.end.judged": {"$ne": True},
        **(
            {POLL_FIELD: TRACKING_ENDED}
            if claim is None
            else {
                SENDING_FIELD: {"$exists": False},
                "$or": [
                    {CLAIM_FIELD: claim},
                    {NO_RESULTS_FIELD: True, "task.state": state},
                ],
            }
        ),
        **(NOT_CANCELED if outcome.unless_canceled else {}),
    }
    fields = {
        "task.state": state,
        MISSING_FIELD: MISSING_EVENT,
        FINISHING_FIELD: remote_id,
        END_FIELD: {
            "state": state,
            "note": outcome.note,
            "keep": outcome.keep,
            "judged": outcome.judged,
        },
    }
    # a stage is still marked as being sent only if the tracking ended meanwhile:
    # `_start` cancels it, and later polls must not take it as lost (cf.
    # `_blocked`)
    unset = dict.fromkeys(
        [
            FORWARD_FIELD,
            FINISHED_AT_FIELD,
            SENDING_FIELD,
            DONE_FIELD,
            NO_RESULTS_FIELD,
        ],
        "",
    )
    return store(outcome, query, {"$set": fields, "$unset": unset})


def _cancel_in(document: dict[str, Any]) -> bool:
    """Check whether a stored task's cancel was requested.

    Args:
        document: Stored task.

    Returns:
        Whether a cancel request is stored, or the task is being canceled.
    """
    return (document.get("tracking") or {}).get("cancel_requested") is not None or (
        (document.get("task") or {}).get("state") in CANCEL_STATES
    )


def _tracking_ended(document: dict[str, Any]) -> bool:
    """Check whether proTES ended the tracking of a task.

    Args:
        document: Stored task.

    Returns:
        Whether it did (cf. `TRACKING_ENDED`).
    """
    return bool((document.get("tracking") or {}).get("poll") == TRACKING_ENDED)


def _blocked(document: dict[str, Any], kwargs: dict[str, Any]) -> Outcome | None:
    """Check whether a poll may act on a finished stage.

    Args:
        document: Stored task.
        kwargs: Arguments of the poll.

    Returns:
        `Started` with the current stage if the poll is of an earlier one
        (the run that holds the tracking polls the current stage next);
        `Stale` if the poll is of an earlier stage while the next one is
        sent; `Waiting` if another run may still send the next stage;
        `Failed` if a lost run may have sent it; `None` if the poll may act.
        If proTES ended the tracking, a poll of the current stage always may,
        as no next stage is sent any more.
    """
    worker_id = kwargs["worker_id"]
    sending = (document.get(STAGES_FIELD) or {}).get("sending")
    current = (document.get("tes_endpoint") or {}).get("task_id")
    ended = _tracking_ended(document)
    if current != kwargs["remote_task_id"]:
        if ended or sending or not current:
            logger.debug("[%s] Poll of an earlier stage", worker_id)
            return Stale()
        # the run holds the tracking (e.g., a poll scheduled by a run that
        # took over while the stage was sent): it goes on with the current
        # stage, as no other run may schedule its polls
        logger.debug("[%s] Poll of an earlier stage: polling %r", worker_id, current)
        return Started(remote_task_id=current)
    if ended or not sending:
        return None
    if time.time() - sending.get("at", 0) < SENDING_GRACE:
        # polled again, so that a lost run is noticed after the grace time;
        # a run that stores the stage takes the tracking back (cf. `_start`)
        logger.debug("[%s] Next stage being sent by another run", worker_id)
        return Waiting()
    return Failed(
        query={"worker_id": worker_id, SENDING_FIELD: sending},
        message=(
            f"proTES may have sent stage {sending.get('name')!r} of the task to"
            " its TES instance, but its identifier there is unknown"
        ),
    )


def _ask(
    document: dict[str, Any], kwargs: dict[str, Any], response: Any, full: bool
) -> Asked:
    """Ask the plugins that ran for a task what follows its finished stage.

    Args:
        document: Stored task.
        kwargs: Arguments of the poll.
        response: The finished remote task.
        full: Whether `response` is in the view `FULL`.

    Returns:
        The answer (cf. :py:func:`pro_tes.stages.hooks.ask`); `Finish()` if
        no plugin with the hook ran for the task, or the plugins can't be
        loaded or aren't known, which counts as failed.
    """
    stages = document.get(STAGES_FIELD) or {}
    task = document.get("task") or {}
    event = StageFinished(
        task_id=task.get("id", ""),
        user_id=document.get("user_id"),
        acting_for=document.get("acting_for"),
        backend=kwargs["remote_host"],
        stage=stages.get("name", FIRST),
        number=stages.get("number", 0),
        task=_owner_task(document),
        remote=_without_credentials(_json(response)),
        full=full,
        plugins=tuple(_plugins(document)),
    )
    ran = set(event.plugins)
    hooked = stages.get("plugins")
    if isinstance(hooked, list):
        # known since the task was created, also if one isn't loaded now
        ran &= set(hooked)
    if not isinstance((document.get("provenance") or {}).get("plugins"), dict):
        # it couldn't be built when the task was created
        logger.error(
            "[%s] Plugins of the task unknown: the stage finishes the task",
            kwargs["worker_id"],
        )
        return Asked(Finish(), failed=True)
    if not ran:
        return Asked(Finish(), asked=False)
    try:
        host = get_host()
    except Exception:
        logger.exception(
            "[%s] Plugins not loaded: the stage finishes the task", kwargs["worker_id"]
        )
        return Asked(Finish(), failed=True)
    timeout = get_custom_config(CustomConfig).task_stages.timeout
    return ask(host, ran, event, timeout, hooked=isinstance(hooked, list))


@dataclass(frozen=True)
class _Next:
    """Next stage of a task, to be sent.

    Attributes:
        answer: The plugin's answer.
        number: Number of the stage.
        outbound: The request to the backend, after the `forward` phase.
        task: The task to send, as it is relayed.
        stages: Stored stages of the task (`stages`).
    """

    answer: NextStage
    number: int
    outbound: OutboundRequest
    task: tes.Task
    stages: dict[str, Any]


def _go_on(
    collection: Collection[dict[str, Any]],
    cli: Any,
    kwargs: dict[str, Any],
    claim: str,
    done: Done,
    document: dict[str, Any],
    answer: NextStage,
) -> Outcome:
    """Start the next stage that a plugin asked for, if it may start.

    Args:
        collection: Database collection of the tasks.
        cli: Client of the backend.
        kwargs: Arguments of the poll.
        claim: Token of the run of the poll.
        done: The task as the current stage finished.
        document: Stored task.
        answer: The plugin's answer.

    Returns:
        What follows (cf. :py:func:`finished`): `Done` as the stage finished
        if the task has `max_stages` already or the next one can't be
        relayed (e.g., a plugin rejects it in the `forward` phase), then with
        a system log that says so; `Done` as `CANCELED` if a cancel was
        requested, also with `max_stages`.
    """
    worker_id = kwargs["worker_id"]
    stages = document.get(STAGES_FIELD) or {}
    number = stages.get("number", 0) + 1
    max_stages = get_custom_config(CustomConfig).task_stages.max_stages
    if _cancel_in(document):
        # also if a run of an earlier version was finishing the task, which
        # didn't store whether as `CANCELED`
        return _canceled(done)
    if number >= max_stages:
        logger.warning(
            "[%s] Stage %r not started: at most %d stages per task",
            worker_id,
            answer.name,
            max_stages,
        )
        return replace(done, unless_canceled=True)
    if stages.get("finishing") == kwargs["remote_task_id"]:
        # by a lost run of an earlier version, which stored no `end`
        return done
    relayed = _outbound(
        host=get_host(),
        backend=cli.backend,
        document=document,
        stage=StageInfo(name=answer.name, number=number),
        payload=answer.task,
    )
    if relayed is None:
        # a cancel may be requested until the task is marked as finishing
        return replace(done, note=_not_started(answer.name), unless_canceled=True)
    outbound, task = relayed
    return _start(
        collection=collection,
        cli=cli,
        kwargs=kwargs,
        claim=claim,
        done=done,
        stage=_Next(
            answer=answer, number=number, outbound=outbound, task=task, stages=stages
        ),
    )


def _why_not_sent(exc: Exception) -> str:
    """Describe why the next stage wasn't sent, without data of the task.

    Messages of errors may quote what a plugin wrote (the text and title of a
    rejection, the changed request and its headers), which may name data of
    the owner: only those of known errors are kept, which name the step or the
    field, and those of failed requests (but not of requests that `requests`
    refuses as invalid, which are also `ValueError`s).

    Args:
        exc: Error of the `forward` phase, or of relaying or sending the task.

    Returns:
        The step and status of a rejection, otherwise the name of the error,
        and its message if safe.
    """
    if isinstance(exc, PipelineRejected):
        return f"rejected in step {exc.step!r} with status {exc.code}"
    if isinstance(exc, SAFE_ERRORS) or (
        isinstance(exc, REQUEST_ERRORS) and not isinstance(exc, ValueError)
    ):
        return error_text(exc)
    return type(exc).__name__


def _outbound(
    host: PluginHost,
    backend: Backend,
    document: dict[str, Any],
    stage: StageInfo,
    payload: dict[str, Any],
) -> tuple[OutboundRequest, tes.Task] | None:
    """Get the request and task of the next stage, as relayed to the backend.

    As for the first stage: the `forward` phase of the task's pipeline runs
    (from its snapshot, cf. :py:func:`store_snapshot`), then the task is
    relayed (cf. :py:func:`pro_tes.gateway.relayed_task`), with the identity
    tags of the first stage. Never without the phase, which may isolate users
    (e.g., the data placement plugin maps URLs into the owner's directory):
    tasks without a snapshot (e.g., created before proTES stored snapshots)
    get no further stage.

    Nothing is marked in the database yet: if two runs of the poll get here,
    the phase runs in both, and :py:func:`_start` lets one send the stage.

    Args:
        host: Plugin host of the worker.
        backend: Backend of the task.
        document: Stored task.
        stage: Name and number of the stage.
        payload: Task of the plugin's answer; changed in place.

    Returns:
        The outbound request after the phase and the task, or `None` if the
        stage can't be sent (logged).
    """
    stages = document.get(STAGES_FIELD) or {}
    endpoint = document.get("tes_endpoint") or {}
    task_id = (document.get("task") or {}).get("id")
    snapshot = stages.get("forward")
    if snapshot is None:
        logger.warning(
            "Task '%s': stage %r not started: no `forward` phase stored for it",
            task_id,
            stage.name,
        )
        return None
    try:
        outbound = host.forward_stage(
            ForwardSnapshot.model_validate_json(snapshot),
            backend=backend,
            payload=sanitize_task(payload),
            stage=stage,
            method="POST",
            path=TASKS_PATH,
        )
        task = relayed_task(
            outbound.payload,
            prefix=host.conf.tags.prefix,
            version=TesVersion.parse(endpoint.get("tes_version")) or CANONICAL,
        )
    except Exception as exc:
        logger.warning(
            "Task '%s': stage %r not started, it can't be sent: %s",
            task_id,
            stage.name,
            _why_not_sent(exc),
        )
        return None
    identity = stages.get("identity") or {}
    if identity:
        task.tags = {**(task.tags or {}), **identity}
    return outbound, task


def _start(
    collection: Collection[dict[str, Any]],
    cli: Any,
    kwargs: dict[str, Any],
    claim: str,
    done: Done,
    stage: _Next,
) -> Outcome:
    """Send the next stage of a task, and store it.

    Marked as being sent first, only while the run of the poll holds the
    tracking (which proTES hasn't ended, e.g., as the task's time was up
    while the `forward` phase ran), the stage is current and no cancel was
    requested, so that no other run sends it too.

    Args:
        collection: Database collection of the tasks.
        cli: Client of the backend.
        kwargs: Arguments of the poll.
        claim: Token of the run of the poll.
        done: The task as the current stage finished.
        stage: The next stage.

    Returns:
        `Started`; `Done` as `CANCELED` if a cancel was requested; `Stale` if
        another run took over or the tracking ended; `Failed` if the backend
        didn't accept it.
    """
    worker_id = kwargs["worker_id"]
    remote_id = kwargs["remote_task_id"]
    name = stage.answer.name
    sending = {"name": name, "number": stage.number, "at": time.time()}
    marked = collection.update_one(
        {
            "worker_id": worker_id,
            CLAIM_FIELD: claim,
            POLL_FIELD: {"$ne": TRACKING_ENDED},
            "tes_endpoint.task_id": remote_id,
            SENDING_FIELD: {"$exists": False},
            # another run of the poll decided to finish the task with it
            FINISHING_FIELD: {"$ne": remote_id},
            **NOT_CANCELED,
        },
        {"$set": {SENDING_FIELD: sending}},
    )
    if not marked.modified_count:
        if _cancel_requested(collection, worker_id):
            return _canceled(done)
        if collection.find_one(
            {"worker_id": worker_id, FINISHING_FIELD: remote_id},
            projection={"_id": True},
        ):
            logger.info(
                "[%s] Stage %r not started: the task finishes with this one",
                worker_id,
                name,
            )
            return done
        return Stale()
    try:
        new_id, _ = cli.forward(stage.outbound, task=stage.task)
    except Exception as exc:
        logger.error("[%s] Stage %r not sent: %s", worker_id, name, _why_not_sent(exc))
        return Failed(
            query={"worker_id": worker_id, SENDING_FIELD: sending},
            message=f"proTES couldn't send stage {name!r} of the task",
        )
    # the task as it was before, to know whether it was being canceled
    before = collection.find_one_and_update(
        {
            "worker_id": worker_id,
            SENDING_FIELD: sending,
            "tes_endpoint.task_id": remote_id,
            POLL_FIELD: {"$ne": TRACKING_ENDED},
            # e.g., stored by a run of the poll that another one took over
            "task.state": {"$nin": States.FINISHED},
        },
        {
            "$set": {
                # this run tracks the stage, and passes the tracking on, even
                # if another run took over meanwhile (cf. `_schedule` of the
                # tracking)
                CLAIM_FIELD: claim,
                POLL_FIELD: kwargs["poll"],
                "tes_endpoint.task_id": new_id,
                "stages.number": stage.number,
                "stages.name": name,
                "task.state": TesState.RUNNING.value,
            },
            "$push": {
                HISTORY_FIELD: history_entry(stage.stages, remote_id, done.response)
            },
            "$unset": {SENDING_FIELD: "", **dict.fromkeys(STAGE_TRACKING, "")},
        },
        projection={"_id": False, "task.state": True},
        return_document=ReturnDocument.BEFORE,
    )
    if before is None:
        # e.g., the tracking ended meanwhile: the stage must not run untracked
        logger.error(
            "[%s] Stage %r sent as %r, but not stored", worker_id, name, new_id
        )
        _cancel(cli, worker_id, new_id)
        collection.update_one(
            {"worker_id": worker_id, SENDING_FIELD: sending},
            {"$unset": {SENDING_FIELD: ""}},
        )
        return Stale()
    logger.info("[%s] Stage %r sent: %s", worker_id, name, new_id)
    collection.update_one(
        {"worker_id": worker_id, "provenance": {"$type": "object"}},
        {
            "$push": {
                "provenance.stages": {
                    "name": name,
                    "number": stage.number,
                    "remote_task_id": new_id,
                }
            }
        },
    )
    was_canceling = (before.get("task") or {}).get("state") in CANCEL_STATES
    if was_canceling or _cancel_requested(collection, worker_id):
        _cancel(cli, worker_id, new_id)
        collection.update_one(
            {"worker_id": worker_id, "task.state": {"$in": States.TO_CANCEL}},
            {
                "$set": {
                    "task.state": TesState.CANCELING.value,
                    CANCELED_AT_FIELD: time.time(),
                }
            },
        )
    return Started(remote_task_id=new_id)


def _cancel_requested(collection: Collection[dict[str, Any]], worker_id: str) -> bool:
    """Check whether the cancel of a task was requested.

    Args:
        collection: Database collection of the tasks.
        worker_id: Worker identifier of the task.

    Returns:
        Whether it was (`CANCEL_REQUESTED_FIELD`), or the task is being
        canceled (`CANCEL_STATES`).
    """
    return (
        collection.find_one(
            {
                "worker_id": worker_id,
                "$or": [
                    {CANCEL_REQUESTED_FIELD: {"$exists": True}},
                    {"task.state": {"$in": list(CANCEL_STATES)}},
                ],
            },
            projection={"_id": True},
        )
        is not None
    )


def _cancel(cli: Any, worker_id: str, remote_id: str) -> None:
    """Cancel the task of a stage at its backend; errors are logged only.

    Args:
        cli: Client of the backend.
        worker_id: Worker identifier of the task.
        remote_id: Identifier of the remote task of the stage.
    """
    try:
        cli.cancel_task(remote_id)
    except Exception as exc:
        # not sent again, as for tasks that their owners canceled (cf.
        # `_retry_stuck_cancel` of the tracking, for stuck tasks only): a
        # task being canceled stays `CANCELING`, tracked until its stage
        # ends or `max_cancel_time` passes
        logger.warning(
            "[%s] Stage %r not canceled: %s",
            worker_id,
            remote_id,
            error_text(exc),
        )
