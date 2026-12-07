"""04.51 forward-only journal migration and transaction rollback proof."""
from pathlib import Path
import shutil
import tempfile

from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import text

from agentogami.kernel.state import migrate
from agentogami.testing.db import run_async


@pytest.mark.postgres
@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.parametrize("number,previous", [("0013", "0012"), ("0014", "0013")])
def test_execution_journal_migration_is_atomic_forward_expansion(fresh_schema, fail, number, previous):
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision(number)
    assert len(scripts.get_heads()) == 1 and revision.down_revision == previous
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")
    plant_root = Path(tempfile.gettempdir()) / "b0452"
    plant_root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="migration-", dir=plant_root) as temporary:
        assert Path(temporary).resolve().parent == plant_root.resolve()
        copied = Path(temporary) / "migrations"
        shutil.copytree(Path(migrate.__file__).with_name("migrations"), copied,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        if fail:
            with next((copied / "versions").glob(number + "_*.py")).open("a", encoding="utf-8", newline="") as target:
                target.write("\n    op.execute('SELECT 1/0')\n")
        async def scenario():
            engine = fresh_schema.engine()
            def upgrade(connection, version, location=None):
                config = migrate.alembic_config()
                config.attributes["connection"] = connection
                if location is not None:
                    config.set_main_option("script_location", str(location))
                command.upgrade(config, version)
            try:
                async with engine.connect() as connection:
                    await connection.run_sync(upgrade, previous)
                schema = engine.get_execution_options()["schema_translate_map"]["cap_exec"]
                if number == "0014":
                    async with engine.begin() as connection:
                        await connection.execute(text(f'INSERT INTO "{schema}".journal '
                            '(client_id,tenant_id,op_id,run_id,container_name,network_mode,fingerprint,journal_ref,state,image_digest,argv_hash,egress_used,generation,deadline,request,limits) '
                            "VALUES ('c','t','o','r','old-container','none','fp','ref','begun','image','argv',false,1,now(),'{}','{}')"))
                async with engine.connect() as connection:
                    if fail:
                        with pytest.raises(Exception, match="division by zero"):
                            await connection.run_sync(upgrade, number, copied)
                    else:
                        await connection.run_sync(upgrade, number)
                async with engine.connect() as connection:
                    assert (await connection.execute(text("SELECT version_num FROM alembic_version"))).scalar_one() == (previous if fail else number)
                    schema = engine.get_execution_options()["schema_translate_map"]["cap_exec"]
                    found = (await connection.execute(text("SELECT count(*) FROM information_schema.tables "
                        "WHERE table_schema=:schema AND table_name='journal'"), {"schema": schema})).scalar_one()
                    assert found == (0 if fail and number == "0013" else 1)
                    if number == "0014":
                        old = (await connection.execute(text(f'SELECT * FROM "{schema}".journal'))).mappings().one()
                        assert old["op_id"] == "o" and old["network_mode"] == "none" and old["egress_used"] is False
                        assert ("egress_policy" in old) is not fail
                        if not fail:
                            assert old["egress_policy"] is None and old["egress_policy_hash"] is None
            finally:
                await engine.dispose()
        run_async(scenario())
