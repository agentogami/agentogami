"""Ratchet (BF.2's T-BF2b finding, root 2026-10-24; brain-first-studio Appendix A ): a quality write from a run that has
no workspace is refused BEFORE dispatch admits it.

The quality capability checks the run's workspace only inside its tool body (`_BoundQuality.check`: `verified_workspace`), so
from a run without one `propose_cases` admitted an operation, the body raised `GuardViolation`, and the run was left
`needs_reconciliation`. Home runs are now narrowed to an allow-list, but any other run without a workspace (a session
that is not `brain:`/`agent:`/`session_`) still reached it. Now the admission refuses it in its own unit: no operation row, the
model reads the refusal, and the run ends normally.

Real Postgres, the packaged brain client, a scripted model (no live call).
"""
from __future__ import annotations

import json

import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_home_tools import _example, results
from test_home_conversation import drive, home_api, person
from sqlalchemy import func, select

from agentogami.kernel.state import tables
from agentogami.testing.census.models import Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres

SCOPES = ('workspace.propose', 'workspace.evaluate')


@pytest.mark.parametrize('tool', ['propose_cases', 'eval_run'])
def test_a_quality_write_from_a_run_without_a_workspace_is_refused_before_admission(brain_api_db, brain_client, tmp_path,
                                                                                    tool, monkeypatch):
    """Attack: a run with no workspace names the person's own agent in the body. The call is refused by name, no operation
    (and so no reconciliation) exists, and the run completes.

    Review fix 4 (ratchet): the admission-time check reads only the run's own admission payload; the session-wide
    `verified_workspace` walk is the body's, never done inside the admission unit under the run row's lock."""
    from agentogami.hosts import quality

    async def no_walk(*_args, **_kwargs):
        raise AssertionError('the admission check walked the session (verified_workspace)')
    monkeypatch.setattr(quality, 'verified_workspace', no_walk)

    async def scenario():
        holder = {}

        async def call(sent):
            return ToolCall(tool, holder['args'])
        async with home_api(brain_api_db, brain_client, tmp_path, [call, Text('Nothing changed.')], scopes=SCOPES) as (
                api, kernel, products, model, s):
            alice = person(s.client_id)
            wid = products.create(alice)   # an owned agent: the body names it, the run is not bound to it
            spec = {item.name: item for item in kernel.root_scope.tools}[tool]
            schema = spec.input_model.model_json_schema()
            holder['args'] = {**_example(schema, schema.get('$defs', {})), 'workspace_id': wid}
            started = await api.post('/api/sessions/plain-chat/runs', headers=_headers(),
                                     json={'input': f'use {tool}', 'request_key': f'no-ws-{tool}'})
            assert started.status_code == 202, started.text
            run_id = started.json()['run_id']
            await drive(kernel)
            [(called, text, error)] = results(model)[-1:]
            assert called == tool
            assert 'no workspace' in text, (text, error)
            ops, runs = tables.operations, tables.runs
            async with kernel.host.engine.connect() as conn:
                count = (await conn.execute(select(func.count()).select_from(ops).where(ops.c.run_id == run_id))).scalar_one()
                status = (await conn.execute(select(runs.c.status).where(runs.c.run_id == run_id))).scalar_one()
            assert count == 0, 'refused before admission: no operation row to reconcile'
            assert status == 'completed', status
    run_async(scenario())
