"""BF.1: the person's Home conversation and its route (brain-first-studio §3.1, §3.2, §4 BF.1; draft).

A Home message starts a run of the same brain in the person's own `home:<h>` session: Chat mode, the Home turn's limits
narrowed at admission, no workspace. A caller can never name a `home:` or `report:` session. Real Postgres, the
packaged brain client, a scripted model (no live call).
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager

import httpx
import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from wiring_harness import settings_for
from sqlalchemy import select

from agentogami.contracts import Principal, PrincipalKind
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.home_conversation import HOME_TOOLS, home_session_id, home_turn_limits
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres


def person(client_id, name='alice'):
    tenant, subject = {'alice': ('t1', 'u1'), 'bob': ('t1', 'u2'), 'carol': ('t2', 'u1')}[name]
    return Principal(client_id=client_id, tenant_id=tenant, subject_id=subject, kind=PrincipalKind.USER,
                     scopes=frozenset({'tools.read'}))


@asynccontextmanager
async def home_api(db, root, tmp_path, script, *, scopes=()):
    """(api client, kernel, products, model, settings) on the packaged brain with `script` as the model."""
    if scopes:
        import yaml
        deploy_path = root / 'deploy' / 'dev.yaml'
        deploy = yaml.safe_load(deploy_path.read_text(encoding='utf-8'))
        for token in deploy['identity']['tokens']:
            token['scopes'] = sorted({*token['scopes'], *scopes})
        deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')
    settings = settings_for(db, tmp_path, root)
    client = load_client(root, 'dev')
    products = ProductServices(tmp_path / 'home-workspaces')
    model = CensusTransport('anthropic', script)
    deps = await host_brain_deps(settings, client, _secrets(), products=products)
    async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
        async with open_kernel(host, client, http_client=http, client_deps=deps,
                               _task_sandbox=configured_task_sandbox()) as kernel:
            app = create_app(kernel, await authenticator_for(kernel), products=products)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                yield api, kernel, products, model, settings


async def drive(kernel, worker='home'):
    """Claim and execute every admitted run, one at a time."""
    while True:
        leases = await kernel.runtime._claim_for_worker(worker, 1)
        if not leases:
            return
        await kernel.runtime.execute(leases[0])


async def runs_of(kernel, session_id):
    runs = tables.runs
    async with kernel.host.engine.connect() as conn:
        return [dict(row) for row in (await conn.execute(select(runs).where(runs.c.session_id == session_id)
                                                          .order_by(runs.c.created_at))).mappings().all()]


async def count(kernel, table):
    from sqlalchemy import func
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(func.count()).select_from(getattr(tables, table)))).scalar_one()


def test_t_bf1a_h_a_home_start_is_the_callers_capped_chat_run_and_creates_no_workspace(brain_api_db, brain_client, tmp_path):
    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, [Text('You have no agents yet.')]) as (api, kernel, products, _, s):
            alice = person(s.client_id)
            lifecycle_before = await count(kernel, 'workspace_lifecycle')
            started = await api.post('/api/home/runs', headers=_headers(), json={'input': 'what are you doing?',
                                                                                  'request_key': 'home-1'})
            assert started.status_code == 202, started.text
            run_id = started.json()['run_id']
            assert set(started.json()) == {'run_id'}
            [row] = await runs_of(kernel, home_session_id(alice))
            assert row['run_id'] == run_id and row['mode'] == 'chat'
            assert row['scope']['limits'] == home_turn_limits(kernel.limits).model_dump(mode='json')
            assert row['scope']['limits']['model_requests'] == 6 and row['scope']['limits']['tool_calls'] == 8
            assert row['scope']['limits']['spend'] == 8_000_000
            assert row['workspace_id'] is None and row['workspace_owner_subject_id'] is None
            # BF.2: only the home reads and the research reads stay in a Home run's scope (no write tool, no task tool)
            assert set(row['scope']['allowed_tools']) <= HOME_TOOLS and 'research_search' in row['scope']['allowed_tools']
            events = tables.outbox_events
            async with kernel.host.engine.connect() as conn:
                [payload] = (await conn.execute(select(events.c.payload).where(events.c.run_id == run_id,
                    events.c.type == 'run.admitted'))).scalars().all()
            assert payload['origin'] == 'authenticated_human' and 'workspace' not in payload
            # T-BF1h: a replay of the same request is the same run (I10)
            again = await api.post('/api/home/runs', headers=_headers(), json={'input': 'what are you doing?',
                                                                                'request_key': 'home-1'})
            assert again.status_code == 202 and again.json()['run_id'] == run_id
            await drive(kernel)
            done = (await api.get(f'/api/runs/{run_id}', headers=_headers())).json()
            assert done['status'] == 'completed', done
            # no workspace was created by any of it
            assert products.list(alice) == [] and await count(kernel, 'workspace_lifecycle') == lifecycle_before
            assert len(await runs_of(kernel, home_session_id(alice))) == 1
            saved = (await api.get('/api/home/transcript', headers=_headers())).json()
            assert saved['session_id'] == home_session_id(alice) and saved['latest_run_id'] == run_id
            texts = [p['text'] for m in saved['messages'] for p in m['parts'] if p['kind'] == 'text']
            assert texts == ['what are you doing?', 'You have no agents yet.']
    run_async(scenario())


def test_t_bf1b_a_caller_can_never_name_a_home_or_report_session(brain_api_db, brain_client, tmp_path):
    """Attack: B names A's Home session, and anyone names a `report:` session, on every route that takes a session."""
    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, [Text('Hello.')]) as (api, kernel, products, _, s):
            alice = person(s.client_id)
            wid = products.create(alice)
            home_a = home_session_id(alice)
            started = await api.post('/api/home/runs', headers=_headers(), json={'input': 'hi', 'request_key': 'a-1'})
            assert started.status_code == 202
            await drive(kernel)
            before = await count(kernel, 'runs')
            for who in ('bob', 'alice'):
                for session_id in (home_a, f'report:{wid}', 'home:' + '0' * 32, 'report:anything'):
                    refused = await api.post(f'/api/sessions/{session_id}/runs', headers=_headers(who),
                                             json={'input': 'let me in', 'request_key': f'{who}-{session_id}'})
                    assert refused.status_code == 404, (who, session_id, refused.text)
                    upload = await api.post(f'/api/sessions/{session_id}/attachments', headers=_headers(who),
                                            files={'file': ('a.txt', b'x', 'text/plain')})
                    assert upload.status_code == 404, (who, session_id, upload.text)
            # a fresh continuation would leave the Home cap and Chat mode behind
            fresh = await api.post(f"/api/runs/{started.json()['run_id']}/continue-fresh", headers=_headers(),
                                   json={'input': 'go on', 'request_key': 'fresh-1'})
            assert fresh.status_code == 404, fresh.text
            assert await count(kernel, 'runs') == before, 'no run row came of any of it'
            assert await count(kernel, 'attachment_sources') == 0
            # the trusted seam refuses too: a `home:` start that is not the person's own capped Chat turn
            from agentogami.contracts import NotFound
            cap = home_turn_limits(kernel.limits)
            for n, (session_id, mode, narrow, tools) in enumerate((
                    (home_a, 'chat', None, HOME_TOOLS), (home_a, 'chat', cap, None), (home_a, 'work', cap, HOME_TOOLS),
                    (home_session_id(person(s.client_id, 'bob')), 'chat', cap, HOME_TOOLS),
                    (f'report:{wid}', 'chat', cap, HOME_TOOLS))):
                with pytest.raises(NotFound):
                    await kernel.runtime._start_authenticated(alice, session_id, 'x', f'seam-{n}', mode=mode,
                                                              _narrow=narrow, _narrow_tools=tools)
            assert await count(kernel, 'runs') == before
    run_async(scenario())


def test_t_d532_a_staff_start_on_a_public_channels_session_name_is_refused_as_home_is(brain_api_db, brain_client, tmp_path):
    """The public channels' prefixes are reserved too. A staff session named `oai-x`, `widget:x` or `mcp-x`
    would lose the question card and be counted as a public channel (hosts/console.py), so the generic start and the
    attachment upload refuse it with the same 404 as `home:`, and no run row comes of it. The public hosts do not pass through
    this check (tests/hosts/test_delivery_widget.py, _openai.py and _mcp.py start their own runs)."""
    from agentogami.contracts import NotFound
    from agentogami.hosts.home_conversation import PUBLIC_SESSION_PREFIXES, RESERVED_SESSION_PREFIXES, refuse_reserved_session
    from agentogami.hosts.wiring import PUBLIC_SESSION_PREFIXES as wired

    assert wired is PUBLIC_SESSION_PREFIXES and PUBLIC_SESSION_PREFIXES == ('widget:', 'oai-', 'mcp-')   # one list, not two
    # RF-18b: and `trial:`, a trial of an unbuilt draft (hosts/draft_trial.py)
    assert set(RESERVED_SESSION_PREFIXES) == {'home:', 'report:', 'trial:', *PUBLIC_SESSION_PREFIXES}
    for name in ('oai-x', 'widget:x', 'mcp-x', 'oai-' + '0' * 32, 'widget:a:b', 'mcp-0123', 'trial:ws_aaaaaaaaaaaa:x'):
        with pytest.raises(NotFound):
            refuse_reserved_session(name)
    for name in ('agent:ws_aaaaaaaaaaaa', 'eval_case-1', 'session-1', 'xwidget:1', 'oai_x', 'mcp'):
        refuse_reserved_session(name)

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, [Text('Hello.')]) as (api, kernel, products, _, s):
            before = await count(kernel, 'runs')
            for session_id in ('oai-x', 'widget:x', 'mcp-x'):
                refused = await api.post(f'/api/sessions/{session_id}/runs', headers=_headers(),
                                         json={'input': 'let me in', 'request_key': f'k-{session_id}'})
                assert refused.status_code == 404, (session_id, refused.text)
                upload = await api.post(f'/api/sessions/{session_id}/attachments', headers=_headers(),
                                        files={'files': ('a.txt', b'x', 'text/plain')})
                assert upload.status_code == 404, (session_id, upload.text)
            assert await count(kernel, 'runs') == before and await count(kernel, 'attachment_sources') == 0
    run_async(scenario())


def test_t_bf1c_a_home_body_naming_a_mode_or_a_session_is_refused_and_nothing_starts(brain_api_db, brain_client, tmp_path):
    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, []) as (api, kernel, products, _, s):
            before = await count(kernel, 'runs')
            for body in ({'input': 'build it', 'request_key': 'm-1', 'mode': 'work'},
                         {'input': 'build it', 'request_key': 'm-2', 'mode': 'chat'},
                         {'input': 'build it', 'request_key': 'm-3', 'session_id': 'brain:ws_000000000000'},
                         {'input': 'build it', 'request_key': 'm-4', 'attachment_refs': ['0' * 32]},
                         {'input': '', 'request_key': 'm-5'}, {'input': 'x'}):
                refused = await api.post('/api/home/runs', headers=_headers(), json=body)
                assert refused.status_code == 422, (body, refused.text)
            assert await count(kernel, 'runs') == before
            assert (await api.post('/api/home/runs', json={'input': 'x', 'request_key': 'k'})).status_code == 401
    run_async(scenario())


def test_t_bf1e_a_home_turn_that_reaches_its_cap_ends_limit_reached(brain_api_db, brain_client, tmp_path):
    """Six model requests is the Home turn's cap: the seventh is never admitted, and the run ends `limit_reached`."""
    script = [ToolCall('research_search', {'query': f'question {n}'}) for n in range(6)] + [Text('never sent')]

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, script) as (api, kernel, products, model, s):
            started = await api.post('/api/home/runs', headers=_headers(), json={'input': 'loop', 'request_key': 'cap-1'})
            await drive(kernel)
            run_id = started.json()['run_id']
            done = (await api.get(f'/api/runs/{run_id}', headers=_headers())).json()
            assert done['status'] == 'limit_reached', done
            assert len(model.requests) == 6, 'no seventh request was sent'
            budget = tables.budget_scopes
            async with kernel.host.engine.connect() as conn:
                row = (await conn.execute(select(budget).where(budget.c.key == run_id))).mappings().one()
            assert (row['allowance'], row['max_model_requests'], row['max_tool_calls']) == (8_000_000, 6, 8)
            assert row['model_requests'] == 6
    run_async(scenario())


def test_t_bf1e_a_home_turn_that_reaches_its_spend_ends_limit_reached(brain_api_db, brain_client, tmp_path):
    """The first request reports USD 8.40 of input (2.1M tokens at list, 4.00/M): the Home turn's USD 8.00 is spent, so the next
    request is refused and the run ends `limit_reached`, though the brain's per-run USD 40.00 would admit it."""
    script = [ToolCall('research_search', {'query': 'one'}, input_tokens=2_100_000), Text('never sent')]

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, script) as (api, kernel, products, model, s):
            started = await api.post('/api/home/runs', headers=_headers(), json={'input': 'spend', 'request_key': 'sp-1'})
            await drive(kernel)
            done = (await api.get(f"/api/runs/{started.json()['run_id']}", headers=_headers())).json()
            budget = tables.budget_scopes
            async with kernel.host.engine.connect() as conn:
                row = (await conn.execute(select(budget).where(budget.c.key == started.json()['run_id']))).mappings().one()
            assert done['status'] == 'limit_reached', done
            assert len(model.requests) == 1
    run_async(scenario())


def test_t_bf1f_the_home_transcript_is_the_callers_own(brain_api_db, brain_client, tmp_path):
    """Attack: B (same tenant) and C (another tenant, the SAME subject id) never see A's Home messages."""
    secret = 'alice-home-secret-5d1e'

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, [Text(f'Noted {secret}.'), Text('Hello Carol.')]) as (
                api, kernel, products, _, s):
            assert (await api.post('/api/home/runs', headers=_headers(), json={'input': f'remember {secret}',
                                                                                'request_key': 'f-1'})).status_code == 202
            await drive(kernel)
            for who in ('bob', 'carol'):
                seen = await api.get('/api/home/transcript', headers=_headers(who))
                assert seen.status_code == 200 and secret not in seen.text
                assert seen.json() == {'session_id': None, 'latest_run_id': None, 'messages': [], 'earlier': None, 'latest_at': None}
            # Carol's own Home is her own session, though her subject id equals Alice's
            assert home_session_id(person(s.client_id, 'carol')) != home_session_id(person(s.client_id))
            assert (await api.post('/api/home/runs', headers=_headers('carol'), json={'input': 'hi', 'request_key': 'f-1'})
                    ).status_code == 202
            await drive(kernel)
            carol = (await api.get('/api/home/transcript', headers=_headers('carol'))).json()
            assert secret not in json.dumps(carol) and carol['session_id'] == home_session_id(person(s.client_id, 'carol'))
            assert secret in (await api.get('/api/home/transcript', headers=_headers())).text
    run_async(scenario())
