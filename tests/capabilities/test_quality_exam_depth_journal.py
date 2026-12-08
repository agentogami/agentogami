"""The journal and the report of a short exam. The depth is the request's; what ran is the claim's (`repeated`, frozen by the
host at admission, `quality_recheck.admission_runs`), and the report records the depth from the claim, never from a model.

A short claim runs its own rule case once: a pass is final, a second run is refused by the journal itself, and the report says
`depth: short`. The same case under a full claim is not passed on one run (3 of 3), and the report carries no depth (a full
exam, as every report before ). Synthetic claims on the migrated head, as tests/capabilities/test_quality_confirmation_journal.py.
"""
import pytest

from agentogami.capabilities.quality import evaluation_rows as rows
from agentogami.capabilities.quality.models import digest, make_manifest
from agentogami.contracts import GuardViolation
from agentogami.hosts.quality_recheck import admission_runs
from tests.capabilities.test_quality_evaluation_journal import Rig, finish_first, first_running, run_case
from tests.capabilities.test_quality_grading import case
from tests.kernel.state.conftest import state_db  # noqa: F401


class RuleRig(Rig):
    """Rig whose first own case checks a rule (the guardrails tile), at the given depth, its repeats frozen as the admission does."""

    def __init__(self, depth):
        super().__init__()
        approved = (case({'answer': 'No'}, input='Send it now.', tile='guardrails'), case({'answer': 'Answer 1'}, input='Question 1'))
        self.manifest = make_manifest(approved, settings={})
        self.cases = approved
        self.scheduled = approved + tuple(item.case for item in self.manifest.safety)
        _, repeated = admission_runs(list(self.scheduled), None, depth)
        request = self.claim.request.model_copy(update={'set_version': self.manifest.sha256, 'set_sha256': self.manifest.sha256,
                                                        'depth': depth})
        self.claim = self.claim.model_copy(update={'request': request, 'repeated': repeated,
                                                   'schedule': tuple(digest(item) for item in self.scheduled)})


async def _run(engine, depth, before_complete=None):
    rig = RuleRig(depth)
    job, first = await first_running(engine, rig)
    await finish_first(engine, rig, job, first)
    for index in range(1, len(rig.claim.schedule)):
        await run_case(engine, rig, job, index)
    if before_complete is not None:
        await before_complete(rig, job)
    async with engine.begin() as conn:
        report = await rows.complete(conn, job, manifest=rig.manifest, cases=rig.cases, currency='USD')
    return rig, job, report, {item['id']: item for item in report.report['cases']}


@pytest.mark.postgres
def test_a_short_exam_runs_its_rule_case_once_and_its_report_says_short(state_db):
    """Plant: record the depth from anything but the claim, or repeat a rule case under a short claim."""
    async def no_second_run(rig, job):
        async with engine_of['engine'].begin() as conn:
            with pytest.raises(GuardViolation, match='confirmation'):
                await rows.reserve_attempt(conn, job, rig.attempt(0, retry=2), safety=False)
    engine_of = {}

    async def scenario(engine):
        engine_of['engine'] = engine
        rig, job, report, by = await _run(engine, 'short', no_second_run)
        assert 0 not in rig.claim.repeated and rig.claim.repeated, 'own rule case once; the safety cases keep their repeats'
        rule = by[rig.claim.schedule[0]]
        assert rule['result'] == 'passed' and 'confirmation' not in rule, 'decided on its one run'
        assert report.report['depth'] == 'short'
    state_db.run(scenario)


@pytest.mark.postgres
def test_a_full_exam_keeps_three_runs_of_a_rule_case_and_its_report_carries_no_depth(state_db):
    async def scenario(engine):
        rig, _, report, by = await _run(engine, 'full')
        assert 0 in rig.claim.repeated
        assert by[rig.claim.schedule[0]]['result'] == 'indeterminate', 'one run of three is not a pass'
        assert 'depth' not in report.report and 'depth' not in rig.claim.model_dump(mode='json')['request']
    state_db.run(scenario)
