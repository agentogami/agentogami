"""03.03 fake write destination: count actual connector effects, never ledger intents."""

from pydantic import BaseModel

from agentogami.api import ALWAYS, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool
from agentogami.contracts import Principal
from agentogami.testing.lost_response import ToolLostResponseFixture
from agentogami.testing.reference.writes import DESTINATION, bind


class Input(BaseModel):
    key: str


@tool(ToolSpec(name="probe.write", version="1", input_model=Input, effect=EffectClass.WRITE_UNSAFE,
               scopes=frozenset({"tools.write"}), approval=ALWAYS,
               resolve_resource=lambda args, context: "probe:" + args.key))
async def write(action: AuthorizedAction, context: ToolContext) -> ToolOutcome:
    """Records an irreversible effect at the fake destination."""
    destination = DESTINATION.get()
    if destination is not None:
        await destination.send(dict(action.prepared.args), key=action.idempotency_key)
        return ToolOutcome.success(model_result="written", receipt={"key": action.prepared.args["key"]})
    context.deps.looked.append((action.prepared.call_key[1], "WRITE EFFECT"))
    return ToolOutcome.success(model_result="written", receipt={"key": action.prepared.args["key"]})


# Reuse the reviewed reference writes.py transport seam; preserve the actual callback.
write = write.model_copy(update={"fixtures": (ToolLostResponseFixture(
    write.spec, write.fn, {"key": "fixture"}, "probe:fixture", {"key": "fixture"}, bind,
    Principal(client_id="fixture", tenant_id="t1", subject_id="u1", kind="user", scopes={"tools.write"}),
    Principal(client_id="fixture", tenant_id="t1", subject_id="reviewer-1", kind="user", scopes=set()),
),)})
