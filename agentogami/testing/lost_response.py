"""03.14 tool-bound F3 certification (design 8.3/8.4, B3/I7).

The destination transport is substituted; declared offline fixture identities
may also replace the temporary harness client's identity. This certifies tools,
not real deployment authorization. The checked tool, its resource resolver,
outcome lookup, runtime, policy, dispatch and Postgres remain real.
This drives one in-process recovery cycle, not 03.16's scanner.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field, replace
from typing import Any

from sqlalchemy import select

from agentogami.contracts import EffectClass, Principal, PrincipalKind, RunStatus, ToolSpec
from agentogami.kernel.compose import IdentitySpec
from agentogami.kernel.compose.composer import _tool_authority
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.dispatch.ledger import TokenLedger
from agentogami.kernel.dispatch.prepare import canonical_args
from agentogami.kernel.policy.decisions import ApprovalDecisions
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.census import Minted, Redeemed
from agentogami.testing.fakes.connector import FakeConnector, ResponseLost
from agentogami.testing.reference.harness import ReferenceKernel
from agentogami.testing.native_fixture import NativeToolLostResponseFixture
from agentogami.testing.task_fixture import TaskLostResponseFixture
from agentogami.testing.schedule_fixture import ScheduleLostResponseFixture
from agentogami.testing.verification_fixture import VerificationLostResponseFixture
from agentogami.testing.delegate_fixture import DelegateLostResponseFixture
from agentogami.testing.pr_fixture import PrLostResponseFixture
from agentogami.testing.knowledge_fixture import KnowledgeLostResponseFixture
from agentogami.testing.skill_fixture import SkillLostResponseFixture
from agentogami.testing.woocommerce_fixture import WooLostResponseFixture
from agentogami.testing.email_fixture import EmailLostResponseFixture
from agentogami.testing.quality_fixture import QualityLostResponseFixture
from agentogami.testing.quality_evaluation_fixture import EvaluationLostResponseFixture
from agentogami.testing.fixture_harness import fixture_setup, harnessed_types

_PROOF_AUTHORITY = object()


@dataclass(frozen=True)
class ToolLostResponseFixture:
    """Reviewed inputs and transport substitution for exactly one live callback.

    Attach to ToolBinding.fixtures or CapabilityParts.fixtures. ``callback`` is
    the registered body (a toolset's call_tool for MCP), never a replacement body.
    ``bind`` installs the supplied destination at the adapter's transport seam.
    The principal/reviewer must exist in the trusted offline deployment. An
    explicit ``identity`` supplies reviewed offline actors only to this proof's
    temporary harness client. It certifies tools, never a customer deployment's
    authorization. None preserves the selected deployment's identity unchanged.
    """
    spec: ToolSpec
    callback: Callable[..., Any]
    args: Mapping[str, Any]
    resource_key: str
    payload: Any
    bind: Callable[[Any], AbstractContextManager[None]]
    principal: Principal
    reviewer: Principal | None = None
    native_destination: object = None
    identity: IdentitySpec | None = None
    # Actual governed READ turns before a write whose preparation needs them.
    # Empty preserves every existing fixture's script and census unchanged.
    prelude: tuple[tuple[str, Mapping[str, Any]], ...] = ()
    authenticated_human: bool = False
    # Optional trusted host binding; native_destination remains the independently
    # observed destination. None preserves every existing fixture unchanged.
    client_deps: object = None

    def __post_init__(self):
        if (type(self.authenticated_human) is not bool or
                (self.authenticated_human and self.principal.kind is not PrincipalKind.USER)):
            raise ValueError("authenticated_human requires an explicit USER fixture and strict bool")


@dataclass(frozen=True)
class ToolLostResponseEvidence:
    mode: str
    status: str
    calls: tuple[str, ...]
    effects: int
    attempt_ids: tuple[str, ...]
    run_id: str
    result_status: str
    cancelled: bool
    _composition: object = field(repr=False, compare=False)
    _fixture: ToolLostResponseFixture | NativeToolLostResponseFixture | DelegateLostResponseFixture = field(repr=False, compare=False)
    _seal: object = field(default=None, repr=False, compare=False)


def _proof_facts(proof):
    return (id(proof._composition), id(proof._fixture), proof.mode, proof.status, proof.calls,
            proof.effects, proof.attempt_ids, proof.run_id, proof.result_status, proof.cancelled)


def checked_evidence(proof: ToolLostResponseEvidence) -> bool:
    """A checker-minted, unchanged proof; public data alone never certifies a tool.

    This is the same trusted-module boundary as the other testing ports, not a
    sandbox against Python code deliberately reaching private module authority.
    """
    return proof._seal == (_PROOF_AUTHORITY, _proof_facts(proof))


def registered_fixtures(composition) -> tuple[ToolLostResponseFixture | NativeToolLostResponseFixture | DelegateLostResponseFixture, ...]:
    """Require complete, unique evidence for the actual checked write surface."""
    engine = getattr(composition, "engine", None)
    complete, _ = composition.composer._assembled_tools(composition.spec_ref, engine=engine)
    assert tuple(composition.bindings) == complete, "lost-response composition omitted checked tool authority"
    declarations = {tool.name: tool for tool in composition.bindings
                    if tool.effect.value.startswith("write_")}
    fixtures, callbacks = composition.composer._assembled_fixtures(composition.spec_ref, engine=engine)
    found = {}
    for fixture in fixtures:
        assert type(fixture) in (ToolLostResponseFixture, NativeToolLostResponseFixture, TaskLostResponseFixture, ScheduleLostResponseFixture, VerificationLostResponseFixture, DelegateLostResponseFixture, PrLostResponseFixture, KnowledgeLostResponseFixture, SkillLostResponseFixture, WooLostResponseFixture, EmailLostResponseFixture, QualityLostResponseFixture, EvaluationLostResponseFixture), "invalid lost-response fixture declaration"
        name = fixture.spec.name
        assert name in declarations, f"{name}: orphan lost-response fixture"
        assert name not in found, f"{name}: duplicate lost-response fixture"
        assert fixture.spec == declarations[name], f"{name}: lost-response fixture declaration differs"
        assert callbacks.get(name) == fixture.callback, f"{name}: lost-response fixture callback differs"
        if type(fixture) in (NativeToolLostResponseFixture, TaskLostResponseFixture, ScheduleLostResponseFixture, VerificationLostResponseFixture, DelegateLostResponseFixture, PrLostResponseFixture, KnowledgeLostResponseFixture, SkillLostResponseFixture, WooLostResponseFixture, EmailLostResponseFixture, QualityLostResponseFixture, EvaluationLostResponseFixture):
            assert (callable(fixture.setup) if type(fixture) is NativeToolLostResponseFixture
                    else type(fixture) in harnessed_types()), f"{name}: missing native fixture setup"
        else:
            assert fixture.resource_key, f"{name}: missing fixture resource key"
        found[name] = fixture
    for name in declarations:
        assert name in found, f"{name}: missing lost-response fixture"
    return tuple(found[name] for name in sorted(found))


@contextmanager
def _checked_contributions(composition, *, mcp_outbound=None):
    """Reassemble the checked executables with fresh runtime guards and state.

    Like ReferenceKernel._engine_seam, substitute only construction inputs.
    Retain the whole checked binding, including resource/lookup and toolset
    transport closures; a second descriptor build cannot stand in for it.
    No checked engine, registry, token ledger or dispatch guard is reused.
    """
    from agentogami.kernel.compose import composer as module
    root_surface = composition.composer._assembled_surface(composition.spec_ref, engine=composition.engine)
    surfaces = {composition.spec_ref.spec_hash: root_surface}
    from contextvars import ContextVar
    from agentogami.kernel.compose.load import spec_hash
    plans = [fixture.plan for fixture in root_surface.fixtures if type(fixture) is DelegateLostResponseFixture]
    for plan in plans:
        for ref in plan.inputs.specs:
            surfaces[ref.spec_hash] = composition.composer._assembled_surface(ref)
    selected = ContextVar('checked-native-surface', default=root_surface)

    class CurrentSurface:
        def __getattr__(self, name):
            return getattr(selected.get(), name)

    surface = CurrentSurface()
    original_register, original_assemble = module.Composer.register, module.Composer.assemble

    async def register(composer, spec):
        digest = spec_hash(spec)
        assert digest in surfaces, 'runtime registered an unchecked snapshot'
        token = selected.set(surfaces[digest])
        try:
            return await original_register(composer, spec)
        finally:
            selected.reset(token)

    async def assemble(composer, ref):
        assert ref.spec_hash in surfaces and (not plans or surfaces[ref.spec_hash].ref == ref), 'runtime assembled an unchecked pin'
        token = selected.set(surfaces[ref.spec_hash])
        try:
            return await original_assemble(composer, ref)
        finally:
            selected.reset(token)

    collect, build = module.collect_bindings, module.build_parts
    mcp_build, mcp_register = module.build_toolset, module.register_mcp_tools
    from agentogami.adapters.mcp import PinnedToolset
    from agentogami.adapters.mcp.schema import mcp_prefixed_tool_name
    mcp_toolsets = {(saved.ref.spec_hash, callback.__self__._source.id): callback.__self__
                   for saved in surfaces.values() for callback in saved.callbacks.values()
                   if type(getattr(callback, "__self__", None)) is PinnedToolset}
    mcp_checks = {server: toolset.client._dispatch_check for server, toolset in mcp_toolsets.items()}
    runtime_checks = {server: {} for server in mcp_toolsets}
    original_redeem = TokenLedger.redeem
    redemptions = []

    def observe_redemption(ledger, key, name, args):
        # Observe only successful real guard checks. SDK kwargs may already
        # contain typed values/defaults; fixture input and wire payload remain
        # independent inputs, never the oracle for these admitted arguments.
        result = original_redeem(ledger, key, name, args)
        redemptions.append((ledger, key, name, result[0], result[1], canonical_args(args)))
        return result

    def bindings(modules, *, _client_root):
        assert _client_root == composition.client.root, 'runtime client root changed'
        snapshots = {composition.spec_ref.spec_hash: composition.client.spec}
        for plan in plans:
            snapshots.update({ref.spec_hash: spec for ref, spec in plan.inputs.specs.items()})
        assert tuple(modules) == tuple(snapshots[surface.ref.spec_hash].tools.modules), 'runtime modules changed'
        return list(surface.module_bindings)

    def parts(checked, **kwargs):
        assert set(checked) == set(surface.parts), "runtime capabilities changed"
        retained = dict(surface.parts)
        if 'ver' in retained:
            assert retained['ver'].verifier is composition.composer._verification
            assert kwargs.get('verification') is not None
            # Preserve the exact checked callbacks/fixtures; only the private
            # host reader is rebound to this runtime's units and run fence.
            retained['ver'] = retained['ver'].model_copy(update={'verifier':kwargs['verification']})
        return retained

    async def mcp_tools(binding, *, server_id, allow, dispatch_check, **kwargs):
        server_key = (surface.ref.spec_hash, server_id)
        assert server_key in mcp_toolsets, "runtime MCP server changed"
        toolset = mcp_toolsets[server_key]
        assert dict(allow) == dict(toolset._allow), "runtime MCP declarations changed"
        assert binding == composition.client.deploy.mcp[server_id], "runtime MCP destination changed"
        # Keep the checked callback/transport/lookup, but bind it to this
        # runtime's fresh ledger and admission. No checked guard is reused.
        from functools import partial
        from agentogami.kernel.dispatch.guard import _OUTBOUND
        from agentogami.kernel.compose.mcp import outbound_arguments
        from agentogami.contracts import GuardViolation
        assert isinstance(dispatch_check, partial) and dispatch_check.func is outbound_arguments
        ledger = dispatch_check.args[0]
        runtime_checks[server_key][ledger] = dispatch_check

        def checked(name, args):
            permit = _OUTBOUND.get()
            check = None if permit is None else runtime_checks[server_key].get(permit.ledger)
            if check is None:
                raise GuardViolation("MCP certification requires its fresh runtime dispatch guard")
            outbound = check(name, args)
            if mcp_outbound is not None:
                mcp_outbound(name, dict(args), dict(outbound), authorized_action(), permit)
            return outbound
        toolset.client._dispatch_check = checked
        return toolset

    def mcp_declarations(registry, servers, *, toolsets, client_servers=frozenset()):
        # client_servers is already baked into the saved surface's declarations (ask_every_call).
        names = {mcp_prefixed_tool_name(server, raw) for server, configured in servers.items()
                 for raw in configured.allow}
        declarations = tuple(tool for tool in surface.tools if tool.name in names)
        assert {tool.name for tool in declarations} == names, "runtime MCP authority changed"
        for tool in declarations:
            registry.register(tool, surface.callbacks[tool.name])
        return declarations

    module.collect_bindings, module.build_parts = bindings, parts
    module.build_toolset, module.register_mcp_tools = mcp_tools, mcp_declarations
    TokenLedger.redeem = observe_redemption
    if plans:
        module.Composer.register, module.Composer.assemble = register, assemble
    try:
        yield redemptions
    finally:
        TokenLedger.redeem = original_redeem
        module.Composer.register, module.Composer.assemble = original_register, original_assemble
        module.collect_bindings, module.build_parts = collect, build
        module.build_toolset, module.register_mcp_tools = mcp_build, mcp_register
        for server, toolset in mcp_toolsets.items():
            toolset.client._dispatch_check = mcp_checks[server]


# Ported from hermes-agent@0a374d167424cdc730ce9761368b62255b551e58
# tests/conformance/persistence/test_cell5_delivery_outbox_exactly_once.py:JournalAdapter
# (with changes): acceptance precedes reply loss; the destination's journal is
# ground truth. Governed per-class attempts replace Hermes's marked redelivery.
def lost_response(composition, schema, fixture: ToolLostResponseFixture | NativeToolLostResponseFixture | DelegateLostResponseFixture, *,
                  cancel: bool = False, unreadable: bool = False) -> ToolLostResponseEvidence:
    """Exercise the checked callback; native setup is lazy and keeps real storage."""
    assert any(item is fixture for item in registered_fixtures(composition)), "fixture is not from this assembly"
    if type(fixture) is EvaluationLostResponseFixture:
        assert not unreadable, 'evaluation lookup uses the exact scoped durable journal'
        from agentogami.testing.quality_evaluation import evaluation_lost_response
        return evaluation_lost_response(composition,schema,fixture,cancel=cancel)
    if type(fixture) is WooLostResponseFixture:
        from agentogami.testing.woocommerce_lost_response import woocommerce_lost_response
        return woocommerce_lost_response(composition, schema, fixture, cancel=cancel, unreadable=unreadable)
    if type(fixture) is QualityLostResponseFixture:
        assert not unreadable, 'quality uses its exact durable namespace receipt'
        from agentogami.testing.quality import quality_lost_response
        return quality_lost_response(composition,schema,fixture,cancel=cancel)
    if type(fixture) is SkillLostResponseFixture:
        assert not unreadable, 'skill publication requires its exact immutable receipt observation'
        from agentogami.testing.skills import skill_lost_response
        return skill_lost_response(composition, schema, fixture, cancel=cancel)
    if type(fixture) is PrLostResponseFixture:
        assert not unreadable, 'PR proof requires its exact destination receipt observation'
        from agentogami.testing.pr_native import pr_lost_response
        return pr_lost_response(composition, schema, fixture, cancel=cancel)
    if type(fixture) is KnowledgeLostResponseFixture:
        assert not unreadable, "knowledge uses independently witnessed durable job publication"
        from agentogami.testing.knowledge_lost_response import knowledge_lost_response
        return knowledge_lost_response(composition, schema, fixture, cancel=cancel)
    if type(fixture) is DelegateLostResponseFixture:
        assert not unreadable, "delegate proof requires its real original child lookup"
        if fixture.spec.name == "deep_search":
            from agentogami.testing.deep_search_native import deep_search_lost_response
            return deep_search_lost_response(composition, schema, fixture, cancel=cancel)
        from agentogami.testing.delegate_checker import delegate_lost_response
        return delegate_lost_response(composition, schema, fixture, cancel=cancel)
    if type(fixture) is ScheduleLostResponseFixture:
        assert not unreadable, "schedule writes use their durable namespace transaction"
        from agentogami.testing.schedule_lost_response import schedule_lost_response
        return schedule_lost_response(composition, schema, fixture, cancel=cancel)
    if type(fixture) is VerificationLostResponseFixture:
        assert not unreadable, "verification uses its real namespace transaction"
        from agentogami.testing.verification_lost_response import verification_lost_response
        return verification_lost_response(composition,schema,fixture,cancel=cancel)
    if type(fixture) is TaskLostResponseFixture:
        assert not unreadable, "task writes use their durable transaction, not a remote status transport"
        from agentogami.testing.task_lost_response import task_lost_response
        return task_lost_response(composition, schema, fixture, cancel=cancel)
    if type(fixture) is NativeToolLostResponseFixture:
        with fixture_setup(fixture) as current:
            assert type(current) is ToolLostResponseFixture and current.native_destination is not None
            assert current.spec == fixture.spec and current.callback == fixture.callback
            assert current.resource_key, "native fixture has no bound resource"
            return _lost_response(composition, schema, fixture, current, cancel=cancel, unreadable=unreadable)
    assert not unreadable, "unreadable status is a native destination precaution"
    return _lost_response(composition, schema, fixture, fixture, cancel=cancel)


def _checked_prelude(composition, current):
    declarations = {tool.name: tool for tool in composition.bindings}
    result = []
    for name, args in current.prelude:
        declared = declarations.get(name)
        assert declared is not None and declared.effect is EffectClass.READ, "prelude requires declared READ"
        result.append((name, dict(args)))
    return tuple(result)


def _lost_response(composition, schema, fixture, current, *, cancel=False, unreadable=False):
    """Prove F3 on the registered tool, optionally cancelling before recovery.

    Cancellation uses a second real host runtime, like a remote cancelling host:
    it commits the durable flag without signalling this worker's local task.
    Dispatch then observes the flag in its existing governed follow-up seam.
    """
    native = current.native_destination
    client_deps = native if current.client_deps is None else current.client_deps
    prelude = _checked_prelude(composition, current)
    client = composition.client
    if current.identity is not None:
        client = replace(client, deploy=client.deploy.model_copy(update={"identity": current.identity}))
    harness = ReferenceKernel(schema, client=client, catalog=composition.composer._catalog,
                              client_deps=client_deps)
    if current.client_deps is not None:
        # Explicit host-bound fixtures create their destination for this exact
        # unique offline client. Preserve that authority through the real host.
        harness.client_id = current.principal.client_id
    harness.principal = current.principal.model_copy(update={"client_id": harness.client_id})
    harness.operator = harness.operator.model_copy(update={"tenant_id": harness.principal.tenant_id})
    destination = FakeConnector(fixture.spec.effect.name) if native is None else native
    if native is not None:
        native.unreadable = unreadable
    destination.lose_next_responses()
    violations: list[str] = []
    physical: list[str] = []
    witnessed: list[str] = []
    caller: list[tuple] = []

    def outbound(name, args, wire, action, permit):
        """Caller-side proof, before the protocol task/remote server boundary."""
        assert permit.used, "MCP outbound permit was not consumed"
        prepared = permit.binding.prepared
        if permit.lookup is None:
            assert action is not None and action.prepared == prepared, "MCP send has no committed caller action"
            injected = set(wire) - set(args)
            assert len(injected) == 1, "MCP send must inject exactly one reference argument"
            assert action.idempotency_key == permit.binding.idempotency_key == wire[next(iter(injected))], "MCP wire key differs"
        else:
            assert (name, wire) == permit.lookup, "MCP lookup permit differs"
        caller.append((name, args, wire, action, permit.key, prepared, permit.lookup, permit.ledger))

    async def scenario(kernel):
        declarations, _ = kernel.composer._assembled_tools(kernel.spec_ref)
        declared = next(tool for tool in declarations if tool.name == fixture.spec.name)
        assert _tool_authority(declared) == _tool_authority(fixture.spec), "runtime tool declaration changed"
        # Construction carries the original checked closures into every runtime
        # assembly, including approval/resume rebuilds and toolset transports.
        from types import SimpleNamespace
        live = SimpleNamespace(bindings=declarations, composer=kernel.composer, spec_ref=kernel.spec_ref)
        checked = next(item for item in registered_fixtures(live) if item.spec.name == declared.name)
        assert checked is fixture, "runtime did not retain the checked fixture"
        if type(fixture) is ToolLostResponseFixture:
            assert (dict(current.args), current.resource_key, current.payload, current.principal, current.reviewer) == (
                dict(fixture.args), fixture.resource_key, fixture.payload, fixture.principal, fixture.reviewer
            ), "runtime fixture inputs changed"
        script = (*prelude, (declared.name, dict(current.args)))
        if current.authenticated_human:
            from uuid import uuid4
            run_id = await kernel.runtime._start_authenticated(harness.principal,
                "fixture-" + uuid4().hex, "certify this write's lost response", uuid4().hex)
            harness._scripts[run_id] = script
        else:
            run_id = await harness._admit(kernel, "certify this write's lost response", script, None)

        async def rows(table):
            async with kernel.host.engine.connect() as conn:
                statement = select(table).where(table.c.run_id == run_id)
                if table is tables.outbox_events:
                    statement = statement.order_by(table.c.seq)
                return list((await conn.execute(statement)).mappings())

        async def witness(kind, key, payload=None):
            # A fresh connection sees the durable frontier and attempt BEFORE
            # every destination call. Hidden adapter retries fail this census.
            physical.append(kind)
            try:
                [operation] = await rows(tables.operations)
                attempts = [row for row in await rows(tables.outbox_events) if row["type"] == "operation.attempt"]
                [frontier] = [row for row in await rows(tables.message_tool_calls)
                              if row["tool_call_id"] == operation["tool_call_id"]]
                [run] = await rows(tables.runs)
                minted = [event for event in harness.census.of(Minted) if event.tool_name == declared.name]
                redeemed = [event for event in harness.census.of(Redeemed) if event.tool_name == declared.name]
                assert len(attempts) == len(physical), "destination call lacks its own committed attempt"
                assert len(minted) == len(redeemed) == len(physical), "destination call lacks its own redeemed token"
                assert minted[-1].token == redeemed[-1].token and minted[-1].token not in witnessed, "token reused"
                witnessed.append(minted[-1].token)
                assert operation["status"] == "admitted" and operation["generation"] == run["generation"]
                assert frontier["tool_call_id"] == operation["tool_call_id"] and frontier["tool_name"] == declared.name
                assert operation["tool"] == declared.name and operation["tool_version"] == declared.version
                assert operation["effect"] == declared.effect.value
                [observed] = [item for item in redemptions if item[3] == minted[-1].token]
                ledger, call_key, name, token, binding, actual_args = observed
                assert name == declared.name and call_key == (minted[-1].run_id, operation["tool_call_id"])
                assert call_key == (redeemed[-1].run_id, redeemed[-1].tool_call_id), "redeemed call differs"
                prepared = binding.prepared
                assert prepared.call_key == (run_id, operation["tool_call_id"]) and prepared.op_id == operation["op_id"]
                assert prepared.digest == operation["digest"] == minted[-1].digest, "redeemed digest differs"
                assert operation["args"] == actual_args == prepared.model_dump(mode="json")["args"], "redeemed arguments differ"
                if kind == "send":
                    assert binding.idempotency_key == key, "redeemed reference differs"
                assert operation["resource_key"] == current.resource_key, "resource mapping differs"
                assert key == operation["idempotency_key"], "destination did not receive the operation's reference"
                if kind == "send":
                    from agentogami.adapters.mcp import PinnedToolset
                    if type(getattr(current.callback, "__self__", None)) is not PinnedToolset:
                        action = authorized_action()
                        assert action is not None and action.prepared.op_id == operation["op_id"], "send has no governed action"
                    assert payload == current.payload, "destination argument mapping differs"
                from agentogami.adapters.mcp import PinnedToolset
                if type(getattr(current.callback, "__self__", None)) is PinnedToolset:
                    # Server tasks cannot see caller ContextVars. Correlate the
                    # genuine caller-side action/consumed permit with this
                    # independent server-side committed-row/token census.
                    assert len(caller) == len(physical), "MCP call lacks its caller-side outbound proof"
                    name, args, wire, action, call_key, prepared, lookup_binding, outbound_ledger = caller[-1]
                    # Ledger keys use the SDK run id; PreparedAction.op_id is
                    # the stable logical-run binding across approval resumes.
                    assert call_key == (minted[-1].run_id, operation["tool_call_id"]), "MCP caller token key differs"
                    assert outbound_ledger is ledger, "MCP caller ledger differs"
                    assert prepared.op_id == operation["op_id"] and prepared.digest == operation["digest"], "MCP caller action differs"
                    if kind == "send":
                        assert name == declared.name and args == dict(current.args) and lookup_binding is None
                        assert action.idempotency_key == key
                    else:
                        assert lookup_binding == (name, wire) and list(wire.values()) == [key]
                assert all(event["op_id"] == operation["op_id"] for event in attempts)
            except AssertionError as error:
                violations.append(str(error) or "destination binding differs")
                raise

        async def cancel_remote():
            async with open_kernel(kernel.host, kernel.client, http_client=kernel.http_client,
                                   clock=harness.clock, client_deps=client_deps, products=kernel._products) as remote:
                await remote.runtime.cancel(run_id, harness.principal)

        send, lookup = ((destination.send, destination.lookup_outcome) if native is None else
                        (destination.execute, destination.lookup))

        async def sending(payload, *, key=None):
            await witness("send", key, payload)
            try:
                return await send(payload, key=key)
            except ResponseLost:
                if cancel:
                    await cancel_remote()
                raise

        async def looking(key):
            await witness("lookup", key)
            return await lookup(key)

        if native is None:
            destination.send, destination.lookup_outcome = sending, looking
        else:
            # The native callback remains unchanged. Its actual blocking
            # destination runs in a worker thread; inspect committed rows on
            # the owning selector loop before delegating the real operation.
            loop = asyncio.get_running_loop()
            def native_send(action, **kwargs):
                asyncio.run_coroutine_threadsafe(witness("send", action.idempotency_key,
                    dict(action.prepared.args)), loop).result()
                try:
                    return send(action, **kwargs)
                except ResponseLost:
                    if cancel:
                        asyncio.run_coroutine_threadsafe(cancel_remote(), loop).result()
                    raise
            def native_lookup(key):
                asyncio.run_coroutine_threadsafe(witness("lookup", key), loop).result()
                return lookup(key)
            destination.execute, destination.lookup = native_send, native_lookup
        with current.bind(destination):
            [lease] = await kernel.runtime.claim("lost-response-fixture", 1)
            await kernel.runtime.execute(lease)
            approvals = await rows(tables.approvals)
            if approvals:
                assert current.reviewer is not None, "fixture needs a trusted reviewer for its approval"
                reviewer = current.reviewer.model_copy(update={"client_id": harness.client_id})
                decisions = ApprovalDecisions(kernel.host.units, kernel.composer._authority,
                    tools=declarations, clock=harness.clock, approvals_decided=kernel.runtime.approvals_decided)
                for approval in approvals:
                    await decisions.decide(approval["approval_id"], reviewer, "approve", approval["revision"])
                [lease] = await kernel.runtime.claim("lost-response-fixture", 1)
                await kernel.runtime.execute(lease)
        assert not violations, "; ".join(violations)
        [operation] = await rows(tables.operations)
        attempts = [row for row in await rows(tables.outbox_events) if row["type"] == "operation.attempt"]
        result = await kernel.runtime.result(run_id, harness.principal)
        # READ preludes are actual guarded calls, with their own minted and
        # redeemed tokens, persisted frontier and ordinary budget accounting.
        for name in {name for name, _ in prelude}:
            count = sum(item == name for item, _ in prelude)
            minted_reads = [item for item in harness.census.of(Minted) if item.tool_name == name]
            redeemed_reads = [item for item in harness.census.of(Redeemed) if item.tool_name == name]
            assert len(minted_reads) == len(redeemed_reads) == count, "prelude READ was not governed"
            assert {item.token for item in minted_reads} == {item.token for item in redeemed_reads}
            assert len([row for row in await rows(tables.message_tool_calls)
                        if row["tool_name"] == name]) == count, "prelude READ frontier missing"
        kinds = tuple(call.kind for call in destination.calls)
        expected = (("send", "lookup") if declared.effect is EffectClass.WRITE_RECONCILABLE else
                    ("send", "send") if declared.effect is EffectClass.WRITE_IDEMPOTENT and not cancel else ("send",))
        assert kinds == expected == tuple(physical), "registered tool did not exercise declared F3 recovery"
        assert [(effect.seq, effect.key, effect.payload) for effect in destination.effects] == [
            (1, operation["idempotency_key"], current.payload)], (
            "lost-response recovery did not apply exactly one destination effect"
        )
        status = "unknown" if unreadable or declared.effect is EffectClass.WRITE_UNSAFE or (
            cancel and declared.effect is EffectClass.WRITE_IDEMPOTENT) else "succeeded"
        if status == "unknown" and unreadable and declared.contained:
            # A contained tool whose lookup cannot tell is a failed call the run goes on from, never sent again
            status = "failed"
        assert operation["status"] == status, "declared recovery did not classify the operation"
        ids = tuple(row["attempt_id"] for row in attempts)
        assert len(ids) == len(set(ids)) == len(kinds), "recovery attempts do not match destination invocations"
        assert all(row["op_id"] == operation["op_id"] for row in attempts)
        assert tuple(row["payload"].get("purpose", "tool") for row in attempts).count("lookup") == kinds.count("lookup")
        if status == "unknown":
            assert operation["op_id"] in result.unresolved_operations
            assert result.status is RunStatus.NEEDS_RECONCILIATION
            if unreadable:
                native.restore_status()
            # Existing admission/resource index must also block a different run.
            blocked_id = await harness._admit(kernel, "same resource remains blocked",
                                             ((declared.name, dict(current.args)),), None)
            with current.bind(destination):
                [blocked] = await kernel.runtime.claim("lost-response-fixture", 1)
                await kernel.runtime.execute(blocked)
                async with kernel.host.engine.connect() as conn:
                    pending = list((await conn.execute(select(tables.approvals).where(
                        tables.approvals.c.run_id == blocked_id, tables.approvals.c.status == "pending"))).mappings())
                for approval in pending:
                    await decisions.decide(approval["approval_id"], reviewer, "approve", approval["revision"])
                if pending:
                    [blocked] = await kernel.runtime.claim("lost-response-fixture", 1)
                    await kernel.runtime.execute(blocked)
            async with kernel.host.engine.connect() as conn:
                blocked_attempts = (await conn.execute(select(tables.outbox_events.c.event_id).where(
                    tables.outbox_events.c.run_id == blocked_id, tables.outbox_events.c.type == "operation.attempt"))).all()
                blocked_messages = (await conn.execute(select(tables.messages.c.payload).where(
                    tables.messages.c.run_id == blocked_id))).scalars().all()
            assert not blocked_attempts and tuple(call.kind for call in destination.calls) == kinds, "unknown resource admitted another effect"
            assert "resource is blocked pending reconciliation" in str(blocked_messages), "resource blocking was not exercised"
        elif status == "failed":
            assert operation["op_id"] not in result.unresolved_operations
            assert result.status is (RunStatus.CANCELLED if cancel else RunStatus.COMPLETED), "a contained failure stopped the run"
        elif not cancel:
            assert result.status is RunStatus.COMPLETED
        else:
            assert result.status is RunStatus.CANCELLED
        if cancel:
            [stored] = await rows(tables.runs)
            assert stored["cancel_requested"] is True
            assert len([row for row in await rows(tables.outbox_events) if row["type"] == "run.cancel_requested"]) == 1
        proof = ToolLostResponseEvidence(declared.effect.name, status, kinds, len(destination.effects), ids,
            run_id, result.status.value, cancel, composition, fixture)
        return replace(proof, _seal=(_PROOF_AUTHORITY, _proof_facts(proof)))

    with _checked_contributions(composition, mcp_outbound=outbound) as redemptions:
        return harness._drive(scenario)


def check_b3_lost_response(schema) -> tuple[ToolLostResponseEvidence, ...]:
    """Whole B3 reference acceptance, with the same client-facing certification."""
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.reference.writes import fixture_client
    migrate(schema)
    with assembled(fixture_client(), schema) as composition:
        return tuple(lost_response(composition, schema, fixture, cancel=cancel)
                     for fixture in registered_fixtures(composition) for cancel in (False, True))
