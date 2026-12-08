"""Lane B (full-stack run): a task the brain creates (create_task) runs as the brain in its own task session. Its initial run
failed with VolatileStateFailed (42 failed runs in the e2e-b database): the brain's layer-7 context is built from the designer's
workspace, and a task's session is not one (`_fresh_workspace`: "designer session has no trusted workspace provenance"), so the
read-only context raised and the run failed closed before its first request. The context now omits the workspace blocks for a run
that is no designer conversation; the tools that need a workspace still refuse it.

Real chain, no live model: create_task (the person approves the card) -> TaskStarter -> the host's worker claims the initial run
-> the brain answers in the task session, calls a task tool, and the run completes.
"""
import json

import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve
from test_quality_starter import _approve, _fixture
from agentogami.hosts.task_schema import tasks
from agentogami.hosts.task_start_schema import starts
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

GOAL = 'Write a one line status of the cafe agent project'


@pytest.mark.postgres
def test_a_task_the_brain_created_runs_to_completion_in_its_own_session(brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    seen = {}

    from brain import tool_text
    # The brain at p13 holds no todo_write, so its task run makes no todo call (the rest of the run is the same)
    p13 = tool_text.PROMPT == 'p13'

    async def work(_):
        return ToolCall('todo_write', {'task': seen['task'], 'todos': [
            {'id': '1', 'content': 'write the status line', 'status': 'completed'}]})
    model = CensusTransport('anthropic', [
        ToolCall('create_task', {'objective': GOAL, 'constraints': [], 'done_criteria': [],
                                 'limits': {'spend': 500000, 'max_runs': 1}}),
        Text('Task created'), *([] if p13 else [work]),
        ToolCall('record_needs', {'statements': 'a designer note from a task run'}), Text('The status line is written')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            owner = _who(settings.client_id)
            assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                json={'selected_mode': 'work'})).status_code == 200
            assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                json={'profile': 'act', 'expected_revision': 0})).status_code == 200
            response = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                json={'input': GOAL, 'request_key': 'task-create'})
            assert response.status_code == 202, response.text
            [lease] = await kernel.runtime.claim('creator', 1)
            created = lease.run_id
            await kernel.runtime.execute(lease)
            await _approve(api, kernel, created, 'task')
            async with kernel.host.engine.connect() as conn:
                [task] = (await conn.execute(select(tasks))).mappings().all()
            seen['task'] = task['task_id']
            assert task['state'] == 'open' and task['task_session_id'] == 'task_session_' + task['task_id']

            await kernel.runtime._task_starts.scan()    # the scanner starts the task's initial run
            [lease] = await kernel.runtime.claim('worker', 5)   # the host's own worker claims it
            await kernel.runtime.execute(lease)
            result = await kernel.runtime.result(lease.run_id, owner)
            assert result.status.value == 'completed', result
            assert result.output == 'The status line is written'
            async with kernel.host.engine.connect() as conn:
                [claim] = (await conn.execute(select(starts).where(starts.c.task_id == task['task_id']))).mappings().all()
            assert claim['reason'] == 'initial' and claim['run_id'] == lease.run_id
            # the brain used a task tool in the task session: its todo list was saved
            # the designer's conversation carries its workspace blocks; the task run carries none (and no false "phases could not
            # be read" line either)
            designer, task_run = model.requests[0].body.decode(), model.requests[2].body.decode()
            # From p12 on the platform's facts block stands where the status line was
            from brain import tool_text
            heading = 'Platform facts' if tool_text.PROMPT in tool_text.P12_SURFACE else 'Design phases'
            assert heading in designer and 'Workspace records' in designer
            assert 'Platform facts' not in task_run and 'Design phases' not in task_run and 'Workspace records' not in task_run
            assert 'could not be authorized' in _results(model)[-1]['content'][0]['text'], _results(model)[-1]
            # a tool that needs the designer's workspace refuses by itself in a task run (no workspace services), and the run goes on
            if not p13:
                assert json.loads(_results(model)[-2]['content'][0]['text']).get('todos'), _results(model)[-2]
    run_async(scenario())

