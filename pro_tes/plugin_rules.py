"""Rules for the pipelines of plugins that add executors to tasks.

The plugins `tes.metrics.usage` and `tes.cache.tasks` of foca-plugins add
executors to tasks, and need things of the pipelines that the plugin engine of
FOCA can't know. The app checks them when it starts (cf.
:py:func:`check_plugin_rules`).

The plugins are known by their identifiers, i.e., the names of their entry
points and their keys in `plugins.available`. A fork that keeps the identifier
is checked as the plugin is; one with an identifier of its own isn't.
"""

from collections.abc import Iterable, Iterator, Mapping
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
    (`enabled: false`) are ignored. Only the app calls this, as it alone
    accepts tasks and chooses their pipelines: a worker with such a config, which
    runs the phase `forward` again for later stages, keeps tracking the tasks.

    Logs a warning if the default pipeline has `tes.data.placement`, but it or a
    pipeline that clients can choose may not run it, as its tasks can then reach the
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
    _check_one_of(host, pipelines)
    _check_task_size(host)
    _warn_without_placement(host, pipelines)


def _pipelines(host: PluginHost) -> Iterator[tuple[str, list[StepConfig]]]:
    """Get the steps of the pipelines that tasks can run.

    Mirrors how FOCA adds `client_pipelines.prepend` and `append` to presets
    (`PluginHost._framed`, which is private).

    Args:
        host: Plugin host of the app.

    Yields:
        Name and steps of the default pipeline; if clients may choose presets,
        of each available one with the steps added to it; and, if clients may
        write pipelines, all added steps, which an empty pipeline runs. Steps of
        `append` with `if_missing_phase` count for presets without a plugin of
        that phase only.
    """
    conf = host.conf
    frame = conf.client_pipelines
    yield "plugins.pipeline", _enabled(host, conf.pipeline)
    if not frame.enabled:
        return
    if "presets" in frame.allowed:
        for name, steps in sorted(conf.presets.items()):
            if name not in host.presets:  # a step has no enabled plugin left
                continue
            # as FOCA does, without the phases of prepended plugins
            phases = {
                phase
                for plugin in _plugins(host, steps)
                for phase in host.plugins[plugin].cls.phases()
            }
            append = [s for s in frame.append if s.if_missing_phase not in phases]
            composed = [*frame.prepend, *steps, *append]
            yield f"plugins.presets.{name}", _enabled(host, composed)
    if "inline" in frame.allowed:
        yield INLINE, _enabled(host, [*frame.prepend, *frame.append])


def _enabled(host: PluginHost, steps: Iterable[StepConfig]) -> list[StepConfig]:
    """Get the steps that have an enabled plugin; FOCA drops the others.

    Args:
        host: Plugin host of the app.
        steps: The steps.

    Returns:
        The steps, in order.
    """
    return [step for step in steps if _plugins(host, [step])]


def _plugins(host: PluginHost, steps: Iterable[StepConfig]) -> set[str]:
    """Get the plugins that steps may run.

    Args:
        host: Plugin host of the app.
        steps: The steps.

    Returns:
        The enabled plugins of all alternatives.
    """
    return {
        alternative.plugin
        for step in steps
        for alternative in step.alternatives
        if alternative.plugin in host.plugins
    }


def _check_one_of(host: PluginHost, pipelines: Mapping[str, list[StepConfig]]) -> None:
    """Check that no pipeline has both plugins that add executors.

    Args:
        host: Plugin host of the app.
        pipelines: Steps of the pipelines, by name.

    Raises:
        RuntimeError: A pipeline has both.
    """
    both = [
        name
        for name, steps in pipelines.items()
        if {USAGE, CACHE} <= _plugins(host, steps)
    ]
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


def _always_places(host: PluginHost, step: StepConfig) -> bool:
    """Check whether a step maps the URLs of each task, or fails.

    Args:
        host: Plugin host of the app.
        step: The step.

    Returns:
        Whether `tes.data.placement` is its only enabled plugin of the phase
        `forward`, in which the URLs are mapped, and the step can't be skipped.
    """
    forward = {
        plugin
        for plugin in _plugins(host, [step])
        if "forward" in host.plugins[plugin].cls.phases()
    }
    return forward == {PLACEMENT} and step.on_failure == "fail"


def _warn_without_placement(
    host: PluginHost, pipelines: Mapping[str, list[StepConfig]]
) -> None:
    """Warn about pipelines that can lose data placement.

    FOCA warns about all steps of the default pipeline that clients can skip;
    this warning names the pipelines, and says what is at stake. It also covers
    steps that don't always run the plugin, those with alternatives that also
    change the requests to TES instances or with `on_failure: skip`, also in the
    default pipeline.

    Args:
        host: Plugin host of the app.
        pipelines: Steps of the pipelines, by name.
    """
    if PLACEMENT not in _plugins(host, pipelines["plugins.pipeline"]):
        return
    without = [
        name
        for name, steps in pipelines.items()
        if not any(
            _always_places(host, step)
            # clients can make these steps drop
            and (name != INLINE or step.if_missing_phase is None)
            for step in steps
        )
    ]
    if without:
        logger.warning(
            "Tasks can run pipelines that don't always run the plugin %s: %s."
            " They can then read, overwrite or delete the files of other users at"
            " the storage of the plugin's nodes, as far as the TES instances can."
            " Put its step into plugins.pipeline and plugins.client_pipelines.prepend,"
            " without other alternatives and with `on_failure: fail`",
            PLACEMENT,
            ", ".join(without),
        )
