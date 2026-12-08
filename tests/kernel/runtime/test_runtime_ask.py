"""03.03: durable asks through the governed SDK loop, on real Postgres."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest
import httpx
import ask_probe_tools  # noqa: F401
import runtime_probe_tools  # noqa: F401
from execute_harness import LOOK, Call, Outcome, Rig, SimulatedCrash, Turn, claim_child, spec
from runtime_harness import RuntimeDb
from sqlalchemy import func, select, update

from agentogami.contracts import AgentSpec, GuardViolation, NotFound, StateUnavailable, StaleGeneration
from agentogami.kernel.dispatch import ask_unit
from agentogami.kernel.events import outbox
from agentogami.kernel.state import tables
from agentogami.testing.census import Minted, ToolCensus

pytestmark = pytest.mark.postgres


def asking_rig(db: RuntimeDb, *, calls: int = 1, expires: str = "1h") -> Rig:
    raw = spec(profile="act").model_dump(mode="json")
    raw["policy"]["approvals"] = {
        LOOK: {"reviewers": {"role": "supervisor", "not_requester": True}, "expires_after": expires}
    }
    return Rig(db, [Turn(text="Review these calls", calls=tuple(
        Call(LOOK, {"key": str(n)}) for n in range(calls)
    )), Turn(text="must not ask again")], agent=AgentSpec.model_validate(raw))


@pytest.mark.parametrize("calls", [1, 3])
def test_ask_is_one_transaction_then_waiting_approval(runtime_db: RuntimeDb, calls: int) -> None:
    rig = asking_rig(runtime_db, calls=calls)
    outcome = rig.execute()
    assert outcome.error is None
    assert rig.probe.looked == []
    run_id = outcome.lease.run_id
    result = rig.result(run_id)  # a freshly constructed runtime, separate connection
    assert result.status.value == "waiting_approval"
    assert len(result.pending_approvals) == calls
    assert rig.probe.looked == []
    assert len(rig.census.requests) == 1
    run = runtime_db.run_row(run_id)
    assert run["lease_owner"] is None and run["lease_expires_at"] is None
    assert run["active_since"] is None
    operations = runtime_db.rows("operations", "run_id = :r", {"r": run_id})
    approvals = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    requests = [e for e in rig.events(run_id) if e["type"] == "approval.requested"]
    assert len(operations) == len(approvals) == len(requests) == calls
    assert {o["tool_call_id"] for o in operations} == {c["tool_call_id"] for c in rig.tool_calls(run_id)}
    for op in operations:
        [approval] = [a for a in approvals if a["op_id"] == op["op_id"]]
        assert op["status"] == "awaiting_approval" and op["idempotency_key"] is None
        assert approval["status"] == "pending" and approval["digest"] == op["digest"]
        assert approval["requested_by"] == rig.principal().subject_id
        assert approval["expires_at"] == min(rig.deadline, rig.clock() + timedelta(hours=1))
        assert approval["reviewers"]["roles"] == ["supervisor"]
        assert any(e["op_id"] == op["op_id"] and e["payload"]["approval_id"] == approval["approval_id"]
                   for e in requests)
    assert runtime_db.rows("run_segments", "run_id = :r", {"r": run_id})[0]["end_reason"] == "waiting_approval"
    before = run["active_time_s"]
    rig.clock.advance(300)
    assert rig.result(run_id).status.value == "waiting_approval"
    assert runtime_db.run_row(run_id)["active_time_s"] == before


def test_no_progress_stop_asks_the_person_who_started_the_run(runtime_db: RuntimeDb) -> None:
    same = Turn(calls=(Call(LOOK, {"key": "same"}),))
    rig = Rig(runtime_db, [same] * 5 + [Turn(text="never asked")])
    outcome = rig.execute()
    assert outcome.error is None
    run_id = outcome.lease.run_id
    assert rig.result(run_id).status.value == "waiting_approval"
    assert len(rig.probe.looked) == 4 and len(rig.census.requests) == 5
    [op] = runtime_db.rows("operations", "run_id = :r", {"r": run_id})
    [approval] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    assert op["reason"] == "no_progress" and op["tool_call_id"] == "toolu_4_0"
    assert approval["requested_by"] == rig.principal().subject_id
    assert approval["reviewers"] == {
        "roles": [], "count": 1, "not_requester": False, "subject_id": rig.principal().subject_id,
    }
    assert runtime_db.run_row(run_id)["stop_reason"] == "no_progress"


@pytest.mark.parametrize("point", ["committed-request", "waiting-finalization"])
def test_committed_no_progress_ask_survives_worker_recovery(
    runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch, point: str,
) -> None:
    """03.03 F1: only the committed stopped call re-defers after its transient tally is lost.

    The earlier pre-ask frontier window remains the explicit 03.07 carry.
    """
    from agentogami.kernel.runtime import Runtime
    from agentogami.kernel.runtime.execution import unanswered_calls
    from test_runtime_recover import resume_and_execute, returns_of

    async def repeat(_: Any) -> Turn:
        rig.clock.advance(1)
        return Turn(calls=(Call(LOOK, {"key": "same"}),))

    rig = Rig(runtime_db, [repeat] * 5 + [Turn(text="must never send a sixth request")])
    original_request, original_end = ask_unit.FencedApproval.request, Runtime._end

    async def lost_return(writer: Any, *args: Any, **kwargs: Any) -> Any:
        await original_request(writer, *args, **kwargs)  # real COMMIT, separately visible
        raise SimulatedCrash("after ask COMMIT, before ApprovalRequired")

    async def lost_finalization(runtime: Any, step: Any, status: Any, *args: Any, **kwargs: Any) -> None:
        assert status.value == "waiting_approval"
        raise SimulatedCrash("after ApprovalRequired, before waiting finalization")

    if point == "committed-request":
        monkeypatch.setattr(ask_unit.FencedApproval, "request", lost_return)
    else:
        monkeypatch.setattr(Runtime, "_end", lost_finalization)
    crashed = rig.execute()
    assert isinstance(crashed.error, SimulatedCrash)
    run_id = crashed.lease.run_id
    before = runtime_db.run_row(run_id)
    assert (before["status"], before["stop_reason"]) == ("running", "no_progress")
    [operation] = runtime_db.rows("operations", "run_id = :r", {"r": run_id})
    [approval] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    [event] = [e for e in rig.events(run_id) if e["type"] == "approval.requested"]
    assert operation["status"] == "awaiting_approval" and approval["status"] == "pending"
    assert operation["approval_id"] == event["payload"]["approval_id"] == approval["approval_id"]
    assert operation["tool_call_id"] == "toolu_4_0" and operation["reason"] == "no_progress"
    history, frontier = rig.messages(run_id), rig.tool_calls(run_id)
    assert unanswered_calls(rig.stored(run_id)) == ["toolu_4_0"]
    assert [call_id for call_id, _ in returns_of(rig.stored(run_id))] == [f"toolu_{n}_0" for n in range(4)]
    assert before["active_time_s"] == 4.0

    monkeypatch.setattr(ask_unit.FencedApproval, "request", original_request)
    monkeypatch.setattr(Runtime, "_end", original_end)
    recovered = resume_and_execute(rig, run_id)
    assert recovered.error is None
    result = rig.result(run_id)  # independently reconstructed runtime; was ValidationError
    assert result.status.value == "waiting_approval"
    assert result.pending_approvals == (approval["approval_id"],)
    assert rig.probe.looked == [(f"toolu_{n}_0", "same") for n in range(4)]
    assert len(rig.census.requests) == 5 and rig.counted(run_id) == 5
    assert runtime_db.rows("operations", "run_id = :r", {"r": run_id}) == [operation]
    assert runtime_db.rows("approvals", "run_id = :r", {"r": run_id}) == [approval]
    assert [e for e in rig.events(run_id) if e["type"] == "approval.requested"] == [event]
    assert rig.messages(run_id) == history and rig.tool_calls(run_id) == frontier
    after = runtime_db.run_row(run_id)
    assert after["lease_owner"] is None and after["lease_expires_at"] is None and after["active_since"] is None
    assert after["active_time_s"] == 4.0
    rig.clock.advance(30)
    assert rig.result(run_id).pending_approvals == (approval["approval_id"],)
    assert runtime_db.run_row(run_id)["active_time_s"] == 4.0


@pytest.mark.parametrize("attack", ["tenant", "client", "subject", "generation", "tool", "args",
                                    "reason", "reviewer", "uncommitted-call"])
def test_recovered_no_progress_ask_requires_its_exact_durable_binding(
    runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch, attack: str,
) -> None:
    from agentogami.contracts import LimitReached, ReviewerRule
    from agentogami.kernel.dispatch.prepare import action_digest, op_id_for
    from test_runtime_recover import resume_and_execute

    same = Turn(calls=(Call(LOOK, {"key": "same"}),))
    rig = Rig(runtime_db, [same] * 5 + [Turn(text="never sent")])
    request = ask_unit.FencedApproval.request

    async def crash(writer: Any, *args: Any, **kwargs: Any) -> Any:
        await request(writer, *args, **kwargs)
        raise SimulatedCrash("committed no-progress request")

    monkeypatch.setattr(ask_unit.FencedApproval, "request", crash)
    crashed = rig.execute()
    assert isinstance(crashed.error, SimulatedCrash)
    run_id = crashed.lease.run_id
    [approval] = runtime_db.rows("approvals", "run_id = :r", {"r": run_id})
    rejected = []

    async def attacked(writer: Any, deps: Any, prepared: Any, ask: Any, **kwargs: Any) -> Any:
        assert deps.tally.stop_result(prepared.call_key[1]) is None  # the new recovery path
        changed_deps, changed_prepared, changed_ask = deps, prepared, ask
        if attack in {"tenant", "client", "subject", "generation"}:
            identity = deps.identity
            if attack == "generation":
                identity = identity.model_copy(update={"generation": crashed.lease.generation})
            else:
                field = {"tenant": "tenant_id", "client": "client_id", "subject": "subject_id"}[attack]
                identity = identity.model_copy(update={"principal": identity.principal.model_copy(update={field: "alien"})})
            changed_deps = deps.model_copy(update={"identity": identity})
        elif attack in {"tool", "args"}:
            stored = prepared.model_dump(mode="json")
            tool = "alien.tool" if attack == "tool" else prepared.tool
            args = {"key": "alien"} if attack == "args" else stored["args"]
            changed_prepared = prepared.model_copy(update={
                "tool": tool, "args": args,
                "digest": action_digest(deps.identity.principal, tool=tool, version=prepared.tool_version,
                                        args=args, resource=prepared.resource_key, preconditions=stored["preconditions"]),
            })
        elif attack == "reason":
            changed_ask = ask.model_copy(update={"reason": "different request"})
        elif attack == "reviewer":
            changed_ask = ask.model_copy(update={"reviewers": ReviewerRule(roles=frozenset(), count=1, subject_id="alien")})
        else:
            call_key = (run_id, "uncommitted-call")
            changed_prepared = prepared.model_copy(update={"call_key": call_key, "op_id": op_id_for(call_key)})
        with pytest.raises({"tenant": NotFound, "client": NotFound,
                            "generation": StaleGeneration, "reason": LimitReached}.get(attack, GuardViolation)):
            await request(writer, changed_deps, changed_prepared, changed_ask, **kwargs)
        rejected.append(attack)
        return await request(writer, deps, prepared, ask, **kwargs)

    monkeypatch.setattr(ask_unit.FencedApproval, "request", attacked)
    recovered = resume_and_execute(rig, run_id)
    assert recovered.error is None and rejected == [attack]
    result = rig.result(run_id)
    assert result.status.value == "waiting_approval" and result.pending_approvals == (approval["approval_id"],)
    assert len(rig.probe.looked) == 4 and len(rig.census.requests) == 5
    assert len(runtime_db.rows("operations", "run_id = :r", {"r": run_id})) == 1
    assert runtime_db.rows("approvals", "run_id = :r", {"r": run_id}) == [approval]
    assert len([e for e in rig.events(run_id) if e["type"] == "approval.requested"]) == 1


async def _counts(uow: Any, run_id: str) -> tuple[int, int, int]:
    counts = []
    for table in (tables.operations, tables.approvals, tables.outbox_events):
        query = select(func.count()).select_from(table).where(table.c.run_id == run_id)
        if table is tables.outbox_events:
            query = query.where(table.c.type == "approval.requested")
        counts.append((await uow.session.execute(query)).scalar_one())
    return tuple(counts)


@pytest.mark.parametrize("point", ["operation", "approval", "outbox", "commit-ack"])
def test_ask_failure_at_each_write_is_atomic_and_never_executes(
    runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch, point: str,
) -> None:
    rig = asking_rig(runtime_db)
    reached = []
    original_insert, original_request = ask_unit.insert_operation, ask_unit.request
    original_flush = outbox._flush

    async def check_and_fail(uow: Any, run_id: str, at: str, expected: tuple[int, int, int]) -> None:
        assert await _counts(uow, run_id) == expected
        # A separate transaction cannot observe any part of the ask before COMMIT.
        async with ask_unit.SqlUnitOfWorkFactory(rig.probe.engine)(uow.scope) as reader:
            assert await _counts(reader, run_id) == (0, 0, 0)
        reached.append(at)
        raise RuntimeError("injected ask transaction failure")

    async def insert(uow: Any, prepared: Any, **kwargs: Any) -> Any:
        result = await original_insert(uow, prepared, **kwargs)
        if point == "operation":
            await check_and_fail(uow, prepared.call_key[0], point, (1, 0, 0))
        return result

    async def request(uow: Any, prepared: Any, ask: Any, **kwargs: Any) -> Any:
        result = await original_request(uow, prepared, ask, **kwargs)
        if point == "approval":
            await check_and_fail(uow, prepared.call_key[0], point, (1, 1, 0))
        if point == "commit-ack":
            real_commit = uow.session.commit

            async def lost_ack() -> None:
                await real_commit()  # The real database committed, only its acknowledgement is lost.
                reached.append(point)
                raise OSError("injected lost COMMIT acknowledgement")

            monkeypatch.setattr(uow.session, "commit", lost_ack)
        return result

    async def flush(uow: Any, queue: Any) -> None:
        # D272: the outbox INSERT is the unit's private final slot, after every ordinary before_commit hook, so a
        # hook can no longer see the event row. Fail right after the real final flush, still before COMMIT.
        await original_flush(uow, queue)
        asked = [draft for draft, _ in queue.events if draft.type == "approval.requested"]
        if point == "outbox" and asked:  # other units of the run (start, end) flush too: only the ask's is attacked
            await check_and_fail(uow, asked[0].run_id, point, (1, 1, 1))

    monkeypatch.setattr(ask_unit, "insert_operation", insert)
    monkeypatch.setattr(ask_unit, "request", request)
    monkeypatch.setattr(outbox, "_flush", flush)
    outcome = rig.execute()
    assert reached == [point]
    assert rig.probe.looked == [] and len(rig.census.requests) == 1
    run_id = outcome.lease.run_id
    if point == "commit-ack":
        assert isinstance(outcome.error, StateUnavailable) and outcome.error.commit_unknown
        assert runtime_db.run_row(run_id)["status"] == "running"  # no guessed rollback/finalization
        assert len(rig.result(run_id).pending_approvals) == 1
        expected = 1
    else:
        assert isinstance(outcome.error, RuntimeError)
        expected = 0
    for table in ("operations", "approvals"):
        assert len(runtime_db.rows(table, "run_id = :r", {"r": run_id})) == expected
    assert len([e for e in rig.events(run_id) if e["type"] == "approval.requested"]) == expected


@pytest.mark.parametrize("attack", ["tenant", "client", "subject", "generation"])
def test_ask_request_requires_authenticated_scope_and_current_fence(
    runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch, attack: str,
) -> None:
    rig = asking_rig(runtime_db)
    request = ask_unit.FencedApproval.request

    async def attacked(writer: Any, deps: Any, prepared: Any, ask: Any, **kwargs: Any) -> Any:
        identity = deps.identity
        if attack == "generation":
            identity = identity.model_copy(update={"generation": identity.generation + 1})
        else:
            field = {"tenant": "tenant_id", "client": "client_id", "subject": "subject_id"}[attack]
            identity = identity.model_copy(update={"principal": identity.principal.model_copy(update={field: "alien"})})
        return await request(writer, deps.model_copy(update={"identity": identity}), prepared, ask, **kwargs)

    monkeypatch.setattr(ask_unit.FencedApproval, "request", attacked)
    outcome = rig.execute()
    assert isinstance(outcome.error, {"generation": StaleGeneration, "subject": GuardViolation}.get(attack, NotFound))
    assert rig.probe.looked == []
    for table in ("operations", "approvals"):
        assert runtime_db.rows(table, "run_id = :r", {"r": outcome.lease.run_id}) == []
    assert not [e for e in rig.events(outcome.lease.run_id) if e["type"] == "approval.requested"]


def test_ask_concurrent_same_logical_call_creates_one_request(
    runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = asking_rig(runtime_db)
    request = ask_unit.FencedApproval.request
    answers = []

    async def twice(writer: Any, deps: Any, prepared: Any, ask: Any, **kwargs: Any) -> Any:
        first, second = await asyncio.gather(request(writer, deps, prepared, ask, **kwargs),
                                             request(writer, deps, prepared, ask, **kwargs))
        answers.extend((first, second))
        return first

    monkeypatch.setattr(ask_unit.FencedApproval, "request", twice)
    outcome = rig.execute()
    assert outcome.error is None
    assert len(answers) == 2 and answers[0] == answers[1]
    assert len(rig.result(outcome.lease.run_id).pending_approvals) == 1
    assert len([e for e in rig.events(outcome.lease.run_id) if e["type"] == "approval.requested"]) == 1
    assert rig.probe.looked == []


@pytest.mark.parametrize("expires", ["1s", "1d"])
def test_write_ask_binds_prepared_action_and_never_authorizes_a_connector(
    runtime_db: RuntimeDb, expires: str,
) -> None:
    raw = spec(tools=("ask_probe_tools",), profile="act").model_dump(mode="json")
    raw["policy"]["approvals"] = {"probe.write": {"reviewers": {"role": "reviewer", "not_requester": True}, "expires_after": expires}}
    census = ToolCensus()
    rig = Rig(runtime_db, [Turn(calls=(Call("probe.write", {"key": "resource"}),))],
              allowed_tools=frozenset({"probe.write"}), scopes=frozenset({"tools.write"}),
              agent=AgentSpec.model_validate(raw), observer=census)
    rig.deadline = rig.clock() + timedelta(seconds=20)
    outcome = rig.execute()
    assert outcome.error is None
    assert rig.result(outcome.lease.run_id).status.value == "waiting_approval"
    [op] = runtime_db.rows("operations", "run_id = :r", {"r": outcome.lease.run_id})
    [approval] = runtime_db.rows("approvals", "run_id = :r", {"r": outcome.lease.run_id})
    assert (op["args"], op["resource_key"], op["effect"]) == ({"key": "resource"}, "probe:resource", "write_unsafe")
    assert op["digest"] == approval["digest"] and op["tool_version"] == approval["tool_version"] == "1"
    assert approval["expires_at"] == rig.clock() + timedelta(seconds=1 if expires == "1s" else 20)
    assert (op["idempotency_key"], op["generation"], op["admitted_at"]) == (None, None, None)
    assert rig.probe.looked == [] and census.of(Minted) == []


@pytest.mark.parametrize("kind", ["trigger", "service", "child"])
def test_no_progress_automatic_and_child_runs_stop_directly(runtime_db: RuntimeDb, kind: str) -> None:
    class AutomaticRig(Rig):
        def principal(self) -> Any:
            principal = super().principal()
            return principal if kind == "child" else principal.model_copy(update={"kind": kind})

    same = Turn(calls=(Call(LOOK, {"key": "same"}),))
    rig = AutomaticRig(runtime_db, [same] * 5 + [Turn(text="never asked")])

    if kind == "child":
        async def go(engine: Any) -> Outcome:
            async with httpx.AsyncClient(transport=rig.census) as client:
                runtime = await rig.wired(engine, client)
                parent = await runtime.start(rig.principal(), rig.session_id, "parent", "parent-key")
                [parent_lease] = await runtime.claim("parent-worker", 1)
                assert parent_lease.run_id == parent
                lease = await claim_child(runtime, parent_lease, "child")
                await runtime.execute(lease)
                return Outcome(lease, None)
        outcome = runtime_db.run(go)
    else:
        outcome = rig.execute()
    assert outcome.error is None
    result = rig.result(outcome.lease.run_id)
    assert (result.status.value, result.limit_reason.value) == ("limit_reached", "no_progress")
    assert result.pending_approvals == ()
    assert len(rig.probe.looked) == 4


@pytest.mark.parametrize("stop", ["cancelled", "deadline", "active_time", "tool_calls"])
def test_ask_never_clears_a_different_stop(
    runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch, stop: str,
) -> None:
    rig = asking_rig(runtime_db)
    request = ask_unit.FencedApproval.request

    async def stopped(writer: Any, deps: Any, prepared: Any, ask: Any, **kwargs: Any) -> Any:
        values = {"cancel_requested": True} if stop == "cancelled" else (
            {"deadline": rig.clock(), "scope": {**deps.scope.model_dump(mode="json"),
                                                "deadline": rig.clock().isoformat()}} if stop == "deadline" else (
                {"active_time_s": 600.0} if stop == "active_time" else {"stop_reason": "tool_calls"}
            )
        )
        async with rig.probe.engine.begin() as connection:
            await connection.execute(update(tables.runs).where(tables.runs.c.run_id == deps.identity.run_id)
                                     .values(**values))
        return await request(writer, deps, prepared, ask, **kwargs)

    monkeypatch.setattr(ask_unit.FencedApproval, "request", stopped)
    outcome = rig.execute()
    assert outcome.error is None
    result = rig.result(outcome.lease.run_id)
    assert result.pending_approvals == () and rig.probe.looked == []
    assert result.status.value == ("cancelled" if stop == "cancelled" else "limit_reached")
    if stop != "cancelled":
        assert result.limit_reason.value == stop


def test_subject_review_rule_cannot_widen_role_or_requester_restrictions() -> None:
    from pydantic import ValidationError
    from agentogami.contracts import ReviewerRule

    for fields in ({"roles": {"supervisor"}, "count": 1}, {"roles": set(), "count": 2},
                   {"roles": set(), "count": 1, "not_requester": True}):
        with pytest.raises(ValidationError):
            ReviewerRule(subject_id="u1", **fields)


def test_pending_ask_remains_a_refusal_when_policy_no_longer_asks(
    runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic_ai import ApprovalRequired
    from agentogami.kernel.dispatch import KernelToolCapability

    rig = asking_rig(runtime_db)
    wrap = KernelToolCapability.wrap_tool_execute
    replayed = []

    async def replay(capability: Any, context: Any, **kwargs: Any) -> Any:
        try:
            return await wrap(capability, context, **kwargs)
        except ApprovalRequired:
            saved = capability.policy
            capability.policy = None
            try:
                replayed.append(await wrap(capability, context, **kwargs))
            finally:
                capability.policy = saved
            raise

    monkeypatch.setattr(KernelToolCapability, "wrap_tool_execute", replay)
    outcome = rig.execute()
    assert outcome.error is None
    assert replayed  # the same logical call really reached dispatch again
    assert rig.probe.looked == []
    # The second call was refused and its operation rejected. It cannot form a
    # valid deferred frontier; 03.08 closes its remaining pending approval too.
    result = rig.result(outcome.lease.run_id)
    assert result.status.value == "failed" and result.pending_approvals == ()
    assert runtime_db.rows("approvals", "run_id=:r", {"r": outcome.lease.run_id})[0]["status"] == "superseded"
    assert runtime_db.rows("operations", "run_id=:r", {"r": outcome.lease.run_id})[0]["status"] == "rejected"


def test_ask_preserves_completed_pairs_beside_the_complete_deferred_frontier(runtime_db: RuntimeDb) -> None:
    from pydantic_ai.messages import ToolReturnPart
    from agentogami.kernel.runtime.execution import unanswered_calls

    raw = spec(tools=("runtime_probe_tools", "ask_probe_tools"), profile="act").model_dump(mode="json")
    raw["policy"]["approvals"] = {"probe.write": {"reviewers": {"role": "reviewer", "not_requester": True}}}
    rig = Rig(runtime_db, [Turn(calls=(Call(LOOK, {"key": "safe"}),
                                     Call("probe.write", {"key": "one"}),
                                     Call("probe.write", {"key": "two"})))],
              allowed_tools=frozenset({LOOK, "probe.write"}), scopes=frozenset({"tools.read", "tools.write"}),
              agent=AgentSpec.model_validate(raw))
    outcome = rig.execute()
    assert outcome.error is None
    run_id = outcome.lease.run_id
    assert rig.probe.looked == [("toolu_0_0", "safe")]
    assert len(rig.result(run_id).pending_approvals) == 2
    assert unanswered_calls(rig.stored(run_id)) == ["toolu_0_1", "toolu_0_2"]
    returns = [part.tool_call_id for message in rig.stored(run_id) for part in message.parts
               if isinstance(part, ToolReturnPart)]
    assert returns == ["toolu_0_0"]
    assert {call["tool_call_id"] for call in rig.tool_calls(run_id)} == {"toolu_0_0", "toolu_0_1", "toolu_0_2"}


@pytest.mark.parametrize("change", ["digest", "reviewer", "reason"])
def test_replayed_ask_cannot_change_its_committed_binding(
    runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    from agentogami.contracts import ReviewerRule

    rig = asking_rig(runtime_db)
    request = ask_unit.FencedApproval.request
    rejected = []

    async def changed(writer: Any, deps: Any, prepared: Any, ask: Any, **kwargs: Any) -> Any:
        approval = await request(writer, deps, prepared, ask, **kwargs)
        if change == "digest":
            prepared = prepared.model_copy(update={"digest": "0" * 64})
        elif change == "reviewer":
            ask = ask.model_copy(update={"reviewers": ReviewerRule(roles={"alien"}, count=1)})
        else:
            ask = ask.model_copy(update={"reason": "different request"})
        with pytest.raises(GuardViolation):
            await request(writer, deps, prepared, ask, **kwargs)
        rejected.append(change)
        return approval

    monkeypatch.setattr(ask_unit.FencedApproval, "request", changed)
    outcome = rig.execute()
    assert outcome.error is None and rejected == [change]
    assert len(rig.result(outcome.lease.run_id).pending_approvals) == 1
    assert len([e for e in rig.events(outcome.lease.run_id) if e["type"] == "approval.requested"]) == 1
    assert rig.probe.looked == []
