"""Events that tell plugins that tasks finished (hook `on_task_finished`).

Gateway plugins see a task only while it is created and forwarded (phases
`request`, `route`, `forward` and `response` of FOCA's plugin engine). Once
the Celery worker has stored the final state of a task that finished at its
TES instance, proTES calls the optional hook `on_task_finished(event,
store)` of each loaded plugin that defines it, so that plugins can learn
from finished tasks (e.g., a job cache, right-sizing advice) without
reading proTES' database:

- :py:mod:`pro_tes.events.event`: the event (:py:class:`TaskFinished`),
  plain, read-only data with exactly the owner, the user acted for, the task
  identifier, the TES instance, the final state, start, end and run time, the
  requested resources, the plugins that ran, the recorded estimate of
  energy and emissions, the tool of the task and its recorded measured
  usage; nothing of inputs, outputs, commands or logs;
- :py:mod:`pro_tes.events.delivery`: calls of the hooks, each in a
  thread of its own with the plugin's store and a timeout
  (`custom.task_events.timeout`); errors and timeouts are logged only;
  answers are notes for the owner, JSON objects of at most
  `custom.task_events.max_note_size` bytes (cf.
  :py:mod:`pro_tes.accounting.notes`), and plugins with this hook or
  the one of finished stages that keep data need a keyed store
  (:py:func:`check_store_key_secret`);
- :py:mod:`pro_tes.events.source`: proTES' source of the events, its task
  tracking; delivery is at least once.

The event and its delivery depend on FOCA only, so that they can move to
FOCA's plugin engine and serve other gateways. The source depends on the
task tracking of the Celery worker, which a slim gateway without workers
would not have: it must then get finished tasks elsewhere (e.g., from
callbacks or polls of the backends).
"""

from pro_tes.events.config import TaskEvents
from pro_tes.events.delivery import (
    HOOK,
    check_store_key_secret,
    consumers,
    deliver,
    note_json,
)
from pro_tes.events.event import (
    MEASURED_EXECUTOR_FIELDS,
    MEASURED_FIELDS,
    RESOURCE_FIELDS,
    TaskFinished,
)

__all__ = [
    "HOOK",
    "MEASURED_EXECUTOR_FIELDS",
    "MEASURED_FIELDS",
    "RESOURCE_FIELDS",
    "TaskEvents",
    "TaskFinished",
    "check_store_key_secret",
    "consumers",
    "deliver",
    "note_json",
]
