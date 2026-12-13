"""Tests of the estimates of moved input data of tasks run through proTES.

Tasks are created through the API with fake plugins and backends, so that
their provenance is the one that FOCA stores; their usage is then recorded
as when they finish (#597). A fake routing plugin, registered under the identifier
of the distance routing plugin of foca-plugins, annotates its call as that
plugin does with `measure_input_bytes`.
"""

from typing import Any

from flask.testing import FlaskClient
from foca.plugins import Backend, Context, Plugin
from pymongo import MongoClient
import pytest
import tes

from pro_tes.accounting import record_usage
from pro_tes.accounting.transfer import PLUGIN_ID
from tests.conftest import DB
from tests.ga4gh.tes.conftest import (
    BACKENDS,
    BASE_PATH,
    TASK,
    FakeBackend,
    PluginClient,
    stored,
)
from tests.ga4gh.tes.test_plugins import step

# Bytes of the located inputs near each backend of `BACKENDS`, in order
LOCAL = [700, 100]


class Measure(Plugin[Any, Any]):
    """Keeps the order of the backends, and records the sizes of the inputs."""

    def on_route(self, candidates: list[Backend], ctx: Context) -> list[Backend]:
        """Record the sizes, as the distance routing plugin does."""
        ctx.record("sized_inputs", 2)
        ctx.record("unsized_inputs", 1)
        ctx.record("input_bytes", 1000)
        ctx.record("located_input_bytes", 900)
        ctx.record("local_input_bytes", LOCAL[: len(candidates)])
        return candidates


def finish(
    mongo_client: MongoClient[dict[str, Any]], response: Any
) -> dict[str, Any] | None:
    """Record the usage of a created task, as when it finished.

    Args:
        mongo_client: The MongoDB client.
        response: The response that created the task.

    Returns:
        The estimate of moved input data in the task's usage record.
    """
    assert response.status_code == 200
    document = stored(mongo_client, response.get_json()["id"])
    usage = mongo_client[DB]["usage"]
    record_usage(
        tasks=mongo_client[DB]["tasks"],
        usage=usage,
        worker_id=document["worker_id"],
        response=tes.Task(state="COMPLETE", logs=[]),
        backend=BACKENDS[0],
    )
    record = usage.find_one({"_id": document["task"]["id"]})
    assert record is not None
    return record["input_transfer_estimate"]


@pytest.mark.parametrize(("failing", "local"), [(False, 700), (True, 100)])
def test_estimate_of_backend_that_ran_task(
    with_plugins: PluginClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    failing: bool,
    local: int,
) -> None:
    """The local bytes are those of the backend that accepted the task.

    Also if the first backend refused it.
    """
    if failing:
        backend.failing.add(BACKENDS[0])
    client = with_plugins({PLUGIN_ID: Measure}, pipeline=[step(PLUGIN_ID)])
    response = client.post(f"{BASE_PATH}/tasks", json=TASK)
    assert finish(mongo_client, response) == {
        "sized_inputs": 2,
        "unsized_inputs": 1,
        "input_bytes": 1000,
        "located_input_bytes": 900,
        "local_input_bytes": local,
        "cross_site_input_bytes": 1000 - local,
    }


def test_estimate_with_preset(
    with_plugins: PluginClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Tasks routed with a preset that measures have an estimate.

    Tasks with the default pipeline (here FOCA's) have none, not zeros.
    """
    client = with_plugins(
        {PLUGIN_ID: Measure},
        presets={"locality": [step(PLUGIN_ID)]},
        client_pipelines={"enabled": True},
    )
    task = {**TASK, "tags": {"gateway.pipeline": "locality"}}
    estimate = finish(mongo_client, client.post(f"{BASE_PATH}/tasks", json=task))
    assert estimate is not None
    assert estimate["cross_site_input_bytes"] == 300
    assert finish(mongo_client, client.post(f"{BASE_PATH}/tasks", json=TASK)) is None


def test_no_estimate_with_default_routing(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Tasks routed by proTES' default pipeline (random routing) have none."""
    assert finish(mongo_client, client.post(f"{BASE_PATH}/tasks", json=TASK)) is None
