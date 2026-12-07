"""04.31 x 03.06: citation authority survives authenticated READ approval admission."""

from __future__ import annotations

import asyncio

import pytest
import runtime_probe_tools
from pydantic_ai.messages import ToolReturnPart

from agentogami.contracts import AgentSpec, ApprovalStatus, GuardViolation, ReadAudit, StaleGeneration, ToolOutcome
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import ToolCensus, tool_census
from execute_harness import LOOK, Call, Rig, Turn, spec
from test_dispatch_admission import authorize_rig, resume
from test_runtime_approval_resume import decide


pytestmark = pytest.mark.postgres


def citing_read_rig(db, monkeypatch, body, *, approved, limit=10_000):
    binding = runtime_probe_tools.look
    census = ToolCensus()

    async def observed_body(action, ctx):
        census.ran(LOOK, action)
        return await body(action, ctx)

    monkeypatch.setattr(runtime_probe_tools, "look", binding.model_copy(update={
        "fn": observed_body, "spec": binding.spec.model_copy(update={"max_result_tokens": limit}),
    }))
    raw = spec(profile="act").model_dump(mode="json")
    if approved:
        raw["policy"]["approvals"] = {LOOK: {"reviewers": {"role": "supervisor"}}}
    rig = Rig(db, [Turn(calls=(Call(LOOK, {"key": "manual"}),)), Turn(text="done")],
              agent=AgentSpec.model_validate(raw), observer=census)
    authorize_rig(rig, monkeypatch)
    return rig


def execute_citing_read(rig, *, approved):
    initial = rig.execute()
    assert initial.error is None
    run_id = initial.lease.run_id
    if approved:
        assert rig.result(run_id).status.value == "waiting_approval"
        decide(rig, run_id, ApprovalStatus.APPROVED)
        resume(rig, run_id)
    return run_id


def assert_read_audit_matches_run_and_census(rig, run_id, outcome):
    [event] = [e for e in rig.events(run_id) if e["type"] == "tool.audited"]
    audit = ReadAudit.model_validate(event["payload"])
    assert audit.run_id == event["run_id"] == run_id
    assert audit.outcome.value == outcome
    assert audit.artifact_ref is None
    view = rig.db.run(lambda engine: tool_census(
        SqlUnitOfWorkFactory(engine), scope_of(rig.principal()), run_id, rig.observer,
    ))
    assert [record.audit for record in view.audits] == [audit]
    assert len(view.connector_invocations) == 1
    assert len(view.records) == 1
    assert view.mismatches() == []


@pytest.mark.parametrize("approved", [False, True], ids=["ordinary-read", "approved-read"])
def test_runtime_read_cites_once_with_authenticated_scope_and_durable_success(runtime_db, monkeypatch, approved):
    retained = []

    async def body(action, ctx):
        retained.append(ctx)
        await ctx.cite("manual-1", "manual/chapter-1")
        return ToolOutcome.success(model_result="owned manual")

    rig = citing_read_rig(runtime_db, monkeypatch, body, approved=approved)
    run_id = execute_citing_read(rig, approved=approved)
    assert rig.result(run_id).status.value == "completed"
    [event] = [e for e in rig.events(run_id) if e["type"] == "citation.emitted"]
    assert (event["client_id"], event["tenant_id"], event["session_id"], event["run_id"]) == (
        rig.client_id, rig.principal().tenant_id, rig.session_id, run_id,
    )
    segments = runtime_db.segments(run_id)
    assert event["segment_id"] == segments[-1]["segment_id"]
    assert event["payload"] == {"source_id": "manual-1", "source": "manual/chapter-1",
                                "tool": LOOK, "tool_call_id": "toolu_0_0"}
    returns = [p for m in rig.stored(run_id) for p in m.parts if isinstance(p, ToolReturnPart)]
    assert len(returns) == 1 and returns[0].content == "owned manual"
    if approved:
        [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
        [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
        assert operation["status"] == "succeeded" and approval["status"] == "consumed"
        [outcome] = [e for e in rig.events(run_id) if e["type"] == "operation.outcome"]
        assert outcome["payload"]["kind"] == "success"
    assert_read_audit_matches_run_and_census(rig, run_id, "success")

    async def late(engine):
        with pytest.raises(GuardViolation, match="active guarded call"):
            await retained[0].cite("late", "must not be written")
    runtime_db.run(late)
    assert len([e for e in rig.events(run_id) if e["type"] == "citation.emitted"]) == 1


@pytest.mark.parametrize("mode", ["oversize", "borrowed-task", "body-failure"])
def test_approved_read_citation_bounds_and_closed_context_survive_durable_exit(runtime_db, monkeypatch, mode):
    retained, completed = [], []

    async def body(action, ctx):
        retained.append(ctx)
        if mode == "oversize":
            with pytest.raises(GuardViolation, match="result-token bound"):
                await ctx.cite("oversize", "x" * 1000)
        elif mode == "borrowed-task":
            with pytest.raises(GuardViolation, match="active guarded call"):
                await asyncio.create_task(ctx.cite("borrowed", "must not be written"))
        else:
            raise ValueError("body failed")
        completed.append(True)
        return ToolOutcome.success(model_result="read")

    rig = citing_read_rig(runtime_db, monkeypatch, body, approved=True, limit=100)
    run_id = execute_citing_read(rig, approved=True)
    assert len(retained) == 1
    assert completed == ([] if mode == "body-failure" else [True])
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == ("failed" if mode == "body-failure" else "succeeded")
    assert_read_audit_matches_run_and_census(
        rig, run_id, "no_effect_failure" if mode == "body-failure" else "success",
    )

    async def late(engine):
        with pytest.raises(GuardViolation, match="active guarded call"):
            await retained[0].cite("late", "must not be written")
    runtime_db.run(late)
    assert [e for e in rig.events(run_id) if e["type"] == "citation.emitted"] == []


def test_approved_read_citation_rechecks_the_real_worker_generation_fence(runtime_db, monkeypatch):
    from sqlalchemy import update
    from agentogami.kernel.state import tables

    refused = []

    async def body(action, ctx):
        # Simulate the worker losing ownership after admission committed.
        async with ctx.deps.engine.begin() as connection:
            await connection.execute(update(tables.runs).where(
                tables.runs.c.run_id == action.prepared.call_key[0],
            ).values(generation=action.generation + 1))
        with pytest.raises(StaleGeneration):
            await ctx.cite("stale", "must not be written")
        refused.append(True)
        return ToolOutcome.success(model_result="read")

    rig = citing_read_rig(runtime_db, monkeypatch, body, approved=True)
    initial = rig.execute()
    assert initial.error is None
    run_id = initial.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    with pytest.raises(StaleGeneration):
        resume(rig, run_id)  # Runtime's checkpoint cannot commit for the stale worker.
    assert refused == [True]
    assert [e for e in rig.events(run_id) if e["type"] == "citation.emitted"] == []
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    # The admitted attempt may still record its own receipt after lease expiry
    # (design 8.6); citation publication requires the current worker fence.
    assert operation["status"] == "succeeded" and approval["status"] == "consumed"
