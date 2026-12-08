"""04.41 F3: lose acknowledgement AFTER the real namespace transaction commits.

The production callback, admitted action, token and store are unchanged. Only
the store's UoW factory is wrapped by the offline checker to lose one reply.
Hermes kanban transaction + reference durable-write precautions, on real Postgres.
"""
from contextlib import ExitStack, asynccontextmanager
from dataclasses import replace
from uuid import uuid4

from sqlalchemy import select

from agentogami.contracts import RunStatus
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.state import tables
from agentogami.testing.fakes.connector import ResponseLost
from agentogami.testing.task_fixture import TaskLostResponseFixture
from agentogami.testing import tasks
from agentogami.testing.fixture_harness import fixture_setup


def task_lost_response(composition, schema, fixture, *, cancel, revoke=False):
    assert not revoke or (fixture.spec.name in {"ws_write", "ws_edit"} and not cancel)
    from agentogami.testing.lost_response import (_checked_contributions, registered_fixtures,
        ToolLostResponseEvidence, _PROOF_AUTHORITY, _proof_facts)
    harness = tasks.harness_for(composition, schema, approve_auto_resume=fixture.spec.name == "set_auto_resume")

    async def scenario(kernel):
        fixtures, callbacks = kernel.composer._assembled_fixtures(kernel.spec_ref)
        assert any(item is fixture for item in fixtures), "runtime lost the checked task fixture"
        assert callbacks[fixture.spec.name] is fixture.callback
        registry = kernel.composer._assembled_surface(kernel.spec_ref).registry
        fence = kernel.composer._tasks.mutation_fence(registry, kernel.composer._conditional_approval_defaults)
        calls, observed, witnesses, failures = [], [], [], []
        active = {"run": None, "lost": False}
        actions = []

        @asynccontextmanager
        async def losing_units(scope):
            action = authorized_action()
            target = action is not None and action.prepared.call_key[0] == active["run"] and action.prepared.tool == fixture.spec.name
            if target and not any(action is previous for previous in actions):
                # Independent committed evidence BEFORE entering the actual store.
                async with kernel.host.engine.connect() as conn:
                    op = (await conn.execute(select(tables.operations).where(tables.operations.c.op_id == action.prepared.op_id))).mappings().one()
                assert op["status"] == "admitted" and op["idempotency_key"] == action.idempotency_key
                assert op["args"] == action.prepared.model_dump(mode="json")["args"], "durable arguments differ from redeemed action"
                matching = [r for r in redemptions if r[2] == fixture.spec.name
                            and r[4].prepared == action.prepared and r[4].idempotency_key == action.idempotency_key]
                assert matching, "namespace effect lacks a redeemed production token"
                calls.append("send")
                observed.append(action.prepared.op_id)
                actions.append(action)
            try:
                async with kernel.host.units(scope) as unit:
                    yield unit
            except BaseException as error:
                failures.append((type(error).__name__, str(error)))
                raise
            if target and not active["lost"]:
                # A different connection observes all rows after COMMIT, before loss.
                snapshot = await tasks.rows(kernel, harness)
                if fixture.spec.name in {"ws_write","ws_edit"} and len(snapshot["files"]) < (2 if fixture.spec.name=="ws_edit" else 1):
                    return  # initial read/blob fence committed no logical file effect
                assert len(snapshot["tasks"]) == len(snapshot["todos"]) == 1
                expected_links = 2 if fixture.spec.name == "attach_task" else 1
                if fixture.spec.name in {"revise_task", "set_task_state", "todo_write", "set_auto_resume"}:
                    expected_links = 1
                    assert len(snapshot["mutation_receipts"]) == 1
                    if fixture.spec.name == "todo_write":
                        assert snapshot["todos"][0]["revision"] == 1
                        assert snapshot["todos"][0]["items"] == [{"id": "a", "content": "draft report", "status": "pending"}]
                    elif fixture.spec.name == "revise_task":
                        assert snapshot["tasks"][0]["revision"] == 1
                        assert snapshot["tasks"][0]["constraints"] == ["Clarified by the user's report request."]
                    elif fixture.spec.name == "set_auto_resume":
                        assert snapshot["tasks"][0]["revision"] == 1
                        assert snapshot["tasks"][0]["auto_resume"] is True
                        assert snapshot["tasks"][0]["resume_cap"] == 1
                        assert snapshot["tasks"][0]["auto_resume_operation"] == action.prepared.op_id
                    else:
                        assert snapshot["tasks"][0]["revision"] == 1 and snapshot["tasks"][0]["state"] == "active"
                assert len(snapshot["links"]) == expected_links
                if fixture.spec.name in {"ws_write","ws_edit"}:
                    assert len(snapshot["files"]) == (2 if fixture.spec.name=="ws_edit" else 1)
                    assert len(snapshot["workspaces"]) == 1
                    file = next(row for row in snapshot["files"] if row["write_key"]==action.idempotency_key)
                    assert file["write_key"] == action.idempotency_key
                    assert snapshot["workspaces"][0]["manifest"] == {"note.txt": file["file_id"]}
                    from agentogami.contracts import BlobRef
                    blob = BlobRef(name=file["blob_name"], sha256=file["sha256"], size=file["size"])
                    expected=b"Workspace edited proof." if fixture.spec.name=="ws_edit" else b"Workspace native proof."
                    assert await kernel.host.artifacts.open(blob) == expected
                    if fixture.spec.name=="ws_edit":
                        captured=action.prepared.model_dump(mode="json")["preconditions"]
                        assert captured["base"]["files_revision"]==1 and captured["result_content"]==expected.decode()
                        assert captured["read_sources"] and file["files_revision"]==2
                    if revoke:
                        from sqlalchemy import update
                        from agentogami.hosts.task_schema import tasks as task_table
                        async with kernel.host.engine.begin() as conn:
                            await conn.execute(update(task_table).where(task_table.c.client_id == harness.client_id,
                                task_table.c.tenant_id == harness.principal.tenant_id,
                                task_table.c.task_id == file["task_id"]).values(members=[]))
                        snapshot = await tasks.rows(kernel, harness)
                witnesses.append(snapshot)
                active["lost"] = True
                if cancel:
                    # Existing lost_response.cancel_remote pattern: a second
                    # host commits cancellation without signalling our local task.
                    from agentogami.hosts.wiring import open_kernel
                    async with open_kernel(kernel.host, kernel.client, http_client=kernel.http_client,
                                           clock=harness.clock, products=kernel._products) as remote:
                        await remote.runtime.cancel(active["run"], harness.principal)
                raise ResponseLost("task reply lost after acknowledged destination COMMIT")

        with ExitStack() as stack:
            for item in fixtures:
                if type(item) is TaskLostResponseFixture:
                    stack.enter_context(fixture_setup(item, units=losing_units, fence=fence, artifacts=kernel.host.artifacts,
                                                   artifact_fence=kernel.runtime.fence))
            session = "task-fixture-" + uuid4().hex
            if fixture.spec.name != "create_task":
                seed = await tasks.admit(harness, kernel, (("create_task", dict(tasks.CREATE)),), session=session, key=uuid4().hex)
                await tasks.execute(harness, kernel, seed)
                data = await tasks.rows(kernel, harness)
                assert len(data["tasks"]) == 1, ("attach fixture needs a real created task", failures,
                    await kernel.runtime.result(seed, harness.principal))
                task = data["tasks"][0]
                task_id = data["tasks"][0]["task_id"]
                if fixture.spec.name == "attach_task":
                    session += "-attached"
                    args = {"task": task_id, "session": session}
                elif fixture.spec.name in {"ws_write","ws_edit"}:
                    if fixture.spec.name=="ws_edit":
                        seeded=await tasks.admit(harness,kernel,(("ws_write",{"task":task_id,"path":"note.txt",
                            "content":"Workspace native proof."}),),session=session,key=uuid4().hex)
                        await tasks.execute(harness,kernel,seeded)
                        assert len((await tasks.rows(kernel,harness))["files"])==1
                        args={"task":task_id,"path":"note.txt","old":"native","new":"edited"}
                    else:
                        args = {"task": task_id, "path": "note.txt", "content": "Workspace native proof."}
                    if revoke:
                        from sqlalchemy import update
                        from agentogami.hosts.task_schema import tasks as task_table
                        async with kernel.host.engine.begin() as conn:
                            await conn.execute(update(task_table).where(task_table.c.client_id == harness.client_id,
                                task_table.c.tenant_id == harness.principal.tenant_id,
                                task_table.c.task_id == task_id).values(owner_subject_id="other-owner",
                                    members=[harness.principal.subject_id]))
                elif fixture.spec.name == "revise_task":
                    args = {"task": task["task_id"], "expected_revision": 0,
                        "constraints": ["Clarified by the user's report request."],
                        "reason": "Clarify the report", "source_message": task["source_message"]}
                elif fixture.spec.name == "set_task_state":
                    args = {"task": task["task_id"], "expected_revision": 0, "state": "active", "reason": "begin"}
                elif fixture.spec.name == "set_auto_resume":
                    args = {"task": task["task_id"], "expected_revision": 0, "on": True, "resume_cap": 1}
                else:
                    assert fixture.spec.name == "todo_write"
                    args = {"task": task["task_id"], "todos": [{"id": "a", "content": "draft report", "status": "pending"}]}
            else:
                args = dict(tasks.CREATE)
            script=((fixture.spec.name,args),)
            if fixture.spec.name=="ws_edit":
                script=(("ws_read",{"task":task_id,"path":"note.txt"}),)+script
            active["run"] = run_id = await tasks.admit(harness, kernel, script, session=session, key=uuid4().hex)
            await tasks.execute(harness, kernel, run_id)
            result = await kernel.runtime.result(run_id, harness.principal)
            async with kernel.host.engine.connect() as conn:
                operation = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run_id))).mappings().one()
                attempts = (await conn.execute(select(tables.outbox_events).where(
                    tables.outbox_events.c.run_id == run_id, tables.outbox_events.c.type == "operation.attempt")
                    .order_by(tables.outbox_events.c.seq))).mappings().all()
            after = await tasks.rows(kernel, harness)
            assert len(witnesses) == 1 and after == witnesses[0], ("reply loss duplicated or changed task state",
                failures, calls, operation["status"], operation["receipt"], after, witnesses)
            expected = ("send",) if cancel else ("send", "send")
            assert tuple(calls) == expected and set(observed) == {operation["op_id"]}, (
                fixture.spec.name, cancel, calls, observed, operation["op_id"], operation["status"])
            ids = tuple(row["attempt_id"] for row in attempts)
            assert len(set(ids)) == len(ids) == len(calls)
            uncertain = cancel or revoke
            assert operation["status"] == ("unknown" if uncertain else "succeeded")
            assert result.status is (RunStatus.NEEDS_RECONCILIATION if uncertain else RunStatus.COMPLETED)
            if fixture.spec.name in {"ws_write","ws_edit"} and not uncertain:
                receipt = next(row for row in after["files"] if row["write_key"]==operation["idempotency_key"])["receipt"]["files"][0]
                assert operation["receipt"] == {"version": 1, "destination": receipt,
                                                  "model_result": receipt, "omitted": {}}
            proof = ToolLostResponseEvidence(fixture.spec.effect.name, operation["status"], tuple(calls), 1,
                ids, run_id, result.status.value, cancel, composition, fixture)
            return replace(proof, _seal=(_PROOF_AUTHORITY, _proof_facts(proof)))

    assert any(item is fixture for item in registered_fixtures(composition))
    with _checked_contributions(composition) as redemptions:
        return harness._drive(scenario)
