"""Celery worker entry point."""

from pathlib import Path
from typing import Any

from celery import Celery
from celery.signals import worker_init
from foca import Foca
from kombu import Exchange, Queue

from pro_tes.config_models import CustomConfig
from pro_tes.gateway import GATEWAY
from pro_tes.security import check_backends
from pro_tes.utils.db import check_unique_task_ids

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
# in the legacy queue, and those of brokers without native delayed delivery,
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
