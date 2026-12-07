"""03.05: stored decisions and fenced worker ownership, real Postgres and SDK."""

from __future__ import annotations

import asyncio

import httpx
import pytest
import approval_resume_probe_tools
from sqlalchemy import update, delete, insert
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.tools import ToolApproved

from agentogami.contracts import (
    AgentSpec, ApprovalStatus, Conflict, GuardViolation, NotFound, RunFence, Scope, StateUnavailable, StaleGeneration,
)
from agentogami.kernel.policy.approval_rows import set_approval_status
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.kernel.state import tables
from runtime_harness import RuntimeDb
from test_runtime_ask import asking_rig
from execute_harness import LOOK, Call, Rig, Turn, spec

pytestmark = pytest.mark.postgres


def decide(rig, run_id: str, status: ApprovalStatus = ApprovalStatus.DENIED) -> None:
    """Stored policy decisions on authentic asks; 03.04 tests the reviewer service."""
    rows = rig.db.rows("approvals", "run_id = :r", {"r": run_id})
    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(scope_of(rig.principal())) as uow:
            for row in rows:
                await set_approval_status(uow, row["approval_id"], expected_revision=row["revision"],
                                          status=status, decided_by=row["reviewers"].get("subject_id") or "reviewer",
                                          note="Use the staging account.",
                                          decided_at=rig.clock())
    rig.db.run(go)


@pytest.mark.law("L8")
def test_resume_from_stored_decisions_one_claim_wins(runtime_db: RuntimeDb) -> None:
    rig = asking_rig(runtime_db)
    initial = rig.execute()
    assert initial.error is None
    run_id = initial.lease.run_id
    decide(rig, run_id)

    async def race(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            with pytest.raises(TypeError):
                await runtime.resume(run_id, rig.principal(), history=[], args={"key": "forged"})
            await asyncio.gather(runtime.resume(run_id, rig.principal()),
                                 runtime.resume(run_id, rig.principal()))
            groups = await asyncio.gather(runtime.claim("first", 1), runtime.claim("second", 1))
            leases = [lease for group in groups for lease in group]
            assert len(leases) == 1
            [lease] = leases
            assert lease.generation == initial.lease.generation + 1
            assert lease.segment_id != initial.lease.segment_id
            async with SqlUnitOfWorkFactory(engine)(lease.scope) as uow:
                with pytest.raises(StaleGeneration):
                    await runtime.fence(uow, RunFence(run_id=run_id, generation=initial.lease.generation))
            await runtime.execute(lease)
    runtime_db.run(race)
    assert rig.result(run_id).status.value == "completed"
    assert rig.probe.looked == []
    assert len(rig.census.requests) == 2
    assert "Use the staging account." in rig.census.requests[-1].body.decode()
    assert len(runtime_db.segments(run_id)) == 2
    assert [entry[0] for entry in rig.rejector.calls] == [run_id]


@pytest.mark.parametrize("mutation", ["index", "oversized-note"])
def test_resume_refuses_corrupt_frontier_location_and_unbounded_reason(runtime_db: RuntimeDb, mutation: str) -> None:
    rig = asking_rig(runtime_db)
    initial = rig.execute()
    assert initial.error is None
    run_id = initial.lease.run_id
    decide(rig, run_id)
    if mutation == "index":
        runtime_db.execute(update(tables.message_tool_calls).where(tables.message_tool_calls.c.run_id == run_id)
                           .values(message_idx=0))
    else:
        runtime_db.execute(update(tables.approvals).where(tables.approvals.c.run_id == run_id)
                           .values(note="x" * 501))
    before = runtime_db.run_row(run_id)

    async def refused(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            with pytest.raises(GuardViolation):
                await runtime.resume(run_id, rig.principal())
    runtime_db.run(refused)
    assert runtime_db.run_row(run_id) == before
    assert len(rig.census.requests) == 1 and rig.probe.looked == []


@pytest.mark.parametrize("status", [ApprovalStatus.DENIED, ApprovalStatus.SUPERSEDED, ApprovalStatus.EXPIRED])
@pytest.mark.law("L8")
def test_stored_denial_resumes_mixed_frontier_without_repeating_completed_pair(runtime_db: RuntimeDb, status) -> None:
    raw = spec(tools=("runtime_probe_tools", "ask_probe_tools"), profile="act").model_dump(mode="json")
    raw["policy"]["approvals"] = {"probe.write": {"reviewers": {"role": "supervisor", "not_requester": True}}}
    rig = Rig(runtime_db, [Turn(calls=(Call(LOOK, {"key": "safe"}), Call("probe.write", {"key": "one"}),
                                     Call("probe.write", {"key": "two"}))), Turn(text="Changes noted.")],
              allowed_tools=frozenset({LOOK, "probe.write"}), scopes=frozenset({"tools.read", "tools.write"}),
              agent=AgentSpec.model_validate(raw))
    initial = rig.execute()
    assert initial.error is None
    run_id = initial.lease.run_id
    original = rig.messages(run_id)
    decide(rig, run_id, status)

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            await runtime.approvals_decided(run_id, scope_of(rig.principal()))
            [lease] = await runtime.claim("worker", 1)
            await runtime.execute(lease)
            await runtime.approvals_decided(run_id, scope_of(rig.principal()))  # callback replay
            assert await runtime.claim("duplicate", 1) == []
    runtime_db.run(go)
    assert rig.messages(run_id)[:len(original)] == original
    returns = [part for msg in rig.stored(run_id) for part in msg.parts if isinstance(part, ToolReturnPart)]
    assert [part.tool_call_id for part in returns].count("toolu_0_0") == 1
    assert {part.tool_call_id for part in returns} == {"toolu_0_0", "toolu_0_1", "toolu_0_2"}
    assert all(part.content == "Use the staging account." for part in returns if part.tool_call_id != "toolu_0_0")
    assert rig.probe.looked == [("toolu_0_0", "safe")]
    assert len(rig.census.requests) == 2 and rig.result(run_id).status.value == "completed"


def test_stored_approval_reenters_real_dispatch_without_admission_bypass(runtime_db: RuntimeDb, monkeypatch) -> None:
    from agentogami.kernel.dispatch import KernelToolCapability
    from agentogami.kernel.runtime.approval_resume import stored_decisions

    rig = asking_rig(runtime_db)
    initial = rig.execute()
    assert initial.error is None
    run_id = initial.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    real = KernelToolCapability.wrap_tool_execute
    entered = []

    async def observe(capability, ctx, **kwargs):
        entered.append((ctx.deps.identity.run_id, ctx.tool_call_approved, dict(kwargs["args"])))
        return await real(capability, ctx, **kwargs)
    monkeypatch.setattr(KernelToolCapability, "wrap_tool_execute", observe)

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            await runtime.resume(run_id, rig.principal())
            [lease] = await runtime.claim("worker", 1)
            async with SqlUnitOfWorkFactory(engine)(lease.scope) as uow:
                run = await runtime.fence(uow, lease.fence)
                messages, _ = await runtime._own_messages(uow, run_id)
                deferred = await stored_decisions(uow, run, messages, rig.clock(), runtime._approval_binding,
                                                  spec_ref=runtime._spec_ref, required=True)
                assert deferred.metadata == {} and deferred.calls == {}
                approval = deferred.approvals["toolu_0_0"]
                assert isinstance(approval, ToolApproved) and approval.override_args is None
            # 03.06 rereads current authority. This reduced rig supplies none, so
            # the SDK's ToolApproved alone still cannot authorize execution.
            await runtime.execute(lease)
    runtime_db.run(go)
    assert entered == [(run_id, True, {"key": "0"})]
    assert rig.probe.looked == [] and len(rig.census.requests) == 2
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "rejected" and "currently authorized" in operation["reason"]


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("wire_item", [{}, {"incoming": "42"}])
def test_resume_accepts_actual_sdk_typed_defaults_aliases_and_computed_fields(runtime_db: RuntimeDb, wire_item, changed) -> None:
    """Seed the canonical ask with the actual SDK validator and production prepare, as 04.03 toolsets do."""
    from pydantic_ai import Tool
    from agentogami.contracts import RunIdentity
    from agentogami.kernel.dispatch.prepare import prepare

    async def sdk_body(item, tag="default-tag"):
        raise AssertionError("no typed tool body may execute before admission")
    sdk_body.__annotations__["item"] = approval_resume_probe_tools.Item
    sdk_body.__annotations__["tag"] = str
    sdk = Tool(sdk_body, name="probe.typed")
    raw = spec(tools=("approval_resume_probe_tools",), profile="act").model_dump(mode="json")
    raw["policy"]["approvals"] = {"probe.typed": {"reviewers": {"role": "supervisor", "not_requester": True}}}
    wire = {"item": wire_item}
    rig = Rig(runtime_db, [Turn(calls=(Call("probe.typed", wire),)), Turn(text="reviewer denied")],
              allowed_tools=frozenset({"probe.typed"}), agent=AgentSpec.model_validate(raw))
    initial = rig.execute()
    assert initial.error is None
    run_id = initial.lease.run_id
    row = runtime_db.run_row(run_id)
    identity = RunIdentity(principal=rig.principal(), acting_as=None, session_id=rig.session_id, run_id=run_id,
                           segment_id=initial.lease.segment_id, root_run_id=run_id, parent_run_id=None,
                           policy_revision=row["policy_revision"], generation=initial.lease.generation)
    typed_args = sdk.function_schema.validator.validate_python({"item": {"incoming": "99"}} if changed else wire)
    from agentogami.kernel.compose.tools import collect_bindings
    [binding] = collect_bindings(("approval_resume_probe_tools",))
    prepared = prepare(identity, binding.spec, tool_call_id="toolu_0_0", args=typed_args)
    canonical = prepared.model_dump(mode="json")["args"]
    expected_id = "99" if changed else "42"
    assert canonical == {"item": {"outgoing": expected_id, "display_id": expected_id}, "tag": "default-tag"}
    # Replace the native any_schema preparation with the supported typed SDK preparation.
    # Both row values come from the same production prepare used by actual dispatch.
    runtime_db.execute(update(tables.operations).where(tables.operations.c.run_id == run_id)
                       .values(args=canonical, digest=prepared.digest))
    runtime_db.execute(update(tables.approvals).where(tables.approvals.c.run_id == run_id)
                       .values(digest=prepared.digest))
    decide(rig, run_id)

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            if changed:
                with pytest.raises(GuardViolation):
                    await runtime.resume(run_id, rig.principal())
                return
            await runtime.resume(run_id, rig.principal())
            [lease] = await runtime.claim("worker", 1)
            await runtime.execute(lease)
    runtime_db.run(go)
    assert rig.result(run_id).status.value == ("waiting_approval" if changed else "completed")
    assert rig.probe.looked == [] and len(rig.census.requests) == (1 if changed else 2)


@pytest.mark.parametrize("attack", ["args", "digest", "version", "requester", "resource", "preconditions",
                                    "missing", "pending", "completed", "tenant", "subject", "callback-scope",
                                    "undecided-approved", "registered-version", "effect"])
def test_approval_resume_rejects_nonmatching_stored_authority(runtime_db: RuntimeDb, attack: str) -> None:
    rig = asking_rig(runtime_db, calls=2)
    initial = rig.execute()
    assert initial.error is None
    run_id = initial.lease.run_id
    decide(rig, run_id)
    [first, _] = runtime_db.rows("approvals", "run_id = :r ORDER BY approval_id", {"r": run_id})
    approval_where = tables.approvals.c.approval_id == first["approval_id"]
    operation_where = tables.operations.c.op_id == first["op_id"]
    if attack in {"args", "resource", "preconditions"}:
        field = {"args": "args", "resource": "resource_key", "preconditions": "preconditions"}[attack]
        value = "other-resource" if attack == "resource" else {"key": "forged"}
        runtime_db.execute(update(tables.operations).where(operation_where).values(**{field: value}))
    elif attack in {"digest", "version", "requester", "pending"}:
        field, value = {"digest": ("digest", "0" * 64), "version": ("tool_version", "v2"),
                        "requester": ("requested_by", "another"), "pending": ("status", "pending")}[attack]
        runtime_db.execute(update(tables.approvals).where(approval_where).values(**{field: value}))
    elif attack == "missing":
        runtime_db.execute(delete(tables.approvals).where(approval_where))
    elif attack == "undecided-approved":
        runtime_db.execute(update(tables.approvals).where(approval_where).values(status="approved", decided_by=None))
    elif attack == "registered-version":
        from agentogami.kernel.dispatch.prepare import action_digest
        [operation] = runtime_db.rows("operations", "op_id = :o", {"o": first["op_id"]})
        digest = action_digest(rig.principal(), tool=operation["tool"], version="2", args=operation["args"],
                               resource=operation["resource_key"], preconditions=operation["preconditions"])
        runtime_db.execute(update(tables.operations).where(operation_where).values(tool_version="2", digest=digest))
        runtime_db.execute(update(tables.approvals).where(approval_where).values(tool_version="2", digest=digest))
    elif attack == "effect":
        runtime_db.execute(update(tables.operations).where(operation_where).values(effect="unknown"))
    elif attack == "completed":
        # A forged completed pair beside an awaiting operation must never be silently dropped.
        rows = rig.messages(run_id)
        from agentogami.kernel.runtime.execution import stored_payload
        from pydantic_ai.messages import ModelRequest
        forged = dict(rows[-1])
        forged.update(idx=forged["idx"] + 1, payload=stored_payload(ModelRequest(parts=[ToolReturnPart(
            LOOK, "forged", tool_call_id="toolu_0_0")])))
        runtime_db.execute(insert(tables.messages).values(forged))
    before = runtime_db.run_row(run_id)

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            actor = rig.principal()
            if attack in {"tenant", "subject"}:
                actor = actor.model_copy(update={"tenant_id" if attack == "tenant" else "subject_id": "foreign"})
            expected = NotFound if attack in {"tenant", "subject", "callback-scope"} else (
                Conflict if attack == "pending" else GuardViolation)
            with pytest.raises(expected):
                if attack == "callback-scope":
                    await runtime.approvals_decided(run_id, Scope.system(rig.client_id))
                else:
                    await runtime.resume(run_id, actor)
    runtime_db.run(go)
    assert runtime_db.run_row(run_id) == before
    assert len(runtime_db.segments(run_id)) == 1 and rig.probe.looked == []


@pytest.mark.parametrize("point", ["mark-before", "mark-ack", "claim-before", "claim-ack"])
def test_approval_resume_transaction_faults_do_not_guess_execution(runtime_db: RuntimeDb, point: str) -> None:
    rig = asking_rig(runtime_db)
    initial = rig.execute()
    assert initial.error is None
    run_id = initial.lease.run_id
    decide(rig, run_id)
    original_emit = rig.emit
    reached = []

    def fault(uow, event):
        original_emit(uow, event)
        target = "run.resume_requested" if point.startswith("mark") else "segment.started"
        if event.type.value != target:
            return
        if point.endswith("before"):
            async def fail():
                reached.append(point)
                raise RuntimeError("injected before commit")
            uow.before_commit(fail)
        else:
            commit = uow.session.commit
            async def lost_ack():
                await commit()
                reached.append(point)
                raise OSError("lost acknowledgement")
            uow.session.commit = lost_ack

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            if point.startswith("claim"):
                await runtime.resume(run_id, rig.principal())
            runtime._emit = fault
            with pytest.raises(StateUnavailable if point.endswith("ack") else RuntimeError) as error:
                if point.startswith("mark"):
                    await runtime.resume(run_id, rig.principal())
                else:
                    await runtime.claim("worker", 1)
            if point.endswith("ack"):
                assert error.value.commit_unknown
            runtime._emit = original_emit
            if point == "claim-ack":
                assert await runtime.claim("retry", 1) == []
    runtime_db.run(go)
    assert reached == [point] and len(rig.census.requests) == 1 and rig.probe.looked == []
    row = runtime_db.run_row(run_id)
    assert row["status"] == ("running" if point == "claim-ack" else "waiting_approval")
    assert row["generation"] == initial.lease.generation + (point == "claim-ack")
    assert len(runtime_db.segments(run_id)) == (2 if point == "claim-ack" else 1)
    assert row["resume_requested"] == (point in {"mark-ack", "claim-before"})


@pytest.mark.parametrize("forge_reviewer", [False, True])
def test_no_progress_resume_keeps_requester_binding_and_terminal_limit(runtime_db: RuntimeDb, forge_reviewer: bool) -> None:
    rig = Rig(runtime_db, [Turn(calls=(Call(LOOK, {"key": "same"}),))] * 5)
    initial = rig.execute()
    assert initial.error is None
    run_id = initial.lease.run_id
    decide(rig, run_id)
    if forge_reviewer:
        runtime_db.execute(update(tables.approvals).where(tables.approvals.c.run_id == run_id).values(
            reviewers={"roles": [], "count": 1, "not_requester": False, "subject_id": "other"}))

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            if forge_reviewer:
                with pytest.raises(GuardViolation):
                    await runtime.resume(run_id, rig.principal())
                return
            await runtime.resume(run_id, rig.principal())
            [lease] = await runtime.claim("worker", 1)
            await runtime.execute(lease)
    runtime_db.run(go)
    result = rig.result(run_id)
    assert result.status.value == ("waiting_approval" if forge_reviewer else "limit_reached")
    if not forge_reviewer:
        assert result.limit_reason.value == "no_progress"
        assert "Use the staging account." in str([p.content for m in rig.stored(run_id) for p in m.parts
                                                    if isinstance(p, ToolReturnPart)])
    assert len(rig.census.requests) == 5 and len(rig.probe.looked) == 4


@pytest.mark.parametrize("stop", ["cancel", "deadline", "active-time", "unknown"])
def test_decided_resume_cannot_cross_durable_stop_or_uncertain_effect(runtime_db: RuntimeDb, stop: str) -> None:
    rig = asking_rig(runtime_db)
    initial = rig.execute()
    assert initial.error is None
    run_id = initial.lease.run_id
    decide(rig, run_id)
    if stop == "deadline":
        rig.clock.now = rig.deadline
    elif stop == "active-time":
        runtime_db.execute(update(tables.runs).where(tables.runs.c.run_id == run_id)
                           .values(active_time_s=rig.limits.active_time_s))
    elif stop == "unknown":
        runtime_db.execute(update(tables.operations).where(tables.operations.c.run_id == run_id).values(
            status="unknown", admitted_at=rig.clock(), generation=initial.lease.generation,
            idempotency_key="uncertain"))

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            if stop == "unknown":
                with pytest.raises(Conflict):
                    await runtime.resume(run_id, rig.principal())
                assert await runtime.claim("worker", 1) == []
                return
            await runtime.resume(run_id, rig.principal())
            if stop == "cancel":
                await runtime.cancel(run_id, rig.principal())
                assert await runtime.claim("worker", 1) == []
            else:
                [lease] = await runtime.claim("worker", 1)
                await runtime.execute(lease)
    runtime_db.run(go)
    assert rig.probe.looked == [] and len(rig.census.requests) == 1
    result = rig.result(run_id)
    expected = {"cancel": "cancelled", "unknown": "waiting_approval"}.get(stop, "limit_reached")
    assert result.status.value == expected
    if stop in {"deadline", "active-time"}:
        assert result.limit_reason.value == stop.replace("-", "_")


@pytest.mark.parametrize("validator", [None, "truthy", "error"])
def test_resume_binding_port_is_fail_closed(runtime_db: RuntimeDb, validator) -> None:
    rig = asking_rig(runtime_db)
    initial = rig.execute()
    assert initial.error is None
    run_id = initial.lease.run_id
    decide(rig, run_id)

    async def bad(*args):
        if validator == "error":
            raise RuntimeError("binding unavailable")
        return 1

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            runtime._approval_binding = None if validator is None else bad
            with pytest.raises(GuardViolation):
                await runtime.resume(run_id, rig.principal())
            assert await runtime.claim("worker", 1) == []
    runtime_db.run(go)
    assert len(rig.census.requests) == 1 and rig.probe.looked == []


def test_worker_revalidates_decisions_changed_after_resume_mark(runtime_db: RuntimeDb) -> None:
    rig = asking_rig(runtime_db)
    initial = rig.execute()
    assert initial.error is None
    run_id = initial.lease.run_id
    decide(rig, run_id)

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            await runtime.resume(run_id, rig.principal())
            async with engine.begin() as connection:
                await connection.execute(update(tables.approvals).where(tables.approvals.c.run_id == run_id)
                                         .values(digest="0" * 64))
            with pytest.raises(GuardViolation):
                await runtime.claim("worker", 1)
    runtime_db.run(go)
    assert len(runtime_db.segments(run_id)) == 1 and runtime_db.run_row(run_id)["status"] == "waiting_approval"
    assert rig.probe.looked == [] and len(rig.census.requests) == 1


def test_an_approval_pause_and_resume_only_adds_to_the_conversation(runtime_db: RuntimeDb) -> None:
    """A run that asks for an approval stops, and a new segment of the same run resumes it
    once the reviewer decided (here: denied, with a note). The resumed request begins with every message of the request before
    the pause, byte for byte (cache markers aside), so the thinking of the response that asked goes back with its signature."""
    import json

    raw = spec(profile="act").model_dump(mode="json")
    raw["policy"]["approvals"] = {LOOK: {"reviewers": {"role": "supervisor", "not_requester": True}, "expires_after": "1h"}}
    rig = Rig(runtime_db, [Turn(thinking="Ask before looking.", text="Review this call", calls=(Call(LOOK, {"key": "0"}),)),
                           Turn(text="Done.")], agent=AgentSpec.model_validate(raw))
    initial = rig.execute()
    assert initial.error is None and rig.result(initial.lease.run_id).status.value == "waiting_approval"
    run_id = initial.lease.run_id
    decide(rig, run_id)

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            await runtime.resume(run_id, rig.principal())
            [lease] = await runtime.claim("worker", 1)
            await runtime.execute(lease)
    runtime_db.run(go)

    def plain(value):
        if isinstance(value, dict):
            return {key: plain(item) for key, item in value.items() if key != "cache_control"}
        if isinstance(value, list):
            return [plain(item) for item in value]
        return value

    before, after = (plain(json.loads(request.body)) for request in rig.census.requests)
    assert (before["system"], before.get("tools")) == (after["system"], after.get("tools"))
    assert after["messages"][:len(before["messages"])] == before["messages"], "the resumed request rewrote the conversation"
    assert len(after["messages"]) > len(before["messages"])
    thinking = [block for message in after["messages"] if message["role"] == "assistant" for block in message["content"]
                if block.get("type") == "thinking"]
    assert [block["thinking"] for block in thinking] == ["Ask before looking."], "the asking response's thinking goes back"
