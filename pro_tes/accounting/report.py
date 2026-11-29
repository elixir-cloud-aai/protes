"""Totals of the resources that tasks used, per user."""

from datetime import datetime
import math
import sys
from typing import Any

from pymongo.collection import Collection

from pro_tes.accounting.record import RESOURCES

# Fields of the records that are summed up per user
SUMMED = ("wall_seconds", *RESOURCES.values())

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
    """Get the totals of the resources that tasks used, per user.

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
        and resource-seconds; sums too large for a float are the largest
        float.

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
        "tasks": {"$sum": 1},
        "untimed_tasks": {"$sum": {"$cond": ["$timed", 0, 1]}},
    }
    for field in SUMMED:
        group[field] = {"$sum": f"${field}"}
    sort = {f"_id.{field}": 1 for field in fields}
    totals = usage.aggregate([{"$match": match}, {"$group": group}, {"$sort": sort}])
    report = []
    for total in totals:
        key = total.pop("_id")
        # sums of finite records may still overflow
        report.append({**key, **{k: _cap(v) for k, v in total.items()}})
    return report
