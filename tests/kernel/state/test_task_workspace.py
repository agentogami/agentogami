"""04.45 / L9: real namespace + filesystem workspace acceptance."""
import importlib.util
from datetime import timedelta

import pytest

from agentogami.adapters.artifacts.filesystem import FilesystemArtifactStore
from agentogami.contracts import ArtifactMissing
from agentogami.kernel.state import SqlUnitOfWorkFactory, namespaces as ns
from test_capability_namespaces import call, deps_for, runtime
from test_task_schema import running, store_for, task_values

pytestmark = pytest.mark.postgres


def test_workspace_bytes_first_and_preconditions(state_db, tmp_path, monkeypatch):
    assert importlib.util.find_spec("agentogami.capabilities.tasks.workspace") is not None, (
        "04.45 must bind bytes-first workspace revisions to the current scoped task"
    )
    from agentogami.capabilities.tasks.workspace import Workspace, WorkspaceRefused
    from agentogami.hosts.task_artifacts import GuardedTaskArtifacts, task_artifact_names
    owner = running(state_db)
    root = tmp_path/"workspace-bytes"

    async def go(engine):
        store = store_for(engine, owner)
        units = SqlUnitOfWorkFactory(engine)
        fence = runtime(units,owner["deadline"]-timedelta(days=1)).fence
        raw = FilesystemArtifactStore(root,client_id="c1",referenced=task_artifact_names(units,"c1"))
        guarded = GuardedTaskArtifacts(raw,units=units,fence=fence)
        workspace = Workspace(store,artifacts=guarded)
        with call(ns,deps_for(owner)):
            async with store.transaction() as tx: await tx.insert("tasks",task_values())
            assert await workspace.list("task-a") == ()
            assert not root.exists(), "list/read must not create the lazy workspace or bytes directory"
            async with store.transaction() as tx: assert await tx.get("workspaces","task-a") is None
            with pytest.raises(WorkspaceRefused):
                await workspace.read("task-a","missing.md")
            assert not root.exists()
            put = raw.put
            async def bytes_then_crash(*args):
                await put(*args)
                raise RuntimeError("crash after bytes before row")
            with monkeypatch.context() as patch:
                patch.setattr(raw,"put",bytes_then_crash)
                with pytest.raises(RuntimeError,match="crash after bytes"):
                    await workspace.write("task-a","PLAN.md","first",write_key="crashed")
            assert len(list(root.iterdir())) == 1
            async with store.transaction() as tx: assert await tx.get("workspaces","task-a") is None
            assert await raw.collect_unreferenced(owner["deadline"]) == 1, "orphan bytes must remain collectable"
            first = await workspace.write("task-a","PLAN.md","\ufefffirst\r\n",write_key="first")
            assert first["files_revision"] == 1
            assert (await workspace.read("task-a","PLAN.md"))["content"] == "\ufefffirst\r\n"
            assert [item["path"] for item in await workspace.list("task-a")] == ["PLAN.md"]
            saved = sorted(p.name for p in root.iterdir())
            with pytest.raises(WorkspaceRefused):
                await workspace.write("task-a","PLAN.md","stale",base_hash="0"*64,write_key="stale")
            for path in ("../escape","a/../escape","C:/escape","C:escape","//host/share","a\\b","CON.txt","file:stream","a."):
                with pytest.raises(WorkspaceRefused):
                    await workspace.write("task-a",path,"safe",write_key="path-attack")
            for content in ("API_KEY=not-a-real-fixture-key","Authorization: Bearer test-credential-only",
                            "postgresql://user:test-password@host/db","-----BEGIN PRIVATE KEY-----\nfixture\n-----END PRIVATE KEY-----",
                            "0"*32+"."+"ReviewFixtureAb12"*2):
                with pytest.raises(WorkspaceRefused):
                    await workspace.write("task-a","secret.txt",content,write_key="credential-attack")
            assert sorted(p.name for p in root.iterdir()) == saved, "refusals precede blob writes"
            second = await workspace.write("task-a","PLAN.md","second",base_hash=first["sha256"],write_key="second")
            assert second["files_revision"] == 2
            assert await workspace.write("task-a","PLAN.md","second",base_hash=first["sha256"],write_key="second") == second
            assert len(list(root.iterdir())) == 2, "lost acknowledgement replay must not add a revision or blob"
            assert await raw.collect_unreferenced(owner["deadline"]) == 0, "committed current AND history bytes survive GC"
            async with store.transaction() as tx:
                manifest = await tx.get("workspaces","task-a")
                row = await tx.get("files",manifest["manifest"]["PLAN.md"])
                assert (await tx.get("tasks","task-a"))["revision"] == 0, "file revision is independent of task metadata"
            (root/row["blob_name"]).write_bytes(b"corrupt")
            with pytest.raises(ArtifactMissing,match="hash_mismatch"):
                await workspace.read("task-a","PLAN.md")
            (root/row["blob_name"]).unlink()
            with pytest.raises(ArtifactMissing,match="missing"):
                await workspace.read("task-a","PLAN.md")
    state_db.run(go)

def test_task_artifact_put_holds_live_run_fence_and_releases_after_cancel(state_db,tmp_path,monkeypatch):
    from sqlalchemy import select
    from sqlalchemy.exc import OperationalError
    from agentogami.contracts import GuardViolation,Scope,StaleGeneration
    from agentogami.hosts.task_artifacts import GuardedTaskArtifacts,task_artifact_names
    from agentogami.kernel.state import tables
    owner=running(state_db)
    async def go(engine):
        units=SqlUnitOfWorkFactory(engine)
        raw=FilesystemArtifactStore(tmp_path/"fenced-bytes",client_id="c1",referenced=task_artifact_names(units,"c1"))
        guarded=GuardedTaskArtifacts(raw,units=units,fence=runtime(units,owner["deadline"]-timedelta(days=1)).fence)
        scope=Scope(client_id="c1",tenant_id="t1")
        with call(ns,deps_for(owner,generation=2)):
            with pytest.raises(StaleGeneration): await guarded.put(scope,b"stale","text/plain")
        assert not raw.root.exists(), "stale generation must fail BEFORE any byte side effect"
        cancelled=[False]
        put=raw.put
        async def checked_put(*args):
            async with engine.connect() as other:
                with pytest.raises(OperationalError) as caught:
                    await other.execute(select(tables.runs).where(tables.runs.c.run_id==owner["run_id"]).with_for_update(nowait=True))
                assert caught.value.orig.sqlstate=="55P03"
            result=await put(*args)
            cancelled[0]=True
            return result
        with call(ns,deps_for(owner),cancelled=lambda:cancelled[0]):
            with monkeypatch.context() as patch:
                patch.setattr(raw,"put",checked_put)
                with pytest.raises(GuardViolation): await guarded.put(scope,b"safe","text/plain")
        async with engine.begin() as other:
            assert (await other.execute(select(tables.runs).where(tables.runs.c.run_id==owner["run_id"]).with_for_update(nowait=True))).first()
        assert await raw.collect_unreferenced(owner["deadline"])==1
    state_db.run(go)


def test_workspace_migration_is_one_forward_atomic_expansion(fresh_schema,tmp_path):
    import shutil
    from pathlib import Path
    from alembic import command
    from alembic.script import ScriptDirectory
    from sqlalchemy import text
    from agentogami.kernel.state import migrate
    from agentogami.testing.db import run_async
    script=ScriptDirectory.from_config(migrate.alembic_config())
    version=script.get_revision("0009")
    assert len(script.get_heads())==1 and version.down_revision=="0008"
    assert version.module.migration_kind=="expand" and not hasattr(version.module,"downgrade")
    copied=tmp_path/"workspace-migrations"
    assert copied.resolve().is_relative_to(tmp_path.resolve())
    shutil.copytree(Path(migrate.__file__).with_name("migrations"),copied,
                    ignore=shutil.ignore_patterns("__pycache__","*.pyc"))
    planted=next((copied/"versions").glob("0009_*.py"))
    with planted.open("a",encoding="utf-8",newline="") as target:
        target.write("\n    op.execute('SELECT 1/0')\n")
    async def go():
        engine=fresh_schema.engine()
        try:
            async with engine.connect() as conn:
                def upgrade(sync):
                    config=migrate.alembic_config()
                    config.set_main_option("script_location",str(copied))
                    config.attributes["connection"]=sync
                    command.upgrade(config,"head")
                with pytest.raises(Exception,match="division by zero"): await conn.run_sync(upgrade)
            async with engine.connect() as conn:
                assert (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()=="0008"
                schema=engine.get_execution_options()["schema_translate_map"]["cap_tasks"]
                for table in ("files","workspaces"):
                    assert (await conn.execute(text("SELECT to_regclass(:name)"),{"name":f'"{schema}".{table}'})).scalar_one() is None
        finally: await engine.dispose()
    run_async(go())


def test_workspace_native_callbacks_report_known_no_effect_after_rollback(state_db,tmp_path):
    from types import SimpleNamespace
    from agentogami.capabilities.tasks.workspace import make_tools
    from agentogami.contracts import AuthorizedAction,EffectClass,OutcomeKind
    from agentogami.hosts.task_artifacts import GuardedTaskArtifacts,task_artifact_names
    from agentogami.kernel.dispatch.prepare import prepare,prepare_write
    owner=running(state_db)
    task=state_db.new_id("workspace-callback")
    async def go(engine):
        store=store_for(engine,owner)
        units=SqlUnitOfWorkFactory(engine)
        raw=FilesystemArtifactStore(tmp_path/"callback-bytes",client_id="c1",referenced=task_artifact_names(units,"c1"))
        guarded=GuardedTaskArtifacts(raw,units=units,fence=runtime(units,owner["deadline"]-timedelta(days=1)).fence)
        bindings={binding.spec.name:binding for binding in make_tools(store,artifacts=guarded,idempotency_window_s=600.0)}
        deps=deps_for(owner)
        async def write(target,path,content,key,base=None):
            binding=bindings["ws_write"]
            proposed=await prepare_write(deps.identity,binding.spec,tool_call_id=key,
                args={"task":target,"path":path,"content":content,"base_hash":base},context=SimpleNamespace(deps=None))
            action=AuthorizedAction(prepared=proposed,approval_id=None,reservation_id=None,idempotency_key=key,generation=1)
            return await binding.fn(action,SimpleNamespace(deps=None))
        with call(ns,deps):
            async with store.transaction() as tx: await tx.insert("tasks",task_values(task,creation=task))
            result=await write(task,"safe.txt","safe","callback-safe")
            assert result.kind is OutcomeKind.SUCCESS and result.receipt["files_revision"]==1
            denied=await write(task,"safe.txt","stale","callback-stale","0"*64)
            assert denied.kind is OutcomeKind.NO_EFFECT_FAILURE
            missing=await write("missing-task","safe.txt","safe","callback-missing")
            assert missing.kind is OutcomeKind.NO_EFFECT_FAILURE
        with call(ns,deps,effect=EffectClass.READ):
            binding=bindings["ws_read"]
            proposed=prepare(deps.identity,binding.spec,tool_call_id="callback-read-missing",args={"task":task,"path":"missing.txt"})
            action=AuthorizedAction(prepared=proposed,approval_id=None,reservation_id=None,idempotency_key="callback-read-missing",generation=1)
            result=await binding.fn(action,SimpleNamespace(deps=None))
            assert result.kind is OutcomeKind.NO_EFFECT_FAILURE
        assert len(list(raw.root.iterdir()))==1
    state_db.run(go)


def test_workspace_component_revoked_retry_refuses_without_erasing_committed_effect(state_db,tmp_path):
    from types import SimpleNamespace
    from sqlalchemy import select
    from agentogami.capabilities.tasks.workspace import make_tools
    from agentogami.contracts import AuthorizedAction,OutcomeKind
    from agentogami.hosts.task_artifacts import GuardedTaskArtifacts,task_artifact_names
    from agentogami.hosts.task_schema import tasks,files
    from agentogami.kernel.dispatch.prepare import prepare_write
    owner=running(state_db)
    member=running(state_db,subject="member")
    stranger=running(state_db,subject="stranger")
    task=state_db.new_id("workspace-retry")
    async def go(engine):
        units=SqlUnitOfWorkFactory(engine)
        store=store_for(engine,owner)
        raw=FilesystemArtifactStore(tmp_path/"retry-bytes",client_id="c1",referenced=task_artifact_names(units,"c1"))
        guard=GuardedTaskArtifacts(raw,units=units,fence=runtime(units,owner["deadline"]-timedelta(days=1)).fence)
        binding=make_tools(store,artifacts=guard,idempotency_window_s=600.0)[0]
        with call(ns,deps_for(owner)):
            async with store.transaction() as tx: await tx.insert("tasks",task_values(task,creation=task))
        async def action_for(row,key):
            proposed=await prepare_write(deps_for(row).identity,binding.spec,tool_call_id=key,
                args={"task":task,"path":"note.txt","content":"safe","base_hash":None},
                context=SimpleNamespace(deps=None))
            return AuthorizedAction(prepared=proposed,approval_id=None,reservation_id=None,idempotency_key=key,generation=1)
        denied=await action_for(stranger,"initial-refusal")
        with call(ns,deps_for(stranger)):
            assert (await binding.fn(denied,SimpleNamespace(deps=None))).kind is OutcomeKind.NO_EFFECT_FAILURE
        assert not raw.root.exists(), "initial refusal cannot write bytes"
        action=await action_for(member,"same-key")
        with call(ns,deps_for(member)):
            first=await binding.fn(action,SimpleNamespace(deps=None))
            assert first.kind is OutcomeKind.SUCCESS
            replay=await binding.fn(action,SimpleNamespace(deps=None))
            assert replay.kind is OutcomeKind.SUCCESS and replay.receipt==first.receipt
        saved=sorted(p.name for p in raw.root.iterdir())
        assert len(saved)==1, "authorized replay reuses the original bytes and receipt"
        # Lost first reply, then revoked membership: no receipt access or new write.
        async with engine.begin() as conn:
            await conn.execute(tasks.update().where(tasks.c.task_id==task).values(members=[]))
        with call(ns,deps_for(member)):
            retry=await binding.fn(action,SimpleNamespace(deps=None))
        assert retry.kind is OutcomeKind.NO_EFFECT_FAILURE and retry.receipt is None
        assert sorted(p.name for p in raw.root.iterdir())==saved
        async with engine.connect() as conn:
            persisted=(await conn.execute(select(files.c.write_key,files.c.receipt).where(files.c.task_id==task))).all()
        assert len(persisted)==1 and persisted[0].write_key=="same-key"
        assert persisted[0].receipt=={"files_revision":1,"files":[dict(first.receipt)]}
        # This is the resend's result only. Shared dispatch/followup must retain
        # the prior UNCERTAIN aggregate; the native workspace fixture proves it.
    state_db.run(go)


def test_workspace_guard_checks_live_call_scope_revocation_and_retention_failure(state_db,tmp_path,monkeypatch):
    import asyncio
    from sqlalchemy import text
    from sqlalchemy.exc import ProgrammingError
    from agentogami.contracts import BlobRef,EffectClass,GuardViolation,Scope
    from agentogami.capabilities.tasks.workspace import Workspace,WorkspaceRefused
    from agentogami.hosts.task_artifacts import GuardedTaskArtifacts,task_artifact_names
    from agentogami.hosts.task_schema import tasks
    owner=running(state_db)
    attackers=[running(state_db,**options) for options in (
        {"subject":"stranger"},{"tenant":"other"},{"client":"other"},{"subject":"member"})]
    task=state_db.new_id("workspace-guard")
    async def go(engine):
        store=store_for(engine,owner)
        units=SqlUnitOfWorkFactory(engine)
        raw=FilesystemArtifactStore(tmp_path/"guard-bytes",client_id="c1",referenced=task_artifact_names(units,"c1"))
        guarded=GuardedTaskArtifacts(raw,units=units,fence=runtime(units,owner["deadline"]-timedelta(days=1)).fence)
        workspace=Workspace(store,artifacts=guarded)
        with call(ns,deps_for(owner)):
            async with store.transaction() as tx: await tx.insert("tasks",task_values(task,creation=task))
            await workspace.write(task,"owned.txt","safe",write_key="guard-owned")
            async with store.transaction() as tx:
                state=await tx.get("workspaces",task)
                row=await tx.get("files",state["manifest"]["owned.txt"])
            ref=BlobRef(name=row["blob_name"],sha256=row["sha256"],size=row["size"])
            with pytest.raises(GuardViolation):
                await guarded.put(Scope(client_id="other",tenant_id="t1"),b"bad","text/plain")
            async def copied_task():
                with pytest.raises(GuardViolation): await guarded.open(ref)
            await asyncio.create_task(copied_task())
        with pytest.raises(GuardViolation): await guarded.open(ref)
        for attacker in attackers[:-1]:
            with call(ns,deps_for(attacker),effect=EffectClass.READ):
                with pytest.raises(WorkspaceRefused): await workspace.list(task)
                with pytest.raises(GuardViolation): await guarded.open(ref)
        with call(ns,deps_for(owner),effect=EffectClass.READ):
            with pytest.raises(GuardViolation):
                await guarded.put(Scope(client_id="c1",tenant_id="t1"),b"bad","text/plain")
        with call(ns,deps_for(attackers[-1]),effect=EffectClass.READ):
            assert await guarded.open(ref) == b"safe"
            original_open=raw.open
            async def revoke_after_read(value):
                data=await original_open(value)
                async with engine.begin() as conn:
                    await conn.execute(tasks.update().where(tasks.c.task_id==task).values(members=[]))
                return data
            with monkeypatch.context() as patch:
                patch.setattr(raw,"open",revoke_after_read)
                with pytest.raises(GuardViolation): await guarded.open(ref)
        cancelled=[False]
        with call(ns,deps_for(owner),cancelled=lambda:cancelled[0]):
            original_put=raw.put
            async def cancel_after_write(*args):
                value=await original_put(*args)
                cancelled[0]=True
                return value
            with monkeypatch.context() as patch:
                patch.setattr(raw,"put",cancel_after_write)
                with pytest.raises(GuardViolation):
                    await workspace.write(task,"cancelled.txt","safe",write_key="guard-cancel")
        cancelled[0]=False
        with call(ns,deps_for(owner),effect=EffectClass.READ):
            assert [f["path"] for f in await workspace.list(task)] == ["owned.txt"]
        assert await task_artifact_names(units,"other")([ref.name]) == set()
        before=sorted(p.name for p in raw.root.iterdir())
        # A real failed capability retention query must prevent ALL deletion,
        # even if the core-artifacts part of the union succeeded.
        schema=engine.get_execution_options()["schema_translate_map"]["cap_tasks"]
        async with engine.begin() as conn:
            await conn.execute(text(f'ALTER TABLE "{schema}".files RENAME TO files_unavailable'))
        try:
            with pytest.raises(ProgrammingError): await raw.collect_unreferenced(owner["deadline"])
            assert sorted(p.name for p in raw.root.iterdir()) == before
        finally:
            async with engine.begin() as conn:
                await conn.execute(text(f'ALTER TABLE "{schema}".files_unavailable RENAME TO files'))
        assert await raw.collect_unreferenced(owner["deadline"]) == 1
    state_db.run(go)


def test_workspace_stale_base_hash_race_commits_one_revision_and_collects_loser(state_db,tmp_path,monkeypatch):
    import asyncio
    from agentogami.capabilities.tasks.workspace import Workspace,WorkspaceRefused
    from agentogami.hosts.task_artifacts import GuardedTaskArtifacts,task_artifact_names
    first,second=running(state_db),running(state_db)
    task=state_db.new_id("workspace-race")
    async def go(engine):
        units=SqlUnitOfWorkFactory(engine)
        raw=FilesystemArtifactStore(tmp_path/"race-bytes",client_id="c1",referenced=task_artifact_names(units,"c1"))
        def workspace(row):
            return Workspace(store_for(engine,row),artifacts=GuardedTaskArtifacts(raw,units=units,
                fence=runtime(units,row["deadline"]-timedelta(days=1)).fence))
        own=workspace(first)
        with call(ns,deps_for(first)):
            async with own._store.transaction() as tx: await tx.insert("tasks",task_values(task,creation=task))
            initial=await own.write(task,"same.txt","initial",write_key="race-initial")
        put=raw.put
        arrived=0
        ready=asyncio.Event()
        async def concurrent_put(*args):
            nonlocal arrived
            value=await put(*args)
            arrived+=1
            if arrived==2: ready.set()
            await ready.wait()
            return value
        async def attempt(row,value,key):
            with call(ns,deps_for(row)):
                return await workspace(row).write(task,"same.txt",value,base_hash=initial["sha256"],write_key=key)
        cas=ns._NamespaceTransaction.compare_and_set
        snapshots=0
        both_snapshots=asyncio.Event()
        async def concurrent_cas(tx,table,key,**kwargs):
            nonlocal snapshots
            if table=="workspaces" and key==task:
                snapshots+=1
                if snapshots==2: both_snapshots.set()
                await both_snapshots.wait()
            return await cas(tx,table,key,**kwargs)
        with monkeypatch.context() as patch:
            patch.setattr(raw,"put",concurrent_put)
            patch.setattr(ns._NamespaceTransaction,"compare_and_set",concurrent_cas)
            results=await asyncio.wait_for(asyncio.gather(attempt(first,"winner-A","race-A"),
                attempt(second,"winner-B","race-B"),return_exceptions=True),timeout=15)
        assert sum(isinstance(value,WorkspaceRefused) for value in results)==1,results
        assert sum(isinstance(value,dict) for value in results)==1,results
        with call(ns,deps_for(first)):
            current=await own.read(task,"same.txt")
            assert current["files_revision"]==2 and current["content"] in {"winner-A","winner-B"}
        assert len(list(raw.root.iterdir()))==3
        assert await raw.collect_unreferenced(first["deadline"])==1
    state_db.run(go)


def test_workspace_manifest_batches_are_atomic_complete_and_independent(state_db,tmp_path,monkeypatch):
    from agentogami.capabilities.tasks import workspace as module
    from agentogami.hosts.task_artifacts import GuardedTaskArtifacts,task_artifact_names
    assert hasattr(module.Workspace,"write_many"), "04.45 must CAS one files revision for an entire manifest update"
    owner=running(state_db)
    task=state_db.new_id("workspace-batch")
    async def go(engine):
        store=store_for(engine,owner)
        units=SqlUnitOfWorkFactory(engine)
        raw=FilesystemArtifactStore(tmp_path/"batch-bytes",client_id="c1",referenced=task_artifact_names(units,"c1"))
        guarded=GuardedTaskArtifacts(raw,units=units,fence=runtime(units,owner["deadline"]-timedelta(days=1)).fence)
        workspace=module.Workspace(store,artifacts=guarded)
        with call(ns,deps_for(owner)):
            async with store.transaction() as tx: await tx.insert("tasks",task_values(task,creation=task))
            first=await workspace.write_many(task,{"A.md":{"content":"one"},"B.md":{"content":"two"}},write_key="batch-first")
            assert first["files_revision"] == 1 and len(first["files"]) == 2
            old={item["path"]:item["sha256"] for item in first["files"]}
            with pytest.raises(module.WorkspaceRefused):
                await workspace.write_many(task,{"A.md":{"content":"new-A","base_hash":old["A.md"]},
                    "B.md":{"content":"new-B","base_hash":"0"*64}},write_key="batch-stale")
            assert (await workspace.read(task,"A.md"))["content"] == "one"
            assert (await workspace.read(task,"B.md"))["content"] == "two"
            # No arbitrary file-count policy: all101 entries remain visible.
            entries={f"files/{i:03}.txt":{"content":f"safe note {i}"} for i in range(101)}
            many=await workspace.write_many(task,entries,write_key="batch-many")
            assert many["files_revision"] == 2
            complete=await workspace.list(task)
            assert len(complete)==103 and {p["path"] for p in complete} == {"A.md","B.md",*entries}
            assert (await workspace.read(task,"files/100.txt"))["content"] == "safe note 100"
            before=sorted(p.name for p in raw.root.iterdir())
            with monkeypatch.context() as patch:
                patch.setattr(module,"MAX_MANIFEST_BYTES",1)
                with pytest.raises(module.WorkspaceRefused):
                    await workspace.write(task,"overflow.txt","safe",write_key="overflow")
            assert sorted(p.name for p in raw.root.iterdir()) == before, "index refusal precedes byte I/O"
            async with store.transaction() as tx:
                assert (await tx.get("workspaces",task))["files_revision"] == 2
                assert (await tx.get("tasks",task))["revision"] == 0
    state_db.run(go)
