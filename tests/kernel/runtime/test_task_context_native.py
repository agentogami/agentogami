"""T04.44: fresh scoped task rows on every request through real starter admission."""
import json

import httpx
import pytest

from execute_harness import Call, StreamCensus, Turn
import test_tasks as task_test


def _briefs(rig):
    """The task brief each request shows, one per request: states the brief whole once and then each new version as the
    rows that changed ("[task brief update: ..."), every statement kept where it was sent; so the newest whole brief's header
    and its rows with each later update applied, as the brief renders its rows (sorted keys)."""
    briefs = []
    for body in rig.census.bodies():
        header, rows = None, None
        for message in body["messages"]:
            for part in message["content"] if isinstance(message["content"], list) else ():
                text = part.get("text", "") if part.get("type") == "text" else ""
                whole, update = text.startswith("[task brief:"), text.startswith("[task brief update:")
                if not (whole or update):
                    continue
                found = json.loads(next(line for line in text.splitlines() if line.startswith("{")))
                if whole:
                    header, rows = text.split("\n{", 1)[0], found
                else:
                    rows = {**(rows or {}), **found}
        if header is not None:
            shown = {name: value for name, value in rows.items() if value is not None or name == "waiting_reason"}
            briefs.append(header + "\n" + json.dumps(shown, ensure_ascii=False, sort_keys=True, default=str))
    return briefs


def _context_rig(db, monkeypatch):
    from test_task_starter import approved_task
    monkeypatch.setattr(task_test, "TOOLS", task_test.TOOLS | {"todo_write", "set_task_state", "revise_task"})
    return approved_task(db, monkeypatch, spend=100_000)


async def _task_lease(rig, authority, task, engine, client):
    from test_task_starter import starter_for
    runtime, starter = await starter_for(rig, authority, engine, client)
    run = await runtime._start_task(await starter.claim(rig.principal(), task["task_id"]))
    [lease] = await runtime.claim("task-context-worker", 1)
    assert lease.run_id == run
    return runtime, starter, lease


@pytest.mark.postgres
def test_task_brief_rendered_every_step(runtime_db, monkeypatch):
    rig, authority, task = _context_rig(runtime_db, monkeypatch)
    rig.status_block = True
    rig.turns[:] = [
        Turn(calls=(Call("todo_write", {"task": task["task_id"], "todos": [
            {"id": "check", "content": "Verify the report", "status": "in_progress"}]}),)),
        Turn(calls=(Call("revise_task", {"task": task["task_id"], "expected_revision": 1,
            "constraints": ["A scoped report only."], "done_criteria": ["Verified report"],
            "reason": "Clarify the report", "source_message": task["source_message"]}),)),
        Turn(calls=(Call("set_task_state", {"task": task["task_id"], "expected_revision": 2,
                                          "state": "verifying", "reason": "Verify the report"}),)),
        Turn(text="done"),
    ]
    rig.census = StreamCensus(rig.turns)
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, _, lease = await _task_lease(rig, authority, task, engine, client)
            await runtime.execute(lease)
            return lease.run_id
    run = runtime_db.run(scenario)
    assert rig.result(run).status.value == "completed"
    briefs = _briefs(rig)
    assert len(briefs) == 4, "each model step must show the task brief as its rows are now"
    assert all(task_test.OBJECTIVE in brief and "PLAN.md" in brief and "NOTES.md" in brief for brief in briefs)
    assert '"state": "active"' in briefs[0] and '"todos": []' in briefs[0]
    assert "Verify the report" in briefs[1] and '"constraints": []' in briefs[1]
    assert '"constraints": ["A scoped report only."]' in briefs[2]
    assert '"done_criteria": ["Verified report"]' in briefs[2]
    assert '"state": "verifying"' in briefs[3] and "succeeded" in briefs[3]
    assert "set_task_state" in briefs[3], "latest evidence must come from persisted operations"
    bodies = rig.census.bodies()
    assert len({json.dumps(body["system"], sort_keys=True) for body in bodies}) == 1
    # The first request states the brief whole, then the status block, after the run's message; each later request
    # states the brief's changed rows after its tool results (no band crossed: no new status block)
    first = bodies[0]["messages"][-1]["content"]
    assert first[-2]["text"].startswith("[task brief:") and first[-1]["text"].startswith("[status block:")
    for body in bodies[1:]:
        last = body["messages"][-1]["content"]
        assert last[-1]["text"].startswith("[task brief update:"), last[-1]
    stored = runtime_db.rows("messages", "run_id=:r", {"r": run})
    parts = json.dumps([{**dict(row), "payload": {**row["payload"], "metadata": None}} for row in stored], default=str)
    assert "[task brief:" not in parts, "a brief was stored as a part (the request's record holds it)"


@pytest.mark.postgres
def test_task_context_wire_is_task_only_and_acl_loss_blocks_the_next_request(runtime_db, monkeypatch):
    from sqlalchemy import update
    from agentogami.contracts import NotFound
    from agentogami.hosts.task_schema import tasks
    rig, authority, task = _context_rig(runtime_db, monkeypatch)
    async def scenario(engine):
        async def revoke_after_first_task_request(sent):
            async with engine.begin() as conn:
                await conn.execute(update(tasks).where(tasks.c.client_id == rig.client_id,
                    tasks.c.tenant_id == rig.principal().tenant_id, tasks.c.task_id == task["task_id"])
                    .values(owner_subject_id="other", members=[]))
            return Turn(calls=(Call("list_tasks", {}),))
        rig.census = StreamCensus([Turn(text="ordinary answer"), revoke_after_first_task_request,
                                  Turn(text="must not be requested after ACL loss")])
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, _, lease = await _task_lease(rig, authority, task, engine, client)
            ordinary = await runtime._start_authenticated(rig.principal(), rig.session_id,
                                                         "Continue our conversation", "task-context-chat")
            [conversation] = await runtime.claim("task-context-chat-worker", 1)
            assert conversation.run_id == ordinary
            await runtime.execute(conversation)
            assert _briefs(rig) == [], "a linked normal conversation must receive no task brief"
            with pytest.raises(NotFound, match="^no owned task$"):
                await runtime.execute(lease)
            assert len(rig.census.requests) == 2, "ACL loss must stop before another model request or attempt"
            [brief] = _briefs(rig)
            assert task["task_id"] in brief and '"state": "active"' in brief
            last = rig.census.bodies()[-1]["messages"][-1]["content"]
            assert last[-1]["text"].startswith("[task brief:"), "task context must render with status block off"
            return lease.run_id
    run = runtime_db.run(scenario)
    assert rig.result(run).status.value == "failed"
    model_attempts = [row for row in runtime_db.rows("reservations", "run_id=:r", {"r": run}) if row["role"] == "main"]
    assert len(model_attempts) == 1


@pytest.mark.postgres
def test_task_context_refresh_uses_the_recovered_run_generation(runtime_db, monkeypatch):
    rig, authority, task = _context_rig(runtime_db, monkeypatch)
    rig.census = StreamCensus([Turn(text="recovered answer")])
    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, _, lost = await _task_lease(rig, authority, task, engine, client)
            # The first worker is lost before its first request. Recovery and
            # explicit human resume must bind context to the replacement lease.
            rig.clock.advance(runtime._lease.total_seconds() + 1)
            await runtime.recover(lost.run_id)
            await runtime.resume(lost.run_id, rig.principal())
            [replacement] = await runtime.claim("task-context-replacement", 1)
            assert replacement.run_id == lost.run_id and replacement.generation > lost.generation
            await runtime.execute(replacement)
            return lost.run_id
    run = runtime_db.run(scenario)
    assert rig.result(run).status.value == "completed"
    assert len(rig.census.requests) == 1
    assert len(_briefs(rig)) == 1, "a replacement worker must render the task through its current stored generation"
    assert task["task_id"] in _briefs(rig)[0] and task_test.OBJECTIVE in _briefs(rig)[0]
