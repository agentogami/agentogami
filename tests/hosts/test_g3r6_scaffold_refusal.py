"""G3 run 6 F4': the brain's `test_scaffold` was answered "This call could not be authorized." three times (brain-activity
steps 85, 90, 91; app log "tool preparation refused (tool=test_scaffold error=GuardViolation)").

Root cause (database dump of run 6): both tasks it named were created WITHOUT an `execution_scope` (the improvement task, and
the task its create_task made with the client's verbatim sentence), so `create_conditions` dropped every EXECUTE tool from
their `scope_snapshot` and `execution_scope_operation` stayed null. `TaskExecutionAuthority.task` then raised
GuardViolation('execution task is unavailable') (hosts/task_execution.py): the refusal is right (design §7.3/7.4:
sandbox execution needs a scope the client staff approved on the task), but the brain was never told why, nor what to do.
The refusal now names the rule and the next step, and the sandbox image the scope must name; it still runs nothing.

Real chain, no live model: the brain client over the API, create_task approved on its card, then test_scaffold on that task.
"""
import json

import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve
from test_quality_starter import _approve, _fixture
from agentogami.capabilities.exec.journal import journal
from agentogami.hosts.task_schema import tasks
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

ASK = 'Please use it to test the helper in the sandbox.'


@pytest.mark.postgres
def test_g3r6_test_scaffold_on_a_task_without_an_execution_scope_says_why_and_what_to_do(brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, _, _ = _fixture(brain_api_db, tmp_path, brain_client)
    seen = {}

    async def scaffold(_):
        return ToolCall('test_scaffold', {'task': seen['task'], 'name': 'project_stocktake', 'version': 1})
    model = CensusTransport('anthropic', [
        ToolCall('create_task', {'objective': ASK, 'constraints': [], 'done_criteria': [],
                                 'limits': {'spend': 500000, 'max_runs': 1}}),
        Text('Task created'), scaffold, Text('done')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                json={'selected_mode': 'work'})).status_code == 200
            assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                json={'profile': 'act', 'expected_revision': 0})).status_code == 200
            response = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                json={'input': ASK, 'request_key': 'g3r6-create'})
            assert response.status_code == 202, response.text
            [lease] = await kernel.runtime.claim('creator', 1)
            await kernel.runtime.execute(lease)
            await _approve(api, kernel, lease.run_id, 'task')
            async with kernel.host.engine.connect() as conn:
                [task] = (await conn.execute(select(tasks))).mappings().all()
            assert task['execution_scope_operation'] is None
            assert 'test_scaffold' not in task['scope_snapshot']['allowed_tools']
            seen['task'] = task['task_id']
            response = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                json={'input': 'Run the helper test now', 'request_key': 'g3r6-scaffold'})
            assert response.status_code == 202, response.text
            [lease] = await kernel.runtime.claim('scaffolder', 1)
            await kernel.runtime.execute(lease)
            text = _results(model)[-1]['content'][0]['text']
            assert 'could not be authorized' not in text, text
            reason = json.loads(text[text.index('{"error"'):text.rindex('}') + 1])['error']
            # the rule and the next step, in the host's words
            assert 'test_scaffold' in reason and 'execution_scope' in reason and 'create_task' in reason, reason
            assert 'client' in reason and 'approve' in reason, reason
            assert 'created without an execution_scope' in reason, reason
            # nothing ran: no sandbox journal row, no approval card for the refused call
            async with kernel.host.engine.connect() as conn:
                assert not (await conn.execute(select(journal).where(journal.c.run_id == lease.run_id))).first()
    run_async(scenario())
