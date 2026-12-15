"""Events that tell plugins that tasks finished (hook `on_task_finished`).

Gateway plugins see a task only while it is created and forwarded (phases
`request`, `route`, `forward` and `response` of FOCA's plugin engine). Once
the Celery worker has stored the final state of a task that finished at its
TES instance, proTES calls the optional hook `on_task_finished(event,
store)` of each loaded plugin that defines it, so that plugins can learn
from finished tasks (e.g., a job cache, right-sizing advice) without
reading proTES's database:

- :py:mod:`pro_tes.events.event`: the event (:py:class:`TaskFinished`),
  plain, read-only data with exactly the owner, the user acted for, the task
  identifier, the TES instance, the final state, start, end and run time, the
  requested resources, the plugins that ran and the recorded estimate of
  energy and emissions; nothing of inputs, outputs, commands or logs;
- :py:mod:`pro_tes.events.delivery`: calls of the hooks, each in FOCA's
  bounded thread pool with the plugin's store and a timeout
  (`custom.task_events.timeout`); errors and timeouts are logged only;
- :py:mod:`pro_tes.events.source`: proTES's source of the events, its task
  tracking; delivery is at least once.

The event and its delivery depend on FOCA only, so that they can move to
FOCA's plugin engine and serve other gateways. The source depends on the
task tracking of the Celery worker, which a slim gateway without workers
would not have: it must then get finished tasks elsewhere (e.g., from
callbacks or polls of the backends).
"""

from pro_tes.events.config import TaskEvents
from pro_tes.events.delivery import HOOK, consumers, deliver
from pro_tes.events.event import RESOURCE_FIELDS, TaskFinished

__all__ = [
    "HOOK",
    "RESOURCE_FIELDS",
    "TaskEvents",
    "TaskFinished",
    "consumers",
    "deliver",
]
