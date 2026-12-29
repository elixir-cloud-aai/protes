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
from foca_plugins.tes.data.placement import PlacementConfig, owner_segment
from packaging.requirements import Requirement
from pymongo import MongoClient
import pytest
import yaml

from pro_tes import app as app_module
from pro_tes.app import init_app
from pro_tes.events.source import _plugins
from tests.conftest import (
    DB,
    ISSUER,
    OTHER_USER,
    USER,
    make_headers,
    set_overlays,
    subject,
)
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
# The settings of the plugin, those of the docs without `default_node` (so
# that logical inputs of unknown location are rejected)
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
# The opt-in with a default Node, as the docs show it
WITH_DEFAULT_NODE: dict[str, Any] = {
    **OPT_IN,
    "available": {
        PLUGIN: {
            "distribution": DISTRIBUTION,
            "config": {**CONFIG, "default_node": "node-b"},
        }
    },
}
# The opt-in with the layout of the plugin's 0.1.0 (single tenant only)
SHARED: dict[str, Any] = {
    **OPT_IN,
    "available": {
        PLUGIN: {
            "distribution": DISTRIBUTION,
            "config": {**CONFIG, "shared_work_dir": True},
        }
    },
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


def directory(user: str) -> str:
    """Get the directory of a user's objects at each Node.

    Args:
        user: Subject as issued (`sub` claim), e.g., `USER`.

    Returns:
        The owner segment of the user (cf. `owner_segment()`), as the plugin
        computes it from FOCA's principal (namespaced subject).
    """
    return owner_segment((ISSUER, "user", subject(user), ""))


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
    assert PLUGIN in names, f"No entry point {PLUGIN!r}: is {DISTRIBUTION} installed?"
    dist = names[PLUGIN].dist
    assert dist is not None
    assert dist.name == DISTRIBUTION
    assert names[PLUGIN].load().__name__ == "Placement"


def pinned(requirements: list[str], name: str) -> Requirement:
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
    pin = pinned(project["dependencies"], DISTRIBUTION)
    assert str(pin.specifier) == f"=={version(DISTRIBUTION)}"
    train = [
        str(req)
        for req in map(Requirement, requires("foca-plugins") or [])
        if req.marker is not None and req.marker.evaluate({"extra": "tes-data"})
    ]
    assert pinned(train, DISTRIBUTION).specifier == pin.specifier
    train_extras = pinned(project["dependencies"], "foca-plugins").extras
    assert not train_extras & {"tes", "tes-data", "experimental", "all"}


def test_crypt4gh_not_installed() -> None:
    """The Crypt4GH plugin is neither installed nor locked."""
    with pytest.raises(PackageNotFoundError):
        version(CRYPT4GH)
    locked = tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    assert CRYPT4GH not in {package["name"] for package in locked}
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


# Approximate size of an index entry in the plugin store, in bytes (the
# plugin's README, "Sizing the store")
ENTRY_SIZE = 150


def check_example(plugins: dict[str, Any]) -> None:
    """Check an example of the docs that enables the plugin.

    The example, merged into the base config, validates with FOCA's and the
    plugin's config models; its `budget_window` is within the store's
    `max_ttl` for the plugin (else every task fails); one user with a full
    write budget fills at most half of the plugin's namespace (so that one
    user can't fill the index of all); and the placement step comes before
    the steps of the default pipeline.

    Args:
        plugins: The section `plugins` of the example, with the keys of the
            app config.
    """
    config = PluginsConfig.model_validate(deep_merge(base_plugins(), plugins))
    entry = config.available[PLUGIN]
    assert entry.distribution == DISTRIBUTION
    settings = PlacementConfig.model_validate(entry.config)
    store = entry.store.apply(config.defaults.store)
    assert settings.budget_window <= store.max_ttl
    ttl = min(settings.ttl or store.max_ttl, store.max_ttl)
    per_owner = settings.max_writes_per_owner * (ttl / settings.budget_window + 1)
    assert 2 * per_owner * ENTRY_SIZE <= store.max_namespace_size
    assert [[a.plugin for a in step.alternatives] for step in config.pipeline] == [
        [PLUGIN],
        *[
            [a["plugin"] for a in step["alternatives"]]
            for step in base_plugins()["pipeline"]
        ],
    ]


def yaml_example(path: Path, heading: str) -> dict[str, Any]:
    """Get the first YAML example of a section of a Markdown file.

    Args:
        path: The Markdown file.
        heading: The heading line of the section (for example `### Title`).

    Returns:
        The example.
    """
    _, found, section = path.read_text().partition(f"\n{heading}\n")
    assert found, f"No section {heading!r} in {path.relative_to(ROOT)}"
    section = section.split("\n## ", 1)[0]
    match = re.search(r"```yaml\n(.*?)```", section, re.DOTALL)
    assert match, f"No YAML example in {heading!r} of {path.relative_to(ROOT)}"
    example: dict[str, Any] = yaml.safe_load(match.group(1))
    return example


def test_docs_example() -> None:
    """The example of the docs is valid and safe to copy (see `check_example`)."""
    path = ROOT / "docs" / "plugins.md"
    check_example(yaml_example(path, "### Data placement (opt-in)")["plugins"])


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

    The first task writes to node-a's storage; the plugin maps the output
    into the caller's directory at node-a and records it in the caller's
    index. A later task of the same caller that reads the logical URL gets
    the physical URL in the caller's directory at node-a, while the stored
    tasks keep the URLs as sent. Another user's task doesn't find the
    object (no default Node: rejected).
    """
    own = directory(USER)
    first = client.post(
        f"{BASE_PATH}/tasks", json=task(outputs=["s3://node-a-work/run/1/out.txt"])
    )
    assert first.status_code == 200
    ((_, first_relayed),) = relayed(backend)
    assert [o.url for o in first_relayed.outputs] == [
        f"s3://node-a-work/{own}/run/1/out.txt"
    ]
    document = stored(mongo_client, first.get_json()["id"])
    assert [o["url"] for o in document["task"]["outputs"]] == [
        "s3://node-a-work/run/1/out.txt"
    ]
    assert mongo_client[DB]["plugin_store"].count_documents({}) > 0
    second = client.post(
        f"{BASE_PATH}/tasks", json=task(inputs=["s3://work/run/1/out.txt"])
    )
    assert second.status_code == 200
    (_, (_, relayed_task)) = relayed(backend)
    assert [i.url for i in relayed_task.inputs] == [
        f"s3://node-a-work/{own}/run/1/out.txt"
    ]
    document = stored(mongo_client, second.get_json()["id"])
    assert [i["url"] for i in document["task"]["inputs"]] == ["s3://work/run/1/out.txt"]
    # the provenance names the plugin, so that later stages are checked
    # against its settings (cf. `pro_tes.stages.source`)
    assert PLUGIN in _plugins(document)
    other = client.post(
        f"{BASE_PATH}/tasks",
        json=task(inputs=["s3://work/run/1/out.txt"]),
        headers=make_headers(OTHER_USER),
    )
    assert other.status_code == 422
    assert len(relayed(backend)) == 2


@pytest.mark.parametrize("app", [OPT_IN], indirect=True)
def test_node_urls_in_owner_directory(
    client: FlaskClient, backend: type[FakeBackend]
) -> None:
    """URLs at a Node's storage go to the caller's directory there (#632).

    Also when they name another owner's directory: it ends up below the
    caller's own, so no owner reaches the objects of another.
    """
    own, others = directory(USER), directory(OTHER_USER)
    assert own != others
    sent = task(inputs=[f"s3://node-b-work/{others}/run/in.txt"])
    response = client.post(f"{BASE_PATH}/tasks", json=sent)
    assert response.status_code == 200
    ((_, relayed_task),) = relayed(backend)
    assert [i.url for i in relayed_task.inputs] == [
        f"s3://node-b-work/{own}/{others}/run/in.txt"
    ]


@pytest.mark.parametrize("app", [OPT_IN, SHARED], indirect=True)
@pytest.mark.parametrize(
    "url",
    ["s3:/node-a-work/run/in.txt", "s3://node-a-work./run/in.txt"],
    ids=["slashes", "trailing-dot"],
)
def test_other_spellings_rejected(
    client: FlaskClient, backend: type[FakeBackend], url: str
) -> None:
    """Other spellings of URLs at a storage host are rejected (400), in any mode."""
    response = client.post(f"{BASE_PATH}/tasks", json=task(inputs=[url]))
    assert response.status_code == 400
    assert relayed(backend) == []


@pytest.mark.parametrize("app", [SHARED], indirect=True)
def test_shared_work_dir(client: FlaskClient, backend: type[FakeBackend]) -> None:
    """With `shared_work_dir`, URLs at Nodes keep the layout of the plugin's 0.1.0."""
    first = client.post(
        f"{BASE_PATH}/tasks", json=task(outputs=["s3://node-a-work/run/1/out.txt"])
    )
    assert first.status_code == 200
    second = client.post(
        f"{BASE_PATH}/tasks", json=task(inputs=["s3://work/run/1/out.txt"])
    )
    assert second.status_code == 200
    ((_, first_relayed), (_, second_relayed)) = relayed(backend)
    assert [o.url for o in first_relayed.outputs] == ["s3://node-a-work/run/1/out.txt"]
    assert [i.url for i in second_relayed.inputs] == ["s3://node-a-work/run/1/out.txt"]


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


@pytest.mark.parametrize("app", [WITH_DEFAULT_NODE], indirect=True)
def test_unknown_inputs_go_to_default_node(
    client: FlaskClient, backend: type[FakeBackend]
) -> None:
    """With `default_node`, logical inputs of unknown location go to that Node.

    To the caller's directory there, where staged inputs must be.
    """
    response = client.post(
        f"{BASE_PATH}/tasks", json=task(inputs=["s3://work/staged/in.txt"])
    )
    assert response.status_code == 200
    ((_, relayed_task),) = relayed(backend)
    assert [i.url for i in relayed_task.inputs] == [
        f"s3://node-b-work/{directory(USER)}/staged/in.txt"
    ]


@pytest.mark.parametrize("app", [LONG_WINDOW], indirect=True)
def test_budget_window_longer_than_max_ttl(
    client: FlaskClient, backend: type[FakeBackend]
) -> None:
    """A `budget_window` above the store's `max_ttl` fails every task (503)."""
    response = client.post(f"{BASE_PATH}/tasks", json=task())
    assert response.status_code == 503
    assert relayed(backend) == []
