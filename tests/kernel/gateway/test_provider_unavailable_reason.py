"""A
request whose provider failed for a while (`Transient`: a server error, an overload, a rate limit, a timeout, a cut connection) and
whose retries the gateway spent names the fixed reason `provider_unavailable`, so runtime records it on the run's `run.failed` and a
self-test can tell a provider's passing fault from the agent's or from a refusal that will repeat. Decided from the gateway's own
class, never from the response's text.

The live path: a stream that answered 200 and then carried the relay's error event (an in-band `api_error`, `ModelAPIError` on the
anthropic wire) three times. The gateway gives the cut's OWN error back when no retry is left (P42: the class a self-test's P25
rerun reads), so the reason has to travel on that error too. A refusal (`Fatal`) never names it.
"""

from __future__ import annotations

from typing import Any

import pytest
from gateway_harness import WIRES, BudgetDb, gateway, run_deps
from sqlalchemy.ext.asyncio import AsyncEngine
from test_provider_auth_refusal import _typed
from test_retry_fallback import IN_BAND_SHAPES, _error_event, _streamed_events

from agentogami.kernel.events.registry import PROVIDER_UNAVAILABLE, RUN_FAILURE_REASONS, SHOWN_FAILURE_REASONS
from agentogami.kernel.gateway import Fatal, Transient, Wire
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import Error, Text


@pytest.mark.parametrize("reply", [Error(503, "unavailable"), Error(500, "internal server error"), Error(502, "bad gateway"),
                                   Error(429, "rate limited")], ids=["503", "500", "502", "429"])
@pytest.mark.parametrize("wire", WIRES)
def test_a_passing_provider_fault_names_the_provider_unavailable_reason(wire: Wire, reply: Error) -> None:
    typed = _typed(wire, reply)
    assert type(typed) is Transient
    assert typed.run_failure_reason == PROVIDER_UNAVAILABLE == "provider_unavailable"
    assert PROVIDER_UNAVAILABLE in RUN_FAILURE_REASONS and PROVIDER_UNAVAILABLE not in SHOWN_FAILURE_REASONS


@pytest.mark.parametrize("reply", [Error(400, "scripted refusal", code="invalid_request_error"),
                                   Error(402, "billing_error: credit balance too low"),
                                   Error(400, "This request violates our usage policies.", code="invalid_request_error")],
                         ids=["400-bad-request", "402-billing", "400-policy"])
@pytest.mark.parametrize("wire", WIRES)
def test_a_refusal_that_will_repeat_never_names_it(wire: Wire, reply: Error) -> None:
    typed = _typed(wire, reply)
    assert type(typed) is Fatal and typed.run_failure_reason != PROVIDER_UNAVAILABLE


@pytest.mark.postgres
@pytest.mark.parametrize("shape", IN_BAND_SHAPES)
@pytest.mark.parametrize("wire", WIRES)
def test_a_stream_whose_provider_keeps_failing_ends_with_the_reason_on_the_error_the_run_fails_with(
    gateway_db: BudgetDb, wire: Wire, shape: str
) -> None:
    """Every attempt allows meets the relay's `api_error` event. Whichever error ends the request (the gateway's
    `Transient` at the stream's open, or the cut's own provider error after it opened), it carries the reason runtime copies."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_error_event(shape, "api_error", "The model provider is temporarily unavailable.")] * 3
                     + [Text("never sent")], SqlUnitOfWorkFactory(engine))
        with pytest.raises(Exception) as caught:
            await _streamed_events(gw, run_deps(run))
        return gw, caught.value

    gw, error = gateway_db.run(go)
    assert len(gw.transport.requests) == 3, "the gateway's own tries were spent first"
    assert getattr(error, "run_failure_reason", None) == PROVIDER_UNAVAILABLE, repr(error)
