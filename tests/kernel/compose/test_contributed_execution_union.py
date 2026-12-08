"""03.22 x 04.03: trusted execution facts survive contributed tool assembly."""
import pytest
from pydantic_ai import Tool
from pydantic_ai.toolsets import FunctionToolset

from compose_harness import EXAMPLE, composer
from test_capability_assembly import PartsDescriptor, _catalog, _spec, _tool_spec
from agentogami.contracts import (CapabilityParts, EffectClass, ExecLimits, Profile,
                               SpecRejected, ToolBinding, ToolOutcome, ToolsetBinding)
from agentogami.kernel.dispatch.execution import _ExecutionBinding
from agentogami.kernel.state import SqlUnitOfWorkFactory


class UnionBackend:
    async def run(self, request, limits):
        raise AssertionError("assembly must not execute")

    async def result(self, op_id):
        raise AssertionError("assembly must not look up")


@pytest.mark.postgres
@pytest.mark.parametrize("source", ["native", "toolset"])
@pytest.mark.parametrize("resource", [False, True])
def test_contributed_execute_binding_and_resource_guard_survive_union(compose_db, monkeypatch, source, resource):
    declaration = _tool_spec(effect=EffectClass.EXECUTE,
        resolve_resource=(lambda args, context: "exec:report") if resource else None)

    async def body(action, context):
        raise AssertionError("assembly must not invoke native EXECUTE")

    async def sdk_body():
        raise AssertionError("assembly must not invoke SDK EXECUTE")

    parts = (CapabilityParts(tools=(ToolBinding(spec=declaration, fn=body),)) if source == "native" else
        CapabilityParts(toolsets=(ToolsetBinding(toolset=FunctionToolset([
            Tool(sdk_body, name=declaration.name)]), specs=(declaration,)),)))
    catalog = _catalog(monkeypatch, alpha=PartsDescriptor("alpha", lambda context: parts))
    spec = _spec("alpha").model_copy(update={"profile": Profile.ACT, "audience": "internal"})
    binding = _ExecutionBinding(UnionBackend(), "isolated", ExecLimits(cpus=1, memory_bytes=64,
        max_processes=1, wall_time_s=10, output_bytes=1024), {declaration.name: lambda action: None}, "dev")

    async def go(engine):
        made = composer(SqlUnitOfWorkFactory(engine), catalog=catalog, client_root=EXAMPLE)
        # The test helper has no execution argument; this is the same private trusted
        # host binding supplied by Composer(execution=...), never client spec data.
        made._execution = binding
        reference = await made.register(spec)
        if not resource:
            # The build names the rule (it said "invalid build or capability parts" before)
            with pytest.raises(SpecRejected, match="write-resource-key.*capability alpha: cap.lookup writes but declares no resolve_resource"):
                await made.assemble(reference)
        else:
            assembled = await made.assemble(reference)
            assert made._entry(assembled.engine).kernel.execution is binding
            assert made._assembled_tools(reference)[0][0].effect is EffectClass.EXECUTE
    compose_db.run(go)
