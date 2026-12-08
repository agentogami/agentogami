"""A tool module for the validate tests (T02.91): `probe.write` is a WRITE_UNSAFE tool with its resource
key and no approval of its own, so under `assist` only the write itself is refused (`write-under-assist`),
and under `act` nothing is. Compose imports it by its import path."""

from __future__ import annotations

from pydantic import BaseModel

from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool
from agentogami.contracts import Principal
from agentogami.testing.lost_response import ToolLostResponseFixture
from agentogami.testing.reference.writes import DESTINATION, bind


class NoArgs(BaseModel):
    pass


@tool(ToolSpec(
    name="probe.write", version="1", input_model=NoArgs,
    effect=EffectClass.WRITE_UNSAFE, scopes=frozenset({"probe.write"}), approval=NEVER,
    resolve_resource=lambda args, ctx: "probe:thing",
))
async def write_probe(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Write to the injectable fake destination when certification binds one."""
    destination = DESTINATION.get()
    if destination is not None:
        await destination.send(dict(action.prepared.args), key=action.idempotency_key)
    return ToolOutcome.success(receipt={"ref": "probe-1"}, model_result="written")


write_probe = write_probe.model_copy(update={"fixtures": (ToolLostResponseFixture(
    write_probe.spec, write_probe.fn, {}, "probe:thing", {}, bind,
    Principal(client_id="fixture", tenant_id="t1", subject_id="u1", kind="user", scopes={"probe.write"}),
    Principal(client_id="fixture", tenant_id="t1", subject_id="reviewer-1", kind="user", scopes=set()),
),)})
