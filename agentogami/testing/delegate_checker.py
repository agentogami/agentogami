"""04.63 current-fixture F3 checker; design8.3/8.4,10.4,12.5.

Proposal only until owner approval. Reuses the reviewed native probe; never
accepts a previously captured report or caller-supplied evidence as certification.
"""
import asyncio
from dataclasses import replace
from types import SimpleNamespace

from sqlalchemy import select

from agentogami.contracts import LookupFound, RunStatus, Scope
from agentogami.hosts.scanner import Scanner
from agentogami.hosts.worker import Worker
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.census.children import child_census
from agentogami.testing.delegate_fixture import DelegateLostResponseFixture
from agentogami.testing.reference.harness import FINAL_ANSWER, ReferenceKernel
from agentogami.testing.fixture_harness import fixture_setup


def delegate_lost_response(composition, schema, fixture, *, cancel):
    from agentogami.testing.lost_response import (_checked_contributions, registered_fixtures,
        ToolLostResponseEvidence, _PROOF_AUTHORITY, _proof_facts)
    assert type(fixture) is DelegateLostResponseFixture
    assert any(item is fixture for item in registered_fixtures(composition))
    plan = fixture.plan
    assert plan.parent_ref == composition.spec_ref and plan.parent == composition.client.spec
    assert plan._fixture is fixture and plan._tool[1].function is fixture.callback
    assert plan.runtime is None, 'certification requires a fresh host'
    harness = ReferenceKernel(schema, client=composition.client,
                              catalog=composition.composer._catalog, _research_plan=plan)
    # Exact pins include the client ID; do not rewrite or repin them for a test.
    harness.client_id = plan.parent_ref.client_id
    token = next((token for token in composition.client.deploy.identity.tokens
                  if token.kind.value == 'user'), None)
    assert token is not None, 'native delegate proof requires an explicit offline user'
    from agentogami.kernel.policy import principal_for
    harness.principal = principal_for(harness.client_id, token.account, token.user,
        granted=token.scopes, roles=token.roles, spec=plan.parent.policy, kind=token.kind)
    child_ref = plan.config.allowed_specs[0]
    child_calls = ()  # one genuine child model turn; other child tools remain separately covered.

    def child_started(child):
        assert child not in harness._scripts, 'delegate attempted another child start'
        harness._scripts[child] = child_calls

    async def after_terminal(deps, child, receipt):
        if cancel:
            # Fresh independent host, same trusted snapshots, no fixture rebinding.
            async with open_kernel(active['kernel'].host, composition.client,
                    http_client=active['kernel'].http_client, clock=harness.clock,
                    _research=plan.inputs) as remote:
                await remote.runtime.cancel(deps.identity.run_id, harness.principal)

    active = {}
    with fixture_setup(fixture, observer=harness.census, child_started=child_started,
                       after_terminal=after_terminal) as case:
        async def scenario(kernel):
            active['kernel'] = kernel
            assert kernel._research_plan is plan
            surface = kernel.composer._assembled_surface(kernel.spec_ref)
            assert surface.callbacks['delegate'] is fixture.callback
            assert any(item is fixture for item in surface.fixtures)
            fresh = SimpleNamespace(bindings=surface.tools, composer=kernel.composer, spec_ref=kernel.spec_ref)
            assert any(item is fixture for item in registered_fixtures(fresh))
            assert case.probe is not None and case.probe.runtime is kernel.runtime
            args = {'spec_ref': child_ref.model_dump(mode='json'), 'input': 'native F3 child input'}
            root = await harness._admit(kernel, 'native delegate F3 parent', (('delegate', args),), None)
            # Same real single-slot worker boundary as the reviewed native cases.
            class ObservedWorker(Worker):
                max_parallel = 0
                def _launch(self, lease, *, slot=None):
                    super()._launch(lease, slot=slot)
                    self.max_parallel = max(self.max_parallel, len(self._slot_owners))
            worker = ObservedWorker(kernel.runtime, claim_limit=1, claim_every_s=.02,
                                    renew_every_s=.05, drain_s=0)
            worker.start()
            try:
                async def completed():
                    while ((await kernel.runtime.result(root, harness.principal)).status not in {
                            RunStatus.COMPLETED, RunStatus.CANCELLED, RunStatus.FAILED,
                            RunStatus.NEEDS_RECONCILIATION, RunStatus.LIMIT_REACHED} or worker.running):
                        await asyncio.sleep(.02)
                await asyncio.wait_for(completed(), 15)
            finally:
                await worker.stop()
            assert worker.max_parallel == 1
            await Scanner(kernel.runtime, reconcile=kernel.recovery.reconcile_admitted).scan_once()
            probe = case.probe
            assert [kind for kind, key in probe.calls] == ['send', 'lookup']
            assert len({key for kind, key in probe.calls}) == 1
            [child] = probe.children
            [witness] = probe.witnesses
            assert witness == {'child_run_id': child, 'status': 'completed',
                'output': FINAL_ANSWER, 'partial': None, 'limit_reason': None, 'unresolved_operations': []}
            assert probe.lookup_answers == [LookupFound(receipt=witness)]
            assert await kernel.runtime._lookup_child(harness.client_id, probe.calls[0][1]) == LookupFound(receipt=witness)
            async with kernel.host.engine.connect() as connection:
                operations = (await connection.execute(select(tables.operations).where(
                    tables.operations.c.client_id == harness.client_id,
                    tables.operations.c.run_id == root))).mappings().all()
                children = (await connection.execute(select(tables.runs).where(
                    tables.runs.c.client_id == harness.client_id,
                    tables.runs.c.parent_run_id == root))).mappings().all()
                requests = (await connection.execute(select(tables.run_requests).where(
                    tables.run_requests.c.client_id == harness.client_id,
                    tables.run_requests.c.run_id == child))).mappings().all()
                steps = (await connection.execute(select(tables.outbox_events).where(
                    tables.outbox_events.c.client_id == harness.client_id,
                    tables.outbox_events.c.run_id == root,
                    tables.outbox_events.c.type == 'operation.attempt')
                    .order_by(tables.outbox_events.c.seq))).mappings().all()
            [operation] = operations
            assert [row['run_id'] for row in children] == [child] and len(requests) == 1
            assert operation['status'] == 'succeeded' and operation['receipt']['destination'] == witness
            assert [row['payload'].get('purpose', 'tool') for row in steps] == ['tool', 'lookup']
            transports = list(harness._transports.values())
            captured = SimpleNamespace(requests=[request for transport in transports for request in transport.requests], labels={})
            report = await child_census(kernel.host.units, Scope(client_id=harness.client_id,
                tenant_id=harness.principal.tenant_id), root, captured, harness.census)
            assert report.mismatches() == [], report.mismatches()
            assert len(report.run_ids) == 2 and report.invocations == {'delegate': 1}
            assert len(report.attempts_by_run[child]) == 1
            assert len(report.attempts_by_run[root]) == (1 if cancel else 2)
            requests_count = 2 if cancel else 3
            assert report.model.summary() == f'HTTP requests {requests_count}, reservations {requests_count}, mismatches 0'
            assert report.root_held == report.child_held[child] == 0
            assert report.allocations[child] == ('settled', 0, 0)
            result = await kernel.runtime.result(root, harness.principal)
            assert result.status is (RunStatus.CANCELLED if cancel else RunStatus.COMPLETED)
            ids = tuple(row['attempt_id'] for row in steps)
            assert len(set(ids)) == len(ids) == 2
            proof = ToolLostResponseEvidence(fixture.spec.effect.name, operation['status'],
                tuple(kind for kind, key in probe.calls), 1, ids, root,
                result.status.value, cancel, composition, fixture)
            # This is minted only after this exact fresh host's actual fixture.
            return replace(proof, _seal=(_PROOF_AUTHORITY, _proof_facts(proof)))

        with _checked_contributions(composition):
            return harness._drive(scenario)
