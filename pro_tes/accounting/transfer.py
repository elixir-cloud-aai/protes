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
From both, :py:func:`input_transfer_estimate` estimates, per task, as the
plugin's README defines it ("Input bytes per location"):

- `local_input_bytes`: the bytes of the located inputs near the backend
  that ran the task;
- `cross_site_input_bytes`: the bytes that had to move to that backend:
  those of the located inputs not near it, plus those of the inputs with a
  size whose host was not located (`input_bytes - local_input_bytes`);
- the numbers of input URLs with and without a size, and the bytes of the
  inputs with a size in total and of the located ones.

These are estimates: sizes are what the servers of the inputs say (which
clients choose, so they can be inflated), "near" is within the plugin's
`local_distance_km` of locations from a GeoIP database (to a city, at best),
and inputs without a size are only counted. The site of the task is unknown
(`local_input_bytes` and `cross_site_input_bytes` are `None`) if:

- no input has a size;
- the backend that ran it is no candidate the plugin listed (e.g., ranked
  17th or later) or has no location;
- a later call of the route phase ordered the backends again;
- the route has fewer candidates than the plugin listed, so that their
  positions differ;
- the client chose backends, which may change the order after routing.

Tasks that the plugin didn't measure (other pipelines, measurement off, the
plugin didn't apply) have no estimate (`None`), not zeros.

The estimate holds counts and bytes only: no hosts, URLs, locations or
backends.
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

# Largest number that annotations hold exactly (I-JSON), which the plugin
# caps its sums at
MAX_BYTES = 2**53 - 1

# Identifier of the plugin whose annotations hold the sizes of the inputs
PLUGIN_ID = "tes.routing.distance"

# Phase of the pipeline of the plugin, and the outcome of calls that
# returned an order
ROUTE_PHASE = "route"
OK = "ok"

# Outcome of the forwarding attempt that the backend accepted
ACCEPTED = "accepted"

# Annotations of the plugin with counts and bytes (all required)
COUNTS = ("sized_inputs", "unsized_inputs", "input_bytes", "located_input_bytes")
# Annotation of the plugin with the bytes near each candidate
LOCAL = "local_input_bytes"
# Fields of the estimate that are known only where the site is
SITE_FIELDS = (LOCAL, "cross_site_input_bytes")

# Field of the usage records with the estimate
ESTIMATE = "input_transfer_estimate"

# Fields of the provenance of a task that the estimate needs (for the
# projection of the stored task)
PROVENANCE_FIELDS = (
    "provenance.executions",
    "provenance.route.candidates_out",
    "provenance.selection",
    "provenance.attempts",
)

# Fields of totals with the number of tasks with an estimate and of those
# whose site is known, and the fields of the estimates summed over them
TRANSFER_TASKS = "transfer_tasks"
TRANSFER_SITE_TASKS = "transfer_site_tasks"
TRANSFER_SUMMED: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        TRANSFER_TASKS: COUNTS,
        TRANSFER_SITE_TASKS: SITE_FIELDS,
    }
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


def _measured_call(provenance: Mapping[str, Any]) -> tuple[Mapping[str, Any], bool]:
    """Get the annotations of the plugin's last call that ordered the candidates.

    Args:
        provenance: Provenance of the task.

    Returns:
        The annotations of the last call of :py:data:`PLUGIN_ID` in the
        route phase that returned an order (outcome `ok`; empty if there is
        none, or it has none, e.g., they were dropped from a large record),
        and whether a later call of the route phase returned an order, which
        may have changed it.
    """
    executions = provenance.get("executions")
    calls = [
        execution
        for execution in (executions if isinstance(executions, list) else [])
        if isinstance(execution, Mapping)
        and execution.get("phase") == ROUTE_PHASE
        and execution.get("outcome") == OK
    ]
    for index in range(len(calls) - 1, -1, -1):
        if calls[index].get("plugin_id") == PLUGIN_ID:
            annotations = calls[index].get("annotations")
            if not isinstance(annotations, Mapping):
                annotations = {}
            return annotations, index < len(calls) - 1
    return {}, False


def _backend_position(provenance: Mapping[str, Any], listed: int) -> int | None:
    """Get the position of the backend that ran a task among the candidates.

    Args:
        provenance: Provenance of the task.
        listed: Number of candidates that the plugin listed.

    Returns:
        The position (from 0) of the backend of the last accepted attempt in
        the route's `candidates_out`; `None` if no attempt was accepted, the
        backend is no candidate, the route has fewer candidates than
        `listed` (it isn't the one that the plugin returned), or the client's
        backend selection may have changed the order after the route phase
        (`selection`).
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
    if not accepted or accepted[-1] not in candidates or len(candidates) < listed:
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
        the located ones near the backend that ran the task
        (`local_input_bytes`) and of those that moved to it
        (`cross_site_input_bytes`), the last two `None` if the site is
        unknown; `None` if the inputs were not measured, or the annotations
        are invalid (e.g., more located bytes than bytes).
    """
    if not isinstance(provenance, Mapping):
        return None
    annotations, reordered = _measured_call(provenance)
    sized, unsized, total, located = (_count(annotations.get(name)) for name in COUNTS)
    local_list = annotations.get(LOCAL)
    if (
        sized is None
        or unsized is None
        or total is None
        or located is None
        or located > total
        or not isinstance(local_list, list)
    ):
        return None
    local: int | None = None
    position = None if reordered else _backend_position(provenance, len(local_list))
    # without sizes, the bytes near the backend say nothing about the site
    if sized and position is not None and position < len(local_list):
        local = _count(local_list[position])
        if local is not None and local > located:
            local = None
    return {
        "sized_inputs": sized,
        "unsized_inputs": unsized,
        "input_bytes": total,
        "located_input_bytes": located,
        "local_input_bytes": local,
        "cross_site_input_bytes": None if local is None else total - local,
    }


def transfer_sums() -> dict[str, Any]:
    """Get the accumulators of the sums of estimates, for a `$group` stage.

    Returns:
        The number of tasks with an estimate (:py:data:`TRANSFER_TASKS`),
        of those whose site is known (:py:data:`TRANSFER_SITE_TASKS`), and
        the sums of the fields of :py:data:`TRANSFER_SUMMED` (records
        without estimate, or with `None`, count 0).
    """
    sums: dict[str, Any] = {}
    for count, fields in TRANSFER_SUMMED.items():
        # the first field is known for all tasks that the count counts
        sums[count] = {
            "$sum": {"$cond": [{"$isNumber": f"${ESTIMATE}.{fields[0]}"}, 1, 0]}
        }
        for field in fields:
            sums[field] = {"$sum": f"${ESTIMATE}.{field}"}
    return sums
