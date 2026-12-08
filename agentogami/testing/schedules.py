"""04.80: explicit offline schedule actors/scripts on the existing real host rig."""

# with changes: explicit schedule actors, arguments and cap_trg rows.
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4
from agentogami.contracts import AgentSpec
from agentogami.kernel.compose import DeploySpec
from agentogami.testing import tasks


def fixture_client():
    client = tasks.fixture_client()
    raw = client.spec.model_dump(mode='json')
    # Internal: the creator also approves in these fixtures ((2) asks a customer audience for not_requester).
    raw.update(name='schedule-fixture', audience='internal', capabilities={'trg': {'idempotency_window_s': 600.0}})
    raw['policy']['approvals'] = {'create_schedule': {'reviewers': {'role': 'supervisor'}}}
    deploy = client.deploy.model_dump(mode='json')
    deploy['identity']['tokens'][0]['scopes'] = ['schedules.read', 'schedules.write']
    return replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))


def harness_for(composition, schema):
    from agentogami.testing.reference.harness import ReferenceKernel
    # Reviewed offline actors certify the exact callbacks, never a customer's
    # deployment permissions. Keep the checked spec/policy/callbacks unchanged.
    client = replace(composition.client, deploy=composition.client.deploy.model_copy(
        update={'identity': fixture_client().deploy.identity}))
    harness = ReferenceKernel(schema, client=client, catalog=composition.composer._catalog)
    harness.principal = harness.principal.model_copy(update={
        'scopes': frozenset({'schedules.read','schedules.write'})})
    return harness


def create_args(harness):
    return {'schedule_id': 'fixture-report-' + uuid4().hex,
        'cadence': {'interval_s': 60.0}, 'timezone': 'UTC', 'prompt': 'Check the quarterly report.',
        'task': None, 'scope': ['list_schedules'], 'missed_policy': 'skip',
        'expires_at': (harness.clock() + timedelta(days=1)).isoformat()}


async def admit(harness, kernel, script, *, session, key):
    run_id = await kernel.runtime._start_authenticated(harness.principal, session,
        'Create and manage this exact approved scheduled report.', key)
    harness._scripts[run_id] = script
    return run_id


execute = tasks.execute  # same real claim, durable reviewer decision and resume.


async def rows(kernel, harness):
    from sqlalchemy import select
    from agentogami.hosts.trigger_schema import trigger_tables
    async with kernel.host.engine.connect() as conn:
        return {name: [dict(row) for row in (await conn.execute(select(item.table).where(
            item.table.c.client_id == harness.client_id,
            item.table.c.tenant_id == harness.principal.tenant_id))).mappings()]
            for name, item in trigger_tables().items()}
