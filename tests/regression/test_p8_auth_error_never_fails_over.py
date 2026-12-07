"""Regression P8 (gateway-budget.md section 6 "Regression tests", section 9 "Fallback"): an auth
error never fails over.

The lesson: Hermes moves to its fallback model on a billing error at once and on an auth error once its
own credential refresh fails (hermes-agent@0a374d167 `agent/turn_recovery.py` L1884-1921, "rate-limit/
billing switch immediately", and L1923-1936, "A 401/403 surviving credential refresh means a broken
credential or endpoint: escalate to the fallback chain once"). Spec section 9 rejects that: a key the
provider refuses is the deployment's to fix,
and sending the same conversation to another provider under another key would hide it, and could reach
a provider the tenant did not choose for that request. A `Fatal` is raised at once, unchanged.

Here a 401 from the main model, with a fallback configured, on both wires and both paths (a request
and a stream): one request, to the main model; a typed `Fatal(auth)` with its status; no wait; one
reservation, held (no recorded unbilled source).
"""

from __future__ import annotations

from typing import Any

import pytest
from gateway_harness import BOUND, WIRES, BudgetDb, gateway, run_deps
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.kernel.gateway import Fatal, Wire
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import Error, Text


@pytest.mark.postgres
@pytest.mark.parametrize("stream", [False, True], ids=["request", "stream"])
@pytest.mark.parametrize("wire", WIRES)
def test_p8_auth_error_never_fails_over(regression_db: BudgetDb, wire: Wire, stream: bool) -> None:
    run = regression_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [Error(401, "authentication_error: invalid x-api-key"), Text("from the fallback")],
                     SqlUnitOfWorkFactory(engine), fallbacks=["census-fallback"])
        with pytest.raises(Fatal) as caught:
            if stream:
                async with gw.agent.run_stream_events("hi", deps=run_deps(run)) as events:
                    async for _event in events:
                        pass
            else:
                await gw.agent.run("hi", deps=run_deps(run))
        return gw, caught.value

    gw, error = regression_db.run(go)
    assert (error.kind, error.status, error.model_name) == ("auth", 401, "census-model")
    assert [request.model for request in gw.transport.requests] == ["census-model"]
    assert gw.waits == []
    [attempt] = regression_db.reservations(run)
    assert gw.transport.check([attempt["attempt_id"]]) == []
    assert (attempt["purpose"], attempt["model"], attempt["status"], attempt["held"]) == (
        "main", "census-model", "held", BOUND.amount,
    )
