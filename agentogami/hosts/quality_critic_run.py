"""04.99 (2), the critic's production ChildRunner, a governed trusted-host run body (the pattern).

One critic run is an ordinary task claim on the improvement task (TaskStarter.continue_task: the task's own
allowance, run count, owner and deadline fences, and the task's cancel), whose request key starts with
`critic:`. The run is driven by this host, not by the agent loop: `Runtime.run_body` executes exactly one
tools-off, judge-role gateway request under the run's lease (04.91: budget rows fenced on the run, its
generation and segment; the judge stamp) and ends the run COMPLETED with a non-oracle marker. The findings text
lives only in this process and reaches the loop through `critique()`, which parses and checks it; nothing is
stored from the critic's reply.

Ownership: the run is invisible to every other worker, scanner and recovery of the runtime
(quality_starter.EvaluationOwnership excludes `critic:` claims); only the context variable this host sets around
its own Worker selects the one run. An abandoned critic run (the process died) is therefore never resumed as a
brain run; the next critic attempt of the task cancels it first (`_abandoned`). No wiring is needed.

The critic holds no tools: its tools are `critic_tools()` of nothing, vacuously read-only, and the brief carries
the read-only evidence. The model is the evaluator's pinned JudgeSettings, the same provider that
`QualityCriticReader.evidence(provider=...)` withheld sensitive cases for.

Ported with changes from hermes-agent@0a374d16 hermes_cli/goals.py:judge_goal (a separate request, unusable output
is no result) via quality_judge.QualityJudgeStarter._judge / execute: same claim-before-launch, Worker lease
keeping and stamp check, without an evaluation journal slot.
"""
import asyncio
import hashlib
import logging
from contextlib import suppress
from uuid import uuid4

from pydantic_ai import RunContext
from pydantic_ai.messages import ModelRequest, TextPart, ThinkingPart, UserPromptPart
from pydantic_ai.models import ModelRequestContext, ModelRequestParameters
from pydantic_ai.usage import RunUsage
from sqlalchemy import select

from agentogami.contracts import (GovernanceBypass, GuardViolation, KernelStop, PrincipalKind, RunStatus,
                                StateUnavailable)
from agentogami.capabilities.quality.critic_brief import CriticChild
from agentogami.kernel.budget.hooks import StartRefused
from agentogami.hosts.quality_judge import expected_stamp, judge_configuration_sha256
from agentogami.hosts.quality_starter import CRITIC_RUN, CRITIC_WAKE_PREFIX, _cancelling
from agentogami.hosts.task_accounting import TERMINAL
from agentogami.hosts.task_starter import CRITIC_HOST
from agentogami.hosts.task_start_schema import starts
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state.repositories import in_scope

CRITIC_INPUT = 'Improvement critic run.'


class CriticRefused(GuardViolation):
    """The critic cannot run (no judge configured, configuration changed, no authority). Nothing was spent."""


class CriticBusy(CriticRefused):
    """review 1 (2): a refusal that passes (a self-test holds the shared cap, another run of the task is still held or
    could not be ended yet, the run outlived its allowance): nothing was spent, and the same call may succeed later."""


class CriticNoReply(CriticRefused):
    """The critic's run ended without a usable reply. `error` is the provider's error as the gateway raised it (a `Transient`, a
    `Fatal`, the SDK's `ContentFilterError`, ...), or None when a reply came; `finish_reason` is that reply's (`content_filter`: the
    provider refused the content). The case writer tells a failure that passes from a final one by these; the critic's own
    callers read it as the `CriticRefused` it always was."""

    def __init__(self, message, *, error=None, finish_reason=None):
        super().__init__(message)
        self.error, self.finish_reason = error, finish_reason


# The case writer's claims on the improvement task carry this tag after the critic prefix (`critic:writer:<sha>:<id>`), so
# the critic's own recovery and the rounds the brain and Studio read leave them out (hosts/improvement_task.improvement_fact)
WRITER_TAG = 'writer:'
# A second look's claims carry this tag the same way: claims of their own on top of the loop's rounds
LOOK_TAG = 'look:'
# The platform's own critic after a self-test (hosts/quality_diagnosis): a claim like any critic's, tagged only so that the page does not
# call it an improvement round (hosts/improvement_task.active_work)
DIAGNOSIS_TAG = 'diagnosis:'


class QualityCriticRunner:
    """A `ChildRunner`: `await runner(child)` runs the critic once and returns its reply text."""

    def __init__(self, source, *, actor, task_id, judge, tag=''):
        from agentogami.hosts.wiring import Kernel
        if type(source) is not Kernel or source.runtime.default._task_starts is None:
            raise GuardViolation('the critic runner requires its actual source kernel with tasks')
        if judge is None:
            raise CriticRefused('the critic needs the pinned set judge settings')
        self.source, self.actor, self.task_id, self.judge = source, actor, task_id, judge
        if tag not in ('', WRITER_TAG, LOOK_TAG, DIAGNOSIS_TAG):
            raise GuardViolation('the critic runner takes no other tag')
        self.tag = tag
        self.authority = source.composer._authority
        self.no_reply = self.finish_reason = None   # why `_ask` ended without a reply (CriticNoReply's error and finish_reason)

    async def _self_test_first(self):
        """RF-21 (review round 3): while the build's approval bound the autopilot window, the critic and the self-test share the ONE
        cap on the build card, so the critic waits for an admitted or running self-test of the build. Refused here, by name and
        BEFORE any claim is written (nothing spent, nothing left pending); `autopilot.improvement_shared_spend` stays the admission's
        own backstop."""
        from agentogami.hosts.autopilot import self_test_holds_cap
        async with self.source.host.units(scope_of(self.actor)) as uow:
            if await self_test_holds_cap(uow, self.task_id):
                raise CriticBusy('wait until the running self-test of this build finishes: the critic and the self-test share '
                                 'the testing budget on the build card')

    async def _model(self):
        if judge_configuration_sha256(self.source.client.deploy, self.judge.provider, self.judge.model) != (
                self.judge.configuration_sha256):
            raise CriticRefused('the critic judge configuration is not the pinned one')
        return await self.source.composer.evaluation_judge(self.judge.provider, self.judge.model)

    async def _owner(self):
        current = await self.authority.current(self.actor.client_id, self.actor.tenant_id, self.actor.subject_id)
        if (self.actor.kind is not PrincipalKind.USER or current is None
                or current.principal.kind is not PrincipalKind.USER or current.principal != self.actor):
            raise CriticRefused('the critic requires the current human owner')

    async def _abandoned(self):
        """End every earlier critic run of this task that no live driver owns, through the governed path the
        judge uses (quality_starter.reconcile; Hermes cron/executions.py:terminalize_dead_owner): a run still
        held by a live lease is waited for (nothing written), one whose lease ran out is recovered and then
        cancelled, one never leased is cancelled. Each step runs under that run's own `critic:` key, because
        every other worker, scanner and recovery excludes these runs (EvaluationOwnership). A run that is
        still not terminal afterwards defers the new attempt: it is never started beside a dangling one.
        """
        own = self.tag if self.tag in (WRITER_TAG, LOOK_TAG) else ''   # the critic's runs, whoever asked for them
        async with self.source.host.units(scope_of(self.actor)) as uow:
            rows =(await uow.session.execute(select(starts.c.run_id, starts.c.wake_key).where(
                *in_scope(starts, uow.scope), starts.c.task_id == self.task_id, starts.c.reason == 'input',
                starts.c.wake_key.like(CRITIC_WAKE_PREFIX + own + '%'), starts.c.run_id.is_not(None)))).all()
            if not own:   # The critic's own runs only; the case writer's (and the second looks') are their own
                rows = [row for row in rows if not row.wake_key.startswith((CRITIC_WAKE_PREFIX + WRITER_TAG,
                                                                            CRITIC_WAKE_PREFIX + LOOK_TAG))]
            open_ = [(row.run_id, row.wake_key) for row in rows
                     if (await uow.runs.get(row.run_id)).status.value not in TERMINAL]
        for run_id, wake in open_:
            await self._end(run_id, wake)

    async def _end(self, run_id, wake):
        """End one critic run that no live worker holds (recover a run whose lease ran out, then cancel it), under its own key."""
        runtime = self.source.runtime
        token = CRITIC_RUN.set(wake)
        try:
            run = await self._run(run_id)
            if run.status is RunStatus.RUNNING:
                if run.lease_expires_at is not None and run.lease_expires_at > self.source.clock() - runtime.scan_grace:
                    raise CriticBusy('an earlier critic run is still held by a live worker')
                await runtime.recover(run_id)
                run = await self._run(run_id)
            if run.status.value not in TERMINAL:
                await runtime.cancel(run_id, self.actor)
                run = await self._run(run_id)
            if run.status.value not in TERMINAL or run.active_since is not None:
                raise CriticBusy('an earlier critic run could not be ended yet')
        finally:
            CRITIC_RUN.reset(token)

    async def _end_own(self, run_id, wake):
        """Live Stack 2 (2026-11-27): after this runner's worker stopped, its run is ended at once when it did not end by itself
        (the run outlived the allowance, its caller's own bound cancelled this call, or the run's task failed). The worker's stop
        only gives the lease back, and no worker ever claims a critic run, so it would sit `interrupted` until its deadline, and
        the build's shared window (`autopilot.window_left`) refuses every test of the build while a run of its tasks is not
        terminal. Best effort: what cannot be ended now is ended by the next critic of the task (`_abandoned`) or the deadline."""
        try:
            await self._end(run_id, wake)
        except Exception as error:   # noqa: BLE001 - never hides the call's own outcome; the backstops above remain
            logging.getLogger(__name__).warning('critic run %s was not ended now (%s)', run_id, type(error).__name__)

    async def _run(self, run_id):
        async with self.source.host.units(scope_of(self.actor)) as uow:
            return await uow.runs.get(run_id)

    async def __call__(self, child):
        from agentogami.hosts.worker import Worker
        if type(child) is not CriticChild or child.tools:
            raise GuardViolation('the critic body runs only a tool-less read-only child')
        await self._self_test_first()
        await self._owner()
        model = await self._model()
        await self._abandoned()
        key = CRITIC_WAKE_PREFIX[len('input:'):] + self.tag + child.brief.evidence_sha256[:16] + ':' + uuid4().hex[:12]
        wake = 'input:' + key
        # The start gate is asked BEFORE the claim is written: an owner at zero credits gets the
        # critic's own refusal (words, nothing spent) and no orphan pending claim for a scanner to start after a top-up.
        gate = getattr(self.source.budget, '_start_gate', None)
        if gate is not None:
            try:
                await gate(self.actor, key)
            except StartRefused as refused:
                raise CriticRefused(refused.message) from None
        starter = self.source.runtime.default._task_starts
        claim = await starter.continue_task(self.actor, self.task_id, CRITIC_INPUT, key, critic_host=CRITIC_HOST)
        run_id = await self.source.runtime._start_task(claim)
        texts, failure, done = [], [], asyncio.Event()
        runner = self

        async def body(deps):
            text = await runner._ask(deps, child, model)
            texts.append(text)
            return 'critic ' + hashlib.sha256((text or '').encode('utf-8')).hexdigest()

        class CriticExecution:
            def __getattr__(self, name):
                return getattr(runner.source.runtime, name)

            async def execute(self, lease):
                token = CRITIC_RUN.set(wake)   # this run task starts in an empty Context
                try:
                    if lease.run_id != run_id:
                        raise GuardViolation('the critic lease is not its run')
                    await runner.source.runtime.run_body(lease, body)
                except BaseException as exc:
                    failure.append(exc)
                    if isinstance(exc, Exception):
                        with suppress(Exception):
                            await runner.source.runtime.release(lease)
                    raise
                finally:
                    CRITIC_RUN.reset(token)
                    done.set()

        token = CRITIC_RUN.set(wake)
        try:
            worker = Worker(CriticExecution(), claim_limit=1)
            worker.start()
        finally:
            CRITIC_RUN.reset(token)
        stalled = False
        try:
            await asyncio.wait_for(done.wait(), timeout=float(await self._allowance()))
        except asyncio.TimeoutError:
            stalled = True
        finally:
            await worker.stop()
            await self._end_own(run_id, wake)
        if failure and not (stalled and isinstance(failure[0], asyncio.CancelledError) and not _cancelling()):
            raise failure[0]
        if stalled:
            raise CriticBusy('the critic run outlived its allowance')
        async with self.source.host.units(scope_of(self.actor)) as uow:
            status = (await uow.runs.get(run_id)).status
        if status is not RunStatus.COMPLETED or len(texts) != 1 or texts[0] is None:
            raise CriticNoReply('the critic run ended ' + status.value + ' without a reply', error=self.no_reply,
                                finish_reason=self.finish_reason)
        return texts[0]

    async def _allowance(self):
        from agentogami.hosts.task_schema import tasks
        async with self.source.host.units(scope_of(self.actor)) as uow:
            task = (await uow.session.execute(select(tasks.c.scope_snapshot).where(
                *in_scope(tasks, uow.scope), tasks.c.task_id == self.task_id))).scalar_one()
        return task['limits']['active_time_s']

    async def _ask(self, deps, child, model):
        """The one judge-role, tools-off request under the run's lease: the reply text, or None."""
        from agentogami.kernel.dispatch.ledger import TokenLedger
        from agentogami.kernel.gateway import GovernedModel, ModelGuard
        from agentogami.kernel.gateway.judge import judge_request
        if not isinstance(model, GovernedModel) or model.role != 'judge':
            raise GovernanceBypass('the critic requires the governed judge role')

        async def preflight():
            await self._owner()
            async with self.source.host.units(scope_of(self.actor)) as uow:
                run = await uow.runs.get(deps.identity.run_id)
                if run.cancel_requested or run.principal != self.actor:
                    raise GuardViolation('the critic run was cancelled or changed owner')

        async def send(prepared):
            return await model.request(prepared.messages, prepared.model_settings, prepared.model_request_parameters)

        context = RunContext(deps=deps, model=model, usage=RunUsage(), run_id=deps.identity.run_id)
        guard = ModelGuard(TokenLedger(), model=model)
        prepared = ModelRequestContext(model=model, messages=[ModelRequest(
            parts=[UserPromptPart(child.brief.payload)], instructions=child.brief.instructions)],
            model_settings=None, model_request_parameters=ModelRequestParameters())
        with judge_request(model, deps, preflight) as binding:
            try:
                response = await guard.wrap_model_request(context, request_context=prepared, handler=send)
            except (GovernanceBypass, GuardViolation, KernelStop, StateUnavailable):
                raise
            except Exception as error:   # the provider's typed error, kept for the caller (CriticNoReply.error)
                self.no_reply = error
                return None
            stamp = expected_stamp(binding.attempt_id, deps.identity)
            if not binding.attempt_id or (response.metadata or {}).get('agentogami_judge_attempt') != stamp:
                raise GovernanceBypass('critic response lacks its exact successful gateway attempt')
        self.finish_reason = response.finish_reason
        if response.finish_reason != 'stop' or any(
                not isinstance(part, (TextPart, ThinkingPart)) for part in response.parts):
            return None
        return ''.join(part.content for part in response.parts if isinstance(part, TextPart))


async def run_critic(reader, runner, actor, workspace_id, evaluation_id, design, *, rejected=()):
    """The whole critic path with one provider: the evidence is withheld for the runner's PINNED judge provider
    (the one that will actually read it), never a caller-chosen name."""
    from agentogami.capabilities.quality.critic_brief import critique
    evidence = await reader.evidence(actor, workspace_id, evaluation_id, provider=runner.judge.provider)
    return await critique(runner, evidence, design, (), rejected=rejected)
