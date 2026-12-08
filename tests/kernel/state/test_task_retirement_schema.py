"""04.42 review: forward-only retirement migration preserves frozen 0011 rows."""
from datetime import datetime, timezone
import shutil
import tempfile
from pathlib import Path

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import insert, select, text, update
from sqlalchemy.exc import IntegrityError

from agentogami.contracts import Principal
from agentogami.hosts.task_schema import tasks
from agentogami.hosts.task_start_schema import starts
from agentogami.hosts.task_starter import _claim, _digest
from agentogami.kernel.state import migrate
from agentogami.testing.db import run_async
from test_task_schema import task_values


@pytest.mark.postgres
@pytest.mark.parametrize("fail", [False, True])
def test_task_retirement_expansion_preserves_old_claim_digest_and_is_atomic(fresh_schema, fail):
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    revision = scripts.get_revision("0012")
    assert len(scripts.get_heads()) == 1 and revision.down_revision == "0011"
    assert revision.module.migration_kind == "expand" and not hasattr(revision.module, "downgrade")
    principal = Principal(client_id="c1", tenant_id="t1", subject_id="u1", kind="user", scopes={"tasks.write"})
    claim = dict(client_id="c1", tenant_id="t1", task_id="old", seq=1, wake_key="initial",
        request_key="task:old:1", session_id="task-session-old", input="exact frozen brief",
        principal=principal.model_dump(mode="json"), request_input=None, task_revision=0,
        reason="initial", predecessor_run_id=None, predecessor_session_id=None, authorization_op_id=None,
        status="pending", run_id=None, context_exhausted_generation=None)
    claim["fingerprint"] = _digest(claim)
    with tempfile.TemporaryDirectory(prefix="f0442-retirement-") as temporary:
        copied = Path(temporary) / "migrations"
        shutil.copytree(Path(migrate.__file__).with_name("migrations"), copied,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        if fail:
            with next((copied / "versions").glob("0012_*.py")).open("a", encoding="utf-8", newline="") as target:
                target.write("\n    op.execute('SELECT 1/0')\n")
        async def scenario():
            engine = fresh_schema.engine()
            def upgrade(sync, version, location=None):
                config = migrate.alembic_config()
                config.attributes["connection"] = sync
                if location:
                    config.set_main_option("script_location", str(location))
                command.upgrade(config, version)
            try:
                async with engine.connect() as conn:
                    await conn.run_sync(upgrade, "0011")
                async with engine.begin() as conn:
                    await conn.execute(insert(tasks).values(**{**task_values("old"), "client_id": "c1",
                        "tenant_id": "t1", "revision": 0, "owner_subject_id": "u1"}))
                    await conn.execute(insert(starts).values(**claim))
                async with engine.connect() as conn:
                    if fail:
                        with pytest.raises(Exception, match="division by zero"):
                            await conn.run_sync(upgrade, "head", copied)
                    else:
                        await conn.run_sync(upgrade, "head")
                async with engine.connect() as conn:
                    assert (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one() == ("0011" if fail else scripts.get_current_head())
                    schema = engine.get_execution_options()["schema_translate_map"]["cap_tasks"]
                    columns = (await conn.execute(text("SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema=:schema AND table_name='starts'"), {"schema": schema})).scalars().all()
                    assert ("retired_by" in columns) is not fail
                    old = (await conn.execute(select(*(starts.c[name] for name in claim)))).mappings().one()
                    assert dict(old) == claim and _claim(old) == _claim(claim)
                if not fail:
                    # SQL CHECK must reject NULL too: a missing reason is not
                    # an audited retirement, even with actor/time present.
                    with pytest.raises(IntegrityError):
                        async with engine.begin() as conn:
                            await conn.execute(update(starts).values(status="retired", retired_by="u1",
                                retired_at=datetime(2026, 10, 14, tzinfo=timezone.utc)))
            finally:
                await engine.dispose()
        run_async(scenario())
