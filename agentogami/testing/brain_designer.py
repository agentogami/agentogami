"""03.26: drive the real model, approval route and caller-owned destination.

Reuse tests/clients/brain/test_asgi_brain.py:_serving/_start/_execute.
Only the model transport and secret values are fake; no action, binding,
approval, operation or tool result is manufactured here. Keep WorkspaceStore
and AgentHost outside this context so tests can inject faults and reopen them.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import httpx
from sqlalchemy import text

from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.wiring import open_kernel


def headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@dataclass
class DesignerSession:
    api: httpx.AsyncClient
    kernel: Any
    host: Any
    destination: Any
    model: Any

    async def start(self, session_id: str, *, token: str, request_key: str,
                    prompt: str = "Build the proposal") -> str:
        response = await self.api.post(f"/api/sessions/{session_id}/runs", headers=headers(token),
                                      json={"input": prompt, "request_key": request_key})
        assert response.status_code == 202, response.text
        return response.json()["run_id"]

    async def execute(self, run_id: str) -> None:
        leases = await self.kernel.runtime.claim(f"designer-{uuid4().hex}", 1)
        assert len(leases) == 1 and leases[0].run_id == run_id, leases
        await self.kernel.runtime.execute(leases[0])

    async def approvals(self, run_id: str, *, token: str) -> list[dict]:
        response = await self.api.get("/api/approvals?status=pending", headers=headers(token))
        assert response.status_code == 200, response.text
        return [item for item in response.json() if item["run_id"] == run_id]

    async def decide(self, approval: dict, *, token: str, decision: str = "approve") -> httpx.Response:
        # Leave refusal/status assertions to each independent attack scenario.
        return await self.api.post(f"/api/approvals/{approval['approval_id']}", headers=headers(token),
                                   json={"decision": decision, "revision": approval["revision"]})

    async def result(self, run_id: str, *, token: str) -> dict:
        response = await self.api.get(f"/api/runs/{run_id}", headers=headers(token))
        assert response.status_code == 200, response.text
        return response.json()

    async def rows(self, query: str, **params: Any) -> list[dict]:
        async with self.host.engine.connect() as connection:
            found = await connection.execute(text(query), params)
            return [dict(row) for row in found.mappings()]


@asynccontextmanager
async def serving_designer(settings, client, model, *, destination, secrets, clock=None, products=None):
    """Caller supplies migrated isolated schema/settings, client and offline transport.

    A build-only smoke can use testing.brain_build.fixture_client() and
    EnvSecretResolver(testing.reference.act.ACT_SECRETS). The actual designer
    journey supplies its generated brain client and authenticated host services.
    Model example: CensusTransport('anthropic', [ToolCall('brain.build_agent',
    {'workspace_id': wid, 'spec_hash': digest}), Text('built')]). A proposal
    journey puts ToolCall('propose_spec', {'spec': json.dumps(draft)}) first.
    Start, execute to waiting_approval, inspect approvals, decide with the real
    human token, and execute again. Raw API/kernel/rows remain available.
    """
    from agentogami.hosts.task_sandbox import configured_task_sandbox
    sandbox = configured_task_sandbox() if client.spec.profile.value == 'operator' else None
    async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
        async with open_kernel(host, client, http_client=http, clock=clock, client_deps=destination,
                _task_sandbox=sandbox, products=products) as kernel:
            app = create_app(kernel, await authenticator_for(kernel), products=products)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://designer.test") as api:
                yield DesignerSession(api, kernel, host, destination, model)
