"""Tests for the resources of the Helm chart (`deployment/`).

Most resources are rendered by FOCA's library chart foca-common, which has
tests of its own; these tests check the app's settings, values and checks,
the app's own templates (Flower) and how the chart fits the image.
"""

import hashlib
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import tarfile
import typing
from typing import Any

from foca.models.config import SecurityConfig
from foca.plugins.config import PluginsConfig
import pydantic
import pytest
import yaml

from pro_tes import celery_worker
from tests.ga4gh.tes.test_data_placement import check_example, yaml_example
from tests.ga4gh.tes.test_energy_label import HEADING as ENERGY_LABELS
from tests.ga4gh.tes.test_energy_label import check_example as check_energy_labels
from tests.ga4gh.tes.test_executor_plugins import CACHE, USAGE, OptIn
from tests.ga4gh.tes.test_executor_plugins import (
    check_example as check_executor_plugin,
)
from tests.helm import (
    APP,
    BROKER,
    BROKER_SECRET,
    CHART,
    FLOWER,
    HELM,
    MONGODB,
    MONGODB_SECRET,
    WORKER,
    Manifest,
    render,
    render_notes,
    render_with,
)

ROOT = Path(__file__).resolve().parents[1]
# Default image tag
APP_VERSION = yaml.safe_load((CHART / "Chart.yaml").read_text())["appVersion"]
NO_INGRESS = ("--set", "protes.ingress.enabled=false")
FLOWER_ON = (
    "--set",
    "flower.enabled=true",
    "--set",
    "flower.existingSecret=flower",
)
# A credential for TES instances from a Secret
EXTRA_ENV = {
    "name": "TES_PASSWORD",
    "valueFrom": {"secretKeyRef": {"name": "tes", "key": "password"}},
}
WITH_EXTRA_ENV = ("--set-json", f"protes.extraEnv={json.dumps([EXTRA_ENV])}")

# Rendered manifests, by kind and name
Docs = dict[tuple[str, str], Manifest]

pytestmark = pytest.mark.skipif(HELM is None, reason="helm not installed")


def _render(*args: str, **kwargs: Any) -> Docs:
    """Render the chart and index the documents by kind and name.

    Args:
        args: Arguments of `helm template`.
        kwargs: Keyword arguments of `tests.helm.render()`.

    Returns:
        The rendered manifests, by kind and name.
    """
    return {
        (doc["kind"], doc["metadata"]["name"]): doc
        for doc in render("--set", "hostName=tes.example.org", *args, **kwargs)
    }


def _render_error(*args: str, **kwargs: Any) -> str:
    """Render the chart, expecting it to fail.

    Args:
        args: Arguments of `helm template`.
        kwargs: Keyword arguments of `tests.helm.render()`.

    Returns:
        The error output of Helm.
    """
    with pytest.raises(subprocess.CalledProcessError) as exc:
        _render(*args, **kwargs)
    stderr: str = exc.value.stderr
    return stderr


def _pod(docs: Docs, kind: str, name: str) -> dict[str, Any]:
    """Get the pod spec of a workload.

    Args:
        docs: Rendered manifests.
        kind: Kind of the workload, e.g., `Deployment`.
        name: Name of the workload.

    Returns:
        The pod spec.
    """
    pod: dict[str, Any] = docs[(kind, name)]["spec"]["template"]["spec"]
    return pod


def _container(docs: Docs, name: str) -> dict[str, Any]:
    """Get the container of a Deployment.

    Args:
        docs: Rendered manifests.
        name: Name of the Deployment.

    Returns:
        The (only) container of the Deployment's pods.
    """
    (container,) = _pod(docs, "Deployment", name)["containers"]
    return container


def _env(container: dict[str, Any]) -> dict[str, Any]:
    """Get the environment variables of a container.

    Args:
        container: Container spec.

    Returns:
        The variables (without their names), by name.
    """
    return {var["name"]: var for var in container.get("env", [])}


def _secret_refs(container: dict[str, Any]) -> dict[str, tuple[str, str]]:
    """Map environment variables to the Secret keys they are taken from.

    Args:
        container: Container spec.

    Returns:
        Name and key of the Secret, by environment variable.
    """
    return {
        name: (
            var["valueFrom"]["secretKeyRef"]["name"],
            var["valueFrom"]["secretKeyRef"]["key"],
        )
        for name, var in _env(container).items()
        if "secretKeyRef" in var.get("valueFrom", {})
    }


def _overlay(docs: Docs) -> dict[str, Any]:
    """Get the config overlay of the app.

    Args:
        docs: Rendered manifests.

    Returns:
        The config overlay.
    """
    overlay: dict[str, Any] = yaml.safe_load(
        docs[("ConfigMap", f"{APP}-config")]["data"]["overlay.yaml"]
    )
    return overlay


def _labels(docs: Docs, kind: str, name: str) -> dict[str, str]:
    """Get the pod labels of a workload.

    Args:
        docs: Rendered manifests.
        kind: Kind of the workload.
        name: Name of the workload.

    Returns:
        The labels of the workload's pods.
    """
    labels: dict[str, str] = docs[(kind, name)]["spec"]["template"]["metadata"][
        "labels"
    ]
    return labels


def _library_file(name: str) -> bytes:
    """Read a file of the library chart, as packaged into `charts/`.

    Args:
        name: Path of the file within the library chart.

    Returns:
        The file's contents.
    """
    chart = yaml.safe_load((CHART / "Chart.yaml").read_text())
    (dependency,) = chart["dependencies"]
    archive = CHART / "charts" / f"foca-common-{dependency['version']}.tgz"
    with tarfile.open(archive) as package:
        member = package.extractfile(f"foca-common/{name}")
        assert member is not None
        return member.read()


def test_resources_default() -> None:
    """By default, the app, the worker, MongoDB and the broker are deployed.

    Flower is not; neither is an HTTPRoute or a Route.
    """
    docs = _render()
    assert {(kind, name) for kind, name in docs if kind != "NetworkPolicy"} == {
        ("ConfigMap", f"{APP}-config"),
        ("Deployment", APP),
        ("Service", APP),
        ("Ingress", APP),
        ("Deployment", WORKER),
        ("ConfigMap", f"{MONGODB}-init-script"),
        ("Deployment", MONGODB),
        ("PersistentVolumeClaim", MONGODB),
        ("Service", MONGODB),
        ("ConfigMap", f"{BROKER}-config"),
        ("PersistentVolumeClaim", BROKER),
        ("Service", BROKER),
        ("StatefulSet", BROKER),
    }
    assert not any(name.startswith(FLOWER) for _, name in docs)


def test_image_defaults_to_app_version() -> None:
    """Without a tag, the app and the worker run the image of `appVersion`.

    That is `latest` (the latest commit on `dev`) for the chart in the
    repository.
    """
    docs = _render()
    image = f"elixircloud/protes:{APP_VERSION}"
    assert _container(docs, APP)["image"] == image
    assert _container(docs, WORKER)["image"] == image


# Chart versions are SemVer, app versions PEP 440; the release workflow maps
# them
@pytest.mark.parametrize(
    ("chart_version", "app_version"),
    [("1.2.3", "1.2.3"), ("1.2.3-rc1", "1.2.3rc1")],
)
def test_image_of_packaged_chart(
    tmp_path: Path, chart_version: str, app_version: str
) -> None:
    """Packaged charts deploy the image of their `appVersion`.

    The release workflow sets it to the version of the release.
    """
    assert HELM is not None
    subprocess.run(  # noqa: S603 (argument list, no shell)
        [
            HELM,
            "package",
            str(CHART),
            "--version",
            chart_version,
            "--app-version",
            app_version,
            "-d",
            str(tmp_path),
        ],
        capture_output=True,
        check=True,
    )
    package = tmp_path / f"protes-{chart_version}.tgz"
    docs = {
        (doc["kind"], doc["metadata"]["name"]): doc
        for doc in render("--set", "hostName=x", chart=package)
    }
    assert _container(docs, APP)["image"] == f"elixircloud/protes:{app_version}"
    # Packaged charts include the library chart, so they install offline
    with tarfile.open(package) as archive:
        member = archive.extractfile("protes/charts/foca-common/Chart.yaml")
        assert member is not None
        library = yaml.safe_load((CHART / "Chart.lock").read_text())["dependencies"][0]
        assert yaml.safe_load(member.read())["version"] == library["version"]


def test_image_set() -> None:
    """The image and its tag can be set, for the app and the worker."""
    docs = _render("--set", "protes.image=registry.example.org/protes:1.0")
    assert _container(docs, APP)["image"] == "registry.example.org/protes:1.0"
    assert _container(docs, WORKER)["image"] == "registry.example.org/protes:1.0"
    docs = _render("--set-string", "protes.tag=20261023")
    assert _container(docs, WORKER)["image"] == "elixircloud/protes:20261023"


def test_library_dependency() -> None:
    """The chart's templates are those of a released FOCA library chart.

    The library chart foca-common is pinned to a version of its OCI
    repository, locked in `Chart.lock`, and its archive to the digest in
    `charts.sha256`, which CI checks; the schema is that of this version.
    """
    chart = yaml.safe_load((CHART / "Chart.yaml").read_text())
    (dependency,) = chart["dependencies"]
    assert dependency["name"] == "foca-common"
    assert dependency["repository"] == "oci://ghcr.io/elixir-cloud-aai/charts"
    assert re.fullmatch(r"\d+\.\d+\.\d+", dependency["version"])
    lock = yaml.safe_load((CHART / "Chart.lock").read_text())
    assert lock["dependencies"] == [dependency]
    archive = f"charts/foca-common-{dependency['version']}.tgz"
    digest, name = (CHART / "charts.sha256").read_text().split()
    assert name == archive
    assert hashlib.sha256((CHART / archive).read_bytes()).hexdigest() == digest
    library = yaml.safe_load(_library_file("Chart.yaml"))
    assert (library["name"], library["version"]) == (
        "foca-common",
        dependency["version"],
    )
    schema = json.loads((CHART / "values.schema.json").read_text())
    assert f"foca-common {dependency['version']} " in schema["$comment"]


def test_schema_of_library() -> None:
    """The values schema is that of the library chart, with the app's values.

    That is the library's `app-values.schema.json`, with the app's key
    (`protes`, the library's app values, with the types of `value` and
    `valueFrom` of `extraEnv`, which the library leaves open), the TES
    backends (`tes`), and stricter schemas of the library's Flower
    (`flower`), public URL (`publicUrl`) and plugins (`plugins`), which the
    app renders itself.
    """
    library = json.loads(_library_file("app-values.schema.json"))
    schema = json.loads((CHART / "values.schema.json").read_text())
    assert schema["$defs"] == library["$defs"]
    properties = dict(schema["properties"])
    library_properties = dict(library["properties"])
    app = properties.pop("protes")
    assert app["allOf"][0] == {"$ref": "#/$defs/app"}
    assert app["allOf"][1] == {
        "properties": {
            "extraEnv": {
                "items": {
                    "properties": {
                        "value": {"type": "string"},
                        "valueFrom": {"type": "object"},
                    }
                }
            }
        }
    }
    values = yaml.safe_load((CHART / "values.yaml").read_text())
    flower = properties.pop("flower")["properties"]
    assert set(flower) == set(values["flower"])
    assert set(flower) == set(library_properties.pop("flower")["properties"])
    assert set(properties.pop("tes")["properties"]) == {"backends"}
    assert set(properties.pop("plugins")["properties"]) == set(values["plugins"])
    assert library_properties.pop("plugins")["type"] == "object"
    assert properties.pop("publicUrl")["type"] == "string"
    assert library_properties.pop("publicUrl")["type"] == "string"
    assert properties == library_properties
    assert {key: schema[key] for key in ("$schema", "type")} == {
        key: library[key] for key in ("$schema", "type")
    }


def test_values_of_library() -> None:
    """The values have all keys of the library's values (of the petstore).

    The library chart has no values of its own; the app chart must have all
    of them with their defaults (cf. "Values" in FOCA's chart docs).
    """
    values = yaml.safe_load((CHART / "values.yaml").read_text())
    schema = json.loads(_library_file("app-values.schema.json"))
    for key in schema["properties"]:
        assert key in values, key
    app = schema["$defs"]["app"]["properties"]
    assert set(app) <= set(values["protes"])


# The custom config that the chart sets by default
# (pages of the view `FULL` within the memory limit, for 4 threads)
FULL_PAGE_DEFAULT = {
    "controllers": {
        "list_tasks": {"max_page_size_full": 6, "max_page_bytes_full": 4194304}
    }
}


def test_config_overlay() -> None:
    """The overlay connects to the release's MongoDB, and has the config."""
    overlay = _overlay(
        _render("--set", "config.custom.controllers.list_tasks.default_page_size=8")
    )
    assert overlay["db"] == {"host": MONGODB}
    assert overlay["custom"] == {
        "controllers": {
            "list_tasks": {
                **FULL_PAGE_DEFAULT["controllers"]["list_tasks"],
                "default_page_size": 8,
            }
        }
    }
    assert overlay["security"]["auth"]["issuers"] == ["https://login.example.org/oidc/"]


def test_worker() -> None:
    """The worker runs the app's Celery worker, with the app's settings.

    It has the app's image, config overlay, MongoDB credentials, broker URL
    and security contexts.
    """
    docs = _render()
    app = _container(docs, APP)
    worker = _container(docs, WORKER)
    module = worker["command"][worker["command"].index("--app") + 1]
    assert worker["command"][:2] == ["celery", "--app"]
    assert importlib.util.find_spec(module) is not None
    assert "worker" in worker["command"]
    assert worker["image"] == app["image"]
    assert worker["securityContext"] == app["securityContext"]
    refs = _secret_refs(worker)
    assert refs == {
        "MONGO_USERNAME": (MONGODB_SECRET, "username"),
        "MONGO_PASSWORD": (MONGODB_SECRET, "password"),
        "CELERY_BROKER_URL": (BROKER_SECRET, "broker-url"),
        "CELERY_RESULT_BACKEND": (BROKER_SECRET, "result-backend"),
    }
    assert _secret_refs(app) == refs
    assert _env(worker)["FOCA_CONFIG_OVERLAY"] == _env(app)["FOCA_CONFIG_OVERLAY"]


def test_worker_prefetch() -> None:
    """The worker reserves enough messages for polls held until they are due.

    With RabbitMQ 4, the window stays at concurrency x prefetch multiplier
    (Celery can't raise it for held scheduled polls), so two backed-off
    tasks must not fill it (cf. issues #543 and #548); the chart passes the
    worker's own default explicitly, so that operators see it in
    `worker.command`.
    """
    command = _container(_render(), WORKER)["command"]
    options = dict(
        arg.removeprefix("--").split("=", 1) for arg in command if "=" in arg
    )
    assert "prefetch-multiplier" in options, command
    assert int(options["prefetch-multiplier"]) == celery_worker.PREFETCH_MULTIPLIER


@pytest.mark.parametrize("probe", ["readinessProbe", "livenessProbe"])
def test_worker_probes(probe: str) -> None:
    """The worker is probed by default: it must answer a ping of Celery.

    The probes ping the pod's own worker (Celery's default node name is
    `celery@<hostname>`, the pod's name) through the broker of the worker's
    `CELERY_BROKER_URL`, without creating the app (which would connect to
    MongoDB), and give the check, which starts Python, more time than Celery
    waits for the answer.
    """
    worker = _container(_render(), WORKER)
    spec = worker[probe]
    shell, flag, script = spec["exec"]["command"]
    assert (shell, flag) == ("sh", "-c")
    assert script == (
        'exec celery inspect ping --destination "celery@${HOSTNAME}" --timeout 10'
    )
    assert "CELERY_BROKER_URL" in _env(worker)
    assert spec["timeoutSeconds"] > 10
    assert spec["periodSeconds"] >= 30


def test_worker_liveness_tolerates_outages() -> None:
    """The worker is restarted only after it didn't answer for 10 minutes.

    So that a short outage of the broker, through which the probes ping the
    worker, doesn't restart it, and it gets time to start before the first
    check.
    """
    worker = _container(_render(), WORKER)
    liveness = worker["livenessProbe"]
    assert liveness["periodSeconds"] * liveness["failureThreshold"] >= 600
    assert liveness["initialDelaySeconds"] >= 60


@pytest.mark.parametrize("probe", ["readinessProbe", "livenessProbe"])
def test_worker_probe_disabled(probe: str) -> None:
    """A worker probe can be turned off with `null`."""
    docs = _render("--set", f"worker.{probe}=null")
    assert probe not in _container(docs, WORKER)


@pytest.mark.parametrize("probe", ["readinessProbe", "livenessProbe"])
def test_worker_probe_override(probe: str) -> None:
    """A worker probe of another type replaces the default once `exec` is null.

    Helm merges the values into the default probe, so its other settings
    (e.g., `periodSeconds`) are kept unless set too.
    """
    docs = _render(
        "--set",
        f"worker.{probe}.exec=null",
        "--set-json",
        f'worker.{probe}.tcpSocket={{"port": 5672}}',
        "--set",
        f"worker.{probe}.periodSeconds=7",
    )
    spec = _container(docs, WORKER)[probe]
    assert "exec" not in spec
    assert spec["tcpSocket"] == {"port": 5672}
    assert spec["periodSeconds"] == 7


@pytest.mark.parametrize("probe", ["readinessProbe", "livenessProbe"])
def test_worker_probe_empty_is_default(probe: str) -> None:
    """An empty worker probe (the former default value) renders the default."""
    default = _container(_render(), WORKER)[probe]
    docs = _render("--set-json", f"worker.{probe}={{}}")
    assert _container(docs, WORKER)[probe] == default


@pytest.mark.parametrize("probe", ["readinessProbe", "livenessProbe"])
def test_worker_probe_command_override(probe: str) -> None:
    """An `exec` command of the values replaces the default's, keeping its timings."""
    default = _container(_render(), WORKER)[probe]
    docs = _render("--set-json", f'worker.{probe}.exec.command=["true"]')
    spec = _container(docs, WORKER)[probe]
    assert spec["exec"] == {"command": ["true"]}
    assert {k: v for k, v in spec.items() if k != "exec"} == {
        k: v for k, v in default.items() if k != "exec"
    }


@pytest.mark.parametrize("probe", ["readinessProbe", "livenessProbe"])
def test_worker_probe_no_handler(probe: str) -> None:
    """A worker probe left without a handler (only `exec: null`) fails."""
    error = _render_error("--set", f"worker.{probe}.exec=null")
    assert f"worker.{probe} has no handler" in error
    assert f"set worker.{probe} to null for no probe" in error


@pytest.mark.parametrize("handler", ["httpGet", "tcpSocket", "grpc"])
@pytest.mark.parametrize("probe", ["readinessProbe", "livenessProbe"])
def test_worker_probe_two_handlers(probe: str, handler: str) -> None:
    """A worker probe with a second handler besides the default `exec` fails.

    Kubernetes accepts one handler per probe; Helm merges the values into
    the default probe, so another handler needs `exec: null` (foca-common's
    check, from 0.6.0 on).
    """
    error = _render_error("--set-json", f'worker.{probe}.{handler}={{"port": 8080}}')
    assert f"worker.{probe} has more than one handler (exec, {handler})" in error
    assert f"worker.{probe}.exec: null" in error


def test_worker_disabled() -> None:
    """The worker can be disabled, e.g., for one run elsewhere."""
    docs = _render("--set", "worker.enabled=false")
    assert ("Deployment", WORKER) not in docs
    assert "CELERY_BROKER_URL" in _env(_container(docs, APP))


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"mongodb_secret": None}, "mongodb.auth.existingSecret must be set"),
        ({"broker_secret": None}, "broker.existingSecret must be set"),
    ],
)
def test_secrets_required(kwargs: dict[str, Any], error: str) -> None:
    """Rendering fails without the Secrets of MongoDB and the broker.

    The chart creates no Secrets, so no credentials have defaults.
    """
    assert error in _render_error(**kwargs)


def test_no_secrets_rendered() -> None:
    """The chart renders no Secrets, also with Flower."""
    docs = _render(*FLOWER_ON, *WITH_EXTRA_ENV)
    assert not [name for kind, name in docs if kind == "Secret"]


def test_extra_env() -> None:
    """`protes.extraEnv` is added to the app's and the worker's containers.

    Only to theirs: not to MongoDB's, the broker's or Flower's.
    """
    docs = _render(*FLOWER_ON, *WITH_EXTRA_ENV)
    default = _render(*FLOWER_ON)
    for name in (APP, WORKER):
        env = _container(docs, name)["env"]
        assert env == [*_container(default, name)["env"], EXTRA_ENV]
    for name in (MONGODB, FLOWER):
        assert EXTRA_ENV["name"] not in _env(_container(docs, name))
    (broker,) = _pod(docs, "StatefulSet", BROKER)["containers"]
    assert EXTRA_ENV["name"] not in _env(broker)
    # The Deployments are otherwise unchanged
    for name in (APP, WORKER):
        docs[("Deployment", name)]["spec"]["template"]["spec"]["containers"][0][
            "env"
        ].pop()
        assert docs[("Deployment", name)] == default[("Deployment", name)]


def test_reserved_env() -> None:
    """The variables reserved for the chart are those it sets.

    In the app's and the worker's containers, so that `protes.extraEnv`
    can't set any of them again; and `MONGO_DBNAME`, which would move the
    app to a database that the chart does not provision.
    """
    template = (
        "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: reserved-test\n"
        'data:\n  names: {{ include "protes.reservedEnv" . | quote }}\n'
    )
    docs = render_with(
        {"reserved-test.yaml": template},
        "--set",
        "hostName=x",
        "--set",
        "pluginStore.existingSecret=store-key",
    )
    (configmap,) = [doc for doc in docs if doc["metadata"]["name"] == "reserved-test"]
    reserved = set(json.loads(configmap["data"]["names"]))
    indexed = {(doc["kind"], doc["metadata"]["name"]): doc for doc in docs}
    names = {
        name
        for container in (APP, WORKER)
        for name in _env(_container(indexed, container))
    }
    assert names | {"MONGO_DBNAME"} == reserved


def test_extra_env_worker_disabled() -> None:
    """`protes.extraEnv` doesn't render a worker that is disabled."""
    docs = _render(*WITH_EXTRA_ENV, "--set", "worker.enabled=false")
    assert ("Deployment", WORKER) not in docs
    assert EXTRA_ENV["name"] in _env(_container(docs, APP))


@pytest.mark.parametrize(
    ("env", "error"),
    [
        (
            [{"name": "CELERY_BROKER_URL", "value": "x"}],
            "protes.extraEnv must not set CELERY_BROKER_URL",
        ),
        (
            [{"name": "MONGO_PASSWORD", "value": "x"}],
            "protes.extraEnv must not set MONGO_PASSWORD",
        ),
        (
            [{"name": "MONGO_DBNAME", "value": "x"}],
            "protes.extraEnv must not set MONGO_DBNAME",
        ),
        (
            [{"name": "PORT", "value": "8081"}],
            "protes.extraEnv must not set PORT",
        ),
        (
            [{"name": "MONGO_URI", "value": "mongodb://u:p@h/x"}],
            "protes.extraEnv must take MONGO_URI from a Secret",
        ),
        ([{"name": "A", "value": 8080}], "/protes/extraEnv/0/value"),
        ([{"name": "A", "valueFrom": "x"}], "/protes/extraEnv/0/valueFrom"),
        (
            [{"name": "FOCA_PLUGINS_STORE_KEY_SECRET", "value": "x"}],
            "protes.extraEnv must not set FOCA_PLUGINS_STORE_KEY_SECRET",
        ),
        (
            [{"name": "A", "value": "1"}, {"name": "A", "value": "2"}],
            "protes.extraEnv sets A more than once",
        ),
        ([{"value": "x"}], "extraEnv"),
        ({"name": "A"}, "extraEnv"),
    ],
)
def test_extra_env_invalid(env: Any, error: str) -> None:
    """Rendering fails for variables set by the chart, or set twice."""
    assert error in _render_error("--set-json", f"protes.extraEnv={json.dumps(env)}")


# A read-only volume of the operator's, e.g., a GeoIP database on a claim
EXTRA_VOLUME = {
    "name": "geoip",
    "persistentVolumeClaim": {"claimName": "geoip", "readOnly": True},
}
EXTRA_VOLUME_MOUNT = {"name": "geoip", "mountPath": "/data/geoip", "readOnly": True}
WITH_EXTRA_VOLUMES = (
    "--set-json",
    f"protes.extraVolumes={json.dumps([EXTRA_VOLUME])}",
    "--set-json",
    f"protes.extraVolumeMounts={json.dumps([EXTRA_VOLUME_MOUNT])}",
)


def test_no_extra_volumes() -> None:
    """By default, the app and the worker have only the chart's volumes."""
    docs = _render()
    for name in (APP, WORKER):
        pod = _pod(docs, "Deployment", name)
        assert [volume["name"] for volume in pod["volumes"]] == ["config", "tmp"]
        mounts = _container(docs, name)["volumeMounts"]
        assert [mount["name"] for mount in mounts] == ["config", "tmp"]


def test_extra_volumes() -> None:
    """`protes.extraVolumes` and `extraVolumeMounts` go to the app and the worker.

    After the chart's volumes and mounts; not to MongoDB, the broker or
    Flower. The worker gets the app's, as `worker.extraVolumes` and
    `worker.extraVolumeMounts` are not set by default.
    """
    docs = _render(*FLOWER_ON, *WITH_EXTRA_VOLUMES)
    default = _render(*FLOWER_ON)
    for name in (APP, WORKER):
        assert _pod(docs, "Deployment", name)["volumes"] == [
            *_pod(default, "Deployment", name)["volumes"],
            EXTRA_VOLUME,
        ]
        assert _container(docs, name)["volumeMounts"] == [
            *_container(default, name)["volumeMounts"],
            EXTRA_VOLUME_MOUNT,
        ]
    for kind, name in (
        ("Deployment", MONGODB),
        ("Deployment", FLOWER),
        ("StatefulSet", BROKER),
    ):
        assert EXTRA_VOLUME not in _pod(docs, kind, name).get("volumes", [])


def test_extra_volumes_worker_opt_out() -> None:
    """`worker.extraVolumes: []` keeps the app's volumes out of the worker.

    The worker runs no plugins (unless one defines the hook
    `on_task_finished`), so it needs no mount of their data, and a
    claim that only the app mounts can be `ReadWriteOnce`.
    """
    docs = _render(*WITH_EXTRA_VOLUMES, "--set-json", "worker.extraVolumes=[]")
    default = _render()
    assert _pod(docs, "Deployment", WORKER) == _pod(default, "Deployment", WORKER)
    assert EXTRA_VOLUME in _pod(docs, "Deployment", APP)["volumes"]


def test_geoip_volume_values(tmp_path: Path) -> None:
    """The README's values mount a GeoIP database for distance routing.

    Read-only, in the app only (the worker runs no plugins), at the
    directory of the database that the offline provider of
    `tes.routing.distance` reads.

    Args:
        tmp_path: Directory for the values file.
    """
    readme = (CHART / "README.md").read_text()
    heading = "\n## Volumes of your own\n"
    _, found, section = readme.partition(heading)
    assert found, f"No section {heading.strip()!r} in deployment/README.md"
    section = section.split("\n## ", 1)[0]
    match = re.search(r"```yaml\n(.*?)```", section, re.DOTALL)
    assert match, "No values for a GeoIP database in deployment/README.md"
    values = tmp_path / "geoip.yaml"
    values.write_text(match.group(1))
    docs = _render("--values", str(values))
    (volume,) = [
        volume
        for volume in _pod(docs, "Deployment", APP)["volumes"]
        if volume["name"] == "geoip"
    ]
    assert volume["persistentVolumeClaim"]["readOnly"] is True
    (mount,) = [
        mount
        for mount in _container(docs, APP)["volumeMounts"]
        if mount["name"] == "geoip"
    ]
    assert mount["readOnly"] is True
    assert _pod(docs, "Deployment", WORKER) == _pod(_render(), "Deployment", WORKER)
    distance = _overlay(docs)["plugins"]["available"]["tes.routing.distance"]
    assert distance["config"]["provider"] == "offline"
    database = Path(distance["config"]["database"])
    assert database.parent == Path(mount["mountPath"])
    steps = _overlay(docs)["plugins"]["pipeline"]
    assert [a["plugin"] for a in steps[0]["alternatives"]] == [
        "tes.routing.distance",
        "generic.routing.random",
    ]


def test_data_placement_values(tmp_path: Path) -> None:
    """The README's values enable the data placement plugin (#615).

    The chart renders the plugin's `config` as it is and its store settings
    in snake_case, into a `plugins` section that passes the checks of the
    example of the docs (`check_example`).

    Args:
        tmp_path: Directory for the values file.
    """
    example = yaml_example(CHART / "README.md", "### Data placement (opt-in)")
    values = tmp_path / "placement.yaml"
    values.write_text(yaml.safe_dump(example))
    plugins = _overlay(_render("--values", str(values)))["plugins"]
    store = plugins["available"]["tes.data.placement"]["store"]
    assert store == {
        re.sub(r"[A-Z]", lambda m: f"_{m.group().lower()}", key): value
        for key, value in example["plugins"]["available"]["tes.data.placement"][
            "store"
        ].items()
    }
    check_example(plugins)


def test_energy_label_values(tmp_path: Path) -> None:
    """The README's values enable the energy label plugin (#640).

    They render a config that passes the checks of the example of the docs,
    and pass the key secret of the plugin store, which the plugin needs, to
    the app and the worker.

    Args:
        tmp_path: Directory for the values file.
    """
    values = tmp_path / "energy-label.yaml"
    values.write_text(yaml.safe_dump(yaml_example(CHART / "README.md", ENERGY_LABELS)))
    docs = _render("--values", str(values))
    check_energy_labels(_overlay(docs))
    for name in (APP, WORKER):
        assert "FOCA_PLUGINS_STORE_KEY_SECRET" in _secret_refs(_container(docs, name))


@pytest.mark.parametrize(
    ("opt_in", "heading"),
    [(USAGE, "#### Measured usage"), (CACHE, "#### Counting repeated tasks")],
    ids=lambda value: getattr(value, "plugin", None),
)
def test_executor_plugin_values(opt_in: OptIn, heading: str, tmp_path: Path) -> None:
    """The README's values offer the plugins that add executors (#665).

    They render a config that passes the checks of the example of the docs. Only
    `tes.cache.tasks` needs the key secret of the plugin store, in the app and
    the worker.

    Args:
        opt_in: The plugin.
        heading: Heading of its example in the README.
        tmp_path: Directory for the values file.
    """
    values = tmp_path / "values.yaml"
    values.write_text(yaml.safe_dump(yaml_example(CHART / "README.md", heading)))
    docs = _render("--values", str(values))
    check_executor_plugin(opt_in, _overlay(docs))
    # also merged with values that list TES instances in `tes.backends`
    tes = {"type": "ga4gh-tes", "url": "https://tes-b.example.org", "auth": "none"}
    deployment = tmp_path / "deployment.yaml"
    deployment.write_text(yaml.safe_dump({"tes": {"backends": [tes]}}))
    _render("--values", str(deployment), "--values", str(values))
    for name in (APP, WORKER):
        refs = _secret_refs(_container(docs, name))
        assert ("FOCA_PLUGINS_STORE_KEY_SECRET" in refs) == (opt_in is CACHE)


@pytest.mark.parametrize(
    ("volumes", "mounts", "error"),
    [
        ([{"name": "config", "emptyDir": {}}], [], "/protes/extraVolumes/0/name"),
        (
            [EXTRA_VOLUME],
            [{**EXTRA_VOLUME_MOUNT, "mountPath": "/tmp"}],  # noqa: S108 (a path in the pod)
            "/tmp",  # noqa: S108 (a path in the pod)
        ),
        (
            [EXTRA_VOLUME],
            [{**EXTRA_VOLUME_MOUNT, "mountPath": "/etc/protes/geoip"}],
            "/etc/protes",
        ),
        ([], [EXTRA_VOLUME_MOUNT], "geoip"),
    ],
)
def test_extra_volumes_invalid(
    volumes: list[dict[str, Any]], mounts: list[dict[str, Any]], error: str
) -> None:
    """Rendering fails for the chart's volumes and paths, and unknown volumes.

    The chart mounts the config overlay at `/etc/protes` and an `emptyDir`
    at `/tmp` (foca-common's checks; the schema refuses the names first).
    """
    stderr = _render_error(
        "--set-json",
        f"protes.extraVolumes={json.dumps(volumes)}",
        "--set-json",
        f"protes.extraVolumeMounts={json.dumps(mounts)}",
    )
    assert "extraVolume" in stderr
    assert error in stderr


def test_autoscaling() -> None:
    """With `protes.autoscaling.enabled`, an HPA scales the app's Deployment.

    The Deployment then sets no `replicas`, which the HPA owns; none is
    rendered by default.
    """
    assert not [kind for kind, _ in _render() if kind == "HorizontalPodAutoscaler"]
    docs = _render("--set", "protes.autoscaling.enabled=true")
    hpa = docs[("HorizontalPodAutoscaler", APP)]
    assert hpa["spec"]["scaleTargetRef"]["name"] == APP
    assert "replicas" not in docs[("Deployment", APP)]["spec"]


def test_extra_env_from() -> None:
    """`protes.extraEnvFrom` goes to the app's and the worker's containers."""
    source = {"secretRef": {"name": "tes-credentials"}}
    docs = _render("--set-json", f"protes.extraEnvFrom={json.dumps([source])}")
    for name in (APP, WORKER):
        assert _container(docs, name)["envFrom"] == [source]
    assert "envFrom" not in _container(_render(), APP)


def test_rollout_on_secrets() -> None:
    """`protes.rolloutOnSecrets` renders nothing without a cluster to read.

    `helm template` can't read Secrets (Helm's `lookup`), so no checksum
    annotation is rendered and nothing fails; with a cluster, the library
    adds `checksum/secrets` (tested in foca-common).
    """
    docs = _render("--set-json", 'protes.rolloutOnSecrets=["tes-credentials"]')
    for name in (APP, WORKER):
        annotations = docs[("Deployment", name)]["spec"]["template"]["metadata"][
            "annotations"
        ]
        assert "checksum/secrets" not in annotations
    assert "rolloutOnSecrets" in _render_error(
        "--set-json", 'protes.rolloutOnSecrets="x"'
    )


def test_topology_spread_constraints() -> None:
    """`protes.topologySpreadConstraints` spread the app's pods.

    Their `labelSelector` defaults to the app's pods; none by default.
    """
    constraint = {
        "maxSkew": 1,
        "topologyKey": "topology.kubernetes.io/zone",
        "whenUnsatisfiable": "ScheduleAnyway",
    }
    docs = _render(
        "--set-json", f"protes.topologySpreadConstraints={json.dumps([constraint])}"
    )
    (rendered,) = _pod(docs, "Deployment", APP)["topologySpreadConstraints"]
    assert rendered == {
        **constraint,
        "labelSelector": {"matchLabels": _labels(docs, "Deployment", APP)},
    }
    assert "topologySpreadConstraints" not in _pod(_render(), "Deployment", APP)


@pytest.mark.parametrize(
    ("kind", "annotation"),
    [
        (None, "cert-manager.io/cluster-issuer"),
        ("ClusterIssuer", "cert-manager.io/cluster-issuer"),
        ("Issuer", "cert-manager.io/issuer"),
    ],
)
def test_ingress_issuer_kind(kind: str | None, annotation: str) -> None:
    """`protes.ingress.https.issuerKind` chooses cert-manager's issuer kind."""
    args = ["--set", "protes.ingress.https.enabled=true"]
    if kind is not None:
        args += ["--set", f"protes.ingress.https.issuerKind={kind}"]
    annotations = _render(*args)[("Ingress", APP)]["metadata"]["annotations"]
    kinds = {"cert-manager.io/cluster-issuer", "cert-manager.io/issuer"}
    assert kinds & annotations.keys() == {annotation}
    assert annotations[annotation] == "letsencrypt-prod"


def test_worker_startup_probe() -> None:
    """`worker.startupProbe` adds a startup probe; none by default."""
    assert "startupProbe" not in _container(_render(), WORKER)
    probe = {"exec": {"command": ["true"]}, "failureThreshold": 30}
    docs = _render("--set-json", f"worker.startupProbe={json.dumps(probe)}")
    assert _container(docs, WORKER)["startupProbe"] == probe
    error = _render_error(
        "--set-json",
        'worker.startupProbe={"exec": {"command": ["true"]}, "tcpSocket": {"port": 1}}',
    )
    assert "worker.startupProbe has more than one handler" in error


BODY_SIZE = "nginx.ingress.kubernetes.io/proxy-body-size"


def test_ingress_body_size_default() -> None:
    """The Ingress sets no size limit of ingress-nginx by default."""
    metadata = _render()[("Ingress", APP)]["metadata"]
    assert BODY_SIZE not in metadata.get("annotations", {})


@pytest.mark.parametrize(
    ("size", "valid"), [("1m", True), ("0", True), ("512k", False)]
)
def test_ingress_body_size(size: str, valid: bool) -> None:
    """An ingress-nginx size limit below the app's (1 MiB) fails to render.

    So that the controller doesn't refuse requests that the app accepts
    (foca-common's check); `0` is no limit.
    """
    args = (
        "--set-json",
        f"protes.ingress.annotations={json.dumps({BODY_SIZE: size})}",
    )
    if valid:
        annotations = _render(*args)[("Ingress", APP)]["metadata"]["annotations"]
        assert annotations[BODY_SIZE] == size
    else:
        assert BODY_SIZE in _render_error(*args)


def test_flower_disabled() -> None:
    """Flower is disabled by default; enabling it requires credentials."""
    error = _render_error("--set", "flower.enabled=true")
    assert "flower.existingSecret must be set" in error
    error = _render_error(*FLOWER_ON, broker_secret=None)
    assert "broker.existingSecret must be set" in error


def test_flower() -> None:
    """Flower connects to the broker, with basic authentication.

    Its credentials and the broker URL come from Secrets; it runs as a
    non-root user with a read-only root file system and is not exposed.
    """
    docs = _render(*FLOWER_ON)
    container = _container(docs, FLOWER)
    assert _secret_refs(container) == {
        "CELERY_BROKER_URL": (BROKER_SECRET, "broker-url"),
        "FLOWER_BASIC_AUTH": ("flower", "basic-auth"),
    }
    assert set(_env(container)) == {"CELERY_BROKER_URL", "FLOWER_BASIC_AUTH"}
    values = yaml.safe_load((CHART / "values.yaml").read_text())["flower"]
    assert container["image"] == values["image"]
    assert re.fullmatch(r".+:\d+\.\d+\.\d+", container["image"])
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    pod = _pod(docs, "Deployment", FLOWER)
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["automountServiceAccountToken"] is False
    assert pod["enableServiceLinks"] is False
    assert "--port=5555" in container["command"]
    (port,) = container["ports"]
    assert (port["name"], port["containerPort"]) == ("http", 5555)
    for probe in ("readinessProbe", "livenessProbe"):
        assert container[probe]["tcpSocket"]["port"] == 5555
    service = docs[("Service", FLOWER)]
    assert service["spec"]["type"] == "ClusterIP"
    assert service["spec"]["ports"] == [
        {"name": "http", "port": 5555, "protocol": "TCP", "targetPort": "http"}
    ]
    assert service["spec"]["selector"] == _labels(docs, "Deployment", FLOWER)
    assert not [
        doc
        for (kind, _), doc in docs.items()
        if kind == "Ingress" and doc["metadata"]["name"] != APP
    ]


def test_flower_external_broker() -> None:
    """Flower connects to an external broker, too (`broker.enabled: false`)."""
    docs = _render(*FLOWER_ON, "--set", "broker.enabled=false")
    assert ("StatefulSet", BROKER) not in docs
    container = _container(docs, FLOWER)
    assert _secret_refs(container)["CELERY_BROKER_URL"] == (
        BROKER_SECRET,
        "broker-url",
    )


def test_flower_openshift() -> None:
    """On OpenShift, Flower's user and group IDs are omitted."""
    docs = _render(*FLOWER_ON, "--api-versions", "security.openshift.io/v1")
    context = _pod(docs, "Deployment", FLOWER)["securityContext"]
    assert "runAsUser" not in context
    assert "runAsGroup" not in context


@pytest.mark.parametrize("removed", [False, True], ids=["default", "null"])
def test_seccomp_profile(removed: bool) -> None:
    """Pods ask for the runtime's default seccomp profile unless it is null.

    `<component>.podSecurityContext.seccompProfile: null` removes it, for
    clusters that set their own profile (see "Security context" in the
    chart's README); the worker uses the pod security context of the app.
    Rendered as on OpenShift, where the documented check runs.
    """
    nulls = [
        arg
        for component in ("protes", "mongodb", "broker", "flower")
        for arg in ("--set-json", f"{component}.podSecurityContext.seccompProfile=null")
    ]
    docs = _render(
        *FLOWER_ON,
        "--api-versions",
        "route.openshift.io/v1",
        "--api-versions",
        "security.openshift.io/v1",
        *(nulls if removed else []),
    )
    workloads = [
        ("Deployment", APP),
        ("Deployment", WORKER),
        ("Deployment", MONGODB),
        ("StatefulSet", BROKER),
        ("Deployment", FLOWER),
    ]
    for kind, name in workloads:
        pod = _pod(docs, kind, name)
        expected = None if removed else {"type": "RuntimeDefault"}
        assert pod["securityContext"].get("seccompProfile") == expected, name
        for container in pod["containers"] + pod.get("initContainers", []):
            assert "seccompProfile" not in container.get("securityContext", {})
    if removed:
        assert "seccomp" not in yaml.safe_dump_all(list(docs.values())).lower()


def test_flower_name_collision() -> None:
    """Rendering fails if the app and Flower would have the same name.

    That is if the name of the app has 63 characters and ends in `-flower`,
    which the name of Flower's resources keeps after truncating it.
    """
    name = f"{'x' * 56}-flower"
    error = _render_error(*FLOWER_ON, "--set", f"fullnameOverride={name}")
    assert "choose a fullnameOverride that does not end in -flower" in error


def _policies(docs: Docs) -> dict[str, Manifest]:
    """Get the NetworkPolicies by name.

    Args:
        docs: Rendered manifests.

    Returns:
        The NetworkPolicies, by name.
    """
    return {name: doc for (kind, name), doc in docs.items() if kind == "NetworkPolicy"}


def _peers(policy: Manifest) -> list[dict[str, Any]]:
    """Get the peers of a NetworkPolicy that restricts ingress only.

    Args:
        policy: NetworkPolicy with at most one ingress rule.

    Returns:
        The peers allowed to connect.
    """
    spec = policy["spec"]
    assert spec["policyTypes"] == ["Ingress"]
    assert "egress" not in spec
    return [peer for rule in spec["ingress"] for peer in rule["from"]]


def test_network_policies_default() -> None:
    """MongoDB and the broker admit only the app's and the worker's pods."""
    docs = _render()
    policies = _policies(docs)
    assert set(policies) == {MONGODB, BROKER}
    app_and_worker = [
        {"podSelector": {"matchLabels": _labels(docs, "Deployment", APP)}},
        {"podSelector": {"matchLabels": _labels(docs, "Deployment", WORKER)}},
    ]
    assert _peers(policies[MONGODB]) == app_and_worker
    assert _peers(policies[BROKER]) == app_and_worker
    assert policies[BROKER]["spec"]["podSelector"] == {
        "matchLabels": _labels(docs, "StatefulSet", BROKER)
    }


def test_network_policies_flower() -> None:
    """With Flower, the broker admits its pods, and no one may connect to it.

    `kubectl port-forward` is not affected by NetworkPolicies.
    """
    docs = _render(*FLOWER_ON)
    policies = _policies(docs)
    flower_labels = _labels(docs, "Deployment", FLOWER)
    assert policies[FLOWER]["spec"]["podSelector"] == {"matchLabels": flower_labels}
    assert policies[FLOWER]["spec"]["ingress"] == []
    to_broker = policies[f"{BROKER}-from-flower"]
    assert to_broker["spec"]["podSelector"] == {
        "matchLabels": _labels(docs, "StatefulSet", BROKER)
    }
    assert _peers(to_broker) == [{"podSelector": {"matchLabels": flower_labels}}]
    assert to_broker["spec"]["ingress"][0]["ports"] == [
        {"port": 5672, "protocol": "TCP"}
    ]


def test_network_policies_flower_peers() -> None:
    """Flower's NetworkPolicy admits `ingressFrom`, and can be disabled."""
    peer = {"podSelector": {"matchLabels": {"app": "proxy"}}}
    docs = _render(
        *FLOWER_ON,
        "--set-json",
        f"flower.networkPolicy.ingressFrom={json.dumps([peer])}",
    )
    policy = _policies(docs)[FLOWER]
    assert _peers(policy) == [peer]
    assert policy["spec"]["ingress"][0]["ports"] == [{"port": 5555, "protocol": "TCP"}]
    docs = _render(*FLOWER_ON, "--set", "flower.networkPolicy.enabled=false")
    assert FLOWER not in _policies(docs)
    docs = _render(*FLOWER_ON, "--set", "broker.networkPolicy.enabled=false")
    assert set(_policies(docs)) == {MONGODB, FLOWER}
    docs = _render(*FLOWER_ON, "--set", "broker.enabled=false")
    assert f"{BROKER}-from-flower" not in _policies(docs)


@pytest.mark.parametrize(
    ("args", "error"),
    [
        (("--set", "applicationDomain=example.org"), "applicationDomain was removed"),
        (("--set", "clusterType=openshift"), "clusterType was removed"),
        (("--set", "storageAccessMode=ReadWriteMany"), "storageAccessMode was removed"),
        (("--set", "celeryWorker.image=x"), "celeryWorker was removed"),
        (("--set", "rabbitmq.image=x"), "rabbitmq was removed"),
        (("--set", "protes.appName=x"), "protes.appName was removed"),
        (("--set", "mongodb.appName=x"), "mongodb.appName was removed"),
        (("--set", "flower.appName=x"), "flower.appName was removed"),
        (("--set", "mongodb.secret.databaseUser=x"), "mongodb.secret was removed"),
        (("--set", "flower.basicAuth=a:b"), "flower.basicAuth was removed"),
    ],
)
def test_legacy_values(args: tuple[str, ...], error: str) -> None:
    """Rendering fails for values of the legacy chart, which would be ignored."""
    assert error in _render_error(*args)


def test_legacy_values_first() -> None:
    """Legacy values are reported instead of their consequences.

    E.g., `applicationDomain` instead of the missing `hostName`.
    """
    with pytest.raises(subprocess.CalledProcessError) as exc:
        render("--set", "applicationDomain=example.org")
    assert "applicationDomain was removed" in exc.value.stderr
    assert "hostName" in exc.value.stderr.split("removed", 1)[1]


@pytest.mark.parametrize(
    ("args", "kwargs", "error"),
    [
        ((), {"issuer": None}, "config.security.auth.issuers must list"),
        (
            ("--set-json", 'config.security.auth.issuers=[" https://x/ "]'),
            {"issuer": None},
            "config.security.auth.issuers must list",
        ),
        ((), {"audience": None}, "config.security.auth.audience must list"),
        (
            (),
            {"group_claim": None},
            "config.security.access_control.claim_groups must name the claim",
        ),
        (
            (),
            {"admin_group": None},
            "group_mapping must map a group to the role admin",
        ),
        (
            ("--set", "config.security.access_control.require_admin=maybe"),
            {"admin_group": None},
            "require_admin must be true or false, not maybe",
        ),
        (
            ("--set-json", "config.security.access_control.group_mapping=[]"),
            {"admin_group": None},
            "group_mapping must be a map",
        ),
    ],
)
def test_security_config_invalid(
    args: tuple[str, ...], kwargs: dict[str, Any], error: str
) -> None:
    """Rendering fails without the settings the app refuses to start without."""
    assert error in _render_error(*args, **kwargs)


@pytest.mark.parametrize(
    "issuers",
    [
        [{"namespace": "x"}],
        [{"issuer": ""}],
        [{"issuer": " "}],
        [{"issuer": 1}],
        [{"issuer": None}],
        [{"issuer": " https://x.org/"}],
        ["https://x.org/", {"issuer": "https://y.org/ "}],
        [[]],
    ],
    ids=[
        "without-issuer",
        "empty",
        "blank",
        "number",
        "null",
        "padded",
        "second-padded",
        "list",
    ],
)
def test_issuers_invalid(issuers: list[Any]) -> None:
    """Rendering fails on issuers that are neither URLs nor maps with one.

    The app compares issuers with the `iss` claim as written, so surrounding
    whitespace is refused, too; checked before the audience.
    """
    error = _render_error(
        "--set-json",
        f"config.security.auth.issuers={json.dumps(issuers)}",
        issuer=None,
        audience=None,
    )
    assert "config.security.auth.issuers must list" in error


def test_issuer_settings() -> None:
    """Issuers with settings of their own are passed to the app.

    E.g., to trust a second issuer, keeping the subjects of the first one
    bare (`namespace: ""`, see "Upgrading" in the docs); their audiences and
    group claims replace the global ones, which are then not required. The
    app's config model (FOCA's, the contract of the chart's checks) accepts
    the rendered settings.
    """
    issuers = [
        {
            "issuer": "https://login.example.org/oidc/",
            "namespace": "",
            "audience": ["portal"],
            "claim_groups": "memberships",
        },
        {"issuer": "https://other.example.org/", "audience": ["portal"]},
    ]
    docs = _render(
        "--set-json",
        f"config.security.auth.issuers={json.dumps(issuers)}",
        issuer=None,
        audience=None,
        group_claim=None,
    )
    security = _overlay(docs)["security"]
    assert security["auth"]["issuers"] == issuers
    assert "audience" not in security["auth"]
    config = SecurityConfig.model_validate(security)
    assert config.auth.get_namespaces() == {
        "https://login.example.org/oidc/": None,
        "https://other.example.org/": "https://other.example.org/",
    }


def test_issuers_mixed() -> None:
    """Issuers may be URLs and maps, with the global audience and claim."""
    issuers = ["https://login.example.org/oidc/", {"issuer": "https://x.org/"}]
    docs = _render(
        "--set-json",
        f"config.security.auth.issuers={json.dumps(issuers)}",
        issuer=None,
    )
    assert _overlay(docs)["security"]["auth"]["issuers"] == issuers


@pytest.mark.parametrize(
    "issuers",
    [
        [{"issuer": "https://x.org/", "audience": ["a"]}, "https://y.org/"],
        [{"issuer": "https://x.org/"}],
        [{"issuer": "https://x.org/", "audience": None}],
        [
            {"issuer": "https://x.org/", "audience": ["a"]},
            {"issuer": "https://y.org/"},
        ],
    ],
    ids=["url", "unset", "null", "last-unset"],
)
def test_issuer_audience_required(issuers: list[Any]) -> None:
    """Without a global audience, each issuer needs an audience of its own.

    It replaces the global audience for the issuer's tokens, as in the app.
    """
    error = _render_error(
        "--set-json",
        f"config.security.auth.issuers={json.dumps(issuers)}",
        issuer=None,
        audience=None,
    )
    assert "config.security.auth.audience must list" in error


@pytest.mark.parametrize(
    ("claims", "valid"),
    [
        (["", ""], False),
        (["", None], True),
        ([None, None], True),
        (["", "null"], True),
    ],
    ids=["all-replaced", "one-replaced", "global", "null"],
)
def test_issuer_group_claim_replaced(claims: list[Any], valid: bool) -> None:
    """Group claims of issuers replace the global one, as in the app.

    Unless unset (`None` in `claims`) or null (`"null"`); group mappings
    need a valid group claim of at least one issuer.
    """
    issuers: list[dict[str, Any]] = []
    for index, claim in enumerate(claims):
        issuer: dict[str, Any] = {"issuer": f"https://{index}.example.org/"}
        if claim == "null":
            issuer["claim_groups"] = None
        elif claim is not None:
            issuer["claim_groups"] = claim
        issuers.append(issuer)
    args = ("--set-json", f"config.security.auth.issuers={json.dumps(issuers)}")
    if valid:
        assert ("Deployment", APP) in _render(*args, issuer=None)
        return
    error = _render_error(*args, issuer=None)
    assert "config.security.access_control.claim_groups must name the claim" in error


@pytest.mark.parametrize(
    ("setting", "error"),
    [
        ({"audience": []}, "audience of issuer https://x.org/ must list"),
        ({"audience": [" "]}, "audience of issuer https://x.org/ must list"),
        ({"audience": ["a", 1]}, "audience of issuer https://x.org/ must list"),
        ({"audience": "a"}, "audience of issuer https://x.org/ must list"),
        ({"claim_groups": " g"}, "claim_groups of issuer https://x.org/ must be"),
        ({"claim_groups": 1}, "claim_groups of issuer https://x.org/ must be"),
        ({"claim_group": "g"}, "claim_group of issuer map[claim_group:g"),
        ({"iss": "https://y.org/"}, "iss of issuer map[iss:https://y.org/"),
    ],
    ids=[
        "empty",
        "blank",
        "number",
        "string",
        "padded",
        "claim-number",
        "typo",
        "issuer-typo",
    ],
)
def test_issuer_settings_invalid(setting: dict[str, Any], error: str) -> None:
    """Rendering fails on settings of issuers that the app refuses.

    Also next to a valid global audience and group claim, which the
    issuer's settings would replace.
    """
    issuers = [{"issuer": "https://x.org/", **setting}]
    if "iss" in setting:
        issuers = [setting]
    assert error in _render_error(
        "--set-json", f"config.security.auth.issuers={json.dumps(issuers)}"
    )


def test_audience_invalid_with_issuer_audiences() -> None:
    """Rendering fails on a global audience the app refuses.

    Also if each issuer has an audience of its own, so that it isn't needed.
    """
    issuers = [{"issuer": "https://x.org/", "audience": ["a"]}]
    error = _render_error(
        "--set-json",
        f"config.security.auth.issuers={json.dumps(issuers)}",
        "--set-json",
        'config.security.auth.audience="a"',
        audience=None,
    )
    assert "config.security.auth.audience must list" in error


def test_issuer_audience_not_verified() -> None:
    """Issuers need no audience if audiences are not verified."""
    issuers = [{"issuer": "https://x.org/", "namespace": ""}]
    docs = _render(
        "--set-json",
        f"config.security.auth.issuers={json.dumps(issuers)}",
        "--set",
        "config.security.auth.verify_audience=false",
        issuer=None,
        audience=None,
    )
    assert _overlay(docs)["security"]["auth"]["issuers"] == issuers


def test_issuer_group_claim() -> None:
    """A group claim of an issuer suffices for group mappings."""
    issuers = [{"issuer": "https://x.org/", "claim_groups": "memberships"}]
    docs = _render(
        "--set-json",
        f"config.security.auth.issuers={json.dumps(issuers)}",
        issuer=None,
        group_claim=None,
    )
    assert "claim_groups" not in _overlay(docs)["security"]["access_control"]


@pytest.mark.parametrize("value", ["false", '"no"', "0"])
def test_admins_not_required(value: str) -> None:
    """Admins are not required if `require_admin` is false, as the app parses it."""
    docs = _render(
        "--set-json",
        f"config.security.access_control.require_admin={value}",
        admin_group=None,
        group_claim=None,
    )
    assert ("Deployment", APP) in docs


@pytest.mark.parametrize(
    "args",
    [
        ("--set", "config.custom.storeLogs.execution_trace=false"),
        ("--set-json", "config.custom.storeLogs={}"),
    ],
)
def test_store_logs_removed(args: tuple[str, ...]) -> None:
    """Rendering fails with `custom.storeLogs`, as the app refuses it (#324)."""
    error = _render_error(*args)
    assert "config.custom.storeLogs was removed" in error
    assert "gateway.backend" in error


@pytest.mark.parametrize("value", ["20", "null"])
def test_min_aggregate_tasks_removed(value: str) -> None:
    """Rendering fails with `min_aggregate_tasks`, as the app refuses it (#659)."""
    error = _render_error(
        "--set-json", f'config.custom.accounting={{"min_aggregate_tasks": {value}}}'
    )
    assert "config.custom.accounting.min_aggregate_tasks was removed" in error
    assert "from the database" in error


@pytest.mark.parametrize(
    "args",
    [
        ("--set", "config.custom.access_control.require_admin=false"),
        ("--set-json", "config.custom.access_control={}"),
    ],
)
def test_custom_access_control_removed(args: tuple[str, ...]) -> None:
    """Rendering fails with `custom.access_control`, as the app refuses it.

    Naming FOCA's `security.access_control.require_admin`, where its only
    setting moved.
    """
    error = _render_error(*args, admin_group=None)
    assert "config.custom.access_control was removed" in error
    assert "config.security.access_control.require_admin" in error


@pytest.mark.parametrize(
    "args, url",
    [
        ((), "https://tes.example.org/"),
        (("--set", "publicUrl=https://example.org/tes/"), "https://example.org/tes/"),
        (
            (
                "--set",
                "publicUrl=https://example.org/tes/",
                "--set",
                "config.server.public_url=https://other.example.org/",
            ),
            "https://other.example.org/",
        ),
    ],
)
def test_public_url(args: tuple[str, ...], url: str) -> None:
    """The public URL of the app is `https://<hostName>/`.

    Unless `publicUrl` sets it, or `config` (which takes precedence).
    """
    assert _overlay(_render(*args))["server"]["public_url"] == url


def test_public_url_unknown() -> None:
    """Without `hostName` and `publicUrl`, the app has no public URL."""
    docs = _render("--set", "hostName=", *NO_INGRESS)
    assert "server" not in _overlay(docs)


@pytest.mark.parametrize(
    "url", ["tes.example.org", "ftp://tes.example.org/", "https://tes.example.org/?a"]
)
def test_public_url_invalid(url: str) -> None:
    """`publicUrl` must be an `http` or `https` URL without query or fragment."""
    assert "/publicUrl" in _render_error("--set", f"publicUrl={url}")


@pytest.mark.parametrize("section", ["server", "custom"])
def test_generated_section_null(section: str) -> None:
    """`config.server: null` and `config.custom: null` are like no such section.

    The overlay has the generated sections (FOCA would refuse `null`).
    """
    docs = _render("--set-json", f"config.{section}=null")
    assert _overlay(docs)["server"] == {"public_url": "https://tes.example.org/"}
    # the chart's default of `custom` goes with the section
    custom = {} if section == "custom" else FULL_PAGE_DEFAULT
    assert _overlay(docs)["custom"] == custom


# Entries of `tes.backends`, with the chart's keys, and as in the app config
CHART_BACKENDS = [
    {
        "type": "ga4gh-tes",
        "url": "https://tes.example.org",
        "apiPath": "/v1",
        "audience": "urn:example:tes",
        "auth": "basic",
        "basic": {"usernameEnv": "TES_USERNAME", "passwordEnv": "TES_PASSWORD"},
        "labels": {"regionName": "eu-north"},
        "location": {"latitude": 60.17, "longitude": 24.94},
    },
    {
        "type": "ga4gh-service-registry",
        "id": "registry",
        "url": "https://registry.example.org/ga4gh/registry/v1",
        "urlSchemes": ["https"],
        "refreshInterval": 60,
        "maxStale": 600,
        "timeout": 2.5,
        "versions": ["1.1"],
        "environments": ["prod"],
        "auth": "none",
        "allowPrivateAddresses": True,
        "registryAllowPrivateAddresses": True,
        "labels": {"source": "registry"},
        "identityTags": True,
        "refusalStatuses": [],
    },
    {
        "type": "ga4gh-tes",
        "url": "https://poiesis.example.org",
        "auth": "api_key",
        "apiKey": {"keyEnv": "TES_POIESIS_API_KEY", "header": "X-API-Key"},
        "identityTags": True,
        "refusalStatuses": [502, 503],
    },
]
CONFIG_BACKENDS = [
    {
        "type": "ga4gh-tes",
        "url": "https://tes.example.org",
        "api_path": "/v1",
        "audience": "urn:example:tes",
        "auth": "basic",
        "basic": {"username_env": "TES_USERNAME", "password_env": "TES_PASSWORD"},
        "labels": {"regionName": "eu-north"},
        "location": {"latitude": 60.17, "longitude": 24.94},
    },
    {
        "type": "ga4gh-service-registry",
        "id": "registry",
        "url": "https://registry.example.org/ga4gh/registry/v1",
        "url_schemes": ["https"],
        "refresh_interval": 60,
        "max_stale": 600,
        "timeout": 2.5,
        "versions": ["1.1"],
        "environments": ["prod"],
        "auth": "none",
        "allow_private_addresses": True,
        "registry_allow_private_addresses": True,
        "labels": {"source": "registry"},
        "identity_tags": True,
        "refusal_statuses": [],
    },
    {
        "type": "ga4gh-tes",
        "url": "https://poiesis.example.org",
        "auth": "api_key",
        "api_key": {"key_env": "TES_POIESIS_API_KEY", "header": "X-API-Key"},
        "identity_tags": True,
        "refusal_statuses": [502, 503],
    },
]
WITH_BACKENDS = ("--set-json", f"tes.backends={json.dumps(CHART_BACKENDS)}")


def test_tes_backends() -> None:
    """`tes.backends` sets the backends of the app config, with its keys.

    The keys of labels are kept; other settings of `config.custom.tes` are
    merged.
    """
    docs = _render(
        *WITH_BACKENDS,
        "--set",
        "config.custom.tes.client_credentials.issuer=https://idp.example.org/",
    )
    tes = _overlay(docs)["custom"]["tes"]
    assert tes["backends"] == CONFIG_BACKENDS
    assert tes["client_credentials"] == {"issuer": "https://idp.example.org/"}


def test_tes_backends_default() -> None:
    """Without `tes.backends`, the overlay sets no backends."""
    assert _overlay(_render())["custom"] == FULL_PAGE_DEFAULT
    docs = _render("--set-json", f"config.custom.tes.backends={json.dumps([])}")
    assert _overlay(docs)["custom"] == {**FULL_PAGE_DEFAULT, "tes": {"backends": []}}


@pytest.mark.parametrize(
    "entry, error",
    [
        ({"type": "ga4gh-tes"}, "missing property 'url'"),
        ({"type": "ga4gh-wes", "url": "https://wes.example.org"}, "/tes/backends/0"),
        (
            {"type": "ga4gh-tes", "url": "https://tes.example.org", "apiPath": "v1"},
            "/tes/backends/0",
        ),
        (
            {"type": "ga4gh-tes", "url": "https://tes.example.org", "apiPath": "/v?a"},
            "/tes/backends/0",
        ),
        (
            {"type": "ga4gh-tes", "url": "https://tes.example.org", "urlSchemes": []},
            "/tes/backends/0",
        ),
        (
            {"type": "ga4gh-tes", "url": "https://tes.example.org", "audience": ""},
            "/tes/backends/0",
        ),
        (
            {
                "type": "ga4gh-tes",
                "url": "https://tes.example.org",
                "url_schemes": ["https"],
            },
            "/tes/backends/0",
        ),
        (
            {
                "type": "ga4gh-tes",
                "url": "https://tes.example.org",
                "basic": {"usernameEnv": "TES_USERNAME"},
            },
            "/tes/backends/0",
        ),
        (
            {
                "type": "ga4gh-service-registry",
                "url": "https://registry.example.org",
                "auth": "basic",
            },
            "/tes/backends/0",
        ),
        (
            {
                "type": "ga4gh-service-registry",
                "url": "https://registry.example.org",
                "auth": "api_key",
            },
            "/tes/backends/0",
        ),
        (
            {
                "type": "ga4gh-tes",
                "url": "https://tes.example.org",
                "auth": "api_key",
                "apiKey": {"header": "X-API-Key"},
            },
            "/tes/backends/0",
        ),
        (
            {
                "type": "ga4gh-tes",
                "url": "https://tes.example.org",
                "auth": "api_key",
                "apiKey": {"keyEnv": "TES_API_KEY", "key": "secret"},
            },
            "/tes/backends/0",
        ),
        (
            {
                "type": "ga4gh-tes",
                "url": "https://tes.example.org",
                "auth": "api_key",
                "apiKey": {"keyEnv": "TES-API-KEY"},
            },
            "/tes/backends/0",
        ),
        (
            {
                "type": "ga4gh-tes",
                "url": "https://tes.example.org",
                "auth": "api_key",
                "apiKey": {"keyEnv": "TES_API_KEY", "header": "X API Key"},
            },
            "/tes/backends/0",
        ),
    ],
)
def test_tes_backends_invalid(entry: dict[str, Any], error: str) -> None:
    """Entries of `tes.backends` must have the chart's keys and values."""
    assert error in _render_error("--set-json", f"tes.backends={json.dumps([entry])}")


@pytest.mark.parametrize("key", ["service_list", "discovery"])
def test_tes_backends_removed(key: str) -> None:
    """Rendering fails with the settings replaced by `tes.backends`."""
    error = _render_error("--set-json", f"config.custom.tes.{key}={json.dumps([])}")
    assert f"config.custom.tes.{key} was removed" in error
    assert "tes.backends" in error


def test_tes_backends_twice() -> None:
    """Rendering fails with backends in `tes.backends` and in `config`."""
    error = _render_error(
        *WITH_BACKENDS, "--set-json", f"config.custom.tes.backends={json.dumps([])}"
    )
    assert "either in tes.backends or in config.custom.tes.backends" in error


CHART_PLUGINS: dict[str, Any] = {
    "available": {
        "tes.routing.distance": {
            "version": ">=1.0",
            "clientSelectable": False,
            "config": {"maxDistance": 100, "nested": {"onFailure": "x"}},
            "store": {"enabled": True, "maxEntrySize": 1024, "maxTtl": 3600},
        }
    },
    "pipeline": [
        {
            "id": "route",
            "alternatives": [
                {"plugin": "tes.routing.distance", "params": {"maxSize": 1}},
                {"plugin": "foca.routing.ordered"},
            ],
            "onFailure": "skip",
        }
    ],
    "presets": {"fast": [{"alternatives": [{"plugin": "foca.routing.ordered"}]}]},
    "clientPipelines": {
        "enabled": True,
        "maxSteps": 4,
        "maxAlternatives": 2,
        "append": [
            {
                "alternatives": [{"plugin": "foca.routing.ordered"}],
                "ifMissingPhase": "route",
            }
        ],
    },
    "clientBackends": {"maxItems": 5},
    "tags": {"maxRouteEntries": 3},
    "provenance": {"recordFailed": True, "secretHeaders": ["X-Secret"]},
}
CONFIG_PLUGINS: dict[str, Any] = {
    "available": {
        "tes.routing.distance": {
            "version": ">=1.0",
            "client_selectable": False,
            "config": {"maxDistance": 100, "nested": {"onFailure": "x"}},
            "store": {"enabled": True, "max_entry_size": 1024, "max_ttl": 3600},
        }
    },
    "pipeline": [
        {
            "id": "route",
            "alternatives": [
                {"plugin": "tes.routing.distance", "params": {"maxSize": 1}},
                {"plugin": "foca.routing.ordered"},
            ],
            "on_failure": "skip",
        }
    ],
    "presets": {"fast": [{"alternatives": [{"plugin": "foca.routing.ordered"}]}]},
    "client_pipelines": {
        "enabled": True,
        "max_steps": 4,
        "max_alternatives": 2,
        "append": [
            {
                "alternatives": [{"plugin": "foca.routing.ordered"}],
                "if_missing_phase": "route",
            }
        ],
    },
    "client_backends": {"max_items": 5},
    "tags": {"max_route_entries": 3},
    "provenance": {"record_failed": True, "secret_headers": ["X-Secret"]},
}
WITH_PLUGINS = ("--set-json", f"plugins={json.dumps(CHART_PLUGINS)}")


def test_plugins() -> None:
    """`plugins` sets the plugins of the app config, with its keys.

    The settings of plugins (`config`, `params`) are kept as they are; the
    rendered section is valid for FOCA.
    """
    plugins = _overlay(_render(*WITH_PLUGINS))["plugins"]
    assert plugins == CONFIG_PLUGINS
    PluginsConfig.model_validate(plugins)


@pytest.mark.parametrize(
    "value",
    [
        ("pipeline", []),
        ("available", {}),
        ("presets", {}),
        ("clientPipelines", {}),
        ("clientBackends", {}),
        ("tags", {}),
        ("provenance", {}),
    ],
)
def test_plugins_default(value: tuple[str, Any]) -> None:
    """Empty plugin values are left out, so the app's defaults apply."""
    assert "plugins" not in _overlay(_render())
    key, empty = value
    docs = _render("--set-json", f"plugins.{key}={json.dumps(empty)}")
    assert "plugins" not in _overlay(docs)


def test_plugins_partial() -> None:
    """Only the plugin values that are set are rendered; `config` merges."""
    docs = _render(
        "--set-json",
        f"plugins.clientBackends={json.dumps({'enabled': False})}",
        "--set",
        "config.plugins.gateway_id=protes-1",
    )
    assert _overlay(docs)["plugins"] == {
        "client_backends": {"enabled": False},
        "gateway_id": "protes-1",
    }


def test_plugins_names_kept() -> None:
    """The names of presets and the identifiers of plugins are kept as they are."""
    plugins = {
        "available": {"tes.max_size": {"clientSelectable": True}},
        "presets": {"on-failure": [{"alternatives": [{"plugin": "tes.max_size"}]}]},
    }
    docs = _render("--set-json", f"plugins={json.dumps(plugins)}")
    assert _overlay(docs)["plugins"] == {
        "available": {"tes.max_size": {"client_selectable": True}},
        "presets": {"on-failure": [{"alternatives": [{"plugin": "tes.max_size"}]}]},
    }


def test_plugins_long_identifier() -> None:
    """Plugin identifiers may have up to 128 characters, as in FOCA."""
    plugins: dict[str, Any] = {"available": {"x" * 128: {}}}
    docs = _render("--set-json", f"plugins={json.dumps(plugins)}")
    assert _overlay(docs)["plugins"] == plugins
    PluginsConfig.model_validate(plugins)


@pytest.mark.parametrize(
    "store",
    [
        {"maxTtl": 0.001, "maxEntrySize": 1},
        {"maxTtl": 10 * 365 * 86400, "enabled": False},
    ],
)
def test_plugins_store_bounds(store: dict[str, Any]) -> None:
    """The store settings of plugins take FOCA's bounds, also at the limits."""
    plugins = {"available": {"x": {"store": store}}}
    docs = _render("--set-json", f"plugins={json.dumps(plugins)}")
    rendered = _overlay(docs)["plugins"]
    PluginsConfig.model_validate(rendered)
    assert set(rendered["available"]["x"]["store"]) <= {
        "enabled",
        "max_entry_size",
        "max_ttl",
    }


def test_plugins_twice() -> None:
    """Rendering fails with a plugin setting in `plugins` and in `config`."""
    error = _render_error(
        *WITH_PLUGINS, "--set-json", f"config.plugins.pipeline={json.dumps([])}"
    )
    assert "either in plugins.pipeline or in config.plugins.pipeline" in error


@pytest.mark.parametrize(
    "args",
    [
        ("--set-json", f"config.custom.middlewares={json.dumps([['a.B']])}"),
        ("--set-json", f"config.middlewares={json.dumps([['a.B']])}"),
    ],
)
def test_plugins_middlewares(args: tuple[str, str]) -> None:
    """Rendering fails with the middlewares that the plugins replaced."""
    error = _render_error(*args)
    assert "replaced by FOCA plugins" in error
    key = args[1].split("=", 1)[0]
    assert f"remove {key} " in error


@pytest.mark.parametrize(
    ("plugins", "expected"),
    [
        (
            {"pipeline": [{"alternatives": [{"plugin": "x"}], "on_failure": "skip"}]},
            "at '/plugins/pipeline/0'",
        ),
        ({"pipeline": [{"alternatives": []}]}, "at '/plugins/pipeline/0/alternatives'"),
        ({"clientBackends": {"max_items": 5}}, "at '/plugins/clientBackends'"),
        (
            {"available": {"x": {"client_selectable": True}}},
            "at '/plugins/available/x'",
        ),
        ({"gatewayId": "x"}, "at '/plugins'"),
        (
            {"available": {"x": {"store": {"max_ttl": 60}}}},
            "at '/plugins/available/x/store'",
        ),
        (
            {"available": {"x": {"store": {"maxTtl": 0}}}},
            "at '/plugins/available/x/store/maxTtl'",
        ),
        (
            {"available": {"x": {"store": {"maxTtl": 10 * 365 * 86400 + 1}}}},
            "at '/plugins/available/x/store/maxTtl'",
        ),
        (
            {"available": {"x": {"store": {"maxEntrySize": 0}}}},
            "at '/plugins/available/x/store/maxEntrySize'",
        ),
        ({"available": {"Tes.X": {}}}, "invalid propertyName 'Tes.X'"),
        ({"available": {"x" * 129: {}}}, "invalid propertyName 'xxx"),
        (
            {"presets": {"Fast": [{"alternatives": [{"plugin": "x"}]}]}},
            "invalid propertyName 'Fast'",
        ),
        (
            {"pipeline": [{"id": "Route", "alternatives": [{"plugin": "x"}]}]},
            "at '/plugins/pipeline/0/id'",
        ),
        (
            {"pipeline": [{"alternatives": [{"plugin": "X"}]}]},
            "at '/plugins/pipeline/0/alternatives/0/plugin'",
        ),
        ({"pipeline": ["foca.routing.ordered"]}, "at '/plugins/pipeline/0'"),
        ({"clientPipelines": {"allowed": []}}, "at '/plugins/clientPipelines/allowed'"),
    ],
)
def test_plugins_invalid(plugins: dict[str, Any], expected: str) -> None:
    """Plugin values must have the chart's keys and values (as FOCA's)."""
    error = _render_error("--set-json", f"plugins={json.dumps(plugins)}")
    assert expected in error


def _schema_keys(schema: Any) -> set[str]:
    """Collect the keys of the plugin settings in the chart's schema.

    Args:
        schema: Part of the schema of the values `plugins`.

    Returns:
        The names of the properties, recursively, except those of the
        settings of plugins (`config`, `params`), which are kept as they are.
    """
    keys: set[str] = set()
    if isinstance(schema, dict):
        for name, item in schema.get("properties", {}).items():
            keys.add(name)
            if name not in ("config", "params"):
                keys |= _schema_keys(item)
        for key in ("items", "additionalProperties"):
            keys |= _schema_keys(schema.get(key))
        for item in schema.get("definitions", {}).values():
            keys |= _schema_keys(item)
    return keys


def _model_keys(
    model: type[pydantic.BaseModel], exclude: frozenset[str] = frozenset()
) -> set[str]:
    """Collect the keys of a model of FOCA's plugin settings.

    Args:
        model: Model of (a part of) the section `plugins`.
        exclude: Fields of the model to leave out, with their keys.

    Returns:
        The names of the fields, recursively through the models of their
        types (also in lists and dicts).
    """
    keys: set[str] = set()
    for name, field in model.model_fields.items():
        if name in exclude:
            continue
        keys.add(name)
        types = [field.annotation]
        while types:
            kind = types.pop()
            if isinstance(kind, type) and issubclass(kind, pydantic.BaseModel):
                keys |= _model_keys(kind)
            types.extend(typing.get_args(kind))
    return keys


def test_plugins_keys() -> None:
    """The schema of `plugins` has FOCA's keys, in camelCase, all converted.

    With the conversion of `protes.pluginKeys`, the keys of the schema are
    those of FOCA's model, except those set in `config.plugins` (`defaults`,
    `gateway_id`) and the limits of files of WES runs (`attachments`, which
    TES gateways don't get); the conversion has no other keys.
    """
    helpers = (CHART / "templates" / "_helpers.tpl").read_text()
    block = re.search(
        r'define "protes.pluginKeys".*?\(dict(.*?)\) -}}', helpers, re.DOTALL
    )
    assert block is not None
    pairs = re.findall(r'"(\w+)" "(\w+)"', block.group(1))
    conversion = dict(pairs)
    schema = json.loads((CHART / "values.schema.json").read_text())
    keys = _schema_keys(schema["properties"]["plugins"])
    assert set(conversion) <= keys
    assert all(key.islower() for key in keys - set(conversion))
    expected = _model_keys(
        PluginsConfig, frozenset({"defaults", "gateway_id", "attachments"})
    )
    assert {conversion.get(key, key) for key in keys} == expected


def test_registry_public_url_null() -> None:
    """`config.server.public_url: null` takes precedence over `hostName`.

    Also for registries in `config.custom.tes.backends`.
    """
    registry = [{"type": "ga4gh-service-registry", "url": "https://r.example.org"}]
    for args in (
        WITH_BACKENDS,
        ("--set-json", f"config.custom.tes.backends={json.dumps(registry)}"),
    ):
        error = _render_error(*args, "--set-json", "config.server.public_url=null")
        assert "hostName or publicUrl" in error


def test_custom_tes_null() -> None:
    """Rendering fails on `config.custom.tes: null`, which the app refuses."""
    error = _render_error(*WITH_BACKENDS, "--set-json", "config.custom.tes=null")
    assert "config.custom.tes must be a map" in error


def test_registry_without_public_url() -> None:
    """Registries need a public URL of the app, as the app requires on startup.

    Unless `config.server.public_url` sets it.
    """
    args = ("--set", "hostName=", *NO_INGRESS, *WITH_BACKENDS)
    assert "hostName or publicUrl" in _render_error(*args)
    docs = _render(*args, "--set", "config.server.public_url=https://x.example.org/")
    assert _overlay(docs)["server"] == {"public_url": "https://x.example.org/"}


@pytest.mark.parametrize(
    "args",
    [
        ("--set", "config.security.access_control.enabled=false"),
        ("--set", "config.security.access_control.enforce=off"),
        (
            "--set",
            "config.security.access_control.enabled=false",
            "--set",
            "config.security.access_control.enforce=false",
        ),
    ],
    ids=["disabled", "not-enforced", "both"],
)
def test_access_control_required(args: tuple[str, ...]) -> None:
    """Access control must be enabled and enforced, as the app requires.

    So that only the owners of tasks can access them.
    """
    error = _render_error(*args)
    assert "access_control.enabled and enforce must be true" in error


@pytest.mark.parametrize(
    ("args", "error"),
    [
        (
            ("--set", "config.security.access_control.enabled=maybe"),
            "config.security.access_control.enabled must be true or false",
        ),
        (
            ("--set", "config.security.access_control.enforce=maybe"),
            "config.security.access_control.enforce must be true or false",
        ),
    ],
)
def test_access_control_invalid(args: tuple[str, ...], error: str) -> None:
    """The booleans of access control are parsed as the app parses them."""
    assert error in _render_error(*args)


@pytest.mark.parametrize("value", ["true", '"yes"', "1"])
def test_access_control_enabled(value: str) -> None:
    """Access control may be enabled and enforced explicitly, too."""
    docs = _render(
        "--set-json",
        f"config.security.access_control.enabled={value}",
        "--set-json",
        f"config.security.access_control.enforce={value}",
    )
    assert ("Deployment", APP) in docs


def test_upgrade() -> None:
    """Upgrades render without a cluster (no legacy resources found)."""
    assert ("Deployment", APP) in _render("--is-upgrade")


@pytest.mark.parametrize(
    ("kind", "owner", "labels", "fails"),
    [
        ("Deployment", "protes", {"app": "protes"}, True),
        ("PersistentVolumeClaim", "protes", {}, True),
        ("Deployment", "protes", {"app.kubernetes.io/instance": "protes"}, False),
        ("Deployment", "other", {"app": "protes"}, False),
        ("Deployment", "", {"app": "protes"}, False),
    ],
    ids=["legacy", "legacy-claim", "current", "other-release", "unmanaged"],
)
def test_upgrade_legacy(
    kind: str, owner: str, labels: dict[str, str], fails: bool
) -> None:
    """Upgrades fail if the release has resources of the legacy chart.

    The legacy chart is versions 2 and 3, whose volume with the MongoDB data
    the upgrade would delete; checked with a Deployment or claim as returned
    by `lookup`, which finds nothing in `helm template`.
    """
    resource = {
        "metadata": {
            "name": "protes",
            "annotations": {"meta.helm.sh/release-name": owner} if owner else {},
            "labels": labels,
        }
    }
    # A template string literal (JSON-quoted) with the resource as JSON
    literal = json.dumps(json.dumps(resource))
    template = (
        f'{{{{- include "protes.failIfLegacy" (dict "root" . "kind" "{kind}"'
        f' "resource" (fromJson {literal})) }}}}'
    )
    args = ({"legacy-test.yaml": template}, "--set", "hostName=x")
    if fails:
        with pytest.raises(subprocess.CalledProcessError) as exc:
            render_with(*args)
        assert "legacy chart (version 2 or 3)" in exc.value.stderr
        assert f"({kind} protes)" in exc.value.stderr
    else:
        render_with(*args)


def test_probes() -> None:
    """The app is probed at its Swagger UI, which needs no token or database."""
    container = _container(_render(), APP)
    for probe in ("startupProbe", "readinessProbe", "livenessProbe"):
        assert container[probe]["httpGet"] == {
            "path": "/ga4gh/tes/v1/ui/",
            "port": 8080,
        }
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "ENV HEALTHCHECK_URL=http://localhost:8080/ga4gh/tes/v1/ui/" in dockerfile


def test_ingress_all_paths() -> None:
    """The Ingress routes all paths of `hostName` to the app's Service."""
    ingress = _render()[("Ingress", APP)]
    (rule,) = ingress["spec"]["rules"]
    assert rule["host"] == "tes.example.org"
    (path,) = rule["http"]["paths"]
    assert path["path"] == "/"
    assert path["backend"]["service"]["name"] == APP


def test_http_route() -> None:
    """The app can be exposed with a Gateway API HTTPRoute instead."""
    parent = {"name": "gateway", "namespace": "gateway-system", "sectionName": "https"}
    docs = _render(
        *NO_INGRESS,
        "--set",
        "protes.httpRoute.enabled=true",
        "--set-json",
        f"protes.httpRoute.parentRefs={json.dumps([parent])}",
    )
    route = docs[("HTTPRoute", APP)]
    assert route["spec"]["hostnames"] == ["tes.example.org"]
    assert route["spec"]["parentRefs"] == [parent]
    assert ("Ingress", APP) not in docs


def test_ingress_no_controller_defaults() -> None:
    """The Ingress has no annotations for a particular ingress controller.

    In particular, no size limit of request bodies for ingress-nginx, whose
    default (1 MiB) is the app's; annotations of the values are kept.
    """
    ingress = _render()[("Ingress", APP)]
    assert not ingress["metadata"].get("annotations")
    annotation = {"nginx.ingress.kubernetes.io/proxy-body-size": "8m"}
    ingress = _render(
        "--set-json", f"protes.ingress.annotations={json.dumps(annotation)}"
    )[("Ingress", APP)]
    assert ingress["metadata"]["annotations"] == annotation


def test_route() -> None:
    """On OpenShift without an Ingress, a Route is created unless disabled."""
    openshift = ("--api-versions", "route.openshift.io/v1")
    docs = _render(*NO_INGRESS, *openshift)
    assert ("Route", APP) in docs
    docs = _render(*NO_INGRESS, *openshift, "--set", "protes.route.enabled=false")
    assert ("Route", APP) not in docs


def _openshift_values() -> str:
    """Get the values that the chart's README gives for OpenShift.

    Returns:
        The YAML block after "On OpenShift (e.g., CSC's Rahti)" in
        `deployment/README.md`.
    """
    readme = (CHART / "README.md").read_text()
    heading = "On OpenShift (e.g., CSC's Rahti)"
    _, found, section = readme.partition(heading)
    assert found, f"No paragraph '{heading}' in deployment/README.md"
    match = re.search(r"```yaml\n(.*?)```", section, re.DOTALL)
    assert match, "No values for OpenShift in deployment/README.md"
    return match.group(1)


def _seconds(duration: str) -> float:
    """Convert a duration of HAProxy (e.g., `70s`, `2m`) to seconds.

    Args:
        duration: The duration, with a unit (`ms`, `s`, `m`, `h`) or none
            (milliseconds).

    Returns:
        The duration in seconds.
    """
    match = re.fullmatch(r"(\d+)(ms|s|m|h)?", duration)
    assert match, f"Not a duration: {duration}"
    factor = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, None: 0.001}[match.group(2)]
    return int(match.group(1)) * factor


@pytest.mark.parametrize(
    ("duration", "expected"),
    [("70s", 70), ("2m", 120), ("1h", 3600), ("500ms", 0.5), ("500", 0.5)],
)
def test_seconds(duration: str, expected: float) -> None:
    """Durations of HAProxy are read in their units, milliseconds by default.

    Args:
        duration: The duration.
        expected: Its seconds.
    """
    assert _seconds(duration) == expected


def test_route_openshift_values(tmp_path: Path) -> None:
    """The README's values for OpenShift (as on Rahti) render a secure Route.

    The Route terminates TLS and redirects plain HTTP, no Ingress is
    rendered, OpenShift assigns the user IDs, and the router's timeout is
    above the longest request to create a task with the base config (see
    "TES instances" in `docs/configuration.md`).

    Args:
        tmp_path: Directory for the values file.
    """
    values = tmp_path / "openshift.yaml"
    values.write_text(_openshift_values())
    docs = _render(
        "--values",
        str(values),
        "--api-versions",
        "route.openshift.io/v1",
        "--api-versions",
        "security.openshift.io/v1",
    )
    assert ("Ingress", APP) not in docs
    route = docs[("Route", APP)]
    assert route["spec"]["host"] == "tes.example.org"
    assert route["spec"]["tls"] == {
        "termination": "edge",
        "insecureEdgeTerminationPolicy": "Redirect",
    }
    for context in (
        _pod(docs, "Deployment", APP)["securityContext"],
        _container(docs, APP).get("securityContext", {}),
    ):
        assert not {"runAsUser", "runAsGroup", "fsGroup"} & context.keys()
    base = yaml.safe_load((ROOT / "pro_tes/config.yaml").read_text())
    overlay = _overlay(docs)
    timeout = (
        overlay.get("custom", {})
        .get("tes", {})
        .get("timeout", base["custom"]["tes"]["timeout"])
    )
    forward_timeout = (
        overlay.get("plugins", {})
        .get("defaults", {})
        .get("forward_timeout", base["plugins"]["defaults"]["forward_timeout"])
    )
    # The longest request as "TES instances" in `docs/configuration.md` and
    # the comment on `forward_timeout` in `pro_tes/config.yaml` give it: the
    # last forwarding attempt, then getting the state (5 seconds to connect)
    longest = forward_timeout + 2 * timeout + 5
    annotations = route["metadata"]["annotations"]
    assert _seconds(annotations["haproxy.router.openshift.io/timeout"]) > longest


def test_network_policy_app_peers() -> None:
    """The app's NetworkPolicy has no default peers, and needs some."""
    values = yaml.safe_load((CHART / "values.yaml").read_text())
    assert values["protes"]["networkPolicy"] == {"enabled": False, "ingressFrom": []}
    enabled = ("--set", "protes.networkPolicy.enabled=true")
    assert "networkpolicy-peers" in _render_error(*enabled)
    peer = {"podSelector": {"matchLabels": {"app": "proxy"}}}
    docs = _render(
        *enabled, "--set-json", f"protes.networkPolicy.ingressFrom={json.dumps([peer])}"
    )
    assert _peers(_policies(docs)[APP]) == [peer]


@pytest.mark.parametrize(
    ("args", "url", "warnings"),
    [
        ((), "https://tes.example.org", ["The Ingress has no TLS"]),
        (("--set", "protes.ingress.https.enabled=true"), "https://tes.example.org", []),
        (NO_INGRESS, "http://localhost:8080", ["Neither an Ingress"]),
        (
            ("--set", "worker.enabled=false"),
            "https://tes.example.org",
            ["The Ingress has no TLS", "The Celery worker is disabled"],
        ),
    ],
    ids=["ingress", "ingress-https", "none", "no-worker"],
)
def test_notes(args: tuple[str, ...], url: str, warnings: list[str]) -> None:
    """The notes show how to reach the app, with warnings where needed."""
    notes = render_notes("--set", "hostName=tes.example.org", "-n", "tes", *args)
    assert f'curl -X GET "{url}/ga4gh/tes/v1/service-info"' in notes
    for warning in warnings:
        assert warning in notes
    assert notes.count("WARNING") + notes.count("Neither an Ingress") == len(warnings)
    assert "Flower" not in notes


def test_notes_route_disabled() -> None:
    """The notes name a disabled Route, not missing Route support, as reason."""
    args = (
        "--set",
        "hostName=x",
        *NO_INGRESS,
        "--api-versions",
        "route.openshift.io/v1",
    )
    notes = render_notes(*args, "--set", "protes.route.enabled=false")
    assert "Neither an Ingress" in notes
    assert (
        "nor an OpenShift Route\n(protes.route.enabled is false) was created" in notes
    )
    assert "does not serve" not in notes
    notes = render_notes("--set", "hostName=x", *NO_INGRESS)
    assert "(the cluster does\nnot serve route.openshift.io/v1)" in notes
    assert "Neither an Ingress" not in render_notes(*args)


def test_notes_flower() -> None:
    """With Flower, the notes show how to reach it."""
    notes = render_notes("--set", "hostName=x", "-n", "tes", *FLOWER_ON)
    assert f"kubectl port-forward svc/{FLOWER} 5555:5555 -n tes" in notes


def test_plugin_store_secret() -> None:
    """`pluginStore.existingSecret` reaches the app and the worker only as a Secret.

    It is no setting of the app, so that it must stay out of the config
    overlay, in which FOCA refuses unknown keys.
    """
    docs = _render("--set", "pluginStore.existingSecret=store-key")
    for name in (APP, WORKER):
        assert _secret_refs(_container(docs, name))[
            "FOCA_PLUGINS_STORE_KEY_SECRET"
        ] == ("store-key", "store-key-secret")
    assert "existingSecret" not in _overlay(docs).get("plugins", {})
    assert "pluginStore" not in _overlay(docs)


def test_plugin_store_secret_default() -> None:
    """Without a Secret, the app and the worker get no key secret."""
    docs = _render()
    for name in (APP, WORKER):
        assert "FOCA_PLUGINS_STORE_KEY_SECRET" not in _env(_container(docs, name))


def test_plugin_store_secret_in_config() -> None:
    """Rendering fails on the key secret in the config, which is a ConfigMap."""
    error = _render_error(
        "--set-json",
        'config.plugins={"defaults": {"store": {"key_secret": "x"}}}',
    )
    assert "key_secret" in error


def test_replicas_default() -> None:
    """By default, the app has one pod and no PodDisruptionBudget."""
    docs = _render()
    assert docs[("Deployment", APP)]["spec"]["replicas"] == 1
    assert not [key for key in docs if key[0] == "PodDisruptionBudget"]


def test_replicas_budget() -> None:
    """With several pods, a PodDisruptionBudget covers those of the app."""
    docs = _render("--set", "protes.replicas=2")
    assert docs[("Deployment", APP)]["spec"]["replicas"] == 2
    budget = docs[("PodDisruptionBudget", APP)]
    assert budget["spec"]["maxUnavailable"] == 1
    selector = budget["spec"]["selector"]["matchLabels"]
    assert selector
    assert selector == docs[("Deployment", APP)]["spec"]["selector"]["matchLabels"]


@pytest.mark.parametrize(
    ("setting", "value", "expected"),
    [("minAvailable", "50%", "50%"), ("maxUnavailable", "0", 0)],
)
def test_replicas_budget_settings(setting: str, value: str, expected: Any) -> None:
    """The settings of the budget are rendered, in place of its default."""
    docs = _render(
        "--set",
        "protes.replicas=2",
        "--set-string" if value.endswith("%") else "--set",
        f"protes.podDisruptionBudget.{setting}={value}",
    )
    spec = docs[("PodDisruptionBudget", APP)]["spec"]
    assert spec[setting] == expected
    other = {"minAvailable", "maxUnavailable"} - {setting}
    assert not other & set(spec)


def test_replicas_budget_both_settings() -> None:
    """Rendering fails if the budget sets both of its limits."""
    error = _render_error(
        "--set",
        "protes.replicas=2",
        "--set",
        "protes.podDisruptionBudget.minAvailable=1",
        "--set",
        "protes.podDisruptionBudget.maxUnavailable=1",
    )
    assert "podDisruptionBudget" in error


def test_replicas_at_least_one() -> None:
    """Rendering fails without pods of the app."""
    assert "replicas" in _render_error("--set", "protes.replicas=0")


def test_worker_replicas() -> None:
    """The worker's number of pods is independent of the app's."""
    docs = _render("--set", "protes.replicas=3", "--set", "worker.replicas=2")
    assert docs[("Deployment", APP)]["spec"]["replicas"] == 3
    assert docs[("Deployment", WORKER)]["spec"]["replicas"] == 2


def test_replicas_budget_disabled() -> None:
    """`protes.podDisruptionBudget.enabled: false` renders no budget."""
    docs = _render(
        "--set",
        "protes.replicas=2",
        "--set",
        "protes.podDisruptionBudget.enabled=false",
    )
    assert not [key for key in docs if key[0] == "PodDisruptionBudget"]


@pytest.mark.parametrize("probe", ["startupProbe", "readinessProbe", "livenessProbe"])
def test_app_probe_override(probe: str) -> None:
    """A probe of the values replaces the default one of the app's container."""
    spec = {"tcpSocket": {"port": 8080}, "periodSeconds": 7}
    docs = _render("--set-json", f"protes.{probe}={json.dumps(spec)}")
    assert _container(docs, APP)[probe] == spec


def test_issuers_with_own_audiences() -> None:
    """No global audience is needed if each issuer has an audience of its own."""
    issuers = [{"issuer": "https://x.org/", "audience": ["a"]}]
    docs = _render(
        "--set-json",
        f"config.security.auth.issuers={json.dumps(issuers)}",
        audience=None,
    )
    assert _overlay(docs)["security"]["auth"]["issuers"] == issuers


def test_issuers_mixed_audiences() -> None:
    """A global audience is needed unless each issuer has one of its own."""
    issuers = [{"issuer": "https://x.org/", "audience": ["a"]}, "https://y.org/"]
    error = _render_error(
        "--set-json",
        f"config.security.auth.issuers={json.dumps(issuers)}",
        audience=None,
    )
    assert "audience" in error


def test_ci_values() -> None:
    """The values of CI render, and set what each deployment must set."""
    assert HELM is not None
    for files in (["test-values.yaml"], ["test-values.yaml", "optional-values.yaml"]):
        args = [arg for name in files for arg in ("-f", str(CHART / "ci" / name))]
        docs = render(
            *args,
            mongodb_secret=None,
            broker_secret=None,
            issuer=None,
            group_claim=None,
            admin_group=None,
            audience=None,
        )
        assert any(doc["kind"] == "Deployment" for doc in docs)
