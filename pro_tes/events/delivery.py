"""Delivery of events to the hooks of loaded plugins.

Uses FOCA's plugin host only (its plugins and their stores), so that it can
move to FOCA with the event (cf. :py:mod:`pro_tes.events.event`).

Each call runs in a thread of its own, not in the host's bounded pool of
the pipeline: a hook that hangs keeps its thread (Python can't stop
threads), and would otherwise use up the pool for all plugins. Instead, a
plugin whose call timed out is skipped while that call still runs.
"""

from collections.abc import Callable, Mapping
from functools import partial
import logging
import os
import threading
import time
from typing import Any

from foca.plugins import Plugin, PluginHost

from pro_tes.events.event import TaskFinished
from pro_tes.utils.misc import error_text

logger = logging.getLogger(__name__)

HOOK = "on_task_finished"
"""Name of the optional hook of plugins that get :py:class:`TaskFinished`."""


class StillRunning(RuntimeError):
    """An abandoned call of the plugin's hook still runs."""


class _Calls:
    """Abandoned calls of hooks in this process that still run."""

    def __init__(self) -> None:
        """Start without calls."""
        self.forget()

    def forget(self) -> None:
        """Forget the calls, e.g., in a forked process (without their threads)."""
        self.lock = threading.Lock()
        # identifier of the plugin, by the event that marks the end of the call
        self.abandoned: dict[threading.Event, str] = {}


_calls = _Calls()
os.register_at_fork(after_in_child=_calls.forget)


def has_hook(cls: type[Plugin[Any, Any]] | Plugin[Any, Any]) -> bool:
    """Check whether a plugin (class or instance) defines the hook.

    Args:
        cls: Plugin class or instance.

    Returns:
        Whether it has a callable `on_task_finished`.
    """
    return callable(getattr(cls, HOOK, None))


def any_hook(classes: Mapping[str, type[Plugin[Any, Any]]]) -> bool:
    """Check whether any plugin class defines the hook, without loading plugins.

    Args:
        classes: Plugin classes, by identifier (e.g., of
            :py:func:`foca.plugins.runtime.plugin_classes`).

    Returns:
        Whether one of them has a callable `on_task_finished`.
    """
    return any(has_hook(cls) for cls in classes.values())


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
        if has_hook(loaded.instance)
    ]


def _call(plugin_id: str, function: Callable[[], Any], timeout: float) -> None:
    """Call a hook in a thread of its own, waiting at most `timeout` seconds.

    Args:
        plugin_id: Identifier of the plugin.
        function: Function calling the hook.
        timeout: Seconds to wait.

    Raises:
        StillRunning: An earlier, abandoned call of the plugin's hook still runs.
        TimeoutError: The call didn't return in time; it is abandoned.
        Exception: The error of the hook.
    """
    with _calls.lock:
        if plugin_id in _calls.abandoned.values():
            raise StillRunning("an earlier call that timed out still runs")
    done = threading.Event()
    errors: list[BaseException] = []

    def run() -> None:
        """Call the hook, keep its error, and mark the call as ended."""
        try:
            function()
        except BaseException as exc:
            errors.append(exc)
        finally:
            with _calls.lock:
                _calls.abandoned.pop(done, None)
                done.set()

    threading.Thread(target=run, name=f"task-events-{plugin_id}", daemon=True).start()
    if not done.wait(timeout):
        with _calls.lock:
            # unless it ended just now
            if not done.is_set():
                _calls.abandoned[done] = plugin_id
        raise TimeoutError(f"no result after {timeout:.3f} s")
    if errors:
        error = errors[0]
        if isinstance(error, Exception):
            raise error
        # e.g., `SystemExit` of a hook, which must not end the poll
        raise RuntimeError(f"hook raised {type(error).__name__}") from error


def deliver(host: PluginHost, event: TaskFinished, timeout: float) -> int:
    """Pass an event to the hook of each loaded plugin that defines it.

    The plugins are called in turn, each in a thread of its own, with its own
    store (bounded by the same deadline), and abandoned after `timeout`
    seconds; a plugin is skipped while an abandoned call of it runs. Errors,
    timeouts and skips are logged, without the event, and never raised:
    they don't keep the other plugins from getting the event, and the
    event isn't passed to that plugin again. Return values are ignored.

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
        try:
            store = host.store(plugin_id, deadline=time.monotonic() + timeout)
            _call(plugin_id, partial(hook, event, store), timeout)
        except Exception as exc:
            logger.warning(
                "Plugin %r failed on finished task %r: %s",
                plugin_id,
                event.task_id,
                error_text(exc),
            )
            continue
        delivered += 1
    return delivered
