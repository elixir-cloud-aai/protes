"""Tests of the app created from `config.yaml`."""

from importlib.metadata import version
from pathlib import Path
from typing import Any

from connexion import FlaskApp
from flask.testing import FlaskClient
from foca import get_config, get_custom_config
from pymongo import MongoClient
import pytest
import yaml

from pro_tes.app import init_app, run_app
from pro_tes.config_models import CustomConfig, TesServiceEntry
from pro_tes.ga4gh.tes.backends import CLIENT_ID_ENV, CLIENT_SECRET_ENV, CONNECT_TIMEOUT
from tests.conftest import DB, make_headers, set_overlays

BASE_PATH = "/ga4gh/tes/v1"
# Read timeout of reverse proxies in front of proTES (e.g., ingress-nginx's
# default), within which requests to create tasks must end
PROXY_READ_TIMEOUT = 60
# Time left for what the bound of `test_create_task_budget` leaves out: the
# plugins of the default pipeline and the database (cf. "TES instances" in
# `docs/configuration.md` for the other parts that it doesn't cover)
HEADROOM = 5
# Config overlay of the Compose smoke test
SMOKE_CONFIG = Path(__file__).parent / "smoke" / "config.yaml"
# Compose override of the smoke test
SMOKE_COMPOSE = Path(__file__).parent / "smoke" / "compose.yaml"


def test_config(app: FlaskApp) -> None:
    """Debug mode is off, request bodies are limited, the API needs tokens."""
    with app.app.app_context():
        conf = get_config()
    assert conf.server.debug is False
    assert conf.server.max_content_length == 1048576
    assert not any(spec.disable_auth for spec in conf.api.specs)
    assert conf.security.access_control.enabled
    assert conf.security.access_control.enforce


def test_create_task_budget(app: FlaskApp) -> None:
    """With the defaults, creating a task ends within a proxy's read timeout.

    Forwarding attempts start within `plugins.defaults.forward_timeout`; the
    last one may then still take `custom.tes.timeout` to be answered, and
    getting the state of the accepted task takes up to `CONNECT_TIMEOUT` and
    `custom.tes.timeout` more (cf. `TaskRuns`). A guard against drift of the
    defaults only: registry reads, token requests, hosts with several
    addresses and slow plugins aren't covered (see "TES instances" in
    `docs/configuration.md`).
    """
    with app.app.app_context():
        conf = get_config()
        tes = get_custom_config(CustomConfig).tes
    assert conf.plugins is not None
    worst = (
        conf.plugins.defaults.forward_timeout
        + tes.timeout
        + CONNECT_TIMEOUT
        + tes.timeout
    )
    assert worst <= PROXY_READ_TIMEOUT - HEADROOM


def test_service_info(client: FlaskClient) -> None:
    """FOCA serves the configured service info, with the package version."""
    response = client.get(f"{BASE_PATH}/service-info")
    assert response.status_code == 200
    service_info = response.get_json()
    assert service_info["name"] == "proTES"
    assert service_info["version"] == version("pro-tes")
    assert service_info["type"] == {
        "group": "org.ga4gh",
        "artifact": "tes",
        "version": "1.1.0",
    }
    assert service_info["id"] == "org.example.protes"
    assert service_info["organization"] == {
        "name": "Example Organization",
        "url": "https://example.org",
    }
    assert "storage" not in service_info


def test_service_info_not_stored(
    client: FlaskClient, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """The service info is not stored in the database."""
    assert client.get(f"{BASE_PATH}/service-info").status_code == 200
    for db_name in mongo_client.list_database_names():
        assert "service_info" not in (mongo_client[db_name].list_collection_names())


def test_middleware_api_not_registered(client: FlaskClient) -> None:
    """There is no middleware management API: middlewares are configured."""
    assert client.get("/protes/v1/middlewares").status_code == 404


def test_error_problem_details(client: FlaskClient) -> None:
    """Errors are problem details, sent as `application/json`.

    Here, for a task the user doesn't own (an unknown one).
    """
    response = client.get(f"{BASE_PATH}/tasks/UNKNOWN")
    assert response.status_code == 403
    assert response.mimetype == "application/json"
    assert response.get_json() == {
        "title": "Forbidden",
        "status": 403,
        "detail": "The requester is not authorized to perform this action.",
    }


def test_request_body_size_limit(client: FlaskClient) -> None:
    """Request bodies larger than 1 MiB are rejected."""
    response = client.post(
        f"{BASE_PATH}/tasks",
        data=b"x" * (1048576 + 1),
        content_type="application/json",
    )
    assert response.status_code == 413


def test_spec_extensions(client: FlaskClient) -> None:
    """The served spec adds proTES's error responses to the TES operations.

    The operations keep their own fields (cf. `additions.openapi.yaml`).
    """
    spec = client.get(f"{BASE_PATH}/openapi.json").get_json()
    create = spec["paths"]["/tasks"]["post"]
    cancel = spec["paths"]["/tasks/{id}:cancel"]["post"]
    assert set(create["responses"]) == {"200", "413", "429", "502", "503"}
    assert set(cancel["responses"]) == {"200", "409"}
    assert create["operationId"] == "CreateTask"
    body = create["requestBody"]["content"]["application/json"]["schema"]
    assert body == {"$ref": "#/components/schemas/tesTask"}
    assert cancel["operationId"] == "CancelTask"
    assert cancel["parameters"][0]["name"] == "id"
    assert spec["paths"]["/tasks"]["get"]["operationId"] == "ListTasks"
    # FOCA's plugin listing is merged first, so the TES spec's fields win
    assert spec["info"]["title"] == "Task Execution Service"
    assert "/plugins" in spec["paths"]
    problem = {"$ref": "#/components/schemas/ProblemDetails"}
    statuses = [(create, status) for status in ("413", "429", "502", "503")]
    for operation, status in [*statuses, (cancel, "409")]:
        content = operation["responses"][status]["content"]
        assert content["application/json"]["schema"] == problem
    assert "detail" in spec["components"]["schemas"]["ProblemDetails"]["properties"]


def test_validation_details(client: FlaskClient) -> None:
    """Requests rejected by the API's validation get the reason as detail.

    FOCA's validation details (`exceptions.validation_details`), instead of
    the detail mapped to the exception.
    """
    response = client.post(f"{BASE_PATH}/tasks", json={"executors": "none"})
    assert response.status_code == 400
    detail = response.get_json()["detail"]
    assert detail == "'none' is not of type 'array' - 'executors'"


def test_validation_without_reasons(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, app_env: None
) -> None:
    """Without validation reasons, rejected requests name the invalid fields.

    Deployments that set `exceptions.validation_reasons: false` (FOCA's
    default) get a detail that names the invalid fields by location and
    code instead of the validator's reason, which quotes the rejected
    values, and the fields in `errors`.
    """
    overlay = tmp_path / "overlay.yaml"
    overlay.write_text(
        yaml.safe_dump({"exceptions": {"validation_reasons": False}}),
        encoding="utf-8",
    )
    set_overlays(monkeypatch, overlay)
    client = init_app().app.test_client()
    client.environ_base["HTTP_AUTHORIZATION"] = make_headers()["Authorization"]
    response = client.post(f"{BASE_PATH}/tasks", json={"executors": "none"})
    assert response.status_code == 400
    body = response.get_json()
    assert body["detail"] == "Invalid fields: #/executors (invalid-type)"
    assert "none" not in body["detail"]
    assert body["code"] == "invalid-request"
    assert body["type"].endswith("/problems/invalid-request/")
    assert body["errors"] == [
        {
            "detail": "Must be of type array.",
            "pointer": "#/executors",
            "code": "invalid-type",
        }
    ]


@pytest.mark.parametrize(
    "service, fields",
    [
        ({}, "'id', 'organization.url'"),
        (
            {
                "id": "org.tes-proxy",
                "organization": {"name": "My org", "url": "https://my.org"},
            },
            None,
        ),
    ],
)
def test_placeholder_service_info(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_env: None,
    capsys: pytest.CaptureFixture[str],
    service: dict[str, Any],
    fields: str | None,
) -> None:
    """FOCA warns of placeholders of the base config in the service info.

    That is, of values in reserved example domains, naming the fields; there
    is no warning once they are set.
    """
    overlay = tmp_path / "overlay.yaml"
    overlay.write_text(
        yaml.safe_dump({"service_info": {"service": service}}), encoding="utf-8"
    )
    set_overlays(monkeypatch, overlay)
    init_app()
    # FOCA configures logging to stderr
    err = capsys.readouterr().err
    if fields is None:
        assert "reserved example domains" not in err
    else:
        assert err.count("reserved example domains") == 1
        assert f"from a template: {fields};" in err


def test_smoke_test_config(
    monkeypatch: pytest.MonkeyPatch, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """The config overlay of the Compose smoke test is valid.

    It relays tasks to the fake TES backends only: the one of TES 1.0, which
    needs no access tokens, first, then the one of TES 1.1, with access tokens
    of proTES (client ID and secret as in the Compose override), then the one
    with an API path of its own, and the one that requires an API key, for
    tasks that choose them.
    """
    monkeypatch.setenv("FOCA_CONFIG_OVERLAY", str(SMOKE_CONFIG))
    smoke = yaml.safe_load(SMOKE_COMPOSE.read_text())
    app_env = smoke["services"]["protes"]["environment"]
    for name in (CLIENT_ID_ENV, CLIENT_SECRET_ENV, "SMOKE_TES_API_KEY"):
        monkeypatch.setenv(name, app_env[name])
    app = init_app()
    with app.app.app_context():
        custom = get_custom_config(CustomConfig)
    (entry_10, entry, entry_v1, entry_key) = custom.tes.backends.root
    assert isinstance(entry_key, TesServiceEntry)
    assert entry_key.url == "http://fake-tes-key:8080"
    assert entry_key.auth == "api_key"
    assert entry_key.api_key is not None
    assert entry_key.api_key.key_env == "SMOKE_TES_API_KEY"
    key = smoke["services"]["fake-tes-key"]["environment"]["FAKE_TES_API_KEY"]
    assert app_env["SMOKE_TES_API_KEY"] == key
    assert entry_10.url == "http://fake-tes-10:8080"
    assert entry_10.auth == "none"
    assert entry.url == "http://fake-tes:8080"
    assert entry.auth == "client_credentials"
    assert entry_v1.url == "http://fake-tes-v1:8080"
    assert isinstance(entry_v1, TesServiceEntry)
    assert entry_v1.api_path == "/v1"
    assert custom.tes.client_credentials.issuer == "http://fake-tes:8080/oidc/"
    # tasks go through the default pipeline, FOCA's ordered failover
    with app.app.app_context():
        plugins = get_config().plugins
    assert plugins is not None
    pipeline = plugins.pipeline
    assert [alt.plugin for step in pipeline for alt in step.alternatives] == [
        "foca.routing.ordered"
    ]
    # the Celery worker has the same client, and the same API key, from the
    # file named in `SMOKE_TES_API_KEY_FILE` (as mounted at `/smoke`)
    worker_env = dict(smoke["services"]["protes-worker"]["environment"])
    path = worker_env.pop("SMOKE_TES_API_KEY_FILE")
    key_file = SMOKE_CONFIG.parent / path.removeprefix("/smoke/")
    assert key_file.read_text().removesuffix("\n") == key
    assert worker_env == {
        name: value for name, value in app_env.items() if name != "SMOKE_TES_API_KEY"
    }


def test_run_app(app: FlaskApp, monkeypatch: pytest.MonkeyPatch) -> None:
    """The app is run on its configured port."""
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(app, "run", lambda **kwargs: calls.append(kwargs))
    run_app(app)
    assert calls == [{"port": app.port}]


def test_task_indexes(app: FlaskApp, mongo_client: MongoClient[dict[str, Any]]) -> None:
    """Task identifiers are unique, and worker identifiers indexed (#248)."""
    indexes = {
        tuple(index["key"]): index
        for index in mongo_client[DB]["tasks"].index_information().values()
    }
    assert indexes[(("task.id", 1),)].get("unique") is True
    assert not indexes[(("task.id", 1),)].get("sparse")
    assert not indexes[(("worker_id", 1),)].get("unique")
    assert (("task.state", 1), ("tracking.polled_at", 1)) in indexes


def test_task_event_stores_checked(
    monkeypatch: pytest.MonkeyPatch, app_env: None
) -> None:
    """The app doesn't start if a plugin keeps data of all users unkeyed (#639)."""

    def unkeyed() -> None:
        """Fail as the check does."""
        raise RuntimeError("set the key secret of the plugin store")

    monkeypatch.setattr("pro_tes.app.check_task_event_stores", unkeyed)
    with pytest.raises(RuntimeError, match="key secret"):
        init_app()
