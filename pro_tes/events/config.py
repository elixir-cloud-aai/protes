"""Configuration of the events of finished tasks (`custom.task_events`)."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field


class TaskEvents(BaseModel):
    """Events that tell plugins that tasks finished (`custom.task_events`).

    Unknown keys are errors, as in the rest of the custom configuration.

    Args:
        timeout: Seconds that each call of a plugin's hook `on_task_finished`
            may take (also its store calls); the plugins are called in turn,
            so a finished task may take this long times the number of such
            plugins.

    Attributes:
        timeout: Seconds that each call of a plugin's hook may take.
    """

    model_config = ConfigDict(extra="forbid")

    timeout: Annotated[float, Field(gt=0, le=60)] = 5.0
    max_note_size: Annotated[int, Field(ge=2, le=65536)] = 2048
