"""Records of the resources that finished tasks used."""

from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from importlib.metadata import version
import logging
import math
from typing import Any

from pymongo.collection import Collection
from pymongo.errors import DuplicateKeyError

from pro_tes.accounting.footprint import FootprintParameters, estimate
from pro_tes.accounting.measured import (
    CPU_FIELD,
    FIELD,
    MarkerPlugin,
    checked_cpu_seconds,
    measured_usage,
    tool_index,
)
from pro_tes.accounting.tool import TAG_KEYS, task_tool
from pro_tes.accounting.transfer import (
    ESTIMATE,
    PROVENANCE_FIELDS,
    input_transfer_estimate,
)

logger = logging.getLogger(__name__)

# Largest size (in bytes) that records hold: MongoDB's 64-bit integers
MAX_SIZE = 2**63 - 1

# Requested resources of tasks (`task.resources`) that are accounted, by
# the field of their resource-seconds in the records
RESOURCES = {
    "cpu_cores": "cpu_core_seconds",
    "ram_gb": "ram_gb_seconds",
    "disk_gb": "disk_gb_seconds",
}


def _utc(value: Any) -> datetime | None:
    """Get a time of a log of a TES instance, in UTC.

    Args:
        value: The time, as parsed by py-tes.

    Returns:
        The time, in UTC if it has no time zone; `None` if it is no time.
    """
    if not isinstance(value, datetime):
        return None
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def _span(log: Any) -> tuple[datetime, datetime] | None:
    """Get the start and end of an attempt of a task at its TES instance.

    The times of the task log, or else the earliest start and the latest
    end of its executors.

    Args:
        log: Task log of the TES instance (`tes.TaskLog`).

    Returns:
        Start and end; `None` if either is unknown, or the end is before the
        start.
    """
    start = _utc(getattr(log, "start_time", None))
    end = _utc(getattr(log, "end_time", None))
    if start is None or end is None:
        executors = getattr(log, "logs", None) or []
        starts = [_utc(getattr(item, "start_time", None)) for item in executors]
        ends = [_utc(getattr(item, "end_time", None)) for item in executors]
        start = min((time for time in starts if time is not None), default=None)
        end = max((time for time in ends if time is not None), default=None)
    if start is None or end is None or end < start:
        return None
    return start, end


def _endpoints(log: Any) -> tuple[datetime | None, datetime | None]:
    """Get the start and the end of an attempt, each if known.

    Those of :py:func:`_span` if both are known; else each of the task log,
    or else of its executors (the earliest start, the latest end), so that
    a known start is kept without end, and vice versa.

    Args:
        log: Task log of the TES instance (`tes.TaskLog`).

    Returns:
        Start and end, each `None` if unknown; both `None` if the end is
        before the start.
    """
    span = _span(log)
    if span is not None:
        return span
    executors = getattr(log, "logs", None) or []
    start = _utc(getattr(log, "start_time", None)) or min(
        (
            time
            for time in (_utc(getattr(item, "start_time", None)) for item in executors)
            if time is not None
        ),
        default=None,
    )
    end = _utc(getattr(log, "end_time", None)) or max(
        (
            time
            for time in (_utc(getattr(item, "end_time", None)) for item in executors)
            if time is not None
        ),
        default=None,
    )
    if start is not None and end is not None:
        return None, None
    return start, end


def _amount(value: Any) -> float | None:
    """Get the amount of a requested resource.

    Args:
        value: The amount, as stored.

    Returns:
        The amount; `None` if it is no finite, non-negative number.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    amount = float(value)
    return amount if math.isfinite(amount) and amount >= 0 else None


def _outputs_bytes(log: Any) -> int | None:
    """Get the total size of the outputs of an attempt of a task.

    Args:
        log: Task log of the TES instance (`tes.TaskLog`).

    Returns:
        The sum of the sizes of its output logs (`outputs[].size_bytes`,
        integers or strings of digits); `None` if there are none, if any
        size is missing or invalid (the sum would be partial), or if a size
        or the sum exceeds what MongoDB stores (64-bit integers).
    """
    sizes = []
    for output in getattr(log, "outputs", None) or []:
        size = getattr(output, "size_bytes", None)
        if isinstance(size, str) and size.isascii() and size.isdigit():
            # longer strings can't be 64-bit integers (and `int()` refuses
            # strings of more than 4300 digits, since Python 3.11)
            if len(size) > len(str(MAX_SIZE)):
                return None
            size = int(size)
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            return None
        sizes.append(size)
    total = sum(sizes)
    return total if sizes and total <= MAX_SIZE else None


def _attempt(log: Any) -> dict[str, Any]:
    """Get the record of an attempt of a task at its TES instance.

    Args:
        log: Task log of the TES instance (`tes.TaskLog`).

    Returns:
        Its start and end, each if known (cf. :py:func:`_endpoints`), and
        the total size of its outputs (`outputs_bytes`), if logged.
    """
    start, end = _endpoints(log)
    return {"start_time": start, "end_time": end, "outputs_bytes": _outputs_bytes(log)}


def usage_record(
    document: dict[str, Any],
    logs: Iterable[Any],
    backend: str,
    state: str,
    now: datetime,
    footprint: FootprintParameters | None = None,
    served: Sequence[Any] | None = None,
    plugins: Sequence[MarkerPlugin] = (),
    measure: bool = True,
) -> dict[str, Any]:
    """Get the record of the resources that a finished task used.

    The run time is the sum of the times of the attempts of the task at its
    TES instance (its task logs) whose start and end are known; the
    resource-seconds are the requested resources times the run time. Tasks
    whose run time is unknown (`timed` false) count 0 seconds. Amounts that
    are not finite, non-negative numbers, or whose resource-seconds would not
    be finite, are not accounted (`None`, 0 resource-seconds), so that
    records stay valid JSON (totals too, cf. :py:func:`usage_totals`).

    For execution reports (cf. :py:mod:`pro_tes.accounting.reports`), the
    record also holds the tool of the task (`tool`, cf.
    :py:func:`pro_tes.accounting.tool.task_tool`), the start, end and total
    size of the outputs of each attempt (`attempts`, in the order of the task
    logs), and the version of proTES (`protes_version`); nothing else of the
    task.

    With the values of the TES instance (`footprint`), the record also holds
    the allocation-based estimate of the energy and the emissions of the
    task (`footprint`, cf. :py:func:`pro_tes.accounting.footprint.estimate`),
    and its energy (`energy_kwh`) and emissions (`g_co2e`) for totals; all
    are `None` without values, without run time, without valid requested
    CPU cores or with invalid requested RAM (unrequested RAM counts 0), the
    emissions also without carbon intensity.

    The record also holds the estimate of the input data that the task moved
    between sites (`input_transfer_estimate`, cf.
    :py:func:`pro_tes.accounting.transfer.input_transfer_estimate`), from
    the annotations of the distance routing plugin in its provenance;
    `None` if its inputs were not measured.

    The record also holds the usage that the task or its TES instance
    reported (`measured`, cf.
    :py:func:`pro_tes.accounting.measured.measured_usage`), next to the
    estimate, which it never changes, and for totals the CPU time of its
    checked executors (`measured_cpu_seconds`); both `None` if nothing was
    reported. The tool of a task wrapped by a plugin whose markers are read
    is that of its first wrapped executor.

    Args:
        document: Stored task, with its owner (`user_id`), the user that the
            service client owning it ran it for (`acting_for`, if any),
            identifier (`task.id`), requested resources (`task.resources`),
            and the images of its executors (`task.executors[].image`) and
            its tags with tool identifiers (`task.tags`), if any, and the
            parts of its provenance that the estimate of moved input data
            needs (`provenance`, cf.
            :py:data:`pro_tes.accounting.transfer.PROVENANCE_FIELDS`).
        logs: Task logs of the TES instance (`tes.TaskLog`).
        backend: URL of the TES instance.
        state: Final state of the task at its TES instance.
        now: Current time, in UTC.
        footprint: Values of the TES instance for the estimate of energy and
            emissions, if estimated (cf. `custom.accounting.footprint`).
        served: Task logs of the final stage as served by the TES instance,
            before a stage plugin hid executor logs (cf.
            :py:mod:`pro_tes.stages`), whose last ones `logs` ends with;
            `logs` if `None`.
        plugins: Settings of the plugins whose markers are read (cf.
            :py:func:`pro_tes.accounting.measured.marker_plugins`).
        measure: Whether to read measured usage (only from the view
            `FULL`, whose logs are complete).

    Returns:
        The record, by task identifier (`_id`).
    """
    logs = list(logs)
    task = document.get("task") or {}
    spans = [span for span in map(_span, logs) if span is not None]
    seconds = sum((end - start).total_seconds() for start, end in spans)
    resources = task.get("resources") or {}
    record: dict[str, Any] = {
        "_id": task.get("id"),
        "task_id": task.get("id"),
        "user_id": document.get("user_id"),
        # personal data, as `user_id`; not in execution reports
        "acting_for": document.get("acting_for"),
        "backend": backend,
        "state": state,
        "start_time": min((start for start, _ in spans), default=None),
        "end_time": max((end for _, end in spans), default=None),
        "recorded_at": now,
        "timed": bool(spans),
        "wall_seconds": seconds,
        "preemptible": resources.get("preemptible") is True,
    }
    # the time ranges of reports select records by the end of the task, or
    # else by the time it was recorded
    record["finished_at"] = record["end_time"] or now
    for name, field in RESOURCES.items():
        amount = _amount(resources.get(name))
        product = (amount or 0.0) * seconds
        if not math.isfinite(product):
            amount, product = None, 0.0
        record[name] = amount
        record[field] = product
    # no estimate without run time or cores, or with invalid RAM: it would
    # be 0 or too low, not unknown (unrequested RAM counts 0)
    invalid_ram = resources.get("ram_gb") is not None and record["ram_gb"] is None
    estimated = (
        {}
        if footprint is None or not spans or record["cpu_cores"] is None or invalid_ram
        else estimate(record["cpu_core_seconds"], record["ram_gb_seconds"], footprint)
    )
    record["footprint"] = estimated or None
    # copies of the estimate, for totals (cf.
    # :py:func:`pro_tes.accounting.report.usage_totals`)
    record["energy_kwh"] = estimated.get("energy_kwh")
    record["g_co2e"] = estimated.get("g_co2e")
    # estimated, from the provenance (cf. :py:mod:`pro_tes.accounting.transfer`)
    record[ESTIMATE] = input_transfer_estimate(document.get("provenance"))
    # for execution reports (cf. :py:mod:`pro_tes.accounting.reports`)
    record["tool"] = task_tool(task, tool_index(task, plugins))
    record["attempts"] = [_attempt(log) for log in logs]
    record["protes_version"] = version("pro-tes")
    # reported, next to the estimate (cf. :py:mod:`pro_tes.accounting.measured`)
    final = logs if served is None else served
    # The final stage's logs are the last ones of `logs` (earlier stages
    # come first), as stored after a stage plugin's `keep`
    shown = logs[len(logs) - len(final) :] if served is not None else None
    record[FIELD] = (
        measured_usage(document, final, shown, plugins, now) if measure else None
    )
    record[CPU_FIELD] = checked_cpu_seconds(record[FIELD])
    return record


def finished_usage(
    tasks: Collection[dict[str, Any]],
    worker_id: str,
    response: Any,
    backend: str,
    footprint: FootprintParameters | None = None,
    served: Any = None,
    full: bool = True,
    plugins: Sequence[MarkerPlugin] = (),
) -> dict[str, Any] | None:
    """Get the record of the resources that a stored task used, once it finished.

    Args:
        tasks: Database collection of the tasks.
        worker_id: Worker identifier of the task.
        response: The finished task, as served by its TES instance
            (`tes.Task`).
        backend: URL of the TES instance.
        footprint: Values of the TES instance for the estimate of energy and
            emissions, if estimated (cf. :py:func:`usage_record`).
        served: The final stage of the task as served by its TES instance,
            before a stage plugin hid executor logs (`tes.Task`); `response`
            if `None`.
        full: Whether the task was served in the view `FULL`.
        plugins: Settings of the plugins whose markers are read (cf.
            :py:func:`usage_record`).

    Returns:
        The record (cf. :py:func:`usage_record`); `None` if the task isn't
        stored.
    """
    document = tasks.find_one(
        {"worker_id": worker_id},
        projection={
            "_id": False,
            "user_id": True,
            "acting_for": True,
            "task.id": True,
            "task.resources": True,
            # for the tool of execution reports only
            "task.executors.image": True,
            **{f"task.tags.{key}": True for key in TAG_KEYS},
            # for the estimate of moved input data only
            **dict.fromkeys(PROVENANCE_FIELDS, True),
            # for measured usage only (cf. :py:mod:`pro_tes.accounting.measured`)
            "task.executors.command": True,
            "task.volumes": True,
            "stages.number": True,
        },
    )
    if document is None or not isinstance((document.get("task") or {}).get("id"), str):
        logger.warning("[%s] Usage not recorded: task not found", worker_id)
        return None
    return usage_record(
        document=document,
        logs=getattr(response, "logs", None) or [],
        backend=backend,
        state=str(response.state),
        now=datetime.now(UTC),
        footprint=footprint,
        served=None if served is None else getattr(served, "logs", None) or [],
        plugins=plugins,
        measure=full,
    )


def store_usage(
    usage: Collection[dict[str, Any]], record: dict[str, Any], full: bool = True
) -> None:
    """Store the usage record of a finished task.

    The record replaces an earlier one of the task (e.g., if the poll that
    stores its final state is retried), unless it is untimed and the earlier
    one is timed: a poll delivered again gets the task without its full logs,
    which may lack the times. Likewise, a record made without the view
    `FULL` keeps the measured usage of the earlier one, if it has none. The
    notes of plugins of the earlier one (cf. :py:mod:`pro_tes.accounting.notes`)
    are kept.

    Args:
        usage: Database collection of the records.
        record: The record (cf. :py:func:`finished_usage`).
        full: Whether the task was served in the view `FULL`.
    """
    # the logs of the view `FULL` had the measured usage, if any: that of an
    # earlier record is kept
    kept = (FIELD, CPU_FIELD) if record[FIELD] is None and not full else ()
    # one write of the fields of the record only, not a replacement: the notes
    # of plugins on the finished task (cf. :py:mod:`pro_tes.events`) stay, also
    # those that another run of the poll stores meanwhile
    update = {
        "$set": {
            key: value for key, value in record.items() if key not in ("_id", *kept)
        }
    }
    if kept:
        update["$setOnInsert"] = {key: record[key] for key in kept}
    if record["timed"]:
        usage.update_one({"_id": record["_id"]}, update, upsert=True)
        return
    try:
        usage.insert_one(record)
    except DuplicateKeyError:
        # the filter keeps a timed record: an untimed one is then dropped
        usage.update_one({"_id": record["_id"], "timed": {"$ne": True}}, update)


def record_usage(
    tasks: Collection[dict[str, Any]],
    usage: Collection[dict[str, Any]],
    worker_id: str,
    response: Any,
    backend: str,
    footprint: FootprintParameters | None = None,
    served: Any = None,
    full: bool = True,
    plugins: Sequence[MarkerPlugin] = (),
) -> None:
    """Record the resources that a task used, once it finished.

    Args:
        tasks: Database collection of the tasks.
        usage: Database collection of the records.
        worker_id: Worker identifier of the task.
        response: The finished task, as served by its TES instance
            (`tes.Task`).
        backend: URL of the TES instance.
        footprint: Values of the TES instance for the estimate of energy and
            emissions, if estimated (cf. :py:func:`usage_record`).
        served: The final stage of the task as served by its TES instance,
            before a stage plugin hid executor logs (`tes.Task`); `response`
            if `None`.
        full: Whether the task was served in the view `FULL`.
        plugins: Settings of the plugins whose markers are read (cf.
            :py:func:`usage_record`).
    """
    record = finished_usage(
        tasks, worker_id, response, backend, footprint, served, full, plugins
    )
    if record is not None:
        store_usage(usage, record, full)
