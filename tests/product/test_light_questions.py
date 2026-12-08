"""T05.34 / product-ux4-6, C2/check1: actual host turns allocate on demand.

The model is offline. Authentication, composition, policy, dispatch, task/files,
accounting and Worker are real. The available Docker adapter is observed; this
host does not yet enable an EXECUTE tool (05.20/04.53/04.94 own that integration).
This is API acceptance; Studio's caller/browser wiring remains05.13/05.30.
"""
from __future__ import annotations

import asyncio
import hashlib
import functools
from pathlib import Path
import sys

import httpx
import pytest
from sqlalchemy import func, select

for folder in ("hosts", "kernel/runtime"):
    helper = str(Path(__file__).resolve().parents[1] / folder)
    if helper not in sys.path:
        sys.path.insert(0, helper)

from test_api import (ALICE, api_client, api_db, no_network, on_the_host,
                      token_entry, token_values, with_tokens)  # noqa: E402,F401
from wiring_harness import edit_yaml, key_secrets, settings_for  # noqa: E402
from execute_harness import Call, StreamCensus, Turn  # noqa: E402

from agentogami.adapters.execution import DockerExecutionBackend  # noqa: E402
from agentogami.hosts.api import create_app  # noqa: E402
from agentogami.hosts.auth import authenticator_for  # noqa: E402
from agentogami.hosts.bootstrap import bootstrap  # noqa: E402
from agentogami.hosts.client import load_client  # noqa: E402
from agentogami.hosts.task_schema import task_tables  # noqa: E402
from agentogami.hosts.worker import Worker  # noqa: E402
from agentogami.hosts.wiring import open_kernel  # noqa: E402
from agentogami.capabilities.exec.journal import journal  # noqa: E402
from agentogami.kernel.state import tables  # noqa: E402


OBJECTIVE = "Prepare the requested report."
PLAN = "# Plan\nWrite the requested report from the supplied source.\n"


def paths(root):
    """Include empty directories and bytes, so an unreferenced blob is visible."""
    return {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
            if path.is_file() else None for path in root.rglob("*")}


async def allocations(kernel):
    watched = {"task_"+name: item.table for name, item in task_tables().items()}
    watched.update(operations=tables.operations, approvals=tables.approvals,
                   artifacts=tables.artifacts, execution_journal=journal)
    async with kernel.host.engine.connect() as conn:
        return {name: (await conn.execute(select(func.count()).select_from(table).where(
            table.c.client_id == kernel.host.settings.client_id))).scalar_one()
            for name, table in watched.items()}


async def result_after_worker(client, worker, run_id, status="completed"):
    async def settled():
        while True:
            response = await client.get(f"/api/runs/{run_id}", headers=ALICE)
            assert response.status_code == 200, response.text
            result = response.json()
            assert result["status"] not in {"failed", "limit_reached", "cancelled"}, result
            if result["status"] == status and not worker.running:
                return result
            await asyncio.sleep(.02)
    return await asyncio.wait_for(settled(), 15)


@pytest.mark.postgres
@pytest.mark.parametrize("mode", ["chat", "work"])
def test_plain_question_allocates_no_task_or_backend(api_db, tmp_path, monkeypatch, mode):
    # Observe the actual available implementation without suppressing its work,
    # validation, authority check or failure. A Temp eager-construction plant
    # proves this observation is connected to the actual host request path.
    backend_calls = []
    original_init, original_run = DockerExecutionBackend.__init__, DockerExecutionBackend.run
    @functools.wraps(original_init)
    def observed_init(self, *args, **kwargs):
        backend_calls.append("construct")
        return original_init(self, *args, **kwargs)
    @functools.wraps(original_run)
    async def observed_run(self, *args, **kwargs):
        backend_calls.append("run")
        return await original_run(self, *args, **kwargs)
    monkeypatch.setattr(DockerExecutionBackend, "__init__", observed_init)
    monkeypatch.setattr(DockerExecutionBackend, "run", observed_run)
    for variable in ("WORKSPACES_DIR", "VAULT_DB", "AGENTOGAMI_VAULT_KEY"):
        monkeypatch.delenv(variable, raising=False)
    root = api_client(tmp_path)
    with_tokens(root,
        token_entry("alice", "t1", "u1", "tasks.read", "tasks.write"))
    def agent(raw):
        raw.update(profile="act", tools={"modules": []},
            capabilities={"tasks": {"idempotency_window_s": 600.0,
                "max_active_tasks_per_principal": 2, "max_task_runs_per_deployment": 3}})
    edit_yaml(root/"agent.yaml", agent)
    edit_yaml(root/"deploy/dev.yaml", lambda raw: raw.update(
        budget={"principal_day": {"amount": 50_000_000, "currency": "USD"}}))
    async def scenario():
        async def write_plan(sent):
            table = task_tables()["tasks"].table
            async with host.engine.connect() as conn:
                task_id = (await conn.execute(select(table.c.task_id).where(
                    table.c.client_id == settings.client_id))).scalar_one()
            return Turn(calls=(Call("ws_write", {"task": task_id, "path": "PLAN.md", "content": PLAN}),))
        census = StreamCensus([Turn(text="Four."),
            Turn(calls=(Call("create_task", {"objective": OBJECTIVE, "constraints": [],
                "done_criteria": ["Write PLAN.md"], "limits": {"spend": 2000, "max_runs": 1},
                "scope": ["ws_write", "ws_read", "read_task", "todo_write"]}),)),
            write_plan, Turn(text="The task and its plan are saved.")])
        settings = settings_for(api_db, tmp_path, root)
        async with httpx.AsyncClient(transport=census) as model, bootstrap(
                settings, secrets=key_secrets(**token_values())) as host:
            async with open_kernel(host, load_client(root, "dev"), http_client=model) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    declarations, _ = kernel.composer._assembled_tools(kernel.spec_ref)
                    names = {tool.name for tool in declarations}
                    assert {"create_task", "todo_write", "ws_write", "ws_read"} <= names
                    before, files_before = await allocations(kernel), paths(tmp_path)
                    assert not any(before.values()) and backend_calls == []
                    worker = Worker(kernel.runtime, claim_limit=settings.claim_limit,
                        claim_every_s=.02, renew_every_s=1, drain_s=0)
                    worker.start()
                    try:
                        async def start(text, key, selected):
                            response = await client.post("/api/sessions/light-question/runs", headers=ALICE,
                                json={"input": text, "request_key": key, "mode": selected})
                            assert response.status_code == 202, response.text
                            return response.json()["run_id"]
                        plain = await start("What is two plus two?", "ordinary-"+mode, mode)
                        answer = await result_after_worker(client, worker, plain)
                        assert answer["output"] == "Four."
                        assert await allocations(kernel) == before, "plain question allocated task/plan/workspace/execute state"
                        assert paths(tmp_path) == files_before, "plain question allocated workspace or backend files"
                        assert backend_calls == [], "plain question constructed or entered the execution backend"
                        assert len(census.requests) == 1
                        async with host.engine.connect() as conn:
                            rows = (await conn.execute(select(tables.reservations).where(
                                tables.reservations.c.run_id == plain))).mappings().all()
                            assert len(rows) == 1 and rows[0]["purpose"] == "main"
                            assert census.check([row["attempt_id"] for row in rows]) == []
                            run = (await conn.execute(select(tables.runs).where(tables.runs.c.run_id == plain))).mappings().one()
                            assert run["mode"] == mode and run["status"] == "completed"
                            messages = (await conn.execute(select(tables.messages.c.payload).where(
                                tables.messages.c.run_id == plain))).scalars().all()
                            assert any(part.get("part_kind") == "user-prompt" for message in messages for part in message["parts"])
                            assert any(part.get("part_kind") == "text" and part["content"] == "Four."
                                for message in messages for part in message["parts"])
                        control = await start(OBJECTIVE+" Create a task and write PLAN.md.", "explicit-task", "work")
                        assert (await result_after_worker(client, worker, control))["status"] == "completed"
                        allocated = await allocations(kernel)
                        assert allocated["task_tasks"] == 1 and allocated["task_todos"] == 1
                        assert allocated["task_workspaces"] == 1 and allocated["task_files"] == 1
                        async with host.engine.connect() as conn:
                            table = task_tables()["files"].table
                            file = (await conn.execute(select(table).where(table.c.client_id == settings.client_id))).mappings().one()
                            assert file["path"] == "PLAN.md" and file["sha256"] == hashlib.sha256(PLAN.encode()).hexdigest()
                        assert (settings.artifacts_dir/file["blob_name"]).read_text(encoding="utf-8") == PLAN
                        assert backend_calls == [], "tasks/files alone must not allocate execution"
                    finally:
                        await worker.stop()
    on_the_host(root, scenario())
