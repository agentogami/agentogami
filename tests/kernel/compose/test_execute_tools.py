"""H1-04 (review 2026-10-26): compose names an engine's code-execution tools for runtime, as it names its polling
tools (`Composer.polling_tools`), so the no-progress guard can clean an EXECUTE call's result before it compares.

The names come from the tool bindings at `assemble`, whichever way the capability contributes the tool (a native
binding or a toolset), and they are those tools whose `ToolSpec.effect` is `EXECUTE`: a read, or a write, is not one.
"""

import pytest
from pydantic_ai import Tool
from pydantic_ai.toolsets import FunctionToolset

from compose_harness import EXAMPLE, composer
from test_capability_assembly import PartsDescriptor, _catalog, _spec, _tool_spec
from agentogami.contracts import (CapabilityParts, EffectClass, ExecLimits, Profile,
                               ToolBinding, ToolsetBinding)
from agentogami.kernel.dispatch.execution import _ExecutionBinding
from agentogami.kernel.state import SqlUnitOfWorkFactory


class _Backend:
    async def run(self, request, limits):
        raise AssertionError("assembly must not execute")

    async def result(self, op_id):
        raise AssertionError("assembly must not look up")


@pytest.mark.postgres
@pytest.mark.parametrize("source", ["native", "toolset"])
@pytest.mark.parametrize("effect", [EffectClass.EXECUTE, EffectClass.READ])
def test_compose_names_the_execute_tools_of_an_assembled_engine(compose_db, monkeypatch, source, effect):
    declaration = _tool_spec(effect=effect, resolve_resource=(lambda args, context: "exec:report")
                             if effect is EffectClass.EXECUTE else None)

    async def body(action, context):
        raise AssertionError("assembly must not invoke a native tool")

    async def sdk_body():
        raise AssertionError("assembly must not invoke an SDK tool")

    parts = (CapabilityParts(tools=(ToolBinding(spec=declaration, fn=body),)) if source == "native" else
             CapabilityParts(toolsets=(ToolsetBinding(toolset=FunctionToolset([
                 Tool(sdk_body, name=declaration.name)]), specs=(declaration,)),)))
    catalog = _catalog(monkeypatch, alpha=PartsDescriptor("alpha", lambda context: parts))
    spec = _spec("alpha").model_copy(update={"profile": Profile.ACT, "audience": "internal"})
    binding = _ExecutionBinding(_Backend(), "isolated", ExecLimits(cpus=1, memory_bytes=64,
        max_processes=1, wall_time_s=10, output_bytes=1024), {declaration.name: lambda action: None}, "dev")

    async def go(engine):
        made = composer(SqlUnitOfWorkFactory(engine), catalog=catalog, client_root=EXAMPLE)
        made._execution = binding  # the private trusted host binding `Composer(execution=...)` takes
        reference = await made.register(spec)
        assembled = await made.assemble(reference)
        assert made.execute_tools(assembled.engine) == (
            frozenset({declaration.name}) if effect is EffectClass.EXECUTE else frozenset())
        assert made.polling_tools(assembled.engine) == frozenset()  # a different set

    compose_db.run(go)
