"""The person's day spending limit, as a stop they can act on.

A turn (Home, the designer, a build, a repair round) that stops on its budget may have stopped on the person's or the deployment's
day row (today, UTC: `kernel/budget/brake.py` reads settled + held against the allowance). The run itself only says `budget`; this
read says whether the day row is what is used up now, when it renews, and what lifts it before then, so Studio can say one true
sentence with the next step in the person's language:

- every day row renews at midnight UTC (`kernel/budget/scopes.py` `period_for`);
- with a billing provider, a paid plan or credits the account bought move it onto the paid day limit (`Billing.sync_subscribed`, the
  one writer of `budget_caps.subscribed_accounts`): `lifted_by` `plan`, and Studio offers the payment dialog through its hook;
- without one, only this deployment's operator can raise the limit (`PUT /api/admin/budget-caps`): `lifted_by` `operator`.

A read of the caller's own rows only (their principal row and the deployment's); nothing is written. No `from __future__ import
annotations`: FastAPI reads the route's dependency annotation at runtime.
"""
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from agentogami.contracts import Principal

__all__ = ["DayLimitView", "day_limit_router", "day_used_up"]


class DayLimitView(BaseModel):
    used_up: bool
    renews_at: str                                   # the next midnight UTC, ISO 8601
    lifted_by: Literal["plan", "operator"]           # what lifts it before then (see the module docstring)


async def day_used_up(units, actor: Principal, now: datetime) -> bool:
    """Whether the person's or the deployment's day row (today, UTC) is used up, as the brake reads it. A fresh read."""
    from sqlalchemy import and_, or_, select
    from agentogami.contracts import BudgetScopeKind, Scope
    from agentogami.kernel.budget.scopes import period_for, principal_key
    from agentogami.kernel.state import tables
    rows = tables.budget_scopes
    async with units(Scope.system(actor.client_id)) as uow:
        found = (await uow.session.execute(select(rows.c.settled, rows.c.held, rows.c.allowance).where(
            rows.c.client_id == actor.client_id, rows.c.period == period_for(BudgetScopeKind.DEPLOYMENT, now),
            or_(and_(rows.c.kind == BudgetScopeKind.DEPLOYMENT.value, rows.c.key == actor.client_id),
                and_(rows.c.kind == BudgetScopeKind.PRINCIPAL.value,
                     rows.c.key == principal_key(actor.tenant_id, actor.subject_id)))))).all()
    return any(row.settled + row.held >= row.allowance for row in found)


def _next_midnight(now: datetime) -> datetime:
    day = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return day + timedelta(days=1)


def day_limit_router(kernel, authenticator) -> APIRouter:
    from agentogami.hosts.api import bearer
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(tags=["account"])

    @router.get("/api/account/day-limit", response_model=DayLimitView)
    async def day_limit(principal: actor) -> JSONResponse:
        clock = getattr(kernel, "clock", None)
        now = clock() if callable(clock) else datetime.now(timezone.utc)
        used = await day_used_up(kernel.host.units, principal, now)
        view = DayLimitView(used_up=used, renews_at=_next_midnight(now).isoformat(),
                            lifted_by="plan" if getattr(kernel, "_billing", None) is not None else "operator")
        return JSONResponse(view.model_dump(), headers={"Cache-Control": "no-store"})

    return router
