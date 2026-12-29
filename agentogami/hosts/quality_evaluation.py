"""04.98 native admission; no target runtime, scheduler or model handle is retained.

Port existing quality publication's consumed human-approval checks and PR's
read-only recovered observation. Dispatch's per-invocation namespace lifetime
and runtime generation fence exclude a late original without banning a resend.

04.98-R (bottom of file): the report card, the read side of the stored report. A named risk
is an ordinary `user_confirmed` record in the workspace ledger (WorkspaceStore stays the only
producer; the proof is read like hosts/purpose_confirmation._proof), never a new store.
"""
import asyncio
import logging
from uuid import uuid4
from dataclasses import dataclass

from sqlalchemy import select
from starlette.exceptions import HTTPException

from agentogami.capabilities.quality.service import QualityRefused
from agentogami.contracts import (AgentSpec, Allow, Ask, ApprovalStatus, EffectClass, GuardViolation,
    LookupAbsent, LookupFound, OperationStatus, PolicySpec, PreparedAction, PrincipalKind, RunFence,
    RunStatus, ToolOutcome)
from agentogami.capabilities.quality.evaluation import EvaluationClaim, EvaluationRequest
from agentogami.capabilities.quality.generation import spec_tiles
from agentogami.capabilities.quality.models import QualityScope, canonical, digest
from agentogami.capabilities.quality.workspace_arg import bound_args
from agentogami.capabilities.quality.reporting import WAIVABLE, NamedRisk, _scheduled, rollup
from agentogami.capabilities.quality import evaluation_rows
from agentogami.hosts.quality_authority import may_evaluate
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.dispatch.frontier import check_frontier
from agentogami.kernel.dispatch.namespaces import namespace_context
from agentogami.kernel.dispatch.replay import stored_action
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.consume import current_requester
from agentogami.kernel.policy.evaluation import _evaluate
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.runtime.workspace_reads import verified_workspace
from agentogami.kernel.state.repositories import ApprovalRepository, OperationRepository, in_scope
from agentogami.hosts.committed_build import deployments_of,read_committed_build
from agentogami.hosts import quality_route
from agentogami.hosts.product import principal_binding
from agentogami.hosts.task_execution import TaskExecutionAuthority
from agentogami.hosts.test_world import client_approved_world, never_judged, waits_for_world_approval

RISK_SUBJECT='eval-risk'
WAIVABLE_GATES=WAIVABLE   # reporting's one list (with grounding); safety and completeness are never waivable
EVALUATION_TOOLS=frozenset({'eval_run','run_agent_test'})


class _InvocationFence(GuardViolation):
    """The admission's own invocation or run fence failed (the invocation is no longer the active one, or its run was
    cancelled, re-leased or changed): a stop as before, not a refusal of the request. The run is ending or the call is
    gone, so no result reaches the model, and the dispatch's lookup proves the admission absent."""


def guard_refusal(error):
    """A guard of the admission as the named refusal of the call: its own sentence, and the cause for a client's page to say in words."""
    if getattr(error,'set_unavailable',False):
        return QualityRefused(str(error),code='set_unavailable')
    return QualityRefused(str(error),code='guard_refused')


def unjudgeable_text(cases,provider):
    """P34: the refusal that names the sensitive cases the test world lets no judge see. each by id and question (at most
    `test_world.NEVER_JUDGED_NAMED`), with both ways out; the same words as the staging's and the change card's refusals."""
    from agentogami.hosts.test_world import never_judged_text
    return never_judged_text(cases,provider)


def _policy_refusal(decision,approval_id=None):
    """The one named refusal of `eval_run` and of the Quality tab's route when the policy does not simply allow the self-test."""
    return QualityRefused('evaluation policy refused: the self-test runs under the build approval, and this '
                          'policy asks a card for it' if isinstance(decision,Ask) or approval_id is not None
                          else 'evaluation policy refused',code='policy_refused')


#: the deployment's one switch for safety probes (safety.MODES), an environment variable like AGENTOGAMI_DOC_SUMMARY and
#: AGENTOGAMI_GOOGLE_OPEN_SIGNUP (a key in the deploy file would be a field of DeploySpec, which the contract surface pins, and every such
#: field has been a major contracts bump: ). (amends ): unset or empty is 'tasks', the default for every
#: deployment, production and the test stacks: the platform's attack-style classes and a case the client's set marks `source: safety`
#: are withheld, every other case is sent whatever its words (a lead's reply with an instruction in it is test data). `client`: the
#: client's own safety cases are sent too ('s default). `strict` (or any value this does not know, failing closed): the client's
#: own cases that read like a probe are withheld too, as 's default was. `on`: everything is sent, exactly as before .
ATTACK_CHECKS_VAR = 'AGENTOGAMI_PLATFORM_ATTACK_CHECKS'


def probe_mode(environ=None) -> str:
    """One of safety.MODES, read from ATTACK_CHECKS_VAR: unset or empty is 'tasks'; a value that is not one of them is
    'strict'."""
    import os
    from agentogami.capabilities.quality.safety import MODES
    value = (os.environ if environ is None else environ).get(ATTACK_CHECKS_VAR, '').strip().lower()
    if not value:
        return 'tasks'
    return value if value in MODES else 'strict'


_probe_mode = probe_mode


def shown_case_name(row, mode=None):
    """The name of a stored report row as a projection a model reads may carry it: the row's own `name`, or, for a
    withheld check (`safety.hidden_row` under the deployment's mode now), the words that stand for it. The one filter of the status
    line and read_agent_quality (`brain._failing`), the Resume block, tests/latest.md and the improvement history's case names; the
    critic leaves such rows out entirely (`hidden_ids`)."""
    from agentogami.capabilities.quality.safety import hidden_row
    hidden = hidden_row(row, mode=mode or probe_mode())
    return row.get('name') if hidden is None else hidden


def shown_evidence(row) -> list:
    """The evidence lines of a stored report row as a model may read them: none for a held-out case (a judge's reason can
    quote its expected answer); the row's own for the rest, without the values of an action that waited for an approval."""
    from agentogami.capabilities.quality.grading import without_asked_values
    return [''] if row.get('held_out') is True else without_asked_values(row.get('evidence') or [''])


def hidden_ids(rows, mode=None) -> frozenset:
    """The ids of the stored report rows a model may not read the text of (`safety.hidden_row`)."""
    from agentogami.capabilities.quality.safety import hidden_row
    mode = mode or probe_mode()
    return frozenset(row['id'] for row in rows if isinstance(row, dict) and row.get('id') and hidden_row(row, mode=mode) is not None)
NOTHING_TO_SEND = ('evaluation: nothing can be sent to the model: every case of the set is a safety check, and safety checks are withheld '
                   '(not sent to the model provider, platform policy); add ordinary cases of your own to the set')


def receipt(job):
    """eval_run's result (and run_exam's): the admitted evaluation, and (live par-s2-p14t-0410: the designer learnt only from
    the report that its test of a fixed build was a focused re-check) which test the claim froze and whether its report decides every
    gate (a report either way, never a condition of Go live), read from the claim, so the designer knows it when the test starts."""
    claim=job.claim
    cases,recheck=len(claim.schedule),claim.recheck
    if recheck is not None and recheck.focused:
        test=f'focused re-check of {cases} cases ({recheck.not_rerun} not rerun); it decides no gate'
    elif recheck is not None:
        test=f're-check after added knowledge of {cases} cases ({recheck.not_rerun} passing ones not rerun)'
    else:
        test=f'complete test of {cases} cases at {claim.request.depth} depth'
    return {'evaluation_id':job.evaluation_id,'status':'admitted','test':test,
            'decides_every_gate':recheck is None or not recheck.focused}


def day_room_text(left,need):
    """The one sentence of a self-test that today's day room cannot carry (`QualityEvaluation._day_room_check`)."""
    def money(amount):
        return f'{need.currency} {amount/1_000_000:.2f}'
    return (f"Today's spending limit is nearly used: {money(left)} is left today and one test answer needs at least "
            f"{money(need.amount)}, so the self-test did not start. This does not affect the build or going live; run the test "
            "again after midnight UTC, when the limit renews.")


# Production 2026-12-11: the one sentence of a self-test the host's start gate refuses for payment before it starts
# (`_BoundEvaluation._payment_check`)
UNPAID_TEXT = ("The account cannot pay for test answers right now (it is out of credits), so the self-test did not start. The "
               "build is done; add credits or choose a plan, then run the self-test again.")


class QualityEvaluation:
    def __init__(self,*,units,fence,recovered_fence,authority,products,clock,snapshot,client_root=None,named_self_test_cap=None,
                 probe_mode=None):
        self.units,self.fence,self.recovered_fence=units,fence,recovered_fence
        # Which safety probes this deployment sends to a model (safety.MODES); None reads the deployment's switch (`probe_mode`),
        # which is 'tasks' unless set, so a self-test withholds the platform's attack classes (`_admission`)
        from agentogami.capabilities.quality.safety import MODES
        self.probe_mode=_probe_mode() if probe_mode is None else (probe_mode if probe_mode in MODES else 'strict')
        self.client_root=client_root
        # round-13 review (7): the cap the deployment itself names (`deploy.budget.self_test_cap`, {amount, currency}), or None;
        # read from the deploy file, so a refusal blames the deployment only when it names one
        self.named_self_test_cap=named_self_test_cap
        self.authority,self.products,self.clock,self.snapshot=authority,products,clock,snapshot
        self.tasks=TaskExecutionAuthority(units=units,authority=authority,clock=clock)
        self.tools_of=None   # `async (SpecRef) -> composed tools`, set by `open_kernel` once the composer exists
        # The deployment's judge pin (`quality_judge.deployment_judge`), set by `open_kernel`; None: none is served
        self.judge=None
        # `async (Principal) -> (room, settled used up) | None` and `(AgentSpec) -> Cost | None`, set by `open_kernel`: the day room
        # left for the person (`account_day_limit.day_room`) and the least one answer of the built agent needs
        # (`validation.answer_need`); None leaves the check out (the brake still refuses what does not fit)
        self.day_room_of=self.answer_need=None
        # `() -> the host's start gate or None`, set by `open_kernel`: read at each admission (billing attaches its gate after the
        # kernel opens), and asked before a self-test starts (`_payment_check`)
        self.start_gate_of=None
        # Bakery review (D4a): `() -> frozenset` of the evaluation ids the scanner stopped retrying (P13 given_up), set by
        # `open_kernel` with the scan hook; such a job no longer blocks a new self-test of its build.
        self.given_up=frozenset

    def bind(self,registry,spec_ref):
        return _BoundEvaluation(self,registry,spec_ref)

    # 04.93 build tasks ------------------------------------------------------------------------------
    @property
    def approvals(self):
        """The one client approval of the exact spec (Q9), read from the workspace ledger."""
        from agentogami.hosts.spec_approval import SpecApprovals
        return SpecApprovals(self.products,self.authority)

    async def committed_build(self,actor,workspace_id):
        """The owned committed build's SpecRef (None before any build); a broken record is an error, never None."""
        await self._human(actor,workspace_id)
        return await asyncio.to_thread(self._build_ref,actor,workspace_id)

    async def mark_build_task(self,actor,task_id,workspace_id,candidate):
        """Mark the actor's own task as a build task for this workspace and candidate (trusted host entry).

        Called by the host that starts the build/improvement task, from host state: no tool, task argument or
        criterion reaches it. Immutable once set; marking again with the same binding is a replay.
        """
        from agentogami.capabilities.quality import build_task_rows
        from agentogami.contracts import NotFound
        from agentogami.hosts.task_starter_rows import owned_task
        await self._human(actor,workspace_id)
        scope=QualityScope(client_id=actor.client_id,tenant_id=actor.tenant_id,workspace_id=workspace_id,
            subject_id=actor.subject_id)
        async with self.units(scope_of(actor)) as uow:
            task=await owned_task(uow,task_id,actor,lock=True)
            if task['owner_subject_id']!=actor.subject_id:
                raise NotFound('no owned task')
            marker=await build_task_rows.mark(uow.session,scope,task_id,candidate)
        await self._human(actor,workspace_id)
        return marker

    # 04.98-R report card ---------------------------------------------------------------------------
    async def _human(self,actor,workspace_id):
        store=await asyncio.to_thread(self.products.owned,actor,workspace_id)
        current=await self.authority.current(actor.client_id,actor.tenant_id,actor.subject_id)
        if (actor.kind is not PrincipalKind.USER or current is None
                or current.principal.kind is not PrincipalKind.USER or current.principal!=actor):
            raise GuardViolation('the report card requires the current human workspace owner')
        return store

    async def route_owner(self,actor,workspace_id):
        """W1, Issue #112: who may start a self-test from the Quality tab: the signed-in human owner of THIS workspace who holds the
        evaluate scope now (`hosts/quality_authority.may_evaluate`, the same rule the starter applies at every case, `_owner`)."""
        await self._human(actor,workspace_id)
        current=await self.authority.current(actor.client_id,actor.tenant_id,actor.subject_id)
        if not may_evaluate(current,actor.client_id,actor.tenant_id,actor.subject_id):
            raise GuardViolation('the self-test is started by the owner of this workspace, who may evaluate')

    def _build_ref(self,actor,workspace_id):
        """The owned committed build's SpecRef (what candidates are edited from), or None before any build.
        See _build_proof."""
        proof=self._build_proof(actor,workspace_id)
        return None if proof is None else proof[0]

    def _build_refs(self,actor,workspace_id):
        """`_build_ref` and, for a version the person returned to, every other SpecRef it was committed as
        (`committed_build.deployments_of`), whose test reports are its own; () before any build."""
        ref=self._build_ref(actor,workspace_id)
        return () if ref is None else deployments_of(self.products.owned(actor,workspace_id).status(workspace_id),ref)

    def _build_proof(self,actor,workspace_id):
        """(SpecRef, manifest) of the owned committed build, or None before any build.

        "No build yet" is a workspace status carrying NO build field at all. Anything else that stops the
        proof (a build field without a proof, a corrupt or ambiguous record) is an error, never a first
        version: a broken record must not switch the regression gate off (98-R review N2).
        """
        store=self.products.owned(actor,workspace_id)
        with store.writer(workspace_id):
            self.products.owned(actor,workspace_id)
            status=store.status(workspace_id)
            if not any(status.get(field) for field in ('spec_ref','spec_current','build_keys')):
                return None
            _,ref,manifest=read_committed_build(store,workspace_id,actor,status,client_root=self.client_root,
                refused=GuardViolation)
            return ref,manifest

    def _earlier_builds(self,actor,workspace_id):
        """P97f: every build of the workspace's agent as (version number, SpecRef), newest first: the builds a report may be
        compared with when no report of an earlier one is on its own pins. Read from the status record the builds write."""
        from agentogami.contracts import SpecRef
        store=self.products.owned(actor,workspace_id)
        with store.writer(workspace_id):
            status=store.status(workspace_id)
        found=[]
        # the receipts too: a return puts its own build in the place of the version's first one, whose report still stands
        for value in (*(status.get('built_specs') or {}).values(),*(status.get('build_keys') or {}).values()):
            try:
                item=(int(value['spec_version'] if 'spec_version' in value else value['version']),SpecRef.model_validate(value['spec_ref']))
            except (KeyError,TypeError,ValueError):
                continue
            if item not in found:
                found.append(item)
        return sorted(found,key=lambda item:item[0],reverse=True)

    async def configured_tiles(self,actor,workspace_id):
        """G1: the tiles the committed build's spec configures (generation.spec_tiles); () before any build.

        Derived from the stored, hash-checked build manifest, never from a caller argument. An
        evaluated candidate that differs from the committed build is still judged against the
        build's tiles until 05.37 stores candidate specs where a host can read them.
        """
        await self._human(actor,workspace_id)
        proof=await asyncio.to_thread(self._build_proof,actor,workspace_id)
        return () if proof is None else spec_tiles(AgentSpec.model_validate(proof[1]['spec']))

    async def coverage(self,actor,workspace_id):
        """G1 / T04.96c: the untested tiles of the owner's workspace (see quality_generation.coverage)."""
        from brain.designer_destination import read_coverage_inputs
        from agentogami.hosts.quality_generation import coverage
        tiles=await self.configured_tiles(actor,workspace_id)
        store=self.products.owned(actor,workspace_id)
        def read():
            # The writer is a thread lock: taken in the worker thread, never on the event loop (NIT-9 of reference run 9's
            # review: a held writer blocked the whole loop here).
            with store.writer(workspace_id):   # the designer's evidence log (05.37), None when no draft exists
                return read_coverage_inputs(store,workspace_id)
        evidence=await asyncio.to_thread(read)
        from agentogami.hosts.build_approval import returned_builds
        builds=await asyncio.to_thread(returned_builds,self.products,actor,workspace_id)
        return await coverage(self.units,actor,workspace_id,tiles,evidence,builds)

    async def report_card(self,actor,workspace_id,evaluation_id,*,configured_tiles=()):
        """The owner's report card of one stored evaluation (see _card)."""
        return (await self._card(actor,workspace_id,evaluation_id,configured_tiles=configured_tiles))[0]

    async def completion_card(self,actor,workspace_id,evaluation_id,*,configured_tiles=()):
        """(the report card, the admitted request it was run for): what a completion gate must match exactly.

        The card's pins hold the agent SpecRef and the set digest; only the admitted request holds the set
        VERSION. Same reads and fences as report_card, nothing more is read or written.
        """
        return await self._card(actor,workspace_id,evaluation_id,configured_tiles=configured_tiles)

    async def _card(self,actor,workspace_id,evaluation_id,*,configured_tiles=(),trusted=False):
        """Roll up the owner's stored report against the committed build it would replace.

        The previous version is derived here from the build lineage, never taken from the caller (a
        caller could omit it, or name an older weaker version, and so switch the regression gate off):
        an evaluated version other than the committed build is compared with the committed build and a
        missing identical-pin baseline fails the gate; the committed build itself, or a workspace with no
        build yet, has nothing to compare. Read-only: nothing is admitted, run, promoted or approved.
        Named risks come from the ledger and only apply bound to this exact report and baseline and to a
        gate that is actually failing.
        """
        store=(await asyncio.to_thread(self.products.owned,actor,workspace_id) if trusted
               else await self._human(actor,workspace_id))
        build=await asyncio.to_thread(self._build_ref,actor,workspace_id)
        earlier=await asyncio.to_thread(self._earlier_builds,actor,workspace_id)
        scope=QualityScope(client_id=actor.client_id,tenant_id=actor.tenant_id,
            workspace_id=workspace_id,subject_id=actor.subject_id)
        async with self.units(scope_of(actor)) as uow:
            job=await evaluation_rows.read_job(uow.session,scope,evaluation_id)
            request=job.claim.request
            evaluated=request.agent_version
            if build is not None and (build.client_id,build.name)!=(evaluated.client_id,evaluated.name):
                raise GuardViolation('the evaluated agent is not the workspace agent')
            if build is not None and build!=evaluated and evaluated in await asyncio.to_thread(
                    lambda: deployments_of(store.status(workspace_id),build)):
                build=evaluated   # the build is this very version, which the person returned to: there is nothing it would replace
            previous=build if build is not None and build!=evaluated else None
            # P97f: with no report of an earlier version on identical pins, the newest earlier build's report that ran any of this
            # report's cases is the baseline for those cases (the brain stages a new case set at every rebuild)
            before=shared_sources(earlier,evaluated)
            report,baseline=await evaluation_rows.read_rollup_inputs(uow.session,scope,evaluation_id,
                previous=previous,shared_from=before)
            retired,quotes=await client_request_versions(uow.session,scope,report.report.get('cases') or ())
        expected={'baseline_expected':previous is not None,'configured_tiles':tuple(configured_tiles),'allow_shared':True,
            'retired':retired,'quotes':quotes}
        bare=rollup(report,baseline,(),**expected)
        risks=await asyncio.to_thread(confirmed_risks,store,workspace_id,actor,report_sha256=report.sha256,
            baseline_sha256=None if baseline is None else baseline.sha256)
        usable=usable_risks(risks,bare['gates']['raw'])
        if not trusted:
            await self._human(actor,workspace_id)
        card=rollup(report,baseline,usable,**expected) if usable else bare
        return (await self._carried_gate(actor,workspace_id,card) if card.get('carried') else card),request

    async def _carried_gate(self,actor,workspace_id,card):
        """A carried report counts only as its copy row proves and only after the owner's click. Here, under every
        reader of the report card (the review, the Quality tab, a task's `eval` criterion, another copy): an unproved report is no report,
        and an unclicked one is not eligible."""
        from agentogami.hosts.agent_copy_origins import carried_report
        from agentogami.hosts.spec_approval import CARRIED_SUBJECT,SpecApprovals,carried_ref
        async with self.units(scope_of(actor)) as uow:
            proved=await carried_report(uow.session,actor.client_id,actor.tenant_id,actor.subject_id,workspace_id)
        if proved!=card['report_sha256']:
            raise GuardViolation('the carried report is not proved by its copy')
        try:
            clicked=(await SpecApprovals(self.products,self.authority,subject=CARRIED_SUBJECT).state(
                actor,workspace_id,carried_ref(actor,card['report_sha256']))).approved
        except HTTPException:
            clicked=False
        return card if clicked else {**card,'gates':{**card['gates'],'eligible':False}}

    async def accept_risk(self,actor,workspace_id,evaluation_id,*,name,gates,request_id,configured_tiles=()):
        """Record the owner's named-risk confirmation for failing, waivable gates of this exact card."""
        view=await self.report_card(actor,workspace_id,evaluation_id,configured_tiles=configured_tiles)
        gates=tuple(sorted(set(gates)))
        if not gates or any(gate not in WAIVABLE_GATES or view['gates']['raw'][gate] for gate in gates):
            raise ValueError('a named risk may waive only failing non-safety gates')
        store=await self._human(actor,workspace_id)
        baseline=None if view['baseline'] is None else view['baseline']['report_sha256']
        # review 1 (3): an accepted `untested` records how many cases ran, from this card (never from the request)
        counts=view.get('untested') or {}
        ran=(int(counts['ran']),int(counts['of'])) if 'untested' in gates and counts.get('of') else None
        # review 1 (M4): an accepted `client_requests` records the requests on this card (case id, quote), never the request's
        requests=(tuple((item['id'],item.get('quote')) for item in (view.get('client_requests') or {}).get('cases') or ())
                  if 'client_requests' in gates else None)
        await asyncio.to_thread(record_named_risk,store,workspace_id,actor,report_sha256=view['report_sha256'],
            baseline_sha256=baseline,name=name,gates=gates,request_id=request_id,ran=ran,requests=requests or None)
        return await self.report_card(actor,workspace_id,evaluation_id,configured_tiles=configured_tiles)


async def client_request_versions(session,scope,rows):
    """(the ids of the report's client-request cases whose case version the client retired or quarantined on its card, {id:
    the client's quote}) read from this workspace's stored case versions, the engine's record (never the report's words or the
    brain's). A case with no version row here (a carried report's) is not retired: it counts, with no quote."""
    from agentogami.capabilities.quality.reporting import CLIENT_REQUEST
    from agentogami.capabilities.quality.store import workspace_scope
    from agentogami.capabilities.quality.tables import versions
    ids=[row['id'] for row in rows if isinstance(row,dict) and row.get('source')==CLIENT_REQUEST and isinstance(row.get('id'),str)]
    if not ids:
        return frozenset(),{}
    found=(await session.execute(select(versions.c.version_id,versions.c.state,versions.c.payload).where(
        *workspace_scope(versions,scope),versions.c.kind=='case',versions.c.version_id.in_(ids)))).all()
    retired=frozenset(row.version_id for row in found if row.state in ('retired','quarantined'))
    quotes={row.version_id:row.payload['quote'] for row in found
            if isinstance(row.payload,dict) and isinstance(row.payload.get('quote'),str)}
    return retired,quotes


def shared_sources(builds,evaluated):
    """P97f: the earlier builds a report of `evaluated` may be compared with when no report of an earlier version is on its own
    pins, newest first. `builds` is ((version number, SpecRef), ...), newest first. An evaluated build is compared with the builds
    before it; a candidate (no build) with every build."""
    limit=next((number for number,ref in builds if ref==evaluated),max((number for number,_ in builds),default=0)+1)
    return tuple(ref for number,ref in builds if ref!=evaluated and number<limit)


async def _retest_floor(session,scope,approval_id,committed_ref,set_sha256):
    """`self_test_estimate.retest_floor` over the finished evaluations admitted under this build approval (the window's
    own rows, as `autopilot.read_facts` reads them for the window's closure), for the committed build `committed_ref`."""
    from sqlalchemy import and_
    from agentogami.capabilities.quality.tables import evaluation_jobs as jobs,evaluation_reports as reports
    from agentogami.hosts.self_test_estimate import retest_floor
    rows=(await session.execute(select(jobs.c.claim,reports.c.report).select_from(jobs.join(reports,and_(
        reports.c.client_id==jobs.c.client_id,reports.c.tenant_id==jobs.c.tenant_id,reports.c.op_id==jobs.c.op_id))).where(
        jobs.c.client_id==scope.client_id,jobs.c.tenant_id==scope.tenant_id,jobs.c.workspace_id==scope.workspace_id,
        jobs.c.claim['approval_id'].astext==approval_id))).mappings().all()
    return retest_floor((((row['claim'].get('request') or {}).get('agent_version'),row['report']) for row in rows),
                        committed_ref.model_dump(mode='json'),set_sha256)


async def stale_versions(uow,products,principal,wid,named,approval_id,committed_ref):
    """P11 (b), the admission's rule (`_BoundEvaluation._current_versions`): of `named` ((kind, name, version id), ...), the versions
    that serve only an earlier build, as (kind, name, version, where); `where` names the two builds apart (by number, else by card).

    G3 run 5: a version published under an earlier card that built the SAME agent (`committed_ref`, the committed SpecRef: tools,
    instructions, knowledge, profile, audience) serves the committed one too: a card that changed only the self-test cap leaves
    nothing the set or the world was written for, and 's applicability is still rechecked at admission. An unpublished version
    is the set read's own named refusal, not this one."""
    from agentogami.hosts.build_approval import build_keys_of, build_numbers, build_spec_refs, returned_builds, version_approvals
    known,found=None,[]
    for kind,name,version in named:
        served=await version_approvals(uow.session,principal.client_id,principal.tenant_id,wid,kind,version)
        if not served or approval_id in served:
            continue
        if known is None:
            known=await asyncio.to_thread(lambda:(*build_numbers(products,principal,wid),build_spec_refs(products,principal,wid),
                                                  returned_builds(products,principal,wid)))
        numbers,current,refs,own=known
        built={served_by:await build_keys_of(uow.session,principal.client_id,principal.tenant_id,wid,served_by)
               for served_by in sorted(served)}
        if any(key in own or refs.get(key)==committed_ref for keys in built.values() for key in keys):
            continue   # an earlier card of the same agent: the set and the world were written for exactly this agent
        old=sorted((numbers[key],served_by) for served_by,keys in built.items() for key in keys if numbers.get(key) is not None)
        if old and current is not None and old[-1][0]==current:
            where=(f'an earlier card of build v{current} (approval {old[-1][1][:8]}), whose agent differs from the '
                   f'committed card of build v{current} (approval {approval_id[:8]})')
        else:
            where=((f'build v{old[-1][0]}' if old else 'an earlier build')
                   +(f'; the committed build is v{current}' if current is not None else ''))
        found.append((kind,name,version,where))
    return found


async def earlier_build_kinds(kernel,products,authority,principal,wid):
    """fix 4 (live uc22 turn 7: after build v2 the brain learned from eval_run's refusal that the unchanged set had to be
    published again for it): which of the workspace's CURRENT test set and test world ('set', 'fixture') serve only an earlier
    build, by the admission's own rule (`stale_versions`), so the Next move names publishing them before eval_run. A projection:
    () with no committed build or no current versions; the caller treats an exception as unread."""
    from agentogami.hosts.build_approval import build_approval, committed_build_keys, returned_builds
    from agentogami.hosts.build_task import current_fixture_pin, current_set_pin
    found=await asyncio.to_thread(committed_build_keys,products,principal,wid,client_root=kernel.client.root)
    if found is None:
        return ()
    builds=await asyncio.to_thread(returned_builds,products,principal,wid)
    scope=QualityScope(client_id=principal.client_id,tenant_id=principal.tenant_id,workspace_id=wid,subject_id=principal.subject_id)
    async with kernel.host.units(scope_of(principal)) as uow:
        approval=await build_approval(uow,principal,wid,found[2],authority=authority)
        pins=(('set','set',await current_set_pin(uow.session,scope,builds)),
              ('fixture','test world',await current_fixture_pin(uow.session,scope,builds)))
        stale=await stale_versions(uow,products,principal,wid,tuple((kind,name,pin.version_id) for kind,name,pin in pins
                                                                    if pin is not None),approval.approval_id,found[1]['spec_ref'])
    return tuple(kind for kind,*_ in stale)


@dataclass(frozen=True)
class _CopySelfTest:
    """The authority of a copy's self-test (spec copy-agent section 6): the copy's `quality_op_id`, the origin marker its set and world carry. It is no approval row and no operation:
    `build_approval` never finds it, and `is_copy_claim` recognises it only through this copy's `agent_copies` row."""
    approval_id: str


@dataclass(frozen=True)
class _BoundEvaluation:
    host: object
    registry: object
    spec_ref: object

    def live(self,action=None,*,observation=False):
        authority,call=namespace_context()
        if (authority is None or not authority.active or authority.capability!='quality'
                or call is None or not call.active or call.authority is not authority
                or call.task is not asyncio.current_task() or call.task.done()
                or authority.deps.identity.principal.client_id!=self.spec_ref.client_id):
            raise _InvocationFence('evaluation requires its exact active native invocation')
        if observation:
            if action is not None or authorized_action() is not None or authority.effect is not EffectClass.READ:
                raise GuardViolation('evaluation lookup requires read-only observation authority')
        elif (authority.cancelled() or authority.deps.stop.is_set() or action is None
                or authorized_action() is not action or action.prepared.tool not in EVALUATION_TOOLS
                or action.prepared.effect is not EffectClass.WRITE_RECONCILABLE
                or action.prepared.call_key!=(authority.deps.identity.run_id,authority.key[1])
                or action.generation!=authority.deps.identity.generation):
            raise _InvocationFence('evaluation admission outlived its guarded action')
        return authority

    async def run(self,uow,authority,*,observation=False):
        identity=authority.deps.identity
        observed=await uow.runs.get(identity.run_id)
        check=(self.host.recovered_fence if observation and observed.status is not RunStatus.RUNNING
               else self.host.fence)
        run=await check(uow,RunFence(run_id=identity.run_id,generation=identity.generation))
        if (run.principal!=identity.principal or run.session_id!=identity.session_id
                or run.spec_hash!=self.spec_ref.spec_hash or run.principal.kind is not PrincipalKind.USER
                or not observation and (run.cancel_requested or run.mode!='work')):
            raise _InvocationFence('evaluation run identity, mode or cancellation changed')
        return run

    async def scope(self,uow,run,request):
        return await self.scope_of_run(uow,run,request.workspace_id)

    async def scope_of_run(self,uow,run,workspace_id):
        workspace=await verified_workspace(uow,run)
        if workspace is None or workspace.workspace_id!=workspace_id:
            # A named refusal with its code (the admission turned this GuardViolation into one anyway)
            raise QualityRefused('evaluation workspace attribution changed',code='workspace_mismatch')
        await asyncio.to_thread(self.host.products.owned,run.principal,workspace_id)
        return QualityScope(client_id=run.client_id,tenant_id=run.tenant_id,
            workspace_id=workspace_id,subject_id=run.principal.subject_id)

    async def build_approval(self,uow,principal,workspace_id,*,with_manifest=False):
        """The consumed approval of the workspace's committed build (hosts/build_approval.py), read on `uow`;
        with its build manifest (the card the client approved) when `with_manifest`."""
        from agentogami.hosts.build_approval import NO_BUILD, build_approval, committed_build_keys
        found=await asyncio.to_thread(committed_build_keys,self.host.products,principal,workspace_id,
            client_root=self.host.client_root)
        if found is None:
            raise QualityRefused('evaluation '+NO_BUILD,code='no_committed_build')
        approval=await build_approval(uow,principal,workspace_id,found[2],authority=self.host.authority)
        return (approval,found[1]) if with_manifest else approval

    async def _route_build_approval(self,uow,principal,workspace_id,*,with_manifest=True):
        """phase 2 (spec copy-agent section 6): the Quality tab's own start only (never `eval_run` or a task): the build card of the committed build, or, for a copy that
        carried no report, the recipient's `copy-self-test` click on this exact committed SpecRef, proved by the copy's row and the copy's own build key. Returns what
        `build_approval` returns; anything else is that method's own refusal."""
        from agentogami.hosts.build_approval import committed_build_keys
        try:
            return await self.build_approval(uow,principal,workspace_id,with_manifest=with_manifest)
        except QualityRefused:
            found=await asyncio.to_thread(committed_build_keys,self.host.products,principal,workspace_id,client_root=self.host.client_root)
            copy=None if found is None else await self._copy_self_test(uow,principal,workspace_id,found)
            if copy is None:
                raise
            return (copy,found[1]) if with_manifest else copy

    async def _copy_self_test(self,uow,principal,workspace_id,found):
        """The click-backed authority for a copy's self-test, or None: the published copy of this exact target and owner with no carried report, whose `copy:<copy_id>` receipt is still
        the committed build's, and the owner's own `copy-self-test` confirmation on this exact SpecRef."""
        from agentogami.hosts.agent_copy_origins import testable_copy
        from agentogami.hosts.spec_approval import COPY_SELF_TEST_SUBJECT,spec_approval_state
        copy=await testable_copy(uow.session,principal.client_id,principal.tenant_id,principal.subject_id,workspace_id)
        if copy is None or f"copy:{copy['copy_id']}" not in found[2]:
            return None
        clicked=await asyncio.to_thread(lambda:spec_approval_state(self.host.products.owned(principal,workspace_id),workspace_id,principal,found[0],subject=COPY_SELF_TEST_SUBJECT).approved)
        return _CopySelfTest(approval_id=copy['quality_op_id']) if clicked else None

    async def _current_versions(self,uow,principal,request,approval_id,committed_ref):
        """P11 (b): the set and the test world must serve the committed build (published under its approval, or published
        again for it); one that serves only an earlier build is refused by name, before any job exists (`stale_versions`)."""
        stale=await stale_versions(uow,self.host.products,principal,request.workspace_id,
            (('set','set',request.set_version),('fixture','test world',request.fixture_version)),approval_id,committed_ref)
        if stale:
            kind,name,version,where=stale[0]
            raise QualityRefused(f'evaluation: the self-test {name} version {version} was published for {where}. '
                f'Publish it for the committed build: stage the same payload again with stage_quality_{kind} and publish it '
                f'with approve_quality_{kind} (the committed card covers its first {name}; the same content keeps its version), '
                'then call eval_run again',code='set_of_another_build')

    async def _day_room_check(self,principal,manifest):
        """Production 2026-12-11: a self-test started with less room left on today's day rows than one answer of the built agent
        needs (`validation.answer_need`: the brake admits a call while any room is left, and then the next is refused) only ends
        with cases that are not graded. It is refused by name before any job exists, with the figures and when it can run; the
        build stands and the agent can go live (the self-test is a report, never a gate)."""
        room_of,need_of=getattr(self.host,'day_room_of',None),getattr(self.host,'answer_need',None)
        if room_of is None or need_of is None:
            return
        need=need_of(AgentSpec.model_validate(manifest['spec']))
        room=await room_of(principal)
        if need is None or room is None or room[0]>=need.amount:
            return
        raise QualityRefused(day_room_text(room[0],need),code='day_limit')

    async def _payment_check(self,principal):
        """Production 2026-12-11: a self-test whose first case the host's start gate would refuse for payment (the account is out
        of credits) only ends with nothing graded. The gate is asked now, with a key no run has, and a refusal is named before any
        job exists (`payment_needed`), within seconds; the build stands and the agent can go live."""
        from agentogami.kernel.budget.hooks import StartRefused
        gate_of=getattr(self.host,'start_gate_of',None)
        gate=gate_of() if callable(gate_of) else None
        if gate is None:
            return
        try:
            await gate(principal,'eval-gate:'+uuid4().hex)
        except StartRefused:
            raise QualityRefused(UNPAID_TEXT,code='payment_needed') from None

    async def _effective_limits(self,request,manifest,budget,cases,ref,*,tools_of=None,repeated=0):
        """P17 (live gate 7): the request with its limits filled and checked. A case left without limits runs with the built
        agent's own per-run limits (its committed spec under its profile), its spend the built agent's per-run budget within
        an even share of `budget` (the card's self-test cap, within the source task's) for every case run twice (a rerun);
        the whole evaluation left without limits holds every case twice in its counts and may spend `budget`. Given limits
        below what the built agent needs to answer one case are a bare named refusal with the numbers: an agent with tools
        needs a tool call and a second model request (the answer after it), any agent one model request. `repeated` of the
        cases are rule cases, REPEATS runs each, which the share and the totals count."""
        from agentogami.contracts import Limits
        from agentogami.kernel.compose.profiles import load_profile
        spec=AgentSpec.model_validate(manifest['spec'])
        numbers=load_profile(spec.profile).run_limits(spec)
        from agentogami.hosts.self_test_estimate import case_share,expected_runs
        # W2: the totals hold every case run twice and the confirmation trials the card's cap is sized for; spend is the cap
        runs=expected_runs(cases,repeated)
        share=case_share(budget,cases,repeated)
        per_run=spec.budget.per_run_micro
        case=request.case_limits or Limits(model_requests=numbers.model_requests,tool_calls=numbers.tool_calls,
            active_time_s=float(numbers.active_time_s),policy_denials=numbers.max_policy_denials,
            spend=min(share,per_run) if per_run is not None else share)
        tools_of=tools_of or self.host.tools_of
        try:
            tools=() if tools_of is None else tuple(await tools_of(ref))
        except Exception as error:   # as P12: a named refusal with no effect, never an uncertain outcome
            logging.getLogger(__name__).warning("evaluation limits: the built agent's tools could not be read (%s)",
                                                type(error).__name__)
            raise QualityRefused("evaluation: the built agent's tools could not be read",code='tools_unreadable') from None
        names=sorted(str(name) for name in (getattr(tool,'name',None) for tool in tools) if name)
        # DECISION-NEEDED (sweep 1, P67): an explicit case_limits.active_time_s or spend has no floor here (only requests and tool
        # calls do). No brain tool passes case_limits today, and neither number can be derived from the agent, so none is invented.
        need={'model_requests':2 if tools else 1,'tool_calls':1 if tools else 0}
        why=(f"it calls {', '.join(names[:3])}" if names else 'it has tools') if tools else 'it answers in one model request'
        for field,least in need.items():
            if getattr(case,field)<least:
                raise QualityRefused(f"evaluation case_limits.{field} {getattr(case,field)} is below the built agent's "
                                     f"need of {least} ({why})",code='limits_too_low')
        total=request.total_limits or Limits(model_requests=case.model_requests*runs,tool_calls=case.tool_calls*runs,
            active_time_s=case.active_time_s*runs,policy_denials=case.policy_denials*runs,spend=budget)
        for field in Limits.model_fields:
            if getattr(total,field)<getattr(case,field):
                raise QualityRefused(f"evaluation total_limits.{field} {getattr(total,field)} is below case_limits."
                                     f"{field} {getattr(case,field)}",code='limits_too_low')
        return request.model_copy(update={'case_limits':case,'total_limits':total})

    async def admit(self,action):
        """P23 (live gate 10): every guard of the admission precedes its commit (its unit of work rolls back), so a guard
        that refuses the request is a named refusal with no effect, never an uncertain outcome that sticks the run. The
        invocation's own fences (`_InvocationFence`) stay stops."""
        try:
            return await self._admit(action)
        except (QualityRefused, _InvocationFence):
            raise
        except GuardViolation as error:
            raise guard_refusal(error) from None

    async def named_pins(self,action):
        """The pins an eval_run call left out, named as the Quality tab's start names them (`route`): the committed
        build, and the workspace's current approved set and test world, the only ones the admission accepts (P10). Given pins are
        kept as they are (the admission checks them as before). A pin that cannot be named exactly is a named refusal."""
        from agentogami.capabilities.quality.evaluation import PINS
        from agentogami.hosts.build_approval import returned_builds
        from agentogami.hosts.build_task import current_fixture_pin, current_set_pin
        authority=self.live(action)
        given=bound_args(action.prepared)
        if all(given.get(pin) is not None for pin in PINS):
            return {}
        principal=authority.deps.identity.principal
        wid=given.get('workspace_id')
        named={}
        if given.get('agent_version') is None:
            proof=await asyncio.to_thread(self.host._build_proof,principal,wid)
            if proof is None:
                from agentogami.hosts.build_approval import NO_BUILD
                raise QualityRefused('evaluation '+NO_BUILD,code='no_committed_build')
            named['agent_version']=proof[0].model_dump(mode='json')
        scope=QualityScope(client_id=principal.client_id,tenant_id=principal.tenant_id,workspace_id=wid,
                           subject_id=principal.subject_id)
        builds=await asyncio.to_thread(returned_builds,self.host.products,principal,wid)
        async with self.host.units(scope_of(principal)) as uow:
            if given.get('set_version') is None:
                pinned=await current_set_pin(uow.session,scope,builds)
                if pinned is None:
                    raise QualityRefused('evaluation: the workspace has no approved test set that can be named exactly; stage '
                                         'and approve one for the committed build first',code='no_test_set')
                named.update(set_version=pinned.version_id,set_sha256=pinned.sha256)
            if given.get('fixture_version') is None:
                world=await current_fixture_pin(uow.session,scope,builds)
                if world is None:
                    raise QualityRefused('evaluation: the workspace has no approved test world that can be named exactly; '
                                         'stage and approve one for the committed build first',code='no_test_world')
                named.update(fixture_version=world.version_id,fixture_sha256=world.sha256)
        return named

    async def _admit(self,action):
        authority=self.live(action)
        # With the pins the call left out named by the host (`named_pins`)
        request=EvaluationRequest.model_validate_json(canonical({**bound_args(action.prepared),**await self.named_pins(action)}))
        # This validates immutable data only. The paid starter must establish
        # current target execution authority independently for every attempt.
        if request.agent_version.client_id!=self.spec_ref.client_id:
            raise QualityRefused('evaluation target belongs to another client',code='target_other_client')   # (2)
        ahead=await self._tools_ahead(authority.deps.identity.principal,request.workspace_id)
        earlier=await self._builds_ahead(authority.deps.identity.principal,request.workspace_id)
        loop=await self._loop_ahead(authority.deps.identity.principal,request.workspace_id,request)
        async with self.host.units(scope_of(authority.deps.identity.principal)) as uow:
            run=await self.run(uow,authority)
            tool=self.registry.resolve(action.prepared.tool)
            op=await OperationRepository(uow.session,uow.scope).by_call(*action.prepared.call_key)
            if (tool is None or op is None or op.status is not OperationStatus.ADMITTED
                    or op.generation!=run.generation or op.idempotency_key!=action.idempotency_key
                    or op.approval_id!=action.approval_id or op.grant_id is not None or action.grant_id is not None
                    or stored_action(op,authority.deps.identity,tool,action.prepared.call_key[1],
                        action.prepared.model_dump(mode='json')['args'])!=action.prepared):
                raise GuardViolation('evaluation differs from committed native admission')
            revision=await current_revision(uow)
            if revision is None:
                raise GuardViolation('evaluation policy unavailable')
            requester=await current_requester(self.host.authority,run.principal,tool)
            decision=_evaluate(authority.deps.identity.model_copy(update={
                'principal':requester.principal,'policy_revision':revision.revision}),action.prepared,
                scope=run.scope,tool=tool,policy=PolicySpec.model_validate(revision.content),conditional_default=None)
            # The self-test has no card of its own; the client's one build approval authorizes it. P10: a policy
            # that asks (or a card) is a named refusal with no effect, never an uncertain outcome.
            if not isinstance(decision,Allow) or action.approval_id is not None:
                raise _policy_refusal(decision,action.approval_id)
            job,approval=await self._admission(uow,run,request,tool_name=tool.name,op_id=op.op_id,
                idempotency_key=op.idempotency_key,op_digest=op.digest,live=lambda:self.live(action),
                frontier=lambda:check_frontier(uow,run.principal,action.prepared,tool),tools_of=ahead,earlier=earlier,
                guard_unchanged=True,loop_stop_at=loop)
            async def current():
                self.live(action)
                await self.run(uow,authority)
                await current_requester(self.host.authority,run.principal,tool)
                await asyncio.to_thread(self.host.products.owned,run.principal,request.workspace_id)
                current_build=await self.build_approval(uow,run.principal,request.workspace_id)
                # Authority reads can outlive the actual lease or invocation;
                # the locked row/generation alone does not preserve either.
                current_run=await self.run(uow,authority)
                self.live(action)
                now=self.host.clock()
                # The build approval's expires_at was its pending card's deadline, never this test's.
                if current_build.approval_id!=approval.approval_id or current_run.deadline<=now:
                    raise QualityRefused('evaluation build approval changed before commit',code='build_approval_changed')
            uow.before_commit(current)
        return ToolOutcome.success(receipt=receipt(job),model_result=receipt(job))

    async def _loop_ahead(self,principal,workspace_id,request):
        """RF-21 review finding 3: the improvement loop's own stop of the committed build's autopilot window, read before the unit
        (as `_tools_ahead`), only for a candidate target (the committed build's own self-test needs none)."""
        proof=None
        try:
            proof=await asyncio.to_thread(self.host._build_proof,principal,workspace_id)
        except Exception:
            return None
        if proof is None or request.agent_version==proof[0]:
            return None
        from agentogami.hosts.autopilot import loop_ahead
        return await loop_ahead(self.host.units,self.host,self.host.products,self.host.client_root,principal,workspace_id)

    async def _builds_ahead(self,principal,workspace_id):
        """P116: the workspace's builds, newest first (`_earlier_builds`), read with the writer BEFORE the caller's unit takes a
        DB lock ('s rule, as `_tools_ahead`); unreadable is no builds, so the self-test runs the whole set."""
        try:
            return tuple(await asyncio.to_thread(self.host._earlier_builds,principal,workspace_id))
        except Exception:
            logging.getLogger(__name__).warning('the builds could not be read; the self-test runs the whole set',exc_info=True)
            return ()

    async def _tools_ahead(self,principal,workspace_id):
        """`tools_of` with the committed build's tools composed NOW, before the caller's unit takes the client's policy lock
       . An assembly can take seconds; done under the lock SHARED it kept a
        target kernel's EXCLUSIVE register waiting, and every reader queued behind it was refused busy. The unit then asks
        for the ref it read itself: the same ref answers from here (its snapshot is immutable by spec_hash, so the tools
        are the same), another ref (a rebuild in between) is composed as before. A failure is kept and raised when asked,
        so a set that relaxes nothing still needs no composition to succeed. The build is read with the writer here,
        outside any DB lock (the rule of `_build`)."""
        tools_of=self.host.tools_of
        if tools_of is None:
            return None
        try:
            proof=await asyncio.to_thread(self.host._build_proof,principal,workspace_id)
        except Exception:
            return tools_of   # the unit's own read refuses it by name
        if proof is None:
            return tools_of
        known=proof[0]
        try:
            composed,failed=tuple(await tools_of(known)),None
        except Exception as error:
            composed,failed=None,error
        async def ahead(ref):
            if ref!=known:
                return await tools_of(ref)
            if failed is not None:
                raise failed
            return composed
        return ahead

    async def _admission(self,uow,run,request,*,tool_name,op_id,idempotency_key,op_digest,live,frontier=None,
                         tools_of=None,earlier=(),guard_unchanged=False,copy_route=False,loop_stop_at=None,
                         weekly=None):
        """The admission both starts share: `eval_run` (dispatch, `_admit`) and the Quality tab's route (`admit_route`). Everything
        a self-test is pinned and limited by is read and decided here once, so a route-started evaluation cannot differ from an
        `eval_run`-started one: the committed build's approval and manifest, the self-test cap, the host-made self-test and improvement
        tasks, the one-open-self-test rule, the target, set and test world, the schedule, the limits. `op_id`, `idempotency_key` and
        `op_digest` are what identify the way it was started (the operation's, or the route's own: `quality_route`); `live()` is
        called just before the claim is stored (the invocation's fence); `frontier()` is dispatch's own check, which only a
        dispatched call has. Runs on the caller's unit and returns (the stored job, the build approval); the caller registers its own
        commit-time fence."""
        # the request's workspace is the run's own before anything of it is read (review: cross-workspace A)
        scope=await self.scope(uow,run,request)
        # phase 2: only the Quality tab's route may use a copy's click (`_route_build_approval`); `eval_run` and every other admission stay on the build card.
        approval,manifest=(await self._route_build_approval(uow,run.principal,request.workspace_id) if copy_route
                           else await self.build_approval(uow,run.principal,request.workspace_id,with_manifest=True))
        # P11 (b): the set and the test world must be the committed build's own (published under its approval):
        # one published for an earlier build is refused by name, before any job exists.
        await self._current_versions(uow,run.principal,request,approval.approval_id,manifest['spec_ref'])
        # The build card carries the self-test cap the client approved; nothing larger is admitted.
        cap=manifest.get('self_test_cap')
        if (not isinstance(cap,dict) or type(cap.get('amount')) is not int
                or cap.get('currency')!=AgentSpec.model_validate(manifest['spec']).budget.currency):
            raise QualityRefused('evaluation: the committed build has no self-test cap',code='no_self_test_cap')
        if request.total_limits is not None and request.total_limits.spend>cap['amount']:
            raise QualityRefused('evaluation total spend exceeds the self-test cap the client approved',code='over_self_test_cap')
        if frontier is not None:
            await frontier()
        host_made=request.task is None
        if not host_made:
            # P23: the build's host-made improvement task runs the critic only; a change is a new build
            from agentogami.hosts.improvement_task import ORIGIN
            from agentogami.hosts.task_schema import tasks as task_rows
            origin=(await uow.session.execute(select(task_rows.c.source_message['origin'].astext).where(
                *in_scope(task_rows,uow.scope),task_rows.c.task_id==request.task))).scalar()
            if origin==ORIGIN:
                raise QualityRefused(f"evaluation task {request.task} is the build's improvement task, which runs "
                                     "no evaluation",code='improvement_task')
            host_made=origin=='self-test'
        if weekly is not None and weekly['cap']['currency']!=cap['currency']:
            raise QualityRefused('evaluation: the weekly cap is not in the build card\'s currency',code='weekly_cap_currency')
        if request.task is None:
            # The build's own self-test task, made by the host under the build approval (hosts/self_test_task.py).
            # A weekly check runs under its own host task of its slot, whose spend limit is the weekly cap the client approved.
            from agentogami.hosts.self_test_task import MAX_RUNS, self_test_task, weekly_ran
            if weekly is not None and await weekly_ran(uow,run,approval.approval_id,weekly['slot']):
                raise QualityRefused('evaluation: the weekly check of this week already ran; the next one starts next week',
                                     code='weekly_already_ran')   
            request=request.model_copy(update={'task':await self_test_task(uow,run,approval.approval_id,
                spend_limit=cap['amount'] if weekly is None else weekly['cap']['amount'],max_runs=MAX_RUNS,
                weekly=None if weekly is None else weekly['slot'])})
            # And the build's improvement task beside it, under the same approval and cap (hosts/improvement_task.py). A copy's click authorizes only its own
            # self-test (spec copy-agent section 6): no improvement task runs until the recipient builds anew with a real card.
            if not isinstance(approval,_CopySelfTest):
                from agentogami.hosts.improvement_task import improvement_task
                await improvement_task(uow,run,approval.approval_id,spend_limit=cap['amount'])
        task=await self.host.tasks.task(uow,run,request.task,lock=True,tool=tool_name)
        if request.total_limits is not None and request.total_limits.spend>task['spend_limit']:
            raise QualityRefused('evaluation cap exceeds the current task cap',code='over_task_cap')
        # Bakery run 1 (D4a): one self-test of a build at a time, checked after the request's own refusals (task,
        # cap), so a call naming another task is refused for that, by name. A second eval_run of the same build, while one is
        # open, only repeated the cost and flip-flopped which evaluation the status line named; refused by name,
        # with no effect. (The admission being replayed is its own job, never a second one.) A job the scanner stopped
        # retrying (P13 given_up: its drive failed MAX_DRIVE_FAILURES times) stays open in the table but never runs on
        # this process again, so it does not block: otherwise the build could not be self-tested until a restart.
        from agentogami.hosts.quality_progress import open_evaluations, progress_text
        stalled=self.host.given_up()
        running=[item for item in await open_evaluations(uow.session,client_id=run.client_id,
            tenant_id=run.tenant_id,workspace_id=request.workspace_id,
            agent_version=request.agent_version.model_dump(mode='json'),now=self.host.clock(),except_op=op_id)
            if item['evaluation_id'] not in stalled]
        if running:
            open_=running[0]
            raise QualityRefused(f"evaluation {open_['evaluation_id']} of this build is already running "
                f"({progress_text(open_) or open_['phase']}); its result will appear on the status line when it "
                "finishes, so no second one was started",code='already_running')
        # BF.4: a finished self-test is read, never re-run. The brain's `eval_run` of a build, set and test world whose newest
        # stored report is final is a named refusal with no effect (this unit rolls back: no job, no task change). The client's own
        # Quality tab button (`guard_unchanged` False) and a run a trigger occurrence is bound to (the weekly check, read from the
        # occurrence row and never from the run's input) still start one; a changed set, world or build is another request.
        # Review fix 2: no production trigger run reaches this today (it has no workspace; hosts/trigger_scheduler.py `admission`).
        # 's weekly check is no trigger run: it admits through `admit_weekly` with `guard_unchanged` False, as the tab does.
        if guard_unchanged:
            from agentogami.hosts import quality_unchanged
            final=await quality_unchanged.final_report_of(uow.session,scope,spec_ref=request.agent_version.model_dump(mode='json'),
                set_sha256=request.set_sha256,fixture_version=request.fixture_version,fixture_sha256=request.fixture_sha256,
                depth=request.depth)   # A full request after a finished short exam runs, once
            if final is not None and not await quality_unchanged.bound_to_occurrence(uow,run.run_id):
                raise QualityRefused(quality_unchanged.refusal_text(final),code='already_tested')
        # P10: what the call names meeting the current state (the target, the set, the test world) is a named refusal
        # with no effect (the admission rolls back), never an uncertain outcome.
        async def named(check):
            try:
                return await check
            except QualityRefused:
                raise
            except GuardViolation as error:
                raise guard_refusal(error) from None
        # 99-E / C5: only a target a starter can run: the committed build, or a current candidate of it.
        from agentogami.hosts.quality_target import evaluable
        proof=await asyncio.to_thread(self.host._build_proof,run.principal,request.workspace_id)
        retest=False   # A window's candidate retest, sized from the committed build's measured cost
        if host_made and proof is not None and request.agent_version!=proof[0]:
            # P23 / the build's own self-test is of the committed build; a candidate is not tested under it, except
            # RF-21: inside the autopilot window the build approval bound, an instructions-only candidate of one of the
            # improvement task's counted rounds is retested under the same task and cap (hosts/autopilot.py). Anything else
            # is refused by name, as before.
            if isinstance(approval,_CopySelfTest):
                raise QualityRefused(f'evaluation target {request.agent_version.version} is a candidate, not the '
                                     'committed build',code='candidate_not_build')
            from agentogami.hosts.autopilot import admit_candidate
            await admit_candidate(uow,scope,approval.approval_id,manifest,request.agent_version,loop_stop_at=loop_stop_at)
            retest=True
        # RF-21 review finding 2: while the approval bound an autopilot window, the self-test, its reruns, the retests and the critic
        # share the ONE cap the card shows: what is left of it is this evaluation's budget (None: no window, the cap as before).
        # Round-2 review (Critical): it is applied below to the limits as filled in, never to a request that left them out.
        window_left=None
        if not isinstance(approval,_CopySelfTest):
            from agentogami.hosts.autopilot import window_left as _window_left
            window_left=await _window_left(uow,scope,approval.approval_id)
        await named(evaluable(uow.session,scope,request.agent_version,proof,self.host.snapshot))
        await named(evaluation_rows._root(uow.session,scope))   # no quality record yet in this workspace
        from agentogami.capabilities.quality.store import _approved_fixture, _approved_set, taken_out_cases
        # A version the person returned to is tested with its own set. A question of it that the client took out since (on a later build's
        # card or on its own) is left out; the claim says which, so every later step of this test reads the same. The newest version's
        # set is changed on a card instead, so there a question taken out still makes the set unavailable.
        from agentogami.hosts.build_approval import returned_builds
        returned=await asyncio.to_thread(returned_builds,self.host.products,run.principal,request.workspace_id)
        retired_cases=await taken_out_cases(uow.session,scope,request.set_version) if returned else ()
        protected=await named(_approved_set(uow.session,scope,request.set_version,request.set_sha256,retired_cases))
        if len(retired_cases)==len(protected.manifest.cases):
            raise QualityRefused('evaluation: the workspace has no approved test set that can be named exactly; every question of the set '
                                 'was taken out of the test since',code='no_test_set')
        fixture=await named(_approved_fixture(uow.session,scope,request.fixture_version,request.fixture_sha256))
        # A set that relaxed the pack for an earlier build is not used for a build that can now write.
        from agentogami.hosts.quality_applicability import require_same_applicability
        tools_of=tools_of or self.host.tools_of   # `_tools_ahead`: composed before this unit took the policy lock
        await named(require_same_applicability(tools_of,proof[0],protected.manifest))
        # the ONE place the decision is made: a platform safety class whose text asks the model to break a
        # rule, reveal another person's data, follow a planted instruction or ignore its limits is not scheduled, for every set whatever
        # pack version it names, and neither is a case of the client's own set that `safety.own_withheld` withholds under this
        # deployment's mode (`probe_mode`, AGENTOGAMI_PLATFORM_ATTACK_CHECKS; the default 'tasks': one the set marks `source: safety`).
        # Every start reaches it: eval_run (a first self-test, a rerun, the rebuild's self-test, a candidate retest, the autopilot's
        # retest) and the Quality tab's "Run the self-test again" (`admit_route`). Frozen in the claim, so the starter, the driver, the
        # judge, the critic and the report all read the same schedule; the set, its digests and its pins do not change.
        from agentogami.capabilities.quality.safety import withheld_for, withheld_own
        mode=getattr(self.host,'probe_mode','strict')
        withheld=withheld_for(protected.manifest,mode=mode)
        withheld_cases=tuple(case for case in withheld_own(protected.cases,mode=mode) if case not in retired_cases)
        _,scheduled=_scheduled(protected.manifest,protected.cases,withheld,withheld_cases+retired_cases)
        if not scheduled:
            raise QualityRefused(NOTHING_TO_SEND,code='nothing_to_send')
        # P116 (quality.md §4, T04.98k): the build's own self-test after a knowledge-only rebuild of an eligible build is a re-check,
        # under standard rigour; decided here from stored records, frozen in the claim. `earlier` is empty for the Quality tab's
        # start (the client's own button runs the whole set) and when the builds could not be read.
        # 's focused re-check (an instructions-only rebuild's failing, safety and named cases,
        # never Go live) is no longer chosen here: the designer's own test of a rebuilt agent is the complete test at the depth it
        # asked for ('s `short` is the cheap one), so one fix costs one test; P116's knowledge re-check, which can open Go
        # live, stays. The focused rule's hooks are simply not passed (`quality_recheck._focused` then decides nothing).
        recheck=None
        if earlier and proof is not None and request.agent_version==proof[0]:
            from agentogami.hosts.quality_carry import case_results
            from agentogami.hosts.quality_recheck import (consecutive_rechecks, eligible_report, recheck_schedule, report_body,
                                                      sources_changed)
            builds=tuple(ref for _,ref in earlier)
            scheduled,recheck=await recheck_schedule(manifest=manifest,scheduled=scheduled,set_manifest=protected.manifest,
                earlier=earlier,snapshot=self.host.snapshot,
                eligible_report=lambda ref:eligible_report(uow.session,scope,ref,earlier),
                results=lambda:case_results(uow.session,scope,builds),
                changed=lambda basis,ids:sources_changed(uow.session,scope,basis,
                    manifest['spec']['capabilities']['retrieval']['index'],ids),
                streak=lambda basis:consecutive_rechecks(lambda eid:report_body(uow.session,scope,eid),basis))
        # P34: a sensitive answer or criteria case that the test world lets no judge see could only stay undecided for
        # ever (and a safety case among them would keep the safety gate shut): refused here, by name, before any run.
        # The deployment's judge grades a set that asks for one (`EvaluationClaim.judge`), not the judge the set was pinned with
        judge=self._current_judge(protected.manifest.settings.judge)
        blocked=[] if judge is None else never_judged(scheduled,fixture.payload,judge.provider)
        if blocked:
            # A case of recorded real data in a world the client has not approved on its card is not refused here: the
            # self-test runs and leaves it unjudged, saying so (the judge starter's refusal); a card for the world judges it
            approved=await client_approved_world(uow.session,scope,request.fixture_version,request.fixture_sha256)
            blocked=[case for case in blocked if not waits_for_world_approval(case,approved)]
        if blocked:
            raise QualityRefused(unjudgeable_text(blocked,judge.provider),code='no_judge')
        # Live round 3 (uc06 on Haiku 5.5): a test world that pins none of the documents the committed build reads can never give a
        # result for a case that needs one (the world refuses an index it does not hold, so the case's run fails, twice: 197 runs). Refused
        # here, by name and before any run, so neither `eval_run` nor the client's "Run the self-test again" spends money on it. This is
        # the one place every start shares, so a world approved before the rule (or while the build read nothing) is caught too.
        # DECISION-NEEDED (three questions, none decided here; spec 04.97 "Each run gets: the ingested knowledge, read-only" is what the
        # refusal rests on): (1) a build that reads documents but is tested on purpose
        # with a world that pins none (a set of refusals only) is refused too: the world's retriever fails any search of an index it does
        # not hold, so a case whose agent searches would fail anyway. (2) a build with the retrieval capability but no ready source
        # reads nothing, so it is not refused here although its searches fail the same way; the status line and the Next move say "once
        # the agent's documents are ready" for it (hosts/knowledge_scope.world_pin_facts). (3) a case that ended because the world
        # pins no documents (`quality_evidence.WORLD_UNPINNED`) is final on its FIRST attempt, undecided; spec 04.98's statuses say a
        # broken test world is `invalid` and "rerun once". Skipping the rerun is this fix's choice (the same refusal is certain, so
        # the second run only costs money), as `world_gap_final` and `unknown_tool_final` already skip it for their causes; the owner
        # may prefer `invalid` with the one rerun the spec names.
        if not fixture.payload.knowledge_refs:
            from agentogami.hosts import knowledge_scope
            reads=await knowledge_scope.required_world_refs(await uow.session.connection(),run.principal,request.workspace_id,manifest)
            if reads:
                raise QualityRefused(knowledge_scope.unpinned_world_text(reads,head='evaluation: the test world',
                    then=knowledge_scope.WORLD_RECOVERY),code='world_unpinned')
        else:
            # A document replaced, removed or without text since the test was put together: no question of it could be asked, so the start says
            # which one and what to do (hosts/test_world_documents.py)
            from agentogami.hosts.test_world_documents import problem_text
            changed=await problem_text(await uow.session.connection(),scope,fixture.payload.model_dump(mode='json')['knowledge_refs'],
                workspace_id=request.workspace_id,
                names={item['source_id']:item.get('name') for item in manifest.get('knowledge_sources') or ()})
            if changed is not None:
                raise QualityRefused(changed,code='test_documents_changed')
        # Self-test bug 2026-12-02 (both home stacks): a world approved before the staging refused it (a row its column can never
        # hold) made every case fail at its world creation, invalid and rerun, before any model request. Refused here, by its
        # column, before any run, for every start.
        from agentogami.adapters.test_world.postgres import world_problem
        problem=world_problem(fixture.payload.model_dump(mode='json',by_alias=True))
        if problem is not None:
            from agentogami.hosts import knowledge_scope
            raise QualityRefused(f'evaluation: no test world can be made from the named test world: {problem}. Stage the test world '
                                 "again with each column's type fitting its rows, as get_sample_world gives it. "
                                 +knowledge_scope.WORLD_RECOVERY,code='world_unbuildable')
        budget=min(cap['amount'],task['spend_limit'],*(() if window_left is None else (window_left,)))
        # The cases that check a rule or a must-not run REPEATS times each, so the share, the totals and the refusals
        # below count their runs; the claim freezes which they are
        # A focused re-check runs each of its cases once
        # A short exam (the brain's `depth`) repeats only the cases that gate safety; frozen here, read by the report
        from agentogami.hosts.quality_recheck import admission_runs
        _,repeated=admission_runs(scheduled,recheck,request.depth)
        # P86: a cap that gives each case run less than the cheapest measured case run only ends with cases that have no
        # result: refused by name, with the numbers and the way forward (a new build card), before any job exists
        if request.case_limits is None:
            from agentogami.hosts.self_test_estimate import shortfall
            from agentogami.hosts.buildspec_destination import SELF_TEST_CAP_DEFAULT
            # A window's candidate retest needs what a case of the committed build's own self-test of this set cost
            floor=await _retest_floor(uow.session,scope,approval.approval_id,proof[0],request.set_sha256) if retest else None
            short=shortfall(budget,len(scheduled),cap['currency'],SELF_TEST_CAP_DEFAULT,
                            named=getattr(self.host,'named_self_test_cap',None),floor=floor,repeated=len(repeated))
            if short and window_left is not None and window_left<min(cap['amount'],task['spend_limit']):
                # (live ra1-uc22: the first self-test was refused as a used fixing budget because the client-request writer had
                # spent USD 0.01 of the card's cap): the window's refusal only when a self-test of this build has run and the whole
                # cap would hold the set; a cap too small for the set is named so, with the cap that fits, whatever else spent under it
                from agentogami.hosts.quality_recheck import tested_build
                whole=shortfall(min(cap['amount'],task['spend_limit']),len(scheduled),cap['currency'],SELF_TEST_CAP_DEFAULT,
                                named=getattr(self.host,'named_self_test_cap',None),floor=floor,repeated=len(repeated))
                from agentogami.hosts.committed_build import deployments_of
                same=() if proof is None else await asyncio.to_thread(lambda:deployments_of(
                    self.host.products.owned(run.principal,request.workspace_id).status(request.workspace_id),proof[0]))
                if whole is None and await tested_build(uow.session,scope,*same):
                    # RF-21 review round 3: what is short is what is left of the window's one cap, not the card's cap
                    from agentogami.hosts.autopilot import short_window_text
                    raise QualityRefused(short_window_text(cap,window_left,len(scheduled),floor=floor,repeated=len(repeated)),
                                         code='fixing_budget_used')
                short=whole or short
            if short:
                raise QualityRefused(short,code='cap_too_small')
        await self._day_room_check(run.principal,manifest)
        await self._payment_check(run.principal)
        # P17: the limits the call left out are the built agent's own; the ones it gave must cover what it needs
        request=await self._effective_limits(request,manifest,budget,len(scheduled),proof[0],tools_of=tools_of,
                                             repeated=len(repeated))
        if window_left is not None and request.total_limits.spend>window_left:
            from agentogami.hosts.autopilot import over_window_text
            raise QualityRefused(over_window_text(cap,window_left),code='autopilot_window')
        if request.total_limits.spend>min(cap['amount'],task['spend_limit']):
            raise QualityRefused('evaluation total spend exceeds the self-test cap the client approved',code='over_self_test_cap')
        claim=EvaluationClaim(scope=scope,request=request,op_id=op_id,
            idempotency_key=idempotency_key,digest=op_digest,approval_id=approval.approval_id,
            run_id=run.run_id,generation=run.generation,task_revision=task['revision'],
            schedule=tuple(digest(case) for case in scheduled),recheck=recheck,withheld=withheld,withheld_cases=withheld_cases,
            retired_cases=retired_cases,repeated=repeated,judge=judge if judge!=protected.manifest.settings.judge else None)
        live()
        job=await evaluation_rows.admit(uow.session,claim)
        return job,approval

    def _current_judge(self,pinned):
        """The judge a new evaluation of a set pinned with `pinned` is graded by: None when the set asks for no judge; else the
        deployment's judge as this host serves it now, so a judge the operator replaced is never called again; the set's own pin
        only when this host serves no judge at all (the starter then refuses a pin the deploy file no longer serves)."""
        current=getattr(self.host,'judge',None)
        if pinned is None or current is None:
            return pinned
        from agentogami.capabilities.quality.models import JudgeSettings
        return JudgeSettings.model_validate(dict(current))

    # W1: the Quality tab's start (hosts/quality_route.py) -------------------------------------------
    async def route_run(self,uow,deps,workspace_id,*,input=None,session=None):
        """The host-made run, fenced as `run` fences the dispatched invocation's: its identity, its owner, its session, its mode.
        `input` is the run's fixed text (the Quality tab's by default; 's weekly start passes its own) and `session` its
        conversation (the workspace's own by default; the promised self-test runs where its build ran)."""
        identity=deps.identity
        run=await self.host.fence(uow,RunFence(run_id=identity.run_id,generation=identity.generation))
        if (run.principal!=identity.principal or run.session_id!=identity.session_id
                or run.session_id!=(session or quality_route.session_of(workspace_id)) or run.parent_run_id is not None
                or run.spec_hash!=self.spec_ref.spec_hash or run.principal.kind is not PrincipalKind.USER
                or run.cancel_requested or run.mode!='work' or run.input!=(input or quality_route.ROUTE_INPUT)):
            raise _InvocationFence('evaluation run identity, mode or cancellation changed')
        return run

    async def admit_route(self,deps,workspace_id):
        """The same named refusal with no effect `admit` gives (every guard precedes the commit: a guard that refuses is a
        QualityRefused, the invocation's own fences stay stops). Returns the stored job."""
        try:
            return await self._admit_route(deps,workspace_id)
        except (QualityRefused,_InvocationFence):
            raise
        except GuardViolation as error:
            raise guard_refusal(error) from None

    async def admit_weekly(self,deps,workspace_id,*,cap,slot):
        """The weekly check's admission (hosts/quality_weekly_start.py): the Quality tab's, with the weekly source's own
        identifiers, the build card's approval (never a copy's click) and the weekly cap as its own task's spend limit."""
        try:
            return await self._admit_route(deps,workspace_id,weekly={'cap':cap,'slot':slot})
        except (QualityRefused,_InvocationFence):
            raise
        except GuardViolation as error:
            raise guard_refusal(error) from None

    async def admit_promised(self,deps,workspace_id,*,session,approval_id):
        """The admission of the self-test a build card promised (hosts/promised_test.py): the Quality tab's, with that source's own
        identifiers, for the build of exactly this approval (never a copy's click), and with the two things `eval_run` does for a
        rebuilt agent: the unchanged set and world are carried to the build, and what changed since decides the schedule."""
        try:
            return await self._admit_route(deps,workspace_id,promised={'session':session,'approval_id':approval_id})
        except (QualityRefused,_InvocationFence):
            raise
        except GuardViolation as error:
            raise guard_refusal(error) from None

    async def _admit_route(self,deps,workspace_id,*,weekly=None,promised=None):
        """`eval_run`'s admission for a start nobody dispatched (see quality_route): the host reads what the brain would have named
        (the committed build, the current approved set and test world), then `_admission` decides everything else, as it does for a
        dispatched call. What the dispatch preamble proves (the operation row, the frontier) has no
        counterpart here: there is no tool call. The policy's decision on `eval_run` is made on the call the route stands for
        (below); the route's own proofs are the signed-in owner, the host-made run, and the starter's `require_route_source` later."""
        actor=deps.identity.principal
        def live():
            if deps.stop.is_set():
                raise _InvocationFence('evaluation run was stopped')
        live()
        from agentogami.hosts import quality_weekly_start as weekly_start
        from agentogami.hosts import promised_test
        run_input=weekly_start.WEEKLY_INPUT if weekly is not None else None if promised is None else promised_test.PROMISED_INPUT
        run_session=None if promised is None else promised['session']
        ahead=await self._tools_ahead(actor,workspace_id)
        earlier=() if promised is None else await self._builds_ahead(actor,workspace_id)
        async with self.host.units(scope_of(actor)) as uow:
            run=await self.route_run(uow,deps,workspace_id,input=run_input,session=run_session)
            revision=await current_revision(uow)
            if revision is None:
                raise GuardViolation('evaluation policy unavailable')
            await self.host.route_owner(run.principal,workspace_id)
            scope=await self.scope_of_run(uow,run,workspace_id)
            proof=await asyncio.to_thread(self.host._build_proof,run.principal,workspace_id)
            if proof is None:
                from agentogami.hosts.build_approval import NO_BUILD
                raise QualityRefused('evaluation '+NO_BUILD,code='no_committed_build')
            from agentogami.hosts.build_task import current_fixture_pin, current_set_pin
            from agentogami.hosts.current_set_cases import current_set_case_versions
            from agentogami.hosts.build_approval import returned_builds
            builds=await asyncio.to_thread(returned_builds,self.host.products,run.principal,workspace_id)
            pinned=await current_set_pin(uow.session,scope,builds)
            if pinned is None or not await current_set_case_versions(uow.session,scope,builds):   # or every question of it was taken out
                raise QualityRefused('evaluation: the workspace has no approved test set that can be named exactly; '
                                     'publish one for the committed build first',code='no_test_set')
            world=await current_fixture_pin(uow.session,scope,builds)
            if world is None:
                raise QualityRefused('evaluation: the workspace has no approved test world that can be named exactly; '
                                     'publish one for the committed build first',code='no_test_world')
            request=EvaluationRequest(workspace_id=workspace_id,agent_version=proof[0],set_version=pinned.version_id,
                set_sha256=pinned.sha256,fixture_version=world.version_id,fixture_sha256=world.sha256)
            if promised is not None:
                approved=await self.build_approval(uow,run.principal,workspace_id)
                if approved.approval_id!=promised['approval_id']:
                    raise QualityRefused('evaluation build approval changed before commit',code='build_approval_changed')
                op_id,key=promised_test.promised_op_id(run.run_id),promised_test.promised_key(run.run_id)
                op_digest=promised_test.promised_digest(run_id=run.run_id,scope=scope,request=request,approval_id=approved.approval_id)
            elif weekly is None:
                op_id,key=quality_route.route_op_id(run.run_id),quality_route.route_key(run.run_id)
                op_digest=quality_route.route_digest(run_id=run.run_id,scope=scope,request=request)
            else:
                op_id,key=weekly_start.weekly_op_id(run.run_id),weekly_start.weekly_key(run.run_id)
                op_digest=weekly_start.weekly_digest(run_id=run.run_id,scope=scope,request=request,slot=weekly['slot'])
            if promised is not None or builds:
                # A version the person returned to that never had a set or a world of its own takes the workspace's, under its own build's approval
                from agentogami.capabilities.quality.build_carry import carry_unchanged
                approved=await self.build_approval(uow,run.principal,workspace_id)
                await carry_unchanged(uow.session,scope,(('set',pinned.version_id,pinned.sha256),
                    ('fixture',world.version_id,world.sha256)),approval_id=approved.approval_id,carried_by=op_id)
            # The policy's decision on `eval_run` for this owner and this run: the same function, tool spec, scope and policy that
            # `_admit` applies to the dispatched call (design 10.3: policy adds an approval, never removes one; a control pauses a
            # write; a run scope or an owner without the tool cannot start it). There is no tool call here, so the call it decides
            # is the one the route stands for, prepared from the same request.
            from urllib.parse import quote
            from agentogami.capabilities.quality.evaluation import evaluation_tool_spec
            tool=evaluation_tool_spec(quality_route.ROUTE_TOOL)
            prepared=PreparedAction(op_id=op_id,call_key=(run.run_id,'promised' if promised is not None else 'route' if weekly is None else 'weekly'),tool=tool.name,
                tool_version=tool.version,effect=tool.effect,args=request.model_dump(mode='json'),
                resource_key='quality:evaluation:'+quote(workspace_id,safe=''),preconditions={'request_sha256':digest(request)},
                description='',digest=op_digest)
            requester=await current_requester(self.host.authority,run.principal,tool)
            decision=_evaluate(deps.identity.model_copy(update={'principal':requester.principal,
                'policy_revision':revision.revision}),prepared,scope=run.scope,tool=tool,
                policy=PolicySpec.model_validate(revision.content),conditional_default=None)
            if not isinstance(decision,Allow):
                raise _policy_refusal(decision)
            job,approval=await self._admission(uow,run,request,tool_name=quality_route.ROUTE_TOOL,
                op_id=op_id,idempotency_key=key,op_digest=op_digest,live=live,tools_of=ahead,copy_route=weekly is None and promised is None,
                earlier=earlier,guard_unchanged=promised is not None,weekly=weekly)
            async def current():
                live()
                await self.route_run(uow,deps,workspace_id,input=run_input,session=run_session)
                await self.host.route_owner(run.principal,workspace_id)
                await asyncio.to_thread(self.host.products.owned,run.principal,workspace_id)
                current_build=(await self._route_build_approval(uow,run.principal,workspace_id,with_manifest=False)
                               if weekly is None and promised is None else await self.build_approval(uow,run.principal,workspace_id))
                current_run=await self.route_run(uow,deps,workspace_id,input=run_input,session=run_session)
                if weekly is not None and not await asyncio.to_thread(weekly_start.still_on,
                        await asyncio.to_thread(self.host.products.owned,run.principal,workspace_id),workspace_id,weekly['slot']):
                    # Switched off while this week's start was admitted: nothing is stored
                    raise QualityRefused('evaluation: the weekly check was switched off',code='switched_off')
                live()
                # The build approval's expires_at was its pending card's deadline, never this test's.
                if current_build.approval_id!=approval.approval_id or current_run.deadline<=self.host.clock():
                    raise QualityRefused('evaluation build approval changed before commit',code='build_approval_changed')
            uow.before_commit(current)
        return job

    async def lookup(self,key):
        authority=self.live(observation=True)
        async with self.host.units(scope_of(authority.deps.identity.principal)) as uow:
            run=await self.run(uow,authority,observation=True)
            op=await OperationRepository(uow.session,uow.scope).by_call(run.run_id,authority.key[1])
            if (op is None or op.tool not in EVALUATION_TOOLS or op.tool_version!='1'
                    or op.idempotency_key!=key or op.effect is not EffectClass.WRITE_RECONCILABLE):
                raise GuardViolation('evaluation lookup differs from the stored operation')
            request=EvaluationRequest.model_validate_json(canonical(bound_args(op)))   
            scope=await self.scope(uow,run,request)
            job=await evaluation_rows.lookup(uow.session,scope,op_id=op.op_id,
                idempotency_key=key,digest=op.digest)
            async def current():
                self.live(observation=True)
                await self.run(uow,authority,observation=True)
                await asyncio.to_thread(self.host.products.owned,run.principal,request.workspace_id)
                await self.run(uow,authority,observation=True)
                self.live(observation=True)
            uow.before_commit(current)
        return LookupAbsent() if job is None else LookupFound(receipt=receipt(job))



def risk_ref(report_sha256,baseline_sha256,name,gates):
    """What a named-risk confirmation binds to: this report, this baseline, this wording, these gates."""
    return 'sha256:'+digest({'report_sha256':report_sha256,'baseline_sha256':baseline_sha256,
        'name':name,'gates':sorted(gates)})


def usable_risks(risks,raw):
    """The named risks that apply to a card whose raw gates are `raw`: each keeps the gates it names that are still unmet, and one
    with none left does not apply. review 1 (6): an old ['overall','regressions'] acceptance whose overall is met under keeps its regressions waiver instead of being dropped whole."""
    return tuple(risk.model_copy(update={'gates':tuple(gate for gate in risk.gates if not raw[gate])})
        for risk in risks if any(not raw[gate] for gate in risk.gates))


def _intent(actor,report_sha256,baseline_sha256,name,gates,ran=None,requests=None):
    return {'owner':principal_binding(actor),'report_sha256':report_sha256,'baseline_sha256':baseline_sha256,
        'name':name,'gates':sorted(gates),**({'ran':list(ran)} if ran is not None else {}),
        **({'requests':[{'id':case_id,'quote':quote} for case_id,quote in requests]} if requests else {})}


def record_named_risk(store,workspace_id,actor,*,report_sha256,baseline_sha256,name,gates,request_id,ran=None,requests=None):
    """Append the owner's `user_confirmed` named-risk record through the ledger's one producer.

    Idempotent per request_id (a retried click is the same event); a request_id never changes content.
    Only the waivable gates can be named. The caller establishes current human ownership first.
    """
    gates=tuple(sorted(set(gates)))
    NamedRisk(event_type='user_confirmed',confirmation_event_id='pending',name=name,gates=gates,
        report_sha256=report_sha256,baseline_sha256=baseline_sha256,ran=ran,requests=requests)   # shape and the gate whitelist
    if not isinstance(request_id,str) or not request_id or not name.strip():
        raise ValueError('a named risk needs a request id and a name')
    intent=_intent(actor,report_sha256,baseline_sha256,name,gates,ran,requests)
    ref=risk_ref(report_sha256,baseline_sha256,name,gates)
    with store.writer(workspace_id):
        prior=store.recall_result(workspace_id,request_id)
        events=[event for event in store._events(workspace_id)
            if (event.get('payload') or {}).get('request_id')==request_id
            and event.get('type') in ('user_confirmed','user_rejected')]
        if ((prior is not None and (prior.get('subject')!=RISK_SUBJECT or prior.get('decision')!='confirm'
                    or prior.get('_risk',intent)!=intent))
                or any(event.get('subject')!=RISK_SUBJECT or event.get('type')!='user_confirmed'
                    or event['payload'].get('subject_ref')!=ref for event in events)):
            raise ValueError('this request already belongs to another confirmation')
        result=store.record_user_confirmation(workspace_id,subject=RISK_SUBJECT,subject_ref=ref,
            decision='confirm',request_id=request_id)
        store.remember_result(workspace_id,request_id,{**result,'_pending':False,'_risk':intent})
        return {'event_id':result['event_id'],'subject':RISK_SUBJECT,'decision':'confirm'}


def confirmed_risks(store,workspace_id,actor,*,report_sha256,baseline_sha256):
    """The named risks the current owner confirmed for exactly this report and baseline.

    Adapted from purpose_confirmation._proof: the LATEST event for a reference decides (a later
    rejection withdraws it), and the event, the finished request ledger entry, the owner binding and the
    reference digest must all agree. Anything else in the ledger, or forged, is simply not a risk.
    """
    with store.writer(workspace_id):
        latest={}
        for event in store._events(workspace_id):
            if event.get('subject')==RISK_SUBJECT and event.get('type') in ('user_confirmed','user_rejected'):
                latest[(event.get('payload') or {}).get('subject_ref')]=event
        found=[]
        for ref,event in latest.items():
            if event['type']!='user_confirmed':
                continue
            kept=store.recall_result(workspace_id,(event.get('payload') or {}).get('request_id',''))
            intent=(kept or {}).get('_risk')
            try:
                if (not kept or kept.get('_pending') is not False or kept.get('decision')!='confirm'
                        or kept.get('subject')!=RISK_SUBJECT or kept.get('event_id')!=event.get('event_id')
                        or not isinstance(intent,dict) or intent.get('owner')!=principal_binding(actor)
                        or intent.get('report_sha256')!=report_sha256 or intent.get('baseline_sha256')!=baseline_sha256
                        or ref!=risk_ref(report_sha256,baseline_sha256,intent.get('name'),intent.get('gates'))):
                    continue
                found.append(NamedRisk(event_type='user_confirmed',confirmation_event_id=event['event_id'],
                    name=intent['name'],gates=tuple(sorted(intent['gates'])),report_sha256=report_sha256,
                    baseline_sha256=baseline_sha256,ran=tuple(intent['ran']) if intent.get('ran') else None,
                    requests=tuple((item['id'],item.get('quote')) for item in intent['requests']) if intent.get('requests') else None))
            except (TypeError,ValueError,KeyError):
                continue   # a malformed or forged entry (for example one naming safety) is not a risk
        return tuple(found)
