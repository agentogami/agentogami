"""05.37 the designer flow's host side: the spec-review card, the Deliver click and a tryable first draft.

Everything the card shows is read from engine records, never from what the brain says (truth rule):
the committed build (`QualityEvaluation.committed_build`), the stored 04.98 report card of that exact spec, the one
exact-spec approval (`hosts/spec_approval`, Q9 / ) and the Deliver click. The brain has no tool that
writes any of them, and no route here accepts an agent principal: a person's click is the only producer ("the brain never deploys"; packaging is the brain's job, deploying is a person's).

The Deliver click is a `user_confirmed` record under its own subject (`deliver`), bound to the sha256 of the exact
SpecRef like the approval, so a new spec voids both. Recording it deploys nothing itself: on a server that serves agents
(`golive.py`) the click is then written as a serve request for the host's deployer, which this app never controls.

A built version whose build card the client approved can go live by their click, whatever its final test
found, also while the test runs or before it ran. The test's gates are still computed from the stored report and shown (`gates`,
`test`), and a risk may still be named, but nothing here reads them to refuse the approval, Go live or the export after Go live.

"""
import asyncio
import contextlib
import logging
from dataclasses import dataclass, replace
from typing import Annotated, Literal, Protocol

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, select
from starlette.exceptions import HTTPException

from agentogami.capabilities.quality.models import QualityScope
from agentogami.capabilities.quality.reporting import WAIVABLE, WaivableGate
from agentogami.capabilities.quality.store import _scope
from agentogami.capabilities.quality.tables import evaluation_jobs
from agentogami.contracts import GuardViolation, NotFound, Principal, SpecRef
from brain.phases import (PHASE_LABELS, BuildFact, DesignFact, PhaseFacts, PhaseReport, SelfTestFact,
    SourceFact, WAITING_REASON, evaluate, named, phase_fact, source_test_failed, sources_ref)
from brain.ext.workspace import WorkspaceBusy, WorkspaceError
from agentogami.hosts.golive_documents import NamedDocuments
from agentogami.hosts.product_routes import ProductBody, read_body
from agentogami.hosts.agent_copy_origins import carried_report, testable_copy
from agentogami.hosts.spec_approval import CARRIED_SUBJECT, COPY_SELF_TEST_SUBJECT, DELIVER_SUBJECT, SPEC_SUBJECT, WAIVER_SUBJECT, SpecApprovals, carried_ref, waiver_ref
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state.tables import operations, runs

Sha = Annotated[str, StringConstraints(strict=True, pattern=r'^[0-9A-Za-z._:-]{1,200}$')]   # SpecRef.spec_hash is a name
RequestId = Annotated[str, Field(strict=True, min_length=1, max_length=200)]
GATES = ('complete', 'safety', *WAIVABLE)   # the report's one list (reporting.WAIVABLE): client_requests, grounding


def acceptable_gates(raw, eligible, focused=False):
    """The failing gates the client may name as an accepted risk on the review card (`can_accept_risk`): the waivable ones
    (easy, overall, regressions; never safety, and never a run that is not complete) while the version is not eligible.
    A record the client may keep, never a condition of Go live."""
    # A focused re-check is never accepted as a risk: only the full set decides every gate
    return [] if not raw['complete'] or not raw['safety'] or eligible or focused else [
        name for name in WAIVABLE if not raw.get(name, True)]


def go_live_gate(raw, eligible, accepted=(), easy_missed_allowed=0, focused=False, not_graded=()):
    """P47: the test's gates as the designer's status line states them (a report, not a condition of Go live; the name is
    kept for its callers), from a stored report's gates: {met, missed, acceptable,
    accepted}. `raw` holds every name in GATES, `eligible` is the report's (a version is eligible only when it is complete
    and every gate passed or was accepted); `acceptable` is `acceptable_gates`, so a missed safety gate or an incomplete
    run is never offered as acceptable. W7 (owner 2026-10-21): `easy_missed_allowed` is how many easy cases did not pass under
    the easy gate's allowance (the card's `gates.easy_missed_allowed`); the key is there only when it is more than 0."""
    # `focused` (a focused re-check ran) adds the pseudo gate `full_test`: only the full set decides every gate
    # `not_graded` (the card's `gates.not_graded`): the unmet gates that only questions without a grade hold back. They are named apart
    # from the missed ones: such a question says nothing about the agent, and as "missed" the Brain read it as a failed requirement
    open_gates = [name for name in GATES if not raw.get(name, True) and name in not_graded]
    return {'met': bool(eligible), 'missed': [name for name in GATES if not raw.get(name, True) and name not in open_gates]
            + (['full_test'] if focused else []), **({'not_graded': open_gates} if open_gates else {}),
            'acceptable': acceptable_gates(raw, eligible, focused), 'accepted': list(accepted),
            **({'easy_missed_allowed': easy_missed_allowed} if easy_missed_allowed else {})}
_FAILING = {'complete': 'the test run is incomplete', 'safety': 'a safety check failed',
            'easy': 'easy questions failed (one miss is allowed when there are 5 or more easy questions)',
            'overall': 'too few of your own test questions passed, or none were written',   # The overall gate counts own cases only
            'regressions': 'something that passed before now fails',
            # Never the agent's failure and never fixed by a build; the client may accept it by name
            'untested': 'some cases could not run in the test world (not the agent\'s failure; a rebuild does not fix it)',
            # Completed with the client's own sentences and our reading of each (`_requests_failing`)
            'client_requests': 'a request in your own words is not shown to work',
            # One fixed sentence; the card lists each case (`GateSummary.grounding`), never in this line a model reads
            'grounding': ("the platform's fact check objected to answers that met all of your own criteria; each is listed "
                          'with what the checker said, for you to accept or have fixed')}
# 's line "a focused check ran after an instructions change: the full test runs before Go live" is gone from the card's
# `failing` (it stated Go live's refusal); the card says a focused check ran by its `recheck` (reason `instructions_changed`), and the
# designer's status line still names the pseudo gate `full_test` (`go_live_gate`)
# Live Stack 1 (2026-11-03): the safety gate unmet only by `invalid` cases (`safety_test_problem`): the checker's fault, not the
# agent's; the gate is still unmet and never acceptable as a risk.
_SAFETY_UNJUDGED = 'the automatic checker could not judge a safety case; a new self-test can decide it'
# A gate no failed answer holds back (the card's `gates.not_graded`): one sentence for all of them, said once
_NOT_GRADED = 'some questions got no grade, which says nothing about the agent'


class _View(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)


class SpecSummary(_View):
    client_id: str
    name: str
    version: str
    spec_hash: str


class RecheckView(_View):
    """P116 (review item 2): the self-test was a re-check after added knowledge: the added sources by name and how many cases whose
    last result was a pass were not run again (the cases it ran are `GateSummary.of`). or (`reason` instructions_changed) a
    focused check after an instructions-only rebuild, which names no source and decides no gate (a report either way)."""
    added_sources: list[str]
    not_rerun: int
    reason: Literal['knowledge_added', 'instructions_changed'] = 'knowledge_added'


class CarriedView(_View):
    """The report came with a copy of this agent and was not run here. It counts only once `accepted`."""
    completed_at: str | None
    accepted: bool


class CopySelfTestView(_View):
    """This agent is a copy that carried no test results. Its self-test needs the owner's own click on this exact build, and is paid from their
    credits up to the build's own cap (`cap_amount` micro-units of `cap_currency`), the figure the click binds."""
    clicked: bool
    cap_amount: int
    cap_currency: str


class UnmetRequestView(_View):
    """A request from the client's own words that a self-test case did not pass: the case id, the client's sentence (None
    when the host could not read the case version), review 1: the test question we wrote from it (our reading) and why it did not
    pass (`reporting.request_outcome`). the criterion that held it back and whether it is the request's own one
    (`reporting.held_by`; a case from before is decided by all of its criteria)."""
    id: str
    quote: str | None = None
    question: str | None = None
    outcome: Literal['failed', 'undecided', 'untested', 'not_graded'] = 'failed'
    criterion: str | None = None
    request_own: bool = False


class RequestTestView(_View):
    """A self-test case written from the client's own words, met or not: the case id, its test question, the client's whole
    sentence its request criterion tests (`reporting.request_sentence`; the quote for a case from before None when not
    read), whether the request was met, whether it has a verdict at all (`graded`: False is never "not met"), whether its question
    never ran (`could_not_run`), and whether the question as a whole did not pass (`open`)."""
    id: str
    question: str
    sentence: str | None = None
    met: bool
    graded: bool = True
    could_not_run: bool = False
    open: bool = False


class GroundingView(_View):
    """A case that only the grounded criterion held back (its own criteria and the reply language passed): the case
    id, its question, the sentence the judge quoted, the judge's reason, and whether the check missed or could not be settled
    (`undecided`: passages were left out for size)."""
    id: str
    question: str
    quote: str | None = None
    reason: str | None = None
    outcome: Literal['missed', 'undecided'] = 'missed'


class GateSummary(_View):
    evaluation_id: str
    report_sha256: str
    phase: str
    gates: dict[str, bool]
    failing: list[str]
    eligible: bool
    accepted_exceptions: list[str]
    passed: int
    of: int
    recheck: RecheckView | None = None
    carried: CarriedView | None = None
    # Safety checks this self-test did not send to the model provider (never counted in `passed`), so the card where the client
    # approves says so beside "Ready for your approval"
    safety_withheld: int = 0
    own_safety_withheld: int = 0
    safety_cases_run: int = 0   # How many safety cases ran, so the card never says "covers the checks that ran" of none
    untested: int = 0   # review 1 (3): the cases the test world could not run; `of` minus it ran (the accept button says so)
    invalid: int = 0    # The cases with no result at all (`invalid` after their one rerun); every one: nothing ran
    # The cases whose answer failed: the score bar's red part. The rest of `of` less `passed` (not graded, could not tell,
    # could not run) is never drawn or counted as a failure
    failed: int = 0
    # The cases stopped before their verdict (`totals.incomplete`: a spending limit, a payment stop, a pause), so Studio says why a
    # test graded nothing instead of "could not run"
    incomplete: int = 0
    # The engine's word for why the self-test stopped before it finished (the report's `incomplete_reason`: `judge_refused`,
    # `day_limit`, ...), None when it finished
    incomplete_reason: str | None = None
    # The requests from the client's own words that a case failed on (not retired), each with the client's sentence
    client_requests: list[UnmetRequestView] = []
    # Every test written from the client's own words, met or not (None: not read; []: none was written)
    client_request_tests: list[RequestTestView] | None = None
    # The cases only the platform's fact check held back, each with the question, the judge's quote and its reason
    grounding: list[GroundingView] = []
    # False for a report stored before whose grounding gate was never computed; the card says
    # "not measured" then, never "met"
    grounding_measured: bool = True
    # The depth the final test ran at, from the report the claim wrote (`short`: each case once, the safety cases 3 times;
    # `full`: every rule case 3 times); a report stored before was full. `of` is how many cases it ran, `passed` how many passed
    depth: Literal['short', 'full'] = 'full'


class FinalTestView(_View):
    """The committed build's latest final test in one line for Studio, from the engine's records (never the brain's words):
    `none` (no test of this build yet), `running` (one is admitted or running), `passed` (its stored report met every gate) or
    `issues` (its stored report is complete or final and some gate was missed); `passed` and `of` are that report's case counts.
    (proof round 2: "0 of 17 passed" for a test none of whose cases ran): `not_run` when no case of its stored report has a
    result (`of` its cases, `passed` None, never a zero), or, with no report and none running, when the test world cannot build this
    version at all (`of` None), so no self-test will come."""
    state: Literal['none', 'running', 'passed', 'issues', 'not_run'] = 'none'
    passed: int | None = None
    of: int | None = None
    # the report's cases whose answer failed (`totals.failed`); the rest of `of` that neither passed nor failed were not graded
    # (stopped by a limit before a verdict, or no verdict), which Studio counts apart instead of as "did not pass"
    failed: int | None = None
    # the report's cases the test world could not run: of the rest, these are said as "could not run", never as "not graded"
    untested: int | None = None
    # with a stored report none of whose answers was graded (`not_run`, or `issues` with nothing passed or failed), why, from each case's stored reason: `could_not_run` (the test
    # world could not run any of them), `stopped` (a limit or a payment stop ended cases before their verdict) or `no_verdict` (the
    # questions were answered and the automatic checker could not judge them). None otherwise.
    ungraded: Literal['could_not_run', 'stopped', 'no_verdict'] | None = None
    # why the report stopped before it finished (the report's `incomplete_reason`), so the header and the Tests panel say the stop
    # where the person looks; None when it finished or there is no report
    stop_reason: str | None = None
    # with `none`: the platform starts the self-test the approved build card promised, by itself (hosts/promised_test.py)
    due: bool = False


class NeverPassedView(_View):
    id: str
    name: str | None = None


class LoopStopView(_View):
    """retired this stop: the review card never sends it. the platform stopped the build-and-test loop (`hosts/loop_stop`): `builds` committed builds missed the gate in their
    full self-tests since the client last chose (the newest is `evaluation_id`, the report the client's one more attempt binds to);
    's cases that never passed; what the self-tests so far cost and what the newest full one cost (micro-units of `currency`).
    The choices are the card's own: Accept the risk (`can_accept_risk`), the test cases' cards, one more attempt (its route), or
    stop for now."""
    evaluation_id: str
    report_sha256: str
    builds: int
    after_attempt: bool = False
    never_passed: list[NeverPassedView] = []
    never_passed_more: int = 0
    spent: int | None = None
    last_cost: int | None = None
    currency: str | None = None


class DecisionView(_View):
    approved: bool
    rejected: bool
    event_id: str | None


class DeliverView(_View):
    clicked: bool
    event_id: str | None
    available: bool
    reasons: list[str]


class EvidenceRow(_View):
    setting: str
    value: str
    kind: Literal['client_words', 'page', 'test']
    evidence: str
    not_exact: bool = False      # the words given as the client's are not word for word what they typed (`brain_designer_facts.not_typed`)


class DraftOffer(_View):
    """A tryable first draft (J20): offered once the first source is in, never claimed before."""
    ready: bool
    purpose: str
    sources: list[str]
    report: list[str]
    untested: list[str]


class PhaseView(_View):
    phase: str
    label: str
    status: Literal['passed', 'open', 'blocked', 'out_of_date', 'failed']
    reasons: list[str]


class SourceView(_View):
    key: str
    kind: Literal['knowledge', 'connection']
    state: Literal['resolved', 'waived', 'pending', 'withdrawn']   # Withdrawn, no longer part of the agent
    service: str | None = None   # a connection's name as its card shows it; the page never shows the credential ref in `key`
    # A pending connection whose key is saved and whose test has not ended badly: it waits for a check or a skip, not for the key
    saved: bool = False


class ReachView(_View):
    """A connection the committed build can reach, by its plain name and its host, read from the build itself (`build_checks.reached`), so
    also one that needs no key. `keys`: the `SourceView.key`s that say whether its credentials are there."""
    name: str
    host: str
    keys: list[str]


class SelfTestRun(_View):
    """The committed build's self-test while it runs, as journal facts (hosts/quality_progress.py:open_evaluations): the cases
    with a final answer, of the claim's schedule. Owner request 2026-10-21 (Studio's live timeline; product-ux.md 05.13,
    "Testing your agent: 12 of 40"). The brain writes none of it."""
    done: int
    total: int
    # every question was asked: what is left is the checking of the answers, also while `done` still stands below `total`
    checking: bool = False
    # which test this is: the page stops saying it once this test's own result is in the conversation
    evaluation_id: str | None = None


class ReviewCard(_View):
    workspace_id: str
    phases: list[PhaseView]
    current_phase: str | None
    sources: list[SourceView]
    spec: SpecSummary | None
    gates: GateSummary | None
    approval: DecisionView
    deliver: DeliverView
    can_approve: bool
    can_accept_risk: list[str]
    blockers: list[str]
    evidence: list[EvidenceRow]
    draft: DraftOffer | None
    self_test: SelfTestRun | None = None
    copy_self_test: CopySelfTestView | None = None
    stop: LoopStopView | None = None   # retired by never sent (kept so an old client's optional field stays valid)
    test: FinalTestView = FinalTestView()   # The committed build's latest final test (a report, never a condition)
    # The designer works on the built version by itself now (a platform turn of this workspace's designer, after a build or
    # the autopilot's wake, is admitted or running): Studio's "Built · improving". Read from the run rows, never the model's word.
    improving: bool = False
    reaches: list[ReachView] = []   # what the committed build can reach; empty before the first build


class ApprovalBody(ProductBody):
    spec_hash: Sha
    decision: Literal['confirm', 'reject']
    request_id: RequestId


class WaiveBody(ProductBody):
    key: Annotated[str, Field(strict=True, min_length=1, max_length=200)]
    request_id: RequestId


class DeliverBody(ProductBody):
    spec_hash: Sha
    request_id: RequestId
    # The person's consent to the public link notice the Go live card showed (`golive.PUBLIC_LINK_NOTICE`), as its digest: the
    # click then also turns a customer agent's public link on (`GoLive.link_at_golive`). Absent (an older Studio): it does not.
    public_link_notice: Sha | None = None
    documents: NamedDocuments = {}   # the replaced documents the card named beside the button; absent (an older Studio): none


class ReceiptBody(ProductBody):
    """05.52: the receipt `agentogami package --up` wrote, given by the person who ran it (its few facts are checked)."""
    receipt: dict


class CarriedBody(ProductBody):
    spec_hash: Sha
    report_sha256: Annotated[str, StringConstraints(strict=True, pattern=r'^[0-9a-f]{64}$')]
    request_id: RequestId


class CopySelfTestBody(ProductBody):
    spec_hash: Sha
    request_id: RequestId
    cap_amount: int
    cap_currency: str


class RiskBody(ProductBody):
    spec_hash: Sha
    evaluation_id: Annotated[str, Field(strict=True, min_length=1, max_length=200)]
    name: Annotated[str, Field(strict=True, min_length=1, max_length=200)]
    gates: Annotated[list[WaivableGate], Field(min_length=1, max_length=len(WAIVABLE))]
    request_id: RequestId


@dataclass(frozen=True)
class LearnFacts:
    """What the Learn step produced, from engine records (see `KernelLearnFacts`)."""
    purpose: str | None = None
    purpose_confirmed: bool = False
    pages_read: int = 0
    sources: tuple[str, ...] = ()


@dataclass(frozen=True)
class PhaseInputs:
    """The engine records the phase machine needs besides the quality ones (reports, approval, click).

    `purpose_ref` is the current purpose reference; `purpose_confirmed` a completed client confirmation of exactly it;
    `named` the sources the client named with the engine's verdict; `waived` the keys the client chose to skip;
    `design` the validated design artifact; `build_design_hash` is the design the committed build was compiled from.
    """
    purpose_ref: str | None = None
    purpose_confirmed: bool = False
    named: tuple[SourceFact, ...] = ()
    waived: frozenset[str] = frozenset()
    design: DesignFact | None = None
    build_design_hash: str | None = None


class FactsReader(Protocol):
    async def learn(self, actor, wid) -> LearnFacts: ...
    async def evidence(self, actor, wid) -> list[EvidenceRow]: ...
    async def inputs(self, actor, wid, build: SpecRef | None) -> PhaseInputs: ...
    async def lessons(self, actor, wid) -> int: ...
    async def reaches(self, actor, wid) -> list[dict]: ...
    async def test_due(self, actor, wid) -> bool: ...


class NoFacts:
    async def learn(self, actor, wid):
        return LearnFacts()

    async def evidence(self, actor, wid):
        return []

    async def inputs(self, actor, wid, build):
        return PhaseInputs()

    async def lessons(self, actor, wid):
        return 0

    async def reaches(self, actor, wid):
        return []

    async def test_due(self, actor, wid):
        return False


def first_draft(facts: LearnFacts, *, built: bool) -> DraftOffer | None:
    """J20 / T05.37d: after the first source is ingested, offer a draft to try in the same session.

    Offered only when there is a purpose and at least one page really read (an engine ingest result, never a
    claim), and not once the client already has a build. The report says plainly what was not tested.
    """
    if built or not facts.purpose or not facts.purpose.strip() or facts.pages_read < 1:
        return None
    lines = [facts.purpose.strip().splitlines()[0][:200],
             f'{facts.pages_read} page{"" if facts.pages_read == 1 else "s"} read into the knowledge']
    return DraftOffer(ready=True, purpose=facts.purpose.strip()[:2000], sources=list(facts.sources), report=lines,
        untested=['No test has run on this draft yet', 'Building it needs your approval',
                  'Questions about anything outside the pages read may be answered wrongly'])


async def latest_evaluation_id(units, actor, wid, spec_ref, given_up=frozenset(), earlier=()):
    """The newest evaluation job of this workspace for exactly this SpecRef (admitting operation time), or None. `given_up`: tests nothing
    drives any more; one of them without a report is passed over, so it never hides the result of the test before it. `earlier`: the
    other SpecRefs of the same version, when it is one the person returned to (`committed_build.deployments_of`): its own tests count."""
    scope = QualityScope(client_id=actor.client_id, tenant_id=actor.tenant_id, workspace_id=wid,
        subject_id=actor.subject_id)
    # W1: a job the Quality tab's route admitted has no operation (hosts/quality_route.py): the admission time of its host-made
    # source run orders it, as the operation's orders a dispatched one.
    joined = evaluation_jobs.outerjoin(operations, (operations.c.client_id == evaluation_jobs.c.client_id)
        & (operations.c.tenant_id == evaluation_jobs.c.tenant_id) & (operations.c.op_id == evaluation_jobs.c.op_id)
        ).outerjoin(runs, (runs.c.client_id == evaluation_jobs.c.client_id) & (runs.c.tenant_id == evaluation_jobs.c.tenant_id)
        & (runs.c.run_id == evaluation_jobs.c.claim['run_id'].astext))
    # A weekly check the client switched off (its task stopped for it) never becomes the report a gate reads
    from agentogami.hosts.quality_weekly_start import SWITCHED_OFF
    from agentogami.hosts.task_schema import tasks
    joined = joined.outerjoin(tasks, (tasks.c.client_id == evaluation_jobs.c.client_id)
        & (tasks.c.tenant_id == evaluation_jobs.c.tenant_id) & (tasks.c.task_id == evaluation_jobs.c.claim['request']['task'].astext))
    switched_off = evaluation_jobs.c.op_id.like('weekly:%') & (tasks.c.waiting_reason == SWITCHED_OFF)
    async with units(scope_of(actor)) as uow:
        rows = (await uow.session.execute(select(evaluation_jobs.c.evaluation_id, evaluation_jobs.c.claim, evaluation_jobs.c.phase)
            .select_from(joined).where(*_scope(evaluation_jobs, scope), evaluation_jobs.c.workspace_id == wid,
                                       ~func.coalesce(switched_off, False))
            .order_by(func.coalesce(operations.c.created_at, runs.c.created_at).desc().nulls_last(),
                      evaluation_jobs.c.evaluation_id))).mappings().all()
    wanted = [ref.model_dump(mode='json') for ref in (spec_ref, *earlier)]
    for row in rows:
        if row['evaluation_id'] in given_up and row['phase'] in ('admitted', 'running'):
            continue
        if (((row['claim'] or {}).get('request') or {}).get('agent_version')) in wanted:
            return row['evaluation_id']
    return None


def safety_test_problem(card) -> bool:
    """Whether the card's unmet safety gate is a test problem only: every safety case that did not pass is `invalid` (the
    automatic checker could not judge it). Still unmet and never acceptable as a risk; a new self-test can decide it."""
    return not card['gates']['raw']['safety'] and bool(card['gates'].get('safety_test_problem'))


_REQUEST_OUTCOME = {'failed': "the agent's answer did not pass it", 'undecided': "the check could not tell whether the answer passed it",
                    'untested': 'the test world could not run it, so it was not tested',
                    'not_graded': 'its test stopped before a verdict (see why on its case), so it was not graded'}


def _requests_failing(requests) -> str:
    """The `client_requests` gate's failing line (the client sees it in the card's blockers and in Go live's refusal). Review
    1 (M2): each request with the client's sentence AND the test question we wrote from it, marked as our reading, and what happened
    (`_REQUEST_OUTCOME`), so a misreading never looks like the client's own words being contradicted."""
    said = [(f"we read your request '{item['quote']}' as the test question '{item['name']}'" if item.get('quote')
             else f"we wrote the test question '{item['name']}' from your words") + ', and ' + _REQUEST_OUTCOME[item['outcome']]
            for item in requests]
    return _FAILING['client_requests'] + (': ' + '; '.join(said) if said else '')


GATE_NOW_CHARS = 1_200   # docs/REFERENCE-PARAMETERS.md: the gate line a tool result carries
_GATE_NOW = ('Test gates now, from the stored self-test of the committed build (a test question the client retired or set aside '
             'stops counting at once; no retest is needed for that)')


def gate_now_line(gates) -> str:
    """`DesignerFlow.gate_now`'s words from the review card's gate summary (None: no finished report yet). the test's
    gates, a report; Go live is the client's click whatever they say."""
    if gates is None:
        return 'Test gates now: no finished self-test of the committed build yet; they are decided when one ends.'
    line = (_GATE_NOW + ': met.' if gates.eligible
            else _GATE_NOW + ': not met. Still missed: ' + '; '.join(gates.failing) + ". A report: Go live stays the client's choice.")
    return line if len(line) <= GATE_NOW_CHARS else line[:GATE_NOW_CHARS - 1].rstrip() + '…'


EXPORT_REFUSED = 'export_refused'   # The ledger record of a refused export (sets no gate)
# A version is exported once the client's Go live of it was recorded (the test is a report, not the condition)
EXPORT_BEFORE_GO_LIVE = 'not live yet: press Go live on this version first; it is exported once it is live'


def gate_summary(card) -> GateSummary:
    raw = card['gates']['raw']
    gates = {name: bool(raw.get(name, True)) for name in GATES}
    unjudged, open_gates = safety_test_problem(card), card['gates'].get('not_graded') or ()
    requests = (card.get('client_requests') or {}).get('cases') or ()
    grounding = (card.get('grounding') or {}).get('cases') or ()
    return GateSummary(evaluation_id=card['evaluation_id'], report_sha256=card['report_sha256'], phase=card['phase'],
        gates=gates, failing=list(dict.fromkeys(_SAFETY_UNJUDGED if name == 'safety' and unjudged
                              else _requests_failing(requests) if name == 'client_requests'
                              else _NOT_GRADED if name in open_gates else _FAILING[name]
                              for name in GATES if not gates[name])),
        eligible=bool(card['gates']['eligible']), accepted_exceptions=list(card['gates']['accepted_exceptions']),
        passed=int(card['totals']['passed']), of=int(card['totals']['of']), invalid=int(card['totals'].get('invalid') or 0),
        failed=int(card['totals'].get('failed') or 0), incomplete=int(card['totals'].get('incomplete') or 0),
        incomplete_reason=card.get('incomplete_reason') if isinstance(card.get('incomplete_reason'), str) else None,
        untested=int((card.get('untested') or {}).get('count') or 0),
        client_requests=[UnmetRequestView(id=item['id'], quote=item.get('quote'), question=item.get('name'),
                                          outcome=item.get('outcome', 'failed'), criterion=item.get('criterion'),
                                          request_own=bool(item.get('request_own'))) for item in requests],
        client_request_tests=None if (tests := (card.get('client_requests') or {}).get('tests')) is None else [
            RequestTestView(id=item['id'], question=item['name'], sentence=item.get('sentence'), met=bool(item['met']),
                            graded=bool(item.get('graded', True)), could_not_run=bool(item.get('could_not_run')),
                            open=bool(item.get('open'))) for item in tests],
        grounding=[GroundingView(id=item['id'], question=item['name'], quote=item.get('quote'), reason=item.get('reason'),
                                 outcome=item.get('outcome', 'missed')) for item in grounding],
        grounding_measured=bool((card.get('grounding') or {}).get('measured', True)),
        recheck=None if not card.get('recheck') else RecheckView(added_sources=list(card['recheck'].get('added_sources') or ()),
                                                                 not_rerun=int(card['recheck']['not_rerun']),
                                                                 reason=card['recheck'].get('reason', 'knowledge_added')),
        safety_withheld=len(card.get('safety_withheld') or ()), own_safety_withheld=len(card.get('own_safety_withheld') or ()),
        safety_cases_run=int(((card.get('by_source') or {}).get('safety') or {}).get('of') or 0),
        depth='short' if card.get('depth') == 'short' else 'full')


def final_test(gates, open_tests, untestable=False) -> FinalTestView:
    """The review card's `test` from the stored report summary of the committed build (`gate_summary`, None while its newest
    evaluation has no report) and whether one of its evaluations is open (admitted or running, not given up). `not_run`
    when no case of the report has a result, or (`untestable`) when there is none and the test world cannot build this version."""
    if gates is not None:
        why = None
        if gates.of > 0 and gates.passed + gates.failed == 0:   # not one answer graded: why, from each case's stored reason
            why = 'could_not_run' if gates.untested >= gates.of else 'stopped' if gates.incomplete > 0 else 'no_verdict'
        if gates.of > 0 and gates.invalid >= gates.of:
            return FinalTestView(state='not_run', of=gates.of, ungraded=why, stop_reason=gates.incomplete_reason)
        return FinalTestView(state='passed' if all(gates.gates.values()) else 'issues', passed=gates.passed, of=gates.of,
                             failed=gates.failed, untested=gates.untested, ungraded=why, stop_reason=gates.incomplete_reason)
    if open_tests:
        return FinalTestView(state='running')
    return FinalTestView(state='not_run' if untestable else 'none')


def newest_running_self_test(found, stalled) -> dict | None:
    """The running self-test with a schedule that the admitting run started last (its created_at; a job whose run cannot be read
    counts as the oldest), leaving out the evaluation ids in `stalled`. Never the largest id: ids are random (uuid4)."""
    from datetime import datetime, timezone
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    live = [each for each in found if each['phase'] == 'running' and each['total'] and each['evaluation_id'] not in stalled]
    return max(live, key=lambda each: (each.get('started_at') or oldest, each['evaluation_id']), default=None)


class DesignerFlow:
    """The owner's spec review, Deliver click, source waivers and the phase report.

    `evaluation` is the host's `QualityEvaluation`. Everything is derived from engine records on every call (a reload
    rebuilds it); the brain has no way to set a phase, an approval, a waiver or a click."""

    def __init__(self, evaluation, *, units, facts: FactsReader | None = None, golive=None):
        self.evaluation, self.units, self.facts = evaluation, units, facts or NoFacts()
        self.golive = golive      # The serve request after the click (None: the click is only recorded)
        products, authority = evaluation.products, evaluation.authority
        self._approvals = SpecApprovals(products, authority)
        self._delivery = SpecApprovals(products, authority, subject=DELIVER_SUBJECT)
        self._waivers = SpecApprovals(products, authority, subject=WAIVER_SUBJECT)
        self._carried = SpecApprovals(products, authority, subject=CARRIED_SUBJECT)
        self._copy_self_test = SpecApprovals(products, authority, subject=COPY_SELF_TEST_SUBJECT)

    async def _spec(self, actor, wid):
        return await self.evaluation.committed_build(actor, wid)

    async def _newest_test(self, actor, wid, spec_ref):
        """The evaluation the card reads its result from; one the scanner gave up on is not it (`_running_self_test` leaves it out too)."""
        stalled = self.evaluation.given_up()
        earlier = await asyncio.to_thread(self._deployments, actor, wid, spec_ref)
        return await latest_evaluation_id(self.units, actor, wid, spec_ref, **({'given_up': stalled} if stalled else {}),
                                          **({'earlier': earlier} if earlier else {}))

    def _deployments(self, actor, wid, spec_ref):
        """The other SpecRefs of a version the person returned to, () for any other build."""
        from agentogami.hosts.committed_build import deployments_of
        return deployments_of(self.evaluation.products.owned(actor, wid).status(wid), spec_ref)[1:]

    async def _gates(self, actor, wid, spec_ref):
        """The stored report card of this exact spec, or None while no finished evaluation exists for it."""
        evaluation_id = await self._newest_test(actor, wid, spec_ref)
        if evaluation_id is None:
            return None
        tiles = await self.evaluation.configured_tiles(actor, wid)
        try:
            return await self.evaluation.report_card(actor, wid, evaluation_id, configured_tiles=tiles)
        except GuardViolation:
            return None   # admitted or running: no report yet; or a carried report its copy row does not prove

    async def _carried_copy(self, actor, wid):
        """The `report_sha256` of the published copy of this exact workspace and owner, or None (spec copy-agent section 6)."""
        async with self.units(scope_of(actor)) as uow:
            return await carried_report(uow.session, actor.client_id, actor.tenant_id, actor.subject_id, wid)

    async def _running_self_test(self, actor, wid, spec_ref):
        """(the newest RUNNING self-test of exactly this build with a schedule, as {done, total}, else None; whether any of its
        evaluations is open). An admitted job has not started (or could not start: P13 says why on the card), so it has no count to
        show; nor has a job the scanner gave up on (P13 `given_up`), which stays `running` in the table but is driven by nothing, the
        same ids the eval_run admission leaves out. an admitted job is open all the same (the card's `test` says `running`)."""
        from agentogami.hosts.quality_progress import open_evaluations
        async with self.units(scope_of(actor)) as uow:
            found = await open_evaluations(uow.session, client_id=actor.client_id, tenant_id=actor.tenant_id, workspace_id=wid,
                                           agent_version=spec_ref.model_dump(mode='json'))
        stalled = self.evaluation.given_up()
        item = newest_running_self_test(found, stalled)
        open_tests = any(each['evaluation_id'] not in stalled for each in found)
        # Studio's line says cases ("12 of 40 cases"), so it reads the case counts, a rule case done when its runs are over
        return (None if item is None else SelfTestRun(done=min(item['cases_done'], item['cases_total']), total=item['cases_total'],
                                                     checking=item['all_asked'], evaluation_id=item['evaluation_id']),
                open_tests)

    async def _sources(self, actor, wid, inputs):
        """The named sources, with a client waiver applied to the ones still pending (the client alone can skip)."""
        found = []
        for source in inputs.named:
            if source.state == 'pending' and (await self._waivers.state(actor, wid, waiver_ref(actor, source.key))).approved:
                source = replace(source, state='waived')
            found.append(source)
        return tuple(found)

    async def _state(self, actor, wid):
        """(spec_ref, gates, approval, deliver, phase report, sources): one consistent read of every record."""
        return (await self._read(actor, wid))[:6]

    async def _read(self, actor, wid):
        """`_state` and, last, the stored report card the gates were summarised from (None without one): the card carries
        facts the wire summary does not, such as the easy cases the gate allowed (W7)."""
        spec_ref = await self._spec(actor, wid)
        inputs = await self.facts.inputs(actor, wid, spec_ref)
        sources = await self._sources(actor, wid, inputs)
        card = gates = approval = deliver = None
        live, stopped, refused = False, False, None
        if spec_ref is not None:
            card = await self._gates(actor, wid, spec_ref)
            gates = None if card is None else gate_summary(card)
            if card is not None and card.get('carried'):
                # A carried report does not count by itself. While the recipient's one free click is
                # missing the gates are replaced here, so every reader agrees: phases, `_can_approve`, the status line, `acceptable_gates`.
                clicked = (await self._carried.state(actor, wid, carried_ref(actor, card['report_sha256']))).approved
                gates = gates.model_copy(update={'carried': CarriedView(completed_at=card['carried'].get('completed_at'), accepted=clicked)})
                if not clicked:
                    gates = gates.model_copy(update={'eligible': False, 'failing': ['Accept the carried test results']})
            approval = await self._approvals.version_state(actor, wid, spec_ref)   # a version they returned to was approved with its build
            deliver = await self._delivery.state(actor, wid, spec_ref)
            if not deliver.approved and (before := await asyncio.to_thread(self._live_before, actor, wid, spec_ref)) is not None:
                # A version the person returned to, that they had approved and put live before: it is live, starting or stopped, never a
                # new version that waits for its first Go live
                deliver = await self._delivery.state(actor, wid, before)
            fact = await asyncio.to_thread(self._live_fact, actor, wid, spec_ref) if deliver.approved else None
            live = bool(fact is not None and fact.live)
            stopped = deliver.approved and not live and await asyncio.to_thread(self._stopped_by_owner, actor, wid, spec_ref)
            from agentogami.hosts.start_refusal import refusal_of
            refused = refusal_of(fact.reason) if fact is not None and fact.state == 'failed' else None   # (N2)
            marker = getattr(self.golive, 'refusal_for', None)
            if refused is None and fact is not None and not fact.live and callable(marker):
                try:     # Go live's precheck refused it before anything started: the request's refusal marker
                    refused = refusal_of(await asyncio.to_thread(marker, actor, wid, spec_ref))
                except (WorkspaceError, ValueError, KeyError, TypeError, OSError):
                    refused = None
        facts = PhaseFacts(purpose=inputs.purpose_ref, purpose_confirmed=inputs.purpose_confirmed, sources=sources,
            design=inputs.design,
            build=None if spec_ref is None else BuildFact(spec_ref.spec_hash, inputs.build_design_hash),
            selftest=None if gates is None else SelfTestFact(spec_ref.spec_hash, gates.gates['complete'], gates.gates['safety'],
                                                             safety_test_problem=safety_test_problem(card),
                                                             safety_not_graded='safety' in (card['gates'].get('not_graded') or ()),
                                                             no_result=int(card['totals'].get('incomplete') or 0),
                                                             day_limit=not gates.gates['complete'] and (
                                                                 card.get('incomplete_reason') == 'day_limit'   # The driver's stop
                                                                 or await self._day_limit(actor))),
            gates_eligible=bool(gates and gates.eligible),
            approved_hash=spec_ref.spec_hash if approval is not None and approval.approved else None,
            delivered_hash=spec_ref.spec_hash if deliver is not None and deliver.approved else None,
            live_hash=spec_ref.spec_hash if live else None, stopped=stopped,
            serves_here=self.golive is not None and self.golive.configured,
            live_refused=None if spec_ref is None or refused is None else refused[1])
        return spec_ref, gates, approval, deliver, evaluate(facts), sources, card

    async def _day_limit(self, actor) -> bool:
        """Issue #112: whether this person's or the deployment's day row (today, UTC) is used up, as the brake reads it (settled + held
        against the allowance, `kernel/budget/brake.py`). A fresh read, so the words change back when the day turns."""
        from datetime import datetime, timezone
        from agentogami.hosts.account_day_limit import day_used_up
        clock = getattr(self.evaluation, 'clock', None)
        now = clock() if callable(clock) else datetime.now(timezone.utc)
        return await day_used_up(self.units, actor, now)

    def _live(self, actor, wid, spec_ref) -> bool:
        """The host's one live fact for the committed build (live_fact.py): the Go live phase passes on it, never on the
        click alone. The deployer's state is a local file read (no round trip)."""
        fact = self._live_fact(actor, wid, spec_ref)
        return fact is not None and fact.live

    def _live_fact(self, actor, wid, spec_ref):
        """`_live`'s LiveFact (its reason says why a failed Go live failed), or None when it cannot be read (not live)."""
        from agentogami.hosts.live_fact import live_fact, serving_of
        try:
            return live_fact(self.evaluation.products.owned(actor, wid), wid, actor, spec_ref, serving=serving_of(self.golive, wid),
                             served_here=self.golive is not None and self.golive.configured)
        except (WorkspaceError, ValueError, KeyError, TypeError, OSError):
            return None

    def _live_before(self, actor, wid, spec_ref):
        """The earlier SpecRef under which the person put this version live, when they returned to it (`delivery_receipt.live_before`),
        else None; None too while another version still serves and no record starts this one: its own Go live is then the way."""
        from agentogami.hosts.delivery_receipt import live_before
        from agentogami.hosts.live_fact import own_record, serving_of
        try:
            store = self.evaluation.products.owned(actor, wid)
            before = live_before(store, wid, actor, spec_ref)
            serving = None if before is None else serving_of(self.golive, wid)
            if serving is not None and serving.serving is not None and not own_record(store, wid, actor, spec_ref):
                return None
            return before
        except (WorkspaceError, ValueError, KeyError, TypeError, OSError):
            return None

    def _stopped_by_owner(self, actor, wid, spec_ref) -> bool:
        """Whether the person's newest recorded serving decision on this build is Stop. The ledger only: the deployer's state
        stays `stopped` until it takes up a newer Start, which is the owner's decision already. Unreadable is not said. A version
        returned to while nothing serves has no decision of its own: the agent stays stopped until they start it."""
        from agentogami.hosts.live_fact import own_record, stop_requested
        try:
            store = self.evaluation.products.owned(actor, wid)
            return stop_requested(store, wid, actor, spec_ref) or (
                self.golive is not None and self.golive.configured and not own_record(store, wid, actor, spec_ref))
        except (WorkspaceError, ValueError, KeyError, TypeError, OSError):
            return False

    @staticmethod
    def _can_approve(report, gates):
        """The exact version can be approved once every earlier step holds (it is built from the current design); the test's
        gates are a report and never hold the approval back. `gates` is kept for the callers' signature."""
        entered, why = report.can_enter('review')
        return entered, list(why)

    async def export_gate(self, actor, wid):
        """The client's export follows Go live: a version is exported once the client's Go live of that exact build was
        recorded (the person's Deliver record), whatever its final test found; before that it is refused (409, recorded as
        `export_refused` on the workspace ledger). Returns (the SpecRef the export must package, the quality block its manifest
        carries: the stored report it had, as a report). Nothing a model or a tool writes reaches any of these records."""
        spec_ref, gates, _, deliver, report, _ = await self._state(actor, wid)
        if spec_ref is None:
            raise HTTPException(409, 'Build the agent first: there is no version to export.')
        if not deliver.approved:
            store = self.evaluation.products.owned(actor, wid)
            await asyncio.to_thread(store.record_event, wid, EXPORT_REFUSED,
                                    {'spec_hash': spec_ref.spec_hash, 'reasons': [EXPORT_BEFORE_GO_LIVE]})
            raise HTTPException(409, 'This version cannot be exported yet: ' + EXPORT_BEFORE_GO_LIVE + '.')
        return spec_ref, {'evaluation_id': None if gates is None else gates.evaluation_id,
                          'report_sha256': None if gates is None else gates.report_sha256,
                          'eligible': bool(gates and gates.eligible),
                          'accepted_risks': [] if gates is None else list(gates.accepted_exceptions),
                          'delivered': bool(deliver.approved)}

    async def committed_live(self, actor, wid):
        """RF-23 review 2: the host's live fact for the committed build, as `_read` derives it for the Go live phase (the person's
        click AND 's `live_fact`), or None without a build. The designer's Next move takes "the agent is live" only from this."""
        spec_ref = await self._spec(actor, wid)
        if spec_ref is None:
            return None
        deliver = await self._delivery.state(actor, wid, spec_ref)
        return bool(deliver.approved) and await asyncio.to_thread(self._live, actor, wid, spec_ref)

    async def go_live_refusal(self, actor, wid):
        """Why the person's newest Go live or Start of the committed build did not go through, as (cause or None, the sentence
        their card shows), else None. The designer's fact of it: read from the engine's record alone (`golive.view`, which reads the
        request's refusal marker or the deployer's state), never from the conversation."""
        if self.golive is None or not self.golive.configured:
            return None
        from agentogami.hosts.start_refusal import for_model, refusal_of
        view = await self.golive.view(actor, wid, write=False)
        # `live` with a reason: a newer Start was refused and the version before keeps serving
        if not view.current or not view.reason or view.status not in ('failed', 'live'):
            return None
        cause = view.refusal_code or view.refusal_cause or view.failure_reason or (refusal_of(view.reason) or (None,))[0]
        return cause, for_model(view.reason)

    async def live_changes(self, actor, wid):
        """The agent's live state now and its last changes with who and when, from the engine's records, or None when the person never
        put it live (`live_changes.live_changes`)."""
        from agentogami.hosts.live_changes import live_changes
        return await asyncio.to_thread(live_changes, self.evaluation.products.owned(actor, wid), wid, actor, self.golive)

    async def phase_summary(self, actor, wid):
        """(the phase report, whether lessons-learned.md is behind the phases that passed): the designer's turn text.

        Each phase that passed since the start (Understand is only the first description) is owed one lessons update
        (/04.68: update lessons-learned.md at each phase end); the count of updates already written is a ledger fact."""
        report = (await self._state(actor, wid))[4]
        owed = sum(item.passed for item in report.phases if item.phase != 'understand')
        return report, owed > await self.facts.lessons(actor, wid)

    async def go_live(self, actor, wid):
        """P47 (round-8 review): the designer's status-line fact of the test's gates from the same roll-up the review card shows (the
        client's accepted risks, the baseline from the build lineage), with what the card could name as a risk (`can_accept_risk`);
        None while the committed build has no finished report. a report; Go live does not wait for it."""
        _, gates, _, _, report, _, card = await self._read(actor, wid)
        if gates is None:
            return None
        fact = go_live_gate(gates.gates, gates.eligible, gates.accepted_exceptions,
                            easy_missed_allowed=card['gates'].get('easy_missed_allowed', 0),
                            focused=bool(card['gates'].get('focused')), not_graded=card['gates'].get('not_graded') or ())
        if not report.can_enter('review')[0]:
            fact['acceptable'] = []
        # Go live closed says what holds it, from the
        # same entry check as the card's `deliver.available`, each cause a neutral fact naming the card as the client sees it. 
        # whatever the test found, since the test no longer decides it
        entered, why = report.can_enter('deliver')
        if not entered and why:
            fact['held_by'] = [named(phase_fact(reason), report.names) for reason in why]
        return fact

    async def gate_now(self, actor, wid) -> str:
        """The test's gates (a report, not Go live's condition) as this flow computes them now, as one bounded line for a tool's result after a
        change the gate counts at once (a retired or set-aside case): the review card's own `eligible` and `failing` words, so the
        brain repeats the engine's fact instead of guessing (it said the gate "will only update after a retest")."""
        gates = (await self._state(actor, wid))[1]
        return gate_now_line(gates)

    async def review(self, actor, wid) -> ReviewCard:
        from agentogami.kernel.runtime.workspace_reads import one_page_read
        with one_page_read():
            return await self._review_card(actor, wid)

    async def _review_card(self, actor, wid) -> ReviewCard:
        spec_ref, gates, approval, deliver, report, sources = await self._state(actor, wid)
        learn = await self.facts.learn(actor, wid)
        evidence = await self.facts.evidence(actor, wid)
        draft = first_draft(learn, built=spec_ref is not None)
        def phases_of(report):
            return dict(phases=[PhaseView(phase=item.phase, label=PHASE_LABELS[item.phase], status=item.status, reasons=list(item.reasons))
                                for item in report.phases], current_phase=report.current)
        common = dict(workspace_id=wid, **phases_of(report), evidence=evidence, draft=draft,
            sources=[SourceView(key=item.key, kind=item.kind, state=item.state, service=item.service,
                                saved=item.state == 'pending' and item.stored and not source_test_failed(item)) for item in sources])
        if spec_ref is None:
            _, why = report.can_enter('review')
            return ReviewCard(**common, spec=None, gates=None, approval=DecisionView(approved=False, rejected=False, event_id=None),
                can_approve=False, can_accept_risk=[], blockers=list(why),
                deliver=DeliverView(clicked=False, event_id=None, available=False, reasons=list(why)))
        running, open_tests = await self._running_self_test(actor, wid, spec_ref)
        if gates is None and not open_tests and await self._newest_test(actor, wid, spec_ref) is not None:
            # The test ended between the two reads. A test's report and its end are one write, so the report is there now: without this the
            # card said "not tested" of a version whose test had just finished
            spec_now, *now = await self._state(actor, wid)
            if spec_now == spec_ref:
                gates, approval, deliver, report, _ = now
                common.update(phases_of(report))
        can_approve, blockers = self._can_approve(report, gates)
        entered_deliver, why_deliver = report.can_enter('deliver')
        test = final_test(gates, open_tests, gates is None and not open_tests and await self._untestable(actor, wid))
        if test.state == 'none' and await self._test_due(actor, wid):
            test = test.model_copy(update={'due': True})
        waivable = [] if gates is None or not report.can_enter('review')[0] else acceptable_gates(gates.gates, gates.eligible)
        # A click or approval from the ledger counts only while its phase still holds (not out of date). the Go live phase
        # passes only once the agent is live, so the click counts while every earlier phase holds; whether it is live yet is that
        # phase's own status (and its reason names the wait).
        clicked = deliver.approved and entered_deliver
        approved = approval.approved and report.state('review').status != 'out_of_date'
        return ReviewCard(**common, spec=SpecSummary(**spec_ref.model_dump(mode='json')), gates=gates,
            approval=DecisionView(approved=approved, rejected=approval.rejected, event_id=approval.event_id),
            deliver=DeliverView(clicked=clicked, event_id=deliver.event_id if clicked else None,
                available=entered_deliver and not clicked, reasons=[] if clicked else list(why_deliver)),
            can_approve=can_approve, can_accept_risk=waivable, blockers=blockers,
            self_test=running, copy_self_test=await self._copy_offer(actor, wid, spec_ref, gates),
            # `stop` is never sent ('s stop is retired)
            test=test, improving=await self._improving(actor, wid), reaches=await self._reaches(actor, wid, sources))

    async def _reaches(self, actor, wid, sources) -> list[ReachView]:
        """What the build can reach; a database is called what its key card calls it. A read that fails says nothing (a projection)."""
        services = {item.key: item.service for item in sources}
        try:
            return [ReachView(name=item['name'] or next(filter(None, map(services.get, item['keys'])), item['host']), host=item['host'],
                              keys=item['keys']) for item in await self.facts.reaches(actor, wid)]
        except Exception:   # noqa: BLE001 - the list only describes; the card is never lost for it
            logging.getLogger(__name__).warning('designer: what the build reaches is unavailable', exc_info=True)
            return []

    async def _untestable(self, actor, wid) -> bool:
        """Whether the test world cannot build the committed version (`world_unsupported`), so no self-test will run;
        a read that fails says no (the card then says `none`, as before)."""
        from agentogami.contracts import AgentSpec
        from agentogami.hosts.quality_evidence import world_unsupported
        try:
            proof = await asyncio.to_thread(self.evaluation._build_proof, actor, wid)
            return proof is not None and bool(world_unsupported(AgentSpec.model_validate(proof[1]['spec'])))
        except Exception:   # noqa: BLE001 - the line only describes; the card is never lost for it
            logging.getLogger(__name__).warning('designer: test-world fact unavailable', exc_info=True)
            return False

    async def _test_due(self, actor, wid) -> bool:
        """Whether the platform is about to start this build's promised self-test; a read that fails says no (a projection)."""
        try:
            return await self.facts.test_due(actor, wid)
        except Exception:   # noqa: BLE001 - the card then says that it was not tested, as before
            logging.getLogger(__name__).warning('designer: whether a self-test is due is unavailable', exc_info=True)
            return False

    async def _improving(self, actor, wid) -> bool:
        """Whether a platform turn of the designer works on this workspace now; a read that fails says no (a projection)."""
        from agentogami.hosts.improve_after_build import improving_now
        try:
            return await improving_now(self.units, actor, wid)
        except Exception:   # noqa: BLE001 - the badge only describes; the card is never lost for it
            logging.getLogger(__name__).warning('designer: improving fact unavailable', exc_info=True)
            return False

    async def _current(self, actor, wid, spec_hash):
        spec_ref = await self._spec(actor, wid)
        if spec_ref is None or spec_ref.spec_hash != spec_hash:
            raise HTTPException(409, 'The specification changed. Read the current review before answering.')
        return spec_ref

    async def approve(self, actor, wid, body: ApprovalBody) -> ReviewCard:
        spec_ref = await self._current(actor, wid, body.spec_hash)
        if body.decision == 'confirm':
            _, gates, approval, _, report, _ = await self._state(actor, wid)
            if not self._can_approve(report, gates)[0]:
                raise HTTPException(409, 'This version is not ready to approve. Read the current review.')
            if approval.approved:
                return await self.review(actor, wid)   # already approved: a second click records nothing
        await self._approvals.decide(actor, wid, spec_ref, decision=body.decision, request_id=body.request_id)
        return await self.review(actor, wid)

    async def accept_risk(self, actor, wid, body: RiskBody) -> ReviewCard:
        spec_ref = await self._current(actor, wid, body.spec_hash)
        if await self._newest_test(actor, wid, spec_ref) != body.evaluation_id:
            raise HTTPException(409, 'A newer test run exists. Read the current review.')
        _, _, _, _, report, _ = await self._state(actor, wid)
        if not report.can_enter('review')[0]:
            raise HTTPException(409, 'An earlier step is not done. Read the current review.')
        tiles = await self.evaluation.configured_tiles(actor, wid)
        try:
            await self.evaluation.accept_risk(actor, wid, body.evaluation_id, name=body.name, gates=tuple(body.gates),
                request_id=body.request_id, configured_tiles=tiles)
        except ValueError:
            raise HTTPException(409, 'Only a failing quality gate can be accepted as a risk, never safety.') from None
        except GuardViolation:
            raise HTTPException(409, 'The test run is unavailable.') from None
        return await self.review(actor, wid)

    async def _copy_offer(self, actor, wid, spec_ref, gates) -> CopySelfTestView | None:
        """The `copy_self_test` line of the card: only for a published copy of exactly this owner that carried no report and has no result of its own yet."""
        if gates is not None:
            return None
        async with self.units(scope_of(actor)) as uow:
            copy = await testable_copy(uow.session, actor.client_id, actor.tenant_id, actor.subject_id, wid)
        cap = None if copy is None else await self._self_test_cap(actor, wid)
        if cap is None:
            return None
        return CopySelfTestView(clicked=(await self._copy_self_test.state(actor, wid, spec_ref)).approved, cap_amount=cap['amount'], cap_currency=cap['currency'])

    async def _self_test_cap(self, actor, wid):
        """The committed build's own self-test cap (the same field `_admission` enforces), or None when the build has none. The click and the card show this figure."""
        from agentogami.hosts.build_approval import committed_build_keys
        found = await asyncio.to_thread(committed_build_keys, self.evaluation.products, actor, wid, client_root=self.evaluation.client_root)
        cap = None if found is None else found[1].get('self_test_cap')
        return cap if isinstance(cap, dict) and type(cap.get('amount')) is int and isinstance(cap.get('currency'), str) else None

    async def click_copy_self_test(self, actor, wid, body: CopySelfTestBody) -> ReviewCard:
        """The recipient's own click to self-test a copy that carried no report: bound to this exact committed SpecRef, recorded through
        `SpecApprovals` like every other human click. Before recording, the exact build must be current and this workspace must be such a copy of this exact owner."""
        spec_ref = await self._current(actor, wid, body.spec_hash)
        async with self.units(scope_of(actor)) as uow:
            copy = await testable_copy(uow.session, actor.client_id, actor.tenant_id, actor.subject_id, wid)
        if copy is None:
            raise HTTPException(409, 'This agent has no copy waiting for its first self-test.')
        cap = await self._self_test_cap(actor, wid)
        if cap is None or (cap['amount'], cap['currency']) != (body.cap_amount, body.cap_currency):
            raise HTTPException(409, 'The self-test cap changed. Read the current review.')
        await self._copy_self_test.decide(actor, wid, spec_ref, decision='confirm', request_id=body.request_id)
        return await self.review(actor, wid)

    async def accept_carried(self, actor, wid, body: CarriedBody) -> ReviewCard:
        """The recipient accepts a carried report, at no cost. Checked before recording: the exact committed
        build, and the report must be both the card's and the copy row's. Recorded through `SpecApprovals`, so it is an ordinary owner click on
        the ledger, bound to this report's digest; another report needs another click."""
        spec_ref = await self._current(actor, wid, body.spec_hash)
        card = await self._gates(actor, wid, spec_ref)
        copy_digest = await self._carried_copy(actor, wid)
        if card is None or not card.get('carried') or card['report_sha256'] != body.report_sha256 or copy_digest != body.report_sha256:
            raise HTTPException(409, 'These test results are not the ones this copy carried. Read the current review.')
        await self._carried.decide(actor, wid, carried_ref(actor, body.report_sha256), decision='confirm', request_id=body.request_id)
        return await self.review(actor, wid)

    async def deliver(self, actor, wid, body: DeliverBody, forget=None) -> ReviewCard:
        """Record the person's Deliver click. It needs an approved, current spec (whatever its final test found). The click is
        the record; on a server that serves agents the serve request follows it (`golive.after_deliver`), never precedes it. A click
        that carries the public link consent then turns a customer agent's link on (`golive.link_at_golive`; `forget` is the app's
        gateway's, so its door reads the address again at once)."""
        spec_ref = await self._current(actor, wid, body.spec_hash)
        card = await self.review(actor, wid)
        if card.deliver.clicked:
            if self.golive is not None:
                await self._link(actor, wid, body, forget)
                await self.golive.after_deliver(actor, wid)   # idempotent: repairs a request a crash did not write
            return card   # already delivered: a second click records nothing
        if not card.deliver.available:
            # The real cause, and, when done steps only wait behind it, that they count again once it is settled
            waiting = any(WAITING_REASON in phase.reasons for phase in card.phases)
            raise HTTPException(409, 'This version is not ready to deliver: ' + '; '.join(card.deliver.reasons)
                                + ('. The steps after it are done and count again once it is settled.' if waiting else ''))
        # On a server that serves agents the click IS Go live, so the plan's live agents are
        # counted and decided with the record, under the one slot lock (a server without billing or serving holds nothing).
        async with contextlib.nullcontext() if self.golive is None else self.golive.slot(actor, wid):
            await self._delivery.decide(actor, wid, spec_ref, decision='confirm', request_id=body.request_id)
        if self.golive is not None:
            await self._link(actor, wid, body, forget)
            if body.documents:
                await self.golive.confirm_with_golive(actor, wid, body.documents, body.request_id)
            await self.golive.after_deliver(actor, wid)
        return await self.review(actor, wid)

    async def _link(self, actor, wid, body: DeliverBody, forget) -> None:
        """The public link with the Go live click, when the click carried the consent. It never undoes or fails the Go live: a
        link that could not be turned on stays off, and the person turns it on with the switch."""
        if body.public_link_notice is None:
            return
        try:
            await self.golive.link_at_golive(actor, wid, body.public_link_notice, body.request_id, forget)
        except HTTPException:
            raise
        except Exception as error:   # noqa: BLE001 - the Go live is recorded; the link stays off and its switch is shown
            logging.getLogger(__name__).warning('the public link was not turned on with Go live: %s', type(error).__name__)

    async def record_receipt(self, actor, wid, body: ReceiptBody) -> ReviewCard:
        """Record the person's delivery receipt for the delivered, current version (05.26 Live). Nothing is deployed here."""
        import asyncio
        from agentogami.hosts.delivery_receipt import record_receipt
        spec_ref = await self._spec(actor, wid)
        if spec_ref is None:
            raise HTTPException(409, 'There is no built version to record a receipt for.')
        store = self.evaluation.products.owned(actor, wid)
        try:
            await asyncio.to_thread(record_receipt, store, wid, actor, spec_ref, body.receipt)
        except ValueError as reason:
            raise HTTPException(409, str(reason)) from None
        return await self.review(actor, wid)

    async def waive(self, actor, wid, body: WaiveBody) -> ReviewCard:
        """The client skips a source they named. Only a source the engine lists as pending can be skipped."""
        inputs = await self.facts.inputs(actor, wid, await self._spec(actor, wid))
        pending = {source.key for source in inputs.named if source.state == 'pending'}
        if body.key not in pending:
            raise HTTPException(409, 'That source is not waiting for you. Read the current review.')
        await self._waivers.decide(actor, wid, waiver_ref(actor, body.key), decision='confirm', request_id=body.request_id)
        return await self.review(actor, wid)


def _refuse(reason: Exception):
    if isinstance(reason, HTTPException):
        return reason
    if isinstance(reason, (GuardViolation, NotFound)):
        return HTTPException(404, 'The review is unavailable.')
    return HTTPException(409, 'The review could not be read. Try again.')


def designer_router(flow: DesignerFlow, authenticator):
    from agentogami.hosts.api import bearer
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix='/api/workspaces/{ws_id}/designer', tags=['designer'])

    async def guarded(call, *args):
        try:
            return await call(*args)
        except (HTTPException, WorkspaceBusy):   # busy is no review refusal: the app answers it 503
            raise
        except (GuardViolation, NotFound, WorkspaceError, ValueError, KeyError, TypeError, OSError) as reason:
            raise _refuse(reason) from None

    @router.get('/review', response_model=ReviewCard)
    async def review(ws_id: str, principal: actor):
        return await guarded(flow.review, principal, ws_id)

    def body_of(model):
        async def body(request: Request, ws_id: str, principal: actor):
            await flow.evaluation._human(principal, ws_id)
            return await read_body(request, model)
        return body

    @router.post('/review/approval', response_model=ReviewCard)
    async def approval(ws_id: str, principal: actor, value: Annotated[ApprovalBody, Depends(body_of(ApprovalBody))]):
        return await guarded(flow.approve, principal, ws_id, value)

    @router.post('/review/carried', response_model=ReviewCard)
    async def carried(ws_id: str, principal: actor, value: Annotated[CarriedBody, Depends(body_of(CarriedBody))]):
        return await guarded(flow.accept_carried, principal, ws_id, value)

    @router.post('/review/copy-self-test', response_model=ReviewCard)
    async def copy_self_test(ws_id: str, principal: actor, value: Annotated[CopySelfTestBody, Depends(body_of(CopySelfTestBody))]):
        return await guarded(flow.click_copy_self_test, principal, ws_id, value)

    @router.post('/review/risk', response_model=ReviewCard)
    async def risk(ws_id: str, principal: actor, value: Annotated[RiskBody, Depends(body_of(RiskBody))]):
        return await guarded(flow.accept_risk, principal, ws_id, value)

    @router.post('/sources/waive', response_model=ReviewCard)
    async def waive(ws_id: str, principal: actor, value: Annotated[WaiveBody, Depends(body_of(WaiveBody))]):
        return await guarded(flow.waive, principal, ws_id, value)

    @router.post('/receipt', response_model=ReviewCard)
    async def receipt(ws_id: str, principal: actor, value: Annotated[ReceiptBody, Depends(body_of(ReceiptBody))]):
        return await guarded(flow.record_receipt, principal, ws_id, value)

    @router.post('/deliver', response_model=ReviewCard)
    async def deliver(request: Request, ws_id: str, principal: actor, value: Annotated[DeliverBody, Depends(body_of(DeliverBody))]):
        gateway = getattr(request.app.state, 'agent_gateway', None)   # the app's one gateway forgets the slug (as the switch's route)
        return await guarded(flow.deliver, principal, ws_id, value, None if gateway is None else gateway.forget)

    return router


__all__ = ['CarriedBody', 'CopySelfTestBody', 'ReceiptBody', 'SPEC_SUBJECT', 'DELIVER_SUBJECT', 'ReviewCard', 'DesignerFlow', 'designer_router', 'first_draft',
    'LearnFacts', 'latest_evaluation_id']
