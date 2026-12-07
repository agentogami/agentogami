"""03.25: shared positive test deployments exercise their declared callbacks at F3."""
from dataclasses import replace
from importlib import import_module
from pathlib import Path

import pytest

from agentogami.contracts import AgentSpec
from agentogami.kernel.compose import DeploySpec
from agentogami.testing.conformance.composition import assembled, migrate
from agentogami.testing.lost_response import lost_response, registered_fixtures
from agentogami.testing.reference.writes import fixture_client


@pytest.mark.postgres
@pytest.mark.parametrize("module", [
    "ask_probe_tools", "compose_probe_write", "compose_probe_reconcilable",
    "agentogami.testing.reference.refund_tools",
])
def test_shared_act_declaration_loses_response_after_original_callback_effect(pg_schema, module, monkeypatch):
    runtime = str(Path(__file__).resolve().parents[1] / "runtime")
    monkeypatch.syspath_prepend(runtime)
    source = import_module(module)
    binding = next(value for value in vars(source).values()
                   if hasattr(value, "fixtures") and hasattr(value, "spec"))
    client = fixture_client()
    raw = client.spec.model_dump(mode="json")
    raw["tools"]["modules"] = [module]
    raw["policy"]["approvals"] = {binding.spec.name: {"reviewers": {"role": "supervisor", "not_requester": True}}}
    deploy = client.deploy.model_dump(mode="json")
    deploy["identity"]["tokens"][0]["scopes"] = sorted(binding.spec.scopes)
    client = replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))
    migrate(pg_schema)
    with assembled(client, pg_schema) as composition:
        [fixture] = registered_fixtures(composition)
        assert fixture.spec == binding.spec and fixture.callback is binding.fn
        proof = lost_response(composition, pg_schema, fixture)
    assert proof.effects == 1
    if binding.spec.effect.value == "write_reconcilable":
        assert proof.calls == ("send", "lookup") and proof.status == "succeeded"
    else:
        assert proof.calls == ("send",) and proof.status == "unknown"


@pytest.mark.parametrize("defect", ["effect", "schema", "callback"])
def test_shared_probe_fixture_refuses_changed_executable_authority(defect, monkeypatch):
    from pydantic import BaseModel
    from agentogami.contracts import EffectClass
    from agentogami.hosts.requirements import act_requirements
    from agentogami.kernel.compose import validate
    from test_validate import _raw_spec, _raw_deploy, _reviewed, _spec, _deploy

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "runtime"))
    source = import_module("ask_probe_tools")
    binding = source.write
    if defect == "callback":
        async def changed_callback(action, context):
            return await binding.fn(action, context)
        altered = binding.model_copy(update={"fn": changed_callback})
    else:
        class ChangedInput(BaseModel):
            key: str
            quantity: int
        change = {"input_model": ChangedInput} if defect == "schema" else {
            "effect": EffectClass.WRITE_IDEMPOTENT, "idempotency_window_s": 60.0}
        altered = binding.model_copy(update={"spec": binding.spec.model_copy(update=change)})
    monkeypatch.setattr(source, "write", altered)
    raw = _raw_spec()
    raw.update(profile="act", tools={"modules": ["ask_probe_tools"]}, policy=_reviewed(binding.spec.name))
    report = validate(_spec(raw), _deploy(_raw_deploy("dev")), act_requirements=act_requirements())
    assert [(item.rule, item.where) for item in report.refusals] == [
        ("act-requirement", "tools.probe.write.fixtures")]
