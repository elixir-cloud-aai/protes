"""Tests of the estimates of moved input data of tasks run through proTES.

Tasks are created through the API with fake plugins and backends, so that
their provenance is the one that FOCA stores; their usage is then recorded
as when they finish (#597). A fake routing plugin, registered under the
identifier of the distance routing plugin of foca-plugins, annotates its
call as that plugin does with `measure_input_bytes`; the plugin itself, as
installed in the image, checks that its annotations are those that proTES
reads.
"""

from pathlib import Path
from typing import Any

from flask.testing import FlaskClient
from foca.plugins import Backend, Context, Location, Plugin
from foca.utils.http import GuardedClient, HttpResponse
from foca_plugins.tes.routing import distance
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
    relayed,
    stored,
)
from tests.ga4gh.tes.test_plugins import step
from tests.ga4gh.tes.test_service_clients import client_headers
from tests.ga4gh.tes.test_single_attempt import TAG, single_overlay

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


@pytest.mark.parametrize(("refusing", "local"), [(False, 700), (True, 100)])
def test_estimate_of_single_attempt(
    with_plugins: PluginClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    refusing: bool,
    local: int,
) -> None:
    """So they are for clients whose tasks go to one backend per request.

    Also for a retry that skips the backend that refused the task (#651).
    """
    client = with_plugins(
        {PLUGIN_ID: Measure},
        pipeline=[step(PLUGIN_ID)],
        config_overlay=single_overlay(),
    )
    request: dict[str, Any] = {
        "json": {**TASK, "tags": {TAG: "task-1"}},
        "headers": client_headers(),
    }
    if refusing:
        backend.failing.add(BACKENDS[0])
        assert client.post(f"{BASE_PATH}/tasks", **request).status_code == 503
    estimate = finish(mongo_client, client.post(f"{BASE_PATH}/tasks", **request))
    assert [url for url, _ in relayed(backend)] == [BACKENDS[refusing]]
    assert estimate is not None
    assert estimate["local_input_bytes"] == local
    assert estimate["cross_site_input_bytes"] == 1000 - local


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


# Locations of the backends of `BACKENDS`, in order (Helsinki, Prague)
LOCATIONS = [(60.17, 24.94), (50.08, 14.43)]
# Inputs of the task for the real plugin: sizes of the `http(s)` inputs by
# URL, and the location of each input's host (`None`: not located)
SIZES = {
    "https://8.8.8.8/a": 400,
    "https://8.8.8.8/b": 200,
    "https://1.1.1.1/c": 300,
    "https://9.9.9.9/d": 100,
}
HOSTS: dict[str, tuple[float, float] | None] = {
    "8.8.8.8": LOCATIONS[0],
    "1.1.1.1": LOCATIONS[1],
    "9.9.9.9": None,
}


class FakeGeoIp:
    """GeoIP database of the offline provider: the locations of `HOSTS`."""

    def __init__(self, database: Any) -> None:
        """Open nothing."""

    def locate(self, address: str, ctx: Context) -> Location | None:
        """Locate an address of `HOSTS`."""
        place = HOSTS.get(address)
        return None if place is None else Location(*place)

    def close(self) -> None:
        """Close nothing."""


def head(client: GuardedClient, method: str, url: str, **kwargs: Any) -> HttpResponse:
    """Answer the `HEAD` requests of the plugin with the sizes of `SIZES`."""
    assert method == "HEAD"
    return HttpResponse(status=200, headers={"content-length": str(SIZES[url])})


@pytest.mark.parametrize(("failing", "local"), [(False, 600), (True, 300)])
def test_estimate_from_distance_plugin(
    with_plugins: PluginClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failing: bool,
    local: int,
) -> None:
    """Estimates from the annotations of the real distance routing plugin.

    The plugin of the image (`foca-plugin-tes-routing-distance`, with
    `measure_input_bytes`) ranks the backend near most bytes first; only its
    GeoIP database and the servers of the inputs are fakes. The task has
    600 bytes near the first backend, 300 near the second, 100 at an
    unlocated host, and an input without size (`s3://`).
    """
    monkeypatch.setattr(distance, "OfflineProvider", FakeGeoIp)
    monkeypatch.setattr(GuardedClient, "request", head)
    database = tmp_path / "geoip.mmdb"
    database.write_bytes(b"")
    if failing:
        backend.failing.add(BACKENDS[0])
    client = with_plugins(
        {PLUGIN_ID: distance.Distance},
        pipeline=[step(PLUGIN_ID)],
        available={
            PLUGIN_ID: {
                "config": {
                    "provider": "offline",
                    "database": str(database),
                    "locate_backends": False,
                    "measure_input_bytes": True,
                }
            }
        },
        backend_settings={
            url: {"location": {"latitude": lat, "longitude": lon}}
            for url, (lat, lon) in zip(BACKENDS, LOCATIONS, strict=True)
        },
    )
    inputs = [
        {"url": url, "path": f"/in/{index}", "type": "FILE"}
        for index, url in enumerate([*SIZES, "s3://bucket/e"])
    ]
    response = client.post(f"{BASE_PATH}/tasks", json={**TASK, "inputs": inputs})
    assert finish(mongo_client, response) == {
        "sized_inputs": 4,
        "unsized_inputs": 1,
        "input_bytes": 1000,
        "located_input_bytes": 900,
        "local_input_bytes": local,
        "cross_site_input_bytes": 1000 - local,
    }
