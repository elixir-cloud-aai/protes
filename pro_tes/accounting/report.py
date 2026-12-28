"""Totals of the resources that tasks used: per owner, or anonymous.

And the record of a single task, for its owner.
"""

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
import math
import sys
from types import MappingProxyType
from typing import Any

from foca_plugins.generic.routing.carbon.live import PROVIDERS
from pymongo.collection import Collection

from pro_tes.accounting.measured import CPU_FIELD, FIELD
from pro_tes.accounting.notes import NOTES_FIELD, served_notes
from pro_tes.accounting.record import RESOURCES
from pro_tes.accounting.transfer import (
    ESTIMATE,
    SITE_FIELDS,
    TRANSFER_SITE_TASKS,
    TRANSFER_SUMMED,
    TRANSFER_TASKS,
    transfer_sums,
)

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

# Fields of anonymous totals that are withheld (`None`) if the number of
# tasks in the field of the key is below the minimum of
# :py:func:`aggregate_totals`, as they cover a subset of the tasks: the sums
# of the estimates of energy and emissions (cf. :py:data:`ESTIMATED`) and
# of moved input data (cf. :py:mod:`pro_tes.accounting.transfer`), and the
# number of live estimates (cf. :py:data:`LIVE_TASKS`), the one count that
# is withheld
WITHHELD_BELOW: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        **{count: (field,) for field, count in ESTIMATED.items()},
        **TRANSFER_SUMMED,
        # the count of live estimates itself (cf. :py:data:`LIVE_TASKS`)
        LIVE_TASKS: (LIVE_TASKS,),
        # the checked CPU time of measured usage
        MEASURED_CPU_TASKS: (CPU_FIELD,),
    }
)

# Fields of anonymous totals over a subset of tasks that are withheld if the
# rest of a larger set has fewer tasks than the minimum (but some), by the
# fields of the numbers of tasks of the set and of the subset: the sums over
# the set minus those over the subset would tell what those few tasks did
# (e.g., `input_bytes` minus the site sums give the bytes of the tasks whose
# site is unknown; `energy_kwh` minus `g_co2e` over the carbon intensity
# gives the energy of the tasks without emissions, which are a subset of
# those with energy, cf. :py:func:`pro_tes.accounting.footprint.estimate`)
WITHHELD_COMPLEMENTS: Mapping[tuple[str, str], tuple[str, ...]] = MappingProxyType(
    {
        (TRANSFER_TASKS, TRANSFER_SITE_TASKS): SITE_FIELDS,
        (ESTIMATED["energy_kwh"], ESTIMATED["g_co2e"]): ("g_co2e",),
        # the count of live estimates would tell the few static ones
        ("g_co2e_tasks", LIVE_TASKS): (LIVE_TASKS,),
    }
)

# Sums of the estimates of energy and emissions
ESTIMATES = tuple(ESTIMATED)


def _known(field: str) -> dict[str, Any]:
    """Get the expression of a number of a record, 0 if unknown.

    Args:
        field: Path of the field.

    Returns:
        The expression.
    """
    return {"$ifNull": [f"${field}", 0]}


def _without(field: str, estimate: str) -> dict[str, Any]:
    """Get the expression of a number of a record that lacks an estimate.

    Args:
        field: Path of the field with the number.
        estimate: Path of the field with the estimate.

    Returns:
        The expression; 0 if the record has the estimate.
    """
    return {"$cond": [{"$isNumber": f"${estimate}"}, 0, _known(field)]}


def _or_zero(*fields: str) -> dict[str, Any]:
    """Get the expression of the product of numbers of a record.

    Args:
        *fields: Paths of the numbers, with `$`.

    Returns:
        The expression; 0 if any of the numbers is unknown.
    """
    return {"$ifNull": [{"$multiply": list(fields)}, 0]}


_INPUT, _LOCATED, _LOCAL, _CROSS_SITE = (
    _known(f"{ESTIMATE}.{field}")
    for field in ("input_bytes", "located_input_bytes", *SITE_FIELDS)
)

# What single tasks add to a sum of anonymous totals, or to the difference of
# two of them (never negative; differences that known values give, or that the
# most common request, one CPU core, does), with the fields that are withheld
# if only a few tasks (fewer than the minimum, but some) add more than 0: the
# numbers of tasks in the totals count the others, too (e.g., tasks without run time
# or without sized inputs), so they don't show it. The site sums are always
# withheld together, as `input_bytes` minus one gives the other
SHARES: tuple[tuple[dict[str, Any], tuple[str, ...]], ...] = (
    (_known("wall_seconds"), ("wall_seconds",)),
    # the estimates, too: at known power values, the energy (or emissions)
    # minus that of the one resource gives the other, if withheld
    (_known("cpu_core_seconds"), ("cpu_core_seconds", *ESTIMATES)),
    (_known("ram_gb_seconds"), ("ram_gb_seconds", *ESTIMATES)),
    (_known("disk_gb_seconds"), ("disk_gb_seconds",)),
    *((_known(field), (field,)) for field in ESTIMATES),
    # the resource-seconds minus the run time, if most tasks have one CPU core
    (
        {"$abs": {"$subtract": [_known("cpu_core_seconds"), _known("wall_seconds")]}},
        ("wall_seconds",),
    ),
    (_known(CPU_FIELD), (CPU_FIELD,)),
    *(
        (_known(f"{ESTIMATE}.{field}"), (field,))
        for field in TRANSFER_SUMMED[TRANSFER_TASKS]
    ),
    (_LOCAL, SITE_FIELDS),
    (_CROSS_SITE, SITE_FIELDS),
    # the resources of tasks without an estimate: the resource-seconds minus
    # those that the energy (at known power values) stands for
    (_without("wall_seconds", "energy_kwh"), ESTIMATES),
    # the energy of tasks without emissions
    (_without("energy_kwh", "g_co2e"), ("g_co2e",)),
    # the bytes of inputs that were not located
    ({"$subtract": [_INPUT, _LOCATED]}, ("located_input_bytes",)),
    # the bytes that moved, those located that moved, those that didn't, and
    # those of tasks whose site is unknown (with all of theirs in each)
    ({"$subtract": [_INPUT, _LOCAL]}, SITE_FIELDS),
    ({"$subtract": [_LOCATED, _LOCAL]}, SITE_FIELDS),
    ({"$subtract": [_INPUT, _CROSS_SITE]}, SITE_FIELDS),
    ({"$subtract": [_INPUT, {"$add": [_LOCAL, _CROSS_SITE]}]}, SITE_FIELDS),
)

_CORE, _GB, _PUE, _INTENSITY = (
    f"$footprint.parameters.{name}"
    for name in ("power_per_core", "power_per_gb", "pue", "carbon_intensity")
)

# What tasks add to the energy and to the emissions per core-second and per
# GB-second of RAM, at the values that their estimates used (cf.
# :py:class:`pro_tes.accounting.footprint.FootprintParameters`)
_CORE_ENERGY, _RAM_ENERGY = _or_zero(_CORE, _PUE), _or_zero(_GB, _PUE)
_CORE_EMISSIONS = _or_zero(_CORE, _PUE, _INTENSITY)
_RAM_EMISSIONS = _or_zero(_GB, _PUE, _INTENSITY)

# Sets of tasks: with an estimate and run time, with energy, with
# core-seconds, and with GB-seconds of RAM
_ESTIMATED = {"$and": [{"$gt": ["$wall_seconds", 0]}, {"$isNumber": "$energy_kwh"}]}
_WITH_ENERGY = {"$gt": [_known("energy_kwh"), 0]}
_WITH_CORES = {"$gt": [_known("cpu_core_seconds"), 0]}
_WITH_RAM = {"$gt": [_known("ram_gb_seconds"), 0]}

# Groups of tasks with the same values that admins, who know the values of the
# TES instances, can cancel out: the sums are linear equations for the
# resource-seconds of the groups, so the energy minus the resource-seconds
# times the values of one group is about the other tasks only, and the
# emissions cancel out a second group. Per rule: the condition for the tasks
# compared (the only definition of the set, so that the groups and the number
# of all tasks are of the same one), the values that define the groups, the
# number of groups that cancel out, and the fields that are withheld if only a
# few tasks are left without that many of the largest groups. Tasks without
# estimate add 0 to the estimates, as an unknown intensity does. The values
# for RAM don't matter for tasks without RAM, and can be proportional to those
# for CPU cores, so groups with and without them are compared. Values that
# differ but are in an exact linear relation are not covered
LEFT: Mapping[str, tuple[dict[str, Any], dict[str, Any], int, tuple[str, ...]]] = (
    MappingProxyType(
        {
            # the emissions, too: they may tell the energy
            "energy": (
                _ESTIMATED,
                {"core": _CORE_ENERGY, "ram": _RAM_ENERGY},
                1,
                ESTIMATES,
            ),
            "emissions": (
                _ESTIMATED,
                {"core": _CORE_EMISSIONS, "ram": _RAM_EMISSIONS},
                1,
                ("g_co2e",),
            ),
            "intensity": (
                _WITH_ENERGY,
                {"value": _or_zero(_INTENSITY)},
                1,
                ("g_co2e",),
            ),
            "core_energy": (_WITH_CORES, {"core": _CORE_ENERGY}, 1, ESTIMATES),
            "core_emissions": (_WITH_CORES, {"core": _CORE_EMISSIONS}, 1, ("g_co2e",)),
            "core_values": (
                _WITH_CORES,
                {"energy": _CORE_ENERGY, "emissions": _CORE_EMISSIONS},
                2,
                ("g_co2e",),
            ),
            "ram_energy": (_WITH_RAM, {"ram": _RAM_ENERGY}, 1, ESTIMATES),
            "ram_emissions": (_WITH_RAM, {"ram": _RAM_EMISSIONS}, 1, ("g_co2e",)),
            "ram_values": (
                _WITH_RAM,
                {"energy": _RAM_ENERGY, "emissions": _RAM_EMISSIONS},
                2,
                ("g_co2e",),
            ),
            "all_values": (
                _WITH_CORES,
                {
                    "core_energy": _CORE_ENERGY,
                    "ram_energy": _RAM_ENERGY,
                    "core_emissions": _CORE_EMISSIONS,
                    "ram_emissions": _RAM_EMISSIONS,
                },
                2,
                ("g_co2e",),
            ),
        }
    )
)

# Number of the latest records that the rules of `LEFT` are checked with first
LATEST = 1000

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


def _tasks_left(
    usage: Collection[dict[str, Any]],
    stages: list[dict[str, Any]],
    rules: Iterable[str],
    sums: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, int]]:
    """Get totals, and the numbers of tasks left without the largest groups.

    Args:
        usage: Database collection of the records.
        stages: Stages of the pipeline that select the records.
        rules: Names of the rules to check (cf. :py:data:`LEFT`).
        sums: Accumulators of the totals, for a `$group` stage.

    Returns:
        The totals (empty without records), and the number of tasks left by
        the name of the rule; all of the same records, as of one pipeline.
    """
    counts = {
        f"with_{name}": {"$sum": {"$cond": [LEFT[name][0], 1, 0]}} for name in rules
    }
    facets: dict[str, Any] = {"total": [{"$group": {"_id": None, **sums, **counts}}]}
    for name in rules:
        tasks, values, cancelled, _ = LEFT[name]
        # the numbers of tasks of the largest groups
        facets[name] = [
            {"$match": {"$expr": tasks}},
            {"$group": {"_id": values, "tasks": {"$sum": 1}}},
            {"$sort": {"tasks": -1}},
            {"$limit": cancelled},
        ]
    # on disk if there are too many groups for the memory (the default of
    # MongoDB, unless its configuration changes it)
    (result,) = usage.aggregate([*stages, {"$facet": facets}], allowDiskUse=True)
    total = result["total"][0] if result["total"] else {}
    return total, {
        name: total.get(f"with_{name}", 0)
        - sum(group["tasks"] for group in result[name])
        for name in rules
    }


def aggregate_totals(
    usage: Collection[dict[str, Any]],
    min_tasks: int,
    since: datetime | None = None,
    until: datetime | None = None,
) -> dict[str, Any]:
    """Get anonymous totals of the resources that all tasks used.

    Totals over few tasks can tell what single users did (e.g., in a narrow
    time range with one user's tasks), so they are withheld below a minimum
    number of tasks. The minimum counts tasks, not users, and doesn't
    prevent comparing the totals of overlapping time ranges (differencing).

    Args:
        usage: Database collection of the records (cf.
            :py:func:`pro_tes.accounting.record_usage`).
        min_tasks: The minimum number of tasks of totals that are given
            (cf. `custom.accounting.min_aggregate_tasks`).
        since: Only tasks that finished at or after this time.
        until: Only tasks that finished before this time.

    Returns:
        Whether the totals are withheld (`withheld`), as they cover fewer
        tasks than `min_tasks`; if not, the number of tasks (`tasks`), of
        those whose run time is unknown (`untimed_tasks`), and the sums of
        their run times (`wall_seconds`) and resource-seconds and estimates,
        as in :py:func:`usage_totals`, without user identifiers; sums over a
        subset of the tasks (e.g., the estimates of energy and emissions, or
        of moved input data) are `None` if it has fewer than `min_tasks`
        tasks (cf. :py:func:`withhold_below`), and so are sums that would
        tell, alone or by their difference to another sum, what between 1
        and `min_tasks - 1` tasks did (cf. :py:data:`SHARES` and
        :py:data:`LEFT`).
    """
    sums = _sums()
    # numbers of tasks that add to a sum or difference, by index in `SHARES`
    shares = {
        f"share_{index}": {"$sum": {"$cond": [{"$gt": [share, 0]}, 1, 0]}}
        for index, (share, _) in enumerate(SHARES)
    }
    match = {"$match": finished_range(since, until)}
    # the tasks left of some of the records are never more than those of all:
    # rules that enough tasks of the latest ones pass need no grouping of all,
    # which is slow with many values (e.g., of live carbon intensities)
    latest: list[dict[str, Any]] = [
        match,
        {"$sort": {"finished_at": -1}},
        {"$limit": LATEST},
    ]
    _, left = _tasks_left(usage, latest, LEFT, {})
    rules = [name for name, tasks in left.items() if tasks < min_tasks]
    total, left = _tasks_left(usage, [match], rules, {**sums, **shares})
    if total.get("tasks", 0) < min_tasks:
        return {"withheld": True}
    few = [
        (total[f"share_{index}"], fields) for index, (_, fields) in enumerate(SHARES)
    ]
    few += [(tasks, LEFT[name][3]) for name, tasks in left.items()]
    withheld = {
        field for tasks, fields in few if 0 < tasks < min_tasks for field in fields
    }
    given = withhold_below(
        {"withheld": False, **{name: _cap(total[name]) for name in sums}}, min_tasks
    )
    return {name: None if name in withheld else given[name] for name in given}


def withhold_below(
    total: Mapping[str, Any],
    min_tasks: int,
    subsets: Mapping[str, tuple[str, ...]] = WITHHELD_BELOW,
    complements: Mapping[tuple[str, str], tuple[str, ...]] = WITHHELD_COMPLEMENTS,
) -> dict[str, Any]:
    """Withhold the sums of anonymous totals over too few tasks of a subset.

    Sums over a subset of the tasks (e.g., those with an estimate) could
    tell what single tasks did, also when the totals cover enough tasks; so
    could the difference between the sums over a set and over a subset of
    it, if few tasks of the set are not in the subset.

    Args:
        total: Anonymous totals.
        min_tasks: The minimum number of tasks of sums that are given.
        subsets: Fields of the sums, by the field of the number of tasks of
            their subset (cf. :py:data:`WITHHELD_BELOW`).
        complements: Fields of the sums over a subset, by the fields of the
            numbers of tasks of the set and of the subset (cf.
            :py:data:`WITHHELD_COMPLEMENTS`).

    Returns:
        A copy of the totals, with the sums of subsets of fewer than
        `min_tasks` tasks, and those of subsets whose set has between 1 and
        `min_tasks - 1` tasks more, as `None`; the numbers of tasks are
        kept, unless they are fields of `subsets` or `complements`
        themselves (e.g., `g_co2e_live_tasks`).
    """
    withheld = {
        field
        for count, fields in subsets.items()
        if total.get(count, 0) < min_tasks
        for field in fields
    }
    withheld.update(
        field
        for (whole, part), fields in complements.items()
        if 0 < total.get(whole, 0) - total.get(part, 0) < min_tasks
        for field in fields
    )
    return {key: None if key in withheld else value for key, value in total.items()}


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
