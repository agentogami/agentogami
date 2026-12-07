"""Offline04.63 real-brain research proof; never a packaged activation path.

Spec04 brain-growth T04.63 / design10.4,12.5,13.5. The checked snapshots,
callbacks and fixtures are retained by the existing lost-response binding.
Only the model transport and observations differ from a development host.
"""
from __future__ import annotations

import asyncio
import copy
import functools
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from pydantic_ai import RunContext
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.toolsets import FunctionToolset
from pydantic_ai.usage import RunUsage
from sqlalchemy import select

from agentogami.contracts import AgentSpec, GovernanceBypass, GuardViolation, Principal, PrincipalKind, Scope, SpecRef
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.delegation import ResearchChildren
from agentogami.hosts.scanner import Scanner
from agentogami.hosts.settings import HostSettings
from agentogami.hosts.wiring import open_kernel
from agentogami.hosts.worker import Worker
from agentogami.kernel.compose import DeploySpec, load_profile
from agentogami.kernel.compose.load import spec_hash
from agentogami.kernel.dispatch import GuardToolset
from agentogami.kernel.state import tables
from agentogami.testing.census import CensusTransport, Error, Ran, Refused, Text, ToolCall, ToolCensus
from agentogami.testing.census.children import child_census
from agentogami.testing.conformance.composition import CLIENT_ID, PlaceholderSecrets, assembled, migrate
from agentogami.testing.db import isolated_schema, run_async
from agentogami.testing.lost_response import _checked_contributions, registered_fixtures

READ = "research_what_is_built"
BRAIN = Path(__file__).resolve().parents[2] / "clients" / "brain"
SCOPES = frozenset({"tools.read", "workspace.propose", "workspace.build"})


def _inputs(scenario):
    """Explicit dev fixture derived from the shipped brain, never saved to it."""
    client = load_client(BRAIN, "dev")
    # 05.20 changes the packaged brain to operator. Keep this accepted 04.63
    # research probe's exact taskless/read-only development inputs explicit.
    baseline = client.spec.model_dump(mode='json')
    baseline.update(profile='act',audience='customer',capabilities={})
    baseline['policy']['roles'] = {'client':sorted(SCOPES)}
    baseline['policy']['approvals'] = {'brain.build_agent':{'reviewers':{'role':'client','not_requester':True}}}
    client = replace(client,spec=AgentSpec.model_validate(baseline))
    child_raw = client.spec.model_dump(mode="json")
    child_raw.update(name="native-research-leaf", version="1.0.0",
                     tools={"modules": ["agentogami.testing.research_leaf"]})
    child_raw["limits"]["max_depth"] = 0
    if scenario == "limit:root_models":
        child_raw["limits"]["per_run"]["model_requests"] = 3
    if scenario == "limit:root_tools":
        child_raw["limits"]["per_run"]["tool_calls"] = 1
    child = AgentSpec.model_validate(child_raw)
    ref = SpecRef(client_id=CLIENT_ID, name=child.name, version=child.version, spec_hash=spec_hash(child))
    raw = client.spec.model_dump(mode="json")
    raw.update(name="native-research-brain", profile="research")
    raw["limits"]["max_depth"] = 0 if scenario == "depth" else 1
    if scenario == "limit:root_models":
        raw["limits"]["per_run"]["model_requests"] = 3
    if scenario == "limit:root_tools":
        raw["limits"]["per_run"]["tool_calls"] = 1
    raw["capabilities"]["delegation"] = {
        "allowed_specs": [ref.model_dump(mode="json")], "max_concurrent": 1,
        "sublimit": {"model_requests": 4, "tool_calls": 4, "active_time_s": 120.0,
                     "policy_denials": 4, "spend": 1_000_000}}
    sublimit = raw["capabilities"]["delegation"]["sublimit"]
    for case, key, limit in (("child_models", "model_requests", 1), ("child_tools", "tool_calls", 0),
                             ("child_spend", "spend", 1)):
        if scenario == "limit:"+case:
            sublimit[key] = limit
    if scenario == "deadline":
        raw["capabilities"]["delegation"]["timeout_s"] = 3.0
    deployment = client.deploy.model_dump(mode="json")
    deployment["capabilities"] = {"delegation": {"max_depth": 1}}
    if scenario == "failure":
        # A provider with no recorded source for "error responses are not billed" keeps the hold of an errored
        # attempt. The shipped brain records one for anthropic since ebf7ce25 (M4), so this proof of the kept hold (and
        # of the child's parent allocation staying held) states that provider explicitly; "failure:unbilled" keeps the
        # shipped brain's source and proves the other side (the errored attempt and the allocation settle at 0).
        for provider in deployment["providers"].values():
            provider["unbilled_errors_source"] = None
    deployment["identity"] = {"tokens": [{"token": {"secret": "offline-research-user"},
        "account": "t1", "user": "u1", "kind": "user", "scopes": sorted(SCOPES), "roles": ["client"]}]}
    return replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deployment)), ResearchChildren(
        specs={ref: child}, blocked_keys={ref: ()}, inherited_denies=())


@contextmanager
def _observe(observer, failures, control):
    """ReferenceKernel._engine_seam's observer/body seam, preserving callbacks.

    Copies SDK Tool containers only: checked callbacks/fixtures are unchanged.
    Every wrapped call invokes its original body through ordinary dispatch.
    """
    from agentogami.kernel.compose import composer as module
    original = module.build_engine
    engines = []

    def build(*, kernel, toolsets=(), **kwargs):
        kernel.observer = observer
        observed = []
        for toolset in toolsets:
            if type(toolset) is not FunctionToolset:
                observed.append(toolset)
                continue
            cloned = copy.copy(toolset)
            cloned.tools = dict(toolset.tools)
            for name, tool in toolset.tools.items():
                if name not in ("delegate", READ):
                    continue
                made = copy.copy(tool)
                def wrap(body, tool_name):
                    @functools.wraps(body)
                    async def call(ctx, /, **args):
                        observer.ran(tool_name, ctx)
                        try:
                            result = await body(ctx, **args)
                            if tool_name == READ and control.hold:
                                # The original brain READ has actually returned.
                                # Keep its SDK invocation open at this boundary,
                                # before dispatch/model delivery, until cancelled.
                                control.real_read_returned = True
                                control.entered.set()
                                try:
                                    await control.release.wait()
                                except asyncio.CancelledError:
                                    control.read_cancelled = True
                                    raise
                            return result
                        except Exception as error:
                            failures.append((tool_name, type(error).__name__, str(error)))
                            raise
                    return call
                # Preserve the exact registered sequential callback identity.
                # The SDK schema boundary observes, then calls that callback.
                made.function_schema = replace(tool.function_schema, function=wrap(tool.function, name))
                cloned.tools[name] = made
            observed.append(cloned)
        engine = original(kernel=kernel, toolsets=observed, **kwargs)
        engines.append(engine)
        return engine

    with patch.object(module, "build_engine", build):
        yield engines


def exercise_native_research(schema, root, *, scenario="complete"):
    # The host sweeps retained snapshots on open. Distinct test deployments
    # must have distinct client namespaces, including their prior run history.
    with isolated_schema(schema.url) as private:
        return _exercise(private, root, scenario=scenario)


def _exercise(schema, root, *, scenario):
    if scenario not in ("complete", "bypass:gateway", "bypass:tool", "depth", "guards",
                        "limit:child_models", "limit:root_models", "limit:child_tools",
                        "limit:root_tools", "limit:child_spend", "cancel", "deadline", "failure", "failure:unbilled"):
        raise NotImplementedError(f"04.63 real-brain {scenario} proof is missing")
    client, inputs = _inputs(scenario)
    [ref] = inputs.specs
    observer = ToolCensus()
    failures = []
    control = SimpleNamespace(hold=scenario in ("cancel", "deadline"), real_read_returned=False,
                              read_cancelled=False)
    turns = {True: 0, False: 0}
    wire_costs = {}
    provider, model = client.spec.models["main"].model.split(":", 1)
    prices = client.deploy.providers[provider].models[model].prices
    async def reply(sent):
        # Route by the actual fresh input on the wire, independently of expected
        # run/attempt counts. A refused child request cannot consume root replies.
        parent = b"private parent question" in sent.body
        turns[parent] += 1
        if parent:
            answer = (ToolCall("delegate", {"spec_ref": ref.model_dump(mode="json"), "input": "fresh child question"})
                      if turns[parent] == 1 else Text("Parent done."))
        elif turns[parent] == 1:
            answer = ToolCall(READ, {})
        else:
            answer = Error(400, "scripted child failure") if scenario.startswith("failure") else Text(
                "Child reports an untrusted cost of 999999 dollars.")
        if not isinstance(answer, Error):
            [attempt] = sent.attempt_ids
            # Independent wire usage and the deployment's actual integer prices;
            # no gateway pricing helper, child prose, or invented cost/count.
            wire_costs[attempt] = (answer.input_tokens*prices.input + answer.output_tokens*prices.output+999_999)//1_000_000
        return answer
    census = CensusTransport("anthropic", [reply]*4)
    migrate(schema)
    with assembled(client, schema, _research=inputs) as composition:
        [fixture] = [f for f in registered_fixtures(composition) if f.spec.name == "delegate"]
        plan = fixture.plan

        async def run():
            control.entered, control.release = asyncio.Event(), asyncio.Event()
            settings = HostSettings(database_url=schema.url.render_as_string(hide_password=False),
                client_id=CLIENT_ID, artifacts_dir=root / "blobs", client_root=client.root, env="dev")
            principal = Principal(client_id=CLIENT_ID, tenant_id="t1", subject_id="u1", kind=PrincipalKind.USER,
                scopes=SCOPES)
            scope = Scope(client_id=CLIENT_ID, tenant_id="t1")
            async with httpx.AsyncClient(transport=census) as http:
                async with bootstrap(settings, secrets=PlaceholderSecrets()) as host:
                    async with open_kernel(host, client, http_client=http, _research=inputs, _research_plan=plan) as kernel:
                        runtime = kernel.runtime
                        root_id = await runtime.start(principal, "native-session-"+uuid4().hex,
                                                      "private parent question", "native-"+uuid4().hex)
                        worker = Worker(runtime, claim_limit=1, claim_every_s=.02, renew_every_s=.1, drain_s=0)
                        worker.start()
                        try:
                            if scenario == "cancel":
                                await asyncio.wait_for(control.entered.wait(), 15)
                                await runtime.cancel(root_id, principal)
                                await runtime.cancel(root_id, principal)  # repeated API request stays idempotent.
                            async def completed():
                                while True:
                                    result = await runtime.result(root_id, principal)
                                    if result.status.value in ("completed", "failed", "cancelled", "limit_reached", "needs_reconciliation") and not worker.running:
                                        return
                                    await asyncio.sleep(.02)
                            await asyncio.wait_for(completed(), 20)
                        finally:
                            control.release.set()
                            await worker.stop()
                        await Scanner(runtime).scan_once()
                        report = await child_census(runtime._units, scope, root_id, census, observer)
                        async with runtime._units(scope) as uow:
                            runs = (await uow.session.execute(select(tables.runs).where(
                                tables.runs.c.root_run_id == root_id))).mappings().all()
                            reservations = (await uow.session.execute(select(tables.reservations).where(
                                tables.reservations.c.root_run_id == root_id))).mappings().all()
                            operations = (await uow.session.execute(select(tables.operations).where(
                                tables.operations.c.run_id == root_id))).mappings().all()
                            cancellations = (await uow.session.execute(select(tables.outbox_events.c.run_id).where(
                                tables.outbox_events.c.run_id.in_(report.run_ids),
                                tables.outbox_events.c.type == "run.cancelled"))).scalars().all()
                        proof = SimpleNamespace(census=report, reservations=reservations, parent=client.spec,
                            wire_costs=dict(wire_costs),
                            statuses={"root" if row["run_id"] == root_id else "child": row["status"] for row in runs},
                            limit_reasons={"root" if row["run_id"] == root_id else "child": row["limit_reason"] for row in runs},
                            profile_verified=load_profile(client.spec.profile).verified,
                            refusals=tuple(event.reason for event in observer.of(Refused))+
                                     tuple(message for _, _, message in failures),
                            real_read_returned=control.real_read_returned, read_cancelled=control.read_cancelled,
                            cancel_events={"root" if run == root_id else "child": cancellations.count(run)
                                           for run in report.run_ids})
                        if scenario in ("deadline", "failure", "failure:unbilled"):
                            [delegate] = [op for op in operations if op["tool"] == "delegate"]
                            assert delegate["status"] == "succeeded"
                            assert delegate["receipt"]["model_result"] == delegate["receipt"]["destination"]
                            proof.child_receipt = delegate["receipt"]["destination"]
                        if scenario == "guards":
                            child = await kernel.composer.assemble(ref)
                            with pytest.raises(GovernanceBypass, match="no governed run"):
                                await child.engine.model.request([], None, ModelRequestParameters())
                            proof.direct_model_refused = True
                            ctx = RunContext(deps=None, model=child.engine.model, usage=RunUsage(),
                                run_id=report.run_ids[1], tool_call_id="direct-child-call")
                            guarded = False
                            for toolset in child.engine.toolsets:
                                if isinstance(toolset, GuardToolset):
                                    tools = await toolset.get_tools(ctx)
                                    if READ in tools:
                                        with pytest.raises(GuardViolation):
                                            await toolset.call_tool(READ, {}, ctx, tools[READ])
                                        guarded = True
                                        break
                            assert guarded, "actual child engine omitted its READ guard"
                            proof.direct_tool_refused = True
                            proof.requests_after_guard = len(census.requests)
                            proof.bodies_after_guard = len(observer.of(Ran))
                        if scenario.startswith("bypass:"):
                            if scenario == "bypass:gateway":
                                # Actual extra HTTP request, only to the exhausted
                                # offline transport, without a gateway admission.
                                try:
                                    await http.post("https://offline.invalid/v1/messages", json={"model": "bypass"})
                                except AssertionError as error:
                                    assert "census exhausted" in str(error)
                                else:
                                    raise AssertionError("exhausted offline model accepted an unscripted request")
                            else:
                                from brain.kernel import research_what_is_built
                                # Invoke the actual READ while deliberately omitting
                                # dispatch; the independent body mark must expose it.
                                result = await research_what_is_built.fn(SimpleNamespace(prepared=SimpleNamespace(args={})), None)
                                assert result is not None
                                observer.record(Ran(READ, report.run_ids[1], "unadmitted-body"))
                            proof.bypassed = await child_census(runtime._units, scope, root_id, census, observer)
                        return proof

        with _checked_contributions(composition), _observe(observer, failures, control):
            proof = run_async(run())
        proof.plan_released = plan.runtime is plan.policy is plan._owner is None
        return proof
