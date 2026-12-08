"""04.41: conditional approvals remain part of checked tool authority."""
import json
from dataclasses import replace
import pytest

from agentogami.contracts import ApprovalNever
from agentogami.capabilities.tasks.adapter import make_tools
from agentogami.kernel.compose.composer import _tool_authority


def test_task_conditional_rule_has_stable_assembled_authority():
    first = make_tools(object(), idempotency_window_s=600.0).tools[0].spec
    second = make_tools(object(), idempotency_window_s=600.0).tools[0].spec
    signature = _tool_authority(first)
    assert signature == _tool_authority(second)
    assert json.loads(signature)["approval"] == {"kind": "when", "predicate": True}
    assert signature != _tool_authority(first.model_copy(update={"approval": ApprovalNever()}))


@pytest.mark.postgres
def test_task_checked_predicate_replacement_refused_while_fresh_builds_remain_valid(pg_schema, monkeypatch):
    from agentogami.contracts import ApprovalWhen, GovernanceBypass
    from agentogami.capabilities.tasks.descriptor import descriptor
    from agentogami.testing.tasks import fixture_client
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.db import run_async
    original = descriptor.build
    predicates = []
    def fresh(context):
        parts = original(context)
        def predicate(prepared):
            return prepared.preconditions["requires_approval"] is True
        predicates.append(predicate)
        bindings = []
        for binding in parts.tools:
            if binding.spec.name == "create_task":
                spec = binding.spec.model_copy(update={"approval": ApprovalWhen(predicate=predicate)})
                binding = binding.model_copy(update={"spec": spec,
                    "fixtures": tuple(replace(fixture, spec=spec) for fixture in binding.fixtures)})
            bindings.append(binding)
        return parts.model_copy(update={"tools": tuple(bindings)})
    monkeypatch.setattr(descriptor, "build", fresh)
    migrate(pg_schema)
    with assembled(fixture_client(), pg_schema) as composition:
        later = run_async(composition.composer.assemble(composition.spec_ref))
        assert len(predicates) == 2 and predicates[0] is not predicates[1]
        composition.composer.check(composition.engine)
        composition.composer.check(later.engine)
        registry = composition.composer._assembled_surface(composition.spec_ref, engine=composition.engine).registry
        entry = registry._tools["create_task"]
        registry._tools["create_task"] = replace(entry, spec=entry.spec.model_copy(
            update={"approval": ApprovalWhen(predicate=lambda prepared: False)}))
        with pytest.raises(GovernanceBypass):
            composition.composer.check(composition.engine)
        composition.composer.check(later.engine)
