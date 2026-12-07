"""D272 actual UOW/outbox ordering; no workspace-erasure enablement claim."""
import asyncio
import pytest
from sqlalchemy import text

from agentogami.contracts import EventDraft, EventType, GuardViolation, Scope
from agentogami.kernel.events import outbox
from agentogami.kernel.events.outbox import emit
from agentogami.kernel.state import SqlUnitOfWorkFactory


@pytest.mark.postgres
def test_d272_outbox_waits_for_all_appended_business_hooks(events_db):
    run_id = events_db.add_run()['run_id']
    order = []

    async def scenario(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id='c1', tenant_id='t1')) as uow:
            emit(uow, EventDraft(type=EventType.PROGRESS_NOTICE, run_id=run_id,
                segment_id=None, op_id=None, attempt_id=None, payload={'message': 'owned payload'}))

            async def business(name):
                # Ordinary hooks may still take their business locks. Taking
                # sequence/lifecycle locks before these hooks reverses order.
                allocated = await uow.session.scalar(text(
                    'SELECT count(*) FROM event_sequences WHERE run_id=:run'), {'run': run_id})
                assert allocated == 0, 'outbox acquired sequence before ordinary business hook'
                order.append(name)

            async def first():
                await business('first')
                async def appended():
                    await business('appended')
                uow.before_commit(appended)

            async def second():
                await business('second')
            uow.before_commit(first)
            uow.before_commit(second)

    events_db.run(scenario)
    assert order == ['first', 'second', 'appended']
    assert events_db.seqs(run_id) == [1]
    assert events_db.last_seq(run_id) == [1]


@pytest.mark.postgres
@pytest.mark.parametrize('queued', [False, True])
def test_d272_final_phase_refuses_repeated_emits_and_hook_registration(events_db, queued):
    run_id = events_db.add_run()['run_id']
    called = []
    draft = EventDraft(type=EventType.PROGRESS_NOTICE, run_id=run_id,
        segment_id=None, op_id=None, attempt_id=None, payload={'message': 'must not append late'})

    async def scenario(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id='c1', tenant_id='t1')) as uow:
            async def forbidden():
                called.append('forbidden')
            async def guard():
                for _ in range(2):
                    with pytest.raises(RuntimeError, match='commit|outbox flushed'):
                        emit(uow, draft)
                if not queued:
                    assert uow not in outbox._queues, 'failed emit retained an unregistered queue'
                for register in (uow.before_commit, uow.after_commit,
                                 uow._set_publication_guard, uow._set_event_flush):
                    with pytest.raises(RuntimeError, match='sealed|commit'):
                        register(forbidden)
                called.append('guard')
            uow._set_publication_guard(guard)
            if queued:
                emit(uow, draft)
            async def after():
                called.append('after')
            uow.after_commit(after)
    events_db.run(scenario)
    assert called == ['guard', 'after']
    assert events_db.seqs(run_id) == ([1] if queued else [])


@pytest.mark.postgres
def test_d272_final_callbacks_cannot_be_replaced_or_register_each_other(events_db):
    called = []
    async def scenario(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id='c1', tenant_id='t1')) as uow:
            async def replacement():
                called.append('replacement')
            async def guard():
                called.append('guard')
            async def final():
                called.append('final')
                with pytest.raises(RuntimeError, match='sealed'):
                    uow._set_publication_guard(replacement)
                with pytest.raises(RuntimeError, match='sealed'):
                    uow._set_event_flush(replacement)
            for register in (uow._set_publication_guard, uow._set_event_flush):
                with pytest.raises(TypeError, match='callable'):
                    register(None)
            uow._set_publication_guard(guard)
            uow._set_event_flush(final)
            for register in (uow._set_publication_guard, uow._set_event_flush):
                with pytest.raises(RuntimeError, match='already registered'):
                    register(replacement)
    events_db.run(scenario)
    assert called == ['guard', 'final']


@pytest.mark.postgres
@pytest.mark.parametrize('failure', ['refuse', 'cancel'])
def test_d272_publication_failure_rolls_back_business_and_never_allocates_events(events_db, monkeypatch, failure):
    run_id = events_db.add_run()['run_id']
    wakes, after = [], []
    monkeypatch.setattr(outbox.wake, 'notify', wakes.append)
    async def scenario(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id='c1', tenant_id='t1')) as uow:
            await uow.session.execute(text('UPDATE runs SET input=:value WHERE run_id=:run'),
                {'value': 'pending business payload', 'run': run_id})
            emit(uow, EventDraft(type=EventType.PROGRESS_NOTICE, run_id=run_id,
                segment_id=None, op_id=None, attempt_id=None, payload={'message': 'must roll back'}))
            async def guard():
                assert await uow.session.scalar(text('SELECT count(*) FROM event_sequences WHERE run_id=:run'),
                    {'run': run_id}) == 0
                if failure == 'cancel':
                    raise asyncio.CancelledError()
                raise GuardViolation('synthetic retirement refusal')
            async def committed():
                after.append(True)
            uow._set_publication_guard(guard)
            uow.after_commit(committed)
    with pytest.raises(asyncio.CancelledError if failure == 'cancel' else GuardViolation):
        events_db.run(scenario)
    assert events_db.execute('SELECT input FROM runs WHERE run_id=:run', {'run': run_id}) == [('hello',)]
    assert events_db.seqs(run_id) == [] and events_db.last_seq(run_id) == []
    assert wakes == [] and after == []
