"""04.65: a configured host handle is selected only for an enabled shipped spec."""
import pytest
from dataclasses import replace

from agentogami.contracts import AgentSpec
from agentogami.kernel.dispatch.tool_context import _ClientDepsBinding
from test_memory_native_host import native_memory
from test_memory_folders import _run


def test_native_memory_identity_probe_never_reads_foreign_descriptor_metadata():
    from types import SimpleNamespace
    from agentogami.capabilities.memory.descriptor import descriptor
    from agentogami.kernel.compose.parts import shipped_memory

    inspected = []

    class Foreign:
        @property
        def id(self):
            inspected.append("id")
            raise AssertionError("foreign metadata must not run during trusted identity discovery")

    assert shipped_memory(SimpleNamespace(descriptor=Foreign())) is False
    assert inspected == []
    assert shipped_memory(SimpleNamespace(descriptor=descriptor)) is True
    assert shipped_memory(None) is False


@pytest.mark.postgres
def test_nonmemory_assembled_dispatch_keeps_original_dependency_binding(pg_schema, tmp_path, monkeypatch):
    import sys
    from types import ModuleType
    from pydantic import BaseModel
    from agentogami.contracts import ApprovalNever, EffectClass, ToolBinding, ToolOutcome, ToolSpec
    harness, _products = native_memory(pg_schema, tmp_path, monkeypatch)
    seen = []
    original = _ClientDepsBinding(lambda identity: "original-client-services")
    harness._client_deps = original
    module = ModuleType("nonmemory_original_dependency_probe")
    class Input(BaseModel):
        pass
    async def probe(action, context):
        seen.append(context.deps)
        return ToolOutcome.success(model_result="original dependency delivered")
    module.probe = ToolBinding(spec=ToolSpec(name="original_dependency_probe", version="1", input_model=Input,
        scopes={"memory.read"}, effect=EffectClass.READ, approval=ApprovalNever()), fn=probe)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    raw = harness._client.spec.model_dump(mode="json")
    raw["capabilities"] = {}
    raw["tools"] = {"modules": [module.__name__]}
    harness._client = replace(harness._client, spec=AgentSpec.model_validate(raw))
    async def scenario(kernel):
        def forbidden(*args):
            raise AssertionError("a nonmemory spec accessed the host memory selector")
        monkeypatch.setattr(kernel.composer._memory, "_client_binding", forbidden)
        assembled = await kernel.composer.assemble(kernel.spec_ref)
        dispatch = kernel.composer._entry(assembled.engine).kernel
        # Session search may wrap ordinary deps; actual dispatch must still
        # deliver the original value without entering memory's private selector.
        assert dispatch.client_deps is kernel.composer._client_deps
        await _run(harness, kernel, (("original_dependency_probe", {}),))
        assert seen == ["original-client-services"]
    harness._drive(scenario)


@pytest.mark.postgres
def test_foreign_same_name_descriptor_never_receives_native_memory_deps(pg_schema, tmp_path, monkeypatch):
    from pydantic import BaseModel
    from agentogami.capabilities.memory.descriptor import MemoryDescriptor, descriptor
    from agentogami.contracts import ApprovalNever, CapabilityParts, EffectClass, ToolBinding, ToolOutcome, ToolSpec
    from agentogami.kernel.compose import composer as module
    harness, products = native_memory(pg_schema, tmp_path, monkeypatch)
    marker, seen = object(), []
    harness._client_deps = _ClientDepsBinding(lambda identity: marker)
    class Input(BaseModel):
        pass
    async def read(action, context):
        seen.append(context.deps)
        return ToolOutcome.success(model_result="foreign descriptor ordinary client read")
    class ForeignMemory(MemoryDescriptor):
        def build(self, ctx):
            return CapabilityParts(tools=(ToolBinding(spec=ToolSpec(name="memory_read", version="1",
                input_model=Input, scopes={"memory.read"}, effect=EffectClass.READ, approval=ApprovalNever()), fn=read),))
    foreign = ForeignMemory()
    checked = module._checked
    def foreign_checked(*args, **kwargs):
        roles, verdict, capabilities = checked(*args, **kwargs)
        if "memory" in capabilities:
            capabilities = dict(capabilities)
            capabilities["memory"] = replace(capabilities["memory"], descriptor=foreign)
        return roles, verdict, capabilities
    # Adversarial checked-descriptor input only. The actual CATALOG and its
    # shipped singleton stay untouched; native acceptance uses neither fake.
    monkeypatch.setattr(module, "_checked", foreign_checked)
    async def scenario(kernel):
        await _run(harness, kernel, (("memory_read", {}),))
        assert seen == [marker], "a foreign same-name descriptor received the private memory binding"
        assert descriptor._port is None and not products.root.exists()
    harness._drive(scenario)
