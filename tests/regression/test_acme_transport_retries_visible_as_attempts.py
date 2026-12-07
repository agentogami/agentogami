"""Regression: the reference hidden transport retries (gateway-budget.md section 4 "Clients", section 6
"Regression tests"; design section 7.2 step 6 L600, I2).

The lesson: reference builds its providers and clients with the SDK's default retries
(reference-app@bc909070 backend/app/services/model_resolver.py L243 `OpenAIProvider(api_key=..., base_url=...)`
and L306 `AsyncOpenAI(api_key=..., base_url=...)`; both SDKs default to `DEFAULT_MAX_RETRIES = 2`), so a
503 is sent again inside the client, under the one model attempt the runner recorded
(backend/app/services/agent_runner.py L1755-1757, once per `node.stream`): the budget and the attempt
log see one request where the provider saw two.

Here every SDK client the gateway built, the main model's and each fallback's, has `max_retries=0`; and a
503 then a 200, on both wires, are two requests and two reservations, matched one to one by attempt ID
(the census): the retry is the gateway's, a new attempt admitted `retry`, never the client's.
"""

from __future__ import annotations

from typing import Any

import pytest
from gateway_harness import WIRES, BudgetDb, gateway, offline, run_deps
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.kernel.gateway import Wire
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import Error, Text


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_acme_transport_retries_visible_as_attempts(regression_db: BudgetDb, wire: Wire) -> None:
    async def built(units: SqlUnitOfWorkFactory) -> Any:
        return gateway(wire, [], units, fallbacks=["census-fallback", "census-second-fallback"])

    chain = offline(built).model.chain
    assert [model.model_name for model in chain] == ["census-model", "census-fallback", "census-second-fallback"]
    assert [model.client.max_retries for model in chain] == [0, 0, 0]

    run = regression_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [Error(503, "service unavailable"), Text("hello")], SqlUnitOfWorkFactory(engine))
        return gw, (await gw.agent.run("hi", deps=run_deps(run))).output

    gw, output = regression_db.run(go)
    assert output == "hello"
    reservations = regression_db.reservations(run)
    assert len(gw.transport.requests) == len(reservations) == 2
    assert gw.transport.check(row["attempt_id"] for row in reservations) == []
    purposes = {row["attempt_id"]: row["purpose"] for row in reservations}
    assert [purposes[request.attempt_ids[0]] for request in gw.transport.requests] == ["main", "retry"]
