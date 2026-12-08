"""05.37: the purpose that was confirmed when an artifact was made, read from the workspace event order."""
from agentogami.hosts.brain_designer_facts import _index_of, confirmed_purposes, purpose_before
from agentogami.hosts.product import principal_binding
from tests.hosts.test_quality_named_risk import owned, principal  # noqa: F401

P1, P2, P3 = ('sha256:' + c * 64 for c in '123')


def confirm(store, wid, actor, ref, request, *, forged=None):
    done = store.record_user_confirmation(wid, subject='needs', subject_ref=ref, decision='confirm', request_id=request)
    intent = {'owner': principal_binding(actor), 'subject_ref': forged or ref}
    store.remember_result(wid, request, {**done, '_pending': False, '_purpose': intent})


def test_the_purpose_at_an_event_is_the_last_confirmation_before_it(owned):
    _, store, wid, alice = owned
    confirm(store, wid, alice, P1, 'c1')
    store.record_event(wid, 'spec_proposed', {'hash': 'sha256:design-1'})
    confirm(store, wid, alice, P2, 'c2')
    store.record_event(wid, 'spec_proposed', {'hash': 'sha256:design-2'})
    events = store._events(wid)
    history = confirmed_purposes(store, wid, alice, events)
    assert [ref for _, ref in history] == [P1, P2]
    first = _index_of(events, lambda e: (e.get('payload') or {}).get('hash') == 'sha256:design-1')
    second = _index_of(events, lambda e: (e.get('payload') or {}).get('hash') == 'sha256:design-2')
    assert purpose_before(history, first) == P1 and purpose_before(history, second) == P2
    assert purpose_before(history, None) is None, 'an artifact with no event is never trusted'
    assert purpose_before(history, 0) is None, 'before any confirmation nothing was confirmed'
    assert _index_of(events, lambda e: e.get('type') == 'nope') is None


def test_only_complete_owner_bound_confirmations_count(owned):
    _, store, wid, alice = owned
    confirm(store, wid, alice, P1, 'c1')
    store.record_user_confirmation(wid, subject='needs', subject_ref=P2, decision='confirm', request_id='half')   # unfinished
    confirm(store, wid, alice, P3, 'forged', forged=P1)                                    # entry names another reference
    store.record_user_confirmation(wid, subject='business', subject_ref=P2, decision='confirm', request_id='other')
    events = store._events(wid)
    assert [ref for _, ref in confirmed_purposes(store, wid, alice, events)] == [P1]
    assert confirmed_purposes(store, wid, principal(subject='u2'), events) == [], 'another person inherits nothing'
