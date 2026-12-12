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
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from agentogami.contracts import Principal

__all__ = ["DayLimitView", "PaymentView", "day_allowance", "day_limit_router", "day_room", "day_used_up", "payment_state"]


class DayLimitView(BaseModel):
    used_up: bool
    renews_at: str                                   # the next midnight UTC, ISO 8601
    lifted_by: Literal["plan", "operator"]           # what lifts it before then (see the module docstring)
    # The most this account may spend today ({amount in micro-units, currency}), the smallest day row's allowance; None when no
    # day limit applies. Studio shows it where a larger figure (a self-test's cap) could never be reached today.
    day_allowance: Optional[dict] = None


class PaymentView(BaseModel):
    """Whether the host's start gate would start a new run for this account now (GET /api/account/payment). `can_pay` False:
    the gate refused it for payment (the account is out of credits), and `code` is the gate's own refusal code
    (`insufficient_credits`, ...), the one Studio's payment dialog knows. A host without a gate (no billing) always can."""
    can_pay: bool
    code: Optional[str] = None


async def payment_state(kernel, actor: Principal) -> PaymentView:
    """Production 2026-12-11: an account whose credits ran out while nothing in the browser asked for a run (a self-test going on,
    its live agents answering visitors) was told so nowhere. The gate is asked as for a new run, with a key no run has (its replay
    rule never passes it); nothing is written."""
    from uuid import uuid4
    from agentogami.kernel.budget.hooks import StartRefused
    gate = getattr(getattr(kernel, "budget", None), "_start_gate", None)
    if gate is None:
        return PaymentView(can_pay=True)
    try:
        await gate(actor, "account-check:" + uuid4().hex)
    except StartRefused as refused:
        return PaymentView(can_pay=False, code=refused.code)
    return PaymentView(can_pay=True)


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


async def _day_rows(units, actor: Principal, now: datetime, files) -> list[tuple[int, int, int, str]]:
    """(allowance, settled, held, currency) of each day row an attempt of `actor` is admitted against today (UTC): the
    deployment's and the person's, each that the brake's day allowances `files` turn on. A row not made yet today has its whole
    allowance in force (the operator's saved caps, else `files`: `caps.effective_allowances`, as the brake makes it) and
    nothing settled or held. A fresh read of the caller's own rows; nothing is written."""
    from sqlalchemy import select
    from agentogami.contracts import BudgetScopeKind, Scope
    from agentogami.kernel.budget.caps import effective_allowances, read_caps
    from agentogami.kernel.budget.scopes import period_for, principal_key
    from agentogami.kernel.state import tables
    rows = tables.budget_scopes
    kinds = [(kind, key) for kind, key in ((BudgetScopeKind.DEPLOYMENT, actor.client_id),
                                           (BudgetScopeKind.PRINCIPAL, principal_key(actor.tenant_id, actor.subject_id)))
             if files.of(kind) is not None]
    found = []
    async with units(Scope.system(actor.client_id)) as uow:
        saved = None
        for kind, key in kinds:
            row = (await uow.session.execute(select(rows.c.settled, rows.c.held, rows.c.allowance, rows.c.currency).where(
                rows.c.client_id == actor.client_id, rows.c.kind == kind.value, rows.c.key == key,
                rows.c.period == period_for(kind, now)))).first()
            if row is not None:
                found.append((int(row.allowance), int(row.settled), int(row.held), row.currency))
                continue
            saved = saved if saved is not None else await read_caps(uow, actor.client_id)
            allowance = effective_allowances(files, saved).of(kind, key)
            if allowance is not None:
                found.append((allowance.amount, 0, 0, allowance.currency))
    return found


async def day_room(units, actor: Principal, now: datetime, files):
    """(the room left, whether settled spend alone used a row up) of today's day rows (`_day_rows`): the tightest row's
    allowance less what it has settled and holds now. None when no day row applies. The brake still decides every admission."""
    found = await _day_rows(units, actor, now, files)
    if not found:
        return None
    return (max(0, min(allowance - settled - held for allowance, settled, held, _ in found)),
            any(settled >= allowance for allowance, settled, _, _ in found))


async def day_allowance(units, actor: Principal, now: datetime, files):
    """{amount, currency} of the most this account may spend today, the smallest allowance of today's day rows (`_day_rows`),
    or None when no day row applies."""
    found = await _day_rows(units, actor, now, files)
    if not found:
        return None
    allowance, _, _, currency = min(found)
    return {"amount": allowance, "currency": currency}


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
        budget = getattr(kernel, "budget", None)
        allowance = None if budget is None else await day_allowance(kernel.host.units, principal, now, budget.allowances)
        view = DayLimitView(used_up=used, renews_at=_next_midnight(now).isoformat(),
                            lifted_by="plan" if getattr(kernel, "_billing", None) is not None else "operator",
                            day_allowance=allowance)
        return JSONResponse(view.model_dump(), headers={"Cache-Control": "no-store"})

    @router.get("/api/account/payment", response_model=PaymentView)
    async def payment(principal: actor) -> JSONResponse:
        return JSONResponse((await payment_state(kernel, principal)).model_dump(), headers={"Cache-Control": "no-store"})

    return router
