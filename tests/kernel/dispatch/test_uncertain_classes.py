"""03.11 uncertainty seam; EXECUTE remains composition-refused until 03.22."""
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from agentogami.contracts import (
    ApprovalNever, EffectClass, OutcomeKind, PreparedAction, Principal, ToolSpec,
)
from agentogami.kernel.dispatch import KernelToolCapability, ToolRegistry
from agentogami.kernel.dispatch.admission import AdmittedAction
from agentogami.kernel.dispatch.prepare import action_digest
from agentogami.testing.db import run_async


class Input(BaseModel):
    key: str


@pytest.mark.parametrize("effect", [EffectClass.EXECUTE, EffectClass.UNKNOWN, EffectClass.READ, EffectClass.WRITE_UNSAFE])
@pytest.mark.parametrize("failure", [TimeoutError, RuntimeError])
def test_acme_uncertain_write_not_marked_failed(effect, failure):
    principal = Principal(client_id="c", tenant_id="t", subject_id="u", kind="user", scopes={"tools.write"})
    spec = ToolSpec(name="seam.call", version="1", input_model=Input, effect=effect,
                    scopes={"tools.write"}, approval=ApprovalNever())
    args = {"key": "same"}
    prepared = PreparedAction(op_id="op", call_key=("run", "call"), tool=spec.name, tool_version="1",
        effect=effect, args=args, resource_key="seam:one", preconditions={}, description="call",
        digest=action_digest(principal, tool=spec.name, version="1", args=args,
                             resource="seam:one", preconditions={}))
    capability = KernelToolCapability(registry=ToolRegistry())
    # This admitted attempt has no approval/grant and uses the current generation.
    deps = SimpleNamespace(identity=SimpleNamespace(principal=principal, generation=1))
    ctx = SimpleNamespace(run_id="sdk-run")
    call = SimpleNamespace(tool_name=spec.name, tool_call_id="call")
    admitted = AdmittedAction(SimpleNamespace(approval_id=None, grant_id=None, idempotency_key="op", generation=1),
                              "attempt", None, 1.0)
    entered = []
    async def handler(kwargs):
        capability._ledger.redeem(prepared.call_key, spec.name, kwargs)
        entered.append(True)
        raise failure("lost response")
    outcome, propagated = run_async(capability._invoke_attempt(ctx, call, handler, prepared.call_key,
        prepared, deps, args, spec, admitted))
    assert entered and propagated is None
    assert outcome.kind is (OutcomeKind.NO_EFFECT_FAILURE if effect is EffectClass.READ else OutcomeKind.UNCERTAIN)
