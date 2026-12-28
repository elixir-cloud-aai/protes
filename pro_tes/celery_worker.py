"""Celery worker entry point."""

from pathlib import Path
from typing import Any

from celery import Celery
from celery.signals import worker_init, worker_process_init, worker_process_shutdown
from celery.utils.quorum_queues import detect_quorum_queues
from foca import Foca
from kombu import Exchange, Queue
from kombu.transport.native_delayed_delivery import (
    bind_queue_to_native_delayed_delivery_exchange as bind_to_delay_exchange,
)
from kombu.transport.native_delayed_delivery import (
    declare_native_delayed_delivery_exchanges_and_queues as declare_delay_queues,
)

from pro_tes.accounting import live_intensities
from pro_tes.accounting.footprint import close_live_intensities
from pro_tes.config_models import CustomConfig
from pro_tes.events.source import check_task_event_stores
from pro_tes.gateway import GATEWAY
from pro_tes.security import check_backends
from pro_tes.utils.db import check_unique_task_ids
from pro_tes.utils.logs import redact_foca_logs

# As the app does (the worker loads plugins to call their hooks)
redact_foca_logs()

# The same gateway settings as the app's, so that both can be created in one
# process (cf. :py:mod:`foca.plugins.runtime`)
foca = Foca(
    config_file=Path(__file__).resolve().parent / "config.yaml",
    custom_config_model="pro_tes.config_models.CustomConfig",
    gateway=GATEWAY,
)


def create_celery_app(foca: Foca) -> Celery:
    """Create the Celery app, reporting stored tasks that share identifiers.

    Args:
        foca: FOCA instance.

    Returns:
        Celery app.

    Raises:
        RuntimeError: Stored tasks share identifiers (cf.
            :py:func:`pro_tes.utils.db.check_unique_task_ids`).
        ValueError: A configured index conflicts with an existing index.
    """
    try:
        return foca.create_celery_app()
    except ValueError as exc:
        check_unique_task_ids(foca=foca, exc=exc)
        raise


# proTES's queue, exchange and routing key. Polls are scheduled with a
# countdown; with RabbitMQ, Celery delays them in the broker (native delayed
# delivery: a chain of delay queues, which forwards each message to the
# queue when it is due), so the worker never holds polls that aren't due,
# and they can't fill its prefetch window (cf. issues #543 and #549). That
# needs a quorum queue on an exchange that isn't direct (on Celery's default
# `celery` queue, on a direct exchange, the worker holds scheduled polls
# until they are due); a new name, as the existing classic `celery` queue
# can't be declared again as a quorum queue
QUEUE = "protes"
# Celery's default queue, to which earlier versions sent polls: still
# consumed, so that the polls that their workers scheduled there run during
# a rolling upgrade, and until it is deleted (see "Upgrading" in the docs)
LEGACY_QUEUE = "celery"
# Type of RabbitMQ's delay queues (`celery_delayed_0` to `_27`, shared by
# all Celery apps of a virtual host): quorum queues (Celery's default, set
# here so that it can't change unnoticed), which dead-letter messages from
# one delay queue to the next at least once (classic queues: at most once).
# Their cost is small: an idle RabbitMQ 4.3 needed about 2.5 MB more memory
# and 0.4 MB more disk with them than with classic delay queues
DELAY_QUEUE_TYPE = "quorum"
# Messages each worker process reserves. With native delayed delivery, polls
# reach the worker only when they are due; the window holds polls scheduled
# in the legacy queue, and those of brokers other than RabbitMQ,
# which the worker holds until they are due (with RabbitMQ 4, Celery can't
# widen the window for them, cf. issue #548; see "Task tracking" in
# `docs/operations.md`). The Helm chart passes the same value
# (`--prefetch-multiplier`)
PREFETCH_MULTIPLIER = 32

celery: Celery = create_celery_app(foca)
celery.conf.update(
    worker_prefetch_multiplier=PREFETCH_MULTIPLIER,
    task_default_queue=QUEUE,
    task_default_exchange=QUEUE,
    task_default_exchange_type="topic",
    task_default_routing_key=QUEUE,
    task_queues=(
        Queue(
            QUEUE,
            Exchange(QUEUE, type="topic"),
            routing_key=QUEUE,
            queue_arguments={"x-queue-type": "quorum"},
        ),
        Queue(
            LEGACY_QUEUE,
            Exchange(LEGACY_QUEUE, type="direct"),
            routing_key=LEGACY_QUEUE,
        ),
    ),
    broker_native_delayed_delivery_queue_type=DELAY_QUEUE_TYPE,
    # Not exclusive to the worker's connection (the default since Celery 5.7):
    # after a network failure, RabbitMQ can keep the old connection for a
    # while, and with it the lock of an exclusive queue, and Celery then exits
    # (`RESOURCE_LOCKED`) instead of reconnecting. RabbitMQ 4.3 must permit
    # such queues (`transient_nonexcl_queues`), as the bundled one does
    control_queue_exclusive=False,
)


@worker_init.connect
def check_worker_backends(**kwargs: Any) -> None:
    """Check the credentials of the TES backends when the worker starts.

    As the app does (cf. :py:func:`pro_tes.security.check_backends`), so
    that a worker without them doesn't start, instead of failing to track
    tasks.

    Args:
        **kwargs: Arguments of the signal; ignored.

    Raises:
        SystemExit: Credentials of TES backends are missing (Celery logs
            other exceptions of signal handlers, and starts anyway).
    """
    custom = (celery.conf.foca.model_extra or {}).get("custom")
    if not isinstance(custom, CustomConfig):
        raise SystemExit("Celery worker without the custom configuration of proTES")
    try:
        check_backends(conf=custom.tes, public_url=celery.conf.foca.server.public_url)
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc


@worker_init.connect
def check_worker_task_event_stores(**kwargs: Any) -> None:
    """Check the stores of plugins learning from finished tasks at start.

    As the app does (cf.
    :py:func:`pro_tes.events.source.check_task_event_stores`), so that a
    worker doesn't keep data of all users' tasks under plain hashes.

    Args:
        **kwargs: Arguments of the signal; ignored.

    Raises:
        SystemExit: A plugin that defines the hook `on_task_finished` or
            `on_stage_finished` keeps data in a store without key secret (Celery
            logs other exceptions of signal handlers, and starts anyway).
    """
    try:
        check_task_event_stores()
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc


# Times the worker retries to connect to the broker when it starts, to set
# up delayed delivery (with kombu's default intervals, about 2 minutes in
# all), before it exits
CONNECT_RETRIES = 10


def uses_delayed_delivery() -> bool:
    """Tell whether Celery delays scheduled polls in the broker.

    That is, with RabbitMQ (transport driver `amqp`), as proTES's queue is a
    quorum queue (cf. :py:func:`celery.utils.quorum_queues.detect_quorum_queues`).

    Returns:
        Whether scheduled polls are sent to RabbitMQ's delay exchanges.
    """
    with celery.connection_for_write() as connection:
        driver = connection.transport.driver_type
    return detect_quorum_queues(celery, driver)[0]


@worker_init.connect
def set_up_delayed_delivery(**kwargs: Any) -> None:
    """Set up RabbitMQ's delay queues when the worker starts, or stop it.

    Declares the delay queues and exchanges, and proTES's queue, and binds
    the latter to them, as Celery's own bootstep does once the worker consumes (cf.
    :py:class:`celery.worker.consumer.delayed_delivery.DelayedDelivery`),
    which only logs its errors: Celery sends scheduled polls to the delay
    exchanges whether or not that worked, so polls would be lost (e.g., if
    the delay queues exist with another type, or proTES's user may not
    declare them). Queues on direct exchanges (`celery`) are not bound.

    Args:
        **kwargs: Arguments of the signal; ignored.

    Raises:
        SystemExit: Delayed delivery can't be set up (Celery logs other
            exceptions of signal handlers, and starts anyway).
    """
    if not uses_delayed_delivery():
        return
    try:
        with celery.connection_for_write() as connection:
            # a broker that is starting up, e.g., gets some time
            connection.ensure_connection(max_retries=CONNECT_RETRIES)
            declare_delay_queues(connection, DELAY_QUEUE_TYPE)
            for queue in celery.amqp.queues.values():
                if queue.exchange.type != "direct":
                    # the worker declares its queues only later
                    queue(connection.default_channel).declare()
                    bind_to_delay_exchange(connection, queue)
    # any error of the broker or the connection (kombu and py-amqp have no
    # common base class for them)
    except Exception as exc:
        raise SystemExit(
            f"Celery worker can't set up delayed delivery in RabbitMQ "
            f"(see 'Task tracking' in the operations guide): "
            f"{type(exc).__name__}: {exc}"
        ) from exc


@worker_process_init.connect
def start_live_intensities(**kwargs: Any) -> None:
    """Start the live carbon intensities of each worker process, if set.

    With estimates of energy and emissions and live carbon intensities on
    (`custom.accounting.footprint.live`), so that the first tasks that
    finish find values (cf. :py:func:`pro_tes.accounting.live_intensities`,
    which starts them on first use otherwise). Nothing waits on the network.

    Args:
        **kwargs: Arguments of the signal; ignored.
    """
    custom = (celery.conf.foca.model_extra or {}).get("custom")
    if not isinstance(custom, CustomConfig):
        return
    accounting = custom.accounting
    if accounting.enabled and accounting.footprint.enabled:
        live_intensities(accounting.footprint)


@worker_process_shutdown.connect
def stop_live_intensities(**kwargs: Any) -> None:
    """Stop the live carbon intensities of a worker process, if any.

    Args:
        **kwargs: Arguments of the signal; ignored.
    """
    close_live_intensities()
