"""Tests of the usage of tasks that service clients run for users.

From the request that creates the task, through the worker that records its
usage, to the named user's totals (`GET /usage`, #577).
"""

from datetime import UTC, datetime, timedelta
from typing import Any

from connexion import FlaskApp
from foca import get_collection, get_custom_config
from pymongo import MongoClient
import pytest
import tes

from pro_tes.accounting import Accounting
from pro_tes.config_models import CustomConfig
from pro_tes.tasks.track_task_progress import _pending_usage, _store_usage
from pro_tes.utils.db import TASK_COLLECTION, TASK_DB
from tests.conftest import OTHER_USER, USER, make_headers, subject
from tests.ga4gh.tes.conftest import FakeBackend, stored
from tests.ga4gh.tes.test_identity import HEADER
from tests.ga4gh.tes.test_service_clients import CLIENT_OWNER, client_headers, create

PATH = "/ga4gh/tes/v1/usage"
START = datetime(2026, 11, 1, tzinfo=UTC)


@pytest.fixture
def app(on_behalf_app: FlaskApp) -> FlaskApp:
    """App of the fixtures of fake backends: the one acting for users."""
    return on_behalf_app


def test_usage_acting_for(
    app: FlaskApp,
    backend: type[FakeBackend],
    tracked: list[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """The named user gets the totals of the tasks a service client ran for them.

    The client sends the user's `sub` (`on_behalf_of_header`); the user's
    own token has the same `sub` (`claim_identity` is `sub`) and issuer as
    the client's, so that the stored `acting_for` is the user's identity.
    The worker records the usage when the task finished.
    """
    client = app.app.test_client()
    task_id = create(client, {**client_headers(), HEADER: USER})
    assert stored(mongo_client, task_id)["acting_for"] == subject(USER)
    (kwargs,) = tracked
    response = tes.Task(
        state="COMPLETE",
        logs=[tes.TaskLog(start_time=START, end_time=START + timedelta(hours=1))],
    )
    with app.app.app_context():
        get_custom_config(CustomConfig).accounting = Accounting(enabled=True)
        pending = _pending_usage(
            collection=get_collection(TASK_DB, TASK_COLLECTION),
            kwargs=kwargs,
            cli=None,
            served=None,
            full=True,
            response=response,
        )
        assert pending is not None
        assert _store_usage(kwargs["worker_id"], pending)
    users = client.get(PATH, headers=make_headers(USER)).get_json()["users"]
    assert [(row["user_id"], row["acting_for"], row["tasks"]) for row in users] == [
        (CLIENT_OWNER, subject(USER), 1)
    ]
    assert users[0]["wall_seconds"] == 3600.0
    assert client.get(PATH, headers=make_headers(OTHER_USER)).get_json()["users"] == []
    (own,) = client.get(PATH, headers=client_headers()).get_json()["users"]
    assert (own["user_id"], own["tasks"]) == (CLIENT_OWNER, 1)
