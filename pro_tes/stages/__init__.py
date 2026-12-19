"""Stages of tasks: plugins see a finished task before it is stored.

A plugin that defines the optional hook `on_stage_finished(event, store)`
is asked by the Celery worker, once a task finished at its backend and
before anything of it is stored, what follows (e.g., a job cache that adds
an executor and reads its line from the logs):

- :py:mod:`pro_tes.stages.event`: the event (:py:class:`StageFinished`),
  read-only, with the owner's task and the backend's finished task, logs
  included, and the answers: finish (optionally showing the owner fewer
  executor logs) or start another stage, a new task at the same backend;
- :py:mod:`pro_tes.stages.hooks`: calls of the hooks, each in a thread of
  its own with the plugin's store and a timeout (`custom.task_stages`);
- :py:mod:`pro_tes.stages.source`: proTES' source of finished stages, its
  task tracking, which sends the next stage and tracks it.

The event, the answers and the hooks depend only on FOCA and on the events
of finished tasks (:py:mod:`pro_tes.events`), so that they can move to
FOCA's plugin engine with them. The source depends on the task tracking of
the Celery worker, which a slim gateway without workers would not have.
"""

from pro_tes.stages import hooks
from pro_tes.stages.config import TaskStages
from pro_tes.stages.event import FIRST, Finish, InvalidAnswer, NextStage, StageFinished
from pro_tes.stages.hooks import HOOK

__all__ = [
    "FIRST",
    "HOOK",
    "Finish",
    "InvalidAnswer",
    "NextStage",
    "StageFinished",
    "TaskStages",
    "hooks",
]
