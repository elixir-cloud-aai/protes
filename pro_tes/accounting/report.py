"""Totals of the resources that tasks used, per owner.

And the record of a single task, for its owner.
"""

from datetime import UTC, datetime
import math
import sys
from typing import Any

from foca_plugins.generic.routing.carbon.live import PROVIDERS
from pymongo.collection import Collection

from pro_tes.accounting.measured import CPU_FIELD, FIELD
from pro_tes.accounting.notes import NOTES_FIELD, served_notes
from pro_tes.accounting.record import RESOURCES
from pro_tes.accounting.transfer import ESTIMATE, transfer_sums

# Fields of the records that are summed up in totals: run times,
# resource-seconds, and the estimates of energy and emissions (cf.
# :py:mod:`pro_tes.accounting.footprint`; `None` and missing in records
# without estimates, which count 0)
SUMMED = ("wall_seconds", *RESOURCES.values(), "energy_kwh", "g_co2e")

# Fields of the records whose numbers of tasks with an estimate are counted
# in totals, by the field of the count
ESTIMATED = {"energy_kwh": "energy_tasks", "g_co2e": "g_co2e_tasks"}

# Field of totals with the number of the tasks of `g_co2e_tasks` whose
# carbon intensity was a live value (its source is a live provider, cf.
# :py:mod:`pro_tes.accounting.footprint`); the others had static values
LIVE_TASKS = "g_co2e_live_tasks"
LIVE_SOURCES = tuple(PROVIDERS)

# Fields of totals with the number of tasks with measured usage (cf.
# :py:mod:`pro_tes.accounting.measured`), and of those with checked CPU
# time, whose sum `measured_cpu_seconds` is (reported by tasks, not
# verified)
MEASURED_TASKS = "measured_tasks"
MEASURED_CPU_TASKS = "measured_cpu_tasks"

# Fields of the record of a task that its owner gets (cf.
# :py:func:`task_usage`); times as date-time of RFC 3339
TASK_FIELDS = (
    "task_id",
    "user_id",
    "acting_for",
    "backend",
    "state",
    "start_time",
    "end_time",
    "finished_at",
    "timed",
    "wall_seconds",
    "preemptible",
    *RESOURCES,
    *RESOURCES.values(),
    "footprint",
    ESTIMATE,
    FIELD,
)
TIME_FIELDS = ("start_time", "end_time", "finished_at")

# Groupings of the totals (`group_by` of :py:func:`usage_totals`), by the
# fields of the records that they group by: per owner, or per owner and the
# user that a service client ran tasks for
GROUPINGS = {
    "user_id": ("user_id",),
    "acting_for": ("user_id", "acting_for"),
}


def _cap(value: Any) -> Any:
    """Cap a total that overflowed, which JSON can't represent.

    Args:
        value: The total, as summed up by MongoDB.

    Returns:
        The largest float if the total is a float that is not finite; else
        the total.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return sys.float_info.max
    return value


def _sums() -> dict[str, Any]:
    """Get the accumulators of totals, for a `$group` stage.

    Returns:
        The number of tasks (`tasks`), of those whose run time is unknown
        (`untimed_tasks`), of those with estimates of energy and emissions
        (cf. :py:data:`ESTIMATED`), of those whose estimate of emissions
        used a live carbon intensity (cf. :py:data:`LIVE_TASKS`), the sums
        of the fields of :py:data:`SUMMED`, the numbers of tasks with
        measured usage and with checked CPU time and the sum of that time
        (cf. :py:data:`MEASURED_TASKS`), and the numbers of tasks with
        estimates of moved input data and the sums of the estimates (cf.
        :py:func:`pro_tes.accounting.transfer.transfer_sums`).
    """
    sums: dict[str, Any] = {
        "tasks": {"$sum": 1},
        "untimed_tasks": {"$sum": {"$cond": ["$timed", 0, 1]}},
    }
    for field, count in ESTIMATED.items():
        sums[count] = {"$sum": {"$cond": [{"$isNumber": f"${field}"}, 1, 0]}}
    live = {
        "$and": [
            {"$isNumber": "$g_co2e"},
            {
                "$in": [
                    {
                        "$ifNull": [
                            "$footprint.parameters.carbon_intensity_source",
                            None,
                        ]
                    },
                    list(LIVE_SOURCES),
                ]
            },
        ]
    }
    sums[LIVE_TASKS] = {"$sum": {"$cond": [live, 1, 0]}}
    # records without measured usage have `None` (missing in earlier ones)
    sums[MEASURED_TASKS] = {
        "$sum": {"$cond": [{"$ifNull": [f"${FIELD}", False]}, 1, 0]}
    }
    sums[MEASURED_CPU_TASKS] = {
        "$sum": {"$cond": [{"$isNumber": f"${CPU_FIELD}"}, 1, 0]}
    }
    sums[CPU_FIELD] = {"$sum": f"${CPU_FIELD}"}
    for field in SUMMED:
        sums[field] = {"$sum": f"${field}"}
    sums.update(transfer_sums())
    return sums


def finished_range(
    since: datetime | None = None, until: datetime | None = None
) -> dict[str, Any]:
    """Get the filter of the records of tasks that finished in a time range.

    Args:
        since: Only tasks that finished at or after this time (cf.
            `finished_at` of the records).
        until: Only tasks that finished before this time.

    Returns:
        The filter on `finished_at`; empty if neither time is set.
    """
    finished: dict[str, datetime] = {}
    if since is not None:
        finished["$gte"] = since
    if until is not None:
        finished["$lt"] = until
    return {"finished_at": finished} if finished else {}


def usage_totals(
    usage: Collection[dict[str, Any]],
    user_id: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    acting_for: str | None = None,
    group_by: str = "user_id",
) -> list[dict[str, Any]]:
    """Get the totals of the resources that tasks used, per owner.

    Args:
        usage: Database collection of the records (cf.
            :py:func:`pro_tes.accounting.record_usage`).
        user_id: Only the tasks of this user (owner); all users if `None`.
        since: Only tasks that finished at or after this time (cf.
            `finished_at` of the records).
        until: Only tasks that finished before this time.
        acting_for: Only the tasks that service clients ran for this user
            (`acting_for` of the records); all tasks if `None`.
        group_by: Totals per owner (`user_id`, the default), or per owner and
            the user that a service client ran the tasks for (`acting_for`).

    Returns:
        Per user (`user_id`; `None` for tasks without owner), or per user
        and named user (`user_id`, `acting_for`; `None` for tasks run for no
        one, also those recorded by earlier versions), in that order: the
        number of tasks (`tasks`), of those whose run time is unknown
        (`untimed_tasks`), and the sums of their run times (`wall_seconds`)
        and resource-seconds, and of the estimates of their energy
        (`energy_kwh`) and emissions (`g_co2e`), with the numbers of tasks
        with such estimates (`energy_tasks`, `g_co2e_tasks`) and of those
        whose estimate of emissions used a live carbon intensity
        (`g_co2e_live_tasks`); sums too
        large for a float are the largest float (byte sums too). Also the
        number of tasks with an estimate of moved input data
        (`transfer_tasks`) and the sums of their `sized_inputs`,
        `unsized_inputs`, `input_bytes` and `located_input_bytes`, and the
        number of those whose site is known (`transfer_site_tasks`) and the
        sums of their `local_input_bytes` and `cross_site_input_bytes` (cf.
        :py:mod:`pro_tes.accounting.transfer`); all 0 without estimates.
        Also the number of tasks with measured usage (`measured_tasks`),
        of those with checked CPU time (`measured_cpu_tasks`), and the sum
        of that time (`measured_cpu_seconds`; reported by the tasks, not
        verified, cf. :py:mod:`pro_tes.accounting.measured`).

    Raises:
        ValueError: `group_by` is no grouping of :py:data:`GROUPINGS`.
    """
    if group_by not in GROUPINGS:
        raise ValueError(f"Unknown `group_by`: {group_by!r}")
    fields = GROUPINGS[group_by]
    match: dict[str, Any] = finished_range(since, until)
    if user_id is not None:
        match["user_id"] = user_id
    if acting_for is not None:
        match["acting_for"] = acting_for
    group: dict[str, Any] = {
        # missing fields (e.g., `acting_for` of records of earlier versions)
        # count as `None`, rather than as groups of their own
        "_id": {field: {"$ifNull": [f"${field}", None]} for field in fields},
        **_sums(),
    }
    sort = {f"_id.{field}": 1 for field in fields}
    totals = usage.aggregate([{"$match": match}, {"$group": group}, {"$sort": sort}])
    report = []
    for total in totals:
        key = total.pop("_id")
        # sums of finite records may still overflow
        report.append({**key, **{k: _cap(v) for k, v in total.items()}})
    return report


def own_usage_totals(
    usage: Collection[dict[str, Any]],
    owner: str,
    since: datetime | None = None,
    until: datetime | None = None,
    group_by: str = "user_id",
    include_owned: bool = True,
    include_acted_for: bool = True,
) -> list[dict[str, Any]]:
    """Get the totals of the resources that the tasks of a caller used.

    The tasks that the caller owns, and the tasks that service clients ran
    for the caller (`acting_for`), which the clients own; no totals of
    anyone else.

    Args:
        usage: Database collection of the records (cf.
            :py:func:`pro_tes.accounting.record_usage`).
        owner: The caller, as owners are stored (`user_id`, cf.
            :py:func:`pro_tes.ga4gh.tes.ownership.get_owner`); users that
            service clients ran tasks for are stored in the same form.
        since: Only tasks that finished at or after this time.
        until: Only tasks that finished before this time.
        group_by: Totals of the caller's own tasks in one row (`user_id`,
            the default), or per user that the caller, as a service client,
            ran them for (`acting_for`).
        include_owned: Whether to include the totals of the caller's own
            tasks.
        include_acted_for: Whether to include the totals of the tasks that
            service clients ran for the caller.

    Returns:
        The totals of the caller's own tasks (cf. :py:func:`usage_totals`),
        then those of the tasks that service clients ran for the caller,
        per service client (`user_id`) and with `acting_for`, in the order
        of the clients.

    Raises:
        ValueError: `group_by` is no grouping of :py:data:`GROUPINGS`.
    """
    if group_by not in GROUPINGS:
        raise ValueError(f"Unknown `group_by`: {group_by!r}")
    totals: list[dict[str, Any]] = []
    if include_owned:
        totals += usage_totals(
            usage, user_id=owner, since=since, until=until, group_by=group_by
        )
    if include_acted_for:
        totals += [
            total
            for total in usage_totals(
                usage,
                since=since,
                until=until,
                acting_for=owner,
                group_by="acting_for",
            )
            # counted with the caller's own tasks already
            if total["user_id"] != owner
        ]
    return totals


def _time(value: Any) -> str | None:
    """Get a time of a record as date-time of RFC 3339, in UTC.

    Args:
        value: The time, as stored (in UTC, without time zone as PyMongo
            reads it by default).

    Returns:
        The date-time, to the microsecond if it has any (e.g.,
        `2026-11-01T10:00:00Z`); `None` if it is no time.
    """
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is not None:
        value = value.astimezone(UTC)
    return value.replace(tzinfo=None).isoformat() + "Z"


def task_usage(
    usage: Collection[dict[str, Any]], task_id: str
) -> dict[str, Any] | None:
    """Get the record of the resources that a task used, for its owner.

    Only the owner of the task may get it (enforced by the policies, as for
    the provenance of the task).

    Args:
        usage: Database collection of the records (cf.
            :py:func:`pro_tes.accounting.record_usage`).
        task_id: Identifier of the task.

    Returns:
        The fields of :py:data:`TASK_FIELDS` of the record (missing ones,
        e.g., `footprint` of records of earlier versions, as `None`), with
        times as date-time of RFC 3339, and the notes of plugins
        (`plugin_notes`, cf. :py:func:`pro_tes.accounting.notes.served_notes`);
        `None` if the task has no record.
    """
    record = usage.find_one({"_id": task_id})
    if record is None:
        return None
    served = {field: record.get(field) for field in TASK_FIELDS}
    for field in TIME_FIELDS:
        served[field] = _time(served[field])
    served[NOTES_FIELD] = served_notes(record)
    return served
