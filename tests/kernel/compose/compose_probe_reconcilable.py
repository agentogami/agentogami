"""A tool module for the validate tests (T02.91): `probe.reconcilable` is the complete write tool of design
section 8.3: WRITE_RECONCILABLE with its resource key and its `lookup_outcome`, asking on every call. Under
`act` it passes every write rule; under `assist` it is refused as a write and as a tool that asks. Compose
imports it by its import path."""

from __future__ import annotations

from pydantic import BaseModel

from agentogami.api import ALWAYS, AuthorizedAction, EffectClass, Lookup, ToolContext, ToolOutcome, ToolSpec, tool
from agentogami.contracts import LookupAbsent
from agentogami.contracts import Principal
from agentogami.testing.connector_fixtures import lookup_by_ref
from agentogami.testing.lost_response import ToolLostResponseFixture
from agentogami.testing.reference.writes import DESTINATION, bind


class NoArgs(BaseModel):
    pass


async def _find(reference: str, ctx: ToolContext) -> Lookup:
    destination = DESTINATION.get()
    if destination is not None:
        return await lookup_by_ref(destination.lookup_outcome, reference, absent_is_final=True)
    return LookupAbsent()


@tool(ToolSpec(
    name="probe.reconcilable", version="1", input_model=NoArgs,
    effect=EffectClass.WRITE_RECONCILABLE, scopes=frozenset({"probe.write"}), approval=ALWAYS,
    resolve_resource=lambda args, ctx: "probe:thing",
    lookup_outcome=_find,
))
async def reconcilable_probe(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Writes, and can be asked afterwards whether it did."""
    destination = DESTINATION.get()
    if destination is not None:
        await destination.send(dict(action.prepared.args), key=action.idempotency_key)
    return ToolOutcome.success(receipt={"ref": "probe-1"}, model_result="written")


reconcilable_probe = reconcilable_probe.model_copy(update={"fixtures": (ToolLostResponseFixture(
    reconcilable_probe.spec, reconcilable_probe.fn, {}, "probe:thing", {}, bind,
    Principal(client_id="fixture", tenant_id="t1", subject_id="u1", kind="user", scopes={"probe.write"}),
    Principal(client_id="fixture", tenant_id="t1", subject_id="reviewer-1", kind="user", scopes=set()),
),)})
