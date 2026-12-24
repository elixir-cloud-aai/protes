"""Tests of the measured usage that tasks or their TES instances report (#633).

The marker lines and keys are those of the contract `usage.v1` (design note
"Measured usage of TES tasks" of ELIXIR On-Cloud); the tasks are wrapped as
the plugin `tes.metrics.usage` of foca-plugins wraps them.
"""

from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from foca.plugins.config import PluginsConfig
import mongomock
from pymongo.collection import Collection
import pytest
import tes

from pro_tes.accounting import (
    Accounting,
    aggregate_totals,
    own_usage_totals,
    record_usage,
    usage_record,
)
from pro_tes.accounting import measured as module
from pro_tes.accounting.measured import (
    MAX_MARKER_BYTES,
    MAX_VALUE,
    TAIL_BYTES,
    MarkerPlugin,
    Measured,
    Positions,
    checked_cpu_seconds,
    marker_plugins,
    measured_usage,
    opted_in,
    tool_index,
    wrapped_task,
)

IMAGE = "docker.io/elixircloud/foca-plugin-tes-metrics-usage-collector@sha256:" + (
    "a" * 64
)
VOLUME = "/vol/usage"
PLUGIN = MarkerPlugin("tes.metrics.usage", IMAGE, VOLUME)
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
START = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)


def run_command(index: int, argv: list[str], no_marker: bool = False) -> list[str]:
    """Get the command of a wrapped executor, as the plugin writes it.

    Args:
        index: Position of the executor.
        argv: The user's command.
        no_marker: Whether the executor writes no marker (`stderr` set).

    Returns:
        The command.
    """
    return [
        f"{VOLUME}/bin/tes-usage",
        "run",
        "--executor",
        str(index),
        "--out",
        f"{VOLUME}/{index}.json",
        *(["--no-marker"] if no_marker else []),
        "--",
        *argv,
    ]


def wrapped(users: int = 2, summary: bool = True) -> dict[str, Any]:
    """Get a task as the plugin wraps it.

    Args:
        users: Number of the user's executors.
        summary: Whether the task has a summary executor.

    Returns:
        The task, as stored.
    """
    indexes = ",".join(str(i) for i in range(1, users + 1))
    executors: list[dict[str, Any]] = [
        {
            "image": IMAGE,
            "command": [
                "tes-usage",
                "install",
                "--dest",
                f"{VOLUME}/bin",
                "--wrapped",
                indexes,
            ],
        },
        *(
            {"image": "biocontainers/bwa:0.7.17", "command": run_command(i, ["bwa"])}
            for i in range(1, users + 1)
        ),
    ]
    if summary:
        executors.append(
            {
                "image": IMAGE,
                "command": ["tes-usage", "summary", "--dir", VOLUME, "--wrapped"],
            }
        )
    return {
        "id": "TASK01",
        "resources": {"cpu_cores": 2},
        "volumes": ["/data", VOLUME],
        "executors": executors,
    }


def annotations(positions: Positions) -> dict[str, Any]:
    """Get the plugin's annotations of a wrapped task.

    Args:
        positions: Positions of its executors.

    Returns:
        The annotations, as the plugin records them.
    """
    return {
        "setup_index": positions.setup_index,
        "summary_index": positions.summary_index,
        "wrapped_count": len(positions.wrapped),
        "wrapped": list(positions.wrapped),
    }


def document(
    task: dict[str, Any] | None = None,
    calls: list[dict[str, Any]] | None = None,
    number: int = 0,
) -> dict[str, Any]:
    """Get a stored task that opted in.

    Args:
        task: The task; `wrapped()` if `None`.
        calls: Calls of the provenance; a successful one of the plugin, with
            its annotations, if `None`.
        number: Number of its stage.

    Returns:
        The document.
    """
    task = wrapped() if task is None else task
    if calls is None:
        positions = wrapped_task(task, IMAGE, VOLUME)
        assert positions is not None
        calls = [
            {
                "plugin_id": PLUGIN.plugin_id,
                "phase": "request",
                "outcome": "ok",
                "annotations": annotations(positions),
            }
        ]
    return {
        "user_id": "alice",
        "task": task,
        "provenance": {"executions": calls},
        "stages": {"number": number},
    }


def marker(index: int, kind: str = "executor", **fields: Any) -> str:
    """Get a marker line.

    Args:
        index: Position of the executor.
        kind: Kind of the marker.
        **fields: Fields that replace or add to the defaults.

    Returns:
        The line, without newline.
    """
    data: dict[str, Any] = {
        "v": 1,
        "kind": kind,
        "executor": index,
        "method": "cgroup2",
        "exit_code": 0,
        "wall_seconds": 60.5,
        "cpu_seconds": 100.25,
        "cpu_user_seconds": 90.0,
        "cpu_system_seconds": 10.25,
        "memory_peak_bytes": 734003200,
        "max_rss_bytes": 612368384,
        "io_read_bytes": 1048576,
        "io_write_bytes": 0,
        "oom_kills": 0,
        "memory_limit_bytes": 2147483648,
        "cpu_limit_cores": 2,
        "collector": "0.1.0",
        **fields,
    }
    data = {key: value for key, value in data.items() if value is not None}
    return "TES-USAGE/1 " + json.dumps(data, separators=(",", ":"))


def executor_log(
    stdout: str | None = None,
    stderr: str | None = None,
    start: datetime | None = START,
    minutes: float | None = 10,
) -> tes.ExecutorLog:
    """Get an executor log.

    Args:
        stdout: Its `stdout`.
        stderr: Its `stderr`.
        start: Its start.
        minutes: Minutes from its start to its end; no end if `None`.

    Returns:
        The log.
    """
    end = None
    if start is not None and minutes is not None:
        end = start + timedelta(minutes=minutes)
    return tes.ExecutorLog(
        start_time=start, end_time=end, stdout=stdout, stderr=stderr, exit_code=0
    )


def task_logs(*executors: tes.ExecutorLog, **fields: Any) -> list[tes.TaskLog]:
    """Get the task logs of an attempt.

    Args:
        *executors: Its executor logs.
        **fields: Further fields of the task log.

    Returns:
        One task log, which starts at `START` and ends an hour later.
    """
    return [
        tes.TaskLog(
            start_time=START,
            end_time=START + timedelta(hours=1),
            logs=list(executors),
            **fields,
        )
    ]


def tesk_logs(*markers: str | None, summary: list[str] | None = None) -> list[Any]:
    """Get the logs of a wrapped task as TESK serves them (pod log as stdout).

    Args:
        *markers: Marker of each wrapped executor (`None`: none).
        summary: Markers of the summary executor.

    Returns:
        The task logs: setup, the wrapped executors, and the summary.
    """
    setup = executor_log(stdout="installed\n" + marker(0, "setup", wrapped=[1, 2]))
    users = [
        executor_log(stdout="output\n" if m is None else f"output\n{m}\n")
        for m in markers
    ]
    block = "".join(f"\n{line}" for line in summary or []) + "\n"
    return task_logs(setup, *users, executor_log(stdout=block))


def measure(
    logs: list[Any], doc: dict[str, Any] | None = None, shown: list[Any] | None = None
) -> dict[str, Any] | None:
    """Get the measured usage of a stored task with logs.

    Args:
        logs: Task logs, as served.
        doc: Stored task; `document()` if `None`.
        shown: Task logs as stored, if known.

    Returns:
        The measured usage.
    """
    return measured_usage(
        document() if doc is None else doc, logs, shown, [PLUGIN], NOW
    )


def test_config_default() -> None:
    """Markers of `tes.metrics.usage` are read by default; unknown keys fail."""
    assert Measured().marker_plugins == ["tes.metrics.usage"]
    assert Accounting().measured == Measured()
    with pytest.raises(ValueError, match="extra"):
        Measured(enabled=True)  # type: ignore[call-arg]


def test_predicate() -> None:
    """The positions of a wrapped task, with or without summary executor."""
    assert wrapped_task(wrapped(), IMAGE, VOLUME) == Positions(0, (1, 2), 3)
    assert wrapped_task(wrapped(summary=False), IMAGE, VOLUME) == Positions(
        0, (1, 2), None
    )


def _volume_twice(task: dict[str, Any]) -> None:
    task["volumes"].append(VOLUME)


def _no_volume(task: dict[str, Any]) -> None:
    task["volumes"] = ["/data"]


def _setup_image(task: dict[str, Any]) -> None:
    task["executors"][0]["image"] = "alpine"


def _setup_command(task: dict[str, Any]) -> None:
    task["executors"][0]["command"] = ["tes-usage", "summary"]


def _wrong_index(task: dict[str, Any]) -> None:
    task["executors"][2]["command"] = run_command(1, ["x"])


def _unwrapped(task: dict[str, Any]) -> None:
    task["executors"][1]["command"] = ["bwa"]


def _not_an_object(task: dict[str, Any]) -> None:
    task["executors"][1] = "bwa"


def _command_not_a_list(task: dict[str, Any]) -> None:
    task["executors"][1]["command"] = "tes-usage run"


def _no_user_executor(task: dict[str, Any]) -> None:
    del task["executors"][1:3]


def _executors_not_a_list(task: dict[str, Any]) -> None:
    task["executors"] = None


def _volumes_not_a_list(task: dict[str, Any]) -> None:
    task["volumes"] = VOLUME


def _setup_only(task: dict[str, Any]) -> None:
    del task["executors"][1:]


@pytest.mark.parametrize(
    "change",
    [
        _volume_twice,
        _no_volume,
        _setup_image,
        _setup_command,
        _wrong_index,
        _unwrapped,
        _not_an_object,
        _command_not_a_list,
        _no_user_executor,
        _executors_not_a_list,
        _volumes_not_a_list,
        _setup_only,
    ],
)
def test_predicate_fails(change: Any) -> None:
    """Tasks that the plugin didn't wrap don't match the predicate.

    Also a setup and a summary executor without a wrapped executor between,
    and a volume listed twice (the plugin never makes such tasks).
    """
    task = wrapped()
    change(task)
    assert wrapped_task(task, IMAGE, VOLUME) is None


def test_predicate_other_volume() -> None:
    """Another volume setting doesn't match a task wrapped for the default."""
    assert wrapped_task(wrapped(), IMAGE, "/vol/other") is None


def test_marker_plugins(monkeypatch: pytest.MonkeyPatch) -> None:
    """Image and volume come from the plugin's settings in `plugins.available`.

    The volume by default `/vol/usage`; plugins not listed, or without an
    image, are skipped.
    """
    plugins = PluginsConfig.model_validate(
        {
            "available": {
                "tes.metrics.usage": {"config": {"image": IMAGE}},
                "other": {"config": {"image": "x@sha256:1", "volume": "/v"}},
                "no.image": {"config": {}},
            }
        }
    )
    monkeypatch.setattr(module, "get_config", lambda: SimpleNamespace(plugins=plugins))
    assert marker_plugins(["missing", "no.image", "tes.metrics.usage", "other"]) == (
        PLUGIN,
        MarkerPlugin("other", "x@sha256:1", "/v"),
    )


def test_marker_plugins_without_plugins(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without plugins configured, no markers are read."""
    monkeypatch.setattr(module, "get_config", lambda: SimpleNamespace(plugins=None))
    assert marker_plugins(["tes.metrics.usage"]) == ()


def test_tool_index() -> None:
    """The tool of a wrapped task is that of its first wrapped executor."""
    assert tool_index(wrapped(), [PLUGIN]) == 1
    assert tool_index(wrapped(), []) == 0
    assert tool_index({"executors": [{"image": "alpine"}]}, [PLUGIN]) == 0


def test_opted_in() -> None:
    """Tasks that match the predicate, with a successful call of the plugin."""
    assert opted_in(document(), [PLUGIN]) == Positions(0, (1, 2), 3)


@pytest.mark.parametrize(
    "calls",
    [
        [],
        [{"plugin_id": "tes.metrics.usage", "phase": "request", "outcome": "error"}],
        [{"plugin_id": "tes.metrics.usage", "phase": "route", "outcome": "ok"}],
        [{"plugin_id": "other", "phase": "request", "outcome": "ok"}],
        ["not a call"],
    ],
)
def test_not_opted_in_without_call(calls: list[Any]) -> None:
    """Without a successful call of the plugin, no markers are read."""
    assert opted_in(document(calls=calls), [PLUGIN]) is None


@pytest.mark.parametrize(
    "changed",
    [
        {"setup_index": 1},
        {"summary_index": None},
        {"wrapped_count": 3},
        {"wrapped": [1]},
        # same value, other type
        {"setup_index": False},
    ],
)
def test_not_opted_in_with_other_annotations(changed: dict[str, Any]) -> None:
    """Annotations that disagree with the predicate keep markers from being read."""
    doc = document()
    doc["provenance"]["executions"][0]["annotations"].update(changed)
    assert opted_in(doc, [PLUGIN]) is None


@pytest.mark.parametrize(
    "kept",
    [
        # more than 16 wrapped executors: no `wrapped`
        {"setup_index": 0, "summary_index": 3, "wrapped_count": 2},
        # dropped from a record cut to size
        {},
        None,
    ],
)
def test_opted_in_with_fewer_annotations(kept: dict[str, Any] | None) -> None:
    """Missing annotations are not checked: the predicate decides."""
    doc = document()
    call = doc["provenance"]["executions"][0]
    if kept is None:
        del call["annotations"]
    else:
        call["annotations"] = kept
    assert opted_in(doc, [PLUGIN]) == Positions(0, (1, 2), 3)


def test_opted_in_last_call() -> None:
    """The annotations of the last successful call count."""
    doc = document()
    calls = doc["provenance"]["executions"]
    calls.insert(0, {**calls[0], "annotations": {"wrapped_count": 9}})
    assert opted_in(doc, [PLUGIN]) == Positions(0, (1, 2), 3)


@pytest.mark.parametrize(
    "doc",
    [
        {"task": wrapped()},
        {"task": None, "provenance": {}},
        {"task": wrapped(), "provenance": {"executions": None}},
    ],
)
def test_not_opted_in_without_provenance(doc: dict[str, Any]) -> None:
    """Tasks without provenance (or task) are not read."""
    assert opted_in(doc, [PLUGIN]) is None


def test_not_opted_in_for_other_plugin() -> None:
    """A task wrapped with another image doesn't match the configured plugin."""
    other = MarkerPlugin("tes.metrics.usage", "other@sha256:1", VOLUME)
    assert opted_in(document(), [other]) is None
    assert opted_in(document(), [other, PLUGIN]) == Positions(0, (1, 2), 3)


def test_markers_of_executors() -> None:
    """Each wrapped executor's marker, at the end of its output (TESK: stdout)."""
    usage = measure(tesk_logs(marker(1), marker(2, cpu_seconds=20.0)))
    assert usage is not None
    assert usage == {
        "measured": "reported by the task",
        "source": "task",
        "via": "marker",
        "contract": "usage.v1",
        "collector": "0.1.0",
        "attempt": 0,
        "expected": 2,
        "reported": 2,
        "complete": True,
        "executors": [
            {
                "executor": index,
                "log_index": index,
                "checked": True,
                "method": "cgroup2",
                "exit_code": 0,
                "wall_seconds": 60.5,
                "cpu_seconds": cpu,
                "cpu_user_seconds": 90.0,
                "cpu_system_seconds": 10.25,
                "cpu_limit_cores": 2,
                "memory_peak_bytes": 734003200,
                "max_rss_bytes": 612368384,
                "io_read_bytes": 1048576,
                "io_write_bytes": 0,
                "oom_kills": 0,
                "memory_limit_bytes": 2147483648,
            }
            for index, cpu in [(1, 100.25), (2, 20.0)]
        ],
        "cpu_seconds": 120.25,
        "io_read_bytes": 2097152,
        "io_write_bytes": 0,
        "oom_kills": 0,
        "memory_peak_bytes": 734003200,
        "max_rss_bytes": 612368384,
    }
    assert checked_cpu_seconds(usage) == 120.25


def test_markers_in_stderr() -> None:
    """Markers in `stderr` are read before `stdout`."""
    logs = task_logs(
        executor_log(),
        executor_log(stdout=marker(1, cpu_seconds=1.0), stderr=f"x\n{marker(1)}\n"),
        executor_log(stdout=f"x\r\n{marker(2)}\r\n\r\n"),
    )
    usage = measure(logs, document(wrapped(summary=False)))
    assert usage is not None
    assert [e["cpu_seconds"] for e in usage["executors"]] == [100.25, 100.25]


def test_markers_of_summary() -> None:
    """Executors without their own marker take that of the summary block.

    E.g., executors with `stderr` set (`--no-marker`), or whose output the
    backend cut; one marker per line, no blank lines between them.
    """
    usage = measure(
        tesk_logs(
            None,
            marker(2),
            summary=[
                marker(1, "summary", cpu_seconds=5.0),
                marker(2, "summary", cpu_seconds=7.0),
            ],
        )
    )
    assert usage is not None
    assert [(e["executor"], e["cpu_seconds"]) for e in usage["executors"]] == [
        (1, 5.0),
        (2, 100.25),
    ]


def test_no_marker_executor_takes_summary() -> None:
    """Executors wrapped with `--no-marker` take only the summary's marker.

    A marker in their own output was written by the user (e.g., on TESK,
    whose `stdout` mixes in the user's output while `stderr` goes to a
    file).
    """
    task = wrapped()
    task["executors"][1]["stderr"] = "/data/err"
    task["executors"][1]["command"] = run_command(1, ["bwa"], no_marker=True)
    logs = tesk_logs(
        marker(1, cpu_seconds=1.0),
        marker(2),
        summary=[marker(1, "summary", cpu_seconds=5.0)],
    )
    usage = measure(logs, document(task))
    assert usage is not None
    assert [(e["executor"], e["cpu_seconds"]) for e in usage["executors"]] == [
        (1, 5.0),
        (2, 100.25),
    ]
    forged = measure(tesk_logs(marker(1, cpu_seconds=1.0), None), document(task))
    assert forged is None


def test_stderr_executor_takes_summary() -> None:
    """Executors with `stderr` set count only the summary's marker.

    Also if a client wrapped the task without `--no-marker`.
    """
    task = wrapped()
    task["executors"][1]["stderr"] = "/data/err"
    usage = measure(tesk_logs(marker(1, cpu_seconds=1.0), None), document(task))
    assert usage is None


def test_no_marker_only_as_collector_option() -> None:
    """`--no-marker` in the user's command doesn't count."""
    task = wrapped()
    task["executors"][1]["command"] = run_command(1, ["bwa", "--no-marker"])
    usage = measure(tesk_logs(marker(1, cpu_seconds=1.0), None), document(task))
    assert usage is not None
    assert [e["cpu_seconds"] for e in usage["executors"]] == [1.0]


def test_summary_in_stderr() -> None:
    """The summary block of `stderr` comes before that of `stdout`."""
    logs = tesk_logs(None, None)
    logs[0].logs[3] = executor_log(
        stdout=marker(1, "summary", cpu_seconds=1.0),
        stderr=marker(1, "summary", cpu_seconds=2.0),
    )
    usage = measure(logs)
    assert usage is not None
    assert [e["cpu_seconds"] for e in usage["executors"]] == [2.0]
    assert not usage["complete"]


def test_summary_block_only_at_the_end() -> None:
    """Summary markers before other output are not read."""
    logs = tesk_logs(None, None)
    logs[0].logs[3] = executor_log(stdout=f"{marker(1, 'summary')}\noops\n")
    assert measure(logs) is None


@pytest.mark.parametrize(
    "output",
    [
        # not the last line
        "{m}\nmore output\n",
        # the marker of another executor
        "{other}\n",
        # a summary marker in an executor's log
        "{summary}\n",
        # cut in two
        "{m}x\n",
        # no prefix
        '{{"v":1}}\n',
    ],
)
def test_executor_marker_not_read(output: str) -> None:
    """Executor markers count only as the last line of their own executor."""
    text = output.format(m=marker(1), other=marker(2), summary=marker(1, "summary"))
    logs = tesk_logs(None, None)
    logs[0].logs[1] = executor_log(stdout=text)
    assert measure(logs) is None


@pytest.mark.parametrize(
    "line",
    [
        "TES-USAGE/1 not json",
        "TES-USAGE/1 [1]",
        marker(1, v=2),
        marker(1, v=True),
        marker(1, v=1.0),
        marker(1, kind="other"),
        marker(1, method="psutil"),
        marker(1, exit_code=256),
        marker(1, exit_code=1.0),
        marker(1, exit_code=True),
        marker(1, executor=None),
        marker(1, method=None),
        marker(1, exit_code=None),
        marker(1, cpu_seconds=-1),
        marker(1, cpu_seconds="1"),
        marker(1, memory_peak_bytes=1.5),
        marker(1, memory_peak_bytes=MAX_VALUE + 1),
        marker(1, collector="0.1.0 <script>"),
        marker(1).replace('"wall_seconds":60.5', '"wall_seconds":NaN'),
        marker(1).replace('"wall_seconds":60.5', '"wall_seconds":Infinity'),
        marker(1).replace('"v":1,', '"v":1,"v":1,'),
        marker(1, padding="x" * MAX_MARKER_BYTES),
    ],
)
def test_invalid_markers(line: str) -> None:
    """Invalid markers count as not reported."""
    assert measure(tesk_logs(line, None)) is None


def test_marker_with_unknown_members() -> None:
    """Unknown members are ignored; optional fields may be missing."""
    line = marker(
        1,
        future="x",
        wall_seconds=None,
        cpu_user_seconds=None,
        cpu_system_seconds=None,
        memory_peak_bytes=None,
        collector=None,
    )
    usage = measure(tesk_logs(line, None))
    assert usage is not None
    assert "future" not in usage["executors"][0]
    assert "memory_peak_bytes" not in usage["executors"][0]
    assert usage["collector"] is None
    assert usage["memory_peak_bytes"] is None
    assert usage["max_rss_bytes"] == 612368384


def test_command_not_started() -> None:
    """A command that can't start reports its exit code, without times."""
    line = marker(
        1,
        exit_code=127,
        wall_seconds=None,
        cpu_seconds=None,
        cpu_user_seconds=None,
        cpu_system_seconds=None,
    )
    usage = measure(tesk_logs(line, None))
    assert usage is not None
    assert usage["executors"][0]["exit_code"] == 127
    assert usage["cpu_seconds"] is None
    assert checked_cpu_seconds(usage) is None


def test_only_tail_read() -> None:
    """Only the end of large outputs is searched; long output doesn't hide markers."""
    logs = tesk_logs(None, None)
    logs[0].logs[1] = executor_log(stdout="é" * TAIL_BYTES + "\n" + marker(1) + "\n")
    usage = measure(logs)
    assert usage is not None
    assert usage["reported"] == 1


def test_output_not_text() -> None:
    """Logs without text (e.g., cut by the backend) have no markers."""
    logs = tesk_logs(None, None)
    logs[0].logs[1] = SimpleNamespace(stdout=b"bytes", stderr=None)
    assert measure(logs) is None


def test_last_attempt_only() -> None:
    """Only the last task log is read; earlier attempts count as not measured."""
    earlier = tesk_logs(marker(1), marker(2))
    later = tesk_logs(marker(1), None)
    usage = measure([*earlier, *later])
    assert usage is not None
    assert usage["attempt"] == 1
    assert usage["reported"] == 1


def test_missing_executor_logs() -> None:
    """Executors without a log (e.g., the task stopped) have no values."""
    logs = task_logs(executor_log(), executor_log(stdout=marker(1)))
    usage = measure(logs)
    assert usage is not None
    assert usage["expected"] == 2
    assert not usage["complete"]


def test_summary_of_executor_without_start() -> None:
    """Without the executor's start, its span starts with the attempt."""
    logs = tesk_logs(None, None, summary=[marker(2, "summary")])
    logs[0].logs[2] = executor_log(stdout="", start=None)
    usage = measure(logs)
    assert usage is not None
    assert usage["executors"][0]["checked"]


def test_not_read_without_opt_in() -> None:
    """Markers of tasks that didn't opt in are not read."""
    assert measure(tesk_logs(marker(1)), document(calls=[])) is None


def test_not_read_after_further_stages() -> None:
    """Tasks that finished in a later stage are not read."""
    assert measure(tesk_logs(marker(1)), document(number=1)) is None


@pytest.mark.parametrize(
    "doc",
    [{"task": wrapped(), "stages": None}, {"task": None}],
)
def test_stage_and_task_missing(doc: dict[str, Any]) -> None:
    """Without stages, a task is in its first one; without task, nothing is read."""
    full = {**document(), **doc}
    usage = measure(tesk_logs(marker(1)), full)
    assert (usage is not None) == (doc["task"] is not None)


def test_no_logs() -> None:
    """Tasks without task logs have no values."""
    assert measure([]) is None


def test_log_index_after_hiding() -> None:
    """The position of each executor's log as stored, after hiding."""
    logs = tesk_logs(marker(1), marker(2))
    task_log = logs[0]
    shown = [
        tes.TaskLog(logs=[task_log.logs[1], task_log.logs[2]]),
    ]
    usage = measure(logs, shown=shown)
    assert usage is not None
    assert [e["log_index"] for e in usage["executors"]] == [0, 1]
    hidden = [tes.TaskLog(logs=[task_log.logs[2]])]
    usage = measure(logs, shown=hidden)
    assert usage is not None
    assert [e["log_index"] for e in usage["executors"]] == [None, 0]
    # task logs that don't correspond: positions as served
    usage = measure(logs, shown=[*shown, *shown])
    assert usage is not None
    assert [e["log_index"] for e in usage["executors"]] == [1, 2]


@pytest.mark.parametrize(
    ("fields", "dropped"),
    [
        ({"wall_seconds": 10 * 60 + 5.1}, ["wall_seconds"]),
        ({"wall_seconds": 10 * 60 + 5.0}, []),
        # 605 s x 2 cores x 1.1
        ({"cpu_seconds": 1331.1}, ["cpu_seconds"]),
        ({"cpu_user_seconds": 1331.1}, ["cpu_user_seconds"]),
        ({"cpu_system_seconds": 1331.0}, []),
    ],
)
def test_plausibility(fields: dict[str, Any], dropped: list[str]) -> None:
    """Times beyond the executor's span (plus slack) count as not reported."""
    usage = measure(tesk_logs(marker(1, **fields), None))
    assert usage is not None
    executor = usage["executors"][0]
    assert executor["checked"]
    for field in ("wall_seconds", *module.CPU_FIELDS):
        assert (field in executor) == (field not in dropped)


def test_plausibility_without_cores() -> None:
    """Without requested cores, CPU time is kept unchecked."""
    task = wrapped()
    task["resources"] = {"cpu_cores": True}
    usage = measure(tesk_logs(marker(1, cpu_seconds=1e6), None), document(task))
    assert usage is not None
    assert not usage["executors"][0]["checked"]
    assert usage["executors"][0]["cpu_seconds"] == 1e6
    assert checked_cpu_seconds(usage) is None


@pytest.mark.parametrize("resources", [None, {"cpu_cores": 0}, {"cpu_cores": "2"}])
def test_invalid_cores(resources: Any) -> None:
    """Invalid or zero cores count as not requested."""
    task = wrapped()
    task["resources"] = resources
    usage = measure(tesk_logs(marker(1), None), document(task))
    assert usage is not None
    assert not usage["executors"][0]["checked"]


def test_span_without_executor_end() -> None:
    """Without the executor's end (TESK: failed jobs), up to the attempt's end."""
    logs = tesk_logs(marker(1, wall_seconds=3000.0), None)
    logs[0].logs[1].end_time = None
    usage = measure(logs)
    assert usage is not None
    assert usage["executors"][0]["wall_seconds"] == 3000.0


def test_span_until_recording() -> None:
    """Without any end, up to the time of recording."""
    logs = tesk_logs(marker(1, wall_seconds=7000.0), None)
    logs[0].logs[1].end_time = None
    logs[0].end_time = None
    usage = measure(logs)
    assert usage is not None
    assert usage["executors"][0]["wall_seconds"] == 7000.0


def test_span_unknown() -> None:
    """Without any start, or with an end before it, values are unchecked."""
    logs = tesk_logs(marker(1, wall_seconds=1e6), None)
    logs[0].logs[1].start_time = None
    logs[0].start_time = None
    usage = measure(logs)
    assert usage is not None
    assert not usage["executors"][0]["checked"]
    logs[0].logs[1].start_time = START + timedelta(days=1)
    usage = measure(logs)
    assert usage is not None
    assert not usage["executors"][0]["checked"]


def test_naive_times() -> None:
    """Times without zone are in UTC."""
    logs = tesk_logs(marker(1, wall_seconds=600.0), None)
    executor = logs[0].logs[1]
    executor.start_time = START.replace(tzinfo=None)
    executor.end_time = (START + timedelta(minutes=10)).replace(tzinfo=None)
    usage = measure(logs)
    assert usage is not None
    assert usage["executors"][0]["wall_seconds"] == 600.0


def test_totals_too_large() -> None:
    """Totals beyond the largest exact number are unknown."""
    big = MAX_VALUE - 1
    usage = measure(
        tesk_logs(marker(1, io_read_bytes=big), marker(2, io_read_bytes=big))
    )
    assert usage is not None
    assert usage["io_read_bytes"] is None
    assert usage["executors"][0]["io_read_bytes"] == big


def metadata_logs(**metadata: str) -> list[tes.TaskLog]:
    """Get task logs with keys in their metadata, and two executor logs.

    Args:
        **metadata: Keys (`__` for `.`) and values.

    Returns:
        The task logs.
    """
    return task_logs(
        executor_log(),
        executor_log(),
        metadata={key.replace("__", "."): value for key, value in metadata.items()},
    )


def test_metadata() -> None:
    """Keys of the backend come first, per executor log; strings parsed."""
    logs = metadata_logs(
        usage__v1__source="backend",
        usage__v1__executor__0__method="cgroup2",
        usage__v1__executor__0__exit_code="0",
        usage__v1__executor__0__cpu_seconds="10.123456",
        usage__v1__executor__0__memory_peak_bytes="1024",
        usage__v1__executor__1__method="rusage",
        usage__v1__executor__1__exit_code="137",
        usage__v1__executor__1__wall_seconds="1.5",
        usage__v1__executor__1__oom_kills="1",
        usage__v1__cpu_seconds="99",
    )
    usage = measure(logs, document(calls=[]))
    assert usage is not None
    assert usage["measured"] == "measured by the backend"
    assert (usage["source"], usage["via"]) == ("backend", "metadata")
    assert usage["expected"] == 2
    assert usage["executors"] == [
        {
            "executor": 0,
            "log_index": 0,
            "checked": True,
            "method": "cgroup2",
            "exit_code": 0,
            "cpu_seconds": 10.123456,
            "memory_peak_bytes": 1024,
        },
        {
            "executor": 1,
            "log_index": 1,
            "checked": True,
            "method": "rusage",
            "exit_code": 137,
            "wall_seconds": 1.5,
            "oom_kills": 1,
        },
    ]
    assert usage["cpu_seconds"] == 10.123456


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("method", "psutil"),
        ("exit_code", "256"),
        ("exit_code", "-1"),
        ("exit_code", "01"),
        ("cpu_seconds", "1.1234567"),
        ("cpu_seconds", "1e3"),
        ("cpu_seconds", "+1"),
        ("memory_peak_bytes", "1.0"),
        ("memory_peak_bytes", str(MAX_VALUE + 1)),
        ("cpu_seconds", f"{MAX_VALUE}.5"),
        ("unknown", "1"),
    ],
)
def test_metadata_invalid_values(key: str, value: str) -> None:
    """Invalid values count as not reported; required ones drop the executor."""
    keys = {
        "usage__v1__source": "task",
        "usage__v1__executor__0__method": "cgroup2",
        "usage__v1__executor__0__exit_code": "0",
        f"usage__v1__executor__0__{key}": value,
    }
    usage = measure(metadata_logs(**keys), document(calls=[]))
    if key in ("method", "exit_code"):
        assert usage is None
    else:
        assert usage is not None
        assert key not in usage["executors"][0]
        assert usage["measured"] == "reported by the task"


@pytest.mark.parametrize(
    "metadata",
    [
        {"usage.v1.source": "gateway", "usage.v1.executor.1.method": "cgroup2"},
        {"usage.v1.source": "backend"},
        {"usage.v1.source": "backend", "usage.v1.executor.1.exit_code": 0},
    ],
)
def test_metadata_falls_back_to_markers(metadata: dict[str, Any]) -> None:
    """Without usable keys, markers are read."""
    logs = tesk_logs(marker(1), None)
    logs[0].metadata = metadata
    usage = measure(logs)
    assert usage is not None
    assert usage["via"] == "marker"


def test_checked_cpu_seconds() -> None:
    """The CPU time of checked executors only."""
    assert checked_cpu_seconds(None) is None
    usage = {
        "executors": [
            {"checked": True, "cpu_seconds": 1.0},
            {"checked": False, "cpu_seconds": 2.0},
            {"checked": True},
        ]
    }
    assert checked_cpu_seconds(usage) == 1.0


def test_record() -> None:
    """The record holds measured usage next to the estimate, which is unchanged.

    The tool is that of the first wrapped executor, not the collector.
    """
    doc = document()
    logs = tesk_logs(marker(1), marker(2))
    plain = usage_record(doc, logs, "https://tes.example.org", "COMPLETE", NOW)
    record = usage_record(
        doc, logs, "https://tes.example.org", "COMPLETE", NOW, plugins=[PLUGIN]
    )
    assert plain["measured"] is None
    assert record["measured"]["reported"] == 2
    assert record["measured_cpu_seconds"] == 200.5
    assert record["tool"]["repository"] == "biocontainers/bwa"
    assert plain["tool"]["repository"].endswith("usage-collector")
    unchanged = ("wall_seconds", "cpu_core_seconds", "footprint", "energy_kwh")
    assert {k: record[k] for k in unchanged} == {k: plain[k] for k in unchanged}


def test_record_from_served_logs() -> None:
    """Values come from the logs as served, positions from those as stored."""
    doc = document()
    served = tesk_logs(marker(1), marker(2))
    stored = [tes.TaskLog(logs=served[0].logs[1:3])]
    record = usage_record(
        doc,
        stored,
        "https://tes.example.org",
        "COMPLETE",
        NOW,
        served=served,
        plugins=[PLUGIN],
    )
    assert [e["log_index"] for e in record["measured"]["executors"]] == [0, 1]


@pytest.fixture
def collections() -> tuple[Collection[dict[str, Any]], Collection[dict[str, Any]]]:
    """Collections of tasks (with a wrapped task) and of records."""
    db: Any = mongomock.MongoClient()["db"]
    db["tasks"].insert_one({"worker_id": "W1", **document()})
    return db["tasks"], db["usage"]


def test_record_usage_keeps_measured_without_full_logs(
    collections: tuple[Collection[dict[str, Any]], Collection[dict[str, Any]]],
) -> None:
    """A record made without the view `FULL` keeps the earlier measured usage."""
    tasks, usage = collections
    response = SimpleNamespace(state="COMPLETE", logs=tesk_logs(marker(1), marker(2)))
    record_usage(tasks, usage, "W1", response, "https://tes", plugins=[PLUGIN])
    basic = SimpleNamespace(state="COMPLETE", logs=task_logs())
    record_usage(tasks, usage, "W1", basic, "https://tes", full=False, plugins=[PLUGIN])
    record = usage.find_one({"_id": "TASK01"})
    assert record is not None
    assert record["measured"]["reported"] == 2
    assert record["measured_cpu_seconds"] == 200.5
    # in the view `FULL`, a record without values replaces it
    record_usage(tasks, usage, "W1", basic, "https://tes", plugins=[PLUGIN])
    record = usage.find_one({"_id": "TASK01"})
    assert record is not None
    assert record["measured"] is None


def test_record_usage_without_earlier_record(
    collections: tuple[Collection[dict[str, Any]], Collection[dict[str, Any]]],
) -> None:
    """Without the view `FULL` and an earlier record, nothing is measured."""
    tasks, usage = collections
    basic = SimpleNamespace(state="COMPLETE", logs=task_logs())
    record_usage(tasks, usage, "W1", basic, "https://tes", full=False, plugins=[PLUGIN])
    record = usage.find_one({"_id": "TASK01"})
    assert record is not None
    assert record["measured"] is None


def test_record_usage_not_measured_without_full_logs(
    collections: tuple[Collection[dict[str, Any]], Collection[dict[str, Any]]],
) -> None:
    """Logs without the view `FULL` give no values, even with markers."""
    tasks, usage = collections
    basic = SimpleNamespace(state="COMPLETE", logs=tesk_logs(marker(1), marker(2)))
    record_usage(tasks, usage, "W1", basic, "https://tes", full=False, plugins=[PLUGIN])
    record = usage.find_one({"_id": "TASK01"})
    assert record is not None
    assert record["measured"] is None


def test_metadata_source_not_a_string() -> None:
    """A source that is no string (e.g., a list) is ignored."""
    logs = tesk_logs(None, None)
    logs[0].metadata = {"usage.v1.source": ["backend"]}
    assert measure(logs) is None


def test_deeply_nested_marker() -> None:
    """A marker nested beyond the parser's limit counts as not reported."""
    line = "TES-USAGE/1 " + "[" * 2000 + "]" * 2000
    with patch("pro_tes.accounting.measured.json.loads", side_effect=RecursionError):
        assert measure(tesk_logs(line, None)) is None


def test_record_usage_served(
    collections: tuple[Collection[dict[str, Any]], Collection[dict[str, Any]]],
) -> None:
    """The task as served gives the values; the stored task logs the positions."""
    tasks, usage = collections
    served = SimpleNamespace(state="COMPLETE", logs=tesk_logs(marker(1), marker(2)))
    stored = SimpleNamespace(
        state="COMPLETE", logs=[tes.TaskLog(logs=served.logs[0].logs[1:3])]
    )
    record_usage(
        tasks, usage, "W1", stored, "https://tes", served=served, plugins=[PLUGIN]
    )
    record = usage.find_one({"_id": "TASK01"})
    assert record is not None
    assert [e["log_index"] for e in record["measured"]["executors"]] == [0, 1]


def store(usage: Collection[dict[str, Any]], task_id: str, cpu: float | None) -> None:
    """Store the record of a task of alice, with or without measured usage.

    Args:
        usage: Database collection of the records.
        task_id: Identifier of the task.
        cpu: CPU time of its one wrapped executor, checked; no measured usage
            if `None`.
    """
    doc = document(wrapped(users=1))
    doc["task"]["id"] = task_id
    logs = tesk_logs(None if cpu is None else marker(1, cpu_seconds=cpu))
    usage.insert_one(
        usage_record(doc, logs, "https://tes", "COMPLETE", NOW, plugins=[PLUGIN])
    )


def test_totals() -> None:
    """Owners get the number of measured tasks and their checked CPU time."""
    usage: Any = mongomock.MongoClient()["db"]["usage"]
    store(usage, "T1", 10.0)
    store(usage, "T2", 20.0)
    store(usage, "T3", None)
    (total,) = own_usage_totals(usage, "alice")
    assert total["tasks"] == 3
    assert total["measured_tasks"] == 2
    assert total["measured_cpu_tasks"] == 2
    assert total["measured_cpu_seconds"] == 30.0


@pytest.mark.parametrize(("minimum", "withheld"), [(2, False), (3, True)])
def test_aggregate_totals_withheld(minimum: int, withheld: bool) -> None:
    """Admins' anonymous sums of measured CPU time follow the minimum count.

    The sum is withheld if fewer tasks than the minimum have checked CPU time,
    also if the totals cover enough tasks; the counts are given.
    """
    usage: Any = mongomock.MongoClient()["db"]["usage"]
    store(usage, "T1", 10.0)
    store(usage, "T2", 20.0)
    for task_id in ("T3", "T4"):
        store(usage, task_id, None)
    total = aggregate_totals(usage, min_tasks=minimum)
    assert not total["withheld"]
    assert total["measured_tasks"] == 2
    assert total["measured_cpu_seconds"] == (None if withheld else 30.0)
