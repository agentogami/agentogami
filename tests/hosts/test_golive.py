"""Go live starts serving the agent; the platform app's side (golive.py, design/go-live-d353.md).

The app writes a request only for a person's ledger record, never starts anything itself, and records the 05.52 receipt
only when the deployer's state answers exactly its request (request id, export sha256, SpecRef). The deployer here is the
real one (golive_deployer.py) with Docker and HTTP stand-ins, over the same spool."""
import asyncio
import hashlib
import json

import pytest
from starlette.exceptions import HTTPException

from agentogami.contracts import Principal, PrincipalKind
from agentogami.hosts.blueprint import _live_step
from agentogami.hosts.client_export import ExportRefused
from agentogami.hosts.delivery_receipt import delivered, receipt_state
from agentogami.hosts.golive import GoLive, StartBody, StopBody, golive_for
from agentogami.hosts.golive_spool import ServeRequest, ServeState, atomic_write, request_id_for
from agentogami.hosts.spec_approval import DELIVER_SUBJECT, SERVING_SUBJECT, record_spec_decision, spec_approval_state
from tests.hosts.test_golive_deployer import (CLIENT_POLICY, EXCEPTION, NEEDS_A_ROUTE, ROLES_V1, SPEC, SPEC2, deployer_of, export_zip,
                                              routes_file_of, routes_yaml, stamped)
from tests.hosts.test_quality_named_risk import Authority, principal

DATA = export_zip()


@pytest.fixture
def owned(tmp_path):
    from agentogami.hosts.product import ProductServices
    products = ProductServices(tmp_path / 'workspaces')
    alice = principal()
    wid = products.create(alice)
    return products, products.owned(alice, wid), wid, alice


class Exporter:
    def __init__(self, data=DATA, refuse=None):
        self.data, self.refuse, self.calls, self.expected, self.relays = data, refuse, [], [], []

    async def export(self, principal_, wid, *, client, audience, channels, expected=None, email_relay=False):
        self.calls.append((wid, client, audience, channels))
        self.expected.append(expected)
        self.relays.append(email_relay)     # Go live's export carries an emailing agent as a relay through the platform
        if self.refuse:
            raise ExportRefused(self.refuse)
        return self.data if expected is None else stamped(self.data, expected)    # the real export names the build it packaged


def golive_of(tmp_path, products, alice, *, ref=SPEC, audience='customer', exporter=None, root=True):
    golive = GoLive(None, products, Authority(alice), tmp_path / 'spool' if root else None, exporter=exporter or Exporter())
    golive.committed = [ref, audience]
    golive._committed = lambda actor, wid: tuple(golive.committed)
    golive.origins = {}      # version number -> every SpecRef it has been committed as (its original build and each restore of it)
    golive._served_as = lambda actor, wid, to: golive.origins.get(to, [])
    return golive


def click(store, wid, alice, ref=SPEC, key='d1'):
    return record_spec_decision(store, wid, alice, ref, decision='confirm', request_id=key, subject=DELIVER_SUBJECT)


def run(coro):
    return asyncio.run(coro)


def requests_of(tmp_path, folder=''):
    base = tmp_path / 'spool' / 'requests' / folder
    return sorted(path.name for path in base.glob('gl-*.json')) if base.is_dir() else []


def serve_with_deployer(tmp_path, **kwargs):
    deployer = deployer_of(tmp_path, **kwargs)
    deployer.heartbeat()
    return deployer, deployer.tick()


def test_go_live_writes_one_request_and_the_receipt_waits_for_the_read_back(tmp_path, owned):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    assert run(golive.view(alice, wid)).status == 'not_live', 'nothing serves before the click'
    assert requests_of(tmp_path) == []
    event = click(store, wid, alice)['event_id']
    run(golive.after_deliver(alice, wid))
    rid = request_id_for(wid, event)
    assert requests_of(tmp_path) == [f'{rid}.json']
    sent = ServeRequest.model_validate(json.loads((tmp_path / 'spool' / 'requests' / f'{rid}.json').read_text()))
    zipped = (tmp_path / 'spool' / 'requests' / f'{rid}.zip').read_bytes()
    assert (sent.kind, sent.reason, sent.spec_ref, sent.audience) == ('serve', 'go_live', SPEC, 'customer')
    assert sent.export_sha256 == hashlib.sha256(zipped).hexdigest()
    assert golive.exporter.calls == [(wid, 'agent', 'customer', ('authenticated_api', 'public_widget'))]
    assert golive.exporter.relays == [True], "Go live's export is the only one that carries email"
    assert golive.exporter.expected == [SPEC], 'B3-08: the export is asked for the build the request names'
    waiting = run(golive.view(alice, wid))
    assert (waiting.status, waiting.deployer_running) == ('waiting', False) and 'deployer is not running' in waiting.reason
    assert golive.exporter.calls.__len__() == 1, 'a read never packages the same record twice'
    assert receipt_state(store, wid, alice, SPEC) is None
    serve_with_deployer(tmp_path)
    live = run(golive.view(alice, wid))
    assert (live.status, live.current, live.version.spec_hash, live.local) == ('live', True, SPEC.spec_hash, True)
    # A client never sees this server's loopback addresses; the operator still does
    assert (live.chat_url, live.api_url, live.snippet) == (None, None, None) and live.public_key
    assert '127.0.0.1' not in live.model_dump_json() and live.allowed_origins == []
    assert live.can_stop and not live.can_start
    # f7 review: the server's secret-file paths go only to the operator, never to the client who owns the workspace
    assert (live.identity_secret_file, live.staff_token_file) == (None, None)
    operator = alice.model_copy(update={'scopes': frozenset({'operator'})})
    shown = run(golive_of(tmp_path, products, operator).view(operator, wid, write=False))
    assert shown.identity_secret_file.endswith('/secrets/identity_secret') and shown.staff_token_file.endswith('/staff_token')
    assert shown.chat_url == 'http://127.0.0.1:18470/chat' and shown.api_url == 'http://127.0.0.1:18470'
    assert shown.snippet == f'<script src="http://127.0.0.1:18470/widget.js" data-key="{shown.public_key}" async></script>'
    assert shown.allowed_origins == ['http://127.0.0.1:18470']
    found = receipt_state(store, wid, alice, SPEC)
    assert found is not None and found['local'] is True, 'recorded only after the deployer read it back'
    step = _live_step(products, alice, wid, {'ref': SPEC.model_dump(mode='json')}, False,
                      golive.state_of(wid), True)
    assert step.summary.startswith('Delivered — tested locally (not yet deployed)')


def test_a_state_that_does_not_answer_this_request_records_nothing(tmp_path, owned):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    event = click(store, wid, alice)['event_id']
    run(golive.after_deliver(alice, wid))
    rid = request_id_for(wid, event)
    serve_with_deployer(tmp_path)
    path = tmp_path / 'spool' / 'state' / f'{wid}.json'
    good = json.loads(path.read_text())
    for forged in ({**good, 'request_id': request_id_for(wid, 'other')}, {**good, 'export_sha256': 'f' * 64},
                   {**good, 'serving': SPEC2.model_dump(mode='json')}, {**good, 'status': 'starting'}):
        atomic_write(path, json.dumps(forged))
        run(golive.view(alice, wid))
        assert receipt_state(store, wid, alice, SPEC) is None, forged
    atomic_write(path, json.dumps(good))
    assert run(golive.view(alice, wid)).status == 'live' and receipt_state(store, wid, alice, SPEC) is not None
    assert rid == good['request_id']


def test_a_crash_between_the_click_and_the_spool_is_repaired_by_the_next_read(tmp_path, owned):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    event = click(store, wid, alice)['event_id']          # the click is recorded, the process dies before the spool
    assert requests_of(tmp_path) == []
    view = run(golive.view(alice, wid))
    assert requests_of(tmp_path) == [f'{request_id_for(wid, event)}.json'] and view.status == 'waiting'


def test_stop_and_start_are_the_persons_records_and_start_names_the_websites(tmp_path, owned):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    serve_with_deployer(tmp_path)
    assert run(golive.view(alice, wid)).status == 'live'
    stopped = run(golive.stop(alice, wid, StopBody(request_id='s1')))
    assert spec_approval_state(store, wid, alice, SPEC, subject=SERVING_SUBJECT).rejected
    pending = [ServeRequest.model_validate(json.loads((tmp_path / 'spool' / 'requests' / name).read_text()))
               for name in requests_of(tmp_path)]
    assert [(item.kind, item.reason) for item in pending] == [('stop', 'stop')] and stopped.status == 'stopping'
    again = run(golive.stop(alice, wid, StopBody(request_id='s2')))
    assert len(requests_of(tmp_path)) == 1, 'a second stop records nothing new'
    serve_with_deployer(tmp_path)
    stopped = run(golive.view(alice, wid))
    assert (stopped.status, stopped.can_start, stopped.can_stop) == ('stopped', True, False)
    started = run(golive.start(alice, wid, StartBody(request_id='g1', origins=['https://Bakery.example'])))
    assert started.status == 'starting' and started.step == 'waiting for the server'
    [name] = requests_of(tmp_path)
    request = ServeRequest.model_validate(json.loads((tmp_path / 'spool' / 'requests' / name).read_text()))
    assert (request.kind, request.reason, request.allowed_origins) == ('serve', 'start', ('https://bakery.example',))
    serve_with_deployer(tmp_path)
    live = run(golive.view(alice, wid))
    assert live.status == 'live' and 'https://bakery.example' in live.allowed_origins
    assert again.status == 'stopping'


def test_only_the_current_human_owner_can_see_or_change_serving(tmp_path, owned):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    click(store, wid, alice)
    service = Principal(client_id='c1', tenant_id='t1', subject_id='u1', kind=PrincipalKind.SERVICE, scopes=frozenset())
    for call in (golive.view(service, wid), golive.start(service, wid, StartBody(request_id='x')),
                 golive.stop(service, wid, StopBody(request_id='x'))):
        with pytest.raises(HTTPException) as refused:
            run(call)
        assert refused.value.status_code in (403, 404)
    bob = principal('u2')
    with pytest.raises(HTTPException) as refused:
        run(golive.view(bob, wid))
    assert refused.value.status_code == 404
    assert requests_of(tmp_path) == [], 'no request without the owner'
    stale = GoLive(None, products, Authority(), tmp_path / 'spool', exporter=Exporter())   # alice is not the current binding
    with pytest.raises(HTTPException) as refused:
        run(stale.view(alice, wid))
    assert refused.value.status_code == 403


def test_a_server_that_does_not_serve_agents_keeps_the_package_path(tmp_path, owned, monkeypatch):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice, root=False)
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    assert run(golive.view(alice, wid)).model_dump(include={'configured', 'status'}) == {'configured': False, 'status': 'off'}
    with pytest.raises(HTTPException) as refused:
        run(golive.start(alice, wid, StartBody(request_id='x')))
    assert refused.value.status_code == 409 and not (tmp_path / 'spool').exists()
    monkeypatch.delenv('AGENTOGAMI_GOLIVE_DIR', raising=False)
    assert golive_for(None, products, Authority(alice)).configured is False
    assert golive_for(None, products, Authority(alice), {'AGENTOGAMI_GOLIVE_DIR': str(tmp_path)}).root == tmp_path


def test_an_export_refusal_is_shown_once_and_a_new_click_tries_again(tmp_path, owned):
    products, store, wid, alice = owned
    exporter = Exporter(refuse='capabilities: only retrieval are supported in this slice')
    golive = golive_of(tmp_path, products, alice, exporter=exporter)
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    failed = run(golive.view(alice, wid))
    assert failed.status == 'failed' and failed.reason.startswith('The agent could not be packaged: capabilities')
    assert len(exporter.calls) == 1 and requests_of(tmp_path) == []
    exporter.refuse = 'workspace build or approved skills changed during export; retry'
    with pytest.raises(HTTPException) as busy:      # a build that moved during packaging: no marker, the next read retries
        run(golive.start(alice, wid, StartBody(request_id='g1')))
    assert busy.value.status_code == 409 and requests_of(tmp_path) == []
    exporter.refuse = None
    assert run(golive.view(alice, wid)).status == 'waiting' and len(requests_of(tmp_path)) == 1


def test_a_newer_build_does_not_stop_the_live_version_and_stop_still_reaches_it(tmp_path, owned):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    serve_with_deployer(tmp_path)
    golive.committed = [SPEC2, 'customer']        # a new build, not yet live
    view = run(golive.view(alice, wid))
    assert (view.status, view.current, view.version.spec_hash, view.can_stop, view.can_start) == (
        'live', False, SPEC.spec_hash, True, False)
    run(golive.stop(alice, wid, StopBody(request_id='s1')))
    assert spec_approval_state(store, wid, alice, SPEC, subject=SERVING_SUBJECT).rejected
    with pytest.raises(HTTPException) as refused:
        run(golive.start(alice, wid, StartBody(request_id='g1')))
    assert refused.value.status_code == 409, 'the new build needs its own Go live'


RESTORED = SPEC.model_copy(update={'version': 'v1-restored', 'spec_hash': '3' * 64})
"""05.10 commits a restore as a build of its own (a request-specific version, hence a new SpecRef) whose origin is version 1."""


def test_returning_to_a_version_served_before_serves_the_restored_build_when_serving(tmp_path, owned):
    """Version 1 was put live by the person once; a restore of it while version 2 serves
    serves the restored build at once."""
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice, ref=SPEC)
    click(store, wid, alice, SPEC, key='d1')
    run(golive.after_deliver(alice, wid))
    serve_with_deployer(tmp_path)               # version 1 served
    golive.committed = [SPEC2, 'customer']
    click(store, wid, alice, SPEC2, key='d2')
    run(golive.after_deliver(alice, wid))
    serve_with_deployer(tmp_path)               # version 2 serves now
    golive.committed = [RESTORED, 'customer']   # 05.10 restored v1 (a new committed build of its own)
    golive.origins = {1: [SPEC]}
    run(golive.after_restore(alice, wid, 'restore-1', 1, RESTORED))
    assert spec_approval_state(store, wid, alice, RESTORED, subject=SERVING_SUBJECT).approved
    [name] = requests_of(tmp_path)               # the serving of v1 and v2 were read back and retired; this one is new
    request = ServeRequest.model_validate(json.loads((tmp_path / 'spool' / 'requests' / name).read_text()))
    assert (request.kind, request.reason, request.spec_ref) == ('serve', 'restore', RESTORED)
    serve_with_deployer(tmp_path)
    live = run(golive.view(alice, wid))
    assert (live.status, live.version.spec_hash, live.current) == ('live', RESTORED.spec_hash, True)
    assert delivered(store, wid, alice, RESTORED) and receipt_state(store, wid, alice, RESTORED) is not None


def test_returning_to_a_version_never_served_commits_it_but_does_not_serve_it(tmp_path, owned):
    """B3-11, version 1 never passed through Go live (no deliver or serving record). A restore of it while version 2
    serves commits it and serves nothing new; the person presses Go live on it as usual."""
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice, ref=SPEC2)
    click(store, wid, alice, SPEC2, key='d2')
    run(golive.after_deliver(alice, wid))
    serve_with_deployer(tmp_path)               # version 2 serves; version 1 never did
    before = requests_of(tmp_path, 'done')
    golive.committed = [RESTORED, 'customer']
    golive.origins = {1: [SPEC]}
    run(golive.after_restore(alice, wid, 'restore-1', 1, RESTORED))
    assert not spec_approval_state(store, wid, alice, RESTORED, subject=SERVING_SUBJECT).approved, 'no serving record was made'
    assert requests_of(tmp_path) == [] and requests_of(tmp_path, 'done') == before, 'no new request: version 2 keeps serving'
    kept = run(golive.view(alice, wid))
    assert (kept.status, kept.version.spec_hash, kept.current, kept.can_start) == ('live', SPEC2.spec_hash, False, False)
    # the usual path: the person's own Go live click on the restored build serves it
    click(store, wid, alice, RESTORED, key='d3')
    run(golive.after_deliver(alice, wid))
    serve_with_deployer(tmp_path)
    live = run(golive.view(alice, wid))
    assert (live.status, live.version.spec_hash, live.current) == ('live', RESTORED.spec_hash, True)


BUILD_B = SPEC.model_copy(update={'version': 'b-never-clicked', 'spec_hash': '5' * 64})
RESTORED_AGAIN = SPEC.model_copy(update={'version': 'v1-restored-again', 'spec_hash': '4' * 64})


def test_a_build_committed_after_the_restore_is_not_given_the_restores_serving_record(tmp_path, owned):
    """Review of W5: `after_restore` named version `to` but recorded serving for whatever was committed when it ran. Build B landed
    after the restore committed R (or the restore POST was replayed later): B would be served without its own Go live. Only the
    restored build itself is served."""
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice, ref=SPEC)
    click(store, wid, alice, SPEC, key='d1')
    run(golive.after_deliver(alice, wid))
    serve_with_deployer(tmp_path)
    golive.committed = [SPEC2, 'customer']
    click(store, wid, alice, SPEC2, key='d2')
    run(golive.after_deliver(alice, wid))
    serve_with_deployer(tmp_path)               # version 2 serves; version 1 was put live before
    golive.committed = [BUILD_B, 'customer']    # not the restored build R: B landed after the restore committed R
    golive.origins = {1: [SPEC]}
    run(golive.after_restore(alice, wid, 'restore-1', 1, RESTORED))      # also what a replayed restore POST does
    assert not spec_approval_state(store, wid, alice, BUILD_B, subject=SERVING_SUBJECT).approved, 'B was not clicked'
    assert not spec_approval_state(store, wid, alice, RESTORED, subject=SERVING_SUBJECT).approved
    assert requests_of(tmp_path) == [], 'no request for B, and none for R, which is no longer the committed build'


def test_a_second_restore_of_a_version_put_live_only_as_an_earlier_restore_is_served_at_once(tmp_path, owned):
    """Review of W5, emergency rollback: version 1 never went live as built; its restore R1 was put live by the person. Restoring
    version 1 again (R2) must be served at once: R1 is an earlier serving of version 1."""
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice, ref=SPEC2)
    click(store, wid, alice, SPEC2, key='d2')
    run(golive.after_deliver(alice, wid))
    serve_with_deployer(tmp_path)
    golive.committed, golive.origins = [RESTORED, 'customer'], {1: [SPEC]}      # R1 is committed; version 1 was never live
    run(golive.after_restore(alice, wid, 'restore-1', 1, RESTORED))
    assert requests_of(tmp_path) == [], 'version 1 was not live before: R1 is not served at once'
    click(store, wid, alice, RESTORED, key='d3')                  # the person presses Go live on R1
    run(golive.after_deliver(alice, wid))
    serve_with_deployer(tmp_path)
    assert golive.state_of(wid).serving == RESTORED
    golive.committed = [RESTORED_AGAIN, 'customer']               # an emergency return to version 1
    golive.origins = {1: [SPEC, RESTORED]}                         # the original and its earlier restore
    run(golive.after_restore(alice, wid, 'restore-2', 1, RESTORED_AGAIN))
    assert spec_approval_state(store, wid, alice, RESTORED_AGAIN, subject=SERVING_SUBJECT).approved
    [name] = requests_of(tmp_path)
    request = ServeRequest.model_validate(json.loads((tmp_path / 'spool' / 'requests' / name).read_text()))
    assert (request.kind, request.reason, request.spec_ref) == ('serve', 'restore', RESTORED_AGAIN)


def test_a_restore_while_not_serving_starts_nothing(tmp_path, owned):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    run(golive.after_restore(alice, wid, 'restore-1', 1, SPEC))
    assert requests_of(tmp_path) == []
    assert not spec_approval_state(store, wid, alice, SPEC, subject=SERVING_SUBJECT).approved


def test_a_failed_go_live_says_why_and_that_the_previous_version_keeps_serving(tmp_path, owned):
    from tests.hosts.test_golive_deployer import Docker, NthDocker
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    serve_with_deployer(tmp_path)
    golive.committed = [SPEC2, 'customer']
    click(store, wid, alice, SPEC2, key='d2')
    run(golive.after_deliver(alice, wid))
    serve_with_deployer(tmp_path, docker=NthDocker({('knowledge', 1): 1}))     # the new load fails once; the previous version's reload works
    failed = run(golive.view(alice, wid))
    assert failed.status == 'failed' and 'knowledge could not be loaded' in failed.reason
    assert failed.reason.endswith('The previous version keeps serving.') and failed.can_start
    assert receipt_state(store, wid, alice, SPEC2) is None
    state = ServeState.model_validate(json.loads((tmp_path / 'spool' / 'state' / f'{wid}.json').read_text()))
    assert state.serving == SPEC


def test_issue80_refresh_knowledge_is_offered_only_while_live_on_the_current_build_and_reports_running_failed_and_reverted(tmp_path, owned):
    """Issue #80 gap 3: `POST /designer/live/start` already works while live (a new serve request for the same build; the deployer keeps
    the previous version and reverts to it on a failure). The view says when that is valid (`can_refresh`) and the state of one that is
    in flight (`refresh`: running, reverted). Never offered before Go live, when stopped, when a newer build is the target, for a server
    that serves nothing, or for anyone but the current human owner."""
    from tests.hosts.test_golive_deployer import Docker, NthDocker
    from agentogami.hosts.live_fact import live_fact
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    view = run(golive.view(alice, wid))
    assert (view.can_refresh, view.refresh) == (False, None), 'not before Go live'
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    waiting = run(golive.view(alice, wid))
    assert (waiting.can_refresh, waiting.refresh) == (False, None), 'a first Go live in flight is not a refresh'
    serve_with_deployer(tmp_path)
    live = run(golive.view(alice, wid))
    assert (live.status, live.can_refresh, live.refresh, live.can_start) == ('live', True, None, False)

    # a refresh in flight: the old request's state still says live for the old request; the view says running, and offers it no more
    started = run(golive.start(alice, wid, StartBody(request_id='r1', origins=[], refresh=True)))
    assert (started.status, started.refresh, started.can_refresh) == ('starting', 'running', False)
    # the agent still answers while it restarts: the host's one live fact, the operator's link and the widget snippet stay (Issue #80 review)
    operator = alice.model_copy(update={'scopes': frozenset({'operator'})})
    seen = run(golive_of(tmp_path, products, operator).view(operator, wid, write=False))
    assert seen.refresh == 'running' and seen.chat_url == 'http://127.0.0.1:18470/chat' and seen.snippet and seen.public_key
    assert live_fact(store, wid, alice, SPEC, serving=golive.state_of(wid), served_here=True).state == 'local', 'Home does not say starting'
    [name] = requests_of(tmp_path)
    request = ServeRequest.model_validate(json.loads((tmp_path / 'spool' / 'requests' / name).read_text()))
    assert (request.kind, request.reason, request.spec_ref) == ('serve', 'start', SPEC), 'the same build, a new serve request'
    again = run(golive.start(alice, wid, StartBody(request_id='r1', origins=[], refresh=True)))
    assert len(requests_of(tmp_path)) == 1 and again.refresh == 'running', 'the same click twice is one request'
    serve_with_deployer(tmp_path)
    done = run(golive.view(alice, wid))
    assert (done.status, done.refresh, done.can_refresh) == ('live', None, True)

    # a failed refresh: the deployer brings the previous version back, and the view says so (reverted); it can be tried again
    run(golive.start(alice, wid, StartBody(request_id='r2', origins=[], refresh=True)))
    serve_with_deployer(tmp_path, docker=NthDocker({('knowledge', 1): 1}))      # the new load fails, the reload of the previous one works
    failed = run(golive.view(alice, wid))
    assert (failed.status, failed.refresh, failed.can_refresh, failed.can_start) == ('failed', 'reverted', False, True)
    assert failed.reason.endswith('The previous version keeps serving.')
    state = ServeState.model_validate(json.loads((tmp_path / 'spool' / 'state' / f'{wid}.json').read_text()))
    assert state.serving == SPEC and state.status == 'failed' and state.revert == 'restored'
    assert live_fact(store, wid, alice, SPEC, serving=state, served_here=True).state == 'local', 'a failed refresh does not say failed'

    # the double failure (the reload hits the same refusal): back up, but the knowledge may be mixed, and the view says exactly that
    run(golive.start(alice, wid, StartBody(request_id='r5', origins=[], refresh=True)))
    serve_with_deployer(tmp_path, docker=Docker(fail={'knowledge': 1}))
    mixed = run(golive.view(alice, wid))
    assert (mixed.status, mixed.refresh, mixed.can_start) == ('failed', 'mixed', True)
    assert 'some refreshed documents and some earlier ones' in mixed.reason and 'keeps serving' not in mixed.reason
    # the previous version could not be brought back: nothing serves, so nothing is claimed
    run(golive.start(alice, wid, StartBody(request_id='r6', origins=[], refresh=True)))
    serve_with_deployer(tmp_path, docker=Docker(fail={'up': 1}))
    down = run(golive.view(alice, wid))
    assert (down.status, down.refresh, down.can_refresh, down.can_start) == ('failed', None, False, True)
    assert 'keeps serving' not in down.reason
    assert live_fact(store, wid, alice, SPEC, serving=golive.state_of(wid), served_here=True).state == 'failed'
    run(golive.start(alice, wid, StartBody(request_id='r7', origins=[], refresh=True)))
    serve_with_deployer(tmp_path)      # it comes back with a Start

    # not offered: stopped, a newer build as the target, a server that serves no agents
    run(golive.start(alice, wid, StartBody(request_id='r4', origins=[], refresh=True)))      # tried again: it works this time
    serve_with_deployer(tmp_path)
    retried = run(golive.view(alice, wid))
    assert (retried.status, retried.refresh, retried.can_refresh) == ('live', None, True)
    golive.committed = [SPEC2, 'customer']
    newer = run(golive.view(alice, wid))
    assert (newer.can_refresh, newer.refresh) == (False, None), 'the live version is not the current build: Go live the new one'
    golive.committed = [SPEC, 'customer']
    run(golive.stop(alice, wid, StopBody(request_id='s1')))
    serve_with_deployer(tmp_path)
    stopped = run(golive.view(alice, wid))
    assert (stopped.status, stopped.can_refresh, stopped.refresh, stopped.can_start) == ('stopped', False, None, True)
    off = golive_of(tmp_path, products, alice, root=False)
    assert run(off.view(alice, wid)).can_refresh is False
    with pytest.raises(HTTPException) as refused:
        run(golive_of(tmp_path, products, alice).start(alice.model_copy(update={'kind': PrincipalKind.SERVICE}), wid,
                                                       StartBody(request_id='r3', origins=[])))
    assert refused.value.status_code == 403


def test_issue80_a_plain_restart_of_the_same_build_is_never_called_a_refresh(tmp_path, owned):
    """Issue #80 review: `refresh` follows the person's own Refresh click (`StartBody.refresh`, kept on the serving record's note), not the
    fact that the same build is started again. An "Allow and restart" or any other Start without the mark keeps the plain Starting and
    failed wording, in flight and after a failure; the deployer is never told (the request's reason stays `start`)."""
    from tests.hosts.test_golive_deployer import Docker
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    serve_with_deployer(tmp_path)
    assert run(golive.view(alice, wid)).can_refresh
    started = run(golive.start(alice, wid, StartBody(request_id='p1', origins=['https://shop.example'])))
    assert (started.status, started.refresh) == ('starting', None), 'a plain restart is not a refresh'
    [name] = requests_of(tmp_path)
    request = ServeRequest.model_validate(json.loads((tmp_path / 'spool' / 'requests' / name).read_text()))
    assert request.reason == 'start' and 'refresh' not in json.loads((tmp_path / 'spool' / 'requests' / name).read_text())
    serve_with_deployer(tmp_path, docker=Docker(fail={'knowledge': 1}))
    failed = run(golive.view(alice, wid))
    assert (failed.status, failed.refresh) == ('failed', None), 'its failure keeps the plain wording, no "refresh failed"'
    run(golive.start(alice, wid, StartBody(request_id='p2', origins=[], refresh=True)))     # the marked Start is the refresh
    assert run(golive.view(alice, wid)).refresh == 'running'
    run(golive.start(alice, wid, StartBody(request_id='p3', origins=['https://shop.example'])))   # then a plain one again: the mark is per Start
    assert run(golive.view(alice, wid)).refresh is None


def test_a_request_the_deployer_moved_aside_is_shown_and_never_rewritten_in_a_loop(tmp_path, owned):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    event = click(store, wid, alice)['event_id']
    run(golive.after_deliver(alice, wid))
    rid = request_id_for(wid, event)
    requests = tmp_path / 'spool' / 'requests'
    (requests / 'refused').mkdir()
    (requests / f'{rid}.json').rename(requests / 'refused' / f'{rid}.json')
    view = run(golive.view(alice, wid))
    assert view.status == 'failed' and 'could not read this request' in view.reason
    assert requests_of(tmp_path) == [] and len(golive.exporter.calls) == 1


# ---- the developer platform's side of Go live ----------------------------------------------------------------------


def test_d468_a_customer_agents_request_carries_the_sha256_of_its_own_gateway_secret_and_d836_an_internal_ones_for_its_team_chat(tmp_path, owned):
    from agentogami.hosts.developer_keys import GatewayConfig
    config = GatewayConfig(secret=b'platform-gateway-secret-0123456789abcdef0123', public_url='https://app.example.test')
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    golive.gateway = config
    event = click(store, wid, alice)['event_id']
    run(golive.after_deliver(alice, wid))
    sent = ServeRequest.model_validate(json.loads((tmp_path / 'spool' / 'requests' / f'{request_id_for(wid, event)}.json').read_text()))
    assert sent.gateway_sha256 == config.gateway_sha256(wid) and sent.gateway_sha256 != config.gateway_sha256('ws_' + 'f' * 12)
    assert config.gateway_secret(wid) not in json.dumps(sent.dump()), 'only the digest leaves the app'

    internal = golive_of(tmp_path / 'i', products, alice, audience='internal')
    internal.gateway = config
    other = products.create(alice)
    event2 = click(products.owned(alice, other), other, alice)['event_id']
    run(internal.after_deliver(alice, other))
    sent2 = ServeRequest.model_validate(json.loads((tmp_path / 'i' / 'spool' / 'requests' / f'{request_id_for(other, event2)}.json').read_text()))
    # An internal agent is sent the digest too, for its team chat only; it still takes no developer key (the platform's gateway
    # answers a key for it 403 `internal_agent`, and the agent itself keeps the developer gateway off: test_developer_gateway.py)
    assert sent2.audience == 'internal' and sent2.gateway_sha256 == config.gateway_sha256(other)


def test_d468_a_server_with_no_developer_settings_sends_no_digest(tmp_path, owned):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    assert golive.gateway is None
    event = click(store, wid, alice)['event_id']
    run(golive.after_deliver(alice, wid))
    sent = json.loads((tmp_path / 'spool' / 'requests' / f'{request_id_for(wid, event)}.json').read_text())
    assert sent['gateway_sha256'] is None


def test_d468_golive_for_reads_the_developer_settings_only_on_a_server_that_serves_agents():
    from agentogami.hosts.developer_keys import GATEWAY_SECRET_VAR, PUBLIC_URL_VAR
    env = {GATEWAY_SECRET_VAR: 'platform-gateway-secret-0123456789abcdef0123', PUBLIC_URL_VAR: 'https://app.example.test'}
    assert golive_for(None, None, None, environ=env).gateway is None, 'no spool: nothing is served, nothing to configure'
    served = golive_for(None, None, None, environ={**env, 'AGENTOGAMI_GOLIVE_DIR': '/tmp/spool'})
    assert served.gateway is not None and served.gateway.public_url == 'https://app.example.test'
    assert golive_for(None, None, None, environ={'AGENTOGAMI_GOLIVE_DIR': '/tmp/spool'}).gateway is None


def test_d468_a_client_loses_only_the_deployers_own_loopback_origin_so_a_start_keeps_the_rest(tmp_path, owned):
    """Review finding 5: the client's own `http://localhost:*` websites stay visible (Studio sends them back on Start)."""
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    event = click(store, wid, alice)['event_id']
    run(golive.after_deliver(alice, wid))
    path = tmp_path / 'spool' / 'state' / f'{wid}.json'
    serve_with_deployer(tmp_path)
    state = json.loads(path.read_text())
    own = state['api_url']
    assert own == 'http://127.0.0.1:18470'
    state['allowed_origins'] = [own, 'http://localhost:3000', 'http://127.0.0.1:5173', 'https://shop.example.com']
    path.write_text(json.dumps(state))
    client = run(golive.view(alice, wid, write=False))
    assert client.allowed_origins == ['http://localhost:3000', 'http://127.0.0.1:5173', 'https://shop.example.com'], \
        'only the origin of the deployer\'s own port is hidden'
    operator = alice.model_copy(update={'scopes': frozenset({'operator'})})
    assert run(golive_of(tmp_path, products, operator).view(operator, wid, write=False)).allowed_origins[0] == own


# --- / Issue #134 (docs/refactor/specs/model-route.md, phase 1): the app's side ---------------------------------------------------
# The deployer refuses a customer serve that has no model route and leaves a live agent's state alone; Studio keeps such an agent live
# and shows the refusal as a note, refuses earlier from the deployer's heartbeat, and tells a client nothing about the route's detail.

def _state_bytes(tmp_path, wid):
    return (tmp_path / 'spool' / 'state' / f'{wid}.json').read_bytes()


def _live_agent(tmp_path, owned, **deployer_kwargs):
    """A customer agent live on the stand-in gateway (`policy: test`) with its ledger records, and the app's GoLive for it."""
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    serve_with_deployer(tmp_path, **deployer_kwargs)
    assert run(golive.view(alice, wid)).status == 'live'
    return golive


def test_model_route_a_refused_refresh_keeps_a_live_agent_live_with_the_refusal_as_a_note(tmp_path, owned):
    products, store, wid, alice = owned
    golive = _live_agent(tmp_path, owned)
    run(golive.start(alice, wid, StartBody(request_id='r1', origins=[], refresh=True)))     # the app writes it: the heartbeat said `test`
    routes_file_of(tmp_path, CLIENT_POLICY)                                                  # then the operator moves the server to `client`
    before = _state_bytes(tmp_path, wid)
    deployer = deployer_of(tmp_path)
    [rid] = deployer.tick()
    assert (tmp_path / 'spool' / 'requests' / f'refused-{rid}.json').exists()
    assert _state_bytes(tmp_path, wid) == before, 'the state file is byte for byte what it was'
    view = run(golive.view(alice, wid))
    assert (view.status, view.can_refresh, view.can_stop, view.can_start, view.refresh) == ('live', True, True, False, None)
    assert NEEDS_A_ROUTE in view.reason and view.reason.endswith('The previous version keeps serving.')
    operator = alice.model_copy(update={'scopes': frozenset({'operator'})})
    shown = run(golive_of(tmp_path, products, operator).view(operator, wid, write=False))
    assert shown.status == 'live' and shown.snippet and shown.chat_url == 'http://127.0.0.1:18470/chat', 'the page and the snippet stay'


def test_model_route_a_refused_newer_build_while_an_older_one_serves_reads_failed_with_the_earlier_version_still_serving(tmp_path, owned):
    products, store, wid, alice = owned
    golive = _live_agent(tmp_path, owned, provider_label='compose-prod')     # a real provider's receipt: the earlier version counts as live
    golive.committed = [SPEC2, 'customer']
    click(store, wid, alice, SPEC2, key='d2')
    run(golive.after_deliver(alice, wid))
    routes_file_of(tmp_path, CLIENT_POLICY)
    before = _state_bytes(tmp_path, wid)
    deployer_of(tmp_path).tick()
    assert _state_bytes(tmp_path, wid) == before
    view = run(golive.view(alice, wid))
    assert view.status == 'failed' and NEEDS_A_ROUTE in view.reason
    assert view.still_serving is not None and view.still_serving.spec_hash == SPEC.spec_hash and not view.can_refresh


def test_model_route_studio_refuses_before_the_export_when_the_heartbeat_says_client(tmp_path, owned):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    deployer = deployer_of(tmp_path, routes=CLIENT_POLICY)
    deployer.heartbeat()
    event = click(store, wid, alice)['event_id']
    run(golive.after_deliver(alice, wid))
    rid = request_id_for(wid, event)
    assert golive.exporter.calls == [], 'no export was made'
    assert requests_of(tmp_path) == [] and not (tmp_path / 'spool' / 'requests' / f'{rid}.zip').exists()
    marker = json.loads((tmp_path / 'spool' / 'requests' / f'refused-{rid}.json').read_text())
    assert NEEDS_A_ROUTE in marker['reason']
    view = run(golive.view(alice, wid))
    assert view.status == 'failed' and NEEDS_A_ROUTE in view.reason and golive.exporter.calls == []


def test_model_route_an_exception_or_an_internal_agent_passes_studios_early_check(tmp_path, owned):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    deployer = deployer_of(tmp_path, routes=routes_yaml('client', **{wid: EXCEPTION}))
    deployer.heartbeat()
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    assert len(golive.exporter.calls) == 1 and len(requests_of(tmp_path)) == 1, 'the exception names this workspace'
    deployer.tick()
    assert run(golive.view(alice, wid)).status == 'live'


def test_model_route_an_internal_agent_is_not_refused_early(tmp_path, owned):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice, audience='internal', exporter=Exporter(export_zip(audience='internal', knowledge=False)))
    deployer_of(tmp_path, routes=CLIENT_POLICY).heartbeat()
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    assert len(requests_of(tmp_path)) == 1 and len(golive.exporter.calls) == 1


def _old_beat(tmp_path, change):
    beat = tmp_path / 'spool' / 'state' / 'deployer.json'
    data = json.loads(beat.read_text())
    change(data)
    beat.write_text(json.dumps(data))


@pytest.mark.parametrize('how', ['no heartbeat', 'a heartbeat without policy', 'a stale heartbeat'])
def test_model_route_no_early_check_without_a_current_heartbeat_that_names_a_policy(tmp_path, owned, how):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    if how != 'no heartbeat':
        deployer_of(tmp_path, routes=CLIENT_POLICY).heartbeat()
        _old_beat(tmp_path, (lambda data: [data.pop('policy'), data.pop('exceptions')]) if how == 'a heartbeat without policy'
                  else (lambda data: data.update(updated_at='2026-01-01T00:00:00+00:00')))
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    assert len(golive.exporter.calls) == 1 and len(requests_of(tmp_path)) == 1, how
    assert not list((tmp_path / 'spool' / 'requests').glob('refused-*')), 'the deployer still decides'


def test_model_route_a_client_sees_a_neutral_route_line_and_only_the_operator_sees_the_exception(tmp_path, owned):
    products, store, wid, alice = owned
    sentinel = 'sk-sentinel-5f1c0e9d2b7a4c58'
    (tmp_path / 'providers.env').write_text(f'LEGACY_ANTHROPIC_API_KEY={sentinel}\n')
    golive = golive_of(tmp_path, products, alice, exporter=Exporter(export_zip(agent_extra=ROLES_V1)))
    deployer = deployer_of(tmp_path, routes=routes_yaml('client', **{wid: EXCEPTION}))
    deployer.heartbeat()
    assert run(golive.view(alice, wid)).route is None, 'an excepted agent has no refusal to show before Go live'
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    deployer.tick()
    client = run(golive.view(alice, wid))
    assert client.status == 'live'
    assert (client.route.kind, client.route.region, client.route.exception, client.route.refused) == ('gateway', None, None, False)
    assert client.route.models == {'main': 'Claude Sonnet 4.6'}, 'a model is named in words'
    text = client.model_dump_json()
    for word in ('anthropic', 'openrouter', 'agent-aqt4aa', 'live client agent', 'model-gateway-route', sentinel, 'providers.env'):
        assert word not in text, f'a client is shown {word}'
    operator = alice.model_copy(update={'scopes': frozenset({'operator'})})
    shown = run(golive_of(tmp_path, products, operator).view(operator, wid, write=False))
    assert shown.route.exception.model_dump() == {'label': 'agent-aqt4aa', 'reason': EXCEPTION['reason'], 'card': 'model-gateway-route'}
    assert sentinel not in shown.model_dump_json() and 'providers.env' not in shown.model_dump_json()
    assert 'anthropic' not in shown.model_dump_json(), 'not even the operator reads the service name in the route line'


def test_model_route_before_go_live_a_customer_agent_with_no_route_shows_the_refusal_instead_of_a_button_that_would_fail(tmp_path, owned):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    deployer = deployer_of(tmp_path, routes=CLIENT_POLICY)
    deployer.heartbeat()
    view = run(golive.view(alice, wid))
    assert view.status == 'not_live' and view.route.refused is True and view.route.kind == 'gateway'
    internal = golive_of(tmp_path, products, alice, audience='internal')
    assert run(internal.view(alice, wid)).route is None
    routes_file_of(tmp_path, 'policy: test\n')
    deployer_of(tmp_path).heartbeat()
    assert run(golive.view(alice, wid)).route is None, 'a test server has nothing to refuse'


def test_model_route_studio_shows_the_serve_not_a_stale_refusal_once_an_exception_lets_it_through(tmp_path, owned):
    products, store, wid, alice = owned
    golive = _live_agent(tmp_path, owned)
    run(golive.start(alice, wid, StartBody(request_id='r1', origins=[], refresh=True)))
    [name] = requests_of(tmp_path)
    rid = name[:-len('.json')]
    marker = tmp_path / 'spool' / 'requests' / f'refused-{rid}.json'
    marker.write_text(json.dumps({'request_id': rid, 'reason': 'stale refusal text', 'at': '2026-11-19T10:00:00+00:00'}))
    assert 'stale refusal text' in run(golive.view(alice, wid)).reason, 'while the marker stands Studio shows it'
    routes_file_of(tmp_path, routes_yaml('client', **{wid: EXCEPTION}))
    deployer_of(tmp_path).tick()
    view = run(golive.view(alice, wid))
    assert view.status == 'live' and view.reason is None and not marker.exists()


def test_d669_the_first_go_live_switches_staff_notices_on_and_a_later_one_leaves_them(tmp_path, owned):
    """The person's first Go live click switches the agent's staff notices on to the one address their mail
    account card names; once the agent has been served, Go live never touches the setting again (staff switched it off here)."""
    from types import SimpleNamespace
    from agentogami.hosts.live_notices import NOTICES, NoticeSetting, Notices
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)

    async def cards(actor):
        return [{"kind": "smtp", "ref": "team-mail", "destination": {"allowed_recipients": ["team@bakery.example"]}}]
    golive._credentials = SimpleNamespace(list=cards)
    notices = Notices(products.root / NOTICES)
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    setting, _ = notices.setting(wid)
    assert (setting.on, setting.account, setting.address) == (True, "team-mail", "team@bakery.example")
    serve_with_deployer(tmp_path)
    notices.put_setting(wid, NoticeSetting(on=False), by="staff-1")
    run(golive.stop(alice, wid, StopBody(request_id='s1')))
    serve_with_deployer(tmp_path)
    run(golive.start(alice, wid, StartBody(request_id='g1')))
    assert notices.setting(wid)[0].on is False, "a served agent keeps the staff's setting"


def test_d687_an_agent_the_server_served_before_keeps_its_notices_off_at_its_next_go_live(tmp_path, owned):
    """An agent live before has no notice setting at all. Its next Go live (a new build, or Start after
    Stop) is not its first, so notices stay off even when the owner's card names one address; the Studio says they are off."""
    from types import SimpleNamespace
    from agentogami.hosts.live_notices import NOTICES, Notices
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)

    async def cards(actor):
        return [{"kind": "smtp", "ref": "team-mail", "destination": {"allowed_recipients": ["team@bakery.example"]}}]
    async def none(actor):
        return []
    notices = Notices(products.root / NOTICES)
    golive._credentials = SimpleNamespace(list=none)    # its first Go live: the owner had no mail account card, so nothing was set
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    serve_with_deployer(tmp_path)
    assert run(golive.view(alice, wid)).status == 'live'
    assert not (notices.root / f"{wid}.setting.json").exists()
    golive._credentials = SimpleNamespace(list=cards)   # now the owner has one card with one address
    run(golive.after_deliver(alice, wid))
    run(golive.stop(alice, wid, StopBody(request_id='s1')))
    serve_with_deployer(tmp_path)
    run(golive.start(alice, wid, StartBody(request_id='g1')))
    assert not (notices.root / f"{wid}.setting.json").exists() and notices.setting(wid)[0].on is False


def test_an_agent_on_its_owners_own_key_is_sent_as_one_with_names_only_and_a_missing_key_refuses_before_packaging(tmp_path, owned):
    """Models & Providers: the serve request of an agent on its owner's own key names the provider, wire and model (the deployer
    routes it through the egress proxy); a missing key is the refusal sentence that points to Models & Providers, shown before
    anything is packaged."""
    from agentogami.hosts.byok_runtime import ByokKeyUnavailable
    from agentogami.hosts.golive_spool import ByokServe
    products, store, wid, alice = owned
    exporter = Exporter()
    golive = golive_of(tmp_path, products, alice, exporter=exporter)
    byok = ByokServe(provider_id='openrouter', wire='openai', model_id='openai/gpt-4.1-mini')

    async def missing(workspace_id):
        raise ByokKeyUnavailable('openrouter')
    golive._byok_serve = missing
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    failed = run(golive.view(alice, wid))
    assert failed.status == 'failed' and 'Models & Providers' in failed.reason and 'openrouter' in failed.reason
    assert exporter.calls == [] and requests_of(tmp_path) == []

    async def found(workspace_id):
        return byok
    golive._byok_serve = found
    event = click(store, wid, alice, key='d2')['event_id']
    run(golive.after_deliver(alice, wid))
    sent = ServeRequest.model_validate(json.loads((tmp_path / 'spool' / 'requests' / f'{request_id_for(wid, event)}.json').read_text()))
    assert sent.byok == byok


def test_a_stop_asks_the_before_stop_hook_first_while_the_agent_still_serves_and_never_waits_on_it_long(tmp_path, owned, caplog):
    """Regression (production pass): a live agent's usage is pulled from its own container, so a turn in the last minute before
    Stop was charged at the next Go live, or never. `GoLive.before_stop` (a billing plugin's final pull) is awaited with the
    agent's id before the stop is recorded, while the deployer still serves it; a hook that fails or hangs never blocks the stop
    (bounded by `BEFORE_STOP_WAIT_S`), and with no hook nothing changes. A second click, with nothing meant to serve, asks nothing."""
    import agentogami.hosts.golive as golive_module

    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    serve_with_deployer(tmp_path)
    asked = []

    async def final_pull(workspace_id):
        asked.append((workspace_id, requests_of(tmp_path)))   # what was recorded when it ran: no stop request yet
        raise RuntimeError("the agent answered 500: detail that must not be logged")

    golive.before_stop = final_pull
    with caplog.at_level("WARNING", logger="agentogami.hosts.golive"):
        stopped = run(golive.stop(alice, wid, StopBody(request_id='s1')))
    assert asked == [(wid, [])] and stopped.status == 'stopping'
    assert 'RuntimeError' in caplog.text and 'must not be logged' not in caplog.text
    run(golive.stop(alice, wid, StopBody(request_id='s2')))
    assert len(asked) == 1, 'nothing is meant to serve any more: no second pull'

    serve_with_deployer(tmp_path)
    run(golive.start(alice, wid, StartBody(request_id='g1')))
    serve_with_deployer(tmp_path)

    async def hangs(workspace_id):
        await asyncio.sleep(60)

    golive.before_stop = hangs
    original, golive_module.BEFORE_STOP_WAIT_S = golive_module.BEFORE_STOP_WAIT_S, 0.05
    try:
        assert run(golive.stop(alice, wid, StopBody(request_id='s3'))).status == 'stopping', 'a hung hook does not hold the stop'
    finally:
        golive_module.BEFORE_STOP_WAIT_S = original
    assert GoLive(None, None, None, None).before_stop is None


def test_every_go_live_entry_of_one_kernel_reads_the_one_before_stop_hook():
    """Several routers build their own entry (`golive_for`); the hook a plugin sets on `app.state.golive` is the kernel's, so an
    entry built before or after it, for the same (frozen) kernel, reads it, and setting none on a new entry never clears it.
    Another kernel's entries do not see it."""
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class Kernel:
        name: str

    async def hook(workspace_id):
        return None
    kernel = Kernel('k')
    earlier = GoLive(kernel, None, None, None)
    GoLive(kernel, None, None, None).before_stop = hook
    later = GoLive(kernel, None, None, None)
    assert earlier.before_stop is hook and later.before_stop is hook
    assert GoLive(Kernel('other'), None, None, None).before_stop is None
    assert kernel == Kernel('k'), 'the hook is not one of the kernel\'s fields'


@pytest.mark.parametrize('part, cause', [('model', 'model'), ('connection', 'connection'), ('knowledge', 'knowledge'),
                                         ('skill', 'skill'), ('tool', 'tool'), (None, 'package')])
def test_a_packaging_refusal_names_its_cause_by_code_beside_the_operator_reason(tmp_path, owned, part, cause):
    """Studio words a packaging refusal by a closed code (`refusal_cause`), never by reading the reason: the part of the agent the
    export refused, or `package` for any other part. The reason stays the operator's diagnostic, unchanged."""
    products, store, wid, alice = owned

    class PartExporter(Exporter):
        async def export(self, principal_, wid, **kwargs):
            self.calls.append(wid)
            raise ExportRefused('models: required provider/model binding is unavailable for export', part=part)

    golive = golive_of(tmp_path, products, alice, exporter=PartExporter())
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    failed = run(golive.view(alice, wid))
    assert failed.status == 'failed' and failed.refusal_cause == cause
    assert failed.reason == 'The agent could not be packaged: models: required provider/model binding is unavailable for export'
    assert failed.refusal_code is None


def test_the_export_tags_a_missing_model_binding_as_the_model_part():
    from agentogami.hosts.client_export import EXPORT_PARTS
    assert ExportRefused('x', part='model').part == 'model'
    assert ExportRefused('x', part='anything else').part is None and ExportRefused('x').part is None
    assert EXPORT_PARTS == ('model', 'connection', 'knowledge', 'skill', 'tool')
