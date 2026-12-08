"""A provider's safety or policy block is typed `Fatal(policy)` and names the fixed reason `provider_policy`,
from the typed kind only, never from the response's text, so runtime records it on `run.failed` and the next turn never sends
the blocked words again (`runtime/failed_turns.py`). Each wording is one the gateway's table types as a policy block
(errors.py `_CONTENT_POLICY_BLOCKED_PATTERNS`, `_ACCOUNT_POLICY_BLOCK_PATTERNS`), on both wires."""

from __future__ import annotations

import pytest
from gateway_harness import WIRES
from test_provider_auth_refusal import _typed

from agentogami.kernel.events.registry import PROVIDER_POLICY, SHOWN_FAILURE_REASONS
from agentogami.kernel.gateway import Fatal, Wire
from agentogami.testing.census import Error

BLOCKED = [
    pytest.param(Error(400, "Your request was flagged by our safety system as potentially violating our usage policy.",
                       code="invalid_request_error"), id="400-flagged"),
    pytest.param(Error(400, "This request violates our usage policies.", code="invalid_request_error"), id="400-usage-policies"),
    pytest.param(Error(403, "Your account was blocked for a previous policy violation."), id="403-account-policy-block"),
]


@pytest.mark.parametrize("reply", BLOCKED)
@pytest.mark.parametrize("wire", WIRES)
def test_a_safety_or_policy_block_names_the_provider_policy_reason(wire: Wire, reply: Error) -> None:
    typed = _typed(wire, reply)
    assert type(typed) is Fatal and typed.kind == "policy"
    assert typed.run_failure_reason == PROVIDER_POLICY == "provider_policy"
    assert PROVIDER_POLICY not in SHOWN_FAILURE_REASONS   # the kernel's own code: hosts show only 's
    assert "flagged" not in str(typed).lower() and "violat" not in str(typed).lower()
