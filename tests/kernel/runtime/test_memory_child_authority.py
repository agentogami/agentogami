"""04.65 child exposure over an actual child-admission transaction.

The established runtime fixture supplies child admission only; actual native
memory mutation and untrusted-origin refusal are tested in test_memory_folders.
No production delegation or brain composition is activated by this fixture.
"""
import pytest

from agentogami.contracts import PolicySpec
from brain.ext.workspace import WorkspaceStore
from agentogami.hosts.auth import Authenticator, principal_for
from agentogami.hosts.memory import MemoryHost
from agentogami.kernel.compose import IdentitySpec
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.capabilities.memory.adapter import MemoryWriteFilter
import test_child_admission as existing


@pytest.mark.postgres
def test_memory_real_child_cannot_inherit_human_write_exposure(runtime_db, tmp_path, monkeypatch):
    original_runtime, original_principal = existing.make_runtime, existing.principal

    def human_runtime(*args, **kwargs):
        runtime = original_runtime(*args, **kwargs)
        # Explicit trusted offline actor routing, never a model origin flag.
        runtime.start = runtime._start_authenticated
        return runtime

    def memory_principal(*args, **kwargs):
        kwargs["scopes"] = frozenset({"memory.read", "memory.write"})
        return original_principal(*args, **kwargs)

    monkeypatch.setattr(existing, "make_runtime", human_runtime)
    monkeypatch.setattr(existing, "principal", memory_principal)

    async def scenario(engine):
        runtime, _, deps, action, scope = await existing.parent_fixture(engine)
        identity_spec = IdentitySpec.model_validate({"tokens": [{
            "token": {"secret": "testing/memory-child/requester"}, "account": deps.identity.principal.tenant_id,
            "user": deps.identity.principal.subject_id, "scopes": ["memory.read", "memory.write"]}]})
        roster = Authenticator((), identities=[CurrentIdentity(principal_for(
            deps.identity.principal.client_id, token.account, token.user, granted=token.scopes,
            roles=token.roles, spec=PolicySpec(), kind=token.kind), frozenset(token.roles))
            for token in identity_spec.tokens])
        port = MemoryHost(WorkspaceStore(tmp_path), units=runtime._units, fence=runtime.fence,
                          authority=roster, clock=runtime.clock)
        assert await port.can_write(deps.identity), "the trusted human parent is an actual authorized member"
        child_id = await runtime.start_child(deps, action, existing.CHILD, "public child task", scope)
        [lease] = await runtime.claim("memory-child-exposure", 1)
        assert lease.run_id == child_id
        async with runtime._units(lease.scope) as uow:
            child = await uow.runs.get(child_id)
        assert child.parent_run_id == deps.identity.run_id and child.root_run_id == deps.identity.root_run_id
        # Identity comes from runtime's existing builder over the real scoped
        # child row. A copied principal or caller-made context grants nothing.
        child_deps = runtime._recovery_deps(child, lease.segment_id)
        assert not await port.can_write(child_deps.identity)
        from pydantic_ai import RunContext
        from pydantic_ai.models.test import TestModel
        from pydantic_ai.tools import ToolDefinition
        from pydantic_ai.usage import RunUsage
        ctx = RunContext(deps=child_deps, model=TestModel(), usage=RunUsage())
        offered = await MemoryWriteFilter(port).prepare_tools(ctx, [ToolDefinition(name=name)
            for name in ("memory_read", "memory_search", "memory_write", "memory_edit")])
        assert {tool.name for tool in offered} == {"memory_read", "memory_search"}
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_memory_index_real_child_cannot_exceed_narrower_read_scope(runtime_db, tmp_path, monkeypatch):
    from agentogami.kernel.policy.authority import CurrentIdentity
    original_principal = existing.principal
    def memory_principal(*args, **kwargs):
        kwargs["scopes"] = frozenset({"memory.read"})
        return original_principal(*args, **kwargs)
    monkeypatch.setattr(existing, "principal", memory_principal)

    async def scenario(engine):
        runtime, _, deps, action, scope = await existing.parent_fixture(engine)
        roster = Authenticator((), identities=[CurrentIdentity(deps.identity.principal, frozenset())])
        store = WorkspaceStore(tmp_path)
        store.memory_commit(deps.identity.principal, "user", "MEMORY.md", "private parent preference",
            expected_version=None, key="parent-index", run_id=deps.identity.run_id, check=lambda: None)
        port = MemoryHost(store, units=runtime._units, fence=runtime.fence, authority=roster, clock=runtime.clock)
        child_id = await runtime.start_child(deps, action, existing.CHILD, "public child task", scope)
        [lease] = await runtime.claim("memory-index-child", 1)
        assert lease.run_id == child_id
        async with runtime._units(lease.scope) as uow:
            child = await uow.runs.get(child_id)
        child_deps = runtime._recovery_deps(child, lease.segment_id)
        assert "memory.read" in child.principal.scopes and not child.scope.allowed_tools
        assert await port.index(child_deps.identity, ()) is None, "a child without memory_read authority received the index"
        assert not list(tmp_path.rglob("session-indexes"))
    runtime_db.run(scenario)
