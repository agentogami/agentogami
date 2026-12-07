"""(8), B1-13: the deployment's plans file, `deploy/<env>.plans.yaml` (`hosts/plans.py`).

Two plans, each a per-client day cap: `trial`, the default, is the deploy file's `budget.principal_day`; `paid` is this file's
`paid.day`, for the accounts it lists (every user of an account has it). The file sits beside the deploy file, as the
WooCommerce binding does, so it adds nothing to `DeploySpec` and so nothing to the contract surface. It is read at start; a bad
one refuses the start with one line that names the key and never a value, and `agentogami check` reports it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from agentogami.contracts import BudgetScopeKind, Cost
from agentogami.hosts.plans import PlansRefused, load_plans, plans_file, with_plans
from agentogami.kernel.budget import PeriodAllowances
from agentogami.kernel.budget.scopes import principal_key

PAID = {"currency": "USD", "amount": 50_000_000}
TRIAL = Cost(amount=2_000_000, currency="USD")


class Client:
    def __init__(self, root: Path | None, env: str = "prod") -> None:
        self.root, self.env = root, env


def write(root: Path, content: object, env: str = "prod") -> None:
    path = plans_file(root, env)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else yaml.safe_dump(content), encoding="utf-8")


def test_a_deployment_without_the_file_has_no_plans(tmp_path: Path) -> None:
    assert load_plans(Client(tmp_path)) is None and load_plans(Client(None)) is None   # no root: a test's stand-in kernel
    allowances = PeriodAllowances(principal_day=TRIAL)
    assert with_plans(allowances, None, "prod") is allowances


def test_the_file_names_the_paid_cap_and_the_accounts_on_it(tmp_path: Path) -> None:
    write(tmp_path, {"paid": {"day": PAID, "accounts": ["acme", "bolt"]}})
    plans = load_plans(Client(tmp_path))
    assert plans is not None and plans.paid.day == Cost(**PAID) and plans.paid.accounts == ("acme", "bolt")
    allowances = with_plans(PeriodAllowances(principal_day=TRIAL), plans, "prod")
    principal = BudgetScopeKind.PRINCIPAL
    assert allowances.of(principal, principal_key("acme", "anyone")) == Cost(**PAID)   # every user of the account
    assert allowances.of(principal, principal_key("bolt", "u1")) == Cost(**PAID)
    assert allowances.of(principal, principal_key("elsewhere", "u1")) == TRIAL          # the default plan
    assert allowances.principal_day == TRIAL


def test_a_file_that_lists_nobody_changes_nothing_but_is_still_checked(tmp_path: Path) -> None:
    write(tmp_path, {"paid": {"day": PAID}})
    plans = load_plans(Client(tmp_path))
    assert plans is not None and plans.paid.accounts == ()
    allowances = with_plans(PeriodAllowances(principal_day=TRIAL), plans, "prod")
    assert allowances.of(BudgetScopeKind.PRINCIPAL, principal_key("acme", "u1")) == TRIAL


@pytest.mark.parametrize(("content", "says"), [
    pytest.param("paid: [unclosed", "not readable YAML", id="yaml"),
    pytest.param("- a list", "must be a mapping", id="not-a-mapping"),
    pytest.param({"paid": {"day": PAID}, "gold": {"day": PAID}}, "gold", id="unknown-plan"),
    pytest.param({"paid": {"day": PAID, "accounts": ["*"]}}, "client-wide", id="the-client-wide-tenant"),
    pytest.param({"paid": {"day": PAID, "accounts": ["acme", "acme"]}}, "twice", id="an-account-twice"),
    pytest.param({"paid": {"day": {"currency": "USD", "amount": -1}}}, "day", id="a-negative-cap"),
    pytest.param({"paid": {"accounts": ["acme"]}}, "day", id="no-cap"),
])
def test_a_bad_file_is_refused_in_one_line_that_names_the_key_and_no_value(tmp_path: Path, content: object, says: str) -> None:
    write(tmp_path, content)
    with pytest.raises(PlansRefused) as refused:
        load_plans(Client(tmp_path))
    message = str(refused.value)
    assert "deploy/prod.plans.yaml" in message and says in message and "\n" not in message


@pytest.mark.parametrize(("default", "says"), [
    pytest.param(None, "budget.principal_day", id="no-trial-cap-to-be-the-default"),
    pytest.param(Cost(amount=2_000_000, currency="EUR"), "currency", id="another-currency"),
])
def test_the_paid_cap_needs_the_default_cap_in_the_same_currency(tmp_path: Path, default: Cost | None, says: str) -> None:
    write(tmp_path, {"paid": {"day": PAID, "accounts": ["acme"]}})
    plans = load_plans(Client(tmp_path))
    with pytest.raises(PlansRefused, match=says):
        with_plans(PeriodAllowances(principal_day=default), plans, "prod")


def test_agentogami_check_reports_a_plans_file_that_does_not_load_and_one_that_has_no_default_cap(tmp_path: Path) -> None:
    """A bad plans file is a finding of `agentogami check`, as the WooCommerce file is, so it is found before a host start refuses it."""
    from check_golden_writer import copy_example

    from agentogami.hosts.check import check_client
    root = copy_example(tmp_path / "client")
    assert not [item for item in check_client(root, "dev").file_refusals if item.rule == "plans"]
    write(root, {"paid": {"day": PAID, "accounts": ["*"]}}, env="dev")
    [bad] = [item for item in check_client(root, "dev").file_refusals if item.rule == "plans"]
    assert bad.where == "deploy/dev.plans.yaml" and "client-wide" in bad.message and bad.hint
    write(root, {"paid": {"day": PAID, "accounts": ["acme"]}}, env="dev")   # the example's deploy file has no principal_day
    [no_default] = [item for item in check_client(root, "dev").file_refusals if item.rule == "plans"]
    assert "budget.principal_day" in no_default.message
