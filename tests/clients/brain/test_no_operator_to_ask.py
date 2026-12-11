"""What the designer reads about a capability or a check this installation cannot give says what can be done here.

Found on live builds: three messages sent the designer to "the operator" (the facts of a capability that needs the
deployment's configuration, the design check when the host's own setup cannot be read, and the build's refusal of a capability
with no backend). A client has no operator to ask, so the designer told the client to wait for one and stopped. Each message now
says what is true and what can be done next: build without the capability, or say plainly that this installation does not
offer it.
"""
from __future__ import annotations

from types import SimpleNamespace

from brain import draft_check, kernel_facts


def _refusal(rule, message):
    return SimpleNamespace(rule=rule, message=message)


def test_a_capability_only_the_deployment_can_configure_is_not_available_here_and_the_agent_is_planned_without_it():
    report = SimpleNamespace(ok=False, refusals=(_refusal("compile", "subagents requires trusted deployment configuration"),))
    fact = kernel_facts._probe(report, "delegation")
    assert fact["status"] == "unavailable"
    assert "operator" not in fact["reason"].lower()
    assert "not available on this installation" in fact["reason"] and "without it" in fact["reason"], fact
    assert "a design cannot supply it" in fact["reason"]


def test_a_design_check_the_host_cannot_run_says_the_draft_is_not_the_cause_and_what_to_tell_the_client():
    problem = draft_check._deploy_problem("deploy/dev.yaml", "the host's main model is not available in its deployment")
    assert "operator" not in problem.hint.lower()
    assert "the draft itself is unchanged" in problem.hint and "changing it does not help" in problem.hint, problem.hint
    assert "this installation cannot check a design" in problem.hint
