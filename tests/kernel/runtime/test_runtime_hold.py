"""W1 (host body runs): a run that only a trusted host body will drive is admitted and claimed in ONE unit.

`Runtime._start_authenticated(..., _hold=worker_id)` is the private host seam behind the Quality tab's "start a
self-test" route: the run it admits is leased to the host in the same transaction that admits it, so no worker ever sees it
`admitted` (an ordinary worker would run the agent loop on it: a model request). A replay of the same request is the same run
with no lease, and the key reused for another session or another text is the ordinary `request_key_reused` conflict.
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from runtime_harness import NOW, Clock, Ports, RuntimeDb, make_runtime, principal

from agentogami.contracts import Conflict, ConflictKind, RunStatus
from agentogami.kernel.runtime import RunLease

pytestmark = pytest.mark.postgres

HOLD = 'host-worker'


def held(db: RuntimeDb, who, session_id, text, key, *, hold=HOLD, ports=None):
    ports = Ports() if ports is None else ports
    return db.run(lambda engine: make_runtime(engine, ports)._start_authenticated(who, session_id, text, key, False,
        mode='work', _hold=hold))


def test_a_held_start_admits_and_leases_the_run_in_one_unit_and_no_worker_can_take_it(runtime_db: RuntimeDb) -> None:
    who, session_id = principal(runtime_db.new_id('user')), runtime_db.new_id('session')
    ports = Ports()

    run_id, lease = held(runtime_db, who, session_id, 'host body input', 'k-1', ports=ports)

    row = runtime_db.run_row(run_id)
    assert (row['status'], row['generation'], row['lease_owner'], row['input']) == ('running', 1, 'host-worker', 'host body input')
    assert isinstance(lease, RunLease) and (lease.run_id, lease.generation, lease.worker_id) == (run_id, 1, 'host-worker')
    assert lease.lease_expires_at == NOW + timedelta(seconds=30)
    [segment] = runtime_db.segments(run_id)
    assert (segment['worker'], segment['generation'], segment['ended_at']) == ('host-worker', 1, None)
    assert [event['type'] for event in runtime_db.events(run_id)] == ['run.admitted', 'run.claimed', 'segment.started']
    # the run was never `admitted` for anyone else: a worker's claim finds nothing of it
    taken = runtime_db.run(lambda engine: make_runtime(engine, Ports()).claim('another-worker', 5))
    assert run_id not in [item.run_id for item in taken]
    assert runtime_db.run_row(run_id)['lease_owner'] == 'host-worker'


def test_a_replay_is_the_same_run_with_no_lease_and_a_reused_key_is_a_conflict(runtime_db: RuntimeDb) -> None:
    who, session_id = principal(runtime_db.new_id('user')), runtime_db.new_id('session')
    run_id, lease = held(runtime_db, who, session_id, 'same text', 'k-1')
    assert lease is not None
    again_id, again = held(runtime_db, who, session_id, 'same text', 'k-1')
    assert (again_id, again) == (run_id, None), 'a replay never takes a second lease'
    assert runtime_db.run_row(run_id)['generation'] == 1 and len(runtime_db.segments(run_id)) == 1
    with pytest.raises(Conflict) as other_session:
        held(runtime_db, who, runtime_db.new_id('session'), 'same text', 'k-1')
    assert other_session.value.kind is ConflictKind.REQUEST_KEY_REUSED
    with pytest.raises(Conflict) as other_text:
        held(runtime_db, who, session_id, 'other text', 'k-1')
    assert other_text.value.kind is ConflictKind.REQUEST_KEY_REUSED


def test_a_held_start_on_a_busy_session_is_session_busy_and_leases_nothing(runtime_db: RuntimeDb) -> None:
    who, session_id = principal(runtime_db.new_id('user')), runtime_db.new_id('session')
    active = runtime_db.start(who, session_id, 'a person is talking', 'k-1')
    with pytest.raises(Conflict) as busy:
        held(runtime_db, who, session_id, 'host body input', 'k-2')
    assert busy.value.kind is ConflictKind.SESSION_BUSY and busy.value.active_run_id == active
    assert runtime_db.rows('runs', 'session_id = :s', {'s': session_id}) and len(
        runtime_db.rows('runs', 'session_id = :s', {'s': session_id})) == 1
    assert runtime_db.run_row(active)['status'] == 'admitted', 'the busy session\'s run is untouched'


def test_a_held_replay_never_leases_a_run_it_did_not_admit(runtime_db: RuntimeDb) -> None:
    """The same owner used the same key and text for an ORDINARY start (the fingerprint is the ordinary one): the held start is
    its replay and must not take that run's lease (it would drive, or strand, a run a worker is meant to run)."""
    who, session_id = principal(runtime_db.new_id('user')), runtime_db.new_id('session')
    ordinary = runtime_db.start(who, session_id, 'same text', 'k-1')

    run_id, lease = held(runtime_db, who, session_id, 'same text', 'k-1')

    assert (run_id, lease) == (ordinary, None)
    row = runtime_db.run_row(ordinary)
    assert (row['status'], row['generation'], row['lease_owner']) == ('admitted', 0, None)
    assert runtime_db.segments(ordinary) == []
    # and a worker still takes it, as any admitted run
    taken = runtime_db.run(lambda engine: make_runtime(engine, Ports()).claim('worker-1', 50))
    assert ordinary in [lease.run_id for lease in taken]


def test_a_held_run_whose_lease_ran_out_is_cancelled_by_recovery_and_is_never_resumable(runtime_db: RuntimeDb) -> None:
    """A host body (`run_body`) cannot continue after a crash: an `interrupted` run would be handed to a worker's AGENT LOOP on its
    synthetic input by the owner's explicit resume (a model request). Recovery ends it `cancelled` (the session is free, resume is
    `not_resumable`); an ordinary run in the same state is `interrupted` as before."""
    who, session_id = principal(runtime_db.new_id('user')), runtime_db.new_id('session')
    run_id, lease = held(runtime_db, who, session_id, 'host body input', 'k-held')
    assert lease is not None
    admitted = [event for event in runtime_db.events(run_id) if event['type'] == 'run.admitted']
    assert admitted[0]['payload']['host_body'] == HOLD, 'the admission records that the run is a host body'
    other_session = runtime_db.new_id('session')
    ordinary = runtime_db.start(who, other_session, 'an ordinary turn', 'k-ordinary')
    claimed = runtime_db.run(lambda engine: make_runtime(engine, Ports()).claim('worker-1', 50))
    assert ordinary in [lease.run_id for lease in claimed]
    later = Clock(NOW + timedelta(seconds=31))                     # both leases (30 s) have run out

    status = runtime_db.run(lambda engine: make_runtime(engine, Ports(), clock=later).recover(run_id))
    control = runtime_db.run(lambda engine: make_runtime(engine, Ports(), clock=later).recover(ordinary))

    assert status is RunStatus.CANCELLED and control is RunStatus.INTERRUPTED
    row = runtime_db.run_row(run_id)
    assert (row['status'], row['lease_owner'], row['resume_requested']) == ('cancelled', None, False)
    assert [event['type'] for event in runtime_db.events(run_id)][-2:] == ['segment.ended', 'run.cancelled']
    with pytest.raises(Conflict) as resume:
        runtime_db.run(lambda engine: make_runtime(engine, Ports(), clock=later).resume(run_id, who))
    assert resume.value.kind is ConflictKind.NOT_RESUMABLE
    # the session is free again: a new turn is admitted
    assert runtime_db.start(who, session_id, 'the next turn', 'k-next')
