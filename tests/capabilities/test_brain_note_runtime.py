"""05.17: native host restart, current authority, Chat and independent resources."""
import asyncio
from dataclasses import replace

import pytest
from sqlalchemy import insert, select

from agentogami.contracts import Principal, StateUnavailable
from brain.build_destination import BrainBuildDestination
from brain.document_tools import BrainNoteDestination
from agentogami.hosts.brain_notes import note_client_deps
from brain.ext.workspace import WorkspaceStore
from agentogami.hosts.scanner import Scanner
from agentogami.kernel.dispatch.admission import Admission
from agentogami.kernel.state import tables
from agentogami.testing.brain_notes import CASES, fixture_client
from agentogami.testing.conformance.composition import migrate
from agentogami.testing.db import run_async
from agentogami.testing.reference.harness import ReferenceKernel


def _rig(pg_schema, tmp_path, *, ownerless=False):
    rig = ReferenceKernel(pg_schema, client=fixture_client())
    rig.principal = Principal(client_id=rig.client_id, tenant_id="t1", subject_id="u1", kind="user", scopes={"workspace.notes"})
    store = WorkspaceStore(tmp_path)
    from agentogami.hosts.product import ProductServices
    wid = store.create("t1") if ownerless else ProductServices(tmp_path, workspaces=store).create(rig.principal)
    store.write_file(wid, "needs/user-needs.md", "- [S1] Keep customer details private\n", "brain")
    destination = BrainNoteDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid,
        principal=None if ownerless else rig.principal, budget_ceiling=1.0))
    rig._client_deps = note_client_deps(destination)
    return rig, store, wid


async def _operations(kernel, run_id):
    async with kernel.host.engine.connect() as connection:
        return list((await connection.execute(select(tables.operations).where(tables.operations.c.run_id == run_id))).mappings())


@pytest.mark.postgres
@pytest.mark.parametrize("foreign", ["owner", "subject", "client"])
def test_brain_note_native_ownerless_destination_refuses_foreign_same_tenant_actor(pg_schema, tmp_path, foreign):
    migrate(pg_schema)
    rig, store, wid = _rig(pg_schema, tmp_path, ownerless=True)
    # Preserve the originally supported tenant-only native construction. The
    # authenticated run is valid, but this destination proves no exact owner.
    if foreign == "subject":
        deploy = rig._client.deploy.model_dump(mode="json")
        deploy["identity"]["tokens"][0]["user"] = "other-subject"
        rig._client = replace(rig._client, deploy=rig._client.deploy.__class__.model_validate(deploy))
        rig.principal = rig.principal.model_copy(update={"subject_id": "other-subject"})
    elif foreign == "client":
        rig.client_id = "other-client"
        rig.principal = rig.principal.model_copy(update={"client_id": rig.client_id})
    async def scenario():
        async with rig._kernel(pg_schema) as kernel:
            run_id = await rig._admit(kernel, "ownerless workspace", (("update_briefing", {"text": "foreign write"}),), None)
            [lease] = await kernel.runtime.claim("ownerless-actor", 1)
            await kernel.runtime.execute(lease)
            assert not any(row["status"] == "succeeded" for row in await _operations(kernel, run_id)), "ownerless destination allowed a foreign same-tenant actor"
            assert not (store._find(wid) / "progress-briefing.md").exists()
            assert not (store._find(wid) / ".brain-notes").exists()
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("name", ["record_needs", "design_decision", "write_adr", "update_briefing"])
@pytest.mark.parametrize("point", ["F2", "F3"])
def test_brain_note_scanner_restart_completes_exact_admitted_document_without_model_replay(pg_schema, tmp_path, monkeypatch, name, point):
    migrate(pg_schema)
    rig, store, wid = _rig(pg_schema, tmp_path)
    args, rel, expected = CASES[name]
    if name == "record_needs":
        # The case's statement is the one the rig already holds, which now changes nothing and writes no receipt;
        # recovery of a write that DOES change the note is what this test is about.
        args, expected = {"statements": "Answer in Persian"}, "- [S1] Keep customer details private\n- [S2] Answer in Persian\n"
    real_admit, real_outcome = Admission.admit, Admission.outcome
    captured = {}
    async def admit(service, deps, prepared, tool, check_live):
        result = await real_admit(service, deps, prepared, tool, check_live)
        if point == "F2" and tool.name == name:
            captured["key"] = result.operation.idempotency_key
            raise StateUnavailable(commit_unknown=True)
        return result
    async def outcome(service, deps, admitted, result, receipt, **kw):
        if point == "F3" and admitted.operation.tool == name:
            captured["key"] = admitted.operation.idempotency_key
            raise StateUnavailable(commit_unknown=False)
        return await real_outcome(service, deps, admitted, result, receipt, **kw)
    async def scenario():
        async with rig._kernel(pg_schema) as kernel:
            run_id = await rig._admit(kernel, "record this note", ((name, args),), None)
            with monkeypatch.context() as fault:
                fault.setattr(Admission, "admit", admit)
                fault.setattr(Admission, "outcome", outcome)
                [lease] = await kernel.runtime.claim("note-before-restart", 1)
                with pytest.raises(StateUnavailable):
                    await kernel.runtime.execute(lease)
            [operation] = await _operations(kernel, run_id)
            assert operation["status"] == "admitted" and captured["key"]
        request_counts = {key: len(value.requests) for key, value in rig._transports.items()}
        rig.clock.advance(61)
        reopened = WorkspaceStore(tmp_path)
        rig._client_deps = note_client_deps(BrainNoteDestination(BrainBuildDestination(reopened, None, tenant_id="t1", workspace_id=wid,
            principal=rig.principal, budget_ceiling=1.0)))
        async with rig._kernel(pg_schema) as kernel:
            await Scanner(kernel.runtime, reconcile=kernel.recovery.reconcile_admitted).scan_once()
            [operation] = await _operations(kernel, run_id)
            assert operation["status"] == "succeeded", operation
            assert operation["idempotency_key"] == captured["key"]
            assert operation["args"] == args
            assert operation["resource_key"] == f"brain:workspace:{wid}:{rel}"
            assert reopened.read_file(wid, rel) == expected
            assert len([e for e in reopened._events(wid) if e["type"] == "brain_note_written"]) == 1
            assert {key: len(value.requests) for key, value in rig._transports.items()} == request_counts
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("refusal", ["chat", "revoked"])
def test_brain_note_native_write_denied_before_effect_in_chat_or_without_current_scope(pg_schema, tmp_path, refusal):
    migrate(pg_schema)
    rig, store, wid = _rig(pg_schema, tmp_path)
    if refusal == "revoked":
        deploy = rig._client.deploy.model_dump(mode="json")
        deploy["identity"]["tokens"][0]["scopes"] = []
        rig._client = replace(rig._client, deploy=rig._client.deploy.__class__.model_validate(deploy))
    async def scenario():
        async with rig._kernel(pg_schema) as kernel:
            run_id = await kernel.runtime.start(rig.principal, "note-refusal", "try a note", "refusal",
                                               mode="chat" if refusal == "chat" else "work")
            rig._scripts[run_id] = (("update_briefing", {"text": "must never reach disk"}),)
            [lease] = await kernel.runtime.claim("note-refusal", 1)
            await kernel.runtime.execute(lease)
            rows = await _operations(kernel, run_id)
            assert not any(row["status"] == "succeeded" for row in rows)
            # Preparation refused before an operation existed; the genuine
            # call/result pair in server-owned messages records the refusal.
            assert rows == []
            import json
            from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest, ToolReturnPart
            async with kernel.host.engine.connect() as connection:
                payloads = (await connection.execute(select(tables.messages.c.payload).where(
                    tables.messages.c.run_id == run_id).order_by(tables.messages.c.idx))).scalars().all()
            history = ModelMessagesTypeAdapter.validate_json(json.dumps(payloads))
            returns = [part for message in history if isinstance(message, ModelRequest)
                for part in message.parts if isinstance(part, ToolReturnPart) and part.tool_name == "update_briefing"]
            assert returns and "could not be authorized" in str(returns[0].content)
            assert not (store._find(wid) / "progress-briefing.md").exists()
            assert not [e for e in store._events(wid) if e["type"] == "brain_note_written"]
    run_async(scenario())


@pytest.mark.postgres
def test_brain_note_native_dispatch_remains_available_with_unknown_workspace_build_resource(pg_schema, tmp_path):
    migrate(pg_schema)
    rig, store, wid = _rig(pg_schema, tmp_path)
    async def scenario():
        async with rig._kernel(pg_schema) as kernel:
            first = await rig._admit(kernel, "first briefing", (("update_briefing", {"text": "first"}),), None)
            [lease] = await kernel.runtime.claim("notes", 1)
            await kernel.runtime.execute(lease)
            [row] = await _operations(kernel, first)
            # A durable unresolved build fixture isolates admission's resource
            # fence. It does not invoke any legacy build or approval path.
            build = dict(row)
            build.update(op_id="unknown-build", tool_call_id="unknown-build", tool="brain.build_agent",
                effect="write_reconcilable", resource_key=f"brain:workspace:{wid}", status="unknown",
                idempotency_key="unknown-build", receipt=None, result_ref=None,
                args={"workspace_id": wid, "spec_hash": "sha256:" + "a" * 64})
            async with kernel.host.engine.begin() as connection:
                await connection.execute(insert(tables.operations).values(**build))
            second = await rig._admit(kernel, "independent briefing", (("update_briefing", {"text": "second"}),), None)
            [lease] = await kernel.runtime.claim("notes", 1)
            await kernel.runtime.execute(lease)
            [note] = await _operations(kernel, second)
            assert note["status"] == "succeeded"
            assert note["resource_key"] == f"brain:workspace:{wid}:progress-briefing.md"
            assert store.read_file(wid, "progress-briefing.md") == "second\n"
            async with kernel.host.engine.connect() as connection:
                assert (await connection.execute(select(tables.operations.c.status).where(tables.operations.c.op_id == "unknown-build"))).scalar_one() == "unknown"
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("point", ["F2", "F3"])
def test_brain_note_scanner_does_not_resend_after_requester_scope_revocation(pg_schema, tmp_path, monkeypatch, point):
    migrate(pg_schema)
    rig, store, wid = _rig(pg_schema, tmp_path)
    real_admit, real_outcome = Admission.admit, Admission.outcome
    async def admit(service, deps, prepared, tool, check_live):
        admitted = await real_admit(service, deps, prepared, tool, check_live)
        if point == "F2":
            raise StateUnavailable(commit_unknown=True)
        return admitted
    async def outcome(*args, **kw):
        raise StateUnavailable(commit_unknown=False)
    async def scenario():
        async with rig._kernel(pg_schema) as kernel:
            run_id = await rig._admit(kernel, "note before revocation", (("update_briefing", {"text": "original"}),), None)
            with monkeypatch.context() as fault:
                fault.setattr(Admission, "admit", admit)
                fault.setattr(Admission, "outcome", outcome)
                [lease] = await kernel.runtime.claim("note-before-revocation", 1)
                with pytest.raises(StateUnavailable):
                    await kernel.runtime.execute(lease)
        deploy = rig._client.deploy.model_dump(mode="json")
        deploy["identity"]["tokens"][0]["scopes"] = []
        rig._client = replace(rig._client, deploy=rig._client.deploy.__class__.model_validate(deploy))
        rig.clock.advance(61)
        rig._client_deps = note_client_deps(BrainNoteDestination(BrainBuildDestination(WorkspaceStore(tmp_path), None, tenant_id="t1", workspace_id=wid,
            principal=rig.principal, budget_ceiling=1.0)))
        async with rig._kernel(pg_schema) as kernel:
            await Scanner(kernel.runtime, reconcile=kernel.recovery.reconcile_admitted).scan_once()
            [operation] = await _operations(kernel, run_id)
            assert operation["status"] == "unknown"
            path = store._find(wid) / "progress-briefing.md"
            assert path.exists() is (point == "F3")
            assert len([e for e in store._events(wid) if e["type"] == "brain_note_written"]) == (1 if point == "F3" else 0)
            async with kernel.host.engine.connect() as connection:
                attempts = (await connection.execute(select(tables.outbox_events).where(
                    tables.outbox_events.c.run_id == run_id, tables.outbox_events.c.type == "operation.attempt"))).all()
            assert len(attempts) == 1, "revocation must forbid even a same-key resend"
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("foreign", ["tenant", "subject", "client"])
def test_brain_note_host_binding_rejects_a_destination_owned_by_another_run_actor(pg_schema, tmp_path, foreign):
    migrate(pg_schema)
    rig, store, wid = _rig(pg_schema, tmp_path)
    owner = rig.principal
    owner_destination = BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid, principal=owner, budget_ceiling=1.0)
    rig._client_deps = note_client_deps(BrainNoteDestination(owner_destination))
    deploy = rig._client.deploy.model_dump(mode="json")
    principal_field = {"tenant": "tenant_id", "subject": "subject_id", "client": "client_id"}[foreign]
    if foreign == "client":
        rig.client_id = "other-actor"
    else:
        field = "account" if foreign == "tenant" else "user"
        deploy["identity"]["tokens"][0][field] = "other-actor"
        rig._client = replace(rig._client, deploy=rig._client.deploy.__class__.model_validate(deploy))
    rig.principal = owner.model_copy(update={principal_field: "other-actor"})
    async def scenario():
        async with rig._kernel(pg_schema) as kernel:
            run_id = await rig._admit(kernel, "wrongly bound workspace", (("update_briefing", {"text": "foreign write"}),), None)
            [lease] = await kernel.runtime.claim("wrong-actor", 1)
            await kernel.runtime.execute(lease)
            assert not any(row["status"] == "succeeded" for row in await _operations(kernel, run_id)), "foreign run actor wrote the bound owner's note"
            assert not (store._find(wid) / "progress-briefing.md").exists()
            assert not (store._find(wid) / ".brain-notes").exists()
    run_async(scenario())


@pytest.mark.postgres
def test_brain_note_native_accumulated_cap_records_failed_operation_without_uncertainty(pg_schema, tmp_path):
    from brain.ext.workspace import _MAX_FILE
    migrate(pg_schema)
    rig, store, wid = _rig(pg_schema, tmp_path)
    old = "x" * (_MAX_FILE - 16)
    store.write_file(wid, "decision-log.md", old, "brain")
    async def scenario():
        async with rig._kernel(pg_schema) as kernel:
            run_id = await rig._admit(kernel, "full decision log", (("design_decision",
                {"line": "new", "why": "new", "kind": "designer-added"}),), None)
            [lease] = await kernel.runtime.claim("note-cap", 1)
            await kernel.runtime.execute(lease)
            [operation] = await _operations(kernel, run_id)
            assert operation["status"] == "failed", "known pre-intent overflow was recorded as uncertain"
            assert store.read_file(wid, "decision-log.md") == old
            assert not (store._find(wid) / ".brain-notes").exists()
            assert not [e for e in store._events(wid) if e["type"] == "brain_note_written"]
    run_async(scenario())


@pytest.mark.postgres
def test_brain_note_meeting_a_held_policy_lock_is_a_busy_no_effect_failure(pg_schema, tmp_path, monkeypatch):
    """reference run 9: record_needs holds the workspace writer while its host check (`brain_notes.allowed(write=True)`) asks
    for the policy lock, which a publisher holds EXCLUSIVE. The bounded wait refuses before any note or
    intent is written, so the tool is a no-effect failure the model may retry, never an UNKNOWN operation that stops the
    run needs_reconciliation (design 7.6). Plant: the busy refusal escapes `execute` as a raw error."""
    import agentogami.hosts.brain_notes as brain_notes
    from agentogami.testing.lock_busy import contended
    migrate(pg_schema)
    rig, store, wid = _rig(pg_schema, tmp_path)
    before = store.read_file(wid, "needs/user-needs.md")
    seen = []
    # The first check is the preparation's (`document_tools._resource`, no writer held); the second is execute's.
    monkeypatch.setattr(brain_notes, "current_revision",
                        contended(brain_notes.current_revision, rig.client_id, after=1, seen=seen))
    async def scenario():
        async with rig._kernel(pg_schema) as kernel:
            run_id = await rig._admit(kernel, "record this need", (("record_needs", {"statements": "Answer in Persian"}),), None)
            [lease] = await kernel.runtime.claim("note-busy", 1)
            await kernel.runtime.execute(lease)
            [operation] = await _operations(kernel, run_id)
            assert len(seen) == 1 and seen[0] is not None, "the note check never met the held lock"
            assert operation["status"] == "failed", operation["status"]
            assert "busy" in operation["receipt"]["model_result"]
            assert (await kernel.runtime.result(run_id, rig.principal)).status.value == "completed"
            assert store.read_file(wid, "needs/user-needs.md") == before
            assert not (store._find(wid) / ".brain-notes").exists()
    run_async(scenario())


@pytest.mark.postgres
def test_brain_note_check_holding_the_writer_never_waits_unbounded_for_a_locked_run_row(pg_schema, tmp_path):
    """Review MAJOR-3 of reference run 9's fix, the rule both ways: a thread holding the workspace writer never waits for a
    DB lock without a bound. record_needs holds the writer while its host check (`brain_notes.allowed(write=True)`)
    fences the run row FOR UPDATE; another unit holds that row. The check's unit bounds its lock waits ('s 2 s)
    and its `.result()` has a timeout, so the write answers a retryable no-effect busy in seconds, writing nothing.
    Plant: the check's unit without `bound_lock_waits` (it waits for the row's holder)."""
    import threading
    import time
    from brain.note_destination import BrainNoteDestination as Destination
    migrate(pg_schema)
    rig, store, wid = _rig(pg_schema, tmp_path)
    before = store.read_file(wid, "needs/user-needs.md")
    held, release, seen = threading.Event(), threading.Event(), {}
    real = Destination.execute

    async def hold_row(engine, run_id):
        async with engine.connect() as conn:
            await conn.begin()
            await conn.execute(select(tables.runs.c.run_id).where(tables.runs.c.run_id == run_id).with_for_update())
            held.set()
            await asyncio.get_running_loop().run_in_executor(None, release.wait, 15)
            await conn.rollback()

    def execute(self, action, *, check=None):   # runs in dispatch's worker thread
        holder = asyncio.run_coroutine_threadsafe(hold_row(seen["engine"], action.prepared.call_key[0]), seen["loop"])
        assert held.wait(10), "the run row was never locked"
        started = time.monotonic()
        try:
            return real(self, action, check=check)
        finally:
            seen["elapsed"] = time.monotonic() - started
            release.set()
            holder.result(15)

    async def scenario():
        async with rig._kernel(pg_schema) as kernel:
            seen.update(loop=asyncio.get_running_loop(), engine=kernel.host.engine)
            run_id = await rig._admit(kernel, "record this need", (("record_needs", {"statements": "Answer in Persian"}),), None)
            [lease] = await kernel.runtime.claim("note-row-busy", 1)
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(Destination, "execute", execute)
                await kernel.runtime.execute(lease)
            [operation] = await _operations(kernel, run_id)
            assert seen["elapsed"] < 8, seen["elapsed"]
            assert operation["status"] == "failed", operation["status"]
            assert "busy" in operation["receipt"]["model_result"]
            assert store.read_file(wid, "needs/user-needs.md") == before
    run_async(scenario())


@pytest.mark.postgres
def test_a_busy_private_notes_capture_leaves_the_notes_out_of_that_request_and_never_fails_the_run(pg_schema, tmp_path,
                                                                                                   monkeypatch, caplog):
    """Re-look I-2 of reference run 9's hang fix: the layer-7 capture (`brain_notes` `context()`) checks the run's
    authority from a thread holding the workspace writer (`_held_check`, bounded by `_CHECK_S`). When that bounded wait
    runs out (here: a bound of 0, so it always does) it is the retryable `WorkspaceBusy`: the private notes are left out
    of that one request, a line says so, and the run goes on. Plant: the busy escapes the layer-7 volatile, which fails
    the brain's run (VolatileStateFailed)."""
    import json
    import agentogami.hosts.brain_notes as brain_notes
    migrate(pg_schema)
    rig, store, wid = _rig(pg_schema, tmp_path)
    store.write_file(wid, "lessons-learned.md",
                     "- Confirm the order number first — a wrong order wastes the whole reply.\n", "brain")
    monkeypatch.setattr(brain_notes, "_CHECK_S", 0.0)
    caplog.set_level("WARNING", logger="agentogami.hosts.brain_notes")

    async def scenario():
        async with rig._kernel(pg_schema) as kernel:
            run_id = await kernel.runtime.start(rig.principal, "busy-capture", "Review the work", "busy-1", mode="work")
            rig._scripts[run_id] = ()
            [lease] = await kernel.runtime.claim("busy-capture", 1)
            await kernel.runtime.execute(lease)
            result = await kernel.runtime.result(run_id, rig.principal)
            assert result.status.value == "completed", result
            [request] = rig._transports[run_id].requests
            assert "workspace_lessons" not in json.dumps(json.loads(request.body))
    run_async(scenario())
    assert any("private notes left out" in record.getMessage() for record in caplog.records), caplog.text
