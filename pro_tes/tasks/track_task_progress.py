"""Celery tasks that track tasks at their TES backends.

A task is tracked by a chain of Celery tasks: each polls the backend once
and, while the task is unfinished, schedules the next poll (`countdown`), so
that no worker process is blocked for the runtime of a task. Messages are
acknowledged after the poll (`acks_late`), so that the broker delivers them
again if a worker is lost; polls that fail because MongoDB is unavailable
are retried, and those that fail because the broker is go back to it.

Each task is tracked by one chain of polls only: each poll has an
identifier, and the stored task holds the identifier of its current poll
(`tracking.poll`) and the time it was claimed (`tracking.polled_at`). Each
poll passes the tracking on to the next one, which gets a new identifier;
polls whose identifier is no longer current do nothing, which ends their
chain. A poll may also take over from the poll that scheduled it
(`previous`), if that one didn't pass the tracking on (e.g., because its
worker was lost). The broker may run the same poll twice at once, e.g., if
it delivers it again after `consumer_timeout` while the first run still
goes on: each run claims the tracking with a token of its own
(`tracking.claim`), and stores states and schedules the next poll only
while its token is current, so that a stale run doesn't write over what the
later one stored (e.g., reopen a finished task). When a worker starts, and
then periodically, the tracking of stored unfinished tasks that haven't
been polled for long is resumed (:py:func:`task__resume_tracking`), e.g., of
tasks whose polls the broker lost.

A task in a final state may still miss its logs and outputs, or the event for
plugins, if storing or sending them failed. The stored task says so
(`MISSING_FIELD`, set in the same write as the state, and removed once nothing
is missing): such a task is polled and resumed like an unfinished one, but its
state never changes, and its backend is polled `MAX_LATE_POLLS` times at most.
Tasks that earlier versions finished don't have the field, and aren't polled
again.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from http import HTTPStatus
import logging
from threading import Event, Thread
import time
from types import SimpleNamespace
from typing import Any, NamedTuple
from uuid import uuid4

import attr
import bson
from bson.errors import BSONError
from bson.objectid import ObjectId
from celery.exceptions import Reject
from celery.signals import worker_ready
from foca import get_collection, get_custom_config
from kombu.exceptions import OperationalError
from pymongo.collection import Collection, ReturnDocument
from pymongo.errors import ConnectionFailure, OperationFailure, PyMongoError
from pymongo.results import UpdateResult
import requests

from pro_tes.accounting import (
    FootprintParameters,
    InvalidLabel,
    backend_parameters,
    finished_usage,
    live_intensities,
    marker_plugins,
    store_usage,
)
from pro_tes.celery_worker import celery
from pro_tes.config_models import CustomConfig
from pro_tes.events.source import (
    DONE_FIELD,
    MISSING_EVENT,
    MISSING_FIELD,
    MISSING_RESULTS,
    NO_RESULTS_FIELD,
    notify_finished,
    pending,
)
from pro_tes.ga4gh.tes.backends import create_client
from pro_tes.ga4gh.tes.models import TesState, TesTask, TesTaskLog
from pro_tes.ga4gh.tes.states import States
from pro_tes.stages import source as stages
from pro_tes.stages.history import stored_logs, with_earlier_stages
from pro_tes.utils.db import (
    TASK_COLLECTION,
    TASK_DB,
    USAGE_COLLECTION,
    DbDocumentConnector,
)
from pro_tes.utils.misc import (
    error_text,
    redact_urls,
    stored_output_url,
    strip_auth,
)
from pro_tes.utils.models import TaskModelConverter

logger = logging.getLogger(__name__)
# Fields of stored tasks with the identifier of the poll tracking them, and
# the time (seconds since the epoch) at which it claimed the tracking (at first,
# the time at which the task's TES instance was stored)
POLL_FIELD = "tracking.poll"
POLLED_AT_FIELD = "tracking.polled_at"
# Field of stored tasks with the token of the run of the poll that claimed
# the tracking last, which fences writes of earlier runs of the same poll
# (e.g., one that the broker delivered again while it still ran)
CLAIM_FIELD = "tracking.claim"
# Field of stored tasks with the identifier of the last poll that started, so
# that a poll delivered again can tell whether it ran before (and its worker
# was lost) or never ran (e.g., returned to the broker unstarted)
STARTED_FIELD = "tracking.started"
# Field of stored tasks with the number of consecutive failed polls, which
# resumed polls continue from
FAILURES_FIELD = "tracking.failures"
# Field of stored tasks with the time (seconds since the epoch) at which they
# were canceled, after which their tracking gives up (`max_cancel_time`)
CANCELED_AT_FIELD = "tracking.canceled_at"
# Field of stored tasks with the time (seconds since the epoch) of the first of
# consecutive polls that their backend answered that it no longer has the task
# (`404`, `410`), after which their tracking gives up (`max_gone_time`)
GONE_SINCE_FIELD = "tracking.gone_since"
# Status codes of backends that no longer have a task
GONE_STATUSES = frozenset({HTTPStatus.NOT_FOUND, HTTPStatus.GONE})
# Fields of stored tasks with the unfinished state that their backend reported
# last, and the time (seconds since the epoch) of the first of the consecutive
# polls that reported it (fewer than `polling.attempts` failed polls in
# between don't count, more start it again), after which their tracking gives
# up in some states (`STUCK_LIMITS`)
STATE_FIELD = "tracking.state"
STATE_SINCE_FIELD = "tracking.state_since"
# Settings of `polling` with the seconds that backends may report tasks in a
# state in a row, by state
STUCK_LIMITS = {
    TesState.QUEUED.value: "max_queued_time",
    TesState.INITIALIZING.value: "max_initializing_time",
}
# Fields of stored tasks that proTES set to `CANCELING` as their backend held
# them too long (cf. :py:func:`_stuck_timed_out`): the setting of the limit,
# and the time (seconds since the epoch) of the last cancel, which polls send
# again every `polling.max_wait` seconds while the backend reports the task
# as unfinished (cf. :py:func:`_retry_stuck_cancel`)
STUCK_FIELD = "tracking.stuck"
STUCK_CANCEL_AT_FIELD = "tracking.stuck_cancel_at"
# Field of stored tasks with the time (seconds since the epoch) at which a
# final state was stored without a poll (`SYSTEM_ERROR` after recovery), as
# the retention of finished tasks counts from it (`pro_tes.retention`)
FINISHED_AT_FIELD = "tracking.finished_at"
# Field of stored tasks with stages with the usage record of the finished task,
# until it is moved to the records, and whether it is from the view `FULL`
USAGE_FIELD = "stages.usage"
USAGE_FULL_FIELD = f"{USAGE_FIELD}.full"
# Final states after which no poll is scheduled any more: not `CANCELED`,
# which versions before 0.6.0 stored while the task still ran at its backend
FINISHED_BY_POLLS = [
    state for state in States.FINISHED if state != TesState.CANCELED.value
]
# Identifier of the poll of tasks whose tracking ended without a final state
# of their backend (`SYSTEM_ERROR`): no poll claims it, and polls running
# meanwhile (e.g., another delivery of the same poll) store no unfinished
# state over it (`_store_state`), so that the task is never resumed
TRACKING_ENDED = "ended"
# Tasks not polled for this many times `polling.max_wait` are resumed by
# `task__resume_tracking`, which runs every `polling.max_wait` seconds
STALE_FACTOR = 3
# Errors of MongoDB and the broker, after which polls are retried
INFRASTRUCTURE_ERRORS = (PyMongoError, OperationalError)
# Doublings of intervals between polls considered (more don't change them)
MAX_DOUBLINGS = 32
# Field of stored tasks with the number of polls whose final state the view
# `FULL` contradicted (cf. :py:func:`_repoll_on_disagreement`)
DISAGREEMENTS_FIELD = "tracking.disagreements"
# Field of stored tasks with the identifier of the poll that counted last
DISAGREED_POLL_FIELD = "tracking.disagreed_poll"
# Times a task is polled again after final states that the view `FULL`
# contradicts (so up to one more contradicted poll); then the final state of
# the last poll is stored, so that the task still finishes
MAX_DISAGREEMENTS = 5
# Field of stored tasks with the number of runs of polls that found them in a
# final state with something missing (`MISSING_FIELD`)
LATE_POLLS_FIELD = "tracking.late_polls"
# Times of the only task log that proTES creates (when it received and forwarded
# the task), which aren't the task's
OWN_TIMES = ["task.logs.0.start_time", "task.logs.0.end_time"]
# Number of these runs after which the backend isn't asked anymore; the intervals
# between them double from `polling.wait` to `polling.max_wait` seconds (by
# default, about an hour in total)
MAX_LATE_POLLS = 12
# Error codes of MongoDB for documents above its size limit
TOO_LARGE_CODES = frozenset({10334, 17419})
# Start of logs that were cut to the size limit, which keeps their end
TRUNCATED = "[start truncated by proTES]\n"


def backoff(failures: int) -> int:
    """Get the number of seconds until the next poll.

    Polls are `polling.wait` seconds apart until `polling.attempts`
    consecutive polls have failed; then the interval doubles with each
    failed poll, up to `polling.max_wait` seconds (values of `max_wait`
    below `wait` count as `wait`).

    Args:
        failures: Number of consecutive failed polls.

    Returns:
        Seconds until the next poll.
    """
    polling = get_custom_config(CustomConfig).controllers.post_task.polling
    if failures < polling.attempts:
        return polling.wait
    return interval(doublings=failures - polling.attempts + 1)


def interval(doublings: int) -> int:
    """Get `polling.wait` seconds, doubled a number of times.

    At most `polling.max_wait` seconds, and at least `polling.wait`.

    Args:
        doublings: Number of times the interval is doubled.

    Returns:
        Seconds.
    """
    polling = get_custom_config(CustomConfig).controllers.post_task.polling
    # capped, so that the interval isn't computed from huge numbers
    doubled = polling.wait * 2 ** min(doublings, MAX_DOUBLINGS)
    return max(polling.wait, min(doubled, polling.max_wait))


class Claim(NamedTuple):
    """Claim of the tracking of a task by a run of a poll.

    Attributes:
        token: Token of the run.
        rerun: Whether a run of the same poll started before.
        missing: What the task, in a final state, still misses, if anything
            (cf. `MISSING_FIELD`).
        late: Number of runs that found something missing, this one included.
    """

    token: str
    rerun: bool
    missing: str | None = None
    late: int = 0


def _claim(
    collection: Collection[dict[str, Any]],
    worker_id: str,
    poll: str | None,
    previous: str | None,
    attempt: int = 0,
) -> Claim | None:
    """Claim the tracking of a task for a run of a poll.

    Each run gets a new token, also another run of the same poll, so that
    only the run that claimed the tracking last stores states and schedules
    the next poll (cf. :py:func:`_store_state`, :py:func:`_schedule`). The
    attempt of the poll is recorded as started (`STARTED_FIELD`), so that
    another delivery of it can tell whether it ran before; a retry of the poll
    (cf. :py:func:`task__track_task_progress`) is another attempt. A task whose
    tracking ended is claimed only if a late poll finished it after all, and
    something is still missing; one that is done (`DONE_FIELD`) never is.

    Args:
        collection: Database collection of the tasks.
        worker_id: Worker identifier of the task.
        poll: Identifier of the poll.
        previous: Identifier of the poll that scheduled it, which it may take
            over from.
        attempt: Number of retries of the poll before this run.

    Returns:
        The claim, if the poll tracks the task; `None` otherwise.
    """
    token = uuid4().hex
    started = {"poll": poll, "attempt": attempt}
    before = collection.find_one_and_update(
        {
            "worker_id": worker_id,
            DONE_FIELD: {"$exists": False},
            "$or": [
                {POLL_FIELD: {"$in": [poll, previous]}},
                {POLL_FIELD: TRACKING_ENDED, MISSING_FIELD: {"$exists": True}},
            ],
        },
        {
            "$set": {
                POLL_FIELD: poll,
                POLLED_AT_FIELD: time.time(),
                CLAIM_FIELD: token,
                STARTED_FIELD: started,
            }
        },
        projection={STARTED_FIELD: True, MISSING_FIELD: True, LATE_POLLS_FIELD: True},
        return_document=ReturnDocument.BEFORE,
    )
    if before is None:
        return None
    # missing in tasks that no poll of this version claimed yet
    tracking = before.get("tracking") or {}
    rerun = tracking.get("started") == started
    if tracking.get("missing") is None:
        return Claim(token=token, rerun=rerun)
    # counted before the backend is polled, so that the number of these polls is
    # limited however they fail; each run gets a number of its own
    counted = collection.find_one_and_update(
        {"worker_id": worker_id, MISSING_FIELD: {"$exists": True}},
        {"$inc": {LATE_POLLS_FIELD: 1}},
        projection={MISSING_FIELD: True, LATE_POLLS_FIELD: True},
        return_document=ReturnDocument.AFTER,
    )
    if counted is None:
        # another run did the rest since
        return None
    tracking = counted["tracking"]
    return Claim(
        token=token,
        rerun=rerun,
        missing=tracking["missing"],
        late=tracking["late_polls"],
    )


def _may_schedule(
    collection: Collection[dict[str, Any]], worker_id: str, claim: str
) -> bool:
    """Check whether a run of a poll may schedule the next poll of a task.

    That is, whether the run still holds the tracking of the task, which no
    poll has finished meanwhile (e.g., a stale run of the poll that got the
    final state), and whose tracking hasn't ended.

    Args:
        collection: Database collection of the tasks.
        worker_id: Worker identifier of the task.
        claim: Token of the run (cf. :py:func:`_claim`).

    Returns:
        Whether no other run claimed the tracking since, and the task is
        unfinished, recovered (cf. :py:func:`_unfinished_or_recovered`) or
        `CANCELED` (stored so by earlier versions while the task still ran),
        or its logs and outputs are missing (`MISSING_RESULTS`).
    """
    document = collection.find_one(
        {
            "worker_id": worker_id,
            CLAIM_FIELD: claim,
            POLL_FIELD: {"$ne": TRACKING_ENDED},
            DONE_FIELD: {"$exists": False},
            "$or": [
                {"task.state": {"$nin": FINISHED_BY_POLLS}},
                {FINISHED_AT_FIELD: {"$exists": True}},
                {MISSING_FIELD: MISSING_RESULTS},
            ],
        },
        projection={"_id": True},
    )
    return document is not None


def _schedule(
    collection: Collection[dict[str, Any]],
    kwargs: dict[str, Any],
    claim: str,
    failures: int,
    unfinished: bool = False,
    gone: bool = False,
    countdown: int | None = None,
) -> None:
    """Schedule the next poll of a task, and pass the tracking on to it.

    The next poll is scheduled first, so that it can take over if passing
    the tracking on fails; not if another run of the poll has claimed the
    tracking since, which then goes on with it, or if a poll has stored a
    final state meanwhile (cf. :py:func:`_may_schedule`). The time since
    which the backend no longer has the task (`GONE_SINCE_FIELD`) is stored
    with the first of consecutive polls that it answers so, and removed with
    any other answer.

    Args:
        collection: Database collection of the tasks.
        kwargs: Arguments of the current poll (cf.
            :py:func:`task__track_task_progress`).
        claim: Token of the run of the poll (cf. :py:func:`_claim`).
        failures: Number of consecutive failed polls.
        unfinished: Whether the backend reported an unfinished state, which
            resets the count of final states that the view `FULL`
            contradicted (cf. :py:func:`_repoll_on_disagreement`).
        gone: Whether the backend answered that it no longer has the task
            (cf. :py:func:`_gone_timed_out`).
        countdown: Seconds until the next poll; by default, those of
            :py:func:`backoff`.
    """
    worker_id = kwargs["worker_id"]
    # not atomic with scheduling: a run that claims the tracking right after
    # this check leaves a successor that may take over (`previous`) and poll
    # the task once more, which stores nothing new for a finished task
    if not _may_schedule(collection=collection, worker_id=worker_id, claim=claim):
        logger.debug("[%s] Tracked by another run of the poll, or finished", worker_id)
        return
    successor = uuid4().hex
    task__track_task_progress.apply_async(
        kwargs={
            **kwargs,
            "poll": successor,
            "previous": kwargs["poll"],
            "failures": failures,
        },
        countdown=backoff(failures) if countdown is None else countdown,
    )
    update: dict[str, Any] = {"$set": {POLL_FIELD: successor, FAILURES_FIELD: failures}}
    unset: dict[str, str] = {}
    if gone:
        # kept if stored by an earlier poll
        update["$min"] = {GONE_SINCE_FIELD: time.time()}
    else:
        unset[GONE_SINCE_FIELD] = ""
    if unfinished:
        unset.update({DISAGREEMENTS_FIELD: "", DISAGREED_POLL_FIELD: ""})
    if unset:
        update["$unset"] = unset
    collection.update_one(
        {"worker_id": worker_id, POLL_FIELD: kwargs["poll"], CLAIM_FIELD: claim},
        update,
    )


def _unfinished_or_recovered() -> list[dict[str, Any]]:
    """Get the conditions of tasks whose tracking may still change their state.

    That is, of unfinished tasks, and of tasks in a final state stored without
    a poll (`FINISHED_AT_FIELD`), e.g., of a task whose creation seemed cut off
    (cf. :py:func:`_fail_cut_off`), but whose tracking started after all; not
    of tasks in a final state that a poll stored.

    Returns:
        Conditions of a MongoDB query, of which one must hold (`$or`).
    """
    return [
        {"task.state": {"$nin": States.FINISHED}},
        {FINISHED_AT_FIELD: {"$exists": True}},
    ]


def _update_without_results(
    collection: Collection[dict[str, Any]],
    query: dict[str, Any],
    update: dict[str, dict[str, Any]],
) -> UpdateResult:
    """Update a task that ends without logs and outputs of this run.

    It is marked so (`NO_RESULTS_FIELD`), unless it has some already (e.g., stored
    by an earlier version).

    Args:
        collection: Database collection of the tasks.
        query: Conditions of the task.
        update: Update operators and fields.

    Returns:
        Result of the update.
    """
    result = collection.update_one(
        {
            **query,
            "task.logs.logs.0": {"$exists": False},
            "task.logs.outputs.0": {"$exists": False},
        },
        {**update, "$set": {**update["$set"], NO_RESULTS_FIELD: True}},
    )
    if result.matched_count:
        return result
    return collection.update_one(query, update)


def _store_state(
    collection: Collection[dict[str, Any]],
    worker_id: str,
    state: str,
    claim: str,
    keep_canceled: bool = True,
    missing: str | None = None,
) -> bool:
    """Store the state of a task.

    Only while the run of the poll holds the tracking (cf. :py:func:`_claim`),
    so that a stale run (e.g., one that the broker delivered again while it
    still ran) doesn't write over the state that a later run stored.
    Unfinished states never replace final states that a poll stored.

    Args:
        collection: Database collection of the tasks.
        worker_id: Worker identifier of the task.
        state: State of the task.
        claim: Token of the run of the poll (cf. :py:func:`_claim`).
        keep_canceled: Whether a stored cancelation (`CANCELING`, or
            `CANCELED` of tasks stored by earlier versions) is kept: backends
            cancel tasks asynchronously, and may report them as running (or
            be unreachable) for a while; also if the task is canceled while
            it is polled. Neither is a task whose tracking ended meanwhile
            (cf. :py:func:`_cancel_timed_out`), e.g., by another delivery of
            the poll.
        missing: What the task still misses in this final state, if anything
            (cf. `MISSING_FIELD`); then nothing is stored if the task is done, or
            only misses its event. With `MISSING_EVENT`, the task will never have
            logs, so the times of proTES are removed from its own.

    Returns:
        Whether the task has the state now; `False` if it was kept as it was.
    """
    query: dict[str, Any] = {"worker_id": worker_id, CLAIM_FIELD: claim}
    if keep_canceled:
        query["task.state"] = {
            "$nin": [TesState.CANCELED.value, TesState.CANCELING.value]
        }
        query[POLL_FIELD] = {"$ne": TRACKING_ENDED}
    if state not in States.FINISHED:
        query["$or"] = _unfinished_or_recovered()
    fields: dict[str, Any] = {"task.state": state}
    unset = [FINISHED_AT_FIELD]
    if missing is not None:
        fields[MISSING_FIELD] = missing
        # e.g., by a write whose answer was lost, or by another run
        query[MISSING_FIELD] = {"$ne": MISSING_EVENT}
        query[DONE_FIELD] = {"$exists": False}
    if missing == MISSING_EVENT:
        unset += OWN_TIMES
    # a recovered task whose state a poll stored is no longer one, so the
    # final state that a poll stores is kept from then on
    update = {"$set": fields, "$unset": dict.fromkeys(unset, "")}
    if missing == MISSING_EVENT:
        result = _update_without_results(collection, query, update)
    else:
        result = collection.update_one(query, update)
    if result.modified_count:
        logger.info("[%s] %s", worker_id, state)
    return bool(result.matched_count)


def _full_task(cli: Any, worker_id: str, remote_task_id: str, basic: Any) -> Any:
    """Get a finished task with all its logs, in the view `FULL`.

    A failure must not lose the final state and the rest of the logs: it is
    logged, and the task of the last poll is used instead.

    Args:
        cli: Client of the backend.
        worker_id: Worker identifier of the task.
        remote_task_id: Identifier of the task at the backend.
        basic: Task as served in the view of the polls.

    Returns:
        The task in the view `FULL`, also if it is in another state than
        `basic` (cf. :py:func:`_repoll_on_disagreement`); `basic` if it can't
        be got, has no logs, or backend logs are not stored
        (`post_task.max_log_size`).
    """
    post_task = get_custom_config(CustomConfig).controllers.post_task
    if not post_task.max_log_size:
        return basic
    try:
        full = cli.get_task(task_id=remote_task_id, view="FULL")
        TaskModelConverter(task=full).convert_task()
    except Exception as exc:
        logger.warning(
            "[%s] Logs of the finished task not available from its backend: %s",
            worker_id,
            type(exc).__name__,
        )
        return basic
    if full.state == basic.state and not full.logs:
        logger.warning(
            "[%s] Logs of the finished task not used: its backend reports none",
            worker_id,
        )
        return basic
    return full


def _counted(collection: Collection[dict[str, Any]], kwargs: dict[str, Any]) -> bool:
    """Check whether a poll counted a contradicted final state.

    That is, whether it was the last poll to do so (cf.
    :py:func:`_repoll_on_disagreement`), e.g., before its worker was lost.

    Args:
        collection: Database collection of the tasks.
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`).

    Returns:
        Whether the poll counted.
    """
    document = collection.find_one(
        {
            "worker_id": kwargs["worker_id"],
            DISAGREED_POLL_FIELD: {"$exists": True, "$eq": kwargs["poll"]},
        },
        projection={"_id": True},
    )
    return document is not None


def _tracked_disagreements(document: dict[str, Any] | None) -> int:
    """Get the count of contradicted final states from a stored task.

    Args:
        document: Stored task, with its field `DISAGREEMENTS_FIELD`, if any.

    Returns:
        The count; `0` without one.
    """
    value: Any = document or {}
    for key in DISAGREEMENTS_FIELD.split("."):
        value = value.get(key) if isinstance(value, dict) else None
    return value if isinstance(value, int) else 0


def _repoll_on_disagreement(
    collection: Collection[dict[str, Any]],
    kwargs: dict[str, Any],
    claim: str,
    state: Any,
) -> bool:
    """Count a final state that the view `FULL` contradicts, and poll again.

    Backends may report a final state briefly (e.g., a TESK while the Job of a
    task is finishing); neither state is stored then. The count is stored with
    the task (`DISAGREEMENTS_FIELD`), and reset when the backend reports an
    unfinished state (cf. :py:func:`_schedule`). After at most
    `MAX_DISAGREEMENTS` polls again (fewer if a poll runs twice, as each run
    counts, or if scheduling the next poll fails after counting), the final
    state of the poll is stored, without the logs of the view `FULL`, so that
    a backend that keeps disagreeing doesn't keep the task from finishing.

    Args:
        collection: Database collection of the tasks.
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`).
        claim: Token of the run of the poll (cf. :py:func:`_claim`).
        state: Final state reported by the poll.

    Returns:
        Whether the poll ends without storing a state: the task is polled
        again, or another poll (or another run of the poll) tracks it now, or
        another delivery of the poll has stored a final state; `False` once
        the limit is reached.
    """
    worker_id = kwargs["worker_id"]
    document = collection.find_one_and_update(
        {
            "worker_id": worker_id,
            POLL_FIELD: kwargs["poll"],
            CLAIM_FIELD: claim,
            # not once another delivery of the poll has stored a final state
            # (but of a recovered task, cf. :py:func:`_unfinished_or_recovered`)
            "$or": _unfinished_or_recovered(),
        },
        {
            "$inc": {DISAGREEMENTS_FIELD: 1},
            "$set": {DISAGREED_POLL_FIELD: kwargs["poll"]},
        },
        projection={DISAGREEMENTS_FIELD: True},
        return_document=ReturnDocument.AFTER,
    )
    if document is None:
        logger.debug("[%s] Tracked by another chain of polls", worker_id)
        return True
    if _tracked_disagreements(document) > MAX_DISAGREEMENTS:
        logger.warning(
            "[%s] Logs of the finished task not used: its backend still"
            " contradicts %s in the view FULL after %d polls again",
            worker_id,
            state,
            MAX_DISAGREEMENTS,
        )
        return False
    logger.warning(
        "[%s] Polling again: the view FULL contradicts the final state %s",
        worker_id,
        state,
    )
    _schedule(collection=collection, kwargs=kwargs, claim=claim, failures=0)
    return True


def _cut(value: str, size: int) -> str:
    """Cut a log to a size, keeping its end, where errors usually are.

    Args:
        value: Log.
        size: Maximum size, in bytes of UTF-8.

    Returns:
        The log, with a note at its start if it was cut, and without what can't
        be encoded (e.g., lone surrogates), which MongoDB can't store.
    """
    data = value.encode("utf-8", errors="replace")
    if len(data) <= size:
        return data.decode()
    note = TRUNCATED if size > len(TRUNCATED) else ""
    # without characters of which the cut leaves only a part
    return note + data[len(data) - size + len(note) :].decode(errors="ignore")


def _log_share(sizes: list[int], limit: int) -> int:
    """Get the size of each log that keeps a set of logs within a limit.

    Args:
        sizes: Sizes of the logs.
        limit: Maximum size of the logs together.

    Returns:
        The size to cut longer logs to: what the shorter ones leave of the
        limit, shared equally; the limit if all logs fit.
    """
    left = limit
    for position, size in enumerate(sorted(sizes)):
        share = left // (len(sizes) - position)
        if size > share:
            return share
        left -= size
    return limit


def _drop_log_texts(logs: list[TesTaskLog]) -> None:
    """Remove the standard output and error and system logs of a task.

    Args:
        logs: Logs of a task; changed in place.
    """
    for log in logs:
        for executor_log in log.logs or []:
            executor_log.stdout = None
            executor_log.stderr = None
        log.system_logs = None


def _drop_logs(logs: list[TesTaskLog]) -> None:
    """Remove all that a backend logged for a task, its outputs included.

    Args:
        logs: Logs of a task; changed in place.
    """
    _drop_log_texts(logs)
    for log in logs:
        log.logs = []
        log.outputs = []


def _add_note(task: TesTask, note: str | None) -> None:
    """Add a system log of proTES to the last task log of a task.

    Args:
        task: Task; its logs are changed in place (a new one if it has none).
        note: System log, if any.
    """
    if note is None:
        return
    task.logs = task.logs or [TesTaskLog(logs=[], outputs=[])]
    log = task.logs[-1]
    log.system_logs = [*(log.system_logs or []), note]


def _refused(exc: Exception) -> bool:
    """Check whether a document can't be stored for its size or its values.

    Args:
        exc: Error of storing it.

    Returns:
        Whether it is too large, or has values that BSON can't express (e.g.,
        integers of more than 64 bits, lone surrogates), so that trying again
        doesn't help.
    """
    if isinstance(exc, OperationFailure):
        return exc.code in TOO_LARGE_CODES
    return isinstance(exc, BSONError | OverflowError | UnicodeEncodeError)


def _store_within_limit(
    store: Callable[[dict[str, Any]], bool],
    worker_id: str,
    task: TesTask,
    note: str | None = None,
) -> bool:
    """Store the logs of a finished task, with less if they can't be stored.

    The size of logs is limited, but not their number, and the limits of
    logs and requests are configured separately, so that documents can
    exceed the limit of MongoDB; values of backends may also not be encodable
    (e.g., lone surrogates in URLs). Trying again wouldn't help, and would keep
    a finished task from ending its tracking.

    Args:
        store: Stores the fields of the task that it gets (`logs`, or none),
            and returns whether it did.
        worker_id: Worker identifier of the task.
        task: Task with the logs to store; its logs may be changed.
        note: System log of proTES, if any, added to whatever logs are kept.

    Returns:
        Whether they were stored, as `store` says.

    Raises:
        pymongo.errors.PyMongoError: MongoDB failed for another reason.
    """
    for reduce in (None, _drop_log_texts, _drop_logs):
        if reduce is not None:
            # also the note, which is added again
            reduce(task.logs or [])
        _add_note(task, note)
        try:
            return store(
                task.model_dump(mode="json", exclude_none=True, include={"logs"})
            )
        except Exception as exc:
            if not _refused(exc):
                raise
            logger.error(
                "[%s] Logs of the finished task can't be stored: %s",
                worker_id,
                type(exc).__name__,
            )
    logger.error("[%s] Logs and outputs of the finished task not stored", worker_id)
    return store({})


def _limit_logs(logs: list[TesTaskLog], limit: int) -> None:
    """Limit the size of the logs of a task.

    Small logs are kept as they are; what they leave of the limit is shared
    equally among the larger ones.

    Args:
        logs: Logs of a task; changed in place.
        limit: Maximum size of its standard output and error and system logs
            together, in bytes of UTF-8; none of them are kept with `0`.
    """
    if not limit:
        _drop_log_texts(logs)
        return
    texts = [
        text
        for log in logs
        for executor_log in log.logs or []
        for text in (executor_log.stdout, executor_log.stderr)
        if text is not None
    ] + [text for log in logs for text in log.system_logs or []]
    size = _log_share(
        [len(text.encode("utf-8", errors="replace")) for text in texts], limit
    )
    for log in logs:
        for executor_log in log.logs or []:
            if executor_log.stdout is not None:
                executor_log.stdout = _cut(executor_log.stdout, size)
            if executor_log.stderr is not None:
                executor_log.stderr = _cut(executor_log.stderr, size)
        if log.system_logs is not None:
            log.system_logs = [_cut(text, size) for text in log.system_logs]


def _redact_system_logs(logs: list[TesTaskLog]) -> None:
    """Redact the URLs in the system logs of a task.

    System logs may quote signed URLs (e.g., of outputs that couldn't be
    uploaded; #604): their queries and credentials are removed (cf.
    :py:func:`pro_tes.utils.misc.redact_urls`).

    Args:
        logs: Logs of a task; changed in place.
    """
    for log in logs:
        if log.system_logs is not None:
            log.system_logs = [redact_urls(text) for text in log.system_logs]


def _final_task(
    db_client: DbDocumentConnector,
    worker_id: str,
    response: Any,
    note: str | None = None,
) -> TesTask:
    """Get a finished task as it is stored, with its state, logs and outputs.

    Standard output and error of executors and system logs are limited to
    `post_task.max_log_size` bytes together, as the size of documents in MongoDB
    is limited (cf. :py:func:`_store_within_limit`). HTTP(S) URLs of outputs
    are stored without query and user info, other URLs without user info
    (cf. :py:func:`pro_tes.utils.misc.stored_output_url`), and system logs
    without queries of HTTP(S) URLs and credentials in URLs (cf.
    :py:func:`pro_tes.utils.misc.redact_urls`).

    Args:
        db_client: Database connector of the task.
        worker_id: Worker identifier of the task.
        response: Task as served by its backend.
        note: System log of proTES that is added to the task when it is
            stored, if any: then a task without logs gets some.

    Returns:
        The stored task, with the state and logs of `response`.

    Raises:
        ValueError: The task has no logs, and there is no note.
    """
    task_converted: TesTask = TaskModelConverter(task=response).convert_task()
    limit = get_custom_config(CustomConfig).controllers.post_task.max_log_size
    # before the logs are cut, which may leave a URL without its scheme
    _redact_system_logs(task_converted.logs or [])
    _limit_logs(task_converted.logs or [], limit)
    document = db_client.get_document()
    document.task.state = task_converted.state
    if note is not None:
        task_converted.logs = task_converted.logs or []
        document.task.logs = document.task.logs or []
    if task_converted.logs is None or document.task.logs is None:
        raise ValueError(f"[{worker_id}] Task has no logs")
    # entries the backend has no log for keep no times of proTES either
    for log in document.task.logs[len(task_converted.logs) :]:
        log.start_time = None
        log.end_time = None
    for index, logs in enumerate(task_converted.logs):
        if index == len(document.task.logs):
            # e.g., of a retry
            document.task.logs.append(TesTaskLog(logs=[], outputs=[]))
        # the backend's times, also none, replace those of proTES (when it
        # received and forwarded the task), which aren't the task's
        document.task.logs[index].start_time = logs.start_time
        document.task.logs[index].end_time = logs.end_time
        document.task.logs[index].logs = logs.logs
        document.task.logs[index].system_logs = logs.system_logs
        # backends may log output URLs with credentials (e.g., of tasks that
        # earlier versions forwarded with them), or signed ones, which carry
        # their signature or token in the query (e.g., presigned URLs, also
        # of the files of directory outputs; #604)
        for output in logs.outputs or []:
            output.url = stored_output_url(output.url)
        document.task.logs[index].outputs = logs.outputs
    return document.task


def _storable(state: str, full: bool) -> dict[str, Any]:
    """Get the conditions under which a run may store a final state with its logs.

    Another run may have stored one since this one started. Its owner may have
    seen that state, so it never changes; its logs are only replaced by those of
    the view `FULL`, which it may lack, unless the task ended without results
    (`NO_RESULTS_FIELD`).

    Args:
        state: Final state to store.
        full: Whether the task was served in the view `FULL`.

    Returns:
        Conditions of the stored task.
    """
    conditions: list[dict[str, Any]] = [
        {
            MISSING_FIELD: {"$exists": False},
            DONE_FIELD: {"$exists": False},
            "$or": [
                *_unfinished_or_recovered(),
                # versions before 0.6.0 stored it while the task still ran
                {"task.state": TesState.CANCELED.value},
            ],
        },
        {MISSING_FIELD: MISSING_RESULTS, "task.state": state},
        {NO_RESULTS_FIELD: True, "task.state": state},
    ]
    if full:
        conditions.append({"task.state": state})
    return {"$or": conditions}


def _store_final(
    db_client: DbDocumentConnector, worker_id: str, response: Any, full: bool
) -> bool:
    """Store the final state, logs and outputs of a finished task without stages.

    All at once, as clients may read the logs once, right after the final
    state; with the mark that the event is still missing (cf. `MISSING_FIELD`).
    A recovered task is no longer one (cf. :py:func:`_unfinished_or_recovered`).

    Args:
        db_client: Database connector of the task.
        worker_id: Worker identifier of the task.
        response: Task as served by its backend.
        full: Whether the task was served in the view `FULL`.

    Returns:
        Whether it is stored: not if another run stored the end of the task
        since (cf. :py:func:`_storable`).

    Raises:
        ValueError: The task has no logs.
    """
    task = _final_task(db_client, worker_id, response)
    state = str(task.state)

    def store(fields: dict[str, Any]) -> bool:
        """Store the state with these fields of the task.

        Args:
            fields: Fields.

        Returns:
            Whether the task matched the conditions.
        """
        unset = [
            FINISHED_AT_FIELD,
            DONE_FIELD,
            *([NO_RESULTS_FIELD] if fields else OWN_TIMES),
        ]
        # only the fields tracked, so that fields written meanwhile (e.g.,
        # the gateway tags of a task still being created) are kept
        return db_client.update_if(
            _storable(state, full),
            {
                "$set": {
                    "task.state": state,
                    MISSING_FIELD: MISSING_EVENT,
                    **{f"task.{name}": value for name, value in fields.items()},
                },
                "$unset": dict.fromkeys(unset, ""),
            },
        )

    return _store_within_limit(store, worker_id, task)


def _store_end(
    db_client: DbDocumentConnector,
    worker_id: str,
    usage: Callable[[Any], dict[str, Any] | None],
    done: stages.Done,
    query: dict[str, Any],
    update: dict[str, Any],
) -> bool:
    """Store the end of a task with stages: all of it in one write.

    That is, its final state and logs, the mark that it finishes (cf.
    :py:func:`pro_tes.stages.source.finished`), and its usage record, which
    :py:func:`_move_usage` then moves to the collection of the records. Logs
    that can't be used (e.g., invalid ones) don't keep the task from finishing.

    Args:
        db_client: Database connector of the task.
        worker_id: Worker identifier of the task.
        usage: Gets the usage record to store of the finished task, if any.
        done: How the task finishes.
        query: Conditions of the task.
        update: Update operators and fields of the end.

    Returns:
        Whether the task matched the query, and the end is stored.
    """
    pending = usage(done.response)

    def store(fields: dict[str, Any]) -> bool:
        """Store the end with these fields of the task.

        Args:
            fields: Fields.

        Returns:
            Whether the task matched the query.
        """
        values = {f"task.{name}": value for name, value in fields.items()}
        if pending is None:
            return write(values)
        try:
            return write({**values, USAGE_FIELD: pending})
        except Exception as exc:
            if fields or not _refused(exc):
                raise
        # too large even without logs, as the record has values per task log:
        # it is stored before, as it would be lost if this run is lost after.
        # Accepted: if the task then doesn't match, it has a record though it
        # isn't finished, or a later one doesn't replace it
        _store_usage(worker_id, pending)
        return write(values)

    def write(values: dict[str, Any]) -> bool:
        """Store the end with these fields of the document, in one write.

        Args:
            values: Fields.

        Returns:
            Whether the task matched the query.
        """
        fields = {**update["$set"], **values}
        unset = update["$unset"]
        if done.logs and "task.logs" not in values:
            # none could be stored, so those that proTES created stay
            unset = {**unset, **dict.fromkeys(OWN_TIMES, "")}
        try:
            return db_client.update_if(query, {"$set": fields, "$unset": unset})
        except Exception as exc:
            end = fields[stages.END_FIELD]
            if values or not end["keep"] or not _refused(exc):
                raise
        # the indexes of the executor logs to keep don't fit either: with none
        # to keep, the task ends, and later runs show none
        logger.error("[%s] Executor logs to keep not stored: too many", worker_id)
        fields[stages.END_FIELD] = {**end, "keep": []}
        return db_client.update_if(query, {"$set": fields, "$unset": unset})

    if not done.logs:
        return store({})
    # without logs if those of the backend can't be used, or it has none
    for response in (done.response, attr.evolve(done.response, logs=[])):
        try:
            task = _final_task(db_client, worker_id, response, done.note)
            return _store_within_limit(store, worker_id, task, done.note)
        except INFRASTRUCTURE_ERRORS:
            raise
        except Exception as exc:
            logger.error(
                "[%s] Logs of the finished task can't be used: %s",
                worker_id,
                type(exc).__name__,
            )
    return store({})


def _backend_gone(exc: Exception) -> bool:
    """Check whether a poll failed as the backend no longer has the task.

    Args:
        exc: Error of the poll.

    Returns:
        Whether the backend answered `404 Not Found` or `410 Gone`.
    """
    response = exc.response if isinstance(exc, requests.HTTPError) else None
    return response is not None and response.status_code in GONE_STATUSES


def _deleted_after_cancel(
    collection: Collection[dict[str, Any]],
    worker_id: str,
    exc: Exception,
    claim: str,
) -> bool:
    """Set a task being canceled to `CANCELED` if its backend deleted it.

    Without other answers (e.g., while the backend is unavailable) tasks stay
    `CANCELING`, as they may still run.

    Args:
        collection: Database collection of the tasks.
        worker_id: Worker identifier of the task.
        exc: Error of the poll.
        claim: Token of the run of the poll, which must still hold the
            tracking to set the state (cf. :py:func:`_claim`).

    Returns:
        Whether the task is `CANCELED` now (also if another delivery of the poll
        has set it), which ends its tracking, unless that one couldn't finish the
        task: then its retry does.
    """
    if not _backend_gone(exc):
        return False
    canceled = {"worker_id": worker_id, "task.state": TesState.CANCELED.value}
    result = _update_without_results(
        collection,
        {
            "worker_id": worker_id,
            "$or": [
                {"task.state": TesState.CANCELING.value, CLAIM_FIELD: claim},
                # e.g., stored by versions before 0.6.0
                {
                    "task.state": TesState.CANCELED.value,
                    MISSING_FIELD: {"$exists": False},
                    DONE_FIELD: {"$exists": False},
                },
            ],
        },
        {
            # no poll claims it again, e.g., if this answer of MongoDB is lost
            "$set": {"task.state": TesState.CANCELED.value, DONE_FIELD: True},
            "$unset": {stages.FORWARD_FIELD: ""},
        },
    )
    if not result.matched_count:
        return collection.find_one(canceled, projection={"_id": True}) is not None
    logger.info("[%s] %s: deleted by its backend", worker_id, TesState.CANCELED.value)
    return True


def _end_tracking(
    collection: Collection[dict[str, Any]], query: dict[str, Any], message: str
) -> bool:
    """Set a task to `SYSTEM_ERROR` with a system log, and end its tracking.

    The system log is added to the last task log (a new one if the task has
    none); no poll claims the task any longer (also not a poll delivered
    again), so its snapshot for later stages is removed (cf.
    :py:func:`pro_tes.stages.source.store_snapshot`).

    Args:
        collection: Database collection of the tasks.
        query: Conditions of the task, e.g., that the run of the poll still
            holds the tracking, and that its time is up.
        message: System log saying why.

    Returns:
        Whether the tracking of the task ended: not if the task doesn't match
        the query (any more), or if a task log was added meanwhile (then the
        next poll tries again).
    """
    query = dict(query)
    fields: dict[str, Any] = {
        "task.state": TesState.SYSTEM_ERROR.value,
        POLL_FIELD: TRACKING_ENDED,
        FINISHED_AT_FIELD: time.time(),
    }
    # logs whole, as projections of their fields drop elements that aren't
    # documents; only of tasks whose time is up
    document = collection.find_one(query, projection={"task.logs": True})
    if document is None:
        return False
    logs = (document.get("task") or {}).get("logs")
    if isinstance(logs, list) and logs and isinstance(logs[-1], dict):
        # replaced rather than appended to, as it may be `null`; only if no
        # task log was added meanwhile (then the next poll tries again)
        query["task.logs"] = {"$size": len(logs)}
        fields[f"task.logs.{len(logs) - 1}.system_logs"] = [
            *(logs[-1].get("system_logs") or []),
            message,
        ]
    elif not logs:
        # missing, `null` or empty: a task log with the system log only
        query["task.logs"] = {"$size": 0} if isinstance(logs, list) else None
        fields["task.logs"] = [{"logs": [], "outputs": [], "system_logs": [message]}]
    result = collection.update_one(
        query, {"$set": fields, "$unset": {stages.FORWARD_FIELD: ""}}
    )
    return bool(result.modified_count)


def _track_state(
    collection: Collection[dict[str, Any]],
    kwargs: dict[str, Any],
    claim: str,
    state: str,
) -> None:
    """Store the unfinished state that the backend reports, if it is new.

    With the time of the poll (`STATE_SINCE_FIELD`), from which the time
    that the backend reports a task in a state counts (cf.
    :py:func:`_stuck_timed_out`); another state starts it again.

    Args:
        collection: Database collection of the tasks.
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`).
        claim: Token of the run of the poll, which must still hold the
            tracking (cf. :py:func:`_claim`).
        state: Unfinished state that the backend reported.
    """
    collection.update_one(
        {
            "worker_id": kwargs["worker_id"],
            POLL_FIELD: kwargs["poll"],
            CLAIM_FIELD: claim,
            STATE_FIELD: {"$ne": state},
        },
        {"$set": {STATE_FIELD: state, STATE_SINCE_FIELD: time.time()}},
    )


def _state_after_cancel(cli: Any, kwargs: dict[str, Any]) -> str | None:
    """Get the state of a task at its backend after proTES canceled it.

    E.g., a final state if the backend finished the task before the cancel
    (it refused the cancel as the task had finished, or accepted it as a
    no-op), or another unfinished state if the task moved on meanwhile.

    Args:
        cli: Client of the backend.
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`).

    Returns:
        The state that the backend reports; `None` if it can't be got.
    """
    try:
        task = cli.get_task(task_id=kwargs["remote_task_id"])
    except Exception:
        return None
    return str(task.state)


def _stuck_query(
    collection: Collection[dict[str, Any]],
    kwargs: dict[str, Any],
    claim: str,
    state: str,
) -> tuple[dict[str, Any], str, int] | None:
    """Get the conditions of a task that its backend holds in a state too long.

    Args:
        collection: Database collection of the tasks.
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`), which must still track the
            task.
        claim: Token of the run of the poll, which must still hold the
            tracking (cf. :py:func:`_claim`).
        state: Unfinished state that the backend reported.

    Returns:
        The conditions (a MongoDB query), the name of the setting of the limit
        and its seconds, if the task exceeded the limit of its state (cf.
        :py:func:`_stuck_timed_out`); `None` if not, also if the state has no
        limit, or it is off (`0`).
    """
    setting = STUCK_LIMITS.get(state)
    if setting is None:
        return None
    polling = get_custom_config(CustomConfig).controllers.post_task.polling
    limit: int = getattr(polling, setting)
    if not limit:
        return None
    query: dict[str, Any] = {
        "worker_id": kwargs["worker_id"],
        # not `CANCELING` (cf. :py:func:`_cancel_timed_out`)
        "task.state": {"$in": States.CANCELABLE + States.UNDEFINED},
        POLL_FIELD: kwargs["poll"],
        CLAIM_FIELD: claim,
        STATE_FIELD: state,
        STATE_SINCE_FIELD: {"$lt": time.time() - limit},
    }
    if collection.find_one(query, projection={"_id": True}) is None:
        return None
    return query, setting, limit


def _stuck_timed_out(
    collection: Collection[dict[str, Any]],
    cli: Any,
    kwargs: dict[str, Any],
    claim: str,
    state: str,
) -> bool:
    """End the tracking of a task that its backend holds in a state too long.

    That is, of a task that its backend has reported in state `QUEUED` or
    `INITIALIZING` for more than `polling.max_queued_time` or
    `polling.max_initializing_time` seconds in a row (since
    `STATE_SINCE_FIELD`; `0` turns a limit off), e.g., as the backend stalled:
    it is canceled at its backend, and its state is read again. Then:

    - If the backend reports a final state other than `CANCELED` (it finished
      the task before the cancel), the task is tracked on, in its state, as
      before; so is a task that it reports in another of the states
      `QUEUED`, `INITIALIZING`, `RUNNING` or `PAUSED` (the task moved on
      meanwhile) if the cancel failed.
    - If the backend accepted the cancel and still reports the state,
      `UNKNOWN` or nothing, or reports the task as `CANCELING` or `CANCELED`
      (also after a failed cancel), its state is set to `SYSTEM_ERROR`, with
      a system log naming the limit and the backend (cf.
      :py:func:`_end_stuck`), and no poll claims it any longer.
    - Otherwise (the cancel failed, and the backend still reports the state,
      `UNKNOWN` or nothing; or the backend accepted the cancel, but reports
      the task as moved on), the task may still run: it is `CANCELING` (cf.
      :py:func:`_stuck_canceling`), and tracked on as tasks that their owners
      canceled, until its backend reports a final state, or no longer has the
      task, or `polling.max_cancel_time` passes (then with a system log, cf.
      :py:func:`_cancel_timed_out`); polls send the cancel again meanwhile
      (cf. :py:func:`_retry_stuck_cancel`).

    For a task that moved on, the time in a state starts again (cf.
    :py:func:`_track_state`). Not tasks being canceled, which
    `polling.max_cancel_time` ends.

    Args:
        collection: Database collection of the tasks.
        cli: Client of the backend.
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`), which must still track the
            task.
        claim: Token of the run of the poll, which must still hold the
            tracking (cf. :py:func:`_claim`).
        state: Unfinished state that the backend reported.

    Returns:
        Whether the tracking of the task ended.
    """
    stuck = _stuck_query(collection=collection, kwargs=kwargs, claim=claim, state=state)
    if stuck is None:
        return False
    query, setting, limit = stuck
    worker_id = kwargs["worker_id"]
    backend = strip_auth(kwargs["remote_host"])
    # before the tracking ends, so that the task is still tracked if the
    # worker is lost meanwhile (its backend then reports it as canceled)
    try:
        cli.cancel_task(task_id=kwargs["remote_task_id"])
    except Exception as exc:
        logger.warning(
            "[%s] Task not canceled at its backend %s: %s",
            worker_id,
            backend,
            error_text(exc),
        )
        canceled = False
    else:
        canceled = True
    after = _state_after_cancel(cli=cli, kwargs=kwargs)
    moved_on = after in States.CANCELABLE and after != state
    if after in FINISHED_BY_POLLS or (moved_on and not canceled):
        logger.info(
            "[%s] %s at its backend %s after the cancel; tracked on",
            worker_id,
            after,
            backend,
        )
    elif moved_on or (
        not canceled
        and after not in (TesState.CANCELING.value, TesState.CANCELED.value)
    ):
        _stuck_canceling(
            collection=collection,
            query=query,
            kwargs=kwargs,
            setting=setting,
            canceled=canceled,
        )
    else:
        return _end_stuck(
            collection=collection,
            query=query,
            kwargs=kwargs,
            reason=(
                f"reported the task as {state} for more than {limit} seconds"
                f" (`{setting}`)"
            ),
            canceled=canceled,
            after=after,
        )
    if moved_on:
        # after the conditions above, which need the earlier state: the time
        # in a state starts again, also if the backend reports the earlier
        # state again later
        _track_state(
            collection=collection, kwargs=kwargs, claim=claim, state=str(after)
        )
    return False


def _end_stuck(
    collection: Collection[dict[str, Any]],
    query: dict[str, Any],
    kwargs: dict[str, Any],
    reason: str,
    canceled: bool,
    after: str | None,
) -> bool:
    """End the tracking of a stuck task that its backend no longer runs.

    With a system log that names the backend and why (cf.
    :py:func:`_stuck_timed_out`, :py:func:`_end_tracking`); one that doesn't
    say that proTES canceled the task if its cancel failed (e.g., timed out,
    but the backend canceled the task, or another client did).

    Args:
        collection: Database collection of the tasks.
        query: Conditions of the task (cf. :py:func:`_stuck_timed_out`).
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`).
        reason: Why proTES canceled the task, after "the TES instance".
        canceled: Whether the backend accepted the cancel.
        after: State that the backend reported after the cancel.

    Returns:
        Whether the tracking of the task ended.
    """
    backend = strip_auth(kwargs["remote_host"])
    outcome = (
        "proTES canceled the task there, and no longer tracks it"
        if canceled
        else (
            f"proTES' cancel there failed, but the TES instance then reported"
            f" it as {after}; proTES no longer tracks it"
        )
    )
    message = f"proTES: the TES instance {backend} {reason}; {outcome}"
    if not _end_tracking(collection=collection, query=query, message=message):
        return False
    logger.warning(
        "[%s] %s: its backend %s %s; no longer tracked",
        kwargs["worker_id"],
        TesState.SYSTEM_ERROR.value,
        backend,
        reason,
    )
    return True


def _stuck_canceling(
    collection: Collection[dict[str, Any]],
    query: dict[str, Any],
    kwargs: dict[str, Any],
    setting: str,
    canceled: bool,
) -> None:
    """Set a stuck task that proTES canceled, but that may still run, to `CANCELING`.

    That is, if the cancel failed, or the backend accepted it but reports the
    task as running on (cf. :py:func:`_stuck_timed_out`). With the time of the
    cancel, so that `polling.max_cancel_time` ends its tracking unless its
    backend reports a final state before, and with the setting of the limit
    (`STUCK_FIELD`), so that polls send the cancel again (cf.
    :py:func:`_retry_stuck_cancel`) and the end of the tracking says why
    (cf. :py:func:`_cancel_timed_out`).

    Args:
        collection: Database collection of the tasks.
        query: Conditions of the task (cf. :py:func:`_stuck_timed_out`), e.g.,
            that the run of the poll still holds the tracking.
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`).
        setting: Setting of the limit that the task exceeded.
        canceled: Whether the backend accepted the cancel.
    """
    now = time.time()
    result = collection.update_one(
        query,
        {
            "$set": {
                "task.state": TesState.CANCELING.value,
                CANCELED_AT_FIELD: now,
                STUCK_FIELD: setting,
                STUCK_CANCEL_AT_FIELD: now,
            }
        },
    )
    if not result.modified_count:
        return
    logger.warning(
        "[%s] %s: its backend %s held it too long (`%s`), and %s; it may still"
        " run there, and is tracked until it finishes there or"
        " `max_cancel_time` passes",
        kwargs["worker_id"],
        TesState.CANCELING.value,
        strip_auth(kwargs["remote_host"]),
        setting,
        "reports it as running on after the cancel"
        if canceled
        else "the cancel failed",
    )


def _retry_stuck_cancel(
    collection: Collection[dict[str, Any]],
    cli: Any,
    kwargs: dict[str, Any],
    claim: str,
) -> None:
    """Cancel a stuck task that proTES is canceling again, best effort.

    Only tasks that proTES set to `CANCELING` as their backend held them too
    long (`STUCK_FIELD`, cf. :py:func:`_stuck_canceling`), not tasks that
    their owners canceled, at most once per `polling.max_wait` seconds, and
    not after `polling.max_cancel_time`.

    Args:
        collection: Database collection of the tasks.
        cli: Client of the backend.
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`).
        claim: Token of the run of the poll, which must still hold the
            tracking (cf. :py:func:`_claim`).
    """
    polling = get_custom_config(CustomConfig).controllers.post_task.polling
    now = time.time()
    # the time first, so that another run of the poll doesn't send it too
    result = collection.update_one(
        {
            "worker_id": kwargs["worker_id"],
            "task.state": TesState.CANCELING.value,
            CLAIM_FIELD: claim,
            STUCK_FIELD: {"$exists": True},
            STUCK_CANCEL_AT_FIELD: {"$lt": now - polling.max_wait},
            # not after `max_cancel_time`, also if its tracking couldn't be
            # ended (cf. :py:func:`_cancel_timed_out`), so that the task
            # doesn't end `CANCELED` instead
            CANCELED_AT_FIELD: {"$gte": now - polling.max_cancel_time},
        },
        {"$set": {STUCK_CANCEL_AT_FIELD: now}},
    )
    if not result.modified_count:
        return
    try:
        cli.cancel_task(task_id=kwargs["remote_task_id"])
    except Exception as exc:
        logger.warning(
            "[%s] Task not canceled at its backend %s again: %s",
            kwargs["worker_id"],
            strip_auth(kwargs["remote_host"]),
            error_text(exc),
        )
    else:
        logger.info(
            "[%s] Canceled at its backend %s again",
            kwargs["worker_id"],
            strip_auth(kwargs["remote_host"]),
        )


def _gone_timed_out(
    collection: Collection[dict[str, Any]],
    worker_id: str,
    poll: str | None,
    claim: str,
) -> bool:
    """End the tracking of a task that its backend no longer has.

    That is, of an unfinished task whose backend has answered every poll for
    more than `polling.max_gone_time` seconds that it no longer has the task
    (`404`, `410`; since `GONE_SINCE_FIELD`), e.g., as it lost the task, or
    deleted it: its state is set to `SYSTEM_ERROR`, with a system log in its
    last task log (a new one if it has none) saying why, and no poll claims
    it any longer (also not a poll delivered again). Tasks being canceled are
    `CANCELED` then instead (cf. :py:func:`_deleted_after_cancel`).

    Args:
        collection: Database collection of the tasks.
        worker_id: Worker identifier of the task.
        poll: Identifier of the poll, which must still track the task (not
            another chain of polls, which may have got another answer).
        claim: Token of the run of the poll, which must still hold the
            tracking (not another run of the poll, cf. :py:func:`_claim`).

    Returns:
        Whether the tracking of the task ended.
    """
    max_gone_time = get_custom_config(
        CustomConfig
    ).controllers.post_task.polling.max_gone_time
    message = (
        "proTES: the TES instance no longer has the task (it answered"
        f" 404 Not Found or 410 Gone for more than {max_gone_time} seconds);"
        " the task is no longer tracked"
    )
    query: dict[str, Any] = {
        "worker_id": worker_id,
        # not `CANCELING`, e.g., if canceled meanwhile (cf.
        # :py:func:`_deleted_after_cancel`)
        "task.state": {"$in": States.CANCELABLE + States.UNDEFINED},
        POLL_FIELD: poll,
        CLAIM_FIELD: claim,
        GONE_SINCE_FIELD: {"$lt": time.time() - max_gone_time},
    }
    if not _end_tracking(collection=collection, query=query, message=message):
        return False
    logger.warning(
        "[%s] %s: its backend no longer has the task (for more than %d seconds,"
        " `max_gone_time`); no longer tracked",
        worker_id,
        TesState.SYSTEM_ERROR.value,
        max_gone_time,
    )
    return True


def _cancel_timed_out(
    collection: Collection[dict[str, Any]], worker_id: str, claim: str
) -> bool:
    """End the tracking of a task still being canceled after `max_cancel_time`.

    That is, of a task in state `CANCELING` that was canceled more than
    `polling.max_cancel_time` seconds ago, e.g., at a backend that was
    decommissioned, keeps failing, or keeps reporting the task as running: its
    state is set to `SYSTEM_ERROR`, as it may still run at its backend, and no
    poll claims it any longer (also not a poll delivered again). Tasks that
    proTES canceled as their backend held them too long (cf.
    :py:func:`_stuck_canceling`) get a system log saying so (cf.
    :py:func:`_end_tracking`).

    Args:
        collection: Database collection of the tasks.
        worker_id: Worker identifier of the task.
        claim: Token of the run of the poll, which must still hold the
            tracking (cf. :py:func:`_claim`).

    Returns:
        Whether the tracking of the task ended.
    """
    max_cancel_time = get_custom_config(
        CustomConfig
    ).controllers.post_task.polling.max_cancel_time
    query: dict[str, Any] = {
        "worker_id": worker_id,
        "task.state": TesState.CANCELING.value,
        CLAIM_FIELD: claim,
        CANCELED_AT_FIELD: {"$lt": time.time() - max_cancel_time},
    }
    document = collection.find_one(query, projection={STUCK_FIELD: True})
    if document is None:
        return False
    setting = (document.get("tracking") or {}).get("stuck")
    if setting:
        # canceled by proTES, not by its owner: a system log says why
        ended = _end_tracking(
            collection=collection,
            query={**query, STUCK_FIELD: setting},
            message=(
                "proTES: the TES instance held the task too long"
                f" (`{setting}`), and didn't finish it within"
                f" {max_cancel_time} seconds of proTES' cancel"
                " (`max_cancel_time`); proTES no longer tracks it, and it may"
                " still run there"
            ),
        )
    else:
        ended = bool(
            collection.update_one(
                query,
                {
                    "$set": {
                        "task.state": TesState.SYSTEM_ERROR.value,
                        POLL_FIELD: TRACKING_ENDED,
                        FINISHED_AT_FIELD: time.time(),
                    },
                    "$unset": {stages.FORWARD_FIELD: ""},
                },
            ).modified_count
        )
    if not ended:
        return False
    logger.warning(
        "[%s] %s: not canceled within %d seconds (`max_cancel_time`); no longer"
        " tracked, it may still run at its backend",
        worker_id,
        TesState.SYSTEM_ERROR.value,
        max_cancel_time,
    )
    return True


def _footprint_parameters(worker_id: str, cli: Any) -> FootprintParameters | None:
    """Get the values of the estimates of energy and emissions of a task.

    Args:
        worker_id: Worker identifier of the task.
        cli: Client of the backend of the task, with its labels
            (`backend.labels`).

    Returns:
        The values of the backend: its labels `carbon.*` and `energy.*`,
        else the defaults, with the live carbon intensity of its zone if
        recent (`custom.accounting.footprint.live`, read from memory, cf.
        :py:func:`pro_tes.accounting.backend_parameters`);
        `None` if estimates are off (`custom.accounting.footprint.enabled`),
        or the labels are invalid (checked at startup for configured
        backends; discovered backends get the labels of their registry
        entries).
    """
    footprint = get_custom_config(CustomConfig).accounting.footprint
    if not footprint.enabled:
        return None
    labels = {} if cli is None else cli.backend.labels
    try:
        return backend_parameters(labels, footprint, live_intensities(footprint))
    except InvalidLabel as exc:
        logger.warning("[%s] Footprint of the task not estimated: %s", worker_id, exc)
        return None


def _usage_arguments(
    collection: Collection[dict[str, Any]],
    kwargs: dict[str, Any],
    response: Any,
    cli: Any,
    served: Any,
    full: bool,
) -> dict[str, Any]:
    """Get the arguments of :py:func:`pro_tes.accounting.finished_usage`.

    Args:
        collection: Database collection of the tasks.
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`).
        response: The finished task, as served by its backend.
        cli: Client of the backend, whose labels may set the parameters of
            the estimates of energy and emissions (cf.
            :py:func:`_footprint_parameters`).
        served: The finished task as served by its backend, before a stage
            plugin hid executor logs, for its measured usage (cf.
            :py:mod:`pro_tes.accounting.measured`); `response` if `None`.
        full: Whether the task was served in the view `FULL`.

    Returns:
        The arguments.
    """
    worker_id = kwargs["worker_id"]
    measured = get_custom_config(CustomConfig).accounting.measured
    if _stages(collection=collection, worker_id=worker_id):
        # all stages count (cf. :py:mod:`pro_tes.stages`)
        response = with_earlier_stages(collection, worker_id, response)
    return {
        "tasks": collection,
        "worker_id": worker_id,
        "response": response,
        "backend": kwargs["remote_host"],
        "footprint": _footprint_parameters(worker_id, cli),
        "served": served,
        "full": full,
        "plugins": marker_plugins(measured.marker_plugins),
    }


def _pending_usage(
    collection: Collection[dict[str, Any]],
    kwargs: dict[str, Any],
    cli: Any,
    served: Any,
    full: bool,
    response: Any,
) -> dict[str, Any] | None:
    """Get the usage record of a finished task (`custom.accounting`).

    If MongoDB can't be reached (`ConnectionFailure`), the poll is retried. Other
    errors, also the other errors of PyMongo (e.g., missing rights) are logged
    only, as they may recur on every retry: the task still finishes.

    Args:
        collection: Database collection of the tasks.
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`).
        cli: Client of the backend (cf. :py:func:`_usage_arguments`).
        served: The finished task as served by its backend (cf.
            :py:func:`_usage_arguments`).
        full: Whether the task was served in the view `FULL`.
        response: The finished task, as its owner sees it.

    Returns:
        The record, and whether it was made from the view `FULL` (cf.
        :py:func:`_move_usage`); `None` without accounting, or if it fails.
    """
    if not get_custom_config(CustomConfig).accounting.enabled:
        return None
    try:
        record = finished_usage(
            **_usage_arguments(collection, kwargs, response, cli, served, full)
        )
        # not with the task if it can't be stored, which would cost its logs
        bson.encode(record or {})
    except ConnectionFailure:
        raise
    except Exception:
        logger.exception("[%s] Usage of the task not recorded", kwargs["worker_id"])
        return None
    return None if record is None else {"record": record, "full": full}


def _store_usage(worker_id: str, pending: dict[str, Any]) -> bool:
    """Store the usage record of a finished task.

    Args:
        worker_id: Worker identifier of the task.
        pending: The record (cf. :py:func:`_pending_usage`).

    Returns:
        Whether it is stored; `False` if MongoDB refused it, which is logged.

    Raises:
        pymongo.errors.ConnectionFailure: MongoDB can't be reached.
    """
    record = pending["record"]
    try:
        store_usage(
            get_collection(TASK_DB, USAGE_COLLECTION), record, full=pending["full"]
        )
    except ConnectionFailure:
        raise
    except Exception:
        logger.exception(
            "[%s] Usage of task %r not recorded", worker_id, record["task_id"]
        )
        return False
    return True


def _move_usage(collection: Collection[dict[str, Any]], worker_id: str) -> None:
    """Move the usage record stored with the end of a task to the records.

    Any run of the poll may do so, or, if the last one was lost or MongoDB
    refused the record, :py:func:`task__resume_tracking`; doing it twice changes
    nothing. It needs no answer of the backend.

    Args:
        collection: Database collection of the tasks.
        worker_id: Worker identifier of the task.

    Raises:
        pymongo.errors.PyMongoError: MongoDB can't be reached, or doesn't
            answer for the task.
    """
    query = {"worker_id": worker_id, USAGE_FULL_FIELD: {"$exists": True}}
    document = collection.find_one(query, projection={USAGE_FIELD: True})
    if document is None:
        return
    pending = document["stages"]["usage"]
    if not _store_usage(worker_id, pending):
        return
    # not a later one, of a run that judged the logs again
    collection.update_one(
        {
            **query,
            f"{USAGE_FIELD}.record.recorded_at": pending["record"]["recorded_at"],
        },
        {"$unset": {USAGE_FIELD: ""}},
    )


def _move_usages(collection: Collection[dict[str, Any]]) -> None:
    """Move the usage records that are still stored with finished tasks.

    Of tasks whose poll was lost before it did, or whose record MongoDB
    refused; one that fails again is logged, kept and tried again next time.

    Args:
        collection: Database collection of the tasks.
    """
    waiting = collection.find(
        {USAGE_FULL_FIELD: {"$exists": True}}, projection=["worker_id", "task.id"]
    )
    for document in list(waiting):
        try:
            _move_usage(collection=collection, worker_id=document["worker_id"])
        except PyMongoError as exc:
            logger.error(
                "[%s] Usage of task %r not recorded: %s",
                document["worker_id"],
                (document.get("task") or {}).get("id"),
                error_text(exc),
            )


def _poll(kwargs: dict[str, Any], redelivered: bool = False, attempt: int = 0) -> None:
    """Poll a task at its backend once, and schedule the next poll.

    Args:
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`).
        redelivered: Whether the broker delivers the poll again.
        attempt: Number of retries of the poll before this run.

    Raises:
        ValueError: The task finished, but has no logs.
    """
    worker_id = kwargs["worker_id"]
    collection = get_collection(TASK_DB, TASK_COLLECTION)
    if redelivered or attempt:
        # an earlier run may have been lost right after it finished the task;
        # also if the tracking ended, or the backend doesn't answer now
        try:
            _move_usage(collection=collection, worker_id=worker_id)
        except ConnectionFailure:
            raise
        except PyMongoError:
            # refused (e.g., as rights are missing): not retried forever here, as
            # these runs aren't counted; the resume of the tracking tries again
            logger.exception("[%s] Usage of the finished task not moved", worker_id)
    claimed = _claim(
        collection=collection,
        worker_id=worker_id,
        poll=kwargs["poll"],
        previous=kwargs["previous"],
        attempt=attempt,
    )
    if claimed is None:
        logger.debug("[%s] Tracked by another chain of polls", worker_id)
        return
    claim = claimed.token
    if claimed.missing is not None and not _needs_backend(
        collection=collection, worker_id=worker_id, claimed=claimed
    ):
        _finish_without_backend(collection=collection, kwargs=kwargs, claimed=claimed)
        return
    if redelivered and not claimed.rerun:
        # e.g., reserved by a worker that returned it to the broker when it
        # shut down: nothing of it ran, so it is polled as if delivered first
        logger.debug("[%s] Poll delivered again, but never started", worker_id)
        redelivered = False
    current = stages.current_stage(collection, worker_id, kwargs["remote_task_id"])
    if current is not None:
        logger.debug("[%s] Poll of an earlier stage: polling %r", worker_id, current)
        kwargs = {**kwargs, "remote_task_id": current}
    db_client = DbDocumentConnector(collection=collection, worker_id=worker_id)

    try:
        cli = create_client(
            host=kwargs["remote_host"], base_path=kwargs["remote_base_path"]
        )
        response = cli.get_task(task_id=kwargs["remote_task_id"])
    except INFRASTRUCTURE_ERRORS:
        # retried by the Celery task; not a failed poll
        raise
    except Exception as exc:
        if claimed.missing is None:
            _poll_failed(collection=collection, kwargs=kwargs, claim=claim, exc=exc)
        else:
            _finish_later(
                collection=collection,
                kwargs=kwargs,
                claimed=claimed,
                reason=error_text(exc),
            )
        return

    stored = db_client.get_document(projection={"_id": False, "task.state": True})
    # the final state that the owner has seen never changes
    if (claimed.missing is not None and response.state not in States.FINISHED) or (
        claimed.missing == MISSING_RESULTS and response.state != stored.task.state
    ):
        _finish_later(
            collection=collection,
            kwargs=kwargs,
            claimed=claimed,
            reason=f"it reports the state {response.state}",
        )
        return
    if response.state not in States.FINISHED:
        _poll_unfinished(
            collection=collection,
            cli=cli,
            kwargs=kwargs,
            claim=claim,
            stored_state=stored.task.state,
            state=str(response.state),
        )
        return
    # the worker was lost after storing it, before the message was acknowledged:
    # the view of this poll would replace the logs; not if they are missing, or of
    # a recovered task, whose state no poll stored (cf.
    # :py:func:`_unfinished_or_recovered`)
    if (
        redelivered
        and claimed.missing != MISSING_RESULTS
        and response.state == stored.task.state
        and collection.find_one(
            {"worker_id": worker_id, FINISHED_AT_FIELD: {"$exists": True}},
            projection={"_id": True},
        )
        is None
    ):
        # the worker may have been lost before the plugins were told
        _tell_finished(collection=collection, kwargs=kwargs, response=response)
        return
    _finish(
        collection=collection,
        db_client=db_client,
        cli=cli,
        kwargs=kwargs,
        claimed=claimed,
        response=response,
        redelivered=redelivered,
    )


def _poll_failed(
    collection: Collection[dict[str, Any]],
    kwargs: dict[str, Any],
    claim: str,
    exc: Exception,
) -> None:
    """Go on with an unfinished task whose backend didn't serve it.

    The next poll is scheduled, unless the tracking of the task ends.

    Args:
        collection: Database collection of the tasks.
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`).
        claim: Token of the run of the poll (cf. :py:func:`_claim`).
        exc: Error of the poll.
    """
    worker_id = kwargs["worker_id"]
    gone = _backend_gone(exc)
    if (
        _deleted_after_cancel(
            collection=collection, worker_id=worker_id, exc=exc, claim=claim
        )
        or _cancel_timed_out(collection=collection, worker_id=worker_id, claim=claim)
        or (
            gone
            and _gone_timed_out(
                collection=collection,
                worker_id=worker_id,
                poll=kwargs["poll"],
                claim=claim,
            )
        )
    ):
        return
    # also if the backend is no longer configured or discovered (for the
    # time being), as the task may still run there
    failures = kwargs["failures"] + 1
    logger.warning(
        "[%s] Poll %d of the task at its backend failed: %s",
        worker_id,
        failures,
        error_text(exc),
    )
    attempts = get_custom_config(CustomConfig).controllers.post_task.polling.attempts
    if failures == attempts:
        logger.error(
            "[%s] %d consecutive polls failed; the state is unknown until"
            " the backend answers again",
            worker_id,
            failures,
        )
    # also if `attempts` was lowered meanwhile
    if failures >= attempts:
        _store_state(
            collection=collection,
            worker_id=worker_id,
            state=TesState.UNKNOWN.value,
            claim=claim,
        )
        # the time in a state starts again once the backend answers, so
        # that an outage doesn't end the tracking of all its waiting tasks
        collection.update_one(
            {"worker_id": worker_id, CLAIM_FIELD: claim},
            {"$unset": {STATE_FIELD: "", STATE_SINCE_FIELD: ""}},
        )
    _schedule(
        collection=collection,
        kwargs=kwargs,
        claim=claim,
        failures=failures,
        gone=gone,
    )


def _tell_finished(
    collection: Collection[dict[str, Any]],
    kwargs: dict[str, Any],
    response: Any,
    missing: str = MISSING_EVENT,
) -> None:
    """Tell the plugins that a task finished, unless they were told already.

    Once its final state is stored (cf. :py:mod:`pro_tes.events`). Then nothing
    is missing anymore (`MISSING_FIELD`), and the task is done (`DONE_FIELD`).

    Args:
        collection: Database collection of the tasks.
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`).
        response: The finished task, as served by its backend.
        missing: What the task may still miss: the event, or also the results if
            they are given up. If it misses something else (e.g., another run
            couldn't store the results), it isn't done.

    Raises:
        pymongo.errors.PyMongoError: MongoDB failed; the poll is retried.
    """
    worker_id = kwargs["worker_id"]
    if pending(collection=collection, worker_id=worker_id):
        notify_finished(
            collection=collection,
            worker_id=worker_id,
            response=response,
            backend=kwargs["remote_host"],
        )
    _end(collection=collection, worker_id=worker_id, missing=missing)


def _end(collection: Collection[dict[str, Any]], worker_id: str, missing: str) -> None:
    """Mark a finished task as done (`DONE_FIELD`), so that no poll claims it.

    Args:
        collection: Database collection of the tasks.
        worker_id: Worker identifier of the task.
        missing: What the task may still miss (cf. :py:func:`_tell_finished`).
    """
    given_up = {NO_RESULTS_FIELD: True} if missing == MISSING_RESULTS else {}
    collection.update_one(
        {"worker_id": worker_id, MISSING_FIELD: missing},
        {
            "$set": {DONE_FIELD: True, **given_up},
            "$unset": {MISSING_FIELD: "", LATE_POLLS_FIELD: ""},
        },
    )


def _needs_backend(
    collection: Collection[dict[str, Any]], worker_id: str, claimed: Claim
) -> bool:
    """Check whether what a finished task still misses may need its backend.

    Args:
        collection: Database collection of the tasks.
        worker_id: Worker identifier of the task.
        claimed: Claim of the run of the poll, with what is missing.

    Returns:
        Whether its logs and outputs are missing, or a plugin may still judge the
        logs of a task with stages (cf.
        :py:func:`pro_tes.stages.source.finished`); not after `MAX_LATE_POLLS`
        polls.
    """
    if claimed.late > MAX_LATE_POLLS:
        return False
    return claimed.missing == MISSING_RESULTS or (
        collection.find_one(
            {"worker_id": worker_id, f"{stages.END_FIELD}.judged": False},
            projection={"_id": True},
        )
        is not None
    )


def _poll_for_results(
    collection: Collection[dict[str, Any]], kwargs: dict[str, Any], claimed: Claim
) -> bool:
    """Poll a finished task again if its logs and outputs are still missing.

    Args:
        collection: Database collection of the tasks.
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`).
        claimed: Claim of the run of the poll.

    Returns:
        Whether it is polled again: not after `MAX_LATE_POLLS` polls, or if only
        the event is missing.
    """
    if claimed.missing != MISSING_RESULTS or claimed.late >= MAX_LATE_POLLS:
        return False
    _schedule(
        collection=collection,
        kwargs=kwargs,
        claim=claimed.token,
        failures=kwargs["failures"],
        countdown=interval(doublings=claimed.late),
    )
    return True


def _finish_later(
    collection: Collection[dict[str, Any]],
    kwargs: dict[str, Any],
    claimed: Claim,
    reason: str,
) -> None:
    """Go on with a finished task that its backend doesn't serve as finished.

    Args:
        collection: Database collection of the tasks.
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`).
        claimed: Claim of the run of the poll, with what is missing.
        reason: Why the answer of the backend can't be used.
    """
    logger.warning(
        "[%s] Poll %d of the finished task, for its %s, failed: %s",
        kwargs["worker_id"],
        claimed.late,
        claimed.missing,
        reason,
    )
    if not _poll_for_results(collection=collection, kwargs=kwargs, claimed=claimed):
        _finish_without_backend(collection=collection, kwargs=kwargs, claimed=claimed)


def _finish_without_backend(
    collection: Collection[dict[str, Any]], kwargs: dict[str, Any], claimed: Claim
) -> None:
    """Tell the plugins that a task finished, from what is stored of it.

    Its logs and outputs are given up if they are still missing: the task keeps
    its final state. So is the event after `MAX_LATE_POLLS` polls, if MongoDB can
    be reached, but refuses what it needs (e.g., as rights are missing).

    Args:
        collection: Database collection of the tasks.
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`).
        claimed: Claim of the run of the poll, with what is missing.

    Raises:
        pymongo.errors.PyMongoError: MongoDB failed; the poll is retried.
    """
    worker_id = kwargs["worker_id"]
    try:
        _tell_from_stored(collection=collection, kwargs=kwargs, late=claimed.late)
    except ConnectionFailure:
        raise
    except PyMongoError:
        if claimed.late < MAX_LATE_POLLS:
            raise
        logger.exception("[%s] Plugins not told that the task finished", worker_id)
        _end(
            collection=collection,
            worker_id=worker_id,
            missing=claimed.missing or MISSING_EVENT,
        )


def _tell_from_stored(
    collection: Collection[dict[str, Any]], kwargs: dict[str, Any], late: int
) -> None:
    """Tell the plugins that a task finished (cf. `_finish_without_backend`).

    Args:
        collection: Database collection of the tasks.
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`).
        late: Number of runs that found something missing.
    """
    worker_id = kwargs["worker_id"]
    # what is missing now: another run may have stored the results since
    document = collection.find_one(
        {"worker_id": worker_id, MISSING_FIELD: {"$exists": True}},
        projection={"task.state": True, "task.logs": True, MISSING_FIELD: True},
    )
    if document is None:
        return
    task = document["task"]
    missing = document["tracking"]["missing"]
    logs = task.get("logs")
    if missing == MISSING_RESULTS:
        # those stored have only the times of proTES, which aren't the task's
        logs = None
        logger.error(
            "[%s] Logs and outputs of the finished task not stored: given up"
            " after %d polls",
            worker_id,
            late,
        )
    # the event has the values of the record
    _move_usage(collection=collection, worker_id=worker_id)
    _tell_finished(
        collection=collection,
        kwargs=kwargs,
        response=SimpleNamespace(state=task["state"], logs=stored_logs(logs)),
        missing=missing,
    )


def _poll_unfinished(
    collection: Collection[dict[str, Any]],
    cli: Any,
    kwargs: dict[str, Any],
    claim: str,
    stored_state: TesState | None,
    state: str,
) -> None:
    """Store the unfinished state of a poll, and schedule the next poll.

    Unless the tracking of the task ends: of a task still being canceled after
    `polling.max_cancel_time` (cf. :py:func:`_cancel_timed_out`), or of one
    that its backend holds in a state too long (cf.
    :py:func:`_stuck_timed_out`).

    Args:
        collection: Database collection of the tasks.
        cli: Client of the backend.
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`).
        claim: Token of the run of the poll (cf. :py:func:`_claim`).
        stored_state: State of the stored task.
        state: Unfinished state that the backend reported.
    """
    worker_id = kwargs["worker_id"]
    if stored_state == TesState.CANCELING.value:
        if _cancel_timed_out(collection=collection, worker_id=worker_id, claim=claim):
            return
        if state in States.CANCELABLE:
            _retry_stuck_cancel(
                collection=collection, cli=cli, kwargs=kwargs, claim=claim
            )
    # the owner never sees a task queued again in a later stage (cf.
    # :py:mod:`pro_tes.stages`); the time in a state counts the backend's
    shown = state
    if state in stages.EARLY_STATES and stages.later_stage(collection, worker_id):
        shown = TesState.RUNNING.value
    if shown != stored_state:
        _store_state(
            collection=collection, worker_id=worker_id, state=shown, claim=claim
        )
    _track_state(collection=collection, kwargs=kwargs, claim=claim, state=state)
    if _stuck_timed_out(
        collection=collection, cli=cli, kwargs=kwargs, claim=claim, state=state
    ):
        return
    _schedule(
        collection=collection,
        kwargs=kwargs,
        claim=claim,
        failures=0,
        unfinished=True,
    )


def _stages(collection: Collection[dict[str, Any]], worker_id: str) -> bool:
    """Check whether a task has stages (cf. :py:mod:`pro_tes.stages`).

    Args:
        collection: Database collection of the tasks.
        worker_id: Worker identifier of the task.

    Returns:
        Whether it was created with them.
    """
    return (
        collection.find_one(
            {"worker_id": worker_id, stages.STAGES_FIELD: {"$type": "object"}},
            projection={"_id": True},
        )
        is not None
    )


def _after_stage(
    collection: Collection[dict[str, Any]],
    kwargs: dict[str, Any],
    claim: str,
    outcome: stages.Outcome,
) -> None:
    """Act on a finished stage that doesn't finish the task.

    Args:
        collection: Database collection of the tasks.
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`).
        claim: Token of the run of the poll (cf. :py:func:`_claim`).
        outcome: What follows the stage (cf.
            :py:func:`pro_tes.stages.source.finished`).
    """
    worker_id = kwargs["worker_id"]
    if isinstance(outcome, stages.Failed):
        if _end_tracking(
            collection=collection, query=outcome.query, message=outcome.message
        ):
            logger.error("[%s] %s", worker_id, outcome.message)
    elif isinstance(outcome, stages.Started):
        # tracked by the same chain of polls, which passes the tracking on
        _schedule(
            collection=collection,
            kwargs={**kwargs, "remote_task_id": outcome.remote_task_id},
            claim=claim,
            failures=0,
            unfinished=True,
        )
    elif isinstance(outcome, stages.Waiting):
        _schedule(collection=collection, kwargs=kwargs, claim=claim, failures=0)


def _finish(
    collection: Collection[dict[str, Any]],
    db_client: DbDocumentConnector,
    cli: Any,
    kwargs: dict[str, Any],
    claimed: Claim,
    response: Any,
    redelivered: bool,
) -> None:
    """Store a finished task, unless the view `FULL` contradicts its state.

    Args:
        collection: Database collection of the tasks.
        db_client: Database connector of the task.
        cli: Client of the backend.
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`).
        claimed: Claim of the run of the poll.
        response: Task as served in the view of the poll, in a final state.
        redelivered: Whether the broker delivers the poll again after a run of
            it started (cf. :py:func:`_claim`).

    Raises:
        ValueError: The task has no logs.
    """
    worker_id = kwargs["worker_id"]
    claim = claimed.token
    # not if the poll started before: getting the logs may have cost its worker
    # (e.g., out of memory), which must not keep the task from finishing; but if
    # an earlier run got past them, and only couldn't store them
    got_full = False
    if redelivered and claimed.missing != MISSING_RESULTS:
        # a poll that counted a contradicted final state, and was lost before
        # the next poll took over, is polled again, without the view `FULL`
        disagreed = _counted(collection=collection, kwargs=kwargs)
    else:
        full = _full_task(
            cli=cli,
            worker_id=worker_id,
            remote_task_id=kwargs["remote_task_id"],
            basic=response,
        )
        disagreed = full.state != response.state
        if not disagreed:
            # `_full_task` serves the task of the poll if it can't get the
            # view `FULL`
            got_full = full is not response
            response = full
    if disagreed and (
        _repoll_on_disagreement(
            collection=collection, kwargs=kwargs, claim=claim, state=response.state
        )
        if claimed.missing is None
        else _poll_for_results(collection=collection, kwargs=kwargs, claimed=claimed)
    ):
        return
    # before a stage plugin hides executor logs (cf. :py:mod:`pro_tes.stages`)
    served = response
    if _stages(collection=collection, worker_id=worker_id):
        outcome = stages.finished(
            collection=collection,
            cli=cli,
            kwargs=kwargs,
            claim=claim,
            response=response,
            full=got_full,
            store=partial(
                _store_end,
                db_client,
                worker_id,
                partial(_pending_usage, collection, kwargs, cli, served, got_full),
            ),
        )
        if not isinstance(outcome, stages.Done):
            _after_stage(
                collection=collection, kwargs=kwargs, claim=claim, outcome=outcome
            )
            return
        # stored already, all at once (cf. :py:func:`_store_end`)
        response = outcome.response
        _move_usage(collection=collection, worker_id=worker_id)
    elif not _store_without_stages(
        collection=collection,
        db_client=db_client,
        cli=cli,
        kwargs=kwargs,
        claim=claim,
        response=response,
        full=got_full,
    ):
        logger.debug("[%s] Finished by another run of the poll", worker_id)
        earlier = {
            "worker_id": worker_id,
            "task.state": str(response.state),
            MISSING_FIELD: {"$exists": False},
            DONE_FIELD: {"$exists": False},
        }
        if collection.find_one(earlier, projection={"_id": True}) is None:
            return
        # by an earlier version, which may not have told the plugins
    logger.info("[%s] %s", worker_id, response.state)
    _tell_finished(collection=collection, kwargs=kwargs, response=response)


def _store_without_stages(
    collection: Collection[dict[str, Any]],
    db_client: DbDocumentConnector,
    cli: Any,
    kwargs: dict[str, Any],
    claim: str,
    response: Any,
    full: bool,
) -> bool:
    """Store a finished task that has no stages, and its usage record before.

    Args:
        collection: Database collection of the tasks.
        db_client: Database connector of the task.
        cli: Client of the backend.
        kwargs: Arguments of the poll (cf.
            :py:func:`task__track_task_progress`).
        claim: Token of the run of the poll (cf. :py:func:`_claim`).
        response: Task as served by its backend, in a final state.
        full: Whether the task was served in the view `FULL`.

    Returns:
        Whether it is stored: not if another run stored the end of the task
        since (cf. :py:func:`_storable`); then nothing is.

    Raises:
        ValueError: The task has no logs.
    """
    worker_id = kwargs["worker_id"]
    pending = _pending_usage(collection, kwargs, cli, None, full, response)
    # checked again when it is stored; here, for its usage record, which clients
    # may read right after the final state. Accepted: if another run stores
    # another final state right between the check and the write of the record,
    # the record has the state of this run
    query = {"worker_id": worker_id, **_storable(str(response.state), full)}
    if collection.find_one(query, projection={"_id": True}) is None:
        return False
    if pending is not None:
        _store_usage(worker_id, pending)
    try:
        # also by a stale run of the poll (cf. :py:func:`_claim`): its logs may
        # be fuller (another delivery of the poll skips the view `FULL`)
        return _store_final(
            db_client=db_client, worker_id=worker_id, response=response, full=full
        )
    except Exception as exc:
        # if MongoDB failed, a later poll stores the logs and outputs; after other
        # errors (e.g., a task without logs), it couldn't either
        retried = isinstance(exc, INFRASTRUCTURE_ERRORS)
        stored = _store_state(
            collection=collection,
            worker_id=worker_id,
            state=str(response.state),
            claim=claim,
            keep_canceled=False,
            missing=MISSING_RESULTS if retried else MISSING_EVENT,
        )
        # a retried poll tells the plugins itself, and so does the poll that took
        # over from a stale one
        if stored and not retried:
            _tell_finished(collection=collection, kwargs=kwargs, response=response)
        raise


@celery.task(
    name="tasks.track_run_progress",
    bind=True,
    ignore_result=True,
    acks_late=True,
    reject_on_worker_lost=True,
    max_retries=None,
)
def task__track_task_progress(
    self: Any,
    worker_id: str,
    remote_host: str,
    remote_base_path: str,
    remote_task_id: str,
    poll: str | None = None,
    previous: str | None = None,
    failures: int = 0,
) -> None:
    """Poll a task at its TES backend once, and schedule the next poll.

    The state is stored if it changed (a stored cancelation only once the
    backend has finished the task); a finished task is got once more in the view
    `FULL`, unless the poll is delivered again after a run of it started.
    A poll delivered again that never started (e.g., returned unstarted by a
    worker that shut down) gets the view as usual. The final state, logs and
    outputs are stored together, and tracking ends (if MongoDB fails meanwhile,
    once later polls stored and sent what is missing, cf. `MISSING_FIELD`); if
    the view `FULL` has another state, the task is polled again first (up to
    `MAX_DISAGREEMENTS` times, see :py:func:`_repoll_on_disagreement`). Failed polls
    are retried, also if the backend is not (or no longer) configured or
    discovered; after `polling.attempts` consecutive failures, the state is set
    to `UNKNOWN` (the task may still run at its backend), and polls back off
    (see :py:func:`backoff`) until the backend answers again. A task being
    canceled stays `CANCELING` meanwhile, unless its backend answers that it no
    longer has the task (`404`): then it is `CANCELED`, and tracking ends; after
    `polling.max_cancel_time` seconds, it is `SYSTEM_ERROR`, and tracking ends
    too. Other unfinished tasks are `SYSTEM_ERROR`, and tracking ends, once
    their backend has answered for more than `polling.max_gone_time` seconds
    that it no longer has them (`404`, `410`; any other answer resets the time),
    and so are tasks that their backend has reported as `QUEUED` or
    `INITIALIZING` for more than `polling.max_queued_time` or
    `polling.max_initializing_time` seconds in a row, which are canceled there
    too, or are `CANCELING` (as above) if that cancel fails (see
    :py:func:`_stuck_timed_out`). Polls that fail because MongoDB is unavailable
    are retried, with the same arguments, after up to `polling.max_wait`
    seconds, until it is available again; polls that fail because the broker is
    unavailable go back to it. Each run of a poll claims the tracking with a
    token of its own, and a stale run (e.g., delivered again after
    `consumer_timeout` while it still ran) stores no unfinished state, ends no
    tracking and schedules no poll once a later run has claimed it (see
    :py:func:`_claim`); it may still store a final state with its logs, which
    don't change at the backend.

    proTES authenticates at the TES service as configured for it (see
    :py:mod:`pro_tes.ga4gh.tes.backends`), with fresh credentials for each
    request.

    Args:
        self: Celery task instance (bound task).
        worker_id: Worker identifier.
        remote_host: Host at which the TES API is served that is processing
            this request; note that this should include the path information
            but *not* the base path defined in the TES API specification;
            e.g., specify https://my.tes.com/api if the actual API is hosted at
            https://my.tes.com/api/ga4gh/tes/v1.
        remote_base_path: Override the default path suffix defined in the TES
            API specification, i.e., `/ga4gh/tes/v1`.
        remote_task_id: task run identifier on remote TES service.
        poll: Identifier of the poll; `None` for the first poll after the
            task was created.
        previous: Identifier of the poll that scheduled this one.
        failures: Number of consecutive failed polls before this one.

    Raises:
        ValueError: The task finished, but has no logs.
    """
    kwargs = {
        "worker_id": worker_id,
        "remote_host": remote_host,
        "remote_base_path": remote_base_path,
        "remote_task_id": remote_task_id,
        "poll": poll,
        "previous": previous,
        "failures": failures,
    }
    delivery_info = self.request.delivery_info or {}
    try:
        _poll(
            kwargs,
            redelivered=bool(delivery_info.get("redelivered")),
            attempt=self.request.retries or 0,
        )
    except OperationalError as exc:
        # the retry couldn't be published either: the broker delivers the
        # poll again
        logger.warning(
            "[%s] Poll failed, returned to the broker: %s",
            worker_id,
            error_text(exc),
        )
        raise Reject(exc, requeue=True) from exc
    except PyMongoError as exc:
        countdown = interval(doublings=self.request.retries)
        logger.warning(
            "[%s] Poll failed, retrying in %d seconds: %s",
            worker_id,
            countdown,
            error_text(exc),
        )
        try:
            # retried until MongoDB is available (`max_retries=None`)
            raise self.retry(exc=exc, countdown=countdown) from exc
        except Reject as reject:
            # the retry couldn't be published (Celery rejects the poll
            # without requeuing it): the broker delivers the poll again
            raise Reject(reject.args[0], requeue=True) from exc


@celery.task(name="tasks.resume_tracking", ignore_result=True, acks_late=True)
def task__resume_tracking() -> int:
    """Resume the tracking of stored tasks not polled for long.

    That is, of tasks with an unfinished state, or whose logs and outputs or
    event are still missing (`MISSING_FIELD`), and with a remote identifier
    (`tes_endpoint.task_id`; tasks stored by earlier versions may not have
    one) that no poll claimed in the last `STALE_FACTOR` times
    `polling.max_wait` seconds, or ever; new tasks count as polled when their
    TES instance is stored, so that tasks still being created are left alone.
    Each gets a new poll, which takes over from the stored one, so that a chain
    that still tracks the task ends. Run when a worker starts, and then
    periodically (cf. :py:func:`resume_tracking_on_start`); idempotent. Tasks
    whose creation was cut off are set to `SYSTEM_ERROR` first (cf.
    :py:func:`_fail_cut_off`),
    as are unfinished tasks whose tracking ended (cf. :py:func:`_fail_ended`).
    Usage records still stored with their finished tasks are moved to the
    others (cf. :py:func:`_move_usages`).

    Returns:
        Number of tasks whose tracking is resumed.
    """
    post_task = get_custom_config(CustomConfig).controllers.post_task
    polling = post_task.polling
    stale = time.time() - STALE_FACTOR * max(polling.max_wait, polling.wait)
    collection = get_collection(TASK_DB, TASK_COLLECTION)
    _fail_cut_off(collection=collection, max_create_time=post_task.max_create_time)
    _stamp_earlier_cancels(collection=collection)
    _fail_ended(collection=collection)
    _move_usages(collection=collection)
    not_polled = [
        {POLLED_AT_FIELD: {"$exists": False}},
        {POLLED_AT_FIELD: {"$lt": stale}},
    ]
    query = {
        "tes_endpoint.host": {"$nin": ["", None]},
        "tes_endpoint.task_id": {"$type": "string"},
        # each found by an index
        "$or": [
            {
                "task.state": {"$in": States.UNFINISHED},
                # also if a worker of an earlier version stored a state over the
                # end since
                POLL_FIELD: {"$ne": TRACKING_ENDED},
                "$or": not_polled,
            },
            {MISSING_FIELD: {"$exists": True}, "$or": not_polled},
        ],
    }
    resumed = 0
    for document in collection.find(
        query, projection=["worker_id", "tes_endpoint", "tracking"]
    ):
        tracking = document.get("tracking") or {}
        current = tracking.get("poll")
        poll = uuid4().hex
        endpoint = document["tes_endpoint"]
        # scheduled first, so that the poll can take over if storing it fails
        task__track_task_progress.apply_async(
            kwargs={
                "worker_id": document["worker_id"],
                "remote_host": endpoint["host"],
                "remote_base_path": endpoint.get("base_path") or "",
                "remote_task_id": endpoint["task_id"],
                "poll": poll,
                "previous": current,
                "failures": tracking.get("failures") or 0,
            },
        )
        collection.update_one(
            {"_id": document["_id"], POLL_FIELD: current},
            {"$set": {POLL_FIELD: poll}},
        )
        resumed += 1
    logger.info("Resumed the tracking of %d tasks", resumed)
    return resumed


def _stamp_earlier_cancels(collection: Collection[dict[str, Any]]) -> None:
    """Store a time of cancel for `CANCELING` tasks without one.

    They have none if versions before 0.6.0 canceled them (during a rolling
    upgrade, instances of the app of an earlier version may still cancel
    tasks, so this runs with each resume, not only once), or if a poll
    stored `CANCELING` (as reported by their TES instance) before the
    cancel did, so that the cancel kept that state. `polling.max_cancel_time`
    then counts from now.

    Args:
        collection: Database collection of the tasks.
    """
    collection.update_many(
        {"task.state": TesState.CANCELING.value, CANCELED_AT_FIELD: {"$exists": False}},
        {"$set": {CANCELED_AT_FIELD: time.time()}},
    )


def _fail_ended(collection: Collection[dict[str, Any]]) -> None:
    """Set unfinished tasks whose tracking ended to `SYSTEM_ERROR` again.

    Tracking ends with `SYSTEM_ERROR` (cf. :py:func:`_cancel_timed_out`); a
    worker of a version before 0.6.0 may still store an unfinished state
    over it during a rolling upgrade, and the task may then be canceled
    again. No poll tracks such tasks.

    Args:
        collection: Database collection of the tasks.
    """
    result = collection.update_many(
        {"task.state": {"$in": States.UNFINISHED}, POLL_FIELD: TRACKING_ENDED},
        {
            "$set": {
                "task.state": TesState.SYSTEM_ERROR.value,
                FINISHED_AT_FIELD: time.time(),
            }
        },
    )
    if result.modified_count:
        logger.warning(
            "Set %d tasks whose tracking ended to SYSTEM_ERROR again",
            result.modified_count,
        )


def _fail_cut_off(collection: Collection[dict[str, Any]], max_create_time: int) -> int:
    """Set tasks whose creation was cut off to `SYSTEM_ERROR`.

    That is, tasks still in state `UNKNOWN` without identifier at a TES
    instance (also none in their logs, as stored by earlier versions) that
    were stored more than `max_create_time` seconds ago (by the time of
    their document identifier, as set by MongoDB for all versions), e.g., if
    proTES stopped while forwarding them. They can be neither tracked nor
    canceled; as their TES instance may run them, they are kept, as are
    tasks that a TES instance did not confirm (cf.
    :py:class:`~pro_tes.exceptions.BackendOutcomeUnknown`).

    Args:
        collection: Database collection of the tasks.
        max_create_time: Seconds after which tasks still being created are
            set to `SYSTEM_ERROR`.

    Returns:
        Number of tasks set to `SYSTEM_ERROR`.
    """
    cutoff = datetime.fromtimestamp(time.time() - max_create_time, UTC)
    # also checked when updated (unless forwarded since); tasks stored by
    # earlier versions may have their remote identifier only in their logs:
    # in their forwards (also nested), or as `remote_task_id` (cf.
    # `pro_tes.ga4gh.tes.task_runs.TaskRuns._remote_task_id`)
    unconfirmed = {
        "task.state": TesState.UNKNOWN.value,
        "tes_endpoint.task_id": {"$not": {"$type": "string"}},
        "$nor": [
            {"task.logs.0.metadata.forwarded_to.id": {"$type": "string"}},
            {"task.logs.0.metadata.remote_task_id": {"$type": "string"}},
        ],
    }
    failed = 0
    for document in collection.find(
        {**unconfirmed, "_id": {"$lt": ObjectId.from_datetime(cutoff)}},
        projection=["worker_id"],
    ):
        result = collection.update_one(
            {"_id": document["_id"], **unconfirmed},
            {
                "$set": {
                    "task.state": TesState.SYSTEM_ERROR.value,
                    FINISHED_AT_FIELD: time.time(),
                }
            },
        )
        if result.modified_count:
            logger.warning(
                "[%s] %s: its creation was cut off (not forwarded within %d"
                " seconds); it may run at a TES instance",
                document["worker_id"],
                TesState.SYSTEM_ERROR.value,
                max_create_time,
            )
            failed += 1
    return failed


def resume_tracking_periodically(stop: Event, interval: float) -> None:
    """Resume the tracking of stale tasks every `interval` seconds.

    Args:
        stop: Event that ends the loop.
        interval: Seconds between runs of :py:func:`task__resume_tracking`.
    """
    while not stop.wait(interval):
        try:
            task__resume_tracking.delay()
        except Exception:
            logger.exception("Could not resume the tracking of tasks")


@worker_ready.connect
def resume_tracking_on_start(**kwargs: Any) -> Thread:
    """Resume the tracking of stale tasks when a worker starts, and periodically.

    Tasks may have lost their tracking, e.g., if the broker lost its
    messages. The tracking is resumed by a Celery task (cf.
    :py:func:`task__resume_tracking`), which runs in the app context, when
    the worker starts and then every `polling.max_wait` seconds, from a
    daemon thread of the worker's main process.

    Args:
        **kwargs: Arguments of the signal; ignored.

    Returns:
        Thread that resumes the tracking periodically.
    """
    # signal handlers run outside of the app context (`get_custom_config`)
    custom = (celery.conf.foca.model_extra or {}).get("custom")
    config = custom if isinstance(custom, CustomConfig) else CustomConfig()
    interval = config.controllers.post_task.polling.max_wait
    task__resume_tracking.delay()
    thread = Thread(
        target=resume_tracking_periodically,
        kwargs={"stop": Event(), "interval": interval},
        name="resume-tracking",
        daemon=True,
    )
    thread.start()
    return thread
