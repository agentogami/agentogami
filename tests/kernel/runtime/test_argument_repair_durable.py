"""item 3, limited by the 2026-11-25 kernel review (finding 1): dispatch repairs a refused argument form only for a call
that is a read, is not an MCP call and asks for no approval. A write, an MCP call or a call that asks is never repaired: the
platform does not alter the arguments of anything that writes or that a person approves. Such a call gets the validation
refusal as a counted retry, as before the model corrects it, and admission's frontier check and the approval binding
compare the corrected call with what was stored. Before this limit a repaired durable call failed the run with
`GuardViolation("admission call is not the exact stored frontier tool and arguments")`, and a card for it was superseded.

Through compose, runtime and admission on the census transport (the reviewer's probe, `test_dispatch_admission.py`'s rig). The
MCP part of the rule is a table test of the decision: an MCP tool's input model declares no typed fields (`adapters/mcp/schema.py`
`_Arguments`, extra allowed), so no MCP call reaches the repair through dispatch today."""

from __future__ import annotations

import json

import pytest
from pydantic import BaseModel
from pydantic_ai.messages import ModelRequest, ModelResponse, RetryPromptPart

import ask_probe_tools
from execute_harness import Call, Rig, Turn, spec
from test_dispatch_admission import authorize_rig, resume, write_fixture
from test_runtime_approval_resume import decide

from agentogami.contracts import AgentSpec, ApprovalNever, ApprovalStatus, EffectClass, ToolOutcome
from agentogami.testing.reference.writes import DESTINATION

TOOL = "probe.write"
CARD = {TOOL: {"reviewers": {"role": "supervisor", "not_requester": True}}}


class Keys(BaseModel):
    keys: list[str]


def _rig(db, monkeypatch, *, effect: EffectClass, card: bool, turns: list[Turn]):
    """`probe.write` declared with `keys: list[str]` and `effect`, asking (a card) only when `card`; returns the rig and the
    arguments each execution of its body received."""
    ran: list[dict] = []

    async def body(action, context):
        if DESTINATION.get() is not None:       # the lost-response fixture's transport seam
            receipt = await DESTINATION.get().send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result="saved")
        ran.append(json.loads(json.dumps(dict(action.prepared.args))))   # prepared arguments hold tuples
        return ToolOutcome.success(model_result="saved")

    binding = ask_probe_tools.write
    update: dict = {"input_model": Keys, "effect": effect}
    if not card:
        update["approval"] = ApprovalNever()
    if effect is EffectClass.READ:
        update["resolve_resource"] = None
        fixtures: tuple = ()
    else:
        update["resolve_resource"] = lambda args, context: "probe:" + args.keys[0]
    declaration = binding.spec.model_copy(update=update)
    if effect is not EffectClass.READ:
        fixtures = (write_fixture(declaration, body, {"keys": ["0"]}, "probe:0", {"keys": ["0"]}),)
    monkeypatch.setattr(ask_probe_tools, "write", binding.model_copy(update={"spec": declaration, "fn": body, "fixtures": fixtures}))
    raw = spec(tools=("ask_probe_tools",), profile="act").model_dump(mode="json")
    raw["policy"]["approvals"] = CARD if card else {}
    rig = Rig(db, turns, allowed_tools=frozenset({TOOL}), scopes=frozenset({"tools.write"}), agent=AgentSpec.model_validate(raw))
    authorize_rig(rig, monkeypatch)
    return rig, ran


def _retries(rig, run_id) -> list[RetryPromptPart]:
    return [part for message in rig.stored(run_id) if isinstance(message, ModelRequest)
            for part in message.parts if isinstance(part, RetryPromptPart)]


def _call_ids(rig, run_id) -> list[str]:
    return [call.tool_call_id for message in rig.stored(run_id) if isinstance(message, ModelResponse) for call in message.tool_calls]


BARE, CORRECTED = Call(TOOL, {"keys": "0"}), Call(TOOL, {"keys": ["0"]})


@pytest.mark.postgres
def test_attack_a_write_with_a_bare_value_for_a_list_is_never_repaired_the_model_retries_and_the_run_completes(
        runtime_db, monkeypatch):
    rig, ran = _rig(runtime_db, monkeypatch, effect=EffectClass.WRITE_UNSAFE, card=False,
                    turns=[Turn(calls=(BARE,)), Turn(calls=(CORRECTED,)), Turn(text="done")])
    result = rig.execute()
    assert result.error is None
    run_id = result.lease.run_id
    assert rig.result(run_id).status.value == "completed"
    [refused, corrected] = _call_ids(rig, run_id)
    [retry] = _retries(rig, run_id)
    assert retry.tool_call_id == refused and "list_type" in str(retry.content), "the refusal is recorded as the model's retry"
    assert ran == [{"keys": ["0"]}], "only the model's corrected call ran"
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert (operation["tool_call_id"], operation["args"], operation["status"]) == (corrected, {"keys": ["0"]}, "succeeded"), (
        "nothing was stored or written for the refused call's form")


@pytest.mark.postgres
@pytest.mark.parametrize("effect", [EffectClass.WRITE_UNSAFE, EffectClass.READ])
def test_attack_a_call_that_asks_is_never_repaired_and_the_person_approves_the_corrected_calls_exact_arguments(
        runtime_db, monkeypatch, effect):
    rig, ran = _rig(runtime_db, monkeypatch, effect=effect, card=True,
                    turns=[Turn(calls=(BARE,)), Turn(calls=(CORRECTED,)), Turn(text="done")])
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    ids = _call_ids(rig, run_id)
    assert len(ids) == 2, "the bare form was refused with a retry and the model sent the corrected call"
    refused, corrected = ids
    [retry] = _retries(rig, run_id)
    assert retry.tool_call_id == refused, "the refused form got the model's retry, not a card"
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    assert approval["status"] == "pending"
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert (operation["tool_call_id"], operation["args"]) == (corrected, {"keys": ["0"]}), "the card shows what the model sent"
    decide(rig, run_id, ApprovalStatus.APPROVED)
    resume(rig, run_id)
    assert ran == [{"keys": ["0"]}]
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    assert approval["status"] == "consumed", "the approval was used by the call it was given for, never superseded"
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "succeeded", "not rejected by a guard violation"
    assert rig.result(run_id).status.value == "completed"


@pytest.mark.postgres
def test_a_read_that_asks_nothing_is_still_repaired_and_runs_once_without_a_retry(runtime_db, monkeypatch):
    rig, ran = _rig(runtime_db, monkeypatch, effect=EffectClass.READ, card=False, turns=[Turn(calls=(BARE,)), Turn(text="done")])
    result = rig.execute()
    assert result.error is None
    run_id = result.lease.run_id
    assert not _retries(rig, run_id)
    assert ran == [{"keys": ["0"]}], "the bare value ran as a one-item list"
    assert rig.result(run_id).status.value == "completed"


@pytest.mark.parametrize("effect,mcp,asks,applies", [
    (EffectClass.READ, False, False, True),
    (EffectClass.READ, True, False, False),        # an MCP read: its server, not us, decides what its arguments mean
    (EffectClass.READ, False, True, False),        # a read a person approves
    (EffectClass.READ, True, True, False),
    *[(effect, mcp, asks, False) for effect in EffectClass if effect is not EffectClass.READ
      for mcp in (False, True) for asks in (False, True)],
])
def test_the_repair_applies_only_to_a_read_that_is_not_an_mcp_call_and_asks_for_no_approval(effect, mcp, asks, applies):
    from agentogami.kernel.dispatch.arg_repair import repair_applies
    assert repair_applies(effect, mcp=mcp, asks=asks) is applies
