"""04.46 barrier wiring through the real governed model and unpriced dispatch."""
import httpx
import pytest
from sqlalchemy import select

from agentogami.contracts import Cancelled
from agentogami.kernel.state import tables
from execute_harness import Call, LOOK, Rig, Turn

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("stop_at", ["model", "tool"])
def test_host_admission_barrier_stops_actual_new_work(runtime_db, stop_at):
    rig = Rig(runtime_db, [Turn(calls=(Call(LOOK, {"key": "blocked"}),)), Turn(text="done")])
    checked = []
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            async def guard(uow, run):
                # The tool frontier is already committed before actual dispatch.
                has_frontier = (await uow.session.execute(select(tables.message_tool_calls.c.run_id)
                    .where(tables.message_tool_calls.c.run_id == run.run_id).limit(1))).first() is not None
                checked.append("tool" if has_frontier else "model")
                if stop_at == "model" or has_frontier:
                    raise Cancelled()
            runtime._budget._admission_guard = guard
            run_id = await runtime.start(rig.principal(), rig.session_id, "hi", "control-hook")
            [lease] = await runtime.claim("control-hook", 1)
            await runtime.execute(lease)
            return run_id
    run_id = runtime_db.run(scenario)
    assert checked == (["model"] if stop_at == "model" else ["model", "tool"])
    assert len(rig.census.requests) == (0 if stop_at == "model" else 1)
    assert rig.probe.looked == []
    assert runtime_db.rows("operations", "run_id=:r AND status='admitted'", {"r": run_id}) == []


def test_host_admission_barrier_prevents_unpriced_write_and_approval_consumption(runtime_db, monkeypatch):
    from agentogami.contracts import ApprovalStatus
    from test_dispatch_admission import write_rig
    from test_runtime_approval_resume import decide
    rig, _ = write_rig(runtime_db, monkeypatch)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    checked = []
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            async def refuse(uow, run):
                checked.append(run.run_id)
                raise Cancelled()
            runtime._budget._admission_guard = refuse
            await runtime.resume(run_id, rig.principal())
            [lease] = await runtime.claim("blocked-write", 1)
            await runtime.execute(lease)
    runtime_db.run(scenario)
    assert checked == [run_id], "unpriced durable writes need the host admission barrier"
    assert rig.probe.looked == []
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    assert approval["status"] != "consumed"
    assert runtime_db.rows("operations", "run_id=:r AND status IN ('admitted','succeeded')", {"r": run_id}) == []
