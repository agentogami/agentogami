"""An ordinary signed-up person's Brain tries a draft before the build, in every way a turn starts.

Before: `try_draft` was client staff's alone (hosts/wiring withheld it from everyone else, and the trial refused them), so a person
who signed up and asked "try the draft first" met a Brain without the tool. And the words a person writes with "Request changes" on
the build card came back to the Brain as the build call's bare result, so their request ("before building, please try the draft")
read as a rule of the platform.

The person here signs in through the real sign-in routes with exactly the production `invite_grant` (test_invited_person_journey),
never `tools.execute` and never client staff. The draft is an agent for their own team that calculates with code; its code runs in a
sandbox server on this machine. The attacks: the try reaches nothing outside, widens nothing of the person's, is no build, approval
or self-test, gives code to no customer agent, and is refused, and recorded, for a person who may not build."""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401  (fixtures)
from test_api import no_network  # noqa: F401
from test_builder_runs_own_code_agent import EXECUTE, SANDBOX_EXECUTE_TOOLS, TOTALS, _offered, _operations, _studio, _with_code_sandbox
from test_d895_partial_try import WRITES, _connector, outside  # noqa: F401  (the fixture: every way out, recorded)
from test_draft_trial_journey import _denied, _draft, _expire, _parsed, _results, _trial_runs
from test_home_conversation import drive, home_api, person
from test_invited_person_journey import CUSTOMER_SCOPES, NEWCOMER, _design_script, _prepare
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.code_sandbox import local_sidecar
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres
SAMPLE = 'Total these jobs: 120 / 80 / 42'
ASKED = 'No change to the design. Before building, please try the draft once with this sample: 120 / 80 / 42'


def _try():
    """The Brain's try, the draft's own code call and its answer: three requests, in order."""
    return [ToolCall('try_draft', {'question': SAMPLE}), ToolCall('execute_code', {'code': TOTALS}), Text('The total is 242.')]


async def _drafted(run, browser, shared):
    """Sign-up to a draft of a code agent for their own team, nothing built."""
    wid = shared['wid'] = await run.workspace(browser)
    shared['actor'] = principal = await run.principal(NEWCOMER)
    assert principal.scopes == CUSTOMER_SCOPES and EXECUTE not in principal.scopes, sorted(principal.scopes)
    await run.turn(browser, wid, 'needs')
    await run.turn(browser, wid, 'design')
    chosen = await browser.put(f'/api/workspaces/{wid}/composition/audience', json={'audience': 'internal', 'expected_revision': 0})
    assert chosen.status_code == 200, chosen.text
    shared['spec_hash'] = _with_code_sandbox(run.products, principal, wid)
    return wid, principal


async def _tried(run, wid):
    """The one try's answer as the Brain read it, after checking that its code really ran, in the try's own run."""
    result = _parsed(_results(run.model)[-1])
    assert result.get('ok') is True and result['answer'] == 'The total is 242.' and 'left_out' not in result, result
    trial = (await _trial_runs(run.kernel, wid))[-1]
    assert result['trial'] == 'trial ' + trial['run_id'] and trial['status'] == 'completed'
    assert await _operations(run, trial['run_id']) == [('execute_code', 'succeeded')]
    return result, trial


def _scenario(monkeypatch, brain_api_db, brain_client, tmp_path, script, body):
    settings, client, products = _prepare(monkeypatch, brain_api_db, brain_client, tmp_path)
    shared = {'email': NEWCOMER}
    model = CensusTransport('anthropic', _design_script(shared, products, settings)[:4] + script(shared))

    async def scenario():
        with local_sidecar() as sidecar:
            async with _studio(settings, client, products, model, sidecar.socket) as run:
                browser = await run.browser(NEWCOMER)
                wid, principal = await _drafted(run, browser, shared)
                await body(run, browser, wid, principal)
    run_async(scenario())


def test_a_sent_message_tries_the_draft_with_its_code_and_nothing_of_the_person_widens(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """The person asks in the chat: the draft's code runs in the try, as it will in the built agent's "Try it here". The attacks:
    the Brain's own run gets no code tool, the person's record no scope, and there is no build, card or self-test after it."""
    async def body(run, browser, wid, principal):
        before = run.products.owned(principal, wid).status(wid)
        run_id = await run.turn(browser, wid, 'try', ASKED)
        await _tried(run, wid)
        brain_requests = [sent for sent in run.model.requests if 'try_draft' in _offered(sent)]
        assert brain_requests and not any(_offered(sent) & (SANDBOX_EXECUTE_TOOLS | {'run_code', 'ws_write'}) for sent in brain_requests)
        current = await run.kernel.composer._authority.current(principal.client_id, principal.tenant_id, principal.subject_id)
        assert current.principal.scopes == CUSTOMER_SCOPES and current.client_staff is False
        assert run.products.owned(principal, wid).status(wid) == before, 'no build, no phase, nothing "tested"'
        assert (await browser.get('/api/approvals')).json() == []
        async with run.host.engine.connect() as conn:
            stored = (await conn.execute(select(tables.runs.c.principal).where(tables.runs.c.run_id == run_id))).scalar_one()
        assert EXECUTE not in stored['scopes'], 'the scope lives on the try, never on the Brain\'s run'
    _scenario(monkeypatch, brain_api_db, brain_client, tmp_path, lambda shared: [*_try(), Text('It totalled 242.')], body)


def test_request_changes_on_the_build_card_tries_the_draft_and_the_next_message_can_too(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """The walk that found it: the build card is open, the person asks for a try with "Request changes", and a message typed
    meanwhile runs next. The Brain reads the person's words as theirs, never as the build's refusal, and both turns can try."""
    async def body(run, browser, wid, principal):
        run_id = await run.turn(browser, wid, 'build')
        [card] = [item for item in (await browser.get('/api/approvals')).json() if item['tool'] == 'brain.build_agent']
        decided = await browser.post(f"/api/approvals/{card['approval_id']}",
                                     json={'decision': 'request_changes', 'revision': card['revision'], 'note': ASKED})
        assert decided.status_code == 200, decided.text
        assert await run.execute() == run_id, 'the same turn goes on'
        await _tried(run, wid)
        [build] = _results(run.model, 'brain_build_agent') or _results(run.model, 'brain.build_agent')
        assert ASKED in build and build != ASKED and 'asked for changes' in build and 'did not run' in build, build
        await run.turn(browser, wid, 'queued', 'Try it once more, please.')
        await _tried(run, wid)
        assert len(await _trial_runs(run.kernel, wid)) == 2

    def script(shared):
        async def build(_):
            return ToolCall('brain.build_agent', {'workspace_id': shared['wid'], 'spec_hash': 'sha256:' + shared['spec_hash']})
        return [build, *_try(), Text('It totalled 242.'), *_try(), Text('Again 242.')]
    _scenario(monkeypatch, brain_api_db, brain_client, tmp_path, script, body)


def test_a_turn_resumed_after_a_restart_tries_the_draft(brain_api_db, brain_client, tmp_path, monkeypatch):
    from agentogami.hosts.scanner import Scanner

    async def body(run, browser, wid, principal):
        started = await browser.post(f'/api/sessions/brain:{wid}/runs', json={'input': ASKED, 'request_key': 'restart'})
        run_id = started.json()['run_id']
        await run.kernel.runtime.claim('a-worker-that-died', 1)
        await _expire(run.kernel, run_id)
        await Scanner(run.kernel.runtime, reconcile=run.kernel.recovery.reconcile_admitted).scan_once()
        resumed = await browser.post(f'/api/runs/{run_id}/resume')
        assert resumed.status_code == 202, resumed.text
        assert await run.execute() == run_id
        await _tried(run, wid)
    _scenario(monkeypatch, brain_api_db, brain_client, tmp_path, lambda shared: [*_try(), Text('It totalled 242.')], body)


def test_attack_a_customer_agents_draft_gets_no_code_in_a_try(brain_api_db, brain_client, tmp_path, monkeypatch):
    """The build's own rule: only an agent for the person's own team runs code. The try holds the draft to it and starts nothing."""
    async def body(run, browser, wid, principal):
        chosen = await browser.put(f'/api/workspaces/{wid}/composition/audience', json={'audience': 'customer', 'expected_revision': 1})
        assert chosen.status_code == 200, chosen.text
        from brain import designer_ops as ops
        store = run.products.owned(principal, wid)
        draft = ops.loads(store.read_file(wid, ops.DRAFT_PATH))
        spec = {**draft.spec, 'audience': 'customer'}
        store.write_file(wid, ops.DRAFT_PATH, ops.dumps(draft.model_copy(update={'spec': spec})), authority='brain')
        await run.turn(browser, wid, 'try', ASKED)
        result = _parsed(_results(run.model)[-1])
        assert result['ok'] is False and 'the build would refuse this draft' in result['refused'], result
        assert 'Nothing was run or spent' in result['refused'] and await _trial_runs(run.kernel, wid) == []
    _scenario(monkeypatch, brain_api_db, brain_client, tmp_path,
              lambda shared: [ToolCall('try_draft', {'question': SAMPLE}), Text('Not tried.')], body)


def _bob(root, *scopes):
    """bob, never client staff, with these scopes."""
    import yaml
    path = root / 'deploy' / 'dev.yaml'
    deploy = yaml.safe_load(path.read_text(encoding='utf-8'))
    for token in deploy['identity']['tokens']:
        if token['user'] == 'u2':
            token['scopes'] = sorted({'tools.read', *scopes})
            token.pop('client_staff', None)
    path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')


def _bob_asks(brain_api_db, brain_client, tmp_path, script, seen, *, scopes=(), edit=None, parts=lambda s: {}):
    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, script, scopes=scopes) as (api, kernel, products, model, s):
            bob = person(s.client_id, 'bob')
            wid = products.create(bob)
            _draft(products, wid, **parts(s))
            started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers('bob'),
                                     json={'input': 'Try the draft.', 'request_key': 'b-1'})
            assert started.status_code == 202, started.text
            if edit is not None:
                edit(kernel)
            await drive(kernel)
            seen['offered'], seen['result'] = _offered(model.requests[0]), _results(model)[-1]
            seen['trials'] = await _trial_runs(kernel, wid)
            seen['denied'] = await _denied(kernel, started.json()['run_id'])
            ids = [trial['run_id'] for trial in seen['trials']]
            async with kernel.host.engine.connect() as conn:
                ops = tables.operations
                seen['ops'] = [tuple(row) for row in (await conn.execute(select(ops.c.tool, ops.c.status, ops.c.admitted_at)
                                                                        .where(ops.c.run_id.in_(ids)))).all()]
    run_async(scenario())


def test_attack_an_ordinary_persons_try_reaches_nothing_outside_and_names_what_it_left_out(
        brain_api_db, brain_client, tmp_path, monkeypatch, outside):  # noqa: F811
    _bob(brain_client, 'workspace.propose', 'workspace.build', 'workspace.notes')
    seen = {}
    script = [ToolCall('try_draft', {'question': 'Check order 42 and today\'s flour price.'}), ToolCall('get_order', {'order_id': 42}),
              ToolCall('web_fetch', {'url': 'https://flour.example/price'}), Text('I could not look either up.'), Text('Tried.')]
    _bob_asks(brain_api_db, brain_client, tmp_path, script, seen, parts=lambda s: dict(
        capabilities={'web': {}}, tools={'modules': [_connector(brain_client, s.client_id)]}))
    result = _parsed(seen['result'])
    assert result['ok'] is True and outside == [], result
    assert {item['part'] for item in result['left_out']} == {'the web', 'a connector'}
    assert 'never say they were tried' in result['left_out_note'] and result['left_out_called'] == ['get_order', 'web_fetch']


def test_attack_an_ordinary_persons_try_performs_no_write(brain_api_db, brain_client, tmp_path, monkeypatch, outside):  # noqa: F811
    """With the write's own scope held, the write waits for its approval, which a try never gives."""
    _bob(brain_client, 'workspace.propose', 'workspace.build', 'workspace.notes', *WRITES)
    seen = {}
    _bob_asks(brain_api_db, brain_client, tmp_path,
              [ToolCall('try_draft', {'question': 'Order rye.'}), ToolCall('create_order', {'sku': 'RYE-1'}), Text('Tried.')], seen,
              scopes=WRITES, parts=lambda s: dict(tools={'modules': [_connector(brain_client, s.client_id)]}))
    result = _parsed(seen['result'])
    assert outside == [] and result['ok'] is False and 'create_order would wait' in result['waits'][0], result
    assert seen['ops'] == [('create_order', 'rejected', None)], 'never admitted'


def test_attack_a_person_who_may_not_build_is_offered_no_try_and_a_forged_call_is_refused_and_recorded(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    _bob(brain_client, 'workspace.propose', 'workspace.notes')
    seen = {}
    _bob_asks(brain_api_db, brain_client, tmp_path, [ToolCall('try_draft', {'question': 'Bob asks?'}), Text('No.')], seen)
    assert 'try_draft' not in seen['offered'] and 'This tool is not available in this run.' in seen['result']
    assert [event['tool'] for event in seen['denied']] == ['try_draft'] and seen['trials'] == []


def test_attack_a_person_whose_right_to_build_ends_mid_turn_is_refused_by_the_try_itself(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """The offer is made when the turn is admitted; the try reads the person's current record on every call."""
    from agentogami.kernel.policy.authority import CurrentIdentity
    _bob(brain_client, 'workspace.propose', 'workspace.build', 'workspace.notes')
    seen = {}

    def ends(kernel):
        from agentogami.hosts import draft_trial
        checked = draft_trial.may_try
        monkeypatch.setattr(draft_trial, 'may_try', lambda current: checked(CurrentIdentity(current.principal.model_copy(
            update={'scopes': current.principal.scopes - {'workspace.build'}}), current.roles, client_staff=current.client_staff)))
    _bob_asks(brain_api_db, brain_client, tmp_path, [ToolCall('try_draft', {'question': 'Bob asks?'}), Text('No.')], seen, edit=ends)
    result = _parsed(seen['result'])
    assert 'try_draft' in seen['offered'] and 'may not build' in result['refused'] and seen['trials'] == [], result
