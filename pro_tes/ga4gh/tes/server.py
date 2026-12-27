"""Controllers for GA4GH TES API endpoints."""

from datetime import UTC, datetime
import logging
import re
from typing import Any

from connexion import request
from flask.wrappers import Response
from foca import get_collection, get_custom_config
from foca.plugins import GatewayError
from foca.plugins.adapter import (
    current_principal,
    inbound_from_request,
    problem,
    request_id,
)
from foca.security.access_control import get_current_roles
from foca.security.access_control.constants import ADMIN_ROLE
from foca.utils.logging import log_traffic

from pro_tes.accounting import (
    TooManyRecords,
    aggregate_totals,
    execution_reports,
    own_usage_totals,
    task_usage,
)
from pro_tes.config_models import CustomConfig
from pro_tes.exceptions import (
    InvalidUsageTime,
    TooManyUsageRecords,
    UsageNotFound,
    UsageOfOthers,
)
from pro_tes.ga4gh.tes.ownership import get_owner
from pro_tes.ga4gh.tes.task_runs import TaskRuns
from pro_tes.utils.db import TASK_DB, USAGE_COLLECTION
from pro_tes.utils.misc import redact_urls

# Date-times of RFC 3339 (section 5.6), whose time zone may be left out
RFC3339_DATE_TIME = re.compile(
    r"\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}:\d{2}(\.\d+)?"
    r"([Zz]|[+-]([01]\d|2[0-3]):[0-5]\d)?",
    re.ASCII,
)

# Get logger instance
logger = logging.getLogger(__name__)


# POST /tasks/{id}:cancel
@log_traffic
def CancelTask(
    id: str,
    *args: Any,
    **kwargs: Any,
) -> dict[str, Any]:
    """Cancel unfinished task.

    Args:
        id: Task identifier.
        *args: Variable length argument list.
        **kwargs: Arbitrary keyword arguments.
    """
    task_runs = TaskRuns()
    response = task_runs.cancel_task(id=id, **kwargs)
    return response


# POST /tasks
@log_traffic
def CreateTask(*args: Any, **kwargs: Any) -> tuple[Any, int, dict[str, str]] | Response:
    """Create task.

    The request is read here only: the task processing gets the task, the
    request path, and the inbound request and caller as plain data (cf.
    :py:mod:`foca.plugins.adapter`), not the request. Errors of the plugin
    engine get the problem details of the error (its status, title, detail
    and problem type).

    Args:
        *args: Variable length argument list.
        **kwargs: Arbitrary keyword arguments, with the task as `body`.

    Returns:
        Response to the client (by default, the task identifier), with its
        status and headers; or the problem details of an error of the plugin
        engine.
    """
    task_runs = TaskRuns()
    task = kwargs.pop("body", None)
    try:
        body, headers = task_runs.create_task(
            task=task,
            collection=request.path,
            inbound=inbound_from_request(task),
            principal=current_principal(),
            request_id=request_id(),
            **kwargs,
        )
    except GatewayError as exc:
        # the details of rejections are those of plugins, which may quote URLs
        logger.warning(
            "Task not created: %s (%s): %s",
            exc.title,
            exc.code,
            redact_urls(str(exc.detail)),
        )
        return problem(exc)
    return body, 200, headers


# GET /tasks/{id}
@log_traffic
def GetTask(id: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """Get info for individual task.

    Args:
        id: Task identifier.
        *args: Variable length argument list.
        **kwargs: Arbitrary keyword arguments.
    """
    task_runs = TaskRuns()
    response = task_runs.get_task(id=id, **kwargs)
    return response


# GET /tasks/{id}/provenance
@log_traffic
def GetTaskProvenance(id: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """Get the provenance of a task (proTES extension).

    Args:
        id: Task identifier.
        *args: Variable length argument list.
        **kwargs: Arbitrary keyword arguments.

    Returns:
        The provenance of the task, with its references expanded (cf.
        :py:meth:`pro_tes.ga4gh.tes.task_runs.TaskRuns.get_task_provenance`).
    """
    task_runs = TaskRuns()
    return task_runs.get_task_provenance(id=id)


# GET /tasks/{id}/usage
@log_traffic
def GetTaskUsage(id: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """Get the resources that a task used (proTES extension).

    For the owner of the task only, not for admins either (enforced by the
    policies, and checked against the owner of the record, so that rules
    that give others the path don't give them the record).

    Args:
        id: Task identifier.
        *args: Variable length argument list.
        **kwargs: Arbitrary keyword arguments.

    Returns:
        The record of the task, with the estimate of its energy and
        emissions, if any (cf. :py:func:`pro_tes.accounting.task_usage`).

    Raises:
        pro_tes.exceptions.UsageNotFound: The task has no record, or the
            caller doesn't own it.
    """
    record = task_usage(get_collection(TASK_DB, USAGE_COLLECTION), id)
    if record is None or record["user_id"] != get_owner():
        raise UsageNotFound(f"No usage recorded for task '{id}'")
    return record


# GET /usage
@log_traffic
def GetUsage(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Get the resources that tasks used (proTES extension).

    For every authenticated caller (enforced by the policies): the totals of
    the caller's own tasks and of the tasks that service clients ran for the
    caller; for admins, also anonymous totals over all tasks. Nobody gets
    the totals of anyone else.

    Args:
        *args: Variable length argument list.
        **kwargs: Arbitrary keyword arguments: the caller as owner of the
            tasks (`user_id`) or as the user that service clients ran them
            for (`acting_for`), and the time range (`since`, `until`) of the
            tasks, if any, and the grouping of the totals (`group_by`,
            checked against the API spec).

    Returns:
        Whether resources are recorded (`recording`, cf.
        `custom.accounting.enabled`), the caller's totals (`users`, cf.
        :py:func:`pro_tes.accounting.own_usage_totals`), and, for admins,
        the anonymous totals (`aggregate`, cf.
        :py:func:`pro_tes.accounting.aggregate_totals`).

    Raises:
        pro_tes.exceptions.UsageOfOthers: `user_id` or `acting_for` names
            someone else than the caller.
    """
    owner = get_owner()
    user_id = kwargs.get("user_id")
    acting_for = kwargs.get("acting_for")
    if any(name not in (None, owner) for name in (user_id, acting_for)):
        raise UsageOfOthers
    since = _parse_time(kwargs.get("since"), "since")
    until = _parse_time(kwargs.get("until"), "until")
    usage = get_collection(TASK_DB, USAGE_COLLECTION)
    accounting = get_custom_config(CustomConfig).accounting
    report: dict[str, Any] = {
        "recording": accounting.enabled,
        "users": own_usage_totals(
            usage,
            owner=owner,
            since=since,
            until=until,
            group_by=kwargs.get("group_by", "user_id"),
            # `user_id` selects the caller's own tasks only, `acting_for`
            # those that service clients ran for the caller only
            include_owned=acting_for is None,
            include_acted_for=user_id is None,
        ),
    }
    if ADMIN_ROLE in get_current_roles():
        report["aggregate"] = aggregate_totals(
            usage, accounting.min_aggregate_tasks, since=since, until=until
        )
    return report


# GET /usage/reports
@log_traffic
def GetUsageReports(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
    """Get the execution reports of the tasks (proTES extension).

    For admins only (enforced by the policies).

    Args:
        *args: Variable length argument list.
        **kwargs: Arbitrary keyword arguments: the time range (`since`,
            `until`) of the tasks, if any.

    Returns:
        The reports of the Tool Execution Report format (cf.
        :py:func:`pro_tes.accounting.execution_reports`).

    Raises:
        pro_tes.exceptions.TooManyUsageRecords: The time range has more
            records than `custom.accounting.reports.max_records`.
    """
    since = _parse_time(kwargs.get("since"), "since")
    until = _parse_time(kwargs.get("until"), "until")
    try:
        return execution_reports(
            get_collection(TASK_DB, USAGE_COLLECTION),
            get_custom_config(CustomConfig).accounting.reports,
            since=since,
            until=until,
        )
    except TooManyRecords as exc:
        raise TooManyUsageRecords(str(exc)) from exc


def _parse_time(value: str | None, name: str) -> datetime | None:
    """Parse a time of a query parameter (RFC 3339).

    Args:
        value: The time, as sent.
        name: Name of the parameter.

    Returns:
        The time, in UTC (also if it has no time zone); `None` if not sent.
        Only RFC 3339 date-times are valid, except that the time zone may be
        left out, and that leap seconds (`:60`) are not.

    Raises:
        pro_tes.exceptions.InvalidUsageTime: The value is no valid time, or
            is out of range in UTC.
    """
    if value is None:
        return None
    # `fromisoformat` also takes other ISO 8601 forms (e.g., dates), and only
    # an uppercase `T` and `Z`, which RFC 3339 allows in lowercase too
    if RFC3339_DATE_TIME.fullmatch(value) is None:
        raise InvalidUsageTime(f"`{name}` is no valid time")
    try:
        parsed = datetime.fromisoformat(value.upper())
        # in UTC, as MongoDB stores times; out of its range (e.g., year 10000
        # in UTC) is invalid
        return (
            parsed.astimezone(UTC)
            if parsed.tzinfo is not None
            else parsed.replace(tzinfo=UTC)
        )
    except (ValueError, OverflowError) as exc:
        raise InvalidUsageTime(f"`{name}` is no valid time") from exc


# GET /tasks
@log_traffic
def ListTasks(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """List all available tasks.

    Args:
        *args: Variable length argument list.
        **kwargs: Arbitrary keyword arguments.
    """
    # Connexion sets the default of the schema of states (`UNKNOWN`) if the
    # request has no filter; no filter means all states (TES 1.1)
    if "state" not in request.args:
        kwargs.pop("state", None)
    # as sent: Connexion splits values at commas, which tags may contain
    for name in ("tag_key", "tag_value"):
        kwargs[name] = request.args.getlist(name)
    tasks_run = TaskRuns()
    response = tasks_run.list_tasks(collection=request.path, **kwargs)
    return response
