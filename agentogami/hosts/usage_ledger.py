"""Four-subsystem daily token & cost rollups (`usage_daily_rollups`, WP3 F9 & §5.5).

Single writer of `usage_daily_rollups` (migration 0066; registered in `kernel/state/writers.py:PRIVATE_TABLE_WRITERS`).

Meters every settled attempt across all 4 AI subsystems (`agent_llm`, `brain_eval`, `embedding`, `rerank`, plus `tool`),
recording tokens (`input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`), rerank searches
(`unit_count`), billed credits (`credits_billed`), and catalog-estimated provider USD micros (`est_provider_cost_micros`,
explicitly `NULL` for unknown custom models — never fabricated). Because rollups are aggregated per day, totals survive
workspace `outbox_events` erasure and load across 145+ agents in `<15ms`.

The rows are written by two callers, both through `record_usage_rollup`: `UsageRollups`, the brake's usage observer
(`Budget._usage_observer`, kernel/budget/hooks.py), one row update per settled attempt of the platform's own kernels, a zero-cost
attempt on the tenant's own key or a local server included; and the hosted-run allowance of live agents
(`byok_runtime.ByokRunGate`), one run per admitted run-starting call.
"""

from __future__ import annotations

import asyncio
import csv
import io
import logging
import math
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal

from sqlalchemy import BigInteger, Column, Date, DateTime, MetaData, Table, Text, func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from agentogami.contracts import Scope
from agentogami.kernel.gateway.catalog import resolve_model

__all__ = [
    "UsageCategory",
    "UsageRollups",
    "classify_usage_category",
    "estimate_provider_cost_micros",
    "export_usage_csv",
    "monthly_byok_runs",
    "provider_index",
    "record_usage_rollup",
    "report_credits_with",
    "summarize_usage",
    "billed_credits_by_workspace",
    "usage_daily_rollups",
]

logger = logging.getLogger(__name__)

UsageCategory = Literal["agent_llm", "brain_eval", "embedding", "rerank", "tool"]
# A billing provider's answer: the credits it charged for one settled attempt (`kernel/budget/hooks.SettledAttempt`), 0 for none,
# `None` when its charge has not happened yet (it will charge later and add the credits with `UsageRollups.add_credits`)
CreditsOf = Callable[[Any], Awaitable[int | None]]
# How many attempts counted at 0 credits while their charge was pending one observer family remembers, so a later charge adds to the
# row each was recorded under (`UsageRollups.add_credits`); the oldest is forgotten first. REFERENCE-PARAMETERS "Usage report and
# start gate seams".
PENDING_ROWS_MAX = 10_000

_metadata = MetaData()

usage_daily_rollups = Table(
    "usage_daily_rollups",
    _metadata,
    Column("client_id", Text, primary_key=True),
    Column("tenant_id", Text, primary_key=True),
    Column("workspace_id", Text, primary_key=True),
    Column("day_utc", Date, primary_key=True),
    Column("category", Text, primary_key=True),
    Column("provider_id", Text, primary_key=True),
    Column("model_id", Text, primary_key=True),
    Column("billing_mode", Text, primary_key=True),
    Column("run_count", BigInteger, nullable=False),
    Column("attempt_count", BigInteger, nullable=False),
    Column("input_tokens", BigInteger, nullable=False),
    Column("output_tokens", BigInteger, nullable=False),
    Column("cache_read_tokens", BigInteger, nullable=False),
    Column("cache_write_tokens", BigInteger, nullable=False),
    Column("unit_count", BigInteger, nullable=False),
    Column("credits_billed", BigInteger, nullable=False),
    Column("est_provider_cost_micros", BigInteger, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

# Constant read-only fallback query over live kernel `reservations JOIN outbox_events` so deployments with historical
# turns (including $0 local Ollama & unpriced BYOK turns) display accurate 4-subsystem token metrics immediately.
_LIVE_SETTLED_FALLBACK = text(
    "SELECT r.role, r.model, r.actual, DATE(e.ts AT TIME ZONE 'UTC') AS day_utc, "
    "COUNT(*) AS attempt_count, COUNT(DISTINCT r.run_id) AS run_count, "
    "COALESCE(SUM(CAST(e.payload -> 'usage' ->> 'input_tokens' AS BIGINT)), 0) AS input_tokens, "
    "COALESCE(SUM(CAST(e.payload -> 'usage' ->> 'output_tokens' AS BIGINT)), 0) AS output_tokens, "
    "COALESCE(SUM(CAST(e.payload -> 'usage' ->> 'cache_read_tokens' AS BIGINT)), 0) AS cache_read_tokens, "
    "COALESCE(SUM(CAST(e.payload -> 'usage' ->> 'cache_write_tokens' AS BIGINT)), 0) AS cache_write_tokens, "
    "COALESCE(SUM(CAST(e.payload -> 'usage' ->> 'unit_count' AS BIGINT)), 0) AS unit_count, "
    "COALESCE(SUM(r.actual), 0) AS cost_micros "
    "FROM reservations r JOIN outbox_events e "
    "ON e.attempt_id = r.attempt_id AND e.client_id = r.client_id AND e.type = 'attempt.settled' "
    "WHERE r.client_id = :client AND r.tenant_id = :tenant AND r.status = 'settled' AND r.purpose <> 'child' "
    "AND (e.payload ->> 'settled_zero') IS NULL AND e.ts >= :since "
    "GROUP BY r.role, r.model, r.actual, DATE(e.ts AT TIME ZONE 'UTC')"
)


def classify_usage_category(role: str | None, *, is_brain_or_eval: bool = False) -> UsageCategory:
    r = (role or "").strip().lower()
    if r == "embedding":
        return "embedding"
    if r == "rerank":
        return "rerank"
    if r == "tool":
        return "tool"
    if is_brain_or_eval or r in ("judge", "critic_judge", "brain"):
        return "brain_eval"
    return "agent_llm"


def estimate_provider_cost_micros(
    provider_id: str,
    model_id: str,
    *,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    unit_count: int = 0,
) -> int | None:
    """Compute catalog-estimated upstream cost in USD micros, or `None` for custom/unknown rate models (never fabricated)."""
    prov = provider_id.strip().lower()
    if prov in ("ollama", "local", "vllm", "infinity"):
        return 0
    meta = resolve_model(prov, model_id)
    if meta.custom and meta.input_usd_per_mtok is None and meta.per_1k_searches_usd is None:
        return None
    if meta.kind == "rerank":
        if meta.per_1k_searches_usd is None and meta.input_usd_per_mtok is None:
            return None
        search_micro = (meta.per_1k_searches_usd or 0.0) * 1_000_000 * (max(unit_count, 0) / 1_000.0)
        tok_micro = (meta.input_usd_per_mtok or 0.0) * 1_000_000 * (max(input_tokens, 0) / 1_000_000.0)
        return math.ceil(search_micro + tok_micro)
    if meta.input_usd_per_mtok is None:
        return None
    fresh_in = max(input_tokens - cache_read_tokens - cache_write_tokens, 0)
    in_rate = meta.input_usd_per_mtok
    out_rate = meta.output_usd_per_mtok or 0.0
    read_rate = meta.cache_read_usd_per_mtok if meta.cache_read_usd_per_mtok is not None else in_rate
    write_rate = meta.cache_write_usd_per_mtok if meta.cache_write_usd_per_mtok is not None else in_rate
    usd = (
        (fresh_in * in_rate)
        + (max(output_tokens, 0) * out_rate)
        + (max(cache_read_tokens, 0) * read_rate)
        + (max(cache_write_tokens, 0) * write_rate)
    ) / 1_000_000.0
    return math.ceil(usd * 1_000_000)


async def record_usage_rollup(
    session: AsyncSession,
    *,
    client_id: str,
    tenant_id: str,
    workspace_id: str,
    category: UsageCategory,
    provider_id: str,
    model_id: str,
    billing_mode: str,
    day_utc: date | None = None,
    run_delta: int = 0,
    attempt_delta: int = 1,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    unit_count: int = 0,
    credits_billed: int = 0,
    est_provider_cost_micros: int | None = ...,  # type: ignore[assignment]
) -> None:
    """Atomically upsert daily token, search, credit, and estimated-cost counters into `usage_daily_rollups`."""
    if tenant_id in ("", "*"):
        return
    day = day_utc or datetime.now(timezone.utc).date()
    if est_provider_cost_micros is ...:
        est_provider_cost_micros = estimate_provider_cost_micros(
            provider_id,
            model_id,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            unit_count=unit_count,
        )
    now = datetime.now(timezone.utc)
    stmt = pg_insert(usage_daily_rollups).values(  # writer-check: usage_daily_rollups
        client_id=client_id,
        tenant_id=tenant_id,
        workspace_id=workspace_id or "_home",
        day_utc=day,
        category=category,
        provider_id=provider_id,
        model_id=model_id,
        billing_mode=billing_mode,
        run_count=max(run_delta, 0),
        attempt_count=max(attempt_delta, 0),
        input_tokens=max(input_tokens, 0),
        output_tokens=max(output_tokens, 0),
        cache_read_tokens=max(cache_read_tokens, 0),
        cache_write_tokens=max(cache_write_tokens, 0),
        unit_count=max(unit_count, 0),
        credits_billed=max(credits_billed, 0),
        est_provider_cost_micros=est_provider_cost_micros,
        created_at=now,
        updated_at=now,
    )
    excluded = stmt.excluded
    next_est = (
        None
        if est_provider_cost_micros is None
        else func.coalesce(usage_daily_rollups.c.est_provider_cost_micros, 0) + excluded.est_provider_cost_micros
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[
            "client_id",
            "tenant_id",
            "workspace_id",
            "day_utc",
            "category",
            "provider_id",
            "model_id",
            "billing_mode",
        ],
        set_={
            "run_count": usage_daily_rollups.c.run_count + excluded.run_count,
            "attempt_count": usage_daily_rollups.c.attempt_count + excluded.attempt_count,
            "input_tokens": usage_daily_rollups.c.input_tokens + excluded.input_tokens,
            "output_tokens": usage_daily_rollups.c.output_tokens + excluded.output_tokens,
            "cache_read_tokens": usage_daily_rollups.c.cache_read_tokens + excluded.cache_read_tokens,
            "cache_write_tokens": usage_daily_rollups.c.cache_write_tokens + excluded.cache_write_tokens,
            "unit_count": usage_daily_rollups.c.unit_count + excluded.unit_count,
            "credits_billed": usage_daily_rollups.c.credits_billed + excluded.credits_billed,
            "est_provider_cost_micros": next_est,
            "updated_at": now,
        },
    )
    await session.execute(stmt)


async def monthly_byok_runs(
    session: AsyncSession,
    *,
    client_id: str,
    tenant_id: str,
    today: date | None = None,
) -> int:
    now_date = today or datetime.now(timezone.utc).date()
    month_start = now_date.replace(day=1)
    total = (
        await session.execute(
            select(func.coalesce(func.sum(usage_daily_rollups.c.run_count), 0)).where(
                usage_daily_rollups.c.client_id == client_id,
                usage_daily_rollups.c.tenant_id == tenant_id,
                usage_daily_rollups.c.billing_mode == "byok",
                usage_daily_rollups.c.day_utc >= month_start,
            )
        )
    ).scalar_one()
    return int(total or 0)


_WORKSPACE = re.compile(r"^ws_[0-9a-f]{12}$")
_LOCAL = frozenset({"ollama", "local", "vllm", "infinity"})
_STUDIO = "_studio"   # the rollup row of the platform's own runs (the brain), as the summary's live fallback names them
_SPEC_OF_RUN = text(
    "SELECT s.spec ->> 'name' FROM runs r JOIN spec_snapshots s ON s.client_id = r.client_id AND s.spec_hash = r.spec_hash "
    "WHERE r.client_id = :client AND r.run_id = :run"
)


def provider_index(deploy: Any, model_ids: Mapping[str, Mapping[str, str]] | None = None) -> dict[str, tuple[str, str]]:
    """Each model name an attempt can record (the deploy file's model key, or the id sent for it in `model_ids`) to its
    `(provider, model key)`. The reservation records only the name the gateway sent; the deploy file says whose it is."""
    index: dict[str, tuple[str, str]] = {}
    for provider, spec in getattr(deploy, "providers", {}).items():
        for model in getattr(spec, "models", {}):
            index.setdefault(model, (provider, model))
            sent = (model_ids or {}).get(provider, {}).get(model)
            if sent:
                index.setdefault(sent, (provider, model))
    return index


class UsageRollups:
    """The brake's usage observer: one `usage_daily_rollups` update per settled attempt (module docstring).

    - `workspace_id`: the run's spec name when it is a workspace agent's (`ws_` and 12 hex digits), else `_studio`.
    - `category`: `embedding` and `rerank` by the attempt's role; a model call of a workspace agent is `agent_llm`, of anything else
      (the brain) `brain_eval`; an `evaluation` observer (the kernels the brain opens to try a draft or grade a case) makes every
      model call `brain_eval`.
    - `billing_mode` and provider: an attempt that cost the platform nothing, on the main role of a workspace agent whose settings
      choose `byok` or `local`, is that mode on the settings' provider and model; anything on a local provider is `local`; everything
      else is `managed`, its provider found in the deploy file (`provider_index`).
    - It counts attempts and tokens, never runs (`run_count` is the hosted-run counter of `byok_runtime.ByokRunGate`). Credits are
      whatever the host's billing provider answers for the attempt (`credits_from`, set by `report_credits_with`): the number it
      charged, in the same row update; with no provider, or when its answer fails, 0. A charge the provider makes later (a retry)
      it adds with `add_credits`.

    Like billing's observer it awaits nothing in the settling unit's exit: the write is a task of its own, and an error is logged by
    class name only; a lost update is lost (usage figures, not money)."""

    def __init__(self, client_id: str, units: Any, *, index: Mapping[str, tuple[str, str]] | None = None,
                 settings_of: Callable[[str], Awaitable[Any]] | None = None, evaluation: bool = False,
                 credits_of: CreditsOf | None = None) -> None:
        self._client_id, self._units, self._index = client_id, units, dict(index or {})
        self._settings_of, self._evaluation, self._credits_of = settings_of, evaluation, credits_of
        self._writing: set[asyncio.Task[bool]] = set()
        # attempt id -> (the row it was counted under, its day), for attempts counted while their charge was pending; shared with
        # `for_evaluation` copies, so a later charge adds to the evaluation row the attempt was counted in
        self._pending: dict[str, tuple[dict[str, Any], date]] = {}

    @property
    def index(self) -> Mapping[str, tuple[str, str]]:
        """The provider index this observer files attempts by (`provider_index`): model name -> (provider, model key)."""
        return self._index

    def for_evaluation(self) -> "UsageRollups":
        """The same observer for a kernel the brain opens to try or grade an agent: its model calls are `brain_eval`."""
        copy = UsageRollups(self._client_id, self._units, index=self._index, settings_of=self._settings_of, evaluation=True,
                            credits_of=self._credits_of)
        copy._pending = self._pending
        return copy

    def credits_from(self, credits_of: CreditsOf | None) -> None:
        """Ask `credits_of(attempt)` for the credits each settled attempt was billed (`report_credits_with`); `None`: no provider."""
        self._credits_of = credits_of

    async def __call__(self, attempt: Any) -> None:
        task = asyncio.ensure_future(self.record(attempt))
        self._writing.add(task)
        task.add_done_callback(self._writing.discard)

    async def drain(self) -> None:
        """Wait for the updates in flight (tests; the host's stop)."""
        while self._writing:
            await asyncio.gather(*list(self._writing), return_exceptions=True)

    async def record(self, attempt: Any) -> bool:
        """Write the attempt's row update; True when written. An attempt with no usage recorded (a priced tool, a child's allowance)
        is not usage and writes nothing."""
        usage = attempt.usage
        if usage is None or attempt.purpose == "child":
            return False
        try:
            row = await self._row_of(attempt)
            answer = await self._credits(attempt)
            credits = answer or 0
            day = datetime.now(timezone.utc).date()
            async with self._units(Scope.system(self._client_id)) as uow:
                await record_usage_rollup(
                    uow.session, **row, day_utc=day, attempt_delta=1, credits_billed=credits,
                    input_tokens=int(usage.get("input_tokens", 0)), output_tokens=int(usage.get("output_tokens", 0)),
                    cache_read_tokens=int(usage.get("cache_read_tokens", 0)),
                    cache_write_tokens=int(usage.get("cache_write_tokens", 0)), unit_count=int(usage.get("unit_count", 0)))
            if answer is None:   # its charge is pending: remember the row, so the credits charged later land in it
                self._pending[attempt.attempt_id] = (row, day)
                while len(self._pending) > PENDING_ROWS_MAX:
                    self._pending.pop(next(iter(self._pending)))
            return True
        except Exception as error:  # noqa: BLE001 - usage figures must never break a run; the class name only, never a value
            logger.warning("usage rollup of attempt %s not written (%s)", attempt.attempt_id, type(error).__name__)
            return False

    async def add_credits(self, attempt: Any, credits: int) -> bool:
        """Add `credits` the billing provider charged for `attempt` after its row was written (a charge it retried later), to the
        same row; the attempt and its tokens were counted then. The row is the one the attempt was counted under while its charge
        was pending (an evaluation kernel's `brain_eval` included, on its day), which this observer family remembers; an attempt
        it does not remember (counted before a restart) is classified as this observer would. True when written; an error is
        logged by class name only."""
        if credits <= 0 or attempt.usage is None or attempt.purpose == "child":
            return False
        try:
            remembered = self._pending.get(attempt.attempt_id)
            row, day = remembered if remembered is not None else (await self._row_of(attempt), None)
            async with self._units(Scope.system(self._client_id)) as uow:
                await record_usage_rollup(uow.session, **row, day_utc=day, attempt_delta=0, credits_billed=int(credits))
            return True
        except Exception as error:  # noqa: BLE001 - as `record`
            logger.warning("usage credits of attempt %s not written (%s)", attempt.attempt_id, type(error).__name__)
            return False

    async def _credits(self, attempt: Any) -> int | None:
        """The provider's answer for `attempt`: `None` when its charge is pending, else the credits, or 0: none registered, or its
        answer failed (logged by class name; the usage is kept)."""
        if self._credits_of is None:
            return 0
        try:
            answer = await self._credits_of(attempt)
            return None if answer is None else max(int(answer), 0)
        except Exception as error:  # noqa: BLE001 - a lost credits figure must never lose the attempt's usage
            logger.warning("usage rollup: credits of attempt %s not known (%s)", attempt.attempt_id, type(error).__name__)
            return 0

    async def _row_of(self, attempt: Any) -> dict[str, Any]:
        """The row an attempt's usage goes to (the class docstring): its tenant, workspace, category, provider, model and mode."""
        usage = attempt.usage
        async with self._units(Scope.system(self._client_id)) as uow:
            name = (await uow.session.execute(_SPEC_OF_RUN, {"client": self._client_id, "run": attempt.run_id})).scalar()
        workspace = name if isinstance(name, str) and _WORKSPACE.fullmatch(name) else None
        role = (attempt.role or "").strip().lower()
        if role in ("embedding", "rerank") or "unit_count" in usage:
            category: UsageCategory = "rerank" if role == "rerank" or "unit_count" in usage else "embedding"
        else:
            category = classify_usage_category(role, is_brain_or_eval=self._evaluation or workspace is None)
        sent = str(attempt.model or "unknown")
        provider, model = self._index.get(sent, (sent.partition(":")[0] if ":" in sent else "unknown",
                                                 sent.partition(":")[2] if ":" in sent else sent))
        mode = "managed"
        if attempt.actual == 0 and workspace is not None and role == "main" and self._settings_of is not None:
            found = await self._settings_of(workspace)
            settings = None if found is None else found[1]
            if settings is not None and settings.billing_mode in ("byok", "local"):
                mode, provider = settings.billing_mode, settings.provider_id
                model = settings.wire_model_id or settings.model_id.partition(":")[2] or settings.model_id
        if provider in _LOCAL:
            mode = "local"
        return {"client_id": self._client_id, "tenant_id": attempt.tenant_id, "workspace_id": workspace or _STUDIO,
                "category": category, "provider_id": provider, "model_id": model, "billing_mode": mode}


async def record_live_agent_attempt(session: AsyncSession, *, client_id: str, tenant_id: str, workspace_id: str, attempt: Any,
                                    credits_billed: int, day_utc: date,
                                    index: Mapping[str, tuple[str, str]] | None = None) -> bool:
    """One answered model call of a live agent on the server's managed models, as the platform read it from the agent's usage
    report (a billing host plugin's pull, which charges it): one attempt of `agent_llm` (or `embedding` / `rerank` by its
    role) under the agent's workspace and its owner, `managed` (a local provider's: `local`), with the report's tokens, the call's
    actual cost and `credits_billed`, the credits its charge took. Written in the caller's unit (the one that moves the pull's
    cursor), so a page read twice is counted once. A call that cost nothing or reported no tokens is not counted here: an own-key
    call is counted where the egress proxy forwards it (`hosts/byok_egress.py`). The provider of a model id is the one `index` (the
    host's, `UsageRollups.index`) names, else the id's own `provider:` prefix, else "unknown". True when a row update was made."""
    usage = attempt.usage
    if not usage or attempt.actual <= 0 or attempt.purpose == "child":
        return False
    role = (attempt.role or "").strip().lower()
    if role in ("embedding", "rerank") or "unit_count" in usage:
        category: UsageCategory = "rerank" if role == "rerank" or "unit_count" in usage else "embedding"
    else:
        category = "agent_llm"
    sent = str(attempt.model or "unknown")
    # the host's provider index first (`UsageRollups.index`), as `_row_of` files it: a model id sent without its provider is the deploy file's
    provider, model = (index or {}).get(sent, (sent.partition(":")[0], sent.partition(":")[2]) if ":" in sent else ("unknown", sent))
    await record_usage_rollup(
        session, client_id=client_id, tenant_id=tenant_id, workspace_id=workspace_id, category=category, provider_id=provider,
        model_id=model, billing_mode="local" if provider in _LOCAL else "managed", day_utc=day_utc, attempt_delta=1,
        input_tokens=int(usage.get("input_tokens", 0)), output_tokens=int(usage.get("output_tokens", 0)),
        cache_read_tokens=int(usage.get("cache_read_tokens", 0) or 0), cache_write_tokens=int(usage.get("cache_write_tokens", 0) or 0),
        unit_count=int(usage.get("unit_count", 0) or 0), credits_billed=max(int(credits_billed), 0),
        est_provider_cost_micros=int(attempt.actual) if str(attempt.currency).upper() == "USD" else None)
    return True


def report_credits_with(budget: Any, credits_of: CreditsOf | None) -> "UsageRollups | None":
    """Have the host's usage rollups ask `credits_of(attempt)` (a billing provider's: the credits it charged for that settled
    attempt) and show the answer beside the attempt's tokens. Returns the rollups (for `add_credits`), or `None` when this host
    counts no usage (no product layer): then nothing is registered."""
    rollups = getattr(budget, "_usage_observer", None)
    if not isinstance(rollups, UsageRollups):
        return None
    rollups.credits_from(credits_of)
    return rollups


async def billed_credits_by_workspace(
    session: AsyncSession, *, client_id: str, tenant_id: str, first_day: date, last_day: date,
) -> dict[str, int]:
    """The credits actually charged for each workspace's agents between two UTC days (inclusive): the sum of `credits_billed` over its
    served-agent rows (`agent_llm`), keyed by workspace. A workspace with no such row is absent: nothing was recorded for it, which
    is not the same as 0 charged. The rows are what the billing extension wrote with each charge, so this is the real figure and
    any estimate from an agent's own spend is only for a host that bills nothing."""
    rows = (await session.execute(
        select(usage_daily_rollups.c.workspace_id, func.sum(usage_daily_rollups.c.credits_billed))
        .where(usage_daily_rollups.c.client_id == client_id, usage_daily_rollups.c.tenant_id == tenant_id,
               usage_daily_rollups.c.category == "agent_llm",
               usage_daily_rollups.c.day_utc >= first_day, usage_daily_rollups.c.day_utc <= last_day)
        .group_by(usage_daily_rollups.c.workspace_id)
    )).all()
    return {str(workspace): int(total or 0) for workspace, total in rows}


async def summarize_usage(
    session: AsyncSession,
    *,
    client_id: str,
    tenant_id: str,
    days: int = 7,
    today: date | None = None,
) -> dict[str, Any]:
    """Read fast `<15ms` 4-subsystem token/cost aggregates across `days` (`7` or `30`), falling back to live
    `reservations JOIN outbox_events` when `usage_daily_rollups` is empty for historical pre-0066 sessions."""
    now_date = today or datetime.now(timezone.utc).date()
    since_date = now_date - timedelta(days=max(days - 1, 0))
    rows = (
        await session.execute(
            select(usage_daily_rollups).where(
                usage_daily_rollups.c.client_id == client_id,
                usage_daily_rollups.c.tenant_id == tenant_id,
                usage_daily_rollups.c.day_utc >= since_date,
            )
        )
    ).mappings().all()

    items: list[dict[str, Any]] = [dict(r) for r in rows]
    if not items:
        since_dt = datetime.combine(since_date, datetime.min.time(), tzinfo=timezone.utc)
        live_rows = (
            await session.execute(_LIVE_SETTLED_FALLBACK, {"client": client_id, "tenant": tenant_id, "since": since_dt})
        ).mappings().all()
        for lr in live_rows:
            raw_model = str(lr["model"] or "unknown")
            prov = raw_model.split(":", 1)[0] if ":" in raw_model else (
                "ollama" if any(x in raw_model.lower() for x in ("qwen", "llama", "nomic")) else "managed"
            )
            b_mode = "local" if prov in ("ollama", "local", "vllm", "infinity") else "managed"
            items.append({
                "workspace_id": "_studio",
                "day_utc": lr["day_utc"],
                "category": classify_usage_category(lr["role"], is_brain_or_eval=True),
                "provider_id": prov,
                "model_id": raw_model,
                "billing_mode": b_mode,
                "run_count": int(lr["run_count"] or 0),
                "attempt_count": int(lr["attempt_count"] or 0),
                "input_tokens": int(lr["input_tokens"] or 0),
                "output_tokens": int(lr["output_tokens"] or 0),
                "cache_read_tokens": int(lr["cache_read_tokens"] or 0),
                "cache_write_tokens": int(lr["cache_write_tokens"] or 0),
                "unit_count": int(lr["unit_count"] or 0),
                "credits_billed": 0,
                "est_provider_cost_micros": int(lr["cost_micros"]) if b_mode != "local" else 0,
            })

    total_in = sum(int(i["input_tokens"]) for i in items)
    total_out = sum(int(i["output_tokens"]) for i in items)
    total_cache_read = sum(int(i["cache_read_tokens"]) for i in items)
    total_cache_write = sum(int(i["cache_write_tokens"]) for i in items)
    total_units = sum(int(i["unit_count"]) for i in items)
    total_credits = sum(int(i["credits_billed"]) for i in items)

    byok_in = sum(int(i["input_tokens"]) for i in items if i["billing_mode"] == "byok")
    byok_out = sum(int(i["output_tokens"]) for i in items if i["billing_mode"] == "byok")
    byok_est_known = [i["est_provider_cost_micros"] for i in items if i["billing_mode"] == "byok" and i["est_provider_cost_micros"] is not None]
    byok_has_unknown = any(i["billing_mode"] == "byok" and i["est_provider_cost_micros"] is None for i in items)

    subsystems_acc: dict[str, dict[str, Any]] = {}
    for cat in ("agent_llm", "brain_eval", "embedding", "rerank"):
        cat_items = [i for i in items if i["category"] == cat]
        c_in = sum(int(i["input_tokens"]) for i in cat_items)
        c_out = sum(int(i["output_tokens"]) for i in cat_items)
        c_cr = sum(int(i["cache_read_tokens"]) for i in cat_items)
        c_cw = sum(int(i["cache_write_tokens"]) for i in cat_items)
        c_un = sum(int(i["unit_count"]) for i in cat_items)
        c_cred = sum(int(i["credits_billed"]) for i in cat_items)
        c_ests = [int(i["est_provider_cost_micros"]) for i in cat_items if i["est_provider_cost_micros"] is not None]
        modes = sorted({str(i["billing_mode"]) for i in cat_items})
        subsystems_acc[cat] = {
            "category": cat,
            "attempt_count": sum(int(i["attempt_count"]) for i in cat_items),
            "input_tokens": c_in,
            "output_tokens": c_out,
            "cache_read_tokens": c_cr,
            "cache_write_tokens": c_cw,
            "unit_count": c_un,
            "credits_billed": c_cred,
            "est_provider_cost_micros": sum(c_ests) if c_ests else (0 if modes == ["local"] else None),
            "pure_local": modes == ["local"],
            "modes": modes,
        }

    by_provider: dict[tuple[str, str, str], dict[str, Any]] = {}
    for i in items:
        # What the platform pays for is "managed" whichever supplier answered (or none was named): the supplier is the operator's business,
        # and one model on two suppliers is one row. A person's own provider (own key, local server) keeps its own name.
        key = (MANAGED_LABEL if str(i["billing_mode"]) == "managed" else str(i["provider_id"]), str(i["model_id"]), str(i["billing_mode"]))
        acc = by_provider.setdefault(key, {
            "provider_id": key[0],
            "model_id": key[1],
            "billing_mode": key[2],
            "attempt_count": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "unit_count": 0,
            "credits_billed": 0,
            "est_provider_cost_micros": 0 if i["est_provider_cost_micros"] is not None else None,
            "rate_unknown": i["est_provider_cost_micros"] is None,
        })
        acc["attempt_count"] += int(i["attempt_count"])
        acc["input_tokens"] += int(i["input_tokens"])
        acc["output_tokens"] += int(i["output_tokens"])
        acc["cache_read_tokens"] += int(i["cache_read_tokens"])
        acc["cache_write_tokens"] += int(i["cache_write_tokens"])
        acc["unit_count"] += int(i["unit_count"])
        acc["credits_billed"] += int(i["credits_billed"])
        if i["est_provider_cost_micros"] is None:
            acc["rate_unknown"] = True
            acc["est_provider_cost_micros"] = None
        elif not acc["rate_unknown"]:
            acc["est_provider_cost_micros"] = int(acc["est_provider_cost_micros"] or 0) + int(i["est_provider_cost_micros"])

    # The credits each agent was charged, live or not: every part recorded under it (its answers, its tests, its documents), from the
    # same rows as the totals. The Brain's own work is no agent's (`_studio`); an agent charged nothing is left out.
    agent_credits: dict[str, int] = {}
    for i in items:
        if int(i["credits_billed"]) > 0 and str(i["workspace_id"]) != _STUDIO:
            agent_credits[str(i["workspace_id"])] = agent_credits.get(str(i["workspace_id"]), 0) + int(i["credits_billed"])

    cache_hit_pct = round((total_cache_read / total_in) * 100.0, 1) if total_in > 0 else 0.0
    byok_runs_mo = await monthly_byok_runs(session, client_id=client_id, tenant_id=tenant_id, today=now_date)
    all_modes = sorted({str(i["billing_mode"]) for i in items})

    return {
        "period_days": days,
        "pure_local": bool(items) and all_modes == ["local"],
        "has_byok": "byok" in all_modes,
        "totals": {
            "input_tokens": total_in,
            "output_tokens": total_out,
            "total_tokens": total_in + total_out,
            "cache_read_tokens": total_cache_read,
            "cache_write_tokens": total_cache_write,
            "cache_hit_pct": cache_hit_pct,
            "rerank_searches": total_units,
            "credits_billed": total_credits,
            "byok_tokens": byok_in + byok_out,
            "byok_est_cost_micros": sum(byok_est_known) if (byok_est_known and not byok_has_unknown) else None,
            "byok_rate_unknown": byok_has_unknown,
            "byok_runs_month": byok_runs_mo,
        },
        "subsystems": [
            subsystems_acc["agent_llm"],
            subsystems_acc["brain_eval"],
            subsystems_acc["embedding"],
            *([subsystems_acc["rerank"]] if subsystems_acc["rerank"]["attempt_count"] > 0 or subsystems_acc["rerank"]["unit_count"] > 0 else []),
        ],
        "agent_credits": agent_credits,
        "providers": sorted(by_provider.values(), key=lambda x: (-int(x["input_tokens"] + x["output_tokens"]), x["provider_id"])),
    }


MANAGED_LABEL = "managed"   # the provider a managed row names in the summary; the page shows it as "Managed" (the CSV spells it so)


def _csv_cell(value: Any) -> Any:
    """Neutralise spreadsheet formula injection (OWASP CSV injection): a text cell starting with = + - @ or a
    control character is prefixed with a single quote. Numbers pass through unchanged."""
    if isinstance(value, str) and value and value[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def export_usage_csv(summary: dict[str, Any]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "provider_id",
        "model_id",
        "billing_mode",
        "attempts",
        "input_tokens",
        "cache_read_tokens",
        "output_tokens",
        "rerank_searches",
        "credits_billed",
        "est_provider_usd",
        "cache_write_tokens",   # a reader of the older columns keeps its positions
        "est_provider_note",    # last: why the estimate cell is empty (rate_unknown) or zero (local_free)
    ])
    for row in summary.get("providers") or []:
        est = row.get("est_provider_cost_micros")
        # One type per column: the estimate is a number, or empty when the provider's rate is unknown; the note column says why.
        local = row.get("billing_mode") == "local"
        est_str = "0.0000" if local else ("" if est is None else f"{int(est) / 1_000_000:.4f}")
        est_note = "local_free" if local else ("rate_unknown" if est is None else "")
        # The same label the page shows: "Managed" for what the platform pays, the person's own provider's name otherwise.
        paid_by = "Managed" if row.get("billing_mode") == "managed" else row.get("provider_id")
        writer.writerow([
            _csv_cell(paid_by),
            _csv_cell(row.get("model_id")),
            _csv_cell(row.get("billing_mode")),
            row.get("attempt_count"),
            row.get("input_tokens"),
            row.get("cache_read_tokens"),
            row.get("output_tokens"),
            row.get("unit_count"),
            row.get("credits_billed"),
            est_str,
            row.get("cache_write_tokens", 0),
            est_note,
        ])
    return buf.getvalue()
