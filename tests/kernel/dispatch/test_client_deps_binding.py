"""03.26: only an explicit host wrapper binds services to authenticated runs."""
import threading

import pytest

from agentogami.contracts import Principal, RunDeps, RunIdentity
from agentogami.kernel.dispatch import tool_context
from agentogami.testing.db import run_async


def test_explicit_client_deps_binding_uses_immutable_identity_off_loop_and_rejects_run_deps():
    wrapper = getattr(tool_context, "_ClientDepsBinding", None)
    assert wrapper is not None, "dispatch has no explicit trusted client-deps binder"
    identity = RunIdentity(principal=Principal(client_id="c", tenant_id="t", subject_id="u", kind="user", scopes=set()),
        acting_as=None, session_id="brain:ws_123456789abc", run_id="r", segment_id="s", root_run_id="r",
        parent_run_id=None, policy_revision=0, generation=1)
    loop_thread = threading.get_ident()
    received = []
    service = object()
    def bind(actual):
        assert threading.get_ident() != loop_thread
        received.append(actual)
        return service
    def ordinary_callable():
        pytest.fail("ordinary callable client deps were interpreted as a binder")
    async def scenario():
        assert await tool_context.bind_client_deps(ordinary_callable, identity) is ordinary_callable
        assert await tool_context.bind_client_deps(ordinary_callable, None) is ordinary_callable
        with pytest.raises(TypeError, match="RunIdentity"):
            await tool_context.bind_client_deps(wrapper(bind), None)
        assert await tool_context.bind_client_deps(wrapper(bind), identity) is service
        assert received == [identity]
        # A corrupt trusted adapter must not leak the kernel's mutable deps.
        with pytest.raises(TypeError, match="RunDeps"):
            await tool_context.bind_client_deps(wrapper(lambda _: RunDeps.model_construct()), identity)
    run_async(scenario())


def test_explicit_async_client_deps_binding_keeps_host_loop_and_ordinary_callable_semantics():
    import asyncio
    identity = RunIdentity(principal=Principal(client_id="c", tenant_id="t", subject_id="u", kind="user", scopes=set()),
        acting_as=None, session_id="session_" + "a" * 32, run_id="r", segment_id="s", root_run_id="r",
        parent_run_id=None, policy_revision=0, generation=1)
    loop_thread, service, received = threading.get_ident(), object(), []
    def sync_bind(_):
        pytest.fail("explicit asynchronous host adapter fell back to its sync binder")
    async def async_bind(actual):
        assert threading.get_ident() == loop_thread
        assert asyncio.get_running_loop().is_running()
        received.append(actual)
        return service
    async def ordinary_async_callable():
        pytest.fail("ordinary asynchronous client deps were invoked")
    async def scenario():
        wrapper = tool_context._ClientDepsBinding(sync_bind, _bind_async=async_bind)
        assert await tool_context.bind_client_deps(ordinary_async_callable, identity) is ordinary_async_callable
        assert await tool_context.bind_client_deps(wrapper, identity) is service
        assert received == [identity]
        with pytest.raises(TypeError, match="RunIdentity"):
            await tool_context.bind_client_deps(wrapper, None)
        async def corrupt(_):
            return RunDeps.model_construct()
        with pytest.raises(TypeError, match="RunDeps"):
            await tool_context.bind_client_deps(tool_context._ClientDepsBinding(sync_bind, _bind_async=corrupt), identity)
    run_async(scenario())


def test_brain_session_name_alone_cannot_bind_a_workspace_destination(tmp_path):
    from agentogami.hosts.brain import brain_client_services
    from agentogami.hosts.product import ProductServices
    from brain.ext.workspace import WorkspaceError
    principal = Principal(client_id="c", tenant_id="t", subject_id="u", kind="user", scopes=set())
    products = ProductServices(tmp_path)
    wid = products.create(principal)
    identity = RunIdentity(principal=principal, acting_as=None, session_id=f"brain:{wid}", run_id="r",
        segment_id="s", root_run_id="r", parent_run_id=None, policy_revision=0, generation=1)
    adapter = brain_client_services("c", products, None, budget_ceiling=0.5)
    async def scenario():
        with pytest.raises(WorkspaceError, match="provenance"):
            await tool_context.bind_client_deps(adapter, identity)
    run_async(scenario())
