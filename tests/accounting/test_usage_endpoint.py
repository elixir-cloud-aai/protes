"""Tests of serving the resources that tasks used (`GET /usage`).

Every caller gets the totals of their own tasks and of the tasks that
service clients ran for them; admins get, besides, anonymous totals over all
tasks, withheld below a minimum number of tasks (#569).
"""

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from typing import Any

from connexion import FlaskApp
from flask.testing import FlaskClient
from foca import get_custom_config
from pydantic import ValidationError
from pymongo import MongoClient
import pytest
import tes
import yaml

from pro_tes.accounting import Accounting, usage_record
from pro_tes.accounting.notes import store_notes
from pro_tes.accounting.report import GROUPINGS
from pro_tes.accounting.tool import task_tool
from pro_tes.accounting.transfer import input_transfer_estimate
from pro_tes.app import init_app
from pro_tes.config_models import CustomConfig
from tests.accounting.test_report import NO_MEASURED, NO_TRANSFER
from tests.accounting.test_transfer import provenance
from tests.conftest import (
    ADMIN,
    ADMIN_USER,
    DB,
    OTHER_USER,
    OUTSIDER,
    USER,
    make_headers,
    reset_gateway,
    set_overlays,
    subject,
)
from tests.ga4gh.tes.test_service_clients import (
    CLIENT_OWNER,
    client_headers,
    service_overlay,
    use_overlay,
)

PATH = "/ga4gh/tes/v1/usage"
ROOT = Path(__file__).parents[2]
SPEC = ROOT / "pro_tes" / "api" / "additions.openapi.yaml"
START = datetime(2026, 11, 1, tzinfo=UTC)
# Totals of one task of `record()` (1 CPU core, for an hour)
ONE_TASK = {
    "tasks": 1,
    "untimed_tasks": 0,
    "wall_seconds": 3600.0,
    "cpu_core_seconds": 3600.0,
    "ram_gb_seconds": 0.0,
    "disk_gb_seconds": 0.0,
    "energy_kwh": 0,
    "g_co2e": 0,
    "energy_tasks": 0,
    "g_co2e_tasks": 0,
    "g_co2e_live_tasks": 0,
    **NO_TRANSFER,
    **NO_MEASURED,
}


def record(
    mongo_client: MongoClient[dict[str, Any]],
    task_id: str,
    user_id: str,
    day: int = 0,
    acting_for: str | None = None,
) -> None:
    """Store the usage record of a task that ran for an hour with 1 CPU core.

    Args:
        mongo_client: The MongoDB client.
        task_id: Identifier of the task.
        user_id: Owner of the task, as stored.
        day: Days after `START` that the task started.
        acting_for: The user that a service client ran the task for, if any.
    """
    start = START + timedelta(days=day)
    document: dict[str, Any] = {
        "user_id": user_id,
        "task": {"id": task_id, "resources": {"cpu_cores": 1}},
    }
    if acting_for is not None:
        document["acting_for"] = acting_for
    mongo_client[DB]["usage"].insert_one(
        usage_record(
            document=document,
            logs=[tes.TaskLog(start_time=start, end_time=start + timedelta(hours=1))],
            backend="https://tes.example.org",
            state="COMPLETE",
            now=start + timedelta(hours=2),
        )
    )


def measure(mongo_client: MongoClient[dict[str, Any]], task_id: str) -> None:
    """Add an estimate of moved input data to the record of a task.

    1000 input bytes, 800 located, 600 of them near the backend that ran it
    (cf. `tests.accounting.test_transfer.ANNOTATIONS`).

    Args:
        mongo_client: The MongoDB client.
        task_id: Identifier of the task.
    """
    mongo_client[DB]["usage"].update_one(
        {"_id": task_id},
        {"$set": {"input_transfer_estimate": input_transfer_estimate(provenance())}},
    )


@pytest.fixture
def records(mongo_client: MongoClient[dict[str, Any]]) -> None:
    """Records of a task of `USER` and one of `ADMIN_USER`, a day apart.

    And one of a task that the service client `engine` ran for `OTHER_USER`,
    on the first day.
    """
    record(mongo_client, "T1", subject(USER))
    record(mongo_client, "T2", subject(ADMIN_USER), day=1)
    record(mongo_client, "T3", "client:engine", acting_for=subject(OTHER_USER))


def set_minimum(app: FlaskApp, minimum: int) -> None:
    """Set the minimum number of tasks of anonymous totals.

    Args:
        app: The app.
        minimum: The minimum (`custom.accounting.min_aggregate_tasks`).
    """
    with app.app.app_context():
        get_custom_config(CustomConfig).accounting = Accounting(
            min_aggregate_tasks=minimum
        )


def test_get_own_usage(client: FlaskClient, records: None) -> None:
    """Users get the totals of their own tasks only, without anonymous totals.

    By default, nothing is recorded.
    """
    response = client.get(PATH)
    assert response.status_code == 200
    assert response.get_json() == {
        "recording": False,
        "users": [{"user_id": subject(USER), **ONE_TASK}],
    }


def test_get_usage_acting_for(client: FlaskClient, records: None) -> None:
    """Users get the totals of the tasks service clients ran for them.

    As a row of their own, per service client, with `acting_for`.
    """
    response = client.get(PATH, headers=make_headers(OTHER_USER))
    assert response.status_code == 200
    assert response.get_json()["users"] == [
        {"user_id": "client:engine", "acting_for": subject(OTHER_USER), **ONE_TASK}
    ]


def test_get_usage_owned_and_acting_for(
    client: FlaskClient, records: None, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """Totals of own tasks come first, then those run for the user."""
    record(mongo_client, "T4", subject(OTHER_USER))
    users = client.get(PATH, headers=make_headers(OTHER_USER)).get_json()["users"]
    assert users == [
        {"user_id": subject(OTHER_USER), **ONE_TASK},
        {"user_id": "client:engine", "acting_for": subject(OTHER_USER), **ONE_TASK},
    ]
    response = client.get(
        PATH,
        query_string={"group_by": "acting_for"},
        headers=make_headers(OTHER_USER),
    )
    assert response.get_json()["users"][0] == {
        "user_id": subject(OTHER_USER),
        "acting_for": None,
        **ONE_TASK,
    }


@pytest.mark.parametrize("user", [OUTSIDER, ADMIN])
def test_get_usage_no_own_tasks(client: FlaskClient, records: None, user: str) -> None:
    """Callers without tasks, also without a role, get no rows."""
    response = client.get(PATH, headers=make_headers(user))
    assert response.status_code == 200
    assert response.get_json()["users"] == []


@pytest.mark.parametrize("user", [USER, OTHER_USER, OUTSIDER])
def test_get_usage_no_aggregate(
    app: FlaskApp, client: FlaskClient, records: None, user: str
) -> None:
    """Callers without the role `admin` get no anonymous totals (#577).

    Also with a minimum that would give them.
    """
    set_minimum(app, 1)
    response = client.get(PATH, headers=make_headers(user))
    assert response.status_code == 200
    assert "aggregate" not in response.get_json()


def test_get_own_usage_filtered(client: FlaskClient, records: None) -> None:
    """Users may name themselves in the filters, and limit the time range.

    UTC without time zone; `t` and `z` may be lowercase, as in RFC 3339.
    `user_id` limits the totals to own tasks, `acting_for` to the tasks run
    for the user; both together match no task.
    """
    me = subject(OTHER_USER)
    headers = make_headers(OTHER_USER)
    response = client.get(PATH, query_string={"user_id": me}, headers=headers)
    assert response.get_json()["users"] == []
    response = client.get(PATH, query_string={"acting_for": me}, headers=headers)
    assert [row["user_id"] for row in response.get_json()["users"]] == ["client:engine"]
    response = client.get(
        PATH, query_string={"user_id": me, "acting_for": me}, headers=headers
    )
    assert response.get_json()["users"] == []
    response = client.get(
        PATH,
        query_string={"since": "2026-11-02t00:00:00", "until": "2026-11-03T00:00:00z"},
        headers=make_headers(ADMIN_USER),
    )
    assert response.status_code == 200
    assert [row["user_id"] for row in response.get_json()["users"]] == [
        subject(ADMIN_USER)
    ]
    response = client.get(
        PATH, query_string={"since": "2026-11-02T00:00:00Z"}, headers=headers
    )
    assert response.get_json()["users"] == []


@pytest.mark.parametrize("user", [USER, ADMIN, ADMIN_USER])
@pytest.mark.parametrize("name", ["user_id", "acting_for"])
@pytest.mark.parametrize("other", [subject(OTHER_USER), "client:engine", OTHER_USER])
def test_get_usage_of_others_forbidden(
    client: FlaskClient, records: None, user: str, name: str, other: str
) -> None:
    """Nobody may name others in the filters (`403`), admins neither."""
    response = client.get(PATH, query_string={name: other}, headers=make_headers(user))
    assert response.status_code == 403
    assert response.get_json()["detail"].startswith(
        "The usage of the tasks of others can't be requested"
    )


def test_head_usage(client: FlaskClient, records: None) -> None:
    """Callers may send `HEAD` requests for their usage."""
    assert client.head(PATH).status_code == 200


def test_get_usage_aggregate_ignores_grouping(
    app: FlaskApp, client: FlaskClient, records: None
) -> None:
    """The anonymous totals are the same with any grouping."""
    set_minimum(app, 1)
    headers = make_headers(ADMIN)
    aggregates = [
        client.get(PATH, query_string=query, headers=headers).get_json()["aggregate"]
        for query in ({}, {"group_by": "acting_for"})
    ]
    assert aggregates[0] == aggregates[1]
    assert aggregates[0]["tasks"] == 3


@pytest.mark.parametrize("user", [ADMIN, ADMIN_USER])
def test_get_usage_aggregate(
    app: FlaskApp, client: FlaskClient, records: None, user: str
) -> None:
    """Admins get anonymous totals over all tasks, besides their own totals."""
    set_minimum(app, 3)
    report = client.get(PATH, headers=make_headers(user)).get_json()
    assert report["aggregate"] == {
        "withheld": False,
        "tasks": 3,
        "untimed_tasks": 0,
        "wall_seconds": 3 * 3600.0,
        "cpu_core_seconds": 3 * 3600.0,
        "ram_gb_seconds": 0.0,
        "disk_gb_seconds": 0.0,
        "energy_kwh": None,
        "g_co2e": None,
        "energy_tasks": 0,
        "g_co2e_tasks": 0,
        "g_co2e_live_tasks": None,
        # sums of estimates over fewer tasks with one than the minimum
        **NO_TRANSFER,
        **dict.fromkeys(
            [key for key in NO_TRANSFER if not key.startswith("transfer_")]
        ),
        # withheld: no task has checked CPU time
        **NO_MEASURED,
        "measured_cpu_seconds": None,
    }
    own = [row["user_id"] for row in report["users"]]
    assert own == ([subject(ADMIN_USER)] if user == ADMIN_USER else [])


def test_get_usage_aggregate_time_range(
    app: FlaskApp, client: FlaskClient, records: None
) -> None:
    """The anonymous totals are limited by `since` and `until`."""
    set_minimum(app, 1)
    response = client.get(
        PATH,
        query_string={"since": "2026-11-02T00:00:00Z"},
        headers=make_headers(ADMIN),
    )
    assert response.get_json()["aggregate"]["tasks"] == 1


def test_get_usage_aggregate_withheld_default(
    client: FlaskClient, records: None
) -> None:
    """Totals over fewer tasks than the minimum (5 by default) are withheld."""
    report = client.get(PATH, headers=make_headers(ADMIN)).get_json()
    assert report["aggregate"] == {"withheld": True}


@pytest.mark.parametrize(("minimum", "withheld"), [(3, False), (4, True)])
def test_get_usage_aggregate_withheld_configured(
    app: FlaskApp, client: FlaskClient, records: None, minimum: int, withheld: bool
) -> None:
    """The minimum is configurable (`min_aggregate_tasks`)."""
    set_minimum(app, minimum)
    aggregate = client.get(PATH, headers=make_headers(ADMIN)).get_json()["aggregate"]
    if withheld:
        assert aggregate == {"withheld": True}
    else:
        assert aggregate["withheld"] is False
        assert aggregate["tasks"] == 3


def test_get_usage_aggregate_empty(app: FlaskApp, client: FlaskClient) -> None:
    """Without records, the anonymous totals are withheld, also at minimum 1."""
    set_minimum(app, 1)
    report = client.get(PATH, headers=make_headers(ADMIN)).get_json()
    assert report["aggregate"] == {"withheld": True}


@pytest.mark.parametrize("minimum", [0, -1])
def test_minimum_at_least_one(minimum: int) -> None:
    """The minimum number of tasks of anonymous totals is at least 1."""
    with pytest.raises(ValidationError):
        Accounting(min_aggregate_tasks=minimum)


def test_minimum_default() -> None:
    """The minimum is 5 by default, also in the base config."""
    assert Accounting().min_aggregate_tasks == 5
    config = yaml.safe_load((ROOT / "pro_tes" / "config.yaml").read_text())
    assert config["custom"]["accounting"]["min_aggregate_tasks"] == 5


def test_get_usage_service_client(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_env: None,
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Service clients get their own totals, split by named users on request."""
    use_overlay(monkeypatch, tmp_path, service_overlay())
    reset_gateway()
    client = init_app().app.test_client()
    record(mongo_client, "T1", CLIENT_OWNER, acting_for=subject(USER))
    record(mongo_client, "T2", CLIENT_OWNER, acting_for=subject(OTHER_USER))
    record(mongo_client, "T3", subject(USER))
    response = client.get(PATH, headers=client_headers())
    assert response.status_code == 200
    # anonymous totals are for admins only (#577)
    assert "aggregate" not in response.get_json()
    (row,) = response.get_json()["users"]
    assert (row["user_id"], row["tasks"], row["wall_seconds"]) == (
        CLIENT_OWNER,
        2,
        7200.0,
    )
    response = client.get(
        PATH, query_string={"group_by": "acting_for"}, headers=client_headers()
    )
    rows = response.get_json()["users"]
    assert [(row["user_id"], row["acting_for"]) for row in rows] == [
        (CLIENT_OWNER, subject(USER)),
        (CLIENT_OWNER, subject(OTHER_USER)),
    ]
    response = client.get(
        PATH, query_string={"user_id": CLIENT_OWNER}, headers=client_headers()
    )
    (row,) = response.get_json()["users"]
    assert (row["user_id"], row["tasks"]) == (CLIENT_OWNER, 2)
    response = client.get(
        PATH, query_string={"acting_for": subject(USER)}, headers=client_headers()
    )
    assert response.status_code == 403


def test_get_usage_group_by_invalid(client: FlaskClient) -> None:
    """Other groupings get `400`."""
    response = client.get(PATH, query_string={"group_by": "state"})
    assert response.status_code == 400


def test_get_usage_groupings_in_spec() -> None:
    """The groupings of the API spec are those of the totals."""
    spec = yaml.safe_load(SPEC.read_text())
    (parameter,) = (
        parameter
        for parameter in spec["paths"]["/usage"]["get"]["parameters"]
        if parameter["name"] == "group_by"
    )
    assert parameter["schema"]["enum"] == list(GROUPINGS)


def test_get_usage_recording(app: FlaskApp, client: FlaskClient) -> None:
    """The report tells whether usage is recorded."""
    with app.app.app_context():
        get_custom_config(CustomConfig).accounting = Accounting(enabled=True)
    response = client.get(PATH)
    assert response.get_json() == {"recording": True, "users": []}


@pytest.mark.parametrize(
    "value",
    [
        "yesterday",
        "9999-12-31T23:59:59-05:00",
        "0001-01-01T00:00:00+01:00",
        "2026-11-01",
        "20261101T000000Z",
        "2026-11-01T00:00",
        "2026-W44-7T00:00:00Z",
        "2016-12-31T23:59:60Z",
        "2026-11-01T00:00:00+05:60",
    ],
)
@pytest.mark.parametrize("name", ["since", "until"])
def test_get_usage_invalid_time(client: FlaskClient, name: str, value: str) -> None:
    """Invalid times are rejected (`400`).

    Also times out of range in UTC, and ISO 8601 values that are no RFC 3339
    date-time (e.g., dates without time).
    """
    response = client.get(PATH, query_string={name: value}, headers=make_headers(ADMIN))
    assert response.status_code == 400
    assert response.get_json()["detail"] == (
        "`since` or `until` is no valid time (RFC 3339)."
    )


def test_get_usage_anonymous(anonymous_client: FlaskClient) -> None:
    """Requests without access token get `401`."""
    assert anonymous_client.get(PATH).status_code == 401


@pytest.mark.parametrize("user", [USER, OUTSIDER])
def test_get_usage_reports_forbidden(client: FlaskClient, user: str) -> None:
    """Execution reports stay for admins only."""
    response = client.get(f"{PATH}/reports", headers=make_headers(user))
    assert response.status_code == 403


@pytest.mark.parametrize(
    ("rule", "error"),
    [(["p", "admin", PATH, "(GET)|(HEAD)"], RuntimeError), (None, ValueError)],
    ids=["rule", "null"],
)
def test_old_usage_rule_refused(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    app_env: None,
    rule: list[str] | None,
    error: type[Exception],
) -> None:
    """Overlays that name the former rule `admins-get-usage` stop the start.

    A rule under the old name is refused by proTES (it was renamed to
    `authenticated-get-usage`); removing it (`null`) is refused by FOCA, as
    the rule is no longer in the base config.
    """
    overlay = tmp_path / "policies.yaml"
    overlay.write_text(
        yaml.safe_dump(
            {"security": {"access_control": {"policies": {"admins-get-usage": rule}}}}
        ),
        encoding="utf-8",
    )
    set_overlays(monkeypatch, overlay)
    reset_gateway()
    with pytest.raises(error, match="admins-get-usage"):
        init_app()


def test_usage_indexes(
    app: FlaskApp, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """The records have indexes for the time ranges, also per user.

    Also per user that service clients ran tasks for.
    """
    keys = [
        list(index["key"])
        for index in mongo_client[DB]["usage"].index_information().values()
    ]
    assert [("finished_at", 1)] in keys
    assert [("user_id", 1), ("finished_at", 1)] in keys
    assert [("acting_for", 1), ("finished_at", 1)] in keys


# Sums of the estimate of one task of `measure()`
ONE_ESTIMATE = {
    "transfer_tasks": 1,
    "sized_inputs": 3,
    "unsized_inputs": 1,
    "input_bytes": 1000,
    "located_input_bytes": 800,
    "transfer_site_tasks": 1,
    "local_input_bytes": 600,
    "cross_site_input_bytes": 400,
}


def test_get_own_usage_input_transfer(
    client: FlaskClient, records: None, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """Users get the sums of the estimates of moved input data of their tasks.

    Not those of others' tasks; without measured tasks, 0 (with 0 tasks).
    """
    measure(mongo_client, "T2")
    assert client.get(PATH).get_json()["users"][0] == {
        "user_id": subject(USER),
        **ONE_TASK,
    }
    measure(mongo_client, "T1")
    response = client.get(PATH)
    assert response.get_json()["users"] == [
        {"user_id": subject(USER), **ONE_TASK, **ONE_ESTIMATE}
    ]


@pytest.mark.parametrize(("measured", "withheld"), [(2, True), (3, False)])
def test_get_usage_aggregate_input_transfer(
    app: FlaskApp,
    client: FlaskClient,
    records: None,
    mongo_client: MongoClient[dict[str, Any]],
    measured: int,
    withheld: bool,
) -> None:
    """Admins get anonymous sums of the estimates, `null` below the minimum."""
    set_minimum(app, 3)
    for task_id in ("T1", "T2", "T3")[:measured]:
        measure(mongo_client, task_id)
    aggregate = client.get(PATH, headers=make_headers(ADMIN)).get_json()["aggregate"]
    assert aggregate["withheld"] is False
    assert aggregate["transfer_tasks"] == measured
    if withheld:
        assert aggregate["input_bytes"] is None
        assert aggregate["cross_site_input_bytes"] is None
    else:
        assert {key: aggregate[key] for key in ONE_ESTIMATE} == {
            key: value * 3 for key, value in ONE_ESTIMATE.items()
        }


# Marker in notes of plugins, which only owners get (#639)
NOTE_MARKER = "plugin-note-4711"


@pytest.mark.parametrize("user", [ADMIN, ADMIN_USER, USER])
def test_get_usage_without_notes(
    app: FlaskApp,
    client: FlaskClient,
    records: None,
    mongo_client: MongoClient[dict[str, Any]],
    user: str,
) -> None:
    """Notes of plugins enter neither the totals nor the anonymous ones."""
    set_minimum(app, 1)
    with app.app.app_context():
        store_notes(
            mongo_client[DB]["usage"],
            "T1",
            {"generic.metrics.label": json.dumps({"grade": NOTE_MARKER})},
        )
    response = client.get(PATH, headers=make_headers(user))
    assert response.status_code == 200
    assert NOTE_MARKER not in response.get_data(as_text=True)
    assert "plugin_notes" not in response.get_data(as_text=True)


@pytest.mark.parametrize("user", [ADMIN, ADMIN_USER])
def test_get_usage_reports_without_notes(
    app: FlaskApp,
    client: FlaskClient,
    records: None,
    mongo_client: MongoClient[dict[str, Any]],
    user: str,
) -> None:
    """Notes of plugins don't enter execution reports."""
    with app.app.app_context():
        store_notes(
            mongo_client[DB]["usage"],
            "T1",
            {"generic.metrics.label": json.dumps({"grade": NOTE_MARKER})},
        )
    # execution reports cover tasks with a tool only
    mongo_client[DB]["usage"].update_many(
        {}, {"$set": {"tool": task_tool({"executors": [{"image": "ubuntu:24.04"}]})}}
    )
    response = client.get(f"{PATH}/reports", headers=make_headers(user))
    assert response.status_code == 200
    assert response.get_json()
    assert NOTE_MARKER not in response.get_data(as_text=True)
    assert "plugin_notes" not in response.get_data(as_text=True)
