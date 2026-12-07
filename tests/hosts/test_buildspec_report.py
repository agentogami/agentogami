"""05.18 names-only metadata and honest current-catalog refusals."""

import json
from pathlib import Path

import pytest

from agentogami.buildspec_schema import load_archetype
from agentogami.buildspec_compile import CompileMeta, to_agentspec
from agentogami.contracts import AgentSpec
from agentogami.hosts.buildspec_validation import report_agentspec, validate_buildspec
from agentogami.kernel.compose import DeploySpec, load_deploy

ROOT = Path(__file__).resolve().parents[2]
META = CompileMeta(name="designed", version="1", model="anthropic:claude-sonnet-4-6", max_output_tokens=4000)


def test_t0518_full_agent_report_preserves_skill_pins_without_stringifying_flags():
    spec, _ = to_agentspec(load_archetype("browser"), META)
    raw = spec.model_dump(mode="json")
    raw["skills"] = [{"path": "skills/manual", "hash": "sha256:" + "1" * 64, "listed": True}]
    spec = AgentSpec.model_validate(raw)
    report = report_agentspec(spec, load_deploy(ROOT / "examples/assist_minimal/deploy/dev.yaml"),
                              source_hash="sha256:" + "2" * 64)
    assert report.model_dump(mode="json")["skills"] == raw["skills"]
    # Listing a skill never pretends its independently checked pins passed.
    assert not report.report.ok and report.report.composition is None


def test_t0518_report_lists_only_selected_knowledge_and_connection_credential_names():
    spec, _ = to_agentspec(load_archetype("browser"), META)
    raw = spec.model_dump(mode="json")
    raw["capabilities"] = {"retrieval": {"index": "manuals"}}
    raw["mcp"] = {"crm": {"allow": {}}}
    spec = AgentSpec.model_validate(raw)
    deploy_raw = load_deploy(ROOT / "examples/assist_minimal/deploy/dev.yaml").model_dump(mode="json")
    deploy_raw["mcp"] = {"crm": {"url": "https://crm.example.test/mcp", "auth": {"secret": "CRM_KEY"}}}
    deploy_raw["capabilities"] = {"retrieval": {"indexes": {
        "manuals": {"scheme": "https", "host": "docs.example.test", "credential": {"secret": "DOCS_KEY"}},
        "other-owner": {"scheme": "https", "host": "private.example.test", "credential": {"secret": "OTHER_KEY"}},
    }}}
    report = report_agentspec(spec, DeploySpec.model_validate(deploy_raw), source_hash="sha256:" + "2" * 64)
    assert report.knowledge_indexes == ("manuals",)
    assert report.connectors == ("crm",)
    assert set(report.credential_refs) == {"assist-minimal/dev/anthropic", "CRM_KEY", "DOCS_KEY"}
    wire = report.model_dump_json()
    assert "other-owner" not in wire and "private.example.test" not in wire
    assert "docs.example.test" not in wire and "crm.example.test" not in wire


@pytest.mark.parametrize("name", ["assistant", "browser", "coding", "research"])
def test_t0518_presets_without_required_trusted_bindings_never_claim_acceptance(name):
    """Browser is supported; other presets need actual trusted bindings or pending features."""
    draft = load_archetype(name)
    report = validate_buildspec(json.dumps(draft), META,
                                load_deploy(ROOT / "examples/assist_minimal/deploy/dev.yaml"))
    assert report.spec_ref is None and report.registered is False
    if name == "browser":
        spec, _ = to_agentspec(draft, META)
        assert spec.audience == "customer"
        assert report.mapping is not None and report.spec_hash is not None
        assert report.report.ok and report.report.composition is not None
    else:
        assert not report.report.ok and report.report.composition is None
        assert report.spec_hash is None and report.report.validation is None
        assert report.report.refusals[0].rule == "compile"


@pytest.mark.parametrize("change", [
    {"toggles": {"unknown-card": True}},
    {"registered_tools": [{"name": "unapproved.tool", "version": 2}]},
    {"profile": "act"}, {"audience": "internal"},
    {"scopes": ["workspace.build"]}, {"unknown_config": {"ignored": True}},
    {"dials": {"max_cost_usd": -1}},
    {"system_prompt": "api_key=sk-" + "fake-secret-marker" * 4},
])
def test_t0518_compile_refusals_never_publish_a_checked_composition_or_input(change):
    draft = {**load_archetype("browser"), **change}
    report = validate_buildspec(json.dumps(draft), META,
                                load_deploy(ROOT / "examples/assist_minimal/deploy/dev.yaml"))
    assert not report.report.ok and report.report.composition is None
    assert report.spec_hash is None and report.spec_ref is None and report.registered is False
    assert report.mapping is None and report.report.validation is None
    assert report.report.refusals[0].rule == "compile"
    assert "fake-secret-marker" not in report.model_dump_json()


def test_t0518_full_spec_unknown_capability_config_keeps_the_real_refusal():
    spec, _ = to_agentspec(load_archetype("browser"), META)
    raw = spec.model_dump(mode="json")
    raw["capabilities"] = {"memory": {"unknown-config": True}}
    report = report_agentspec(AgentSpec.model_validate(raw),
                              load_deploy(ROOT / "examples/assist_minimal/deploy/dev.yaml"),
                              source_hash="sha256:" + "2" * 64)
    assert not report.report.ok and report.report.composition is None
    assert any(finding.rule == "capabilities" and finding.where == "capabilities.memory"
               for finding in report.report.validation.refusals)
