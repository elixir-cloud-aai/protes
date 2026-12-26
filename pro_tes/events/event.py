"""Event that tells plugins that a task finished (`on_task_finished`).

The event is plain, read-only data without dependencies on proTES, so that
it can move to FOCA's plugin engine (cf. :py:mod:`foca.plugins`) and serve
other gateways too (e.g., a WES gateway, whose runs are its tasks).
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from foca.plugins import FrozenMapping

RESOURCE_FIELDS = ("cpu_cores", "ram_gb", "disk_gb", "preemptible")
"""Requested resources that events hold (`TaskFinished.resources`)."""


def _utc(value: datetime | None) -> datetime | None:
    """Get a time in UTC, with time zone.

    Args:
        value: Time, if any; without time zone, it is taken as UTC (e.g.,
            as read from MongoDB).

    Returns:
        The time in UTC, or `None`.
    """
    if value is None:
        return None
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def _freeze(value: Any) -> Any:
    """Get a read-only copy of JSON-like data.

    Args:
        value: Data: mappings, lists, tuples and scalars.

    Returns:
        The data, with mappings as :py:class:`foca.plugins.FrozenMapping`
        and lists as tuples, at every level.
    """
    if isinstance(value, Mapping):
        return FrozenMapping({str(key): _freeze(item) for key, item in value.items()})
    if isinstance(value, list | tuple):
        return tuple(_freeze(item) for item in value)
    return value


@dataclass(frozen=True, kw_only=True)
class TaskFinished:
    """A task finished at its backend, and its final state is stored.

    Holds what plugins need to learn from finished tasks (e.g., a job cache,
    right-sizing advice), and nothing else of the task: no inputs, outputs,
    commands, logs or tags (only the tool that the gateway derived from the
    task's images and tool identifier tags). Fields can't be set, and
    mappings and sequences are read-only copies, however the event is
    created.

    Attributes:
        task_id: Identifier of the task, as its owner knows it.
        user_id: Owner of the task (subject identifier), as the gateway
            stores it; `None` for tasks without owner (e.g., created by
            earlier versions).
        acting_for: User that the service client owning the task ran it for,
            if any; not an owner.
        backend: URL of the backend (e.g., TES instance) that ran the task.
        state: Final state at the backend (e.g., `COMPLETE`).
        start_time: Start of the first attempt at the backend whose start
            and end are known (UTC); `None` if there is none.
        end_time: End of the last such attempt (UTC); likewise.
        run_seconds: Run time at the backend: the sum of the times of its
            attempts whose start and end are known; `None` if none is.
        resources: Requested resources (keys of `RESOURCE_FIELDS`): CPU
            cores, RAM and disk (GB), each `None` if not requested or
            invalid, and whether preemptible machines were allowed.
        plugins: Identifiers of the plugins that ran when the task was
            created, sorted; empty if unknown.
        footprint: Allocation-based estimate of the energy and emissions of
            the task, as recorded by the gateway; `None` if none is.
        tool: The tool that the task ran, as in execution reports (`name`,
            `repository`, `version`, `package_version` and `identifiers`,
            e.g., a bio.tools or RRID IRI first, then the image repository):
            only of images in trusted namespaces, whose names can't name
            users; `None` if unknown or of another namespace.
    """

    task_id: str
    user_id: str | None
    acting_for: str | None
    backend: str
    state: str
    start_time: datetime | None
    end_time: datetime | None
    run_seconds: float | None
    resources: Mapping[str, Any]
    plugins: tuple[str, ...]
    footprint: Mapping[str, Any] | None
    tool: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        """Replace the data by normalized, read-only copies."""
        requested = {name: self.resources.get(name) for name in RESOURCE_FIELDS}
        requested["preemptible"] = requested["preemptible"] is True
        values = {
            "start_time": _utc(self.start_time),
            "end_time": _utc(self.end_time),
            "resources": _freeze(requested),
            "plugins": tuple(sorted(set(self.plugins))),
            "footprint": None if self.footprint is None else _freeze(self.footprint),
            "tool": _freeze(self.tool) if isinstance(self.tool, Mapping) else None,
        }
        for name, value in values.items():
            # as the class is frozen
            object.__setattr__(self, name, value)

    @classmethod
    def create(
        cls,
        *,
        task_id: str,
        user_id: str | None,
        acting_for: str | None,
        backend: str,
        state: str,
        start_time: datetime | None,
        end_time: datetime | None,
        run_seconds: float | None,
        resources: Mapping[str, Any],
        plugins: Iterable[str],
        footprint: Mapping[str, Any] | None,
        tool: Mapping[str, Any] | None = None,
    ) -> "TaskFinished":
        """Create an event, with read-only copies of the data.

        Args:
            task_id: Identifier of the task.
            user_id: Owner of the task, if any.
            acting_for: User that the owning service client ran it for.
            backend: URL of the backend.
            state: Final state at the backend.
            start_time: Start at the backend, if known; without time zone,
                taken as UTC.
            end_time: End at the backend, if known; likewise.
            run_seconds: Run time at the backend, if known.
            resources: Requested resources; keys other than those of
                `RESOURCE_FIELDS` are left out, missing ones are `None`
                (`preemptible`: `False`).
            plugins: Identifiers of the plugins that ran.
            footprint: Estimate of energy and emissions, if any.
            tool: The tool that the task ran, if known.

        Returns:
            The event.
        """
        return cls(
            task_id=task_id,
            user_id=user_id,
            acting_for=acting_for,
            backend=backend,
            state=state,
            start_time=start_time,
            end_time=end_time,
            run_seconds=run_seconds,
            resources=resources,
            plugins=tuple(plugins),
            footprint=footprint,
            tool=tool,
        )
