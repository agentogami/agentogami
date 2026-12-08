"""Budget scope rows: their periods, the root-run row runtime opens, and rows read back as records
(work item 02.60; design section 9.1 L909-921; gateway-budget.md section 4; state-events.md section 4,
the `budget_scopes` and `reservations` rows).

A `budget_scopes` row is one scope in one period. The period strings are the manager's decision, recorded
in gateway-budget.md section 4 at 02.11's merge, and there is no CHECK on the column:

- a run row (root run, child run) has the period `run`: the run tree is its own period;
- a deployment or principal row (02.61) has the UTC calendar day `YYYY-MM-DD`, the window the legacy daily
  cost uses (`agentogami/ext/admission.py` L355-357: the UTC day start of an aware clock).

`period_for` is the one place both are written; 02.61 reuses it for the deployment and principal rows.
A reservation records the keys and periods it was admitted against, and settlement reads them from the
reservation, never from `period_for` again, so a hold stays in its admission period.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import insert

from agentogami.contracts import BudgetScope, BudgetScopeKind, Cost, Limits, Reservation
from agentogami.kernel.state import SqlUnitOfWork, tables
from agentogami.kernel.state.repositories import reservation_from_row

RUN_PERIOD = "run"
_RUN_KINDS = frozenset({BudgetScopeKind.ROOT_RUN, BudgetScopeKind.CHILD_RUN})
_DAY = "%Y-%m-%d"



# with changes: the legacy check refuses a naive clock and starts the day at UTC midnight; here the day
# names the period of a deployment or principal row, and a run row's period is the run itself.
def period_for(kind: BudgetScopeKind, now: datetime | None = None) -> str:
    """The period of a `budget_scopes` row of `kind`: `run` for a run row, else the UTC day of `now`,
    which must then be timezone-aware (a naive clock could name another day)."""
    if kind in _RUN_KINDS:
        return RUN_PERIOD
    if now is None or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError(f"the period of a {kind.value} scope is a UTC day: pass a timezone-aware now")
    return now.astimezone(timezone.utc).strftime(_DAY)


def principal_key(tenant_id: str, subject_id: str) -> str:
    """The `key` of a principal's day row: the tenant and the subject as one JSON array, `["t1","u1"]`.

    `budget_scopes`'s primary key (`client_id, kind, key, period`) has no tenant, and a subject id is
    unique only within its tenant, so the tenant is part of the key: the same subject id in two tenants
    gets two rows, and neither tenant learns the other's exists. JSON rather than a `/` join, so the
    pair `("t1", "u/x")` and the pair `("t1/u", "x")` never make the same key."""
    return json.dumps([tenant_id, subject_id], separators=(",", ":"))


def is_day_period(period: str) -> bool:
    """Whether `period` is a UTC calendar day as `period_for` writes it, `YYYY-MM-DD` (a real date, zero-padded)."""
    try:
        return datetime.strptime(period, _DAY).strftime(_DAY) == period
    except ValueError:
        return False


@dataclass(frozen=True)
class PeriodAllowances:
    """The allowance of each period scope's row for one UTC day (design section 9.1 L911-912: deployment
    and principal cost per period), in integer micro-units of the deployment's currency. `None` means
    the scope is not used: no key of its kind is admitted, and none is made.

    The host's `open_kernel` fills it (not built here) through `compose.period_allowances`: `deployment_day`
    from `BudgetSpec.per_deployment_day_micro` (design section 12.2 L1206) and `principal_day` from the deploy
    file's `budget.principal_day`, as the legacy `AdmissionLimits.max_daily_cost_usd` was a deployment setting
    (`agentogami/ext/admission.py` L44-67). makes the principal scope required and finite on the hosted
    platform; that is the host's to require.

    `principal_day_by_tenant`: the day allowance of the named tenants (accounts), when it differs from
    `principal_day`, the default: a client's plan chooses its cap. The host fills it from the deployment's plans file
    (`hosts/plans.py`); a tenant not named has the default. `paid_day` is the paid plan's cap even when it names no
    account yet, so the admin panel can show it; the brake reads only `of`.
    A day's row takes the allowance in force when its first admission makes it. These are the files' values: an operator's saved
    caps (`budget_caps`) replace the amounts at run time, and a save also updates today's rows (`caps.py`)."""

    deployment_day: Cost | None = None
    principal_day: Cost | None = None
    principal_day_by_tenant: Mapping[str, Cost] = field(default_factory=dict, hash=False)
    paid_day: Cost | None = None

    def __post_init__(self) -> None:
        given = [cost for cost in (self.deployment_day, self.principal_day, self.paid_day,
                                   *self.principal_day_by_tenant.values())
                 if cost is not None]
        if any(not isinstance(cost, Cost) for cost in given):
            raise TypeError("a period allowance is a Cost in integer micro-units, or None when the scope is not used")
        if len({cost.currency for cost in given}) > 1:
            raise ValueError("the period allowances are in one currency, the deployment's")
        if (self.principal_day_by_tenant or self.paid_day is not None) and self.principal_day is None:
            raise ValueError("a tenant's own principal day allowance needs the default one: the scope is off without it")

    def of(self, kind: BudgetScopeKind, key: str | None = None) -> Cost | None:
        """The day allowance of a deployment or principal row; `None` for a scope not used, and for run rows. A principal
        row whose tenant is in `principal_day_by_tenant` (`key` is its `principal_key`) has that tenant's."""
        if kind is BudgetScopeKind.DEPLOYMENT:
            return self.deployment_day
        if kind is BudgetScopeKind.PRINCIPAL:
            if key is None or not self.principal_day_by_tenant:
                return self.principal_day
            return self.principal_day_by_tenant.get(json.loads(key)[0], self.principal_day)
        return None


async def open_root_scope(uow: SqlUnitOfWork, root_run_id: str, limits: Limits, currency: str) -> BudgetScope:
    """Insert the root-run row of the run tree `root_run_id` with the run's limits (design section 9.1:
    cost, model requests, tool calls), nothing held, settled or counted, and return it.

    Runtime calls it in the transaction that admits the run (02.30), with `RunScope.limits` and the
    deployment's currency (design section 12.2 L1206, `budget.currency`). The row belongs to the unit's
    client and tenant, so a system scope, which has no tenant, cannot open one. A second call for the same
    run violates the row's key (`pk_budget_scopes`) and rolls the transaction back.
    """
    if uow.scope.tenant_id is None:
        raise ValueError("a root-run budget row belongs to a tenant: open it in the run's own scope, not a system scope")
    scopes = tables.budget_scopes
    row = (await uow.session.execute(
        insert(scopes).values(
            client_id=uow.scope.client_id,
            tenant_id=uow.scope.tenant_id,
            kind=BudgetScopeKind.ROOT_RUN.value,
            key=root_run_id,
            period=period_for(BudgetScopeKind.ROOT_RUN),
            currency=currency,
            allowance=limits.spend,
            settled=0,
            held=0,
            max_model_requests=limits.model_requests,
            max_tool_calls=limits.tool_calls,
            model_requests=0,
            tool_calls=0,
        ).returning(*scopes.c)
    )).mappings().one()
    return scope_record(row)


def _cost(amount: int | None, currency: str) -> dict[str, Any] | None:
    return None if amount is None else {"amount": amount, "currency": currency}


def scope_record(row: Mapping[str, Any]) -> BudgetScope:
    """A `budget_scopes` row as the contract's `BudgetScope`: its money columns become `Cost`s in the
    row's one currency."""
    currency = row["currency"]
    record = {name: value for name, value in row.items() if name != "currency"}
    for name in ("allowance", "settled", "held"):
        record[name] = _cost(row[name], currency)
    record["recent_fingerprints"] = [tuple(pair) for pair in row["recent_fingerprints"]]
    return BudgetScope.model_validate(record)


def reservation_record(row: Mapping[str, Any]) -> Reservation:
    """A `reservations` row as the contract's `Reservation`, which checks the row's own rules again (one
    root-run key, unique keys, settled exactly when it has an actual, a hold never above its bound). State
    reads the row (`state.repositories.reservation_from_row`, the one place), as the model census does."""
    return reservation_from_row(row)
