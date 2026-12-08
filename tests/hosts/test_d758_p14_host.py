"""through the packaged brain at p14 (the real client folder, host composition and dispatch; a census transport as the
model; only the isolated sandbox transport is faked, as in test_pure_tool_journey.py: it prints the trusted driver's closing line for
the request's own nonce, or fails). Runs in a process started with AGENTOGAMI_BRAIN_PROMPT=p14 (tests/test_brain_prompt_variants.py).

Replays what the lean designer met in the live run lean9-uc09-p14-d-r1:
- load_agent "not tested yet, so not in the draft: weekly_figures ... Run test_scaffold(...), then call load_agent again" (5 calls):
  one load_agent call now runs the tool's tests, as a dispatched child test_scaffold whose pass the engine records, and loads it;
  a failing test comes back in the same call with the end of its output.
- ws_edit "ws_edit needs task" (2 calls): the file tools take the conversation's workbench when the call leaves `task` out, and the
  operation records the task it wrote to; path confinement is unchanged.
"""
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import yaml
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets  # noqa: F401
from test_brain_p13_request import FULL
from wiring_harness import settings_for
from agentogami.contracts import ExecResult
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import TaskSandboxHost, configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from tests.hosts.test_lean_load_agent import TOOL, TOOL_TESTS

pytestmark = [pytest.mark.prompt_p14, pytest.mark.postgres]

AGENT = 'name: Harbourside weekly report\ncapabilities: []\n'
INSTRUCTIONS = 'Write the weekly report from the CSV the manager pastes. Call weekly_figures for every number.\n'


def _run(brain_api_db, brain_client, tmp_path, monkeypatch, script_for, *, passing=True):
    """One p14 design turn; (request bodies, tool.denied payloads, operations rows, workspace events, launched sandbox requests)."""
    deploy_path = brain_client / 'deploy/dev.yaml'
    deploy = yaml.safe_load(deploy_path.read_text(encoding='utf-8'))
    deploy['identity']['tokens'][0]['scopes'] = FULL
    deploy['identity']['tokens'][0]['client_staff'] = True   # the workbench is client staff's
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'w')
    model = CensusTransport('anthropic', [])
    launched, out = [], {}

    def backend(self, journal, *, outputs=None, rpc=None):
        async def run(request, limits):
            principal = await outputs.authorize(request)
            ref = await journal.begin(principal, request, limits, 'agentogami-exec-' + uuid4().hex, network_mode='none')
            if passing:
                result = ExecResult(op_id=request.op_id, exit_code=0, stdout_excerpt='SANDBOX_TESTS_OK ' + request.argv[3] + ' 2',
                                    stderr_excerpt='', truncated=False, timed_out=False, scratch_files=(), journal_ref=ref)
            else:
                result = ExecResult(op_id=request.op_id, exit_code=1, stdout_excerpt='',
                                    stderr_excerpt="  | AssertionError: assert {'revenue_gbp': 3.0} == {'revenue_gbp': 3.75}",
                                    truncated=False, timed_out=False, scratch_files=(), journal_ref=ref)
            await journal.finish(principal, result)
            launched.append(request)
            return result
        return SimpleNamespace(run=run)
    monkeypatch.setattr(TaskSandboxHost, 'backend', backend)

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                                   _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://p14.test') as api:
                    wid = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
                    model._replies.extend(script_for(wid, kernel.host.settings.client_id))
                    session = f'brain:{wid}'
                    selected = await api.put(f'/api/workspaces/{wid}/sessions/{session}/mode', headers=_headers(),
                                             json={'selected_mode': 'work'})
                    assert selected.status_code == 200, selected.text
                    started = await api.post(f'/api/sessions/{session}/runs', headers=_headers(),
                                             json={'input': 'Design the weekly report helper', 'request_key': 'd758'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime.claim('d758', 1)
                    await kernel.runtime.execute(lease)
                    async with kernel.host.engine.connect() as conn:
                        run_id = started.json()['run_id']
                        out['denied'] = (await conn.execute(select(tables.outbox_events.c.payload).where(
                            tables.outbox_events.c.run_id == run_id, tables.outbox_events.c.type == 'tool.denied'))).scalars().all()
                        out['operations'] = [dict(row) for row in (await conn.execute(select(tables.operations).where(
                            tables.operations.c.run_id == run_id).order_by(tables.operations.c.created_at))).mappings()]
                    store = products.store()
                    out['events'] = store._events(wid)
                    out['draft'] = json.loads(store.read_file(wid, 'design/agent-draft.json'))
                    out['wid'] = wid
    run_async(scenario())
    out['bodies'] = [json.loads(request.body) for request in model.requests]
    out['launched'] = launched
    return out


def _returned(body):
    return [json.dumps(part, ensure_ascii=False) for message in body['messages'] if isinstance(message['content'], list)
            for part in message['content'] if part.get('type') == 'tool_result']


def _payload(text):
    """The JSON object a tool result carries (inside the untrusted-data label, when it has one)."""
    inner = json.loads(text)['content']
    inner = inner if isinstance(inner, str) else ''.join(item.get('text', '') for item in inner)
    return json.loads(inner[inner.index('{'):inner.rindex('}') + 1])


def _folder_script(wid, client_id):
    # every file call leaves `task` out (lean9 calls 34 and 98): the conversation's workbench takes it
    return [ToolCall('record_needs', {'statements': 'Write the weekly sales report for the two managers'}),
            ToolCall('ws_write', {'path': 'work/agent/agent.yaml', 'content': AGENT}),
            ToolCall('ws_write', {'path': 'work/agent/instructions.md', 'content': INSTRUCTIONS.replace('every', 'each')}),
            ToolCall('ws_edit', {'path': 'work/agent/instructions.md', 'old': 'for each number', 'new': 'for every number'}),
            ToolCall('ws_write', {'path': 'work/agent/tools/weekly_figures.py', 'content': TOOL}),
            ToolCall('ws_write', {'path': 'work/agent/tools/weekly_figures_test.py', 'content': TOOL_TESTS}),
            ToolCall('ws_read', {'path': 'work/agent/instructions.md'}),
            ToolCall('ws_write', {'path': 'notes.md', 'content': 'outside work/'}),              # confinement stays
            ToolCall('ws_write', {'path': 'work/inputs/mine.csv', 'content': 'a,b\n'}),           # the uploads stay read-only
            ToolCall('load_agent', {}),
            Text('done')]


def test_one_load_agent_call_runs_a_tools_tests_and_loads_it_and_file_calls_take_the_workbench(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    out = _run(brain_api_db, brain_client, tmp_path, monkeypatch, _folder_script)
    returned = _returned(out['bodies'][-1])
    # the file calls without task: each ran on the workbench, and the operation records it
    writes = [row for row in out['operations'] if row['tool'] in ('ws_write', 'ws_edit')]
    assert [row['status'] for row in writes] == ['succeeded'] * 5, [(row['tool'], row['status']) for row in writes]
    bench = writes[0]['preconditions']['task_id']
    assert bench.startswith('task_') and {row['preconditions']['task_id'] for row in writes} == {bench}
    assert all(row['resource_key'].startswith(f'tasks:file:{bench}/') for row in writes)
    assert 'task' not in writes[0]['args'] or writes[0]['args']['task'] is None, 'the stored arguments are the call as sent'
    read = _payload(returned[6])
    assert read['task'] == bench and read['content'] == INSTRUCTIONS
    # the boundaries stay: outside work/ and inside the client's uploads are refused, with their cause, and nothing is written
    assert 'work/' in returned[7] and 'uploaded files' in returned[8], (returned[7][:400], returned[8][:400])
    # one load_agent call: the tool's tests ran as a dispatched child test_scaffold, the engine recorded the pass, the tool loaded
    loaded = _payload(returned[9])
    assert loaded['ok'] is True and loaded['findings'] == [], loaded
    assert any('weekly_figures' in note and 'passed' in note for note in loaded.get('notes', [])), loaded
    [child] = [row for row in out['operations'] if row['tool'] == 'test_scaffold']
    [parent] = [row for row in out['operations'] if row['tool'] == 'load_agent']
    assert child['status'] == 'succeeded' and child['args'] == {'task': bench, 'name': 'weekly_figures', 'version': 1}
    assert len(out['launched']) == 1
    [passed] = [event for event in out['events'] if event['type'] == 'sandbox_tests_passed']
    assert passed['payload']['op_id'] == child['op_id'], 'the pass is the engine\'s record of the child run, never the brain\'s'
    assert out['draft']['spec']['tools']['modules'] == [passed['payload']['module']]
    assert parent['status'] == 'succeeded' and not out['denied'], out['denied']
    # the designer made no test_scaffold call of its own
    assert not any(call.get('name') == 'test_scaffold' for body in out['bodies'] for message in body['messages']
                   if isinstance(message['content'], list) for call in message['content'] if call.get('type') == 'tool_use')


def test_a_tool_whose_tests_fail_waits_and_the_same_load_call_shows_the_failure(brain_api_db, brain_client, tmp_path, monkeypatch):
    out = _run(brain_api_db, brain_client, tmp_path, monkeypatch, _folder_script, passing=False)
    loaded = _payload(_returned(out['bodies'][-1])[9])
    assert loaded['ok'] is False, loaded
    [failed] = loaded['findings']
    assert failed['file'] == 'work/agent/tools/weekly_figures_test.py' and 'ran and failed (exit code 1)' in failed['problem']
    assert "AssertionError: assert {'revenue_gbp': 3.0}" in failed['test_output'] and 'test_scaffold(' not in failed['fix']
    assert out['draft']['spec']['tools']['modules'] == [] and out['draft']['spec']['instructions'] == INSTRUCTIONS.strip(), \
        'the rest of the folder loaded; the tool did not'
    assert not [event for event in out['events'] if event['type'] == 'sandbox_tests_passed']
    assert [event['payload']['op_id'] for event in out['events'] if event['type'] == 'sandbox_tests_failed'] == [
        row['op_id'] for row in out['operations'] if row['tool'] == 'test_scaffold']
