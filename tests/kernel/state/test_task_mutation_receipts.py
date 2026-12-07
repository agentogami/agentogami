"""04.43: durable per-key receipts are scoped, immutable and atomic with CAS."""
import pytest
from sqlalchemy import select

from agentogami.contracts import GuardViolation
from agentogami.hosts.task_schema import task_tables
from agentogami.kernel.state import namespaces as ns
from test_capability_namespaces import call, deps_for
from test_task_schema import insert_task, running, store_for, task_values

pytestmark = pytest.mark.postgres


def test_task_mutation_receipt_survives_later_revision_and_rolls_back_with_cas(state_db):
    assert "mutation_receipts" in task_tables(), "04.43 needs an immutable receipt for each mutation key"
    owner = running(state_db)
    foreigners = [running(state_db, **options) for options in (
        {"subject": "stranger"}, {"tenant": "foreign"}, {"client": "foreign"})]
    member = running(state_db, subject="member")
    async def go(engine):
        store = store_for(engine, owner)
        def receipt(key, revision):
            return {"receipt_id": key, "task_id": "receipt-task", "tool": "todo_write",
                "mutation_key": key, "fingerprint": "content-"+key, "base_revision": revision,
                "result": {"task_id": "receipt-task", "revision": revision+1, "todos": []}}
        with call(ns, deps_for(owner)):
            async with store.transaction() as tx:
                await insert_task(tx, task_values("receipt-task"))
            async with store.transaction() as tx:
                assert await tx.compare_and_set("tasks", "receipt-task", expected_revision=0, values={"state": "active"})
                await tx.insert("mutation_receipts", receipt("first-key", 0))
            async with store.transaction() as tx:
                assert await tx.compare_and_set("tasks", "receipt-task", expected_revision=1, values={"state": "paused"})
                await tx.insert("mutation_receipts", receipt("later-key", 1))
            with pytest.raises(RuntimeError, match="rollback receipt"):
                async with store.transaction() as tx:
                    assert await tx.compare_and_set("tasks", "receipt-task", expected_revision=2, values={"state": "active"})
                    await tx.insert("mutation_receipts", receipt("rolled-back", 2))
                    raise RuntimeError("rollback receipt")
            async with store.transaction() as tx:
                first = await tx.get("mutation_receipts", "first-key")
                assert dict(first["result"]) == {"task_id": "receipt-task", "revision": 1, "todos": ()}
                assert (await tx.get("tasks", "receipt-task"))["revision"] == 2
                assert await tx.get("mutation_receipts", "rolled-back") is None
            with pytest.raises(GuardViolation, match="immutable"):
                async with store.transaction() as tx:
                    await tx.compare_and_set("mutation_receipts", "first-key", expected_revision=0, values={"result": {}})
        for foreign in foreigners:
            with call(ns, deps_for(foreign)):
                async with store.transaction() as tx:
                    assert await tx.get("mutation_receipts", "first-key") is None
        with call(ns, deps_for(member)):
            async with store.transaction() as tx:
                assert (await tx.get("mutation_receipts", "first-key"))["base_revision"] == 0
        table = task_tables()["mutation_receipts"].table
        async with engine.connect() as conn:
            assert len((await conn.execute(select(table))).all()) == 2
    state_db.run(go)


def test_task_mutation_receipts_migration_is_one_atomic_forward_expansion(fresh_schema):
    import shutil
    import tempfile
    from pathlib import Path
    from alembic import command
    from alembic.script import ScriptDirectory
    from sqlalchemy import text
    from agentogami.kernel.state import migrate
    from agentogami.testing.db import run_async
    script = ScriptDirectory.from_config(migrate.alembic_config())
    assert len(script.get_heads()) == 1, "the shipped migrations retain one forward history"
    version = script.get_revision("0010")
    assert version.down_revision == "0009" and version.module.migration_kind == "expand"
    assert not hasattr(version.module, "downgrade")
    with tempfile.TemporaryDirectory(prefix="b0443-") as temporary:
        copied = Path(temporary) / "migrations"
        shutil.copytree(Path(migrate.__file__).with_name("migrations"), copied,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        planted = next((copied/"versions").glob("0010_*.py"))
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
                    assert (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one() == "0009"
                    schema = engine.get_execution_options()["schema_translate_map"]["cap_tasks"]
                    assert (await conn.execute(text("SELECT to_regclass(:name)"),
                        {"name": f'"{schema}".mutation_receipts'})).scalar_one() is None
            finally:
                await engine.dispose()
        run_async(go())
