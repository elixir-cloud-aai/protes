"""Tests of serving the usage record of a task to its owner (#593).

`GET /tasks/{id}/usage` serves the record of the resources that a task
used, with the allocation-based estimate of its energy and emissions, to
the task's owner only, not to admins, as `GET /tasks/{id}/provenance`.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

from flask.testing import FlaskClient
from pymongo import MongoClient
import pytest
import tes

from pro_tes.accounting import FootprintParameters, usage_record
from pro_tes.accounting.notes import store_notes
from pro_tes.accounting.report import TASK_FIELDS
from tests.accounting.test_measured import PLUGIN, document, marker, tesk_logs
from tests.conftest import (
    ADMIN,
    ADMIN_USER,
    DB,
    OTHER_USER,
    OUTSIDER,
    USER,
    make_headers,
)
from tests.ga4gh.tes.conftest import BASE_PATH, stored

START = datetime(2026, 11, 13, 10, 0, tzinfo=UTC)


def usage_path(task_id: str) -> str:
    """Get the path of the usage record of a task.

    Args:
        task_id: Identifier of the task.

    Returns:
        The path.
    """
    return f"{BASE_PATH}/tasks/{task_id}/usage"


@pytest.fixture
def recorded(task_id: str, mongo_client: MongoClient[dict[str, Any]]) -> str:
    """Identifier of a task with a usage record, with an estimate."""
    document = stored(mongo_client, task_id)
    document["task"]["resources"] = {"cpu_cores": 2, "ram_gb": 4}
    record = usage_record(
        document=document,
        logs=[tes.TaskLog(start_time=START, end_time=START + timedelta(hours=1))],
        backend="https://tes.example.org",
        state="COMPLETE",
        now=START + timedelta(hours=2),
        footprint=FootprintParameters(
            zone="SE",
            carbon_intensity=22.6,
            pue=1.56,
            power_per_core=12.0,
            power_per_gb=0.3725,
        ),
    )
    mongo_client[DB]["usage"].insert_one(record)
    return task_id


def test_get_task_usage(
    client: FlaskClient, recorded: str, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """Owners get the record, with the estimate and times of RFC 3339."""
    response = client.get(usage_path(recorded))
    assert response.status_code == 200
    usage = response.get_json()
    assert set(usage) == {*TASK_FIELDS, "plugin_notes"}
    assert usage["task_id"] == recorded
    assert usage["user_id"] == stored(mongo_client, recorded)["user_id"]
    assert usage["start_time"] == "2026-11-13T10:00:00Z"
    assert usage["end_time"] == "2026-11-13T11:00:00Z"
    assert usage["finished_at"] == "2026-11-13T11:00:00Z"
    assert usage["cpu_core_seconds"] == 7200.0
    footprint = usage["footprint"]
    assert footprint["estimate"] == "allocation-based"
    assert footprint["parameters"]["zone"] == "SE"
    assert footprint["energy_kwh"] == pytest.approx(25.49 * 1.56 / 1000)
    assert footprint["g_co2e"] == pytest.approx(25.49 * 1.56 / 1000 * 22.6)


def test_get_task_usage_earlier_record(
    client: FlaskClient, task_id: str, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """Records of earlier versions lack the estimate (`null`)."""
    owner = stored(mongo_client, task_id)["user_id"]
    mongo_client[DB]["usage"].insert_one(
        {"_id": task_id, "task_id": task_id, "user_id": owner, "end_time": "x"}
    )
    usage = client.get(usage_path(task_id)).get_json()
    assert usage["footprint"] is None
    assert usage["end_time"] is None


def test_head_task_usage(client: FlaskClient, recorded: str) -> None:
    """Owners may send `HEAD` requests for the record."""
    assert client.head(usage_path(recorded)).status_code == 200


@pytest.mark.parametrize("user", [OTHER_USER, OUTSIDER, ADMIN, ADMIN_USER])
def test_get_task_usage_forbidden(
    client: FlaskClient, recorded: str, user: str
) -> None:
    """Everyone but the owner gets `403`, admins included."""
    response = client.get(usage_path(recorded), headers=make_headers(user))
    assert response.status_code == 403


@pytest.mark.parametrize("user", [USER, ADMIN])
def test_get_task_usage_unknown(client: FlaskClient, user: str) -> None:
    """Unknown tasks give `403` to everyone, as for `GET /tasks/{id}`."""
    response = client.get(usage_path("NOTASK"), headers=make_headers(user))
    assert response.status_code == 403


def test_get_task_usage_none(client: FlaskClient, task_id: str) -> None:
    """Tasks without a record (e.g., unfinished) give `404`."""
    response = client.get(usage_path(task_id))
    assert response.status_code == 404
    assert response.get_json()["detail"] == "No usage was recorded for the task."


def test_get_task_usage_of_other_owner(
    client: FlaskClient, recorded: str, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """A record of another owner is not served, whatever the rules allow."""
    mongo_client[DB]["usage"].update_one(
        {"_id": recorded}, {"$set": {"user_id": "someone-else"}}
    )
    assert client.get(usage_path(recorded)).status_code == 404


@pytest.fixture
def measured(task_id: str, mongo_client: MongoClient[dict[str, Any]]) -> str:
    """Identifier of a task with a usage record with measured usage (#633)."""
    doc = stored(mongo_client, task_id)
    wrapped = document()
    record = usage_record(
        document={
            **wrapped,
            "user_id": doc["user_id"],
            "task": {**wrapped["task"], "id": task_id},
        },
        logs=tesk_logs(marker(1), marker(2)),
        backend="https://tes.example.org",
        state="COMPLETE",
        now=START + timedelta(hours=2),
        plugins=[PLUGIN],
    )
    mongo_client[DB]["usage"].insert_one(record)
    return task_id


def test_get_task_usage_measured(client: FlaskClient, measured: str) -> None:
    """Owners get the measured usage next to the estimate, labelled."""
    usage = client.get(usage_path(measured)).get_json()
    assert usage["measured"]["measured"] == "reported by the task"
    assert usage["measured"]["reported"] == 2
    assert "measured_cpu_seconds" not in usage
    assert usage["footprint"] is None


@pytest.mark.parametrize("user", [OTHER_USER, OUTSIDER, ADMIN, ADMIN_USER])
def test_get_task_usage_measured_forbidden(
    client: FlaskClient, measured: str, user: str
) -> None:
    """Measured usage is task detail: everyone but the owner gets `403`."""
    response = client.get(usage_path(measured), headers=make_headers(user))
    assert response.status_code == 403


def test_get_task_usage_no_token(anonymous_client: FlaskClient, recorded: str) -> None:
    """Requests without an access token get `401`."""
    assert anonymous_client.get(usage_path(recorded)).status_code == 401


def test_get_task_usage_notes(
    client: FlaskClient, recorded: str, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """Owners get the notes of plugins, by plugin identifier (#639)."""
    assert client.get(usage_path(recorded)).get_json()["plugin_notes"] == {}
    store_notes(
        mongo_client[DB]["usage"],
        recorded,
        {"generic.metrics.label": '{"grade":"C","peers":42}', "other": '{"a":[1]}'},
    )
    usage = client.get(usage_path(recorded)).get_json()
    assert usage["plugin_notes"] == {
        "generic.metrics.label": {"grade": "C", "peers": 42},
        "other": {"a": [1]},
    }


@pytest.mark.parametrize("user", [OTHER_USER, OUTSIDER, ADMIN, ADMIN_USER])
def test_get_task_usage_notes_forbidden(
    client: FlaskClient,
    recorded: str,
    mongo_client: MongoClient[dict[str, Any]],
    user: str,
) -> None:
    """Nobody but the owner gets the notes, admins included."""
    store_notes(mongo_client[DB]["usage"], recorded, {"p": '{"grade":"C"}'})
    response = client.get(usage_path(recorded), headers=make_headers(user))
    assert response.status_code == 403
    assert "grade" not in response.get_data(as_text=True)
