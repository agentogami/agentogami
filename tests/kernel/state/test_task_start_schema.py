"""04.42 private start claims migrate atomically and stay outside model stores."""
import pytest


@pytest.mark.postgres
def test_task_run_binding_reads_only_admitted_exact_owned_run(state_db):
    from sqlalchemy import insert, update
    from agentogami.contracts import Principal
    from agentogami.hosts import task_start_schema
    from agentogami.hosts.task_schema import tasks
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state import SqlUnitOfWorkFactory, namespaces as ns
    from test_task_schema import running, store_for, insert_task, task_values
    from test_capability_namespaces import call, deps_for
    resolver = getattr(task_start_schema, "task_for_run", None)
    assert callable(resolver), "context refresh needs the authoritative admitted start binding"
    row = running(state_db)
    other = running(state_db)
    async def go(engine):
        with call(ns, deps_for(row)):
            async with store_for(engine, row).transaction() as tx:
                await insert_task(tx, task_values("bound"))
        units = SqlUnitOfWorkFactory(engine)
        async with units(scope_of(Principal.model_validate(row["principal"]))) as uow:
            run, other_run = await uow.runs.get(row["run_id"]), await uow.runs.get(other["run_id"])
        async def read(value=run):
            async with units(scope_of(value.principal)) as uow:
                return await resolver(uow, value)
        assert await read() is None  # Task session and conversation links grant nothing.
        claim = dict(client_id=row["client_id"], tenant_id=row["tenant_id"], task_id="bound", seq=1,
            wake_key="initial", request_key="task:bound:1", session_id=row["session_id"], input="brief",
            principal=row["principal"], request_input=None, fingerprint="test-frozen", task_revision=0,
            reason="initial", predecessor_run_id=None, predecessor_session_id=None, authorization_op_id=None,
            status="pending", run_id=None, context_exhausted_generation=None)
        async with engine.begin() as conn:
            await conn.execute(insert(task_start_schema.starts).values(**claim))
        assert await read() is None
        async with engine.begin() as conn:
            await conn.execute(update(task_start_schema.starts).values(status="admitted", run_id=row["run_id"]))
        found = await read()
        assert found["task_id"] == "bound" and found["objective"] == "The user's exact objective."
        found["members"].append("forged")
        assert (await read())["members"] == ["member"]
        assert await read(other_run) is None
        assert await read(run.model_copy(update={"session_id": "forged"})) is None
        assert await read(run.model_copy(update={"principal": run.principal.model_copy(update={"tenant_id": "other"})})) is None
        async with engine.begin() as conn:
            await conn.execute(update(tasks).where(tasks.c.task_id == "bound").values(owner_subject_id="other", members=[]))
        assert await read() is None
    state_db.run(go)


def test_task_start_claims_are_not_capability_store_aliases():
    from agentogami.hosts.task_schema import task_tables
    from agentogami.hosts.task_start_schema import starts, automatic_resumes
    assert not {"starts", "automatic_resumes"} & set(task_tables())
    assert set(starts.primary_key.columns.keys()) == {"client_id", "tenant_id", "task_id", "seq"}
    assert set(automatic_resumes.primary_key.columns.keys()) == {"client_id", "tenant_id", "task_id", "run_id", "generation"}


@pytest.mark.postgres
def test_task_start_migration_rolls_back_claims_and_authority_column(fresh_schema):
    import shutil
    import tempfile
    from pathlib import Path
    from alembic import command
    from alembic.script import ScriptDirectory
    from sqlalchemy import text
    from agentogami.kernel.state import migrate
    from agentogami.testing.db import run_async
    script = ScriptDirectory.from_config(migrate.alembic_config())
    assert len(script.get_heads()) == 1
    version = script.get_revision("0011")
    assert version.down_revision == "0010" and version.module.migration_kind == "expand"
    assert not hasattr(version.module, "downgrade")
    with tempfile.TemporaryDirectory(prefix="b0442-") as temporary:
        copied = Path(temporary) / "migrations"
        shutil.copytree(Path(migrate.__file__).with_name("migrations"), copied,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        planted = next((copied / "versions").glob("0011_*.py"))
        with planted.open("a", encoding="utf-8", newline="") as target:
            target.write("\n    op.execute('SELECT 1/0')\n")
        async def go():
            engine = fresh_schema.engine()
            try:
                async with engine.connect() as conn:
                    def upgrade(sync):
                        config = migrate.alembic_config()
                        config.set_main_option("script_location", str(copied))
                        config.attributes["connection"] = sync
                        command.upgrade(config, "head")
                    with pytest.raises(Exception, match="division by zero"):
                        await conn.run_sync(upgrade)
                async with engine.connect() as conn:
                    assert (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one() == "0010"
                    schema = engine.get_execution_options()["schema_translate_map"]["cap_tasks"]
                    for name in ("starts", "automatic_resumes"):
                        assert (await conn.execute(text("SELECT to_regclass(:name)"),
                            {"name": f'"{schema}".{name}'})).scalar_one() is None
                    assert (await conn.execute(text("SELECT count(*) FROM information_schema.columns "
                        "WHERE table_schema=:schema AND table_name='tasks' AND column_name='auto_resume_operation'"),
                        {"schema": schema})).scalar_one() == 0
                    assert (await conn.execute(text("SELECT to_regclass(:name)"),
                        {"name": f'"{schema}".mutation_receipts'})).scalar_one() is not None
            finally:
                await engine.dispose()
        run_async(go())
