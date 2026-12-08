"""03.05 declared schemas also used by contributed typed SDK tools."""

from functools import cached_property

from pydantic import BaseModel, Field, computed_field

from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool


class Item(BaseModel):
    asset_id: str = Field(default="42", validation_alias="incoming", serialization_alias="outgoing")

    @computed_field
    @cached_property
    def display_id(self) -> str:
        return self.asset_id


class TypedArgs(BaseModel):
    item: Item
    tag: str = "default-tag"


@tool(ToolSpec(name="probe.typed", version="1", input_model=TypedArgs, effect=EffectClass.READ,
               scopes=frozenset({"tools.read"}), approval=NEVER))
async def typed(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    ctx.deps.looked.append((action.prepared.call_key[1], "typed body"))
    return ToolOutcome.success(model_result="typed")
