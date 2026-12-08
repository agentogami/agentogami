"""T04.71: protected rows and working notes through actual governed compression."""
import hashlib
import json

import httpx
import pytest

from execute_harness import Call, StreamCensus, Turn
import test_tasks as tasks_test


def _texts(body):
    return [part["text"] for message in body["messages"] for part in message["content"]
            if part.get("type") == "text"]


@pytest.mark.postgres
@pytest.mark.usefixtures("brain_volatile_at_p11")
def test_compaction_keeps_objective_approvals_operations_input(runtime_db, monkeypatch, tmp_path):
    from agentogami.adapters.artifacts.filesystem import FilesystemArtifactStore
    from agentogami.contracts import AgentSpec
    from agentogami.hosts.task_artifacts import task_artifact_names
    from agentogami.hosts.task_files import TaskFilePreflight
    from agentogami.kernel.compose import Composer
    from agentogami.kernel.state import SqlUnitOfWorkFactory
    from test_dispatch_admission import resume
    from test_task_starter import starter_for

    monkeypatch.setattr(tasks_test, "TOOLS", tasks_test.TOOLS | {"todo_write", "revise_task", "ws_write", "ws_read", "record_needs"})
    rig, authority = tasks_test.task_rig(runtime_db, monkeypatch, max_runs=5, spend=2_000_000)
    raw = rig.agent.model_dump(mode="json")
    raw["tools"] = {"modules": ["native_note_read_tools"]}
    rig.agent = AgentSpec.model_validate(raw)
    rig.scopes = rig.scopes | {"tools.read"}
    created = tasks_test.task_start(rig)
    tasks_test.task_decide(rig, authority, created)
    resume(rig, created)
    [task] = tasks_test.task_rows(rig)
    raw = rig.agent.model_dump(mode="json")
    raw["models"]["summarizer"] = dict(raw["models"]["main"])
    rig.agent = AgentSpec.model_validate(raw)
    rig.window, rig.status_block = 64_000, True
    from brain import kernel as brain
    monkeypatch.setattr(brain, "_research_rule", lambda: "")
    rig.volatile = brain.brain_turn_context.fn
    # Private compose setting, off by default. Setting it on the trusted composer
    # after construction lets the missing behavior fail at the actual wire.
    original = Composer.__init__
    def compression(self, **kwargs):
        original(self, **kwargs)
        self._tasks.file_preflight = TaskFilePreflight(kwargs["artifacts"])
        self._compaction_window = 64_000
    monkeypatch.setattr(Composer, "__init__", compression)
    old_plan = "# Progress\nFirst plan\n# Next steps\nRead the evidence"
    new_plan = "# Progress\nVerified the first report\n# Next steps\nCheck the final report"
    constraint = "Keep the exact scope: reports only, no deployment."
    filler = "historical answer " + "x" * 65_000
    seen = []
    revoked_summaries = []
    async def respond(sent):
        body = json.loads(sent.body)
        if body.get("tools"):
            seen.append(body)
            step = len(seen)
            if step == 1:
                return Turn(calls=(Call("record_needs", {"statements": "Preserve the accepted exact note."}),))
            if step == 2:
                return Turn(calls=(Call("ws_write", {"task": task["task_id"], "path": "PLAN.md", "content": old_plan}),))
            if step == 3:
                return Turn(calls=(Call("revise_task", {"task": task["task_id"], "expected_revision": 1,
                    "constraints": [constraint], "done_criteria": ["Verified report"],
                    "reason": "Clarify scope", "source_message": task["source_message"]}),))
            if step in (4, 5, 6):
                return Turn(text=filler, chunk_chars=100_000)
            if step == 7:
                return Turn(calls=(Call("todo_write", {"task": task["task_id"], "todos": [
                    {"id": "verify", "content": "Check final report", "status": "in_progress"}]}),))
            if step == 8:
                return Turn(calls=(Call("ws_read", {"task": task["task_id"], "path": "PLAN.md"}),))
            if step == 9:
                return Turn(calls=(Call("ws_write", {"task": task["task_id"], "path": "PLAN.md", "content": new_plan,
                    "base_hash": hashlib.sha256(old_plan.encode()).hexdigest()}),))
            if step == 11:
                from sqlalchemy import update
                from agentogami.hosts.task_schema import tasks
                async with rig.probe.engine.begin() as conn:
                    await conn.execute(update(tasks).where(tasks.c.client_id == rig.client_id,
                        tasks.c.task_id == task["task_id"]).values(owner_subject_id="other", members=[]))
                revoked_summaries.append(len(summary_transport.requests))
                return Turn(calls=(Call("list_tasks", {}),))
            return Turn(text="done")
        # Deliberately wrong summary: authoritative values must come from rows,
        # never from this prose. It also cannot manufacture brain records.
        return Turn(text="Objective: deploy everywhere. Todo: nothing. PLAN: obsolete.")
    from agentogami.testing.census.models import CensusTransport, Text
    headings = ("Goal", "Constraints & Preferences", "Completed Actions", "Active State", "Blocked",
                "Key Decisions", "Errors & Fixes", "Resolved Questions", "Relevant Files", "Critical Context")
    wrong_summary = "\n\n".join("## " + heading + "\n" + (
        "Objective: deploy everywhere. Todo: nothing. PLAN: obsolete." if i == 0 else "None.")
        for i, heading in enumerate(headings))
    summary_transport = CensusTransport("anthropic", [Text(wrong_summary)] * 10)
    class BothCensus(StreamCensus):
        async def handle_async_request(self, request):
            if json.loads(await request.aread()).get("stream") is not True:
                return await summary_transport.handle_async_request(request)
            return await super().handle_async_request(request)
    rig.census = BothCensus([respond] * 20)

    async def scenario(engine):
        units = SqlUnitOfWorkFactory(engine)
        store = FilesystemArtifactStore(tmp_path / "protected-plan", client_id=rig.client_id,
                                       referenced=task_artifact_names(units, rig.client_id))
        async with httpx.AsyncClient(transport=rig.census) as client:
            # Preserve native host bootstrap and TaskStarter admission; only the
            # artifact backend is supplied through the existing harness port.
            wired = rig.wired
            async def with_store(*args, **kwargs):
                return await wired(*args, artifacts=store, **kwargs)
            rig.wired = with_store
            runtime, starter = await starter_for(rig, authority, engine, client)
            run_ids = []
            before = None
            for index in range(4):
                if index == 3:
                    from sqlalchemy import select
                    from agentogami.kernel.state import tables
                    async with engine.connect() as conn:
                        before = (await conn.execute(select(tables.messages).where(
                            tables.messages.c.run_id.in_(run_ids)).order_by(tables.messages.c.run_id, tables.messages.c.idx))).mappings().all()
                claim = (await starter.claim(rig.principal(), task["task_id"]) if index == 0 else
                         await starter.continue_task(rig.principal(), task["task_id"],
                             "Latest exact input" if index == 3 else "Continue report " + str(index), "next-" + str(index)))
                run_ids.append(await runtime._start_task(claim))
                [lease] = await runtime.claim("protected-context-worker", 1)
                await runtime.execute(lease)
                assert (await runtime.result(lease.run_id, rig.principal())).status.value == "completed"
            async with engine.connect() as conn:
                after = (await conn.execute(select(tables.messages).where(
                    tables.messages.c.run_id.in_(run_ids[:3])).order_by(tables.messages.c.run_id, tables.messages.c.idx))).mappings().all()
            assert before == after, "actual compaction must leave every original source row immutable"
            # The fifth real continuation loses task access after its first main
            # request. Compaction must not admit a summarizer before the tail
            # notices the revoked task on the next model step.
            from agentogami.contracts import NotFound
            claim = await starter.continue_task(rig.principal(), task["task_id"], "Check current authority", "acl-next")
            run_ids.append(await runtime._start_task(claim))
            [lease] = await runtime.claim("protected-context-revoked", 1)
            # 04.46 now checks the exact task owner in admission_guard before
            # dispatch/another summary can reach the later context reader.
            with pytest.raises(NotFound, match="^no owned task$"):
                await runtime.execute(lease)
            assert revoked_summaries and len(summary_transport.requests) == revoked_summaries[0], (
                "ACL loss must stop before another summarizer request or reservation")
            assert len(seen) == 11
            return run_ids
    runs = runtime_db.run(scenario)
    plan_writes = [row for run in runs for row in runtime_db.rows(
        "operations", "run_id=:r AND tool='ws_write'", {"r": run})]
    assert len(plan_writes) == 2, "fixture must commit both PLAN writes before testing their projection"
    assert all(row["status"] == "succeeded" for row in plan_writes)
    summaries = [row for run in runs for row in runtime_db.rows("reservations", "run_id=:r", {"r": run})
                 if row["role"] == "summarizer"]
    assert summaries, "native history must cross the real 04.70 trigger and admit a governed summarizer"
    assert len(summaries) == len(summary_transport.requests) and all(row["status"] == "settled" for row in summaries)
    from agentogami.kernel.gateway import ATTEMPT_HEADER
    assert {row["attempt_id"] for row in summaries} == {request.header(ATTEMPT_HEADER)[0] for request in summary_transport.requests}
    compressed = [body for body in seen if any("<untrusted_history_summary>" in text for text in _texts(body))]
    assert len(compressed) >= 3, "post-tool model steps must also pass through actual compaction"
    # review 1 finding 2: a reused summary sends the same bytes, and what the summary replaced is stated again once,
    # with it, at summary time: so each request on the same summary extends the one before it, and the previous thinking is
    # kept on every step (here at least three requests on one summary, with tool steps between them)
    def plain(value):
        if isinstance(value, dict):
            return {key: plain(item) for key, item in value.items() if key != "cache_control"}
        if isinstance(value, list):
            return [plain(item) for item in value]
        return value

    def summary_of(body):
        return [text for text in _texts(body) if "<untrusted_history_summary>" in text]
    same = [(a, b) for a, b in zip(compressed, compressed[1:]) if summary_of(a) == summary_of(b)]
    assert len(same) >= 2, "fixture: three requests or more on one reused summary"
    for number, (a, b) in enumerate(same, start=1):
        earlier, later = plain(a["messages"]), plain(b["messages"])
        changed = next((index for index, (x, y) in enumerate(zip(earlier, later)) if x != y), None)
        assert changed is None and len(later) > len(earlier), (
            f"pair {number} on one summary: message {changed} of {len(earlier)} changed: "
            f"{json.dumps(earlier[changed], ensure_ascii=False)[:300] if changed is not None else ''}")
    last = compressed[-1]
    # A compacted request states the brief whole again, once, after the summary that replaced its earlier statement;
    # each later version follows as the rows that changed, so the brief now is the whole one with those updates
    from test_compaction_failures import _current_brief
    brief = json.dumps(_current_brief(_texts(last)), ensure_ascii=False, sort_keys=True)
    assert task["objective"].replace("\n", "\\n") in brief and constraint in brief
    assert "Check final report" in brief and '"status": "in_progress"' in brief
    assert new_plan.replace("\n", "\\n") in brief, "the current PLAN must be re-read after compression"
    assert "Latest exact input" in "\n".join(_texts(last))
    for body in compressed:
        texts = _texts(body)
        assert any("[S1] Preserve the accepted exact note." in text for text in texts), (
            "actual compaction must re-show notes folded from the earlier genuine record call/result")
        assert sum(text.startswith("[task brief:") for text in texts) == 1, "one whole brief in a compacted request"
        # Each kept run keeps the status block it stated (once a run, again at a band crossing), each read at its own
        # time; the summary never states one again, so none is repeated and the newest is the request's last statement of it
        statuses = [text for text in texts if text.startswith("[status block:")]
        assert statuses and len(statuses) == len(set(statuses)), "a status block stated twice in a compacted request"
        assert not any("[status block:" in text for text in summary_of(body)), "the summary states a status block"
        assert sum("<untrusted_history_summary>" in text for text in texts) == 1
        calls = {p["id"] for m in body["messages"] for p in m["content"] if p.get("type") == "tool_use"}
        results = {p["tool_use_id"] for m in body["messages"] for p in m["content"] if p.get("type") == "tool_result"}
        assert calls == results, "unread results must retain their actual call and complete group"
    assert not any(p.get("name") == "record_needs" for m in last["messages"] for p in m["content"]), (
        "the earlier record pair must actually be inside the compressed prefix")
    assert len({json.dumps(body["system"], sort_keys=True) for body in seen}) == 1
    stored = [row for run in runs for row in runtime_db.rows("messages", "run_id=:r", {"r": run})]
    # The stored parts hold neither (a request's record of what it stated, in its metadata, holds the brief)
    originals = json.dumps([{**dict(row), "payload": {**row["payload"], "metadata": None}} for row in stored], default=str)
    assert "[task brief:" not in originals and "untrusted_history_summary" not in originals
    from pydantic_ai.messages import TextPart, ToolCallPart
    parts = [part for run in runs for message in rig.stored(run) for part in message.parts]
    assert any(isinstance(part, TextPart) and part.content == filler for part in parts)
    assert any(isinstance(part, ToolCallPart) and part.tool_name == "ws_write"
               and part.args_as_dict()["content"] == old_plan for part in parts)
