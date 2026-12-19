"""Fixtures of the tests of the stages of tasks.

The fake TES client and the stored task of the tests of the task tracking
(cf. `tests/tasks/test_track_task_progress.py`), for the tests of the
source of finished stages, as for the events of finished tasks.
"""

from tests.stages.test_stage_event import answers
from tests.tasks.test_track_task_progress import (
    accounting,
    client_class,
    scheduled,
    tasks,
)

__all__ = ["accounting", "answers", "client_class", "scheduled", "tasks"]
