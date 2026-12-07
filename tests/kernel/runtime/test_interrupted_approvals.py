"""Review fixes W2 (H2-01, H2-02, C2-01; design §7.1, §7.4, §7.5): an approval card outlives a lost segment.

The worker dies (or loses its lease) after an ask's COMMIT and before the segment's `waiting_approval` end. The
scanner makes the run `interrupted`, a card may be decided meanwhile, and the person resumes. Design §7.5
("awaiting_approval | Pending: pause again"): the batch pauses again on the same cards, a card decided while the run
was interrupted waits for the rest of its batch (§7.1, §7.4: deferred results only once every approval in the batch
is decided), and the batch then goes on through its stored decisions, each approved call admitted once (I5).

Regression tests from the 2026-10-26 adversarial review's probes (`h2/test_h2_interrupted_ask.py` P1/P2 and
`c2/h2/test_c2_decided_batch_unresumable.py`).
"""
from __future__ import annotations

from dataclasses import replace

import httpx
import pytest

import ask_probe_tools  # noqa: F401
import runtime_probe_tools  # noqa: F401
from execute_harness import LOOK, Call, Rig, SimulatedCrash, Turn, spec
from test_dispatch_admission import authorize_rig
from test_runtime_recover import EXPIRED, scanner

from agentogami.contracts import AgentSpec, ApprovalStatus, EffectClass, LookupAbsent, RunStatus
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.approval_rows import set_approval_status
from agentogami.kernel.runtime import Runtime
from agentogami.kernel.state import SqlUnitOfWorkFactory

pytestmark = pytest.mark.postgres

WRITTEN = "WRITE EFFECT"  # what ask_probe_tools.write records for each actual effect


async def _absent(key, context):
    return LookupAbsent()


def _rig(db, monkeypatch, effect: EffectClass, calls: tuple[Call, ...], *, expires: str | None = None) -> Rig:
    binding = ask_probe_tools.write
    if effect is not EffectClass.WRITE_UNSAFE:
        update = {"effect": effect}
        if effect is EffectClass.WRITE_IDEMPOTENT:
            update["idempotency_window_s"] = 600.0
        else:
            update["lookup_outcome"] = _absent
        declaration = binding.spec.model_copy(update=update)
        binding = binding.model_copy(update={"spec": declaration, "fixtures": tuple(
            replace(fixture, spec=declaration) for fixture in binding.fixtures)})
        monkeypatch.setattr(ask_probe_tools, "write", binding)
    raw = spec(tools=("ask_probe_tools", "runtime_probe_tools"), profile="act").model_dump(mode="json")
    raw["policy"]["approvals"] = {"probe.write": {"reviewers": {"role": "supervisor", "not_requester": True}}}
    if expires is not None:
        raw["policy"]["approvals"]["probe.write"]["expires_after"] = expires
    rig = Rig(db, [Turn(calls=calls), Turn(text="done"), Turn(text="done again")],
              allowed_tools=frozenset({"probe.write", LOOK}), scopes=frozenset({"tools.write", "tools.read"}),
              agent=AgentSpec.model_validate(raw))
    authorize_rig(rig, monkeypatch)
    return rig


def _crash_before_waiting_end(rig: Rig, monkeypatch) -> str:
    """The batch's asks COMMIT, then the worker dies before `_end(waiting_approval)` stores the segment."""
    original = Runtime._end

    async def lost(runtime, step, status, *args, **kwargs):
        if status is RunStatus.WAITING_APPROVAL:
            raise SimulatedCrash("after the ask's COMMIT, before the waiting end")
        return await original(runtime, step, status, *args, **kwargs)

    monkeypatch.setattr(Runtime, "_end", lost)
    crashed = rig.execute()
    monkeypatch.setattr(Runtime, "_end", original)
    assert isinstance(crashed.error, SimulatedCrash), crashed.error
    run_id = crashed.lease.run_id

    async def recover(engine):
        rig.clock.advance(EXPIRED)
        return await scanner(engine, rig.client_id, rig.clock).recover(run_id)

    assert rig.db.run(recover) is RunStatus.INTERRUPTED
    return run_id


def _decide(rig: Rig, approval_id: str, status: ApprovalStatus) -> None:
    """The reviewer decides the card while the run is interrupted (the decide service has no run-status check)."""
    [row] = rig.db.rows("approvals", "approval_id = :a", {"a": approval_id})

    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(scope_of(rig.principal())) as uow:
            await set_approval_status(uow, approval_id, expected_revision=row["revision"], status=status,
                                      decided_by="reviewer", note=None, decided_at=rig.clock())
    rig.db.run(go)


def _resume(rig: Rig, run_id: str, *, decided: bool = False) -> BaseException | None:
    """The deployment's runtime: the person's explicit resume (or, `decided`, policy's callback after the last
    decision), then a new worker claims and executes the run."""

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as http_client:
            runtime = await rig.wired(engine, http_client)
            if decided:
                await runtime.approvals_decided(run_id, scope_of(rig.principal()))
            else:
                await runtime.resume(run_id, rig.principal())
            [lease] = await runtime.claim("worker-b", 1)
            assert lease.run_id == run_id
            try:
                await runtime.execute(lease)
            except (Exception, SimulatedCrash) as error:  # noqa: BLE001 - the test reads it
                return error
        return None

    return rig.db.run(go)


def _ops(rig: Rig, run_id: str) -> list[dict]:
    return rig.db.rows("operations", "run_id = :r ORDER BY tool_call_id", {"r": run_id})


@pytest.mark.parametrize("effect", [EffectClass.WRITE_UNSAFE, EffectClass.WRITE_IDEMPOTENT,
                                    EffectClass.WRITE_RECONCILABLE])
def test_an_interrupted_ask_pauses_again_on_its_pending_card(runtime_db, monkeypatch, effect) -> None:
    """H2-01: brain.build_agent's class (WRITE_RECONCILABLE) and WRITE_IDEMPOTENT were rejected "approval is not
    valid for this action", counted as a policy denial, and their card superseded."""
    rig = _rig(runtime_db, monkeypatch, effect, (Call("probe.write", {"key": "0"}),))
    run_id = _crash_before_waiting_end(rig, monkeypatch)
    [operation] = _ops(rig, run_id)
    [approval] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    assert (operation["status"], operation["effect"], approval["status"]) == (
        "awaiting_approval", effect.value, "pending")

    assert _resume(rig, run_id) is None
    result = rig.result(run_id)
    assert result.status is RunStatus.WAITING_APPROVAL
    assert result.pending_approvals == (approval["approval_id"],)
    assert _ops(rig, run_id) == [operation]  # the same request, deferred again: nothing written
    assert runtime_db.rows("approvals", "run_id = :r", {"r": run_id}) == [approval]
    assert runtime_db.run_row(run_id)["policy_denials"] == 0
    assert not [event for event in rig.events(run_id) if event["type"] == "tool.denied"]
    assert rig.probe.looked == [] and len(rig.census.requests) == 1

    # The card is still the person's to decide, and its approval runs the write once.
    _decide(rig, approval["approval_id"], ApprovalStatus.APPROVED)
    assert _resume(rig, run_id, decided=True) is None
    assert rig.result(run_id).status is RunStatus.COMPLETED
    assert rig.probe.looked == [("toolu_0_0", WRITTEN)]
    [done] = _ops(rig, run_id)
    assert done["status"] == "succeeded"
    assert runtime_db.rows("approvals", "run_id = :r", {"r": run_id})[0]["status"] == "consumed"


@pytest.mark.parametrize("effect,first", [
    (EffectClass.WRITE_UNSAFE, ApprovalStatus.APPROVED),
    (EffectClass.WRITE_IDEMPOTENT, ApprovalStatus.APPROVED),
    (EffectClass.WRITE_UNSAFE, ApprovalStatus.DENIED),
])
def test_an_interrupted_partly_decided_batch_waits_for_its_whole_batch(runtime_db, monkeypatch, effect, first) -> None:
    """H2-02: the decided card's call failed the run with GuardViolation (WRITE_UNSAFE) or ran before its batch was
    decided while its pending sibling was rejected (WRITE_IDEMPOTENT)."""
    rig = _rig(runtime_db, monkeypatch, effect, (Call("probe.write", {"key": "0"}), Call("probe.write", {"key": "1"})))
    run_id = _crash_before_waiting_end(rig, monkeypatch)
    decided, pending = _ops(rig, run_id)
    assert decided["status"] == pending["status"] == "awaiting_approval"
    _decide(rig, decided["approval_id"], first)

    assert _resume(rig, run_id) is None
    result = rig.result(run_id)
    assert result.status is RunStatus.WAITING_APPROVAL
    assert result.pending_approvals == (pending["approval_id"],)
    assert [op["status"] for op in _ops(rig, run_id)] == ["awaiting_approval", "awaiting_approval"]
    assert rig.probe.looked == []  # the approved call waits for its batch
    assert runtime_db.run_row(run_id)["policy_denials"] == 0

    _decide(rig, pending["approval_id"], ApprovalStatus.APPROVED)
    assert _resume(rig, run_id, decided=True) is None
    assert rig.result(run_id).status is RunStatus.COMPLETED
    statuses = {op["tool_call_id"]: op["status"] for op in _ops(rig, run_id)}
    approvals = {row["op_id"]: row["status"] for row in runtime_db.rows("approvals", "run_id = :r", {"r": run_id})}
    if first is ApprovalStatus.APPROVED:
        assert sorted(rig.probe.looked) == [("toolu_0_0", WRITTEN), ("toolu_0_1", WRITTEN)]
        assert statuses == {"toolu_0_0": "succeeded", "toolu_0_1": "succeeded"}
        assert set(approvals.values()) == {"consumed"}
    else:
        assert rig.probe.looked == [("toolu_0_1", WRITTEN)]
        assert statuses == {"toolu_0_0": "rejected", "toolu_0_1": "succeeded"}
        assert approvals == {decided["op_id"]: "denied", pending["op_id"]: "consumed"}


def test_a_decided_card_with_a_read_sibling_resumes_and_runs_once(runtime_db, monkeypatch) -> None:
    """C2-01: the batch's free read ran, but its result was never stored; once the card was decided, the explicit
    resume raised GuardViolation ("approval decisions do not cover the stored frontier") and the run, with its
    session, stayed interrupted."""
    rig = _rig(runtime_db, monkeypatch, EffectClass.WRITE_UNSAFE,
               (Call("probe.write", {"key": "0"}), Call(LOOK, {"key": "x"})))
    run_id = _crash_before_waiting_end(rig, monkeypatch)
    assert rig.probe.looked == [("toolu_0_1", "x")]
    [operation] = _ops(rig, run_id)
    _decide(rig, operation["approval_id"], ApprovalStatus.APPROVED)

    assert _resume(rig, run_id) is None
    # The batch went back to waiting with the read's result stored; its decided card resumes it at once.
    row = runtime_db.run_row(run_id)
    assert (row["status"], row["resume_requested"]) == ("waiting_approval", True)
    assert rig.probe.looked.count(("toolu_0_0", WRITTEN)) == 0

    async def claim_and_execute(engine):
        async with httpx.AsyncClient(transport=rig.census) as http_client:
            runtime = await rig.wired(engine, http_client)
            [lease] = await runtime.claim("worker-c", 1)
            await runtime.execute(lease)

    runtime_db.run(claim_and_execute)
    assert rig.result(run_id).status is RunStatus.COMPLETED
    assert rig.probe.looked.count(("toolu_0_0", WRITTEN)) == 1
    [done] = _ops(rig, run_id)
    assert done["status"] == "succeeded"
    assert runtime_db.rows("approvals", "run_id = :r", {"r": run_id})[0]["status"] == "consumed"


@pytest.mark.parametrize("effect", [EffectClass.WRITE_UNSAFE, EffectClass.WRITE_IDEMPOTENT])
def test_an_interrupted_card_past_its_expiry_ends_as_a_denial(runtime_db, monkeypatch, effect) -> None:
    """W2 review (design 7.5: an expired card gives a denial result): the card is still `pending` but past its
    `expires_at` when the run resumes, before the sweep expires it. It is deferred again, the sweep expires it, and
    the stored decision tells the model "Approval expired."; the run goes on, never failing with GuardViolation."""
    rig = _rig(runtime_db, monkeypatch, effect, (Call("probe.write", {"key": "0"}),), expires="1m")
    run_id = _crash_before_waiting_end(rig, monkeypatch)
    [operation] = _ops(rig, run_id)
    [approval] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    rig.clock.advance(60)
    assert approval["status"] == "pending" and approval["expires_at"] <= rig.clock()

    assert _resume(rig, run_id) is None
    assert rig.result(run_id).status is RunStatus.WAITING_APPROVAL

    async def sweep_then_run(engine):
        async with httpx.AsyncClient(transport=rig.census) as http_client:
            runtime = await rig.wired(engine, http_client)
            await runtime.sweep_approvals()
            [lease] = await runtime.claim("worker-c", 1)
            await runtime.execute(lease)

    runtime_db.run(sweep_then_run)
    assert rig.result(run_id).status is RunStatus.COMPLETED
    assert rig.probe.looked == []
    assert _ops(rig, run_id)[0]["status"] == "rejected"
    assert runtime_db.rows("approvals", "run_id = :r", {"r": run_id})[0]["status"] == "expired"
    assert "Approval expired." in rig.census.requests[-1].body.decode()
