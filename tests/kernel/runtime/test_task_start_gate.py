"""The host's start gate (`Budget._start_gate`, kernel/budget/hooks.py) speaks to a task's
claim as it does to a person's start. Spec billing-credits-affiliates.md B4 "Gate at run start only".

Contract-first and attack-asserting: with the gate refusing (an account at zero credits) a task claim starts NO run and writes no run
request; the scanner asks the gate once and then backs off (it does not ask again on every 5-second pass), keeps the pending claim,
and starts the run once the gate lets it through and the back-off has passed. A host with no gate starts the claim as before.
"""
import httpx
import pytest
from sqlalchemy import select

from agentogami.kernel.budget.hooks import StartRefused
from agentogami.kernel.state import tables
from agentogami.kernel.state.request_keys import request_key_digest
from agentogami.hosts.task_starter import START_REFUSED_BACKOFF_S
from test_task_starter import approved_task, starter_for

pytestmark = pytest.mark.postgres


def refusing(calls):
    async def gate(principal, request_key):
        calls.append(request_key)
        raise StartRefused("insufficient_credits", "You are out of credits.", upgrade_url="/pricing")
    return gate


def test_a_task_claim_is_refused_by_the_start_gate_and_starts_no_run(runtime_db, monkeypatch):
    rig, authority, task = approved_task(runtime_db, monkeypatch)
    calls = []

    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            runtime._budget._start_gate = refusing(calls)
            claim = await starter.claim(rig.principal(), task["task_id"])
            with pytest.raises(StartRefused) as refused:
                await runtime._start_task(claim)
            assert refused.value.status == 402 and refused.value.code == "insufficient_credits"
            async with engine.connect() as conn:
                assert (await conn.execute(select(tables.runs).where(tables.runs.c.session_id == task["task_session_id"]))).all() == []
                assert (await conn.execute(select(tables.run_requests).where(
                    tables.run_requests.c.request_key == request_key_digest("task:" + task["task_id"] + ":1")))).all() == []
            runtime._budget._start_gate = None   # credits again: the same pending claim starts
            return await runtime._start_task(claim)

    assert runtime_db.run(scenario).startswith("run_")
    assert len(calls) == 1, "the gate was asked about the claim (the person's own start key)"


def test_the_scanner_backs_off_a_refused_task_and_starts_it_when_the_gate_opens(runtime_db, monkeypatch):
    rig, authority, task = approved_task(runtime_db, monkeypatch)
    calls = []

    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            runtime._budget._start_gate = refusing(calls)
            for _ in range(4):
                await starter.scan()
            asked = len(calls)
            async with engine.connect() as conn:
                none = (await conn.execute(select(tables.runs).where(tables.runs.c.session_id == task["task_session_id"]))).all()
            runtime._budget._start_gate = None
            await starter.scan()   # still inside the back-off: the gate is not asked, nothing starts
            async with engine.connect() as conn:
                still = (await conn.execute(select(tables.runs).where(tables.runs.c.session_id == task["task_session_id"]))).all()
            rig.clock.advance(START_REFUSED_BACKOFF_S + 1)
            await starter.scan()   # back-off over, gate open: the SAME pending claim starts
            async with engine.connect() as conn:
                started = (await conn.execute(select(tables.runs).where(tables.runs.c.session_id == task["task_session_id"]))).all()
            return asked, none, still, started

    asked, none, still, started = runtime_db.run(scenario)
    assert asked == 1, "four passes inside the back-off asked the gate once, not four times"
    assert none == [] and still == []
    assert len(started) == 1


def test_the_backoff_of_a_task_that_is_gone_is_dropped_on_the_next_pass(runtime_db, monkeypatch):
    """(review round 2, finding 4): `_refused_until` keeps no entry for a task the pass no longer finds."""
    rig, authority, task = approved_task(runtime_db, monkeypatch)

    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            runtime._budget._start_gate = refusing([])
            await starter.scan()
            assert set(starter._refused_until) == {task["task_id"]}
            starter._refused_until["task_gone"] = 1e12      # a task that was refused and then done, stopped or deleted
            await starter.scan()
            assert set(starter._refused_until) == {task["task_id"]}

    runtime_db.run(scenario)
