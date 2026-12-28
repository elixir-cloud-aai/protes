"""Tests of the estimates of the input data that tasks moved between sites."""

from copy import deepcopy
from typing import Any

import pytest

from pro_tes.accounting.transfer import (
    ESTIMATE,
    MAX_BYTES,
    PLUGIN_ID,
    TRANSFER_SUMMED,
    input_transfer_estimate,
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


def route_call(
    plugin_id: str = PLUGIN_ID,
    outcome: str = "ok",
    annotations: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Get the record of a call of the route phase.

    Args:
        plugin_id: Identifier of the plugin.
        outcome: Outcome of the call.
        annotations: Annotations of the call; `ANNOTATIONS` if `None`.

    Returns:
        The record, in the form of FOCA's `Execution.describe()`.
    """
    return {
        "step": "route",
        "phase": "route",
        "plugin": f"{plugin_id}@1.0.0",
        "plugin_id": plugin_id,
        "outcome": outcome,
        "annotations": deepcopy(ANNOTATIONS if annotations is None else annotations),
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
            route_call(annotations=annotations),
        ],
        "route": {"candidates_in": CANDIDATES, "candidates_out": CANDIDATES},
        "selection": None,
        "attempts": attempts,
        **fields,
    }


def estimate(local: int | None) -> dict[str, Any]:
    """Get the estimate of a task with the inputs of `ANNOTATIONS`.

    Args:
        local: Bytes near the backend that ran the task; `None` if unknown.

    Returns:
        The estimate.
    """
    return {
        "sized_inputs": 3,
        "unsized_inputs": 1,
        "input_bytes": 1000,
        "located_input_bytes": 800,
        "local_input_bytes": local,
        "cross_site_input_bytes": None if local is None else 1000 - local,
    }


@pytest.mark.parametrize(
    ("accepted", "local"), [("tes-a", 600), ("tes-b", 200), ("tes-c", None)]
)
def test_estimate(accepted: str, local: int | None) -> None:
    """The bytes near the backend that accepted the task are local.

    All other bytes with a size moved (as the plugin's README defines it):
    the located ones elsewhere and the unlocated ones. The site of backends
    without location (`null`) is unknown.
    """
    assert input_transfer_estimate(provenance(accepted=accepted)) == estimate(local)


def test_estimate_cross_site_formula() -> None:
    """Moved bytes are located minus local plus the unlocated ones."""
    result = input_transfer_estimate(provenance())
    assert result is not None
    located, total = ANNOTATIONS["located_input_bytes"], ANNOTATIONS["input_bytes"]
    assert result["cross_site_input_bytes"] == located - 600 + (total - located)


def test_estimate_backend_unknown() -> None:
    """The site is unknown if the backend isn't listed.

    E.g., backends ranked 17th or later, beyond the plugin's list, or no
    candidate, or no attempt was accepted.
    """
    short = {**ANNOTATIONS, "local_input_bytes": [600]}
    assert input_transfer_estimate(provenance(short, accepted="tes-b")) == estimate(
        None
    )
    assert input_transfer_estimate(provenance(accepted="tes-z")) == estimate(None)
    assert input_transfer_estimate(provenance(accepted=None)) == estimate(None)


def test_estimate_selection() -> None:
    """A client's backend selection may change the order: site unknown."""
    record = provenance(selection={"type": "allow", "backends": ["tes-b"]})
    assert input_transfer_estimate(record) == estimate(None)


@pytest.mark.parametrize("route", [None, {}, {"candidates_out": "tes-a"}])
def test_estimate_without_candidates(route: Any) -> None:
    """Without candidates of the route, the site is unknown."""
    assert input_transfer_estimate(provenance(route=route)) == estimate(None)


def test_estimate_route_shortened() -> None:
    """With fewer candidates than the plugin listed, the site is unknown.

    The position of a backend among them isn't the one in the plugin's list.
    """
    route = {"candidates_in": CANDIDATES, "candidates_out": ["tes-b"]}
    assert input_transfer_estimate(
        provenance(accepted="tes-b", route=route)
    ) == estimate(None)


def test_estimate_invalid_attempts() -> None:
    """Without valid attempts, the site is unknown."""
    assert input_transfer_estimate(provenance(attempts=None)) == estimate(None)
    assert input_transfer_estimate(provenance(attempts=["tes-a"])) == estimate(None)


@pytest.mark.parametrize("local", [-1, 801, True, 1.5, "600"])
def test_estimate_invalid_local(local: Any) -> None:
    """Invalid local bytes (e.g., more than located) leave the site unknown."""
    annotations = {**ANNOTATIONS, "local_input_bytes": [local, 200, None]}
    assert input_transfer_estimate(provenance(annotations)) == estimate(None)


def test_estimate_without_sizes() -> None:
    """Without inputs with a size, the site is unknown, not 0 bytes moved."""
    annotations = {
        **ANNOTATIONS,
        "sized_inputs": 0,
        "unsized_inputs": 4,
        "input_bytes": 0,
        "located_input_bytes": 0,
        "local_input_bytes": [0, 0, None],
    }
    assert input_transfer_estimate(provenance(annotations)) == {
        "sized_inputs": 0,
        "unsized_inputs": 4,
        "input_bytes": 0,
        "located_input_bytes": 0,
        "local_input_bytes": None,
        "cross_site_input_bytes": None,
    }


def test_estimate_last_route_call() -> None:
    """The counts are those of the plugin's last call that ordered.

    Calls that didn't order (e.g., `not_applicable`) leave the order as it
    was; after a later call that ordered (e.g., another plugin), the counts
    stay, but the site is unknown, as the order may have changed.
    """
    record = provenance()
    record["executions"].append(route_call("other", outcome="not_applicable"))
    assert input_transfer_estimate(record) == estimate(600)
    record["executions"].append(route_call("other", annotations={}))
    assert input_transfer_estimate(record) == estimate(None)
    # a later call of the plugin counts again
    record["executions"].append(route_call())
    assert input_transfer_estimate(record) == estimate(600)


def test_estimate_other_plugin_annotations() -> None:
    """Annotations of the same names by other plugins don't count."""
    record = provenance()
    record["executions"][1]["plugin_id"] = "other"
    assert input_transfer_estimate(record) is None


@pytest.mark.parametrize(
    "record",
    [
        None,
        "provenance",
        {},
        {"executions": "route"},
        {"executions": [None, route_call(outcome="not_applicable")]},
        # annotations dropped from a large record (FOCA's `limit_record`)
        {"executions": [{"phase": "route", "outcome": "ok", "plugin_id": PLUGIN_ID}]},
        {"error": "internal", "stored": False},
    ],
)
def test_estimate_not_measured(record: Any) -> None:
    """Tasks whose inputs were not measured have no estimate."""
    assert input_transfer_estimate(record) is None


@pytest.mark.parametrize(
    "annotations",
    [
        # measurement off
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


def test_estimate_holds_no_backends() -> None:
    """The estimate holds counts and bytes only."""
    result = input_transfer_estimate(provenance())
    assert result is not None
    assert all(isinstance(value, int) for value in result.values())


def test_transfer_sums() -> None:
    """The sums read the estimate of the records; names are flat."""
    sums = transfer_sums()
    assert list(sums) == [
        name for count, fields in TRANSFER_SUMMED.items() for name in (count, *fields)
    ]
    assert sums["input_bytes"] == {"$sum": f"${ESTIMATE}.input_bytes"}
    assert not any("." in name for name in sums)
