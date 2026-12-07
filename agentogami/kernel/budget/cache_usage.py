"""A run's prompt-cache totals (cache audit 2026-10-18, gap 4 (a)).

Every settled model call records its token buckets on its settlement, the `attempt.settled` event's `usage` (input,
output, cache reads, cache writes: `Budget.settle`, `gateway/cache_metrics.py:settlement_usage`). A run's totals are
their sum over the run tree, the scope the run's usage already counts (`runtime/inspection.py:root_usage`, the
root-run budget row): `cache_usage` reads them, in the unit's client and tenant, with no lock and no write; with
`tree=False`, the run's own calls only. When a run ends, runtime logs its own totals in one line, counts only
(`log_run_cache_usage`; review L3), which never fails the end.

Benchmark: reference-app@bc909070 backend/app/models/agent_run.py (`AgentRun.input_tokens`, `output_tokens`,
`cache_read_tokens`, `cache_write_tokens`: the run's totals beside each model attempt's own columns) and its
`scripts/context_report.sql`; hermes-agent@0a374d16 agent/turn_usage.py (L170-177: the session's
`session_cache_read_tokens` and `session_cache_write_tokens`). Changes: the totals are summed from the attempts'
durable settlement records when read, not kept in columns of their own (no migration; one source of truth), and
embedding attempts, which record no cache counts, are left out.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy import BigInteger, func, select

from agentogami.contracts import EventType, Scope
from agentogami.kernel.state import SqlUnitOfWork, SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.repositories import in_scope

__all__ = ["CacheUsage", "cache_usage", "log_run_cache_usage"]

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CacheUsage:
    """A run tree's settled model calls and their token totals. `input_tokens` holds the cache reads and writes (the
    SDK counts them in), so the uncached input is the rest, and the hit rate is reads over input."""

    calls: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int

    @property
    def uncached_tokens(self) -> int:
        return max(self.input_tokens - self.cache_read_tokens - self.cache_write_tokens, 0)

    @property
    def hit_pct(self) -> float:
        return round(100 * self.cache_read_tokens / self.input_tokens, 1) if self.input_tokens > 0 else 0.0


async def cache_usage(uow: SqlUnitOfWork, run_id: str, *, tree: bool = True) -> CacheUsage:
    """The totals of the run tree whose root is `run_id`, or with `tree=False` of the run `run_id` alone (see the
    module docstring); zeros for a run with no settled model call."""
    outbox = tables.outbox_events
    usage = outbox.c.payload["usage"]

    def total(key: str):  # type: ignore[no-untyped-def]
        return func.coalesce(func.sum(usage[key].astext.cast(BigInteger)), 0)

    row = (await uow.session.execute(
        select(func.count(), total("input_tokens"), total("output_tokens"), total("cache_read_tokens"),
               total("cache_write_tokens"))
        .where(*in_scope(outbox, uow.scope), (outbox.c.root_run_id if tree else outbox.c.run_id) == run_id,
               outbox.c.type == EventType.ATTEMPT_SETTLED.value, usage.has_key("cache_read_tokens"))
    )).one()
    return CacheUsage(*(int(value) for value in row))


async def log_run_cache_usage(units: SqlUnitOfWorkFactory, scope: Scope, run_id: str) -> None:
    """One line with the run's own totals (`cache_usage(tree=False)`) once it has ended, counts only, in a read-only
    unit of its own; nothing for a run with no settled model call. Never raises: an error logs its class only."""
    try:
        async with units(scope) as uow:
            usage = await cache_usage(uow, run_id, tree=False)
        if usage.calls == 0:
            return
        logger.info(
            "run cache usage: run=%s calls=%d in=%d uncached=%d cache_read=%d cache_write=%d out=%d hit=%.1f%%",
            run_id, usage.calls, usage.input_tokens, usage.uncached_tokens, usage.cache_read_tokens,
            usage.cache_write_tokens, usage.output_tokens, usage.hit_pct,
            extra={"event": "cache.run_usage", "run_id": run_id, "calls": usage.calls,
                   "input_tokens": usage.input_tokens, "uncached_tokens": usage.uncached_tokens,
                   "cache_read_tokens": usage.cache_read_tokens, "cache_write_tokens": usage.cache_write_tokens,
                   "output_tokens": usage.output_tokens, "hit_pct": usage.hit_pct},
        )
    except Exception as error:  # noqa: BLE001 - measurement never fails the run's end
        logger.warning("run cache usage not logged for run %s: %s", run_id, type(error).__name__)
