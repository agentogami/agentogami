"""04.42 host bootstrap and durable scanner wake on the real shipped tools."""
import pytest
from sqlalchemy import select


@pytest.mark.postgres
def test_host_scanner_starts_created_task_once_without_blocking_conversation(pg_schema):
    from agentogami.hosts.scanner import Scanner
    from agentogami.hosts.task_start_schema import starts
    from agentogami.kernel.state import tables
    from agentogami.testing import tasks
    from agentogami.testing.reference.harness import ReferenceKernel
    harness = ReferenceKernel(pg_schema, client=tasks.fixture_client())
    harness.principal = harness.principal.model_copy(update={"scopes": frozenset({"tasks.read", "tasks.write"})})

    async def scenario(kernel):
        assert kernel.runtime._task_starts is not None, "host must bind the durable task starter"
        created = await tasks.admit(harness, kernel, (("create_task", dict(tasks.CREATE)),),
                                   session="caller-session", key="create")
        await tasks.execute(harness, kernel, created)
        [task] = (await tasks.rows(kernel, harness))["tasks"]
        scanner = Scanner(kernel.runtime, reconcile=kernel.recovery.reconcile_admitted)
        await scanner.scan_once()
        await scanner.scan_once()
        async with kernel.host.engine.connect() as conn:
            claims = (await conn.execute(select(starts).where(starts.c.client_id == harness.client_id))).mappings().all()
            assert len(claims) == 1 and claims[0]["status"] == "admitted"
            run = (await conn.execute(select(tables.runs).where(tables.runs.c.run_id == claims[0]["run_id"]))).mappings().one()
        assert run["session_id"] == task["task_session_id"] != "caller-session"
        assert run["input"].startswith(task["objective"] + "\n")
        assert claims[0]["request_key"] == "task:" + task["task_id"] + ":1"
        caller = await kernel.runtime._start_authenticated(harness.principal, "caller-session", "Next request", "next")
        assert caller != run["run_id"]
    harness._drive(scenario)
