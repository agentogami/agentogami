"""05.74: compose collects the native tools of `tools.modules` (the native half of the retired `test_compose_legacy_tools.py`,
work item 02.02 part a; dispatch-policy.md section 8; design section 5 L387, section 12.2 L1182-1183).

- `test_native_read_tool_in_tools_modules_assembles_under_assist` (Postgres): a spec whose one module holds a native READ tool
  validates under `assist`; dispatch's registry has the tool's own ToolSpec and it is served from a toolset behind compose's
  guard (the kernel's ledger, not the run-level one); the conformance seed's route walk, given the bindings of a second gather
  (as `testing/conformance/composition.py` builds its own), finds no other ToolSpec for the declared tool and nothing outside
  the guard.
- `test_native_tools_are_collected_in_module_and_definition_order`: the gather's order: each module's attributes in definition
  order, the listed modules in their order, a tool a later module imports from an earlier listed one taken once (never refused
  as a duplicate), and a plain attribute that carries a tool's names skipped.

The rest of the retired file is covered by native twins, or was legacy-only (the adapter's mapping of a legacy `@tool`,
`BaseTool` or `ToolRegistry`; a legacy-tools import in a client folder):

| retired case | native twin or reason |
| --- | --- |
| legacy unknown tool refused under assist | `test_profiles.py::test_assist_rules_follow_the_profile_file` (`unknown` case, a native tool) |
| a name declared twice, either kind, in either order | `test_validate.py::test_tools_import_refuses_a_module_with_no_tool_and_a_name_declared_twice` |
| empty `ToolRegistry` declares no tool | same test (`probe_empty`); the registry itself is legacy-only |
| tool runs through dispatch with a token; direct call refused | `test_census_a2.py::test_a2_every_invocation_has_a_matching_token_on_a_real_run[native]`, `::test_a2_direct_call_tool_without_token_is_refused` |
| `check --json` lists the tool like a native one | `tests/hosts/test_cli_check.py::test_check_prints_composition_report` |
| adapter refuses a schema / a name that raises; equal legacy specs of two gathers | legacy-only: the adapter is gone |
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from compose_harness import AGENT_YAML, DEV_YAML, BudgetDb, composer, fixed_ceiling, tools_on_path
from pydantic_ai import Agent
from pydantic_ai.toolsets import FunctionToolset
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import AgentSpec, AssembledAgent, ToolBinding
from agentogami.hosts.requirements import act_requirements
from agentogami.kernel.compose import collect_bindings, load_agent_spec, load_deploy, validate
from agentogami.kernel.dispatch import GuardToolset, KernelToolCapability
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.conformance.composition import dispatch_route_problems

PROBE_MODULE = "compose_probe_tools"
PROBE_TOOL = "probe.deps"


def _spec(modules: list[str], **changes: Any) -> AgentSpec:
    """The assist example on the tool modules `modules`, with `changes` to its top-level keys."""
    raw = load_agent_spec(AGENT_YAML).model_dump(mode="json")
    raw.update(name="native-probe", tools={"modules": modules}, **changes)
    return AgentSpec.model_validate(raw)


def _kernel(engine: Agent[Any, Any]) -> KernelToolCapability:
    [kernel] = [cap for cap in engine.root_capability.capabilities if isinstance(cap, KernelToolCapability)]
    return kernel


NATIVE_READ = (
    "from pydantic import BaseModel\n"
    "from agentogami.api import NEVER, EffectClass, ToolSpec, tool\n"
    "class Query(BaseModel):\n    order_id: str\n"
    "@tool(ToolSpec(name='{name}', version='1', input_model=Query, effect=EffectClass.READ,\n"
    "               scopes=frozenset({{'tools.read'}}), approval=NEVER))\n"
    "async def {function}(action, ctx):\n    '''Looks up an order.'''\n    return None\n"
)


@pytest.mark.postgres
def test_native_read_tool_in_tools_modules_assembles_under_assist(compose_db: BudgetDb) -> None:
    spec = _spec([PROBE_MODULE])
    assert validate(spec, load_deploy(DEV_YAML)).refusals == ()

    async def go(engine: AsyncEngine) -> AssembledAgent:
        made = composer(SqlUnitOfWorkFactory(engine), ceiling=fixed_ceiling([PROBE_TOOL]))
        return await made.assemble(await made.register(spec))

    engine = compose_db.run(go).engine
    kernel = _kernel(engine)
    declared = collect_bindings(spec.tools.modules)  # a second gather, after the composer's own
    assert [binding.spec.name for binding in declared] == [PROBE_TOOL]
    assert kernel.registry.resolve(PROBE_TOOL) == declared[0].spec
    guarded = [toolset for toolset in engine.toolsets if isinstance(toolset, GuardToolset)]
    assert [(toolset.ledger is kernel.ledger, toolset.run_level) for toolset in guarded] == [(True, False)]
    [served] = guarded
    assert isinstance(served.wrapped, FunctionToolset) and list(served.wrapped.tools) == [PROBE_TOOL]
    assert dispatch_route_problems(engine, ()) == []
    assert dispatch_route_problems(engine, declared) == []


def test_native_tools_are_collected_in_module_and_definition_order(tmp_path: Path) -> None:
    (tmp_path / "order_a_probe.py").write_bytes((
        NATIVE_READ.format(name="zeta", function="zeta_tool")
        + NATIVE_READ.format(name="gamma", function="gamma_tool")
        + NATIVE_READ.format(name="beta", function="beta_tool")
        + "class Look:\n    spec = 'carries a tool attribute name'\n    fn = None\nLOOK = Look()\n"
    ).encode("utf-8"))
    (tmp_path / "order_b_probe.py").write_bytes((
        "from order_a_probe import zeta_tool\n" + NATIVE_READ.format(name="native_mid", function="mid_tool")
    ).encode("utf-8"))
    with tools_on_path(tmp_path, "order_a_probe"), tools_on_path(tmp_path, "order_b_probe"):
        bindings = collect_bindings(["order_a_probe", "order_b_probe"])
        report = validate(_spec(["order_a_probe", "order_b_probe"]), load_deploy(DEV_YAML),
                          act_requirements=act_requirements())
    assert [binding.spec.name for binding in bindings] == ["zeta", "gamma", "beta", "native_mid"]
    assert all(isinstance(binding, ToolBinding) for binding in bindings)
    assert report.refusals == ()
