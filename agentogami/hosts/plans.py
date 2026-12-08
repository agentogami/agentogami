"""(8), B1-13: a client's plan chooses its per-client day cap. Two plans, set by the owner (2026-10-27): `trial` and `paid`.

- `trial`, the default, is the deploy file's `budget.principal_day` (USD 2 on the brain): every account the plans file does not
  name is on it, and so is a principal the token table does not list.
- `paid` is this deployment's `deploy/<env>.plans.yaml`, beside the deploy file, as the WooCommerce binding is:

      paid:
        day: {currency: USD, amount: 50000000}   # micro-units: USD 50 a client a day
        accounts: [acme, bolt]                   # the accounts on the paid plan; every user of one has the cap

This file gives the starting values only: the owner's team changes the caps and puts a client on `paid` in the admin panel
(`PUT /api/admin/budget-caps`, `kernel/budget/caps.py`), which applies at once to today's rows too, with no restart; a saved
change overrides this file. Without a save, an edit here needs a restart. The file holds no secret. It is not a field of `DeploySpec`, so it adds nothing to the contract surface.

The caps are the brake's own (`kernel/budget`, design section 9.1): `PeriodAllowances.principal_day_by_tenant` carries the
accounts' cap to the principal rows. A bad file refuses the start with one line that names the key, never a value
(`WooCommerceRefused`'s way), and `agentogami check` reports it.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Annotated, Any

import yaml
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError, field_validator

from agentogami.contracts import Cost
from agentogami.hosts.settings import SettingsError
from agentogami.kernel.budget import PeriodAllowances

__all__ = ["PlansFile", "PlansRefused", "load_plans", "plans_file", "with_plans"]

_Account = Annotated[str, StringConstraints(pattern=r"\S", max_length=128)]


class PlansRefused(SettingsError):
    """The deployment's plans file cannot be used (one line: the key, never a value)."""


class PaidPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    day: Cost
    accounts: tuple[_Account, ...] = ()

    @field_validator("accounts")
    @classmethod
    def _accounts(cls, accounts: tuple[str, ...]) -> tuple[str, ...]:
        if "*" in accounts:
            raise ValueError("the account '*' is the client-wide tenant")
        if len(set(accounts)) != len(accounts):
            raise ValueError("an account is listed twice")
        return accounts


class PlansFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    paid: PaidPlan


def plans_file(root: Any, env: str) -> Any:
    return root / "deploy" / f"{env}.plans.yaml"


def load_plans(client: Any) -> PlansFile | None:
    """The client's plans file, or `None` when it has none (or no root, a test's stand-in kernel)."""
    if client.root is None:
        return None
    path = plans_file(client.root, client.env)
    if not path.is_file():
        return None
    where = f"deploy/{client.env}.plans.yaml"
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        raise PlansRefused(where, "is not readable YAML") from None
    if not isinstance(raw, dict):
        raise PlansRefused(where, "must be a mapping")
    try:
        return PlansFile.model_validate(raw)
    except ValidationError as refused:
        first = refused.errors(include_url=False, include_input=False, include_context=False)[0]
        place = ".".join(str(part) for part in first["loc"]) or "(file)"
        raise PlansRefused(f"{where}:{place}", f"is refused: {first['msg']}") from None


def with_plans(allowances: PeriodAllowances, plans: PlansFile | None, env: str) -> PeriodAllowances:
    """`allowances` with the paid plan's accounts on the paid cap. The paid cap needs the default one, in its currency."""
    if plans is None:
        return allowances
    where = f"deploy/{env}.plans.yaml:paid"
    if allowances.principal_day is None:
        raise PlansRefused(where, "needs budget.principal_day in the deploy file: the trial cap is the default one")
    if plans.paid.day.currency != allowances.principal_day.currency:
        raise PlansRefused(where, "is in another currency than budget.principal_day")
    return replace(allowances, paid_day=plans.paid.day,
                   principal_day_by_tenant={account: plans.paid.day for account in plans.paid.accounts})
