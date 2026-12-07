"""04.46: explicit task capacity and the required principal-period brake."""
import pytest
from pydantic import ValidationError

from agentogami.capabilities.catalog import CATALOG
from agentogami.capabilities.tasks.descriptor import TasksConfig
from agentogami.kernel.compose.validation import validate
from agentogami.testing.tasks import fixture_client


def test_tasks_require_explicit_positive_capacity_configuration():
    with pytest.raises(ValidationError):
        TasksConfig(idempotency_window_s=600.0)
    valid = dict(idempotency_window_s=600.0, max_active_tasks_per_principal=2,
                 max_task_runs_per_deployment=3)
    assert TasksConfig(**valid).max_task_runs_per_deployment == 3
    for name in ("max_active_tasks_per_principal", "max_task_runs_per_deployment"):
        for bad in (0, -1, True, 1.5, "2"):
            with pytest.raises(ValidationError):
                TasksConfig(**{**valid, name: bad})


def test_tasks_compose_requires_principal_period_budget():
    client = fixture_client()
    uncapped = client.deploy.model_copy(update={"budget": client.deploy.budget.model_copy(
        update={"principal_day": None})})
    refused = validate(client.spec, uncapped, catalog=CATALOG)
    assert any(item.rule == "tasks-principal-budget" and item.where == "budget.principal_day"
               for item in refused.refusals), "Tasks must not compose without a principal-period budget"
    from agentogami.contracts import Cost
    capped = uncapped.model_copy(update={"budget": uncapped.budget.model_copy(update={
        "principal_day": Cost(amount=5_000_000, currency="USD")})})
    assert not any(item.rule == "tasks-principal-budget"
                   for item in validate(client.spec, capped, catalog=CATALOG).refusals)
    ordinary = client.spec.model_copy(update={"capabilities": {}})
    assert not any(item.rule == "tasks-principal-budget"
                   for item in validate(ordinary, uncapped, catalog=CATALOG).refusals)
