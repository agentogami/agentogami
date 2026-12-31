"""The agent appliance's console reads (Docker feature step 5; the design doc's build plan row 5, "Read APIs for the
ten screens; the owner-only event stream"; proposed): what the owner's dashboard shows, read from the records the
kernel already writes. It adds read views, never new tracking; it writes only the owner's own acts: a backup, a restore asked
for, and the owner's flag of an answer (through the feedback rows' own writer).

On only with owner access (`AGENTOGAMI_OWNER_ACCESS`, `owner_access.py`). Every route is the owner's alone: a request
that carries an `Authorization` header (an owner API key, a widget visitor's token, a staff token) is 404, as a route
that is not there (what a caller may not see reads as not found); a request with no owner session is 401.
Every query reads the owner's own client and tenant (`scope_of`), the account the appliance's visitors and keys belong
to; the deployment's day budget row is the client's (`CLIENT_WIDE_TENANT`).

| Route, under `/api/owner/console` | What |
|---|---|
| `GET /overview?hours=24&tz=UTC` | runs, conversations, people (distinct visitors and API keys), model calls, tokens and cost of the last `hours`, by bucket; today's budget; what needs the owner; ratings; the newest events and the stream's cursor |
| `GET /usage?days=30&tz=UTC` | per local day; by model (with latency), role, purpose and channel; cache savings; the month's forecast; the costliest conversations |
| `GET /usage.csv?days=30&tz=UTC` | the per-day rows as CSV |
| `GET /tools?days=30` | per tool: calls, reads by outcome, refusals, writes by status with their time; the approvals waiting, and the ones whose time ran out in the window; writes with an unknown outcome; the connection keys the agent needs and whether each is entered |
| `GET /runs/{run_id}` | one run tree's timeline: its events in order, each with its allowlisted facts |
| `GET /events` | the deployment's events as they are exported (server-sent events), from the cursor the overview gives |
| `GET /knowledge?days=30` | each index's embedding model, sources and chunks, the last load, the most cited sources |
| `GET /quality?days=30&tz=UTC` | ratings per local day, the down-rated and flagged answers with their quoted comments, the exported tests |
| `POST /flag` | the owner flags one finished answer, `{run_id, right_answer?}`; with a right answer it is a raised answer |
| `GET /flags` | the flagged and down-rated answers, one per answer, every text without names, emails and phone numbers |
| `GET /flags.jsonl` | the same as the raised-answers file the owner uploads in Studio (`capabilities/quality/raised_file.py`); nothing is sent from here |
| `GET /channels` | what the delivery file switches on: the chat page and widget (its key and sites), the API, the limits |
| `GET /system` | versions, the database and the volume, the backups, the last restore, the outbox's lag, whether the host serves |
| `POST /backups` | one backup of the agent's database, now, into the volume's `backups/` (step 8) |
| `GET /backups/{name}` | that file, so the owner can keep it elsewhere or move the agent to another server |
| `POST /restore` | ask for a backup to be put back: the agent stops and the supervisor restores it before it starts |

**How the numbers are made** (the design doc, "How the numbers are made"):

- A run is a root run (`run_id = root_run_id`); a conversation is a session; the channel is the session's: `widget:` the
  chat page and widget, `oai-` the OpenAI-compatible API, anything else the staff's own. This is `conversations.py`'s
  rule, read from the session name; the design doc says the run's principal, and a staff caller who names a session
  `widget:...` through `/api/sessions` is counted as the widget.
- A model call is a reservation whose purpose is `main`, `retry`, `fallback` or `output_retry`; each retry or backup is
  its own reservation, so they are counted apart. A call counts where it started (its reservation's `created_at`). A
  knowledge search's embedding is admitted as `main` of the role `embedding` and is not a model request on the run's cap
  (`gateway/embeddings.py`): it is counted apart, as `embedding_calls`, and its cost is in the cost.
- Cost is the settled reservations' `actual` (every purpose: a child run's allowance settles at zero, so nothing is
  counted twice), in integer micro-units of the deployment's currency. `held` is what calls in flight reserve now,
  whenever they started (a hold with an unknown outcome stays until it is settled), and `allocated_to_children` the
  capacity child runs still hold apart, which their own calls draw on. Amounts in another currency are never added in:
  they are listed apart (`other_currencies`).
- Tokens are each settled call's `attempt.settled` usage, joined to its reservation: `input` is the uncached input (the
  SDK counts cache reads and writes inside its input), then `cache_read`, `cache_write` and `output`.
- A call's time is its settlement's `created_at` minus its reservation's `created_at`. Its time to the first word is the
  gateway's own measure on the settlement (`timing.first_word_ms`: from the send to the first text or tool call; a streamed
  call only), and `first_word` counts only the calls that have one.
- Cache savings are cache-read tokens times the model's input price minus its cache-read price, from the deploy file's
  price rows (a model name two providers serve with different prices is left out, never guessed).
- Days and hours are the owner's (`tz`, an IANA name Postgres knows, checked against `pg_timezone_names`); the day
  budget is the kernel's UTC day.

**The event stream** tails `outbox_events` by `(exported_at, run_id, seq)`. The outbox relay is the one writer of
`exported_at` (one relay per client, under an advisory lock, `kernel/events/relay.py`), marking each batch in a short
transaction after the previous one committed, so `exported_at` only grows and a cursor read after a commit never misses a
later batch. An event appears once the relay has exported it (about a second after its commit). A cursor that does not
parse starts at the newest event, never an error (row 3).

A run with an erasure receipt, or of a retiring workspace, shows in no event read (`relay.servable`); its spend
stays in the sums, since it was spent.

**What an event shows**: its type, time, run, sequence, operation and attempt, its conversation's opaque handle
(`conversations.py`, the same keys, so it opens the conversation) and channel, and only the payload fields listed for
its type in `EVENT_FIELDS`, each a plain value: a model call's purpose, role, model, cost and token counts; a tool's
name and outcome; a policy refusal's fixed sentence. Never a message, a tool's arguments or result, or an error's text.

Benchmark: hermes-agent@0a374d16 hermes_cli/web_routers/analytics.py:get_usage_analytics (days clamped to 1-365, per
local calendar day, by model with the auxiliary calls folded in once) and agent/insights.py (top sessions, tool
breakdown); with changes: Postgres aggregates over the kernel's own records, the owner's IANA zone instead of the
server's, and a cost that is the settled ledger, never an estimate.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import csv
import io
import json
import logging
import re
import secrets
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import BigInteger, Float, and_, case, distinct, exists, func, literal, or_, select, text, tuple_
from starlette.exceptions import HTTPException

from agentogami.contracts import TERMINAL_RUN_STATUSES, EventType, NotFound, Principal, Scope
from agentogami.hosts.owner_access import product_name, same_origin
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.tenancy import CLIENT_WIDE_TENANT
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope

__all__ = ["EVENT_FIELDS", "MODEL_PURPOSES", "channels_of", "console_router", "read_knowledge", "read_overview",
           "read_quality", "read_run", "read_system", "read_tools", "read_usage"]

logger = logging.getLogger(__name__)

# docs/REFERENCE-PARAMETERS.md, "Agent appliance".
OVERVIEW_HOURS = 24
MAX_HOURS = 720  # 30 days of hourly buckets
USAGE_DAYS = 30
MAX_DAYS = 365  # Hermes's analytics clamp
HOURLY_UP_TO = 48  # a longer overview is bucketed by day
TOP_CONVERSATIONS = 10
LIST_LIMIT = 50  # approvals waiting, writes with an unknown outcome
RECENT_EVENTS = 20
TIMELINE_EVENTS = 2000
STREAM_PAGE = 500  # kernel/events/stream.py PAGE
STREAM_POLL_S = 1.0  # kernel/events/stream.py POLL_S, the relay's IDLE_S
HEARTBEAT_S = 15.0  # workspace_events.py HEARTBEAT_S
SOURCES_LIMIT = 200
RESTART_DELAY_S = 0.5  # model_portal.RESTART_DELAY_S: the 202 goes out before the host stops
LATENCY_BINS = 12  # one-second bins of a model call's time, the last holding every slower call
REVIEW_LIMIT = 50
# appliance.py _BACKUP_NAME, the supervisor's own backups (a test keeps the three equal; appliance_backup.py reads both
# kinds, and this is the one the supervisor writes).
BACKUP_NAME = r"^(\d{8}T\d{6}Z)-from-(.+)-to-(.+)\.dump$"

MODEL_PURPOSES = ("main", "retry", "fallback", "output_retry")
TOKEN_KINDS = ("input", "cache_read", "cache_write", "output")
# The payload fields an event may show, by type (the module docstring); every value must be a plain scalar, except a
# settled call's `usage`, whose token counts are copied one by one.
EVENT_FIELDS: dict[str, tuple[str, ...]] = {
    EventType.RUN_FAILED.value: ("error", "reason"),  # `reason` is a fixed code, set only for a named one
    EventType.RUN_LIMIT_REACHED.value: ("limit_reason",),
    EventType.ATTEMPT_ADMITTED.value: ("purpose", "role", "model"),
    EventType.ATTEMPT_SETTLED.value: ("actual", "currency"),
    EventType.BUDGET_OVERRUN.value: ("actual", "over", "currency"),
    EventType.LIMIT_REACHED.value: ("tool", "period", "laps"),
    EventType.TOOL_AUDITED.value: ("tool", "outcome"),
    EventType.TOOL_DENIED.value: ("tool", "reason", "kind", "counted"),
    EventType.APPROVAL_REQUESTED.value: ("approval_id",),
    EventType.APPROVAL_DECIDED.value: ("approval_id", "decision"),
    EventType.OPERATION_ADMITTED.value: ("tool",),
    EventType.OPERATION_ATTEMPT.value: ("tool",),
    EventType.OPERATION_OUTCOME.value: ("status", "kind"),
    EventType.CITATION_EMITTED.value: ("source_id", "source", "tool", "in_view"),
}
_USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
_TIMING_KEYS = ("first_event_ms", "first_word_ms", "total_ms")  # A settled call's times (`Budget.settle(timing=...)`)
_SCALARS = (str, int, float, bool, type(None))

R, RES, OUT = tables.runs, tables.reservations, tables.outbox_events
OPS, APR, MTC, BUD = tables.operations, tables.approvals, tables.message_tool_calls, tables.budget_scopes


# --- the pieces every read shares --------------------------------------------------------------------------------

def channel_of(session_id: str | None) -> str:
    if session_id is None:
        return "staff"
    if session_id.startswith("widget:"):
        return "widget"
    return "api" if session_id.startswith("oai-") else "staff"


def _channel(column):
    return case((column.like("widget:%"), literal("widget")), (column.like("oai-%"), literal("api")),
                else_=literal("staff"))


def _local(unit: str, tz: str, column):
    return func.date_trunc(unit, func.timezone(tz, column))


def _usage(key: str):
    return func.coalesce(func.sum(OUT.c.payload["usage"][key].astext.cast(BigInteger)), 0)


def _embedding():
    return func.coalesce(RES.c.role, "") == "embedding"


def _model_call():
    """The count of model calls: the model purposes, a knowledge search's embedding apart (the module docstring)."""
    return func.count().filter(and_(RES.c.purpose.in_(MODEL_PURPOSES), ~_embedding()))


async def _latency(session, scope: Scope, since: datetime, until: datetime) -> dict:
    """The time of the settled model calls that started in the window: the median and the 95th percentile, and how many
    took each second up to `LATENCY_BINS` (the last bin holds every slower call)."""
    took = (func.extract("epoch", OUT.c.created_at - RES.c.created_at) * 1000).cast(Float)
    where = (*in_scope(OUT, scope), OUT.c.type == EventType.ATTEMPT_SETTLED.value, RES.c.created_at >= since,
             RES.c.created_at < until, RES.c.purpose.in_(MODEL_PURPOSES), ~_embedding())
    middle = (await session.execute(select(
        func.percentile_cont(0.5).within_group(took).label("p50"),
        func.percentile_cont(0.95).within_group(took).label("p95")).select_from(_settled_join()).where(*where))).one()
    bin_ = func.least(func.greatest(func.floor(took / 1000), 0), LATENCY_BINS - 1).label("bin")
    counts = dict((await session.execute(select(bin_, func.count()).select_from(_settled_join()).where(*where)
                                         .group_by("bin"))).all())
    return {"p50_ms": None if middle.p50 is None else round(float(middle.p50)),
            "p95_ms": None if middle.p95 is None else round(float(middle.p95)),
            "bins": [int(counts.get(float(index), counts.get(index, 0)) or 0) for index in range(LATENCY_BINS)]}


async def _first_word(session, scope: Scope, since: datetime, until: datetime) -> dict:
    """The time to the first word (the first text or tool call a person saw) of the settled model calls that started in
    the window and measured one (a streamed call; `timing.first_word_ms` on its settlement): how many, the median and the 95th
    percentile."""
    took = OUT.c.payload[("timing", "first_word_ms")].astext.cast(Float)
    where = (*in_scope(OUT, scope), OUT.c.type == EventType.ATTEMPT_SETTLED.value, RES.c.created_at >= since,
             RES.c.created_at < until, RES.c.purpose.in_(MODEL_PURPOSES), ~_embedding(),
             OUT.c.payload[("timing", "first_word_ms")].isnot(None))
    row = (await session.execute(select(
        func.count().label("calls"),
        func.percentile_cont(0.5).within_group(took).label("p50"),
        func.percentile_cont(0.95).within_group(took).label("p95")).select_from(_settled_join()).where(*where))).one()
    return {"calls": int(row.calls), "p50_ms": None if row.p50 is None else round(float(row.p50)),
            "p95_ms": None if row.p95 is None else round(float(row.p95))}


def _approval_live(now: datetime):
    """An approval still waiting for someone: pending, its time not up."""
    return and_(APR.c.status == "pending", APR.c.expires_at > now)


def _approval_ran_out(since: datetime, now: datetime):
    """An approval whose time ran out inside the window: swept by the scanner (`expired`) or about to be (`pending`)."""
    return and_(APR.c.status.in_(("pending", "expired")), APR.c.expires_at >= since, APR.c.expires_at <= now)


async def _held(session, where, currency: str | None) -> tuple[int, int]:
    """What calls in flight hold now, whenever they started, and the capacity child runs still hold apart."""
    row = (await session.execute(select(
        func.coalesce(func.sum(RES.c.held).filter(RES.c.purpose != "child"), 0).label("calls"),
        func.coalesce(func.sum(RES.c.held).filter(RES.c.purpose == "child"), 0).label("children"))
        .where(*where, RES.c.status == "held", RES.c.currency == currency))).one()
    return int(row.calls), int(row.children)


async def _withdrawn(session, scope: Scope, run_id: str, workspace_id: str | None) -> bool:
    """Whether the run has an erasure receipt or belongs to a workspace that is retiring (`relay.servable`)."""
    erased = tables.erased_runs
    if (await session.execute(select(func.count()).where(*in_scope(erased, scope), erased.c.run_id == run_id))).scalar():
        return True
    if workspace_id is None:
        return False
    lifecycle = tables.workspace_lifecycle
    state = (await session.execute(select(lifecycle.c.state).where(
        *in_scope(lifecycle, scope), lifecycle.c.workspace_id == workspace_id))).scalar()
    return state is not None and state != "active"


def _tokens(row) -> dict:
    """The four token kinds of a row with the `_usage` sums `in_`, `out`, `cr`, `cw` (the module docstring)."""
    input_, read, write = int(row.in_), int(row.cr), int(row.cw)
    return {"input": max(input_ - read - write, 0), "cache_read": read, "cache_write": write, "output": int(row.out)}


def _token_columns():
    return (_usage("input_tokens").label("in_"), _usage("output_tokens").label("out"),
            _usage("cache_read_tokens").label("cr"), _usage("cache_write_tokens").label("cw"))


def _settled_join():
    """Each settled call's event joined to its reservation (the event alone has no role, model or start)."""
    return OUT.join(RES, and_(OUT.c.attempt_id == RES.c.attempt_id, OUT.c.client_id == RES.c.client_id,
                              OUT.c.tenant_id == RES.c.tenant_id))


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _buckets(first: datetime, last: datetime, unit: str) -> list[datetime]:
    """The local bucket starts from `first` to `last` (naive local times, as `date_trunc` gives them)."""
    step = timedelta(hours=1) if unit == "hour" else timedelta(days=1)
    out, at = [], first
    while at <= last:
        out.append(at)
        at = at + step if unit == "hour" else (at + step).replace(hour=0, minute=0, second=0, microsecond=0)
    return out


async def _bucket_range(session, tz: str, unit: str, since: datetime, until: datetime) -> list[datetime]:
    first, last = (await session.execute(select(
        func.date_trunc(unit, func.timezone(tz, literal(since))),
        func.date_trunc(unit, func.timezone(tz, literal(until - timedelta(microseconds=1))))))).one()
    return _buckets(first, last, unit)


def _money(rows, currency: str | None) -> tuple[str | None, list[str]]:
    """The deployment's currency (the spec's budget currency, else the one most calls were in) and the others seen.
    `rows` have `currency` and a count `n`."""
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.currency] = counts.get(row.currency, 0) + int(row.n)
    main = currency if currency is not None else (min(counts, key=lambda c: (-counts[c], c)) if counts else None)
    return main, sorted(c for c in counts if c != main)


async def valid_zone(session, tz: str) -> bool:
    """Whether Postgres knows `tz` (`pg_timezone_names`), the zone every local bucket is computed in."""
    return bool((await session.execute(text("SELECT count(*) FROM pg_timezone_names WHERE name = :tz"),
                                       {"tz": tz})).scalar())


# --- the overview -------------------------------------------------------------------------------------------------

async def read_overview(session, scope: Scope, *, now: datetime, hours: int, tz: str, currency: str | None,
                        day_allowance: int | None, handles) -> dict:
    """The overview of the last `hours` before `now` (the module docstring). `currency` and `day_allowance` are the
    spec's budget (None when it has none); `handles` maps a session name to its conversation handle."""
    since, until = now - timedelta(hours=hours), now
    unit = "hour" if hours <= HOURLY_UP_TO else "day"
    window = (R.c.created_at >= since, R.c.created_at < until)
    roots = (*in_scope(R, scope), R.c.run_id == R.c.root_run_id, *window)

    runs_by = (await session.execute(
        select(R.c.status, _channel(R.c.session_id).label("channel"), func.count().label("n"))
        .where(*roots).group_by(R.c.status, "channel"))).all()
    sessions_by = (await session.execute(
        select(_channel(R.c.session_id).label("channel"), func.count(distinct(R.c.session_id)).label("n"))
        .where(*roots).group_by("channel"))).all()
    # People are the distinct callers of the visitors' channels (a widget visitor, an API key); the owner's own chats
    # are not counted.
    people = (await session.execute(select(func.count(distinct(R.c.principal["subject_id"].astext))).where(
        *roots, or_(R.c.session_id.like("widget:%"), R.c.session_id.like("oai-%"))))).scalar()

    in_window = (*in_scope(RES, scope), RES.c.created_at >= since, RES.c.created_at < until)
    calls = (await session.execute(
        select(RES.c.purpose, RES.c.status, RES.c.currency, _embedding().label("embedding"), func.count().label("n"),
               func.coalesce(func.sum(RES.c.actual), 0).label("actual"))
        .where(*in_window).group_by(RES.c.purpose, RES.c.status, RES.c.currency, "embedding"))).all()
    main, others = _money(calls, currency)
    model_calls = {p: sum(r.n for r in calls if r.purpose == p and not r.embedding) for p in MODEL_PURPOSES}
    embedding_calls = sum(r.n for r in calls if r.purpose in MODEL_PURPOSES and r.embedding)
    settled = sum(int(r.actual) for r in calls if r.status == "settled" and r.currency == main)
    held, children = await _held(session, (*in_scope(RES, scope),), main)

    tokens = (await session.execute(
        select(*_token_columns()).select_from(_settled_join())
        .where(*in_scope(OUT, scope), OUT.c.type == EventType.ATTEMPT_SETTLED.value,
               RES.c.created_at >= since, RES.c.created_at < until))).one()
    latency = await _latency(session, scope, since, until)
    first_word = await _first_word(session, scope, since, until)

    bucket_runs = dict((await session.execute(
        select(_local(unit, tz, R.c.created_at).label("b"), func.count()).where(*roots).group_by("b"))).all())
    bucket_calls = {row.b: row for row in (await session.execute(
        select(_local(unit, tz, RES.c.created_at).label("b"),
               _model_call().label("calls"),
               func.coalesce(func.sum(RES.c.actual).filter(and_(RES.c.status == "settled",
                                                                 RES.c.currency == main)), 0).label("cost"))
        .where(*in_window).group_by("b"))).all()}
    activity = [{"start": start.isoformat(), "runs": int(bucket_runs.get(start, 0)),
                 "model_calls": int(getattr(bucket_calls.get(start), "calls", 0) or 0),
                 "cost": int(getattr(bucket_calls.get(start), "cost", 0) or 0)}
                for start in await _bucket_range(session, tz, unit, since, until)]

    day = now.astimezone(timezone.utc).strftime("%Y-%m-%d")
    budget_row = (await session.execute(
        select(BUD.c.currency, BUD.c.allowance, BUD.c.settled, BUD.c.held).where(
            BUD.c.client_id == scope.client_id, BUD.c.tenant_id == CLIENT_WIDE_TENANT, BUD.c.kind == "deployment",
            BUD.c.key == scope.client_id, BUD.c.period == day))).first()
    if budget_row is not None:
        budget = {"day": day, "currency": budget_row.currency, "allowance": int(budget_row.allowance),
                  "settled": int(budget_row.settled), "held": int(budget_row.held)}
    elif day_allowance is not None:
        budget = {"day": day, "currency": currency, "allowance": day_allowance, "settled": 0, "held": 0}
    else:
        budget = None

    # An approval nobody answered stays `pending` until the scanner's sweep (about 5 s later) flips it to `expired`
    # (runtime/lifecycle.py sweep_approvals), so one rule covers both: its time ran out inside this window. The run goes
    # on without the change either way, and the owner should see that it happened.
    pending = (await session.execute(select(
        func.count().filter(_approval_live(now)).label("active"),
        func.count().filter(_approval_ran_out(since, now)).label("expired"))
        .where(*in_scope(APR, scope), or_(_approval_live(now), _approval_ran_out(since, now))))).one()
    unknown = (await session.execute(select(func.count()).where(*in_scope(OPS, scope), OPS.c.status == "unknown"))).scalar()

    from agentogami.capabilities.quality.tables import feedback
    ratings = dict((await session.execute(
        select(feedback.c.rating, func.count()).where(
            feedback.c.client_id == scope.client_id, feedback.c.tenant_id == scope.tenant_id,
            feedback.c.created_at >= since, feedback.c.created_at < until).group_by(feedback.c.rating))).all())
    last = (await session.execute(select(func.max(R.c.created_at)).where(*in_scope(R, scope)))).scalar()

    statuses: dict[str, int] = {}
    channels: dict[str, int] = {}
    for row in runs_by:
        statuses[row.status] = statuses.get(row.status, 0) + row.n
        channels[row.channel] = channels.get(row.channel, 0) + row.n
    recent, cursor = await recent_events(session, scope, RECENT_EVENTS, handles)
    return {
        "window": {"since": since.isoformat(), "until": until.isoformat(), "tz": tz, "unit": unit},
        "runs": {"total": sum(statuses.values()), "by_status": statuses, "by_channel": channels},
        "conversations": {"total": sum(row.n for row in sessions_by), "by_channel": {r.channel: r.n for r in sessions_by}},
        "people": int(people or 0),
        "model_calls": {"total": sum(model_calls.values()), "by_purpose": model_calls},
        "embedding_calls": embedding_calls,
        "latency": latency,
        "first_word": first_word,
        "tokens": _tokens(tokens),
        "cost": {"currency": main, "settled": settled, "held": held, "allocated_to_children": children,
                 "other_currencies": others},
        "activity": activity,
        "budget": budget,
        "needs_you": {"approvals_waiting": int(pending.active), "approvals_expired": int(pending.expired),
                      "unknown_writes": int(unknown or 0), "failed_runs": statuses.get("failed", 0),
                      "limit_reached_runs": statuses.get("limit_reached", 0)},
        "ratings": {kind: int(ratings.get(kind, 0)) for kind in ("up", "down", "flag")},
        "last_activity": _iso(last),
        "recent_events": recent,
        "events_cursor": cursor,
    }


# --- usage and cost -----------------------------------------------------------------------------------------------

def price_table(deploy) -> dict[str, Any]:
    """Each model name's price row, from the deploy file; a name two providers price differently is left out."""
    found: dict[str, Any] = {}
    clash: set[str] = set()
    for provider in (getattr(deploy, "providers", None) or {}).values():
        for name, model in (provider.models or {}).items():
            if name in found and found[name] != model.prices:
                clash.add(name)
            found.setdefault(name, model.prices)
    return {name: prices for name, prices in found.items() if name not in clash}


async def read_usage(session, scope: Scope, *, now: datetime, days: int, tz: str, currency: str | None,
                     day_allowance: int | None, prices: dict[str, Any], handles) -> dict:
    """Usage and cost of the last `days` local days, today included (the module docstring)."""
    today = (await session.execute(select(func.date_trunc("day", func.timezone(tz, literal(now)))))).scalar()
    first_day = today - timedelta(days=days - 1)
    since = (await session.execute(select(func.timezone(tz, literal(first_day))))).scalar()
    month_start_local = today.replace(day=1)
    month_end_local = (month_start_local + timedelta(days=32)).replace(day=1)
    month_start, month_end = (await session.execute(select(
        func.timezone(tz, literal(month_start_local)), func.timezone(tz, literal(month_end_local))))).one()
    window = (*in_scope(RES, scope), RES.c.created_at >= since, RES.c.created_at < now)
    settled_events = (*in_scope(OUT, scope), OUT.c.type == EventType.ATTEMPT_SETTLED.value)

    seen = (await session.execute(select(RES.c.currency, func.count().label("n")).where(*window)
                                  .group_by(RES.c.currency))).all()
    main, others = _money(seen, currency)
    cost = func.coalesce(func.sum(RES.c.actual).filter(and_(RES.c.status == "settled", RES.c.currency == main)), 0)
    calls = _model_call()
    embeddings = func.count().filter(and_(RES.c.purpose.in_(MODEL_PURPOSES), _embedding()))

    day_b = _local("day", tz, RES.c.created_at).label("b")
    per_day_cost = {row.b: row for row in (await session.execute(
        select(day_b, calls.label("calls"), cost.label("cost")).where(*window).group_by("b"))).all()}
    per_day_tokens = {row.b: row for row in (await session.execute(
        select(day_b, *_token_columns()).select_from(_settled_join())
        .where(*settled_events, RES.c.created_at >= since, RES.c.created_at < now).group_by("b"))).all()}
    daily = []
    for day in _buckets(first_day, today, "day"):
        money, used = per_day_cost.get(day), per_day_tokens.get(day)
        daily.append({"day": day.date().isoformat(), "model_calls": int(getattr(money, "calls", 0) or 0),
                      "tokens": _tokens(used) if used is not None else dict.fromkeys(TOKEN_KINDS, 0),
                      "cost": int(getattr(money, "cost", 0) or 0)})

    latency = func.extract("epoch", OUT.c.created_at - RES.c.created_at) * 1000
    model_tokens = {row.model: row for row in (await session.execute(
        select(RES.c.model, *_token_columns(), func.avg(latency).label("avg_ms"),
               func.percentile_cont(0.95).within_group(latency.cast(Float)).label("p95_ms"))
        .select_from(_settled_join())
        .where(*settled_events, RES.c.created_at >= since, RES.c.created_at < now, RES.c.purpose.in_(MODEL_PURPOSES))
        .group_by(RES.c.model))).all()}  # an embedding model's row has its calls' latency too
    model_money = (await session.execute(
        select(RES.c.model, calls.label("calls"), embeddings.label("embeddings"), cost.label("cost"))
        .where(*window).group_by(RES.c.model))).all()
    by_model, savings_total = [], 0
    for row in sorted(model_money, key=lambda r: (-int(r.cost), str(r.model))):
        if row.model is None and not row.calls and not row.embeddings:
            continue
        used = model_tokens.get(row.model)
        tokens = _tokens(used) if used is not None else dict.fromkeys(TOKEN_KINDS, 0)
        price = prices.get(row.model)
        saved = None
        if price is not None and price.currency == main:
            saved = tokens["cache_read"] * max(price.input - price.cache_read, 0) // 1_000_000
            savings_total += saved
        by_model.append({"model": row.model, "model_calls": int(row.calls), "embedding_calls": int(row.embeddings),
                         "cost": int(row.cost), "tokens": tokens,
                         "avg_ms": None if used is None or used.avg_ms is None else round(float(used.avg_ms)),
                         "p95_ms": None if used is None or used.p95_ms is None else round(float(used.p95_ms)),
                         "cache_savings": saved})

    async def grouped(column) -> list[dict]:
        rows = (await session.execute(select(column.label("key"), calls.label("calls"), cost.label("cost"))
                                      .select_from(RES.join(R, and_(R.c.run_id == RES.c.root_run_id,
                                                                    R.c.client_id == RES.c.client_id,
                                                                    R.c.tenant_id == RES.c.tenant_id), isouter=True))
                                      .where(*window).group_by("key"))).all()
        return [{"key": row.key, "model_calls": int(row.calls), "cost": int(row.cost)}
                for row in sorted(rows, key=lambda r: (-int(r.cost), str(r.key)))]

    by_role, by_purpose = await grouped(RES.c.role), await grouped(RES.c.purpose)
    by_channel = await grouped(_channel(R.c.session_id))

    month_cost = (await session.execute(select(cost).where(
        *in_scope(RES, scope), RES.c.created_at >= month_start, RES.c.created_at < now))).scalar()
    elapsed = (now - month_start).total_seconds() / max((month_end - month_start).total_seconds(), 1)
    days_in_month = (month_end_local - month_start_local).days
    month = {"start": month_start_local.date().isoformat(), "cost": int(month_cost or 0),
             "forecast": int(int(month_cost or 0) / elapsed) if elapsed > 0 else 0,
             "budget": None if day_allowance is None else day_allowance * days_in_month}

    top = (await session.execute(
        select(R.c.session_id, func.count(distinct(R.c.run_id)).label("runs"), cost.label("cost"),
               func.max(RES.c.created_at).label("last"))
        .select_from(RES.join(R, and_(R.c.run_id == RES.c.root_run_id, R.c.client_id == RES.c.client_id,
                                      R.c.tenant_id == RES.c.tenant_id)))
        .where(*window).group_by(R.c.session_id).order_by(cost.desc(), R.c.session_id).limit(TOP_CONVERSATIONS))).all()
    return {
        "window": {"since": since.isoformat(), "until": now.isoformat(), "tz": tz, "days": days},
        "currency": main, "other_currencies": others,
        "daily": daily, "by_model": by_model, "by_role": by_role, "by_purpose": by_purpose, "by_channel": by_channel,
        "cache_savings": savings_total, "month": month,
        "costliest_conversations": [
            {"conversation": handles(row.session_id), "channel": channel_of(row.session_id), "runs": int(row.runs),
             "cost": int(row.cost), "last_active": _iso(row.last)} for row in top if int(row.cost) > 0],
    }


def usage_csv(usage: dict) -> str:
    """The per-day rows of `read_usage` as CSV, the amounts in the currency's units (numbers and dates only)."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["day", "model_calls", "input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens",
                     "cost", "currency"])
    for row in usage["daily"]:
        tokens = row["tokens"]
        writer.writerow([row["day"], row["model_calls"], tokens["input"], tokens["cache_read"], tokens["cache_write"],
                         tokens["output"], f"{row['cost'] / 1_000_000:.6f}", usage["currency"] or ""])
    return out.getvalue()


# --- tools and actions --------------------------------------------------------------------------------------------

async def read_tools(session, scope: Scope, *, now: datetime, days: int) -> dict:
    """Each tool's calls, reads by outcome, refusals and writes by status with their time, in the last `days` days;
    the approvals still waiting and the ones whose time ran out in the window, and the writes with an unknown outcome,
    whenever they started (the module docstring)."""
    since = now - timedelta(days=days)
    tools: dict[str, dict] = {}

    def entry(name: str) -> dict:
        return tools.setdefault(name, {"tool": name, "calls": 0, "reads": {}, "refused": 0, "writes": {},
                                       "write_avg_ms": None, "effect": None})

    for name, n in (await session.execute(
            select(MTC.c.tool_name, func.count()).where(*in_scope(MTC, scope), MTC.c.created_at >= since,
                                                        MTC.c.created_at < now).group_by(MTC.c.tool_name))).all():
        entry(name)["calls"] = int(n)
    tool, outcome = OUT.c.payload["tool"].astext, OUT.c.payload["outcome"].astext
    recent = (*in_scope(OUT, scope), OUT.c.created_at >= since, OUT.c.created_at < now)
    for name, kind, n in (await session.execute(
            select(tool, outcome, func.count()).where(*recent, OUT.c.type == EventType.TOOL_AUDITED.value)
            .group_by(tool, outcome))).all():
        if name:
            entry(name)["reads"][kind or "pending"] = int(n)
    for name, n in (await session.execute(
            # a call this installation has no backend for is recorded with `counted: false` and refused by no one
            select(tool, func.count()).where(*recent, OUT.c.type == EventType.TOOL_DENIED.value,
                                             OUT.c.payload["counted"].astext.is_distinct_from("false")).group_by(tool))).all():
        if name:
            entry(name)["refused"] = int(n)
    took = func.extract("epoch", OPS.c.completed_at - OPS.c.admitted_at) * 1000
    for row in (await session.execute(
            select(OPS.c.tool, OPS.c.status, func.max(OPS.c.effect).label("effect"), func.count().label("n"),
                   func.avg(took).label("ms"))
            .where(*in_scope(OPS, scope), OPS.c.created_at >= since, OPS.c.created_at < now)
            .group_by(OPS.c.tool, OPS.c.status))).all():
        item = entry(row.tool)
        item["writes"][row.status] = int(row.n)
        item["effect"] = row.effect
        if row.ms is not None and row.status == "succeeded":
            item["write_avg_ms"] = round(float(row.ms))

    # Two lists, each bounded on its own, so history never crowds out a decision the owner can still make: the ones
    # still waiting, the most urgent first (the order the host's own decision list uses), and the ones whose time ran
    # out inside the window, the newest first.
    columns = (APR.c.approval_id, APR.c.tool, APR.c.run_id, APR.c.created_at, APR.c.expires_at)
    waiting = (await session.execute(
        select(*columns).where(*in_scope(APR, scope), _approval_live(now))
        .order_by(APR.c.expires_at, APR.c.approval_id).limit(LIST_LIMIT))).all()
    ran_out = (await session.execute(
        select(*columns).where(*in_scope(APR, scope), _approval_ran_out(since, now))
        .order_by(APR.c.expires_at.desc(), APR.c.approval_id).limit(LIST_LIMIT))).all()
    unknown = (await session.execute(
        select(OPS.c.op_id, OPS.c.tool, OPS.c.run_id, OPS.c.created_at, OPS.c.admitted_at)
        .where(*in_scope(OPS, scope), OPS.c.status == "unknown")
        .order_by(OPS.c.created_at, OPS.c.op_id).limit(LIST_LIMIT))).all()
    return {
        "window": {"since": since.isoformat(), "until": now.isoformat(), "days": days},
        "tools": sorted(tools.values(), key=lambda item: (-item["calls"], item["tool"])),
        "approvals_waiting": [_approval_row(r) for r in waiting],
        "approvals_expired": [_approval_row(r) for r in ran_out],
        "unknown_writes": [{"op_id": r.op_id, "tool": r.tool, "run_id": r.run_id, "created_at": _iso(r.created_at),
                            "admitted_at": _iso(r.admitted_at)} for r in unknown],
    }


def _approval_row(row) -> dict:
    return {"approval_id": row.approval_id, "tool": row.tool, "run_id": row.run_id,
            "created_at": _iso(row.created_at), "expires_at": _iso(row.expires_at)}


# --- events: one run's timeline, the newest, the stream -----------------------------------------------------------

def project(row, handles) -> dict:
    """One outbox row as the console shows it (the module docstring): the envelope and the allowlisted facts."""
    payload = row.payload if isinstance(row.payload, dict) else {}
    facts = {key: payload[key] for key in EVENT_FIELDS.get(row.type, ()) if isinstance(payload.get(key), _SCALARS)
             and key in payload}
    if row.type == EventType.ATTEMPT_SETTLED.value and isinstance(payload.get("usage"), dict):
        facts["usage"] = {key: payload["usage"][key] for key in _USAGE_KEYS
                          if isinstance(payload["usage"].get(key), int) and not isinstance(payload["usage"][key], bool)}
    if row.type == EventType.ATTEMPT_SETTLED.value and isinstance(payload.get("timing"), dict):   
        facts["timing"] = {key: payload["timing"][key] for key in _TIMING_KEYS
                           if isinstance(payload["timing"].get(key), int) and not isinstance(payload["timing"][key], bool)}
    if row.type == EventType.TOOL_DENIED.value and isinstance(payload.get("missing_scopes"), list):
        # the permissions a refused call's grant lacked, by name (contracts `ToolDenial.missing_scopes`): names, no values
        facts["missing_scopes"] = [scope for scope in payload["missing_scopes"] if isinstance(scope, str)][:16]
    return {"type": row.type, "ts": _iso(row.ts), "run_id": row.run_id, "seq": row.seq, "op_id": row.op_id,
            "attempt_id": row.attempt_id, "channel": channel_of(row.session_id),
            "conversation": handles(row.session_id), "facts": facts}


_EVENT_COLUMNS = (OUT.c.type, OUT.c.ts, OUT.c.run_id, OUT.c.seq, OUT.c.op_id, OUT.c.attempt_id, OUT.c.session_id,
                  OUT.c.payload, OUT.c.exported_at)


def encode_cursor(row) -> str:
    raw = json.dumps([row.exported_at.isoformat(), row.run_id, row.seq], separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(value: str | None) -> tuple[datetime, str, int] | None:
    if not value:
        return None
    try:
        at, run_id, seq = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
        parsed = datetime.fromisoformat(at)
        if parsed.tzinfo is None or not isinstance(run_id, str) or type(seq) is not int:
            return None
        return parsed, run_id, seq
    except (ValueError, TypeError, binascii.Error, UnicodeDecodeError):
        return None


def _shown(scope: Scope):
    from agentogami.kernel.events.relay import servable
    return (*in_scope(OUT, scope), servable(OUT))


async def recent_events(session, scope: Scope, limit: int, handles) -> tuple[list[dict], str | None]:
    """The newest `limit` exported events, newest first, and the stream's cursor after the newest (None: none yet)."""
    rows = (await session.execute(
        select(*_EVENT_COLUMNS).where(*_shown(scope), OUT.c.exported_at.is_not(None))
        .order_by(OUT.c.exported_at.desc(), OUT.c.run_id.desc(), OUT.c.seq.desc()).limit(limit))).all()
    return [project(row, handles) for row in rows], (encode_cursor(rows[0]) if rows else None)


async def events_after(session, scope: Scope, cursor: tuple[datetime, str, int], limit: int):
    return (await session.execute(
        select(*_EVENT_COLUMNS).where(*_shown(scope), OUT.c.exported_at.is_not(None),
                                      tuple_(OUT.c.exported_at, OUT.c.run_id, OUT.c.seq) > tuple_(*cursor))
        .order_by(OUT.c.exported_at, OUT.c.run_id, OUT.c.seq).limit(limit))).all()


async def read_run(session, scope: Scope, run_id: str, handles, *, currency: str | None = None) -> dict | None:
    """One run, with its tree's events in order (a root run's children included); None when it is not the owner's, or
    is erased or of a retiring workspace (`relay.servable`'s two facts, read for the run itself)."""
    run = (await session.execute(
        select(R.c.run_id, R.c.root_run_id, R.c.parent_run_id, R.c.session_id, R.c.status, R.c.limit_reason,
               R.c.stop_reason, R.c.mode, R.c.created_at, R.c.workspace_id)
        .where(*in_scope(R, scope), R.c.run_id == run_id))).first()
    if run is None or await _withdrawn(session, scope, run.run_id, run.workspace_id):
        return None
    tree = OUT.c.root_run_id == run.run_id if run.run_id == run.root_run_id else OUT.c.run_id == run.run_id
    rows = (await session.execute(
        select(*_EVENT_COLUMNS).where(*_shown(scope), tree)
        .order_by(OUT.c.ts, OUT.c.run_id, OUT.c.seq).limit(TIMELINE_EVENTS + 1))).all()
    mine = (*in_scope(RES, scope), (RES.c.root_run_id if run.run_id == run.root_run_id else RES.c.run_id) == run_id)
    usage = (await session.execute(
        select(RES.c.currency, func.count().label("n"),
               func.coalesce(func.sum(RES.c.actual).filter(RES.c.status == "settled"), 0).label("settled"),
               _model_call().label("calls")).where(*mine).group_by(RES.c.currency))).all()
    main, others = _money(usage, currency)
    held, children = await _held(session, mine, main)
    return {"run_id": run.run_id, "root_run_id": run.root_run_id, "parent_run_id": run.parent_run_id,
            "status": run.status, "limit_reason": run.limit_reason, "stop_reason": run.stop_reason, "mode": run.mode,
            "created_at": _iso(run.created_at), "channel": channel_of(run.session_id),
            "conversation": handles(run.session_id),
            "cost": {"currency": main, "settled": sum(int(r.settled) for r in usage if r.currency == main),
                     "held": held, "allocated_to_children": children, "other_currencies": others},
            "model_calls": sum(int(r.calls) for r in usage),
            "events": [project(row, handles) for row in rows[:TIMELINE_EVENTS]],
            "truncated": len(rows) > TIMELINE_EVENTS}


# --- knowledge, quality, channels, system -------------------------------------------------------------------------

async def read_knowledge(session, scope: Scope, *, now: datetime, days: int, embedding_model: str | None) -> dict:
    """Each index (its embedding model, sources by kind and status, chunks, last load), its sources (at most
    `SOURCES_LIMIT`, newest first, each with its chunks), and the sources cited most in the last `days` days."""
    from agentogami.capabilities.knowledge.store import chunk_rows, indexes, sources

    def mine(table):
        return (table.c.client_id == scope.client_id, table.c.tenant_id == scope.tenant_id)

    found = (await session.execute(select(indexes.c.name, indexes.c.model_id, indexes.c.dimensions)
                                   .where(*mine(indexes)).order_by(indexes.c.name))).all()
    chunk_counts = {(row.index_name, row.source_id): row for row in (await session.execute(
        select(chunk_rows.c.index_name, chunk_rows.c.source_id, func.count().label("n"),
               func.max(chunk_rows.c.created_at).label("last")).where(*mine(chunk_rows))
        .group_by(chunk_rows.c.index_name, chunk_rows.c.source_id))).all()}
    listed = (await session.execute(
        select(sources.c.index_name, sources.c.source_id, sources.c.kind, sources.c.source, sources.c.status,
               sources.c.fetched_at).where(*mine(sources))
        .order_by(sources.c.fetched_at.desc(), sources.c.source_id).limit(SOURCES_LIMIT + 1))).all()
    totals = (await session.execute(
        select(sources.c.index_name, sources.c.kind, sources.c.status, func.count().label("n"))
        .where(*mine(sources)).group_by(sources.c.index_name, sources.c.kind, sources.c.status))).all()
    out = []
    for index in found:
        mine_totals = [row for row in totals if row.index_name == index.name]
        chunks = [row for (name, _), row in chunk_counts.items() if name == index.name]
        last = max((row.last for row in chunks), default=None)
        out.append({"name": index.name, "model": index.model_id, "dimensions": int(index.dimensions),
                    "sources": sum(int(row.n) for row in mine_totals),
                    "by_kind": _sum_by(mine_totals, "kind"), "by_status": _sum_by(mine_totals, "status"),
                    "chunks": sum(int(row.n) for row in chunks), "last_loaded_at": _iso(last)})
    source, name = OUT.c.payload["source_id"].astext, OUT.c.payload["source"].astext
    cited = (await session.execute(
        select(source.label("source_id"), func.max(name).label("source"), func.count().label("n"))
        .where(*_shown(scope), OUT.c.type == EventType.CITATION_EMITTED.value, OUT.c.payload["in_view"].astext.is_(None),
               OUT.c.created_at >= now - timedelta(days=days), OUT.c.created_at < now)
        .group_by(source).order_by(func.count().desc(), source).limit(TOP_CONVERSATIONS))).all()
    return {
        "embedding_model": embedding_model, "indexes": out,
        "sources": [{"index": row.index_name, "source_id": row.source_id, "kind": row.kind, "source": row.source,
                     "status": row.status, "fetched_at": _iso(row.fetched_at),
                     "chunks": int(getattr(chunk_counts.get((row.index_name, row.source_id)), "n", 0) or 0)}
                    for row in listed[:SOURCES_LIMIT]],
        "sources_truncated": len(listed) > SOURCES_LIMIT,
        "most_cited": [{"source_id": row.source_id, "source": row.source, "citations": int(row.n)} for row in cited],
    }


def _sum_by(rows, key: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for row in rows:
        out[getattr(row, key)] = out.get(getattr(row, key), 0) + int(row.n)
    return out


async def read_quality(session, scope: Scope, *, now: datetime, days: int, tz: str, handles, tests: dict | None) -> dict:
    """Ratings per local day, the newest down-rated and flagged answers (at most `REVIEW_LIMIT`) with the customer's
    comment quoted and redacted (`conversations.py`'s rule: data for a person to read, never something acted on), and the
    tests the export carries (`tests`, read from the bundle by the caller)."""
    from agentogami.capabilities.quality.tables import feedback
    from agentogami.hosts.admin_projection import admin_redact

    today = (await session.execute(select(func.date_trunc("day", func.timezone(tz, literal(now)))))).scalar()
    first_day = today - timedelta(days=days - 1)
    since = (await session.execute(select(func.timezone(tz, literal(first_day))))).scalar()
    erased, lifecycle, runs = tables.erased_runs, tables.workspace_lifecycle, tables.runs.alias("rated")
    retiring = exists(select(literal(1)).select_from(runs.join(lifecycle, and_(
        lifecycle.c.client_id == runs.c.client_id, lifecycle.c.tenant_id == runs.c.tenant_id,
        lifecycle.c.workspace_id == runs.c.workspace_id))).where(
        runs.c.client_id == feedback.c.client_id, runs.c.tenant_id == feedback.c.tenant_id,
        runs.c.run_id == feedback.c.run_id, lifecycle.c.state != "active"))
    mine = (feedback.c.client_id == scope.client_id, feedback.c.tenant_id == scope.tenant_id,
            feedback.c.created_at >= since, feedback.c.created_at < now,
            ~exists(select(erased.c.run_id).where(erased.c.client_id == feedback.c.client_id,
                                                 erased.c.tenant_id == feedback.c.tenant_id,
                                                 erased.c.run_id == feedback.c.run_id)),
            ~retiring)  # `relay.servable`'s two facts, for the rated run
    day_b = _local("day", tz, feedback.c.created_at).label("b")
    counts: dict = {}
    for row in (await session.execute(select(day_b, feedback.c.rating, func.count().label("n")).where(*mine)
                                      .group_by("b", feedback.c.rating))).all():
        counts.setdefault(row.b, {})[row.rating] = int(row.n)
    daily = [{"day": day.date().isoformat(), **{kind: counts.get(day, {}).get(kind, 0) for kind in ("up", "down", "flag")}}
             for day in _buckets(first_day, today, "day")]
    review = (await session.execute(
        select(feedback.c.run_id, feedback.c.rating, feedback.c.comment, feedback.c.state, feedback.c.giver_kind,
               feedback.c.created_at, R.c.session_id)
        .select_from(feedback.join(R, and_(R.c.run_id == feedback.c.run_id, R.c.client_id == feedback.c.client_id,
                                           R.c.tenant_id == feedback.c.tenant_id), isouter=True))
        .where(*mine, feedback.c.rating.in_(("down", "flag")))
        .order_by(feedback.c.created_at.desc(), feedback.c.run_id).limit(REVIEW_LIMIT))).all()
    totals = {kind: sum(day[kind] for day in daily) for kind in ("up", "down", "flag")}
    rated = totals["up"] + totals["down"]
    return {
        "window": {"since": since.isoformat(), "until": now.isoformat(), "tz": tz, "days": days},
        "ratings": totals, "satisfaction": None if rated == 0 else round(totals["up"] / rated, 4), "daily": daily,
        "review": [{"run_id": row.run_id, "rating": row.rating, "state": row.state, "by": row.giver_kind,
                    "created_at": _iso(row.created_at), "conversation": handles(row.session_id),
                    "channel": channel_of(row.session_id),
                    "untrusted_comment": None if row.comment is None else admin_redact(row.comment)}
                   for row in review],
        "tests": tests,
    }


async def read_flags(session, scope: Scope, *, handles, agent: str | None, spec_hash: str | None) -> list[dict]:
    """The answers the owner flagged and the ones visitors rated down, newest first (at most `raised_file.MAX_ITEMS`),
    one item per answer, every text redacted of personal data (`raised_file.redact_personal`): what the console shows before
    the file leaves is exactly what the file holds. An erased run or a retiring workspace's is left out."""
    from agentogami.capabilities.quality import raised_file
    from agentogami.capabilities.quality.tables import feedback
    from agentogami.hosts.delivery_widget import answer_text
    from agentogami.kernel.events.redact import redact_result

    erased = tables.erased_runs
    found = (await session.execute(
        select(feedback.c.run_id, feedback.c.rating, feedback.c.comment, feedback.c.giver_kind, feedback.c.origin,
               feedback.c.created_at, R.c.session_id, R.c.input, R.c.result, R.c.status, R.c.spec_hash)
        .select_from(feedback.join(R, and_(R.c.run_id == feedback.c.run_id, R.c.client_id == feedback.c.client_id,
                                           R.c.tenant_id == feedback.c.tenant_id)))
        .where(feedback.c.client_id == scope.client_id, feedback.c.tenant_id == scope.tenant_id,
               feedback.c.rating.in_(("down", "flag")), feedback.c.state.in_(("new", "drafted")),
               ~exists(select(erased.c.run_id).where(erased.c.client_id == feedback.c.client_id,
                                                    erased.c.tenant_id == feedback.c.tenant_id,
                                                    erased.c.run_id == feedback.c.run_id)))
        .order_by(feedback.c.created_at.desc(), feedback.c.run_id))).all()
    items: dict[str, dict] = {}
    for row in found:
        item = items.get(row.run_id)
        if item is None:
            if len(items) == raised_file.MAX_ITEMS:
                continue
            answer = answer_text(redact_result(row.result)) if row.status == "completed" else ""
            item = items[row.run_id] = {
                "id": row.run_id, "rating": row.rating, "question": raised_file.redact_personal(row.input),
                "answer": raised_file.redact_personal(answer), "right_answer": None, "comment": None, "at": _iso(row.created_at),
                "conversation": handles(row.session_id), "channel": channel_of(row.session_id),
                "agent": agent, "spec_hash": next((each for each in (row.spec_hash, spec_hash)
                                                   if isinstance(each, str) and _HEX64.fullmatch(each)), None)}
        if row.rating == "flag":
            item["rating"] = "flag"
            proper = row.origin.get("proper_answer") if isinstance(row.origin, dict) else None
            if isinstance(proper, str) and item["right_answer"] is None:
                item["right_answer"] = raised_file.redact_personal(proper).strip() or None
        if row.comment and item["comment"] is None and row.giver_kind != "staff":
            item["comment"] = raised_file.redact_personal(row.comment).strip() or None
    return list(items.values())


_HEX64 = re.compile(r"[0-9a-f]{64}")


def flags_file(items: list[dict]) -> str:
    """The items as the raised-answers file (`capabilities/quality/raised_file.py`), one JSON line each."""
    from agentogami.capabilities.quality import raised_file

    return "".join(raised_file.export_line(item_id=item["id"], question=item["question"], answer=item["answer"],
                                           right_answer=item["right_answer"], rating=item["rating"], comment=item["comment"],
                                           agent=item["agent"], spec_hash=item["spec_hash"], at=item["at"]) + "\n"
                   for item in items)


def exported_tests(root) -> dict | None:
    """The export's own tests (`evals/cases.json`, `client_export.py`): how many cases and their set's version, never a
    case's text; None when the bundle carries none."""
    from pathlib import Path

    path = Path(root) / "evals" / "cases.json" if root is not None else None
    if path is None or not path.is_file():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        cases = document.get("cases")
        if not isinstance(cases, list):
            return None
        left_out = document.get("left_out")
        return {"cases": len(cases), "set_version": document.get("set_version") if isinstance(
            document.get("set_version"), str) else None, "left_out": left_out if type(left_out) is int else 0,
                "score": None}
    except (OSError, ValueError, AttributeError):
        return None


def agent_of(kernel, delivery) -> dict:
    """The agent as the owner reads its name: the spec's name, and the title a person reads (the chat page's title, else
    the export's display name, `export-report.json`), None without one."""
    from pathlib import Path

    title = getattr(getattr(delivery, "widget", None), "title", None)
    root = getattr(getattr(kernel, "client", None), "root", None)
    if title is None and root is not None and (Path(root) / "export-report.json").is_file():
        try:
            named = json.loads((Path(root) / "export-report.json").read_text(encoding="utf-8"))
            shown = (named.get("inventory") or {}).get("agent_display_name")
            title = shown if isinstance(shown, str) and shown.strip() else None
        except (OSError, ValueError, AttributeError):
            title = None
    return {"name": getattr(getattr(kernel, "spec", None), "name", None), "title": title}


def channels_of(deploy, delivery, owner_keys: int) -> dict:
    """What the delivery file switches on (`hosts/delivery.py`): the chat page and widget with their public key and sites
    (the console writes the snippet with its own address), the OpenAI-compatible API, the API docs and the limits."""
    widget = getattr(delivery, "widget", None)
    return {
        "declared": list(getattr(deploy, "channels", None) or ()),
        "chat_page": None if widget is None else {"path": "/chat", "title": widget.title, "language": widget.language},
        "widget": None if widget is None else {
            "script_path": "/widget.js", "public_key": widget.public_key, "allowed_origins": list(widget.allowed_origins),
            "session_ttl_s": widget.session_ttl_s, "scopes": list(widget.scopes)},
        "api": None if delivery is None or not delivery.openai else {
            "chat_completions": "/v1/chat/completions", "models": "/v1/models", "timeout_s": delivery.openai_timeout_s,
            "owner_keys": owner_keys},
        "docs": None if delivery is None or not delivery.docs else "/api/docs",
        "limits": None if delivery is None else delivery.limits.model_dump(),
    }


async def read_system(session, *, data_dir, artifacts_dir) -> dict:
    """The database (its size and migration), the volume's space, the backups and the last restore."""
    import os
    import shutil
    from pathlib import Path as PathType

    from agentogami.hosts import appliance_backup

    size = (await session.execute(text("SELECT pg_database_size(current_database())"))).scalar()
    revision = None
    if (await session.execute(text("SELECT to_regclass('alembic_version')"))).scalar() is not None:
        revision = (await session.execute(text("SELECT version_num FROM alembic_version"))).scalar()

    def files() -> tuple[dict | None, list[dict]]:  # off the event loop
        volume = None
        for folder in (data_dir, artifacts_dir):
            if folder is not None and os.path.isdir(folder):
                usage = shutil.disk_usage(folder)
                volume = {"total": usage.total, "used": usage.used, "free": usage.free}
                break
        if data_dir is None:
            return volume, [], None
        # Both kinds: the supervisor's, before it changed the database for a newer image, and the owner's own
        # (`appliance_backup.py`, step 8).
        found = [item.as_json() for item in appliance_backup.backups(PathType(data_dir))]
        return volume, found, appliance_backup.last_restore(PathType(data_dir))

    volume, backups, restored = await asyncio.to_thread(files)
    return {"database": {"bytes": int(size or 0), "revision": revision}, "volume": volume, "backups": backups,
            "last_restore": restored}


# --- the routes ---------------------------------------------------------------------------------------------------

class FlagBody(BaseModel):
    """The owner's flag of one answer; `right_answer` makes it a raised answer."""
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    run_id: Annotated[str, StringConstraints(min_length=1, max_length=255)]
    right_answer: Annotated[str, StringConstraints(max_length=2_000)] | None = None   # feedback_rows.MAX_PROPER_ANSWER


Tz = Annotated[str, Query(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_+\-/]+$")]
Days = Annotated[int, Query(ge=1, le=MAX_DAYS)]
Hours = Annotated[int, Query(ge=1, le=MAX_HOURS)]
RunId = Annotated[str, Path(min_length=1, max_length=255)]

_backing_up = asyncio.Lock()   # one `pg_dump` at a time on this volume (the owner's own backups)


def run_pg_dump(args: Sequence[str], timeout: float | None = None) -> tuple[int, str]:
    """`pg_dump` as this host runs it: the same container, the same socket and the same user as the supervisor's.
    Its own message goes to this server's log, never to the person: it is the server's inside (P58)."""
    import subprocess

    try:
        done = subprocess.run(list(args), capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError:
        return 127, "pg_dump is not installed in this image"
    except subprocess.TimeoutExpired:
        return 124, "pg_dump took too long"
    if done.returncode != 0:
        logger.warning("owner backup: pg_dump failed (%s): %s", done.returncode, done.stderr.strip()[-400:])
    return done.returncode, "its message is in this server's log"


# `appliance.py`'s own two names, as the host sees them: the folder PostgreSQL's socket is in and the agent's
# database. A test keeps both equal to the supervisor's (as it does for BACKUP_NAME).
RUN_DIR_VAR = "APPLIANCE_RUN"
DEFAULT_RUN_DIR = "/run/agentogami"
DATABASE = "agentogami"


def _socket_of(environ: Any) -> Any:
    """Where PostgreSQL listens for this appliance: the run folder the supervisor gave the host."""
    from pathlib import Path as PathType

    return PathType(environ.get(RUN_DIR_VAR) or DEFAULT_RUN_DIR)


def console_router(kernel: Any, owner: Any, *, gate: Any = None, stop: asyncio.Event | None = None,
                   fallback: bytes | None = None, environ: Any = None,
                   dump: Callable[..., tuple[int, str]] = run_pg_dump) -> APIRouter:
    """The console's routes (the module docstring). `gate` and `fallback` give the conversation handles the keys
    `conversations_router` uses, so a handle here opens there; `environ` (the process's by default) names the
    appliance's data folder (`AGENTOGAMI_DATA_DIR`), whose `backups/` the system screen lists."""
    import os

    environ = os.environ if environ is None else environ
    started_at = datetime.now(timezone.utc)
    from agentogami.hosts.api import SSE_HEADERS
    from agentogami.hosts.conversations import SERVED_PREFIXES, _root_key, handle_of, keys_of

    fallback = fallback if fallback is not None else secrets.token_bytes(32)
    zones: set[str] = {"UTC"}
    spec_budget = getattr(getattr(kernel, "spec", None), "budget", None)
    currency = getattr(spec_budget, "currency", None)
    day_allowance = getattr(spec_budget, "per_deployment_day_micro", None) if spec_budget is not None else None
    if currency is not None and not isinstance(currency, str):
        currency = getattr(currency, "value", str(currency))

    async def owner_only(request: Request) -> None:
        """Every route's first check, before its parameters are read (a router dependency runs before FastAPI's 422),
        so a key or a visitor learns nothing from a malformed request either."""
        if request.headers.get("authorization"):
            raise HTTPException(404, "Not Found")
        principal = owner.authenticate(request)
        if principal is None:
            raise HTTPException(401, "sign in as the owner first")
        request.state.console_owner = principal

    def owner_of(request: Request) -> Principal:
        return request.state.console_owner

    router = APIRouter(prefix="/api/owner/console", dependencies=[Depends(owner_only)])

    async def handles_for():
        key = keys_of(await _root_key(kernel, gate, fallback)).session

        def handle(session_id: str | None) -> str | None:
            if session_id is None or not session_id.startswith(SERVED_PREFIXES):
                return None
            return handle_of(key, session_id)
        return handle

    async def zone(uow, tz: str) -> str:
        if tz not in zones:
            if not await valid_zone(uow.session, tz):
                raise HTTPException(422, "tz is not a time zone name Postgres knows, such as UTC or Asia/Tehran")
            zones.add(tz)
        return tz

    @router.get("/overview")
    async def overview(request: Request, hours: Hours = OVERVIEW_HOURS, tz: Tz = "UTC") -> JSONResponse:
        principal = owner_of(request)
        handles = await handles_for()
        async with kernel.host.units(scope_of(principal)) as uow:
            body = await read_overview(uow.session, uow.scope, now=kernel.clock(), hours=hours, tz=await zone(uow, tz),
                                       currency=currency, day_allowance=day_allowance, handles=handles)
        loops_alive = getattr(request.app.state, "loops_alive", None)
        body["serving"] = loops_alive is None or bool(loops_alive())
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    async def usage_of(request: Request, days: int, tz: str) -> dict:
        principal = owner_of(request)
        handles = await handles_for()
        async with kernel.host.units(scope_of(principal)) as uow:
            return await read_usage(uow.session, uow.scope, now=kernel.clock(), days=days, tz=await zone(uow, tz),
                                    currency=currency, day_allowance=day_allowance,
                                    prices=price_table(getattr(getattr(kernel, "client", None), "deploy", None)),
                                    handles=handles)

    @router.get("/usage")
    async def usage(request: Request, days: Days = USAGE_DAYS, tz: Tz = "UTC") -> JSONResponse:
        return JSONResponse(await usage_of(request, days, tz), headers={"Cache-Control": "no-store"})

    @router.get("/usage.csv")
    async def usage_export(request: Request, days: Days = USAGE_DAYS, tz: Tz = "UTC") -> Response:
        body = await usage_of(request, days, tz)
        name = f"usage-{body['daily'][-1]['day']}.csv" if body["daily"] else "usage.csv"
        return Response(usage_csv(body), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})

    @router.get("/tools")
    async def tools_used(request: Request, days: Days = USAGE_DAYS) -> JSONResponse:
        principal = owner_of(request)
        async with kernel.host.units(scope_of(principal)) as uow:
            body = await read_tools(uow.session, uow.scope, now=kernel.clock(), days=days)
        body["connections"] = await connections_of(request, principal)
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    async def connections_of(request: Request, principal: Principal) -> list[dict]:
        """The connection keys the agent's own files name (`connection_keys.py`, as the runbook lists them), each with
        whether the owner has entered it (`entered`: None when this host has no credential store to ask)."""
        root = getattr(getattr(kernel, "client", None), "root", None)
        if root is None:
            return []
        from agentogami.hosts.connection_keys import connection_keys
        keys = await asyncio.to_thread(connection_keys, root, kernel.client.env)
        entered = None
        service = getattr(request.app.state, "credentials", None)
        if keys and service is not None:
            try:
                entered = {card["ref"] for card in await service.list(principal)}
            except NotFound:
                entered = None
        return [{**key, "entered": None if entered is None else key["ref"] in entered} for key in keys]

    @router.get("/runs/{run_id}")
    async def run_timeline(request: Request, run_id: RunId) -> JSONResponse:
        principal = owner_of(request)
        handles = await handles_for()
        async with kernel.host.units(scope_of(principal)) as uow:
            body = await read_run(uow.session, uow.scope, run_id, handles, currency=currency)
        if body is None:
            raise HTTPException(404, "no such run")
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    @router.get("/events")
    async def events(request: Request) -> StreamingResponse:
        principal = owner_of(request)
        handles = await handles_for()
        scope = scope_of(principal)
        cursor = decode_cursor(request.headers.get("last-event-id") or request.query_params.get("after"))
        if cursor is None:
            async with kernel.host.units(scope) as uow:
                _, start = await recent_events(uow.session, uow.scope, 1, handles)
            cursor = decode_cursor(start) or (datetime.fromtimestamp(0, timezone.utc), "", 0)
        return StreamingResponse(_frames(kernel, scope, cursor, handles, request, stop), media_type="text/event-stream",
                                 headers=SSE_HEADERS)

    @router.get("/knowledge")
    async def knowledge(request: Request, days: Days = USAGE_DAYS) -> JSONResponse:
        principal = owner_of(request)
        models = getattr(getattr(kernel, "spec", None), "models", None) or {}
        embedding = getattr(models.get("embedding"), "model", None) if isinstance(models, dict) else None
        async with kernel.host.units(scope_of(principal)) as uow:
            body = await read_knowledge(uow.session, uow.scope, now=kernel.clock(), days=days, embedding_model=embedding)
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    @router.get("/quality")
    async def quality(request: Request, days: Days = USAGE_DAYS, tz: Tz = "UTC") -> JSONResponse:
        principal = owner_of(request)
        handles = await handles_for()
        tests = await asyncio.to_thread(exported_tests, getattr(getattr(kernel, "client", None), "root", None))
        async with kernel.host.units(scope_of(principal)) as uow:
            body = await read_quality(uow.session, uow.scope, now=kernel.clock(), days=days, tz=await zone(uow, tz),
                                      handles=handles, tests=tests)
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    # --- the owner's flag and the raised-answers file ----------------------------------------------------------

    async def flags_of(request: Request) -> list[dict]:
        principal = owner_of(request)
        handles = await handles_for()
        agent = await asyncio.to_thread(agent_of, kernel, getattr(request.app.state, "delivery", None))
        async with kernel.host.units(scope_of(principal)) as uow:
            return await read_flags(uow.session, uow.scope, handles=handles, agent=agent["title"] or agent["name"],
                                    spec_hash=getattr(getattr(kernel, "spec_ref", None), "spec_hash", None))

    @router.post("/flag", status_code=201)
    async def flag(request: Request) -> JSONResponse:
        """The owner flags one answer, with the right answer when they give one ('s raised answer, kept in the item's
        origin by the feedback rows' own writer). A changed mind replaces it. Only a finished answer of this agent."""
        from pydantic import ValidationError

        from agentogami.capabilities.quality import feedback_rows

        principal = owner_of(request)
        refuse_cross_site(request)
        try:
            body = FlagBody.model_validate_json(await request.body())
        except ValidationError:
            raise HTTPException(422, "a flag names a run_id and may give a right_answer of at most 2,000 characters") from None
        async with kernel.host.units(scope_of(principal)) as uow:
            row = (await uow.session.execute(select(R.c.status, R.c.spec_hash, R.c.workspace_id,
                                                    R.c.workspace_owner_subject_id).where(
                *in_scope(R, uow.scope), R.c.run_id == body.run_id))).first()
            if row is None or await _withdrawn(uow.session, uow.scope, body.run_id, row.workspace_id):
                raise HTTPException(404, "no such answer")
            if row.status not in {status.value for status in TERMINAL_RUN_STATUSES}:
                raise HTTPException(409, "the answer is not finished")
            try:
                await feedback_rows.record(uow.session, client_id=principal.client_id, tenant_id=principal.tenant_id,
                    run_id=body.run_id, spec_hash=row.spec_hash, subject_id=principal.subject_id, giver_kind="staff",
                    rating="flag", comment=None, workspace_id=row.workspace_id,
                    workspace_owner_subject_id=row.workspace_owner_subject_id,
                    origin=feedback_rows.raised_origin(body.right_answer))
            except feedback_rows.FeedbackLocked:
                raise HTTPException(409, "this answer's flag is already in review") from None
        return JSONResponse({"status": "flagged", "run_id": body.run_id, "raised": bool(body.right_answer and body.right_answer.strip())},
                            status_code=201, headers={"Cache-Control": "no-store"})

    @router.get("/flags")
    async def flags(request: Request) -> JSONResponse:
        items = await flags_of(request)
        return JSONResponse({"items": items, "count": len(items)}, headers={"Cache-Control": "no-store"})

    @router.get("/flags.jsonl")
    async def flags_export(request: Request) -> Response:
        items = await flags_of(request)
        day = kernel.clock().astimezone(timezone.utc).strftime("%Y-%m-%d")
        return Response(flags_file(items), media_type="application/x-ndjson; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="raised-answers-{day}.jsonl"',
                                 "Cache-Control": "no-store"})

    @router.get("/channels")
    async def channels(request: Request) -> JSONResponse:
        owner_of(request)
        body = channels_of(getattr(getattr(kernel, "client", None), "deploy", None),
                           getattr(request.app.state, "delivery", None),
                           sum(1 for key in owner.keys() if key.get("revoked_at") is None))
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    @router.get("/system")
    async def system(request: Request) -> JSONResponse:
        principal = owner_of(request)
        from agentogami import __version__
        from agentogami.hosts.settings import DATA_DIR_VAR
        from agentogami.kernel.events.relay import outbox_lag

        settings = getattr(kernel.host, "settings", None)
        async with kernel.host.units(scope_of(principal)) as uow:
            body = await read_system(uow.session, data_dir=environ.get(DATA_DIR_VAR) or None,
                                     artifacts_dir=getattr(settings, "artifacts_dir", None))
        lag = await outbox_lag(kernel.host.units, principal.client_id, kernel.clock())
        body["product"] = product_name(environ)
        body["agent"] = await asyncio.to_thread(agent_of, kernel, getattr(request.app.state, "delivery", None))
        loops_alive = getattr(request.app.state, "loops_alive", None)
        spec_ref = getattr(kernel, "spec_ref", None)
        body.update({"version": __version__, "spec_hash": getattr(spec_ref, "spec_hash", None),
                     "started_at": started_at.isoformat(), "serving": loops_alive is None or bool(loops_alive()),
                     "outbox": {"unexported": lag.unexported, "oldest_age_s": lag.oldest_age_s},
                     "backing_up": _backing_up.locked(), "restore_asked": _restore_asked()})
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    # --- the owner's own backups (step 8) ---------------------------------------------------------------------------

    def refuse_cross_site(request: Request) -> None:
        """A change carries this page's own Origin, as every owner change does (`owner_access.py`): the session cookie
        alone never makes a change."""
        if not same_origin(request):
            raise HTTPException(403, "cross-site request refused")

    def _volume() -> Any:
        from pathlib import Path as PathType
        from agentogami.hosts.settings import DATA_DIR_VAR

        folder = environ.get(DATA_DIR_VAR) or None
        if folder is None:
            raise HTTPException(409, "this agent keeps no volume of its own, so it makes no backups")
        return PathType(folder)

    def _restore_asked() -> dict | None:
        from agentogami.hosts import appliance_backup
        from agentogami.hosts.settings import DATA_DIR_VAR

        folder = environ.get(DATA_DIR_VAR) or None
        return None if folder is None else appliance_backup.restore_asked(folder)

    @router.post("/backups")
    async def make_backup(request: Request) -> JSONResponse:
        """One backup of the agent's database, now. One at a time: a second ask while one is being written is told so,
        rather than two `pg_dump`s racing for the disk."""
        from agentogami.hosts import appliance_backup

        owner_of(request)
        refuse_cross_site(request)
        data = _volume()
        if _backing_up.locked():
            raise HTTPException(409, "a backup is already being made; it will be in the list when it is done")
        async with _backing_up:
            async with kernel.host.units(scope_of(owner_of(request))) as uow:
                # The room the dump may need: a volume that fills takes PostgreSQL down with it.
                size = int((await uow.session.execute(text("SELECT pg_database_size(current_database())"))).scalar() or 0)
            try:
                made = await asyncio.to_thread(appliance_backup.make_backup, data, _socket_of(environ), run=dump,
                                               database=DATABASE, database_bytes=size)
            except appliance_backup.BackupBusy as waiting:
                raise HTTPException(409, waiting.message) from None
            except appliance_backup.BackupNoRoom as full:
                # The owner's own to fix (the system screen shows the volume's free space), so they are told.
                raise HTTPException(507, full.message) from None
            except appliance_backup.BackupError as refused:
                # The backup did not happen, and nothing is being written: 409 would read as "wait", which is wrong.
                # Its own words go to this server's log, never over the wire, whatever runner made them (P58).
                logger.warning("owner backup: %s", refused.message)
                raise HTTPException(500, "the backup could not be made; this server's log says why") from None
        return JSONResponse(made.as_json(), status_code=201, headers={"Cache-Control": "no-store"})

    @router.get("/backups/{name}")
    async def take_backup(request: Request, name: Annotated[str, Path(min_length=1, max_length=200)]) -> Response:
        from agentogami.hosts import appliance_backup

        owner_of(request)
        try:
            file = appliance_backup.named(_volume(), name)
        except appliance_backup.BackupError as refused:
            raise HTTPException(404, refused.message) from None
        return FileResponse(file, media_type="application/octet-stream", filename=file.name,
                            headers={"Cache-Control": "no-store"})

    @router.post("/restore")
    async def ask_restore(request: Request) -> JSONResponse:
        """Ask for a backup to be put back. The agent stops and the supervisor restores it before starting again,
        because a restore never happens while the agent serves (`appliance_backup.py`)."""
        from agentogami.hosts import appliance_backup

        owner_of(request)
        refuse_cross_site(request)
        data = _volume()
        if _backing_up.locked():
            # The restart this asks for would kill the `pg_dump` that is running and orphan its half-written file.
            raise HTTPException(409, "a backup is being made; ask again when it is done")
        body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
        name = str((body or {}).get("backup") or "")
        try:
            asked = await asyncio.to_thread(appliance_backup.ask_restore, data, name)
        except appliance_backup.BackupError as refused:
            raise HTTPException(409, refused.message) from None
        logger.warning("owner restore: %s asked for; the agent restarts", name)
        if stop is not None:
            from agentogami.hosts.model_portal import request_restart

            # The supervisor restores it between this host's exit and the next one's start (`appliance.py` watch):
            # EXIT_RESTART is how it is told the stop is on purpose.
            request_restart()
            asyncio.get_running_loop().call_later(RESTART_DELAY_S, stop.set)
        return JSONResponse({**asked, "restarting": True}, status_code=202, headers={"Cache-Control": "no-store"})

    return router


async def _frames(kernel: Any, scope: Scope, cursor: tuple[datetime, str, int], handles, request: Request,
                  stop: asyncio.Event | None) -> AsyncIterator[bytes]:
    """The stream's body: a page after the cursor, each event a frame with its cursor as the id, then a wait of
    `STREAM_POLL_S`; a comment line every `HEARTBEAT_S` when quiet. It ends at the host's stop or the client's leave;
    each read is a short unit of its own, so no connection is held across a wait (as `kernel/events/stream.py`)."""
    quiet = 0.0
    yield b": connected\n\n"
    while not (stop is not None and stop.is_set()):
        if await request.is_disconnected():
            return
        async with kernel.host.units(scope) as uow:
            rows = await events_after(uow.session, uow.scope, cursor, STREAM_PAGE)
        for row in rows:
            cursor = (row.exported_at, row.run_id, row.seq)
            data = json.dumps(project(row, handles), separators=(",", ":"))
            yield f"id: {encode_cursor(row)}\nevent: event\ndata: {data}\n\n".encode()
        if len(rows) == STREAM_PAGE:
            continue
        quiet = 0.0 if rows else quiet + STREAM_POLL_S
        if quiet >= HEARTBEAT_S:
            quiet = 0.0
            yield b": keepalive\n\n"
        try:
            await asyncio.wait_for(_stopped(stop), STREAM_POLL_S)
            return
        except asyncio.TimeoutError:
            pass


async def _stopped(stop: asyncio.Event | None) -> None:
    if stop is None:
        await asyncio.Event().wait()
    else:
        await stop.wait()
