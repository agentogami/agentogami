"""The fake connector: a write destination with a declared lost-response mode.

Work item 00.6 (spec 00 §4, the `agentogami/testing/fakes/` row; T00.3). It serves design §8.3
(effect classes), §8.4 (F2 and F3: a crash before the send, a lost response), §8.5 (the scanner's
reconciliation), §12.5 (every write tool's lost-response fixture) and §13.3 B3. Spec 03 wraps it:
03.14's `lost_response` fixture and B1-B5 run on it before any real connector (spec 03 §4.4).

The modes take the names of the design's write classes (§8.3; spec 01 §4.1 `EffectClass`). The
fake provides exactly what its class promises and nothing more, so a caller that takes the wrong
recovery path shows up as an error or a duplicate effect:

- `WRITE_IDEMPOTENT`: dedupes a send by our key inside its retention window, and has no lookup.
  After a lost response, the caller re-sends with the same key, only inside that window.
  `expire_keys()` ends the window: a re-send then acts again, so after it the caller can only
  record `unknown` (§8.3; `idempotency_window_s`). A known key with a different payload is
  refused (`IdempotencyKeyReused`), as idempotent APIs refuse it.
- `WRITE_RECONCILABLE`: `lookup_outcome(key)` answers found, absent or indeterminate (which means
  `unknown`), and there is no dedupe. After a lost response, the caller looks up. Its record has
  no window: a destination that cannot read it answers indeterminate (`lookup_indeterminate`).
- `WRITE_UNSAFE`: neither; a re-send duplicates and a lookup is refused. After a lost response,
  the caller can only record `unknown`.

`effects` is the destination's own log and the ground truth: "exactly one execution" is counted
there, never on our records (spec 03 §6). Each effect keeps a deep copy of its payload. `calls`
records every invocation, sends and lookups, so a test can count them (B3: each re-send and each
lookup is its own attempt). Matching each one to its attempt record is the census recorder's
job at the guard (02.70), not this fake's.

This is a test double, not a kernel contract: the kernel's `ToolSpec`, `Lookup` and `ToolOutcome`
types are spec 01's (01.03, 01.05). The effect log lives in this process; a test that kills a
worker process (00.8, B4) needs it on disk instead.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Literal

Mode = Literal["WRITE_IDEMPOTENT", "WRITE_RECONCILABLE", "WRITE_UNSAFE"]
"""The write classes of design §8.3 that a destination can declare."""

_MODES: tuple[Mode, ...] = ("WRITE_IDEMPOTENT", "WRITE_RECONCILABLE", "WRITE_UNSAFE")


class ResponseLost(TimeoutError):
    """The effect happened, but its response never reached the caller (design §8.4 F3).

    It is the builtin `TimeoutError`. On Python 3.10 `asyncio.TimeoutError` is a different class,
    and a real connector may raise anything, so dispatch must treat any exception from a send as
    `uncertain`, never only timeouts (03.11).
    """


class LookupNotSupported(RuntimeError):
    """Only a `WRITE_RECONCILABLE` destination answers lookups (design §8.3)."""


class IdempotencyKeyReused(ValueError):
    """A `WRITE_IDEMPOTENT` destination got a known key with a different payload, and refused it."""


@dataclass(frozen=True)
class Effect:
    """One effect that happened at the destination."""

    seq: int
    """1-based order of the effect at the destination."""
    key: str | None
    payload: Any


@dataclass(frozen=True)
class LookupResult:
    """The answer to `lookup_outcome(key)` (design §8.3, `WRITE_RECONCILABLE`)."""

    status: Literal["found", "absent", "indeterminate"]
    receipt: dict[str, Any] | None = None
    """The first effect's receipt when `found`; otherwise None."""


@dataclass(frozen=True)
class ConnectorCall:
    """One invocation of the destination, recorded before it acts."""

    kind: Literal["send", "lookup"]
    key: str | None
    payload: Any = None


class FakeConnector:
    """An in-process write destination in one of the three write classes (module docstring)."""

    def __init__(self, mode: Mode) -> None:
        if mode not in _MODES:
            raise ValueError(f"mode must be one of {_MODES}, not {mode!r}")
        self.mode: Mode = mode
        self.effects: list[Effect] = []
        self.calls: list[ConnectorCall] = []
        self.lookup_indeterminate = False
        """Set True to make the destination's status unreadable: every lookup is indeterminate."""
        self._lose = 0
        self._receipts: dict[str, dict[str, Any]] = {}

    def lose_next_responses(self, n: int = 1) -> None:
        """Lose the response of the next `n` sends: each acts, then raises `ResponseLost`."""
        self._lose += n

    # Ported from hermes-agent@0a374d167
    # tests/conformance/persistence/test_cell5_delivery_outbox_exactly_once.py:JournalAdapter
    # (with changes): `send` journals the effect before it returns, and with HANG_AFTER_SEND the
    # caller never hears back. Here the journal is `effects`, and the lost response is an error
    # raised after the effect, in-process instead of a SIGKILL; the modes are new (design §8.3).
    async def send(self, payload: Any, *, key: str | None = None) -> dict[str, Any]:
        """Apply one write and return its receipt `{"effect": seq, "key": key}`.

        `key` is our idempotency key or reference; the idempotent and reconcilable modes need it.
        An idempotent re-send of a known key returns the original receipt and adds no effect; with
        a different payload it raises `IdempotencyKeyReused` instead.
        """
        payload = copy.deepcopy(payload)
        self.calls.append(ConnectorCall(kind="send", key=key, payload=payload))
        if key is None and self.mode != "WRITE_UNSAFE":
            raise ValueError(f"a {self.mode} destination needs our key on every send")
        if self.mode == "WRITE_IDEMPOTENT" and key in self._receipts:
            receipt = self._receipts[key]
            # Ported from hermes-agent@0a374d167
            # gateway/platforms/api_server_runs.py:_replay_or_conflict (with changes): a key
            # already used with another payload is a conflict (409 there), not a replay.
            if payload != self.effects[receipt["effect"] - 1].payload:
                raise IdempotencyKeyReused(
                    f"idempotency key {key!r} was already used with a different payload"
                )
        else:
            effect = Effect(seq=len(self.effects) + 1, key=key, payload=payload)
            self.effects.append(effect)
            receipt = {"effect": effect.seq, "key": key}
            if key is not None:
                self._receipts.setdefault(key, receipt)
        if self._lose:
            self._lose -= 1
            raise ResponseLost(f"the response to {self.mode} send {key!r} was lost after it acted")
        return dict(receipt)

    async def lookup_outcome(self, key: str) -> LookupResult:
        """Answer whether a write with our reference `key` took effect (`WRITE_RECONCILABLE`)."""
        self.calls.append(ConnectorCall(kind="lookup", key=key))
        if self.mode != "WRITE_RECONCILABLE":
            raise LookupNotSupported(f"a {self.mode} destination has no lookup")
        if self.lookup_indeterminate:
            return LookupResult(status="indeterminate")
        if key in self._receipts:
            return LookupResult(status="found", receipt=dict(self._receipts[key]))
        return LookupResult(status="absent")

    def expire_keys(self) -> None:
        """End the retention window (`WRITE_IDEMPOTENT`): forget every key, so a re-send acts again.

        Clock-free: a test calls it where the window would have passed.
        """
        if self.mode != "WRITE_IDEMPOTENT":
            raise RuntimeError(f"a {self.mode} destination has no retention window to expire")
        self._receipts.clear()

    # Ported from hermes-agent@0a374d167
    # tests/conformance/persistence/test_cell5_delivery_outbox_exactly_once.py:Cell.copies
    # (with changes): copies per obligation id become effects per key.
    def effect_count(self, key: str | None = None) -> int:
        """How many effects happened: all of them, or those carrying `key`."""
        if key is None:
            return len(self.effects)
        return sum(1 for effect in self.effects if effect.key == key)
