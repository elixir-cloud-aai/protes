"""Tests of the plugins of foca-plugins that add executors to tasks, opt-ins (#665).

The image contains `tes.metrics.usage` (measured usage) and `tes.cache.tasks`
(counts the tasks that repeat an earlier one), pinned directly next to the
release train `foca-plugins`. The base config doesn't make them available:
admins offer them as presets. These tests run the app and the task tracking
of the Celery worker with the installed plugins, offered as the docs show it,
and check that a gateway that doesn't offer them has no trace of them. The
integration test `tests/integration/plugins.sh` runs both at a real TES
instance.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib.metadata import entry_points, requires, version
import json
from pathlib import Path
import re
import tomllib
from typing import Any

from connexion import FlaskApp
from flask.testing import FlaskClient
from foca import get_config, get_custom_config
from foca.config.config_parser import deep_merge
from foca.plugins.config import PluginsConfig
from foca_plugins.tes.cache.tasks import TasksConfig
from foca_plugins.tes.data.placement import Placement
from foca_plugins.tes.metrics.usage import UsageConfig
from packaging.requirements import Requirement
from pydantic import BaseModel
from pymongo import MongoClient
import pytest
import requests
import tes
import yaml

from pro_tes.app import init_app
from pro_tes.config_models import CustomConfig
from pro_tes.ga4gh.tes import backends
from pro_tes.tasks.track_task_progress import task__track_task_progress
from tests.accounting.test_measured import marker
from tests.conftest import (
    DB,
    OTHER_USER,
    USER,
    make_headers,
    reset_gateway,
    set_overlays,
)
from tests.ga4gh.tes.conftest import (
    BASE_PATH,
    FakeBackend,
    relayed,
    stored,
    tes_backends,
)
from tests.ga4gh.tes.test_data_placement import (
    BASE_CONFIG,
    OPT_IN,
    ROOT,
    base_plugins,
    directory,
    pinned,
    yaml_example,
)
from tests.ga4gh.tes.test_data_placement import PLUGIN as PLACEMENT
from tests.tasks.test_track_task_progress import (
    FakeClient,
    client_class,
    run,
)

__all__ = ["client_class"]

KEY_SECRET = "FOCA_PLUGINS_STORE_KEY_SECRET"  # noqa: S105 (name of a variable)
START = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)
# The user's executor and files of the tasks (`tes.cache.tasks` counts tasks
# with images pinned by digest, inputs with a URL, and outputs only)
IMAGE = f"quay.io/biocontainers/bwa@sha256:{'0' * 64}"
TASK: dict[str, Any] = {
    "name": "align",
    "executors": [{"image": IMAGE, "command": ["bwa", "mem"]}],
    "inputs": [{"url": "s3://bucket/in", "path": "/data/in", "type": "FILE"}],
    "outputs": [{"url": "s3://bucket/out", "path": "/data/out", "type": "FILE"}],
    "resources": {"cpu_cores": 2, "ram_gb": 4},
}


@dataclass(frozen=True)
class OptIn:
    """An opt-in plugin that adds executors to tasks.

    Attributes:
        plugin: Identifier of the plugin.
        distribution: Its distribution.
        version: The version that `image` is of.
        image: The image of the executors that it adds, by the digest of the tag
            `version`: look it up (see the plugin's README) with each bump.
        extra: Extra of the release train that has the plugin.
        settings: Model of its settings.
        heading: Heading of its section in the docs.
        preset: Preset of the docs that has it.
    """

    plugin: str
    distribution: str
    version: str
    image: str
    extra: str
    settings: type[BaseModel]
    heading: str
    preset: str


USAGE = OptIn(
    plugin="tes.metrics.usage",
    distribution="foca-plugin-tes-metrics-usage",
    version="0.1.0",
    image="docker.io/elixircloud/foca-plugin-tes-metrics-usage-collector@sha256:"
    "ad70c5811f5fef5c563ece5243fafaa92fabbceaecde0c28d5e55c6b24aa8abc",
    extra="tes-metrics",
    settings=UsageConfig,
    heading="### Measured usage (opt-in)",
    preset="measured",
)
CACHE = OptIn(
    plugin="tes.cache.tasks",
    distribution="foca-plugin-tes-cache-tasks",
    version="0.1.0",
    image="docker.io/elixircloud/foca-plugin-tes-cache-tasks-hashstep@sha256:"
    "3394d509435c45e4c52669b95cee7e5a207a5e89f8c131e1ea89cd77486055c6",
    extra="tes-cache",
    settings=TasksConfig,
    heading="### Counting repeated tasks (opt-in)",
    preset="count-repeats",
)
each_plugin = pytest.mark.parametrize("opt_in", [USAGE, CACHE], ids=lambda o: o.plugin)


def docs_example(opt_in: OptIn) -> dict[str, Any]:
    """Get the example of the docs that offers a plugin.

    Args:
        opt_in: The plugin.

    Returns:
        The config overlay.
    """
    return yaml_example(ROOT / "docs" / "plugins.md", opt_in.heading)


def check_example(opt_in: OptIn, example: dict[str, Any]) -> None:
    """Check an example of the docs that offers a plugin.

    The example, merged into the base config, validates with the config models
    of FOCA, proTES and the plugin. The plugin is in its preset only, which
    routes as the default pipeline does, and never with the other plugin of
    these tests, as proTES takes the answer of one of them only when a task
    finishes. Clients may choose presets, but send no pipelines of their own.

    Args:
        opt_in: The plugin.
        example: The example, with the keys of the app config.
    """
    plugins = PluginsConfig.model_validate(
        deep_merge(base_plugins(), example["plugins"])
    )
    entry = plugins.available[opt_in.plugin]
    assert entry.distribution == opt_in.distribution
    opt_in.settings.model_validate(entry.config)
    assert opt_in.image in entry.config.values()
    assert "pipeline" not in example["plugins"]
    steps = {
        name: [alt.plugin for step in preset for alt in step.alternatives]
        for name, preset in plugins.presets.items()
    }
    assert steps.keys() == {opt_in.preset}
    assert sorted(steps[opt_in.preset]) == sorted(
        [opt_in.plugin, "generic.routing.random"]
    )
    assert plugins.client_pipelines.enabled
    assert plugins.client_pipelines.allowed == ["presets"]
    base = yaml.safe_load(BASE_CONFIG.read_text())["custom"]
    custom = CustomConfig.model_validate(deep_merge(base, example["custom"]))
    if opt_in is USAGE:
        assert custom.accounting.enabled
        assert opt_in.plugin in custom.accounting.measured.marker_plugins
    else:
        # the plugin needs a rerun as the second stage, the logs, and the
        # identifiers of TES instances of the config
        assert custom.task_stages.max_stages >= 2
        assert custom.controllers.post_task.max_log_size > 0
        ids = {item.get("id") for item in example["custom"]["tes"]["backends"]}
        assert set(entry.config["backends"]) <= ids


@each_plugin
def test_plugin_installed(opt_in: OptIn) -> None:
    """The plugin is installed from its distribution, and loads."""
    (entry_point,) = entry_points(group="foca.plugins", name=opt_in.plugin)
    assert entry_point.dist is not None
    assert entry_point.dist.name == opt_in.distribution
    assert entry_point.load().__name__ in {"Usage", "Tasks"}


@each_plugin
def test_plugin_pinned_as_in_train(opt_in: OptIn) -> None:
    """The version of the pin is the one that the release train pins.

    Dependabot's bumps of the train don't move the pin: this test fails until
    both move together, and with them the image of the plugin (`OptIn`).
    """
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    pin = pinned(project["dependencies"], opt_in.distribution)
    assert str(pin.specifier) == f"=={version(opt_in.distribution)}"
    assert version(opt_in.distribution) == opt_in.version
    train = [
        str(req)
        for req in map(Requirement, requires("foca-plugins") or [])
        if req.marker is not None and req.marker.evaluate({"extra": opt_in.extra})
    ]
    assert pinned(train, opt_in.distribution).specifier == pin.specifier
    extras = pinned(project["dependencies"], "foca-plugins").extras
    assert opt_in.extra not in extras


@each_plugin
def test_one_image(opt_in: OptIn) -> None:
    """The docs, the chart and the tests name one digest of the plugin's image."""
    name = opt_in.image.split("@")[0]
    paths = [
        ROOT / "docs/plugins.md",
        ROOT / "docs/configuration.md",
        ROOT / "deployment/README.md",
        ROOT / "deployment/values.yaml",
        ROOT / "tests/integration/plugins.config.yaml",
    ]
    found = {
        path.name: set(
            re.findall(rf"{re.escape(name)}@sha256:[0-9a-f]+", path.read_text())
        )
        for path in paths
    }
    # Only the collector is mentioned there
    optional = found.pop("configuration.md")
    assert optional <= {opt_in.image}
    assert all(images == {opt_in.image} for images in found.values()), found


@each_plugin
def test_docs_example(opt_in: OptIn) -> None:
    """The example of the docs is valid and safe to copy (see `check_example`)."""
    check_example(opt_in, docs_example(opt_in))


@pytest.fixture
def app(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_env: None,
) -> FlaskApp:
    """App with the plugins of an indirect parameter, offered as in the docs.

    By default none, that is, with the plugins of the base config. Mappings
    are other settings of the section `plugins`. The key
    secret of the plugin store is set for `tes.cache.tasks` only, which
    needs it.
    """
    opt_ins: list[OptIn | dict[str, Any]] = getattr(request, "param", [])
    overlays = []
    for number, opt_in in enumerate(opt_ins):
        overlay = tmp_path / f"{number}.yaml"
        config = (
            docs_example(opt_in) if isinstance(opt_in, OptIn) else {"plugins": opt_in}
        )
        overlay.write_text(yaml.safe_dump(config))
        overlays.append(overlay)
    set_overlays(monkeypatch, *overlays)
    monkeypatch.delenv(KEY_SECRET, raising=False)
    if CACHE in opt_ins:
        monkeypatch.setenv(KEY_SECRET, "secret-of-the-tests")
    return init_app()


@pytest.mark.parametrize("app", [[CACHE]], indirect=True)
def test_cache_needs_key_secret(app: FlaskApp, monkeypatch: pytest.MonkeyPatch) -> None:
    """With `tes.cache.tasks`, the app doesn't start without the key secret."""
    monkeypatch.delenv(KEY_SECRET)
    reset_gateway()
    with pytest.raises(RuntimeError, match=f"{CACHE.plugin}.*{KEY_SECRET}"):
        init_app()


def submit(
    client: FlaskClient, backend: type[FakeBackend], **tags: str
) -> tuple[str, dict[str, Any]]:
    """Create a task at a TES instance that queues it.

    Args:
        client: Test client of the app.
        backend: The fake TES instances.
        **tags: Tags of the task.

    Returns:
        Identifier of the task, and the task that the TES instance got.
    """
    response = client.post(f"{BASE_PATH}/tasks", json={**TASK, "tags": tags})
    assert response.status_code == 200, response.get_data(as_text=True)
    ((_, task),) = relayed(backend)
    backend.tasks.clear()
    sent = task.as_dict()
    return str(response.get_json()["id"]), sent


def use_docs_backend(
    app: FlaskApp, monkeypatch: pytest.MonkeyPatch, backend: type[FakeBackend]
) -> None:
    """Let the API send tasks to the TES instance of the docs, a fake one.

    Args:
        app: The app.
        monkeypatch: Monkeypatch fixture of the test.
        backend: The fake TES instances.
    """
    monkeypatch.setattr(backends, "TesClient", backend)
    (entry,) = docs_example(CACHE)["custom"]["tes"]["backends"]
    with app.app.app_context():
        get_custom_config(CustomConfig).tes.backends = tes_backends(
            entry["url"], id=entry["id"]
        )


def finish(
    app: FlaskApp,
    mongo_client: MongoClient[dict[str, Any]],
    client_class: type[FakeClient],
    task_id: str,
    stdouts: list[str],
) -> None:
    """Let the Celery worker find a task complete.

    Args:
        app: The app.
        mongo_client: Client of the test database.
        client_class: The fake client of the worker.
        task_id: Identifier of the task.
        stdouts: Standard output of each executor, which ran for one hour.
    """
    end = START + timedelta(hours=1)
    client_class.full_logs = {
        "start_time": START,
        "end_time": end,
        "logs": [
            tes.ExecutorLog(start_time=START, end_time=end, exit_code=0, stdout=stdout)
            for stdout in stdouts
        ],
    }
    document = stored(mongo_client, task_id)
    with pytest.MonkeyPatch.context() as patch, app.app.app_context():
        patch.setattr(backends, "TesClient", client_class)
        run(
            worker_id=document["worker_id"],
            remote_host=document["task"]["tags"]["gateway.backend"],
        )


def shown(client: FlaskClient, task_id: str) -> list[str]:
    """Get the standard output of the executors that the owner sees.

    Args:
        client: Test client of the app.
        task_id: Identifier of a complete task.

    Returns:
        The standard outputs, in order.
    """
    task = client.get(f"{BASE_PATH}/tasks/{task_id}?view=FULL").get_json()
    assert task["state"] == "COMPLETE"
    return [log["stdout"] for log in task["logs"][0]["logs"]]


def test_gateway_without_the_plugins(
    app: FlaskApp,
    client: FlaskClient,
    backend: type[FakeBackend],
    client_class: type[FakeClient],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gateway that doesn't offer the plugins behaves as before them.

    They aren't loaded or listed, no task gets stages or executors, tags
    that `tes.cache.tasks` would take are the client's own, the owner sees all
    executor logs, nothing is stored for the plugins, and their presets are
    unknown.
    """
    use_docs_backend(app, monkeypatch, backend)
    with app.app.app_context():
        plugins = get_config().plugins
    assert plugins is not None
    assert not {USAGE.plugin, CACHE.plugin} & plugins.available.keys()
    listing = client.get(f"{BASE_PATH}/plugins").get_json()
    assert listing["plugins"] == []
    assert not listing.get("presets")
    task_id, sent = submit(client, backend, **{"cache.mode": "off"})
    assert [e["command"] for e in sent["executors"]] == [["bwa", "mem"]]
    assert [i["path"] for i in sent["inputs"]] == ["/data/in"]
    assert not sent.get("volumes")
    assert sent["tags"]["cache.mode"] == "off"
    assert "stages" not in stored(mongo_client, task_id)
    finish(app, mongo_client, client_class, task_id, ["one", "two"])
    assert shown(client, task_id) == ["one", "two"]
    assert "stages" not in stored(mongo_client, task_id)
    assert mongo_client[DB]["plugin_store"].count_documents({}) == 0
    for opt_in in (USAGE, CACHE):
        response = client.post(
            f"{BASE_PATH}/tasks",
            json={**TASK, "tags": {"gateway.pipeline": opt_in.preset}},
        )
        assert response.status_code == 400


@pytest.mark.parametrize("app", [[USAGE, CACHE]], indirect=True)
def test_tasks_without_preset(
    app: FlaskApp,
    client: FlaskClient,
    backend: type[FakeBackend],
    client_class: type[FakeClient],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a gateway that offers both, tasks that choose neither don't change."""
    use_docs_backend(app, monkeypatch, backend)
    listing = client.get(f"{BASE_PATH}/plugins").get_json()
    assert {USAGE.preset, CACHE.preset} <= {
        preset["name"] for preset in listing["presets"]
    }
    task_id, sent = submit(client, backend, **{"cache.mode": "off"})
    assert [e["command"] for e in sent["executors"]] == [["bwa", "mem"]]
    assert [i["path"] for i in sent["inputs"]] == ["/data/in"]
    assert not sent.get("volumes")
    assert sent["tags"]["cache.mode"] == "off"
    finish(app, mongo_client, client_class, task_id, ["one", "two"])
    assert shown(client, task_id) == ["one", "two"]
    usage = client.get(f"{BASE_PATH}/tasks/{task_id}/usage").get_json()
    assert usage["measured"] is None
    assert mongo_client[DB]["plugin_store"].count_documents({}) == 0


@pytest.mark.parametrize("app", [[USAGE], [USAGE, CACHE]], indirect=True)
def test_measured_usage(
    app: FlaskApp,
    client: FlaskClient,
    backend: type[FakeBackend],
    client_class: type[FakeClient],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tasks of the preset report what they used, for their owner only.

    The TES instance gets the user's command wrapped, between a setup and a
    summary executor, whose logs the owner doesn't see.
    """
    use_docs_backend(app, monkeypatch, backend)
    task_id, sent = submit(client, backend, **{"gateway.pipeline": USAGE.preset})
    images = [executor["image"] for executor in sent["executors"]]
    assert images == [USAGE.image, IMAGE, USAGE.image]
    assert sent["executors"][1]["command"][-2:] == ["bwa", "mem"]
    line = marker(1)
    finish(app, mongo_client, client_class, task_id, ["setup", f"user\n{line}\n", ""])
    assert shown(client, task_id) == [f"user\n{line}\n"]
    path = f"{BASE_PATH}/tasks/{task_id}/usage"
    measured = client.get(path).get_json()["measured"]
    assert measured["measured"] == "reported by the task"
    assert measured["complete"] is True
    assert measured["cpu_seconds"] == json.loads(line.split(" ", 1)[1])["cpu_seconds"]
    assert client.get(path, headers=make_headers(OTHER_USER)).status_code == 403


@pytest.mark.parametrize("app", [[CACHE], [USAGE, CACHE]], indirect=True)
def test_repeated_tasks_counted(
    app: FlaskApp,
    client: FlaskClient,
    backend: type[FakeBackend],
    client_class: type[FakeClient],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tasks of the preset are counted, and repeats with the time they took.

    The TES instance hashes the inputs in a first executor, whose log the
    owner doesn't see, and which the stored task doesn't have. The counts are
    where the docs say, without anything that names a user or a task.
    """
    use_docs_backend(app, monkeypatch, backend)
    for _ in range(2):
        task_id, sent = submit(client, backend, **{"gateway.pipeline": CACHE.preset})
        images = [executor["image"] for executor in sent["executors"]]
        assert images == [CACHE.image, IMAGE]
        nonce = json.loads(sent["inputs"][-1]["content"])["nonce"]
        task = client.get(f"{BASE_PATH}/tasks/{task_id}?view=FULL").get_json()
        assert [executor["image"] for executor in task["executors"]] == [IMAGE]
        assert [item["path"] for item in task["inputs"]] == ["/data/in"]
        line = f"TESCACHE1 {nonce} in={'a' * 64} stop=0\n"
        finish(app, mongo_client, client_class, task_id, [line, "user"])
        assert shown(client, task_id) == ["user"]
    # the counts are per day (UTC), which may change during the test
    counts: Counter[str] = Counter()
    for entry in mongo_client[DB]["plugin_store"].find(
        {"ns": CACHE.distribution, "key": re.compile("^report:")}
    ):
        counts[entry["key"].rsplit(":", 1)[1]] += entry["n"]
    assert counts == {
        "hashed": 2,
        "repeats": 1,
        "saved_run_seconds": 3600,
        "saved_core_seconds": 7200,
    }


# Data placement for every task, as the docs require it with presets: in the
# default pipeline, and before each choice of clients, who can't add it again
PLACEMENT_FOR_ALL: dict[str, Any] = {
    "available": {
        PLACEMENT: {**OPT_IN["available"][PLACEMENT], "client_selectable": False}
    },
    "pipeline": OPT_IN["pipeline"],
    "client_pipelines": {"prepend": OPT_IN["pipeline"][:1]},
}


def urls(task: tes.Task) -> tuple[list[str], list[str]]:
    """Get the URLs of the files of a task that a TES instance got.

    Args:
        task: The task.

    Returns:
        URLs of the inputs that have one (not the plugins' own), and of the
        outputs.
    """
    return [i.url for i in task.inputs if i.url], [o.url for o in task.outputs]


@pytest.mark.parametrize("app", [[USAGE, CACHE, PLACEMENT_FOR_ALL]], indirect=True)
@pytest.mark.parametrize("opt_in", [USAGE, CACHE], ids=lambda o: o.plugin)
@pytest.mark.parametrize("refuse", [False, True], ids=["accepted", "refused"])
def test_placement_with_presets(
    app: FlaskApp,
    client: FlaskClient,
    backend: type[FakeBackend],
    client_class: type[FakeClient],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    opt_in: OptIn,
    refuse: bool,
) -> None:
    """With `tes.data.placement` prepended, presets keep the owner's directory.

    In the URLs of the first stage, of the retry without the hash step after
    the TES instance refused the task (`400`), and of the rerun without it after
    a `SYSTEM_ERROR`. The plugin `tes.metrics.usage` asks for neither. Each time,
    the placement plugin gets the URLs as the client wrote them, and maps them: it
    isn't the mapping of an earlier attempt that is sent again.
    """
    use_docs_backend(app, monkeypatch, backend)
    sent: list[tes.Task] = []
    placed: list[tuple[list[str], list[str]]] = []
    place = Placement.on_forward

    def on_forward(self: Placement, outbound: Any, ctx: Any) -> None:
        """Record the URLs that the placement plugin gets, and run it."""
        placed.append(
            (
                [i["url"] for i in outbound.payload["inputs"] if i.get("url")],
                [o["url"] for o in outbound.payload["outputs"]],
            )
        )
        place(self, outbound, ctx)

    monkeypatch.setattr(Placement, "on_forward", on_forward)
    forward = backend.forward
    response = requests.Response()
    response.status_code = 400

    def record(self: Any, outbound: Any, task: tes.Task, **kwargs: Any) -> Any:
        """Record the task, and refuse the first one if `refuse` is set."""
        sent.append(task)
        if refuse and len(sent) == 1:
            raise requests.HTTPError(response=response)
        return forward(self, outbound, task=task, **kwargs)

    monkeypatch.setattr(backend, "forward", record)
    created = client.post(
        f"{BASE_PATH}/tasks",
        json={
            **TASK,
            "inputs": [{**TASK["inputs"][0], "url": "s3://node-a-work/run/in"}],
            "outputs": [{**TASK["outputs"][0], "url": "s3://node-b-work/run/out"}],
            "tags": {"gateway.pipeline": opt_in.preset},
        },
    )
    retried = refuse and opt_in is CACHE
    assert created.status_code == (503 if refuse and opt_in is USAGE else 200)
    own = directory(USER)
    expected = ([f"s3://node-a-work/{own}/run/in"], [f"s3://node-b-work/{own}/run/out"])
    assert [urls(task) for task in sent] == [expected] * (2 if retried else 1)
    written = (["s3://node-a-work/run/in"], ["s3://node-b-work/run/out"])
    assert placed == [written] * len(sent)
    assert opt_in.image in {executor.image for executor in sent[0].executors}
    if retried:
        assert [executor.image for executor in sent[1].executors] == [IMAGE]
    if refuse or opt_in is USAGE:
        return

    rerun: list[tes.Task] = []

    def send_stage(self: Any, outbound: Any, task: tes.Task, **kwargs: Any) -> Any:
        """Record the next stage, and accept it."""
        rerun.append(task)
        return "remote-2", None

    monkeypatch.setattr(client_class, "forward", send_stage, raising=False)
    polls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        task__track_task_progress,
        "apply_async",
        lambda **kwargs: polls.append(kwargs),
    )
    client_class.states = ["SYSTEM_ERROR"]
    content = next(i.content for i in sent[0].inputs if i.content)
    line = f"TESCACHE1 {json.loads(content)['nonce']} in={'a' * 64} stop=0\n"
    task_id = created.get_json()["id"]
    placed.clear()
    finish(app, mongo_client, client_class, task_id, [line])
    assert [urls(task) for task in rerun] == [expected]
    assert placed == [written]
    assert [executor.image for executor in rerun[0].executors] == [IMAGE]
    assert len(polls) == 1
    document = stored(mongo_client, task_id)
    assert document["stages"]["number"] == 1
    assert document["task"]["inputs"][0]["url"] == "s3://node-a-work/run/in"
