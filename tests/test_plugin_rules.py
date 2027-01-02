"""Tests of the startup checks of pipelines with plugins that add executors (#671).

The apps have the installed plugins, offered as the docs show it, with changes
that break one of the rules. The plugins' names are their identifiers in
`plugins.available` (entry points), whatever distribution provides them.
"""

from copy import deepcopy
from pathlib import Path
from typing import Any

from foca.config.config_parser import deep_merge
from foca.plugins.runtime import get_host
import pytest
import yaml

from pro_tes import plugin_rules
from pro_tes.app import init_app
from pro_tes.plugin_rules import CACHE, PLACEMENT, USAGE
from tests.conftest import reset_gateway, set_overlays
from tests.ga4gh.tes.test_data_placement import OPT_IN as PLACEMENT_OPT_IN
from tests.ga4gh.tes.test_executor_plugins import CACHE as CACHE_OPT_IN
from tests.ga4gh.tes.test_executor_plugins import (
    KEY_SECRET,
    docs_example,
)
from tests.ga4gh.tes.test_executor_plugins import USAGE as USAGE_OPT_IN

ROUTE = {"id": "route", "alternatives": [{"plugin": "generic.routing.random"}]}
LIMIT = 128 * 1024
"""Default of `max_task_bytes` and of `max_inline_content`, in bytes."""


def step(*plugins: str, **settings: Any) -> dict[str, Any]:
    """Get a step of a pipeline.

    Args:
        *plugins: Identifiers of its alternatives.
        **settings: Other settings of the step.

    Returns:
        The step, whose identifier is that of the first plugin.
    """
    return {
        "id": plugins[0],
        "alternatives": [{"plugin": plugin} for plugin in plugins],
        **settings,
    }


@pytest.fixture
def start(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, app_env: None) -> Any:
    """Function that creates the app with all three plugins available.

    Its arguments are overlays over the examples of the docs (in which the
    two plugins that add executors have a preset each) and the plugin settings
    of data placement, whose step is in no pipeline.
    """
    monkeypatch.setenv(KEY_SECRET, "secret-of-the-tests")

    def _start(**plugins: Any) -> None:
        """Create the app.

        Args:
            **plugins: Settings of the section `plugins`; `custom` are those
                of that section.
        """
        custom = plugins.pop("custom", {})
        config: dict[str, Any] = {}
        for overlay in (
            docs_example(USAGE_OPT_IN),
            docs_example(CACHE_OPT_IN),
            {"plugins": {"available": PLACEMENT_OPT_IN["available"]}},
            {"plugins": {"pipeline": [ROUTE]}},
            {"plugins": plugins, "custom": custom},
        ):
            config = deep_merge(config, deepcopy(overlay))
        path = tmp_path / "plugin-rules.yaml"
        path.write_text(yaml.safe_dump(config))
        set_overlays(monkeypatch, path)
        reset_gateway()
        init_app()

    return _start


@pytest.fixture
def warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Warnings of the checks (FOCA replaces the log handlers of pytest)."""
    messages: list[str] = []
    monkeypatch.setattr(
        plugin_rules.logger, "warning", lambda msg, *args: messages.append(msg % args)
    )
    return messages


def test_presets_of_their_own(start: Any, warnings: list[str]) -> None:
    """The setup of the docs starts, without warnings: a preset for each plugin."""
    start()
    assert warnings == []


@pytest.mark.parametrize(
    ("plugins", "name"),
    [
        ({"pipeline": [step(CACHE), ROUTE, step(USAGE)]}, "plugins.pipeline"),
        ({"presets": {"both": [step(CACHE), step(USAGE)]}}, "plugins.presets.both"),
        ({"presets": {"both": [step(CACHE, USAGE)]}}, "plugins.presets.both"),
        (
            {
                "client_pipelines": {"prepend": [step(CACHE)]},
                "presets": {"count-repeats": [ROUTE]},
            },
            "plugins.presets.measured",
        ),
        (
            {
                "client_pipelines": {"append": [step(USAGE)]},
                "presets": {"measured": [ROUTE]},
            },
            "plugins.presets.count-repeats",
        ),
        (
            {
                "client_pipelines": {
                    "append": [step(USAGE, if_missing_phase="response")]
                },
                "presets": {
                    "measured": [ROUTE],
                    "count-repeats": [ROUTE],
                    "cached": [step(CACHE, on_failure="skip")],
                },
            },
            None,
        ),
        (
            {
                "client_pipelines": {"append": [step(USAGE, if_missing_phase="route")]},
                "presets": {"measured": [ROUTE], "cached": [step(CACHE)]},
            },
            "plugins.presets.cached",
        ),
        (
            {
                "client_pipelines": {
                    "allowed": ["inline"],
                    "prepend": [step(CACHE), step(USAGE)],
                },
                "presets": {"measured": [ROUTE], "count-repeats": [ROUTE]},
            },
            "pipelines that clients write",
        ),
    ],
    ids=[
        "default",
        "preset",
        "alternatives",
        "prepended",
        "appended",
        "appended-dropped",
        "appended-if-missing",
        "frame",
    ],
)
def test_both_plugins_in_one_pipeline(
    start: Any, plugins: dict[str, Any], name: str | None
) -> None:
    """The app refuses a pipeline that runs both plugins, and names it.

    With the steps added to presets; appended steps only count for presets
    that have no plugin of the phase `if_missing_phase` (`None`: starts).
    """
    if name is None:
        start(**plugins)
        return
    with pytest.raises(RuntimeError, match=f"{CACHE}.*{USAGE}") as error:
        start(**plugins)
    names = str(error.value).split("finishes: ")[1].split(" (")[0]
    assert names.split(", ") == [name]


@pytest.mark.parametrize("plugin", [CACHE, USAGE])
def test_disabled_plugin_ignored(start: Any, plugin: str) -> None:
    """A plugin that is turned off (`enabled: false`) never runs."""
    start(
        available={plugin: {"enabled": False}},
        presets={"both": [step(CACHE, USAGE)]},
    )


@pytest.mark.parametrize(
    ("max_task_bytes", "max_inline_content", "starts"),
    [
        (None, None, True),
        (LIMIT, LIMIT, True),
        (LIMIT + 1, None, False),
        (LIMIT + 1, LIMIT + 1, True),
        # the plugin's default counts, too
        (None, LIMIT - 1, False),
        (1024, 1024, True),
    ],
)
def test_max_task_bytes(
    start: Any,
    max_task_bytes: int | None,
    max_inline_content: int | None,
    starts: bool,
) -> None:
    """The size limit of tasks with the hash step is at most that of contents."""
    settings: dict[str, Any] = {
        "available": {CACHE: {"config": {"backends": {"tes-a": {}}}}}
    }
    if max_task_bytes is not None:
        backend = settings["available"][CACHE]["config"]["backends"]["tes-a"]
        backend["max_task_bytes"] = max_task_bytes
    if max_inline_content is not None:
        settings["custom"] = {
            "controllers": {"post_task": {"max_inline_content": max_inline_content}}
        }
    if starts:
        start(**settings)
        return
    with pytest.raises(RuntimeError, match=r"max_task_bytes.*max_inline_content") as e:
        start(**settings)
    assert f"tes-a ({max_task_bytes or LIMIT})" in str(e.value)


def test_max_task_bytes_of_disabled_plugin(start: Any) -> None:
    """The limit of a plugin that is turned off doesn't matter."""
    start(
        available={CACHE: {"enabled": False}},
        presets={"count-repeats": [ROUTE]},
        custom={"controllers": {"post_task": {"max_inline_content": 1024}}},
    )


@pytest.mark.parametrize("clients", [{"enabled": False}, {"allowed": ["inline"]}])
def test_presets_not_offered(start: Any, clients: dict[str, Any]) -> None:
    """Presets that no client can choose aren't checked."""
    start(presets={"both": [step(CACHE), step(USAGE)]}, client_pipelines=clients)


PLACED = [step(PLACEMENT), ROUTE]


@pytest.mark.parametrize(
    ("plugins", "names"),
    [
        ({}, "plugins.presets.count-repeats, plugins.presets.measured"),
        ({"presets": {"measured": PLACED}}, "plugins.presets.count-repeats"),
        ({"client_pipelines": {"prepend": [step(PLACEMENT)]}}, None),
        ({"client_pipelines": {"append": [step(PLACEMENT)]}}, None),
        # a preset without an enabled plugin is unavailable
        (
            {
                "available": {USAGE: {"enabled": False}},
                "presets": {"measured": [step(USAGE)], "count-repeats": PLACED},
            },
            None,
        ),
        # no client can choose them
        ({"client_pipelines": {"enabled": False}}, None),
        # the default pipeline has no data placement to lose
        ({"pipeline": [ROUTE]}, None),
        (
            {"client_pipelines": {"allowed": ["inline"]}},
            "pipelines that clients write",
        ),
        (
            {"client_pipelines": {"allowed": ["inline"], "prepend": [step(PLACEMENT)]}},
            None,
        ),
        # the step may not run the plugin
        (
            {"client_pipelines": {"prepend": [step(PLACEMENT, on_failure="skip")]}},
            "plugins.presets.count-repeats, plugins.presets.measured",
        ),
        (
            {
                "presets": {
                    "measured": PLACED,
                    "count-repeats": [step(CACHE, PLACEMENT)],
                }
            },
            "plugins.presets.count-repeats",
        ),
        # the default pipeline may not run it, whatever clients can choose
        (
            {
                "pipeline": [step(PLACEMENT, on_failure="skip"), ROUTE],
                "client_pipelines": {"prepend": [step(PLACEMENT)]},
                "presets": {"measured": [ROUTE], "count-repeats": [ROUTE]},
            },
            "plugins.pipeline",
        ),
        (
            {
                "pipeline": [step(PLACEMENT, CACHE), ROUTE],
                "client_pipelines": {"enabled": False},
            },
            "plugins.pipeline",
        ),
        # an alternative without the phase `forward` can't take its place there
        (
            {
                "pipeline": [step(PLACEMENT, "foca.routing.ordered")],
                "client_pipelines": {"enabled": False},
            },
            None,
        ),
        # clients can drop the step
        (
            {
                "client_pipelines": {
                    "allowed": ["inline"],
                    "append": [step(PLACEMENT, if_missing_phase="route")],
                }
            },
            "pipelines that clients write",
        ),
    ],
)
def test_presets_without_data_placement(
    start: Any,
    warnings: list[str],
    plugins: dict[str, Any],
    names: str | None,
) -> None:
    """The app warns about choices of clients that lose data placement."""
    start(**{"pipeline": PLACED, **plugins})
    if names is None:
        assert warnings == []
        return
    (message,) = warnings
    assert f"{PLACEMENT}: {names}. " in message
    assert "plugins.client_pipelines.prepend" in message


@pytest.mark.parametrize("phase", ["request", "route", "forward", "response"])
@pytest.mark.parametrize(
    "prepend",
    [[], [step(CACHE)], [step(PLACEMENT)], [step("foca.routing.ordered")]],
    ids=["none", "cache", "placement", "routing"],
)
def test_presets_composed_as_by_foca(
    start: Any, prepend: list[dict[str, Any]], phase: str
) -> None:
    """The checks see the steps that FOCA runs for a preset, in its order.

    FOCA's `if_missing_phase` of appended steps counts the phases of the
    preset's own plugins only, not those of prepended ones. Steps without an
    enabled plugin are dropped.
    """
    start(
        available={USAGE: {"enabled": False}},
        pipeline=[step(USAGE, on_failure="skip"), ROUTE],
        presets={
            "count-repeats": [ROUTE],
            "measured": [step(USAGE, on_failure="skip"), {**ROUTE, "id": "own"}],
            "placed": [{**step(PLACEMENT), "id": "own"}],
            "cached": [{**step(CACHE), "id": "own"}],
        },
        client_pipelines={
            "prepend": prepend,
            "append": [
                {
                    **step("foca.routing.ordered"),
                    "id": "last",
                    "if_missing_phase": phase,
                },
                {**step("generic.routing.random"), "id": "always"},
            ],
        },
    )
    host = get_host()
    composed = {
        name: [step.id for step in steps]
        for name, steps in plugin_rules._pipelines(host)
    }
    expected = {"plugins.pipeline": [step.id for step in host.default_pipeline.steps]}
    for name, steps in host.presets.items():
        framed, _ = host._framed(steps)
        expected[f"plugins.presets.{name}"] = [step.id for step in framed]
    assert composed == expected


@pytest.mark.parametrize("phase", ["request", "route", "forward", "response"])
def test_both_plugins_around_empty_pipeline(start: Any, phase: str) -> None:
    """Clients can keep appended steps with `if_missing_phase`, by writing none."""
    with pytest.raises(RuntimeError, match="finishes: pipelines that clients write"):
        start(
            client_pipelines={
                "allowed": ["inline"],
                "prepend": [step(USAGE)],
                "append": [step(CACHE, if_missing_phase=phase)],
            }
        )
