"""T03.28/P6 and test_hitl ports (native unknown-effect probe, 05.74): real stored approval, exact args and unsafe effects.

The default tool approval requirement is exercised with an explicitly configured
reviewer role. An absent reviewer policy must fail closed, never appoint the requester.
"""

import pytest
import p6_unknown_probe_tools as probe
import httpx
from pydantic_ai.messages import ToolReturnPart

from agentogami.contracts import AgentSpec, Conflict, ConflictKind, NotFound, RunStatus
from agentogami.kernel.compose.tools import collect_bindings
from agentogami.kernel.policy.authority import ONE_CALL
from agentogami.kernel.policy.decisions import ApprovalDecisions, DecisionConflict
from agentogami.kernel.state import SqlUnitOfWorkFactory
from execute_harness import Call, Rig, Turn, spec
from test_dispatch_admission import authorize_rig, resume

pytestmark = pytest.mark.postgres


def unknown_rig(db, monkeypatch, *, turns=None, reviewer=True, name="unknown_note", expires=None):
    probe.calls.clear()
    monkeypatch.setattr(probe, "failure", None)
    raw = spec(tools=("p6_unknown_probe_tools",), profile="act").model_dump(mode="json")
    rule = {"reviewers": {"role": "supervisor", "not_requester": True}}
    # The module's unknown-effect `unknown_note` asks on every call, so a spec with a reviewer rule names it too
    #. `reviewer=False` is the missing-reviewer case itself: `validate` would refuse it, and what these tests
    # pin is the runtime's own fail-closed denial, so the rule is off there.
    raw["policy"]["approvals"] = ({"unknown_note": rule, name: rule} if reviewer else {})
    if not reviewer:
        from agentogami.kernel.compose import validation
        monkeypatch.setattr(validation, "_RULES", tuple(r for r in validation._RULES if r[0] != "write-without-reviewer"))
    if expires is not None:
        raw["policy"]["approvals"][name]["expires_after"] = expires
    rig = Rig(db, turns or [Turn(calls=(Call(name, {"text": "n"}),)), Turn(text="done")],
              allowed_tools=frozenset({name}), scopes=frozenset({"tools.read", "tools.write"}),
              agent=AgentSpec.model_validate(raw))
    return rig, authorize_rig(rig, monkeypatch)


def review(rig, authority, run_id, decision="approve", *, note=None):
    approval = rig.db.rows("approvals", "run_id=:r AND status='pending'", {"r": run_id})[0]

    async def go(engine):
        async def decided(run, scope):
            pass  # The test resumes explicitly, as an independently reconstructed runtime.

        service = ApprovalDecisions(SqlUnitOfWorkFactory(engine), authority,
            tools=tuple(b.spec for b in collect_bindings(rig.agent.tools.modules)),
            clock=rig.clock, approvals_decided=decided)
        # The authenticated host actor is refreshed by decide; the test must not
        # resolve it through the same authority callback it is trying to break.
        actor = rig.principal().model_copy(update={"subject_id": "reviewer"})
        return await service.decide(approval["approval_id"], actor, decision, approval["revision"], note)

    return rig.db.run(go)


def test_p6_unclassified_tool_asked_every_call(runtime_db, monkeypatch):
    """An unclassified (UNKNOWN-effect) tool is asked on every call: two calls need two separate decisions."""
    rig, authority = unknown_rig(runtime_db, monkeypatch, turns=[
        Turn(calls=(Call("unknown_note", {"text": "n"}),)),
        Turn(calls=(Call("unknown_note", {"text": "n"}),)), Turn(text="done"),
    ])
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    assert rig.result(run_id).status.value == "waiting_approval"
    assert probe.calls == []
    [pending] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert (pending["effect"], pending["resource_key"], pending["args"]) == (
        "unknown", "unknown:unclassified", {"text": "n"})
    assert pending["status"] == "awaiting_approval" and pending["idempotency_key"] is None
    with pytest.raises(DecisionConflict):
        review(rig, authority, run_id, "approve_for_session")
    assert runtime_db.rows("session_grants", "session_id=:s", {"s": rig.session_id}) == []
    review(rig, authority, run_id)
    resume(rig, run_id)
    assert rig.result(run_id).status.value == "waiting_approval"
    assert probe.calls == [("toolu_0_0", "n")]
    approvals = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    assert sorted(a["status"] for a in approvals) == ["consumed", "pending"]
    assert len({a["digest"] for a in approvals}) == 1  # same exact action still needs new consent
    assert len({a["op_id"] for a in approvals}) == 2
    review(rig, authority, run_id)
    resume(rig, run_id)
    assert rig.result(run_id).status.value == "completed"
    assert probe.calls == [("toolu_0_0", "n"), ("toolu_1_0", "n")]
    assert {o["status"] for o in runtime_db.rows("operations", "run_id=:r", {"r": run_id})} == {"succeeded"}
    assert {a["status"] for a in runtime_db.rows("approvals", "run_id=:r", {"r": run_id})} == {"consumed"}


@pytest.mark.parametrize("failure", ["exception", "error-result"])
def test_p6_unknown_error_after_invocation_is_unknown_and_blocks_next_send(runtime_db, monkeypatch, failure):
    """An exception/error says nothing about an unclassified tool's external effect."""
    rig, authority = unknown_rig(runtime_db, monkeypatch, turns=[
        Turn(calls=(Call("unknown_note", {"text": "one"}), Call("unknown_note", {"text": "two"}))),
        Turn(text="done"),
    ])
    run_id = rig.execute().lease.run_id
    review(rig, authority, run_id)
    review(rig, authority, run_id)
    monkeypatch.setattr(probe, "failure", failure)
    resume(rig, run_id)
    operations = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert sorted(o["status"] for o in operations) == ["rejected", "unknown"]
    assert {o["effect"] for o in operations} == {"unknown"}
    assert len(probe.calls) == 1
    assert len([e for e in rig.events(run_id) if e["type"] == "operation.attempt"]) == 1


@pytest.mark.parametrize("decision,status", [("deny", "denied"), ("request_changes", "superseded"),
                                              ("expire", "approved")])
def test_hitl_port_stored_refusal_preserves_pair_and_never_invokes(runtime_db, monkeypatch, decision, status):
    """The retired HITL reject/respond/edit/timeout outcomes are now deny/request-changes/expiry, never edited execution."""
    rig, authority = unknown_rig(runtime_db, monkeypatch, expires="1s")
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    note = "Use the reviewed destination."
    review(rig, authority, run_id, "approve" if decision == "expire" else decision,
           note=None if decision == "expire" else note)
    if decision == "expire":
        rig.clock.advance(1)
    resume(rig, run_id)
    assert probe.calls == []
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    assert approval["status"] == status
    [returned] = [p for m in rig.stored(run_id) for p in m.parts if isinstance(p, ToolReturnPart)]
    assert returned.tool_call_id == "toolu_0_0"
    if decision == "expire":
        assert rig.clock() >= approval["expires_at"]  # scanner expiry transitions are 03.18
    else:
        # the person's note reaches the model whole and as theirs, with what they did; bare, it read as the platform's refusal
        did = f"declined it. {ONE_CALL}" if decision == "deny" else "asked for changes instead of approving it."
        assert returned.content == ("This call did not run. Its approval card was shown, and the person who read it "
                                    f"{did} Their own words, not a rule of the platform: {note}")
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["args"] == {"text": "n"}
    assert not [e for e in rig.events(run_id) if e["type"] == "operation.attempt"]


@pytest.mark.parametrize("reviewer", [False, True])
def test_hitl_port_missing_or_broken_reviewer_never_executes(runtime_db, monkeypatch, reviewer, caplog):
    rig, authority = unknown_rig(runtime_db, monkeypatch, reviewer=reviewer)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    if reviewer:
        authority.missing = True
        with pytest.raises(NotFound):
            review(rig, authority, run_id)
        assert rig.result(run_id).status.value == "waiting_approval"
    else:
        assert runtime_db.rows("approvals", "run_id=:r", {"r": run_id}) == []
        assert "required approval has no configured reviewer policy" in caplog.text
    assert probe.calls == []
    assert not [e for e in rig.events(run_id) if e["type"] == "operation.attempt"]


@pytest.mark.parametrize("gated", [False, True])
def test_hitl_port_explicit_read_is_free_unless_policy_always_gates_name(runtime_db, monkeypatch, gated):
    rig, authority = unknown_rig(runtime_db, monkeypatch, name="read_peek", reviewer=gated)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    if gated:
        assert probe.calls == []
        assert rig.result(run_id).status.value == "waiting_approval"
        review(rig, authority, run_id)
        resume(rig, run_id)
    else:
        assert runtime_db.rows("operations", "run_id=:r", {"r": run_id}) == []
        assert runtime_db.rows("approvals", "run_id=:r", {"r": run_id}) == []
    assert probe.calls == [("toolu_0_0", "n")]
    assert rig.result(run_id).status.value == "completed"


def test_p6_crash_after_send_cannot_blindly_resume_unknown_effect(runtime_db, monkeypatch):
    """Reuse the existing durable fault boundary; scanner/reconciliation is 03.16-18."""
    from agentogami.kernel.dispatch.admission import Admission
    from agentogami.kernel.runtime.lifecycle import LEASE_S
    from execute_harness import SimulatedCrash

    rig, authority = unknown_rig(runtime_db, monkeypatch)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    review(rig, authority, run_id)
    original = Admission.outcome

    async def crash_before_outcome(*args, settlements=None):
        assert settlements is not None
        raise SimulatedCrash("unknown-effect send landed; process died before outcome COMMIT")

    monkeypatch.setattr(Admission, "outcome", crash_before_outcome)
    with pytest.raises(SimulatedCrash):
        resume(rig, run_id)
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert (operation["status"], operation["effect"], operation["resource_key"]) == (
        "admitted", "unknown", "unknown:unclassified")
    assert probe.calls == [("toolu_0_0", "n")]
    monkeypatch.setattr(Admission, "outcome", original)

    async def recover(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            rig.clock.advance(LEASE_S + 1)
            assert await runtime.recover(run_id) is RunStatus.INTERRUPTED
            # Resume now validates unresolved outcomes before claiming a replacement;
            # the earlier refusal must still prevent any blind resend.
            with pytest.raises(Conflict) as refused:
                await runtime.resume(run_id, rig.principal())
            assert refused.value.kind is ConflictKind.RESOLVE_FIRST

    runtime_db.run(recover)
    assert probe.calls == [("toolu_0_0", "n")]
    assert len(rig.census.requests) == 1
    assert len([e for e in rig.events(run_id) if e["type"] == "operation.attempt"]) == 1
    [after] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert after["status"] == "admitted"  # class-based reconciliation/scanner is 03.11/16-18


def test_p6_unknown_resource_blocks_a_different_run(runtime_db, monkeypatch):
    """The coarse key is a real tenant/client fence, not just approval display text: a card that was already open when the
    earlier write lost its outcome, and is approved after it, runs nothing."""
    first, authority = unknown_rig(runtime_db, monkeypatch)
    first_id = first.execute().lease.run_id
    second, _ = unknown_rig(runtime_db, monkeypatch)
    second.client_id = first.client_id
    second_id = second.execute().lease.run_id
    review(first, authority, first_id)
    monkeypatch.setattr(probe, "failure", "error-result")
    resume(first, first_id)
    assert probe.calls == [("toolu_0_0", "n")]
    [unknown] = runtime_db.rows("operations", "run_id=:r", {"r": first_id})
    assert unknown["status"] == "unknown"

    probe.calls.clear()
    review(second, authority, second_id)
    resume(second, second_id)
    [rejected] = runtime_db.rows("operations", "run_id=:r", {"r": second_id})
    assert rejected["status"] == "rejected"
    assert rejected["resource_key"] == unknown["resource_key"] == "unknown:unclassified"
    assert "This action is paused" in rejected["reason"]
    assert probe.calls == []
    assert not [e for e in second.events(second_id) if e["type"] == "operation.attempt"]
    # Review H2-04: a blocked resource is told to the model, never counted as a policy denial.
    assert runtime_db.run_row(second_id)["policy_denials"] == 0
    assert not [e for e in second.events(second_id) if e["type"] == "tool.denied"]


def test_a_call_on_a_resource_with_an_unknown_write_asks_nobody_and_its_refusal_is_recorded(runtime_db, monkeypatch):
    """An approval could not make the call run, so none is asked: the model is told in plain words, nothing is sent, and the run
    goes on to its answer instead of waiting for a person."""
    first, authority = unknown_rig(runtime_db, monkeypatch)
    first_id = first.execute().lease.run_id
    review(first, authority, first_id)
    monkeypatch.setattr(probe, "failure", "error-result")
    resume(first, first_id)
    [unknown] = runtime_db.rows("operations", "run_id=:r", {"r": first_id})
    assert unknown["status"] == "unknown"

    second, _ = unknown_rig(runtime_db, monkeypatch)  # resets the call probe
    second.client_id = first.client_id
    ran = second.execute()
    assert ran.error is None
    second_id = ran.lease.run_id
    assert second.result(second_id).status.value == "completed"
    assert runtime_db.rows("approvals", "run_id=:r", {"r": second_id}) == []
    assert runtime_db.rows("operations", "run_id=:r", {"r": second_id}) == [] and probe.calls == []
    [refused] = [e for e in second.events(second_id) if e["type"] == "operation.rejected"]
    assert refused["payload"]["tool"] == unknown["tool"] and "This action is paused" in refused["payload"]["reason"]
    [returned] = [p for m in second.stored(second_id) for p in m.parts if isinstance(p, ToolReturnPart)]
    assert "This action is paused" in str(returned.content) and "reconcil" not in str(returned.content)
    assert runtime_db.run_row(second_id)["policy_denials"] == 0
    assert not [e for e in second.events(second_id) if e["type"] in ("tool.denied", "approval.requested")]
