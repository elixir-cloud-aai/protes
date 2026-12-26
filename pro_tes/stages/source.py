"""proTES' source of finished stages: its task tracking.

A task gets stages only if a plugin of the configuration defines the hook
`on_stage_finished` when it is created (cf. :py:func:`start_fields`). Its
stored document then has the field `stages`:

- `number`, `name`: the current stage (0, `first` for the task as it was
  forwarded);
- `identity`: the gateway's identity tags of the submitter that the first
  stage was sent with, if its backend gets them, added to later stages too;
- `history`: the finished earlier stages (name, number, remote identifier,
  final state, times of their task logs and sizes of their outputs);
- `finishing`: the remote identifier of the stage that a run of the poll
  decided to finish the task with: no run sends a next stage after it;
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
logs), or the next stage is sent to the same backend, with proTES'
credentials for it, and tracked by the same chain of polls. Each poll names
the remote task that it polls: polls of an earlier stage change nothing.
"""

from dataclasses import dataclass
import json
import logging
import time
from typing import Any

import attr
from foca import get_custom_config
from foca.plugins import OutboundRequest
from foca.plugins.runtime import get_host
from foca_plugins.tes.data.placement import (
    InvalidUrl,
    LocationIndexConfig,
    LocationIndexPlugin,
    StorageMap,
)
from pymongo import ReturnDocument
from pymongo.collection import Collection
import tes

from pro_tes.config_models import DEFAULT_API_PATH, CustomConfig
from pro_tes.events.source import _plugins
from pro_tes.ga4gh.tes.models import TesState
from pro_tes.ga4gh.tes.states import States
from pro_tes.ga4gh.tes.versions import CANONICAL, TesVersion
from pro_tes.gateway import relayed_task
from pro_tes.stages.event import FIRST, Finish, NextStage, StageFinished
from pro_tes.stages.history import HISTORY_FIELD, history_entry
from pro_tes.stages.hooks import ask, enabled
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
CANCEL_REQUESTED_FIELD = "tracking.cancel_requested"
# as in the tracking (cf. :py:mod:`pro_tes.tasks.track_task_progress`)
CLAIM_FIELD = "tracking.claim"
POLL_FIELD = "tracking.poll"
CANCELED_AT_FIELD = "tracking.canceled_at"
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
    if not enabled():
        return {}
    return {STAGES_FIELD: {"number": 0, "name": FIRST, "identity": dict(identity)}}


@dataclass(frozen=True)
class Done:
    """Finish the task with this view of its backend (possibly with fewer logs).

    Attributes:
        response: The task, as it is stored.
    """

    response: Any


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


def _with_executor_logs(response: Any, keep: tuple[tuple[int, ...], ...]) -> Any:
    """Get a copy of a finished task with fewer executor logs.

    Args:
        response: The task (`tes.Task`).
        keep: Per task log, the indexes of the executor logs to keep.

    Returns:
        The copy.
    """
    logs = [
        attr.evolve(log, logs=[(log.logs or [])[index] for index in indexes])
        for log, indexes in zip(response.logs or [], keep, strict=True)
    ]
    return attr.evolve(response, logs=logs)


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


def _canceled(response: Any) -> Done:
    """Finish a task as `CANCELED`, with the logs of its last stage.

    Args:
        response: The finished remote task of the last stage.

    Returns:
        The outcome.
    """
    return Done(attr.evolve(response, state=TesState.CANCELED.value))


def _late(
    document: dict[str, Any], kwargs: dict[str, Any], response: Any, full: bool
) -> Outcome:
    """Get what follows a finished stage after proTES ended the tracking.

    A late poll stores the final state of the current stage that the
    backend reports, also after proTES ended the tracking (e.g., as
    `SYSTEM_ERROR` after a timeout), but starts no further stage.

    Args:
        document: Stored task.
        kwargs: Arguments of the poll.
        response: The finished remote task.
        full: Whether `response` is in the view `FULL`.

    Returns:
        `Done` with the stage; `Stale` if the poll is of an earlier stage,
        or if the plugins ask for a next stage that proTES refuses (cf.
        :py:func:`_go_on`): the task then stays `SYSTEM_ERROR`, and doesn't
        finish with a stage that wasn't meant to be its last.
    """
    if (document.get("tes_endpoint") or {}).get("task_id") != kwargs["remote_task_id"]:
        return Stale()
    answer = _ask(document, kwargs, response, full)
    if isinstance(answer, NextStage) and _refused(answer, document, kwargs):
        return Stale()
    keep = answer.keep if isinstance(answer, Finish) else None
    return Done(response if keep is None else _with_executor_logs(response, keep))


def finished(
    collection: Collection[dict[str, Any]],
    cli: Any,
    kwargs: dict[str, Any],
    claim: str,
    response: Any,
    full: bool,
) -> Outcome:
    """Ask the plugins what follows a finished stage, and start the next one.

    Called for tasks with stages only (cf. :py:func:`start_fields`), before
    anything of the finished stage is stored. Any error of a plugin counts as
    `Finish()` (cf. :py:func:`pro_tes.stages.hooks.ask`).

    Args:
        collection: Database collection of the tasks.
        cli: Client of the backend.
        kwargs: Arguments of the poll (cf.
            :py:func:`pro_tes.tasks.track_task_progress.task__track_task_progress`).
        claim: Token of the run of the poll.
        response: The finished remote task.
        full: Whether `response` is in the view `FULL`.

    Returns:
        What to do: finish the task with a view (`Done`), nothing (`Stale`),
        end it as `SYSTEM_ERROR` (`Failed`), or track the next stage
        (`Started`).
    """
    document = collection.find_one(
        {"worker_id": kwargs["worker_id"]}, projection=PROJECTION
    )
    if document is None:
        return Stale()
    if (document.get("tracking") or {}).get("poll") == TRACKING_ENDED:
        return _late(document, kwargs, response, full)
    blocked = _blocked(document, kwargs)
    if blocked is not None:
        return blocked
    answer = _ask(document, kwargs, response, full)
    outcome: Outcome
    if isinstance(answer, Finish):
        outcome = Done(
            response
            if answer.keep is None
            else _with_executor_logs(response, answer.keep)
        )
    else:
        outcome = _go_on(
            collection=collection,
            cli=cli,
            kwargs=kwargs,
            claim=claim,
            response=response,
            document=document,
            answer=answer,
        )
    if isinstance(outcome, Done) and not _finishing(collection, kwargs, claim):
        # another run took over while the plugins were asked, and may have
        # sent the next stage: the end of this one is no longer the task's
        logger.debug("[%s] Stage no longer current: not finished", kwargs["worker_id"])
        return Stale()
    return outcome


def _finishing(
    collection: Collection[dict[str, Any]], kwargs: dict[str, Any], claim: str
) -> bool:
    """Mark the stage that a run of a poll polled as the task's last.

    Only while the run holds the tracking, the stage is current and no next
    stage is being sent; from then on, no run sends a next stage after it
    (cf. :py:func:`_start`), so that the end that the run stores stays the
    task's. Other runs may still finish the same stage (e.g., if this run is
    lost before it stored the end).

    Args:
        collection: Database collection of the tasks.
        kwargs: Arguments of the poll.
        claim: Token of the run of the poll.

    Returns:
        Whether the stage is marked.
    """
    remote_id = kwargs["remote_task_id"]
    marked = collection.update_one(
        {
            "worker_id": kwargs["worker_id"],
            CLAIM_FIELD: claim,
            "tes_endpoint.task_id": remote_id,
            SENDING_FIELD: {"$exists": False},
        },
        {"$set": {FINISHING_FIELD: remote_id}},
    )
    return bool(marked.matched_count)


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
    """
    worker_id = kwargs["worker_id"]
    sending = (document.get(STAGES_FIELD) or {}).get("sending")
    current = (document.get("tes_endpoint") or {}).get("task_id")
    if current != kwargs["remote_task_id"]:
        if sending or not current:
            logger.debug("[%s] Poll of an earlier stage", worker_id)
            return Stale()
        # the run holds the tracking (e.g., a poll scheduled by a run that
        # took over while the stage was sent): it goes on with the current
        # stage, as no other run may schedule its polls
        logger.debug("[%s] Poll of an earlier stage: polling %r", worker_id, current)
        return Started(remote_task_id=current)
    if not sending:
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
) -> Finish | NextStage:
    """Ask the plugins that ran for a task what follows its finished stage.

    Args:
        document: Stored task.
        kwargs: Arguments of the poll.
        response: The finished remote task.
        full: Whether `response` is in the view `FULL`.

    Returns:
        The answer (cf. :py:func:`pro_tes.stages.hooks.ask`); `Finish()` if
        no plugin ran for the task, or the plugins can't be loaded.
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
    if not event.plugins:
        return Finish()
    try:
        host = get_host()
    except Exception:
        logger.exception(
            "[%s] Plugins not loaded: the stage finishes the task", kwargs["worker_id"]
        )
        return Finish()
    timeout = get_custom_config(CustomConfig).task_stages.timeout
    return ask(host, event.plugins, event, timeout)


@dataclass(frozen=True)
class _Next:
    """Next stage of a task, to be sent.

    Attributes:
        answer: The plugin's answer.
        number: Number of the stage.
        task: The task to send, as it is relayed.
        stages: Stored stages of the task (`stages`).
    """

    answer: NextStage
    number: int
    task: tes.Task
    stages: dict[str, Any]


def _go_on(
    collection: Collection[dict[str, Any]],
    cli: Any,
    kwargs: dict[str, Any],
    claim: str,
    response: Any,
    document: dict[str, Any],
    answer: NextStage,
) -> Outcome:
    """Start the next stage that a plugin asked for, if it may start.

    Args:
        collection: Database collection of the tasks.
        cli: Client of the backend.
        kwargs: Arguments of the poll.
        claim: Token of the run of the poll.
        response: The finished remote task of the current stage.
        document: Stored task.
        answer: The plugin's answer.

    Returns:
        What follows (cf. :py:func:`finished`): `Done` as the stage finished
        if the task has `max_stages` already or the next one can't be
        relayed; `Done` as `CANCELED` if a cancel was requested.
    """
    worker_id = kwargs["worker_id"]
    stages = document.get(STAGES_FIELD) or {}
    number = stages.get("number", 0) + 1
    max_stages = get_custom_config(CustomConfig).task_stages.max_stages
    if number >= max_stages:
        logger.warning(
            "[%s] Stage %r not started: at most %d stages per task",
            worker_id,
            answer.name,
            max_stages,
        )
        return Done(response)
    if _cancel_in(document):
        return _canceled(response)
    host = get_host()
    outbound = _outbound(answer, document, host.conf.tags.prefix, worker_id)
    if outbound is None:
        return Done(response)
    refusal = _placement_refusal(outbound, host, _plugins(document))
    if refusal is not None:
        placement, reason = refusal
        logger.error(
            "[%s] Stage %r not started: %s, of plugin %r",
            worker_id,
            answer.name,
            reason,
            placement,
        )
        return Failed(
            query={
                "worker_id": worker_id,
                CLAIM_FIELD: claim,
                "tes_endpoint.task_id": kwargs["remote_task_id"],
                POLL_FIELD: {"$ne": TRACKING_ENDED},
                SENDING_FIELD: {"$exists": False},
            },
            message=(
                f"proTES refused stage {answer.name!r} of the task: it has"
                f" {reason}, which the data placement plugin {placement!r}"
                " acts on, but the plugin doesn't run for later stages"
            ),
        )
    return _start(
        collection=collection,
        cli=cli,
        kwargs=kwargs,
        claim=claim,
        response=response,
        stage=_Next(answer=answer, number=number, task=outbound, stages=stages),
    )


def _refused(
    answer: NextStage, document: dict[str, Any], kwargs: dict[str, Any]
) -> bool:
    """Check whether a next stage is refused for URLs of a data placement plugin.

    Args:
        answer: The plugin's answer.
        document: Stored task.
        kwargs: Arguments of the poll.

    Returns:
        Whether the next stage can be relayed, and has URLs that a data
        placement plugin that ran for the task would act on (cf.
        :py:func:`_placement_refusal`).
    """
    host = get_host()
    outbound = _outbound(answer, document, host.conf.tags.prefix, kwargs["worker_id"])
    return (
        outbound is not None
        and _placement_refusal(outbound, host, _plugins(document)) is not None
    )


# Why a next stage is refused (cf. `_placement_refusal`); no URLs, which may
# hold credentials or names of the owner's data
_LOGICAL_URLS = "input or output URLs in the logical work dir"
_NODE_URLS = (
    "input or output URLs at a Node's storage, which would not be mapped into"
    " the owner's directory"
)
_MISSPELLED_URLS = (
    "input or output URLs that are unsafe at a Node's storage, or spelled"
    " otherwise than the storage prefixes"
)


def _placement_refusal(
    task: tes.Task, host: Any, ran: list[str]
) -> tuple[str, str] | None:
    """Find a data placement plugin that would act on the URLs of a task.

    The pipeline doesn't run for later stages, so such a plugin (cf.
    `foca_plugins.tes.data.placement`) would neither resolve their logical
    URLs, nor map URLs at a Node's storage into the owner's directory, nor
    refuse other spellings of storage URLs, nor index their outputs (#617):
    the URLs would reach the backend as they are, and could read or write
    other owners' directories. Until the plugin runs for later stages, a
    next stage is refused if it has a URL that the plugin's `forward` step
    would rewrite or refuse (a stopgap, #632): in the logical work dir; at a
    Node's storage, unless the plugin's `shared_work_dir` is on (then the
    plugin doesn't rewrite them either); unsafe at a Node or another
    spelling of a storage URL (cf. `StorageMap.check_spelling()`); or more
    URLs than the plugin's `max_task_urls`.

    Args:
        task: The task of the next stage, as it is relayed.
        host: Plugin host of the worker.
        ran: Identifiers of the plugins that ran when the task was created
            (only those acted on its first stage).

    Returns:
        The identifier of a loaded location index plugin that ran for the
        task and would act on a URL of the task, and why (no URL); `None`
        if there is none.
    """
    # A stopgap that reads the placement plugin's settings on purpose: to be
    # removed once the forward phase runs for later stages (#617)
    urls = [
        item.url
        for item in [*(task.inputs or []), *(task.outputs or [])]
        if isinstance(getattr(item, "url", None), str)
    ]
    for plugin_id, loaded in host.plugins.items():
        if plugin_id not in ran or not isinstance(loaded.instance, LocationIndexPlugin):
            continue
        reason = _acted_on(urls, loaded.instance.config)
        if reason is not None:
            return str(plugin_id), reason
    return None


def _acted_on(urls: list[str], config: LocationIndexConfig) -> str | None:
    """Check whether a data placement plugin would act on URLs.

    Args:
        urls: Input and output URLs of a task.
        config: Settings of the plugin.

    Returns:
        Why the plugin would rewrite or refuse the URLs (cf.
        :py:func:`_placement_refusal`), or `None` if it would pass them as
        they are.
    """
    if len(urls) > config.max_task_urls:
        return f"more than {config.max_task_urls} input and output URLs"
    storage = StorageMap.from_config(config)
    for url in urls:
        try:
            logical = storage.relative(url) is not None
        except InvalidUrl:
            logical = True
        if logical:
            return _LOGICAL_URLS
        # an unsafe path below the logical prefix counts as logical, as the
        # stage would name the work dir either way; other rejections of the
        # plugin (unsafe at a Node, other spellings) share one reason
        try:
            located = storage.locate(url)
            if located is None:
                storage.check_spelling(url)
        except InvalidUrl:
            return _MISSPELLED_URLS
        if located is not None and not config.shared_work_dir:
            return _NODE_URLS
    return None


def _outbound(
    answer: NextStage, document: dict[str, Any], prefix: str, worker_id: str
) -> tes.Task | None:
    """Get the task of the next stage as it is relayed to the backend.

    As the first stage (cf. :py:func:`pro_tes.gateway.relayed_task`), with
    the identity tags of the first stage.

    Args:
        answer: The plugin's answer.
        document: Stored task.
        prefix: Prefix of the tags reserved for the gateway.
        worker_id: Worker identifier of the task.

    Returns:
        The task, or `None` if it can't be relayed (logged).
    """
    endpoint = document.get("tes_endpoint") or {}
    try:
        version = TesVersion.parse(endpoint.get("tes_version")) or CANONICAL
        task = relayed_task(answer.task, prefix=prefix, version=version)
    except Exception as exc:
        logger.warning(
            "[%s] Stage %r not started, the task can't be sent: %s",
            worker_id,
            answer.name,
            error_text(exc),
        )
        return None
    identity = (document.get(STAGES_FIELD) or {}).get("identity") or {}
    if identity:
        task.tags = {**(task.tags or {}), **identity}
    return task


def _start(
    collection: Collection[dict[str, Any]],
    cli: Any,
    kwargs: dict[str, Any],
    claim: str,
    response: Any,
    stage: _Next,
) -> Outcome:
    """Send the next stage of a task, and store it.

    Marked as being sent first, only while the run of the poll holds the
    tracking, the stage is current and no cancel was requested, so that no
    other run sends it too.

    Args:
        collection: Database collection of the tasks.
        cli: Client of the backend.
        kwargs: Arguments of the poll.
        claim: Token of the run of the poll.
        response: The finished remote task of the current stage.
        stage: The next stage.

    Returns:
        `Started`; `Done` as `CANCELED` if a cancel was requested; `Stale` if
        another run took over; `Failed` if the backend didn't accept it.
    """
    worker_id = kwargs["worker_id"]
    remote_id = kwargs["remote_task_id"]
    name = stage.answer.name
    sending = {"name": name, "number": stage.number, "at": time.time()}
    marked = collection.update_one(
        {
            "worker_id": worker_id,
            CLAIM_FIELD: claim,
            "tes_endpoint.task_id": remote_id,
            SENDING_FIELD: {"$exists": False},
            # another run of the poll decided to finish the task with it
            FINISHING_FIELD: {"$ne": remote_id},
            CANCEL_REQUESTED_FIELD: {"$exists": False},
            "task.state": {"$nin": list(CANCEL_STATES)},
        },
        {"$set": {SENDING_FIELD: sending}},
    )
    if not marked.modified_count:
        if _cancel_requested(collection, worker_id):
            return _canceled(response)
        if collection.find_one(
            {"worker_id": worker_id, FINISHING_FIELD: remote_id},
            projection={"_id": True},
        ):
            logger.info(
                "[%s] Stage %r not started: the task finishes with this one",
                worker_id,
                name,
            )
            return Done(response)
        return Stale()
    try:
        new_id, _ = cli.forward(
            OutboundRequest(
                backend=cli.backend,
                method="POST",
                path=f"{DEFAULT_API_PATH}/tasks",
                payload=stage.answer.task,
            ),
            task=stage.task,
        )
    except Exception as exc:
        logger.error("[%s] Stage %r not sent: %s", worker_id, name, error_text(exc))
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
            "$push": {HISTORY_FIELD: history_entry(stage.stages, remote_id, response)},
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
