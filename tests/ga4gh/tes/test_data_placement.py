"""Tests of the data placement plugin of foca-plugins, an opt-in (#615).

The image contains `tes.data.placement` (the logical work dir and the
location index of federated data placement), pinned directly next to the
release train `foca-plugins`, not through its extras `tes-data` or `tes`,
which would also install the Crypt4GH plugin. The base config doesn't make
it available: admins enable it in the config. These tests run the app with
the installed plugin, enabled as the docs show it, against fake TES
backends; its index is in FOCA's plugin store, in the test database.
"""

from importlib.metadata import PackageNotFoundError, entry_points, requires, version
from pathlib import Path
import re
import tomllib
from typing import Any

from connexion import FlaskApp
from flask.testing import FlaskClient
from foca import get_config
from foca.config.config_parser import deep_merge
from foca.plugins.config import PluginsConfig
from foca_plugins.tes.data.placement import PlacementConfig
from packaging.requirements import Requirement
from pymongo import MongoClient
import pytest
import yaml

from pro_tes import app as app_module
from pro_tes.app import init_app
from tests.conftest import DB, OTHER_USER, make_headers, set_overlays
from tests.ga4gh.tes.conftest import (
    BASE_PATH,
    TASK,
    FakeBackend,
    relayed,
    stored,
)

ROOT = Path(__file__).resolve().parents[3]
BASE_CONFIG = Path(app_module.__file__).parent / "config.yaml"
PLUGIN = "tes.data.placement"
DISTRIBUTION = "foca-plugin-tes-data-placement"
# The other plugin of the train's extras `tes-data` and `tes`, whose
# deployment is on hold: it must not be installed
CRYPT4GH = "foca-plugin-tes-data-crypt4gh"
# The settings of the plugin, as the docs show them
CONFIG: dict[str, Any] = {
    "prefix": "s3://work/",
    "nodes": {
        "node-a": {"prefix": "s3://node-a-work/"},
        "node-b": {"prefix": "s3://node-b-work/"},
    },
}
# The opt-in: the plugin before the default routing
OPT_IN: dict[str, Any] = {
    "available": {PLUGIN: {"distribution": DISTRIBUTION, "config": CONFIG}},
    "pipeline": [
        {"id": "placement", "alternatives": [{"plugin": PLUGIN}]},
        {"id": "route", "alternatives": [{"plugin": "generic.routing.random"}]},
    ],
}
# A budget window longer than the store's `max_ttl` for the plugin
LONG_WINDOW: dict[str, Any] = {
    **OPT_IN,
    "available": {
        PLUGIN: {
            "distribution": DISTRIBUTION,
            "config": {**CONFIG, "budget_window": 7200},
            "store": {"max_ttl": 3600},
        }
    },
}


def task(
    inputs: list[str] | None = None, outputs: list[str] | None = None
) -> dict[str, Any]:
    """Get a task with file inputs and outputs.

    Args:
        inputs: URLs of the inputs.
        outputs: URLs of the outputs.

    Returns:
        The task.
    """
    return {
        **TASK,
        "inputs": [
            {"url": url, "path": f"/in/{i}", "type": "FILE"}
            for i, url in enumerate(inputs or [])
        ],
        "outputs": [
            {"url": url, "path": f"/out/{i}", "type": "FILE"}
            for i, url in enumerate(outputs or [])
        ],
    }


def base_plugins() -> dict[str, Any]:
    """Get the section `plugins` of the base config.

    Returns:
        The section.
    """
    plugins: dict[str, Any] = yaml.safe_load(BASE_CONFIG.read_text())["plugins"]
    return plugins


def test_plugin_installed() -> None:
    """The plugin is installed from its distribution, at the pinned version."""
    names = {ep.name: ep for ep in entry_points(group="foca.plugins")}
    dist = names[PLUGIN].dist
    assert dist is not None
    assert dist.name == DISTRIBUTION
    assert names[PLUGIN].load().__name__ == "Placement"


def _pin(requirements: list[str], name: str) -> Requirement:
    """Get the requirement of a distribution from a list of requirements.

    Args:
        requirements: The requirements.
        name: The name of the distribution.

    Returns:
        Its only requirement in the list.
    """
    (requirement,) = [req for req in map(Requirement, requirements) if req.name == name]
    return requirement


def test_plugin_pinned_as_in_train() -> None:
    """The version of the pin is the one that the release train pins.

    The plugin is pinned directly, not through the train's extras (which
    would install the Crypt4GH plugin too), so Dependabot's bumps of the
    train don't move it: this test fails until both move together.
    """
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    pin = _pin(project["dependencies"], DISTRIBUTION)
    assert str(pin.specifier) == f"=={version(DISTRIBUTION)}"
    train = [
        str(req)
        for req in map(Requirement, requires("foca-plugins") or [])
        if req.marker is not None and req.marker.evaluate({"extra": "tes-data"})
    ]
    assert _pin(train, DISTRIBUTION).specifier == pin.specifier
    train_extras = _pin(project["dependencies"], "foca-plugins").extras
    assert not train_extras & {"tes", "tes-data", "experimental", "all"}


def test_crypt4gh_not_installed() -> None:
    """The Crypt4GH plugin is neither installed nor locked."""
    with pytest.raises(PackageNotFoundError):
        version(CRYPT4GH)
    assert CRYPT4GH not in (ROOT / "uv.lock").read_text()
    assert "tes.data.crypt4gh" not in {
        ep.name for ep in entry_points(group="foca.plugins")
    }


def test_plugin_not_enabled_by_default() -> None:
    """The base config neither makes the plugin available nor uses it."""
    plugins = base_plugins()
    assert PLUGIN not in plugins["available"]
    steps = [
        *plugins["pipeline"],
        *(s for preset in plugins.get("presets", {}).values() for s in preset),
    ]
    assert PLUGIN not in {alt["plugin"] for s in steps for alt in s["alternatives"]}


def test_docs_example() -> None:
    """The example of the docs is valid, with a budget window within `max_ttl`.

    And it puts the placement step before the routing of the default
    pipeline.
    """
    docs = (ROOT / "docs" / "plugins.md").read_text()
    _, found, section = docs.partition("\n### Data placement (opt-in)\n")
    assert found
    match = re.search(r"```yaml\n(.*?)```", section, re.DOTALL)
    assert match
    example = yaml.safe_load(match.group(1))["plugins"]
    config = PluginsConfig.model_validate(deep_merge(base_plugins(), example))
    entry = config.available[PLUGIN]
    assert entry.distribution == DISTRIBUTION
    settings = PlacementConfig.model_validate(entry.config)
    assert settings.budget_window <= entry.store.apply(config.defaults.store).max_ttl
    assert [[a.plugin for a in step.alternatives] for step in config.pipeline] == [
        [PLUGIN],
        *[
            [a["plugin"] for a in step["alternatives"]]
            for step in base_plugins()["pipeline"]
        ],
    ]


@pytest.fixture
def app(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_env: None,
) -> FlaskApp:
    """App with the installed plugins, and the plugin settings of the base config.

    The overlay repeats the pipeline of the base config over that of the
    test overlay (ordered failover). Tests may set other settings of
    `plugins` with an indirect parameter (`OPT_IN`), which replace the
    pipeline.
    """
    plugins = getattr(request, "param", {"pipeline": base_plugins()["pipeline"]})
    overlay = tmp_path / "data-placement.yaml"
    overlay.write_text(yaml.safe_dump({"plugins": plugins}))
    set_overlays(monkeypatch, overlay)
    return init_app()


def test_app_without_plugin(
    client: FlaskClient,
    backend: type[FakeBackend],
    app: FlaskApp,
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Without the opt-in, the plugin isn't loaded and URLs stay as they are.

    Also logical URLs, and outputs at a Node's storage: nothing is indexed.
    """
    with app.app.app_context():
        plugins = get_config().plugins
    assert plugins is not None
    assert PLUGIN not in plugins.available
    sent = task(inputs=["s3://work/run/in.txt"], outputs=["s3://node-a-work/out"])
    response = client.post(f"{BASE_PATH}/tasks", json=sent)
    assert response.status_code == 200
    ((_, relayed_task),) = relayed(backend)
    assert [i.url for i in relayed_task.inputs] == ["s3://work/run/in.txt"]
    assert [o.url for o in relayed_task.outputs] == ["s3://node-a-work/out"]
    assert mongo_client[DB]["plugin_store"].count_documents({}) == 0


@pytest.mark.parametrize("app", [OPT_IN], indirect=True)
def test_logical_inputs_resolved_by_index(
    client: FlaskClient,
    backend: type[FakeBackend],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """An output written at a Node is where later tasks read it from.

    The first task writes to node-a's storage; the plugin records it in
    the caller's index. A later task of the same caller that reads the
    logical URL gets the physical URL at node-a, while the stored task
    keeps the logical one. Another user's task doesn't find the object
    (no default Node: rejected).
    """
    first = client.post(
        f"{BASE_PATH}/tasks", json=task(outputs=["s3://node-a-work/run/1/out.txt"])
    )
    assert first.status_code == 200
    assert mongo_client[DB]["plugin_store"].count_documents({}) > 0
    second = client.post(
        f"{BASE_PATH}/tasks", json=task(inputs=["s3://work/run/1/out.txt"])
    )
    assert second.status_code == 200
    (_, (_, relayed_task)) = relayed(backend)
    assert [i.url for i in relayed_task.inputs] == ["s3://node-a-work/run/1/out.txt"]
    document = stored(mongo_client, second.get_json()["id"])
    assert [i["url"] for i in document["task"]["inputs"]] == ["s3://work/run/1/out.txt"]
    other = client.post(
        f"{BASE_PATH}/tasks",
        json=task(inputs=["s3://work/run/1/out.txt"]),
        headers=make_headers(OTHER_USER),
    )
    assert other.status_code == 422
    assert len(relayed(backend)) == 2


@pytest.mark.parametrize("app", [OPT_IN], indirect=True)
@pytest.mark.parametrize(
    "sent",
    [task(outputs=["s3://work/run/out.txt"]), task(inputs=["s3://work/unknown"])],
    ids=["logical-output", "unknown-input"],
)
def test_unresolvable_tasks_rejected(
    client: FlaskClient, backend: type[FakeBackend], sent: dict[str, Any]
) -> None:
    """No logical URL is forwarded: tasks that would forward one are rejected."""
    response = client.post(f"{BASE_PATH}/tasks", json=sent)
    assert response.status_code == 422
    assert relayed(backend) == []


@pytest.mark.parametrize("app", [LONG_WINDOW], indirect=True)
def test_budget_window_longer_than_max_ttl(
    client: FlaskClient, backend: type[FakeBackend]
) -> None:
    """A `budget_window` above the store's `max_ttl` fails every task (503)."""
    response = client.post(f"{BASE_PATH}/tasks", json=task())
    assert response.status_code == 503
    assert relayed(backend) == []
