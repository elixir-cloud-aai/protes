"""Configuration of the stages of tasks (`custom.task_stages`)."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field


class TaskStages(BaseModel):
    """Stages of tasks, which plugins may add (`custom.task_stages`).

    Only used if a loaded plugin defines the hook `on_stage_finished` (cf.
    :py:mod:`pro_tes.stages`). Unknown keys are errors, as in the rest of
    the custom configuration.

    Args:
        max_stages: Most stages, that is, remote tasks, of one task (the
            first one included); an answer of a plugin that would start one
            more is ignored, and the task finishes as its last stage did.
        timeout: Seconds that each call of a plugin's hook
            `on_stage_finished` may take (also its store calls).

    Attributes:
        max_stages: Most stages of one task.
        timeout: Seconds that each call of a plugin's hook may take.
    """

    model_config = ConfigDict(extra="forbid")

    max_stages: Annotated[int, Field(ge=1, le=10)] = 2
    timeout: Annotated[float, Field(gt=0, le=60)] = 5.0
