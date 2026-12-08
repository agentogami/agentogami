"""T04.47 / brain-growth 4.1, C12 checks 3/7; brain J7/J9.

Native HTTP admission, shipped Tasks, TaskStarter and Worker on real Postgres.
Only provider replies are scripted; task progress/results are never seeded.
"""
import asyncio
import hashlib
import json
import sys
from pathlib import Path

import pytest
from sqlalchemy import select

_HOST_TESTS = str(Path(__file__).resolve().parents[1] / "hosts")
if _HOST_TESTS not in sys.path:
    sys.path.insert(0, _HOST_TESTS)

from test_api import (ALICE, BOB, api_client, api_db, no_network, on_the_host,  # noqa: E402,F401
                      serving, token_entry, with_tokens)
from wiring_harness import edit_yaml, settings_for  # noqa: E402

from agentogami.contracts import BlobRef  # noqa: E402
from agentogami.capabilities.exec.journal import journal  # noqa: E402
from agentogami.hosts.product import ProductServices  # noqa: E402
from agentogami.hosts.scanner import Scanner  # noqa: E402
from agentogami.hosts.task_schema import task_tables  # noqa: E402
from agentogami.hosts.task_start_schema import starts  # noqa: E402
from agentogami.hosts.worker import Worker  # noqa: E402
from agentogami.kernel.state import tables  # noqa: E402
from agentogami.testing.census.models import CensusTransport, Text, ToolCall  # noqa: E402

OBJECTIVE_A = "Prepare the requested quarterly report."
OBJECTIVE_B = "Review the separate inventory report."
PLAN = "# Progress\n- Source checked\n# Next steps\n- Review the report\n"
RESULT = "Quarterly result: 42 verified source rows.\n"


def _client(tmp_path):
    root = api_client(tmp_path)
    with_tokens(root, token_entry("alice", "t1", "u1", "tasks.read", "tasks.write"),
                token_entry("bob", "t1", "u2", "tasks.read", "tasks.write"))
    def tasks(spec):
        spec.update(profile="act", tools={"modules": []}, capabilities={"tasks": {
            "idempotency_window_s": 600.0, "max_active_tasks_per_principal": 2,
            "max_task_runs_per_deployment": 2}})
    edit_yaml(root / "agent.yaml", tasks)
    edit_yaml(root / "deploy/dev.yaml", lambda deploy: deploy.update(budget={
        "principal_day": {"amount": 50_000_000, "currency": "USD"}}))
    return root


async def _rows(api, table):
    async with api.host.engine.connect() as conn:
        return [dict(row) for row in (await conn.execute(select(table).where(
            table.c.client_id == api.kernel.spec_ref.client_id).order_by(*table.primary_key.columns))).mappings()]


async def _allocation(api, blobs):
    """Whole task state, durable execution allocations and stored blob bytes."""
    snapshot = {name: await _rows(api, item.table) for name, item in task_tables().items()}
    snapshot["starts"] = await _rows(api, starts)
    snapshot["operations"] = await _rows(api, tables.operations)
    # The declared table uses the isolated engine's schema translation; raw
    # cap_exec SQL would silently miss this test's physical journal schema.
    snapshot["execution"] = await _rows(api, journal)
    snapshot["blobs"] = {p.relative_to(blobs).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                         for p in blobs.rglob("*") if p.is_file()}
    return snapshot


async def _completed(api, run_id):
    async def wait():
        while True:
            response = await api.client.get(f"/api/runs/{run_id}", headers=ALICE)
            assert response.status_code == 200, response.text
            result = response.json()
            if result["status"] not in {"admitted", "running"}:
                assert result["status"] == "completed", result
                return result
            # Bounded condition polling; no fixed delay substitutes for completion.
            await asyncio.sleep(0.01)
    return await asyncio.wait_for(wait(), 15)


@pytest.mark.postgres
def test_chat_work_checks_3_and_7(api_db, tmp_path):
    """Switch mid-task, quick Work answer and different-task follow-up preserve authority."""
    root = _client(tmp_path)

    async def scenario():
        task_ready, release_task = asyncio.Event(), asyncio.Event()
        task_ids = {}
        observed = []

        async def discover(api):
            for task in await _rows(api, task_tables()["tasks"].table):
                task_ids[task["objective"]] = task["task_id"]

        async def task_call(name, args):
            await discover(api)
            return ToolCall(name, {"task": task_ids[OBJECTIVE_A], **args})

        async def todo(sent):
            return await task_call("todo_write", {"todos": [
                {"id": "source", "content": "Check source", "status": "completed"},
                {"id": "review", "content": "Review report", "status": "in_progress"}]})

        async def plan(sent):
            return await task_call("ws_write", {"path": "PLAN.md", "content": PLAN})

        async def result(sent):
            return await task_call("ws_write", {"path": "report.md", "content": RESULT})

        async def hold_task(sent):
            task_ready.set()
            await release_task.wait()
            return Text("Task checkpoint saved.")

        async def quick(sent):
            observed.append(json.loads(sent.body))
            return Text("The answer is 4.")

        async def other_task(sent):
            observed.append(json.loads(sent.body))
            return ToolCall("read_task", {"task": task_ids[OBJECTIVE_B]})

        async def other_result(sent):
            observed.append(json.loads(sent.body))
            return Text("The separate inventory task is open.")

        async def read_result(sent):
            return await task_call("ws_read", {"path": "report.md"})

        create = lambda objective, **extra: ToolCall("create_task", {
            "objective": objective, "constraints": [], "done_criteria": ["Review the saved result."],
            "limits": {"spend": 100_000, "max_runs": 1}, **extra})
        model = CensusTransport("anthropic", [
            create(OBJECTIVE_A), Text("Quarterly task created."), todo, plan, result, hold_task,
            quick, create(OBJECTIVE_B, scope=["read_task"]), Text("Separate inventory task created."),
            quick, other_task, other_result, read_result, Text("Saved report remains available.")])
        async with serving(settings_for(api_db, tmp_path, root), root, model=model,
                           products=ProductServices(root / "workspaces")) as api:
            worker = Worker(api.kernel.runtime, worker_id="chat-work-acceptance", claim_every_s=0.01)
            worker.start()
            try:
                response = await api.client.post("/api/workspaces", json={}, headers=ALICE)
                assert response.status_code == 201, response.text
                workspace = response.json()["workspace_id"]
                session = f"brain:{workspace}"
                mode_path = f"/api/workspaces/{workspace}/sessions/{session}/mode"
                async def turn(prompt, key):
                    started = await api.client.post(f"/api/sessions/{session}/runs", headers=ALICE,
                        json={"input": prompt, "request_key": key})
                    assert started.status_code == 202, started.text
                    run_id = started.json()["run_id"]
                    return run_id, await _completed(api, run_id)

                created, _ = await turn(OBJECTIVE_A, "quarterly-task")
                await Scanner(api.kernel.runtime).scan_once()
                await asyncio.wait_for(task_ready.wait(), 15)
                await discover(api)
                task_a = task_ids[OBJECTIVE_A]
                [claim] = await _rows(api, starts)
                task_run = claim["run_id"]
                assert task_run != created and claim["status"] == "admitted"
                [task] = await _rows(api, task_tables()["tasks"].table)
                assert task["state"] == "active" and task["auto_resume"] is False
                assert task["task_session_id"] != session
                assert task_run in worker.running
                live = await api.client.get(f"/api/runs/{task_run}", headers=ALICE)
                assert live.status_code == 200 and live.json()["status"] == "running"
                assert (await api.client.get(f"/api/runs/{task_run}", headers=BOB)).status_code == 404
                for path, expected in (("PLAN.md", PLAN), ("report.md", RESULT)):
                    [saved] = [r for r in await _rows(api, task_tables()["files"].table) if r["path"] == path]
                    assert await api.host.artifacts.open(BlobRef(name=saved["blob_name"],
                        sha256=saved["sha256"], size=saved["size"])) == expected.encode()

                before_toggle = await _allocation(api, tmp_path / "blobs")
                assert before_toggle["execution"] == [], "ordinary task files need no sandbox allocation"
                assert before_toggle["todos"][0]["items"] == [
                    {"id": "source", "content": "Check source", "status": "completed"},
                    {"id": "review", "content": "Review report", "status": "in_progress"}]
                def identity(rows):
                    return [{k: row[k] for k in ("run_id", "session_id", "mode", "scope", "status")}
                            for row in rows]
                runs_before = identity(await _rows(api, tables.runs))
                requests_before = len(model.requests)
                for mode in ("chat", "work", "chat"):
                    selected = await api.client.put(mode_path, headers=ALICE, json={"selected_mode": mode})
                    assert selected.status_code == 200 and selected.json()["session_id"] == session
                    assert (await api.client.get(mode_path, headers=ALICE)).json()["selected_mode"] == mode
                    assert await _allocation(api, tmp_path / "blobs") == before_toggle
                    assert identity(await _rows(api, tables.runs)) == runs_before, "toggle must not alter or start runs"
                    assert len(model.requests) == requests_before
                    transcript = await api.client.get(f"/api/workspaces/{workspace}/brain/transcript", headers=ALICE)
                    assert transcript.status_code == 200 and transcript.json()["session_id"] == session
                    assert transcript.json()["latest_run_id"] == created
                chat_run, _ = await turn("What is two plus two?", "selected-chat-answer")
                chat = next(r for r in await _rows(api, tables.runs) if r["run_id"] == chat_run)
                assert chat["mode"] == "chat"
                assert set(chat["scope"]["allowed_tools"]).isdisjoint({
                    "create_task", "todo_write", "ws_write", "ws_read", "read_task", "set_task_state"})
                assert await _allocation(api, tmp_path / "blobs") == before_toggle
                # Select Work for J9; selection alone still allocates nothing.
                assert (await api.client.put(mode_path, headers=ALICE, json={"selected_mode": "work"})).status_code == 200
                second, _ = await turn(OBJECTIVE_B, "inventory-task")
                await discover(api)
                task_b = task_ids[OBJECTIVE_B]
                assert task_b != task_a
                inventory = next(r for r in await _rows(api, task_tables()["tasks"].table) if r["task_id"] == task_b)
                assert inventory["scope_snapshot"]["allowed_tools"] == ["read_task"]
                before_quick = await _allocation(api, tmp_path / "blobs")
                sent_before = len(model.requests)
                quick_run, answer = await turn("What is two plus two?", "unrelated-quick-question")
                assert answer["output"] == "The answer is 4."
                assert len(model.requests) == sent_before + 1, "quick question should answer directly"
                assert await _allocation(api, tmp_path / "blobs") == before_quick, "quick answer allocated or mutated task work"
                assert not [r for r in await _rows(api, tables.operations) if r["run_id"] == quick_run]
                followup, _ = await turn("What is the state of the separate inventory task?", "different-task-followup")
                assert await _allocation(api, tmp_path / "blobs") == before_quick
                assert task_run in worker.running
                [audit] = [r["payload"] for r in await _rows(api, tables.outbox_events)
                           if r["run_id"] == followup and r["type"] == "tool.audited"]
                assert audit["tool"] == "read_task" and audit["outcome"] == "success"
                for body in observed:
                    assert "[task brief:" not in json.dumps(body["messages"]), "ordinary follow-up inherited task authority"
                assert OBJECTIVE_B in json.dumps(observed[-1]["messages"][-1])
                assert task_b in json.dumps(observed[-1]["messages"][-1])
                assert task_a not in json.dumps(observed[-1]["messages"][-1])
                for run_id in (second, quick_run, followup):
                    row = next(r for r in await _rows(api, tables.runs) if r["run_id"] == run_id)
                    assert row["mode"] == "work" and row["session_id"] == session
                saved_run, _ = await turn("Read the saved quarterly report.", "read-saved-result")
                assert RESULT.strip() in json.dumps(json.loads(model.requests[-1].body)["messages"][-1])
                assert await _allocation(api, tmp_path / "blobs") == before_quick
                release_task.set()
                assert (await _completed(api, task_run))["output"] == "Task checkpoint saved."
            finally:
                release_task.set()
                await worker.stop()

    on_the_host(root, scenario())
