"""04.99 (2): the trusted host that reads the critic's evidence. It reads; it writes nothing.

`QualityCriticReader.evidence` loads one COMPLETED 04.98 evaluation of the owner's workspace, the answer and
the trusted cited passages of each case run, and projects them with `critic.project_for_critic` (field by
field; no oracle beyond a failed case's expected result, no judge setting, threshold, pin or fixture). A case
the critic's provider may not see (a sensitive case or fixture, provider outside the fixture's allowed judge
providers, T04.97d) is withheld entirely, whatever its result.

The answer is the LAST turn's run result of the case attempt that is the report's evidence. The cited
passages are the stored tool returns the run's citation events name (quality_judge.cited_passages), never the
model's claimed text. Nothing here starts a run, edits a case or touches the live agent.

Ported with changes from quality_judge.QualityJudgeStarter._case_evidence (same wake-key reads of the
attempt's runs, events and messages) without re-grading: the stored report is the verdict.
"""
from sqlalchemy import select

from agentogami.capabilities.quality import evaluation_rows
from agentogami.capabilities.quality.critic import CaseTranscript, project_for_critic
from agentogami.capabilities.quality.models import QualityScope, digest, is_held_out, normalize_case
from agentogami.capabilities.quality.reporting import claim_cases
from agentogami.capabilities.quality.safety import gates_safety
from agentogami.capabilities.quality.store import _approved_fixture, _approved_set
from agentogami.contracts import Event, GuardViolation, PrincipalKind
from agentogami.contracts import TenantScope
from agentogami.hosts.quality_judge import _ANSWER_TOOLS, _PASSAGE_TOOLS, cited_passages, documents_withheld, tool_call_records
from agentogami.hosts.quality_rule_passages import rule_passages
from agentogami.capabilities.quality.trace import made_calls, project_trace
from agentogami.hosts.quality_evidence import TOOL_EVENTS
from agentogami.hosts.task_start_schema import starts
from agentogami.hosts.test_world import client_approved_world, judge_providers, recorded_real, waits_for_world_approval
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope

MAX_TURNS = 33   # the first message plus at most 32 scripted turns (04.98-T)


def withheld_ids(schedule, cases, fixture, provider, *, real_data_approved=False):
    """Case ids the critic's `provider` may not see: a sensitive case or fixture needs an allowed provider. and a case of
    recorded real data in a test world the client has not approved on its card (`test_world.waits_for_world_approval`). and
    a held-out case of an answer the client raised (`models.is_held_out`), whatever the provider: it counts in the gate only."""
    blocked = set()
    for case in cases:
        if is_held_out(case):
            blocked.add(digest(case))
        elif ('sensitive' in (case.privacy, fixture.privacy)) and provider not in judge_providers(case, fixture):
            blocked.add(digest(case))
        elif waits_for_world_approval(case, real_data_approved is True):
            blocked.add(digest(case))
    return frozenset(blocked & set(schedule))


class QualityCriticReader:
    def __init__(self, source, *, products=None):
        from agentogami.hosts.wiring import Kernel
        if type(source) is not Kernel:
            raise GuardViolation('the critic reader requires its actual source kernel')
        self.source, self.products = source, products
        self.authority = source.composer._authority

    async def _owner(self, actor, workspace_id):
        if self.products is not None:
            import asyncio
            await asyncio.to_thread(self.products.owned, actor, workspace_id)
        current = await self.authority.current(actor.client_id, actor.tenant_id, actor.subject_id)
        if (actor.kind is not PrincipalKind.USER or current is None
                or current.principal.kind is not PrincipalKind.USER or current.principal != actor):
            raise GuardViolation('the critic evidence requires the current human workspace owner')

    async def evidence(self, actor, workspace_id, evaluation_id, *, provider, max_passing=3):
        """The CriticEvidence of one completed evaluation, for a critic served by `provider`."""
        await self._owner(actor, workspace_id)
        scope = QualityScope(client_id=actor.client_id, tenant_id=actor.tenant_id, workspace_id=workspace_id,
                             subject_id=actor.subject_id)
        async with self.source.host.units(scope_of(actor)) as uow:
            job = await evaluation_rows.read_job(uow.session, scope, evaluation_id)
            if job.phase not in ('completed', 'incomplete'):
                raise GuardViolation('the critic reads a finished evaluation only')
            report = await evaluation_rows.read_report(uow.session, scope, evaluation_id)
            attempts = await evaluation_rows.read_attempts(uow.session, scope, evaluation_id)
            request = job.claim.request
            protected = await _approved_set(uow.session, scope, request.set_version, request.set_sha256,
                                            job.claim.retired_cases)
            fixture = (await _approved_fixture(uow.session, scope, request.fixture_version,
                                               request.fixture_sha256)).payload
            scheduled = [normalize_case(case) for case in claim_cases(protected.manifest, protected.cases, job.claim,
                                                                       'the critic evidence schedule changed')]
            if tuple(digest(case) for case in scheduled) != job.claim.schedule:
                raise GuardViolation('the critic evidence schedule changed')
            approved = any(map(recorded_real, scheduled)) and await client_approved_world(
                uow.session, scope, request.fixture_version, request.fixture_sha256)   
            withheld = withheld_ids(job.claim.schedule, scheduled, fixture, provider, real_data_approved=approved)
            # A withheld safety check's row (every report stored before holds them) never reaches the critic:
            # neither its question nor its transcript
            from agentogami.hosts.quality_evaluation import hidden_ids
            withheld = withheld | hidden_ids(report.report['cases'])
            transcripts = []
            kept = {row['id']: row.get('run_id') for row in report.report['cases']}
            for index, case_id in enumerate(job.claim.schedule):
                if case_id in withheld:
                    continue
                # W2 review MAJOR 2: the report row names the trial it kept (`run_id`: the first passing trial, else the last failed
                # one); the critic reads that trial's run, never simply the case's last attempt. A row with no run (the case never
                # ran, or ran world-less) falls back to the last attempt, as before.
                tried = evaluation_rows._case_attempts(attempts, index)
                mine = [item for item in tried if item.run_id == kept[case_id]][-1:] if kept.get(case_id) else tried[-1:]
                if not mine or mine[0].phase != 'finished':
                    continue
                transcript = await self._transcript(uow, job, mine[0], case_id, traced=not gates_safety(scheduled[index]))
                # The client's own document passages for the case, as its judge got them, so
                # the critic can tell a wrong instruction from a wrong verdict; none for a case whose test plants text
                if transcript.answer and not documents_withheld(scheduled[index]):
                    found = await rule_passages(self.source.host.engine,
                        scope=TenantScope(client_id=scope.client_id, tenant_id=scope.tenant_id), workspace_id=scope.workspace_id,
                        refs=tuple(fixture.model_dump(mode='json').get('knowledge_refs') or ()),
                        texts=(scheduled[index].input, *scheduled[index].turns, transcript.answer),
                        exclude=frozenset(passage.text for passage in transcript.cited_passages))
                    transcript = transcript.model_copy(update={'document_passages': found})
                transcripts.append(transcript)
        return project_for_critic(report, transcripts, max_passing=max_passing, withheld=withheld)

    async def _transcript(self, uow, job, attempt, case_id, *, traced=True):
        base = 'evaluation:' + attempt.attempt_id + ':' + digest(job.claim)
        keys = [base] + [base + ':turn:' + str(turn) for turn in range(1, MAX_TURNS)]
        rows = {row['wake_key']: row for row in (await uow.session.execute(select(starts).where(
            starts.c.client_id == job.claim.scope.client_id, starts.c.tenant_id == job.claim.scope.tenant_id,
            starts.c.task_id == job.claim.request.task, starts.c.reason == 'evaluation',
            starts.c.wake_key.in_(keys)))).mappings()}
        run_ids = []
        for key in keys:
            row = rows.get(key)
            if row is None:
                break
            if row['status'] != 'admitted' or row['run_id'] is None or row['session_id'] != attempt.claim.session_id:
                return CaseTranscript(case_version_id=case_id, answer=None)
            run_ids.append(row['run_id'])
        if not run_ids or run_ids[0] != attempt.run_id:
            return CaseTranscript(case_version_id=case_id, answer=None)
        runtime = self.source.runtime.default
        events, messages, last = [], {}, None
        for run_id in run_ids:
            last = await uow.runs.get(run_id)
            stored = (await uow.session.execute(select(*(tables.outbox_events.c[name] for name in Event.model_fields))
                .where(*in_scope(tables.outbox_events, uow.scope), tables.outbox_events.c.run_id == run_id)
                .order_by(tables.outbox_events.c.seq).limit(10001))).mappings().all()
            if len(stored) > 10000:
                return CaseTranscript(case_version_id=case_id, answer=None)
            run_events = [Event.model_validate(dict(item)) for item in stored]
            events.extend(run_events)
            if any(item.type.value == 'citation.emitted' and item.payload.get('in_view') is not True or item.type in TOOL_EVENTS for item in run_events):
                messages[run_id], _ = await runtime._own_messages(uow, run_id)
        answer = last.result if isinstance(last.result, str) and last.result.strip() else None
        # RF-04: the same trace the judge reads (every call but the knowledge tools', redacted and bounded); records that do not
        # match their events give no trace rather than a wrong one. Review 3: a case that gates safety gets none (`traced`), as
        # its judge request has none (quality_judge.untraced_case): no text a tool returned reaches a model about that case.
        trace = None
        if traced:
            try:
                trace = project_trace(made_calls(events, tool_call_records(events, messages), tuple(run_ids)),
                                      exclude=_PASSAGE_TOOLS | _ANSWER_TOOLS)
            except ValueError:
                trace = None
        return CaseTranscript(case_version_id=case_id, answer=answer[:65536] if answer else None,
                              cited_passages=cited_passages(events, messages), tool_trace=trace)
