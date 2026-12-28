"""Test plugin `smoke.tag` of the smoke test: tags new tasks, and sees them end.

The smoke test (`tests/smoke/plugins.sh`) installs it into an image derived
from the proTES image, following the recipe of `docs/plugin-images.md`,
enables it, and checks that tasks get the tag `TAG` with the value of the
plugin's admin setting `value`, that each runs in two stages (hook
`on_stage_finished`), and that its usage record has the plugin's note (hook
`on_task_finished`).
"""

from typing import Any

from foca.plugins import Context, InboundRequest, Plugin, Store
from pydantic import BaseModel, ConfigDict

# Tag that the plugin sets (not under `gateway.`, which proTES reserves)
TAG = "smoke.plugin"
# Name of the stage that the plugin starts after the first one
STAGE = "second"


class TagConfig(BaseModel):
    """Admin settings (`plugins.available."smoke.tag".config`).

    Attributes:
        value: Value of the tag.
    """

    model_config = ConfigDict(extra="forbid")

    value: str = "ran"


class Tag(Plugin[TagConfig, BaseModel]):
    """Tag each new task, run it twice, and note its final state.

    Attributes:
        value: Value of the tag (`TagConfig.value`).
    """

    Config = TagConfig
    apis = frozenset({"tes"})
    description = "Sets the tag `smoke.plugin` of each new task."

    # Set by `setup()`, from the admin settings
    value: str

    def setup(self, config: TagConfig) -> None:
        """Keep the value of the tag.

        Args:
            config: Validated admin settings.
        """
        self.value = config.value

    def on_request(self, request: InboundRequest, ctx: Context) -> None:
        """Add the tag to the task.

        Args:
            request: Inbound request; its payload is the task.
            ctx: Context of the call.
        """
        task = request.payload
        task["tags"] = {**(task.get("tags") or {}), TAG: self.value}

    def on_stage_finished(self, event: Any, store: Store) -> dict[str, Any] | None:
        """Have proTES run the task once more after its first stage.

        Args:
            event: Finished stage (`pro_tes.stages.StageFinished`).
            store: Store of the plugin; not used.

        Returns:
            The next stage after the first one; `None` after that.
        """
        if event.number > 0:
            return None
        return {"next_stage": {"name": STAGE, "task": dict(event.task)}}

    def on_task_finished(self, event: Any, store: Store) -> dict[str, Any]:
        """Note the final state of the task for its owner.

        Args:
            event: Finished task (`pro_tes.events.TaskFinished`).
            store: Store of the plugin; not used.

        Returns:
            The note.
        """
        return {"state": event.state}
