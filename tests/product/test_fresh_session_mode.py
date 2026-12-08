"""05.30: canonical fresh brain selection uses verified admission provenance."""
import sys
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import delete, insert, select, update

pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


_HOST_TESTS = str(Path(__file__).resolve().parents[1] / 'hosts')
if _HOST_TESTS not in sys.path:
    sys.path.insert(0, _HOST_TESTS)

from test_api import ALICE, BOB, CAROL, Clock, api_client, api_db, no_network, on_the_host, serving  # noqa: E402,F401
from test_workspace_run_attribution import admission_counts, stop_with_unreadable_history  # noqa: E402
from wiring_harness import settings_for  # noqa: E402

from agentogami.kernel.state import tables  # noqa: E402
from agentogami.kernel.state.request_keys import request_key_digest  # noqa: E402
from agentogami.contracts import PrincipalKind  # noqa: E402
from agentogami.hosts.api import create_app  # noqa: E402
from agentogami.hosts.auth import Authenticator, authenticator_for  # noqa: E402
from agentogami.hosts.product import ProductServices  # noqa: E402
from agentogami.testing.census.models import CensusTransport, Text  # noqa: E402


async def fresh_brain(api, clock, initial):
    client = api.client
    wid = (await client.post('/api/workspaces', headers=ALICE, json={})).json()['workspace_id']
    mode = f'/api/workspaces/{wid}/sessions/brain:{wid}/mode'
    assert (await client.put(mode, headers=ALICE, json={'selected_mode': initial})).status_code == 200
    source = (await client.post(f'/api/sessions/brain:{wid}/runs', headers=ALICE,
        json={'input': 'source before unreadable history', 'request_key': 'fresh-mode-source'})).json()['run_id']
    # A later selection in the old conversation must not widen the inherited run.
    changed = 'work' if initial == 'chat' else 'chat'
    assert (await client.put(mode, headers=ALICE, json={'selected_mode': changed})).status_code == 200
    await stop_with_unreadable_history(api, client, source, clock)
    response = await client.post(f'/api/runs/{source}/continue-fresh', headers=ALICE,
        json={'input': 'new separate conversation', 'request_key': 'fresh-mode-target'})
    assert response.status_code == 202, response.text
    fresh = response.json()['run_id']
    transcript = await client.get(f'/api/workspaces/{wid}/brain/transcript', headers=ALICE)
    assert transcript.status_code == 200, transcript.text
    session = transcript.json()['session_id']
    assert session.startswith('session_') and transcript.json()['latest_run_id'] == fresh
    return wid, session, fresh


@pytest.mark.postgres
@pytest.mark.parametrize('initial', ['chat', 'work'])
def test_fresh_brain_selected_mode_native_snapshot_and_exact_retry(api_db, tmp_path, initial):
    root = api_client(tmp_path)
    clock = Clock()
    model = CensusTransport('anthropic', [Text('fresh answer'), Text('next answer'), Text('Work answer')])

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root, model=model, clock=clock) as api:
            wid, session, fresh = await fresh_brain(api, clock, initial)
            mode = f'/api/workspaces/{wid}/sessions/{session}/mode'
            before = await admission_counts(api)
            files = list((root / 'workspaces').rglob('session-modes/*'))
            selected = await api.client.get(mode, headers=ALICE)
            assert selected.status_code == 200, selected.text
            assert selected.json() == {'session_id': session, 'selected_mode': initial, 'updated_at': None}
            assert list((root / 'workspaces').rglob('session-modes/*')) == files, 'GET must not write selection'
            response = await api.client.put(mode, headers=ALICE, json={'selected_mode': 'chat'})
            assert response.status_code == 200, response.text
            assert (await api.client.get(mode, headers=ALICE)).json() == response.json()
            assert await admission_counts(api) == before and model.requests == []
            [lease] = await api.kernel.runtime.claim('fresh-mode-worker', 1)
            assert lease.run_id == fresh
            await api.kernel.runtime.execute(lease)
            start = f'/api/sessions/{session}/runs'
            body = {'input': 'selected Chat follow-on', 'request_key': 'fresh-mode-next'}
            first = await api.client.post(start, headers=ALICE, json=body)
            assert first.status_code == 202, first.text
            run_id = first.json()['run_id']
            async with api.host.engine.connect() as conn:
                run = dict((await conn.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one())
                request = dict((await conn.execute(select(tables.run_requests).where(tables.run_requests.c.run_id == run_id))).mappings().one())
            assert run['mode'] == 'chat'
            assert (await api.client.put(mode, headers=ALICE, json={'selected_mode': 'work'})).status_code == 200
            # Treat the first 202 as lost: same omitted-mode body/key is immutable.
            replay = await api.client.post(start, headers=ALICE, json=body)
            assert replay.status_code == 202 and replay.json() == first.json(), replay.text
            for changed in ({'mode': 'work'}, {'input': 'different'}, {'supersede': True}, {'attachment_refs': ['a' * 32]}):
                refused = await api.client.post(start, headers=ALICE, json={**body, **changed})
                assert refused.status_code == 409 and refused.json()['kind'] == 'request_key_reused', refused.text
            async with api.host.engine.connect() as conn:
                assert dict((await conn.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one()) == run
                assert dict((await conn.execute(select(tables.run_requests).where(tables.run_requests.c.run_id == run_id))).mappings().one()) == request
            [lease] = await api.kernel.runtime.claim('fresh-mode-next-worker', 1)
            await api.kernel.runtime.execute(lease)
            next_run = await api.client.post(start, headers=ALICE, json={'input': 'new selected Work turn', 'request_key': 'fresh-mode-work'})
            assert next_run.status_code == 202, next_run.text
            async with api.host.engine.connect() as conn:
                assert (await conn.execute(select(tables.runs.c.mode).where(tables.runs.c.run_id == next_run.json()['run_id']))).scalar_one() == 'work'
            [lease] = await api.kernel.runtime.claim('fresh-mode-work-worker', 1)
            await api.kernel.runtime.execute(lease)
            explicit = await api.client.post(start, headers=ALICE, json={'input': 'explicit Chat', 'request_key': 'fresh-mode-explicit', 'mode': 'chat'})
            assert explicit.status_code == 202, explicit.text
            async with api.host.engine.connect() as conn:
                assert (await conn.execute(select(tables.runs.c.mode).where(tables.runs.c.run_id == explicit.json()['run_id']))).scalar_one() == 'chat'
            await stop_with_unreadable_history(api, api.client, explicit.json()['run_id'], clock)
            continued = await api.client.post(f"/api/runs/{explicit.json()['run_id']}/continue-fresh", headers=ALICE,
                json={'input': 'another separate conversation', 'request_key': 'fresh-mode-transitive'})
            assert continued.status_code == 202, continued.text
            transcript = await api.client.get(f'/api/workspaces/{wid}/brain/transcript', headers=ALICE)
            next_session = transcript.json()['session_id']
            assert next_session != session and transcript.json()['latest_run_id'] == continued.json()['run_id']
            inherited = await api.client.get(f'/api/workspaces/{wid}/sessions/{next_session}/mode', headers=ALICE)
            assert inherited.status_code == 200 and inherited.json()['selected_mode'] == 'chat', inherited.text
            assert (await api.client.get(mode, headers=ALICE)).json()['selected_mode'] == 'work'

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('attack', ['foreign_subject', 'foreign_tenant', 'foreign_client', 'current_kind',
    'other_workspace', 'agent_suffix', 'agent_fresh', 'child_only', 'missing_admission',
    'bad_fingerprint', 'malformed_binding', 'ambiguous_anchor', 'missing_source'])
def test_fresh_mode_refuses_untrusted_identity_and_brain_provenance_before_file_io(api_db, tmp_path, monkeypatch, attack):
    root = api_client(tmp_path)
    clock = Clock()
    model = CensusTransport('anthropic', [Text('settled brain turn')])

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root, model=model, clock=clock) as api:
            wid, session, fresh = await fresh_brain(api, clock, 'chat')
            original_mode = f'/api/workspaces/{wid}/sessions/{session}/mode'
            assert (await api.client.get(original_mode, headers=ALICE)).status_code == 200
            headers = {'foreign_subject': BOB, 'foreign_tenant': CAROL}.get(attack, ALICE)
            auth = await authenticator_for(api.kernel)
            expected = 404
            if attack in {'foreign_client', 'current_kind'}:
                alice = auth.authenticate(SimpleNamespace(headers=httpx.Headers(ALICE), query_params={}))
                update_actor = {'client_id': 'foreign-client'} if attack == 'foreign_client' else {'kind': PrincipalKind.SERVICE}
                token = 'fresh-mode-current-context-test-token'
                auth = Authenticator([(hashlib.sha256(token.encode()).digest(), alice.model_copy(update=update_actor))])
                headers = {'Authorization': 'Bearer ' + token}
            if attack == 'other_workspace':
                wid = (await api.client.post('/api/workspaces', headers=ALICE, json={})).json()['workspace_id']
            if attack in {'agent_suffix', 'agent_fresh'}:
                from test_explicit_work import bind_internal_agent
                await bind_internal_agent(api, wid)
                [lease] = await api.kernel.runtime.claim('fresh-mode-settle-brain', 1)
                await api.kernel.runtime.execute(lease)
                agent = await api.client.post(f'/api/sessions/agent:{wid}/runs', headers=ALICE,
                    json={'input': 'agent namespace', 'request_key': 'fresh-mode-agent', 'mode': 'chat'})
                assert agent.status_code == 202, agent.text
                session = f'agent:{wid}'
                if attack == 'agent_suffix':
                    from agentogami.kernel.runtime.workspace_reads import fresh_brain_mode
                    principal = auth.authenticate(SimpleNamespace(headers=httpx.Headers(ALICE), query_params={}))
                    assert await fresh_brain_mode(api.host.units, principal, wid, session) is None
                    # Exact owned roots now have a separate mode binding (05.31);
                    # neither that spelling nor a suffix grants brain provenance.
                    session += ':extra'
                if attack == 'agent_fresh':
                    await stop_with_unreadable_history(api, api.client, agent.json()['run_id'], clock)
                    reply = await api.client.post(f"/api/runs/{agent.json()['run_id']}/continue-fresh", headers=ALICE,
                        json={'input': 'fresh agent namespace', 'request_key': 'fresh-mode-agent-fresh'})
                    assert reply.status_code == 202, reply.text
                    async with api.host.engine.connect() as conn:
                        session = (await conn.execute(select(tables.runs.c.session_id).where(
                            tables.runs.c.run_id == reply.json()['run_id']))).scalar_one()
            if attack in {'child_only', 'missing_admission', 'bad_fingerprint', 'malformed_binding', 'ambiguous_anchor', 'missing_source'}:
                async with api.host.engine.begin() as conn:
                    event = dict((await conn.execute(select(tables.outbox_events).where(
                        tables.outbox_events.c.run_id == fresh, tables.outbox_events.c.type == 'run.admitted'))).mappings().one())
                    if attack == 'child_only':
                        await conn.execute(update(tables.runs).where(tables.runs.c.run_id == fresh).values(
                            parent_run_id=event['payload']['fresh_from'], root_run_id=event['payload']['fresh_from']))
                    elif attack == 'missing_admission':
                        expected = 500
                        await conn.execute(delete(tables.outbox_events).where(tables.outbox_events.c.event_id == event['event_id']))
                    elif attack == 'bad_fingerprint':
                        expected = 500
                        await conn.execute(update(tables.run_requests).where(tables.run_requests.c.run_id == fresh).values(fingerprint='invalid'))
                    elif attack == 'malformed_binding':
                        expected = 500
                        await conn.execute(update(tables.outbox_events).where(tables.outbox_events.c.event_id == event['event_id']).values(
                            payload={**event['payload'], 'workspace': {}}))
                    elif attack == 'missing_source':
                        absent = 'run_' + uuid4().hex
                        await conn.execute(update(tables.outbox_events).where(tables.outbox_events.c.event_id == event['event_id']).values(
                            payload={**event['payload'], 'fresh_from': absent}))
                        # Match the forged pointer's reservation, so the refusal
                        # must resolve its missing source rather than just the hash.
                        fingerprint = hashlib.sha256(json.dumps({'action': 'continue_fresh', 'source': absent,
                            'input': 'new separate conversation'}, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
                        await conn.execute(update(tables.run_requests).where(tables.run_requests.c.run_id == fresh).values(fingerprint=fingerprint))
                    else:
                        expected = 500
                        duplicate = 'run_' + uuid4().hex
                        row = dict((await conn.execute(select(tables.runs).where(tables.runs.c.run_id == fresh))).mappings().one())
                        await conn.execute(insert(tables.runs).values(**{**row, 'run_id': duplicate, 'root_run_id': duplicate, 'status': 'cancelled'}))
                        reservation = dict((await conn.execute(select(tables.run_requests).where(tables.run_requests.c.run_id == fresh))).mappings().one())
                        await conn.execute(insert(tables.run_requests).values(**{**reservation, 'run_id': duplicate, 'request_key': request_key_digest('duplicate-fresh-anchor')}))
                        await conn.execute(insert(tables.outbox_events).values(**{**event, 'event_id': uuid4().hex,
                            'run_id': duplicate, 'root_run_id': duplicate}))
            path = f'/api/workspaces/{wid}/sessions/{session}/mode'
            before = await admission_counts(api)
            calls = len(model.requests)
            real_open = Path.open
            def refuse_mode_io(path, *args, **kwargs):
                assert 'session-modes' not in path.parts, 'untrusted scope reached selection files'
                return real_open(path, *args, **kwargs)
            app = create_app(api.kernel, auth, products=ProductServices(root / 'workspaces'))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=api.client.base_url) as client:
                with monkeypatch.context() as guarded:
                    guarded.setattr(Path, 'open', refuse_mode_io)
                    read = await client.get(path, headers=headers)
                    assert read.status_code == expected, (attack, read.text)
                    select_mode = await client.put(path, headers={**headers, 'Content-Type': 'application/json'}, content=b'{')
                    assert select_mode.status_code == expected, (attack, select_mode.text)
                    if attack in {'missing_admission', 'bad_fingerprint', 'malformed_binding', 'ambiguous_anchor', 'missing_source'}:
                        started = await client.post(f'/api/sessions/{session}/runs', headers=headers,
                            json={'input': 'no fallback to Work', 'request_key': 'fresh-corrupt-start'})
                        assert started.status_code == expected, (attack, started.text)
            assert await admission_counts(api) == before and len(model.requests) == calls

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_fresh_brain_anchor_loss_refuses_omitted_mode_without_work_fallback(api_db, tmp_path):
    """Actual Chat follow-on survives, but its deleted fresh origin grants nothing."""
    root = api_client(tmp_path)
    clock = Clock()
    model = CensusTransport('anthropic', [Text('fresh answer'), Text('ordinary Chat answer')])

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root, model=model, clock=clock) as api:
            wid, session, anchor = await fresh_brain(api, clock, 'chat')
            mode_path = f'/api/workspaces/{wid}/sessions/{session}/mode'
            assert (await api.client.put(mode_path, headers=ALICE, json={'selected_mode': 'chat'})).status_code == 200
            [lease] = await api.kernel.runtime.claim('anchor-loss-fresh', 1)
            await api.kernel.runtime.execute(lease)
            path = f'/api/sessions/{session}/runs'
            ordinary = await api.client.post(path, headers=ALICE,
                json={'input': 'actual ordinary Chat follow-on', 'request_key': 'anchor-loss-ordinary'})
            assert ordinary.status_code == 202, ordinary.text
            async with api.host.engine.connect() as conn:
                assert (await conn.execute(select(tables.runs.c.mode).where(
                    tables.runs.c.run_id == ordinary.json()['run_id']))).scalar_one() == 'chat'
            [lease] = await api.kernel.runtime.claim('anchor-loss-ordinary', 1)
            await api.kernel.runtime.execute(lease)
            # Delete ONLY the canonical anchor row: do not forge a source,
            # admission event, request fingerprint or workspace attribution.
            async with api.host.engine.begin() as conn:
                await conn.execute(delete(tables.runs).where(tables.runs.c.run_id == anchor))
            before = await admission_counts(api)
            read = await api.client.get(mode_path, headers=ALICE)
            started = await api.client.post(path, headers=ALICE,
                json={'input': 'must not silently widen', 'request_key': 'anchor-loss-refused'})
            admitted_mode = None
            if started.status_code == 202:
                async with api.host.engine.connect() as conn:
                    admitted_mode = (await conn.execute(select(tables.runs.c.mode).where(
                        tables.runs.c.run_id == started.json()['run_id']))).scalar_one()
            assert started.status_code == 500, f'missing anchor admitted {admitted_mode}: {started.text}'
            assert read.status_code == 500, read.text
            changed = await api.client.put(mode_path, headers=ALICE, json={'selected_mode': 'work'})
            assert changed.status_code == 500, changed.text
            assert await admission_counts(api) == before
            assert len(model.requests) == 2

    on_the_host(root, scenario())
