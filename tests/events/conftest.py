"""Fixtures of the tests of the events of finished tasks.

The fake TES client and the stored task of the tests of the task tracking
(cf. `tests/tasks/test_track_task_progress.py`), for the tests of the
source of the events; the only coupling of these tests to the other tests.
The events that the fake plugins got (`got`) are shared by both modules.
"""

from tests.events.test_delivery import got
from tests.tasks.test_track_task_progress import (
    accounting,
    client_class,
    scheduled,
    tasks,
)

__all__ = ["accounting", "client_class", "got", "scheduled", "tasks"]
