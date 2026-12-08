"""05.26 / 05.52: an agent is live only through the person's Deliver click AND the delivery receipt they recorded.

The receipt is `agentogami package --up`'s `receipt.json`, given by the person; it counts for the exact delivered spec only, is
checked for the facts packaging reads back (image digest, healthy app, smoke passed), and goes through the ledger's one producer.
Blueprint's Live step reads it."""
import copy

import pytest

from agentogami.contracts import SpecRef
from agentogami.hosts.blueprint import _live_step
from agentogami.hosts.delivery_receipt import (RECEIPT_SUBJECT, check_receipt, delivered, receipt_state, record_receipt)
from agentogami.hosts.spec_approval import DELIVER_SUBJECT, SPEC_SUBJECT, record_spec_decision
from tests.hosts.test_quality_named_risk import owned, principal  # noqa: F401

SPEC = SpecRef(client_id='c1', name='orders', version='v2', spec_hash='a' * 64)
DIGEST = 'sha256:' + '1' * 64
RECEIPT = {'schema': 1, 'status': 'smoke_passed', 'client': 'orders', 'agentogami_version': '1', 'environment': 'dev',
           'image': {'ref': 'orders:1', 'digest': DIGEST, 'base': 'agentogami:1'}, 'health': {'service': 'app', 'status': 'healthy'},
           'steps': {'built': True, 'booted': True, 'smoke_passed': True}, 'smoke': 'ok', 'provider': 'offline-smoke',
           'note': 'A local try.', 'created_at': '2026-10-17T10:00:00+00:00'}


def deliver(store, wid, alice, spec=SPEC, key='d1'):
    return record_spec_decision(store, wid, alice, spec, decision='confirm', request_id=key, subject=DELIVER_SUBJECT)


def test_a_receipt_counts_only_for_a_delivered_version_and_only_that_one(owned):
    _, store, wid, alice = owned
    with pytest.raises(ValueError, match='Put this version live first'):
        record_receipt(store, wid, alice, SPEC, RECEIPT)
    assert receipt_state(store, wid, alice, SPEC) is None
    deliver(store, wid, alice)
    done = record_receipt(store, wid, alice, SPEC, RECEIPT)
    assert done['image_digest'] == DIGEST and done['provider'] == 'offline-smoke'
    assert receipt_state(store, wid, alice, SPEC) == {'image_digest': DIGEST, 'provider': 'offline-smoke',
                                                      'created_at': '2026-10-17T10:00:00+00:00', 'local': True}
    again = record_receipt(store, wid, alice, SPEC, RECEIPT)
    assert again['event_id'] == done['event_id'], 'the same receipt twice is one record'
    assert len([e for e in store._events(wid) if e.get('subject') == RECEIPT_SUBJECT]) == 1
    # a new version has neither a Deliver click nor a receipt, and the old receipt does not carry over
    newer = SPEC.model_copy(update={'version': 'v3', 'spec_hash': 'b' * 64})
    assert receipt_state(store, wid, alice, newer) is None and delivered(store, wid, alice, newer) is False
    with pytest.raises(ValueError, match='Put this version live first'):
        record_receipt(store, wid, alice, newer, RECEIPT)
    deliver(store, wid, alice, newer, key='d2')      # delivered, but its own receipt was never given
    assert delivered(store, wid, alice, newer) and receipt_state(store, wid, alice, newer) is None


def test_a_receipt_that_does_not_show_a_passed_healthy_build_is_refused(owned):
    _, store, wid, alice = owned
    deliver(store, wid, alice)

    def broken(path, value):
        raw = copy.deepcopy(RECEIPT)
        target = raw
        for key in path[:-1]:
            target = target[key]
        if value is KeyError:
            del target[path[-1]]
        else:
            target[path[-1]] = value
        return raw
    cases = [broken(('status',), 'failed'), broken(('schema',), 2), broken(('steps', 'smoke_passed'), False),
             broken(('steps', 'booted'), KeyError), broken(('image', 'digest'), 'latest'),
             broken(('image', 'digest'), 'sha256:xyz'), broken(('health', 'status'), 'unhealthy'),
             broken(('client',), 'another-agent'), {**RECEIPT, 'note': 'x' * 9000}, 'smoke_passed', None]
    for receipt in cases:
        with pytest.raises(ValueError):
            record_receipt(store, wid, alice, SPEC, receipt)
    assert receipt_state(store, wid, alice, SPEC) is None
    assert not [e for e in store._events(wid) if e.get('subject') == RECEIPT_SUBJECT]
    check_receipt(RECEIPT, SPEC)


def test_a_forged_or_other_subjects_record_is_not_a_receipt(owned):
    from agentogami.hosts.delivery_receipt import receipt_ref
    from agentogami.hosts.spec_approval import spec_subject_ref
    _, store, wid, alice = owned
    deliver(store, wid, alice)
    ref = spec_subject_ref(receipt_ref(SPEC))
    # the same reference confirmed under the approval's own subject is not a delivery receipt
    done = store.record_user_confirmation(wid, subject=SPEC_SUBJECT, subject_ref=ref, decision='confirm', request_id='x1')
    store.remember_result(wid, 'x1', {**done, '_pending': False})
    # an unfinished entry under the receipt subject is not one either
    store.record_user_confirmation(wid, subject=RECEIPT_SUBJECT, subject_ref=ref, decision='confirm', request_id='x2')
    assert receipt_state(store, wid, alice, SPEC) is None


def test_the_live_step_is_verified_only_by_the_click_and_the_receipt_of_the_current_build(owned):
    products, store, wid, alice = owned
    build = {'ref': SPEC.model_dump(mode='json')}

    def step(**changes):
        return _live_step(products, alice, wid, changes.get('build', build), changes.get('changed', False))
    assert step(build=None).state == 'unavailable' and step(changed=True).state == 'unavailable'
    assert step().state == 'unavailable', 'built is not delivered'
    deliver(store, wid, alice)
    # On a server that does not serve agents a click is a request nothing starts; no packaging promise
    assert (step().state, step().summary) == ('drafted', 'Go live requested — this server does not start agents yet.')
    record_receipt(store, wid, alice, SPEC, RECEIPT)       # `agentogami package --up`'s own offline-smoke receipt
    local = step()
    assert (local.state, local.summary) == ('drafted', 'Delivered — tested locally (not yet deployed).')
    assert 'Your agent is live' not in local.summary
    # the agent's name and its live version number, never a hash (lane A, D19 follow-up)
    from agentogami.hosts.product import principal_binding
    store.set_agent_name(wid, name='Blue Door FAQ', principal=principal_binding(alice))
    assert step().summary == 'Delivered — tested locally (not yet deployed): Blue Door FAQ.'
    status = store.status(wid)
    status['spec_current'] = 3
    store._write_status(wid, status)
    assert step().summary == 'Delivered — tested locally (not yet deployed): Blue Door FAQ · Version 3.'
    # a receipt that names a real provider (and one with no provider at all is NOT trusted as one) makes it Live
    record_receipt(store, wid, alice, SPEC, {**RECEIPT, 'provider': ''})
    assert step().state == 'drafted'
    record_receipt(store, wid, alice, SPEC, {**RECEIPT, 'provider': 'compose-prod'})
    live = step()
    assert (live.state, live.summary) == ('verified', 'Your agent is live: Blue Door FAQ · Version 3.')
    assert not any(part in live.summary for part in ('sha256', '1' * 12)), 'the image digest is never in the sentence'
    assert step(changed=True).state == 'unavailable', 'a build that changed since is not live'
    newer = {'ref': SPEC.model_copy(update={'version': 'v3', 'spec_hash': 'b' * 64}).model_dump(mode='json')}
    assert step(build=newer).state == 'unavailable'
