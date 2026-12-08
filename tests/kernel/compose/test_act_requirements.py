"""T03.25 / design 10.3: act fails closed on every individual requirement."""
import copy

import pytest
from test_validate import BUDGET, _deploy, _raw_deploy, _raw_spec, _reviewed, _spec

from agentogami.kernel.compose import validate


@pytest.mark.parametrize("env", ["dev", "test", "prod"])
def test_act_without_host_binding_reports_each_requirement_in_every_environment(env, monkeypatch):
    from brain import build
    monkeypatch.setattr(build, "build_agent", build.build_agent.model_copy(update={"fixtures": ()}))
    raw = _raw_spec()
    raw.update(profile="act", budget=copy.deepcopy(BUDGET),
               tools={"modules": ["brain.build"]})
    report = validate(_spec(raw), _deploy(_raw_deploy(env)))
    found = {item.where for item in report.refusals if item.rule == "act-requirement"}
    assert found == {"profile.requires.postgres", "profile.requires.approval-endpoint",
                     "profile.requires.scanner", "profile.requires.operator-queue",
                     "tools.brain.build_agent.fixtures"}
    assert not report.ok
    # The existing unverified-profile guard stays independent of these concrete
    # requirements; a warning must never let this refused composition run.


@pytest.mark.parametrize("missing, requirement", [
    ("postgres", "postgres"), ("approval_endpoint", "approval-endpoint"),
    ("scanner", "scanner"), ("reconciler", "scanner"), ("operator_queue", "operator-queue"),
])
def test_act_reports_each_missing_concrete_host_factory(missing, requirement):
    from dataclasses import replace
    from agentogami.hosts.requirements import act_requirements
    raw = _raw_spec()
    raw.update(profile="act", budget=copy.deepcopy(BUDGET),
               policy=_reviewed("brain.build_agent"), tools={"modules": ["brain.build"]})
    report = validate(_spec(raw), _deploy(_raw_deploy("dev")),
                      act_requirements=replace(act_requirements(), **{missing: None}))
    assert [(item.rule, item.where) for item in report.refusals] == [
        ("act-requirement", "profile.requires." + requirement)]


def test_act_boolean_presence_flags_cannot_replace_real_host_factories():
    from agentogami.kernel.compose.validation import _ActRequirements
    raw = _raw_spec()
    raw.update(profile="act", budget=copy.deepcopy(BUDGET))
    report = validate(_spec(raw), _deploy(_raw_deploy("dev")),
                      act_requirements=_ActRequirements(True, True, True, True, True))
    assert {item.where for item in report.refusals} == {
        "profile.requires.postgres", "profile.requires.approval-endpoint",
        "profile.requires.scanner", "profile.requires.operator-queue"}


@pytest.mark.parametrize("defect", ["missing", "duplicate", "callback", "declaration", "opaque"])
def test_act_rejects_each_unbound_native_write_fixture(defect, monkeypatch):
    from dataclasses import replace
    from brain import build
    from agentogami.hosts.requirements import act_requirements
    binding = build.build_agent
    [fixture] = binding.fixtures
    if defect == "missing":
        fixtures = ()
    elif defect == "duplicate":
        fixtures = (fixture, fixture)
    elif defect == "callback":
        fixtures = (replace(fixture, callback=lambda: None),)
    elif defect == "declaration":
        fixtures = (replace(fixture, spec=fixture.spec.model_copy(update={"version": "wrong"})),)
    else:
        from types import SimpleNamespace
        fixtures = (SimpleNamespace(spec=binding.spec, callback=binding.fn),)
    monkeypatch.setattr(build, "build_agent", binding.model_copy(update={"fixtures": fixtures}))
    raw = _raw_spec()
    raw.update(profile="act", budget=copy.deepcopy(BUDGET), policy=_reviewed("brain.build_agent"), tools={"modules": ["brain.build"]})
    report = validate(_spec(raw), _deploy(_raw_deploy("dev")), act_requirements=act_requirements())
    assert [(item.rule, item.where) for item in report.refusals] == [
        ("act-requirement", "tools.brain.build_agent.fixtures")]
