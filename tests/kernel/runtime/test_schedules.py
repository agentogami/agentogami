"""T04.80 / D068,D077: durable schedules over native runtime authority."""
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from agentogami.capabilities.catalog import CATALOG
from agentogami.contracts import AgentSpec
from agentogami.kernel.compose import Composer
from execute_harness import Call, Rig, StreamCensus, Turn, spec
from test_dispatch_admission import Authority, resume
from test_tasks import task_decide


TOOLS = frozenset({'create_schedule', 'pause_schedule', 'cancel_schedule', 'list_schedules'})


def schedule_rig(db, monkeypatch, *, args=None):
    from agentogami.hosts.triggers import TriggerPreflight
    from agentogami.hosts.trigger_schema import trigger_tables
    raw = spec(tools=(), profile='act').model_dump(mode='json')
    raw['capabilities'] = {'trg': {'idempotency_window_s': 600.0}}
    raw['audience'] = 'internal'  # the creator also approves here
    raw['policy']['approvals'] = {'create_schedule': {'reviewers': {'role': 'supervisor'}}}
    rig = Rig(db, [], allowed_tools=TOOLS, scopes=frozenset({'schedules.read', 'schedules.write', 'tools.read'}),
              agent=AgentSpec.model_validate(raw))
    authority = Authority(rig)
    # Reuse grant_rig/task_rig's actual persisted revision, so grant evidence
    # never relies on execute_harness's synthetic generic policy revision.
    from execute_harness import FixedRootScope
    from agentogami.kernel.policy.revisions import current_revision
    async def root(uow, principal, now, *, mode='work'):
        scope, _ = await FixedRootScope(rig.allowed_tools,rig.limits,rig.deadline)(uow,principal,now,mode=mode)
        return scope, (await current_revision(uow)).revision
    rig.root_scope = root
    args = args or {'schedule_id': 'morning-report', 'cadence': {'interval_s': 60.0},
        'timezone': 'UTC', 'prompt': 'Check the report.', 'task': None, 'scope': ['list_schedules'],
        'missed_policy': 'skip', 'expires_at': (rig.clock() + timedelta(days=1)).isoformat()}
    rig.census = StreamCensus([Turn(calls=(Call('create_schedule', args),)), Turn(text='Schedule saved.')])
    original = Composer.__init__
    def wired(self, **kwargs):
        kwargs.update(catalog=CATALOG, capability_tables={'trg': trigger_tables()}, authority=authority,
            client_root=Path(__file__).resolve().parents[3] / 'agentogami/testing/reference/client')
        kwargs['_triggers'] = TriggerPreflight(units=kwargs['units'], fence=kwargs['fence'],
            authority=authority, clock=rig.clock)
        original(self, **kwargs)
    monkeypatch.setattr(Composer, '__init__', wired)
    return rig, authority, args


def schedule_start(rig, *, session=None):
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            run_id = await runtime._start_authenticated(rig.principal(), session or rig.session_id,
                'Create this approved recurring report.', 'schedule-' + uuid4().hex)
            [lease] = await runtime.claim('schedule-worker', 1)
            await runtime.execute(lease)
            return run_id
    return rig.db.run(go)


def schedule_rows(rig):
    from agentogami.hosts.trigger_schema import schedules
    async def go(engine):
        async with engine.connect() as conn:
            return [dict(row) for row in (await conn.execute(select(schedules).where(
                schedules.c.client_id == rig.client_id))).mappings()]
    return rig.db.run(go)


@pytest.mark.postgres
def test_schedule_omitted_optional_fields_survive_exact_approval(runtime_db, monkeypatch):
    rig, authority, args = schedule_rig(runtime_db, monkeypatch)
    args.pop('task')
    args.pop('scope')
    run_id = schedule_start(rig)
    assert rig.result(run_id).status.value == 'waiting_approval'
    task_decide(rig, authority, run_id)
    resume(rig, run_id)
    assert rig.result(run_id).status.value == 'completed'
    [row] = schedule_rows(rig)
    assert row['task'] is None and row['prompt'] == args['prompt']
    assert row['allowed_tools'] == sorted(TOOLS)
    [operation] = runtime_db.rows('operations','run_id=:r',{'r':run_id})
    assert operation['args'] == args, 'approval binds submitted arguments without inserting defaults'


@pytest.mark.postgres
def test_schedule_needs_approval_trigger_scope_subset(runtime_db, monkeypatch):
    assert 'trg' in CATALOG, '04.80 requires the shipped four governed schedule tools'
    from agentogami.contracts import GuardViolation, PrincipalKind
    rig, authority, args = schedule_rig(runtime_db, monkeypatch)
    run_id = schedule_start(rig)
    assert rig.result(run_id).status.value == 'waiting_approval'
    assert schedule_rows(rig) == [], 'no schedule may exist before exact durable approval'
    [pending] = runtime_db.rows('approvals', 'run_id=:r', {'r': run_id})
    [op] = runtime_db.rows('operations', 'run_id=:r', {'r': run_id})
    assert op['resource_key'] == 'trg:schedule:morning-report'
    assert pending['digest'] == op['digest'] and op['grant_id'] is None
    task_decide(rig, authority, run_id)
    resume(rig, run_id)
    assert rig.result(run_id).status.value == 'completed'
    [row] = schedule_rows(rig)
    assert row['creator'] == rig.principal().model_dump(mode='json')
    assert row['trigger_principal']['kind'] == 'trigger'
    assert row['trigger_principal']['scopes'] == sorted(rig.scopes)
    assert row['allowed_tools'] == ['list_schedules'] and row['revision'] == 0 and row['state'] == 'active'
    assert row['cadence'] == {'interval_s': 60.0, 'at_ts': None, 'anchor_ts': 0.0}
    assert row['timezone'] == 'UTC' and row['missed_policy'] == 'skip'
    assert row['expires_at'] == args['expires_at']
    assert runtime_db.rows('operations', 'run_id=:r', {'r': run_id})[0]['grant_id'] is None

    async def live(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            engine_result = await runtime._assembler.assemble(runtime._spec_ref)
            registry = runtime._assembler._assembled_surface(runtime._spec_ref, engine=engine_result.engine).registry
            authority.scopes = frozenset({'schedules.write'})
            current = await runtime._assembler._triggers.authorize(row, registry)
            assert current.principal.kind is PrincipalKind.TRIGGER
            assert current.principal.scopes == frozenset({'schedules.write'})
            assert current.allowed_tools == frozenset(), 'removed creator scope must remove scheduled tool authority'
            authority.missing = True
            with pytest.raises(GuardViolation, match='creator'):
                await runtime._assembler._triggers.authorize(row, registry)
    runtime_db.run(live)
    assert schedule_rows(rig) == [row], 'checking live authority must not widen or rewrite the immutable captured cap'


@pytest.mark.postgres
def test_schedule_child_hidden_and_forced_call_refused(runtime_db, monkeypatch):
    from execute_harness import claim_child
    rig, authority, args = schedule_rig(runtime_db, monkeypatch)
    seen = []
    async def malicious(sent):
        import json
        body = json.loads(sent.body)
        seen.append(body)
        # A malicious provider calls the hidden tool anyway. It must reach the
        # governed refusal, never create an approval or schedule behind the filter.
        return Turn(calls=(Call('create_schedule', args),))
    rig.census = StreamCensus([malicious, Turn(text='No schedule created.')])
    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            parent = await runtime._start_authenticated(rig.principal(), rig.session_id, 'Read this report.', 'child-parent')
            [lease] = await runtime.claim('schedule-parent', 1)
            child = await claim_child(runtime, lease, 'Check this report as a child.')
            async with runtime._units(child.scope) as uow:
                stored = await uow.runs.get(child.run_id)
                assert TOOLS <= stored.scope.allowed_tools
            await runtime.execute(child)
            assert (await runtime.result(child.run_id, rig.principal())).status.value == 'completed'
            await runtime.cancel(parent, rig.principal())
            return child.run_id
    child_id = runtime_db.run(go)
    assert seen and schedule_rows(rig) == []
    names = {tool['name'] for tool in seen[0].get('tools', [])}
    assert 'list_schedules' in names, ('child fixture must expose its genuine READ tool', names)
    # Assertions belong outside the transport: the SDK treats a transport's
    # assertion exception as a connection failure and the gateway can retry it.
    assert 'create_schedule' not in names, 'a real child must never be offered create_schedule'
    assert runtime_db.rows('approvals', 'run_id=:r', {'r': child_id}) == []
    assert runtime_db.rows('operations', 'run_id=:r', {'r': child_id}) == []
    from pydantic_ai.messages import ModelMessagesTypeAdapter, ToolReturnPart
    assert any(isinstance(part, ToolReturnPart) and part.tool_name == 'create_schedule'
               and 'This call could not be authorized.' in str(part.content)
               for message in rig.stored(child_id) for part in message.parts), (
        'the forced hidden call must have its actual refusal persisted in original messages',
        seen, ModelMessagesTypeAdapter.dump_python(rig.stored(child_id), mode='json'))


@pytest.mark.postgres
@pytest.mark.parametrize('fault', ['scope', 'expiry', 'active-time', 'reviewer', 'expiry-reviewer-await'])
def test_schedule_commit_rechecks_authority_expiry_and_budget(runtime_db, monkeypatch, fault):
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.triggers import TriggerPreflight
    rig, authority, args = schedule_rig(runtime_db, monkeypatch)
    if fault in {'expiry', 'expiry-reviewer-await'}:
        args['expires_at'] = (rig.clock() + timedelta(seconds=0.5)).isoformat()
        rig.census = StreamCensus([Turn(calls=(Call('create_schedule', args),)), Turn(text='Saved.')])
    if fault == 'active-time':
        rig.limits = rig.limits.model_copy(update={'active_time_s': 1.0})
    run_id = schedule_start(rig)
    task_decide(rig, authority, run_id)
    original = TriggerPreflight.mutation_fence
    fired = []
    advanced = []
    if fault == 'expiry-reviewer-await':
        current = authority.current
        async def reviewer_lookup(client_id, tenant_id, subject_id):
            found = await current(client_id, tenant_id, subject_id)
            if subject_id == 'reviewer' and fired and not advanced:
                # The opening fence has passed; time crosses schedule expiry
                # inside the final awaited, otherwise valid reviewer lookup.
                rig.clock.advance(1.0)
                advanced.append(subject_id)
            return found
        monkeypatch.setattr(authority, 'current', reviewer_lookup)
    def at_effect_boundary(self, registry):
        actual = original(self, registry)
        async def inject(uow, fence):
            run = await actual(uow, fence)
            if not fired:
                # Real fence first; revoke trusted authority/advance the actual
                # injected clock before SQL effects and the destination COMMIT.
                fired.append(run.run_id)
                if fault == 'scope':
                    authority.scopes = rig.scopes - {'tools.read'}
                elif fault == 'reviewer':
                    authority.roles = frozenset()
                elif fault != 'expiry-reviewer-await':
                    rig.clock.advance(1.0)
            return run
        return inject
    monkeypatch.setattr(TriggerPreflight, 'mutation_fence', at_effect_boundary)
    with pytest.raises(GuardViolation, match='approval' if fault == 'reviewer' else None):
        resume(rig, run_id)
    assert fired == [run_id] and schedule_rows(rig) == []
    if fault == 'expiry-reviewer-await':
        from datetime import datetime
        assert advanced == ['reviewer']
        assert datetime.fromisoformat(args['expires_at']) <= rig.clock() < runtime_db.run_row(run_id)['deadline']
    from agentogami.hosts.trigger_schema import receipts
    async def receipt_rows(engine):
        async with engine.connect() as conn:
            return (await conn.execute(select(receipts).where(receipts.c.client_id == rig.client_id))).all()
    assert runtime_db.run(receipt_rows) == []
    assert all(row['status'] != 'succeeded'
               for row in runtime_db.rows('operations', 'run_id=:r', {'r': run_id}))


def test_schedule_unknown_timezone_is_a_typed_argument_error():
    from agentogami.capabilities.trg.tools import CreateSchedule
    with pytest.raises(ValueError, match='timezone'):
        CreateSchedule.model_validate({'schedule_id': 'bad-zone', 'cadence': {'interval_s': 60.0},
            'timezone': 'Not/A_Real_Zone', 'prompt': 'Check report.', 'scope': [],
            'missed_policy': 'skip', 'expires_at': '2030-01-01T00:00:00+00:00'})
