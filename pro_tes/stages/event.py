"""Finished stage of a task, and the answers of plugins to it.

Plain, read-only data without dependencies on proTES, as the event of
finished tasks (cf. :py:mod:`pro_tes.events.event`), so that it can move to
FOCA's plugin engine. Plugins don't import anything from here: they read
the attributes of the event and answer with plain data (cf.
:py:func:`parse_answer`).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
import re
from typing import Any

from pro_tes.events.event import _freeze

FIRST = "first"
"""Name of the first stage of every task."""

STAGE_NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
"""Form of the names of further stages."""

KEEP = "keep_executor_logs"
"""Key of an answer that finishes the task with fewer executor logs."""

NEXT = "next_stage"
"""Key of an answer that starts another stage."""


class InvalidAnswer(ValueError):
    """A plugin's answer to a finished stage is invalid."""


@dataclass(frozen=True, kw_only=True)
class StageFinished:
    """A stage of a task finished at its backend; nothing is stored yet.

    Each task has one remote task per stage: the first stage (`first`) is
    the task as the gateway forwarded it; a plugin may start further stages
    at the same backend (cf. :py:class:`NextStage`). Fields can't be set,
    and mappings and sequences are read-only copies.

    Attributes:
        task_id: Identifier of the task, as its owner knows it.
        user_id: Owner of the task (subject identifier), as stored.
        acting_for: User that the service client owning the task ran it
            for, if any; not an owner.
        backend: URL of the backend that ran the stage.
        stage: Name of the stage (`first` for the first one).
        number: Number of the stage, 0 for the first one.
        task: The task as its owner created it (without identifier, state
            and logs), e.g., to send it again in another stage.
        remote: The finished remote task, as the backend serves it: in the
            view `FULL` if `full`, else in the view of the polls (without
            standard output and error).
        full: Whether `remote` is in the view `FULL`.
        plugins: Identifiers of the plugins that ran when the task was
            created, sorted.
    """

    task_id: str
    user_id: str | None
    acting_for: str | None
    backend: str
    stage: str
    number: int
    task: Mapping[str, Any]
    remote: Mapping[str, Any]
    full: bool
    plugins: tuple[str, ...]

    def __post_init__(self) -> None:
        """Replace the data by read-only copies."""
        values = {
            "task": _freeze(self.task),
            "remote": _freeze(self.remote),
            "plugins": tuple(sorted(set(self.plugins))),
        }
        for name, value in values.items():
            # as the class is frozen
            object.__setattr__(self, name, value)


@dataclass(frozen=True)
class Finish:
    """Finish the task with this stage, as the backend reports it.

    Attributes:
        keep: Per task log of the remote task, the indexes of the executor
            logs that the owner sees, increasing; `None` to keep all.
    """

    keep: tuple[tuple[int, ...], ...] | None = None


@dataclass(frozen=True)
class NextStage:
    """Start another stage: send a new task to the same backend.

    Attributes:
        name: Name of the stage.
        task: The task to send (a TES task as JSON).
    """

    name: str
    task: dict[str, Any]


def _executor_logs(remote: Mapping[str, Any]) -> list[int]:
    """Count the executor logs of each task log of a remote task.

    Args:
        remote: Remote task as JSON.

    Returns:
        Number of executor logs per task log.
    """
    logs = remote.get("logs") or ()
    return [len(log.get("logs") or ()) for log in logs if isinstance(log, Mapping)]


def _thaw(value: Any) -> Any:
    """Get a plain, writable copy of JSON-like data.

    Args:
        value: Data: mappings, sequences and scalars.

    Returns:
        The data, with dictionaries and lists at every level.
    """
    if isinstance(value, Mapping):
        return {str(key): _thaw(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, str | bytes):
        return [_thaw(item) for item in value]
    return value


def _keep(value: Any, counts: list[int]) -> Finish:
    """Check the executor logs that an answer keeps.

    Args:
        value: Value of `keep_executor_logs`.
        counts: Number of executor logs per task log of the remote task.

    Returns:
        The answer.

    Raises:
        InvalidAnswer: It isn't one sequence of increasing indexes of
            executor logs per task log.
    """
    if isinstance(value, str | bytes | Mapping) or not isinstance(value, Sequence):
        raise InvalidAnswer(f"{KEEP} must be a list per task log")
    if len(value) != len(counts):
        raise InvalidAnswer(f"{KEEP} must have {len(counts)} entries")
    keep: list[tuple[int, ...]] = []
    for indexes, count in zip(value, counts, strict=True):
        if isinstance(indexes, str | bytes | Mapping) or not isinstance(
            indexes, Sequence
        ):
            raise InvalidAnswer(f"{KEEP} must hold lists of indexes")
        checked = tuple(indexes)
        if not all(
            isinstance(index, int) and not isinstance(index, bool) for index in checked
        ):
            raise InvalidAnswer(f"{KEEP} must hold integers")
        if any(index < 0 or index >= count for index in checked) or any(
            later <= earlier for earlier, later in pairwise(checked)
        ):
            raise InvalidAnswer(f"{KEEP} must hold increasing indexes of executor logs")
        keep.append(checked)
    return Finish(keep=tuple(keep))


def parse_answer(answer: Any, remote: Mapping[str, Any]) -> Finish | NextStage:
    """Check a plugin's answer to a finished stage.

    Answers:

    - `None`: finish the task with this stage, as the backend reports it;
    - `{"keep_executor_logs": [[0, 2], ...]}`: finish it, and show the owner
      only these executor logs, per task log (e.g., without executors that
      the plugin added); nothing else of the logs can be changed;
    - `{"next_stage": {"name": "<name>", "task": {...}}}`: start another
      stage, with this task, at the same backend.

    Args:
        answer: The answer.
        remote: The finished remote task (cf. :py:class:`StageFinished`).

    Returns:
        The answer, checked.

    Raises:
        InvalidAnswer: The answer has another form.
    """
    if answer is None:
        return Finish()
    if not isinstance(answer, Mapping) or len(answer) != 1:
        raise InvalidAnswer(f"answer must be None, or have one key: {KEEP} or {NEXT}")
    if KEEP in answer:
        return _keep(answer[KEEP], _executor_logs(remote))
    stage = answer.get(NEXT)
    if not isinstance(stage, Mapping) or set(stage) != {"name", "task"}:
        raise InvalidAnswer(f"answer must be None, or have one key: {KEEP} or {NEXT}")
    name, task = stage["name"], stage["task"]
    if not isinstance(name, str) or not STAGE_NAME.fullmatch(name) or name == FIRST:
        raise InvalidAnswer(f"stage name must match {STAGE_NAME.pattern}, not {FIRST}")
    if not isinstance(task, Mapping):
        raise InvalidAnswer("task of the next stage must be an object")
    return NextStage(name=name, task=_thaw(task))
