"""A provider that refuses the account or the key is told apart from a service that
did not answer.

The two shapes met live: HTTP 401 `authentication_error` "Invalid API key." (the test stacks, 2026-11-20) and HTTP 403
`permission_error` "This account was suspended ..." (docs/use-cases/live/2026-11-19-suspension-forensics.md, section 1). Both are
typed `Fatal(auth)` by status (errors.py `_STATUS_HANDLERS`, Hermes's), never retried and never failed over (P8,
`test_retry_fallback.py::test_fatal_never_retried_or_failed_over`), and both carry the stable reason code `provider_auth` that the
run's `run.failed` event and Studio read (`GatewayError.run_failure_reason`). A server error, a billing wall and a bad request carry
none (a passing fault names `provider_unavailable`, which hosts never show): they keep today's words. The code is decided from the typed class and kind, never from the response's text, and the typed
error's text holds no part of the body (no key fragment, no provider message).
"""

from __future__ import annotations

from typing import Any

import pytest
from gateway_harness import WIRES, gateway, offline
from pydantic_ai import ModelHTTPError
from pydantic_ai.messages import ModelRequest, UserPromptPart
from pydantic_ai.models import ModelRequestParameters

from agentogami.kernel.events.registry import PROVIDER_AUTH
from agentogami.kernel.gateway import Fatal, Transient, Wire, classify
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import Error

MAIN = "census-model"
SUSPENDED = ("This account was suspended after repeated requests were blocked by the AI provider's safety system. "
             "Please contact support.")
KEY_SHAPED = "sk-" + "census-" + "A1b2C3d4E5f6"


def _typed(wire: Wire, reply: Error) -> Any:
    async def go(units: SqlUnitOfWorkFactory) -> Any:
        gw = gateway(wire, [reply], units)
        with pytest.raises(ModelHTTPError) as caught:
            await gw.model.wrapped.request([ModelRequest(parts=[UserPromptPart("hi")])], None, ModelRequestParameters())
        return caught.value

    return classify(offline(go), MAIN)


REFUSED = [
    pytest.param(Error(401, "Invalid API key.", code="authentication_error"), 401, id="401-invalid-key"),
    pytest.param(Error(403, SUSPENDED, code="permission_error"), 403, id="403-suspended"),
    pytest.param(Error(401, f"Invalid API key {KEY_SHAPED}.", code="authentication_error"), 401, id="401-key-echoed"),
]


@pytest.mark.parametrize(("reply", "status"), REFUSED)
@pytest.mark.parametrize("wire", WIRES)
def test_a_refused_account_or_key_is_typed_auth_with_the_provider_auth_reason(wire: Wire, reply: Error, status: int) -> None:
    typed = _typed(wire, reply)
    assert type(typed) is Fatal and (typed.kind, typed.status) == ("auth", status)
    assert typed.run_failure_reason == PROVIDER_AUTH == "provider_auth"
    text = str(typed)
    assert KEY_SHAPED not in text and "suspended" not in text.lower() and "invalid api key" not in text.lower()


NOT_ACCOUNT = [
    pytest.param(Error(503, "unavailable"), Transient, id="503"),
    pytest.param(Error(500, "internal server error"), Transient, id="500"),
    pytest.param(Error(402, "billing_error: credit balance too low"), Fatal, id="402-billing"),
    pytest.param(Error(400, "scripted refusal", code="invalid_request_error"), Fatal, id="400-bad-request"),
]


@pytest.mark.parametrize(("reply", "expected"), NOT_ACCOUNT)
@pytest.mark.parametrize("wire", WIRES)
def test_any_other_provider_error_carries_no_reason(wire: Wire, reply: Error, expected: type) -> None:
    """No account reason. a passing fault (`Transient`) names `provider_unavailable` instead, which hosts never show
    (`SHOWN_FAILURE_REASONS`), so Studio's words for it are unchanged (test_provider_unavailable_reason.py)."""
    from agentogami.kernel.events.registry import PROVIDER_UNAVAILABLE, SHOWN_FAILURE_REASONS
    typed = _typed(wire, reply)
    assert type(typed) is expected and typed.run_failure_reason != PROVIDER_AUTH
    assert typed.run_failure_reason == (PROVIDER_UNAVAILABLE if expected is Transient else None)
    assert typed.run_failure_reason not in SHOWN_FAILURE_REASONS


@pytest.mark.parametrize("wire", WIRES)
def test_the_own_key_egress_refusal_names_the_own_key_reason_so_the_owner_adds_the_key_again(wire: Wire) -> None:
    """A live agent on its owner's key whose key was removed: the platform's egress proxy answers 401 with the structured code
    `byok_key_unavailable` and sends nothing on. The run's reason is that code, not `provider_auth`; any other 401 stays
    `provider_auth`, and the code is matched whole (a message that only mentions it is not it)."""
    from agentogami.hosts.byok_egress import byok_egress_router  # noqa: F401 - the proxy that answers with this code
    from agentogami.kernel.events.registry import BYOK_KEY_UNAVAILABLE, SHOWN_FAILURE_REASONS
    typed = _typed(wire, Error(401, "No active BYOK credential configured. Check Models & Providers.", code="byok_key_unavailable"))
    assert type(typed) is Fatal and typed.kind == "auth" and typed.own_key_unavailable
    assert typed.run_failure_reason == BYOK_KEY_UNAVAILABLE and BYOK_KEY_UNAVAILABLE in SHOWN_FAILURE_REASONS
    for other in (Error(401, "Invalid API key.", code="authentication_error"),
                  Error(401, "byok_key_unavailable", code="authentication_error"),
                  Error(401, "Invalid gateway assertion.", code="unauthorized")):
        assert _typed(wire, other).run_failure_reason == PROVIDER_AUTH
    assert _typed(wire, Error(400, "bad", code="byok_key_unavailable")).run_failure_reason is None, "only an auth refusal"
