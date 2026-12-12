"""Estimates of the input data that tasks moved between sites.

The distance routing plugin (`tes.routing.distance` of foca-plugins, with
`measure_input_bytes`) records, as annotations of its call in the
provenance of each task it routes, the sizes of the task's inputs as their
servers report them: the numbers of input URLs with and without a size
(`sized_inputs`, `unsized_inputs`), the bytes of those with a size
(`input_bytes`), of those whose host it located (`located_input_bytes`),
and, for each candidate backend in the order it returned (the route's
`candidates_out`, at most the first 16), the bytes of the located inputs
near that candidate's site (`local_input_bytes`, `null` for candidates
without location).

The route only orders the candidates; the backend that ran the task is the
one that accepted it when forwarding (the `attempts` of the provenance).
From both, :py:func:`input_transfer_estimate` estimates, per task:

- `cross_site_input_bytes`: the bytes of the located inputs that are not
  near the backend that ran the task, which had to move between sites;
- `local_input_bytes`: the bytes of the located inputs near that backend;
- `unlocated_input_bytes`: the bytes of the inputs with a size whose host
  was not located (it is unknown whether they moved);
- the numbers of input URLs with and without a size, and the bytes of the
  inputs with a size in total and of the located ones.

These are estimates: sizes are what the servers of the inputs say, "near"
is within the plugin's `local_distance_km` of locations from a GeoIP
database (to a city, at best), and inputs without a size are only counted.
The bytes near the backend that ran the task are unknown (`None`, as are
the cross-site bytes) if it is no candidate the plugin listed (e.g., ranked
17th or later, or the client's backend selection changed the order), has
no location, or if a later step of the route phase may have changed the
order. Tasks that the plugin didn't measure (other pipelines, measurement
off, the plugin didn't apply) have no estimate (`None`), not zeros.

The estimate holds counts and bytes only: no hosts, URLs, locations or
backends.
"""

from collections.abc import Mapping, Sequence
from typing import Any

# Largest number that annotations hold exactly (I-JSON), which the plugin
# caps its sums at
MAX_BYTES = 2**53 - 1

# Phase of the pipeline whose annotations hold the sizes of the inputs, and
# the outcome of calls that returned an order
ROUTE_PHASE = "route"
OK = "ok"

# Outcome of the forwarding attempt that the backend accepted
ACCEPTED = "accepted"

# Annotations of the plugin with counts and bytes (all required)
COUNTS = ("sized_inputs", "unsized_inputs", "input_bytes", "located_input_bytes")
# Annotation of the plugin with the bytes near each candidate
LOCAL = "local_input_bytes"

# Fields of the estimate of a task, as stored in its usage record
FIELDS = (
    *COUNTS,
    "unlocated_input_bytes",
    "local_input_bytes",
    "cross_site_input_bytes",
)

# Fields of the provenance of a task that the estimate needs (for the
# projection of the stored task)
PROVENANCE_FIELDS = (
    "provenance.executions",
    "provenance.route.candidates_out",
    "provenance.selection",
    "provenance.attempts",
)


def _count(value: Any) -> int | None:
    """Get a count or a number of bytes of an annotation.

    Args:
        value: The value, as recorded.

    Returns:
        The value if it is an integer from 0 to :py:data:`MAX_BYTES`; else
        `None`.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= MAX_BYTES else None


def _route_annotations(provenance: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Get the annotations of the call that ordered the candidates last.

    The candidates of the route (`route.candidates_out`) are in the order
    of the last call of the route phase that returned an order (outcome
    `ok`); calls that didn't (e.g., `not_applicable`) leave it unchanged.

    Args:
        provenance: Provenance of the task.

    Returns:
        The annotations of that call; `None` if there is none, or it has
        no annotations (e.g., they were dropped from a large record).
    """
    executions = provenance.get("executions")
    if not isinstance(executions, Sequence) or isinstance(executions, str):
        return None
    calls = [
        execution
        for execution in executions
        if isinstance(execution, Mapping)
        and execution.get("phase") == ROUTE_PHASE
        and execution.get("outcome") == OK
    ]
    if not calls:
        return None
    annotations = calls[-1].get("annotations")
    return annotations if isinstance(annotations, Mapping) else None


def _backend_position(provenance: Mapping[str, Any]) -> int | None:
    """Get the position of the backend that ran a task among the candidates.

    Args:
        provenance: Provenance of the task.

    Returns:
        The position (from 0) of the backend of the last accepted attempt in
        the route's `candidates_out`; `None` if no attempt was accepted, the
        backend is no candidate, or the client's backend selection may
        have changed the order after the route phase (`selection`).
    """
    if provenance.get("selection") is not None:
        return None
    route = provenance.get("route")
    candidates = route.get("candidates_out") if isinstance(route, Mapping) else None
    attempts = provenance.get("attempts")
    if not isinstance(candidates, list) or not isinstance(attempts, list):
        return None
    accepted = [
        attempt.get("backend")
        for attempt in attempts
        if isinstance(attempt, Mapping) and attempt.get("outcome") == ACCEPTED
    ]
    if not accepted or accepted[-1] not in candidates:
        return None
    return candidates.index(accepted[-1])


def input_transfer_estimate(provenance: Any) -> dict[str, int | None] | None:
    """Estimate the input data that a task moved between sites.

    Cf. the module's description.

    Args:
        provenance: Provenance of the task, as stored with it (cf.
            :py:class:`foca.plugins.ProvenanceStore`).

    Returns:
        The numbers of input URLs with and without a size (`sized_inputs`,
        `unsized_inputs`), and the bytes of the inputs with a size
        (`input_bytes`), of the located ones (`located_input_bytes`), of
        those without location (`unlocated_input_bytes`), of the located
        ones near the backend that ran the task (`local_input_bytes`) and
        not near it (`cross_site_input_bytes`), the last two `None` if
        unknown; `None` if the inputs were not measured, or the annotations
        are invalid (e.g., more located bytes than bytes).
    """
    if not isinstance(provenance, Mapping):
        return None
    annotations = _route_annotations(provenance)
    if annotations is None:
        return None
    counts = {name: _count(annotations.get(name)) for name in COUNTS}
    total, located = counts["input_bytes"], counts["located_input_bytes"]
    local_list = annotations.get(LOCAL)
    if (
        any(value is None for value in counts.values())
        or total is None
        or located is None
        or located > total
        or not isinstance(local_list, list)
    ):
        return None
    local: int | None = None
    position = _backend_position(provenance)
    if position is not None and position < len(local_list):
        local = _count(local_list[position])
        if local is not None and local > located:
            local = None
    return {
        **counts,
        "unlocated_input_bytes": total - located,
        "local_input_bytes": local,
        "cross_site_input_bytes": None if local is None else located - local,
    }


# Field of the usage records with the estimate, and of totals with its sums
ESTIMATE = "input_transfer_estimate"

# Prefix of the fields of the sums in `$group` stages (which can't nest)
_PREFIX = f"{ESTIMATE}__"


def transfer_sums() -> dict[str, Any]:
    """Get the accumulators of the sums of estimates, for a `$group` stage.

    Returns:
        The number of tasks with an estimate (`tasks`), of those where the
        bytes near the backend that ran them are known (`site_tasks`), and
        the sums of the fields of :py:data:`FIELDS` (records without
        estimate, or with `None`, count 0), under prefixed names (cf.
        :py:func:`nest_transfer_sums`).
    """
    sums: dict[str, Any] = {
        f"{_PREFIX}tasks": {
            "$sum": {"$cond": [{"$isNumber": f"${ESTIMATE}.input_bytes"}, 1, 0]}
        },
        f"{_PREFIX}site_tasks": {
            "$sum": {"$cond": [{"$isNumber": f"${ESTIMATE}.local_input_bytes"}, 1, 0]}
        },
    }
    for field in FIELDS:
        sums[f"{_PREFIX}{field}"] = {"$sum": f"${ESTIMATE}.{field}"}
    return sums


def nest_transfer_sums(
    total: dict[str, Any], min_tasks: int | None = None
) -> dict[str, Any]:
    """Move the sums of estimates of totals into an object of their own.

    Args:
        total: Totals, with the sums of :py:func:`transfer_sums`, which are
            removed.
        min_tasks: For anonymous totals, the minimum number of tasks with
            an estimate whose sums are given; sums over fewer are withheld,
            as they could tell what single tasks moved. `None` for totals
            of a caller's own tasks.

    Returns:
        The totals, with the sums under :py:data:`ESTIMATE`: the number of
        tasks with an estimate (`tasks`), of those where the bytes near the
        backend that ran them are unknown (`unknown_site_tasks`), and the
        sums of :py:data:`FIELDS` (`local_input_bytes` and
        `cross_site_input_bytes` over the tasks where they are known); for
        anonymous totals, with `withheld`, and only it if withheld. Without
        tasks with an estimate, no sums (not zeros).
    """
    sums = {
        name.removeprefix(_PREFIX): total.pop(name)
        for name in list(total)
        if name.startswith(_PREFIX)
    }
    tasks = sums.pop("tasks", 0)
    site_tasks = sums.pop("site_tasks", 0)
    if not tasks:
        return total
    if min_tasks is not None and tasks < min_tasks:
        total[ESTIMATE] = {"withheld": True}
        return total
    total[ESTIMATE] = {
        **({} if min_tasks is None else {"withheld": False}),
        "tasks": tasks,
        "unknown_site_tasks": tasks - site_tasks,
        **sums,
    }
    return total
