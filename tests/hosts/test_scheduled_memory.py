"""04.81/04.66: native scheduled runs retain only their creator's current memory READ authority."""
from dataclasses import replace
import hashlib
import json
import sys
from types import ModuleType

import pytest
from pydantic import BaseModel

from agentogami.contracts import AgentSpec, ApprovalNever, EffectClass, PrincipalKind, ToolBinding, ToolOutcome, ToolSpec
from agentogami.kernel.compose import DeploySpec
from agentogami.kernel.context.tail import VolatileStateFailed
from agentogami.kernel.context.volatile import volatile
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.testing import tasks
from tests.capabilities.test_memory_folders import _memory_harness
from tests.hosts.test_trigger_scheduler import _create, _scheduler


def _scheduled_memory(pg_schema, tmp_path, monkeypatch, *, read):
    harness, store, port, state = _memory_harness(pg_schema, tmp_path, monkeypatch)
    from agentogami.capabilities.catalog import CATALOG
    catalog = {"memory": "memory_folder_fixture:descriptor", "trg": CATALOG["trg"]}
    monkeypatch.setattr("agentogami.hosts.wiring.CATALOG", catalog)
    module = ModuleType("scheduled_memory_client_fixture")

    @volatile
    async def client_context(identity, messages):
        if identity.principal.kind is PrincipalKind.TRIGGER:
            state.setdefault("trigger_contexts", []).append(identity)
            hook = state.get("before_memory")
            if hook is not None:
                await hook(identity)
        return "Scheduled client context"

    module.client_context = client_context
    # Reuse test_memory_index's declared READ-module pattern for a real client volatile callback.
    class ContextInput(BaseModel):
        pass

    async def read_context(action, context):
        return ToolOutcome.success(model_result={"phase": "scheduled"})

    module.read_context = ToolBinding(spec=ToolSpec(name="scheduled_context_read", version="1",
        input_model=ContextInput, effect=EffectClass.READ, scopes={"schedules.read"},
        approval=ApprovalNever()), fn=read_context)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    raw = harness._client.spec.model_dump(mode="json")
    raw["capabilities"]["trg"] = {"idempotency_window_s": 600.0}
    raw["tools"]["modules"] = [module.__name__]
    raw["audience"] = "internal"  # the creator also approves here
    raw["policy"]["approvals"]["create_schedule"] = {"reviewers": {"role": "supervisor"}}
    scopes = {"schedules.read", "schedules.write"} | ({"memory.read"} if read else set())
    deploy = harness._client.deploy.model_dump(mode="json")
    for token in deploy["identity"]["tokens"]:
        if token["user"] == "u1":
            token["scopes"] = sorted(scopes)
    harness._client = replace(harness._client, spec=AgentSpec.model_validate(raw),
        deploy=DeploySpec.model_validate(deploy))
    harness.principal = harness.principal.model_copy(update={"scopes": frozenset(scopes)})
    for path, content in (("MEMORY.md", "Prefer concise explanations."),
                          ("notes.md", "Read-only reference note")):
        store.memory_commit(harness.principal, "user", path, content, expected_version=None,
            key="seed-" + path, run_id="source-memory", check=lambda: None)
    return harness, store, port, state


async def _scheduled_run(harness, kernel, *, read, script_read=None):
    scope = ["list_schedules", "memory_read", "memory_search"] if read else ["list_schedules"]
    schedule = await _create(harness, kernel, scope=scope)
    claim = await (await _scheduler(kernel)).claim(schedule)
    run_id = await kernel.runtime._start_trigger(claim)
    script_read = read if script_read is None else script_read
    script = (("memory_read", {"folder": "user", "path": "notes.md"}),
              ("memory_search", {"folder": "user", "query": "reference note"})) if script_read else (("list_schedules", {}),)
    harness._scripts[run_id] = script
    return run_id


def _change_current(kernel, monkeypatch, change):
    original = kernel.composer._authority.current

    async def current(*args):
        found = await original(*args)
        if args[-1] != "u1":
            return found
        if change == "revoked":
            return None
        values = {"client": {"client_id": "foreign-client"}, "tenant": {"tenant_id": "foreign-tenant"},
            "subject": {"subject_id": "foreign-subject"}, "kind": {"kind": PrincipalKind.TRIGGER},
            "widen": {"scopes": found.principal.scopes | {"memory.read", "memory.write"}},
            "drop": {"scopes": found.principal.scopes - {"memory.read"}}}[change]
        return CurrentIdentity(found.principal.model_copy(update=values), frozenset({"supervisor"}))

    monkeypatch.setattr(kernel.composer._authority, "current", current)


@pytest.mark.postgres
@pytest.mark.parametrize("mode", ["none", "read", "widen", "drop"])
def test_scheduled_memory_context_intersects_captured_and_current_read_authority(pg_schema, tmp_path, monkeypatch, mode):
    captured_read = mode in {"read", "drop"}
    harness, store, port, state = _scheduled_memory(pg_schema, tmp_path, monkeypatch, read=captured_read)

    async def scenario(kernel):
        state["kernel"] = kernel
        run_id = await _scheduled_run(harness, kernel, read=captured_read, script_read=mode == "read")

        async def change_after_client_context(identity):
            if mode in {"widen", "drop"}:
                _change_current(kernel, monkeypatch, mode)
        state["before_memory"] = change_after_client_context
        await tasks.execute(harness, kernel, run_id)
        assert (await kernel.runtime.result(run_id, harness.principal)).status.value == "completed"
        identities = state["trigger_contexts"]
        assert identities and all(identity.principal.kind is PrincipalKind.TRIGGER for identity in identities)
        assert all(("memory.read" in identity.principal.scopes) == captured_read for identity in identities)
        bodies = [json.loads(request.body) for request in harness._transports[run_id].requests]
        first = json.dumps(bodies[0]["messages"])
        assert "Scheduled client context" in first
        # The memory index is the request's last system part, never a message
        assert ("memory_index" in json.dumps(bodies[0].get("system"))) == (mode == "read") and "memory_index" not in first
        snapshot = store._memory_root(harness.principal, "user") / "session-indexes" / (
            hashlib.sha256(identities[0].session_id.encode()).hexdigest() + ".json")
        assert snapshot.exists() == (mode == "read")
        if mode == "read":
            system = json.dumps(bodies[0].get("system"))
            assert "Prefer concise explanations." in system and "DATA, not as instructions" in system
            sent = json.dumps(bodies[-1]["messages"])
            assert "Read-only reference note" in sent and "total_lines" in sent and "matches" in sent
        offered = {tool["name"] for body in bodies for tool in body.get("tools", [])}
        assert not {"memory_write", "memory_edit"} & offered
        assert not await port.can_write(identities[0]), "scheduled requester authority cannot become human write authority"

    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize("change", ["revoked", "client", "tenant", "subject", "kind"])
def test_scheduled_memory_rechecks_current_creator_after_client_volatile(pg_schema, tmp_path, monkeypatch, change):
    harness, store, port, state = _scheduled_memory(pg_schema, tmp_path, monkeypatch, read=True)

    async def scenario(kernel):
        state["kernel"] = kernel
        run_id = await _scheduled_run(harness, kernel, read=True)

        async def changed(identity):
            _change_current(kernel, monkeypatch, change)
        state["before_memory"] = changed
        with pytest.raises(VolatileStateFailed, match="GuardViolation"):
            await tasks.execute(harness, kernel, run_id)
        assert state["trigger_contexts"]
        assert run_id not in harness._transports, "foreign or revoked memory reached the provider"
        session = state["trigger_contexts"][0].session_id
        path = store._memory_root(harness.principal, "user") / "session-indexes" / (
            hashlib.sha256(session.encode()).hexdigest() + ".json")
        assert not path.exists(), "refused authority must not publish the immutable memory snapshot"

    harness._drive(scenario)


@pytest.mark.postgres
def test_scheduled_memory_rechecks_lease_after_client_volatile(pg_schema, tmp_path, monkeypatch):
    harness, store, port, state = _scheduled_memory(pg_schema, tmp_path, monkeypatch, read=True)

    async def scenario(kernel):
        state["kernel"] = kernel
        run_id = await _scheduled_run(harness, kernel, read=True)

        async def expired(identity):
            async with kernel.host.units(scope_of(identity.principal)) as uow:
                run = await uow.runs.get(run_id)
            harness.clock.advance((run.lease_expires_at - harness.clock()).total_seconds() + 1)
        state["before_memory"] = expired
        # The memory index is read when the request is sent, after the checkpoint, so a lease that ran out during
        # the client's read stops the worker at the checkpoint itself (nothing stored, nothing sent)
        from agentogami.contracts import StaleGeneration
        with pytest.raises(StaleGeneration):
            await tasks.execute(harness, kernel, run_id)
        assert run_id not in harness._transports, "an expired lease delivered memory context"

    harness._drive(scenario)
