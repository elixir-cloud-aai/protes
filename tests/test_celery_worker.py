"""Tests of the Celery worker entry point."""

from unittest.mock import MagicMock, patch

from celery.utils.quorum_queues import detect_quorum_queues
from foca.models.config import Config
from kombu.transport.native_delayed_delivery import calculate_routing_key
import pytest

from pro_tes import celery_worker
from pro_tes.config_models import ClientCredentials, CustomConfig, Tes
from pro_tes.ga4gh.tes.backends import CLIENT_ID_ENV, CLIENT_SECRET_ENV


@pytest.fixture
def custom(monkeypatch: pytest.MonkeyPatch) -> CustomConfig:
    """Custom configuration of the worker, restored after the test.

    Returns:
        A copy of the custom configuration, used by the worker.
    """
    conf = celery_worker.celery.conf.foca
    original = conf.model_extra["custom"]
    copy = original.model_copy(deep=True)
    monkeypatch.setitem(conf.model_extra, "custom", copy)
    return copy


def test_worker_backends_checked(
    custom: CustomConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker doesn't start without the credentials of its backends."""
    custom.tes = Tes(
        backends=[{"type": "ga4gh-tes", "url": "https://tes.example.org"}],  # type: ignore[arg-type]
        client_credentials=ClientCredentials(issuer="https://idp.example.org/"),
    )
    monkeypatch.delenv(CLIENT_ID_ENV, raising=False)
    monkeypatch.delenv(CLIENT_SECRET_ENV, raising=False)
    with pytest.raises(SystemExit, match=CLIENT_ID_ENV):
        celery_worker.check_worker_backends()
    monkeypatch.setenv(CLIENT_ID_ENV, "protes")
    monkeypatch.setenv(CLIENT_SECRET_ENV, "secret")
    celery_worker.check_worker_backends()


def test_worker_without_custom_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker doesn't start without the custom configuration."""
    monkeypatch.setitem(celery_worker.celery.conf, "foca", Config())
    with pytest.raises(SystemExit, match="custom configuration"):
        celery_worker.check_worker_backends()


def test_worker_registry_needs_public_url(
    custom: CustomConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker doesn't start with registries, but without a public URL.

    It starts with one.
    """
    custom.tes = Tes(
        backends=[  # type: ignore[arg-type]
            {
                "type": "ga4gh-service-registry",
                "url": "https://registry.example.org",
                "auth": "none",
            }
        ]
    )
    server = celery_worker.celery.conf.foca.server
    monkeypatch.setattr(server, "public_url", None)
    with pytest.raises(SystemExit, match=r"server\.public_url"):
        celery_worker.check_worker_backends()
    monkeypatch.setattr(server, "public_url", "https://protes.example.org")
    celery_worker.check_worker_backends()


def test_default_queue_quorum_on_topic_exchange() -> None:
    """Tasks go to proTES's own quorum queue, on a topic exchange.

    So that RabbitMQ delays scheduled polls (native delayed delivery),
    which needs quorum queues and no direct exchange (issue #549).
    """
    conf = celery_worker.celery.conf
    assert conf.task_default_queue == celery_worker.QUEUE
    queue = celery_worker.celery.amqp.queues[celery_worker.QUEUE]
    assert queue.queue_arguments == {"x-queue-type": "quorum"}
    assert queue.exchange.name == celery_worker.QUEUE
    assert queue.exchange.type == "topic"
    assert queue.routing_key == celery_worker.QUEUE
    assert detect_quorum_queues(celery_worker.celery, "amqp") == (
        True,
        celery_worker.QUEUE,
    )


def test_legacy_queue_consumed() -> None:
    """Workers also consume Celery's default queue, of earlier versions.

    So that polls that workers of earlier versions scheduled there still run
    during a rolling upgrade; it stays classic, as it can't be declared
    again as a quorum queue.
    """
    queue = celery_worker.celery.amqp.queues[celery_worker.LEGACY_QUEUE]
    assert celery_worker.LEGACY_QUEUE == "celery"
    assert not queue.queue_arguments
    assert queue.exchange.name == "celery"
    assert queue.exchange.type == "direct"


def test_delay_queue_type() -> None:
    """RabbitMQ's delay queues are of the configured type."""
    conf = celery_worker.celery.conf
    assert conf.broker_native_delayed_delivery_queue_type == (
        celery_worker.DELAY_QUEUE_TYPE
    )


def test_scheduled_poll_delayed_in_broker() -> None:
    """A poll scheduled with a countdown goes to RabbitMQ's delay exchange.

    Instead of to the queue, from which the worker would get it at once and
    hold it until it is due; polls without a countdown go to the queue.
    """
    app = celery_worker.celery
    with (
        patch.object(app.amqp, "send_task_message") as send,
        patch.object(
            type(app.producer_pool.connections.connection.transport),
            "driver_type",
            "amqp",
        ),
    ):
        app.send_task("tasks.track_run_progress", countdown=600, producer=MagicMock())
        app.send_task("tasks.track_run_progress", producer=MagicMock())
    delayed, direct = (call.kwargs for call in send.call_args_list)
    assert delayed["exchange"].name == "celery_delayed_27"
    assert delayed["routing_key"] == calculate_routing_key(600, celery_worker.QUEUE)
    assert direct["queue"].name == celery_worker.QUEUE
