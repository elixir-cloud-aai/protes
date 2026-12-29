"""Accounting of the resources that tasks used (opt-in).

Deployments may record, for each task that finished at its TES instance,
which resources it used: how long it ran (wall-clock time, from the logs of
its TES instance), and the resources it requested (`resources` of the task:
CPU cores, RAM, disk), multiplied by that time. Each caller gets the totals
of their own tasks via the API (`GET /usage`), and admins anonymous totals
over all tasks, withheld below a minimum number of tasks. Off by default
(cf. `custom.accounting`).

TES instances don't report the resources that tasks consumed, so the records
hold allocations, as requested, not measurements; the time is that of the
logs of the TES instance (`logs[].start_time` and `end_time`, or else those
of its executors).

Each record holds the owner of the task (`user_id`, the subject identifier
that the task document holds already), the user that a service client ran
the task for (`acting_for`, likewise; that user gets the totals of such
tasks), the task identifier, the TES instance, its final state, the times
and the numbers; nothing else of the task. Records are kept apart from the
tasks, so that the retention of finished tasks (:py:mod:`pro_tes.retention`)
doesn't remove them; operators delete them (see `docs/operations.md`).

With `custom.accounting.footprint.enabled`, each record also holds an
estimate of the energy and the emissions of the task, from the requested
CPU cores and RAM times the run time and the values of its TES instance
(its labels `carbon.*` and `energy.*`, cf.
:py:mod:`pro_tes.accounting.footprint`): an allocation-based estimate, not a
measurement. Callers get the sums with their totals; the owner of a task
gets its record (`GET /tasks/{id}/usage`).

Records also hold an estimate of the input data that the task moved between
sites, if the distance routing plugin measured the sizes of its inputs
(annotations in the provenance of the task, cf.
:py:mod:`pro_tes.accounting.transfer`): counts and bytes only, no hosts,
URLs or locations. Callers get the sums with their totals; in the
anonymous totals of admins, sums over fewer tasks with an estimate (or a
known site) than the minimum are withheld.

Admins also get the records as execution reports of the Tool Execution
Report format of ELIXIR Compute (`GET /usage/reports`, cf.
:py:mod:`pro_tes.accounting.reports`): one per attempt of a task, with the
tool that it ran, the providers, the requested CPU cores, the times and the
rounded size of its outputs, but no user identifiers or other details of
the task. For these, the records also hold the tool (from the image of the
first executor and the tool identifiers in the tags of the task, cf.
:py:mod:`pro_tes.accounting.tool`), the times and output sizes of each
attempt, and the version of proTES.

The module is self-contained: the Celery worker calls
:py:func:`record_usage` once a task finished at its TES instance, before
its final state is stored (or, for tasks with stages,
:py:func:`finished_usage` and :py:func:`store_usage`, whose record is stored
with the final state first), and the controllers of `GET /usage` and `GET
/usage/reports` call :py:func:`own_usage_totals`,
:py:func:`aggregate_totals` and :py:func:`execution_reports`. It uses no
other part of proTES than the fields of stored tasks (`user_id`,
`acting_for`, `task.id`, `task.resources`, `task.executors[].image`,
`task.tags`, and the parts of `provenance` that the estimate needs).
"""

from pro_tes.accounting.config import Accounting, ExecutionReports
from pro_tes.accounting.footprint import (
    Footprint,
    FootprintParameters,
    InvalidLabel,
    backend_parameters,
    check_labels,
    live_intensities,
)
from pro_tes.accounting.measured import Measured, marker_plugins
from pro_tes.accounting.record import (
    finished_usage,
    record_usage,
    store_usage,
    usage_record,
)
from pro_tes.accounting.report import (
    aggregate_totals,
    own_usage_totals,
    task_usage,
    usage_totals,
)
from pro_tes.accounting.reports import TooManyRecords, execution_reports

__all__ = [
    "Accounting",
    "ExecutionReports",
    "Footprint",
    "FootprintParameters",
    "InvalidLabel",
    "Measured",
    "TooManyRecords",
    "aggregate_totals",
    "backend_parameters",
    "check_labels",
    "execution_reports",
    "finished_usage",
    "live_intensities",
    "marker_plugins",
    "own_usage_totals",
    "record_usage",
    "store_usage",
    "task_usage",
    "usage_record",
    "usage_totals",
]
