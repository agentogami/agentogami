"""04.41 schema slice: real PG constraints, ownership and immutable user source.

Hermes kanban create_task: atomic task/link insertion; reference get_owned: owner
and tenant predicates. Namespace mechanics are reused, with shipped declarations.
"""
import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError

from agentogami.contracts import GuardViolation
from agentogami.hosts.task_schema import task_tables
from agentogami.kernel.dispatch.namespaces import namespace_context
from agentogami.kernel.state import SqlUnitOfWorkFactory, namespaces as ns, tables
from test_capability_namespaces import call, deps_for, runtime

pytestmark = pytest.mark.postgres


def task_values(key="task-a", *, creation="request-a", fingerprint="original"):
    return dict(task_id=key, principal={"client_id": "c1", "tenant_id": "t1", "subject_id": "u1"},
        members=["member"], repository=None, base_revision=None, objective="The user's exact objective.",
        source_message={"run_id": "source-run", "idx": 0, "part": 0}, constraints=[], done_criteria=[],
        state="open", waiting_reason=None, scope_snapshot={}, spend_limit=100, max_runs=1,
        auto_resume=False, resume_cap=0, task_session_id="task-session-"+key, creation_key=creation,
        fingerprint=fingerprint)


def running(db, *, client="c1", tenant="t1", subject="u1"):
    row = db.run_row(client_id=client, tenant_id=tenant, principal=db.principal(client, tenant, subject),
                     lease_owner="worker", lease_expires_at=db.run_row()["deadline"])
    db.insert(tables.runs, row)
    return row


def store_for(engine, row):
    units = SqlUnitOfWorkFactory(engine)
    return ns.NamespaceStore("tasks", task_tables(), units=units,
        fence=runtime(units, row["deadline"]-timedelta(days=1)).fence, authority=namespace_context)


async def insert_task(tx, values):
    row = await tx.insert("tasks", values)
    await tx.insert("todos", {"task_id": values["task_id"], "items": []})
    await tx.insert("links", {"link_id": "link-"+values["task_id"], "task_id": values["task_id"],
                              "kind": "conversation", "target": "session-original"})
    return row


def test_task_schema_matches_migration_and_scoped_child_keys(state_db):
    async def go(engine):
        async with engine.connect() as conn:
            mapping = engine.get_execution_options().get("schema_translate_map", {})
            schema = mapping.get("cap_tasks", "cap_tasks")
            def checked(sync):
                inspector = inspect(sync)
                for name, item in task_tables().items():
                    assert {c["name"] for c in inspector.get_columns(name, schema=schema)} == set(item.table.c.keys())
                    primary = inspector.get_pk_constraint(name, schema=schema)["constrained_columns"]
                    assert primary == ["client_id", "tenant_id", item.key]
                    for fk in inspector.get_foreign_keys(name, schema=schema):
                        if name == 'tasks':
                            assert fk['name'] == 'fk_task_execution_operation'
                            assert fk['constrained_columns'] == ['execution_scope_operation']
                            assert fk['referred_columns'] == ['op_id'] and fk['referred_table'] == 'operations'
                            continue
                        assert fk["constrained_columns"] == ["client_id", "tenant_id", "task_id"]
                        assert fk["referred_table"] == "tasks" and fk["referred_schema"] == schema
                assert next(c for c in inspector.get_columns('tasks', schema=schema)
                            if c['name'] == 'execution_scope_operation')['nullable'] is True
            await conn.run_sync(checked)
    state_db.run(go)


def test_task_registration_freezes_user_objective_and_scopes_member_children(state_db):
    client = state_db.new_id("task-schema")
    owner = running(state_db, client=client)
    others = [running(state_db, **{"client": client, **options}) for options in (
        {"subject": "stranger"}, {"tenant": "other"}, {"client": "other"}, {"subject": "member"})]
    async def go(engine):
        store = store_for(engine, owner)
        with call(ns, deps_for(owner)):
            async with store.transaction() as tx:
                original = await insert_task(tx, task_values())
                assert original["owner_subject_id"] == "u1" and original["revision"] == 0
            for field, value in (("objective", "forged"), ("source_message", {"run_id": "forged"}),
                                 ("principal", {}), ("task_session_id", "forged"), ("creation_key", "forged"),
                                 ("fingerprint", "forged")):
                with pytest.raises(GuardViolation, match="immutable"):
                    async with store.transaction() as tx:
                        await tx.compare_and_set("tasks", "task-a", expected_revision=0, values={field: value})
        for row in others[:-1]:
            with call(ns, deps_for(row)):
                async with store.transaction() as tx:
                    assert await tx.get("tasks", "task-a") is None
                    assert await tx.get("todos", "task-a") is None
                    assert await tx.list("links", equal={}, limit=10) == ()
                with pytest.raises(GuardViolation, match="ownership root"):
                    async with store.transaction() as tx:
                        await tx.insert("links", {"link_id": "forged", "task_id": "task-a", "kind": "conversation", "target": row["session_id"]})
        with call(ns, deps_for(others[-1])):
            async with store.transaction() as tx:
                assert (await tx.get("tasks", "task-a"))["objective"] == original["objective"]
                assert len(await tx.list("tasks", equal={}, limit=10)) == 1
                await tx.insert("links", {"link_id": "member-link", "task_id": "task-a", "kind": "conversation", "target": others[-1]["session_id"]})
            with pytest.raises(GuardViolation, match="immutable"):
                async with store.transaction() as tx:
                    await tx.compare_and_set("links", "member-link", expected_revision=0, values={"target": "elsewhere"})
    state_db.run(go)


def test_task_creation_constraints_arbitrate_race_and_rollback_all_rows(state_db):
    client = state_db.new_id("task-race")
    first, second = running(state_db, client=client), running(state_db, client=client)
    async def go(engine):
        store = store_for(engine, first)
        arrived, release = asyncio.Event(), asyncio.Event()
        async def attempt(row, signal):
            with call(ns, deps_for(row)):
                async with store.transaction() as tx:
                    assert await tx.get("tasks", "task-a") is None
                    if signal:
                        arrived.set()
                        await release.wait()
                    else:
                        await arrived.wait()
                        release.set()
                    return await insert_task(tx, task_values())
        results = await asyncio.gather(attempt(first, True), attempt(second, False), return_exceptions=True)
        assert sum(isinstance(result, IntegrityError) for result in results) == 1, results
        assert sum(not isinstance(result, BaseException) for result in results) == 1
        with call(ns, deps_for(first)):
            async with store.transaction() as tx:
                assert (await tx.get("tasks", "task-a"))["fingerprint"] == "original"
                assert len(await tx.list("todos", equal={}, limit=10)) == 1
                assert len(await tx.list("links", equal={}, limit=10)) == 1
            with pytest.raises(IntegrityError):
                async with store.transaction() as tx:
                    await insert_task(tx, task_values("task-b", fingerprint="different"))
            with pytest.raises(RuntimeError, match="before commit"):
                async with store.transaction() as tx:
                    await insert_task(tx, task_values("rolled-back", creation="rollback"))
                    raise RuntimeError("before commit")
            async with store.transaction() as tx:
                assert await tx.get("tasks", "task-b") is None
                assert await tx.get("tasks", "rolled-back") is None
                assert await tx.get("todos", "rolled-back") is None
                assert await tx.get("links", "link-rolled-back") is None
    state_db.run(go)
