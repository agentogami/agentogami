"""04.65 native host binding: shipped catalog, real dispatch/fence and shared roots."""
from contextlib import asynccontextmanager
from dataclasses import replace
import asyncio
import json
import sys
from types import ModuleType
from uuid import uuid4

import pytest

from agentogami.contracts import AgentSpec, PolicyApprovalSpec
from agentogami.hosts.buildspec_destination import _KernelBrainServices
from agentogami.hosts.product import ProductServices
from agentogami.kernel.compose import DeploySpec
from agentogami.testing.reference.harness import ReferenceKernel
from agentogami.testing.reference.writes import fixture_client
from test_memory_folders import _run


pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


def native_memory(pg_schema, tmp_path, monkeypatch):
    client = fixture_client()
    raw = client.spec.model_dump(mode="json")
    raw.update(name="native-memory", tools={"modules": []}, capabilities={"memory": {"agent_notes": True}})
    raw["policy"]["approvals"] = {}
    deploy = client.deploy.model_dump(mode="json")
    for token in deploy["identity"]["tokens"]:
        if token["user"] == "u1":
            token["scopes"] = ["memory.read", "memory.write"]
    client = replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))
    harness = ReferenceKernel(pg_schema, client=client)
    harness.principal = harness.principal.model_copy(update={"scopes": frozenset({"memory.read", "memory.write"})})
    products = ProductServices(tmp_path / "shared-products")
    # Explicit test deployment reviewer defaults; the shipped production host
    # grants no memory scopes or reviewer role merely by binding this service.
    from agentogami.testing.reference import harness as module
    from agentogami.hosts.wiring import open_kernel as original
    @asynccontextmanager
    async def configured(*args, **kwargs):
        kwargs["products"] = products
        kwargs["_conditional_approval_defaults"] = {name: PolicyApprovalSpec(reviewers={"role": "supervisor"})
            for name in ("memory_write", "memory_edit")}
        async with original(*args, **kwargs) as kernel:
            yield kernel
    monkeypatch.setattr(module, "open_kernel", configured)
    return harness, products


@pytest.mark.postgres
def test_native_shipped_memory_uses_shared_host_folders_and_real_dispatch(pg_schema, tmp_path, monkeypatch):
    from agentogami.capabilities.memory.descriptor import descriptor
    from agentogami.capabilities.catalog import CATALOG
    harness, products = native_memory(pg_schema, tmp_path, monkeypatch)
    async def scenario(kernel):
        assert descriptor._port is None, "the global catalog singleton must remain inert"
        assert CATALOG["memory"] == "agentogami.capabilities.memory.descriptor:descriptor"
        assert not products.root.exists(), "assembly must not create a missing workspace root"
        run_id, operations = await _run(harness, kernel, (("memory_write", {
            "folder": "user", "path": "native.md", "content": "Native shared owner note."}),))
        assert len(operations) == 1 and operations[0]["status"] == "succeeded", [dict(row) for row in operations]
        row = products.store().memory_read(harness.principal, "user", "native.md")
        assert row["content"] == "Native shared owner note." and row["run_id"] == run_id
        assert operations[0]["approval_id"] is None
        read_id, reads = await _run(harness, kernel, (("memory_read", {"folder": "user", "path": "native.md"}),))
        assert not reads, "a native owner read must not create a write operation"
        delivered = json.loads(harness._transports[read_id].requests[-1].body)
        results = [part for message in delivered["messages"] for part in message["content"]
                   if part.get("type") == "tool_result"]
        assert len(results) == 1
        assert "Native shared owner note." in json.dumps(results[0]["content"])
        assert row["version"] in json.dumps(results[0]["content"])
        assert kernel._products is products
        assert kernel._spec_routes.composer is kernel.composer
        assert descriptor._port is None
    harness._drive(scenario)


@pytest.mark.postgres
def test_native_memory_preserves_designer_deps_and_api_product_identity(pg_schema, tmp_path, monkeypatch):
    from pydantic import BaseModel
    from agentogami.contracts import ApprovalNever, EffectClass, ToolBinding, ToolOutcome, ToolSpec
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import authenticator_for
    from agentogami.hosts.buildspec_destination import _KernelBuildDestination
    harness, products = native_memory(pg_schema, tmp_path, monkeypatch)
    module = ModuleType("native_memory_designer_probe")
    destinations = []
    class Input(BaseModel):
        pass
    async def probe(action, context):
        from brain.bound_services import _BoundBrain
        assert isinstance(context.deps, _BoundBrain)
        assert isinstance(context.deps.build, _KernelBuildDestination)
        destinations.append(context.deps.build)
        return ToolOutcome.success(model_result="designer dependency retained")
    module.probe = ToolBinding(spec=ToolSpec(name="designer_probe", version="1", input_model=Input,
        scopes={"memory.read"}, effect=EffectClass.READ, approval=ApprovalNever()), fn=probe)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    raw = harness._client.spec.model_dump(mode="json")
    raw["tools"]["modules"] = [module.__name__]
    harness._client = replace(harness._client, spec=AgentSpec.model_validate(raw))
    harness._client_deps = _KernelBrainServices(harness.client_id, harness._client, products)
    async def scenario(kernel):
        auth = await authenticator_for(kernel)
        app = create_app(kernel, auth)
        assert app.state.products is products
        with pytest.raises(ValueError, match="same trusted product"):
            create_app(kernel, auth, products=ProductServices(tmp_path / "foreign-root"))
        wid = products.create(harness.principal)
        # The actual API supplies trusted workspace attribution; a session
        # string alone is deliberately insufficient for the designer binding.
        import httpx
        from sqlalchemy import select
        from agentogami.kernel.state import tables
        token = (await kernel.host.secrets.resolve(kernel.client.deploy.identity.tokens[0].token)).reveal()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agentogami.test") as api:
            response = await api.post("/api/sessions/brain:" + wid + "/runs",
                headers={"Authorization": "Bearer " + token},
                json={"input": "Remember alongside designer", "request_key": uuid4().hex, "mode": "work"})
        assert response.status_code == 202, response.text
        run_id = response.json()["run_id"]
        harness._scripts[run_id] = (
            ("memory_write", {"folder": "user", "path": "alongside.md", "content": "Alongside designer deps."}),
            ("designer_probe", {}))
        [lease] = await kernel.runtime.claim("native-designer", 1)
        await kernel.runtime.execute(lease)
        async with kernel.host.engine.connect() as connection:
            operations = (await connection.execute(select(tables.operations).where(tables.operations.c.run_id == run_id))).mappings().all()
        assert [row["status"] for row in operations] == ["succeeded"]
        assert len(destinations) == 1 and destinations[0].products is products
        assert destinations[0].workspace_id == wid
        assert products.store().memory_read(harness.principal, "user", "alongside.md")["run_id"] == run_id
    harness._drive(scenario)


@pytest.mark.postgres
def test_native_nonmemory_named_tool_preserves_client_deps_and_never_loads_index(pg_schema, tmp_path, monkeypatch):
    from pydantic import BaseModel
    from agentogami.contracts import ApprovalNever, EffectClass, ToolBinding, ToolOutcome, ToolSpec
    from agentogami.kernel.dispatch.tool_context import _ClientDepsBinding
    harness, products = native_memory(pg_schema, tmp_path, monkeypatch)
    marker = object()
    harness._client_deps = _ClientDepsBinding(lambda identity: marker)
    module = ModuleType("native_nonmemory_named_fixture")
    class Input(BaseModel):
        pass
    async def read(action, context):
        assert context.deps is marker
        return ToolOutcome.success(model_result="ordinary client read")
    module.read = ToolBinding(spec=ToolSpec(name="memory_read", version="1", input_model=Input,
        scopes={"memory.read"}, effect=EffectClass.READ, approval=ApprovalNever()), fn=read)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    raw = harness._client.spec.model_dump(mode="json")
    raw.update(capabilities={}, tools={"modules": [module.__name__]})
    harness._client = replace(harness._client, spec=AgentSpec.model_validate(raw))
    async def scenario(kernel):
        async def forbidden(*args):
            raise AssertionError("a name is not an enabled shipped memory descriptor")
        monkeypatch.setattr(kernel.composer._memory, "index", forbidden)
        await _run(harness, kernel, (("memory_read", {}),))
        assert not products.root.exists()
        assert any("ordinary client read" in request.body.decode() for transport in harness._transports.values()
                   for request in transport.requests)
    harness._drive(scenario)


@pytest.mark.postgres
def test_native_memory_index_runs_after_client_volatile_revocation(pg_schema, tmp_path, monkeypatch):
    from agentogami.kernel.context.tail import VolatileStateFailed
    harness, products = native_memory(pg_schema, tmp_path, monkeypatch)
    state, callbacks = {}, []
    class Revoked:
        async def current(self, *args):
            return None
    async def client_volatile(identity, messages):
        callbacks.append("client")
        state["kernel"].composer._memory.authority = Revoked()
        return "Client phase: review"
    monkeypatch.setattr("agentogami.kernel.compose.composer.collect_volatile", lambda *args, **kwargs: client_volatile)
    async def scenario(kernel):
        state["kernel"] = kernel
        products.store(create=True).memory_commit(harness.principal, "user", "MEMORY.md", "PRIVATE NATIVE INDEX",
            expected_version=None, key="native-index-seed", run_id="seed", check=lambda: None)
        with pytest.raises(VolatileStateFailed, match="GuardViolation"):
            await _run(harness, kernel, ())
        assert callbacks == ["client"]
        assert not [request for transport in harness._transports.values() for request in transport.requests]
    harness._drive(scenario)


@pytest.mark.postgres
def test_native_memory_pinned_route_resumes_tenant_approval_after_nonmemory_restart(pg_schema, tmp_path, monkeypatch):
    from sqlalchemy import select
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import authenticator_for
    from agentogami.hosts.approval_routes import approval_service
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state import tables
    harness, products = native_memory(pg_schema, tmp_path, monkeypatch)
    saved = {}
    async def first(kernel):
        create_app(kernel, await authenticator_for(kernel))
        designed = kernel.spec.model_copy(update={"name": "pinned-designed-memory"})
        saved["ref"] = await kernel._spec_routes.register(designed)
        runtime = await kernel._spec_routes.runtime_for(saved["ref"])
        saved["run"] = await runtime._start_authenticated(harness.principal, "native-tenant", "Remember tenant note", uuid4().hex)
        harness._scripts[saved["run"]] = (("memory_write", {"folder": "tenant", "path": "approved.md", "content": "Approved tenant note."}),)
        [lease] = await runtime.claim("native-pinned", 1)
        await runtime.execute(lease)
        async with kernel.host.engine.connect() as connection:
            operation = (await connection.execute(select(tables.operations).where(tables.operations.c.run_id == saved["run"]))).mappings().one()
            assert operation["status"] == "awaiting_approval"
            approval = (await connection.execute(select(tables.approvals).where(tables.approvals.c.approval_id == operation["approval_id"]))).mappings().one()
            saved["approval"] = dict(approval)
        assert products.store().memory_read(harness.principal, "tenant", "approved.md") is None
        from agentogami.contracts import NotFound
        with pytest.raises(NotFound):
            await approval_service(kernel, await authenticator_for(kernel)).decide(
                approval["approval_id"], harness.principal, "approve", approval["revision"])
        assert runtime._budget is kernel.budget and runtime._assembler is kernel.composer
    harness._drive(first)
    # A genuinely new file service, same configured root; the new default has
    # no memory capability. The stored run still resolves its original SpecRef.
    reopened = ProductServices(products.root)
    raw = harness._client.spec.model_dump(mode="json")
    raw.update(name="rebuilt-default-without-memory", capabilities={})
    harness._client = replace(harness._client, spec=AgentSpec.model_validate(raw))
    harness._client_deps = None
    # native_memory's wrapper pins the explicit services; rebind its reviewed
    # test factory to the new host-owned instance rather than replacing a root.
    from agentogami.testing.reference import harness as module
    from agentogami.hosts.wiring import open_kernel
    @asynccontextmanager
    async def restarted(*args, **kwargs):
        kwargs.update(products=reopened, _conditional_approval_defaults={name: PolicyApprovalSpec(reviewers={"role": "supervisor"})
            for name in ("memory_write", "memory_edit")})
        async with open_kernel(*args, **kwargs) as kernel:
            yield kernel
    monkeypatch.setattr(module, "open_kernel", restarted)
    async def second(kernel):
        auth = await authenticator_for(kernel)
        create_app(kernel, auth)
        assert "memory" not in kernel.spec.capabilities
        pinned = await kernel._spec_routes._for_run(saved["run"], scope_of(harness.principal))
        assert pinned._spec_ref == saved["ref"] and pinned._spec_ref != kernel.spec_ref
        reviewer = await kernel.composer._authority.current(harness.client_id, "t1", "reviewer-1")
        approval = saved["approval"]
        await approval_service(kernel, auth).decide(approval["approval_id"], reviewer.principal, "approve", approval["revision"])
        [lease] = await pinned.claim("native-after-restart", 1)
        await pinned.execute(lease)
        row = reopened.store().memory_read(harness.principal, "tenant", "approved.md")
        assert row["content"] == "Approved tenant note." and row["run_id"] == saved["run"]
        assert pinned._budget is kernel.budget
    harness._drive(second)


@pytest.mark.postgres
def test_native_memory_two_kernels_keep_concurrent_roots_and_owners_separate(pg_schema, tmp_path, monkeypatch):
    import httpx
    from contextlib import AsyncExitStack
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.wiring import open_kernel
    from agentogami.testing.census.models import CensusTransport, Text, ToolCall
    from agentogami.testing.db import run_async
    from agentogami.testing.reference.harness import _store_for
    left, products_left = native_memory(pg_schema, tmp_path / "left", monkeypatch)
    right, products_right = native_memory(pg_schema, tmp_path / "right", monkeypatch)
    schema = _store_for(pg_schema)
    async def scenario():
        async with AsyncExitStack() as stack:
            kernels = []
            for harness, products, content in ((left, products_left, "LEFT OWNER NOTE"), (right, products_right, "RIGHT OWNER NOTE")):
                transport = CensusTransport("anthropic", [ToolCall("memory_write", {
                    "folder": "user", "path": "same.md", "content": content}), Text("Done.")])
                http = await stack.enter_async_context(httpx.AsyncClient(transport=transport))
                host = await stack.enter_async_context(bootstrap(harness._settings(schema), secrets=harness._secrets()))
                kernel = await stack.enter_async_context(open_kernel(host, harness._client, http_client=http,
                    clock=harness.clock, products=products, _conditional_approval_defaults={name:
                        PolicyApprovalSpec(reviewers={"role": "supervisor"}) for name in ("memory_write", "memory_edit")}))
                kernels.append(kernel)
            await asyncio.gather(_run(left, kernels[0], ()), _run(right, kernels[1], ()))
            assert products_left.store().memory_read(left.principal, "user", "same.md")["content"] == "LEFT OWNER NOTE"
            assert products_right.store().memory_read(right.principal, "user", "same.md")["content"] == "RIGHT OWNER NOTE"
            assert products_left.store().memory_read(right.principal, "user", "same.md") is None
            assert products_right.store().memory_read(left.principal, "user", "same.md") is None
    run_async(scenario())


@pytest.mark.postgres
def test_native_host_factory_prepares_one_lazy_root_even_without_brain_services(pg_schema, tmp_path, monkeypatch):
    from agentogami.hosts.wiring import kernel_factory
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import authenticator_for
    from agentogami.testing.reference import harness as module
    harness, _unused = native_memory(pg_schema, tmp_path, monkeypatch)
    harness._client_deps = None
    configured = tmp_path / "production-configured-root"
    monkeypatch.setenv("WORKSPACES_DIR", str(configured))
    monkeypatch.delenv("AGENTOGAMI_VAULT_KEY", raising=False)
    monkeypatch.delenv("VAULT_DB", raising=False)
    @asynccontextmanager
    async def factory(host, client, **kwargs):
        async with kernel_factory(client, http_client=kwargs["http_client"], clock=kwargs["clock"])(host) as kernel:
            yield kernel
    monkeypatch.setattr(module, "open_kernel", factory)
    async def scenario(kernel):
        assert kernel._products.root == configured and not configured.exists()
        app = create_app(kernel, await authenticator_for(kernel))
        assert app.state.products is kernel._products
        monkeypatch.setenv("WORKSPACES_DIR", str(tmp_path / "later-environment-root"))
        _, operations = await _run(harness, kernel, (("memory_write", {
            "folder": "user", "path": "factory.md", "content": "Factory bound note."}),))
        assert [row["status"] for row in operations] == ["succeeded"]
        assert kernel._products.store().memory_read(harness.principal, "user", "factory.md")
        assert not (tmp_path / "later-environment-root").exists()
    harness._drive(scenario)


@pytest.mark.postgres
def test_native_unconfigured_kernel_preserves_explicit_nonmemory_api_services(pg_schema, tmp_path, monkeypatch):
    from agentogami.hosts.wiring import open_kernel
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import authenticator_for
    from agentogami.testing.reference import harness as module
    harness, products = native_memory(pg_schema, tmp_path, monkeypatch)
    raw = harness._client.spec.model_dump(mode="json")
    raw.update(capabilities={})
    harness._client = replace(harness._client, spec=AgentSpec.model_validate(raw))
    harness._client_deps = None
    monkeypatch.setattr(module, "open_kernel", open_kernel)
    async def scenario(kernel):
        assert kernel._products is None and kernel.composer._memory is None
        app = create_app(kernel, await authenticator_for(kernel), products=products)
        assert app.state.products is products and not products.root.exists()
    harness._drive(scenario)


@pytest.mark.postgres
def test_native_host_without_product_layer_binds_postgres_memory_and_no_file_root(pg_schema, tmp_path, monkeypatch):
    """A host with no product layer (a served, exported or appliance agent) still assembles `memory`, over the
    agent's own Postgres; it never opens a file root. (Before this assembly was refused.)"""
    from agentogami.hosts.wiring import open_kernel
    from agentogami.testing.reference import harness as module
    harness, products = native_memory(pg_schema, tmp_path, monkeypatch)
    harness._client_deps = None
    monkeypatch.setattr(module, "open_kernel", open_kernel)
    async def scenario(kernel):
        assert kernel._products is None and kernel.composer._memory is not None
        assert kernel.composer._memory.store is None and kernel.composer._memory.pg is not None
    harness._drive(scenario)
    assert not products.root.exists()


@pytest.mark.postgres
def test_native_memory_multiplex_checks_namespace_identity_and_lifetime(pg_schema, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from agentogami.contracts import EffectClass, GuardViolation, RunIdentity
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.dispatch.namespaces import namespace_authority
    from agentogami.kernel.dispatch.tool_context import _ClientDepsBinding, bind_client_deps
    harness, products = native_memory(pg_schema, tmp_path, monkeypatch)
    async def scenario(kernel):
        run_id = await kernel.runtime._start_authenticated(harness.principal, "binding-proof", "Check binding", uuid4().hex)
        async with kernel.host.units(scope_of(harness.principal)) as uow:
            run = await uow.runs.get(run_id)
        identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id,
            run_id=run.run_id, root_run_id=run.root_run_id, parent_run_id=run.parent_run_id,
            segment_id="native-binding-proof", generation=run.generation, policy_revision=run.policy_revision)
        stop = SimpleNamespace(is_set=lambda: False)
        deps = SimpleNamespace(identity=identity, stop=stop)
        marker = object()
        wrapper = kernel.composer._memory._client_binding(_ClientDepsBinding(lambda identity: marker))
        assert await bind_client_deps(wrapper, identity) is marker
        gate = asyncio.Event()
        async def retained():
            await gate.wait()
            return await bind_client_deps(wrapper, identity)
        # The SDK key intentionally differs from the persisted run id; only
        # dispatch's exact immutable namespace identity selects memory deps.
        with namespace_authority(("sdk-key", "call"), deps, "memory", EffectClass.READ):
            first = await bind_client_deps(wrapper, identity)
            second = await bind_client_deps(wrapper, identity)
            assert first is not second and kernel.composer._memory.owns(first)
            for changes in ({"generation": identity.generation + 1}, {"session_id": "foreign"},
                            {"principal": identity.principal.model_copy(update={"subject_id": "foreign"})}):
                with pytest.raises(GuardViolation):
                    await bind_client_deps(wrapper, identity.model_copy(update=changes))
            task = asyncio.create_task(retained())
        gate.set()
        with pytest.raises(GuardViolation):
            await task
        assert not products.root.exists()
    harness._drive(scenario)


def test_native_memory_descriptor_handle_requires_shipped_object_identity():
    from types import SimpleNamespace
    from agentogami.capabilities.memory.descriptor import MemoryDescriptor, descriptor
    from agentogami.kernel.compose.parts import shipped_memory
    assert shipped_memory(SimpleNamespace(descriptor=descriptor))
    assert not shipped_memory(SimpleNamespace(descriptor=MemoryDescriptor()))
    assert descriptor._port is None
