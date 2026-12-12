"""Tests of the estimates of the input data that tasks moved between sites."""

from copy import deepcopy
from typing import Any

import pytest

from pro_tes.accounting.transfer import (
    ESTIMATE,
    MAX_BYTES,
    input_transfer_estimate,
    nest_transfer_sums,
    transfer_sums,
)

CANDIDATES = ["tes-a", "tes-b", "tes-c"]
# Annotations of the distance routing plugin with `measure_input_bytes`
ANNOTATIONS: dict[str, Any] = {
    "inputs": 4,
    "located_inputs": 3,
    "sized_inputs": 3,
    "unsized_inputs": 1,
    "input_bytes": 1000,
    "located_input_bytes": 800,
    "local_input_bytes": [600, 200, None],
}


def provenance(
    annotations: dict[str, Any] | None = None,
    accepted: str | None = "tes-a",
    **fields: Any,
) -> dict[str, Any]:
    """Get the provenance of a task routed by the distance routing plugin.

    Args:
        annotations: Annotations of the plugin's call; `ANNOTATIONS` if
            `None`.
        accepted: The backend that accepted the task, after `tes-x` refused
            it; no attempt accepted it if `None`.
        **fields: Other fields of the provenance, which replace those set.

    Returns:
        The provenance, in the form of FOCA's `PipelineRun.provenance()`.
    """
    attempts: list[dict[str, Any]] = [
        {"number": 1, "backend": "tes-x", "outcome": "not_accepted"}
    ]
    if accepted is not None:
        attempts.append({"number": 2, "backend": accepted, "outcome": "accepted"})
    return {
        "pipeline": {"source": "preset", "preset": "locality"},
        "executions": [
            {"step": "auth", "phase": "request", "outcome": "ok", "annotations": {}},
            {
                "step": "route",
                "phase": "route",
                "plugin_id": "tes.routing.distance",
                "outcome": "ok",
                "annotations": deepcopy(
                    ANNOTATIONS if annotations is None else annotations
                ),
            },
        ],
        "route": {"candidates_in": CANDIDATES, "candidates_out": CANDIDATES},
        "selection": None,
        "attempts": attempts,
        **fields,
    }


def estimate(local: int | None, cross_site: int | None) -> dict[str, Any]:
    """Get the estimate of a task with the inputs of `ANNOTATIONS`.

    Args:
        local: Bytes near the backend that ran the task.
        cross_site: Bytes not near it.

    Returns:
        The estimate.
    """
    return {
        "sized_inputs": 3,
        "unsized_inputs": 1,
        "input_bytes": 1000,
        "located_input_bytes": 800,
        "unlocated_input_bytes": 200,
        "local_input_bytes": local,
        "cross_site_input_bytes": cross_site,
    }


@pytest.mark.parametrize(
    ("accepted", "local", "cross_site"),
    [("tes-a", 600, 200), ("tes-b", 200, 600), ("tes-c", None, None)],
)
def test_estimate(accepted: str, local: int | None, cross_site: int | None) -> None:
    """The bytes near the backend that accepted the task are local.

    Located bytes elsewhere moved between sites; those of backends without
    location (`null`) are unknown.
    """
    assert input_transfer_estimate(provenance(accepted=accepted)) == estimate(
        local, cross_site
    )


def test_estimate_backend_unknown() -> None:
    """The bytes near the backend are unknown if it isn't listed.

    E.g., backends ranked 17th or later, beyond the plugin's list, or no
    candidate, or no attempt was accepted.
    """
    short = {**ANNOTATIONS, "local_input_bytes": [600]}
    assert input_transfer_estimate(provenance(short, accepted="tes-b")) == estimate(
        None, None
    )
    assert input_transfer_estimate(provenance(accepted="tes-z")) == estimate(None, None)
    assert input_transfer_estimate(provenance(accepted=None)) == estimate(None, None)


def test_estimate_selection() -> None:
    """A client's backend selection may change the order: local bytes unknown."""
    record = provenance(selection={"type": "allow", "backends": ["tes-b"]})
    assert input_transfer_estimate(record) == estimate(None, None)


@pytest.mark.parametrize(
    "route",
    [None, {}, {"candidates_out": "tes-a"}],
)
def test_estimate_without_candidates(route: Any) -> None:
    """Without candidates of the route, the local bytes are unknown."""
    assert input_transfer_estimate(provenance(route=route)) == estimate(None, None)


def test_estimate_invalid_attempts() -> None:
    """Without valid attempts, the local bytes are unknown."""
    assert input_transfer_estimate(provenance(attempts=None)) == estimate(None, None)
    assert input_transfer_estimate(provenance(attempts=["tes-a"])) == estimate(
        None, None
    )


@pytest.mark.parametrize("local", [-1, 801, True, 1.5, "600"])
def test_estimate_invalid_local(local: Any) -> None:
    """Invalid local bytes (e.g., more than located) are unknown."""
    annotations = {**ANNOTATIONS, "local_input_bytes": [local, 200, None]}
    assert input_transfer_estimate(provenance(annotations)) == estimate(None, None)


def test_estimate_last_route_call() -> None:
    """The annotations of the last call of the route phase that ordered count.

    Calls that didn't order (e.g., `not_applicable`) leave the order as it
    was; a later call that ordered (e.g., another plugin) has no sizes.
    """
    record = provenance()
    record["executions"].append(
        {"step": "other", "phase": "route", "outcome": "not_applicable"}
    )
    assert input_transfer_estimate(record) == estimate(600, 200)
    record["executions"].append(
        {"step": "other", "phase": "route", "outcome": "ok", "annotations": {}}
    )
    assert input_transfer_estimate(record) is None


@pytest.mark.parametrize(
    "record",
    [
        None,
        "provenance",
        {},
        {"executions": "route"},
        {"executions": [None, {"phase": "route", "outcome": "not_applicable"}]},
        # annotations dropped from a large record (FOCA's `limit_record`)
        {"executions": [{"phase": "route", "outcome": "ok"}]},
        {"error": "internal", "stored": False},
    ],
)
def test_estimate_not_measured(record: Any) -> None:
    """Tasks whose inputs were not measured have no estimate."""
    assert input_transfer_estimate(record) is None


@pytest.mark.parametrize(
    "annotations",
    [
        # other plugins (e.g., random routing), or measurement off
        {"located_inputs": 1, "inputs": 1},
        {key: value for key, value in ANNOTATIONS.items() if key != "input_bytes"},
        {
            key: value
            for key, value in ANNOTATIONS.items()
            if key != "local_input_bytes"
        },
        {**ANNOTATIONS, "local_input_bytes": 600},
        {**ANNOTATIONS, "input_bytes": -1},
        {**ANNOTATIONS, "input_bytes": MAX_BYTES + 1},
        {**ANNOTATIONS, "sized_inputs": True},
        {**ANNOTATIONS, "unsized_inputs": 0.5},
        # more located bytes than bytes
        {**ANNOTATIONS, "located_input_bytes": 1001},
    ],
)
def test_estimate_invalid(annotations: dict[str, Any]) -> None:
    """Annotations without the sizes, or invalid ones, give no estimate."""
    assert input_transfer_estimate(provenance(annotations)) is None


def test_estimate_largest() -> None:
    """The largest sizes that annotations hold are kept."""
    annotations = {
        **ANNOTATIONS,
        "input_bytes": MAX_BYTES,
        "located_input_bytes": MAX_BYTES,
        "local_input_bytes": [0],
    }
    result = input_transfer_estimate(provenance(annotations))
    assert result is not None
    assert result["cross_site_input_bytes"] == MAX_BYTES
    assert result["unlocated_input_bytes"] == 0


def test_estimate_holds_no_backends() -> None:
    """The estimate holds counts and bytes only."""
    result = input_transfer_estimate(provenance())
    assert result is not None
    assert all(isinstance(value, int) for value in result.values())


def test_transfer_sums_names() -> None:
    """The sums of `$group` stages have prefixed names, without dots."""
    sums = transfer_sums()
    assert all(name.startswith(f"{ESTIMATE}__") for name in sums)
    assert not any("." in name for name in sums)


def sums(tasks: int, site_tasks: int) -> dict[str, Any]:
    """Get totals with the sums of estimates, as `$group` stages give them.

    Args:
        tasks: Number of tasks with an estimate.
        site_tasks: Number of those whose local bytes are known.

    Returns:
        The totals.
    """
    return {
        "tasks": 7,
        f"{ESTIMATE}__tasks": tasks,
        f"{ESTIMATE}__site_tasks": site_tasks,
        **{
            f"{ESTIMATE}__{field}": 10
            for field in estimate(None, None)  # the fields of estimates
        },
    }


def test_nest_sums() -> None:
    """The sums move into an object of their own, with the unknown tasks."""
    assert nest_transfer_sums(sums(3, 2)) == {
        "tasks": 7,
        ESTIMATE: {
            "tasks": 3,
            "unknown_site_tasks": 1,
            **dict.fromkeys(estimate(None, None), 10),
        },
    }


def test_nest_sums_none() -> None:
    """Without tasks with an estimate, there are no sums (not zeros)."""
    assert nest_transfer_sums(sums(0, 0)) == {"tasks": 7}
    assert nest_transfer_sums({"tasks": 7}) == {"tasks": 7}
    assert nest_transfer_sums(sums(0, 0), min_tasks=5) == {"tasks": 7}


@pytest.mark.parametrize(("tasks", "withheld"), [(4, True), (5, False)])
def test_nest_sums_anonymous(tasks: int, withheld: bool) -> None:
    """Anonymous sums over fewer tasks than the minimum are withheld."""
    nested = nest_transfer_sums(sums(tasks, tasks), min_tasks=5)
    if withheld:
        assert nested[ESTIMATE] == {"withheld": True}
    else:
        assert nested[ESTIMATE]["withheld"] is False
        assert nested[ESTIMATE]["tasks"] == tasks
        assert nested[ESTIMATE]["unknown_site_tasks"] == 0
