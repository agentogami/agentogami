"""04.48: actual shipped callbacks/preparation, not model-claimed read receipts."""
import pytest

from agentogami.testing.conformance.composition import assembled, migrate
from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
from agentogami.testing.tasks import fixture_client
from agentogami.testing.fixture_harness import fixture_setup


@pytest.mark.postgres
def test_coding_file_native_protected_basename_creation_needs_no_write_approval(pg_schema):
    from contextlib import ExitStack
    from uuid import uuid4
    from sqlalchemy import select
    from agentogami.contracts import BlobRef
    from agentogami.kernel.state import tables
    from agentogami.testing import tasks
    from agentogami.testing.lost_response import _checked_contributions
    from agentogami.testing.task_fixture import TaskLostResponseFixture

    migrate(pg_schema)
    with assembled(fixture_client(),pg_schema) as composition:
        harness=tasks.harness_for(composition,pg_schema)
        async def scenario(kernel):
            surface=kernel.composer._assembled_surface(kernel.spec_ref)
            fence=kernel.composer._tasks.mutation_fence(surface.registry,kernel.composer._conditional_approval_defaults)
            with ExitStack() as stack:
                for fixture in surface.fixtures:
                    if type(fixture) is TaskLostResponseFixture:
                        stack.enter_context(fixture_setup(fixture, units=kernel.host.units,fence=fence,
                            artifacts=kernel.host.artifacts,artifact_fence=kernel.runtime.fence))
                session="coding-protected-create-"+uuid4().hex
                created=await tasks.admit(harness,kernel,(("create_task",dict(tasks.CREATE)),),
                    session=session,key=uuid4().hex)
                await tasks.execute(harness,kernel,created)
                task=(await tasks.rows(kernel,harness))["tasks"][0]["task_id"]
                # A virtual protected basename with harmless bytes; no host
                # credential file is opened and no approval is supplied.
                content="Ordinary fixture documentation."
                run=await tasks.admit(harness,kernel,(("ws_write",{
                    "task":task,"path":"credentials","content":content}),),session=session,key=uuid4().hex)
                [lease]=await kernel.runtime.claim("coding-protected-create",1)
                assert lease.run_id==run
                await kernel.runtime.execute(lease)
                async with kernel.host.engine.connect() as conn:
                    operations=(await conn.execute(select(tables.operations).where(tables.operations.c.run_id==run))).mappings().all()
                    approvals=(await conn.execute(select(tables.approvals).where(tables.approvals.c.run_id==run))).mappings().all()
                assert len(operations)==1 and operations[0]["status"]=="succeeded", (
                    "harmless protected-basename creation must reach the governed workspace write")
                assert approvals==[] and operations[0]["approval_id"] is None
                data=await tasks.rows(kernel,harness)
                [row]=data["files"]
                assert row["path"]=="credentials" and row["write_key"]==operations[0]["idempotency_key"]
                stored=await kernel.host.artifacts.open(BlobRef(name=row["blob_name"],sha256=row["sha256"],size=row["size"]))
                assert stored==content.encode("utf-8")
        with _checked_contributions(composition) as redemptions:
            harness._drive(scenario)
        assert len([item for item in redemptions if item[2]=="ws_write"])==1
        assert {tool.name:tool.approval.kind for tool in composition.bindings
                if tool.name in {"ws_write","ws_edit"}}=={"ws_write":"never","ws_edit":"never"}


@pytest.mark.postgres
@pytest.mark.parametrize("cancel", [False, True])
def test_coding_file_native_edit_lost_reply_preserves_prepared_result_and_one_effect(pg_schema, cancel):
    migrate(pg_schema)
    with assembled(fixture_client(),pg_schema) as composition:
        assert {tool.name for tool in composition.bindings} >= {"ws_edit","ws_grep","ws_glob"}, (
            "04.48 requires actual shipped coding file bindings")
        fixture=next(item for item in registered_fixtures(composition) if item.spec.name=="ws_edit")
        proof=lost_response(composition,pg_schema,fixture,cancel=cancel)
        assert checked_evidence(proof) and proof.effects==1
        assert proof.status==("unknown" if cancel else "succeeded")


@pytest.mark.postgres
def test_coding_file_native_edit_revoked_member_cannot_read_receipt_on_resend(pg_schema):
    from agentogami.testing.task_lost_response import task_lost_response
    migrate(pg_schema)
    with assembled(fixture_client(),pg_schema) as composition:
        fixture=next(item for item in registered_fixtures(composition) if item.spec.name=="ws_edit")
        proof=task_lost_response(composition,pg_schema,fixture,cancel=False,revoke=True)
        assert checked_evidence(proof) and proof.effects==1 and proof.calls==("send","send")
        assert proof.status=="unknown"


@pytest.mark.postgres
def test_coding_file_native_requires_actual_full_current_read_before_overwrite(pg_schema):
    """A run that never saw the file
    replaces it, with or without base_hash, and the result says what it replaced; a wrong base_hash is still refused, by name.
    The refusal of a file changed since the run saw it is tested in tests/hosts/test_task_file_preflight.py."""
    from contextlib import ExitStack
    from uuid import uuid4
    from sqlalchemy import select
    from agentogami.kernel.state import tables
    from agentogami.testing import tasks
    from agentogami.testing.lost_response import _checked_contributions
    from agentogami.testing.task_fixture import TaskLostResponseFixture
    migrate(pg_schema)
    with assembled(fixture_client(),pg_schema) as composition:
        assert any(tool.name=="ws_edit" for tool in composition.bindings), "04.48 needs guarded native editing"
        harness=tasks.harness_for(composition,pg_schema)
        async def scenario(kernel):
            surface=kernel.composer._assembled_surface(kernel.spec_ref)
            fence=kernel.composer._tasks.mutation_fence(surface.registry,kernel.composer._conditional_approval_defaults)
            with ExitStack() as stack:
                for fixture in surface.fixtures:
                    if type(fixture) is TaskLostResponseFixture:
                        stack.enter_context(fixture_setup(fixture, units=kernel.host.units,fence=fence,
                            artifacts=kernel.host.artifacts,artifact_fence=kernel.runtime.fence))
                session="coding-proof-"+uuid4().hex
                create=await tasks.admit(harness,kernel,(("create_task",dict(tasks.CREATE)),),session=session,key=uuid4().hex)
                await tasks.execute(harness,kernel,create)
                task=(await tasks.rows(kernel,harness))["tasks"][0]["task_id"]
                seed=await tasks.admit(harness,kernel,(("ws_write",{"task":task,"path":"note.txt","content":"original"}),),
                                       session=session,key=uuid4().hex)
                await tasks.execute(harness,kernel,seed)
                data=await tasks.rows(kernel,harness)
                digest=data["files"][0]["sha256"]
                files=1
                for script,expect in (
                    ((("ws_write",{"task":task,"path":"note.txt","content":"changed","base_hash":"0"*64}),),False),
                    ((("ws_write",{"task":task,"path":"note.txt","content":"changed","base_hash":digest}),),True),
                    ((("ws_write",{"task":task,"path":"note.txt","content":"replaced"}),),True),
                    ((("ws_edit",{"task":task,"path":"note.txt","old":"replaced","new":"edited"}),),True)):
                    run=await tasks.admit(harness,kernel,script,session=session,key=uuid4().hex)
                    await tasks.execute(harness,kernel,run)
                    async with kernel.host.engine.connect() as conn:
                        operations=(await conn.execute(select(tables.operations).where(tables.operations.c.run_id==run))).mappings().all()
                        returns=[part for row in (await conn.execute(select(tables.messages.c.payload).where(
                            tables.messages.c.run_id==run))).scalars() for part in row.get("parts",[])
                            if part.get("part_kind")=="tool-return"]
                    assert len(operations)==(1 if expect else 0), script
                    if expect:
                        assert operations[0]["status"]=="succeeded"
                        files+=1
                        if script[0][0]=="ws_write":
                            assert returns[0]["content"]["replaced"]=="an existing file of 1 lines", returns
                    else:
                        assert "base_hash is not the file" in str(returns) and "nothing was written" in str(returns), returns
                    data=await tasks.rows(kernel,harness)
                    assert len(data["files"])==files
        with _checked_contributions(composition):
            harness._drive(scenario)


@pytest.mark.postgres
def test_d755_a_runs_own_write_counts_as_its_read_for_the_next_edit(pg_schema):
    """In one run,
    a file the run wrote is edited next without a ws_read, as Claude Code and Hermes allow. The proof is the host's own write
    result in this run's stored messages (the attack, a write from an EARLIER run, stays refused in the test above)."""
    from contextlib import ExitStack
    from uuid import uuid4
    from sqlalchemy import select
    from agentogami.kernel.state import tables
    from agentogami.testing import tasks
    from agentogami.testing.lost_response import _checked_contributions
    from agentogami.testing.task_fixture import TaskLostResponseFixture
    migrate(pg_schema)
    with assembled(fixture_client(),pg_schema) as composition:
        harness=tasks.harness_for(composition,pg_schema)
        async def scenario(kernel):
            surface=kernel.composer._assembled_surface(kernel.spec_ref)
            fence=kernel.composer._tasks.mutation_fence(surface.registry,kernel.composer._conditional_approval_defaults)
            with ExitStack() as stack:
                for fixture in surface.fixtures:
                    if type(fixture) is TaskLostResponseFixture:
                        stack.enter_context(fixture_setup(fixture, units=kernel.host.units,fence=fence,
                            artifacts=kernel.host.artifacts,artifact_fence=kernel.runtime.fence))
                session="coding-own-write-"+uuid4().hex
                create=await tasks.admit(harness,kernel,(("create_task",dict(tasks.CREATE)),),session=session,key=uuid4().hex)
                await tasks.execute(harness,kernel,create)
                task=(await tasks.rows(kernel,harness))["tasks"][0]["task_id"]
                run=await tasks.admit(harness,kernel,(("ws_write",{"task":task,"path":"note.txt","content":"original\n"}),
                    ("ws_edit",{"task":task,"path":"note.txt","old":"original","new":"edited"}),
                    ("ws_edit",{"task":task,"path":"note.txt","old":"edited","new":"edited twice"})),
                    session=session,key=uuid4().hex)
                await tasks.execute(harness,kernel,run)
                async with kernel.host.engine.connect() as conn:
                    operations=(await conn.execute(select(tables.operations).where(tables.operations.c.run_id==run))).mappings().all()
                assert [row["status"] for row in operations]==["succeeded"]*3, operations
                data=await tasks.rows(kernel,harness)
                assert len(data["files"])==3
        with _checked_contributions(composition):
            harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("race",["aba-before-fence","aba-after-bytes","unrelated"])
def test_coding_file_native_checks_per_file_version_under_metadata_lock(pg_schema,race):
    from contextlib import ExitStack
    from uuid import uuid4
    from sqlalchemy import insert,select,update
    from agentogami.contracts import Scope
    from agentogami.hosts.task_schema import files,workspaces,tasks as task_roots
    from sqlalchemy.exc import OperationalError
    from agentogami.kernel.state import tables
    from agentogami.testing import tasks
    from agentogami.testing.lost_response import _checked_contributions
    from agentogami.testing.task_fixture import TaskLostResponseFixture
    migrate(pg_schema)
    with assembled(fixture_client(),pg_schema) as composition:
        harness=tasks.harness_for(composition,pg_schema)
        async def scenario(kernel):
            surface=kernel.composer._assembled_surface(kernel.spec_ref)
            fence=kernel.composer._tasks.mutation_fence(surface.registry,kernel.composer._conditional_approval_defaults)
            with ExitStack() as stack:
                fixtures=[f for f in surface.fixtures if type(f) is TaskLostResponseFixture]
                for fixture in fixtures:
                    stack.enter_context(fixture_setup(fixture, units=kernel.host.units,fence=fence,
                        artifacts=kernel.host.artifacts,artifact_fence=kernel.runtime.fence))
                session="coding-race-"+uuid4().hex
                created=await tasks.admit(harness,kernel,(("create_task",dict(tasks.CREATE)),),session=session,key=uuid4().hex)
                await tasks.execute(harness,kernel,created)
                task=(await tasks.rows(kernel,harness))["tasks"][0]["task_id"]
                seed=await tasks.admit(harness,kernel,(("ws_write",{"task":task,"path":"note.txt","content":"original"}),),
                    session=session,key=uuid4().hex)
                await tasks.execute(harness,kernel,seed)
                before=await tasks.rows(kernel,harness)
                old=before["files"][0]
                active={"run":None,"changed":False}

                async def concurrent_commit():
                    assert not active["changed"]
                    active["changed"]=True
                    # Trusted test actor commits new immutable rows/current index,
                    # never mutating the original file or its read evidence.
                    async with kernel.host.engine.begin() as conn:
                        if race=="unrelated":
                            added={**old,"file_id":"unrelated-"+uuid4().hex,"path":"other.txt","files_revision":2,
                                "write_key":"other-"+uuid4().hex}
                            await conn.execute(insert(files).values(**added))
                            manifest={"note.txt":old["file_id"],"other.txt":added["file_id"]}
                            version=2
                        else:
                            middle=await kernel.host.artifacts.put(Scope(client_id=harness.client_id,
                                tenant_id=harness.principal.tenant_id),b"intermediate","text/plain")
                            changed={**old,"file_id":"b-"+uuid4().hex,"files_revision":2,"write_key":"b-"+uuid4().hex,
                                "blob_name":middle.name,"sha256":middle.sha256,"size":middle.size}
                            restored={**old,"file_id":"restored-"+uuid4().hex,"files_revision":3,"write_key":"a-"+uuid4().hex}
                            await conn.execute(insert(files).values(**changed))
                            await conn.execute(insert(files).values(**restored))
                            manifest={"note.txt":restored["file_id"]}
                            version=3
                        await conn.execute(update(workspaces).where(workspaces.c.client_id==harness.client_id,
                            workspaces.c.tenant_id==harness.principal.tenant_id,workspaces.c.task_id==task)
                            .values(manifest=manifest,files_revision=version,revision=version-1))

                preflight=kernel.composer._tasks.file_preflight
                original=preflight.prepare
                original_check=preflight.check
                locked_checks=[]
                async def root_probe(*,locked):
                    try:
                        async with kernel.host.engine.begin() as conn:
                            await conn.execute(select(task_roots.c.task_id).where(task_roots.c.client_id==harness.client_id,
                                task_roots.c.tenant_id==harness.principal.tenant_id,task_roots.c.task_id==task)
                                .with_for_update(nowait=True))
                    except OperationalError as error:
                        assert locked and error.orig.sqlstate=="55P03", "unexpected root lock over byte I/O"
                    else:
                        assert not locked, "task ownership root lock was not retained through metadata UoW"
                async def checking(unit,run,prepared,key):
                    await original_check(unit,run,prepared,key)
                    if run.run_id==active["run"]:
                        await root_probe(locked=True)
                        locked_checks.append(True)
                preflight.check=checking
                async def preparation(unit,run,args,tool):
                    facts=await original(unit,run,args,tool)
                    if run.run_id==active["run"] and race!="aba-after-bytes":
                        await concurrent_commit()
                    return facts
                preflight.prepare=preparation
                guard=next(f.workspace._artifacts for f in fixtures if f.spec.name=="ws_edit")
                raw=guard._raw
                class RacingBytes:
                    async def put(self,*args):
                        await root_probe(locked=False)
                        result=await raw.put(*args)
                        if not active["changed"] and race=="aba-after-bytes":
                            await concurrent_commit()
                        return result
                    async def open(self,*args):
                        return await raw.open(*args)
                object.__setattr__(guard,"_raw",RacingBytes())
                try:
                    script=(("ws_read",{"task":task,"path":"note.txt"}),
                            ("ws_edit",{"task":task,"path":"note.txt","old":"original","new":"edited"}))
                    active["run"]=run=await tasks.admit(harness,kernel,script,session=session,key=uuid4().hex)
                    await tasks.execute(harness,kernel,run)
                finally:
                    preflight.prepare=original
                    preflight.check=original_check
                    object.__setattr__(guard,"_raw",raw)
                assert active["changed"],"race was not exercised"
                after=await tasks.rows(kernel,harness)
                index=after["workspaces"][0]
                current=next(f for f in after["files"] if f["file_id"]==index["manifest"]["note.txt"])
                async with kernel.host.engine.connect() as conn:
                    op=(await conn.execute(select(tables.operations).where(tables.operations.c.run_id==run))).mappings().one()
                if race=="unrelated":
                    assert len(locked_checks)==2, "both metadata UoWs must hold the ownership root"
                assert (op["status"]=="succeeded")== (race=="unrelated")
                assert current["sha256"]!=old["sha256"] if race=="unrelated" else current["sha256"]==old["sha256"]
                if race!="unrelated":
                    assert not any(f["write_key"]==op["idempotency_key"] for f in after["files"]),"stale metadata committed"
                assert len(after["files"])==3
        with _checked_contributions(composition):
            harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("approved",[False,True])
def test_coding_file_native_images_binary_and_credential_file_use_dispatch_approval(pg_schema,monkeypatch,approved):
    from base64 import b64decode
    from contextlib import ExitStack,asynccontextmanager
    from uuid import uuid4
    from sqlalchemy import insert,select
    from agentogami.contracts import PolicyApprovalSpec,Scope
    from agentogami.hosts.task_schema import files,workspaces
    from agentogami.kernel.state import tables
    from agentogami.testing import tasks
    from agentogami.testing.lost_response import _checked_contributions
    from agentogami.testing.task_fixture import TaskLostResponseFixture
    from agentogami.testing.reference import harness as reference
    if approved:
        original=reference.open_kernel
        @asynccontextmanager
        async def reviewers(*args,**kwargs):
            kwargs["_conditional_approval_defaults"]={"ws_read":PolicyApprovalSpec(reviewers={"role":"supervisor"})}
            async with original(*args,**kwargs) as kernel:
                yield kernel
        monkeypatch.setattr(reference,"open_kernel",reviewers)
    migrate(pg_schema)
    with assembled(fixture_client(),pg_schema) as composition:
        harness=tasks.harness_for(composition,pg_schema)
        async def scenario(kernel):
            surface=kernel.composer._assembled_surface(kernel.spec_ref)
            fence=kernel.composer._tasks.mutation_fence(surface.registry,kernel.composer._conditional_approval_defaults)
            with ExitStack() as stack:
                for fixture in surface.fixtures:
                    if type(fixture) is TaskLostResponseFixture:
                        stack.enter_context(fixture_setup(fixture, units=kernel.host.units,fence=fence,
                            artifacts=kernel.host.artifacts,artifact_fence=kernel.runtime.fence))
                session="coding-media-"+uuid4().hex
                created=await tasks.admit(harness,kernel,(("create_task",dict(tasks.CREATE)),),session=session,key=uuid4().hex)
                await tasks.execute(harness,kernel,created)
                task=(await tasks.rows(kernel,harness))["tasks"][0]["task_id"]
                # Trusted import of preexisting bytes, using real host artifacts
                # and immutable manifest rows. ws_write itself remains UTF-8.
                png=b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j6U8AAAAASUVORK5CYII=")
                imported={"image.png":(png,"image/png"),"binary.dat":(b"a\x00b","application/octet-stream"),
                    ".env":(b"PRIVATE_SETTING=internal","text/plain")}
                manifest={}
                async with kernel.host.engine.begin() as conn:
                    for path,(data,media) in imported.items():
                        blob=await kernel.host.artifacts.put(Scope(client_id=harness.client_id,
                            tenant_id=harness.principal.tenant_id),data,media)
                        ident=uuid4().hex
                        manifest[path]=ident
                        await conn.execute(insert(files).values(client_id=harness.client_id,tenant_id=harness.principal.tenant_id,
                            revision=0,task_id=task,file_id=ident,path=path,blob_name=blob.name,sha256=blob.sha256,size=blob.size,
                            files_revision=1,deleted=False,write_key="trusted-import",write_fingerprint="import",
                            receipt={"files":[]}))
                    await conn.execute(insert(workspaces).values(client_id=harness.client_id,tenant_id=harness.principal.tenant_id,
                        revision=0,task_id=task,files_revision=1,manifest=manifest))
                script=tuple(("ws_read",{"task":task,"path":path}) for path in imported)
                run=await tasks.admit(harness,kernel,script,session=session,key=uuid4().hex)
                await tasks.execute(harness,kernel,run)
                async with kernel.host.engine.connect() as conn:
                    operations=(await conn.execute(select(tables.operations).where(tables.operations.c.run_id==run))).mappings().all()
                    approvals=(await conn.execute(select(tables.approvals).where(tables.approvals.c.run_id==run))).mappings().all()
                    messages=(await conn.execute(select(tables.messages.c.payload).where(tables.messages.c.run_id==run)
                        .order_by(tables.messages.c.idx))).scalars().all()
                assert len(operations)==len(approvals)==(1 if approved else 0)
                if approved:
                    assert operations[0]["status"]=="succeeded" and approvals[0]["status"]=="consumed"
                return run,messages
        with _checked_contributions(composition) as redemptions:
            run,messages=harness._drive(scenario)
        def blocks(value):
            if isinstance(value,dict):
                yield value
                for item in value.values():
                    yield from blocks(item)
            elif isinstance(value,list):
                for item in value:
                    yield from blocks(item)
        import json
        requests=[json.loads(request.sent.body) for request in harness.model_census(run).http_requests]
        assert any(block.get("type")=="image" and block.get("source",{}).get("media_type")=="image/png"
            for request in requests for block in blocks(request)),"image must reach actual SDK/provider wire as image content"
        from pydantic_ai.messages import ToolReturnPart
        returns=[part.content for msg in harness.tool_census(run).messages for part in msg.parts
                 if isinstance(part,ToolReturnPart)]
        assert any(isinstance(content,dict) and content.get("kind")=="binary" for content in returns)
        assert any("PRIVATE_SETTING" in str(content) for content in returns)==approved
        assert len([r for r in redemptions if r[2]=="ws_read"])==(3 if approved else 2)


@pytest.mark.postgres
@pytest.mark.parametrize("bad",["malformed","credential","formed-result"])
def test_coding_file_native_edit_refuses_secret_and_malformed_before_operation(pg_schema,bad):
    from contextlib import ExitStack
    from uuid import uuid4
    from sqlalchemy import select
    from agentogami.kernel.state import tables
    from agentogami.testing import tasks
    from agentogami.testing.lost_response import _checked_contributions
    from agentogami.testing.task_fixture import TaskLostResponseFixture
    migrate(pg_schema)
    with assembled(fixture_client(),pg_schema) as composition:
        harness=tasks.harness_for(composition,pg_schema)
        async def scenario(kernel):
            surface=kernel.composer._assembled_surface(kernel.spec_ref)
            fence=kernel.composer._tasks.mutation_fence(surface.registry,kernel.composer._conditional_approval_defaults)
            with ExitStack() as stack:
                for fixture in surface.fixtures:
                    if type(fixture) is TaskLostResponseFixture:
                        stack.enter_context(fixture_setup(fixture, units=kernel.host.units,fence=fence,
                            artifacts=kernel.host.artifacts,artifact_fence=kernel.runtime.fence))
                session="coding-secret-"+uuid4().hex
                created=await tasks.admit(harness,kernel,(("create_task",dict(tasks.CREATE)),),session=session,key=uuid4().hex)
                await tasks.execute(harness,kernel,created)
                task=(await tasks.rows(kernel,harness))["tasks"][0]["task_id"]
                seed=await tasks.admit(harness,kernel,(("ws_write",{"task":task,"path":"note.txt","content":"sk_tail"}),),
                    session=session,key=uuid4().hex)
                await tasks.execute(harness,kernel,seed)
                args={"task":task,"path":"note.txt","old":"tail","new":"live_"+"x"*32}
                token="sk_live_"+"x"*32 # synthetic credential detector input, never a secret
                if bad=="malformed":
                    args["replace_all"]={"credential":token}
                elif bad=="credential":
                    args["new"]=token
                script=(("ws_read",{"task":task,"path":"note.txt"}),("ws_edit",args))
                run=await tasks.admit(harness,kernel,script,session=session,key=uuid4().hex)
                await tasks.execute(harness,kernel,run)
                async with kernel.host.engine.connect() as conn:
                    ops=(await conn.execute(select(tables.operations).where(tables.operations.c.run_id==run))).mappings().all()
                    payloads=(await conn.execute(select(tables.messages.c.payload).where(tables.messages.c.run_id==run))).scalars().all()
                assert not ops and len((await tasks.rows(kernel,harness))["files"])==1
                # The model's own original call exists, but its recoverable SDK
                # retry and fixed preparation refusal never echo the raw input.
                retries=[part for msg in payloads for part in msg.get("parts",[]) if part.get("part_kind")=="retry-prompt"]
                assert token not in str(retries)
                if bad!="formed-result":
                    # B2-02: a credential value is refused with its reason (the line of the new text); malformed input
                    # with its cause too (it was the fixed sentence "Workspace request refused"), never the input itself
                    expected="line 1 of the new text looks like a credential value; read it from a credential ref instead" \
                        if bad=="credential" else "replace_all is true or false"
                    assert len(retries)==1 and expected in str(retries[0]["content"])
                else:
                    # B2-02: the edit passed its own checks but formed a credential: preparation refuses it, and dispatch shows the
                    # model the reason (the line of the whole file), not "This call could not be authorized."
                    returns=[part for msg in payloads for part in msg.get("parts",[])
                             if part.get("part_kind")=="tool-return" and part.get("tool_name")=="ws_edit"]
                    assert len(returns)==1, returns
                    assert "line 1 looks like a credential value; read it from a credential ref instead" in str(returns[0]["content"])
                from agentogami.contracts import RunStatus
                assert (await kernel.runtime.result(run,harness.principal)).status is RunStatus.COMPLETED
        with _checked_contributions(composition):
            harness._drive(scenario)


@pytest.mark.postgres
def test_coding_file_write_meeting_a_held_policy_lock_says_nothing_was_saved_to_the_task_files(pg_schema, monkeypatch):
    """Re-look M-1 of reference run 9's hang fix: ws_write's busy refusal (its namespace fence meets the policy lock
    held EXCLUSIVE) is a no-effect failure whose text says what is true: the content blob may already be
    stored, but nothing was saved to the task files (no files revision). Plant: LockBusy's generic "nothing was
    written"."""
    from contextlib import ExitStack
    from uuid import uuid4
    from sqlalchemy import select
    import agentogami.hosts.tasks as hosts_tasks
    from agentogami.kernel.state import tables
    from agentogami.testing import tasks
    from agentogami.testing.lock_busy import contended
    from agentogami.testing.task_fixture import TaskLostResponseFixture

    migrate(pg_schema)
    with assembled(fixture_client(),pg_schema) as composition:
        harness=tasks.harness_for(composition,pg_schema)
        async def scenario(kernel):
            surface=kernel.composer._assembled_surface(kernel.spec_ref)
            fence=kernel.composer._tasks.mutation_fence(surface.registry,kernel.composer._conditional_approval_defaults)
            with ExitStack() as stack:
                for fixture in surface.fixtures:
                    if type(fixture) is TaskLostResponseFixture:
                        stack.enter_context(fixture_setup(fixture, units=kernel.host.units,fence=fence,
                            artifacts=kernel.host.artifacts,artifact_fence=kernel.runtime.fence))
                session="coding-busy-"+uuid4().hex
                created=await tasks.admit(harness,kernel,(("create_task",dict(tasks.CREATE)),),
                    session=session,key=uuid4().hex)
                await tasks.execute(harness,kernel,created)
                task=(await tasks.rows(kernel,harness))["tasks"][0]["task_id"]
                seen=[]
                monkeypatch.setattr(hosts_tasks,"current_revision",
                    contended(hosts_tasks.current_revision,harness.client_id,seen=seen))
                run=await tasks.admit(harness,kernel,(("ws_write",{
                    "task":task,"path":"notes.md","content":"Ordinary text."}),),session=session,key=uuid4().hex)
                [lease]=await kernel.runtime.claim("coding-busy",1)
                await kernel.runtime.execute(lease)
                async with kernel.host.engine.connect() as conn:
                    [operation]=(await conn.execute(select(tables.operations).where(tables.operations.c.run_id==run))).mappings().all()
                assert seen and seen[0] is not None, "ws_write never met the held lock"
                assert operation["status"]=="failed", operation["status"]
                assert "nothing was saved to the task files" in operation["receipt"]["model_result"], operation["receipt"]
                assert (await tasks.rows(kernel,harness))["files"]==[]
        harness._drive(scenario)
