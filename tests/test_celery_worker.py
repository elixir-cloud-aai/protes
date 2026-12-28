"""Tests of the Celery worker entry point."""

import logging
import runpy
from unittest.mock import MagicMock, patch

from celery.signals import worker_init, worker_process_init, worker_process_shutdown
from celery.utils.quorum_queues import detect_quorum_queues
from foca.models.config import Config
from foca.plugins import runtime
from kombu.transport.native_delayed_delivery import (
    MAX_LEVEL,
    calculate_routing_key,
    level_name,
)
import pytest

from pro_tes import celery_worker
from pro_tes.accounting import Accounting, Footprint
from pro_tes.config_models import ClientCredentials, CustomConfig, Tes
from pro_tes.ga4gh.tes.backends import CLIENT_ID_ENV, CLIENT_SECRET_ENV
from pro_tes.gateway import GATEWAY
from pro_tes.tasks.track_task_progress import task__track_task_progress
from pro_tes.utils.logs import FOCA_LOGGERS, REDACT_URLS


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
    assert conf.task_default_exchange == celery_worker.QUEUE
    assert conf.task_default_exchange_type == "topic"
    assert conf.task_default_routing_key == celery_worker.QUEUE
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


def test_control_queue_not_exclusive() -> None:
    """The worker's control queue isn't exclusive to its connection.

    An exclusive one (the default since Celery 5.7) stays locked until the
    broker notices that an earlier connection is gone, and the worker exits
    instead of reconnecting.
    """
    mailbox = celery_worker.celery.control.mailbox  # type: ignore[attr-defined]
    assert mailbox.get_queue("celery@worker").exclusive is False


def test_scheduled_poll_delayed_in_broker() -> None:
    """A poll scheduled with a countdown goes to RabbitMQ's delay exchange.

    Instead of to the queue, from which the worker would get it at once and
    hold it until it is due; polls without a countdown go to the queue.
    """
    app = celery_worker.celery
    # Celery delays in the broker only on RabbitMQ (transport driver
    # `amqp`); the tests may use another broker URL, and send nothing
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
    # the delay exchange of the highest level, where delayed messages start
    assert delayed["exchange"].name == level_name(MAX_LEVEL)
    assert delayed["routing_key"] == calculate_routing_key(600, celery_worker.QUEUE)
    assert direct["queue"].name == celery_worker.QUEUE


@pytest.mark.parametrize(
    "delivery_info",
    [
        # a poll delayed in the broker, at the end of the delay chain
        {
            "exchange": "celery_delayed_0",
            "routing_key": calculate_routing_key(3, "protes"),
        },
        # a poll that an earlier version sent to the queue `celery`
        {"exchange": "celery", "routing_key": "celery"},
    ],
    ids=["delayed", "legacy"],
)
def test_retry_delayed_in_broker(delivery_info: dict[str, str]) -> None:
    """A retried poll is delayed in the broker, and then goes to `protes`.

    `Task.retry` takes the exchange and routing key of the message it
    retries; neither may send the retry back into the delay chain, or to the
    queue `celery`.
    """
    app = celery_worker.celery
    kwargs = {
        "worker_id": "TASK01",
        "remote_host": "https://tes.example.org",
        "remote_base_path": "",
        "remote_task_id": "remote",
    }
    request = MagicMock(delivery_info=delivery_info, args=(), kwargs=kwargs)
    request.as_execution_options.return_value = {}
    with (
        patch.object(app.amqp, "send_task_message") as send,
        patch.object(
            type(app.producer_pool.connections.connection.transport),
            "driver_type",
            "amqp",
        ),
    ):
        task__track_task_progress.signature_from_request(
            request=request, countdown=5
        ).apply_async(producer=MagicMock())
    options = send.call_args.kwargs
    assert options["exchange"].name == level_name(MAX_LEVEL)
    assert options["routing_key"] == calculate_routing_key(5, celery_worker.QUEUE)


def test_delayed_delivery_set_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker declares the delay queues and binds proTES's queue.

    After retrying to connect, and once it has declared the queue (which the
    worker otherwise declares only later); not the queue `celery`, whose
    exchange is direct.
    """
    calls = MagicMock()
    monkeypatch.setattr(celery_worker, "declare_delay_queues", calls.declare)
    monkeypatch.setattr(celery_worker, "bind_to_delay_exchange", calls.bind)
    monkeypatch.setattr(celery_worker, "uses_delayed_delivery", lambda: True)
    connect = MagicMock()
    connection = connect.return_value.__enter__.return_value
    connection.ensure_connection = calls.ensure_connection
    connection.default_channel.queue_declare = calls.queue_declare
    monkeypatch.setattr(celery_worker.celery, "connection_for_write", connect)
    celery_worker.set_up_delayed_delivery()
    assert [call[0] for call in calls.mock_calls] == [
        "ensure_connection",
        "declare",
        "queue_declare",
        "bind",
    ]
    calls.ensure_connection.assert_called_once_with(
        max_retries=celery_worker.CONNECT_RETRIES
    )
    assert calls.declare.call_args.args[1] == celery_worker.DELAY_QUEUE_TYPE
    assert calls.queue_declare.call_args.kwargs["queue"] == celery_worker.QUEUE
    assert calls.bind.call_args.args[1].name == celery_worker.QUEUE


@pytest.mark.parametrize(
    "step", ["ensure_connection", "declare_delay_queues", "bind_to_delay_exchange"]
)
def test_delayed_delivery_failure_stops_worker(
    step: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker doesn't start if it can't set up delayed delivery.

    Scheduled polls would be lost otherwise (e.g., if the delay queues
    exist with another type); also if it can't connect to the broker.
    """
    error = MagicMock(side_effect=OSError("PRECONDITION_FAILED"))
    monkeypatch.setattr(celery_worker, "declare_delay_queues", MagicMock())
    monkeypatch.setattr(celery_worker, "bind_to_delay_exchange", MagicMock())
    monkeypatch.setattr(celery_worker, "uses_delayed_delivery", lambda: True)
    connect = MagicMock()
    if step == "ensure_connection":
        connect.return_value.__enter__.return_value.ensure_connection = error
    else:
        monkeypatch.setattr(celery_worker, step, error)
    monkeypatch.setattr(celery_worker.celery, "connection_for_write", connect)
    with pytest.raises(SystemExit, match="PRECONDITION_FAILED"):
        celery_worker.set_up_delayed_delivery()


@pytest.mark.parametrize(("driver", "used"), [("amqp", True), ("redis", False)])
def test_delayed_delivery_brokers(
    driver: str, used: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Delayed delivery is set up with RabbitMQ only (transport `amqp`)."""
    declare = MagicMock()
    monkeypatch.setattr(celery_worker, "declare_delay_queues", declare)
    monkeypatch.setattr(celery_worker, "bind_to_delay_exchange", MagicMock())
    with patch.object(celery_worker.celery, "connection_for_write") as connect:
        connect.return_value.__enter__.return_value.transport.driver_type = driver
        assert celery_worker.uses_delayed_delivery() is used
        celery_worker.set_up_delayed_delivery()
    assert declare.called is used


def test_delayed_delivery_on_worker_init() -> None:
    """The worker sets up delayed delivery when it starts."""
    # not typed in Celery's stubs
    receivers = worker_init._live_receivers(celery_worker.celery)  # type: ignore[attr-defined]
    assert celery_worker.set_up_delayed_delivery in receivers


def test_live_intensities_started_in_worker_processes(
    custom: CustomConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each worker process starts its live carbon intensities (#626).

    Only with estimates and live values on, so that the first tasks that
    finish find values.
    """
    started: list[Footprint] = []
    monkeypatch.setattr(celery_worker, "live_intensities", started.append)
    receivers = worker_process_init._live_receivers(celery_worker.celery)  # type: ignore[attr-defined]
    assert celery_worker.start_live_intensities in receivers
    celery_worker.start_live_intensities()
    assert started == []
    footprint = Footprint.model_validate({"enabled": True, "live": {"zones": ["FI"]}})
    custom.accounting = Accounting(enabled=False, footprint=footprint)
    celery_worker.start_live_intensities()
    assert started == []
    custom.accounting = Accounting(enabled=True, footprint=footprint)
    celery_worker.start_live_intensities()
    assert started == [footprint]
    monkeypatch.setitem(celery_worker.celery.conf, "foca", Config())
    celery_worker.start_live_intensities()
    assert started == [footprint]


def test_live_intensities_stopped_in_worker_processes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each worker process stops its live carbon intensities at shutdown."""
    stopped: list[bool] = []
    monkeypatch.setattr(
        celery_worker, "close_live_intensities", lambda: stopped.append(True)
    )
    receivers = worker_process_shutdown._live_receivers(celery_worker.celery)  # type: ignore[attr-defined]
    assert celery_worker.stop_live_intensities in receivers
    celery_worker.stop_live_intensities()
    assert stopped == [True]


def test_worker_task_event_stores_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker doesn't start if a plugin keeps data of all users unkeyed."""

    def unkeyed() -> None:
        """Fail as the check does."""
        raise RuntimeError("set the key secret of the plugin store")

    monkeypatch.setattr(celery_worker, "check_task_event_stores", unkeyed)
    with pytest.raises(SystemExit, match="key secret"):
        celery_worker.check_worker_task_event_stores()
    monkeypatch.setattr(celery_worker, "check_task_event_stores", lambda: None)
    celery_worker.check_worker_task_event_stores()


def test_worker_task_event_stores_default() -> None:
    """The default configuration passes (no plugin with the hook keeps data).

    With the gateway of the worker, as bound when it is imported.
    """
    runtime.configure(GATEWAY, celery_worker.celery.conf.foca)
    try:
        celery_worker.check_worker_task_event_stores()
    finally:
        runtime.reset()


def test_task_event_stores_on_worker_init() -> None:
    """The worker checks the stores of plugins with the hook when it starts."""
    # not typed in Celery's stubs
    receivers = worker_init._live_receivers(celery_worker.celery)  # type: ignore[attr-defined]
    assert celery_worker.check_worker_task_event_stores in receivers


def test_foca_logs_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker redacts FOCA's logs before it loads plugins (#652)."""
    for name in FOCA_LOGGERS:
        monkeypatch.setattr(logging.getLogger(name), "filters", [])
    # the module runs up to where it creates its FOCA instance
    monkeypatch.setattr("foca.Foca", MagicMock(side_effect=RuntimeError("stop")))
    with pytest.raises(RuntimeError, match="stop"):
        runpy.run_path(celery_worker.__file__)
    for name in FOCA_LOGGERS:
        assert REDACT_URLS in logging.getLogger(name).filters
