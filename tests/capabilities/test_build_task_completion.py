"""T04.93 (slice 93-2): a build task is done only with the golden-set evaluation of ITS candidate on the workspace's
CURRENT set and the client's approval of that EXACT spec, end to end through the real TaskCompletion on Postgres.

Real: the task (create/revise/verify through the tools), `verify_task` and its stored result, the completion port
(`kernel.runtime._task_starts.complete`, which recomputes the evidence under the exclusive policy lock and the task
row lock), the evaluation reports (98-J journal writers and `complete()`), the report card (98-R), the host-written
build marker (cap_quality.build_tasks) and the workspace-ledger approval. The committed build's provenance proof is
the one thing stood in for (its own tests cover it), as in the 93-1 and 98-R tests.
Every refusal also asserts the task stays `verifying`; every success asserts nothing was promoted.
"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from agentogami.contracts import GuardViolation, SpecRef
from agentogami.hosts.product import ProductServices
from agentogami.hosts.quality_evaluation import QualityEvaluation
from agentogami.testing import tasks
from test_task_completion import completion_harness
from test_verification_native import report_task
from tests.capabilities.test_quality_report_rollup import Pins, evaluate
from tests.hosts.test_build_task_marker import approve_manifest
from tests.hosts.test_quality_named_risk import Authority, committed
from tests.hosts.test_verification_eval_gate import criterion
from tests.kernel.state.conftest import StateDb

T0 = datetime(2026, 10, 17, 9, 0, tzinfo=timezone.utc)
DB = StateDb(None)    # only its row builders are used


class World:
    """One workspace with its evaluation host wired into the kernel's real VerificationService."""

    def __init__(self, harness, kernel, tmp_path, monkeypatch):
        self.harness, self.kernel, self.actor = harness, kernel, harness.principal
        self.engine = kernel.host.engine
        self.products = ProductServices(tmp_path / 'workspaces')
        self.wid = self.products.create(self.actor)
        self.store = self.products.owned(self.actor, self.wid)
        self.evaluation = QualityEvaluation(units=kernel.host.units, fence=None, recovered_fence=None,
            authority=Authority(self.actor), products=self.products, clock=None, snapshot=None, client_root=None)
        kernel.composer._verification.evaluation = self.evaluation
        self.scope = dict(client_id=harness.client_id, tenant_id=self.actor.tenant_id, workspace_id=self.wid,
                          subject_id=self.actor.subject_id)
        self.pins = Pins(scope=self.scope)
        # the journal rig reserves its test world for client 'c1'; this kernel's client is its own
        from agentogami.capabilities.quality.models import WorldReservation
        import tests.capabilities.test_quality_evaluation_journal as journal
        monkeypatch.setattr(journal, 'reservation', lambda: WorldReservation(world_id=uuid4().hex,
            agent_spec_ref={'client_id': harness.client_id, 'name': 'agent', 'version': '1', 'spec_hash': 'a' * 64},
            run_id='run-1', generation=1, fixture_version_id='b' * 64, fixture_sha256='b' * 64,
            resource_name='quality_' + uuid4().hex))
        self.candidate = self.spec('candidate', '1')
        self.revision = 0

    def spec(self, version, digit):
        return SpecRef(client_id=self.harness.client_id, name=self.wid, version=version, spec_hash=digit * 64)

    async def approve_current_set(self, hours=0, pins=None, scope=None):
        """The client approved this golden set (its version row and approving operation), `hours` after T0."""
        from agentogami.capabilities.quality.candidate_rows import _root
        from agentogami.capabilities.quality.models import QualityScope
        scope = QualityScope(**(scope or self.scope))
        async with self.engine.begin() as conn:
            await _root(conn, scope)
        await approve_manifest(self.engine, DB, (pins or self.pins).manifest, T0 + timedelta(hours=hours), scope,
            spec_hash=self.kernel.spec_ref.spec_hash)   # the approving run is an already-completed run of this kernel's spec

    async def evaluate(self, target=None, results=None, pins=None):
        _, job, _ = await evaluate(self.engine, pins or self.pins, target or self.candidate, results)
        return job

    async def approve_spec(self, spec=None, request='approve-1'):
        await self.evaluation.approvals.decide(self.actor, self.wid, spec or self.candidate,
            decision='confirm', request_id=request)

    async def reject_spec(self, spec=None, request='reject-1'):
        await self.evaluation.approvals.decide(self.actor, self.wid, spec or self.candidate,
            decision='reject', request_id=request)

    async def task(self, criteria, *, mark=True, candidate=None):
        """A task with exactly these done criteria; marked as THIS candidate's build task by the host."""
        self.session, self.task_id = await report_task(self.harness, self.kernel)
        row = (await tasks.rows(self.kernel, self.harness))['tasks'][0]
        run = await tasks.admit(self.harness, self.kernel, (('revise_task', {'task': self.task_id,
            'expected_revision': 0, 'done_criteria': criteria, 'reason': 'acceptance',
            'source_message': row['source_message']}),), session=self.session, key=uuid4().hex)
        await tasks.execute(self.harness, self.kernel, run)
        self.revision = 1
        if mark:
            await self.evaluation.mark_build_task(self.actor, self.task_id, self.wid, candidate or self.candidate)

    async def verify(self):
        run = await tasks.admit(self.harness, self.kernel, (('verify_task', {'task': self.task_id}),),
            session=self.session, key=uuid4().hex)
        await tasks.execute(self.harness, self.kernel, run)

    async def to_verifying(self):
        for state in ('active', 'verifying'):
            await self.kernel.runtime._task_starts.control(self.actor, self.task_id, self.revision, state, 'review')
            self.revision += 1

    async def complete(self):
        return await self.kernel.runtime._task_starts.complete(self.actor, self.task_id, self.revision)

    async def state(self):
        return (await tasks.rows(self.kernel, self.harness))['tasks'][0]['state']

    async def refused(self):
        with pytest.raises(GuardViolation, match='verification'):
            await self.complete()
        assert await self.state() == 'verifying'

    def build_fields(self):
        status = self.store.status(self.wid)
        return {key: status.get(key) for key in ('spec_ref', 'spec_current', 'build_keys', 'built_specs', 'gates', 'dirty')}


def drive(harness, tmp_path, monkeypatch, scenario):
    async def go(kernel):
        await scenario(World(harness, kernel, tmp_path, monkeypatch))
    harness._drive(go)


@pytest.mark.postgres
@pytest.mark.parametrize('case', ['golden-case-fails', 'no-approval', 'approval-of-another-spec',
    'approval-withdrawn-after-verification', 'newer-set-after-verification', 'both-pass'])
def test_build_task_done_needs_eval_and_client_approval(pg_schema, tmp_path, monkeypatch, case):
    """T04.93. A golden case fails, or the spec changes after approval: done is refused. Both pass: done."""
    harness = completion_harness(pg_schema)

    async def scenario(w):
        await w.approve_current_set()
        job = await w.evaluate(results={0: 'failed'} if case == 'golden-case-fails' else None)
        await w.task([criterion(job, w.wid, agent=w.candidate)])
        before = w.build_fields()
        if case == 'approval-of-another-spec':
            await w.approve_spec(w.spec('candidate-edited', '3'))   # the client approved a spec that is not this one
        elif case != 'no-approval':
            await w.approve_spec()
        await w.verify()
        await w.to_verifying()
        if case in {'golden-case-fails', 'no-approval', 'approval-of-another-spec'}:
            await w.refused()
            return
        if case == 'approval-withdrawn-after-verification':
            await w.reject_spec()                     # the spec the client approved is no longer approved
            await w.refused()
            await w.approve_spec(request='approve-again')
        elif case == 'newer-set-after-verification':
            newer = Pins(scope=w.scope, cases=w.pins.cases[:3])
            await w.approve_current_set(hours=1, pins=newer)   # a new golden set replaced the one it passed
            await w.refused()
            return
        done = await w.complete()
        assert done['state'] == 'done' and done['passed'] == done['total'] == 3   # the eval, build:eval, build:approval
        assert await w.state() == 'done'
        assert w.build_fields() == before, 'eligible and done never promote: no build commit, no binding, no gate'
    drive(harness, tmp_path, monkeypatch, scenario)


@pytest.mark.postgres
def test_a_withdrawn_approval_blocks_until_the_same_exact_spec_is_approved_again(pg_schema, tmp_path, monkeypatch):
    harness = completion_harness(pg_schema)

    async def scenario(w):
        await w.approve_current_set()
        job = await w.evaluate()
        await w.task([criterion(job, w.wid, agent=w.candidate)])
        await w.approve_spec()
        await w.verify()
        await w.to_verifying()
        await w.reject_spec()
        await w.refused()
        await w.reject_spec(request='reject-2')    # still refused while it stays withdrawn
        await w.refused()
        await w.approve_spec(request='approve-2')
        assert (await w.complete())['state'] == 'done'
    drive(harness, tmp_path, monkeypatch, scenario)


@pytest.mark.postgres
def test_a_baseline_that_changes_after_verification_makes_the_evidence_stale(pg_schema, tmp_path, monkeypatch):
    harness = completion_harness(pg_schema)

    async def scenario(w):
        old, new = w.spec('build-1', '4'), w.spec('build-2', '5')
        committed(monkeypatch, w.store, w.wid, old)
        await w.approve_current_set()
        await w.evaluate(old)                      # the committed build's own report is the baseline
        job = await w.evaluate()
        await w.task([criterion(job, w.wid, agent=w.candidate)])
        await w.approve_spec()
        await w.verify()
        await w.to_verifying()
        committed(monkeypatch, w.store, w.wid, new)   # a different build is now committed
        await w.evaluate(new)
        await w.refused()                          # the candidate was verified against another baseline
    drive(harness, tmp_path, monkeypatch, scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('case', ['another-spec', 'older-set', 'committed-build-as-candidate', 'other-workspace'])
def test_a_model_written_eval_criterion_for_another_spec_or_set_never_satisfies_the_requirement(
        pg_schema, tmp_path, monkeypatch, case):
    """The model writes done criteria. A passing evaluation of anything but the marked candidate on the current
    set is its own passing criterion, and still not what the host requires."""
    harness = completion_harness(pg_schema)

    async def scenario(w):
        await w.approve_current_set()
        build = w.spec('build-1', '4')
        if case == 'committed-build-as-candidate':
            committed(monkeypatch, w.store, w.wid, build)
        if case == 'older-set':
            old = Pins(scope=w.scope, cases=w.pins.cases[:3])
            await w.approve_current_set(hours=-1, pins=old)            # approved BEFORE the current set
            job = await w.evaluate(pins=old)                           # a clean pass, on a superseded set
        elif case == 'another-spec':
            job = await w.evaluate(w.spec('candidate-edited', '3'))
        elif case == 'committed-build-as-candidate':
            job = await w.evaluate(build)
        else:   # other-workspace: the same candidate passes the same set in ANOTHER workspace of this owner
            other = {**w.scope, 'workspace_id': w.products.create(w.actor)}
            twin = Pins(scope=other, cases=w.pins.cases)
            await w.approve_current_set(pins=twin, scope=other)
            job = await w.evaluate(pins=twin)
        agent = {'another-spec': w.spec('candidate-edited', '3'), 'committed-build-as-candidate': build}.get(case, w.candidate)
        gate = criterion(job, other['workspace_id'] if case == 'other-workspace' else w.wid, agent=agent)
        marked = build if case == 'committed-build-as-candidate' else w.candidate
        await w.task([gate], candidate=marked)
        await w.approve_spec(marked)
        await w.verify()
        await w.to_verifying()
        await w.refused()
    drive(harness, tmp_path, monkeypatch, scenario)


@pytest.mark.postgres
def test_a_task_without_the_host_marker_is_an_ordinary_task(pg_schema, tmp_path, monkeypatch):
    """The model cannot make a task a build task, nor un-make one: only the host's marker adds the requirement."""
    harness = completion_harness(pg_schema)

    async def scenario(w):
        await w.approve_current_set()
        job = await w.evaluate()
        await w.task([criterion(job, w.wid, agent=w.candidate)], mark=False)
        await w.verify()
        await w.to_verifying()
        assert (await w.complete())['state'] == 'done', 'no marker: the eval criterion alone, as in 93-1'
    drive(harness, tmp_path, monkeypatch, scenario)


@pytest.mark.postgres
def test_marking_is_for_the_owner_of_an_existing_task_and_cannot_be_redone(pg_schema, tmp_path, monkeypatch):
    harness = completion_harness(pg_schema)

    async def scenario(w):
        await w.approve_current_set()
        job = await w.evaluate()
        await w.task([criterion(job, w.wid, agent=w.candidate)])
        with pytest.raises(GuardViolation, match='immutable'):
            await w.evaluation.mark_build_task(w.actor, w.task_id, w.wid, w.spec('candidate-edited', '3'))
        assert (await w.evaluation.mark_build_task(w.actor, w.task_id, w.wid, w.candidate)).candidate == w.candidate
        from agentogami.contracts import NotFound
        with pytest.raises(NotFound):
            await w.evaluation.mark_build_task(w.actor, 'no-such-task', w.wid, w.candidate)
    drive(harness, tmp_path, monkeypatch, scenario)
