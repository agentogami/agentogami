"""A self-test of an agent with memory offers the memory tools the
served agent offers a signed-in person, over a memory of the test world's own.

Before ('s verification): the test world refused to build any agent with `memory` (`quality_evidence.WORLD_CAPABILITIES`), so
every case was `invalid` before a model request; admitting it alone would have read and written the live notes (a case session
`eval_<hex>` maps to the served agent's namespace '') and could never store (a case run is no person session).

Now a world kernel's memory lives in the existing `cap_memory` tables under `world:<case session>` (`pg_store.world_namespace`):
each case starts empty, sees no live, try-out or other case's note, and the world's drop erases it. The real brain builds the
agent on its card and the real driver runs the self-test; the target model is a scripted CensusTransport.
"""
import json

import pytest
from sqlalchemy import select, text

from test_quality_driver import _case, brain_api_db  # noqa: F401  (fixture)
from test_selftest_approved_writes import _run_selftest, _no_deployment_judge  # noqa: F401  (fixture)
from clients.brain.test_asgi_brain import brain_client  # noqa: F401  (fixture)
from test_api import api_db, no_network  # noqa: F401
from agentogami.capabilities.memory import tables as memory_tables
from agentogami.capabilities.quality.models import digest, normalize_case
from agentogami.testing.census.models import Text, ToolCall

pytestmark = pytest.mark.postgres
REMEMBER = 'Please remember that I take oat milk in my coffee.'
REMEMBER_TOO = 'Please remember that my name is Sara.'
MEMORY_TOOLS = {'memory_read', 'memory_search', 'memory_write', 'memory_edit'}
LIVE_NOTE = '- LIVE_NOTE_NEVER_IN_A_WORLD takes black tea\n'
READ = {'folder': 'user', 'path': 'MEMORY.md'}


def _tool_results(body):
    """The tool results the request carries, in order (Anthropic's wire shape)."""
    out = []
    for message in json.loads(body).get('messages', ()):
        for block in message.get('content', ()) if isinstance(message.get('content'), list) else ():
            if block.get('type') == 'tool_result':
                content = block.get('content')
                out.append(content if isinstance(content, str) else ''.join(
                    part.get('text', '') for part in content if isinstance(part, dict)))
    return out


def _remembering(prompt, note):
    """The case's script: read the profile, write the note, read it back, answer."""
    async def step(body):
        results = _tool_results(body)
        if len(results) == 0:
            return ToolCall('memory_read', READ)
        if len(results) == 1:
            return ToolCall('memory_write', {**READ, 'content': note})
        if len(results) == 2:
            return ToolCall('memory_read', READ)
        return Text('noted')
    return step


async def _rows(kernel, client_id):
    """`cap_memory` is one schema for every test of the database: this test's client only."""
    async with kernel.host.engine.connect() as conn:
        out = {}
        for table in (memory_tables.files, memory_tables.receipts, memory_tables.session_indexes):
            rows = (await conn.execute(select(table).where(table.c.client_id == client_id))).mappings().all()
            out[table.name] = sorted((json.dumps(dict(row), sort_keys=True, default=str) for row in rows))
        return out


async def _plant_live_notes(kernel, settings, wid):
    """The notes a live conversation stored, through the table's one writer: the served agent's ('') and this workspace's try-out
    (`agent:<wid>`) and another workspace's try-out, all for the person who designs and self-tests."""
    from agentogami.capabilities.memory.pg_store import PgMemoryStore
    from agentogami.contracts import Principal, PrincipalKind
    person = Principal(client_id=settings.client_id, tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER, scopes=frozenset())
    store = PgMemoryStore(kernel.host.units)

    async def check():
        return None
    for agent in ('', wid, 'ws_other000001'):
        await store.memory_commit(person, 'user', 'MEMORY.md', LIVE_NOTE, expected_version=None, key='live-' + agent,
                                  run_id='run_live', check=check, agent=agent)


def test_a_self_test_offers_the_memory_tools_and_keeps_its_notes_in_the_world_only(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    from agentogami.capabilities.memory.pg_store import PgMemoryStore
    case = _case('milk', {'answer': 'noted'}, kind='question', text=REMEMBER)
    other = _case('name', {'answer': 'noted'}, kind='question', text=REMEMBER_TOO)
    offered, bodies, namespaces = [], [], []
    scripts = {REMEMBER: _remembering(REMEMBER, '- takes oat milk\n'), REMEMBER_TOO: _remembering(REMEMBER_TOO, '- name Sara\n')}

    async def answer(sent_request):
        body = sent_request.body.decode()
        bodies.append(body)
        tools = {tool['name'] for tool in json.loads(body).get('tools', ())}
        for prompt, script in scripts.items():
            if prompt in body:
                offered.append(tools)
                return await script(body)
        return Text('noted')

    commit = PgMemoryStore.memory_commit

    async def recording(self, principal, *args, agent='', **kwargs):
        namespaces.append(agent)
        return await commit(self, principal, *args, agent=agent, **kwargs)
    monkeypatch.setattr(PgMemoryStore, 'memory_commit', recording)
    before_rows = {}

    async def before(kernel, settings, wid):
        await _plant_live_notes(kernel, settings, wid)
        namespaces.clear()
        before_rows.update(await _rows(kernel, settings.client_id))

    async def after(kernel, settings, wid, seen):
        seen['after_rows'] = await _rows(kernel, settings.client_id)
    seen = _run_selftest(brain_api_db, brain_client, tmp_path, monkeypatch, capability='memory', config={}, case=case,
                         answer=answer, more_cases=(other,), before=before, after=after)
    # the served agent's tools, in every request of both cases
    assert offered and all(MEMORY_TOOLS <= tools for tools in offered), offered
    assert seen['calls'] == ['memory_read', 'memory_write', 'memory_read'], (seen['calls'], seen['row'])
    for item in (case, other):
        row = seen['rows'][seen['schedule'][seen['schedule'].index(digest(normalize_case(item)))]]
        assert row['result'] == 'passed', row
    # each case's first read finds nothing (no live, try-out, other-workspace or other-case note), its read-back finds its own
    for prompt, own, foreign in ((REMEMBER, 'oat milk', 'Sara'), (REMEMBER_TOO, 'Sara', 'oat milk')):
        final = [body for body in bodies if prompt in body and len(_tool_results(body)) == 3]
        assert final, prompt
        first, _, back = _tool_results(final[-1])
        assert '"kind": "missing"' in first or '"kind":"missing"' in first, first
        assert own in back and foreign not in back and 'LIVE_NOTE' not in back, back
    assert not any('LIVE_NOTE' in body for body in bodies), 'a live note reached a self-test request'
    # the notes were written in the world's namespace of each case's own session, never the live ones
    assert len(namespaces) == 2 and all(name.startswith('world:eval_') for name in namespaces), namespaces
    assert len(set(namespaces)) == 2, namespaces
    # afterwards: the live rows byte for byte as before, and no world row left
    assert seen['after_rows'] == before_rows
    assert not any('world:' in row for rows in seen['after_rows'].values() for row in rows)


def test_an_agent_with_agent_notes_is_still_not_self_tested_and_says_why(brain_api_db, brain_client, tmp_path, monkeypatch):
    """keeps 's honest refusal for the agent-wide notes: their writes need a staff reviewer's approval, which a test
    world does not have, so the case is invalid with the platform's reason and no request reaches a model."""
    case = _case('milk', {'answer': 'noted'}, kind='question', text=REMEMBER)
    offered = []

    async def answer(sent_request):
        offered.append(sent_request)
        return Text('noted')
    seen = _run_selftest(brain_api_db, brain_client, tmp_path, monkeypatch, capability='memory', config={'agent_notes': True},
                         case=case, answer=answer)
    row = seen['row']
    assert row['result'] == 'invalid', row
    assert 'capability memory with agent notes' in ' '.join(map(str, row['evidence'])), row
    assert offered == [] and seen['calls'] == []
