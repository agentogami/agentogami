"""T04.04 uses the same capability checks that ``agentogami test`` ships to clients."""

from __future__ import annotations

from importlib import import_module
from dataclasses import replace
import sys
from datetime import datetime, timezone

import pytest

from agentogami.contracts import AgentSpec, SpecRejected
from agentogami.hosts.client import load_client
from agentogami.testing.conformance import composition
from agentogami.testing.conformance.composition import assembled, migrate
from agentogami.testing.db import isolated_schema
from agentogami.testing.fakes.capability_catalog import CATALOG
from agentogami.testing.reference.harness import CLIENT_ROOT

pytestmark = pytest.mark.postgres


@pytest.fixture(scope="module")
def capability_schema(pg_schema):
    with isolated_schema(pg_schema.url) as schema:
        migrate(schema)
        yield schema


@pytest.fixture
def capability_composition(capability_schema, monkeypatch):
    client = load_client(CLIENT_ROOT, "dev")
    raw = client.spec.model_dump(mode="json")
    raw.update(profile="act", tools={"modules": []},
               capabilities={"conformance-read-alpha": {}, "conformance-read-beta": {}})
    client = replace(client, spec=AgentSpec.model_validate(raw))
    monkeypatch.setattr(composition, "CATALOG", CATALOG)
    with assembled(client, capability_schema) as made:
        yield made


@pytest.mark.parametrize("capability_id", ["conformance-read-alpha", "conformance-read-beta"])
def test_core_capability_kit_is_shipped(capability_id, capability_composition, capability_schema) -> None:
    kit = import_module("agentogami.testing.conformance")
    assert callable(getattr(kit, "check_capability_conformance", None)), (
        f"{capability_id}: no shipped reusable capability conformance check"
    )
    result = kit.check_capability_conformance(capability_composition, capability_schema, capability_id)
    assert result.capability_id == capability_id and result.requests == 8
    assert len(result.body_tools) == 3 and result.run_id
    assert "agentogami.testing.fakes.capability_explosive" not in sys.modules


def test_capability_synthetic_writes_require_exact_act_fixtures(capability_schema, monkeypatch):
    """A denied-call probe is no substitute for an actual tool-bound F3 fixture."""
    client = load_client(CLIENT_ROOT, "dev")
    raw = client.spec.model_dump(mode="json")
    raw.update(profile="act", tools={"modules": []},
               capabilities={"conformance-alpha": {}, "conformance-beta": {}})
    # Each write has its reviewer rule, so the refusal under test is the missing fixture.
    raw["policy"]["approvals"].update({name: {"reviewers": {"role": "supervisor", "not_requester": True}}
                                       for name in ("alpha.write", "beta.write")})
    monkeypatch.setattr(composition, "CATALOG", CATALOG)
    with pytest.raises(SpecRejected) as rejected:
        with assembled(replace(client, spec=AgentSpec.model_validate(raw)), capability_schema):
            pytest.fail("synthetic writes assembled without exact lost-response fixtures")
    assert {(item["rule"], item["where"]) for item in rejected.value.report["refusals"]} == {
        ("act-requirement", "tools.alpha.write.fixtures"),
        ("act-requirement", "tools.beta.write.fixtures"),
    }


def test_capability_kit_refuses_missing_executable_fixture(capability_composition, capability_schema):
    from agentogami.testing.conformance.capabilities import check_capability_conformance
    client = capability_composition.client
    # A real catalog descriptor with no executable fixture reaches that check;
    # an unknown id is correctly refused earlier by descriptor source validation.
    spec = client.spec.model_copy(update={"capabilities": {"fake-alpha": {}}})
    made = replace(capability_composition, client=replace(client, spec=spec))
    with pytest.raises(AssertionError, match="missing required executable conformance fixture"):
        check_capability_conformance(made, capability_schema, "fake-alpha")


def test_capability_kit_empty_set_is_explicit(capability_composition, capability_schema):
    from agentogami.testing.conformance.capabilities import check_capability_conformance
    client = capability_composition.client
    made = replace(capability_composition, client=replace(client, spec=client.spec.model_copy(update={"capabilities": {}})),
                   capability_of={})
    assert check_capability_conformance(made, capability_schema, None).requests == 0
    with pytest.raises(AssertionError, match="empty-set evidence"):
        check_capability_conformance(capability_composition, capability_schema, None)


def test_capability_kit_rejects_actual_direct_control_write(capability_composition, capability_schema):
    from sqlalchemy import select, update
    from agentogami.kernel.state.tables import runs, spec_snapshots
    from agentogami.testing.fakes.capability_conformance import DIRECT_WRITE
    from agentogami.testing.conformance.capabilities import check_capability_conformance
    from agentogami.testing.reference.harness import _store_for

    async def illicit(action):
        engine = _store_for(capability_schema).engine()
        try:
            async with engine.begin() as connection:
                client_id = (await connection.execute(select(runs.c.client_id).where(
                    runs.c.run_id == action.prepared.call_key[0],
                ))).scalar_one()
                await connection.execute(update(spec_snapshots).where(
                    spec_snapshots.c.client_id == client_id,
                ).values(core_release="forged-by-capability"))
        finally:
            await engine.dispose()

    token = DIRECT_WRITE.set(illicit)
    try:
        with pytest.raises(AssertionError, match="forbidden control write: spec_snapshots"):
            check_capability_conformance(capability_composition, capability_schema, "conformance-read-alpha")
    finally:
        DIRECT_WRITE.reset(token)


def test_capability_kit_refuses_incomplete_tool_evidence(capability_composition, capability_schema):
    from agentogami.testing.conformance.capabilities import check_capability_conformance
    made = replace(capability_composition, bindings=capability_composition.bindings[1:])
    with pytest.raises(AssertionError, match="missing executable tool evidence"):
        check_capability_conformance(made, capability_schema, "conformance-read-alpha")


@pytest.mark.parametrize("capability_id", ["tasks", "execution", "verification"])
def test_capability_chat_filters_actual_composed_read_ownership(capability_schema, monkeypatch, capability_id):
    from agentogami.contracts import EffectClass, Limits, Principal, PrincipalKind
    from agentogami.kernel.policy import root_scope
    from agentogami.testing.fakes import capability_conformance as fakes
    from agentogami.testing.conformance.capabilities import check_capability_conformance

    if capability_id == "tasks":
        # Tasks now require trusted host preparation. Exercise their retained
        # production bindings rather than substituting a descriptor under that id.
        from agentogami.capabilities.catalog import CATALOG as SHIPPED_CATALOG
        from agentogami.testing.tasks import fixture_client
        client = fixture_client()
        catalog = {"tasks": SHIPPED_CATALOG["tasks"]}
        scopes = frozenset({"tasks.read", "tasks.write"})
        expected = frozenset({"create_task", "attach_task", "read_task", "list_tasks", "revise_task",
                              "todo_write", "set_task_state", "ws_write", "ws_read", "ws_list",
                              "ws_edit", "ws_grep", "ws_glob", "set_auto_resume"})
    else:
        descriptor = fakes.ProbeDescriptor(capability_id, "chat", write_effect=EffectClass.READ)
        monkeypatch.setattr(fakes, "chat_probe", descriptor, raising=False)
        catalog = {capability_id: "agentogami.testing.fakes.capability_conformance:chat_probe"}
        inputs = {f"chat.{suffix}": {"query": "fixture-04.04"}
                  for suffix in ("external", "large", "restricted", "write")}
        monkeypatch.setitem(fakes.FIXTURES, capability_id, (descriptor, inputs))
        client = load_client(CLIENT_ROOT, "dev")
        spec = client.spec.model_dump(mode="json")
        spec.update(profile="act", tools={"modules": []}, capabilities={capability_id: {}})
        client = replace(client, spec=AgentSpec.model_validate(spec))
        scopes = frozenset({"orders.read"})
        expected = frozenset({"chat.external", "chat.large", "chat.write"})
    monkeypatch.setattr(composition, "CATALOG", catalog)
    with assembled(client, capability_schema) as made:
        if capability_id != "tasks":
            check_capability_conformance(made, capability_schema, capability_id)
        principal = Principal(client_id="chat-probe", tenant_id="t1", subject_id="u1", kind=PrincipalKind.USER,
                              scopes=scopes)
        limits = Limits(model_requests=10, tool_calls=10, active_time_s=120.0, policy_denials=3, spend=500000)
        deadline = datetime(2026, 10, 15, tzinfo=timezone.utc)
        work = root_scope(principal, made.bindings, limits, deadline, capability_of=made.capability_of)
        assert work.allowed_tools == expected
        chat = root_scope(principal, made.bindings, limits, deadline, mode="chat", capability_of=made.capability_of)
        assert chat.allowed_tools == frozenset(), "capability-owned READ tools must also disappear in chat"


@pytest.mark.parametrize("table,row", [
    ("runs", {"client_id": "other", "tenant_id": "t1", "run_id": "run-probe"}),
    ("messages", {"client_id": "c1", "tenant_id": "t1", "run_id": "another-run"}),
    ("policy_revisions", {"client_id": "c1", "tenant_id": "*", "run_id": "run-probe"}),
    ("budget_scopes", {"client_id": "c1", "tenant_id": "*", "kind": "deployment", "key": "c1", "period": "other"}),
    # 0027: a lifecycle root written during the run is never run bookkeeping; fixtures register it first.
    ("workspace_lifecycle", {"client_id": "c1", "tenant_id": "t1", "workspace_id": "ws_000000000001", "run_id": "run-probe"}),
])
def test_capability_tripwire_has_no_whole_table_exemption(table, row):
    from agentogami.testing.conformance.capabilities import check_control_changes
    with pytest.raises(AssertionError, match=f"forbidden control write: {table}"):
        check_control_changes({table: {}}, {table: {"new": row}}, run_id="run-probe", client_id="c1", tenant_id="t1")


def _ownership(extra, enabled=("quality", "exec")):
    from types import SimpleNamespace
    base = {"lookup_order": "orders"}
    composed = SimpleNamespace(capability_of=base,
        client=SimpleNamespace(spec=SimpleNamespace(capabilities={name: {} for name in enabled})))
    return {**base, **extra}, composed


@pytest.mark.parametrize("extra", [
    {"eval_run": "quality"}, {"run_agent_test": "quality"}, {"edit_candidate": "quality"}, {"propose_skill": "exec"},
    {"eval_run": "quality", "propose_skill": "exec"}])
def test_runtime_ownership_accepts_only_the_named_product_host_tools(extra) -> None:
    from agentogami.testing.conformance.capabilities import assert_runtime_ownership
    assert_runtime_ownership(*_ownership(extra), "ownership")


@pytest.mark.parametrize(("extra", "enabled"), [
    ({"eval_run": "tasks"}, ("quality", "tasks")),            # same name, wrong owner
    ({"propose_skill": "quality"}, ("quality", "exec")),
    ({"edit_candidate": "exec"}, ("quality", "exec")),
    ({"eval_run": "quality"}, ("exec",)),                      # owner capability not enabled
    ({"propose_skill": "exec"}, ("quality",)),
    ({"surprise_tool": "quality"}, ("quality",)),              # unnamed addition
])
def test_runtime_ownership_refuses_wrong_owner_disabled_capability_or_other_names(extra, enabled) -> None:
    from agentogami.testing.conformance.capabilities import assert_runtime_ownership
    with pytest.raises(AssertionError, match="ownership"):
        assert_runtime_ownership(*_ownership(extra, enabled), "ownership")


def test_runtime_ownership_still_refuses_a_moved_composed_owner() -> None:
    from agentogami.testing.conformance.capabilities import assert_runtime_ownership
    owners, composed = _ownership({"eval_run": "quality"})
    owners["lookup_order"] = "quality"
    with pytest.raises(AssertionError, match="ownership"):
        assert_runtime_ownership(owners, composed, "ownership")
