"""03.12: replay binds canonical submitted values before coercible validation."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from agentogami.contracts import (
    ApprovalNever, EffectClass, GuardViolation, Operation, Principal, RunIdentity, ToolSpec,
)
from agentogami.kernel.dispatch.prepare import canonical_json, prepare_write
from agentogami.kernel.dispatch.replay import stored_action
from agentogami.testing.db import run_async


class Quantity(BaseModel):
    quantity: int = 1
    note: str = "unchanged"


def _binding(args):
    identity = RunIdentity(principal=Principal(client_id="client", tenant_id="tenant", subject_id="user",
        kind="user", scopes={"tools.write"}), acting_as=None, session_id="session", run_id="run",
        segment_id="segment", root_run_id="run", parent_run_id=None, policy_revision=1, generation=1)
    spec = ToolSpec(name="quantity.write", version="1", input_model=Quantity, effect=EffectClass.WRITE_UNSAFE,
        scopes={"tools.write"}, approval=ApprovalNever(), resolve_resource=lambda args, ctx: "quantity:1")
    prepared = run_async(prepare_write(identity, spec, tool_call_id="call", args=args, context=SimpleNamespace(deps=None)))
    data = prepared.model_dump(mode="json")
    data.pop("call_key")
    operation = Operation(**data, client_id="client", tenant_id="tenant", run_id="run", tool_call_id="call",
        status="succeeded", idempotency_key=prepared.op_id, generation=1, admitted_at=datetime.now(timezone.utc),
        approval_id=None, grant_id=None, receipt=None, result_ref=None, reason=None, resolution=None, evidence=None,
        resolved_by=None, completed_at=None, resolved_at=None, created_at=datetime.now(timezone.utc))
    return identity, spec, prepared, operation


@pytest.mark.parametrize("original,replayed", [(True, 1), (1.0, 1), (1, True), (1, 1.0), (True, 1.0), (1.0, True)],
                         ids=["bool-int", "float-int", "int-bool", "int-float", "bool-float", "float-bool"])
def test_replay_refuses_coercible_values_with_different_canonical_bindings(original, replayed):
    submitted = {"quantity": original}
    changed = {"quantity": replayed}
    identity, spec, prepared, operation = _binding(submitted)
    _, _, replay_prepared, _ = _binding(changed)
    assert Quantity.model_validate(submitted) == Quantity.model_validate(changed)
    assert canonical_json(prepared.model_dump(mode="json")["args"]) != canonical_json(changed)
    assert prepared.digest != replay_prepared.digest
    with pytest.raises(GuardViolation, match="replay differs from the recorded call binding"):
        stored_action(operation, identity, spec, "call", changed)


@pytest.mark.parametrize("value", [True, 1, 1.0], ids=["bool", "int", "float"])
def test_replay_accepts_unchanged_canonical_values_with_reordered_keys(value):
    identity, spec, prepared, operation = _binding({"quantity": value, "note": "unchanged"})
    replayed = stored_action(operation, identity, spec, "call", {"note": "unchanged", "quantity": value})
    assert replayed == prepared
    assert type(replayed.args["quantity"]) is type(value)


def test_replay_accepts_unchanged_omitted_defaults():
    identity, spec, prepared, operation = _binding({})
    assert stored_action(operation, identity, spec, "call", {}) == prepared
