"""05.37 / 04.99 F6: the production callers of the improvement hosts.

The 04.99 hosts (`QualityImprovement`, `QualityVersion`, `QualityCriticReader` and `QualityCriticRunner`, `weekly_alert`)
are libraries until something calls them. This is that caller, and nothing else: every method reads stored facts, asks
one of those hosts and returns what it answered. It holds no state of its own, so a restarted host resumes from the
rows. Three things reach the brain as tools (ext/brain/improvement_tools): the loop's next step, the critic and the weekly check.
What needs a person stays a route (`improvement_router`): starting a round on a candidate (it spends the task's allowance), the
Improve control's state, and the client's decision on a version. The brain has no tool for any of those.

Two rules this module keeps by construction.

* The marker comes before the model. A round starts only through `QualityImprovement.begin_round`, which writes the
  immutable build-task marker for the candidate and only then calls the starter this module hands it: the next claim of
  the improvement task, started on the normal runtime. A restart replays the same claim (its key is the candidate's).
* `run_critic` and 's `second_look` are the only callers of `QualityCriticReader.evidence(provider=)`. The evidence is
  withheld for the provider of the judge that reads it: the PINNED judge of the set the evaluation ran on (read here from the
  approved set), or the second look's judge settings (`second_look_judge`), never a name anyone passes.

The weekly check's approval is the client's own switch on the Quality tab (hosts/quality_weekly_start.py): the newest
`quality_weekly_approval` event of the workspace ledger, written only by that route. Nothing a caller says stands in for it.
"""
import asyncio
import logging
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import Field
from sqlalchemy import select
from starlette.exceptions import HTTPException

from agentogami.capabilities.quality import critic_brief, evaluation_rows
from agentogami.capabilities.quality.improvement import Step
from agentogami.capabilities.quality.models import Digest, Frozen, Name, QualityScope, Text
from agentogami.capabilities.quality.store import _approved_set
from agentogami.capabilities.quality.triggers import TriggerDecision, TriggerFacts, WeeklyAlert, WeeklyCheck, decide
from agentogami.contracts import GuardViolation, NotFound, Principal, PrincipalKind
from agentogami.kernel.budget.hooks import StartRefused
from agentogami.hosts import quality_weekly
from agentogami.hosts.auth import Authenticator
from agentogami.hosts.product import ProductServices, principal_binding
from agentogami.hosts.product_routes import ProductBody, read_body
from agentogami.hosts.quality_critic import QualityCriticReader
from agentogami.hosts.quality_critic_run import QualityCriticRunner, run_critic
from agentogami.hosts.quality_improvement import QualityImprovement, RoundPlan, ref_of, task_candidates
from agentogami.hosts.quality_version import QualityVersion, VersionReview
from agentogami.hosts.improvement_history import (ImprovementHistory, brain_text, draft_protected_lines, draft_purpose,
                                                 read_history)
from agentogami.hosts.report_card_routes import quality_evaluation
from agentogami.hosts.task_start_schema import starts
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state.repositories import in_scope



def round_key(candidate_id: str) -> str:
    """The continuation key of a candidate's round: the same candidate is the same claim, so a replay starts nothing new."""
    return 'round:' + candidate_id[:32]


class CandidateRef(Frozen):
    """A candidate version the brain made under an improvement task: what the person's Try / Approve controls name."""
    task: Name
    candidate_id: Digest


class RunningWork(Frozen):
    """Work of this agent that the engine recorded as admitted and not ended, with when its run started (None when that run cannot be read):
    an improvement round (`improvement`, a run of the improvement task), the committed build's self-test (`self_test`), or what the
    platform does by itself on that task: it looks into what failed in a self-test (`diagnosis`) or writes test questions from the
    client's words (`test_questions`). The kind comes from the engine's own claim (`improvement_task.active_work`), never from a text."""
    kind: Literal['improvement', 'self_test', 'diagnosis', 'test_questions']
    started_at: datetime | None = None


class ImprovementState(Frozen):
    """What the Improve control shows: what each trigger would do now, with the plain reason."""
    improve: TriggerDecision
    new_set_version: TriggerDecision
    weekly: TriggerDecision
    weekly_scheduled: bool
    baseline_evaluation_id: Name | None
    candidates: tuple[CandidateRef, ...] = Field(default=(), max_length=64)
    running: RunningWork | None = None    # read from the stored runs and evaluation jobs, never from what a client did


class RoundStarted(Frozen):
    task: Name
    candidate_id: Digest
    run_id: Name | None


class CriticRefusal(Frozen):
    """The critic was not run, in words the designer can act on (a task that is not this agent's, a missing judge...)."""
    refused: Text


class StepRefusal(Frozen):
    """P20: the loop's step could not be read (no finished baseline, a task that is not this agent's...): a bare named
    reason for the brain's tool, never a failed run."""
    refused: Text


# P20 (live s-gate8-faq): the host's own refusals of the improvement tools. A read tool that raised one ended the whole run
# `failed`, and a write ended `uncertain`; each is a bare named reason the brain's tool answers as a no-effect failure.
# GovernanceBypass is not among them: it is a stop.
REFUSALS = (GuardViolation, NotFound, ValueError, StartRefused)   # StartRefused = the start gate (out of credits), a sentence, never a failed run


def refusal_text(error) -> str:
    """The named reason of a host refusal: its own sentence, or its class when it has none."""
    text = ' '.join(str(error).split())[:1000]   # P58: the brain acts on the reason, so it is read whole
    return text if text else type(error).__name__


MAX_CANDIDATES = 64   # = ImprovementState.candidates' max_length


def newest_candidates(found, limit=MAX_CANDIDATES):
    """The `found` candidates (oldest first) capped at `limit`, keeping the newest.

    DECISION-NEEDED: the wire (ImprovementState) has no field to say "N older candidates are not shown"; the host logs the
    count. Adding `candidates_omitted` changes the generated Studio types (scripts/gen_wire_types.py) and needs a line in the
    Improve control, which is a UI change."""
    found = tuple(found)
    if len(found) > limit:
        logging.getLogger(__name__).warning("improvement candidates: showing the newest %d of %d", limit, len(found))
    return found[-limit:]


class WeeklyResult(Frozen):
    evaluation_id: Name
    alerted: bool
    alert: WeeklyAlert | None
    refused: Text | None = None      # why nothing was recorded (the client's weekly schedule is not stored and active)


def _shown_alert(result: WeeklyResult) -> WeeklyResult:
    """The result with each new failure's name as `quality_evaluation.shown_case_name` shows it to a model."""
    if result.alert is None:
        return result
    from agentogami.hosts.quality_evaluation import shown_case_name
    failures = tuple(item.model_copy(update={'name': shown_case_name({'id': item.id, 'name': item.name})})
                     for item in result.alert.new_failures)
    return result.model_copy(update={'alert': result.alert.model_copy(update={'new_failures': failures})})


class ImprovementHost:
    def __init__(self, kernel, products: ProductServices, authority):
        self.kernel, self.products, self.authority = kernel, products, authority
        self.evaluation = quality_evaluation(kernel, products, authority)
        self.improvement = QualityImprovement(self.evaluation, units=kernel.host.units)
        self.version = QualityVersion(self.improvement, self.evaluation)
        self.reader = QualityCriticReader(kernel, products=products)

    # facts -------------------------------------------------------------------------------------------------------
    async def weekly_scheduled(self, actor, workspace_id) -> bool:
        """Whether the owner's weekly check is switched on: the newest `quality_weekly_approval` of the workspace ledger,
        which only the Quality tab's route writes for the signed-in owner (hosts/quality_weekly_start.py). It replaces the 04.80
        schedule row this read before, which the brain deployment (no `trg`) could never create."""
        from agentogami.hosts.quality_weekly_start import approval_of
        store = await self.evaluation._human(actor, workspace_id)
        approval = await asyncio.to_thread(approval_of, store, workspace_id)
        return approval is not None and approval['on'] and approval['by'] == actor.subject_id

    async def facts(self, actor, workspace_id, *, task=None, baseline=None) -> TriggerFacts:
        return await quality_weekly.trigger_facts(self.evaluation, self.improvement, actor, workspace_id,
            improvement_task_id=task, baseline_evaluation_id=baseline,
            weekly_schedule_approved=await self.weekly_scheduled(actor, workspace_id))

    async def running(self, actor, workspace_id, candidates=None) -> RunningWork | None:
        """What of this agent is running now, from stored rows: an improvement round or the platform's own work (a task run that has not
        ended, on the committed build's improvement task or a task holding this workspace's candidates) first, else an open self-test
        of the committed build."""
        from agentogami.hosts.improvement_task import active_work
        from agentogami.hosts.quality_progress import open_evaluations
        tasks = {item.task for item in (await self.candidates(actor, workspace_id) if candidates is None else candidates)}
        if (own := await self.improvement_task(actor, workspace_id)) is not None:
            tasks.add(own)
        async with self.kernel.host.units(scope_of(actor)) as uow:
            work = await active_work(uow, tasks)
            if work is not None:
                return RunningWork(kind=work[0], started_at=work[1])
            build = await asyncio.to_thread(self.evaluation._build_ref, actor, workspace_id)
            if build is None:
                return None
            opened = await open_evaluations(uow.session, client_id=actor.client_id, tenant_id=actor.tenant_id,
                workspace_id=workspace_id, agent_version=build.model_dump(mode='json'))
        return RunningWork(kind='self_test', started_at=opened[0]['started_at']) if opened else None

    async def state(self, actor, workspace_id) -> ImprovementState:
        facts = await self.facts(actor, workspace_id)
        candidates = await self.candidates(actor, workspace_id)
        running = await self.running(actor, workspace_id, candidates)
        if running is not None:    # the Improve decision reads the same stored fact the panel shows
            # the platform's own work holds the improvement task too: no round can start beside it
            facts = facts.model_copy(update={'improvement_running': running.kind != 'self_test',
                                             'self_test_running': running.kind == 'self_test'})
        baseline = None
        if facts.has_committed_build:
            from agentogami.hosts.quality_improvement import latest_evaluation
            build = await asyncio.to_thread(self.evaluation._build_refs, actor, workspace_id)
            scope = self.improvement._scope(actor, workspace_id)
            async with self.kernel.host.units(scope_of(actor)) as uow:
                baseline = await latest_evaluation(uow.session, scope, *build)
        return ImprovementState(improve=decide('improve', facts), new_set_version=decide('new_set_version', facts),
            weekly=decide('weekly', facts), weekly_scheduled=facts.weekly_schedule_approved,
            baseline_evaluation_id=baseline, candidates=candidates, running=running)

    async def candidates(self, actor, workspace_id) -> tuple[CandidateRef, ...]:
        """The candidates of this workspace by the improvement task they were made under, oldest first. At most 64: when there
        are more, the NEWEST 64 are kept (P67: the first 64 dropped exactly the candidates the client is working on)."""
        scope = self.improvement._scope(actor, workspace_id)
        async with self.kernel.host.units(scope_of(actor)) as uow:
            found = []
            for task in sorted({row.request.task for row in await self._workspace_candidates(uow, scope)}):
                found += [CandidateRef(task=task, candidate_id=record.candidate_id)
                          for record in await task_candidates(uow.session, scope, task)]
        return newest_candidates(found)

    @staticmethod
    async def _workspace_candidates(uow, scope):
        from agentogami.capabilities.quality.candidate_rows import _record
        from agentogami.capabilities.quality.store import _scope
        from agentogami.capabilities.quality.tables import candidates
        rows = (await uow.session.execute(select(candidates).where(*_scope(candidates, scope)))).mappings().all()
        return [_record(row) for row in rows]

    async def history(self, actor, workspace_id) -> ImprovementHistory:
        """05.60 / why each change to this built agent was made (read-only, generated from the accepted changes)."""
        store = await self.evaluation._human(actor, workspace_id)
        return await read_history(self.kernel, store, actor, workspace_id)

    async def history_text(self, actor, workspace_id) -> str | None:
        """`history` as the brain reads it. A history that cannot be read never stops the loop's step: it is just not shown."""
        try:
            return brain_text(await self.history(actor, workspace_id))
        except Exception:
            logging.getLogger(__name__).warning('improvement history unavailable', exc_info=True)
            return None

    async def current_purpose(self, actor, workspace_id) -> dict | None:
        """P97a: the draft's instructions as the brain must read them before it changes them: {hash, text}, or None when the
        draft holds none. A text that cannot be read never stops the loop's step: it is just not shown."""
        try:
            store = await self.evaluation._human(actor, workspace_id)
            return await asyncio.to_thread(draft_purpose, store, workspace_id)
        except Exception:
            logging.getLogger(__name__).warning('current instructions unavailable', exc_info=True)
            return None

    async def protected_lines(self, actor, workspace_id, instructions: str) -> tuple[str, ...]:
        """Round-14 review (6): the lines earlier fixes added that `instructions` still hold, for the critic's brief. Lines that
        cannot be read are just not given: the destination's drop-guard still refuses a change that removes one."""
        try:
            store = await self.evaluation._human(actor, workspace_id)
            return await asyncio.to_thread(draft_protected_lines, store, workspace_id, instructions)
        except Exception:
            logging.getLogger(__name__).warning('protected lines unavailable', exc_info=True)
            return ()

    # the loop ----------------------------------------------------------------------------------------------------
    async def step(self, actor, workspace_id, task, baseline) -> Step:
        return await self.improvement.step(actor, workspace_id, task, baseline)

    async def next_step(self, actor, workspace_id, task, baseline):
        """`step` for the brain's tool: a refusal comes back as words (nothing was read past it), never as a failed run."""
        try:
            await self.evaluation._human(actor, workspace_id)
            await self._own_task(actor, workspace_id, task)
            return await self.step(actor, workspace_id, task, baseline)
        except REFUSALS as refusal:
            return StepRefusal(refused=refusal_text(refusal))

    async def improvement_task(self, actor, workspace_id):
        """The id of the committed build's host-made improvement task (hosts/improvement_task), or None."""
        from agentogami.hosts.improvement_task import committed_improvement_task
        return await committed_improvement_task(self.kernel, self.products, actor, workspace_id, authority=self.authority)

    async def _judge(self, actor, workspace_id, evaluation_id):
        """The judge that graded this evaluation (its claim's, else its set's pin), and the agent version it evaluated."""
        scope = QualityScope(client_id=actor.client_id, tenant_id=actor.tenant_id, workspace_id=workspace_id,
                             subject_id=actor.subject_id)
        async with self.kernel.host.units(scope_of(actor)) as uow:
            job = await evaluation_rows.read_job(uow.session, scope, evaluation_id)
            request = job.claim.request
            protected = await _approved_set(uow.session, scope, request.set_version, request.set_sha256,
                                            job.claim.retired_cases)
        from agentogami.capabilities.quality.evaluation import graded_settings
        return graded_settings(protected.manifest.settings, job.claim).judge, request.agent_version

    async def _own_task(self, actor, workspace_id, task):
        """The task must be THIS workspace's improvement task, or nothing is spent on it (F2).

        A task of the owner's is this workspace's when it holds this workspace's candidates, carries this workspace's build-task
        marker, or was created from this workspace's designer session (the improvement task exists before its first candidate).
        Another task of the same owner, or no task, is refused before any run is started."""
        from agentogami.capabilities.quality import build_task_rows
        from agentogami.hosts.task_starter_rows import owned_task
        scope = self.improvement._scope(actor, workspace_id)
        refusal = GuardViolation("That task is not this agent's improvement task.")
        async with self.kernel.host.units(scope_of(actor)) as uow:
            try:
                row = await owned_task(uow, task, actor)
            except NotFound:
                raise refusal from None
        # The host-made tasks of a build. The self-test task holds evaluation claims and is no improvement task; an
        # improvement task is this agent's only while its build is the committed one.
        origin = (row.get('source_message') or {}).get('origin')
        if origin == 'self-test':
            raise GuardViolation(f"task {task} is the self-test task, not this agent's improvement task")
        if origin == 'improvement':
            if task != await self.improvement_task(actor, workspace_id):
                raise GuardViolation(f"task {task} is the improvement task of another build, not this agent's "
                                     "improvement task")
            return
        async with self.kernel.host.units(scope_of(actor)) as uow:
            if await task_candidates(uow.session, scope, task):
                return
            marker = await build_task_rows.read(uow.session, actor.client_id, actor.tenant_id, task)
            if marker is not None and marker.workspace_id == workspace_id:
                return
            source = (row.get('source_message') or {}).get('run_id')
            if source and (await uow.runs.get(source)).session_id == f'brain:{workspace_id}':
                return
        raise refusal

    async def critique(self, actor, workspace_id, task, evaluation_id, *, baseline=None, diagnosis=False):
        """Ask the read-only critic why the cases of one finished evaluation failed; its checked findings.

        Hypotheses already tried and dropped in this task go in as rejected changes, so it does not propose them again. `diagnosis`:
        the platform itself asks, after a self-test (`quality_diagnosis`, a weekly check): its claim says so and it is no round on the page."""
        from agentogami.hosts.quality_critic_run import DIAGNOSIS_TAG
        await self.evaluation._human(actor, workspace_id)
        await self._own_task(actor, workspace_id, task)
        judge, agent_version = await self._judge(actor, workspace_id, evaluation_id)
        rejected = () if baseline is None else (await self.step(actor, workspace_id, task, baseline)).rejected
        snapshot = await self.kernel.composer._snapshot(agent_version)
        design = critic_brief.design_of(snapshot, (), protected=await self.protected_lines(actor, workspace_id, snapshot.instructions))
        runner = QualityCriticRunner(self.kernel, actor=actor, task_id=task, judge=judge, tag=DIAGNOSIS_TAG if diagnosis else '')
        try:
            return await run_critic(self.reader, runner, actor, workspace_id, evaluation_id, design, rejected=rejected)
        finally:
            # The host-made improvement task waits again after its critic run (no place in the active-task cap)
            from agentogami.hosts.improvement_task import rest_improvement_task
            async with self.kernel.host.units(scope_of(actor)) as uow:
                await rest_improvement_task(uow, task)

    async def second_look(self, actor, workspace_id, task, evaluation_id, flagged):
        """One more judge request per flagged case (hosts/quality_second_look), on the deployment's own `critic_judge` model
        role when it names a served model, else the set's pinned judge; the evidence is withheld for THAT model's provider. Its outcomes."""
        from agentogami.hosts.improvement_task import LOOK_CLAIMS, look_room
        from agentogami.hosts.quality_critic_run import LOOK_TAG
        from agentogami.hosts.quality_second_look import second_look_judge, second_looks
        await self.evaluation._human(actor, workspace_id)
        await self._own_task(actor, workspace_id, task)
        # The looks are claims of their own on the task, never a round's: none beyond them, refused before any claim
        async with self.kernel.host.engine.connect() as conn:
            room = await look_room(conn, scope_of(actor), task)
        if room <= 0:
            raise GuardViolation(f"this build's second looks are used ({LOOK_CLAIMS} at most), so the critic's flags stand")
        judge, _ = await self._judge(actor, workspace_id, evaluation_id)
        settings = second_look_judge(self.kernel.client.deploy, self.kernel.client.spec, judge)
        evidence = await self.reader.evidence(actor, workspace_id, evaluation_id, provider=settings.provider)
        runner = QualityCriticRunner(self.kernel, actor=actor, task_id=task, judge=settings, tag=LOOK_TAG)
        try:
            return await second_looks(evidence, tuple(flagged)[:room], runner)
        finally:
            from agentogami.hosts.improvement_task import rest_improvement_task
            async with self.kernel.host.units(scope_of(actor)) as uow:
                await rest_improvement_task(uow, task)

    async def write_cases(self, actor, task, child):
        """The platform's independent case writer's one request (hosts/quality_client_requests): the critic's governed runner
        on the deployment's own judge pin, its claim tagged as the writer's (no round of the loop), and the task rests afterwards."""
        from agentogami.capabilities.quality.models import JudgeSettings
        from agentogami.hosts.improvement_task import rest_improvement_task
        from agentogami.hosts.quality_critic_run import WRITER_TAG, CriticRefused
        from agentogami.hosts.quality_judge import deployment_judge
        judge = deployment_judge(self.kernel.client.deploy, self.kernel.client.spec)
        if judge is None:
            raise CriticRefused('this deployment names no judge model the case writer can use')
        runner = QualityCriticRunner(self.kernel, actor=actor, task_id=task, judge=JudgeSettings(**judge), tag=WRITER_TAG)
        try:
            return await runner(child)
        finally:
            async with self.kernel.host.units(scope_of(actor)) as uow:
                await rest_improvement_task(uow, task)

    async def ask(self, actor, workspace_id, task, evaluation_id, *, baseline=None):
        """`critique` for the brain's tool: a refusal comes back as words (nothing was spent), never as a failed run."""
        try:
            return await self.critique(actor, workspace_id, task, evaluation_id, baseline=baseline)
        except REFUSALS as refusal:
            return CriticRefusal(refused=refusal_text(refusal))

    async def begin_round(self, actor, workspace_id, task, baseline, candidate_id) -> RoundStarted:
        """Mark `task` as the build task of this candidate, then start the round's model run on the task."""
        scope = self.improvement._scope(actor, workspace_id)
        await self.evaluation._human(actor, workspace_id)
        async with self.kernel.host.units(scope_of(actor)) as uow:
            named = [record for record in await task_candidates(uow.session, scope, task)
                     if record.candidate_id == candidate_id]
        if not named:
            raise NotFound('no such candidate of this improvement task')
        # The start gate is asked BEFORE the round's marker and claim are written, so a
        # refusal (an owner at zero credits) leaves no marker and no orphan pending claim. It reaches the global 402 handler (the route
        # catches only GuardViolation and NotFound), not REFUSALS words. A click that REPLAYS a round already admitted (this task has
        # a start row with the round's wake key) is not a new run: it proceeds and is answered with the same run, as the gate's own
        # replay rule would for the run's request key (`task:<id>:<seq>`, which the early ask cannot know).
        gate = getattr(self.kernel.budget, '_start_gate', None)
        if gate is not None:
            try:
                await gate(actor, round_key(candidate_id))
            except StartRefused:
                async with self.kernel.host.units(scope_of(actor)) as uow:
                    admitted = (await uow.session.execute(select(starts.c.run_id).where(
                        *in_scope(starts, uow.scope), starts.c.task_id == task, starts.c.status == 'admitted',
                        starts.c.wake_key == 'input:' + round_key(candidate_id)))).first() is not None
                if not admitted:
                    raise
        starter = self.kernel.runtime.default._task_starts

        async def start(plan: RoundPlan):
            claim = await starter.continue_task(actor, plan.task_id, plan.objective, round_key(candidate_id))
            return await self.kernel.runtime._start_task(claim)
        run_id = await self.improvement.begin_round(actor, workspace_id, task, baseline, ref_of(named[0]), start)
        return RoundStarted(task=task, candidate_id=candidate_id, run_id=run_id)

    # the version card --------------------------------------------------------------------------------------------
    async def review(self, actor, workspace_id, task, baseline, candidate_id) -> VersionReview:
        return await self.version.review(actor, workspace_id, task, baseline, candidate_id)

    async def decide_version(self, actor, workspace_id, task, baseline, candidate_id, *, decision, request_id):
        return await self.version.decide(actor, workspace_id, task, baseline, candidate_id,
                                         decision=decision, request_id=request_id)

    # the weekly check --------------------------------------------------------------------------------------------
    async def weekly(self, actor, workspace_id, task, evaluation_id) -> WeeklyResult:
        """`_weekly`, with every alert name a model reads passed through the filter (second review B): `record_weekly_check`
        returns this result to the brain, and an alert recorded before the deploy may name a withheld check by its question."""
        return _shown_alert(await self._weekly(actor, workspace_id, task, evaluation_id))

    async def _weekly(self, actor, workspace_id, task, evaluation_id) -> WeeklyResult:
        """Record the weekly check of a finished evaluation and, when a failure is new, the alert with the critic's findings.

        Allowed only while the client's weekly schedule is stored and active. The critic runs only when the card has a
        failure that the previous weekly check did not already have; a critic that cannot run still alerts, without findings."""
        try:
            decision = decide('weekly', await self.facts(actor, workspace_id))
            if decision.action != 'run_weekly_check':
                return WeeklyResult(evaluation_id=evaluation_id, alerted=False, alert=None, refused=decision.reason)
            store = await self.evaluation._human(actor, workspace_id)
            done = await asyncio.to_thread(self._recorded, store, workspace_id, evaluation_id)
            if done is not None:    # this evaluation was already checked: the same answer, and no second critic run
                return done
            await self._own_task(actor, workspace_id, task)
            card = await self.evaluation.report_card(actor, workspace_id, evaluation_id)
            prior = await asyncio.to_thread(quality_weekly.previous_failing, store, workspace_id, evaluation_id)
        except REFUSALS as refusal:
            # P20: refused before anything was written: a no-effect failure, never an uncertain write
            return WeeklyResult(evaluation_id=evaluation_id, alerted=False, alert=None, refused=refusal_text(refusal))
        from agentogami.capabilities.quality.triggers import new_failures
        findings = None
        if new_failures(card, prior):
            try:
                findings = await self.critique(actor, workspace_id, task, evaluation_id, diagnosis=True)
            except (GuardViolation, ValueError):
                findings = None
        alert = await quality_weekly.weekly_alert(self.evaluation, actor, workspace_id, evaluation_id, findings)
        return WeeklyResult(evaluation_id=evaluation_id, alerted=alert is not None, alert=alert)

    @staticmethod
    def _recorded(store, workspace_id, evaluation_id):
        """The stored result of an evaluation's weekly check, or None when it was never recorded."""
        with store.writer(workspace_id):
            checked = [check for check in quality_weekly._events(store, workspace_id, quality_weekly.CHECK_EVENT, WeeklyCheck)
                       if check.evaluation_id == evaluation_id]
        if not checked:
            return None
        alert = next((item for item in quality_weekly.alerts_of(store, workspace_id)
                      if item.evaluation_id == evaluation_id), None)
        return WeeklyResult(evaluation_id=evaluation_id, alerted=alert is not None, alert=alert)

    async def alerts(self, actor, workspace_id) -> tuple[WeeklyAlert, ...]:
        store = await self.evaluation._human(actor, workspace_id)
        return await asyncio.to_thread(quality_weekly.alerts_of, store, workspace_id)


# routes: what needs a person -------------------------------------------------------------------------------------
class VersionDecision(ProductBody):
    decision: Literal['confirm', 'reject']
    request_id: Annotated[str, Field(min_length=1, max_length=128)]
    baseline: Annotated[str, Field(min_length=1, max_length=128)]


class RoundBody(ProductBody):
    baseline: Annotated[str, Field(min_length=1, max_length=128)]


def improvement_router(host_of, products: ProductServices, authenticator: Authenticator) -> APIRouter:
    """The owner-only routes. `host_of` is a late lookup of the ImprovementHost (the kernel exists after the host opened)."""
    from agentogami.hosts.api import bearer
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix='/api/workspaces/{ws_id}/improvement', tags=['improvement'])

    async def human(ws_id: str, principal: actor) -> Principal:
        await asyncio.to_thread(products.owned, principal, ws_id)
        current = await authenticator.current(principal.client_id, principal.tenant_id, principal.subject_id)
        if (principal.kind is not PrincipalKind.USER or "workspace.build" not in principal.scopes
                or current is None or current.principal.kind is not PrincipalKind.USER
                or principal_binding(current.principal) != principal_binding(principal)
                or "workspace.build" not in current.principal.scopes):
            raise HTTPException(403, "Improving an agent requires current human build authority.")
        return principal
    person = Annotated[Principal, Depends(human)]

    async def body(request: Request, _principal: person) -> VersionDecision:
        return await read_body(request, VersionDecision)

    async def round_body(request: Request, _principal: person) -> RoundBody:
        return await read_body(request, RoundBody)

    def refused(error):
        raise HTTPException(409 if isinstance(error, GuardViolation) else 404, 'This cannot be done now.') from error

    @router.get('', response_model=ImprovementState)
    async def state(ws_id: str, principal: person) -> ImprovementState:
        try:
            return await host_of().state(principal, ws_id)
        except (GuardViolation, NotFound) as error:
            refused(error)

    @router.get('/history', response_model=ImprovementHistory)
    async def history(ws_id: str, principal: person) -> ImprovementHistory:
        try:
            return await host_of().history(principal, ws_id)
        except (GuardViolation, NotFound) as error:
            refused(error)

    @router.get('/alerts', response_model=tuple[WeeklyAlert, ...])
    async def alerts(ws_id: str, principal: person):
        try:
            return await host_of().alerts(principal, ws_id)
        except (GuardViolation, NotFound) as error:
            refused(error)

    @router.get('/{task}/versions/{candidate_id}', response_model=VersionReview)
    async def review(ws_id: str, task: str, candidate_id: str, baseline: str, principal: person):
        try:
            return await host_of().review(principal, ws_id, task, baseline, candidate_id)
        except (GuardViolation, NotFound) as error:
            refused(error)

    @router.post('/{task}/versions/{candidate_id}/round', response_model=RoundStarted)
    async def start_round(ws_id: str, task: str, candidate_id: str, principal: person,
                          chosen: Annotated[RoundBody, Depends(round_body)]):
        """The client's click: try this candidate. Spends the task's allowance, so it is never a model's act."""
        try:
            return await host_of().begin_round(principal, ws_id, task, chosen.baseline, candidate_id)
        except (GuardViolation, NotFound) as error:
            # a start refused while this agent's work is recorded as running is named so, the sentence the panel shows from the
            # same fact (`ImprovementState.running`), not the generic refusal; an unreadable fact leaves the generic refusal
            try:
                running = await host_of().running(principal, ws_id) if isinstance(error, GuardViolation) else None
            except (GuardViolation, NotFound):
                running = None
            if running is not None:
                raise HTTPException(409, {'code': 'already_running', 'message': 'This agent is already being worked on.'}) from error
            refused(error)

    @router.post('/{task}/versions/{candidate_id}', response_model=VersionReview)
    async def decide_version(ws_id: str, task: str, candidate_id: str, principal: person,
                             chosen: Annotated[VersionDecision, Depends(body)]):
        try:
            return await host_of().decide_version(principal, ws_id, task, chosen.baseline, candidate_id,
                                                  decision=chosen.decision, request_id=chosen.request_id)
        except (GuardViolation, NotFound) as error:
            refused(error)
    return router
