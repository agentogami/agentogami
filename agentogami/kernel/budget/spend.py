"""The spend check (work item 02.61; design section 9.1 L921, section 9.2 L925 and the environments table of
section 10.3, L1035-1039; gateway-budget.md section 2 L19-20 and section 5 row 02.61).

`check_spend(budget, env)` is pure: compose's `validate` (02.91) calls it with the agent's `budget:`
(`BudgetSpec`, design section 12.2 L1206) and the environment it deploys to, and reports what it returns.

- `mode: ceiling` is refused in every environment: it is not built in v1 (section 9.2).
- A finite `per_run` (the root-run scope) and the budget's `currency` are required in every environment, `dev`
  included. Section 9.1 L921 allows `unlimited` in `dev` "only explicitly", and the schema cannot write
  `unlimited`: an amount is a finite, non-negative decimal (`_Money` refuses `inf`, `NaN` and negatives) or is
  left out. So a left-out `per_run` is never an explicit `unlimited`, and a run has no spend limit without it
  (`Limits.spend` is the root run's `per_run` in micro-units of `currency`; the host builds it, 02.42).
- Outside `dev`, a finite `per_deployment_day` (the deployment scope) is required too (section 9.1 MUST:
  "Production compositions set finite limits on every scope they use. Only `dev` may declare `unlimited`";
  section 10.3: `test` is finite too). An environment it does not know is held to the same rule.

The schema refuses `mode: ceiling` too (`BudgetMode` has only `brake`), and an amount without its currency; the
check still refuses both, for a record built without validation and for the day `BudgetMode` grows a member.
The principal scope's allowance is the deploy file's (`budget.principal_day`, `compose.period_allowances`), not
the spec's, so it is not checked here; `validate`'s `currency` rule holds it to the budget's currency.
"""

from __future__ import annotations

from agentogami.contracts import BudgetMode, BudgetSpec

DEV = "dev"


def check_spend(budget: BudgetSpec, env: str) -> list[str]:
    """The problems of the spend settings `budget` in the environment `env`, in a fixed order; empty when
    they are fine."""
    
    # must be finite and positive, "deliberately has no production defaults"), with changes: the schema
    # already makes every amount finite, so the check is the presence the environment requires, and it
    # returns the problems for the composition report instead of raising.
    problems: list[str] = []
    if budget.mode != BudgetMode.BRAKE:
        problems.append(f"budget.mode: {getattr(budget.mode, 'value', budget.mode)!r} is not built; only 'brake' "
                        "is (design section 9.2: ceiling is rejected until it ships)")
    if budget.per_run is None:
        problems.append(f"budget.per_run: {env!r} needs a finite per-run spend limit (every environment, "
                        "dev included; design section 9.1 allows unlimited only explicitly)")
    if budget.currency is None:
        problems.append(f"budget.currency: {env!r} needs the budget's currency (every environment; the "
                        "per-run limit is counted in it)")
    if env != DEV and budget.per_deployment_day is None:
        problems.append(f"budget.per_deployment_day: {env!r} needs a finite deployment day limit (design "
                        "section 9.1: only dev may go without)")
    return problems
