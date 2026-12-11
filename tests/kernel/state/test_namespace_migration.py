"""04.40 / one atomic history, isolated physical capability schemas."""
from pathlib import Path
import asyncio
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text, MetaData, Table, Column, Text

from agentogami.kernel.state import migrate
from agentogami.testing.db import isolated_schema, run_async


@pytest.mark.postgres
def test_capability_namespace_translation_covers_parallel_raw_ddl_and_subprocess(pg_schema):
    names=[]
    base=create_engine(pg_schema.url)
    try:
        with base.connect() as conn:
            before={r[0] for r in conn.execute(text("SELECT nspname FROM pg_namespace WHERE nspname LIKE 'cap_%'"))}
        with isolated_schema(pg_schema.url) as left, isolated_schema(pg_schema.url) as right:
            names=[left.name,right.name]
            async def go(schema):
                engine=schema.engine()
                try:
                    mapping=engine.get_execution_options().get("schema_translate_map",{})
                    assert mapping.get("cap_tasks") == schema.name+"_cap_tasks", "04.40 must translate capability schemas per test"
                    async with engine.begin() as conn:
                        await conn.execute(text("CREATE SCHEMA cap_tasks"))
                        md=MetaData()
                        table=Table("translation_probe",md,Column("value",Text),schema="cap_tasks")
                        await conn.run_sync(md.create_all)
                        await conn.execute(table.insert().values(value=schema.name))
                    async with engine.connect() as conn:
                        assert (await conn.execute(table.select())).scalar_one() == schema.name
                finally: await engine.dispose()
            async def parallel():
                await asyncio.gather(go(left),go(right))
            run_async(parallel())
            repo=Path(__file__).resolve().parents[3]
            entry="import pathlib,agentogami,runpy,sys; assert pathlib.Path(agentogami.__file__).resolve().is_relative_to(pathlib.Path.cwd()); sys.argv=['alembic',*sys.argv[1:]]; runpy.run_module('alembic',run_name='__main__')"
            def run_cli(schema):
                child=subprocess.run([sys.executable,"-B","-c",entry,"-c",str(repo/"alembic.ini"),"-x",f"url={schema.url.render_as_string(hide_password=False)}","upgrade","head"],cwd=repo,capture_output=True,text=True,timeout=90)
                assert child.returncode == 0, child.stdout+child.stderr
            # Alembic's op/context proxies are process globals. Parallel test
            # sessions migrate in separate processes, just like worker startup.
            with isolated_schema(pg_schema.url) as child_left, isolated_schema(pg_schema.url) as child_right:
                names.extend((child_left.name,child_right.name))
                with ThreadPoolExecutor(max_workers=2) as workers:
                    pending=[workers.submit(run_cli,schema) for schema in (child_left,child_right)]
                    for completed in pending: completed.result(timeout=100)
                with base.connect() as conn:
                    for schema in (child_left,child_right):
                        assert conn.execute(text("SELECT count(*) FROM pg_namespace WHERE nspname LIKE :prefix"),
                                            {"prefix":schema.name+"_cap_%"}).scalar_one()==8
        with base.connect() as conn:
            assert {r[0] for r in conn.execute(text("SELECT nspname FROM pg_namespace WHERE nspname LIKE 'cap_%'"))} == before
            for name in names:
                assert not conn.execute(text("SELECT nspname FROM pg_namespace WHERE nspname LIKE :prefix"),{"prefix":name+"%"}).all()
        try:
            with isolated_schema(pg_schema.url) as failed:
                names.append(failed.name)
                run_async(go(failed))
                run_cli(failed)
                raise RuntimeError("simulated body failure")
        except RuntimeError as exc: assert str(exc) == "simulated body failure"
        with base.connect() as conn:
            assert not conn.execute(text("SELECT nspname FROM pg_namespace WHERE nspname LIKE :prefix"),{"prefix":names[-1]+"%"}).all()
    finally: base.dispose()


@pytest.mark.postgres
def test_capability_namespace_revision_is_forward_only_and_atomic(fresh_schema,tmp_path):
    script=ScriptDirectory.from_config(migrate.alembic_config())
    assert len(script.get_heads()) == 1, "the shipped migrations retain one forward history"
    assert script.get_current_head() == "0070"
    assert script.get_revision("0033").down_revision == "0032"
    assert script.get_revision("0033").module.migration_kind == "expand"
    assert script.get_revision("0034").down_revision == "0033"
    assert script.get_revision("0034").module.migration_kind == "expand"
    assert script.get_revision("0035").down_revision == "0034"
    assert script.get_revision("0035").module.migration_kind == "expand"  # S9: erased_runs lookup indexes
    assert script.get_revision("0036").down_revision == "0035"
    assert script.get_revision("0036").module.migration_kind == "expand"  # 05.56: credential invites, who entered a value
    assert script.get_revision("0037").down_revision == "0036"
    assert script.get_revision("0037").module.migration_kind == "expand"  # Knowledge sources carry their workspace
    assert script.get_revision("0032").down_revision == "0031"
    assert script.get_revision("0032").module.migration_kind == "expand"
    assert script.get_revision("0031").down_revision == "0030"
    assert script.get_revision("0031").module.migration_kind == "expand"
    assert not hasattr(script.get_revision("0031").module,"downgrade")
    assert script.get_revision("0030").down_revision == "0029"
    assert script.get_revision("0030").module.migration_kind == "contract"
    assert not hasattr(script.get_revision("0030").module,"downgrade")
    assert script.get_revision("0029").down_revision == "0028"
    assert script.get_revision("0029").module.migration_kind == "expand"
    assert not hasattr(script.get_revision("0029").module,"downgrade")
    assert script.get_revision("0028").down_revision == "0027"
    assert script.get_revision("0028").module.migration_kind == "expand"
    assert not hasattr(script.get_revision("0028").module,"downgrade")
    assert script.get_revision("0027").down_revision == "0026"
    assert script.get_revision("0027").module.migration_kind == "expand"
    assert not hasattr(script.get_revision("0027").module,"downgrade")
    assert script.get_revision("0026").down_revision == "0025"
    assert script.get_revision("0026").module.migration_kind == "expand"
    assert not hasattr(script.get_revision("0026").module,"downgrade")
    assert script.get_revision("0025").down_revision == "0024"
    assert script.get_revision("0025").module.migration_kind == "expand"
    assert not hasattr(script.get_revision("0025").module,"downgrade")
    assert script.get_revision("0024").down_revision == "0023"
    assert script.get_revision("0024").module.migration_kind == "expand"
    assert not hasattr(script.get_revision("0024").module,"downgrade")
    assert script.get_revision("0023").down_revision == "0022"
    assert script.get_revision("0023").module.migration_kind == "expand"
    assert not hasattr(script.get_revision("0023").module,"downgrade")
    assert script.get_revision("0022").down_revision == "0021"
    assert not hasattr(script.get_revision("0022").module,"downgrade")
    assert script.get_revision("0021").down_revision == "0020"
    assert not hasattr(script.get_revision("0021").module,"downgrade")
    assert script.get_revision("0020").down_revision == "0019"
    assert not hasattr(script.get_revision("0020").module,"downgrade")
    assert script.get_revision("0019").down_revision == "0018"
    assert not hasattr(script.get_revision("0019").module,"downgrade")
    assert script.get_revision("0018").down_revision == "0017"
    assert not hasattr(script.get_revision("0018").module,"downgrade")
    assert script.get_revision("0017").down_revision == "0016"
    assert script.get_revision("0016").down_revision == "0015"
    assert script.get_revision("0015").down_revision == "0014"
    assert script.get_revision("0014").down_revision == "0013"
    assert script.get_revision("0013").down_revision == "0012"
    assert script.get_revision("0012").down_revision == "0011"
    assert script.get_revision("0011").down_revision == "0010"
    assert script.get_revision("0010").down_revision == "0009"
    assert script.get_revision("0009").down_revision == "0008"
    assert script.get_revision("0008").down_revision == "0007"
    assert script.get_revision("0007").down_revision == "0006"
    assert not hasattr(script.get_revision("0007").module,"downgrade")
    source=Path(migrate.__file__).with_name("migrations")
    copied=tmp_path/"migrations"
    shutil.copytree(source,copied,ignore=shutil.ignore_patterns("__pycache__","*.pyc"))
    version=next((copied/"versions").glob("0007_*.py"))
    with version.open("a",encoding="utf-8",newline="") as f: f.write("\n    op.execute('SELECT 1/0')\n")
    async def go():
        engine=fresh_schema.engine()
        try:
            async with engine.connect() as conn:
                def apply(sync):
                    config=migrate.alembic_config(); config.set_main_option("script_location",str(copied)); config.attributes["connection"]=sync
                    command.upgrade(config,"head")
                with pytest.raises(Exception,match="division by zero"): await conn.run_sync(apply)
            async with engine.connect() as conn:
                assert (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one() == "0006"
                assert not (await conn.execute(text("SELECT nspname FROM pg_namespace WHERE nspname LIKE :prefix"),{"prefix":fresh_schema.name+"_cap_%"})).all()
        finally: await engine.dispose()
    run_async(go())


@pytest.mark.postgres
def test_namespace_snapshot_covers_every_shipped_schema(fresh_schema):
    from schema_snapshot_writer import snapshot_schema
    result=snapshot_schema(fresh_schema)
    assert set(result.get("namespaces",{})) == {"cap_tasks","cap_exec","cap_trg","cap_ver","cap_credentials","cap_knowledge","cap_quality","cap_memory"}, "schema snapshot must cover capability namespaces"
    async def add_table():
        engine=fresh_schema.engine()
        try:
            metadata=MetaData()
            Table("namespace_snapshot_probe",metadata,Column("value",Text),schema="cap_tasks")
            async with engine.begin() as conn: await conn.run_sync(metadata.create_all)
        finally: await engine.dispose()
    run_async(add_table())
    changed=snapshot_schema(fresh_schema,migrate=False)
    assert "namespace_snapshot_probe" in changed["namespaces"]["cap_tasks"]["tables"]
    assert "namespace_snapshot_probe" not in changed["tables"]


def test_sealed_credential_revision_is_forward_and_not_a_capability_fence_exemption():
    from agentogami.kernel.state.namespace_schemas import SCHEMAS
    from agentogami.kernel.state.namespaces import CAPABILITY_SCHEMAS
    script = ScriptDirectory.from_config(migrate.alembic_config())
    assert script.get_heads() == ["0070"]
    assert script.get_revision("0026").down_revision == "0025"
    assert script.get_revision("0026").module.migration_kind == "expand"
    assert not hasattr(script.get_revision("0026").module,"downgrade")
    assert script.get_revision("0025").down_revision == "0024"
    assert script.get_revision("0025").module.migration_kind == "expand"
    assert not hasattr(script.get_revision("0025").module, "downgrade")
    assert script.get_revision("0024").down_revision == "0023"
    assert script.get_revision("0023").down_revision == "0022"
    assert script.get_revision("0023").module.migration_kind == "expand"
    assert not hasattr(script.get_revision("0023").module, "downgrade")
    assert script.get_revision("0020").down_revision == "0019"
    assert not hasattr(script.get_revision("0020").module, "downgrade")
    assert script.get_revision("0019").down_revision == "0018"
    assert script.get_revision("0018").down_revision == "0017"
    assert script.get_revision("0017").down_revision == "0016"
    assert not hasattr(script.get_revision("0017").module, "downgrade")
    assert "cap_credentials" in SCHEMAS
    assert "cap_credentials" not in CAPABILITY_SCHEMAS.values(), "host custody never grants capability/run namespace writes"
