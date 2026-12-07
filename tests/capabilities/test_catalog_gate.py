"""T04.08: the core Postgres gate uses the shipped capability checker."""

from __future__ import annotations

from dataclasses import replace
from importlib import import_module, util

import pytest

from agentogami.contracts import AgentSpec
from agentogami.hosts.client import load_client
from agentogami.testing.conformance import composition
from agentogami.testing.db import isolated_schema
from agentogami.testing.fakes.capability_catalog import CATALOG as FAKE_CATALOG
from agentogami.testing.reference.harness import CLIENT_ROOT

pytestmark = pytest.mark.postgres


def _catalog_kit():
    assert util.find_spec("agentogami.testing.catalog") is not None, "missing executable catalog gate"
    return import_module("agentogami.testing.catalog")


def _client(capabilities):
    client = load_client(CLIENT_ROOT, "dev")
    raw = client.spec.model_dump(mode="json")
    raw.update(profile="act", tools={"modules": []}, capabilities=capabilities)
    if "exec" in capabilities or "quality" in capabilities:
        # Reviewed EXECUTE and quality authoring fixtures require an internal audience.
        raw["audience"] = "internal"
    if "exec" in capabilities:
        # The exec capability's skill proposal is a governed write: it names its reviewer role.
        raw["policy"]["approvals"]["propose_skill"] = {"reviewers": {"role": "supervisor"}}
    if "quality" in capabilities:
        # The set and fixture publications have no card (the client's build approval authorizes them).
        raw["policy"]["approvals"].update({name: {"reviewers": {"role": "supervisor"}}
            for name in ("transition_quality_case", "publish_quality_change", "eval_run", "run_agent_test")})
    if "woocommerce" in capabilities:
        raw["policy"]["approvals"]["update_order_status"] = {"reviewers": {"role": "supervisor", "not_requester": True}}
    if "email" in capabilities:
        # An email is a connector write: the policy's one connector.write rule reviews each one
        raw["policy"]["approvals"]["connector.write"] = {"reviewers": {"role": "supervisor", "not_requester": True}}
    if "trg" in capabilities:
        # Same explicit offline reviewer as schedules.fixture_client; retain
        # any configured restrictions instead of granting runtime authority.
        raw["policy"]["approvals"] = {
            "create_schedule": {"reviewers": {"role": "supervisor", "not_requester": True}},
            **raw["policy"].get("approvals", {}),
        }
    if "handoff" in capabilities:
        # RF-53: the hand-off card's reviewer, never the requester (the brain's designed policy).
        raw["policy"]["approvals"]["hand_off_to_person"] = {"reviewers": {"role": "supervisor", "not_requester": True}}
    if "memory" in capabilities:
        # READ rigs admit u1/orders.read. The real volatile memory index also
        # requires that actor's current membership, even when memory is hidden.
        from agentogami.testing.reference.act import act_client
        client = replace(client, deploy=client.deploy.model_copy(update={
            "identity": act_client(client, revoked="requester").deploy.identity}))
    if "tasks" in capabilities:
        # Reuse the reviewed Tasks fixture's finite principal-period allowance.
        from agentogami.testing.tasks import fixture_client
        client = replace(client, deploy=client.deploy.model_copy(update={
            "budget": fixture_client().deploy.budget}))
    if "retrieval" in capabilities:
        deploy = client.deploy.model_dump(mode="json")
        index = capabilities["retrieval"]["index"]
        deploy["capabilities"] = {"retrieval": {"indexes": {index: {
            "scheme": "https", "host": "retrieval.test", "credential": {"secret": "retrieval-fixture-key"},
        }}}}
        client = replace(client, deploy=type(client.deploy).model_validate(deploy))
    if "knowledge" in capabilities:
        # 05.38: the governed embedding role the ingest tools need, on a synthetic route (no provider is reached).
        deploy = client.deploy.model_dump(mode="json")
        deploy["providers"]["embedding-test"] = {"wire": "openai", "base_url": "https://embedding.test/v1",
            "api_key": {"secret": "embedding/test-key"}, "models": {"embed-test": {
                "window": 8192, "max_output": 1, "embedding_dimensions_supported": False,
                "prices": {"currency": "USD", "input": 2_000_000, "output": 0, "cache_read": 0, "cache_write": 0},
                "price_source": "synthetic embedding fixture", "price_date": "2026-10-14"}}}
        client = replace(client, deploy=type(client.deploy).model_validate(deploy))
        raw["models"]["embedding"] = {"model": "embedding-test:embed-test", "max_output_tokens": 1}
    return replace(client, spec=AgentSpec.model_validate(raw))


@pytest.fixture(scope="module")
def catalog_schema(pg_schema):
    with isolated_schema(pg_schema.url) as schema:
        composition.migrate(schema)
        yield schema


def test_catalog_capability_gate(catalog_schema, monkeypatch):
    from agentogami.hosts.memory import MemoryHost
    from agentogami.kernel.policy.authority import CurrentIdentity
    from agentogami.testing.reference.harness import READ_SCOPES

    indexed, original_index = {}, MemoryHost.index

    async def observed_index(host, identity, messages):
        rendered = await original_index(host, identity, messages)
        if identity.principal.scopes == READ_SCOPES:
            current = await host._member(identity.principal)
            assert type(current) is CurrentIdentity and current.principal == identity.principal
            assert current.principal.scopes == READ_SCOPES and current.roles == frozenset()
            assert rendered is None, "read-only fixture must receive no memory context"
            indexed[identity.run_id] = current
        return rendered

    monkeypatch.setattr(MemoryHost, "index", observed_index)
    client = _client({"code_sandbox": {}, "deep_search": {}, "delegation": {}, "exec": {"timeout_s": 5.0},
                 "knowledge": {}, "memory": {"agent_notes": True},
                 "quality": {"idempotency_window_s": 600.0}, "retrieval": {"index": "manuals"},
                 "tasks": {"idempotency_window_s": 600.0, "max_active_tasks_per_principal": 2,
                           "max_task_runs_per_deployment": 3},
                 "trg": {"idempotency_window_s": 600.0}, "handoff": {},
                 "ver": {"idempotency_window_s": 600.0}, "web": {},
                 "woocommerce": {"idempotency_window_s": 60.0},
                 "email": {"account": "conformance_mail", "allowed_recipients": ["@client.example"]}})
    assert client.spec.audience == "internal"
    [requester] = [token for token in client.deploy.identity.tokens if token.user == "u1"]
    assert frozenset(requester.scopes) == READ_SCOPES == frozenset({"orders.read"})
    evidence = _catalog_kit().check_catalog_conformance(client, catalog_schema)
    assert tuple(item.capability_id for item in evidence) == (
        "code_sandbox", "deep_search", "delegation", "email", "exec", "handoff", "knowledge", "memory", "quality", "retrieval",
        "tasks", "trg", "ver", "web", "woocommerce")
    by_id = {item.capability_id: item for item in evidence}
    sandbox = by_id["code_sandbox"]   # S1 / proved on its own operator client (never beside exec)
    assert sandbox.requests == 4 and sandbox.run_id
    assert sandbox.body_tools == ("read_file", "terminal", "write_file")
    assert {"census", "trusted binding", "no approval", "conversation folder", "chat drops execute",
            "control isolation"} <= set(sandbox.checks)
    search = by_id["deep_search"]
    assert search.requests == 5 and search.run_id
    assert search.body_tools == ("deep_search", "web_fetch", "web_search")
    assert {"native replay", "web-only child", "sourced report", "shared budget"} <= set(search.checks)
    delegation, execution, memory, retrieval, tasks, triggers, verification, web = (
        by_id[name] for name in ("delegation", "exec", "memory", "retrieval", "tasks", "trg", "ver", "web"))
    knowledge = by_id["knowledge"]
    assert knowledge.requests == 3 and knowledge.run_id
    assert knowledge.body_tools == ("ingest_document", "ingest_pages", "propose_pages", "remove_source")
    assert {"native callback", "client selection", "lost response", "control isolation"} <= set(knowledge.checks)
    assert delegation.requests == 4 and delegation.run_id
    assert delegation.body_tools == ("delegate",)
    assert {"census", "budget roll-up", "default disabled", "direct guards"} <= set(delegation.checks)
    assert execution.requests > 0 and execution.run_id
    assert execution.body_tools == ("run_in_sandbox", "run_code")
    assert {"census", "task ownership", "control isolation", "offline backend", "owned RPC"} <= set(execution.checks)
    assert memory.requests > 0 and memory.run_id
    assert set(memory.body_tools) == {"memory_write", "memory_read", "memory_search", "memory_edit"}
    assert {"census", "tenant isolation", "durable approval", "native replay", "control isolation"} <= set(memory.checks)
    quality = by_id["quality"]
    assert quality.requests == 28 and quality.run_id
    assert set(quality.body_tools) == {"stage_quality_set", "approve_quality_set", "stage_quality_fixture",
        "approve_quality_fixture", "publish_quality_change", "propose_cases", "transition_quality_case"}
    assert {"census", "native callback", "human publication", "lost response", "control isolation"} <= set(quality.checks)
    assert retrieval.requests == 8 and retrieval.run_id
    assert retrieval.body_tools == ("fetch_passage", "search_knowledge")
    assert "tenant isolation" in retrieval.checks and "spill" not in retrieval.checks
    assert tasks.requests > 0 and tasks.run_id
    assert set(tasks.body_tools) == {"create_task", "attach_task", "read_task", "list_tasks", "revise_task",
        "todo_write", "set_task_state", "ws_write", "ws_read", "ws_list", "ws_edit", "ws_grep", "ws_glob", "set_auto_resume"}
    assert {"census", "scoped persisted rows", "control isolation"} <= set(tasks.checks)
    assert triggers.requests > 0 and triggers.run_id
    assert triggers.body_tools == ("create_schedule", "list_schedules", "pause_schedule", "cancel_schedule")
    assert {"census", "scoped persisted rows", "control isolation"} <= set(triggers.checks)
    assert verification.requests > 0 and verification.run_id
    assert verification.body_tools == ("verify_task",)
    assert {"native callback", "lost response", "control isolation", "census"} <= set(verification.checks)
    assert web.requests == 3 and web.run_id
    assert web.body_tools == ("web_fetch", "web_search")
    assert {"untrusted content", "control isolation", "audit before result", "citation before result"} <= set(web.checks)
    assert {retrieval.run_id, web.run_id} <= set(indexed), "READ runs lack real current-membership evidence"
    handoff = by_id["handoff"]
    assert handoff.run_id and handoff.body_tools == ("hand_off_to_person",), handoff
    woo = by_id["woocommerce"]
    assert woo.requests > 0 and woo.run_id
    assert set(woo.body_tools) == {"search_products", "my_orders", "get_order", "get_customer", "update_order_status"}
    assert {"census", "sealed custody", "verified customer", "native callback", "lost response", "GET-only recovery"} <= set(woo.checks)
    email = by_id["email"]   # One approved send whose answer is lost: unknown, never sent again
    assert email.requests > 0 and email.run_id and email.body_tools == ("send_email",)
    assert {"sealed custody", "card per call", "lost response", "never sent again", "no secret in records"} <= set(email.checks)


def test_catalog_gate_runs_each_explicit_capability(catalog_schema, monkeypatch):
    # Structural catalog coverage uses the existing approval-required READ probes;
    # synthetic WRITE callbacks have no real lost-response fixture to certify.
    catalog = {name: FAKE_CATALOG[name] for name in ("conformance-read-alpha", "conformance-read-beta")}
    monkeypatch.setattr(composition, "CATALOG", catalog)
    client = _client({"conformance-read-alpha": {}, "conformance-read-beta": {}})
    assert client.spec.audience == "customer", "READ fixtures must retain the customer default"
    evidence = _catalog_kit().check_catalog_conformance(client, catalog_schema)
    assert tuple(item.capability_id for item in evidence) == ("conformance-read-alpha", "conformance-read-beta")
    assert all(item.requests == 8 and len(item.body_tools) == 3 and item.run_id for item in evidence)


def test_catalog_delegation_proof_keeps_defaults_disabled_and_uses_native_child(catalog_schema):
    # Keep this proof reachable when another native catalog fixture needs repair.
    from agentogami.testing.conformance.delegation import check_delegation_conformance

    with composition.assembled(_client({}), catalog_schema) as made:
        evidence = check_delegation_conformance(made, catalog_schema, _client({"delegation": {}}))
    assert evidence.capability_id == "delegation" and evidence.requests == 4 and evidence.run_id
    assert evidence.body_tools == ("delegate",)
    assert {"census", "budget roll-up", "default disabled", "direct guards"} <= set(evidence.checks)


def test_catalog_quality_executes_real_authoring_callbacks_and_control_census(catalog_schema, monkeypatch):
    from agentogami.capabilities.catalog import CATALOG
    monkeypatch.setattr(composition, "CATALOG", {"quality": CATALOG["quality"]})
    [evidence] = _catalog_kit().check_catalog_conformance(
        _client({"quality": {"idempotency_window_s": 600.0}}), catalog_schema)
    # Three draft/generation journeys use two model turns each. Each publication
    # journey also stages a draft before human approval, and the case transition
    # first publishes a case set to have a version to quarantine. The census
    # asserts every counted request against its admission; 28 is the observed total (option T added publish_quality_change).
    assert evidence.capability_id == "quality" and evidence.requests == 28 and evidence.run_id, evidence.requests
    assert evidence.body_tools == ("approve_quality_fixture", "approve_quality_set", "propose_cases",
        "publish_quality_change", "stage_quality_fixture", "stage_quality_set", "transition_quality_case")
    assert {"census", "native callback", "human publication", "lost response", "control isolation"} <= set(evidence.checks)


def test_catalog_quality_rejects_a_different_executable_fixture_before_running(catalog_schema, monkeypatch):
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.testing.fakes.capability_conformance import FIXTURES
    monkeypatch.setattr(composition, "CATALOG", {"quality": CATALOG["quality"]})
    monkeypatch.setitem(FIXTURES, "quality", (object(), {}))
    with pytest.raises(AssertionError, match="executable fixture belongs to another descriptor"):
        _catalog_kit().check_catalog_conformance(_client({"quality": {"idempotency_window_s": 600.0}}), catalog_schema)


def test_catalog_fixture_hooks_survive_worker_isolation_without_ambient_authority(catalog_schema, monkeypatch):
    from contextvars import ContextVar
    from agentogami.testing.fakes.capability_conformance import DIRECT_WRITE

    ambient = ContextVar("catalog_unrelated_parent_authority", default=None)
    observed = []

    async def observe(action):
        observed.append(ambient.get())

    monkeypatch.setattr(composition, "CATALOG", {
        "conformance-read-alpha": FAKE_CATALOG["conformance-read-alpha"],
    })
    parent_token = ambient.set("parent-only")
    fixture_token = DIRECT_WRITE.set(observe)
    try:
        [evidence] = _catalog_kit().check_catalog_conformance(
            _client({"conformance-read-alpha": {}}), catalog_schema,
        )
        assert evidence.body_tools == ("read_alpha.external", "read_alpha.large", "read_artifact")
        assert observed == [None, None]
        assert ambient.get() == "parent-only" and DIRECT_WRITE.get() is observe
    finally:
        DIRECT_WRITE.reset(fixture_token)
        ambient.reset(parent_token)


@pytest.mark.parametrize("catalog,enabled", [
    ({"new-entry": "unimported.service:descriptor"}, {}),
    ({}, {"conformance-alpha": {}}),
], ids=["uncovered-entry", "unexpected-entry"])
def test_catalog_gate_refuses_partial_client_coverage(monkeypatch, catalog, enabled):
    monkeypatch.setattr(composition, "CATALOG", catalog)
    with pytest.raises(AssertionError, match="catalog coverage requires explicit client configuration"):
        _catalog_kit().check_catalog_conformance(_client(enabled), None)


def test_catalog_gate_refuses_entry_without_executable_evidence(monkeypatch):
    monkeypatch.setattr(composition, "CATALOG", {"fake-alpha": FAKE_CATALOG["fake-alpha"]})
    with pytest.raises(AssertionError, match="fake-alpha: missing required executable conformance fixture"):
        _catalog_kit().check_catalog_conformance(_client({"fake-alpha": {}}), None)


def test_web_catalog_fixture_refuses_a_replacement_descriptor(catalog_schema, monkeypatch):
    from agentogami.capabilities.web import descriptor as web
    monkeypatch.setattr(composition, "CATALOG", {"web": "agentogami.capabilities.web.descriptor:descriptor"})
    from agentogami.testing.fakes.capability_conformance import FIXTURES
    original = FIXTURES["web"][0]
    monkeypatch.setattr(web, "descriptor", web.WebDescriptor())
    assert web.descriptor is not original
    with pytest.raises(AssertionError, match="executable fixture belongs to another descriptor"):
        _catalog_kit().check_catalog_conformance(_client({"web": {}}), catalog_schema)


def test_schedule_catalog_fixture_refuses_a_replacement_descriptor(catalog_schema, monkeypatch):
    from agentogami.capabilities.trg import descriptor as triggers
    from agentogami.testing.fakes.capability_conformance import FIXTURES

    monkeypatch.setattr(composition, "CATALOG", {"trg": "agentogami.capabilities.trg.descriptor:descriptor"})
    original = FIXTURES["trg"][0]
    monkeypatch.setattr(triggers, "descriptor", triggers.TriggersDescriptor())
    assert triggers.descriptor is not original
    with pytest.raises(AssertionError, match="executable fixture belongs to another descriptor"):
        _catalog_kit().check_catalog_conformance(
            _client({"trg": {"idempotency_window_s": 600.0}}), catalog_schema)
