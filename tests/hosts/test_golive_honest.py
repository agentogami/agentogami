"""Go live on a server that does not start agents said "Go live confirmed",
ticked every step and Home said "Live v1" for any committed build.

The host now has ONE live fact (`live_fact.py`, the blueprint's former Live rule): the committed ref has the person's Go live
click AND (a receipt that is not a local test, or, where this server serves agents, the deployer's state file says that ref is
served and not stopped or failed). Home, the blueprint, the live view's off-server answer, the designer's Go live phase and
`list_my_agents` all read it. A click on a server that does not serve agents is recorded and named honestly.

A Go live record made while serving was off becomes a serve request when serving is switched on; that first request
now passes the same plan-slot check as a fresh click, and a refused one no longer counts as one of the plan's live agents.
No database, no model, no Docker: the deployer is its state file."""
import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from developer_harness import serve_state, write_state
from starlette.exceptions import HTTPException

from agentogami.hosts.blueprint import _live_step
from agentogami.hosts.delivery_receipt import record_receipt
from agentogami.hosts.golive_spool import request_id_for
from agentogami.hosts.live_fact import live_fact
from tests.hosts.test_delivery_receipt import RECEIPT
from tests.hosts.test_golive import click, golive_of, owned, requests_of, run  # noqa: F401 (fixture)
from tests.hosts.test_golive_deployer import SPEC

BUILD = {'ref': SPEC.model_dump(mode='json')}
OFF_STEP = 'Go live requested — this server does not start agents yet.'
PROVIDER = {**RECEIPT, 'client': SPEC.name, 'provider': 'compose-prod'}    # a receipt from a real provider


def test_a_click_on_a_server_that_does_not_serve_agents_is_not_live(tmp_path, owned):
    products, store, wid, alice = owned
    assert live_fact(store, wid, alice, SPEC).state == 'none'
    click(store, wid, alice)
    fact = live_fact(store, wid, alice, SPEC)
    assert (fact.state, fact.live) == ('requested', False), 'the click alone is a request, never live'
    step = _live_step(products, alice, wid, BUILD, False)
    assert (step.state, step.summary) == ('drafted', OFF_STEP)
    assert 'receipt' not in step.summary and 'packag' not in step.summary, 'no promise of a step this server has no control for'
    view = run(golive_of(tmp_path, products, alice, root=False).view(alice, wid))
    assert (view.configured, view.status) == (False, 'off')


def test_off_server_only_a_real_receipt_makes_it_live_and_the_live_view_says_so(tmp_path, owned):
    products, store, wid, alice = owned
    click(store, wid, alice)
    record_receipt(store, wid, alice, SPEC, {**PROVIDER, 'provider': 'offline-smoke'})
    assert live_fact(store, wid, alice, SPEC).state == 'local', 'a local test is not live'
    assert run(golive_of(tmp_path, products, alice, root=False).view(alice, wid)).status == 'off'
    record_receipt(store, wid, alice, SPEC, PROVIDER)
    assert live_fact(store, wid, alice, SPEC).live
    view = run(golive_of(tmp_path, products, alice, root=False).view(alice, wid))
    assert (view.configured, view.status) == (False, 'live'), 'the header reads the same fact as Home'


def test_on_a_serving_server_the_deployer_state_decides_without_a_round_trip(tmp_path, owned):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    spool = tmp_path / 'spool'

    def fact():
        return live_fact(store, wid, alice, SPEC, serving=golive.state_of(wid), served_here=True)
    write_state(spool, serve_state(wid, spec=SPEC))
    assert fact().state == 'none', 'a state file without the person\'s click is not live'
    click(store, wid, alice)
    assert fact().live, 'served for this exact ref, after the click: live (no receipt read back yet is needed)'
    write_state(spool, serve_state(wid, spec=SPEC, kind='stop', status='stopped', serving=False))
    assert (fact().state, fact().live) == ('stopped', False)
    write_state(spool, serve_state(wid, spec=SPEC, status='failed', serving=False))
    assert (fact().state, fact().live) == ('failed', False)
    write_state(spool, serve_state(wid, spec=SPEC, status='starting', serving=False))
    assert (fact().state, fact().live) == ('starting', False)
    local = serve_state(wid, spec=SPEC).model_copy(update={'receipt': {**PROVIDER, 'provider': 'offline-smoke'}})
    write_state(spool, local)
    assert fact().state == 'local', 'served on a stand-in model gateway is a test, not live'
    other = SPEC.model_copy(update={'version': 'v9', 'spec_hash': 'f' * 64})
    write_state(spool, serve_state(wid, spec=other))
    assert not fact().live, 'another version being served does not make this one live'
    assert requests_of(tmp_path) == [], 'reading the fact writes nothing'


class Gate:
    """Stands in for `Billing`: the plan allows `allowed` live agents."""

    def __init__(self, allowed: int) -> None:
        self.allowed, self.asked = allowed, []

    async def require_live_slot(self, principal: Any, live_now: int) -> None:
        self.asked.append(live_now)
        if live_now + 1 > self.allowed:
            raise HTTPException(402, detail={'code': 'plan_required', 'message': 'Your plan does not include another live agent.',
                                             'upgrade_url': '/pricing'})


def test_switching_serving_on_checks_the_plan_for_clicks_made_while_it_was_off(tmp_path):
    """Inference #8 of the investigation, confirmed: `desired()` reads an old Go live click as "serve" and `slot()` checks nothing
    while serving is off, so switching serving on started every earlier-clicked agent past the plan. Now the first request of
    each click asks the plan; a refused one is told plainly, writes no request, and stops counting as a live agent."""
    from agentogami.hosts.product import ProductServices
    from tests.hosts.test_quality_named_risk import principal
    products = ProductServices(tmp_path / 'workspaces')
    alice = principal()
    first, second = products.create(alice), products.create(alice)
    off = golive_of(tmp_path, products, alice, root=False)
    events = {}
    for wid in (first, second):    # both clicked while this server did not serve agents: nothing asked the plan
        events[wid] = click(products.owned(alice, wid), wid, alice, key='d-' + wid[-6:])['event_id']
        run(off.after_deliver(alice, wid))
    on = golive_of(tmp_path, products, alice)
    gate = Gate(allowed=1)
    on.kernel = SimpleNamespace(_billing=gate)
    refused = run(on.view(alice, first))
    assert (refused.status, refused.reason) == ('failed', 'Your plan does not include another live agent.')
    assert refused.refusal_code == 'plan_required', 'Studio words a later refusal by its code and opens the same dialog as the click'
    assert requests_of(tmp_path) == [], 'a refused click writes no serve request'
    served = run(on.view(alice, second))
    assert served.status in ('starting', 'waiting')
    assert requests_of(tmp_path) == [f'{request_id_for(second, events[second])}.json']
    assert gate.asked == [1, 0], 'the refused agent is not counted against the next one'
    run(on.view(alice, first))
    assert gate.asked == [1, 0], 'a refusal is final for that click: no second request, no second check'


@pytest.mark.parametrize('code,shown', [('insufficient_credits', 'insufficient_credits'), ('plan_required', 'plan_required'),
                                        (None, 'plan_required'), ('<script>', 'plan_required'), ('agent_paused', 'plan_required')])
def test_a_later_plan_refusal_keeps_only_a_neutral_code_studio_knows(tmp_path, owned, code, shown):
    """The refusal marker keeps the 402's code when it is one of the two a Go live can be refused for; anything else (none, a word
    Studio does not know, the paused agent's code) reads as `plan_required`, so the view never carries an unknown word."""
    products, store, wid, alice = owned

    class Refusing:
        async def require_live_slot(self, principal, live_now):
            raise HTTPException(402, detail={**({} if code is None else {'code': code}), 'message': 'No room on this plan.'})
    golive = golive_of(tmp_path, products, alice)
    golive.kernel = SimpleNamespace(_billing=Refusing())
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    view = run(golive.view(alice, wid))
    assert (view.status, view.refusal_code) == ('failed', shown)


def test_a_view_with_no_refusal_carries_no_code(tmp_path, owned):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    assert run(golive.view(alice, wid)).refusal_code is None


def test_a_fresh_click_on_a_serving_server_still_writes_its_request(tmp_path, owned):
    """The plan check of the first request does not stand in the way of a click the plan allows (the click itself was checked)."""
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    gate = Gate(allowed=1)
    golive.kernel = SimpleNamespace(_billing=gate)
    event = click(store, wid, alice)['event_id']
    run(golive.after_deliver(alice, wid))
    assert requests_of(tmp_path) == [f'{request_id_for(wid, event)}.json'] and gate.asked == [0]


def test_live_fact_is_one_rule(tmp_path):
    """The blueprint's Live step and Home read the moved rule, never a copy of it."""
    import inspect
    from agentogami.hosts import agent_home, blueprint
    assert 'receipt_state' not in inspect.getsource(blueprint._live_step)
    assert 'live_fact' in inspect.getsource(agent_home)
    assert asyncio.iscoroutinefunction(agent_home.home_agents)


def test_review_f2_an_earlier_version_still_served_keeps_the_agent_live_with_that_version(tmp_path, owned):
    """Review F2: v1 was put live and the deployer serves it; v2 is committed and not clicked. Customers use v1, so Home (and
    list_my_agents, which copies it) say live with version 1, the live view says v1 is live, and the blueprint says an earlier
    version is live. v2's own Go live stays open: v1 being live never passes it."""
    import threading
    from agentogami.hosts.agent_home import _live_refs
    from agentogami.hosts.live_fact import earlier_live
    from tests.hosts.test_golive_deployer import SPEC2
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice, ref=SPEC2)                  # v2 is the committed build
    event = click(store, wid, alice, ref=SPEC, key='d-v1')['event_id']
    write_state(tmp_path / 'spool', serve_state(wid, spec=SPEC).model_copy(update={    # serves v1, with the receipt it read back
        'request_id': request_id_for(wid, event), 'receipt': PROVIDER}))
    row = {'workspace_id': wid, 'spec_ref': SPEC2.model_dump(mode='json'), 'spec_current': 2,
           'build_keys': {'k1': {'version': 1, 'spec_ref': SPEC.model_dump(mode='json')},
                          'k2': {'version': 2, 'spec_ref': SPEC2.model_dump(mode='json')}}}
    state = golive.state_of(wid)
    assert not live_fact(store, wid, alice, SPEC2, serving=state, served_here=True).live, "v2's Go live is not passed by v1"
    assert earlier_live(store, wid, alice, SPEC2, state) == SPEC
    assert _live_refs(products, alice, [row], golive, threading.Event()) == {wid: (True, 1)}, 'Home: live, version 1'
    view = run(golive.view(alice, wid, write=False))
    assert (view.status, view.version.spec_hash, view.current, view.still_serving) == ('live', SPEC.spec_hash, False, None)
    step = _live_step(products, alice, wid, {'ref': SPEC2.model_dump(mode='json')}, False, state, True)
    assert (step.state, step.summary) == ('drafted', 'An earlier version is live; this version is not live yet.')
    # v2 clicked, its request not picked up yet: v1 still serves, and the live view names it so the header agrees with Home
    v2_event = click(store, wid, alice, ref=SPEC2, key='d-v2')['event_id']
    assert _live_refs(products, alice, [row], golive, threading.Event()) == {wid: (True, 1)}
    waiting = run(golive.view(alice, wid, write=False))
    assert waiting.status in ('waiting', 'starting') and waiting.current
    assert waiting.still_serving is not None and waiting.still_serving.spec_hash == SPEC.spec_hash
    # R2-2: the deployer works on v2 (starting) or v2 failed; its state is about v2 and `serving` is still v1 (golive_spool.py:138-139).
    # R3-1: such a state carries no receipt, so v1 counts only with a recorded receipt that is not a local test: none -> not live.
    for status in ('starting', 'failed'):
        write_state(tmp_path / 'spool', serve_state(wid, spec=SPEC2, status=status, serving=False).model_copy(update={
            'serving': SPEC, 'request_id': request_id_for(wid, v2_event)}))
        assert earlier_live(store, wid, alice, SPEC2, golive.state_of(wid)) is None, 'fail closed: nothing proves v1 is not a stand-in'
        assert _live_refs(products, alice, [row], golive, threading.Event()) == {wid: (False, None)}, status
    record_receipt(store, wid, alice, SPEC, PROVIDER)            # v1's real receipt (a live read records it, see the test below)
    for status in ('starting', 'failed'):
        about_v2 = serve_state(wid, spec=SPEC2, status=status, serving=False).model_copy(update={
            'serving': SPEC, 'request_id': request_id_for(wid, v2_event), 'reason': 'boom' if status == 'failed' else None})
        write_state(tmp_path / 'spool', about_v2)
        assert live_fact(store, wid, alice, SPEC2, serving=golive.state_of(wid), served_here=True).state == status
        assert _live_refs(products, alice, [row], golive, threading.Event()) == {wid: (True, 1)}, status
        shown = run(golive.view(alice, wid, write=False))
        assert shown.status == {"starting": "waiting", "failed": "failed"}[status] and shown.still_serving is not None and shown.still_serving.spec_hash == SPEC.spec_hash, status
    # a v1 whose recorded receipt is a local test is not "an earlier live version", whatever the state says
    record_receipt(store, wid, alice, SPEC, {**PROVIDER, 'provider': 'offline-smoke'})
    assert earlier_live(store, wid, alice, SPEC2, golive.state_of(wid)) is None
    assert _live_refs(products, alice, [row], golive, threading.Event()) == {wid: (False, None)}
    # a v1 the person never put live, or one served on a stand-in, is not "an earlier live version"
    stand_in = serve_state(wid, spec=SPEC).model_copy(update={'receipt': {**PROVIDER, 'provider': 'offline-smoke'}})
    assert earlier_live(store, wid, alice, SPEC2, stand_in) is None
    unclicked = products.create(alice)
    assert earlier_live(products.owned(alice, unclicked), unclicked, alice, SPEC2, serve_state(unclicked, spec=SPEC)) is None


def test_review_f3_two_first_requests_racing_for_the_last_slot_are_not_both_refused(tmp_path):
    """Review F3: the plan refusal marker was written after the slot lock was released, so two first requests racing for one slot
    could both read the other as meant to serve and both be refused. The marker is now written inside the lock."""
    from agentogami.hosts.product import ProductServices
    from tests.hosts.test_quality_named_risk import principal
    products = ProductServices(tmp_path / 'workspaces')
    alice = principal()
    first, second = products.create(alice), products.create(alice)
    for wid in (first, second):    # clicked while serving was off
        click(products.owned(alice, wid), wid, alice, key='d-' + wid[-6:])
    on = golive_of(tmp_path, products, alice)

    class Slow(Gate):
        async def require_live_slot(self, principal: Any, live_now: int) -> None:
            await asyncio.sleep(0.05)
            await super().require_live_slot(principal, live_now)
    on.kernel = SimpleNamespace(_billing=Slow(allowed=1))
    write_refusal = on._refuse_held

    def slow_disk(rid, reason, code=None):      # a slow write widens the window between the refusal and its marker
        import time
        time.sleep(0.2)
        write_refusal(rid, reason, code)
    on._refuse_held = slow_disk

    async def both():
        return await asyncio.gather(on.view(alice, first), on.view(alice, second))
    views = run(both())
    assert sorted(view.status for view in views) == ['failed', 'waiting'], [view.status for view in views]
    assert len(requests_of(tmp_path)) == 1, 'exactly one agent takes the one slot'


def test_review_r2_3_a_stop_the_deployer_has_not_processed_yet_is_not_live(tmp_path, owned):
    """R2-3: after the person's Stop, `delivered()` stays true and the deployer's state still says live until it processes the
    request. The person's newest serving record decides: a Stop is not live (Home, the blueprint, the phase), nor an earlier
    version that was stopped."""
    import threading
    from agentogami.hosts.agent_home import _live_refs
    from agentogami.hosts.live_fact import earlier_live
    from agentogami.hosts.spec_approval import SERVING_SUBJECT, record_spec_decision
    from tests.hosts.test_golive_deployer import SPEC2
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    click(store, wid, alice)
    write_state(tmp_path / 'spool', serve_state(wid, spec=SPEC))
    row = {'workspace_id': wid, 'spec_ref': SPEC.model_dump(mode='json'), 'spec_current': 1}
    assert _live_refs(products, alice, [row], golive, threading.Event()) == {wid: (True, 1)}
    record_spec_decision(store, wid, alice, SPEC, decision='reject', request_id='stop-1', subject=SERVING_SUBJECT)
    fact = live_fact(store, wid, alice, SPEC, serving=golive.state_of(wid), served_here=True)
    assert (fact.state, fact.live) == ('stopped', False)
    assert _live_refs(products, alice, [row], golive, threading.Event()) == {wid: (False, None)}
    assert earlier_live(store, wid, alice, SPEC2, golive.state_of(wid)) is None, 'a stopped earlier version is not live either'
    step = _live_step(products, alice, wid, BUILD, False, golive.state_of(wid), True)
    assert step.state == 'unavailable' and step.summary.startswith('Stopped')
    record_spec_decision(store, wid, alice, SPEC, decision='confirm', request_id='start-1', subject=SERVING_SUBJECT)
    assert live_fact(store, wid, alice, SPEC, serving=golive.state_of(wid), served_here=True).live, 'a newer Start is live again'


def test_review_r3_1_a_live_read_records_the_receipt_of_the_version_the_state_is_about(tmp_path, owned):
    """R3-1 (2): v2's click makes it the view's target, so the receipt of v1 (the version the deployer's live state is about) was
    never recorded when nobody read the view while v1 answered its own request. A live read now records it for that version too,
    under the same checks (its request, export sha256, SpecRef, the person's click). A stand-in v1 recorded that way stays not
    live; a real one is live while v2 starts."""
    import hashlib
    import json
    import threading
    from agentogami.hosts.agent_home import _live_refs
    from agentogami.hosts.delivery_receipt import receipt_state
    from agentogami.hosts.golive_spool import DONE, REQUESTS, atomic_write
    from tests.hosts.test_golive_deployer import SPEC2
    row = {'workspace_id': None, 'spec_ref': SPEC2.model_dump(mode='json'), 'spec_current': 2,
           'build_keys': {'k1': {'version': 1, 'spec_ref': SPEC.model_dump(mode='json')}}}

    def served_v1(receipt):
        products, store, wid, alice = owned if receipt is PROVIDER else (owned[0], *_fresh(owned))
        golive = golive_of(tmp_path / wid, products, alice, ref=SPEC2)
        rid = request_id_for(wid, click(store, wid, alice, ref=SPEC, key='d-v1')['event_id'])
        sha = hashlib.sha256(b'v1 export').hexdigest()
        done = tmp_path / wid / 'spool' / REQUESTS / DONE
        done.mkdir(parents=True)
        atomic_write(done / f'{rid}.json', json.dumps({'request_id': rid, 'kind': 'serve', 'export_sha256': sha}))
        write_state(tmp_path / wid / 'spool', serve_state(wid, spec=SPEC).model_copy(update={
            'request_id': rid, 'export_sha256': sha, 'receipt': receipt}))
        click(store, wid, alice, ref=SPEC2, key='d-v2')                  # v2 is now the view's target
        assert receipt_state(store, wid, alice, SPEC) is None
        run(golive.view(alice, wid))                                      # a live read (it also spools v2's request)
        return products, store, wid, alice, golive

    products, store, wid, alice, golive = served_v1({**PROVIDER, 'provider': 'offline-smoke'})
    assert receipt_state(store, wid, alice, SPEC)['local'] is True, "v1's read-back receipt was recorded"
    assert _live_refs(products, alice, [{**row, 'workspace_id': wid}], golive, threading.Event()) == {wid: (False, None)}
    products, store, wid, alice, golive = served_v1(PROVIDER)
    assert receipt_state(store, wid, alice, SPEC)['local'] is False
    assert _live_refs(products, alice, [{**row, 'workspace_id': wid}], golive, threading.Event()) == {wid: (True, 1)}


def _fresh(owned):
    products, _, _, alice = owned
    wid = products.create(alice)
    return products.owned(alice, wid), wid, alice


def test_a_version_that_did_not_go_live_leaves_the_one_that_answers_live_on_every_page(tmp_path, owned):
    """Version 2 failed while version 1 went on answering, and Studio said "Nothing is live yet": the builds' version texts are hashes, no
    page could read a number from them, and the pages took the newest request's status for the agent's."""
    from agentogami.hosts.agent_next import live_of
    from tests.hosts.test_golive_deployer import SPEC2
    old, new = (ref.model_copy(update={'version': ref.spec_hash[:12]}) for ref in (SPEC, SPEC2))
    products, store, wid, alice = owned
    operator = alice.model_copy(update={'scopes': frozenset({'operator'})})      # who sees the server's own addresses, so a snippet here
    golive = golive_of(tmp_path, products, operator, ref=new)
    click(store, wid, alice, ref=old, key='d-v1')
    record_receipt(store, wid, alice, old, PROVIDER)
    event = click(store, wid, alice, ref=new, key='d-v2')['event_id']
    kept = store.status
    store.status = lambda workspace: {**kept(workspace), 'build_keys': {
        'k1': {'version': 1, 'spec_ref': old.model_dump(mode='json')}, 'k2': {'version': 2, 'spec_ref': new.model_dump(mode='json')}}}
    products.owned = lambda *_: store

    def seen(status, revert=None):
        found = serve_state(wid, spec=new, status=status, serving=False).model_copy(update={
            'serving': old, 'request_id': request_id_for(wid, event), 'revert': revert,
            'chat_url': 'http://127.0.0.1:18470/chat', 'api_url': 'http://127.0.0.1:18470', 'public_key': 'gl' + 'b' * 24,
            'reason': 'This version did not start.' if status == 'failed' else None})
        write_state(tmp_path / 'spool', found)
        view = run(golive.view(operator, wid, write=False))
        return found, view, live_of(view, 2)
    for status, revert in (('starting', None), ('failed', 'restored'), ('failed', 'mixed')):
        state, view, strip = seen(status, revert)
        assert (view.still_serving.number, view.version.number) == (1, 2)
        assert (strip.still_serving, strip.earlier_answers, strip.version) == (1, True, 2)
        assert view.snippet, 'the widget on the client\'s website goes on answering'
        assert view.documents_mixed is (revert == 'mixed')
        assert view.reason in (None, 'This version did not start.') or status == 'starting', 'which version answers is a fact of its own'
        assert state.answers, 'its conversations, cards, mail and counts are read as before'
    assert not serve_state(wid, spec=new, status='failed', serving=False).answers
    assert not serve_state(wid, spec=new, kind='stop', status='stopped', serving=False).answers


def test_right_after_a_click_the_version_that_answers_is_the_live_one_not_the_one_clicked(tmp_path, owned):
    """For some seconds, until the deployer takes the request up, its state is still about the version that serves."""
    from agentogami.hosts.agent_next import live_of
    from tests.hosts.test_golive_deployer import SPEC2
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice, ref=SPEC2)
    click(store, wid, alice, ref=SPEC, key='d-v1')
    record_receipt(store, wid, alice, SPEC, PROVIDER)
    write_state(tmp_path / 'spool', serve_state(wid, spec=SPEC))
    click(store, wid, alice, ref=SPEC2, key='d-v2')
    view = run(golive.view(alice, wid, write=False))
    assert view.status in ('starting', 'waiting') and view.still_serving.spec_hash == SPEC.spec_hash and not view.again
    assert live_of(view, 2).earlier_answers


@pytest.mark.parametrize('refresh', [True, False])
def test_the_live_version_started_again_is_live_all_the_while(tmp_path, owned, refresh):
    """A Refresh read as "Going live · version 4 is built" although version 4 was live and went on answering."""
    from agentogami.hosts.agent_next import live_of
    from agentogami.hosts.golive import StartBody
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    click(store, wid, alice)
    record_receipt(store, wid, alice, SPEC, PROVIDER)
    write_state(tmp_path / 'spool', serve_state(wid, spec=SPEC))
    run(golive.start(alice, wid, StartBody(request_id='again', origins=[], refresh=refresh)))
    rid = request_id_for(wid, golive.desired(store, wid, alice, SPEC)[1])

    def seen(**state):
        if state:
            found = serve_state(wid, spec=SPEC, status=state.pop('status')).model_copy(update={'request_id': rid, 'serving': SPEC, **state})
            write_state(tmp_path / 'spool', found)
        view = run(golive.view(alice, wid, write=False))
        return view, live_of(view, 1)
    for state in ({}, {'status': 'starting'}, {'status': 'failed', 'revert': 'restored', 'reason': 'This version did not start.'}):
        view, strip = seen(**state)
        assert view.status != 'live' and view.again and view.still_serving is None, state
        assert (strip.earlier_answers, strip.again) == (True, 'refresh' if refresh else 'start')
    view, strip = seen(status='starting', replacing=True)
    assert not view.again and not strip.earlier_answers, 'on a server without room for two it does not answer until the new copy does'
    view, strip = seen(status='failed', revert='down', serving=None)
    assert not view.again and not strip.earlier_answers, 'nothing serves'
    view, strip = seen(status='live')
    assert not view.again and strip.again is None
