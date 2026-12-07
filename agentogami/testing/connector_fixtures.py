"""Offline connector fixtures (04.08; spec 04 Connector kit; design 8.3/8.4).

This is a fixture over 00.6's external-effect journal, not durable dispatch or
approval certification. Registration remains owned by 03.14; no catalog, grants,
credentials or services are introduced here. Each check consumes a fresh fake.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from agentogami.contracts import Lookup, LookupAbsent, LookupFound, LookupIndeterminate
from agentogami.testing.fakes.connector import Effect, FakeConnector, LookupResult, Mode, ResponseLost


@dataclass(frozen=True)
class LostResponseFixture:
    connector: FakeConnector
    key: str
    payload: Any


@dataclass(frozen=True)
class LostResponseEvidence:
    mode: Mode
    status: Literal["succeeded", "unknown"]
    calls: tuple[str, ...]
    effects: int


async def lookup_by_ref(lookup: Callable[[str], Awaitable[object]], ref: str, *,
                        absent_is_final: bool = False) -> Lookup:
    """Adapt the fake's explicit answer to the kernel's three lookup contracts.

    reference baseline: reference-app@bc909070aa959375b356a85c6294c65e767029ee
    backend/app/integrations/acme_billing/client.py:
    AcmeBillingClient.get_customer_by_external_id (192-209). Adapt its explicit
    reference lookup; per design 8.3, an unclear shape is indeterminate. The
    destination contract must additionally prove absence is final. No HTTP status
    is inspected, and no exception/ref/receipt text is copied into a reason.
    """
    try:
        result = await lookup(ref)
        if isinstance(result, LookupResult):
            if result.status == "found" and isinstance(result.receipt, dict) and result.receipt.get("key") == ref:
                return LookupFound(receipt=result.receipt)
            if result.status == "absent" and result.receipt is None and absent_is_final is True:
                return LookupAbsent()
    except Exception:
        return LookupIndeterminate(reason="reference lookup failed")
    return LookupIndeterminate(reason="reference lookup did not prove the outcome")


# Ported from hermes-agent@0a374d167424cdc730ce9761368b62255b551e58
# tests/conformance/persistence/test_cell5_delivery_outbox_exactly_once.py:
# test_crash_between_send_and_record_never_double_delivers (with changes):
# journal acceptance before losing the reply; count effects at the destination.
# The in-process three modes use 00.6, not Hermes's marked at-least-once recovery.
async def check_lost_response_fixture(fixture: LostResponseFixture) -> LostResponseEvidence:
    connector, key, payload = fixture.connector, fixture.key, fixture.payload
    assert not connector.calls and not connector.effects, "lost-response fixture needs a fresh connector"
    connector.lose_next_responses()
    try:
        await connector.send(payload, key=key)
    except ResponseLost:
        pass
    else:
        raise AssertionError("fixture did not lose the response after applying the write")
    assert connector.effects == [Effect(seq=1, key=key, payload=payload)], "lost send must apply exactly once"

    status: Literal["succeeded", "unknown"] = "unknown"
    if connector.mode == "WRITE_IDEMPOTENT":
        # This fixture's keys have not expired. Dispatch owns real window checks.
        receipt = await connector.send(payload, key=key)
        assert receipt == {"effect": 1, "key": key}, "replay must return the original receipt"
        status = "succeeded"
    elif connector.mode == "WRITE_RECONCILABLE":
        result = await lookup_by_ref(connector.lookup_outcome, key, absent_is_final=True)
        assert isinstance(result, LookupFound) and result.receipt == {"effect": 1, "key": key}, (
            "lookup must prove the accepted write"
        )
        status = "succeeded"
    # Unsafe has neither proof nor dedupe: no lookup and no blind re-send.
    assert connector.effects == [Effect(seq=1, key=key, payload=payload)], "recovery duplicated the external effect"
    return LostResponseEvidence(connector.mode, status, tuple(call.kind for call in connector.calls),
                                connector.effect_count(key))
