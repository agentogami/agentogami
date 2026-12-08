"""04.64: the installed opt-in must retain the exact native web-only child."""
import pytest

from agentogami.capabilities.catalog import CATALOG


@pytest.mark.postgres
@pytest.mark.parametrize("mode", ["chat", "work"])
def test_native_deep_search_opt_in_has_exact_web_surface(pg_schema, tmp_path, mode):
    assert "deep_search" in CATALOG, "deep search has no shipped opt-in capability"
    from agentogami.testing.deep_search_native import exercise_deep_search
    proof = exercise_deep_search(pg_schema, tmp_path, mode=mode)
    assert proof.child_tools == {"web_fetch", "web_search"}
    assert proof.parent_tools >= {"deep_search", "read_artifact", "search_artifact"}
    assert proof.child_operations == [] and proof.product_rows == 0
    assert proof.result["output"] == proof.expected_report, proof.result
    assert proof.census.mismatches() == []
    assert proof.census.invocations == {"deep_search": 1, "web_fetch": 1, "web_search": 1}
    assert proof.root_requests == len(proof.census.model.http_requests) == 5
    assert proof.released


@pytest.mark.postgres
def test_native_deep_search_shipped_capability_checker_executes_current_fixture(pg_schema, tmp_path):
    from agentogami.testing.conformance.capabilities import check_capability_conformance
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.db import isolated_schema
    from agentogami.testing.deep_search_native import deep_search_inputs
    client, inputs = deep_search_inputs()
    with isolated_schema(pg_schema.url) as schema:
        migrate(schema)
        with assembled(client, schema, _research=inputs) as made:
            evidence = check_capability_conformance(made, schema, "deep_search")
    assert evidence.capability_id == "deep_search" and evidence.requests == 5
    assert set(evidence.body_tools) == {"deep_search", "web_fetch", "web_search"}
    assert {"native replay", "web-only child", "sourced report", "shared budget"} <= set(evidence.checks)


def test_deep_search_catalog_configuration_is_disabled_without_child_pins():
    from agentogami.capabilities.deep_search.descriptor import DeepSearchConfig
    assert DeepSearchConfig().allowed_specs == ()
    from brain.kernel import brain_agentspec
    assert "deep_search" not in brain_agentspec().capabilities


@pytest.mark.postgres
def test_native_deep_search_recovery_honors_parent_cancel(pg_schema, tmp_path):
    from agentogami.testing.deep_search_native import exercise_deep_search
    proof = exercise_deep_search(pg_schema, tmp_path, mode="work", scenario="cancel")
    assert proof.status == "cancelled"
    assert proof.result["output"] == proof.expected_report
    assert proof.operation_status == "succeeded"
    assert [kind for kind, key in proof.probe.calls] == ["send", "lookup"]
    assert len(proof.probe.witnesses) == len(proof.probe.children) == 1
    assert len(proof.requests) == 4 and proof.census.mismatches() == []
    assert proof.released


@pytest.mark.postgres
@pytest.mark.parametrize("attack", ["brain.build_agent", "run_in_sandbox", "delegate", "read_artifact", "memory_write"])
def test_native_deep_search_forced_nonweb_calls_reach_no_effect(pg_schema, tmp_path, attack):
    import json
    from agentogami.testing.deep_search_native import exercise_deep_search
    proof = exercise_deep_search(pg_schema, tmp_path, scenario="attack:"+attack)
    assert proof.child_tools == {"web_fetch", "web_search"}
    assert proof.child_operations == [] and proof.product_rows == 0
    assert proof.result["output"] == proof.expected_report, proof.result
    child_requests = [json.loads(request.body) for request in proof.requests
                      if b"private parent question" not in request.body]
    assert all({tool["name"] for tool in body["tools"]} == {"web_fetch", "web_search", "final_result"}
               for body in child_requests)
    assert "Unknown tool name" in json.dumps(child_requests)
    assert proof.census.mismatches() == [] and proof.released


@pytest.mark.postgres
@pytest.mark.parametrize("scenario", ["malformed", "forged", "limit"])
def test_native_deep_search_withholds_invalid_or_unavailable_report(pg_schema, tmp_path, scenario):
    from agentogami.testing.deep_search_native import exercise_deep_search
    proof = exercise_deep_search(pg_schema, tmp_path, scenario=scenario)
    assert proof.result["output"] is None and proof.result["partial"] is None
    assert proof.result["status"] == ("limit_reached" if scenario == "limit" else "failed")
    if scenario == "limit":
        assert proof.result["limit_reason"] == "model_requests" and len(proof.requests) == 4
    else:
        assert proof.result["error"] == "Child did not return a valid sourced report."
        assert b"malformed child report" not in proof.requests[-1].body
        assert b"https://public.example/unobserved" not in proof.requests[-1].body
    assert proof.census.mismatches() == [] and proof.released


@pytest.mark.postgres
def test_native_deep_search_composes_with_delegation_and_rechecks_exact_authority(pg_schema, tmp_path):
    from agentogami.testing.deep_search_native import exercise_deep_search
    proof = exercise_deep_search(pg_schema, tmp_path, together=True, scenario="guards")
    assert proof.parent_tools >= {"delegate", "deep_search"}
    assert len(proof.census.run_ids) == 3
    assert proof.census.invocations == {"deep_search": 1, "delegate": 1, "web_fetch": 1, "web_search": 1}
    assert proof.attacks == proof.probe.children and len(proof.attacks) == 1, proof.failures
    assert proof.census.mismatches() == [] and proof.product_rows == 0 and proof.released


def test_deep_search_explicit_pin_is_valid_with_inert_delegation_entry():
    from dataclasses import replace
    from agentogami.contracts import AgentSpec
    from agentogami.hosts.requirements import profile_requirements
    from agentogami.kernel.compose import validate
    from agentogami.testing.deep_search_native import deep_search_inputs
    client, _ = deep_search_inputs()
    raw = client.spec.model_dump(mode="json")
    raw["capabilities"]["delegation"] = {}
    client = replace(client, spec=AgentSpec.model_validate(raw))
    result = validate(client.spec, client.deploy, catalog=CATALOG,
                      act_requirements=profile_requirements(client.spec.profile))
    assert result.ok, result.as_report()


@pytest.mark.postgres
def test_deep_search_disabled_catalog_entry_certifies_real_positive_host(pg_schema, monkeypatch):
    from dataclasses import replace
    from pathlib import Path
    from agentogami.contracts import AgentSpec
    from agentogami.hosts.client import load_client
    from agentogami.testing.catalog import check_catalog_conformance
    from agentogami.testing.conformance import composition
    from agentogami.testing.db import isolated_schema
    client = load_client(Path(__file__).resolve().parents[2] / "examples" / "assist_minimal", "dev")
    raw = client.spec.model_dump(mode="json")
    raw.update(profile="act", tools={"modules": []}, capabilities={"deep_search": {}, "web": {}})
    client = replace(client, spec=AgentSpec.model_validate(raw))
    monkeypatch.setattr(composition, "CATALOG", {name: CATALOG[name] for name in ("deep_search", "web")})
    with isolated_schema(pg_schema.url) as schema:
        composition.migrate(schema)
        with composition.assembled(client, schema) as made:
            assert "deep_search" not in {tool.name for tool in made.bindings}
        evidence = check_catalog_conformance(client, schema)
    assert [item.capability_id for item in evidence] == ["deep_search", "web"]
    assert evidence[0].requests == 5 and evidence[0].body_tools == ("deep_search", "web_fetch", "web_search")


@pytest.mark.postgres
def test_deep_search_native_lost_reply_checker_binds_exact_fixture(pg_schema):
    from dataclasses import replace
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.db import isolated_schema
    from agentogami.testing.deep_search_native import deep_search_inputs
    from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
    client, inputs = deep_search_inputs()
    with isolated_schema(pg_schema.url) as schema:
        migrate(schema)
        with assembled(client, schema, _research=inputs) as made:
            [fixture] = [item for item in registered_fixtures(made) if item.spec.name == "deep_search"]
            forged = replace(fixture)
            with pytest.raises(AssertionError):
                lost_response(made, schema, forged, cancel=True)
            proof = lost_response(made, schema, fixture, cancel=True)
    assert checked_evidence(proof) and proof.result_status == "cancelled"
    assert proof.effects == 1 and proof.calls == ("send", "lookup") and proof.status == "succeeded"
    assert not checked_evidence(replace(proof, effects=2))


@pytest.mark.postgres
def test_deep_search_native_assembly_refuses_declared_nonweb_authority(pg_schema):
    from dataclasses import replace
    from agentogami.contracts import AgentSpec, SpecRejected
    from agentogami.hosts.delegation import ResearchChildren
    from agentogami.kernel.compose.load import spec_hash
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.db import isolated_schema
    from agentogami.testing.deep_search_native import deep_search_inputs
    client, inputs = deep_search_inputs()
    [ref] = inputs.specs
    raw = inputs.specs[ref].model_dump(mode="json")
    raw["tools"]["modules"] = list(client.spec.tools.modules)
    child = AgentSpec.model_validate(raw)
    changed = ref.model_copy(update={"spec_hash": spec_hash(child)})
    parent = client.spec.model_dump(mode="json")
    parent["capabilities"]["deep_search"]["allowed_specs"] = [changed.model_dump(mode="json")]
    client = replace(client, spec=AgentSpec.model_validate(parent))
    inputs = ResearchChildren(specs={changed: child}, blocked_keys={changed: ()}, inherited_denies=())
    with isolated_schema(pg_schema.url) as schema:
        migrate(schema)
        with pytest.raises(SpecRejected, match="only assembled web READ tools"):
            with assembled(client, schema, _research=inputs):
                pytest.fail("unsafe native child was published")
