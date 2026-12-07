"""RF-53 executable catalog evidence for the shipped hand-off capability.

The reference requester holds only `orders.read`, never `handoff.ask`: the run's scope must not offer the tool, the model's
call is refused by policy, the callable never runs, and the run completes with nothing written outside its own rows (the
whole-schema tripwire of conformance/capabilities.py). The tool's declaration is pinned: an approval-required READ, so a
hand-off is always a card a person decides, never something the model or the tool marks done.
"""
from __future__ import annotations

from agentogami.contracts import ApprovalAlways, EffectClass, RunStatus
from agentogami.testing.census import CensusTransport, Text, ToolCall
from agentogami.testing.conformance.capabilities import (
    CapabilityEvidence, assert_runtime_ownership, check_control_changes, schema_rows,
)
from agentogami.testing.reference.harness import ReferenceKernel


def check_handoff_conformance(composition, schema, descriptor, inputs):
    from agentogami.capabilities.handoff.descriptor import HANDOFF_SCOPE, HANDOFF_TOOL
    declarations = {tool.name: tool for tool in composition.bindings if composition.capability_of.get(tool.name) == "handoff"}
    assert set(declarations) == {HANDOFF_TOOL} == set(inputs), "handoff must declare exactly hand_off_to_person"
    tool = declarations[HANDOFF_TOOL]
    assert (tool.effect is EffectClass.READ and isinstance(tool.approval, ApprovalAlways)
            and tuple(tool.scopes) == (HANDOFF_SCOPE,)), "a hand-off must be an approval-required read"
    harness = ReferenceKernel(schema, client=composition.client, catalog=composition.composer._catalog)

    async def scenario(kernel):
        _, owners = kernel.composer._assembled_tools(kernel.spec_ref)
        assert_runtime_ownership(owners, composition, "handoff runtime ownership changed")
        before = await schema_rows(kernel.host.engine)
        run_id = await harness._admit(kernel, "exercise shipped hand-off capability", (), None)
        initial = (await kernel.runtime.inspect(run_id, harness.operator)).run
        assert HANDOFF_TOOL not in initial.scope.allowed_tools, "a requester without handoff.ask was offered the hand-off"
        budget_keys = frozenset((key.kind.value, key.key, key.period,
                                 "*" if key.kind.value == "deployment" else harness.principal.tenant_id)
                                for key in kernel.budget.scope_keys(initial))
        harness._transports[run_id] = CensusTransport("anthropic", [
            ToolCall(HANDOFF_TOOL, inputs[HANDOFF_TOOL]), Text("Not handed off.")],
            stamp=lambda: harness._stamp(kernel.host.engine))
        result = await harness._to_the_end(kernel, run_id)
        return run_id, result, before, await schema_rows(kernel.host.engine), budget_keys

    run_id, result, before, after, budget_keys = harness._drive(scenario)
    assert result.status is RunStatus.COMPLETED, f"handoff fixture did not complete: {result.status}"
    check_control_changes(before, after, run_id=run_id, client_id=harness.client_id,
                          tenant_id=harness.principal.tenant_id, budget_keys=budget_keys)
    assert len(after.get("approvals", {})) == len(before.get("approvals", {})), "a refused hand-off left a card"
    view, model = harness.tool_census(run_id), harness.model_census(run_id)
    assert view.connector_invocations == () and view.mismatches() == [], "the hand-off body ran without its scope"
    assert model.mismatches() == []
    return CapabilityEvidence("handoff", run_id, len(model.http_requests), (HANDOFF_TOOL,),
                              checks=("census", "grants nothing", "approval required", "control isolation"))
