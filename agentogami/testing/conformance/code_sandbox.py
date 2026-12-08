"""S1 / catalog evidence (04.08's gate) for the code sandbox, on a client of its own.

The capability is never beside `exec` and needs the operator profile with its trusted execution binding, so the gate
proves it apart (testing/catalog.py), on the reference kernel (ReferenceKernel: the real host wiring, census and
whole-schema writer tripwire) with a sidecar server on this machine (testing/code_sandbox.py). It asserts: the run
completes; write_file and terminal are EXECUTE operations that succeeded with no approval, each keyed by the
conversation; read_file reads the same folder; Chat mode drops the EXECUTE tools; no other control row changed.
"""
from __future__ import annotations

from dataclasses import replace

from pydantic_ai.messages import ToolReturnPart
from sqlalchemy import select

from agentogami.contracts import AgentSpec, RunStatus
from agentogami.kernel.compose import DeploySpec
from agentogami.kernel.policy.scoping import root_scope
from agentogami.kernel.state import tables
from agentogami.testing.census import CensusTransport, Text, ToolCall
from agentogami.testing.conformance.capabilities import CapabilityEvidence, check_control_changes, schema_rows
from agentogami.testing.reference.harness import ReferenceKernel

EXECUTE = frozenset({'terminal', 'execute_code', 'write_file', 'patch'})


def check_code_sandbox_conformance(client, schema) -> CapabilityEvidence:
    from agentogami.adapters.code_sandbox.client import UnixSocket
    from agentogami.hosts.code_sandbox import CodeSandboxHost
    from agentogami.testing.code_sandbox import local_sidecar
    from agentogami.testing.conformance import composition

    raw = client.spec.model_dump(mode='json')
    raw.update(profile='operator', audience='internal',
               capabilities={'code_sandbox': raw['capabilities'].get('code_sandbox', {})})
    deploy = client.deploy.model_dump(mode='json')
    for token in deploy['identity']['tokens']:
        if token['user'] == 'u1':
            token['scopes'] = sorted(set(token['scopes']) | {'tools.execute'})
    alone = replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))
    harness = ReferenceKernel(schema, client=alone, catalog=composition.CATALOG)
    harness.principal = harness.principal.model_copy(update={'scopes': harness.principal.scopes | {'tools.execute'}})

    async def scenario(kernel):
        before = await schema_rows(kernel.host.engine)
        run_id = await harness._admit(kernel, 'exercise the code sandbox', (), None)
        initial = (await kernel.runtime.inspect(run_id, harness.operator)).run
        scope = initial.scope
        budget_keys = frozenset((key.kind.value, key.key, key.period,
                                 '*' if key.kind.value == 'deployment' else harness.principal.tenant_id)
                                for key in kernel.budget.scope_keys(initial))
        tools, owners = kernel.composer._assembled_tools(kernel.spec_ref)
        assert {name for name, owner in owners.items() if owner == 'code_sandbox'} == EXECUTE | {
            'read_file', 'search_files', 'offer_file'}, 'code sandbox runtime declarations changed'
        assert EXECUTE <= scope.allowed_tools
        chat = root_scope(initial.principal, tools, scope.limits, scope.deadline, mode='chat', capability_of=owners)
        assert not (chat.allowed_tools & EXECUTE), 'Chat mode exposed a code sandbox EXECUTE tool'
        harness._transports[run_id] = CensusTransport('anthropic', [
            ToolCall('write_file', {'path': 'c.txt', 'content': 'conformance'}),
            ToolCall('terminal', {'command': 'cat c.txt'}), ToolCall('read_file', {'path': 'c.txt'}),
            Text('Sandbox checked.')], stamp=lambda: harness._stamp(kernel.host.engine))
        result = await harness._to_the_end(kernel, run_id)
        async with kernel.host.engine.connect() as connection:
            operations = (await connection.execute(select(tables.operations).where(
                tables.operations.c.run_id == run_id))).mappings().all()
        return run_id, result, before, await schema_rows(kernel.host.engine), budget_keys, operations

    with local_sidecar() as sidecar:
        harness._code_sandbox = CodeSandboxHost(connector=UnixSocket(sidecar.socket))
        run_id, result, before, after, budget_keys, operations = harness._drive(scenario)
    assert result.status is RunStatus.COMPLETED, f'code sandbox fixture did not complete: {result.status}'
    # The run's own two EXECUTE operations are the only rows outside the run's bookkeeping, asserted exactly below.
    own = {name: {key: row for key, row in after.get(name, {}).items() if row.get('run_id') != run_id}
           for name in ('operations',)}
    check_control_changes(before, {**after, **own}, run_id=run_id, client_id=harness.client_id,
                          tenant_id=harness.principal.tenant_id, budget_keys=budget_keys)
    assert sorted((row['tool'], row['status'], row['effect'], row['approval_id']) for row in operations) == [
        ('terminal', 'succeeded', 'execute', None), ('write_file', 'succeeded', 'execute', None)], operations
    assert len({row['resource_key'] for row in operations}) == 1
    assert all(row['resource_key'].startswith('sandbox:conversation:') for row in operations)
    view, model = harness.tool_census(run_id), harness.model_census(run_id)
    assert len(model.http_requests) == 4 and model.mismatches() == [], 'code sandbox model census differs'
    returns = {part.tool_name: str(part.content) for message in view.messages for part in message.parts
               if isinstance(part, ToolReturnPart)}
    assert 'conformance' in returns['terminal'] and '1|conformance' in returns['read_file'], returns
    return CapabilityEvidence('code_sandbox', run_id, len(model.http_requests), ('read_file', 'terminal', 'write_file'),
        checks=('census', 'trusted binding', 'no approval', 'conversation folder', 'chat drops execute',
                'control isolation'))
