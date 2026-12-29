"""Tests of the energy label plugin of foca-plugins, an opt-in (#640).

The image contains `tes.metrics.energy-label` (grades of the requested energy
and CO2e of finished tasks), pinned directly next to the release train
`foca-plugins`, not through its extras `tes-metrics` or `tes`. The base
config doesn't make it available: admins enable it in the config. These
tests run the app and the task tracking of the Celery worker with the
installed plugin, enabled as the docs show it.
"""

from datetime import UTC, datetime, timedelta
from importlib.metadata import entry_points, requires, version
import json
from pathlib import Path
import tomllib
from typing import Any

from connexion import FlaskApp
from flask.testing import FlaskClient
from foca import get_custom_config
from foca.config.config_parser import deep_merge
from foca.plugins.config import PluginsConfig
from foca.plugins.runtime import get_host
from foca_plugins.tes.metrics.energy_label import EnergyLabelConfig
from packaging.requirements import Requirement
from pymongo import MongoClient
import pytest
import tes
import yaml

from pro_tes.app import init_app
from pro_tes.config_models import CustomConfig
from pro_tes.events import deliver
from pro_tes.ga4gh.tes import backends
from tests.conftest import (
    ADMIN,
    ADMIN_USER,
    OTHER_USER,
    OUTSIDER,
    USER,
    make_headers,
    set_overlays,
)
from tests.events.test_delivery import make_event
from tests.ga4gh.tes.conftest import (
    BASE_PATH,
    TASK,
    FakeBackend,
    stored,
    tes_backends,
)
from tests.ga4gh.tes.test_data_placement import (
    BASE_CONFIG,
    ROOT,
    base_plugins,
    pinned,
    yaml_example,
)
from tests.tasks.test_track_task_progress import FakeClient, client_class, run

__all__ = ["client_class"]

PLUGIN = "tes.metrics.energy-label"
DISTRIBUTION = "foca-plugin-tes-metrics-energy-label"
HEADING = "### Energy labels (opt-in)"
KEY_SECRET = "FOCA_PLUGINS_STORE_KEY_SECRET"  # noqa: S105 (name of a variable)
URL = "https://tes.example.org"
START = datetime(2026, 11, 13, 10, 0, tzinfo=UTC)
# Requested energy (kWh, before PUE and grid) of `finish()`: 2 cores and 4 GB
# for one hour, at the default power figures
ENERGY = (2 * 12.0 + 4 * 0.3725) / 1000


def docs_example() -> dict[str, Any]:
    """Get the example of the docs that enables the plugin.

    Returns:
        The config overlay.
    """
    return yaml_example(ROOT / "docs" / "plugins.md", HEADING)


def check_example(example: dict[str, Any]) -> None:
    """Check an example of the docs that enables the plugin.

    The example, merged into the base config, validates with the config
    models of FOCA, proTES and the plugin; the estimates that the grades need
    are on; the settings of the example are the plugin's defaults, with at
    least as many peers as admins' anonymous totals need tasks; and the
    pipeline is the default one, as the plugin needs no step.

    Args:
        example: The example, with the keys of the app config.
    """
    plugins = PluginsConfig.model_validate(
        deep_merge(base_plugins(), example["plugins"])
    )
    entry = plugins.available[PLUGIN]
    assert entry.distribution == DISTRIBUTION
    settings = EnergyLabelConfig.model_validate(entry.config)
    assert settings == EnergyLabelConfig()
    base = yaml.safe_load(BASE_CONFIG.read_text())["custom"]
    custom = CustomConfig.model_validate(deep_merge(base, example["custom"]))
    assert custom.accounting.enabled
    assert custom.accounting.footprint.enabled
    assert settings.min_peers >= custom.accounting.min_aggregate_tasks
    assert "pipeline" not in example["plugins"]


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, app_env: None) -> FlaskApp:
    """App with the plugin enabled as in the docs, and the store's key secret."""
    overlay = tmp_path / "energy-label.yaml"
    overlay.write_text(yaml.safe_dump(docs_example()))
    set_overlays(monkeypatch, overlay)
    monkeypatch.setenv(KEY_SECRET, "secret-of-the-tests")
    return init_app()


def test_plugin_installed() -> None:
    """The plugin is installed from its distribution, and loads."""
    (entry_point,) = entry_points(group="foca.plugins", name=PLUGIN)
    assert entry_point.dist is not None
    assert entry_point.dist.name == DISTRIBUTION
    assert entry_point.load().__name__ == "EnergyLabel"


def test_plugin_pinned_as_in_train() -> None:
    """The version of the pin is the one that the release train pins.

    Dependabot's bumps of the train don't move the pin: this test fails until
    both move together.
    """
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    pin = pinned(project["dependencies"], DISTRIBUTION)
    assert str(pin.specifier) == f"=={version(DISTRIBUTION)}"
    train = [
        str(req)
        for req in map(Requirement, requires("foca-plugins") or [])
        if req.marker is not None and req.marker.evaluate({"extra": "tes-metrics"})
    ]
    assert pinned(train, DISTRIBUTION).specifier == pin.specifier
    assert "tes-metrics" not in pinned(project["dependencies"], "foca-plugins").extras


def test_plugin_not_enabled_by_default() -> None:
    """The base config doesn't make the plugin available."""
    assert PLUGIN not in base_plugins()["available"]


def test_docs_example() -> None:
    """The example of the docs is valid and safe to copy (see `check_example`)."""
    check_example(docs_example())


def test_key_secret_required(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, app_env: None
) -> None:
    """The app doesn't start with the plugin, but without the key secret."""
    overlay = tmp_path / "energy-label.yaml"
    overlay.write_text(yaml.safe_dump(docs_example()))
    set_overlays(monkeypatch, overlay)
    monkeypatch.delenv(KEY_SECRET, raising=False)
    with pytest.raises(RuntimeError, match=f"{PLUGIN}.*{KEY_SECRET}"):
        init_app()


def add_peers(number: int) -> None:
    """Tell the plugin of finished tasks of five other owners (in an app context).

    Args:
        number: Number of tasks; each requested ten times the energy of the
            task of `finish()`, at a TES instance with the same PUE and grid.
    """
    for index in range(number):
        event = make_event(
            task_id=f"PEER{index}",
            user_id=f"peer-{index % 5}",
            tool={
                "identifiers": ["docker://quay.io/biocontainers/bwa"],
                "version": "0.7.17",
            },
            footprint={
                "estimate": "allocation-based",
                "energy_kwh": 10 * ENERGY * 1.56,
                "g_co2e": 10 * ENERGY * 1.56 * 22.6,
                "parameters": {"pue": 1.56},
            },
        )
        assert deliver(get_host(), event, timeout=5) == 1


def finish(
    client: FlaskClient,
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> str:
    """Create a task, and let the Celery worker find it complete.

    The TES instance says that the task used nearly nothing of what it
    requested (measured usage).

    Args:
        client: Test client of the app.
        mongo_client: Client of the test database.
        monkeypatch: Monkeypatch fixture of the test.

    Returns:
        Identifier of the task.
    """
    task = {
        **TASK,
        "executors": [
            {
                "image": "quay.io/biocontainers/bwa:0.7.17--he4a0461_11",
                "command": ["bwa"],
            }
        ],
        "resources": {"cpu_cores": 2, "ram_gb": 4},
    }
    response = client.post(f"{BASE_PATH}/tasks", json=task)
    assert response.status_code == 200
    task_id = str(response.get_json()["id"])
    monkeypatch.setattr(backends, "TesClient", FakeClient)
    FakeClient.full_logs = {
        "start_time": START,
        "end_time": START + timedelta(hours=1),
        "logs": [tes.ExecutorLog(exit_code=0)],
        "metadata": {
            "usage.v1.source": "backend",
            "usage.v1.executor.0.method": "cgroup2",
            "usage.v1.executor.0.exit_code": "0",
            "usage.v1.executor.0.cpu_seconds": "0.01",
        },
    }
    run(
        worker_id=stored(mongo_client, task_id)["worker_id"],
        remote_host=URL,
    )
    return task_id


def test_label_served_to_owner_only(
    app: FlaskApp,
    client: FlaskClient,
    backend: type[FakeBackend],
    client_class: type[FakeClient],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The grades of a finished task reach its owner's usage record only.

    They rest on the requested resources, also if the usage was measured. The
    totals of the owner and of admins and the execution reports have no trace
    of them.
    """
    monkeypatch.setattr(backends, "TesClient", FakeBackend)
    with app.app.app_context():
        get_custom_config(CustomConfig).tes.backends = tes_backends(
            URL, labels={"carbon.zone": "SE"}
        )
        add_peers(20)
        task_id = finish(client, mongo_client, monkeypatch)
    path = f"{BASE_PATH}/tasks/{task_id}/usage"
    usage = client.get(path).get_json()
    assert usage["measured"]["cpu_seconds"] == 0.01
    assert set(usage["plugin_notes"]) == {PLUGIN}
    note = usage["plugin_notes"][PLUGIN]
    assert note["basis"] == "allocation-based estimate"
    assert note["class"] == "docker://quay.io/biocontainers/bwa@0.7.17"
    assert note["requested_energy"] == {
        "grade": "A",
        "peers": 20,
        "value_kwh": pytest.approx(ENERGY, rel=0.1),
    }
    # emissions of operation, at the default PUE and the grid of the docs (SE)
    assert note["co2e"] == {
        "grade": "A",
        "peers": 20,
        "value_g": pytest.approx(ENERGY * 1.56 * 22.6, rel=0.001),
    }
    for user in (OTHER_USER, OUTSIDER, ADMIN, ADMIN_USER):
        response = client.get(path, headers=make_headers(user))
        assert response.status_code == 403
        assert "grade" not in response.get_data(as_text=True)
    for other, user in (
        ("/usage", USER),
        ("/usage", ADMIN),
        ("/usage/reports", ADMIN),
    ):
        response = client.get(BASE_PATH + other, headers=make_headers(user))
        assert response.status_code == 200
        body = json.dumps(response.get_json())
        assert PLUGIN not in body
        assert "grade" not in body


def test_no_label_with_few_peers(
    app: FlaskApp,
    client: FlaskClient,
    backend: type[FakeBackend],
    client_class: type[FakeClient],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With fewer peers than `min_peers`, the usage record has no note."""
    monkeypatch.setattr(backends, "TesClient", FakeBackend)
    with app.app.app_context():
        get_custom_config(CustomConfig).tes.backends = tes_backends(URL)
        add_peers(19)
        task_id = finish(client, mongo_client, monkeypatch)
    usage = client.get(f"{BASE_PATH}/tasks/{task_id}/usage").get_json()
    assert usage["footprint"]["energy_kwh"] > 0
    assert usage["plugin_notes"] == {}
