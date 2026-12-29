"""Calls of the plugins' hook `on_stage_finished`.

Depends on FOCA's plugin engine only, as the delivery of finished tasks
(cf. :py:mod:`pro_tes.events.delivery`), whose bounded calls it uses.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from functools import partial
import logging
import time
from typing import Any

from foca.plugins import Plugin
from foca.plugins.runtime import PluginHost, plugin_classes

from pro_tes.events.delivery import _call
from pro_tes.stages.event import (
    Finish,
    NextStage,
    StageFinished,
    parse_answer,
)
from pro_tes.utils.misc import error_text

logger = logging.getLogger(__name__)

HOOK = "on_stage_finished"
"""Name of the optional hook of plugins that see finished stages."""


@dataclass(frozen=True)
class Asked:
    """What the plugins answered to a finished stage.

    Attributes:
        answer: The first answer other than `None`; `Finish()` if there is none.
        failed: Whether a plugin that might have hidden executor logs couldn't
            answer: not loaded, an error, a timeout or an invalid answer.
        asked: Whether any plugin was asked, or should have been.
    """

    answer: Finish | NextStage
    failed: bool = False
    asked: bool = True


def has_hook(cls: type[Plugin[Any, Any]] | Plugin[Any, Any]) -> bool:
    """Check whether a plugin class (or plugin) defines the hook.

    Args:
        cls: Plugin class or plugin.

    Returns:
        Whether it has a callable attribute `on_stage_finished`.
    """
    return callable(getattr(cls, HOOK, None))


def stage_plugins() -> list[str]:
    """Get the plugins of the configuration that define the hook.

    Without loading the plugins (cf. :py:func:`foca.plugins.runtime.plugin_classes`).

    Returns:
        Identifiers of those listed in `plugins.available`, sorted; none if
        they can't be read.
    """
    try:
        classes = plugin_classes()[1]
        return sorted(name for name, cls in classes.items() if has_hook(cls))
    except Exception:
        logger.exception("Plugin classes not read: tasks get no stages")
        return []


def _answer(answers: list[Any], hook: Any, event: StageFinished, store: Any) -> None:
    """Call a plugin's hook, and keep its answer.

    Args:
        answers: Answers, which the answer is appended to.
        hook: The plugin's hook.
        event: The finished stage.
        store: The plugin's store.
    """
    answers.append(hook(event, store))


def ask(
    host: PluginHost,
    plugin_ids: Iterable[str],
    event: StageFinished,
    timeout: float,
    hooked: bool = False,
) -> Asked:
    """Ask the plugins that ran for a task what follows a finished stage.

    The loaded plugins among `plugin_ids` that define the hook are called in
    turn (sorted by identifier), each in a thread of its own with its store,
    for at most `timeout` seconds (cf. :py:func:`pro_tes.events.delivery._call`),
    until one answers something other than `None`. Errors, timeouts and
    invalid answers (cf. :py:func:`pro_tes.stages.event.parse_answer`) are
    logged, without the event, and count as `None`, but are told apart from it
    (`Asked.failed`), as are plugins that aren't loaded, or lost the hook.

    Args:
        host: Plugin host of the process.
        plugin_ids: Identifiers of the plugins that ran for the task.
        event: The finished stage.
        timeout: Seconds that each call may take.
        hooked: Whether all of the plugins defined the hook when the task was
            created: one that no longer does may have hidden executor logs.

    Returns:
        The first answer other than `None`, checked, and whether a plugin
        before it failed.
    """
    failed = asked = False
    for plugin_id in sorted(set(plugin_ids)):
        plugin = host.plugins.get(plugin_id)
        if plugin is None:
            logger.warning(
                "Plugin %r not loaded for stage %r of task %r",
                plugin_id,
                event.stage,
                event.task_id,
            )
            failed = asked = True
            continue
        if not has_hook(plugin.instance):
            if hooked:
                logger.warning(
                    "Plugin %r no longer defines `%s`, for stage %r of task %r",
                    plugin_id,
                    HOOK,
                    event.stage,
                    event.task_id,
                )
                failed = asked = True
            continue
        asked = True
        hook = getattr(plugin.instance, HOOK)
        answers: list[Any] = []

        try:
            store = host.store(plugin_id, deadline=time.monotonic() + timeout)
            _call(plugin_id, partial(_answer, answers, hook, event, store), timeout)
            answer = parse_answer(answers[0], event.remote)
        except Exception as exc:
            logger.warning(
                "Plugin %r failed on stage %r of task %r: %s",
                plugin_id,
                event.stage,
                event.task_id,
                error_text(exc),
            )
            failed = True
            continue
        if answer != Finish():
            return Asked(answer, failed=failed)
    return Asked(Finish(), failed=failed, asked=asked)
