"""T05.49: the conformance kit supplies the trusted host services an operator-profile client's profile requires.

The brain composes under the `operator` profile, which `validate` refuses unless the host hands it an isolated execution
binding (`profile.requires.execution-backend`) and its skills' pins were verified against the client's folder. The real host
does both in `open_kernel`; the kit did neither, so three conformance cases (the composition check and both A6 worker
children) were red. `agentogami.testing.conformance.host_services` builds the same two inputs the way the host does; these
tests hold that the act-requirement rule itself is not relaxed: a bare `validate` still refuses, a client whose profile
requires nothing gets nothing, and a pin that does not match its folder still refuses.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from agentogami.capabilities.catalog import CATALOG
from agentogami.hosts.client import load_client
from agentogami.hosts.requirements import profile_requirements
from agentogami.kernel.compose import validate
from agentogami.testing.conformance.host_services import (
    host_validation,
    profile_requires,
    trusted_execution,
    trusted_task_sandbox,
)

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def brain():
    return load_client(ROOT / "clients" / "brain", "dev")


def test_the_brains_profile_requires_an_execution_backend(brain) -> None:
    assert brain.spec.profile.value == "operator"
    assert profile_requires(brain.spec, "execution-backend")
    assert brain.spec.skills, "the brain pins its skills: the review has something to verify"


def test_a_bare_validate_still_refuses_the_operator_profile_and_its_skills(brain) -> None:
    """The rule is untouched: without the host's binding, validate refuses, and names both findings."""
    report = validate(brain.spec, brain.deploy, catalog=CATALOG, act_requirements=profile_requirements(brain.spec.profile))
    refused = {(refusal.rule, refusal.where) for refusal in report.refusals}
    assert ("act-requirement", "profile.requires.execution-backend") in refused
    assert any(rule == "skills" for rule, _ in refused)


def test_host_validation_accepts_the_brain_the_way_the_host_does(brain) -> None:
    report = host_validation(brain, catalog=CATALOG)
    assert [f"{item.rule} at {item.where}" for item in report.refusals] == []
    assert len(report.skill_pins) == len(brain.spec.skills)


def test_the_binding_is_the_hosts_isolated_one_and_launches_nothing(brain) -> None:
    with trusted_execution(brain) as execution:
        assert execution.mode == "isolated" and execution.environment == brain.deploy.environment
        assert execution.permits("run_in_sandbox", brain.deploy.environment)
        assert execution.permits("run_code", brain.deploy.environment)
    with trusted_task_sandbox(brain) as sandbox:
        assert sandbox.options["staging_root"].is_dir()
    assert not sandbox.options["staging_root"].exists(), "the staging folder lasts as long as the block"


def test_a_pin_that_does_not_match_its_folder_is_still_refused(brain) -> None:
    first = brain.spec.skills[0].model_copy(update={"hash": "sha256:" + "0" * 64})
    changed = replace(brain, spec=brain.spec.model_copy(update={"skills": (first, *brain.spec.skills[1:])}))
    report = host_validation(changed, catalog=CATALOG)
    assert not report.ok
    assert [refusal.where for refusal in report.refusals if refusal.rule == "skills"] == ["skills.0"]


def test_a_profile_that_requires_nothing_gets_no_binding() -> None:
    from agentogami.testing.reference.harness import CLIENT_ROOT

    plain = load_client(CLIENT_ROOT, "dev")  # the reference client: profile assist, which requires no host service
    assert not profile_requires(plain.spec, "execution-backend")
    with trusted_execution(plain) as execution, trusted_task_sandbox(plain) as sandbox:
        assert execution is None and sandbox is None


@pytest.mark.postgres
def test_cards_render_for_a_client_that_pins_skills(brain, pg_schema) -> None:
    """A green conformance run renders the capability cards; the skill tools' owner is `skills`, which the spec does not
    enable as a capability, and the renderer used to refuse that as an orphan owner (so `agentogami test` exited 1 with all
    41 cases passed)."""
    import json

    from agentogami.testing.conformance.cards import render_cards
    from agentogami.testing.conformance.composition import assembled, migrate

    migrate(pg_schema)
    with assembled(brain, pg_schema, _native_catalog=True) as composition:
        document = json.loads(render_cards(composition, ()))
    owners = {card["name"]: card["capability"] for card in document["cards"] if card["kind"] == "tool"}
    assert owners["invoke_skill"] == "skills"
    assert "skills" not in brain.spec.capabilities
