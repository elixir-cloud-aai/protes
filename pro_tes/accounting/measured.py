"""Measured usage of tasks, as the tasks or their TES instances report it.

TES says what a task requested (`resources`), not what it used. Where a
task reports what it used, the usage record holds it next to the
allocation-based estimate (`measured`), never instead of it. The contract
is `usage.v1` of the design note "Measured usage of TES tasks" of ELIXIR
On-Cloud, with two carriers of the same fields:

- keys `usage.v1.*` in `TaskLog.metadata`, for TES instances that measure
  executors themselves (none does yet): per executor
  `usage.v1.executor.<i>.<field>`, with `usage.v1.source` (`backend` or
  `task`); preferred where present;
- marker lines `TES-USAGE/1 {...}` at the end of the output of executors,
  written by the collector of the gateway plugin `tes.metrics.usage` of
  foca-plugins, which wraps each executor's command (opt-in, in a preset).

Markers are read only from tasks that opted in: the stored task matches the
plugin's wrapped-task predicate (:py:func:`wrapped_task`, the same rule as
the plugin's, with the `image` and `volume` of the plugin's settings in
`plugins.available`), its provenance has a successful call of the plugin
whose annotations, where present, agree, and the task finished in its first
stage. So a task that didn't opt in can't inject values by printing a
marker. proTES needs the settings only, not the plugin's package.

Values come from inside a container that the user controls: they are
reported, not verified, and may be forged within the plausibility checks
(times against the executor's span in the logs of the TES instance, CPU
time against the requested cores). They are advice for the owner, never
input to billing, quotas or comparisons between users.

Only the last task log (the final attempt) is read, and only the last
:py:data:`TAIL_BYTES` bytes of each `stdout` and `stderr`; errors are
logged without content of the logs.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
import json
import logging
import math
import re
from typing import Annotated, Any, Literal, TypeGuard

from foca import get_config
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

logger = logging.getLogger(__name__)

# Name of the contract, and the prefix of its keys in `TaskLog.metadata`
CONTRACT = "usage.v1"
METADATA_PREFIX = f"{CONTRACT}."

# Prefix of marker lines, and their maximum size in bytes (with the prefix)
MARKER_PREFIX = "TES-USAGE/1 "
MAX_MARKER_BYTES = 4096

# Bytes at the end of each `stdout` and `stderr` that are searched
TAIL_BYTES = 64 * 1024

# Slack of the plausibility checks: seconds added to the span of an
# executor, and the factor of the CPU time that its requested cores allow
SLACK_SECONDS = 5.0
CPU_FACTOR = 1.1

# Largest number accepted in values (exact in I-JSON and in MongoDB)
MAX_VALUE = 2**53 - 1

# Plugin of foca-plugins whose markers are read by default, and the default
# of its setting `volume`
DEFAULT_PLUGIN = "tes.metrics.usage"
DEFAULT_VOLUME = "/vol/usage"

# Name of the collector, in its image and in the volume (`<volume>/bin/`)
COLLECTOR = "tes-usage"

# Field of the usage records with the measured usage, and of the copy of
# its checked CPU time, for totals
FIELD = "measured"
CPU_FIELD = "measured_cpu_seconds"

# Labels of the measured values, by source
LABELS = {"task": "reported by the task", "backend": "measured by the backend"}

# Fields of executors, by type (`usage.v1`)
INTEGER_FIELDS = (
    "memory_peak_bytes",
    "max_rss_bytes",
    "io_read_bytes",
    "io_write_bytes",
    "oom_kills",
    "memory_limit_bytes",
)
NUMBER_FIELDS = (
    "wall_seconds",
    "cpu_seconds",
    "cpu_user_seconds",
    "cpu_system_seconds",
    "cpu_limit_cores",
)
CPU_FIELDS = ("cpu_seconds", "cpu_user_seconds", "cpu_system_seconds")
METHODS = ("cgroup2", "rusage")
MAX_EXIT_CODE = 255
# Option of the collector's `run` for executors without a marker of their own
NO_MARKER = "--no-marker"

# Totals over executors: sums and maxima
SUMS = ("cpu_seconds", "io_read_bytes", "io_write_bytes", "oom_kills")
MAXIMA = ("memory_peak_bytes", "max_rss_bytes")

# Values of metadata: integers and decimals as `usage.v1` writes them
_INTEGER = re.compile(r"(0|[1-9][0-9]{0,15})")
_DECIMAL = re.compile(r"(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?")

PluginId = Annotated[str, StringConstraints(min_length=1, max_length=255)]
_Integer = Annotated[int, Field(ge=0, le=MAX_VALUE)]
_Number = Annotated[float, Field(ge=0, le=MAX_VALUE, allow_inf_nan=False)]


class Measured(BaseModel):
    """Measured usage of tasks (`custom.accounting.measured`).

    Unknown keys are errors, as in the rest of the custom configuration.

    Args:
        marker_plugins: Plugins whose marker lines are read, by identifier;
            the `image` and `volume` of each come from its settings in
            `plugins.available` (plugins not listed there are skipped). Empty:
            no markers are read (keys in task logs still are).

    Attributes:
        marker_plugins: Plugins whose marker lines are read.
    """

    model_config = ConfigDict(extra="forbid")

    marker_plugins: list[PluginId] = [DEFAULT_PLUGIN]


@dataclass(frozen=True)
class MarkerPlugin:
    """Settings of a plugin whose markers are read.

    Attributes:
        plugin_id: Identifier of the plugin.
        image: Image of its setup and summary executors.
        volume: Path of its reserved volume.
    """

    plugin_id: str
    image: str
    volume: str


@dataclass(frozen=True)
class Positions:
    """Positions of the executors in a wrapped task.

    Attributes:
        setup_index: Position of the setup executor (always 0).
        wrapped: Positions of the wrapped executors, increasing.
        summary_index: Position of the summary executor, or `None`.
    """

    setup_index: int
    wrapped: tuple[int, ...]
    summary_index: int | None


class _Marker(BaseModel):
    """A marker line's JSON object (`usage.v1`); unknown members are ignored."""

    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)

    # a strict integer: `Literal[1]` would accept `true` and `1.0`
    v: Annotated[int, Field(ge=1, le=1)]
    kind: Literal["setup", "executor", "summary"]
    collector: (
        Annotated[str, StringConstraints(pattern=r"^[0-9A-Za-z.+_-]{1,64}$")] | None
    ) = None
    executor: Annotated[int, Field(ge=0, le=MAX_VALUE)] | None = None
    method: Literal["cgroup2", "rusage"] | None = None
    exit_code: Annotated[int, Field(ge=0, le=MAX_EXIT_CODE)] | None = None
    wall_seconds: _Number | None = None
    cpu_seconds: _Number | None = None
    cpu_user_seconds: _Number | None = None
    cpu_system_seconds: _Number | None = None
    cpu_limit_cores: _Number | None = None
    memory_peak_bytes: _Integer | None = None
    max_rss_bytes: _Integer | None = None
    io_read_bytes: _Integer | None = None
    io_write_bytes: _Integer | None = None
    oom_kills: _Integer | None = None
    memory_limit_bytes: _Integer | None = None

    @model_validator(mode="after")
    def _required(self) -> "_Marker":
        """Require the members of executor and summary markers.

        Returns:
            The marker.

        Raises:
            ValueError: An executor or summary marker lacks `executor`,
                `method` or `exit_code`.
        """
        if self.kind != "setup" and (
            self.executor is None or self.method is None or self.exit_code is None
        ):
            raise ValueError("executor, method and exit_code are required")
        return self

    def values(self) -> dict[str, Any]:
        """Get the fields of the executor (`usage.v1`) that the marker holds.

        Returns:
            `method`, `exit_code` and the other fields that are set.
        """
        fields = ("method", "exit_code", *NUMBER_FIELDS, *INTEGER_FIELDS)
        return {
            field: getattr(self, field)
            for field in fields
            if getattr(self, field) is not None
        }


def _sequence(value: Any) -> TypeGuard[Sequence[Any]]:
    """Tell whether a value is a JSON array (a sequence, not a string).

    Args:
        value: Value.

    Returns:
        Whether it is a sequence other than a string or bytes.
    """
    return isinstance(value, Sequence) and not isinstance(value, str | bytes)


def _command(executor: Any) -> list[Any]:
    """Get the command of an executor.

    Args:
        executor: Executor, as stored (any value).

    Returns:
        Its `command`; empty if it is no object or the command no list.
    """
    if not isinstance(executor, Mapping):
        return []
    command = executor.get("command")
    return list(command) if _sequence(command) else []


def wrapped_task(task: Mapping[str, Any], image: str, volume: str) -> Positions | None:
    """Apply the wrapped-task predicate of `tes.metrics.usage`.

    The same rule as the plugin's (`wrapped` in its module `task`): it
    holds if the task lists the volume exactly once, `executors[0]` has the
    image and its command starts with `tes-usage install`, the last executor
    either is a summary executor (the image, `tes-usage summary`) or isn't,
    at least one executor sits between them, and the command of every
    executor *i* between them starts with `<volume>/bin/tes-usage run
    --executor <i> --out`.

    Args:
        task: The task, as stored (`task` of its document).
        image: Image of the setup and summary executors.
        volume: Path of the reserved volume.

    Returns:
        The positions of the executors; `None` if the predicate fails.
    """
    executors = task.get("executors")
    volumes = task.get("volumes")
    if not _sequence(executors) or not _sequence(volumes):
        return None
    if len(executors) < 2 or list(volumes).count(volume) != 1:
        return None

    def added(executor: Any, subcommand: str) -> bool:
        return (
            isinstance(executor, Mapping)
            and executor.get("image") == image
            and _command(executor)[:2] == [COLLECTOR, subcommand]
        )

    if not added(executors[0], "install"):
        return None
    last = len(executors) - 1
    summary_index = last if added(executors[last], "summary") else None
    end = last if summary_index is not None else last + 1
    indexes = tuple(range(1, end))
    prefix = [f"{volume}/bin/{COLLECTOR}", "run", "--executor"]
    if not indexes or any(
        _command(executors[i])[:5] != [*prefix, str(i), "--out"] for i in indexes
    ):
        return None
    return Positions(setup_index=0, wrapped=indexes, summary_index=summary_index)


def marker_plugins(plugin_ids: Iterable[str]) -> tuple[MarkerPlugin, ...]:
    """Get the settings of the plugins whose markers are read.

    From `plugins.available.<id>.config` of the configuration of the app:
    `image` (required) and `volume` (by default `/vol/usage`), as the
    plugin validates them when it loads.

    Args:
        plugin_ids: Identifiers of the plugins (cf.
            `custom.accounting.measured.marker_plugins`).

    Returns:
        The settings of those listed in `plugins.available` with an image,
        in the order of `plugin_ids`.
    """
    plugins = get_config().plugins
    if plugins is None:
        return ()
    found = []
    for plugin_id in plugin_ids:
        entry = plugins.available.get(plugin_id)
        settings = entry.config if entry is not None else {}
        image = settings.get("image")
        volume = settings.get("volume", DEFAULT_VOLUME)
        if isinstance(image, str) and image and isinstance(volume, str):
            found.append(MarkerPlugin(plugin_id, image, volume))
    return tuple(found)


def tool_index(task: Mapping[str, Any], plugins: Iterable[MarkerPlugin]) -> int:
    """Get the position of the executor whose image names the tool of a task.

    Args:
        task: The task, as stored (`task` of its document).
        plugins: Settings of the plugins whose markers are read.

    Returns:
        The first wrapped executor of a task that matches the predicate of
        one of the plugins (cf. :py:func:`wrapped_task`), as the setup
        executor runs the collector; else 0.
    """
    for plugin in plugins:
        positions = wrapped_task(task, plugin.image, plugin.volume)
        if positions is not None:
            return positions.wrapped[0]
    return 0


def _agree(annotations: Mapping[str, Any], positions: Positions) -> bool:
    """Check the plugin's annotations against the predicate's positions.

    Args:
        annotations: Annotations of the plugin's call (`setup_index`,
            `summary_index`, `wrapped_count`, and `wrapped` only up to 16
            wrapped executors); missing ones are not checked.
        positions: Positions from the predicate.

    Returns:
        Whether every annotation that is present agrees.
    """
    expected = {
        "setup_index": positions.setup_index,
        "summary_index": positions.summary_index,
        "wrapped_count": len(positions.wrapped),
        "wrapped": list(positions.wrapped),
    }
    return all(
        annotations[key] == value and type(annotations[key]) is type(value)
        for key, value in expected.items()
        if key in annotations
    )


def opted_in(
    document: Mapping[str, Any], plugins: Iterable[MarkerPlugin]
) -> Positions | None:
    """Check whether the markers of a task are read.

    Args:
        document: Stored task, with `task` (executors, volumes) and its
            provenance (`provenance.executions`).
        plugins: Settings of the plugins whose markers are read.

    Returns:
        The positions of the executors if, for one of the plugins, the task
        matches the predicate (cf. :py:func:`wrapped_task`), its provenance
        has a call of the plugin in the request phase with outcome `ok`, and
        the annotations of the last such call, where present, agree with
        the positions (a record cut to size has none); else `None`.
    """
    task = document.get("task")
    provenance = document.get("provenance")
    if not isinstance(task, Mapping) or not isinstance(provenance, Mapping):
        return None
    executions = provenance.get("executions")
    calls: Sequence[Any] = executions if _sequence(executions) else []
    for plugin in plugins:
        positions = wrapped_task(task, plugin.image, plugin.volume)
        if positions is None:
            continue
        ok = [
            call
            for call in calls
            if isinstance(call, Mapping)
            and call.get("plugin_id") == plugin.plugin_id
            and call.get("phase") == "request"
            and call.get("outcome") == "ok"
        ]
        if not ok:
            continue
        annotations = ok[-1].get("annotations")
        if isinstance(annotations, Mapping) and not _agree(annotations, positions):
            continue
        return positions
    return None


def _tail(value: Any) -> str:
    """Get the end of an output field that is searched.

    Args:
        value: `stdout` or `stderr` of an executor log (any value).

    Returns:
        Its last :py:data:`TAIL_BYTES` bytes (a character cut in two is
        dropped); empty if it is no string.
    """
    if not isinstance(value, str):
        return ""
    tail = value[-TAIL_BYTES:].encode("utf-8", "replace")[-TAIL_BYTES:]
    return tail.decode("utf-8", "ignore")


def _block(value: Any) -> list[str]:
    """Get the trailing marker block of an output field.

    Args:
        value: `stdout` or `stderr` of an executor log.

    Returns:
        The consecutive lines that start with the marker prefix at the end
        of the field, after trailing empty lines are dropped, in order.
    """
    lines = [line.removesuffix("\r") for line in _tail(value).split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    block: list[str] = []
    while lines and lines[-1].startswith(MARKER_PREFIX):
        block.insert(0, lines.pop())
    return block


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build a JSON object, refusing duplicate members.

    Args:
        pairs: Members, in order.

    Returns:
        The object.

    Raises:
        ValueError: A member is duplicated.
    """
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate member")
    return obj


def _constant(name: str) -> None:
    """Refuse the JSON constants that aren't JSON (`NaN`, `Infinity`).

    Args:
        name: The constant.

    Raises:
        ValueError: Always.
    """
    raise ValueError(f"invalid constant {name}")


def _marker(line: str) -> _Marker | None:
    """Parse a marker line.

    Args:
        line: The line, with the prefix.

    Returns:
        The marker; `None` if the line is too long or invalid.
    """
    if len(line.encode("utf-8", "replace")) > MAX_MARKER_BYTES:
        return None
    try:
        data = json.loads(
            line.removeprefix(MARKER_PREFIX),
            object_pairs_hook=_unique,
            parse_constant=_constant,
        )
        return _Marker.model_validate(data)
    except (ValueError, RecursionError, ValidationError):
        # without the line, which the task wrote
        logger.debug("Invalid usage marker ignored")
        return None


def _no_marker(executor: Any) -> bool:
    """Check whether a wrapped executor writes no marker of its own.

    The plugin wraps executors with `stderr` set with `--no-marker`: a
    marker in their output was written by the user, so only the summary
    counts for them; the same holds for executors with `stderr` set that
    a client wrapped without the option (the plugin keeps wrapped tasks).

    Args:
        executor: The stored executor (any value).

    Returns:
        Whether its collector runs with `--no-marker`, or it has `stderr`.
    """
    if isinstance(executor, Mapping) and executor.get("stderr"):
        return True
    options = _command(executor)
    if "--" in options:
        options = options[: options.index("--")]
    return NO_MARKER in options


def _executor_marker(log: Any, index: int) -> _Marker | None:
    """Get the executor marker of a wrapped executor from its log.

    Args:
        log: Executor log (`tes.ExecutorLog`).
        index: Position of the executor.

    Returns:
        The `executor` marker with this index that is the last line of the
        log's `stderr`, or else of its `stdout`; `None` if there is none.
    """
    for field in ("stderr", "stdout"):
        block = _block(getattr(log, field, None))
        marker = _marker(block[-1]) if block else None
        if (
            marker is not None
            and marker.kind == "executor"
            and marker.executor == index
        ):
            return marker
    return None


def _summary_markers(log: Any) -> dict[int, _Marker]:
    """Get the summary markers from the log of the summary executor.

    Args:
        log: Executor log of the summary executor (`tes.ExecutorLog`).

    Returns:
        The `summary` markers of the trailing block of its `stderr`, or else
        of its `stdout`, by executor (the last one of each).
    """
    for field in ("stderr", "stdout"):
        markers = {}
        for line in _block(getattr(log, field, None)):
            marker = _marker(line)
            if (
                marker is not None
                and marker.kind == "summary"
                and marker.executor is not None
            ):
                markers[marker.executor] = marker
        if markers:
            return markers
    return {}


def _utc(value: Any) -> datetime | None:
    """Get a time of a log, in UTC.

    Args:
        value: The time, as parsed by py-tes.

    Returns:
        The time, in UTC if it has no time zone; `None` if it is no time.
    """
    if not isinstance(value, datetime):
        return None
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def _span(executor_log: Any, task_log: Any, now: datetime) -> float | None:
    """Get the seconds that an executor may have run, from the backend's logs.

    Args:
        executor_log: Executor log (`tes.ExecutorLog`).
        task_log: Task log of the attempt (`tes.TaskLog`).
        now: Time of recording, in UTC.

    Returns:
        From the start of the executor (else of the attempt) to its end
        (else the end of the attempt, else `now`), as TESK logs no end of
        failed executors; `None` if no start is known or the end is before
        it.
    """
    start = _utc(getattr(executor_log, "start_time", None)) or _utc(
        getattr(task_log, "start_time", None)
    )
    end = (
        _utc(getattr(executor_log, "end_time", None))
        or _utc(getattr(task_log, "end_time", None))
        or now
    )
    if start is None or end < start:
        return None
    return (end - start).total_seconds()


def _cores(task: Mapping[str, Any]) -> float | None:
    """Get the requested CPU cores of a task.

    Args:
        task: The task, as stored.

    Returns:
        `resources.cpu_cores` if it is a finite number above 0; else `None`.
    """
    resources = task.get("resources")
    cores = resources.get("cpu_cores") if isinstance(resources, Mapping) else None
    if isinstance(cores, bool) or not isinstance(cores, int | float):
        return None
    return float(cores) if math.isfinite(cores) and cores > 0 else None


def _checked(
    values: dict[str, Any], span: float | None, cores: float | None
) -> tuple[dict[str, Any], bool]:
    """Apply the plausibility checks to the values of an executor.

    Args:
        values: Fields of the executor (`usage.v1`).
        span: Seconds that the executor may have run (cf. :py:func:`_span`).
        cores: Requested CPU cores of the task.

    Returns:
        The values without those that fail a check (`wall_seconds` above
        the span plus :py:data:`SLACK_SECONDS`; CPU times above that times
        the cores times :py:data:`CPU_FACTOR`), and whether both checks
        could be made (span and cores known).
    """
    kept = dict(values)
    if span is not None:
        if kept.get("wall_seconds", 0) > span + SLACK_SECONDS:
            kept.pop("wall_seconds")
        if cores is not None:
            limit = (span + SLACK_SECONDS) * cores * CPU_FACTOR
            for field in CPU_FIELDS:
                if kept.get(field, 0) > limit:
                    kept.pop(field)
    return kept, span is not None and cores is not None


def _metadata_value(field: str, value: Any) -> Any:
    """Parse a value of a key of `TaskLog.metadata`.

    Args:
        field: Field of the executor (`usage.v1`).
        value: The value, a string.

    Returns:
        The value, as its type; `None` if it is invalid or the field
        unknown.
    """
    if not isinstance(value, str):
        return None
    if field == "method":
        return value if value in METHODS else None
    if field == "exit_code":
        code = int(value) if _INTEGER.fullmatch(value) else None
        return code if code is not None and code <= MAX_EXIT_CODE else None
    if field in INTEGER_FIELDS and _INTEGER.fullmatch(value):
        number = int(value)
        return number if number <= MAX_VALUE else None
    if field in NUMBER_FIELDS and _DECIMAL.fullmatch(value):
        decimal = float(value)
        return decimal if decimal <= MAX_VALUE else None
    return None


def _from_metadata(
    metadata: Mapping[str, Any], count: int
) -> tuple[str, dict[int, dict[str, Any]]] | None:
    """Read the keys of `usage.v1` from the metadata of a task log.

    Args:
        metadata: `TaskLog.metadata`.
        count: Number of executor logs of the task log.

    Returns:
        The source (`usage.v1.source`), and per executor with a valid
        `method` and `exit_code` its valid fields; `None` without a valid
        source or without such executors.
    """
    source = metadata.get(f"{METADATA_PREFIX}source")
    if not isinstance(source, str) or source not in LABELS:
        return None
    fields = ("method", "exit_code", *NUMBER_FIELDS, *INTEGER_FIELDS)
    executors: dict[int, dict[str, Any]] = {}
    for index in range(count):
        prefix = f"{METADATA_PREFIX}executor.{index}."
        values = {
            field: _metadata_value(field, metadata.get(prefix + field))
            for field in fields
        }
        values = {key: value for key, value in values.items() if value is not None}
        if "method" in values and "exit_code" in values:
            executors[index] = values
    return (source, executors) if executors else None


def _log_index(task_log: Any, shown: Any, index: int) -> int | None:
    """Get the position of an executor's log as the owner sees it.

    Args:
        task_log: Task log as served by the backend (`tes.TaskLog`).
        shown: The same task log as stored, after a stage plugin may have
            hidden executor logs, if known.
        index: Position of the executor log in `task_log`.

    Returns:
        Its position in `shown` (the same object); `index` if `shown` is
        unknown; `None` if it was hidden.
    """
    if shown is None:
        return index
    executor_log = task_log.logs[index]
    for position, log in enumerate(getattr(shown, "logs", None) or []):
        if log is executor_log:
            return position
    return None


def _total(values: list[Any], maximum: bool = False) -> Any:
    """Total values of executors.

    Args:
        values: Values of the executors that reported them.
        maximum: Whether to take the maximum rather than the sum.

    Returns:
        The total; `None` without values or if it is beyond
        :py:data:`MAX_VALUE`.
    """
    if not values:
        return None
    total = max(values) if maximum else sum(values)
    return total if total <= MAX_VALUE else None


def measured_usage(
    document: Mapping[str, Any],
    logs: Sequence[Any],
    shown: Sequence[Any] | None,
    plugins: Iterable[MarkerPlugin],
    now: datetime,
) -> dict[str, Any] | None:
    """Get the measured usage of a finished task.

    Cf. the module's description. Only tasks that finished in their first
    stage are read; then the last task log: its keys of `usage.v1` in
    `metadata`, or else, for tasks that opted in (cf. :py:func:`opted_in`),
    for each wrapped executor its executor marker, or else its summary
    marker.

    Args:
        document: Stored task, with `task` (executors, volumes, resources),
            its provenance (`provenance.executions`) and its stage
            (`stages.number`).
        logs: Task logs of the final stage, as served by the backend
            (`tes.TaskLog`), before a stage plugin hid executor logs.
        shown: The same task logs as stored, if known (cf.
            :py:func:`_log_index`).
        plugins: Settings of the plugins whose markers are read.
        now: Time of recording, in UTC.

    Returns:
        The label (`measured`), the source (`source`: `task` or `backend`),
        the carrier (`via`: `marker` or `metadata`), `contract`, the version
        of the collector (`collector`), the position of the task log
        (`attempt`), the number of executors expected (`expected`) and of
        those with values (`reported`, `complete`), per executor its
        position (`executor`), the position of its log as stored
        (`log_index`), whether its values were checked (`checked`) and its
        fields, and totals over the executors (sums of CPU time, I/O and OOM
        kills; maxima of peak memory and RSS; each `None` if no executor
        reported it); `None` if no executor has values.
    """
    stages = document.get("stages")
    number = stages.get("number", 0) if isinstance(stages, Mapping) else 0
    task = document.get("task")
    if number != 0 or not logs or not isinstance(task, Mapping):
        return None
    attempt = len(logs) - 1
    task_log = logs[-1]
    shown_log = shown[-1] if shown is not None and len(shown) == len(logs) else None
    executor_logs = list(getattr(task_log, "logs", None) or [])
    cores = _cores(task)
    collector = None
    found: dict[int, dict[str, Any]] = {}
    metadata = getattr(task_log, "metadata", None)
    read = (
        _from_metadata(metadata, len(executor_logs))
        if isinstance(metadata, Mapping)
        else None
    )
    if read is not None:
        source, found = read
        via, expected = "metadata", len(executor_logs)
    else:
        positions = opted_in(document, plugins)
        if positions is None:
            return None
        source, via, expected = "task", "marker", len(positions.wrapped)
        summary = (
            _summary_markers(executor_logs[positions.summary_index])
            if positions.summary_index is not None
            and positions.summary_index < len(executor_logs)
            else {}
        )
        # a list, with an executor at each wrapped position (the predicate)
        stored: Any = task.get("executors")
        for index in positions.wrapped:
            marker = (
                _executor_marker(executor_logs[index], index)
                if index < len(executor_logs) and not _no_marker(stored[index])
                else None
            ) or summary.get(index)
            if marker is not None:
                found[index] = marker.values()
                collector = marker.collector or collector
    executors = []
    # each executor with values has a log: markers come from it or from the
    # summary executor's log, which comes after it
    for index, values in sorted(found.items()):
        span = _span(executor_logs[index], task_log, now)
        kept, checked = _checked(values, span, cores)
        executors.append(
            {
                "executor": index,
                "log_index": _log_index(task_log, shown_log, index),
                "checked": checked,
                **kept,
            }
        )
    if not executors:
        return None
    measured: dict[str, Any] = {
        "measured": LABELS[source],
        "source": source,
        "via": via,
        "contract": CONTRACT,
        "collector": collector,
        "attempt": attempt,
        "expected": expected,
        "reported": len(executors),
        "complete": len(executors) == expected,
        "executors": executors,
    }
    for field in SUMS:
        measured[field] = _total([e[field] for e in executors if field in e])
    for field in MAXIMA:
        measured[field] = _total(
            [e[field] for e in executors if field in e], maximum=True
        )
    return measured


def checked_cpu_seconds(measured: Mapping[str, Any] | None) -> float | None:
    """Get the CPU time of the executors whose values were checked.

    For the totals of `GET /usage` (cf. :py:data:`CPU_FIELD`).

    Args:
        measured: Measured usage of a task (cf. :py:func:`measured_usage`).

    Returns:
        The sum of `cpu_seconds` of the checked executors; `None` if none
        has one.
    """
    if measured is None:
        return None
    return _total(
        [
            executor["cpu_seconds"]
            for executor in measured["executors"]
            if executor["checked"] and "cpu_seconds" in executor
        ]
    )
