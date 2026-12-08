"""05.42 warning mechanism, with synthetic metadata on an existing field only."""
import json
from pathlib import Path

from pydantic import Field, ValidationError
import pytest

from agentogami.contracts import AgentSpec
from agentogami.hosts.check import check_agent
from agentogami.kernel.compose import load_deploy

ROOT = Path(__file__).resolve().parents[2]


class SyntheticDeprecatedSpec(AgentSpec):
    skill_search: bool = Field(default=True, deprecated=True,
                              json_schema_extra={"x-deprecated-since": "4.0.0"})


def test_check_warns_on_explicit_deprecated_agentspec_field_without_accepting_unknowns():
    data = json.loads((ROOT / "tests/contracts/golden/records/AgentSpec.minimal.json").read_text(encoding="utf-8"))
    data["tools"]["modules"] = []
    deploy = load_deploy(ROOT / "examples/assist_minimal/deploy/dev.yaml")
    explicit = check_agent(SyntheticDeprecatedSpec.model_validate(data), deploy)
    findings = [finding for finding in explicit.validation.warnings if finding.rule == "deprecated-agentspec-field"]
    assert len(findings) == 1, "check did not surface deprecated AgentSpec metadata"
    assert findings[0].where == "skill_search"
    assert findings[0].message == "AgentSpec field is deprecated since contract 4.0.0; removal requires a later major release"
    del data["skill_search"]
    implicit = check_agent(SyntheticDeprecatedSpec.model_validate(data), deploy)
    assert not any(f.rule == "deprecated-agentspec-field" for f in implicit.validation.warnings)
    data["not_a_known_field"] = "value-must-not-be-accepted"
    with pytest.raises(ValidationError):
        AgentSpec.model_validate(data)
    assert not any(field.deprecated for field in AgentSpec.model_fields.values())
