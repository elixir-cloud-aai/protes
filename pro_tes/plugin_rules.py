"""Rules for the pipelines of plugins that add executors to tasks.

The plugins `tes.metrics.usage` and `tes.cache.tasks` of foca-plugins add
executors to tasks, and need things of the pipelines that the plugin engine of
FOCA can't know. The app checks them when it starts (cf.
:py:func:`check_plugin_rules`).

The plugins are known by their identifiers, i.e., the names of their entry
points and their keys in `plugins.available`. A fork that keeps the identifier
is checked as the plugin is; one with an identifier of its own isn't.
"""

from collections.abc import Iterator
import logging

from foca import get_custom_config
from foca.plugins.config import StepConfig
from foca.plugins.engine import PluginHost
from foca.plugins.runtime import get_host

from pro_tes.config_models import CustomConfig

logger = logging.getLogger(__name__)

USAGE = "tes.metrics.usage"
"""Identifier of the plugin that measures what tasks use."""

CACHE = "tes.cache.tasks"
"""Identifier of the plugin that counts repeated tasks (adds a hash step)."""

PLACEMENT = "tes.data.placement"
"""Identifier of the plugin that keeps the files of users apart."""

INLINE = "pipelines that clients write"
"""Name of the pipelines of clients in messages."""


def check_plugin_rules() -> None:
    """Check the pipelines with plugins that add executors on startup.

    Must be called in an app context. Plugins that are turned off
    (`enabled: false`) are ignored. Only the app calls this, as it alone runs
    the pipelines: a worker with such a config keeps tracking the tasks.

    Logs a warning if the default pipeline has `tes.data.placement`, but
    clients can choose a pipeline without it, as its tasks can then reach the
    files of other users.

    Raises:
        RuntimeError: A pipeline has both `tes.metrics.usage` and
            `tes.cache.tasks` (proTES takes the answer of only one of them when
            a task finishes), or `max_task_bytes` of `tes.cache.tasks` is
            above `custom.controllers.post_task.max_inline_content` (tasks that
            are valid without its hash step could be refused).
    """
    host = get_host()
    pipelines = dict(_pipelines(host))
    _check_one_of(pipelines)
    _check_task_size(host)
    _warn_without_placement(host, pipelines)


def _pipelines(host: PluginHost) -> Iterator[tuple[str, set[str]]]:
    """Get the enabled plugins of the pipelines that tasks can run.

    Args:
        host: Plugin host of the app.

    Yields:
        Name and plugins of the default pipeline, of each available preset with
        the steps added to it (`client_pipelines.prepend` and `append`), and of these
        steps alone if clients may write pipelines. Steps of `append` with
        `if_missing_phase` count for presets without a plugin of that phase
        only, and not for the pipelines of clients, who can make them drop.
    """
    conf = host.conf
    frame = conf.client_pipelines

    def plugins(steps: list[StepConfig]) -> set[str]:
        """Get the enabled plugins of steps, those of all alternatives."""
        return {
            alternative.plugin
            for step in steps
            for alternative in step.alternatives
            if alternative.plugin in host.plugins
        }

    always = plugins(
        [*frame.prepend, *(s for s in frame.append if s.if_missing_phase is None)]
    )
    yield "plugins.pipeline", plugins(conf.pipeline)
    for name, steps in sorted(conf.presets.items()):
        if name not in host.presets:  # a step has no enabled plugin left
            continue
        own = plugins(steps)
        phases = {
            phase for plugin in own for phase in host.plugins[plugin].cls.phases()
        }
        missing = [
            step
            for step in frame.append
            if step.if_missing_phase is not None and step.if_missing_phase not in phases
        ]
        yield f"plugins.presets.{name}", own | always | plugins(missing)
    if frame.enabled and "inline" in frame.allowed:
        yield INLINE, always


def _check_one_of(pipelines: dict[str, set[str]]) -> None:
    """Check that no pipeline has both plugins that add executors.

    Args:
        pipelines: Plugins of the pipelines, by name.

    Raises:
        RuntimeError: A pipeline has both.
    """
    both = [name for name, plugins in pipelines.items() if {USAGE, CACHE} <= plugins]
    if both:
        raise RuntimeError(
            f"The plugins {CACHE} and {USAGE} must not be in one pipeline, as"
            " proTES takes the answer of only one of them when a task finishes:"
            f" {', '.join(both)} (presets with the steps that"
            " plugins.client_pipelines.prepend and append add). Offer each in a"
            " preset of its own"
        )


def _check_task_size(host: PluginHost) -> None:
    """Check that the hash step can't make a task too large for proTES.

    Args:
        host: Plugin host of the app.

    Raises:
        RuntimeError: `max_task_bytes` of a TES instance in the settings of
            `tes.cache.tasks`, set or by default, is too large.
    """
    plugin = host.plugins.get(CACHE)
    if plugin is None:
        return
    limit = get_custom_config(CustomConfig).controllers.post_task.max_inline_content
    # a fork may have other settings
    backends = getattr(plugin.instance.config, "backends", None)
    sizes = {
        backend: getattr(settings, "max_task_bytes", None)
        for backend, settings in (
            backends.items() if isinstance(backends, dict) else ()
        )
    }
    large = [
        f"{backend} ({size})"
        for backend, size in sizes.items()
        if isinstance(size, int) and size > limit
    ]
    if large:
        raise RuntimeError(
            f"max_task_bytes of the plugin {CACHE} (by default 131072) is above"
            f" custom.controllers.post_task.max_inline_content ({limit}) for the"
            f" TES instances {', '.join(large)}: proTES could refuse valid tasks"
            " because of the plugin's hash step. Lower the former, or raise the"
            " latter"
        )


def _warn_without_placement(host: PluginHost, pipelines: dict[str, set[str]]) -> None:
    """Warn about choices of clients that lose data placement.

    Args:
        host: Plugin host of the app.
        pipelines: Plugins of the pipelines, by name.
    """
    frame = host.conf.client_pipelines
    if not frame.enabled or PLACEMENT not in pipelines["plugins.pipeline"]:
        return
    without = [
        name
        for name, plugins in pipelines.items()
        if PLACEMENT not in plugins and (name == INLINE or "presets" in frame.allowed)
    ]
    if without:
        logger.warning(
            "Clients can choose pipelines without the plugin %s: %s. Their tasks"
            " can read, overwrite or delete the files of other users at the"
            " storage of the plugin's nodes, as far as the TES instances can: add"
            " its step to plugins.client_pipelines.prepend",
            PLACEMENT,
            ", ".join(without),
        )
