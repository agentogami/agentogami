"""The journal runs a rule case (`EvaluationClaim.repeated`, frozen at admission) REPEATS times and the report fails it on any
failed run. Synthetic claims on the migrated head, as test_quality_confirmation_journal.py."""
import json

import pytest

from agentogami.capabilities.quality import evaluation_rows as rows
from agentogami.capabilities.quality.evaluation import REPEATS, EvaluationClaim
from agentogami.contracts import GuardViolation
from tests.capabilities.test_quality_confirmation_journal import complete, finish_rest
from tests.capabilities.test_quality_evaluation_journal import Rig, begin, run_case, start, usage
from tests.kernel.state.conftest import state_db  # noqa: F401


async def first_case(engine, rig, job, result='passed'):
    """Case 0's first attempt, through the initial reservation an admitted job needs."""
    async with engine.begin() as conn:
        pending = await rows.reserve_initial_attempt(conn, job, rig.attempt(0))
    await start(engine, rig, job, pending)
    async with engine.begin() as conn:
        await rows.finish_attempt(conn, job, pending.attempt_id,
            rig.grade(0, result, claim=pending.claim, run_id=rig.runs[pending.attempt_id]), usage(), 1.5)


class RuleRig(Rig):
    """Case 0 is a rule case of the claim; case 1 is not."""

    def __init__(self):
        super().__init__()
        self.claim = self.claim.model_copy(update={'repeated': (0,)})


@pytest.mark.postgres
def test_a_rule_case_runs_again_after_a_pass_and_fails_on_its_one_wrong_run(state_db):
    """A scripted agent right twice and wrong once: the case fails with the wrong run's evidence and the count. Plants: keep W2's
    rule for it (its second run is refused after a pass), or decide it on the first run (the report says passed)."""
    async def scenario(engine):
        rig = RuleRig()
        job = await begin(engine, rig)
        await first_case(engine, rig, job)
        await run_case(engine, rig, job, 1, result='passed')
        async with engine.begin() as conn:
            with pytest.raises(GuardViolation, match='confirmation'):
                await rows.reserve_attempt(conn, job, rig.attempt(1, retry=2), safety=False)   # not a rule case: one run
        await run_case(engine, rig, job, 0, retry=2, result='passed')
        _, wrong = await run_case(engine, rig, job, 0, retry=4, result='failed')
        await finish_rest(engine, rig, job)
        report, by = await complete(engine, rig, job)
        zero, one = by[rig.claim.schedule[0]], by[rig.claim.schedule[1]]
        assert (zero['result'], zero['run_id']) == ('failed', wrong.run_id)
        assert zero['evidence'][-1] == f'rule case: passed 2 of 3 runs; it passes only when all {REPEATS} pass'
        assert zero['confirmation'] == {'trials': 3, 'passed': 2, 'failed': 1, 'repeats': REPEATS}
        assert one['result'] == 'passed' and 'confirmation' not in one
    state_db.run(scenario)


@pytest.mark.postgres
def test_a_rule_case_never_passes_on_one_run(state_db):
    """The evaluation ended after the rule case's first (passing) run. Plant: let one pass stand."""
    async def scenario(engine):
        rig = RuleRig()
        job = await begin(engine, rig)
        await first_case(engine, rig, job)
        await finish_rest(engine, rig, job, start_at=1)
        report, by = await complete(engine, rig, job, not_confirmed={0: 'self-test budget'})
        zero = by[rig.claim.schedule[0]]
        assert zero['result'] == 'indeterminate' and zero['confirmation']['unconfirmed'] == 'self-test budget'
        assert report.report['totals']['passed'] == len(rig.claim.schedule) - 1
    state_db.run(scenario)


def test_the_claim_names_each_repeated_case_once_inside_its_schedule_and_old_claims_hash_as_before():
    rig = Rig()
    assert 'repeated' not in rig.claim.model_dump(mode='json'), 'a claim with no rule case reads and hashes as before '
    def claim(repeated):
        return EvaluationClaim.model_validate_json(json.dumps({**rig.claim.model_dump(mode='json'), 'repeated': repeated}))
    assert claim([0, 3]).repeated == (0, 3)
    for bad in ([0, 0], [len(rig.claim.schedule)], [3, 0]):
        with pytest.raises(ValueError):
            claim(bad)
