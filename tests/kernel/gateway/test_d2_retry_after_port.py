"""Pass-4 "one retry layer" Retry-After cases ported to the kernel gateway (05.74; were `tests/test_pass4_fixes.py::TestOneRetryLayer`
on the legacy `AnthropicClient._classify` / `errors.with_retry`).

A provider's `Retry-After` on a 5xx is read (seconds or an HTTP date), the wait it asks for is capped, and the cap is the
kernel's (`gateway/errors.py:retry_after_of`, Hermes `agent/turn_recovery.py:compute_error_backoff`). Over both anthropic wires,
through the real SDK errors the census transport raises. The cases of that class the kernel already holds:
`test_retry_fallback.py::test_rate_limit_switches_to_fallback_at_once` (a 429's numeric Retry-After is the wait before a retry),
`::test_an_error_that_is_not_the_providers_is_not_typed` (an error the taxonomy does not know, or a malformed response, is not typed
and so never retried), `::test_provider_errors_are_typed` and `::test_fatal_never_retried_or_failed_over` (only the transient classes
retry), and `test_governed_model.py` / `test_provider_config.py` (both SDK clients are built with `max_retries=0`).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from typing import Any

import pytest
from gateway_harness import WIRES, gateway, offline
from pydantic_ai import ModelHTTPError
from pydantic_ai.messages import ModelRequest, UserPromptPart
from pydantic_ai.models import ModelRequestParameters

from agentogami.kernel.gateway import Transient, Wire, classify
from agentogami.kernel.gateway.errors import RETRY_AFTER_CAP_S
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import Error

MAIN = "census-model"


def _typed(wire: Wire, status: int, retry_after: str) -> Transient:
    async def go(units: SqlUnitOfWorkFactory) -> Any:
        gw = gateway(wire, [Error(status, "scripted failure", retry_after=retry_after)], units)
        with pytest.raises(ModelHTTPError) as caught:
            await gw.model.wrapped.request([ModelRequest(parts=[UserPromptPart("hi")])], None, ModelRequestParameters())
        return caught.value

    typed = classify(offline(go), MAIN)
    assert isinstance(typed, Transient)
    return typed


@pytest.mark.parametrize("wire", WIRES)
@pytest.mark.parametrize("status", [503, 529])
def test_retry_after_seconds_is_read_on_a_5xx(wire: Wire, status: int) -> None:
    assert _typed(wire, status, "7").retry_after == 7.0


@pytest.mark.parametrize("wire", WIRES)
def test_retry_after_http_date_is_read_on_a_5xx(wire: Wire) -> None:
    date = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=8), usegmt=True)
    retry_after = _typed(wire, 503, date).retry_after
    assert retry_after is not None and 5.0 <= retry_after <= 8.0


@pytest.mark.parametrize("wire", WIRES)
def test_retry_after_is_still_capped(wire: Wire) -> None:
    assert _typed(wire, 429, "100000").retry_after == RETRY_AFTER_CAP_S == 600.0
