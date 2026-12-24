"""/ Issue #85 item 6: the owner sets up to four starter questions for an agent in Studio's live panel.

The path is the sibling setting's (the allowed websites): the person's Start click -> `StartBody` -> the note beside the serving
record in the ledger -> the spool's `ServeRequest` -> the deployer writes `widget.starters` into the agent's delivery file ->
the agent's `/widget/v1/config` -> the chat page. So a change applies at the NEXT START of the agent (the panel's Save is one: the
deployer brings the new version up and checks it, and the chat is briefly unavailable meanwhile), never to a running page.

Attack-asserting: too many, blank, too long, control characters, a stranger and a service principal, an internal agent, text that
looks like HTML or a link (kept verbatim as DATA; the page draws it as text, `ui/e2e/chat-progress.spec.ts`), and a page that does
not offer what was set is not live."""
import json
from types import SimpleNamespace

import pytest
import yaml
from pydantic import ValidationError
from starlette.exceptions import HTTPException

from agentogami.contracts import Principal, PrincipalKind
from agentogami.hosts.delivery import MAX_STARTERS, STARTER_CHARS, DeliveryConfig, normalize_starters
from agentogami.hosts.golive import StartBody, StopBody
from agentogami.hosts.golive_spool import ServeRequest, ServeState
from tests.hosts.test_golive import click, golive_of, owned, requests_of, run, serve_with_deployer  # noqa: F401 (owned: fixture)
from tests.hosts.test_golive_deployer import SPEC, WID, deployer_of, enqueue, state

HTML = '<script>alert(1)</script> <b>bold</b>'
LINK = '<a href="https://evil.example/x">click here</a> [x](https://evil.example)'
PERSIAN = 'مدارک شما چیست‌؟'
SIX = ['one', 'two', 'three', 'four', 'five']


def request_in(tmp_path) -> ServeRequest:
    [name] = requests_of(tmp_path)
    return ServeRequest.model_validate(json.loads((tmp_path / 'spool' / 'requests' / name).read_text()))


def delivery_of(deployer, rid, wid=WID) -> dict:
    return yaml.safe_load((deployer.config.home / wid / 'versions' / rid / 'project' / 'deploy' / 'dev.delivery.yaml').read_text())


# ---- the limits, one function for the click, the spool and the delivery file ----------------------------------------------------------

@pytest.mark.parametrize('bad', [
    SIX,                                   # more than four
    ['ok', ''],                            # blank
    ['ok', '   ​ '.replace('​', '')],  # only spaces
    ['x' * (STARTER_CHARS + 1)],           # one over the per-item limit
    ['\u200c'], ['\u200c\u200f \u200e'], ['a\u2028b'], ['a\u2029b'], ['\u2028'],   # no visible character; no line or paragraph separator
    ['nul\x00byte'],                       # the widget's plain-text rule: no NUL
    ['line\nbreak'], ['tab\there'],        # one line only
    ['lone\ud800surrogate'],               # not UTF-8
    [7], [None], 'not a list', {'a': 'b'},
])
def test_a_starter_list_over_the_limits_is_refused_everywhere_it_enters(bad, tmp_path):
    with pytest.raises(ValidationError):
        StartBody(request_id='g1', starters=bad)
    with pytest.raises((ValueError, TypeError)):
        normalize_starters(bad)
    with pytest.raises(ValidationError):
        ServeRequest(request_id='gl-' + '0' * 32, kind='serve', reason='start', workspace_id=WID, spec_ref=SPEC, order=0,
                     starters=bad, requested_at='x')


def test_the_delivery_file_refuses_the_same_lists_the_click_refuses():
    widget = {'public_key': 'k' * 16, 'allowed_origins': ['https://a.example'], 'account': 't1',
              'session_secret': {'secret': 's'}}
    assert len(DeliveryConfig.model_validate({'widget': {**widget, 'starters': ['q']}}).widget.starters) == 1
    for bad in (SIX, ['ok', ' '], ['x' * (STARTER_CHARS + 1)], ['a\nb']):
        with pytest.raises(ValidationError):
            DeliveryConfig.model_validate({'widget': {**widget, 'starters': bad}})
    assert MAX_STARTERS == 4 and STARTER_CHARS == 120   # the numbers the page reads (ChatView `readStarters` takes four) and the config bounds


def test_what_is_allowed_is_kept_as_plain_data_never_rewritten_into_something_the_page_could_run():
    body = StartBody(request_id='g1', starters=[f'  {HTML}  ', LINK, PERSIAN, 'x' * STARTER_CHARS])
    assert body.starters == [HTML, LINK, PERSIAN, 'x' * STARTER_CHARS], 'trimmed, otherwise exactly what the owner typed'
    inside = 'چرا\u200cها؟\u200f (why)'     # the joiner and a bidi mark inside a real question are kept
    assert StartBody(request_id='g1', starters=[inside]).starters == [inside]
    assert StartBody(request_id='g1', starters=['a', 'a', 'b']).starters == ['a', 'b'], 'a repeated question is kept once'
    assert StartBody(request_id='g1').starters is None and StartBody(request_id='g1', starters=[]).starters == []


# ---- the path: click -> request -> the delivery file -> what the owner reads back ----------------------------------------------------

def test_a_start_with_starters_reaches_the_delivery_file_and_the_panel_and_a_later_start_keeps_them_until_cleared(tmp_path, owned):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    assert request_in(tmp_path).starters is None, 'Go live alone sets none: the page offers its own one'
    deployer, _ = serve_with_deployer(tmp_path)
    first = delivery_of(deployer, request_in_done(tmp_path), wid)
    assert 'starters' not in first['widget'] and run(golive.view(alice, wid)).starters == []

    run(golive.stop(alice, wid, StopBody(request_id='s1')))
    serve_with_deployer(tmp_path)
    started = run(golive.start(alice, wid, StartBody(request_id='g1', starters=[HTML, PERSIAN])))
    assert started.status == 'starting'
    [pending] = [name for name in requests_of(tmp_path) if not (tmp_path / 'spool' / 'requests' / 'done' / name).exists()]
    sent = ServeRequest.model_validate(json.loads((tmp_path / 'spool' / 'requests' / pending).read_text()))
    assert sent.starters == (HTML, PERSIAN) and sent.reason == 'start'
    deployer.tick()
    rid = sent.request_id
    assert delivery_of(deployer, rid, wid)['widget']['starters'] == [HTML, PERSIAN]
    DeliveryConfig.model_validate(delivery_of(deployer, rid, wid))      # the agent's own loader accepts what the deployer wrote
    live = run(golive.view(alice, wid))
    assert (live.status, live.starters) == ('live', [HTML, PERSIAN]), 'the panel shows what the deployer wrote and read back'
    assert state(deployer, wid).starters == (HTML, PERSIAN)

    # a Start that only adds a website must not wipe them
    run(golive.start(alice, wid, StartBody(request_id='g2', origins=['https://shop.example'])))
    deployer.tick()
    assert run(golive.view(alice, wid)).starters == [HTML, PERSIAN]
    # [] clears them: the page is back to its one default, and the file has no key
    run(golive.start(alice, wid, StartBody(request_id='g3', starters=[])))
    deployer.tick()
    cleared = run(golive.view(alice, wid))
    assert cleared.starters == [] and 'starters' not in state(deployer, wid).dump()
    newest = sorted((deployer.config.home / wid / 'versions').iterdir(), key=lambda path: path.stat().st_mtime)[-1].name
    assert 'starters' not in delivery_of(deployer, newest, wid)['widget']


def test_go_live_leaves_out_what_only_the_team_can_ask_from_the_public_pages_questions(tmp_path, owned, monkeypatch):
    from agentogami.hosts import committed_build, report_card_routes
    products, store, wid, alice = owned
    query = {'sql': 'SELECT 1', 'tenant_scoped': False}
    manifest = {'spec': {'tools': {'modules': []}}, 'kept_queries': [
        {'name': 'total_revenue', 'declaration': {'query': query}},
        {'name': 'stock_count', 'declaration': {'query': {**query, 'public': True}}}]}
    monkeypatch.setattr(committed_build, 'committed_manifest', lambda *_, **__: manifest)

    async def own_questions(kernel, actor, workspace_id, *, without_tools=frozenset()):
        assert without_tools == {'total_revenue'}
        return report_card_routes.QualityStarters(questions=('Is the mug in stock?',))
    monkeypatch.setattr(report_card_routes, 'read_starters', own_questions)
    golive = golive_of(tmp_path, products, alice)
    golive.kernel = SimpleNamespace(client=SimpleNamespace(root=tmp_path))
    assert run(golive._design_starters(alice, wid)) == ('Is the mug in stock?',)
    monkeypatch.setattr(committed_build, 'committed_manifest', lambda *_, **__: None)   # its answer for a build it cannot prove
    assert run(golive._design_starters(alice, wid)) == (), 'when the build cannot be read, no question is guessed to be public'


def test_go_live_with_no_starters_named_offers_the_agents_own_test_questions_and_a_cleared_list_stays_empty(tmp_path, owned,
                                                                                                         monkeypatch):
    """A starter comes from the agent's own design: the owner's approved client questions of its current test set (the ones Try
    offers). One the chat page could not take (two lines, over the length) is left out, never rewritten; an owner who cleared the
    list on purpose keeps an empty page; with no question at all the page offers none (it has no default of its own)."""
    from agentogami.hosts import report_card_routes
    products, store, wid, alice = owned
    asked = []
    questions = ['Can I return a worn shoe?', 'two\nlines', 'x' * (STARTER_CHARS + 1), 'Where is my refund?']

    async def own_questions(kernel, actor, workspace_id):
        asked.append((actor.subject_id, workspace_id))
        return report_card_routes.QualityStarters(questions=tuple(questions))
    monkeypatch.setattr(report_card_routes, 'read_starters', own_questions)
    golive = golive_of(tmp_path, products, alice)
    golive.kernel = object()      # the reads go through `read_starters` (patched): no other kernel part is used on this path
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    assert request_in(tmp_path).starters == ('Can I return a worn shoe?', 'Where is my refund?')
    assert asked == [(alice.subject_id, wid)]
    deployer, _ = serve_with_deployer(tmp_path)
    assert delivery_of(deployer, request_in_done(tmp_path), wid)['widget']['starters'] == ['Can I return a worn shoe?',
                                                                                          'Where is my refund?']
    run(golive.start(alice, wid, StartBody(request_id='g1', starters=[])))
    deployer.tick()
    assert run(golive.view(alice, wid)).starters == [], 'a list the owner cleared is not filled again from the tests'

    questions[:] = []
    run(golive.start(alice, wid, StartBody(request_id='g2', origins=['https://shop.example'])))
    deployer.tick()
    assert run(golive.view(alice, wid)).starters == []


def test_a_test_question_read_that_fails_leaves_the_page_without_starters_and_go_live_goes_on(tmp_path, owned, monkeypatch):
    from agentogami.hosts import report_card_routes
    products, store, wid, alice = owned

    async def broken(kernel, actor, workspace_id):
        raise RuntimeError('the quality tables are unavailable')
    monkeypatch.setattr(report_card_routes, 'read_starters', broken)
    golive = golive_of(tmp_path, products, alice)
    golive.kernel = object()
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    assert request_in(tmp_path).starters is None


def request_in_done(tmp_path) -> str:
    [name] = sorted((tmp_path / 'spool' / 'requests' / 'done').glob('gl-*.json'))
    return name.stem


def test_only_the_current_human_owner_can_set_starters_and_a_refusal_records_nothing(tmp_path, owned):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    serve_with_deployer(tmp_path)
    before = requests_of(tmp_path, 'done') + requests_of(tmp_path)
    service = Principal(client_id='c1', tenant_id='t1', subject_id='u1', kind=PrincipalKind.SERVICE, scopes=frozenset())
    for who in (service, principal_of('u2')):
        with pytest.raises(HTTPException) as refused:
            run(golive.start(who, wid, StartBody(request_id='x', starters=['hijack?'])))
        assert refused.value.status_code in (403, 404)
    assert requests_of(tmp_path, 'done') + requests_of(tmp_path) == before, 'no request, no record, without the owner'
    assert run(golive.view(alice, wid)).starters == []


def principal_of(subject):
    from tests.hosts.test_quality_named_risk import principal
    return principal(subject)


def test_an_internal_agent_has_no_chat_page_so_it_takes_no_starters(tmp_path, owned):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice, audience='internal')
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    serve_with_deployer(tmp_path)
    run(golive.start(alice, wid, StartBody(request_id='g1', starters=['a question'])))
    sent = [ServeRequest.model_validate(json.loads(path.read_text()))
            for path in (tmp_path / 'spool' / 'requests').glob('gl-*.json')]
    assert [item.starters for item in sent] == [None], 'an internal agent is never given a visitor-facing string'


def test_an_old_deployer_still_reads_a_request_and_an_old_app_still_reads_a_state_that_set_no_starters(tmp_path, owned):
    """Both files leave the field out when nothing is set, so app and deployer may be upgraded in either order until someone sets one."""
    request = ServeRequest(request_id='gl-' + '0' * 32, kind='stop', reason='stop', workspace_id=WID,
                           spec_ref=SPEC, order=0, requested_at='x')
    assert 'starters' not in request.dump()
    deployer = deployer_of(tmp_path)
    enqueue(deployer)
    deployer.tick()
    assert 'starters' not in json.loads((deployer.config.spool / 'state' / f'{WID}.json').read_text())
    assert ServeState.model_validate(json.loads((deployer.config.spool / 'state' / f'{WID}.json').read_text())).starters == ()


# ---- a page that does not offer what was set is not live ---------------------------------------------------------------------------------

def test_the_deployer_reads_the_page_back_and_is_not_live_when_it_does_not_offer_the_starters(tmp_path):
    deployer = deployer_of(tmp_path)
    real = deployer.http

    def older_page(method, url, headers=None, body=None, timeout=10):
        status, found = real(method, url, headers, body, timeout)
        if url.endswith('/widget/v1/config') and isinstance(found, dict):
            found = {**found, 'starters': None}      # an agent image from before the field: the page offers its own one
        return status, found

    deployer.http = older_page
    rid = enqueue(deployer, starters=('Who are you?',))
    deployer.tick()
    refused = state(deployer)
    assert refused.status == 'failed' and 'starter questions' in refused.reason, refused.reason
    deployer.http = real
    assert delivery_of(deployer, rid)['widget']['starters'] == ['Who are you?']
    (tmp_path / 'ok').mkdir()
    deployer = deployer_of(tmp_path / 'ok')
    rid = enqueue(deployer, starters=('Who are you?',))
    deployer.tick()
    assert state(deployer).status == 'live' and state(deployer).starters == ('Who are you?',)


def test_issue_85_item_9_a_request_with_only_its_newest_message_is_a_new_conversation_unless_the_session_header_names_it():
    """The line the live panel shows (`live.sessionNote`): only `X-Agentogami-Session` keeps one conversation when the caller sends no
    history. The `user` field alone does NOT: it is in the seed together with the first message, which differs on every such request."""
    from agentogami.hosts.delivery_openai import _session
    key = Principal(client_id='c1', tenant_id='t1', subject_id='key-1', kind=PrincipalKind.SERVICE, scopes=frozenset())
    assert _session(key, '', '', 'first question', 'cust-1') != _session(key, '', '', 'second question', 'cust-1'), 'a stable user alone'
    assert _session(key, 'conv-9', '', 'first question') == _session(key, 'conv-9', '', 'second question'), 'the header keeps it'
    assert _session(key, 'conv-9', '', 'x') != _session(key, 'conv-10', '', 'x')


# ---- a Save that failed cannot follow the next requests (review I-1) ----------------------------------------------------------------

def failing_page(deployer):
    """The page does not offer the starters (an image from before the field): the Start that set them fails and reverts."""
    real = deployer.http

    def older_page(method, url, headers=None, body=None, timeout=10):
        status, found = real(method, url, headers, body, timeout)
        if url.endswith('/widget/v1/config') and isinstance(found, dict):
            found = {**found, 'starters': None}
        return status, found

    deployer.http = older_page
    return real


def pending(tmp_path) -> ServeRequest:
    [name] = [name for name in requests_of(tmp_path) if not (tmp_path / 'spool' / 'requests' / 'done' / name).exists()]
    return ServeRequest.model_validate(json.loads((tmp_path / 'spool' / 'requests' / name).read_text()))


def live_agent(tmp_path, owned, **kwargs):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice, **kwargs)
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    deployer, _ = serve_with_deployer(tmp_path)
    return golive, deployer, store, wid, alice


def test_a_failed_save_can_be_cleared_by_the_next_start_and_never_follows_a_start_that_names_none(tmp_path, owned):
    golive, deployer, store, wid, alice = live_agent(tmp_path, owned)
    real = failing_page(deployer)
    run(golive.start(alice, wid, StartBody(request_id='g1', starters=['Bad one?'])))
    assert pending(tmp_path).starters == ('Bad one?',)
    deployer.tick()
    failed = run(golive.view(alice, wid))
    assert failed.status == 'failed' and 'starter questions' in failed.reason and failed.can_start
    assert failed.starters == ['Bad one?'], 'the panel shows the list that failed, so the owner can change it'
    deployer.http = real
    # a Start that names none (a new website, the plain Start button) must not carry the list that failed
    run(golive.start(alice, wid, StartBody(request_id='g2', origins=['https://shop.example'])))
    assert pending(tmp_path).starters is None
    deployer.tick()
    assert run(golive.view(alice, wid)).starters == []
    # and a later one reads this answer, not the failure, which is no longer in the deployer's state
    run(golive.start(alice, wid, StartBody(request_id='g3')))
    assert pending(tmp_path).starters is None


def test_the_next_start_after_a_failed_one_can_set_or_clear_the_list_explicitly(tmp_path, owned):
    golive, deployer, store, wid, alice = live_agent(tmp_path, owned)
    real = failing_page(deployer)
    run(golive.start(alice, wid, StartBody(request_id='g1', starters=['Bad one?'])))
    deployer.tick()
    deployer.http = real
    run(golive.start(alice, wid, StartBody(request_id='g2', starters=[])))
    assert pending(tmp_path).starters is None
    deployer.tick()
    assert run(golive.view(alice, wid)).starters == [] and run(golive.view(alice, wid)).status == 'live'


def test_go_live_of_a_new_build_carries_the_serving_list_but_not_one_that_only_failed(tmp_path, owned):
    from tests.hosts.test_golive_deployer import SPEC2
    golive, deployer, store, wid, alice = live_agent(tmp_path, owned)
    run(golive.start(alice, wid, StartBody(request_id='g1', starters=['Good one?'])))
    deployer.tick()
    assert run(golive.view(alice, wid)).starters == ['Good one?']
    # Go live again (the same build, a new click) keeps them
    click(store, wid, alice, key='d2')
    run(golive.view(alice, wid))
    assert pending(tmp_path).starters == ('Good one?',) and pending(tmp_path).reason == 'go_live'
    deployer.tick()
    # a Save that fails, then a new build's Go live: the failed list is not carried, the serving one still is
    real = failing_page(deployer)
    run(golive.start(alice, wid, StartBody(request_id='g3', starters=['Bad one?'])))
    deployer.tick()
    deployer.http = real
    golive.committed = [SPEC2, 'customer']
    click(store, wid, alice, SPEC2, key='d4')
    run(golive.view(alice, wid))
    assert pending(tmp_path).starters == ('Good one?',), 'the list that failed is skipped; the one that served is kept'


def test_a_request_the_deployer_cannot_read_says_the_running_version_is_untouched(tmp_path, owned):
    """Review I-2: with the app upgraded before the deployer, a request that carries `starters` is moved aside by the older deployer
    (its ServeRequest forbids the field). The owner is told nothing changed, never to press Start again in a loop."""
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    [name] = requests_of(tmp_path)
    (tmp_path / 'spool' / 'requests' / 'refused').mkdir(parents=True, exist_ok=True)
    (tmp_path / 'spool' / 'requests' / name).rename(tmp_path / 'spool' / 'requests' / 'refused' / name)
    view = run(golive.view(alice, wid))
    assert view.status == 'failed' and 'untouched' in view.reason and 'Press Start' not in view.reason


def test_a_failed_list_stays_out_after_a_stop_and_a_start_once_the_deployers_state_has_moved_on(tmp_path, owned):
    """Review I-1, round 3: the failure is marked in the ledger for good, not read from the deployer's newest state."""
    golive, deployer, store, wid, alice = live_agent(tmp_path, owned)
    real = failing_page(deployer)
    run(golive.start(alice, wid, StartBody(request_id='g1', starters=['Bad one?'])))
    deployer.tick()
    deployer.http = real
    assert run(golive.view(alice, wid)).status == 'failed'
    run(golive.stop(alice, wid, StopBody(request_id='s1')))
    deployer.tick()
    run(golive.start(alice, wid, StartBody(request_id='g2')))
    assert pending(tmp_path).starters is None


def test_a_failed_list_stays_out_after_a_new_builds_go_live_and_a_later_start_that_adds_a_website(tmp_path, owned):
    from tests.hosts.test_golive_deployer import SPEC2
    golive, deployer, store, wid, alice = live_agent(tmp_path, owned)
    real = failing_page(deployer)
    run(golive.start(alice, wid, StartBody(request_id='g1', starters=['Bad one?'])))
    deployer.tick()
    deployer.http = real
    golive.committed = [SPEC2, 'customer']
    click(store, wid, alice, SPEC2, key='d4')
    run(golive.view(alice, wid))
    deployer.tick()
    assert run(golive.view(alice, wid)).status == 'live'
    run(golive.start(alice, wid, StartBody(request_id='g2', origins=['https://shop.example'])))
    assert pending(tmp_path).starters is None


def test_after_the_knowledge_refresh_merge_a_starters_save_is_not_a_refresh_and_a_refresh_carries_no_failed_list(tmp_path, owned):
    """Both fields ride the same Start note (`starters`, `refresh`). A failed Save of starters is not worded as a failed refresh, and a
    Refresh click (which names no starters) carries the serving list, never the one that failed."""
    golive, deployer, store, wid, alice = live_agent(tmp_path, owned)
    real = failing_page(deployer)
    run(golive.start(alice, wid, StartBody(request_id='g1', starters=['Bad one?'])))
    deployer.tick()
    deployer.http = real
    failed = run(golive.view(alice, wid))
    assert failed.status == 'failed' and failed.refresh is None, 'a Save of starters is never worded as a refresh'
    run(golive.start(alice, wid, StartBody(request_id='g2', refresh=True)))
    assert pending(tmp_path).starters is None
    deployer.tick()
    assert run(golive.view(alice, wid)).starters == []
