"""03.14 reviewed reference write callbacks and their transport-only F3 fixtures."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace

from pydantic import BaseModel

from agentogami.api import ALWAYS, EffectClass, ToolOutcome, ToolSpec, tool
from agentogami.contracts import AgentSpec, Principal
from agentogami.testing.connector_fixtures import lookup_by_ref
from agentogami.testing.lost_response import ToolLostResponseFixture
from agentogami.testing.reference.act import act_client
from agentogami.testing.reference.harness import CLIENT_ROOT, ENV
from agentogami.hosts.client import load_client

DESTINATION = ContextVar("reference-write-destination", default=None)


class RecordInput(BaseModel):
    record_id: str


@contextmanager
def bind(destination):
    token = DESTINATION.set(destination)
    try:
        yield
    finally:
        DESTINATION.reset(token)


async def lookup(key, context):
    return await lookup_by_ref(DESTINATION.get().lookup_outcome, key, absent_is_final=True)


async def write(action, context):
    """Update the record at the transport's destination."""
    receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
    return ToolOutcome.success(receipt=receipt, model_result="updated")


def _binding(effect):
    declaration = ToolSpec(name="records." + effect.value, version="1", input_model=RecordInput,
        effect=effect, scopes={"orders.write"}, approval=ALWAYS,
        resolve_resource=lambda args, ctx: "records:record:" + args.record_id,
        lookup_outcome=lookup if effect is EffectClass.WRITE_RECONCILABLE else None,
        idempotency_window_s=60.0 if effect is EffectClass.WRITE_IDEMPOTENT else None)
    binding = tool(declaration)(write)
    fixture = ToolLostResponseFixture(declaration, write, {"record_id": "r-1"}, "records:record:r-1",
        {"record_id": "r-1"}, bind,
        Principal(client_id="fixture", tenant_id="t1", subject_id="u1", kind="user", scopes={"orders.read", "orders.write"}),
        Principal(client_id="fixture", tenant_id="t1", subject_id="reviewer-1", kind="user", scopes=set()))
    return binding.model_copy(update={"fixtures": (fixture,)})


idempotent = _binding(EffectClass.WRITE_IDEMPOTENT)
reconcilable = _binding(EffectClass.WRITE_RECONCILABLE)
unsafe = _binding(EffectClass.WRITE_UNSAFE)


def fixture_client():
    client = act_client(load_client(CLIENT_ROOT, ENV))
    raw = client.spec.model_dump(mode="json")
    raw["tools"]["modules"] = [__name__]
    raw["policy"]["approvals"] = {binding.spec.name: {"reviewers": {"role": "supervisor", "not_requester": True}}
                                  for binding in (idempotent, reconcilable, unsafe)}
    return replace(client, spec=AgentSpec.model_validate(raw))
