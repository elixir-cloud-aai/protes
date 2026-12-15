"""Delivery of events to the hooks of loaded plugins.

Uses FOCA's plugin host only (its plugins, their stores and its bounded
thread pool), so that it can move to FOCA with the event (cf.
:py:mod:`pro_tes.events.event`).
"""

from functools import partial
import logging
import time

from foca.plugins import PluginHost

from pro_tes.events.event import TaskFinished

logger = logging.getLogger(__name__)

HOOK = "on_task_finished"
"""Name of the optional hook of plugins that get :py:class:`TaskFinished`."""


def consumers(host: PluginHost) -> list[str]:
    """Get the loaded plugins that define the hook.

    Args:
        host: Plugin host of the process.

    Returns:
        Their identifiers, in the order of `plugins.available`.
    """
    return [
        plugin_id
        for plugin_id, loaded in host.plugins.items()
        if callable(getattr(loaded.instance, HOOK, None))
    ]


def deliver(host: PluginHost, event: TaskFinished, timeout: float) -> int:
    """Pass an event to the hook of each loaded plugin that defines it.

    The plugins are called in turn, each in the host's bounded thread pool,
    with its own store (bounded by the same deadline), and abandoned after
    `timeout` seconds. Errors and timeouts are logged, without the event,
    and never raised: they don't keep the other plugins from getting the
    event. Return values are ignored.

    Args:
        host: Plugin host of the process.
        event: Event; read-only, so that all plugins get the same one.
        timeout: Seconds that each call may take.

    Returns:
        Number of plugins whose hook returned in time without error.
    """
    delivered = 0
    for plugin_id in consumers(host):
        hook = getattr(host.plugins[plugin_id].instance, HOOK)
        store = host.store(plugin_id, deadline=time.monotonic() + timeout)
        try:
            host.call(partial(hook, event, store), timeout)
        except Exception as exc:
            logger.warning(
                "Plugin %r failed on finished task %r: %s: %s",
                plugin_id,
                event.task_id,
                type(exc).__name__,
                exc,
            )
            continue
        delivered += 1
    return delivered
