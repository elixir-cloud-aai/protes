"""Source of the events of finished tasks in proTES: its task tracking.

The Celery worker calls :py:func:`notify_finished` once it stored the final
state of a task that finished at its TES instance (cf.
:py:mod:`pro_tes.tasks.track_task_progress`). The event is built from the
stored task (owner, the user acted for, identifier, requested resources,
the plugins of its provenance) and its usage record (cf.
:py:mod:`pro_tes.accounting`): the stored one with accounting, so that the
event has the recorded estimate of energy and emissions and the measured
usage that was kept, else one computed from the task logs of the TES
instance, whose estimate and measured usage the event leaves out; both cover all
stages of a task that had several (cf. :py:mod:`pro_tes.stages`).

Delivery is at least once: the stored task is marked once all plugins were
called (`NOTIFIED_FIELD`), and no later poll calls them again (cf.
:py:func:`pending`); if a worker is lost, or MongoDB fails, between the calls
and the mark, a later poll does. So may two runs of a poll at the same time.
The final state is stored with a mark that the event is still missing
(`MISSING_FIELD`), so that a later poll sends it if this one can't. Attempts
are counted before the plugins are called (`ATTEMPTS_FIELD`): after
`MAX_ATTEMPTS` of them, no poll calls them anymore, as a hook may have cost
each worker (e.g., ran out of memory).

The worker builds its plugin host (loading the plugins) only if a plugin
class of the configuration defines the hook, so that workers of
deployments without such plugins load no plugins (and need none of their
files, e.g., a GeoIP database).
"""

from datetime import UTC, datetime
import logging
import time
from typing import Any

from foca import get_collection, get_custom_config
from foca.plugins.runtime import get_host, plugin_classes
from pymongo.collection import Collection
from pymongo.errors import ConnectionFailure, PyMongoError

from pro_tes.accounting import usage_record
from pro_tes.accounting.measured import FIELD as MEASURED_FIELD
from pro_tes.accounting.notes import store_notes
from pro_tes.accounting.reports import shared_tool
from pro_tes.accounting.tool import TAG_KEYS
from pro_tes.config_models import CustomConfig
from pro_tes.events.delivery import (
    any_hook,
    check_store_key_secret,
    deliver,
    note_json,
)
from pro_tes.events.event import TaskFinished
from pro_tes.stages.history import with_earlier_stages
from pro_tes.utils.db import TASK_DB, USAGE_COLLECTION

logger = logging.getLogger(__name__)

ATTEMPTS_FIELD = "tracking.finished_attempts"
"""Field of stored tasks with how often a worker started to tell the plugins
that the task finished."""

MAX_ATTEMPTS = 3
"""Attempts to tell the plugins after which polls give up."""

NOTIFIED_FIELD = "tracking.finished_notified"
"""Field of stored tasks with the time (seconds since the epoch) at which
the plugins were told that the task finished."""

MISSING_FIELD = "tracking.missing"
"""Field of stored tasks in a final state with what is still missing
(`MISSING_RESULTS`, `MISSING_EVENT`), stored in the same write as the state, and
removed once nothing is; tasks that earlier versions finished have none."""

DONE_FIELD = "tracking.done"
"""Field of stored tasks set (`True`) when `MISSING_FIELD` is removed: nothing is
left to do, so no poll claims the task again (e.g., one retried although it did
all, as only the last answer of MongoDB was lost)."""

NO_RESULTS_FIELD = "tracking.no_results"
"""Field of stored tasks that ended without logs and outputs (`True`; e.g., given
up, or deleted by their TES instance): a run that still got them may store
them."""

MISSING_RESULTS = "results"
"""The logs and outputs couldn't be stored with the final state; then the event
is missing too."""

MISSING_EVENT = "event"
"""All is stored, but the plugins may not have been told yet."""

PROJECTION = {
    "_id": False,
    "user_id": True,
    "acting_for": True,
    "task.id": True,
    "task.resources": True,
    "provenance.plugins": True,
    # for the tool of the task, if the record is computed (accounting off)
    "task.executors.image": True,
    **{f"task.tags.{key}": True for key in TAG_KEYS},
}
"""Fields of stored tasks that events are built from."""


def _plugins(document: dict[str, Any]) -> list[str]:
    """Get the plugins that ran when a task was created.

    Args:
        document: Stored task, with its provenance (`provenance.plugins`:
            plugin identifiers by build key), if any.

    Returns:
        Their identifiers; none if the task has no provenance (e.g., was
        created by an earlier version).
    """
    provenance = document.get("provenance")
    plugins = provenance.get("plugins") if isinstance(provenance, dict) else None
    if not isinstance(plugins, dict):
        return []
    return [name for name in plugins.values() if isinstance(name, str)]


def task_finished(
    document: dict[str, Any], record: dict[str, Any], recorded: bool
) -> TaskFinished:
    """Build the event of a finished task.

    Args:
        document: Stored task (fields of `PROJECTION`).
        record: Usage record of the task (cf.
            :py:func:`pro_tes.accounting.usage_record`).
        recorded: Whether the record is the stored one; only then the event
            gets its estimate and its measured usage.

    Returns:
        The event.
    """
    task = document.get("task") or {}
    estimate = record.get("footprint") if recorded else None
    return TaskFinished.create(
        task_id=task["id"],
        user_id=document.get("user_id"),
        acting_for=document.get("acting_for"),
        backend=record["backend"],
        state=record["state"],
        start_time=record.get("start_time"),
        end_time=record.get("end_time"),
        run_seconds=record.get("wall_seconds") if record.get("timed") else None,
        resources=record,
        plugins=_plugins(document),
        footprint=estimate if isinstance(estimate, dict) else None,
        # as in execution reports: image names of other namespaces, or of
        # images that don't exist (tasks that didn't complete), may name users
        tool=shared_tool(
            record.get("tool"), get_custom_config(CustomConfig).accounting.reports
        )
        if record["state"] == "COMPLETE"
        else None,
        # only values that were kept: a computed record may have others
        measured=record.get(MEASURED_FIELD) if recorded else None,
    )


def _record(
    collection: Collection[dict[str, Any]],
    worker_id: str,
    document: dict[str, Any],
    response: Any,
    backend: str,
) -> tuple[dict[str, Any], bool]:
    """Get the usage record of a finished task.

    Args:
        collection: Database collection of the tasks.
        worker_id: Worker identifier of the task.
        document: Stored task (fields of `PROJECTION`).
        response: The finished task, as served by its TES instance.
        backend: URL of the TES instance.

    Returns:
        The stored record, if accounting is on and the task was recorded,
        and `True`; else a record computed from the task logs of the TES
        instance and those of its earlier stages, if any (as the stored
        record), without estimate, and `False`.
    """
    if get_custom_config(CustomConfig).accounting.enabled:
        stored = get_collection(TASK_DB, USAGE_COLLECTION).find_one(
            {"_id": document["task"]["id"]}
        )
        if stored is not None:
            return stored, True
    # all stages count (cf. :py:mod:`pro_tes.stages`)
    response = with_earlier_stages(collection, worker_id, response)
    record = usage_record(
        document=document,
        logs=getattr(response, "logs", None) or [],
        backend=backend,
        state=str(response.state),
        now=datetime.now(UTC),
    )
    return record, False


def _store_notes(
    worker_id: str, task_id: str, answers: dict[str, Any], max_size: int
) -> None:
    """Keep the notes that plugins answered with in the task's usage record.

    An answer `None` removes the plugin's earlier note (e.g., of an event
    delivered before); invalid answers are logged without content and
    dropped, keeping an earlier note (cf. :py:func:`note_json`). Errors of
    MongoDB other than `ConnectionFailure` are logged only, by type.

    Args:
        worker_id: Worker identifier of the task.
        task_id: Identifier of the task.
        answers: Answers of the plugins whose hooks returned in time, by
            plugin identifier.
        max_size: Maximum size of a note, in bytes as compact JSON.

    Raises:
        pymongo.errors.ConnectionFailure: MongoDB can't be reached.
    """
    notes: dict[str, str | None] = {}
    for plugin_id, answer in answers.items():
        note = note_json(plugin_id, task_id, answer, max_size)
        if note is not None or answer is None:
            notes[plugin_id] = note
    try:
        store_notes(get_collection(TASK_DB, USAGE_COLLECTION), task_id, notes)
    except ConnectionFailure:
        raise
    except PyMongoError as exc:
        # the type only: messages of MongoDB may echo the update, with notes
        logger.warning(
            "[%s] Notes of plugins not kept: %s", worker_id, type(exc).__name__
        )


def check_task_event_stores() -> None:
    """Check that plugins learning from finished tasks have keyed stores.

    Called when the app and the Celery worker start, without loading the
    plugins (cf. :py:func:`pro_tes.events.check_store_key_secret`).

    Raises:
        RuntimeError: A plugin that defines the hook `on_task_finished` or
            `on_stage_finished` and declares stored data keeps its entries in
            a store, and the store has no key secret.
    """
    check_store_key_secret(*plugin_classes())


def _pending(worker_id: str) -> dict[str, Any]:
    """Get the query for a task if its plugins may not have been told.

    Args:
        worker_id: Worker identifier of the task.

    Returns:
        The query (cf. :py:func:`pending`).
    """
    return {
        "worker_id": worker_id,
        NOTIFIED_FIELD: {"$exists": False},
        ATTEMPTS_FIELD: {"$not": {"$gte": MAX_ATTEMPTS}},
    }


def pending(collection: Collection[dict[str, Any]], worker_id: str) -> bool:
    """Check whether the plugins may not have been told that a task finished.

    Args:
        collection: Database collection of the tasks.
        worker_id: Worker identifier of the task.

    Returns:
        Whether the task isn't marked as notified (`NOTIFIED_FIELD`), after
        fewer than `MAX_ATTEMPTS` attempts (`ATTEMPTS_FIELD`).
    """
    return (
        collection.find_one(_pending(worker_id), projection={"_id": True}) is not None
    )


def notify_finished(
    collection: Collection[dict[str, Any]],
    worker_id: str,
    response: Any,
    backend: str,
) -> None:
    """Tell the plugins with the hook `on_task_finished` that a task finished.

    Only once the final state of the task is stored. Nothing happens (no
    plugin is loaded) if no plugin class of the configuration defines the
    hook. Errors of plugins, and errors building the event, are logged only,
    so that they never affect the tracking; the task is marked as notified
    once all plugins were called, also if calls failed, which aren't
    retried. Errors of MongoDB are raised, so that the poll is retried, and
    calls the plugins again. If the task has a stored usage record (accounting
    on), the notes that the plugins answered with are kept in it (cf.
    :py:func:`_store_notes`).

    Args:
        collection: Database collection of the tasks.
        worker_id: Worker identifier of the task.
        response: The finished task, as served by its TES instance.
        backend: URL of the TES instance.

    Raises:
        pymongo.errors.PyMongoError: MongoDB failed.
    """
    try:
        # without loading the plugins, which a worker might not be set up for
        if not any_hook(plugin_classes()[1]):
            return
        host = get_host()
        document = collection.find_one({"worker_id": worker_id}, projection=PROJECTION)
        if document is None or not isinstance(
            (document.get("task") or {}).get("id"), str
        ):
            logger.warning("[%s] Plugins not told: task not found", worker_id)
            return
        record, recorded = _record(collection, worker_id, document, response, backend)
        event = task_finished(document, record, recorded=recorded)
        conf = get_custom_config(CustomConfig).task_events
        # counted only while one is left, as several runs may get here at once
        counted = collection.update_one(
            _pending(worker_id), {"$inc": {ATTEMPTS_FIELD: 1}}
        )
        if not counted.matched_count:
            logger.debug("[%s] Plugins told by another run", worker_id)
            return
        answers: dict[str, Any] = {}
        delivered = deliver(host, event, conf.timeout, answers=answers)
        logger.debug(
            "[%s] %d plugins told that the task finished", worker_id, delivered
        )
        if recorded:
            _store_notes(worker_id, event.task_id, answers, conf.max_note_size)
        collection.update_one(
            {"worker_id": worker_id}, {"$set": {NOTIFIED_FIELD: time.time()}}
        )
    except PyMongoError:
        raise
    except Exception:
        logger.exception("[%s] Plugins not told that the task finished", worker_id)
