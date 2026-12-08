"""Offline04.64 shipped native composition, using04.63's retained child fixture.

Design10.4/13.5: only fake provider and web transport; callbacks, admission,
child workers, receipts and recovery remain the shipped implementations.
"""
from __future__ import annotations

import asyncio
import copy
import functools
import json
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
from sqlalchemy import select, text
from pydantic_ai.toolsets import FunctionToolset

from agentogami.contracts import AgentSpec, Principal, Scope, SpecRef
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.delegation import ResearchChildren
from agentogami.hosts.scanner import Scanner
from agentogami.hosts.settings import HostSettings
from agentogami.hosts.wiring import open_kernel
from agentogami.hosts.worker import Worker
from agentogami.kernel.compose import DeploySpec
from agentogami.kernel.compose.load import spec_hash
from agentogami.kernel.state import tables
from agentogami.testing.census import CensusTransport, Text, ToolCall, ToolCensus
from agentogami.testing.census.children import child_census
from agentogami.testing.conformance.composition import CLIENT_ID, assembled, migrate
from agentogami.testing.db import isolated_schema, run_async
from agentogami.testing.fakes.web_http import URL, WebSecrets, web_http_fixture
from agentogami.testing.lost_response import registered_fixtures
from agentogami.testing.fixture_harness import fixture_setup

REPORT = {"summary": "Supported finding", "sources": [{"url": URL, "title": "Offline source"}]}
BRAIN = Path(__file__).resolve().parents[2] / "clients" / "brain"


def deep_search_inputs(*, together=False, child_requests=4):
    """Explicit reviewed dev inputs, derived from (never saved to) the brain."""
    from agentogami.capabilities.deep_search.report import report_instructions
    client = load_client(BRAIN, "dev")
    raw = client.spec.model_dump(mode="json")
    # The leaf holds only the web READ tools: none of the brain's tool modules, capabilities or pinned playbooks
    # (gave the brain skills, whose invoke_skill a web leaf must never inherit).
    raw.update(name="native-web-leaf", version="1.0.0", profile="act", tools={"modules": []},
               capabilities={"web": {}}, instructions=report_instructions(), skills=[])
    raw["limits"]["max_depth"] = 0
    raw["limits"]["per_run"]["model_requests"] = child_requests
    raw["policy"]["approvals"]["brain.build_agent"]["reviewers"]["not_requester"] = True  # customer audience
    child = AgentSpec.model_validate(raw)
    ref = SpecRef(client_id=CLIENT_ID, name=child.name, version=child.version, spec_hash=spec_hash(child))
    parent = client.spec.model_dump(mode="json")
    # This reviewed fixture is the taskless research composition, independent
    # of the packaged operator's later Tasks/EXECUTE/quality activation.
    # ... and without the packaged brain's pinned playbooks, which this deep-search fixture does not exercise.
    parent.update(name="native-deep-search-brain", profile="research", audience="customer", capabilities={}, skills=[])
    parent["limits"]["max_depth"] = 1
    parent["policy"]["approvals"]["brain.build_agent"]["reviewers"]["not_requester"] = True  # customer audience
    config = {"allowed_specs": [ref.model_dump(mode="json")], "max_concurrent": 1,
              "sublimit": {"model_requests": child_requests, "tool_calls": 4, "active_time_s": 120.0,
                           "policy_denials": 4, "spend": 1_000_000}}
    parent["capabilities"].update(web={}, deep_search=config)
    specs = {ref: child}
    if together:
        other = child.model_copy(update={"name": "native-delegate-leaf"})
        other_ref = ref.model_copy(update={"name": other.name, "spec_hash": spec_hash(other)})
        specs[other_ref] = other
        parent["capabilities"]["delegation"] = {**config, "allowed_specs": [other_ref.model_dump(mode="json")]}
    deploy = client.deploy.model_dump(mode="json")
    deploy["capabilities"] = {"delegation": {"max_depth": 1}}
    deploy["identity"] = {"tokens": [{"token": {"secret": "offline-search-user"}, "account": "t1",
        "user": "u1", "kind": "user", "scopes": [], "roles": ["client"]}]}
    return replace(client, spec=AgentSpec.model_validate(parent), deploy=DeploySpec.model_validate(deploy)), ResearchChildren(
        specs=specs, blocked_keys={key: () for key in specs}, inherited_denies=())


@contextmanager
def _observe(observer, failures):
    from agentogami.kernel.compose import composer
    original = composer.build_engine
    def build(*, kernel, toolsets=(), **kwargs):
        kernel.observer = observer
        observed = []
        for toolset in toolsets:
            if type(toolset) is FunctionToolset and "delegate" in toolset.tools:
                toolset = copy.copy(toolset)
                toolset.tools = dict(toolset.tools)
                tool = copy.copy(toolset.tools["delegate"])
                body = tool.function
                @functools.wraps(body)
                async def call(ctx, /, **args):
                    observer.ran("delegate", ctx)
                    try:
                        return await body(ctx, **args)
                    except Exception as error:
                        failures.append((type(error).__name__, str(error)))
                        raise
                tool.function_schema = replace(tool.function_schema, function=call)
                toolset.tools["delegate"] = tool
            observed.append(toolset)
        return original(kernel=kernel, toolsets=observed, **kwargs)
    with patch.object(composer, "build_engine", build):
        yield


def exercise_deep_search(schema, root, *, mode="chat", scenario="complete", together=False,
                         composition=None):
    """Current native callback + durable F3 effect witness; no stored proof accepted."""
    if scenario not in {"complete", "cancel", "malformed", "forged", "guards", "limit"} and not scenario.startswith("attack:"):
        raise NotImplementedError(scenario)
    if composition is None:
        with isolated_schema(schema.url) as private:
            migrate(private)
            client, inputs = deep_search_inputs(together=together,
                child_requests=2 if scenario == "limit" else 5 if scenario.startswith("attack:") else 4)
            with assembled(client, private, _research=inputs) as made:
                return exercise_deep_search(private, root, mode=mode, scenario=scenario,
                                            together=together, composition=made)
    [fixture] = [f for f in registered_fixtures(composition) if f.spec.name == "deep_search"]
    plan, client = fixture.plan, composition.client
    observer = ToolCensus()
    turns = {True: 0, False: 0}
    async def reply(sent):
        parent = b"private parent question" in sent.body
        turns[parent] += 1
        if parent:
            if turns[parent] == 1:
                return ToolCall("deep_search", {"input": "public research question"})
            if together and turns[parent] == 2:
                [other] = plan.config.allowed_specs
                return ToolCall("delegate", {"spec_ref": other.model_dump(mode="json"), "input": "general research question"})
            return Text("Parent done.")
        if b"general research question" in sent.body:
            return Text("General child done.")
        offset = int(scenario.startswith("attack:"))
        if offset and turns[parent] == 1:
            return ToolCall(scenario.split(":", 1)[1], {})
        turn = turns[parent]-offset
        answer = ("malformed child report" if scenario == "malformed" else
                  json.dumps({**REPORT, "sources": [{"url": "https://public.example/unobserved", "title": "Forged"}]})
                  if scenario == "forged" else json.dumps(REPORT))
        return (ToolCall("web_fetch", {"url": URL}) if turn == 1 else
                ToolCall("web_search", {"query": "offline finding"}) if turn == 2 else Text(answer))
    census = CensusTransport("anthropic", [reply] * 12)
    control = SimpleNamespace(children=[], witnesses=[], kernel=None, attacks=[], failures=[])
    def started(child):
        control.children.append(child)
    async def terminal(deps, child, receipt):
        control.witnesses.append(receipt)
        if scenario == "cancel":
            await control.kernel.runtime.cancel(deps.identity.run_id, deps.identity.principal)
        if scenario == "guards":
            import pytest
            from agentogami.contracts import GuardViolation
            from agentogami.kernel.policy.consume import PolicyRefusal
            from agentogami.kernel.dispatch.capability import authorized_action
            runtime = control.kernel.runtime
            [ref] = plan.web_child_refs
            action = authorized_action()
            assert action is not None and action.prepared.tool == "deep_search"
            async with runtime._units(Scope(client_id=CLIENT_ID, tenant_id="t1")) as uow:
                child_row = await uow.runs.get(child)
            with pytest.raises(GuardViolation):
                await fixture.callback(SimpleNamespace(tool_call_id="unminted", deps=None))
            with pytest.raises(GuardViolation, match="arguments differ"):
                await runtime.start_child(deps, action, ref, "changed input", child_row.scope)
            for tool_name in ("delegate", "brain.build_agent", "run_in_sandbox", "unapproved"):
                forged = action.model_copy(update={"prepared": action.prepared.model_copy(update={"tool": tool_name})})
                async with runtime._units(Scope(client_id=CLIENT_ID, tenant_id="t1")) as uow:
                    parent = await uow.runs.get(deps.identity.run_id)
                    target = plan.config.allowed_specs[0] if tool_name == "delegate" and together else ref
                    with pytest.raises(GuardViolation):
                        await runtime.default._child_authorize(uow, parent, deps, forged, target)
            assert await runtime.start_child(deps, action, ref, child_row.input, child_row.scope) == child
            # A fresh host with a revoked deployment user must refuse even an
            # exact replay of the already admitted parent operation.
            deploy = client.deploy.model_copy(update={"identity": type(client.deploy.identity)()})
            revoked = replace(client, deploy=deploy)
            async with open_kernel(control.kernel.host, revoked, http_client=control.kernel.http_client,
                                   _research=plan.inputs) as remote:
                with pytest.raises(PolicyRefusal):
                    await remote.runtime.start_child(deps, action, ref, child_row.input, child_row.scope)
            if together:
                [other] = plan.config.allowed_specs
                async with runtime._units(Scope(client_id=CLIENT_ID, tenant_id="t1")) as uow:
                    parent = await uow.runs.get(deps.identity.run_id)
                    with pytest.raises(PolicyRefusal):
                        await runtime.default._child_authorize(uow, parent, deps, action, other)
            control.attacks.append(child)  # external witness: no swallowed assertions.
    async def checked_terminal(*args):
        try:
            await terminal(*args)
        except BaseException as error:
            control.failures.append((type(error).__name__, str(error)))
            raise
    with fixture_setup(fixture, observer=observer, child_started=started, after_terminal=checked_terminal) as case:
        async def run():
            settings = HostSettings(database_url=schema.url.render_as_string(hide_password=False),
                client_id=CLIENT_ID, artifacts_dir=root / "blobs", client_root=client.root, env="dev")
            principal = Principal(client_id=CLIENT_ID, tenant_id="t1", subject_id="u1", kind="user", scopes=frozenset())
            async with httpx.AsyncClient(transport=census) as http:
                async with bootstrap(settings, secrets=WebSecrets()) as host:
                    async with open_kernel(host, client, http_client=http, _research=plan.inputs, _research_plan=plan) as kernel:
                        control.kernel = kernel
                        parent_surface = kernel.composer._assembled_surface(kernel.spec_ref)
                        assert parent_surface.callbacks["deep_search"] is fixture.callback
                        [ref] = plan.web_child_refs
                        surface = kernel.composer._assembled_surface(ref)
                        from agentogami.kernel.state.namespace_schemas import namespace_translation
                        namespaces = namespace_translation(schema.url)
                        async def product_count():
                            async with host.engine.connect() as connection:
                                return (await connection.execute(text(
                                    f'SELECT (SELECT count(*) FROM "{namespaces["cap_tasks"]}".tasks) + '
                                    f'(SELECT count(*) FROM "{namespaces["cap_exec"]}".journal)'))).scalar_one()
                        before_products = await product_count()
                        run_id = await kernel.runtime.start(principal, "search-"+uuid4().hex,
                            "private parent question", "search-"+uuid4().hex, mode=mode)
                        worker = Worker(kernel.runtime, claim_limit=1, claim_every_s=.02, renew_every_s=.05, drain_s=0)
                        worker.start()
                        try:
                            async def ended():
                                while True:
                                    result = await kernel.runtime.result(run_id, principal)
                                    if result.status.value in {"completed", "cancelled", "failed", "limit_reached", "needs_reconciliation"} and not worker.running:
                                        return result
                                    await asyncio.sleep(.02)
                            result = await asyncio.wait_for(ended(), 20)
                        finally:
                            await worker.stop()
                        await Scanner(kernel.runtime, reconcile=kernel.recovery.reconcile_admitted).scan_once()
                        if not control.children:
                            async with host.engine.connect() as connection:
                                rows = (await connection.execute(select(tables.outbox_events.c.type,
                                    tables.outbox_events.c.payload).where(tables.outbox_events.c.run_id == run_id))).all()
                            raise AssertionError((result, rows))
                        [child] = control.children
                        assert case.probe.children == [child] and len(control.witnesses) == 1
                        assert case.probe.witnesses == control.witnesses
                        scope = Scope(client_id=CLIENT_ID, tenant_id="t1")
                        report = await child_census(host.units, scope, run_id, census, observer)
                        async with host.units(scope) as uow:
                            operations = (await uow.session.execute(select(tables.operations).where(
                                tables.operations.c.run_id.in_([run_id, child])))).mappings().all()
                            [operation] = [row for row in operations if row["run_id"] == run_id and row["tool"] == "deep_search"]
                            attempts = (await uow.session.execute(select(tables.outbox_events.c.attempt_id).where(
                                tables.outbox_events.c.op_id == operation["op_id"],
                                tables.outbox_events.c.type == "operation.attempt").order_by(tables.outbox_events.c.seq))).scalars().all()
                            [budget] = (await uow.session.execute(select(tables.budget_scopes).where(
                                tables.budget_scopes.c.kind == "root_run", tables.budget_scopes.c.key == run_id))).mappings().all()
                        assert result.status.value == ("cancelled" if scenario == "cancel" else "completed"), (
                            result, control.failures, control.attacks,
                            [(op["tool"], op["status"]) for op in operations], report.mismatches())
                        return SimpleNamespace(child_tools={t.name for t in surface.tools},
                            parent_tools={t.name for t in parent_surface.tools},
                            child_operations=[op for op in operations if op["run_id"] == child],
                            product_rows=(await product_count())-before_products, result=operation["receipt"]["model_result"],
                            expected_report=REPORT, census=report, root_requests=budget["model_requests"],
                            probe=case.probe, requests=tuple(census.requests), run_id=run_id, attacks=control.attacks,
                            failures=control.failures,
                            operation_status=operation["status"], attempt_ids=tuple(attempts), status=result.status.value)
        from agentogami.capabilities.web.descriptor import descriptor
        with _observe(observer, control.failures), web_http_fixture(descriptor, observer):
            proof = run_async(run())
    proof.released = plan.runtime is plan.policy is plan.search_policy is plan._owner is None
    return proof


def check_deep_search_conformance(composition, schema):
    from agentogami.testing.conformance.capabilities import CapabilityEvidence
    with TemporaryDirectory(prefix="ds-") as root:
        enabled = any(tool.name == "deep_search" for tool in composition.bindings)
        if not enabled:
            from agentogami.capabilities.deep_search.descriptor import DeepSearchConfig
            assert not DeepSearchConfig.model_validate(composition.client.spec.capabilities["deep_search"]).allowed_specs
        # The empty installed configuration grants nothing. Certification still
        # runs the explicit positive native host, never claims an empty pass.
        proof = exercise_deep_search(schema, Path(root), composition=composition if enabled else None)
    assert proof.child_tools == {"web_fetch", "web_search"}
    assert proof.child_operations == [] and proof.product_rows == 0
    assert proof.result["output"] == REPORT
    assert proof.census.mismatches() == [], proof.census.mismatches()
    assert proof.census.invocations == {"deep_search": 1, "web_fetch": 1, "web_search": 1}
    assert [kind for kind, key in proof.probe.calls] == ["send", "lookup"]
    assert proof.released
    return CapabilityEvidence("deep_search", proof.run_id, len(proof.requests),
        tuple(sorted(proof.census.invocations)),
        ("native replay", "web-only child", "sourced report", "shared budget"))


def deep_search_lost_response(composition, schema, fixture, *, cancel):
    from agentogami.testing.lost_response import ToolLostResponseEvidence, _PROOF_AUTHORITY, _proof_facts
    assert any(current is fixture for current in registered_fixtures(composition))
    assert fixture.spec.name == "deep_search" and fixture.plan.parent_ref == composition.spec_ref
    with TemporaryDirectory(prefix="ds-") as root:
        proof = exercise_deep_search(schema, Path(root), scenario="cancel" if cancel else "complete", composition=composition)
    assert proof.census.mismatches() == [], proof.census.mismatches()
    assert proof.operation_status == "succeeded" and proof.result["output"] == REPORT
    assert len(proof.probe.children) == len(proof.probe.witnesses) == 1
    assert [kind for kind, key in proof.probe.calls] == ["send", "lookup"]
    assert len(set(proof.attempt_ids)) == len(proof.attempt_ids) == 2
    evidence = ToolLostResponseEvidence(fixture.spec.effect.name, proof.operation_status,
        ("send", "lookup"), 1, proof.attempt_ids, proof.run_id, proof.status, cancel, composition, fixture)
    return replace(evidence, _seal=(_PROOF_AUTHORITY, _proof_facts(evidence)))
