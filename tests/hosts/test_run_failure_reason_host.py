"""The host gives Studio the reason a run failed when the provider refused the account or the key.

Studio's words for a failed turn come from the run's `run.failed` event while the page follows the run, and from the run's
result (`workspace_run_result`, the brain's and the agent's `GET .../runs/{run_id}`) when the page is opened after the run
ended. Both carry `provider_auth` for an HTTP 401 or 403 account refusal; the result's `failure_reason` is absent for any other
run, failed or not, so every other answer is what it was. The provider is the census (no live call); its one request per run is
counted: an account refusal is not retried.
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

import pytest
from delivery_harness import delivery_client, serving_delivery
from sqlalchemy import text
from test_api import ALICE, api_db, fetch, on_the_host  # noqa: F401
from test_delivery_openai import chat, user
from wiring_harness import new_id, settings_for

from agentogami.contracts import Principal
from agentogami.hosts.work_result import workspace_run_result
from agentogami.testing.census.models import Error, Text
from agentogami.testing.db import PgSchema

postgres = pytest.mark.postgres
SUSPENDED = ("This account was suspended after repeated requests were blocked by the AI provider's safety system. "
             "Please contact support.")


@contextlib.asynccontextmanager
async def working(kernel):
    """A worker that outlives a run's failure (`execute` records `run.failed` and re-raises, as production logs and goes on)."""

    async def loop() -> None:
        while True:
            for lease in await kernel.runtime.claim(new_id("worker"), 1):
                with contextlib.suppress(Exception):
                    await kernel.runtime.execute(lease)
            await asyncio.sleep(0.02)

    task = asyncio.create_task(loop())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@postgres
@pytest.mark.parametrize(("reply", "reason"), [
    pytest.param(Error(401, "Invalid API key.", code="authentication_error"), "provider_auth", id="401"),
    pytest.param(Error(403, SUSPENDED, code="permission_error"), "provider_auth", id="403"),
    pytest.param(Error(400, "scripted refusal", code="invalid_request_error"), None, id="400-bad-request"),
    pytest.param(Text("Ready."), None, id="completed"),
])
def test_the_run_result_names_an_account_refusal_and_nothing_else(api_db: PgSchema, tmp_path: Path, reply, reason) -> None:
    root = delivery_client(tmp_path, widget=False)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict:
        async with serving_delivery(settings, root, replies=[reply]) as api:
            async with working(api.kernel):
                await api.client.post("/v1/chat/completions", headers=ALICE, json=chat(user("What is the status?")))
            [row] = await fetch(api.host, "SELECT run_id, status FROM runs WHERE client_id = :c", c=api.kernel.host.settings.client_id)
            async with api.host.engine.connect() as connection:
                owner = Principal.model_validate((await connection.execute(
                    text("SELECT principal FROM runs WHERE run_id = :r"), {"r": row["run_id"]})).scalar_one())
            failed = await fetch(api.host, "SELECT payload FROM outbox_events WHERE type = 'run.failed' AND run_id = :r",
                                 r=row["run_id"])
            result = await workspace_run_result(api.kernel, owner, "ws_000000000000", row["run_id"])
            return {"row": row, "failed": failed, "result": result, "requests": len(api.transport.requests)}

    seen = on_the_host(root, scenario())
    assert seen["requests"] == 1, "one request per run: an account refusal is never retried"
    if reason is None:
        assert "failure_reason" not in seen["result"], seen["result"]
        assert all("reason" not in item["payload"] for item in seen["failed"])
    else:
        assert seen["row"]["status"] == "failed"
        assert seen["result"]["failure_reason"] == reason
        assert [item["payload"]["reason"] for item in seen["failed"]] == [reason]
        assert "suspended" not in str(seen).lower() and "invalid api key" not in str(seen).lower()
