"""The history of a task's finished earlier stages (`stages.history`).

Kept apart from :py:mod:`pro_tes.stages.source`, so that the source of the
events of finished tasks (:py:mod:`pro_tes.events.source`), which that
module imports, can add the earlier stages to its events too.
"""

from datetime import datetime
from types import SimpleNamespace
from typing import Any

from pymongo.collection import Collection

from pro_tes.stages.event import FIRST

HISTORY_FIELD = "stages.history"
"""Field of stored tasks with their finished earlier stages."""


def stored_time(value: Any) -> Any:
    """Get a time of a task log as it is stored (ISO 8601).

    Args:
        value: Time, as py-tes serves it.

    Returns:
        The time as text, or `None`.
    """
    if value is None:
        return None
    isoformat = getattr(value, "isoformat", None)
    return isoformat() if callable(isoformat) else str(value)


def parsed_time(value: Any) -> datetime | None:
    """Parse a time of a task log as it is stored (cf. :py:func:`stored_time`).

    Args:
        value: Time, as text.

    Returns:
        The time, or `None` if there is none or it is invalid.
    """
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _stored_size(size: Any) -> Any:
    """Get the size of an output as it can be stored.

    Args:
        size: Size, as reported by the backend.

    Returns:
        The size; `None` if it is beyond the integers of MongoDB (64 bits).
    """
    return None if isinstance(size, int) and abs(size) >= 2**63 else size


def history_entry(
    stages: dict[str, Any], remote_id: str, response: Any
) -> dict[str, Any]:
    """Get the record of a finished stage, as it is kept in the history.

    Args:
        stages: Stored stages of the task (`stages`).
        remote_id: Identifier of the remote task of the stage.
        response: The finished remote task.

    Returns:
        Name, number, remote identifier, final state, and per task log its
        start and end and the sizes of its outputs.
    """
    return {
        "name": stages.get("name", FIRST),
        "number": stages.get("number", 0),
        "remote_task_id": remote_id,
        "state": str(response.state),
        "logs": [
            {
                "start_time": stored_time(getattr(log, "start_time", None)),
                "end_time": stored_time(getattr(log, "end_time", None)),
                "outputs": [
                    {"size_bytes": _stored_size(getattr(output, "size_bytes", None))}
                    for output in getattr(log, "outputs", None) or []
                ],
            }
            for log in response.logs or []
        ],
    }


def stored_logs(logs: Any) -> list[SimpleNamespace]:
    """Get the task logs of a stored task, or of a stage of the history.

    With what usage records and events need: their times, those of their
    executor logs, and the sizes of their outputs.

    Args:
        logs: Task logs, as stored.

    Returns:
        The logs, with attributes as those of py-tes.
    """
    return [
        SimpleNamespace(
            start_time=parsed_time(log.get("start_time")),
            end_time=parsed_time(log.get("end_time")),
            logs=[
                SimpleNamespace(
                    start_time=parsed_time(item.get("start_time")),
                    end_time=parsed_time(item.get("end_time")),
                )
                for item in log.get("logs") or []
            ],
            outputs=[
                SimpleNamespace(size_bytes=output.get("size_bytes"))
                for output in log.get("outputs") or []
            ],
        )
        for log in logs or []
    ]


def with_earlier_stages(
    collection: Collection[dict[str, Any]], worker_id: str, response: Any
) -> Any:
    """Add the task logs of a task's earlier stages to its final view.

    So that its usage record (cf. :py:func:`pro_tes.accounting.record_usage`)
    and the event that it finished (cf. :py:mod:`pro_tes.events.source`) sum
    all stages.

    Args:
        collection: Database collection of the tasks.
        worker_id: Worker identifier of the task.
        response: The finished task of the last stage.

    Returns:
        `response`, or an object with its state and the task logs of all
        stages if the task had earlier ones.
    """
    document = collection.find_one(
        {"worker_id": worker_id}, projection={"_id": False, HISTORY_FIELD: True}
    )
    history = ((document or {}).get("stages") or {}).get("history") or []
    if not history:
        return response
    earlier = [log for stage in history for log in stored_logs(stage.get("logs"))]
    return SimpleNamespace(
        state=response.state, logs=[*earlier, *(response.logs or [])]
    )
