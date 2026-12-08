"""The existing task writer accepts evaluation claims only from its bound host."""
import pytest

from agentogami.contracts import GuardViolation
from agentogami.kernel.policy import scope_of
from agentogami.testing.reference.harness import ReferenceKernel
from agentogami.testing.tasks import fixture_client


@pytest.mark.postgres
def test_quality_task_claim_requires_bound_evaluation_host(pg_schema):
    harness = ReferenceKernel(pg_schema, client=fixture_client())
    async def scenario(kernel):
        starter = kernel.runtime.default._task_starts
        async with kernel.host.units(scope_of(harness.principal)) as uow:
            with pytest.raises(GuardViolation, match='evaluation host'):
                await starter.prepare_evaluation(uow, None, None, None)
    harness._drive(scenario)
