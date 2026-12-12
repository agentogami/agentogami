"""Rate limits of the public surfaces (work item 05.53; security review F2).

A visitor session costs nothing to mint and every message starts a paid run, so a script that forges the `Origin` header
(only a browser's is trustworthy) could drain the deployment's budget and starve every customer. Budgets are a ceiling,
not a limit. This is the limit: a sliding window per client address on `POST /widget/v1/session`,
`POST /widget/v1/messages` and `POST /v1/chat/completions`, answered 429 with `Retry-After`.

The address is the connection's own, unless the host runs behind the package's nginx (`AGENTOGAMI_TRUST_PROXY=1`, which the
Dockerfile `agentogami package` writes sets): nginx overwrites `X-Forwarded-For` with `$remote_addr`, so that header is
then one address the client cannot choose. Anywhere else the header is ignored, because any client can send it. An IPv6
address is limited as its /64, since one machine holds the whole block.

Limits are the operator's, in the delivery file's `limits:` block (`DeliveryLimits`), with defaults sized for a person
chatting: 10 sessions, 20 messages, 30 completions, 30 feedback ratings and 5 file uploads per address per minute.

Ported from hermes-agent@0a374d167 gateway/browser_control_artifacts.py:ArtifactRateLimiter (L298-L325: a sliding
window per key, `allow(key)` counts and refuses), with changes: the table of keys is bounded (a refusal for a new key once
`MAX_KEYS` live keys exist, so rotating keys cannot grow memory) and the key is a client address, not a principal.
"""

from __future__ import annotations

import ipaddress
import os
import threading
import time
from collections.abc import Callable
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["DeliveryLimits", "RateLimiter", "client_address", "trust_proxy"]

MAX_KEYS = 10_000
TRUST_PROXY_VAR = "AGENTOGAMI_TRUST_PROXY"


class DeliveryLimits(BaseModel):
    """The `limits:` block of the delivery file: requests per window and address (0 is not a limit: use a large number)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    window_s: Annotated[float, Field(ge=1, le=3600, allow_inf_nan=False)] = 60.0
    session: Annotated[int, Field(strict=True, ge=1, le=100_000)] = 10
    messages: Annotated[int, Field(strict=True, ge=1, le=100_000)] = 20
    completions: Annotated[int, Field(strict=True, ge=1, le=100_000)] = 30
    feedback: Annotated[int, Field(strict=True, ge=1, le=100_000)] = 30
    # A visitor's file uploads (hosts/widget_uploads.py), only when the widget takes files: each converts a document, so far fewer
    # than messages. NET-NEW (docs/REFERENCE-PARAMETERS.md "Visitor uploads"): 5 a minute is a person attaching a few files in a row.
    uploads: Annotated[int, Field(strict=True, ge=1, le=100_000)] = 5


# Ported from hermes-agent@0a374d167 gateway/browser_control_artifacts.py:ArtifactRateLimiter (L298-L325).
class RateLimiter:
    """Sliding-window per-key limiter."""

    def __init__(self, *, window_seconds: float = 60.0, max_requests: int = 30,
                 clock: Callable[[], float] | None = None, fail_open: bool = False) -> None:
        self._window_seconds = max(1.0, float(window_seconds))
        self._max_requests = max(1, int(max_requests))
        self.clock = clock if clock is not None else time.time
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}
        # round 2 (C): a limiter whose refusal of every new key would refuse every newcomer (a platform-wide door) may instead
        # let a new key through, uncounted, while the table is full; the caller's other caps still hold. Off by default: as before.
        self._fail_open = fail_open

    def allow(self, key: str) -> bool:
        """True when `key` is under the window cap (and counts the call); else False."""
        if not isinstance(key, str) or not key:
            return False
        now = self.clock()
        with self._lock:
            hits = [hit for hit in self._hits.get(key, []) if hit > now - self._window_seconds]
            if key not in self._hits and len(self._hits) >= MAX_KEYS:
                self._prune(now)
                if len(self._hits) >= MAX_KEYS:
                    return self._fail_open  # a table full of live keys refuses a new one (or, failing open, lets it pass uncounted)
            allowed = len(hits) < self._max_requests
            if allowed:
                hits.append(now)
            self._hits[key] = hits
            return allowed

    def _prune(self, now: float) -> None:
        for key in [key for key, hits in self._hits.items() if not any(hit > now - self._window_seconds for hit in hits)]:
            del self._hits[key]

    def retry_after(self, key: str) -> int:
        """Whole seconds until `key` has room again (at least 1)."""
        now = self.clock()
        with self._lock:
            live = [hit for hit in self._hits.get(key, []) if hit > now - self._window_seconds]
        return max(1, int(live[0] + self._window_seconds - now) + 1) if live else 1

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)

    @property
    def limit(self) -> int:
        return self._max_requests

    def remaining(self, key: str) -> int:
        """How many more calls `key` may make in the window now (the gateway's `X-RateLimit-Remaining`)."""
        now = self.clock()
        with self._lock:
            live = [hit for hit in self._hits.get(key, []) if hit > now - self._window_seconds]
        return max(0, self._max_requests - len(live))

    def blocked(self, key: str) -> bool:
        """Whether `key` has no room now, without counting a call (the failed-authentication limit is checked before the
        database is read, and a call is counted only when it fails)."""
        return self.remaining(key) == 0


def trust_proxy(environ: Any = None) -> bool:
    return (os.environ if environ is None else environ).get(TRUST_PROXY_VAR) == "1"


def client_address(request: Any, *, trusted_proxy: bool) -> str:
    """The key a request is limited under (the module docstring): the connection's address, or behind the package's
    proxy the single address it wrote into `X-Forwarded-For`; an IPv6 address as its /64. Never empty."""
    raw = request.client.host if request.client else ""
    if trusted_proxy:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            raw = forwarded.split(",")[-1].strip()  # the right-most entry is the one the nearest proxy appended
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return raw or "unknown"
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped  # `::ffff:a.b.c.d` is the IPv4 peer a dual-stack socket reports: limit it as that address
    if address.version == 6:
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


class DeliveryLimiter:
    """The three limits of one host, over `RateLimiter`s; `check` raises nothing, it answers (allowed, retry_after)."""

    def __init__(self, limits: DeliveryLimits, *, trusted_proxy: bool, clock: Callable[[], float] | None = None,
                 gateway: Any = None) -> None:
        self.limits = limits
        self.trusted_proxy = trusted_proxy
        # The agent's `DeveloperGateway`. A request it verifies came through the platform's proxy, whose one address says
        # nothing about the caller: it is limited under its key (`gw:<key_id>`), never under that address.
        self.gateway = gateway
        caps = {"session": limits.session, "messages": limits.messages, "completions": limits.completions,
                "feedback": limits.feedback, "uploads": limits.uploads}
        self._by_kind = {kind: RateLimiter(window_seconds=limits.window_s, max_requests=cap, clock=clock)
                         for kind, cap in caps.items()}

    def set_clock(self, clock: Callable[[], float]) -> None:
        for limiter in self._by_kind.values():
            limiter.clock = clock

    def check(self, request: Any, kind: Literal["session", "messages", "completions", "feedback", "uploads"]) -> tuple[bool, int]:
        key = self.gateway.limiter_key(request) if self.gateway is not None else None
        if key is None:
            key = client_address(request, trusted_proxy=self.trusted_proxy)
        limiter = self._by_kind[kind]
        if limiter.allow(key):
            return True, 0
        return False, limiter.retry_after(key)
