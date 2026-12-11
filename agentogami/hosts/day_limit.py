"""A live agent stopped at its day spending limit: what the visitor reads and what the owner is told.

A run stopped at the day limit is one the engine ended `limit_reached(budget)` (its `run.limit_reached` event, written by
runtime) on a UTC day whose deployment row (`budget_scopes`, kind `deployment`, written by the budget brake alone) is spent
(settled + held at or over its allowance, the brake's own refusal rule), while the run's own row is not: a run stopped by
its per-run limit is not one. Nothing else is read: no model output, no tool result, no request field, so a model or a tool
has no way to raise it, and nothing is written (the facts are the engine's own records).

- **The visitor** (`stopped_at_day_limit`): the public chat page, the widget and the team chat answer the word `day_limit`
  for such a run (`hosts/delivery_widget.py`); the page shows its own neutral sentence. The word carries no amount.
- **The owner** (`day_limit_today`): the staff desk (`GET /api/staff-desk`, `hosts/staff_desk.py`) carries `day_limit`
  while today's row is spent and a run has stopped at it: the day's allowance, when the first such run stopped, and the next
  00:00 UTC. The Studio reads the desk through the Go live spool (`hosts/live_inbox.py`) and shows it on the agent's page and
  in the Inbox. It is a state of the day, not an event: one notice per agent per day, whatever the number of visitors stopped.
- **A new limit applies at once** (`follow_started_build`): when the host starts, today's deployment row takes the day limit of
  the build it serves (`kernel/budget/caps.py:follow_files_today`, the budget's own writer). A build put live with a higher
  limit answers again the same day, and the notice clears, since the row is no longer spent.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, func, or_, select

from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.tenancy import CLIENT_WIDE_TENANT
from agentogami.kernel.state import tables

__all__ = ["DAY_LIMIT", "DayLimit", "day_limit_today", "follow_started_build", "stopped_at_day_limit"]

DAY_LIMIT = "day_limit"   # the visitor's failure word
_MICRO = Decimal(1_000_000)


class DayLimit(BaseModel):
    """Today's stop at the day limit, as the owner is told it."""
    model_config = ConfigDict(extra="forbid")
    amount: str            # the day's allowance, "5.00"
    currency: str
    display: str           # "USD 5.00"
    stopped_at: str        # when the first run of the day stopped at it (ISO, UTC)
    until: str             # the next 00:00 UTC, when the day's row starts again


def _stops(client_id: str):
    """The `run.limit_reached(budget)` events of `client_id` whose run stopped at the day limit (the module docstring), with the
    deployment row of the event's UTC day."""
    events, runs, rows = tables.outbox_events, tables.runs, tables.budget_scopes
    own, day = rows.alias("own"), rows.alias("day")
    utc_day = func.to_char(func.timezone("UTC", events.c.created_at), "YYYY-MM-DD")
    return (select(events.c.run_id, events.c.created_at, day.c.allowance, day.c.currency)
            .select_from(events
                         .join(runs, and_(runs.c.client_id == events.c.client_id, runs.c.run_id == events.c.run_id))
                         .outerjoin(own, and_(own.c.client_id == runs.c.client_id, own.c.tenant_id == runs.c.tenant_id,
                                              own.c.kind == "root_run", own.c.key == runs.c.root_run_id))
                         .join(day, and_(day.c.client_id == events.c.client_id, day.c.tenant_id == CLIENT_WIDE_TENANT,
                                         day.c.kind == "deployment", day.c.key == events.c.client_id, day.c.period == utc_day)))
            .where(events.c.client_id == client_id, events.c.type == "run.limit_reached",
                   events.c.payload["limit_reason"].astext == "budget",
                   runs.c.status == "limit_reached", runs.c.limit_reason == "budget",
                   day.c.settled + day.c.held >= day.c.allowance,
                   or_(own.c.key.is_(None), own.c.settled + own.c.held < own.c.allowance)))


async def stopped_at_day_limit(kernel: Any, principal: Any, run_id: str) -> bool:
    """Whether the run `run_id` (the caller's own, already read through `Runtime.result`) stopped at the day limit."""
    async with kernel.host.units(scope_of(principal)) as uow:
        found = (await uow.session.execute(
            _stops(uow.scope.client_id).where(tables.outbox_events.c.run_id == run_id).limit(1))).first()
    return found is not None


async def day_limit_today(kernel: Any, principal: Any) -> DayLimit | None:
    """Today's notice (UTC), or None: the day's row is not spent, or no run has stopped at it yet."""
    now = kernel.clock().astimezone(timezone.utc)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    events = tables.outbox_events
    async with kernel.host.units(scope_of(principal)) as uow:
        first = (await uow.session.execute(
            _stops(uow.scope.client_id).where(events.c.created_at >= start, events.c.created_at < start + timedelta(days=1))
            .order_by(events.c.created_at, events.c.run_id).limit(1))).first()
    if first is None:
        return None
    shown = f"{(Decimal(first.allowance) / _MICRO).quantize(Decimal('0.01'))}"
    stopped = first.created_at if isinstance(first.created_at, datetime) else datetime.fromisoformat(str(first.created_at))
    return DayLimit(amount=shown, currency=first.currency, display=f"{first.currency} {shown}",
                    stopped_at=stopped.astimezone(timezone.utc).isoformat(), until=(start + timedelta(days=1)).isoformat())


async def follow_started_build(kernel: Any) -> int | None:
    """At the host's start: today's deployment row follows the day limit of the build this host serves (its compiled spec,
    `kernel.budget.allowances`); an operator's saved cap still wins. The new allowance, or None when nothing moved."""
    from agentogami.contracts import Scope
    from agentogami.kernel.budget.caps import follow_files_today
    if getattr(kernel, "budget", None) is None:   # a stand-in kernel has no brake
        return None
    client_id = kernel.host.settings.client_id
    async with kernel.host.units(Scope.system(client_id)) as uow:
        return await follow_files_today(uow, kernel.budget.allowances, client_id=client_id,
                                        now=kernel.clock().astimezone(timezone.utc))
