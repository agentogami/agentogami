"""04.93 slice 93-2 (Q9): ONE client approval of the exact spec, in the existing workspace ledger.

The approval is an ordinary `user_confirmed` record (subject `spec-approval`) bound to the sha256 of the
exact SpecRef (client, name, version, spec hash), read like hosts/purpose_confirmation._proof and the
named-risk proof: the latest decision for that reference wins, and the event, the finished request-ledger
entry and the owner binding must agree. Hermes kanban_pr_acceptance.collect_acceptance binds an approval to
the exact commit SHA; here a new spec has a new reference, so any change voids the old approval.
05.37 spec review and 04.99 version approval reuse this producer and reader, nothing else.
"""
import asyncio

import pytest
from starlette.exceptions import HTTPException

from agentogami.contracts import PrincipalKind, SpecRef
from agentogami.hosts.spec_approval import (
    SPEC_SUBJECT, SpecApprovals, record_spec_decision, spec_approval_state, spec_subject_ref)
from tests.hosts.test_quality_named_risk import Authority, owned, principal  # noqa: F401

SPEC = SpecRef(client_id='c1', name='orders', version='v2', spec_hash='a' * 64)


def state(store, wid, actor, spec=SPEC):
    return spec_approval_state(store, wid, actor, spec)


def test_an_approval_is_read_back_bound_to_the_exact_spec_and_the_owner(owned):
    _, store, wid, alice = owned
    assert state(store, wid, alice).approved is False
    event = record_spec_decision(store, wid, alice, SPEC, decision='confirm', request_id='a1')
    found = state(store, wid, alice)
    assert found.approved is True and found.event_id == event['event_id'] and found.rejected is False
    assert found.subject_ref == spec_subject_ref(SPEC) and found.subject_ref.startswith('sha256:')
    ledger = store.recall_result(wid, 'a1')
    assert ledger['_pending'] is False and ledger['subject'] == SPEC_SUBJECT and ledger['decision'] == 'confirm'
    stored = [e for e in store._events(wid) if e['type'] == 'user_confirmed']
    assert [e['subject'] for e in stored] == [SPEC_SUBJECT]
    assert record_spec_decision(store, wid, alice, SPEC, decision='confirm', request_id='a1') == event, \
        'a retried click is the same event'
    assert len([e for e in store._events(wid) if e['type'] == 'user_confirmed']) == 1


@pytest.mark.parametrize('field,value', [('client_id', 'c2'), ('name', 'refunds'), ('version', 'v3'),
                                         ('spec_hash', 'b' * 64)])
def test_any_change_of_the_spec_voids_the_approval(owned, field, value):
    _, store, wid, alice = owned
    record_spec_decision(store, wid, alice, SPEC, decision='confirm', request_id='a1')
    changed = SPEC.model_copy(update={field: value})
    assert spec_subject_ref(changed) != spec_subject_ref(SPEC)
    assert state(store, wid, alice, changed).approved is False, 'an approval covers exactly one spec'
    assert state(store, wid, alice).approved is True


def test_a_later_rejection_withdraws_and_a_later_approval_restores(owned):
    _, store, wid, alice = owned
    record_spec_decision(store, wid, alice, SPEC, decision='confirm', request_id='a1')
    record_spec_decision(store, wid, alice, SPEC, decision='reject', request_id='a2')
    found = state(store, wid, alice)
    assert found.approved is False and found.rejected is True
    record_spec_decision(store, wid, alice, SPEC, decision='confirm', request_id='a3')
    assert state(store, wid, alice).approved is True


def test_another_person_or_tenant_does_not_inherit_the_approval(owned):
    _, store, wid, alice = owned
    record_spec_decision(store, wid, alice, SPEC, decision='confirm', request_id='a1')
    assert state(store, wid, principal(subject='u2')).approved is False
    assert state(store, wid, principal(tenant='t2')).approved is False


def test_a_request_id_cannot_be_reused_for_another_spec_or_decision(owned):
    _, store, wid, alice = owned
    record_spec_decision(store, wid, alice, SPEC, decision='confirm', request_id='a1')
    with pytest.raises(ValueError):
        record_spec_decision(store, wid, alice, SPEC.model_copy(update={'version': 'v9'}), decision='confirm',
            request_id='a1')
    with pytest.raises(ValueError):
        record_spec_decision(store, wid, alice, SPEC, decision='reject', request_id='a1')
    with pytest.raises(ValueError):
        record_spec_decision(store, wid, alice, SPEC, decision='maybe', request_id='a9')
    with pytest.raises(ValueError):
        record_spec_decision(store, wid, alice, SPEC, decision='confirm', request_id='')


def test_unfinished_foreign_and_other_subject_records_are_not_approvals(owned):
    _, store, wid, alice = owned
    ref = spec_subject_ref(SPEC)
    # confirmed in the ledger but the request never finished (still pending)
    store.record_user_confirmation(wid, subject=SPEC_SUBJECT, subject_ref=ref, decision='confirm', request_id='half')
    assert state(store, wid, alice).approved is False
    # the same reference confirmed under the build step's subject, or the purpose subject, is not this approval
    for subject in ('spec', 'needs', 'eval-risk'):
        done = store.record_user_confirmation(wid, subject=subject, subject_ref=ref, decision='confirm',
            request_id='other-' + subject)
        store.remember_result(wid, 'other-' + subject, {**done, '_pending': False})
    assert state(store, wid, alice).approved is False
    # a complete-looking entry that names another person, or another spec, is forged
    forged = store.record_user_confirmation(wid, subject=SPEC_SUBJECT, subject_ref=ref, decision='confirm',
        request_id='forged')
    other = {'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u2'}
    store.remember_result(wid, 'forged', {**forged, '_pending': False, '_spec': {
        'owner': other, 'spec_ref': SPEC.model_dump(mode='json'), 'subject_ref': ref}})
    assert state(store, wid, alice).approved is False
    store.remember_result(wid, 'forged', {**forged, '_pending': False, '_spec': {
        'owner': {'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'},
        'spec_ref': SPEC.model_copy(update={'version': 'v9'}).model_dump(mode='json'), 'subject_ref': ref}})
    assert state(store, wid, alice).approved is False


def test_approving_changes_no_workspace_gate_and_no_build(owned):
    _, store, wid, alice = owned
    before = store.status(wid)
    record_spec_decision(store, wid, alice, SPEC, decision='confirm', request_id='a1')
    after = store.status(wid)
    assert after['gates'] == before['gates'], 'the build step\'s own spec confirmation gate is untouched'
    assert after.get('dirty') == before.get('dirty')
    assert {k: after.get(k) for k in ('spec_ref', 'spec_current', 'build_keys')} == \
        {k: before.get(k) for k in ('spec_ref', 'spec_current', 'build_keys')}, 'approval is not a promotion'


def test_the_host_entry_needs_the_current_human_workspace_owner(owned):
    products, store, wid, alice = owned
    bob = principal(subject='u2')
    service = SpecApprovals(products, Authority(alice, bob))

    async def scenario():
        assert (await service.state(alice, wid, SPEC)).approved is False
        assert (await service.decide(alice, wid, SPEC, decision='confirm', request_id='a1')).approved is True
        assert (await service.state(alice, wid, SPEC)).approved is True
        with pytest.raises(HTTPException):          # not the workspace owner
            await service.state(bob, wid, SPEC)
        with pytest.raises(HTTPException):
            await service.decide(bob, wid, SPEC, decision='confirm', request_id='b1')
        gone = SpecApprovals(products, Authority())   # a person who is no longer current
        with pytest.raises(HTTPException):
            await gone.state(alice, wid, SPEC)
        robot = alice.model_copy(update={'kind': PrincipalKind.SERVICE})   # a service is never the client
        with pytest.raises(HTTPException):
            await SpecApprovals(products, Authority(robot)).state(robot, wid, SPEC)
        with pytest.raises(HTTPException):          # a spec of another client cannot be approved here
            await service.decide(alice, wid, SPEC.model_copy(update={'client_id': 'c2'}), decision='confirm',
                request_id='c2')
    asyncio.run(scenario())
