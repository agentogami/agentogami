"""W11c (amending 's dev-only limit; design 10.4 delegation, 9.4 child budgets; brain-growth 4.3): an agent
the brain designs hands separable sub-tasks to its helpers.

The designed spec lists only helpers (name, description, instructions) and `limits.max_depth: 1`. Each helper's child spec is
derived from the parent the host serves (`hosts/designed_delegation.py`) and pinned exactly, so every delivery door that
serves the parent's `agent.yaml` (Go live, the appliance, the exported code: all `open_kernel`) carries its children.

Attacks asserted here (ratchet): depth 2, a pinned or hand-limited helper, a helper with its own tools, a helper without
instructions and a parent without helpers are refused in plain words; a child spec is a depth-0 leaf with the parent's
policy and no capability the parent's children must never get; a model naming a child outside the pins is refused; a
child never exceeds its slice and the parent keeps its reserve; a child's failure comes back to the parent as a typed
result, not retried.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from agentogami.capabilities.catalog import CATALOG
from agentogami.contracts import AgentSpec, Principal, PrincipalKind, Scope, SpecRef, SpecRejected
from agentogami.hosts import designed_delegation as designed
from agentogami.hosts.client import load_client
from agentogami.hosts.delegation import _ResearchPlan
from agentogami.hosts.requirements import profile_requirements
from agentogami.kernel.compose import DeploySpec, validate
from agentogami.kernel.compose.load import spec_hash
from agentogami.testing.reference.harness import CLIENT_ROOT

HELPER = {"name": "order-checker", "description": "Checks one order and says its status.",
          "system_prompt": "Look up the order you are given with lookup_order and report its status."}
CLIENT = "w11c-client"


def _client(*, env="prod", depth=1, helpers=(HELPER,), extra=None, deploy_depth=1, web=False):
    client = load_client(CLIENT_ROOT, "dev")
    raw = client.spec.model_dump(mode="json")
    raw["limits"]["max_depth"] = depth
    raw["budget"] = {**raw["budget"], "per_deployment_day": 5.0}
    raw["capabilities"] = {"delegation": {"helpers": [dict(helper) for helper in helpers], **(extra or {})},
                           **({"web": {}} if web else {})}
    deployment = client.deploy.model_dump(mode="json")
    deployment["environment"] = env
    deployment["capabilities"] = {"delegation": {"max_depth": deploy_depth}}
    deployment["identity"] = {"tokens": [{"token": {"secret": "offline-w11c-user"}, "account": "t1", "user": "u1",
                                          "kind": "user", "scopes": ["orders.read"], "roles": []}]}
    return replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deployment))


def _report(client):
    return validate(client.spec, client.deploy, catalog=CATALOG, act_requirements=profile_requirements(client.spec.profile))


# --- validation: depth 1 with helpers validates in prod; anything else is refused in plain words -------------------------

@pytest.mark.parametrize("env", ["dev", "test", "prod"])
def test_a_designed_agent_with_one_level_of_helpers_validates_in_every_environment(env):
    report = _report(_client(env=env))
    assert report.ok, [(item.rule, item.where, item.message) for item in report.refusals]


def _refusals(client):
    return {(item.rule, item.where): item.message for item in _report(client).refusals}


def test_helpers_of_helpers_are_refused():
    found = _refusals(_client(depth=2, deploy_depth=2))
    assert found[("designed-helpers", "limits.max_depth")] == (
        "helpers go exactly one level deep (a helper never has helpers of its own), and the agent says 2")


def test_helpers_with_no_depth_are_refused():
    found = _refusals(_client(depth=0))
    assert "helpers go exactly one level deep" in found[("designed-helpers", "limits.max_depth")]


def test_the_deployments_ceiling_still_binds_a_designed_agent():
    found = _refusals(_client(deploy_depth=0))
    assert found[("delegation-depth", "limits.max_depth")] == "delegation depth exceeds trusted deployment max_depth"


def test_hand_pinned_or_hand_limited_helpers_are_refused():
    ref = SpecRef(client_id=CLIENT, name="other", version="1", spec_hash="0" * 64)
    for extra in ({"allowed_specs": [ref.model_dump(mode="json")], "max_concurrent": 1,
                   "sublimit": {"model_requests": 1, "tool_calls": 1, "active_time_s": 1.0, "policy_denials": 1, "spend": 1}},
                  {"timeout_s": 5.0}):
        found = _refusals(_client(extra=extra))
        assert found[("designed-helpers", "capabilities.delegation")] == (
            "a designed agent's helpers are pinned and limited by the platform, never by hand")


def test_a_helper_with_its_own_tools_or_without_instructions_or_a_bad_name_is_refused():
    found = _refusals(_client(helpers=({**HELPER, "tools": ["lookup_order"]},
                                       {"name": "empty", "description": "", "system_prompt": ""},
                                       {**HELPER, "name": "bad name"})))
    assert "names its own tools" in found[("designed-helpers", "capabilities.delegation.helpers.0.tools")]
    assert "needs what it is for" in found[("designed-helpers", "capabilities.delegation.helpers.1")]
    assert "may hold only letters" in found[("designed-helpers", "capabilities.delegation.helpers.2.name")]


def test_delegation_at_its_disabled_defaults_is_not_a_designed_parent():
    """Batch-3 full suite (ratchet): the catalog's delegation fixture (no helpers, depth 0) delegates nothing, so the
    designed-helpers rule leaves it alone and an untrusted assembly still meets the pinned-host refusal."""
    assert not any(rule == "designed-helpers" for rule, _ in _refusals(_client(depth=0, helpers=())))


def test_a_parent_without_helpers_is_refused():
    found = _refusals(_client(helpers=()))
    assert found[("designed-helpers", "capabilities.delegation.helpers")] == "the agent hands work to helpers but lists none"


def test_the_dev_research_path_is_unchanged_outside_dev():
    """still holds for what is not a designed agent: a research parent with pins is dev only."""
    client = _client()
    raw = client.spec.model_dump(mode="json")
    raw["profile"] = "research"
    report = validate(AgentSpec.model_validate(raw), client.deploy, catalog=CATALOG,
                      act_requirements=profile_requirements(AgentSpec.model_validate(raw).profile))
    assert any(item.rule == "delegation-depth" and "explicit dev research" in item.message for item in report.refusals)


# --- the derived children: exact pins, depth-0 leaves, never looser than the parent ----------------------------------------

def test_each_helper_is_a_pinned_depth_zero_leaf_with_the_parents_policy_and_tools():
    client = _client()
    raw = client.spec.model_dump(mode="json")
    raw["capabilities"].update(memory={}, tasks={"max_task_runs_per_deployment": 1}, retrieval={"index": "faq"})
    parent = AgentSpec.model_validate(raw)
    [(ref, child)] = designed.designed_children(CLIENT, parent).items()
    assert ref == SpecRef(client_id=CLIENT, name="reference-orders.helper.order-checker", version=parent.version,
                          spec_hash=spec_hash(child))
    assert child.limits.max_depth == 0 and "delegation" not in child.capabilities
    assert set(child.capabilities) == {"retrieval"}, "memory, tasks and delegation never reach a helper"
    assert child.policy == parent.policy and child.tools == parent.tools and child.profile == parent.profile
    assert child.budget == parent.budget and child.audience == parent.audience
    assert child.models["main"].model == parent.models["main"].model
    assert child.models["main"].max_output_tokens == min(parent.models["main"].max_output_tokens,
                                                          designed.HELPER_RETURN_TOKENS)
    assert HELPER["system_prompt"] in child.instructions and "cannot ask anyone a question" in child.instructions
    # deterministic: the same parent gives the same pins; a client id is part of the pin
    assert designed.designed_children(CLIENT, parent) == designed.designed_children(CLIENT, parent)
    assert [r.client_id for r in designed.designed_children("other", parent)] == ["other"]


def test_the_children_follow_the_parents_model_so_the_appliance_model_screen_moves_them_too():
    from agentogami.hosts.appliance import apply_model_overlay
    client = _client()
    raw, deployment = client.spec.model_dump(mode="json"), client.deploy.model_dump(mode="json")
    apply_model_overlay(raw, deployment, {"roles": {"main": "anthropic:claude-haiku"}})
    moved = AgentSpec.model_validate(raw)
    [(ref, child)] = designed.designed_children(CLIENT, moved).items()
    assert child.models["main"].model == "anthropic:claude-haiku"
    [before] = designed.designed_children(CLIENT, client.spec)
    assert ref.spec_hash != before.spec_hash, "a moved parent pins its moved child, never the old one"


def test_the_fixed_limits_keep_the_parents_reserve():
    client = _client()
    config = designed.pinned_config(client.spec, tuple(designed.designed_children(CLIENT, client.spec)))
    assert config.max_concurrent == designed.HELPER_MAX_CONCURRENT == 3
    assert designed.HELPER_SLICE_PERCENT * designed.HELPER_MAX_CONCURRENT <= 100 - designed.PARENT_RESERVE_PERCENT
    # the reference parent: 10 requests, 10 tool calls, 300 s, 3 denials, USD 0.50 per run
    assert config.sublimit.model_dump() == {"model_requests": 3, "tool_calls": 3, "active_time_s": 90.0,
                                            "policy_denials": 1, "spend": 150_000}


def test_the_host_plan_pins_the_derived_children_and_takes_nothing_from_outside():
    client = _client()
    plan = _ResearchPlan(CLIENT, client.spec, None, client.deploy)
    assert plan.designed and set(plan.inputs.specs) == set(designed.designed_children(CLIENT, client.spec))
    assert plan.config.allowed_specs == tuple(plan.inputs.specs)
    assert "Task:" in plan.description and "Context:" in plan.description and "Return:" in plan.description
    assert "spec_hash" not in plan.description and "- order-checker:" in plan.description, "the model names, the host pins"
    assert plan.helper_pins == {"order-checker": next(iter(plan.inputs.specs))}
    declaration, tool, _ = plan.tool_for(plan.parent_ref)
    schema = tool.function_schema.json_schema
    assert schema["properties"]["helper"]["enum"] == ["order-checker"] and set(schema["required"]) == {"helper", "input"}
    # a retained designed plan accepts no outside inputs
    from agentogami.contracts import GuardViolation
    with pytest.raises(GuardViolation):
        plan.check_inputs(CLIENT, client.spec, plan.inputs, client.deploy)
    plan.check_inputs(CLIENT, client.spec, None, client.deploy)


def test_a_designed_plan_refuses_a_deployment_without_the_ceiling():
    client = _client(deploy_depth=0)
    with pytest.raises(SpecRejected, match="deployment delegation max_depth"):
        _ResearchPlan(CLIENT, client.spec, None, client.deploy)


# --- served end to end (Postgres): the delivered agent's own host, as every door runs it -----------------------------------

def _serve(pg_schema, tmp_path, scenario):
    """Open the designed parent in prod with `open_kernel` exactly as a delivered agent's host does (`agentogami serve`: Go
    live's container, the appliance, the exported code), drive one question with a scripted model, and return what the
    database holds afterwards. The model is offline (CensusTransport): replies are routed by the request's own text."""
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.settings import HostSettings
    from agentogami.hosts.wiring import open_kernel
    from agentogami.hosts.worker import Worker
    from agentogami.hosts.scanner import Scanner
    from agentogami.kernel.state import tables
    from agentogami.testing.census import CensusTransport, Error, Text, ToolCall
    from agentogami.testing.conformance.composition import PlaceholderSecrets, migrate
    from agentogami.testing.db import run_async

    client = _client(web=scenario in ("web", "brain-web"))
    seen = []    # the helper's last request, which holds its search results
    if scenario == "write":
        # an act agent with a write of its own (the reference refund, asking the supervisor on every call)
        raw = client.spec.model_dump(mode="json")
        # (agentogami/testing/reference/act.py:act_client's shape: the refund with its certified lost-response fixture)
        raw.update(profile="act", tools={"modules": ["agentogami.testing.reference.refund_tools",
                                                      "agentogami.testing.reference.client.orders"]})
        raw["policy"]["approvals"] = {"refund_order": {"reviewers": {"role": "supervisor", "not_requester": True}}}
        deployment = client.deploy.model_dump(mode="json")
        deployment["identity"]["tokens"] = [
            {"token": {"secret": "offline-w11c-user"}, "account": "t1", "user": "u1", "kind": "user",
             "scopes": ["orders.read", "orders.write"], "roles": []},
            {"token": {"secret": "offline-w11c-reviewer"}, "account": "t1", "user": "reviewer-1", "kind": "user",
             "scopes": [], "roles": ["supervisor"]}]
        client = replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deployment))
    designed_spec = client.spec
    if scenario in ("brain", "brain-web"):
        # The brain's own host: its deployment serves its own spec (here the reference agent without helpers) and the
        # designed agent beside it (spec_routing), as a build, a self-test's inspection and a person's try-out do.
        raw = client.spec.model_dump(mode="json")
        raw["capabilities"], raw["limits"]["max_depth"] = {}, 0
        client = replace(client, spec=AgentSpec.model_validate(raw))
        raw = designed_spec.model_dump(mode="json")
        raw["name"] = "designed-orders"
        designed_spec = AgentSpec.model_validate(raw)
    [(ref, child)] = designed.designed_children(CLIENT, designed_spec).items()
    turns = {"parent": 0, "child": 0}

    async def reply(sent):
        body = sent.body.decode()
        who = "child" if "You are the sub-agent" in body else "parent"   # the child's own instructions
        turns[who] += 1
        if scenario == "brain-web":
            seen.append(body)
            return ToolCall("web_search", {"query": f"try-out search {turns['parent']}"}) if turns["parent"] <= 3 else Text("done")
        if who == "parent":
            handover = "Task: check order 7. Context: the customer asked. Return: its status."
            first = 1
            if scenario == "web":
                first = 2
                if turns["parent"] == 1:
                    return ToolCall("web_search", {"query": "parent's search"})
            if scenario == "wrong-name":
                # review 1: a wrong name fails input checking; the model is told and retries before anything is admitted
                first = 2
                if turns["parent"] == 1:
                    return ToolCall("delegate", {"helper": "order-chekcer", "input": handover})
            if turns["parent"] == first:
                return ToolCall("delegate", {"helper": "order-checker", "input": handover})
            if scenario == "write" and turns["parent"] == first + 1:
                return ToolCall("refund_order", {"order_id": "7"})   # the parent's own write, on its own card
            return Text("Order 7 has shipped.")
        if scenario == "failure":
            return Error(400, "scripted child failure")
        if scenario == "web":
            seen.append(body)
            return ToolCall("web_search", {"query": "helper search"}) if turns["child"] == 1 else Text("- searched")
        return ToolCall("lookup_order", {"order_id": "7"}) if turns["child"] == 1 else Text("- order 7: shipped")

    census = CensusTransport("anthropic", [reply] * 8)
    migrate(pg_schema)

    async def run():
        settings = HostSettings(database_url=pg_schema.url.render_as_string(hide_password=False), client_id=CLIENT,
                                artifacts_dir=tmp_path / "blobs", client_root=client.root, env="prod")
        principal = Principal(client_id=CLIENT, tenant_id="t1", subject_id="u1", kind=PrincipalKind.USER,
                              scopes=frozenset({"orders.read", "orders.write"} if scenario == "write" else {"orders.read"}))
        scope = Scope(client_id=CLIENT, tenant_id="t1")
        async with httpx.AsyncClient(transport=census) as http:
            async with bootstrap(settings, secrets=PlaceholderSecrets()) as host:
                async with open_kernel(host, client, http_client=http) as kernel:
                    runtime = kernel.runtime
                    parent_ref = kernel.spec_ref
                    starter = runtime
                    if scenario in ("brain", "brain-web"):
                        parent_ref = await runtime.register(designed_spec)
                        starter = await runtime.runtime_for(parent_ref)
                    tools = {tool.name for tool in kernel.composer._assembled_tools(parent_ref)[0]}
                    root_id = await starter.start(principal, "w11c-" + uuid4().hex, "Where is my order 7?",
                                                  "w11c-" + uuid4().hex)
                    worker = Worker(runtime, claim_limit=1, claim_every_s=.02, renew_every_s=.1, drain_s=0)
                    worker.start()
                    try:
                        async def finished():
                            while True:
                                result = await runtime.result(root_id, principal)
                                if result.status.value in ("completed", "failed", "cancelled", "limit_reached",
                                                           "needs_reconciliation", "waiting_approval") and not worker.running:
                                    return result
                                await asyncio.sleep(.02)
                        result = await asyncio.wait_for(finished(), 30)
                    finally:
                        await worker.stop()
                    await Scanner(runtime).scan_once()
                    async with runtime._units(scope) as uow:
                        runs = (await uow.session.execute(select(tables.runs).where(
                            tables.runs.c.root_run_id == root_id))).mappings().all()
                        operations = (await uow.session.execute(select(tables.operations).where(
                            tables.operations.c.run_id == root_id))).mappings().all()
                        reservations = (await uow.session.execute(select(tables.reservations).where(
                            tables.reservations.c.root_run_id == root_id))).mappings().all()
                        ids = [row["run_id"] for row in runs]
                        scopes = (await uow.session.execute(select(tables.budget_scopes).where(
                            tables.budget_scopes.c.key.in_(ids)))).mappings().all()
                    approvals = []
                    async with runtime._units(scope) as uow:
                        approvals = (await uow.session.execute(select(tables.approvals).where(
                            tables.approvals.c.run_id.in_(ids)))).mappings().all()
                    return dict(result=result, runs=runs, operations=operations, reservations=reservations, scopes=scopes, tools=tools,
                                approvals=approvals,
                                root_id=root_id, child_hash=ref.spec_hash, turns=dict(turns), census=census, seen=seen,
                                parent_ref=parent_ref)
    return run_async(run())


@pytest.mark.postgres
def test_w_a_real_helpers_searches_count_toward_its_parents_root_run_cap(pg_schema, tmp_path, monkeypatch):
    """The parent searches once, then hands over; its helper (a separate run, assembled on its own, with the parent's
    root run id) searches once. With a cap of 1 for the whole root run, the helper's search is refused with the cap's sentence,
    though it is the helper's first (a per-agent count would have let it through)."""
    import agentogami.capabilities.web.adapter as adapter

    class Capped(adapter.WebBackend):
        def __init__(self, **kwargs):
            super().__init__(**{**kwargs, "max_searches": 1})
    monkeypatch.setattr(adapter, "WebBackend", Capped)
    proof = _serve(pg_schema, tmp_path, "web")
    assert proof["result"].status.value == "completed" and proof["turns"] == {"parent": 3, "child": 2}
    [child] = _child_rows(proof)
    assert child["status"] == "completed" and child["parent_run_id"] == proof["root_id"]
    assert "Search limit reached" in proof["seen"][1], "the helper's first search is the root run's second paid call"


@pytest.mark.postgres
def test_w_the_brains_tryout_of_a_designed_agent_with_web_holds_the_per_run_cap_and_keeps_the_key_out(
        pg_schema, tmp_path, monkeypatch):
    """the try-out and self-test door: the designed agent is registered in the brain's own host and run there. A cap of 2
    paid web calls a run holds on the third search, whose answer is the cap's sentence, and the key the host resolves for
    WaterCrawl is in no request the model sees."""
    import agentogami.capabilities.web.adapter as adapter
    from agentogami.testing.conformance.composition import PLACEHOLDER

    class Capped(adapter.WebBackend):
        def __init__(self, **kwargs):
            super().__init__(**{**kwargs, "max_searches": 2})
    monkeypatch.setattr(adapter, "WebBackend", Capped)
    proof = _serve(pg_schema, tmp_path, "brain-web")
    assert proof["result"].status.value == "completed" and proof["turns"]["parent"] == 4
    assert "Search limit reached" not in proof["seen"][2] and "Search limit reached" in proof["seen"][3]
    assert not any(PLACEHOLDER + "WATERCRAWL_API_KEY" in body for body in proof["seen"])


def _child_rows(proof):
    return [row for row in proof["runs"] if row["run_id"] != proof["root_id"]]


@pytest.mark.postgres
def test_a_served_designed_agent_hands_a_task_to_its_helper_and_answers(pg_schema, tmp_path):
    proof = _serve(pg_schema, tmp_path, "complete")
    assert "delegate" in proof["tools"] and "lookup_order" in proof["tools"]
    assert proof["result"].status.value == "completed" and proof["result"].output == "Order 7 has shipped."
    [child] = _child_rows(proof)
    assert child["status"] == "completed" and child["spec_hash"] == proof["child_hash"]
    assert child["parent_run_id"] == proof["root_id"] and child["scope"]["depth"] == 1
    assert child["result"] == "- order 7: shipped"
    assert "delegate" not in child["scope"]["allowed_tools"], "a helper never has helpers of its own"
    [delegate] = [op for op in proof["operations"] if op["tool"] == "delegate"]
    assert delegate["status"] == "succeeded" and delegate["receipt"]["model_result"]["status"] == "completed"
    # the child's slice: never more than 30 % of the parent's per-run limits, and the parent keeps its reserve
    assert child["scope"]["limits"] == {"model_requests": 3, "tool_calls": 3, "active_time_s": 90.0,
                                        "policy_denials": 1, "spend": 150_000}
    [allocation] = [row for row in proof["reservations"] if row["purpose"] == "child"]
    assert allocation["bound"] == 150_000 and allocation["run_id"] == proof["root_id"], "the slice is reserved from the parent"
    rows = {row["kind"]: row for row in proof["scopes"]}
    assert rows["child_run"]["allowance"] == 150_000 and rows["root_run"]["allowance"] == 500_000
    assert rows["child_run"]["settled"] <= rows["child_run"]["allowance"]
    assert proof["turns"] == {"parent": 2, "child": 2}


@pytest.mark.postgres
def test_the_brains_host_builds_and_runs_a_designed_agent_with_its_helper(pg_schema, tmp_path):
    """The designer's Build registers the designed spec in the brain's own host (`routes.register`), which pins its helper
    and binds the parent's own runtime; a person's try-out then runs the helper there, exactly as a delivered agent does."""
    proof = _serve(pg_schema, tmp_path, "brain")
    assert proof["parent_ref"].name == "designed-orders" and "delegate" in proof["tools"]
    assert proof["result"].status.value == "completed" and proof["result"].output == "Order 7 has shipped."
    [child] = _child_rows(proof)
    assert child["status"] == "completed" and child["spec_hash"] == proof["child_hash"]
    assert child["scope"]["limits"]["spend"] == 150_000


@pytest.mark.postgres
def test_a_helpers_failure_is_reported_to_the_parent_and_not_retried(pg_schema, tmp_path):
    proof = _serve(pg_schema, tmp_path, "failure")
    [child] = _child_rows(proof)
    assert child["status"] == "failed"
    [delegate] = [op for op in proof["operations"] if op["tool"] == "delegate"]
    assert delegate["status"] == "succeeded" and delegate["receipt"]["model_result"]["status"] == "failed"
    assert proof["turns"]["child"] == 1, "one child, one attempt: a failed helper is never started again"
    assert proof["result"].status.value == "completed"


@pytest.mark.postgres
def test_a_wrong_sub_agent_name_is_refused_before_anything_and_the_parent_still_answers(pg_schema, tmp_path):
    """Review 1: the model names a sub-agent; the host holds the pins. A wrong name fails input checking (no operation, no
    child), the model is told and retries, and the parent still completes with its sub-agent's help."""
    proof = _serve(pg_schema, tmp_path, "wrong-name")
    assert proof["result"].status.value == "completed" and proof["result"].output == "Order 7 has shipped."
    [child] = _child_rows(proof)
    assert child["status"] == "completed"
    assert [op["tool"] for op in proof["operations"]] == ["delegate"], "the wrong name admitted nothing"
    assert proof["turns"] == {"parent": 3, "child": 2}
    assert "order-chekcer" in proof["census"].requests[1].body.decode(), "the model saw its refused call and the reason"


@pytest.mark.postgres
def test_a_sub_agent_only_reads_and_the_parent_still_writes_on_its_own_card(pg_schema, tmp_path):
    """Review 1 (manager decision): a sub-agent gets the parent's READ tools only; the parent makes every change, on the card
    the client or customer sees. Here the parent's refund asks its reviewer after the sub-agent's lookup."""
    proof = _serve(pg_schema, tmp_path, "write")
    assert "refund_order" in proof["tools"] and "delegate" in proof["tools"]
    [child] = _child_rows(proof)
    assert child["status"] == "completed"
    assert set(child["scope"]["allowed_tools"]) == {"lookup_order", "read_artifact", "search_artifact"}
    child_bodies = [request.body.decode() for request in proof["census"].requests if "You are the sub-agent" in request.body.decode()]
    assert child_bodies and not any('"refund_order"' in body for body in child_bodies), "the sub-agent is never offered a write"
    assert proof["result"].status.value == "waiting_approval"
    [approval] = proof["approvals"]
    assert approval["run_id"] == proof["root_id"], "the write's card is the parent's, in the conversation the person sees"


def test_a_sub_agents_run_may_use_only_read_tools():
    """Review 1: whatever write the parent has (a connector write, a custom-tool write, the shop's write), a sub-agent's run
    scope holds only the READ tools; schedules never reach a sub-agent's spec at all."""
    from datetime import datetime, timedelta, timezone
    from pydantic import BaseModel
    from agentogami.contracts import ApprovalNever, EffectClass, Limits, RunScope, ToolSpec
    from agentogami.hosts.delegation import _Child, _DelegationPolicy
    from agentogami.kernel.compose.composer import _tool_authority

    class Args(BaseModel):
        pass

    def tool(name, effect):
        return ToolSpec(name=name, version="1", input_model=Args, effect=effect, scopes=frozenset(), approval=ApprovalNever(),
                        **({} if effect is EffectClass.READ else {"resolve_resource": lambda args, context: "r"}))
    tools = (tool("get_order", EffectClass.READ), tool("search_docs", EffectClass.READ),
             tool("shop_api_update_order", EffectClass.WRITE_UNSAFE), tool("custom_send_note", EffectClass.WRITE_IDEMPOTENT),
             tool("update_order_status", EffectClass.WRITE_IDEMPOTENT))
    client = _client()
    [(ref, child_spec)] = designed.designed_children(CLIENT, client.spec).items()
    limits = Limits(model_requests=10, tool_calls=10, active_time_s=300.0, policy_denials=3, spend=500_000)
    policy = _DelegationPolicy(SpecRef(client_id=CLIENT, name="p", version="1", spec_hash="0" * 64),
        designed.pinned_config(client.spec, (ref,)), 1,
        (_Child(ref, limits, 0, 600.0, tools, tuple(_tool_authority(item) for item in tools), frozenset()),),
        frozenset(), None, True)
    now = datetime(2026, 10, 28, tzinfo=timezone.utc)
    parent = RunScope(allowed_tools=frozenset(item.name for item in tools) | {"delegate"}, limits=limits, depth=0,
                      deadline=now + timedelta(hours=1))
    scope = policy.prepare(parent, ref, now, used={"model_requests": 1, "tool_calls": 0}).scope
    assert scope.allowed_tools == {"get_order", "search_docs"}
    raw = client.spec.model_dump(mode="json")
    raw["capabilities"]["trg"] = {}
    [(_, child)] = designed.designed_children(CLIENT, AgentSpec.model_validate(raw)).items()
    assert "trg" not in child.capabilities, "a sub-agent never schedules (create_schedule)"


def test_a_sub_agents_floors_never_take_the_parents_last_requests():
    """Review 1: a sub-agent's requests and tool calls (its 3-request / 1-call floor included) are capped at what the run tree
    has left, keeping one request for the parent's own answer."""
    from agentogami.contracts import Limits
    limits = Limits(model_requests=10, tool_calls=4, active_time_s=300.0, policy_denials=3, spend=500_000)
    assert designed.slice_of(limits).model_requests == 3
    assert designed.slice_of(limits, used={"model_requests": 7, "tool_calls": 3}).model_dump() == {
        "model_requests": 2, "tool_calls": 1, "active_time_s": 90.0, "policy_denials": 1, "spend": 150_000}
    assert designed.slice_of(limits, used={"model_requests": 9, "tool_calls": 4}).model_requests == 0, "the last is the parent's"
    small = Limits(model_requests=5, tool_calls=2, active_time_s=60.0, policy_denials=1, spend=40_000)
    assert designed.slice_of(small).model_requests == 3 and designed.slice_of(small).tool_calls == 1
    assert designed.slice_of(small, used={"model_requests": 3, "tool_calls": 2}).model_requests == 1
    assert designed.slice_of(small, used={"model_requests": 3, "tool_calls": 2}).tool_calls == 0


# --- the delivery doors: the export carries the helpers and their ceiling; Go live and the appliance serve that export ------

def _exported(tmp_path, *, profile="assist"):
    """A designed agent with one helper, exported by the platform's renderer (`client_export.render_project`), unpacked."""
    import io
    import zipfile
    from agentogami.hosts.client_export import render_project
    from agentogami.hosts.new import create_client
    root = tmp_path / "source"
    create_client("source-agent", root)
    source = load_client(root, "dev")
    raw = source.spec.model_dump(mode="json")
    raw.update(tools={"modules": []}, instructions="Answer questions about orders.", profile=profile)
    raw["limits"]["max_depth"] = 1
    raw["capabilities"] = {"delegation": {"helpers": [dict(HELPER)]}}
    spec = AgentSpec.model_validate(raw)
    staging = tmp_path / "staging"
    staging.mkdir()
    ref = SpecRef(client_id="designer", name=spec.name, version=spec.version, spec_hash=spec_hash(spec))
    data = render_project(spec, source.deploy, (), client="helper-agent", audience=spec.audience,
                          channels=("authenticated_api",), spec_ref=ref, staging=staging, agent_name="helper-agent")
    project = tmp_path / "project"
    zipfile.ZipFile(io.BytesIO(data)).extractall(project)
    return project, ref


def test_the_export_carries_the_helpers_and_the_delivered_deployments_ceiling(tmp_path):
    import json
    project, _ = _exported(tmp_path)
    agent = json.loads((project / "agent.yaml").read_text())
    assert agent["capabilities"]["delegation"]["helpers"] == [HELPER]
    assert agent["limits"]["max_depth"] == 1
    report = json.loads((project / "export-report.json").read_text())
    assert report["structural_ok"] is True, report["check"]
    for env in ("dev", "prod"):
        deploy = json.loads((project / "deploy" / f"{env}.yaml").read_text())
        assert deploy["capabilities"]["delegation"] == {"max_depth": 1}
        delivered = load_client(project, env)
        # the delivered host derives the same helper from the exported parent and pins it for its own client id
        plan = _ResearchPlan("delivered-client", delivered.spec, None, delivered.deploy)
        [(ref, child)] = plan.inputs.specs.items()
        assert ref.client_id == "delivered-client" and child.name == "helper-agent.helper.order-checker"
        assert HELPER["system_prompt"] in child.instructions
    assert "sub-agents for separate lookups" in (project / "README.md").read_text()


def test_go_live_accepts_the_exported_helpers_and_keeps_their_ceiling(tmp_path):
    """Go live's deployer serves the export as its own container set: it accepts the delegation ceiling (it names no
    outside host) and its deploy-file rewrite keeps it, so the served host (open_kernel, tested above) pins the helpers."""
    import yaml
    from agentogami.hosts.golive_deployer import Deployer, DeployerConfig, check_project
    from agentogami.hosts.golive_spool import ServeRequest, request_id_for
    project, ref = _exported(tmp_path)
    ui = tmp_path / "ui"
    ui.mkdir()
    config = DeployerConfig.model_validate(dict(
        spool=tmp_path / "spool", home=tmp_path / "home", image="live-e2e-app:test", env="dev", ui_dist=ui,
        ports=(18470, 18479), project_prefix="aklive", provider_label="offline", network="gwnet",
        provider_env_file=tmp_path / "providers.env",
        providers={name: {"base_url": "http://gateway:9000/x"} for name in yaml.safe_load(
            (project / "deploy" / "dev.yaml").read_text())["providers"]}))
    request = ServeRequest(request_id=request_id_for("ws_aaaaaaaaaaaa", "e1"), kind="serve", reason="go_live",
                           workspace_id="ws_aaaaaaaaaaaa", spec_ref=ref, order=1, audience="customer",
                           export_sha256="0" * 64, requested_at="2026-10-28T10:00:00+00:00")
    _, deploy, _ = check_project(project, request, config)
    deployer = Deployer(config, docker=None, port_free=lambda port: True, http=None, log=lambda line: None)
    deployer._rewrite_deploy(project, deploy, "customer", "acct", "pk", ("http://127.0.0.1:18470",))
    served = yaml.safe_load((project / "deploy" / "dev.yaml").read_text())
    assert served["capabilities"]["delegation"] == {"max_depth": 1}
    delivered = load_client(project, "dev")
    assert _ResearchPlan("served", delivered.spec, None, delivered.deploy).designed


# --- the designer: set_subagent adds a sub-agent, the platform fixes the rest-----------------------------------------------

def _helper_op(name="order-checker", present=True, **fields):
    return {"op": "set_subagent", "name": name, "present": present,
            "evidence": {"kind": "client_words", "text": "check each order separately"},
            **({"description": HELPER["description"], "instructions": HELPER["system_prompt"]} if present else {}), **fields}


def test_the_designer_adds_and_removes_a_sub_agent_and_the_platform_sets_the_depth():
    from agentogami.hosts import brain_designer_ops as engine
    from brain import designer_ops as ops
    draft = AgentSpec.model_validate(engine.new_draft("ws_000000000000", model="m:main", max_output_tokens=1000).spec)
    added = engine.apply_ops(draft, ops.OpsRequest.model_validate({"ops": [_helper_op()]})).spec
    assert added.model_dump(mode="json")["capabilities"]["delegation"] == {"helpers": [HELPER]}
    assert added.limits.max_depth == 1 and designed.is_designed_parent(added)
    second = engine.apply_ops(added, ops.OpsRequest.model_validate({"ops": [_helper_op("faq-reader")]})).spec
    assert [row.name for row in designed.helpers_of(second)] == ["order-checker", "faq-reader"]
    removed = engine.apply_ops(second, ops.OpsRequest.model_validate({"ops": [
        _helper_op("order-checker", present=False), _helper_op("faq-reader", present=False)]})).spec
    assert "delegation" not in removed.capabilities and removed.limits.max_depth is None
    with pytest.raises(ops.OpsRefused, match="no sub-agent named"):
        engine.apply_ops(draft, ops.OpsRequest.model_validate({"ops": [_helper_op(present=False)]}))


def test_a_helper_without_its_job_or_instructions_or_with_a_bad_name_is_refused_by_the_operation():
    from pydantic import ValidationError
    from brain import designer_ops as ops
    for bad in (_helper_op(instructions=""), _helper_op(description=" "), _helper_op(name="Order Checker")):
        with pytest.raises(ValidationError):
            ops.OpsRequest.model_validate({"ops": [bad]})
