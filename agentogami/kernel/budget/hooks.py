"""The two private host seams of the brake that billing uses (spec docs/refactor/specs/billing-credits-affiliates.md B4;
design section 8.1 and section 9.2). The kernel never imports billingkit or `hosts`: the platform host builds the objects below and
sets them on its one `Budget` (`hosts/billing.py`), and the kernel only calls them.

- `SettledAttempt` and `Budget._settlement_observer`: when `Budget.settle` settles an attempt for good (a real cost, once), the
  observer is called AFTER the unit's commit, never inside it and never for a rolled-back settlement. An error it raises is logged by
  the unit of work and the commit stands, so the attempt stays settled and is found again by the host's sweep. It sees what the
  settlement itself recorded (the reservation's tenant, model, purpose, cost, and the token buckets of a model call), nothing more.
- `Budget._usage_observer`: the same, after the commit, for EVERY settlement with a known usage, a zero-cost one included (an
  attempt on the tenant's own key or on a local server costs the platform nothing but is still usage). It counts usage only and
  never charges; the host's daily usage rollups (`hosts/usage_ledger.UsageRollups`) are its one user. `role` says which model role
  the attempt served (`main`, `embedding`, `rerank`, ...).
- `StartRefused` and `Budget._start_gate`: before a NEW run is admitted (`Runtime._start_with_origin`), the gate may refuse it with a
  fixed code and sentence. A run already admitted finishes (design 9.2: the brake never cancels work in flight); the gate is not asked
  for a child run, a resume or a recovery.

All three are `None` unless the host sets them, so a deployment without billing runs exactly as before (the first test of
`tests/hosts/test_billing.py` proves it). Same pattern as `Budget._admission_guard` (04.46): a private, trusted-host barrier.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

from agentogami.contracts import Principal

__all__ = ["START_REFUSED_BACKOFF_S", "SettledAttempt", "SettlementObserver", "StartGate", "StartRefused"]

# NET-NEW (docs/REFERENCE-PARAMETERS.md "start refusal back-off"): how long a host scanner leaves a task or schedule alone after the start gate
# refused its run (out of credits). The pending claim is kept; a top-up is found within this long, and a gate that says no is asked once
# a minute per task, not on every 5-second pass. Here (not in a host module) so both scanners share it without importing each other.
START_REFUSED_BACKOFF_S = 60.0


@dataclass(frozen=True)
class SettledAttempt:
    """One attempt the brake just settled, as the reservation recorded it. `actual` is in integer micro-units of `currency`;
    `usage` holds the token buckets (`input_tokens` as the SDK counts it, cache reads and writes included) of a model call, or the
    input and output of an embedding, and is `None` for a priced tool or when the settlement recorded none."""

    attempt_id: str
    client_id: str
    tenant_id: str
    run_id: str
    purpose: str
    model: str | None
    currency: str
    actual: int
    usage: Mapping[str, int] | None
    role: str | None = None


class StartRefused(Exception):
    """A new run the host's gate refuses. `code` and `message` are the whole answer (a fixed sentence, never a value from the
    caller); the API turns it into HTTP `status` with `{"detail": {"code", "message", ...extra}}`."""

    status = 402

    def __init__(self, code: str, message: str, **extra: str) -> None:
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra

    def body(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message, **self.extra}


SettlementObserver = Callable[[SettledAttempt], Awaitable[None]]
StartGate = Callable[[Principal, str], Awaitable[None]]
