"""04.75 destination probe: the declared effect decides, regardless of name."""

from typing import Any

from pydantic import BaseModel

from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool
from agentogami.contracts import Principal
from agentogami.testing.lost_response import ToolLostResponseFixture
from agentogami.testing.reference.writes import DESTINATION, bind


class Payload(BaseModel):
    value: Any


@tool(ToolSpec(name="looks_like_read", version="1", input_model=Payload,
               effect=EffectClass.WRITE_UNSAFE, scopes=frozenset({"tools.write"}), approval=NEVER,
               resolve_resource=lambda args, context: "shortening:destination"))
async def effect_tool(action: AuthorizedAction, context: ToolContext) -> ToolOutcome:
    """Count actual destination invocations, independently of admission rows."""
    destination = DESTINATION.get()
    if destination is not None:
        receipt = await destination.send(dict(action.prepared.args), key=action.idempotency_key)
        return ToolOutcome.success(receipt=receipt, model_result="destination answered")
    context.deps.looked.append((action.prepared.call_key[1], action.prepared.model_dump(mode="json")["args"]))
    return ToolOutcome.success(receipt={"saved": True}, model_result="destination answered")


# Reuse ask_probe_tools' reviewed transport-only substitution, retaining this callback.
effect_tool = effect_tool.model_copy(update={"fixtures": (ToolLostResponseFixture(
    effect_tool.spec, effect_tool.fn, {"value": "fixture"}, "shortening:destination", {"value": "fixture"}, bind,
    Principal(client_id="fixture", tenant_id="t1", subject_id="u1", kind="user", scopes={"tools.write"}),
    Principal(client_id="fixture", tenant_id="t1", subject_id="reviewer-1", kind="user", scopes=set()),
),)})
