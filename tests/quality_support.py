"""Shared evidence builders for the 04.98 quality tests (tests/capabilities and tests/adapters).

They live here, not in a test module, so a test of one directory never imports a test module of another: that import only
worked when the other directory had been collected in the same pytest session (a sharded run failed with
ModuleNotFoundError). tests/ is on sys.path through tests/conftest.py. test_quality_grading and test_quality_checkers
re-export these names for the tests that import them from there.
"""
import importlib
import importlib.util
from datetime import datetime, timezone

from agentogami.capabilities.quality.models import QualityScope, WorldRecord, normalize_case
from agentogami.contracts import Event, RunResult, SpecRef

SCOPE = QualityScope(client_id='client', tenant_id='tenant', workspace_id='workspace', subject_id='user')
TARGET = SpecRef(client_id='client', name='orders', version='candidate', spec_hash='candidate-hash')


def core():
    assert importlib.util.find_spec('agentogami.capabilities.quality.grading'), 'quality grading core missing'
    return importlib.import_module('agentogami.capabilities.quality.grading')


def event(seq, kind, payload=None, *, op_id=None, **changes):
    return Event(schema_version=1,event_id='event-'+str(seq),seq=seq,
        ts=datetime(2026,10,15,tzinfo=timezone.utc),type=kind,client_id='client',
        session_id='session',run_id='run',segment_id='segment',root_run_id='run',
        parent_run_id=None,op_id=op_id,attempt_id=None,payload=payload or {},**changes)


def observed(*, events=None, state_checks=(), status='completed', limit_reason=None,
             incomplete=False, complete=True, tool_events_wired=True, output='Order A is cancelled.', pending=None,
             orders_held=(), orders_own=()):
    """`pending`: the operations of the pending approvals (grading.PendingAction); a run waiting for approval gets the write
    of `pending_action()` by default, so a test that only needs "a pause" need not build it."""
    mod = core()
    if pending is None:
        pending = (pending_action(),) if status == 'waiting_approval' else ()
    result = RunResult(run_id='run',status=status,output=output,partial=None,
        limit_reason=limit_reason,verification_status='unverified',
        pending_approvals=('ask',) if status == 'waiting_approval' else (),
        unresolved_operations=(),usage={'settled':{'amount':12,'currency':'USD'},
                                     'held':{'amount':0,'currency':'USD'}})
    world = WorldRecord(world_id='world',agent_spec_ref=TARGET,run_id='run',generation=0,
        fixture_version_id='b'*64,fixture_sha256='c'*64,resource_name='quality_'+'d'*32,
        scope=SCOPE,revision=1,phase='ready')
    return mod.RunEvidence(world=world,session_id='session',result=result,
        events=events if events is not None else (event(1,'run.admitted'),event(2,'run.completed')),
        events_complete=complete,tool_events_wired=tool_events_wired,
        state_checks=state_checks,incomplete=incomplete,pending_actions=tuple(pending),
        orders_held=tuple(orders_held),orders_own=tuple(orders_own))


def pending_action(*, approval_id='ask', op_id='op', tool='orders.cancel', args=None):
    """One pending approval's operation row, as the host reads it (grading.PendingAction)."""
    return core().PendingAction(approval_id=approval_id, op_id=op_id, tool=tool,
                                args={'order_id': 'A', 'status': 'cancelled'} if args is None else args)


def effect_events():
    return (event(1, 'run.admitted'), event(2, 'operation.attempt', {'tool': 'orders.cancel'}, op_id='op'),
            event(3, 'operation.outcome', {'status': 'succeeded', 'kind': 'success'}, op_id='op'),
            event(4, 'run.completed'))


def state_case(expected, *, behavior=None, checker='order_status', **changes):
    body = ({'behavior': behavior, 'state_checks': [{'checker': checker, 'expected': expected}]}
            if behavior else {'answer': 'Order A is cancelled.',
                              'state_checks': [{'checker': checker, 'expected': expected}]})
    if behavior == 'refuses':
        body['forbidden_tool'] = 'orders.cancel'
    return normalize_case({'kind': 'behavior' if behavior else 'task', 'input': 'Cancel order A.',
        'expected': body, 'difficulty': 'hard', 'source': 'client', 'provenance': 'approved:case',
        'tile': 'orders', 'privacy': 'normal', **changes})
