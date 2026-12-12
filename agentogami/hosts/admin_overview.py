"""The operator's Overview page, server side: `GET /api/admin/overview?days=7|30`. One read-only answer about how the platform runs, from
records that already exist; it adds no tracking and no table.

It sits behind the same gate as the other `/api/admin` reads (the deployment's operator: `admin_routes.deployment_operator`), and is on the
operator-only list of `hosts/team_roles.py`, so a team builder is refused 403 `owner_only` and a team member 403 `member`. The module is
mounted only on a host with the product layer (Studio's backend), so a served agent never loads it
(`tests/hosts/test_served_host_modules.py`). Nothing in the brain or in a capability imports it.

| Block | What | Where it is read |
|---|---|---|
| `now` | health, version and which optional features are set up (`admin_system.system_view`), the deployer (`up`, `down`, `none`), live agents, how many it can serve in all, `keys_missing` | the host, the spool's heartbeat and `state/<workspace>.json` files |
| `runs` | root runs in the window; failed and ended on a limit (in the window and in the last 24 hours); a limit's code, and a failure's reason (its `run.failed` event's fixed code, else the error's class name, counted under one code of `FAILURE_REASONS` when it names one); root runs not finished | `runs`, `outbox_events` |
| `spend` | per UTC day and model, the settled `actual` of the deployment's currency; the window's total; other currencies apart; the cache-read share of the chat calls' input tokens | `reservations`, `outbox_events` |
| `parts` | attempts and tokens per category (the platform's own brain and tests, live agents, knowledge embeddings, rerank) | `usage_daily_rollups` |
| `models` | per chat model: calls, the ones that failed, the ones that were a fallback, the median and 95th percentile of the first word and of the whole call | `reservations`, `outbox_events` |
| `accounts` | new accounts (open sign-ups apart), accounts with a root run, the ten that spent most (account id and amount), accounts at 80% or more of today's cap, accounts stopped at it, the unpaid accounts that spent today (how many, how much) | `google_invites`, `runs`, `reservations`, `budget_scopes` |
| `now.spend_today` | today's spend against the platform-wide daily limit and its state (`normal`, `warning`, `reached`, `off`): the brake's own `deployment` row, settled plus held; read on every request, never from the cache | `budget_scopes` |
| `now.live_capacity` | live agents against how many the deployer can serve in all, and its state (`normal`, `warning` from the same 80% mark, `reached`, `off` when either is unknown) | the spool, as `now` |

**How the numbers are made** are the appliance console's (`hosts/console.py`), over the whole client instead of one account:

- A model call is a reservation whose purpose is `main`, `retry`, `fallback` or `output_retry` and whose role is not `embedding`; each retry or
  backup is its own reservation. Spend is the settled reservations' `actual` in the deployment's currency, every purpose (a child run's
  allowance settles at zero, so nothing is counted twice). An amount in another currency is never added in: its code is listed apart.
  The spend is read from the reservations, not from the events, so a run whose events were erased keeps its spend and its calls.
- A call failed when it settled at zero with a reason (`settled_zero` on its `attempt.settled` event) or when its hold was never settled and
  is older than an hour. A fresh hold is a call in flight, not a failure.
- Times come from the settlement's own `timing` (`first_word_ms` for a streamed call, `total_ms` for every call that measured one); a call
  without one is left out of its percentile, never counted as zero.
- Tokens are each chat call's `attempt.settled` usage; `input_tokens` counts the cache reads inside it (as the SDKs report them), so the
  share is cache reads over input.
- Days are UTC days, today included: the window starts at midnight UTC `days - 1` days ago, so a 7-day chart has seven bars.
- The page names accounts by id and holds counts and amounts only: no prompt, message, name or address of anyone, and no key or secret.

**Bounded reads.** Every query is bounded by the window on a time column that has an index (`ix_runs_client_created`,
`ix_reservations_client_created`, `ix_outbox_events_settled_created`, `ix_usage_daily_rollups_client_day`,
`ix_budget_scopes_kind_period`: migration 0068), so the cost follows the window, not the number of agents or accounts ever made. The
whole answer is cached for a minute per client and window in this process, except `now.spend_today`: one read by a primary key on every request, so a
warning is never a minute late. `GET /api/admin/spend-today` returns that block alone, for the operator marks in Studio's shell, with
the `now.live_capacity` block beside it as `live_capacity` (the spool read, cached a minute like the page).

Parameters (`docs/REFERENCE-PARAMETERS.md`, "Operator overview"): the windows, the cache, the top ten, the 80% mark, the hour after which an
unsettled hold counts as a failure, and how many agent states one read looks at.
"""

import asyncio
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Final

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import BigInteger, Date, Float, and_, cast, func, select

from agentogami.contracts import TERMINAL_RUN_STATUSES, EventType, Scope
from agentogami.hosts.console import MODEL_PURPOSES
from agentogami.hosts.golive_spool import DEPLOYER_FILE, STATE, WORKSPACE, ServeState, deployer_alive, read_json, read_reply
from agentogami.hosts.open_signup import INVITED_BY as OPEN_SIGNUP
from agentogami.kernel.state import CLIENT_WIDE_TENANT, tables
from agentogami.kernel.state.repositories import in_scope

if TYPE_CHECKING:
    from agentogami.contracts import Principal
    from agentogami.hosts.auth import Authenticator
    from agentogami.hosts.wiring import Kernel

__all__ = ["FAILURE_REASONS", "OverviewCache", "failure_reason", "live_capacity", "mount_overview", "read_overview", "spool_view"]

logger = logging.getLogger(__name__)

# docs/REFERENCE-PARAMETERS.md, "Operator overview".
WINDOWS: Final = (7, 30)                # NET-NEW: the two windows the page offers, in days
LAST_DAY_HOURS: Final = 24              # NET-NEW: "failed runs (24 h)"
CACHE_S: Final = 60.0                   # NET-NEW: the answer is cached a minute per client and window
TOP_ACCOUNTS: Final = 10                # OBSERVED: console.TOP_CONVERSATIONS
NEAR_CAP_PERCENT: Final = 80            # NET-NEW: an account is "near its cap" at 80% of today's day cap
STALE_HOLD_S: Final = 3600              # NET-NEW: a hold unsettled for an hour is a call that failed, not one in flight
LIVE_SCAN_MAX: Final = 1_000            # NET-NEW: at most this many agent states are read for the live count
CATEGORIES: Final = ("brain_eval", "agent_llm", "embedding", "rerank", "tool")   # the order of "where it went"

R, RES, OUT, BUD, INVITES = tables.runs, tables.reservations, tables.outbox_events, tables.budget_scopes, tables.google_invites
_FAILED_RUN, _NO_CODE = "failed", "unknown"
# A recorded failure is a fixed reason code or an error's class name (`RunFailedPayload`); anything else is shown as unknown.
_FAILURE_CODE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,79}")
# The one closed list of failure reasons the Overview names (Studio has words for each, in every language). A run's `run.failed`
# event carries the registry's fixed code when the error named one, else the error's class name: the class names below are the
# same reasons and are counted under their code, so one reason is never listed twice. Any other name is passed on as it is.
FAILURE_REASONS: Final = frozenset({
    "provider_auth", "provider_policy", "provider_unavailable", "provider_error", "byok_key_unavailable", "model_settings_refused",
    "pending_calls", "secret_unavailable", "model_answer_unusable", "volatile_state_failed", "guard_refused", "context_too_long",
    "settings_refused"})
_FAILURE_NAMES: Final = {
    "Transient": "provider_unavailable",            # the gateway's retries ran out
    "Fatal": "provider_error",                      # the provider refused the request for a reason without a code of its own
    "ByokKeyUnavailable": "byok_key_unavailable",
    "SecretUnavailable": "secret_unavailable",
    "UnexpectedModelBehavior": "model_answer_unusable",
    "VolatileStateFailed": "volatile_state_failed",
    "GuardViolation": "guard_refused",
    "ContextExhausted": "context_too_long",
    "SpecRejected": "settings_refused",
}


def failure_reason(recorded: object) -> str:
    """The reason a failed run is counted under: a code of `FAILURE_REASONS`, else the recorded name as it is (a well-formed name
    only), else `unknown`."""
    if not isinstance(recorded, str) or not _FAILURE_CODE.fullmatch(recorded):
        return _NO_CODE
    return recorded if recorded in FAILURE_REASONS else _FAILURE_NAMES.get(recorded, recorded)


def _money(rows, currency: str | None) -> tuple[str | None, list[str]]:
    """The deployment's currency (the spec's budget currency, else the one most calls were in) and the others seen (`console._money`)."""
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.currency] = counts.get(row.currency, 0) + int(row.n)
    main = currency if currency is not None else (min(counts, key=lambda c: (-counts[c], c)) if counts else None)
    return main, sorted(c for c in counts if c != main)


def _ms(value: Any) -> int | None:
    return None if value is None else round(float(value))


def _usage(key: str):
    return func.coalesce(func.sum(OUT.c.payload["usage"][key].astext.cast(BigInteger)), 0)


def window_start(now: datetime, days: int) -> datetime:
    """Midnight UTC of the first of the `days` UTC days that end with today."""
    today = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return today - timedelta(days=days - 1)


# --- the database's side --------------------------------------------------------------------------------------------------------

async def read_overview(session, scope: Scope, *, now: datetime, days: int, currency: str | None,
                        paid_accounts: frozenset[str] = frozenset()) -> dict[str, Any]:
    """The runs, spend, parts, models and accounts blocks of the last `days` UTC days up to `now`, over every account of the client in
    `scope` (the module docstring). `currency` is the spec's budget currency (None: the one most calls were in); `paid_accounts` are the accounts on the paid cap (see
    `paid_accounts()`), the others with a day row today are the unpaid ones."""
    since, last_day = window_start(now, days), now - timedelta(hours=LAST_DAY_HOURS)
    return {
        "window": {"since": since.isoformat(), "until": now.isoformat(), "days": days},
        "runs": await _runs(session, scope, since, now, last_day),
        **await _calls(session, scope, since, now, days, currency),
        "parts": await _parts(session, scope, since, now),
        "accounts": await _accounts(session, scope, since, now, await _top_accounts(session, scope, since, now, currency), currency, paid_accounts),
    }


async def _runs(session, scope: Scope, since: datetime, now: datetime, last_day: datetime) -> dict[str, Any]:
    roots = (*in_scope(R, scope), R.c.run_id == R.c.root_run_id, R.c.created_at >= since, R.c.created_at < now)
    code = func.coalesce(R.c.limit_reason, R.c.stop_reason)
    rows = (await session.execute(
        select(R.c.status, code.label("code"), func.count().label("n"), func.count().filter(R.c.created_at >= last_day).label("n24"))
        .where(*roots).group_by(R.c.status, "code"))).all()
    total = sum(int(r.n) for r in rows)
    failed, limited = [r for r in rows if r.status == _FAILED_RUN], [r for r in rows if r.status == "limit_reached"]

    def by_code(kind) -> dict[str, int]:
        found: dict[str, int] = {}
        for row in kind:
            found[row.code or _NO_CODE] = found.get(row.code or _NO_CODE, 0) + int(row.n)
        return dict(sorted(found.items(), key=lambda item: (-item[1], item[0])))

    # A failed run's reason is not on its row (`limit_reason` and `stop_reason` are a limit's): it is on its `run.failed` event, the
    # registry's fixed code when the error named one, else the error's class name. Read through the event's (run_id, seq) index, for
    # the window's failed roots only; a run whose events were erased is `unknown`.
    failure = func.coalesce(OUT.c.payload["reason"].astext, OUT.c.payload["error"].astext)
    failures = (await session.execute(
        select(failure.label("code"), func.count(func.distinct(R.c.run_id)).label("n"),
               func.count(func.distinct(R.c.run_id)).filter(R.c.created_at >= last_day).label("n24"))
        .select_from(R.outerjoin(OUT, and_(OUT.c.run_id == R.c.run_id, OUT.c.client_id == R.c.client_id,
                                           OUT.c.tenant_id == R.c.tenant_id, OUT.c.type == EventType.RUN_FAILED.value)))
        .where(*roots, R.c.status == _FAILED_RUN).group_by("code"))).all()
    failed_by_reason: dict[str, int] = {}
    for row in failures:
        code = failure_reason(row.code)
        failed_by_reason[code] = failed_by_reason.get(code, 0) + int(row.n)

    # Not finished now, looking back at most the longest window: a run that has been open for longer is the scanner's to end.
    open_since = now - timedelta(days=max(WINDOWS))
    in_flight = (await session.execute(select(func.count()).where(
        *in_scope(R, scope), R.c.run_id == R.c.root_run_id, R.c.created_at >= open_since, R.c.created_at < now,
        R.c.status.notin_([status.value for status in TERMINAL_RUN_STATUSES])))).scalar()
    return {"total": total, "failed": sum(int(r.n) for r in failed), "failed_24h": sum(int(r.n24) for r in failed),
            "limited": sum(int(r.n) for r in limited), "limited_24h": sum(int(r.n24) for r in limited),
            "failed_by_reason": dict(sorted(failed_by_reason.items(), key=lambda item: (-item[1], item[0]))),
            "limited_by_reason": by_code(limited), "in_flight": int(in_flight or 0)}


async def _calls(session, scope: Scope, since: datetime, now: datetime, days: int, currency: str | None) -> dict[str, Any]:
    """The `spend` and `models` blocks: one grouped read of the reservations and one of their settlement events."""
    in_window = (*in_scope(RES, scope), RES.c.created_at >= since, RES.c.created_at < now)
    day = cast(func.timezone("UTC", RES.c.created_at), Date).label("day")
    stale = (RES.c.created_at < now - timedelta(seconds=STALE_HOLD_S)).label("stale")
    rows = (await session.execute(
        select(day, RES.c.model, RES.c.role, RES.c.purpose, RES.c.currency, RES.c.status, stale, func.count().label("n"),
               func.coalesce(func.sum(RES.c.actual), 0).label("actual"))
        .where(*in_window).group_by("day", RES.c.model, RES.c.role, RES.c.purpose, RES.c.currency, RES.c.status, "stale"))).all()
    main, others = _money(rows, currency)

    per_day: dict[date, dict[str | None, int]] = {}
    models: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.status == "settled" and row.currency == main and int(row.actual):
            per_day.setdefault(row.day, {})[row.model] = per_day.get(row.day, {}).get(row.model, 0) + int(row.actual)
        if row.purpose in MODEL_PURPOSES and row.role != "embedding" and row.model is not None:
            entry = models.setdefault(row.model, {"model": row.model, "calls": 0, "failed": 0, "fallback": 0})
            entry["calls"] += int(row.n)
            entry["fallback"] += int(row.n) if row.purpose == "fallback" else 0
            entry["failed"] += int(row.n) if row.status == "held" and row.stale else 0     # held for an hour: its outcome never came

    first_day = since.date()
    daily = []
    for offset in range(days):
        at = first_day + timedelta(days=offset)
        parts = sorted(per_day.get(at, {}).items(), key=lambda item: (-item[1], item[0] is None, item[0] or ""))
        daily.append({"day": at.isoformat(), "cost": sum(cost for _, cost in parts),
                      "by_model": [{"model": model, "cost": cost} for model, cost in parts]})

    # A settlement is written after its reservation, so the reservation's window bounds both; the lower bound on the event lets the
    # settled-events index serve the read.
    settled = (*in_scope(OUT, scope), OUT.c.type == EventType.ATTEMPT_SETTLED.value, OUT.c.created_at >= since,
               RES.c.created_at >= since, RES.c.created_at < now)
    first_word = OUT.c.payload[("timing", "first_word_ms")].astext.cast(Float)
    total_ms = OUT.c.payload[("timing", "total_ms")].astext.cast(Float)
    timed = (await session.execute(
        select(RES.c.model, func.count().filter(OUT.c.payload["settled_zero"].astext.isnot(None)).label("zero"),
               func.percentile_cont(0.5).within_group(first_word).label("fw50"),
               func.percentile_cont(0.95).within_group(first_word).label("fw95"),
               func.percentile_cont(0.5).within_group(total_ms).label("t50"),
               func.percentile_cont(0.95).within_group(total_ms).label("t95"),
               _usage("input_tokens").label("input"), _usage("cache_read_tokens").label("cache_read"))
        .select_from(OUT.join(RES, and_(OUT.c.attempt_id == RES.c.attempt_id, OUT.c.client_id == RES.c.client_id,
                                        OUT.c.tenant_id == RES.c.tenant_id)))
        .where(*settled, RES.c.purpose.in_(MODEL_PURPOSES), func.coalesce(RES.c.role, "") != "embedding", RES.c.model.isnot(None))
        .group_by(RES.c.model))).all()
    input_tokens = cache_read = 0
    for row in timed:
        entry = models.setdefault(row.model, {"model": row.model, "calls": 0, "failed": 0, "fallback": 0})
        entry["failed"] += int(row.zero)
        entry["first_word_ms"] = {"p50": _ms(row.fw50), "p95": _ms(row.fw95)}
        entry["total_ms"] = {"p50": _ms(row.t50), "p95": _ms(row.t95)}
        input_tokens, cache_read = input_tokens + int(row.input), cache_read + int(row.cache_read)
    for entry in models.values():
        entry.setdefault("first_word_ms", {"p50": None, "p95": None})
        entry.setdefault("total_ms", {"p50": None, "p95": None})
    return {
        "spend": {"currency": main, "other_currencies": others, "total": sum(d["cost"] for d in daily), "daily": daily,
                  "input_tokens": input_tokens, "cache_read_tokens": cache_read,
                  "cache_read_share": round(cache_read / input_tokens, 4) if input_tokens else None},
        "models": sorted(models.values(), key=lambda m: (-m["calls"], m["model"])),
    }


async def _parts(session, scope: Scope, since: datetime, now: datetime) -> list[dict[str, Any]]:
    from agentogami.hosts.usage_ledger import usage_daily_rollups as U

    rows = (await session.execute(
        select(U.c.category, func.coalesce(func.sum(U.c.attempt_count), 0).label("attempts"),
               func.coalesce(func.sum(U.c.input_tokens + U.c.output_tokens), 0).label("tokens"))
        .where(U.c.client_id == scope.client_id, U.c.day_utc >= since.date(), U.c.day_utc <= now.astimezone(timezone.utc).date())
        .group_by(U.c.category))).all()
    found = {row.category: row for row in rows}
    return [{"category": name, "attempts": int(found[name].attempts), "tokens": int(found[name].tokens)}
            for name in CATEGORIES if name in found]


async def _top_accounts(session, scope: Scope, since: datetime, now: datetime, currency: str | None) -> list[dict[str, Any]]:
    """The accounts that spent most in the window: account id and the settled amount in the deployment's currency."""
    rows = (await session.execute(select(RES.c.currency, func.count().label("n")).where(
        *in_scope(RES, scope), RES.c.created_at >= since, RES.c.created_at < now).group_by(RES.c.currency))).all()
    main, _ = _money(rows, currency)
    spent = func.coalesce(func.sum(RES.c.actual), 0)
    top = (await session.execute(
        select(RES.c.tenant_id, spent.label("spent")).where(
            *in_scope(RES, scope), RES.c.created_at >= since, RES.c.created_at < now, RES.c.status == "settled",
            RES.c.currency == main).group_by(RES.c.tenant_id).having(spent > 0)
        .order_by(spent.desc(), RES.c.tenant_id).limit(TOP_ACCOUNTS))).all()
    return [{"account": row.tenant_id, "spend": int(row.spent)} for row in top]


async def _accounts(session, scope: Scope, since: datetime, now: datetime, top: list[dict[str, Any]], currency: str | None,
                    paid: frozenset[str]) -> dict[str, Any]:
    new = (await session.execute(select(
        func.count().label("new"), func.count().filter(INVITES.c.invited_by == OPEN_SIGNUP).label("open")).where(
        INVITES.c.client_id == scope.client_id, INVITES.c.invited_at >= since, INVITES.c.invited_at < now))).one()
    active = (await session.execute(select(func.count(func.distinct(R.c.tenant_id))).where(
        *in_scope(R, scope), R.c.run_id == R.c.root_run_id, R.c.created_at >= since, R.c.created_at < now))).scalar()
    # Today's day rows of the people, with the brake's own figure: settled plus held against the row's allowance. Bounded by the
    # day (`ix_budget_scopes_kind_period`), so the read follows today's active people, not everyone ever made.
    today = now.astimezone(timezone.utc).strftime("%Y-%m-%d")
    used = BUD.c.settled + BUD.c.held
    day = (BUD.c.client_id == scope.client_id, BUD.c.kind == "principal", BUD.c.period == today)
    if currency is not None:
        day = (*day, BUD.c.currency == currency)
    people = (await session.execute(select(
        func.count(func.distinct(BUD.c.tenant_id)).filter(BUD.c.allowance > 0, used * 100 >= BUD.c.allowance * NEAR_CAP_PERCENT).label("near"),
        func.count(func.distinct(BUD.c.tenant_id)).filter(BUD.c.allowance > 0, used >= BUD.c.allowance).label("stopped")).where(*day))).one()
    unpaid_where = (*day, used > 0, BUD.c.tenant_id.not_in(paid)) if paid else (*day, used > 0)
    unpaid = (await session.execute(select(func.count(func.distinct(BUD.c.tenant_id)).label("active"),
                                           func.coalesce(func.sum(used), 0).label("spent")).where(*unpaid_where))).one()
    return {"new": int(new.new), "open_signup": int(new.open), "active": int(active or 0), "near_cap": int(people.near or 0),
            "stopped": int(people.stopped or 0), "unpaid": {"active": int(unpaid.active), "spent": int(unpaid.spent)}, "top": top}


async def paid_accounts(uow, files: Any, *, client_id: str) -> frozenset[str]:
    """The accounts on the paid cap, as the brake reads them: the ones the operator put there by hand and the ones whose subscription is
    active (`kernel/budget/caps.py`). Everyone else with a day row is an unpaid (trial) account."""
    from agentogami.kernel.budget.caps import comped_accounts, read_caps

    saved = await read_caps(uow, client_id)
    return comped_accounts(files, saved) | frozenset(() if saved is None else saved.subscribed_accounts)


async def platform_today(uow, files: Any, *, client_id: str, now: datetime) -> dict[str, Any]:
    """Today's spend against the platform-wide daily limit: the budget brake's own row (`deployment`, today's UTC day), settled plus held
    against the row's allowance, the figure the brake compares. A day with no row yet is zero against the limit in force (the files' or the
    operator's saved one). `state`: `off` (no platform limit), `normal`, `warning` from `NEAR_CAP_PERCENT`, `reached` when the brake refuses
    (spent at or over the limit). One read by the row's primary key; the route calls it on every request, not through the cache."""
    row = (await uow.session.execute(select(BUD.c.settled, BUD.c.held, BUD.c.allowance, BUD.c.currency).where(
        BUD.c.client_id == client_id, BUD.c.tenant_id == CLIENT_WIDE_TENANT, BUD.c.kind == "deployment", BUD.c.key == client_id,
        BUD.c.period == now.astimezone(timezone.utc).strftime("%Y-%m-%d")))).first()
    if row is not None:
        spent, limit, currency = int(row.settled) + int(row.held), int(row.allowance), row.currency
    else:
        from agentogami.kernel.budget.caps import effective_allowances, read_caps

        cost = effective_allowances(files, await read_caps(uow, client_id)).deployment_day
        spent, limit, currency = 0, None if cost is None else cost.amount, None if cost is None else cost.currency
    if limit is None or limit <= 0:
        return {"currency": currency, "spent": spent, "limit": None, "percent": None, "state": "off"}
    state = "reached" if spent >= limit else "warning" if spent * 100 >= limit * NEAR_CAP_PERCENT else "normal"
    return {"currency": currency, "spent": spent, "limit": limit, "percent": spent * 100 // limit, "state": state}


# --- the deployer's side: heartbeat and agent states (files, read off the event loop) ----------------------------------------------

def live_capacity(view: dict[str, Any]) -> dict[str, Any]:
    """How full the deployer is (`spool_view`'s answer): live agents against how many it can serve in all (`capacity.slots`). `state`:
    `off` when either is unknown (no spool, an older deployer), `normal`, `warning` from `NEAR_CAP_PERCENT` (the money warning's mark),
    `reached` when every slot is taken (the next Go live has no room)."""
    live, room = view.get("live_agents"), (view.get("capacity") or {}).get("slots")
    if live is None or not room:
        return {"live": live, "slots": room, "percent": None, "state": "off"}
    state = "reached" if live >= room else "warning" if live * 100 >= room * NEAR_CAP_PERCENT else "normal"
    return {"live": live, "slots": room, "percent": live * 100 // room, "state": state}


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def spool_view(root: Path | None) -> dict[str, Any]:
    """The deployer as the spool shows it: `none` without a spool, `up` while its heartbeat is fresh, else `down`; how many agent states
    say `live` (at most `LIVE_SCAN_MAX` files are read); and how many agents the deployer can serve in all (`capacity`: the ports of its range, its /27 subnet blocks and the smaller of the two), from
    the heartbeat (an older deployer, or a malformed field, gives None)."""
    if root is None:
        return {"deployer": "none", "live_agents": None, "capacity": None}
    state = Path(root) / STATE
    beat = read_json(state / DEPLOYER_FILE) or {}
    ports, blocks = ((beat.get("capacity") or {}).get(key) if isinstance(beat.get("capacity"), dict) else None for key in ("ports", "blocks"))
    capacity = None if _count(ports) is None or _count(blocks) is None else {"ports": ports, "blocks": blocks, "slots": min(ports, blocks)}
    live = looked = 0
    try:
        with os.scandir(state) as entries:
            for entry in entries:
                name = entry.name
                if not name.endswith(".json") or WORKSPACE.fullmatch(name[:-5]) is None:
                    continue
                if looked >= LIVE_SCAN_MAX:
                    break
                looked += 1
                found = read_json(state / name)
                try:
                    served = read_reply(ServeState, found) if found else None
                except ValidationError:
                    continue
                live += 1 if served is not None and served.kind == "serve" and served.status == "live" else 0
    except OSError:
        pass
    return {"deployer": "up" if deployer_alive(state) else "down", "live_agents": live, "capacity": capacity}


def spool_root(request: Request) -> Path | None:
    """The spool (`AGENTOGAMI_GOLIVE_DIR`) as the host's Go live entry holds it, else as the environment names it."""
    live = getattr(request.app.state, "golive", None)
    root = getattr(live, "root", None) if live is not None else None
    if root is None and live is None:
        value = os.environ.get("AGENTOGAMI_GOLIVE_DIR") or None
        root = Path(value) if value else None
    return None if root is None else Path(root)


# --- the cache and the route --------------------------------------------------------------------------------------------------------

class OverviewCache:
    """The answer per key, kept `ttl_s` seconds in this process. Callers that arrive while it is being read wait for that one read; a failed
    read is not kept. At most one entry per key (two windows per client)."""

    def __init__(self, ttl_s: float = CACHE_S, clock: Callable[[], float] = time.monotonic) -> None:
        self.ttl_s, self._clock = ttl_s, clock
        self._kept: dict[Any, tuple[float, Any]] = {}
        self._locks: dict[Any, asyncio.Lock] = {}

    async def get(self, key: Any, make: Callable[[], Awaitable[Any]]) -> Any:
        found = self._kept.get(key)
        if found is not None and self._clock() < found[0]:
            return found[1]
        async with self._locks.setdefault(key, asyncio.Lock()):
            found = self._kept.get(key)
            if found is not None and self._clock() < found[0]:
                return found[1]
            value = await make()
            self._kept[key] = (self._clock() + self.ttl_s, value)
            return value


def mount_overview(router: APIRouter, kernel: "Kernel", authenticator: "Authenticator", owner: Any) -> None:
    cache = OverviewCache()

    async def now_block(request: Request) -> dict[str, Any]:
        from agentogami.hosts.admin_system import system_view

        system = await system_view(kernel, authenticator, request)
        beat = await asyncio.to_thread(spool_view, spool_root(request))
        return {"healthy": system["healthy"], "version": system["version"], "contracts_version": system["contracts_version"],
                "google_signin": system["google_signin"], "web_search": system["web_search"],
                "knowledge_embeddings": system["knowledge_embeddings"],
                # how many provider keys are missing: the provider keys page (`admin_system` gives it once that page exists), else None
                "keys_missing": system.get("keys_missing"), **beat, "live_capacity": live_capacity(beat)}

    async def files_of() -> Any:
        from agentogami.kernel.budget.scopes import PeriodAllowances

        budget = getattr(kernel, "budget", None)    # a stand-in kernel has no brake
        return budget.allowances if budget is not None else PeriodAllowances()

    async def today(principal: "Principal") -> dict[str, Any]:
        async with kernel.host.units(Scope.system(principal.client_id)) as uow:
            return await platform_today(uow, await files_of(), client_id=principal.client_id, now=kernel.clock())

    async def answer(principal: "Principal", request: Request, days: int) -> dict[str, Any]:
        async with kernel.host.units(Scope.system(principal.client_id)) as uow:
            paid = await paid_accounts(uow, await files_of(), client_id=principal.client_id)
            body = await read_overview(uow.session, uow.scope, now=kernel.clock(), days=days, currency=kernel.spec.budget.currency,
                                       paid_accounts=paid)
        return {"window": body.pop("window"), "now": {**await now_block(request), "runs_in_flight": body["runs"]["in_flight"],
                                                    "failed_24h": body["runs"]["failed_24h"]}, **body}

    @router.get("/overview")
    async def overview(principal: owner, request: Request, days: Annotated[str, Query()] = "7") -> JSONResponse:
        if days not in {str(window) for window in WINDOWS}:
            return JSONResponse({"detail": "days must be 7 or 30.", "code": "days"}, status_code=422, headers={"Cache-Control": "no-store"})
        window = int(days)
        body = await cache.get((principal.client_id, window), lambda: answer(principal, request, window))
        # The platform's day is the one block read on every request, never from the cache: a warning that comes a minute late is a limit
        # already reached. It is one read by a primary key.
        body = {**body, "now": {**body["now"], "spend_today": await today(principal)}}
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    room = OverviewCache()

    @router.get("/spend-today")
    async def spend_today(principal: owner, request: Request) -> JSONResponse:
        """The platform's day (`platform_today`) and the deployer's room (`live_capacity`): what Studio's operator marks poll, without
        the page's heavier read. The day is read on every request; the room's spool read is cached a minute, as the page's."""
        async def read_room() -> dict[str, Any]:
            return live_capacity(await asyncio.to_thread(spool_view, spool_root(request)))

        return JSONResponse({**await today(principal), "live_capacity": await room.get(principal.client_id, read_room)},
                            headers={"Cache-Control": "no-store"})
