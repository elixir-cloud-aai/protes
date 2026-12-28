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
import json
import logging
import os
import threading
import time
from typing import Any

from foca.plugins import Plugin, PluginHost
from foca.plugins.config import STORE_KEY_SECRET_ENV, PluginsConfig

from pro_tes.events.event import TaskFinished
from pro_tes.utils.misc import error_text

logger = logging.getLogger(__name__)

HOOK = "on_task_finished"
"""Name of the optional hook of plugins that get :py:class:`TaskFinished`."""

LEARNING_HOOKS = (HOOK, "on_stage_finished")
"""Names of the hooks whose events name the owners of all users' tasks: this
one, and that of finished stages (`pro_tes.stages.hooks.HOOK`, which can't be
imported here, as that module uses this one)."""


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


def _call(plugin_id: str, function: Callable[[], Any], timeout: float) -> Any:
    """Call a hook in a thread of its own, waiting at most `timeout` seconds.

    Args:
        plugin_id: Identifier of the plugin.
        function: Function calling the hook.
        timeout: Seconds to wait.

    Returns:
        The answer of the hook.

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
    answers: list[Any] = []

    def run() -> None:
        """Call the hook, keep its answer or error, and mark the call as ended."""
        try:
            answers.append(function())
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
    return answers[0] if answers else None


def deliver(
    host: PluginHost,
    event: TaskFinished,
    timeout: float,
    answers: dict[str, Any] | None = None,
) -> int:
    """Pass an event to the hook of each loaded plugin that defines it.

    The plugins are called in turn, each in a thread of its own, with its own
    store (bounded by the same deadline), and abandoned after `timeout`
    seconds; a plugin is skipped while an abandoned call of it runs. Errors,
    timeouts and skips are logged, without the event, and never raised:
    they don't keep the other plugins from getting the event, and the
    event isn't passed to that plugin again.

    Args:
        host: Plugin host of the process.
        event: Event; read-only, so that all plugins get the same one.
        timeout: Seconds that each call may take.
        answers: If given, gets the answer of each plugin whose hook
            returned in time without error, by plugin identifier, as it is
            (cf. :py:func:`note_json`); answers are ignored otherwise.

    Returns:
        Number of plugins whose hook returned in time without error.
    """
    delivered = 0
    for plugin_id in consumers(host):
        hook = getattr(host.plugins[plugin_id].instance, HOOK)
        try:
            store = host.store(plugin_id, deadline=time.monotonic() + timeout)
            answer = _call(plugin_id, partial(hook, event, store), timeout)
        except Exception as exc:
            logger.warning(
                "Plugin %r failed on finished task %r: %s",
                plugin_id,
                event.task_id,
                error_text(exc),
            )
            continue
        if answers is not None:
            answers[plugin_id] = answer
        delivered += 1
    return delivered


def note_json(plugin_id: str, task_id: str, answer: Any, max_size: int) -> str | None:
    """Get the note of a plugin's answer to an event, as compact JSON.

    Answers other than `None` must be JSON objects of at most `max_size`
    bytes as compact JSON (UTF-8). Other answers are logged, without their
    content, and dropped.

    Args:
        plugin_id: Identifier of the plugin.
        task_id: Identifier of the task of the event.
        answer: Answer of the plugin's hook.
        max_size: Maximum size of the note, in bytes.

    Returns:
        The note as compact JSON; `None` if the answer is `None` or invalid.
    """
    if answer is None:
        return None
    if not isinstance(answer, dict):
        reason = f"not a JSON object but {type(answer).__name__}"
    else:
        try:
            note = json.dumps(
                answer, separators=(",", ":"), ensure_ascii=False, allow_nan=False
            )
            # e.g., `UnicodeEncodeError` (a `ValueError`) for lone surrogates
            size = len(note.encode())
        except (TypeError, ValueError, RecursionError) as exc:
            reason = f"not JSON ({type(exc).__name__})"
        else:
            if size <= max_size:
                return note
            reason = f"{size} bytes, more than {max_size}"
    logger.warning(
        "Note of plugin %r on finished task %r dropped: %s",
        plugin_id,
        task_id,
        reason,
    )
    return None


def check_store_key_secret(
    conf: PluginsConfig, classes: Mapping[str, type[Plugin[Any, Any]]]
) -> None:
    """Check that plugins that learn from finished tasks have keyed stores.

    The events of finished tasks and of finished stages name the owners of all
    users' tasks, so a plugin that defines either hook (cf.
    :py:data:`LEARNING_HOOKS`) and declares stored data (`data_stored`)
    keeps data of several users. Its store keys derived from owners
    (`ctx.store.key_for()`) must then be keyed with a secret: plain hashes
    of guessed identifiers would tell anyone who can read the store (e.g.,
    the database or a backup) which users' data it holds.

    Args:
        conf: Plugin configuration.
        classes: Plugin classes of the configuration, by identifier (cf.
            :py:func:`foca.plugins.runtime.plugin_classes`).

    Raises:
        RuntimeError: Such a plugin keeps its entries in a store (not turned
            off), and neither `plugins.defaults.store.key_secret` nor the
            environment variable `FOCA_PLUGINS_STORE_KEY_SECRET` is set.
    """
    secret = conf.defaults.store.key_secret
    if (secret is not None and secret.get_secret_value()) or os.environ.get(
        STORE_KEY_SECRET_ENV
    ):
        return
    unkeyed = sorted(
        plugin_id
        for plugin_id, cls in classes.items()
        if any(callable(getattr(cls, hook, None)) for hook in LEARNING_HOOKS)
        and cls.data_stored
        and conf.available[plugin_id].store.apply(conf.defaults.store).enabled
    )
    if unkeyed:
        raise RuntimeError(
            f"Plugins {', '.join(unkeyed)} learn from the finished tasks or"
            " stages of all users and keep data in their store: set the key"
            " secret of the plugin store (plugins.defaults.store.key_secret, or the"
            f" environment variable {STORE_KEY_SECRET_ENV})"
        )
