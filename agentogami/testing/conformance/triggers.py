"""04.80: native four-tool roundtrip and exact whole-schema writer isolation.

"""

# with changes: four schedule phases and exact durable approval/control checks.
from contextlib import ExitStack
from uuid import uuid4
from pydantic_ai.messages import ToolReturnPart
from agentogami.contracts import RunStatus
from agentogami.kernel.policy import scope_of
from agentogami.testing import schedules
from agentogami.testing.schedule_fixture import ScheduleLostResponseFixture
from agentogami.testing.fixture_harness import fixture_setup


def check_triggers_conformance(composition, schema):
    from agentogami.testing.conformance.capabilities import CapabilityEvidence, schema_rows
    from agentogami.testing.conformance.tasks import _check_fixture_control
    from agentogami.testing.lost_response import _checked_contributions, registered_fixtures
    names = {'create_schedule','pause_schedule','cancel_schedule','list_schedules'}
    assert {tool.name for tool in composition.bindings if composition.capability_of.get(tool.name) == 'trg'} == names
    registered_fixtures(composition)
    harness = schedules.harness_for(composition,schema)

    async def scenario(kernel):
        surface = kernel.composer._assembled_surface(kernel.spec_ref)
        fence = kernel.composer._triggers.mutation_fence(surface.registry)
        with ExitStack() as stack:
            for item in surface.fixtures:
                if type(item) is ScheduleLostResponseFixture:
                    stack.enter_context(fixture_setup(item, units=kernel.host.units,fence=fence))
            before = await schema_rows(kernel.host.engine)
            session = 'schedule-conformance-' + uuid4().hex
            args = schedules.create_args(harness)
            identifier = args['schedule_id']
            completed, writes, budget_keys = [], {}, set()
            for tool, request in [('create_schedule', args), ('list_schedules', {}),
                ('pause_schedule', {'schedule_id': identifier,'expected_revision': 0}),
                ('cancel_schedule', {'schedule_id': identifier,'expected_revision': 1})]:
                run_id = await schedules.admit(harness,kernel,((tool,request),),session=session,key=uuid4().hex)
                await schedules.execute(harness,kernel,run_id)
                assert (await kernel.runtime.result(run_id,harness.principal)).status is RunStatus.COMPLETED
                completed.append(run_id)
                async with kernel.host.units(scope_of(harness.principal)) as uow:
                    run = await uow.runs.get(run_id)
                budget_keys.update((key.kind.value,key.key,key.period,
                    '*' if key.kind.value == 'deployment' else harness.principal.tenant_id)
                    for key in kernel.budget.scope_keys(run))
                if tool != 'list_schedules':
                    writes[run_id] = (tool,request)
            data = await schedules.rows(kernel,harness)
            [row] = data['schedules']
            assert row['schedule_id'] == identifier and row['state'] == 'cancelled' and row['revision'] == 2
            assert row['creator'] == harness.principal.model_dump(mode='json')
            assert row['trigger_principal']['kind'] == 'trigger' and row['allowed_tools'] == ['list_schedules']
            assert row['prompt'] == 'Check the quarterly report.' and row['task'] is None
            assert len(data['receipts']) == 3 and data['occurrences'] == []
            after = await schema_rows(kernel.host.engine)
            for name,count in [('schedules',1),('receipts',3)]:
                logical = 'cap_trg.' + name
                old,new = before[logical],after[logical]
                added = set(new)-set(old)
                assert not set(old)-set(new) and len(added) == count
                for key in added:
                    value = new[key]
                    assert (value['client_id'],value['tenant_id'],value['schedule_id']) == (
                        harness.client_id,harness.principal.tenant_id,identifier)
                after[logical] = {key:value for key,value in new.items() if key not in added}
            old,new = before['operations'],after['operations']
            added = set(new)-set(old)
            assert not set(old)-set(new) and len(added) == 3
            assert {new[key]['run_id'] for key in added} == set(writes)
            create_op = None
            for key in added:
                op = new[key]
                tool,request = writes[op['run_id']]
                assert (op['client_id'],op['tenant_id'],op['tool'],op['status']) == (
                    harness.client_id,harness.principal.tenant_id,tool,'succeeded')
                assert op['resource_key'] == 'trg:schedule:' + identifier and op['grant_id'] is None
                if tool == 'create_schedule':
                    create_op = op
                # Dispatch binds exactly the submitted canonical JSON; typed
                # model defaults belong only in the derived schedule record.
                assert op['args'] == request, (op['args'], request)
                assert any(item[4].prepared.op_id == op['op_id'] and item[4].idempotency_key == op['idempotency_key']
                           for item in redemptions)
            after['operations'] = {key:value for key,value in new.items() if key not in added}
            old,new = before['approvals'],after['approvals']
            added = set(new)-set(old)
            assert not set(old)-set(new) and len(added) == 1
            [approval] = [new[key] for key in added]
            assert approval['op_id'] == create_op['op_id'] and approval['digest'] == create_op['digest']
            assert approval['status'] == 'consumed' and approval['requested_by'] == harness.principal.subject_id
            assert approval['client_id'] == harness.client_id and approval['tenant_id'] == harness.principal.tenant_id
            after['approvals'] = {key:value for key,value in new.items() if key not in added}
            _check_fixture_control(before,after,runs=completed,client_id=harness.client_id,
                tenant_id=harness.principal.tenant_id,budget_keys=frozenset(budget_keys))
            return completed,identifier

    with _checked_contributions(composition) as redemptions:
        runs,identifier = harness._drive(scenario)
    body = []
    for run_id in runs:
        for message in harness.tool_census(run_id).messages:
            for part in message.parts:
                if isinstance(part,ToolReturnPart) and part.tool_name in names:
                    assert any(item[2] == part.tool_name and item[4].prepared.call_key[0] == run_id for item in redemptions)
                    if part.tool_name == 'list_schedules':
                        assert identifier in str(part.content) and 'Check the quarterly report.' in str(part.content)
                    body.append(part.tool_name)
        assert not harness.model_census(run_id).mismatches()
    assert set(body) == names and len(body) == 4
    return CapabilityEvidence('trg',runs[-1],sum(len(harness.model_census(run).http_requests) for run in runs),
        tuple(body),('census','scoped persisted rows','control isolation'))
