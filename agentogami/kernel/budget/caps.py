"""The money caps the operator sets in the admin panel (design section 9.1 L909-921, section 9.2 the brake, section 8.1
one writer per table).

The files give the starting caps (`PeriodAllowances`: the spec's `budget.per_deployment_day`, the deploy file's
`budget.principal_day` and the paid plan of `deploy/<env>.plans.yaml`). Once an operator saves, the client's one `budget_caps`
row (migration 0043) replaces their amounts and the paid plan's accounts, at run time and in every process: the brake reads the
row by its primary key inside the admission's own unit of work when it makes a day row (`Budget._locked_row`), and keeps no copy.
The files still decide which scopes exist (`PeriodAllowances.of(kind) is None` is a scope off), so a cap for a scope they turn
off is refused, and so is a null cap for a scope they turn on (design 9.1: every cap finite and above zero).

A save (`save_caps`) applies at once: in its own transaction it writes the row, then today's (UTC) deployment row of the client
takes the new platform cap and today's principal rows take the trial or the paid cap by their account (a principal row's
`tenant_id` is its account, `principal_key`). Only `allowance` changes, never held, settled or a reservation: raising lets new
work start, lowering refuses new admissions, and work already admitted is never cancelled (design 9.2). A save carries the
revision it was made from; a stale one is `CapsConflict` and nothing is written (a conditional write, so of two saves from one
revision exactly one lands).

Why a save and a day's first admission never lose each other's write (lock order, `state/lock_order.py`): the save locks its
caps row, then upserts today's deployment row (`ON CONFLICT DO UPDATE`, which waits for an admission's uncommitted insert of it,
or holds the row an admission then waits for), then updates the principal rows. An admission locks the deployment row first and
reads the caps row only after it, with no lock: so it reads the caps a save committed before it, or the save's later principal
UPDATE sees the row the admission made. Without a deployment scope there is no such row to meet at, and a principal's very first
admission of the day racing a save may keep the old cap until the next UTC day; the brain and the platform always have one.

A host's start moves today's deployment row the same way (`follow_files_today`): to the day allowance in force for the build it
serves (its files, an operator's saved cap still winning), so a build put live with another day limit applies at once and not from
the next UTC day. It takes the deployment row first and reads the caps row after it with no lock, as an admission does.

The operator's caps are the client-wide row of the operator principal's own client (the platform's deployment); the save
reaches the principal rows of every tenant of that client and never another client's. The record of a save is the row's
`updated_by` and `updated_at` and one structured log line, old to new (no history table).

A subscription decides "paid" too. `subscribed_accounts` is the second list of the same row: the
accounts whose subscription is active on a paid plan, written ONLY by `set_subscribed` (called from a billing host plugin's subscription
hooks and its reconcile; this module never imports billingkit) and never by a save, which leaves it as it is. The paid day cap is for
the union of the hand-marked `paid_accounts` (a comped account: the operator's decision, never gated or charged for credits) and
`subscribed_accounts`. `set_subscribed` locks the row first and then the one principal day row it changes, the order a save
keeps. It makes the row when there is none, with the files' own amounts (NULL for the platform and trial caps, which keep the files'
value, and the files' paid cap), so a deployment whose operator never saved still follows its subscriptions.

The same row also holds two run limits the files used to fix. `per_run` is the brain's own per-run spend limit
(integer micro-units of the row's currency; the file's value is the spec's `budget.per_run`) and `task_runs_max` is the background-task
limit (the file's value is `capabilities.tasks.max_task_runs_per_deployment`). NULL means "the file's value" for both, unlike a day
cap's NULL, which is a scope the files turn off. They are saved in the same `save_caps` unit and the same revision as the day caps,
when the caller passes `LimitFiles` (the admin panel's PUT; a field the body leaves out keeps its saved value); a save without it (the People page's plan change) leaves both columns
as they are, and so does `set_subscribed`. They are read where they are used, at that moment, with no copy: the run-start port
(`RootScopeBinding.spend_source`, hosts/wiring.py) and the task claim (`TaskControls.capacity`), through `saved_per_run` and
`effective_task_runs`. A run already admitted keeps the limit its stored scope has; a lowered task limit refuses new claims only.

Why the run-start read of `per_run` needs no lock and may be of another revision than the day caps (review): it is its own read, in
the run start's unit of work, before and apart from the admission, where the brake reads the day caps after locking the deployment
row (the paragraph above). Each read is of one committed row, never a mix inside a unit, but a run can start under revision N and
be admitted under N+1's day caps. That is safe: `per_run` is the run's own ceiling and the day caps still bind every admission whatever
it holds, so a platform cap lowered after the start refuses the run's attempts at the brake like any other (design 9.2), and a
`per_run` above a later, lower platform cap can only be spent down to that cap. A save checks `per_run` against the platform cap of
its own revision, in one unit.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from agentogami.contracts import BudgetScopeKind, Cost
from agentogami.kernel.budget.scopes import PeriodAllowances, period_for
from agentogami.kernel.state import CLIENT_WIDE_TENANT, SqlUnitOfWork, tables

__all__ = ["CapsConflict", "CapsInvalid", "LimitFiles", "SavedCaps", "caps_view", "comped_accounts", "effective_allowances",
           "effective_per_run", "effective_task_runs", "follow_files_today", "read_caps", "save_caps", "saved_per_run", "saved_task_runs",
           "set_subscribed"]

logger = logging.getLogger(__name__)

# The largest amount the BIGINT columns hold (Postgres's type bound, not a chosen value).
MAX_AMOUNT: Final = 2**63 - 1
# The INTEGER `revision` column's bound (the type's): a save writes revision + 1, so a revision must stay below it.
MAX_REVISION: Final = 2**31 - 1
# The account rules of the paid plan file (`hosts/plans.py` `_Account`, `PaidPlan`): non-blank, at most 128 characters, not
# the client-wide tenant, listed once.
MAX_ACCOUNT_CHARS: Final = 128
_FIELDS: Final = ("platform_day", "trial_day", "paid_day", "paid_accounts", "revision")
# The two run limits; a save that is given `LimitFiles` carries both, a save without it carries neither.
_LIMIT_FIELDS: Final = ("per_run", "task_runs_max")


class CapsInvalid(ValueError):
    """A save's value is refused; `str()` is one plain sentence that names the field. Nothing is written."""

    def __init__(self, field: str, sentence: str) -> None:
        super().__init__(f"{field} {sentence}")
        self.field = field


class CapsConflict(Exception):
    """A save made from a revision that is no longer the current one. Nothing is written."""


@dataclass(frozen=True)
class SavedCaps:
    """The client's `budget_caps` row: amounts in integer micro-units of `currency`, `None` for a scope off."""

    currency: str
    platform_day: int | None
    trial_day: int | None
    paid_day: int | None
    paid_accounts: tuple[str, ...]
    revision: int
    updated_by: str
    updated_at: datetime
    subscribed_accounts: tuple[str, ...] = ()
    per_run: int | None = None          # NULL = the spec's `budget.per_run`
    task_runs_max: int | None = None    # NULL = the spec's `max_task_runs_per_deployment`


@dataclass(frozen=True)
class LimitFiles:
    """The files' side of the two run limits, which a save is checked against and a view shows as the default.
    `per_run`: the spec's `budget.per_run` in micro-units (`None` when the spec has none: then a saved one is refused);
    `task_runs`: the spec's `max_task_runs_per_deployment` (`None` when the spec has no `tasks` capability);
    `task_runs_bound`: the largest task limit that keeps the startup invariant (the file's value must stay below the worker's
    `claim_limit`, hosts/wiring.py), so `claim_limit - 1`; `per_run_floor`: the least a run limit may be (the Home turn's own
    spend, which narrows the root run and is refused when the root is lower). A deployment whose files use no day cap has no row to
    save (`save_caps` refuses, as for the day caps), so the run limits there stay the files'."""

    per_run: int | None = None
    task_runs: int | None = None
    task_runs_bound: int | None = None
    per_run_floor: int | None = None


def _saved(row: Mapping[str, Any]) -> SavedCaps:
    return SavedCaps(currency=row["currency"], platform_day=row["platform_day"], trial_day=row["trial_day"],
                     paid_day=row["paid_day"], paid_accounts=tuple(row["paid_accounts"]), revision=row["revision"],
                     updated_by=row["updated_by"], updated_at=row["updated_at"],
                     subscribed_accounts=tuple(row["subscribed_accounts"]), per_run=row["per_run"],
                     task_runs_max=row["task_runs_max"])


async def read_caps(uow: SqlUnitOfWork, client_id: str) -> SavedCaps | None:
    """The client's saved caps, read by the primary key in `uow`, or `None` when no operator has saved."""
    caps = tables.budget_caps
    row = (await uow.session.execute(select(caps).where(caps.c.client_id == client_id))).mappings().first()
    return None if row is None else _saved(row)


def effective_allowances(files: PeriodAllowances, saved: SavedCaps | None) -> PeriodAllowances:
    """The day allowances in force: the files' when nothing is saved (or the saved row is in another currency than the
    deployment's), else the saved amounts and paid accounts for every scope the files turn on. A scope the files turn off stays
    off; a saved null for a scope they turn on (a scope turned on after the save) keeps the file's amount."""
    currency = _currency(files)
    if saved is None or currency is None or saved.currency != currency:
        return files

    def cost(on: Cost | None, amount: int | None) -> Cost | None:
        if on is None:
            return None
        return on if amount is None else Cost(amount=amount, currency=currency)

    principal_day = cost(files.principal_day, saved.trial_day)
    paid_day = None if principal_day is None or saved.paid_day is None else Cost(amount=saved.paid_day, currency=currency)
    return PeriodAllowances(
        deployment_day=cost(files.deployment_day, saved.platform_day),
        principal_day=principal_day,
        paid_day=paid_day,
        # Paid = hand-marked (comped) accounts and the accounts with an active paid subscription
        principal_day_by_tenant={} if paid_day is None else {
            account: paid_day for account in (*saved.paid_accounts, *saved.subscribed_accounts)},
    )


def _per_run_saved(file: int | None, saved: SavedCaps | None, currency: str | None) -> bool:
    return not (saved is None or saved.per_run is None or file is None or (currency is not None and saved.currency != currency))


def effective_per_run(file: int | None, saved: SavedCaps | None, currency: str | None) -> int | None:
    """The brain's per-run spend limit in force, in micro-units: the saved one when the saved row is in the deployment's
    currency (a row in another currency is not in force, as for the day caps), else the file's."""
    return saved.per_run if _per_run_saved(file, saved, currency) else file  # type: ignore[union-attr]


def effective_task_runs(file: int | None, saved: SavedCaps | None) -> int | None:
    """The background-task limit in force: the saved one, else the file's (`None` when the spec has no tasks capability)."""
    return file if saved is None or saved.task_runs_max is None or file is None else saved.task_runs_max


async def saved_per_run(uow: SqlUnitOfWork, client_id: str, currency: str) -> int | None:
    """The client's saved per-run spend limit in `currency`, or `None` (use the file's). An unlocked read of the one
    `budget_caps` row by its primary key inside the caller's own unit of work, at the moment of the run start: no copy, no cache."""
    saved = await read_caps(uow, client_id)
    return None if saved is None or saved.currency != currency else saved.per_run


async def saved_task_runs(uow: SqlUnitOfWork, client_id: str) -> int | None:
    """The client's saved background-task limit, or `None` (use the file's). Read like `saved_per_run`: unlocked, by the
    primary key, in the caller's own unit, at the moment of a task claim."""
    saved = await read_caps(uow, client_id)
    return None if saved is None else saved.task_runs_max


def comped_accounts(files: PeriodAllowances, saved: SavedCaps | None) -> frozenset[str]:
    """The accounts the operator put on the paid plan by hand (B3: a comped account), in force now: the saved list when the
    saved row is in force (same rule as `effective_allowances`), else the files' accounts. The subscribed accounts are not here:
    they pay, so they are charged and gated for credits."""
    currency = _currency(files)
    if saved is None or currency is None or saved.currency != currency:
        return frozenset(files.principal_day_by_tenant)
    return frozenset(saved.paid_accounts)


def _files_paid(files: PeriodAllowances) -> Cost | None:
    """The files' paid cap: the plan's own, or (for allowances built without it) the one its accounts share."""
    return files.paid_day if files.paid_day is not None else next(iter(files.principal_day_by_tenant.values()), None)


def _currency(files: PeriodAllowances, fallback: str | None = None) -> str | None:
    for cost in (files.deployment_day, files.principal_day, files.paid_day):
        if cost is not None:
            return cost.currency
    return fallback


def _amount(raw: Mapping[str, Any], field: str, on: bool) -> int | None:
    value = raw[field]
    if not on:
        if value is not None:
            raise CapsInvalid(field, "is refused: this deployment's files do not use that cap, so it must be null.")
        return None
    if value is None and field == "paid_day":
        return None   # no paid plan: every account is on the trial cap
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= MAX_AMOUNT:
        raise CapsInvalid(field, "must be a whole number of micro-units above zero (every cap stays finite).")
    return value


def _accounts(raw: Mapping[str, Any], paid_day: int | None) -> tuple[str, ...]:
    accounts = raw["paid_accounts"]
    if not isinstance(accounts, list):
        raise CapsInvalid("paid_accounts", "must be a list of account names.")
    for account in accounts:
        if not isinstance(account, str) or not account.strip() or len(account) > MAX_ACCOUNT_CHARS:
            raise CapsInvalid("paid_accounts", f"must hold account names that are not blank and at most {MAX_ACCOUNT_CHARS} "
                                               "characters long.")
        if account == CLIENT_WIDE_TENANT:
            raise CapsInvalid("paid_accounts", "cannot hold '*', the client-wide tenant.")
    if len(set(accounts)) != len(accounts):
        raise CapsInvalid("paid_accounts", "lists an account twice.")
    if accounts and paid_day is None:
        raise CapsInvalid("paid_accounts", "needs a paid_day: an account on the paid plan needs its cap.")
    return tuple(accounts)


def _run_limit(raw: Mapping[str, Any], field: str, files_value: int | None, lower: int | None, upper: int | None,
               unit: str) -> int | None:
    """One run limit of a save. `None` is the file's value (always allowed); a value needs the files to use that limit
    (`files_value` not None) and must be a whole number of `unit` from `lower` (at least 1) to `upper` (when there is one); the
    sentence names the field and the bound it broke."""
    value = raw[field]
    if value is None:
        return None
    if files_value is None:
        raise CapsInvalid(field, "is refused: this deployment's files do not use that limit, so it must be null.")
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= MAX_AMOUNT:
        raise CapsInvalid(field, f"must be a whole number of {unit} above zero (or null for the files' value).")
    if lower is not None and value < lower:
        raise CapsInvalid(field, f"must be at least {lower} {unit}.")
    if upper is not None and value > upper:
        raise CapsInvalid(field, f"must be at most {upper} {unit}.")
    return value


def _checked(files: PeriodAllowances, raw: Any, limits: LimitFiles | None = None
             ) -> tuple[int | None, int | None, int | None, tuple[str, ...], int]:
    if not isinstance(raw, Mapping):
        raise CapsInvalid("body", "must be a JSON object with platform_day, trial_day, paid_day, paid_accounts and revision.")
    if "currency" in raw:
        raise CapsInvalid("currency", "is the deployment's and cannot be changed here.")
    allowed = _FIELDS if limits is None else (*_FIELDS, *_LIMIT_FIELDS)
    for field in raw:
        if field not in allowed:
            raise CapsInvalid(str(field), "is not a field of the budget caps.")
    for field in _FIELDS:   # The two run limits are optional: an absent one keeps its saved value
        if field not in raw:
            raise CapsInvalid(field, "is missing.")
    revision = raw["revision"]
    if isinstance(revision, bool) or not isinstance(revision, int) or not 0 <= revision < MAX_REVISION:
        raise CapsInvalid("revision", "must be the whole number the caps were read with.")
    principal_on = files.principal_day is not None
    platform = _amount(raw, "platform_day", files.deployment_day is not None)
    trial = _amount(raw, "trial_day", principal_on)
    paid = _amount(raw, "paid_day", principal_on)
    return platform, trial, paid, _accounts(raw, paid), revision


async def save_caps(uow: SqlUnitOfWork, files: PeriodAllowances, raw: Any, *, client_id: str, updated_by: str,
                    now: datetime, limits: LimitFiles | None = None) -> SavedCaps:
    """Save the caps `raw` (the admin panel's body) for `client_id` from the revision it carries, and apply them to today's day
    rows, all in `uow` (the module docstring). `CapsInvalid` for a refused value, `CapsConflict` for a stale revision; nothing is
    written then (the unit rolls back on the raised error).

    With `limits`, the body may also carry `per_run` and `task_runs_max` (each `None` = the file's value, a number sets it),
    checked against the files' side (`LimitFiles`) and saved with the day caps in the same unit and revision; a field the body does
    not carry keeps its saved value (a kept `per_run` is still checked against the platform cap being saved). Without `limits` the
    body may carry neither and both columns stay as they are."""
    platform, trial, paid, accounts, revision = _checked(files, raw, limits)
    currency = _currency(files)
    if currency is None:
        raise CapsInvalid("platform_day", "is refused: this deployment's files use no day cap to change.")
    caps = tables.budget_caps
    values = dict(currency=currency, platform_day=platform, trial_day=trial, paid_day=paid, paid_accounts=list(accounts),
                  revision=revision + 1, updated_by=updated_by, updated_at=now)
    before = await read_caps(uow, client_id)
    if limits is not None:
        # A field the body carries is set (`None` = the file's value); an ABSENT one keeps its saved value (an older page, or the
        # billing hooks' own saves, know only the day caps). The run limit may not exceed the platform's day cap being saved (a finite
        # cap above zero, design 9.1), nor go below the least a run needs; the task limit stays under the worker's claim limit (the
        # startup invariant of wiring.py).
        if "per_run" in raw:
            values["per_run"] = _run_limit(raw, "per_run", limits.per_run, limits.per_run_floor, platform, "micro-units")
        elif before is not None and before.per_run is not None and limits.per_run is not None:
            _run_limit({"per_run": before.per_run}, "per_run", limits.per_run, None, platform, "micro-units")   # the kept one must still fit
        if "task_runs_max" in raw:
            values["task_runs_max"] = _run_limit(raw, "task_runs_max", limits.task_runs, 1, limits.task_runs_bound,
                                                 "background tasks at once")
    # The conditional write is the revision check: two saves from one revision meet on the row (or its insert), and the second
    # finds its revision gone.
    if revision == 0:
        written = (await uow.session.execute(
            pg_insert(caps).values(client_id=client_id, tenant_id=CLIENT_WIDE_TENANT, **values)
            .on_conflict_do_nothing(index_elements=["client_id"]).returning(*caps.c))).mappings().first()
    else:
        written = (await uow.session.execute(
            update(caps).where(caps.c.client_id == client_id, caps.c.revision == revision).values(**values)
            .returning(*caps.c))).mappings().first()
    if written is None:
        raise CapsConflict("the budget caps were changed by someone else since they were read: reload them and save again.")
    saved = _saved(written)
    allowances = effective_allowances(files, saved)
    today = period_for(BudgetScopeKind.DEPLOYMENT, now)
    scopes = tables.budget_scopes
    if allowances.deployment_day is not None:
        # An upsert, not an UPDATE: it waits for a day's first admission that is inserting this row (module docstring).
        await uow.session.execute(
            pg_insert(scopes).values(
                client_id=client_id, tenant_id=CLIENT_WIDE_TENANT, kind=BudgetScopeKind.DEPLOYMENT.value, key=client_id,
                period=today, currency=currency, allowance=allowances.deployment_day.amount, settled=0, held=0,
                max_model_requests=None, max_tool_calls=None, model_requests=0, tool_calls=0,
            ).on_conflict_do_update(index_elements=["client_id", "kind", "key", "period"],
                                    set_={"allowance": allowances.deployment_day.amount}))
    if allowances.principal_day is not None:
        principal = [scopes.c.client_id == client_id, scopes.c.kind == BudgetScopeKind.PRINCIPAL.value,
                     scopes.c.period == today]
        paid_now = list(allowances.principal_day_by_tenant)   # hand-marked and subscribed
        if paid_now and allowances.paid_day is not None:
            await uow.session.execute(update(scopes).where(*principal, scopes.c.tenant_id.in_(paid_now))
                                      .values(allowance=allowances.paid_day.amount))
            principal.append(scopes.c.tenant_id.notin_(paid_now))
        await uow.session.execute(update(scopes).where(*principal).values(allowance=allowances.principal_day.amount))
    old = _summary(effective_allowances(files, before), before)
    logger.info("budget caps saved: client=%s revision=%d by=%s %s -> %s", client_id, saved.revision, updated_by, old,
                _summary(allowances, saved))
    if limits is not None:
        logger.info("run limits saved: client=%s revision=%d by=%s per_run %s -> %s, task_runs_max %s -> %s", client_id,
                    saved.revision, updated_by, None if before is None else before.per_run, saved.per_run,
                    None if before is None else before.task_runs_max, saved.task_runs_max)
    return saved


def _summary(allowances: PeriodAllowances, saved: SavedCaps | None) -> str:
    def amount(cost: Cost | None) -> int | None:
        return None if cost is None else cost.amount
    accounts = sorted(allowances.principal_day_by_tenant) if saved is None else list(saved.paid_accounts)
    return json.dumps({"platform_day": amount(allowances.deployment_day), "trial_day": amount(allowances.principal_day),
                       "paid_day": amount(allowances.paid_day if saved is not None else _files_paid(allowances)),
                       "paid_accounts": accounts}, separators=(",", ":"))


async def caps_view(uow: SqlUnitOfWork, files: PeriodAllowances, *, client_id: str, currency: str | None,
                    now: datetime, limits: LimitFiles | None = None) -> dict[str, Any]:
    """The admin panel's view of the caps (`GET /api/admin/budget-caps`): the amounts in force, where they come from, the
    revision a save must carry, and today's deployment row (zeros when it has none). with `limits`, the view also
    carries the two run limits, each as the value in force (`per_run`, `task_runs_max`), the file's value (`*_file`) and whether
    the operator saved it (`*_saved`), with the bounds a save is checked against (`per_run_min`, `task_runs_max_upper`)."""
    saved = await read_caps(uow, client_id)
    allowances = effective_allowances(files, saved)
    in_force = saved if saved is not None and allowances is not files else None
    accounts = list(saved.paid_accounts) if in_force is not None else sorted(files.principal_day_by_tenant)
    paid = allowances.paid_day if in_force is not None else _files_paid(files)
    today = period_for(BudgetScopeKind.DEPLOYMENT, now)
    scopes = tables.budget_scopes
    row = (await uow.session.execute(select(scopes.c.settled, scopes.c.held).where(
        scopes.c.client_id == client_id, scopes.c.kind == BudgetScopeKind.DEPLOYMENT.value, scopes.c.key == client_id,
        scopes.c.period == today))).first()

    def amount(cost: Cost | None) -> int | None:
        return None if cost is None else cost.amount
    extra: dict[str, Any] = {}
    if limits is not None:
        in_currency = _currency(files, currency)
        per_run = effective_per_run(limits.per_run, saved, in_currency)
        task_runs = effective_task_runs(limits.task_runs, saved)
        extra = {
            "per_run": per_run, "per_run_file": limits.per_run, "per_run_saved": _per_run_saved(limits.per_run, saved, in_currency),
            "per_run_min": limits.per_run_floor,
            "task_runs_max": task_runs, "task_runs_max_file": limits.task_runs,
            "task_runs_max_saved": saved is not None and saved.task_runs_max is not None and limits.task_runs is not None,
            "task_runs_max_upper": limits.task_runs_bound,
        }
    return {
        **extra,
        "currency": _currency(files, currency) or "",
        "platform_day": amount(allowances.deployment_day),
        "trial_day": amount(allowances.principal_day),
        "paid_day": amount(paid),
        "paid_accounts": accounts if paid is not None else [],
        "revision": 0 if saved is None else saved.revision,
        "source": "files" if in_force is None else "admin",
        "updated_by": None if saved is None else saved.updated_by,
        "updated_at": None if saved is None else saved.updated_at.isoformat(),
        "today": {"period": today, "platform_spent": 0 if row is None else row.settled,
                  "platform_held": 0 if row is None else row.held},
    }


def _plain_account(account: str) -> str:
    if not isinstance(account, str) or not account.strip() or len(account) > MAX_ACCOUNT_CHARS or account == CLIENT_WIDE_TENANT:
        raise CapsInvalid("account", "must be an account name that is not blank, not '*' and at most "
                                     f"{MAX_ACCOUNT_CHARS} characters long.")
    return account


async def set_subscribed(uow: SqlUnitOfWork, account: str, subscribed: bool, now: datetime, *, client_id: str,
                         files: PeriodAllowances) -> bool:
    """Put `account` on or off the client's `subscribed_accounts` (B2; the module docstring), and move today's principal day
    row of the account to the cap it now has. The one writer of the column. `True` when the list changed, `False` when the account
    was already where it should be or the deployment has no day caps to follow (nothing written then).

    A paid cap exists only when the row in force has one (the files' paid plan, or the operator's saved `paid_day`): an operator who
    saved no paid cap has chosen "no paid plan", and a subscription then changes nothing. Lock order: the `budget_caps` row (FOR
    UPDATE), then the one principal row (a save locks caps, deployment, principal). A principal's very first admission of the day
    racing this call may keep the old cap until the next UTC day, the same documented gap as a save's."""
    account = _plain_account(account)
    caps, scopes = tables.budget_caps, tables.budget_scopes
    locked = select(caps).where(caps.c.client_id == client_id).with_for_update()
    row = (await uow.session.execute(locked)).mappings().first()
    created = False
    if row is None:
        currency = _currency(files)
        if not subscribed or currency is None:
            return False
        paid = _files_paid(files)
        row = (await uow.session.execute(
            pg_insert(caps).values(client_id=client_id, tenant_id=CLIENT_WIDE_TENANT, currency=currency, platform_day=None,
                                   trial_day=None, paid_day=None if paid is None else paid.amount, paid_accounts=[],
                                   subscribed_accounts=[account], revision=1, updated_by="billing", updated_at=now)
            .on_conflict_do_nothing(index_elements=["client_id"]).returning(*caps.c))).mappings().first()
        created = row is not None
        if row is None:   # another unit made the row between our read and our insert: lock it, then go on as for any row
            row = (await uow.session.execute(locked)).mappings().one()
    if not created:
        listed = list(row["subscribed_accounts"])
        if (account in listed) == subscribed:
            return False
        names = [*listed, account] if subscribed else [name for name in listed if name != account]
        row = (await uow.session.execute(update(caps).where(caps.c.client_id == client_id)
                                         .values(subscribed_accounts=names).returning(*caps.c))).mappings().one()
    allowances = effective_allowances(files, _saved(row))
    if allowances.principal_day is not None:
        cap = allowances.principal_day_by_tenant.get(account, allowances.principal_day)
        await uow.session.execute(update(scopes).where(
            scopes.c.client_id == client_id, scopes.c.kind == BudgetScopeKind.PRINCIPAL.value,
            scopes.c.period == period_for(BudgetScopeKind.DEPLOYMENT, now), scopes.c.tenant_id == account,
        ).values(allowance=cap.amount))
    logger.info("subscribed accounts: client=%s %s an account (%d subscribed now)", client_id,
                "added" if subscribed else "removed", len(row["subscribed_accounts"]))
    return True


async def follow_files_today(uow: SqlUnitOfWork, files: PeriodAllowances, *, client_id: str, now: datetime) -> int | None:
    """At a host's start: today's (UTC) deployment row of `client_id` takes the day allowance in force now (`effective_allowances`
    of the files the host was started on and the operator's saved caps), the way a save moves it. The new allowance when the row
    moved; None when there is no row yet (the day's first admission makes it with that allowance), no deployment scope, or nothing
    to change (a start on the same build).

    So a build put live with another day limit applies at once, not from the next UTC day: higher, a stopped agent answers again;
    lower, new admissions are refused. Only `allowance` changes, never held or settled (design 9.2: nothing is refunded or
    cancelled). An operator's saved cap still wins over the build. The files are the compiled spec the host serves: nothing a
    request, a model or a tool says reaches this. Lock order as an admission's (the module docstring): the deployment row first,
    then the caps row read with no lock, so a save in flight either committed before this read or upserts after it."""
    allowance = effective_allowances(files, None).deployment_day
    if allowance is None:
        return None
    scopes = tables.budget_scopes
    today = period_for(BudgetScopeKind.DEPLOYMENT, now)
    where = (scopes.c.client_id == client_id, scopes.c.tenant_id == CLIENT_WIDE_TENANT,
             scopes.c.kind == BudgetScopeKind.DEPLOYMENT.value, scopes.c.key == client_id, scopes.c.period == today)
    found = (await uow.session.execute(select(scopes.c.allowance, scopes.c.currency).where(*where).with_for_update())).first()
    if found is None:
        return None
    wanted = effective_allowances(files, await read_caps(uow, client_id)).deployment_day
    if wanted is None or wanted.currency != found.currency or wanted.amount == found.allowance:
        return None
    await uow.session.execute(update(scopes).where(*where).values(allowance=wanted.amount))
    logger.info("budget: today's deployment row of %s follows the started build: %s -> %s %s", client_id, found.allowance,
                wanted.amount, wanted.currency)
    return wanted.amount
