"""Plans, credits, top-ups, promotions and affiliates on the platform host (spec
docs/refactor/specs/billing-credits-affiliates.md B1 to B4, B6, B9's neighbours; design section 8.1 one writer per table, section 9.2
the brake never cancels work in flight; optional external billing plugin `billingkit`).

**Off unless asked.** `billing_for` builds the library's `AsyncBillingService` only when `AGENTOGAMI_BILLING_CONFIG` names a
`billing.yaml`; unset (the appliance, dev, every older test) it returns `None`, and then there are no routes, no gate, no charge and
no sweep: nothing in the host changes. The Stripe values (`STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`) are read by the library from
that file's `${...}` entries, never here, and never logged. The service runs on the host's ONE existing async engine; its
`bk_*` tables are created by migration 0047 and written only by the library, called only from this module and the routes it mounts.

**Accounts (B3).** A person's billing account is `acct:<tenant_id>`. A comped account (the operator put it on the paid plan by hand,
`caps.comped_accounts`, or the person is an admin in the identity registry) and the deployment's own operator account (tenant == client id)
are never gated or charged.

**Charging (B4).** `Billing.charge` is the brake's settlement observer (`kernel/budget/hooks.py`): called after the settling unit has
committed, it charges `consume(account, credits, idempotency_key="attempt:<id>")`. A Claude model is priced from `billing.yaml`'s
rates over the attempt's token buckets, as the library prices a call; anything else with a cost (an embedding, a priced tool) is
`ceil(cost_usd x markup / usd_per_credit)`. A failure is logged and left to `Billing.sweep`, which every 5 minutes (and at start)
charges the settled reservations of the last 48 hours that have no usage record: the idempotency key makes a second charge a no-op
(I7: an uncertain write is never replayed blindly; here it is replayed only through its key). The balance drains to zero and never
below (`allow_partial`): a run already admitted finishes.

**The gate (B4).** `Billing.gate_run` is the brake's start gate (`Runtime._start_with_origin`, the one place every new run of a
person passes, brain turns, designer trial runs, self-tests and quality evaluations alike): an account with nothing available gets
`StartRefused("insufficient_credits")`, HTTP 402 `{"detail": {"code", "message", "upgrade_url"}}` with a fixed sentence. A retry of
a start that was admitted is still answered by its run. `require_live_slot` and `require_developer_api` are the plan gates of Go
live and of making a developer key (402 `plan_required`).

**Subscription -> paid (B2).** The library's hooks for a subscription or plan change, and `Billing.reconcile` (at start and once a
day, after the library's own Stripe reconcile), call `caps.set_subscribed`, the one writer of `budget_caps.subscribed_accounts`.

The kernel imports none of this (`.importlinter`): the host builds the objects and sets them on its one `Budget`.

This module does not use `from __future__ import annotations`: FastAPI reads the dependencies' annotations at runtime, and they
name the session dependency built in `billing_routers`.
"""
import asyncio
import copy
import contextlib
import logging
import os
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import bindparam, text
from starlette.exceptions import HTTPException

from agentogami.contracts import Principal, Scope
from agentogami.hosts.billing_port import ACCOUNT_PREFIX, account_of, billing_email, tenant_of   # the account of a tenant (B3)
from agentogami.hosts.delivery_limits import RateLimiter, client_address, trust_proxy
from agentogami.hosts.team_join import JoinRefused, set_team_join_rule
from agentogami.hosts.usage_ledger import report_credits_with
from agentogami.kernel.budget.caps import comped_accounts, read_caps, set_subscribed
from agentogami.kernel.budget.operator import operator_run_prefix, operator_step
from agentogami.kernel.budget.hooks import SettledAttempt, StartRefused
from agentogami.kernel.budget.scopes import PeriodAllowances
from agentogami.kernel.policy import scope_of
from agentogami.kernel.runtime.inspection import OPERATOR_SCOPE
from agentogami.kernel.state.request_keys import request_key_digest

__all__ = ["ACCOUNT_PREFIX", "BILLING_BUSY", "BLACK_FRIDAY", "BillingUnavailable", "CONFIG_VAR", "SWEEP_EVERY_S", "SWEEP_WINDOW", "TEAM_PLAN_REQUIRED",
           "Billing", "account_of", "billing_for", "billing_routers", "mount_billing", "tenant_of"]

logger = logging.getLogger(__name__)

CONFIG_VAR = "AGENTOGAMI_BILLING_CONFIG"
# The spec's own numbers (B4): the sweep runs every 5 minutes and looks back 48 hours; the reconcile is nightly.
SWEEP_EVERY_S = 300.0
SWEEP_WINDOW = timedelta(hours=48)
RECONCILE_EVERY_S = 86400.0
# Operator steps whose model requests are the platform's cost, never a client's charge. The OCR worker's
# re-embedding (hosts/knowledge_ocr.STEP) runs under the source's tenant, so the tenant alone would charge the client: these steps are
# metered on the operator ledger (their reservations) and left out of every charge, the observer's and the sweep's.
UNCHARGED_STEPS = frozenset({"knowledge-ocr"})
_SWEEP_PAGE = 500          # NET-NEW: reservations read per page by a sweep (a bound on memory, not a tuned value)
_MICRO = Decimal(1_000_000)
_STRIPE_LIVE_KEYS = ("sk_live_", "rk_live_")   # Stripe's own prefixes for a live secret key and a live restricted key
_LONG_PROMPT_TOKENS = 100_000       # the provider's own line (platform.claude.com pricing, Haiku 5.5)
_LONG_PROMPT_SUFFIX = "-over-100k"  # billing.yaml's row for the rate above that line
# NET-NEW (docs/REFERENCE-PARAMETERS.md "referral click limit"): the public `POST /referrals/click` makes a database read for any code it is
# given, so one address may ask this often a minute; a person following a link makes one, and a script guessing codes is stopped.
CLICK_PER_MINUTE = 30
CLOSE_WAIT_S = 10.0   # NET-NEW: how long a stopping host waits for charges in flight; the sweep heals what is left (decision 8)
_PORTS = {"http": 80, "https": 443}

# The fixed sentences of the 402 answers (B4). Never built from a caller's value.
OUT_OF_CREDITS = "You are out of credits. Upgrade your plan or buy more credits to keep going."
LIVE_PLAN_REQUIRED = "Your plan does not include another live agent. Upgrade your plan to put this agent live."
DEVELOPER_PLAN_REQUIRED = "Your plan does not include the developer API. Upgrade your plan to make keys."
BILLING_BUSY = "Billing could not be reached for a moment. Try again in a minute."   # A new account's credits could not be given yet
TEAM_PLAN_REQUIRED = "Inviting a team needs a plan that can put agents live."   # the team-join rule's refusal (owner's decision 3)


class BillingUnavailable(StartRefused):
    """A new run refused because this account's one-time credits could not be given just now (a transient failure, not an empty
    balance): 503 `billing_unavailable`, a fixed sentence. It is a `StartRefused`, so every caller of the start gate that backs off
    on a refusal (the task starter, the scheduler, the critic) treats it as one, and the API answers it with `status`."""

    status = 503

# Decision 12 of the spec: Black Friday 2026, prepared as a draft (inactive); the owner switches it on in the admin panel.
BLACK_FRIDAY = {
    "name": "Black Friday 2026", "discount": {"month": 30, "year": 40}, "plans": ["pro", "max"], "active": False,
    "starts_at": "2026-11-27T00:00:00+00:00", "ends_at": "2026-12-01T08:00:00+00:00",
    "description": "30% off monthly and 40% off annual on Pro and Max, first payment.",
}

_SUBSCRIPTION_EVENTS = (
    "subscription.started", "subscription.canceled", "subscription.cancel_scheduled", "subscription.resumed",
    "subscription.recovered", "subscription.past_due", "subscription.duplicate", "plan.upgraded", "plan.downgraded",
    "plan.change_scheduled", "plan.change_canceled", "trial.started", "trial.converted", "credits.purchased",
    "credits.refunded", "payment.disputed",
)


class Billing:
    """The platform host's billing: the library's service plus this host's charge, gate, sweep and subscription rules (the module
    docstring). Build it with `billing_for`; `attach` puts its hooks on the kernel's one `Budget`."""

    def __init__(self, service: Any, kernel: Any) -> None:
        self.service = service
        self.kernel = kernel
        self.client_id: str = kernel.host.settings.client_id
        self._files: PeriodAllowances = kernel.budget.allowances
        self._pricing = service.pricing
        self._upgrade_url: str = service.config.urls.upgrade or "/pricing"
        self._charging: set[asyncio.Task[bool]] = set()   # the charges in flight (a task is kept until it ends)
        self._asked: dict[str, asyncio.Task[bool]] = {}    # the charges the usage rollups will ask about (`credits_billed`)
        self._usage: Any = None                            # the host's usage rollups, when it counts usage (`attach`)
        self._welcomed: set[str] = set()                  # accounts this process saw hold their one-time grant (a cache; the database decides)
        self.click_limiter = RateLimiter(window_seconds=60.0, max_requests=CLICK_PER_MINUTE)   # per address, `POST /referrals/click`

    # --- accounts ----------------------------------------------------------------------------------------------------

    async def comped(self, tenant_id: str) -> bool:
        """Whether `tenant_id` is never gated or charged for credits (B3; decision "admins are comped", review round 1): the
        deployment's own operator account, the client-wide tenant, an admin's own account, or an account the operator put on the paid
        plan by hand."""
        if tenant_id in (self.client_id, "*") or tenant_id in self.admin_accounts():
            return True
        async with self.kernel.host.units(Scope.system(self.client_id)) as uow:
            saved = await read_caps(uow, self.client_id)
        return tenant_id in comped_accounts(self._files, saved)

    async def welcome(self, tenant_id: str) -> bool:
        """The one-time credits of the Free plan, `plans.free.features.free_once_credits` in billing.yaml,
        given ONCE per account, ever, when this host first sees the account (every entry point below calls this first). One `adjustment`
        grant, no expiry, with the fixed reference `welcome:<account_id>`: the library's grant is idempotent per (account, kind,
        reference), under the account row's lock and a unique index (`bk_grants.uq_bk_grants_source`), so concurrent first uses, a
        second process and a restart each find the first grant and make none; a plan change never touches an `adjustment` grant, and a spent
        or revoked grant is still found, so it is never made again.

        The grant is `adjustment` (consumption priority 30), not `promo` (10): billingkit spends the lowest priority first, and the
        accepted rule is that the soonest-expiring credits are spent first, so a never-expiring free grant must come AFTER the
        bought packs (purchase, 20, which expire) and the plan allowance (0). Nothing shows a grant's kind (the status carries totals,
        the ledger carries the reason); refunds touch only `purchase` grants, so a refund never takes the free credits.

        Returns `False` only when the grant FAILED just now (logged by class name only, retried at the next contact, nothing written):
        `gate_run` then answers an account with nothing as `BillingUnavailable`, not as "out of credits". `True` otherwise, also when
        nothing is configured."""
        account = account_of(tenant_id)
        if account in self._welcomed:
            return True
        free = self.service.config.free
        amount = None if free is None else free.features.get("free_once_credits")
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            return True   # not configured: nothing to give
        try:
            await self.service.grant_credits(account, amount, kind="adjustment", reason="Free plan: one-time credits",
                                             idempotency_key=f"welcome:{account}")
        except Exception as error:  # noqa: BLE001 - a welcome that failed is tried again at the next contact
            logger.warning("billing: the one-time credits of a new account could not be given (%s); the next contact will retry",
                           type(error).__name__)
            return False
        self._welcomed.add(account)
        return True

    def admin_accounts(self) -> set[str]:
        """The accounts of the people the registry marks admin (`identity_registry.Member.admin`), read live: making someone an admin
        or removing them takes effect at once. Empty without a Google registry."""
        registry = getattr(self.kernel, "identity", None)
        return set() if registry is None else {member.account for member in registry.people() if member.admin}

    async def plans_of(self, tenant_ids: Iterable[str]) -> dict[str, str]:
        """The plan key (as billing.yaml names it) each tenant's account is on now, for the People list (B7). One read-only
        transaction on the library's store, by its own rules (`pick_live_subscription`, `subscription_state`): no Stripe call, and no
        account row is made or locked (`get_status` would). An account with no entitled subscription is on the free plan."""
        from billingkit.rules import NONE, pick_live_subscription, subscription_state

        config, now = self.service.config, self.service.now()
        free = config.free_plan or "free"
        found: dict[str, str] = {}
        async with self.service.store.transaction() as tx:
            for tenant in sorted(set(tenant_ids)):
                live = pick_live_subscription(await tx.list_subscriptions(account_of(tenant)), now, config)
                entitled = live is not None and subscription_state(live, now, config) != NONE and live.plan_key in config.plans
                found[tenant] = live.plan_key if entitled else free
        return found

    # --- charging ----------------------------------------------------------------------------------------------------

    def credits_for(self, attempt: SettledAttempt) -> int:
        """The credits one settled attempt costs, rounded up (B4): a Claude model from `billing.yaml`'s rates over its token
        buckets; anything else with a cost from its USD cost, with the markup; an attempt that cost the platform nothing, none."""
        if attempt.actual <= 0:
            # Nothing was spent on the platform's account: an attempt on the tenant's own key or a local server settles at zero
            # (`compose.ModelChoice`), and its token buckets are the provider's bill to the tenant, never credits.
            return 0
        from billingkit.pricing import TokenUsage, ceil_credits

        usage = attempt.usage
        model = attempt.model or ""
        if "claude" in model.lower() and usage is not None and {"input_tokens", "output_tokens"} <= set(usage):
            # the brake's `input_tokens` holds the cache tokens (kernel/gateway/pricing.usage_cost): the fresh input is what is left
            reads, writes = max(usage.get("cache_read_tokens", 0), 0), max(usage.get("cache_write_tokens", 0), 0)
            fresh = max(usage["input_tokens"] - reads - writes, 0)
            return ceil_credits(self._pricing.llm_credits(self._rate_name(model, fresh + reads + writes), TokenUsage(fresh, max(usage["output_tokens"], 0), reads, writes)))
        usd = Decimal(attempt.actual) / _MICRO
        if "claude" in model.lower():
            # The token buckets are gone (workspace erasure deletes the settled events, events/erasure.py; review round 1, finding 6):
            # the brake's cost is the platform's own price, a fraction of the list price, so scale it up to the list price before the
            # markup, as the buckets would have priced it. A non-Claude cost is the value itself.
            usd *= self._list_over_our_price(model)
        return ceil_credits(self._pricing.usd_to_credits(usd))

    def credits_of_cost(self, actual: int, currency: str | None) -> int | None:
        """A recorded cost (micro-units, a served agent's settled reservations) in the credits the client pays, for the
        Conversations inbox: the cost with the markup, rounded up (`usd_to_credits`, as `credits_for` prices a cost without token
        buckets; the deploy's own prices are the list prices since so no scaling). A display of what the records say,
        never a charge: the charges stay `consume_attempt`'s. None for a cost in another currency: never converted at a guessed
        rate."""
        from billingkit.pricing import ceil_credits

        if currency != "USD" or actual < 0:
            return None
        return ceil_credits(self._pricing.usd_to_credits(Decimal(actual) / _MICRO))

    def estimate_credits(self, model: str, input_tokens: int, output_tokens: int) -> int:
        """Issue #80, `rag-spec-pay`: the credits one call of `input_tokens` in and `output_tokens` out on `model` would cost, from
        billing.yaml's list prices with the markup, rounded up as `credits_for` rounds a settled attempt (no cache, so the estimate is the
        full-price one). The documents card shows it BEFORE a file is chosen."""
        from billingkit.pricing import TokenUsage, ceil_credits

        return ceil_credits(self._pricing.llm_credits(self._rate_name(model, input_tokens), TokenUsage(input_tokens, output_tokens, 0, 0)))

    def _rate_name(self, model: str, prompt_tokens: int) -> str:
        """The billing.yaml row for this call: the provider prices some models higher over 100,000 prompt tokens, each its own row."""
        longer = f"{model}{_LONG_PROMPT_SUFFIX}"
        return longer if prompt_tokens > _LONG_PROMPT_TOKENS and longer in self._pricing.config.pricing.models else model

    def _our_input_price(self, model: str) -> Decimal | None:
        """The platform's own input price of `model` in USD per million tokens (the deploy file's `prices.input`, micro-units), or `None`."""
        providers = getattr(getattr(getattr(self.kernel, "client", None), "deploy", None), "providers", None) or {}
        for provider in providers.values():
            found = getattr(provider, "models", {}).get(model)
            price = getattr(getattr(found, "prices", None), "input", 0)
            if price:
                return Decimal(price) / _MICRO
        return None

    def _list_over_our_price(self, model: str) -> Decimal:
        """How many times the list input price (`billing.yaml`) the deploy file's input price is below (1 since on the brain), for `model`; for a model the
        deploy does not price, the largest such ratio among the Claude models it does (the safe side); `1` when it prices none."""
        listed = self._pricing.model_rate(model).input
        ours = self._our_input_price(model)
        if ours is not None:
            return max(listed / ours, Decimal(1))
        providers = getattr(getattr(getattr(self.kernel, "client", None), "deploy", None), "providers", None) or {}
        known = [name for provider in providers.values() for name in getattr(provider, "models", {}) if "claude" in name.lower()]
        ratios = [max(self._pricing.model_rate(name).input / price, Decimal(1)) for name in known
                  if (price := self._our_input_price(name)) is not None]
        return max(ratios, default=Decimal(1))

    async def observe(self, attempt: SettledAttempt) -> None:
        """The brake's settlement observer (B4; review round 1 finding 7, round 2 finding 1): `charge` as a task of its own, with NO await
        here. The observer runs inside the settling unit's exit, after the commit (`uow.py`): an await would be a point where a
        cancellation (Stop, a lost lease, a worker drain) could escape an already committed settlement and skip the unit's later hooks,
        and swallowing that cancellation would let a cancelled run carry on. With nothing to await, the cancellation is delivered
        where the run's own code awaits next, as always. The task is tracked in `_charging`; an exception it ends with is logged, and a
        charge that is lost is the sweep's to heal."""
        task = asyncio.ensure_future(self.charge(attempt))
        self._charging.add(task)
        task.add_done_callback(self._charged)
        if self._usage is not None and attempt.usage is not None and attempt.purpose != "child":
            self._asked[attempt.attempt_id] = task   # the rollups count this attempt and ask what it was charged (`credits_billed`)

    async def credits_billed(self, attempt: SettledAttempt) -> int:
        """The usage rollups' question for one settled attempt (`usage_ledger.report_credits_with`): the credits its charge took from
        the account, read from the one usage record under the charge's own key (`attempt:<id>`), so the Usage view adds up to the
        balance's movement (a balance drained mid-run gives what was left, not the price). It waits for the observer's charge in
        flight. 0 when that charge made no record: nothing to charge (no cost, a comped account, the platform's own step) or it
        failed, and then the sweep's charge adds its credits (`sweep`)."""
        task = self._asked.pop(attempt.attempt_id, None)
        if task is None:
            return 0
        await asyncio.wait({task})
        if task.cancelled() or task.exception() is not None or task.result() is not True:
            return 0
        return await self._credits_charged(attempt)

    async def _credits_charged(self, attempt: SettledAttempt) -> int:
        """The credits the usage record of `attempt`'s charge holds (its key), 0 when there is none."""
        return await self.credits_under(attempt.tenant_id, f"attempt:{attempt.attempt_id}")

    async def credits_under(self, tenant_id: str, idempotency_key: str) -> int:
        """The credits the usage record under `idempotency_key` took from `tenant_id`'s account, 0 when there is none (a live
        agent's charge, `agent:<workspace>:<attempt>`, as the usage rollups show it: `billing_agents.AgentUsage`)."""
        async with self.kernel.host.units(Scope.system(self.client_id)) as uow:
            found = (await uow.session.execute(text(
                "SELECT amount FROM bk_usage WHERE account_id = :account AND idempotency_key = :key"),
                {"account": account_of(tenant_id), "key": idempotency_key})).scalar()
        return int(found or 0)

    def _charged(self, task: "asyncio.Task[bool]") -> None:
        self._charging.discard(task)
        if not task.cancelled() and task.exception() is not None:   # `charge` logs its own failures; this is what it did not expect
            logger.warning("billing: a charge ended with %s; the sweep will retry it", type(task.exception()).__name__)

    async def close(self, timeout_s: float = CLOSE_WAIT_S) -> int:
        """Wait (at most `timeout_s`) for the charges in flight (`observe`), as the host stops; log how many were left for the sweep and
        return that number (review round 3, M-2). A charge that does not end in time keeps running until the loop closes, and the
        sweep heals it at the next start."""
        pending = {task for task in self._charging if not task.done()}
        if pending:
            _, pending = await asyncio.wait(pending, timeout=timeout_s)
        if pending:
            logger.warning("billing: %d charge(s) still in flight at stop; the sweep will heal any that is lost", len(pending))
        return len(pending)

    async def charge(self, attempt: SettledAttempt) -> bool:
        """The brake's settlement observer: charge the person for one settled attempt, once (the key is the attempt's id). `True`
        when this call made the usage record, `False` when there was nothing to charge or the record already existed. A failure is
        logged and left for the sweep."""
        if operator_step(attempt.run_id) in UNCHARGED_STEPS:
            return False   # The platform's own cost (the OCR re-embedding), never the tenant's
        if attempt.currency.upper() != "USD":
            logger.warning("billing: attempt %s settled in %s, not USD: not charged", attempt.attempt_id, attempt.currency)
            return False
        try:
            if await self.comped(attempt.tenant_id):
                return False
            return await self.consume_attempt(attempt.tenant_id, attempt, idempotency_key=f"attempt:{attempt.attempt_id}",
                                              action=attempt.purpose, metadata={"model": attempt.model, "run": attempt.run_id})
        except Exception as error:  # noqa: BLE001 - a failed charge is the sweep's to heal, never the run's to fail
            logger.warning("billing: charging attempt %s failed (%s); the sweep will retry it", attempt.attempt_id,
                           type(error).__name__)
            return False

    async def consume_attempt(self, tenant_id: str, attempt: SettledAttempt, *, idempotency_key: str, action: str,
                              metadata: Mapping[str, Any]) -> bool:
        """The one charge of a settled attempt to `tenant_id`'s account, priced by `credits_for` (B4), drained to zero and never below.
        `True` when this call made the usage record, `False` when there was nothing to charge or the key's record existed. An error
        is the caller's: `charge` logs it for the sweep, the live agents' pull (B5, `hosts/billing_agents.py`) keeps its cursor."""
        credits = self.credits_for(attempt)
        if credits <= 0:
            return False
        await self.welcome(tenant_id)
        result = await self.service.consume(account_of(tenant_id), credits, action=action, idempotency_key=idempotency_key,
                                            allow_partial=True, metadata=dict(metadata))
        return not result.duplicate

    async def sweep(self) -> int:
        """Charge every settled reservation of the last 48 hours that has no usage record (B4), page by page; returns how many
        were charged now. Idempotent: a second sweep finds nothing, and a charge racing the observer is one usage record."""
        now = self.kernel.clock()
        async with self.kernel.host.units(Scope.system(self.client_id)) as uow:
            comped = comped_accounts(self._files, await read_caps(uow, self.client_id))
        skipped = sorted({*comped, *self.admin_accounts(), self.client_id, "*"})
        query = text(
            "SELECT r.attempt_id, r.tenant_id, r.run_id, r.purpose, r.model, r.role, r.currency, r.actual, r.created_at, "
            "e.payload -> 'usage' AS usage FROM reservations r "
            "LEFT JOIN outbox_events e ON e.attempt_id = r.attempt_id AND e.type = 'attempt.settled' AND e.client_id = r.client_id "
            "WHERE r.client_id = :client AND r.status = 'settled' AND r.actual > 0 AND r.purpose <> 'child' "
            "AND r.created_at > :since AND r.tenant_id NOT IN :skipped "
            "AND NOT (r.run_id LIKE ANY (CAST(:uncharged AS text[]))) "
            "AND (r.created_at, r.attempt_id) > (:after_at, :after_id) "
            "AND NOT EXISTS (SELECT 1 FROM bk_usage u WHERE u.account_id = :prefix || r.tenant_id "
            "AND u.idempotency_key = 'attempt:' || r.attempt_id) "
            "ORDER BY r.created_at, r.attempt_id LIMIT :page").bindparams(bindparam("skipped", expanding=True))
        charged, after_at, after_id = 0, now - SWEEP_WINDOW - timedelta(seconds=1), ""
        while True:
            async with self.kernel.host.units(Scope.system(self.client_id)) as uow:
                rows = (await uow.session.execute(query, {
                    "client": self.client_id, "since": now - SWEEP_WINDOW, "skipped": skipped, "prefix": ACCOUNT_PREFIX,
                    "after_at": after_at, "after_id": after_id, "page": _SWEEP_PAGE,
                    "uncharged": [operator_run_prefix(step) + "%" for step in sorted(UNCHARGED_STEPS)]})).mappings().all()
            for row in rows:
                attempt = SettledAttempt(
                    attempt_id=row["attempt_id"], client_id=self.client_id, tenant_id=row["tenant_id"], run_id=row["run_id"],
                    purpose=row["purpose"], model=row["model"], currency=row["currency"], actual=row["actual"],
                    usage=row["usage"], role=row["role"])
                if await self.charge(attempt):
                    charged += 1
                    if self._usage is not None:   # its tokens were counted when it settled, at 0 credits: add what was charged now
                        await self._usage.add_credits(attempt, await self._credits_charged(attempt))
            if len(rows) < _SWEEP_PAGE:
                break
            after_at, after_id = rows[-1]["created_at"], rows[-1]["attempt_id"]
        if charged:
            logger.info("billing: the sweep charged %d settled attempt(s) the observer had not", charged)
        return charged

    # --- the gates ---------------------------------------------------------------------------------------------------

    async def gate_run(self, principal: Principal, request_key: str) -> None:
        """The brake's start gate (B4): refuse a NEW run of an account with nothing available. A comped account is never gated; a
        retry of a start that was already admitted is answered by its run, whatever the balance."""
        if await self.comped(principal.tenant_id):
            return
        welcomed = await self.welcome(principal.tenant_id)
        if (await self.service.get_status(account_of(principal.tenant_id))).available > 0:
            return
        if await self._admitted(principal, request_key):
            return
        if not welcomed:
            raise BillingUnavailable("billing_unavailable", BILLING_BUSY)   # not "out of credits": the account's grant failed just now
        raise StartRefused("insufficient_credits", OUT_OF_CREDITS, upgrade_url=self._upgrade_url)

    async def _admitted(self, principal: Principal, request_key: str) -> bool:
        async with self.kernel.host.units(scope_of(principal)) as uow:
            return (await uow.session.execute(
                text("SELECT 1 FROM run_requests WHERE client_id = :c AND tenant_id = :t AND subject_id = :s AND request_key = :k"),
                {"c": principal.client_id, "t": principal.tenant_id, "s": principal.subject_id,
                 "k": request_key_digest(request_key)})).first() is not None

    def _plan_required(self, message: str) -> HTTPException:
        return HTTPException(402, detail={"code": "plan_required", "message": message, "upgrade_url": self._upgrade_url})

    async def require_live_slot(self, principal: Principal, live_now: int) -> None:
        """Go live (B4): 402 `plan_required` when the account's live agents, with this one, would exceed the plan's `live_agents`."""
        if await self.comped(principal.tenant_id):
            return
        await self.welcome(principal.tenant_id)
        allowed = 0 if self.stripe_test_mode() else await self.service.feature_value(account_of(principal.tenant_id), "live_agents", 0)
        if isinstance(allowed, bool) or not isinstance(allowed, int) or live_now + 1 > allowed:
            raise self._plan_required(LIVE_PLAN_REQUIRED)

    async def require_developer_api(self, principal: Principal) -> None:
        """Making a developer key (B4): 402 `plan_required` without the plan's `developer_api`."""
        if await self.comped(principal.tenant_id):
            return
        await self.welcome(principal.tenant_id)
        if self.stripe_test_mode() or not await self.service.has_feature(account_of(principal.tenant_id), "developer_api"):
            raise self._plan_required(DEVELOPER_PLAN_REQUIRED)

    async def team_join_rule(self, account: str) -> JoinRefused | None:
        """The team-join rule this billing registers (`hosts/team_join.py`; owner's decision 3): an account may have a team when it is
        comped or its plan's `live_agents` is above 0 (the go-live gate's own reading, `require_live_slot`); otherwise 402
        `plan_required` with a fixed sentence."""
        if await self.comped(account):
            return None
        await self.welcome(account)
        allowed = 0 if self.stripe_test_mode() else await self.service.feature_value(account_of(account), "live_agents", 0)
        if isinstance(allowed, int) and not isinstance(allowed, bool) and allowed > 0:
            return None
        return JoinRefused("plan_required", TEAM_PLAN_REQUIRED)

    def owner_pause(self, owners: Callable[[str], Awaitable[str | None]], *, clock: Callable[[], float] | None = None) -> Any:
        """The public agent door's pause check for this billing (`billing_agents.OwnerPause`, B5)."""
        from agentogami.hosts.billing_agents import OwnerPause

        return OwnerPause(self, owners, clock=clock)

    # --- subscription -> paid (B2) -------------------------------------------------------------------------------------

    async def sync_subscribed(self, account_id: str) -> bool | None:
        """Move the account in or out of `budget_caps.subscribed_accounts` to match its subscription (an active, paid plan);
        returns the new state, or `None` for an id this host did not make."""
        tenant = tenant_of(account_id)
        if tenant is None:
            return None
        status = await self.service.get_status(account_id)
        on_plan = bool(status.subscription is not None and status.subscription.entitled and status.plan is not None and status.plan.prices)
        # One-time credits they bought and still hold count too; the credits are the limit.
        subscribed = (on_plan or await self._holds_bought_credits(account_id)) and not self.stripe_test_mode()
        async with self.kernel.host.units(Scope.system(self.client_id)) as uow:
            await set_subscribed(uow, tenant, subscribed, self.kernel.clock(), client_id=self.client_id, files=self._files)
        return subscribed

    async def subscribed(self, tenant_id: str) -> bool:
        """Whether billing counts `tenant_id` as a paying account right now: on an active paid plan OR holding one-time credits it bought (
        "paid account as much as they pay"), and not in Stripe test mode. `sync_subscribed` keeps that list (budget_caps.subscribed_accounts) on
        every subscription and credit event; this is a plain read of it (no Stripe call, no account row made or locked), so a read that cannot
        be made raises and the caller chooses its safe side. Issue #80 uses it to choose a document summary's model."""
        async with self.kernel.host.units(Scope.system(self.client_id)) as uow:
            saved = await read_caps(uow, self.client_id)
        return saved is not None and tenant_id in saved.subscribed_accounts

    async def _holds_bought_credits(self, account_id: str) -> bool:
        query = text("SELECT 1 FROM bk_grants WHERE account_id = :a AND kind = 'purchase' AND voided_at IS NULL AND remaining > 0 "
                     "AND (expires_at IS NULL OR expires_at > :now) LIMIT 1")
        async with self.kernel.host.engine.connect() as conn:
            return (await conn.execute(query, {"a": account_id, "now": self.kernel.clock()})).first() is not None

    def stripe_test_mode(self) -> bool:
        """Whether a purchase here can be anything but real money: Stripe's public test card pays for free, so a purchase gives its
        credits but raises no day limit and unlocks no live agent and no developer API, which all spend real model money. Only a live key
        lifts this (fails closed: a blank key after a bad restart is not live); no key with a gateway handed in is a test's own fake. The
        key is only compared here, never logged."""
        key = self.service.config.secret_key() or ""
        return not key.startswith(_STRIPE_LIVE_KEYS) if key else self.service._gateway is None

    async def _on_threshold(self, event: Any) -> None:
        """The 80% and 100% notice (decision 7; review round 1, finding 3): one log line, the account id and the threshold, never an
        email or any secret. Until email exists the owner sees the same fact in the Studio (the credits chip and the billing page)."""
        logger.info("billing: account %s used %s%% of its monthly allowance", event.account_id, round(float(event.data.get("threshold", 0)) * 100))

    async def _on_event(self, event: Any) -> None:
        if event.account_id is not None:
            await self._sync_quietly(event.account_id)

    async def _sync_quietly(self, account_id: str) -> None:
        try:
            await self.sync_subscribed(account_id)
        except Exception as error:  # noqa: BLE001 - a hook never breaks billing; the nightly reconcile heals it
            logger.warning("billing: moving an account on or off the paid plan failed (%s); the reconcile will retry",
                           type(error).__name__)

    async def reconcile(self) -> int:
        """The library's Stripe reconcile (heals a missed webhook), then every account with a subscription, and every account on the
        subscribed list, is set to what its subscription says. Returns how many accounts were looked at."""
        with contextlib.suppress(Exception):   # Stripe unreachable or not configured: the local state is still reconciled below
            await self.service.reconcile_all()
        async with self.kernel.host.units(Scope.system(self.client_id)) as uow:
            accounts = {row[0] for row in (await uow.session.execute(
                text("SELECT DISTINCT account_id FROM bk_subscriptions UNION SELECT DISTINCT account_id FROM bk_grants "
                     "WHERE kind = 'purchase' AND voided_at IS NULL AND remaining > 0"))).all()}
            saved = await read_caps(uow, self.client_id)
        accounts |= {account_of(name) for name in (() if saved is None else saved.subscribed_accounts)}
        for account in sorted(accounts):
            await self._sync_quietly(account)
        return len(accounts)

    async def seed(self) -> None:
        """The Black Friday 2026 draft (decision 12), made once and inactive: nothing happens when a campaign of that name exists."""
        growth = self.service.growth
        if any(campaign.name == BLACK_FRIDAY["name"] for campaign in await growth.list_campaigns()):
            return
        await growth.create_campaign(**BLACK_FRIDAY)
        logger.info("billing: the draft campaign %r was made (inactive)", BLACK_FRIDAY["name"])

    # --- wiring ------------------------------------------------------------------------------------------------------

    def attach(self) -> None:
        """Set the charge and the gate on the kernel's one `Budget`, register the subscription hooks, the team-join rule and the
        credits the usage rollups show (`credits_billed`), and make `kernel._billing` (read by Go live and the developer keys)."""
        budget = self.kernel.budget
        budget._settlement_observer = self.observe
        budget._start_gate = self.gate_run
        set_team_join_rule(self.kernel, self.team_join_rule)
        self._usage = report_credits_with(budget, self.credits_billed)   # the Usage view's credits (usage_ledger.py)
        for name in _SUBSCRIPTION_EVENTS:
            self.service.on(name, self._on_event)
        self.service.on("usage.threshold", self._on_threshold)
        object.__setattr__(self.kernel, "_billing", self)

    async def start(self) -> None:
        """Everything that happens once, at the host's start: the draft campaign, the reconcile and a first sweep. Each is
        guarded: billing that cannot reach Stripe must not stop the host."""
        for step in (self.seed, self.reconcile, self.sweep):
            try:
                await step()
            except Exception as error:  # noqa: BLE001
                logger.warning("billing: start-up step %s failed (%s)", step.__name__, type(error).__name__)

    async def run(self, stop: asyncio.Event, *, every_s: float = SWEEP_EVERY_S, reconcile_every_s: float = RECONCILE_EVERY_S) -> None:
        """The loop of `serve`: the sweep every `every_s`, the reconcile every `reconcile_every_s`, until `stop`."""
        await self.start()
        elapsed = 0.0
        while not stop.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), every_s)
            if stop.is_set():
                break
            elapsed += every_s
            try:
                await self.sweep()
                if elapsed >= reconcile_every_s:
                    elapsed = 0.0
                    await self.reconcile()
            except Exception as error:  # noqa: BLE001
                logger.warning("billing: a sweep failed (%s)", type(error).__name__)


# --- Stripe Managed Payments ------------------------------------------------------------------------------------------


# async; only the Checkout Session (`billingkit sync-stripe` runs outside this host, so tax codes and tax behaviour are an ops step); the switch
# is an environment variable, because with it on and the Dashboard's setting off Stripe refuses every Checkout.
MANAGED_PAYMENTS_VAR = "AGENTOGAMI_STRIPE_MANAGED_PAYMENTS"
_MANAGED_MIN_API_VERSION = "2025-03-31"
_MANAGED_FORBIDDEN = ("adaptive_pricing", "automatic_tax", "tax_id_collection", "subscription_data.default_tax_rates", "payment_method_configuration",
                      "payment_method_types", "excluded_payment_method_types", "customer_update.name", "customer_update.address",
                      "subscription_data.invoice_settings", "invoice_creation", "statement_descriptor_suffix",
                      "payment_intent_data.statement_descriptor", "payment_intent_data.statement_descriptor_suffix",
                      "payment_intent_data.receipt_email", "shipping_address_collection", "shipping_options", "payment_intent_data.shipping",
                      "payment_intent_data.application_fee_amount", "payment_intent_data.on_behalf_of", "payment_intent_data.transfer_data",
                      "subscription_data.application_fee_percent", "subscription_data.on_behalf_of", "subscription_data.transfer_data")


def _drop_path(params: dict[str, Any], path: str) -> None:
    head, _, rest = path.partition(".")
    if head not in params:
        return
    if not rest:
        del params[head]
    elif isinstance(params[head], dict):
        _drop_path(params[head], rest)
        if not params[head]:
            del params[head]


def managed_checkout_params(params: Mapping[str, Any]) -> dict[str, Any]:
    """A Checkout Session's parameters with Managed Payments on: Stripe, as seller of record, sets the tax itself and refuses the listed ones."""
    out = copy.deepcopy(dict(params))
    for path in _MANAGED_FORBIDDEN:
        _drop_path(out, path)
    out["managed_payments"] = {"enabled": True}
    return out


class ManagedGateway:
    """billingkit's Stripe gateway, every call passed straight through but a new Checkout Session."""

    def __init__(self, gateway: Any) -> None:
        self._gateway = gateway

    def __getattr__(self, name: str) -> Any:
        return getattr(self._gateway, name)

    async def create_checkout_session(self, params: dict[str, Any], *, idempotency_key: str | None = None) -> dict[str, Any]:
        return await self._gateway.create_checkout_session(managed_checkout_params(params), idempotency_key=idempotency_key)


def billing_for(kernel: Any, environ: Mapping[str, str] | None = None, *, gateway: Any = None, clock: Callable[[], datetime] | None = None
                ) -> Billing | None:
    """The platform's billing, or `None` unless `AGENTOGAMI_BILLING_CONFIG` names a file (B1). `gateway` and `clock` are a test's
    (`billingkit.testing.AsyncFakeStripe` and `FakeClock.now`); the library's own Stripe gateway is built on first use."""
    environment = os.environ if environ is None else environ
    path = environment.get(CONFIG_VAR, "").strip()
    if not path:
        return None
    from billingkit import create_async_billing

    service = create_async_billing(Path(path), engine=kernel.host.engine, gateway=gateway, clock=clock)
    if environment.get(MANAGED_PAYMENTS_VAR, "").strip() == "1":
        import stripe

        if str(stripe.api_version)[:10] < _MANAGED_MIN_API_VERSION:   # versions start with their date; a lower one would refuse every Checkout
            raise RuntimeError(f"Managed Payments needs Stripe API version {_MANAGED_MIN_API_VERSION} or later")
        if gateway is not None or service.config.secret_key():   # no key: billing runs without Stripe, and a Checkout says so itself
            service._gateway = ManagedGateway(service.gateway)
    return Billing(service, kernel)


# --- HTTP (B6) ---------------------------------------------------------------------------------------------------------------


def billing_routers(billing: Billing, authenticator: Any, *, public_origin: str | None = None
                    ) -> list[tuple[APIRouter, list[Any]]]:
    """The routers of `/api/billing/*` (B6): the library's customer and growth routes behind our session authentication, and the
    webhook, which has no session (Stripe's signature is the whole proof; a bad one is 400 and nothing is written).

    - `current_account` is our bearer principal as `AccountRef("acct:<tenant>", email)`; no session is 401.
    - `require_admin` is the deployment operator of `admin_routes` (a non-operator, or an operator of another account, is 404).
    - Every unsafe method keeps our Origin rule: a cookie session already needs the exact `public_origin` (`GoogleSignIn.authenticate`);
      beyond that, any `Origin` another site sent is 403, and the public `POST /referrals/click` needs ours.
    - `GET /plans` and `GET /offers` are public."""
    from billingkit.contrib import AccountRef
    from billingkit.contrib.fastapi import billing_router, growth_router
    from billingkit.errors import WebhookSignatureError

    from agentogami.hosts.api import admin_bearer, bearer

    session = bearer(authenticator)
    operator_session = admin_bearer(authenticator)
    expected = (public_origin or getattr(getattr(authenticator, "google", None), "public_origin", None)
                or os.environ.get("AGENTOGAMI_PUBLIC_URL") or None)

    def email_of(request: Request) -> str | None:
        return billing_email(request, authenticator)   # the account owner's, never a team builder's (hosts/billing_port.py)

    async def current_account(request: Request, principal: Annotated[Principal, Depends(session)]) -> Any:
        if not await billing.welcome(principal.tenant_id):
            raise HTTPException(503, detail={"code": "billing_unavailable", "message": BILLING_BUSY})   # not a balance of 0
        return AccountRef(account_of(principal.tenant_id), email_of(request))

    async def optional_account(request: Request) -> Any:
        try:
            principal = await session(request)
        except HTTPException:
            return None
        await billing.welcome(principal.tenant_id)
        return AccountRef(account_of(principal.tenant_id), email_of(request))

    async def require_admin(principal: Annotated[Principal, Depends(operator_session)]) -> Principal:
        if OPERATOR_SCOPE not in principal.scopes or principal.tenant_id != principal.client_id:
            raise HTTPException(404, "Not Found")   # What a caller may not see reads as not found
        return principal

    def ours(origin: str, request: Request) -> bool:
        """Whether `origin` is this site: exactly `public_origin` (scheme, host, port) when one is configured, else the same host name
        as the request's own (the developer gateway's rule, `developer_gateway.py`)."""
        try:
            parts = urlsplit(origin)
        except ValueError:
            return False
        if expected:
            want = urlsplit(expected)
            return (parts.scheme, parts.hostname, parts.port or _PORTS.get(parts.scheme)) == (
                want.scheme, want.hostname, want.port or _PORTS.get(want.scheme))
        return bool(parts.hostname) and parts.hostname == request.url.hostname

    async def same_origin(request: Request) -> None:
        if request.method in ("GET", "HEAD", "OPTIONS"):
            return
        origin = request.headers.get("origin")
        if origin is not None and not ours(origin, request):
            raise HTTPException(403, "cross-site request refused")
        if request.url.path.endswith("/referrals/click"):
            if origin is None:
                raise HTTPException(403, "cross-site request refused")   # the one public POST: only the Studio's own page calls it
            address = client_address(request, trusted_proxy=trust_proxy())
            if not billing.click_limiter.allow(address):
                logger.warning("billing: referral clicks from one address were limited")   # a fixed line: no address, no code
                raise HTTPException(429, "too many requests", headers={"Retry-After": str(billing.click_limiter.retry_after(address))})

    customer = billing_router(billing.service, current_account, prefix="/api/billing", include_webhook=False)
    growth = growth_router(billing.service, current_account, require_admin, prefix="/api/billing", get_optional_account=optional_account)
    hook = APIRouter(prefix="/api/billing")

    @hook.post("/webhook", include_in_schema=False)
    async def webhook(request: Request) -> JSONResponse:
        payload = await request.body()
        try:
            result = await billing.service.handle_webhook(payload, request.headers.get("stripe-signature"))
        except WebhookSignatureError:
            logger.warning("billing: a webhook with a bad or missing signature was refused")
            return JSONResponse({"error": "invalid_signature", "message": "Invalid Stripe webhook signature."}, status_code=400)
        return JSONResponse({"received": True, "result": result.result})

    return [(customer, [Depends(same_origin)]), (growth, [Depends(same_origin)]), (hook, [])]


def mount_billing(app: Any, billing: Billing, authenticator: Any, *, public_origin: str | None = None) -> None:
    """`/api/billing/*` on `app` (`billing_routers`), the Origin rule on everything but the webhook. Also the library's error handler and
    `app.state.billing`. A team builder may read the balance (`create_app` opens `team_roles.BILLING_BUILDER_ROUTES` for any billing);
    every other billing route is the owner's."""
    for router, dependencies in billing_routers(billing, authenticator, public_origin=public_origin):
        app.include_router(router, dependencies=dependencies)
    for error_type, handler in billing_error_handlers().items():
        app.add_exception_handler(error_type, handler)
    app.state.billing = billing


def billing_error_handlers() -> dict[type, Callable[..., Awaitable[JSONResponse]]]:
    """The exception handlers of a host with billing: the library's errors as its own JSON (402, 403, 409), and our `StartRefused`
    is the host's always (hosts/api.py)."""
    from billingkit.errors import BillingError

    async def handler(request: Request, exc: BillingError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content=exc.to_dict())

    return {BillingError: handler}
