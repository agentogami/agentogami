"""04.46 private admission barrier: new work only, never the settlement path."""
import pytest
from budget_harness import fence_check
from test_brake import admit, usd

from agentogami.contracts import Cancelled, ReservationPurpose, ReservationStatus
from agentogami.kernel.budget import Admitted

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("purpose", [ReservationPurpose.MAIN, ReservationPurpose.RETRY,
                                     ReservationPurpose.TOOL])
def test_private_admission_barrier_precedes_any_budget_mutation(budget_db, budget, purpose):
    run = budget_db.seed_run()
    before = budget_db.root_row(run)
    checked = []
    async def refuse(uow, stored):
        assert stored.run_id == run.run_id and stored.generation == run.fence.generation
        checked.append(stored.run_id)
        raise Cancelled()
    budget._admission_guard = refuse
    with pytest.raises(Cancelled):
        admit(budget_db, budget, run, "blocked-" + purpose.value, purpose=purpose)
    assert checked == [run.run_id]
    assert budget_db.root_row(run) == before
    assert budget_db.reservations(run) == [] and budget_db.events(run) == []


def test_private_admission_barrier_does_not_block_lookup_recovery_or_settlement(budget_db, budget):
    run = budget_db.seed_run()
    assert isinstance(admit(budget_db, budget, run, "before-control"), Admitted)
    async def refuse(uow, stored):
        pytest.fail("a control barrier reached lookup, recovered admission or settlement")
    budget._admission_guard = refuse
    assert isinstance(admit(budget_db, budget, run, "control-lookup",
                            purpose=ReservationPurpose.LOOKUP), Admitted)
    recovered = budget_db.in_uow(lambda uow: budget.admit_recovered(uow, "control-recovered",
        [run.root_key], usd(1), ReservationPurpose.TOOL, fence=run.fence,
        segment_id=run.segment_id, fence_check=fence_check))
    assert isinstance(recovered, Admitted)
    settled = budget_db.in_uow(lambda uow: budget.settle(uow, "before-control", usd(23)))
    assert settled.status is ReservationStatus.SETTLED and settled.actual == usd(23)
