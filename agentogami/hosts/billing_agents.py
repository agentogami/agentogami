"""Live agents spend their owner's credits (spec docs/refactor/specs/billing-credits-affiliates.md B5, with B3's accounts and B4's
prices; for the gateway secret and the go-live registry; internal agents; async; design section 8.1: this module is
the one writer of `billing_agent_cursors`, migration 0047).

A live agent's model spend is recorded in its own container's database. Two things here:

**The pull (`AgentUsage`).** At the host's start and every `PULL_EVERY_S`, for each live customer agent of the go-live registry
(the deployer's state files: serving, `audience: customer`, an `upstream` on the ingress network and the platform's CURRENT gateway
secret; an internal agent is the operator's and is never pulled or charged), the platform reads the agent's usage report
(`GET <upstream>/api/internal/usage?after=<cursor>&limit=500`, `hosts/usage_report.py`) with the agent's gateway secret, and charges
each attempt to the OWNER's account (`acct:<tenant of the workspace's owner>`) with `Billing.consume_attempt`: the same prices as a
person's own runs (`Billing.credits_for`: Claude list rates over the token buckets, anything else its cost x markup), key
`agent:<workspace_id>:<attempt_id>`. The cursor is stored per agent and moved only AFTER every charge of its page committed: a crash
between the charges and the cursor reads the page again next time and the keys make each charge a no-op (I7: an uncertain write is
replayed only through its key). A comped owner (B3) is not charged; the cursor still moves. An agent that does not answer, answers
something else than a report, or whose charge fails is logged and tried again at the next tick; it never holds up another agent
(`PULL_CONCURRENCY` at once, `PULL_TIMEOUT_S` per request, `PULL_AGENT_S` and `MAX_PAGES` per agent per tick).

**The pause (`OwnerPause`).** The public proxy (`hosts/agent_gateway.py`) asks, for a run-starting call only, whether the agent's
owner is out of credits: `available <= 0` and not comped, read at most once per `PAUSE_CACHE_S` per owner. It lifts on its own once
the balance is positive again (a top-up, an upgrade, the monthly reset) and the cache entry has expired. A second reason, same
sentence and cache (review round 1, finding 9; manager decision): an owner whose plan has no live agents at all
(`feature_value("live_agents") == 0`: Free, after a cancel or a downgrade) has every agent paused with code `plan_required`; a
partial downgrade (Max to Pro) keeps serving, and Start is refused beyond the limit. Comped owners are exempt from both.

Billing off (no `AGENTOGAMI_BILLING_CONFIG`): `Billing` does not exist, neither of these is built, and nothing changes.

Benchmark: none — no reference bills hosted agents; the platform-to-agent secret is 's (`developer_keys.GatewayConfig`).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import httpx
from sqlalchemy import text

from agentogami.contracts import Scope
from agentogami.hosts.billing import SWEEP_WINDOW, Billing, account_of
from agentogami.hosts.developer_gateway import GATEWAY_HEADER
from agentogami.hosts.golive_spool import STATE, UPSTREAM
from agentogami.hosts.usage_report import MAX_LIMIT, ROUTE
from agentogami.hosts.workspace_owner import owner_lookup, workspace_owner  # who owns an agent (re-exported here)
from agentogami.kernel.budget.hooks import SettledAttempt

__all__ = ["AGENT_PAUSED", "AgentUsage", "OwnerPause", "PAUSE_CACHE_S", "PLAN_REQUIRED", "PULL_EVERY_S", "agent_key", "live_customer_agents", "owner_lookup",
           "workspace_owner"]

logger = logging.getLogger(__name__)

AGENT_PAUSED = "agent_paused"     # B5: the owner is out of credits
PLAN_REQUIRED = "plan_required"   # review round 1, finding 9: the owner's plan has no live agents
PULL_EVERY_S = 60.0        # the spec's (B5: every 60 s, and at start)
PAUSE_CACHE_S = 30.0       # the spec's bound (B5: "a short cache of at most 30 s")
PULL_CONCURRENCY = 4       # NET-NEW: agents pulled at once; a page is one indexed read on the agent, so a few at a time keep a tick short
PULL_TIMEOUT_S = 10.0      # NET-NEW: a container on the same host answers at once; an agent that does not is tried again next tick
PULL_AGENT_S = 30.0        # NET-NEW: one agent's whole pull per tick; a timeout is per read, so an agent dripping bytes is cut here (half a tick)
MAX_PAGES = 20             # NET-NEW: 20 x 500 attempts per agent per tick; a backlog beyond that is read on the next ticks
_ATTEMPT = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_TOKEN_KEYS = ("input", "output", "cache_read", "cache_write")
_USAGE_KEYS = {"input": "input_tokens", "output": "output_tokens", "cache_read": "cache_read_tokens", "cache_write": "cache_write_tokens"}

# Constant SQL (the single-writer scan reads f-strings as opaque writes). This module is the table's one writer.
_READ_CURSOR = text("SELECT cursor FROM billing_agent_cursors WHERE workspace_id = :w")
_SAVE_CURSOR = text(
    "INSERT INTO billing_agent_cursors (workspace_id, cursor, updated_at) VALUES (:w, :c, :u) "
    "ON CONFLICT (workspace_id) DO UPDATE SET cursor = EXCLUDED.cursor, updated_at = EXCLUDED.updated_at")


def agent_key(workspace_id: str, attempt_id: str) -> str:
    """The idempotency key of one live agent's attempt (B5)."""
    return f"agent:{workspace_id}:{attempt_id}"


# ---- who owns an agent, which agents are live ---------------------------------------------------------------------------


def live_customer_agents(golive: Any) -> list[tuple[str, str]]:
    """(workspace_id, upstream) of every agent the deployer serves now for a customer, with the platform's current gateway secret:
    the agents the platform can reach and charge. Synchronous file reads: call it in a thread."""
    root, config = getattr(golive, "root", None), getattr(golive, "gateway", None)
    if root is None or config is None:
        return []
    found = []
    for path in sorted((root / STATE).glob("*.json")):
        state = golive.state_of(path.stem)
        if (state is None or state.kind != "serve" or state.serving is None or state.audience != "customer"
                or state.upstream is None or not UPSTREAM.fullmatch(state.upstream)
                or state.gateway_sha256 != config.gateway_sha256(state.workspace_id)):
            continue   # stopped, internal, served before the gateway, or with another secret: nothing to reach
        found.append((state.workspace_id, state.upstream))
    return found


# ---- the pause ------------------------------------------------------------------------------------------------------------


class OwnerPause:
    """Whether a live agent's owner is out of credits (the module docstring), cached per owner for at most `PAUSE_CACHE_S`."""

    def __init__(self, billing: Billing, owners: Callable[[str], Awaitable[str | None]], *,
                 clock: Callable[[], float] | None = None, ttl_s: float = PAUSE_CACHE_S) -> None:
        self.billing, self._owners = billing, owners
        self._clock = clock or time.monotonic
        self._ttl = min(ttl_s, PAUSE_CACHE_S)
        self._owner_of: dict[str, str] = {}               # a workspace's owner never changes
        self._paused: dict[str, tuple[float, str | None]] = {}  # owner tenant -> (read at, why paused or None)

    async def paused(self, workspace_id: str) -> bool:
        return await self.reason(workspace_id) is not None

    async def reason(self, workspace_id: str) -> str | None:
        """Why the agent is paused: `"plan_required"` (the owner's plan has no live agents), `"agent_paused"` (out of credits), or
        `None` (served)."""
        owner = self._owner_of.get(workspace_id)
        if owner is None:
            owner = await self._owners(workspace_id)
            if owner is None:
                # DECISION-NEEDED: an agent whose owner cannot be found is served (fail open), as a billing error is below; the day
                # caps stay the brake. Fail closed instead? — see docs/refactor/specs/billing-credits-affiliates.md §B5
                logger.warning("billing: the owner of live agent %s was not found; it is served", workspace_id)
                return None
            self._owner_of[workspace_id] = owner
        now = self._clock()
        cached = self._paused.get(owner)
        if cached is not None and now - cached[0] < self._ttl:
            return cached[1]
        try:
            reason = None
            if not await self.billing.comped(owner):
                account = account_of(owner)
                allowed = 0 if self.billing.stripe_test_mode() else await self.billing.service.feature_value(account, "live_agents", 0)   
                if allowed == 0 and not isinstance(allowed, bool):
                    reason = PLAN_REQUIRED
                elif (await self.billing.service.get_status(account)).available <= 0:
                    reason = AGENT_PAUSED
        except Exception as error:  # noqa: BLE001 - billing that cannot answer never stops a live agent (DECISION-NEEDED above)
            logger.warning("billing: whether live agent %s is paused could not be read (%s); it is served", workspace_id,
                           type(error).__name__)
            return None
        self._paused[owner] = (now, reason)
        return reason


# ---- the pull -------------------------------------------------------------------------------------------------------------


class ReportRefused(Exception):
    """The agent's answer is not a usage report this module understands: nothing of it is charged and the cursor stays."""


def _attempt(item: Any, owner: str, workspace_id: str, client_id: str) -> tuple[SettledAttempt, datetime]:
    if not isinstance(item, dict):
        raise ReportRefused("an attempt is not an object")
    attempt_id, model, purpose = item.get("attempt_id"), item.get("model"), item.get("purpose")
    cost, currency, tokens, settled = item.get("cost_micro"), item.get("currency"), item.get("tokens"), item.get("settled_at")
    if (not isinstance(attempt_id, str) or not _ATTEMPT.fullmatch(attempt_id) or not (model is None or isinstance(model, str))
            or not isinstance(purpose, str) or type(cost) is not int or cost < 0 or not isinstance(currency, str)
            or not isinstance(settled, str)):
        raise ReportRefused("an attempt has a field of the wrong shape")
    try:
        settled_at = datetime.fromisoformat(settled)
    except ValueError:
        raise ReportRefused("settled_at is not a time") from None
    usage = None
    if tokens is not None:
        if not isinstance(tokens, dict) or set(tokens) - set(_TOKEN_KEYS):
            raise ReportRefused("tokens has a field of the wrong shape")
        usage = {}
        for name in _TOKEN_KEYS:
            count = tokens.get(name)
            if count is None and name in ("cache_read", "cache_write"):
                continue
            if type(count) is not int or count < 0:
                raise ReportRefused("a token count is not a count")
            usage[_USAGE_KEYS[name]] = count
    role = item.get("role")
    return SettledAttempt(attempt_id=attempt_id, client_id=client_id, tenant_id=owner, run_id="", purpose=purpose, model=model,
                          currency=currency, actual=cost, usage=usage,
                          role=role if isinstance(role, str) and len(role) <= 64 else None), settled_at


class AgentUsage:
    """The pull (the module docstring). One per platform app, built by `create_app` when billing and the go-live gateway are both
    on; `serve` runs `run(stop)`."""

    def __init__(self, billing: Billing, golive: Any, *, owners: Callable[[str], Awaitable[str | None]] | None = None,
                 transport: httpx.AsyncBaseTransport | None = None, agents: Callable[[], list[tuple[str, str]]] | None = None) -> None:
        self.billing, self.golive = billing, golive
        self.kernel = billing.kernel
        self.client_id: str = billing.client_id
        self._owners = owners or owner_lookup(golive, self.client_id)
        self._agents = agents or (lambda: live_customer_agents(golive))
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            # No environment proxy, no redirect: the agent is a container on this host's ingress network (decision 2).
            self._client = httpx.AsyncClient(transport=self._transport, trust_env=False, follow_redirects=False,
                                             timeout=httpx.Timeout(PULL_TIMEOUT_S))
        return self._client

    async def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    # -- the cursor (this module is the table's one writer) --

    async def cursor(self, workspace_id: str) -> str | None:
        async with self.kernel.host.units(Scope.system(self.client_id)) as uow:
            return (await uow.session.execute(_READ_CURSOR, {"w": workspace_id})).scalar_one_or_none()

    async def _save_page(self, workspace_id: str, cursor: str, owner: str, counted: list[tuple[SettledAttempt, datetime, int]]) -> None:
        """The cursor and the page's usage rows (`usage_ledger.record_live_agent_attempt`, that table's one writer) in ONE unit:
        a pull that stops before this commits has counted nothing, and the page read again is counted once."""
        from agentogami.hosts.usage_ledger import record_live_agent_attempt
        async with self.kernel.host.units(Scope.system(self.client_id)) as uow:
            for attempt, settled_at, credits in counted:
                await record_live_agent_attempt(uow.session, client_id=self.client_id, tenant_id=owner, workspace_id=workspace_id,
                                                attempt=attempt, credits_billed=credits, day_utc=settled_at.date())
            await uow.session.execute(_SAVE_CURSOR, {"w": workspace_id, "c": cursor, "u": self.kernel.clock()})

    async def _credits(self, owner: str, key: str) -> int:
        """The credits the charge under `key` took (the billing provider's `credits_under`; 0 when it has none)."""
        under = getattr(self.billing, "credits_under", None)
        if under is None:
            return 0
        try:
            return int(await under(owner, key))
        except Exception as error:  # noqa: BLE001 - a usage figure; the charge itself stands
            logger.warning("billing: the credits of a live-agent charge could not be read (%s)", type(error).__name__)
            return 0

    # -- one agent --

    async def _page(self, upstream: str, workspace_id: str, cursor: str | None) -> tuple[list[Any], str | None]:
        params = {"limit": str(MAX_LIMIT), **({} if cursor is None else {"after": cursor})}
        response = await self.client().get(upstream + ROUTE, params=params,
                                           headers={GATEWAY_HEADER: self.golive.gateway.gateway_secret(workspace_id),
                                                    "Accept": "application/json"})
        if response.status_code != 200:
            raise ReportRefused(f"the agent answered {response.status_code}")
        try:
            body = response.json()
        except ValueError:
            raise ReportRefused("the answer is not JSON") from None
        attempts, next_cursor = (body.get("attempts"), body.get("next_cursor")) if isinstance(body, dict) else (None, None)
        if not isinstance(attempts, list) or len(attempts) > MAX_LIMIT or not (next_cursor is None or isinstance(next_cursor, str)):
            raise ReportRefused("the answer is not a usage report")
        return attempts, next_cursor

    async def pull(self, workspace_id: str, upstream: str) -> int:
        """Charge what one agent settled since its cursor; returns how many usage records this made. Raises on anything that stops
        it (the caller logs): the cursor then stays where the last fully charged page left it."""
        if not UPSTREAM.fullmatch(upstream):
            raise ReportRefused("not an address on the ingress network")
        owner = await self._owners(workspace_id)
        if owner is None:
            raise ReportRefused("the agent's owner was not found")
        comped = await self.billing.comped(owner)
        cursor = await self.cursor(workspace_id)
        # DECISION-NEEDED: the first pull of an agent (no cursor yet) charges only what it settled in the last 48 hours (B4's sweep
        # window), so an agent live before billing started is not billed for its whole past. Bill its whole history instead?
        # — see docs/refactor/specs/billing-credits-affiliates.md §B5
        floor = self.kernel.clock() - SWEEP_WINDOW if cursor is None else None
        charged = 0
        for _ in range(MAX_PAGES):
            attempts, next_cursor = await self._page(upstream, workspace_id, cursor)
            parsed = [_attempt(item, owner, workspace_id, self.client_id) for item in attempts]   # all of the page, or none of it
            counted: list[tuple[SettledAttempt, datetime, int]] = []   # the page's answered calls and the credits each was charged
            for attempt, settled_at in parsed:
                if floor is not None and settled_at < floor:
                    continue
                if comped:
                    counted.append((attempt, settled_at, 0))
                    continue
                if attempt.currency.upper() != "USD":
                    logger.warning("billing: live agent %s attempt %s settled in %s, not USD: not charged", workspace_id,
                                   attempt.attempt_id, attempt.currency)
                    counted.append((attempt, settled_at, 0))
                    continue
                key = agent_key(workspace_id, attempt.attempt_id)
                charged += int(await self.billing.consume_attempt(
                    owner, attempt, idempotency_key=key, action="live_agent",
                    metadata={"model": attempt.model, "workspace": workspace_id, "attempt": attempt.attempt_id}))
                counted.append((attempt, settled_at, await self._credits(owner, key)))
            if next_cursor is not None and next_cursor != cursor:
                # only now: every charge of the page has committed; its usage rows commit with the cursor
                await self._save_page(workspace_id, next_cursor, owner, counted)
                cursor = next_cursor
            if len(attempts) < MAX_LIMIT:
                break
        return charged

    async def _pull_quietly(self, gate: asyncio.Semaphore, workspace_id: str, upstream: str) -> int:
        async with gate:
            try:
                return await asyncio.wait_for(self.pull(workspace_id, upstream), PULL_AGENT_S)
            except (httpx.HTTPError, ReportRefused, asyncio.TimeoutError) as error:
                logger.warning("billing: the usage of live agent %s was not read (%s); trying again next time", workspace_id,
                               type(error).__name__)
            except Exception as error:  # noqa: BLE001 - one agent's failure never stops another's charges
                logger.warning("billing: charging live agent %s failed (%s); trying again next time", workspace_id,
                               type(error).__name__)
            return 0

    async def tick(self) -> int:
        """One pass over every live customer agent; returns how many usage records it made."""
        agents = await asyncio.to_thread(self._agents)
        if not agents:
            return 0
        gate = asyncio.Semaphore(PULL_CONCURRENCY)
        charged = sum(await asyncio.gather(*(self._pull_quietly(gate, wid, upstream) for wid, upstream in agents)))
        if charged:
            logger.info("billing: %d live-agent attempt(s) charged", charged)
        return charged

    async def run(self, stop: asyncio.Event, *, every_s: float = PULL_EVERY_S) -> None:
        """The loop of `serve`: a tick at start, then every `every_s`, until `stop`; the client is closed at the end."""
        try:
            while not stop.is_set():
                try:
                    await self.tick()
                except Exception as error:  # noqa: BLE001
                    logger.warning("billing: a live-agent pull failed (%s)", type(error).__name__)
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop.wait(), every_s)
        finally:
            await self.close()
