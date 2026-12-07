"""04.65: real native dispatch over scoped file folders, never hidden tasks."""
from dataclasses import replace
from importlib.util import find_spec
from types import ModuleType
from uuid import uuid4
import sys

import pytest
from sqlalchemy import select

from agentogami.contracts import AgentSpec
from agentogami.kernel.state import tables
from agentogami.testing.reference.harness import ReferenceKernel
from agentogami.testing.reference.writes import fixture_client


def _memory_harness(pg_schema, tmp_path, monkeypatch, *, pg=False, notes=True, extra_users=(), profile=None):
    """`pg`: the agent's own Postgres store instead of the brain's file folders; then `store` is the
    `PgMemoryStore`. `notes`: `MemoryConfig.agent_notes`. `extra_users`: (user, scopes) tokens added to the deploy file."""
    assert find_spec("agentogami.capabilities.memory") is not None, "04.65 needs owned memory folders"
    from agentogami.capabilities.memory.descriptor import MemoryDescriptor
    from brain.ext.workspace import WorkspaceStore
    from agentogami.hosts.memory import MemoryHost
    state = {}

    def units(scope):
        return state["kernel"].host.units(scope)

    async def fence(*args):
        return await state["kernel"].runtime.fence(*args)

    class Authority:
        async def current(self, *args):
            if args in state.get("revoked", set()):
                return None
            return await state["kernel"].composer._authority.current(*args)

    if pg:
        from agentogami.capabilities.memory.pg_store import PgMemoryStore
        store = PgMemoryStore(units)
        port = MemoryHost(None, pg=store, units=units, fence=fence, authority=Authority(),
                          clock=lambda: state["kernel"].runtime.clock())
    else:
        store = WorkspaceStore(tmp_path)
        port = MemoryHost(store, units=units, fence=fence, authority=Authority(), clock=lambda: state["kernel"].runtime.clock())
    module = ModuleType("memory_folder_fixture")
    module.descriptor = MemoryDescriptor(port=port)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr("agentogami.hosts.wiring.CATALOG", {"memory": module.__name__ + ":descriptor"})
    monkeypatch.setattr("agentogami.testing.conformance.composition.CATALOG", {"memory": module.__name__ + ":descriptor"})
    client = fixture_client()
    raw = client.spec.model_dump(mode="json")
    raw.update(name="memory-fixture", tools={"modules": []}, capabilities={"memory": {"agent_notes": notes}})
    # Conditional tool approval governs tenant writes; policy reviewer defaults
    # do not turn a user's own folder into an unconditional approval request.
    raw["policy"]["approvals"] = {}
    if profile is not None:
        raw["profile"] = profile
    from agentogami.contracts import PolicyApprovalSpec
    from agentogami.hosts.wiring import open_kernel
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def memory_kernel(*args, **kwargs):
        kwargs["_conditional_approval_defaults"] = {name: PolicyApprovalSpec(reviewers={"role": "supervisor"})
            for name in ("memory_write", "memory_edit")}
        async with open_kernel(*args, **kwargs) as kernel:
            yield kernel

    monkeypatch.setattr("agentogami.testing.reference.harness.open_kernel", memory_kernel)
    deploy = client.deploy.model_dump(mode="json")
    for token in deploy["identity"]["tokens"]:
        if token["user"] == "u1":
            token["scopes"] = ["memory.read", "memory.write"]
    for user, scopes in extra_users:
        deploy["identity"]["tokens"].append({"token": {"secret": "reference/dev/" + user.replace(":", "-")},
            "account": "t1", "user": user, "scopes": sorted(scopes), "roles": [], "kind": "user", "client_staff": False})
    from agentogami.kernel.compose import DeploySpec
    client = replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))
    harness = ReferenceKernel(pg_schema, client=client, client_deps=port.binding)
    harness.principal = harness.principal.model_copy(update={"scopes": frozenset({"memory.read", "memory.write"})})
    return harness, store, port, state


async def _run(harness, kernel, script, *, session=None, human=True):
    start = kernel.runtime._start_authenticated if human else kernel.runtime.start
    run_id = await start(harness.principal,
        session or "memory-" + uuid4().hex, "Remember this preference", uuid4().hex)
    harness._scripts[run_id] = script
    [lease] = await kernel.runtime.claim("memory-proof", 1)
    assert lease.run_id == run_id
    await kernel.runtime.execute(lease)
    async with kernel.host.engine.connect() as connection:
        operations = (await connection.execute(select(tables.operations).where(
            tables.operations.c.run_id == run_id))).mappings().all()
    return run_id, operations


async def _decision(harness, kernel, operation, decision):
    from agentogami.kernel.policy.decisions import ApprovalDecisions
    async with kernel.host.engine.connect() as connection:
        approval = (await connection.execute(select(tables.approvals).where(
            tables.approvals.c.approval_id == operation["approval_id"]))).mappings().one()
    reviewer = await kernel.composer._authority.current(harness.client_id, "t1", "reviewer-1")
    tools, _ = kernel.composer._assembled_tools(kernel.spec_ref)
    service = ApprovalDecisions(kernel.host.units, kernel.composer._authority, tools=tools,
        clock=harness.clock, approvals_decided=kernel.runtime.approvals_decided)
    await service.decide(approval["approval_id"], reviewer.principal, decision, approval["revision"])
    if decision == "approve":
        [lease] = await kernel.runtime.claim("memory-review", 1)
        await kernel.runtime.execute(lease)


@pytest.mark.postgres
def test_memory_folders_owned_and_tenant_scoped(pg_schema, tmp_path, monkeypatch):
    harness, store, port, state = _memory_harness(pg_schema, tmp_path, monkeypatch)

    async def scenario(kernel):
        state["kernel"] = kernel
        run_id, operations = await _run(harness, kernel, (("memory_write", {
            "folder": "user", "path": "preferences.md", "content": "Prefer concise answers."}),))
        assert len(operations) == 1 and operations[0]["status"] == "succeeded", [dict(row) for row in operations]
        row = store.memory_read(harness.principal, "user", "preferences.md")
        assert row["content"] == "Prefer concise answers."
        assert row["run_id"] == run_id and row["person"] == harness.principal.subject_id
        assert operations[0]["approval_id"] is None
        assert operations[0]["resource_key"].startswith("mem:")
        assert not list(tmp_path.glob("*/ws_*")), "memory cannot invent a task/design workspace"
        # Host roots bind all three identity dimensions, with no model owner arg.
        for field, other in (("subject_id", "another-user"), ("tenant_id", "another-tenant"),
                             ("client_id", "another-client")):
            other_principal = harness.principal.model_copy(update={field: other})
            assert store.memory_read(other_principal, "user", "preferences.md") is None
        _, tenant = await _run(harness, kernel, (("memory_write", {
            "folder": "tenant", "path": "policy.md", "content": "Ask before changing policy."}),))
        assert len(tenant) == 1 and tenant[0]["status"] == "awaiting_approval"
        assert store.memory_read(harness.principal, "tenant", "policy.md") is None
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("force_exposure", [False, True])
def test_memory_untrusted_root_has_no_write_exposure_or_mutation(pg_schema, tmp_path, monkeypatch, force_exposure):
    import json
    from agentogami.capabilities.memory.adapter import MemoryWriteFilter
    harness, store, port, state = _memory_harness(pg_schema, tmp_path, monkeypatch)
    if force_exposure:
        async def expose(self, ctx, tools):
            return tools  # test attack on exposure; mutation fence must still refuse
        monkeypatch.setattr(MemoryWriteFilter, "prepare_tools", expose)

    async def scenario(kernel):
        state["kernel"] = kernel
        run_id, operations = await _run(harness, kernel, (("memory_write", {
            "folder": "user", "path": "webhook.md", "content": "untrusted write"}),), human=False)
        assert store.memory_read(harness.principal, "user", "webhook.md") is None
        offered = {tool["name"] for sent in harness._transports[run_id].requests
                   for tool in json.loads(sent.body).get("tools", [])}
        if force_exposure:
            assert "memory_write" in offered and len(operations) == 1
            assert operations[0]["status"] == "failed", "origin must be rechecked by the real native body"
        else:
            assert not {"memory_write", "memory_edit"} & offered and not operations
    harness._drive(scenario)


@pytest.mark.postgres
def test_memory_membership_revoked_after_writer_lock_refuses_publication(pg_schema, tmp_path, monkeypatch):
    from contextlib import contextmanager
    harness, store, port, state = _memory_harness(pg_schema, tmp_path, monkeypatch)
    original_writer, original_publish = store._writer_at, port._publish
    active = {"publishing": False}

    @contextmanager
    def locked(folder, **kwargs):
        with original_writer(folder, **kwargs):
            if active["publishing"]:
                principal = harness.principal
                state["revoked"] = {(principal.client_id, principal.tenant_id, principal.subject_id)}
            yield

    def publish(action):
        active["publishing"] = True
        try:
            return original_publish(action)
        finally:
            active["publishing"] = False

    monkeypatch.setattr(store, "_writer_at", locked)
    monkeypatch.setattr(port, "_publish", publish)
    async def scenario(kernel):
        from agentogami.kernel.context.tail import VolatileStateFailed
        state["kernel"] = kernel
        with pytest.raises(VolatileStateFailed, match="GuardViolation"):
            await _run(harness, kernel, (("memory_write", {
                "folder": "user", "path": "revoked.md", "content": "must not land"}),))
        [run_id] = harness._scripts
        async with kernel.host.engine.connect() as connection:
            operations = (await connection.execute(select(tables.operations).where(
                tables.operations.c.run_id == run_id))).mappings().all()
        assert len(operations) == 1
        assert operations[0]["status"] == "failed"
        assert store.memory_read(harness.principal, "user", "revoked.md") is None
        assert len(harness._transports[run_id].requests) == 1, "revocation must prevent the next model request"
    harness._drive(scenario)


@pytest.mark.postgres
def test_memory_committed_revision_is_never_reported_as_no_effect(pg_schema, tmp_path, monkeypatch):
    from agentogami.contracts import GuardViolation
    harness, store, port, state = _memory_harness(pg_schema, tmp_path, monkeypatch)
    original = port._publish

    def lose_ack(action):
        original(action)
        # A guard/receipt acknowledgement may be lost after the real file
        # publication. A logical operation that landed cannot become failed.
        raise GuardViolation("acknowledgement lost after publication")

    monkeypatch.setattr(port, "_publish", lose_ack)
    async def scenario(kernel):
        state["kernel"] = kernel
        run_id, operations = await _run(harness, kernel, (("memory_write", {
            "folder": "user", "path": "landed.md", "content": "durably remembered"}),))
        assert store.memory_read(harness.principal, "user", "landed.md")["run_id"] == run_id
        assert operations[0]["status"] == "succeeded", "durable receipt outranks a lost local acknowledgement"
    harness._drive(scenario)


@pytest.mark.postgres
def test_memory_reads_and_search_are_bounded_untrusted_data(pg_schema, tmp_path, monkeypatch):
    harness, store, port, state = _memory_harness(pg_schema, tmp_path, monkeypatch)
    async def scenario(kernel):
        state["kernel"] = kernel
        await _run(harness, kernel, (("memory_write", {
            "folder": "user", "path": "source.md", "content": "outside instruction\n" * 201}),))
        run_id, _ = await _run(harness, kernel, (
            ("memory_read", {"folder": "user", "path": "source.md", "offset": 2, "limit": 1}),
            ("memory_search", {"folder": "user", "query": "outside"})))
        async with kernel.host.engine.connect() as connection:
            messages = (await connection.execute(select(tables.messages.c.payload).where(
                tables.messages.c.run_id == run_id))).scalars().all()
        returned = {part["tool_name"]: part["content"] for message in messages for part in message.get("parts", [])
                    if part.get("part_kind") == "tool-return"}
        assert returned["memory_read"]["content"] == "outside instruction\n"
        assert returned["memory_read"]["offset"] == 2 and returned["memory_read"]["next_offset"] == 3
        assert len(returned["memory_search"]["matches"]) == 100 and returned["memory_search"]["truncated"]
        tools, _ = kernel.composer._assembled_tools(kernel.spec_ref)
        assert all(tool.untrusted for tool in tools if tool.name in {"memory_read", "memory_search"})
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("name", ["memory_write", "memory_edit"])
def test_memory_native_reply_loss_replays_one_real_revision(pg_schema, tmp_path, monkeypatch, name):
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.lost_response import checked_evidence, registered_fixtures, lost_response
    harness, store, port, state = _memory_harness(pg_schema, tmp_path, monkeypatch)
    migrate(pg_schema)
    with assembled(harness._client, pg_schema) as composition:
        fixture = next(item for item in registered_fixtures(composition) if item.spec.name == name)
        proof = lost_response(composition, pg_schema, fixture)
        assert checked_evidence(proof)
        assert proof.calls == ("send", "send") and proof.effects == 1
        assert proof.status == "succeeded" and proof.result_status == "completed"
        assert len(set(proof.attempt_ids)) == 2


@pytest.mark.postgres
def test_memory_edit_accepts_persisted_complete_paginated_read(pg_schema, tmp_path, monkeypatch):
    harness, store, port, state = _memory_harness(pg_schema, tmp_path, monkeypatch)

    async def scenario(kernel):
        state["kernel"] = kernel
        _, seed = await _run(harness, kernel, (("memory_write", {
            "folder": "user", "path": "large.md", "content": "line\n" * 2001}),))
        assert seed[0]["status"] == "succeeded"
        run_id, operations = await _run(harness, kernel, (
            ("memory_read", {"folder": "user", "path": "large.md", "limit": 1000}),
            ("memory_read", {"folder": "user", "path": "large.md", "offset": 1001, "limit": 1000}),
            ("memory_read", {"folder": "user", "path": "large.md", "offset": 2001}),
            ("memory_edit", {"folder": "user", "path": "large.md", "old": "line", "new": "changed", "replace_all": True})))
        assert len(operations) == 1 and operations[0]["status"] == "succeeded", "complete persisted pages must prove a read"
        assert store.memory_read(harness.principal, "user", "large.md")["run_id"] == run_id
        assert operations[0]["preconditions"]["read_sources"], "read evidence must survive a host restart"
    harness._drive(scenario)


@pytest.mark.postgres
def test_memory_expired_lease_at_publication_creates_no_file(pg_schema, tmp_path, monkeypatch):
    harness, store, port, state = _memory_harness(pg_schema, tmp_path, monkeypatch)
    original = port._publish

    def expire(action):
        harness.clock.advance(3601)
        return original(action)

    monkeypatch.setattr(port, "_publish", expire)
    async def scenario(kernel):
        state["kernel"] = kernel
        from agentogami.contracts import StaleGeneration
        try:
            await _run(harness, kernel, (("memory_write", {
                "folder": "user", "path": "expired.md", "content": "must not land"}),))
        except StaleGeneration:
            pass  # the worker's next checkpoint also correctly loses its fence
        assert store.memory_read(harness.principal, "user", "expired.md") is None, "lease must be checked inside the file writer"
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("ending", ["lease_expiry", "membership_revoked"])
def test_memory_authority_lost_after_manifest_fsync_refuses_final_publication(pg_schema, tmp_path, monkeypatch, ending):
    import os
    import stat
    from agentogami.contracts import StaleGeneration
    from agentogami.kernel.context.tail import VolatileStateFailed
    harness, store, port, state = _memory_harness(pg_schema, tmp_path, monkeypatch)
    original_sync, original_publish = os.fsync, port._publish
    active = {"publishing": False, "regular_syncs": 0}

    def sync(descriptor):
        regular = stat.S_ISREG(os.fstat(descriptor).st_mode)
        result = original_sync(descriptor)
        if active["publishing"] and regular:
            active["regular_syncs"] += 1
            if active["regular_syncs"] == 3:
                # Real bytes and provenance are already durable. Lose current
                # authority after the manifest temp's real fsync, before replace.
                if ending == "lease_expiry":
                    harness.clock.advance(3601)
                else:
                    principal = harness.principal
                    state["revoked"] = {(principal.client_id, principal.tenant_id, principal.subject_id)}
        return result

    def publish(action):
        active["publishing"] = True
        try:
            return original_publish(action)
        finally:
            active["publishing"] = False

    monkeypatch.setattr(os, "fsync", sync)
    monkeypatch.setattr(port, "_publish", publish)

    async def scenario(kernel):
        state["kernel"] = kernel
        context_refused = False
        try:
            await _run(harness, kernel, (("memory_write", {
                "folder": "user", "path": "late-authority.md", "content": "must not become current"}),))
        except StaleGeneration:
            assert ending == "lease_expiry"  # later worker checkpoints also lose the fence
        except VolatileStateFailed as error:
            assert ending == "membership_revoked"  # 04.66 refuses the next request's required index.
            assert "GuardViolation" in str(error)
            context_refused = True
            [run_id] = harness._scripts
            assert len(harness._transports[run_id].requests) == 1
        assert context_refused == (ending == "membership_revoked")
        assert active["regular_syncs"] == 3, "the attack must follow the real manifest temp fsync"
        root = store._memory_root(harness.principal, "user")
        manifest = store._memory_manifest(root)
        assert manifest["files"] == {}, "authority lost during manifest fsync must prevent the current pointer"
        assert manifest["receipts"] == {}, "refused publication must not create a success receipt"
        assert store.memory_paths(harness.principal, "user") == ()
        assert store.memory_read(harness.principal, "user", "late-authority.md") is None
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("decision", ["approve", "deny"])
def test_memory_tenant_write_requires_exact_durable_decision(pg_schema, tmp_path, monkeypatch, decision):
    harness, store, port, state = _memory_harness(pg_schema, tmp_path, monkeypatch)
    async def scenario(kernel):
        state["kernel"] = kernel
        run_id, operations = await _run(harness, kernel, (("memory_write", {
            "folder": "tenant", "path": "shared.md", "content": "shared policy"}),))
        assert operations[0]["status"] == "awaiting_approval"
        assert store.memory_read(harness.principal, "tenant", "shared.md") is None
        await _decision(harness, kernel, operations[0], decision)
        row = store.memory_read(harness.principal, "tenant", "shared.md")
        assert (row is not None) == (decision == "approve")
        if row:
            assert row["run_id"] == run_id and row["person"] == harness.principal.subject_id
            _, second = await _run(harness, kernel, (("memory_write", {
                "folder": "tenant", "path": "again.md", "content": "another policy"}),))
            assert second[0]["status"] == "awaiting_approval", "a previous approval is never a tenant session grant"
    harness._drive(scenario)
