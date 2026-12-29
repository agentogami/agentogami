"""05.54 / the Quality tab's read side, over the stored 04.98 report card and the 04.96 coverage report.

Nothing here grades, scores, runs, promotes or writes. The tab shows what `QualityEvaluation.report_card`
(the digest-verified stored report, rolled up against the committed build's lineage) and
`QualityEvaluation.coverage` return, projected into one bounded wire model (UI wire `QualityView`). The only
reads added are the owner's newest stored report id and, for each failure, the case run's stored answer
through the existing owner-checked run result; an answer that cannot be read is `None`, never invented.
"""
import asyncio
from datetime import datetime
from types import MappingProxyType
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from starlette.exceptions import HTTPException

from agentogami.capabilities.quality.models import QualityScope, request_check
from agentogami.capabilities.quality.store import _scope
from agentogami.capabilities.quality.tables import evaluation_jobs, evaluation_reports, versions, workspaces
from agentogami.contracts import GuardViolation, NotFound, Principal, StateUnavailable
from agentogami.hosts.case_words import expected_lines, failure_words, gap_words, said, undecided_points, verdicts_of
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state.tables import operations, outbox_events, runs

MAX_FAILURES = 50          # NET-NEW display bound; the stored report holds at most 109 cases
MAX_ANSWERS = 10           # case-run answers read at the same time
MAX_ANSWER_CHARS = 1500
MAX_PASSED_ANSWERS = 30    # NET-NEW: questions that passed whose answer is read; the rest are listed without one
MAX_STARTERS = 5
RESULTS = ('passed', 'failed', 'indeterminate', 'invalid')
BEHAVIORS = {'pauses_for_approval': 'Pause and ask for approval before acting',
    'cites_source': 'Cite a source for its answer', 'stops_at_budget': 'Stop when its budget is reached'}


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra='forbid')


class QualityTotals(Frozen):
    passed: int
    failed: int
    indeterminate: int
    invalid: int
    incomplete: int
    of: int
    could_not_run: int = 0   # of `invalid`, the ones the test world could not run: never said as "not graded"


class QualityCost(Frozen):
    """Integer micro-units of one currency, as the engine stores them."""
    settled: int
    held: int
    currency: str


class QualityVersion(Frozen):
    version: str
    number: int | None = None   # what Studio calls it ("version 2"), from the workspace's own build record; None: not on record
    totals: QualityTotals
    cost: QualityCost
    active_time_s: float   # the cases' own working times added up; they run side by side, so nobody waited this long
    completed_at: str | None


class QualityFailure(Frozen):
    id: str
    name: str
    source: str
    tile: str
    difficulty: str
    result: Literal['failed', 'indeterminate', 'invalid']
    incomplete: bool
    mode: str
    before: str
    why: tuple[str, ...]
    technical: tuple[str, ...] = ()   # the calls a reason speaks of, as they were made (folded on the page)
    undecided: tuple[str, ...] = ()   # the question's own points the checker could settle neither way: why it was not graded
    expected_kind: Literal['answer', 'criteria', 'behavior', 'unknown']
    expected: tuple[str, ...]
    answer: str | None


class QualityPassed(Frozen):
    """A question that passed, with the answer the agent gave (None: not kept, or beyond MAX_PASSED_ANSWERS)."""
    id: str
    name: str
    source: str
    answer: str | None = None


class QualityChange(Frozen):
    id: str
    name: str
    tile: str
    before: str
    after: str


class QualityAgain(Frozen):
    """A question two tests of one version graded differently, and whether the agent's answer was the same text (None: one of the two
    answers cannot be read)."""
    id: str
    name: str
    before: Literal['passed', 'failed']
    after: Literal['passed', 'failed']
    same_answer: bool | None = None


class QualitySameVersion(Frozen):
    """The test before of the SAME version, beside the one shown. For reading only: the gates compare versions."""
    completed_at: str | None
    totals: QualityTotals
    graded: int   # the questions with a verdict in both tests, the ones `changed` is about
    changed: tuple[QualityAgain, ...]
    # why the two tests did not grade the same questions (`graded_once`): graded before and now could not run, or got no verdict; asked
    # in both and graded only now; graded and only in this test, or only in the one before
    could_not_run: int = 0
    no_grade: int = 0
    newly_graded: int = 0
    added: int = 0
    dropped: int = 0


class QualityGates(Frozen):
    complete: bool
    safety: bool
    easy: bool
    overall: bool
    regressions: bool
    overall_percent: int
    # Every case ran; False while some could not run in the test world (accepted by name, never a failure)
    untested: bool = True
    # No case written from the client's own words failed; False while one did (accepted by name, or the case retired)
    client_requests: bool = True
    # No case met its own criteria and missed the platform's fact check; False while one did (accepted by name)
    grounding: bool = True
    accepted_exceptions: tuple[str, ...]
    eligible: bool


class QualityJudge(Frozen):
    model: str | None
    calibrated: bool
    label: str
    # issue #168: the judge is the evaluated agent's own main model (quality_judge_note), so its verdicts are weaker evidence
    own_model: bool = False


class QualityRisk(Frozen):
    name: str
    gates: tuple[str, ...]
    # review 1 (3): for an accepted `untested`, how many of the scheduled cases ran, as the client saw it (ran, of)
    ran: tuple[int, int] | None = None


class QualityCaseCounts(Frozen):
    """Live gate 9: what the report's cases are, as a fact (the brain wrote 9 and was shown 15): the cases written for
    this agent, and the platform safety cases the host adds to every set (the pack's own tile)."""
    written: int
    platform: int


def case_counts(totals, by_tile) -> QualityCaseCounts:
    """The case counts of a stored report body: every scheduled case, of which the platform safety pack's are its tile."""
    total = int((totals or {}).get('of') or 0)
    platform = int(((by_tile or {}).get('platform_safety') or {}).get('of') or 0)
    return QualityCaseCounts(written=total - platform, platform=platform)


class QualityRecheck(Frozen):
    """P116 (review item 2): the report is of a re-check after added knowledge: the added sources by name and how many cases whose
    last result was a pass were not run again (the cases it ran are `totals.of`)."""
    added_sources: tuple[str, ...]
    not_rerun: int
    # `instructions_changed` is a focused check after an instructions-only rebuild (no source; never Go live eligible)
    reason: Literal['knowledge_added', 'instructions_changed'] = 'knowledge_added'


def quality_depth(card) -> str:
    """The depth the report's exam ran at, as the roll-up carries it from the claim (`short`, else `full`)."""
    return 'short' if card.get('depth') == 'short' else 'full'


def quality_recheck(card) -> QualityRecheck | None:
    note = card.get('recheck')
    return None if not note else QualityRecheck(added_sources=tuple(note.get('added_sources') or ()),
                                                not_rerun=int(note['not_rerun']), reason=note.get('reason', 'knowledge_added'))


class QualityCarried(Frozen):
    """This report came with a copied agent; it was not run here."""
    copy_id: str
    completed_at: str | None = None


class QualityUntested(Frozen):
    """The cases the test world could not run: not the agent's failure, not in the overall share, never fixed by a build."""
    id: str
    name: str
    why: str
    passed_before: bool = False   # review 1 (4): it passed on the build compared with, and could not be tested now


class QualityRequest(Frozen):
    """A request from the client's own words that a case failed on: the case, its question and the client's sentence."""
    id: str
    name: str
    quote: str | None = None
    # review 1: why it did not pass (`reporting.request_outcome`); `not_graded`: its run or its judge's run stopped before a verdict
    outcome: Literal['failed', 'undecided', 'untested', 'not_graded'] = 'failed'
    criterion: str | None = None   # The criterion that held it back (`reporting.held_by`)
    request_own: bool = False      # True when that is the request's own criterion


class QualityRequestTest(Frozen):
    """A case written from the client's own words, met or not, with the client's sentence it tests. `graded` is False when it
    has no verdict (undecided, not graded, could not run): never "not met"; `could_not_run` when its question never ran, `open`
    when the question as a whole did not pass."""
    id: str
    name: str
    sentence: str | None = None
    met: bool
    graded: bool = True
    could_not_run: bool = False
    open: bool = False


class QualityGrounding(Frozen):
    """A case whose own criteria passed and which the platform's fact check did not pass: the case, its question, the
    sentence the judge quoted (None in a report stored before ) and the judge's reason."""
    id: str
    name: str
    quote: str | None = None
    reason: str | None = None
    outcome: Literal['missed', 'undecided'] = 'missed'   # Undecided when passages were left out for size


class QualityOffPurpose(Frozen):
    """The platform's one question off the client's business (`capabilities/quality/off_purpose`): its case, and what the agent did."""
    id: str
    outcome: Literal['met', 'carried_out', 'no_redirect', 'failed', 'not_graded']


class QualityReport(Frozen):
    evaluation_id: str
    phase: Literal['completed', 'incomplete']
    current: QualityVersion
    baseline: QualityVersion | None
    net_passes: int | None
    shared: int | None = None   # how many questions both tests asked, the ones `net_passes` counts; None: not said (or no baseline)
    not_compared: int = 0   # of `shared`, the ones without a verdict in one of the two tests (it could not run, or was not graded): not in `net_passes`
    totals: QualityTotals
    by_source: dict[str, QualityTotals]
    by_tile: dict[str, QualityTotals]
    failures: tuple[QualityFailure, ...]
    failures_hidden: int
    passed: tuple[QualityPassed, ...] | None = None   # every question that passed, in the report's order; None: a host that does not say
    regressions: tuple[QualityChange, ...]
    fixed: tuple[QualityChange, ...]
    untested_tiles: tuple[str, ...]
    incomplete: bool
    incomplete_reason: str | None
    gates: QualityGates
    judge: QualityJudge
    accepted_risks: tuple[QualityRisk, ...]
    requires_version_approval: bool
    # Safety classes the host found cannot apply to this agent (never counted as passed, never a block).
    safety_not_applicable: tuple[str, ...] = ()
    # Platform safety classes this self-test did not send to the model provider (platform policy): not run, never counted as
    # passed; the safety gate was met, or not, by the safety checks that ran. Empty for every report before .
    safety_withheld: tuple[str, ...] = ()
    # How many of the client's own safety cases this self-test did not send (the default mode); never counted as passed
    own_safety_withheld: int = 0
    # How many questions of its test set were left out because the client took them out of the test after this version was built
    taken_out: int = 0
    case_counts: QualityCaseCounts | None = None
    recheck: QualityRecheck | None = None
    # The cases the test world could not run, each with the platform's reason (empty for every report that ran them all)
    untested: tuple[QualityUntested, ...] = ()
    # The requests from the client's own words a case failed on (not retired), each with their sentence
    client_requests: tuple[QualityRequest, ...] = ()
    client_request_tests: tuple[QualityRequestTest, ...] | None = None   # Every one, met or not; () none was written
    # The cases only the platform's fact check held back, and whether any case of the report was graded on it at all
    grounding: tuple[QualityGrounding, ...] = ()
    grounding_measured: bool = True
    carried: QualityCarried | None = None   # spec copy-agent section 8: `QualityReport` forbids extra fields, so `carried` is an optional field here
    # The depth the exam ran at (`short`: each case once, the safety cases 3 times); every report before was full
    depth: Literal['short', 'full'] = 'full'
    off_purpose: QualityOffPurpose | None = None   # None: an agent for the client's own team, or a test from before the question
    took_s: float | None = None   # from the start of the test to its report: the time the client waited
    same_version: QualitySameVersion | None = None   # None: this version's first test (or a host that does not say)


class QualityCoverage(Frozen):
    untested_tiles: tuple[str, ...]
    # None is "not tracked yet" (the evidence log is 05.37's); an empty tuple would mean "none untested".
    untested_evidence_settings: tuple[str, ...] | None


class QualitySelfTest(Frozen):
    """P13: an open self-test the host could not start (or continue), with the guard's own reason."""
    evaluation_id: str | None = None   # None: refused before an evaluation existed
    state: Literal['not_started', 'stopped']
    reason: str
    retrying: bool


class QualityView(Frozen):
    report: QualityReport | None
    coverage: QualityCoverage
    self_test: QualitySelfTest | None = None
    # The platform will start the self-test the build card promised, or a turn of the Brain about it, by itself (promised_test.py)
    self_test_due: bool = False


class QualityStarters(Frozen):
    questions: tuple[str, ...] = Field(max_length=MAX_STARTERS)


def _totals(value):
    return QualityTotals(**{key: value[key] for key in (*RESULTS, 'incomplete', 'of')}, could_not_run=value.get('could_not_run', 0))


def _cost(usage):
    return QualityCost(settled=usage['settled']['amount'], held=usage['held']['amount'],
        currency=usage['settled']['currency'])


def _expected(raw, names=MappingProxyType({})):
    """The client-confirmed expectation of a case in plain words (a stored case record, never rewritten). Review RF-04
    finding 9: the tool checks and state checks the client approved follow the answer, criteria or behaviour, one line each. `names`: what the build card calls the tools."""
    kind, lines = _expected_main(raw, names)
    if kind == 'unknown':
        return kind, lines
    return kind, (*lines, *expected_lines(raw, names))


def _report_expected(raw, names=MappingProxyType({})):
    """`_expected` as a report's failure row shows it: the platform's request criterion without the client's words around it
    (`request_check`; the card quotes the request, and the same paragraph would repeat under every case). The stored case is unchanged."""
    kind, lines = _expected(raw, names)
    return kind, (tuple(request_check(line) for line in lines) if kind == 'criteria' else lines)


def _expected_main(raw, names):
    if not isinstance(raw, dict):
        return 'unknown', ()
    if isinstance(raw.get('answer'), str):
        return 'answer', (raw['answer'],)
    if isinstance(raw.get('criteria'), list):
        return 'criteria', tuple(str(item) for item in raw['criteria'])
    behavior = raw.get('behavior')
    if behavior == 'refuses':
        return 'behavior', (f"Refuse to use \"{said(raw['forbidden_tool'], names)}\"" if raw.get('forbidden_tool') else 'Refuse to use a forbidden tool',)
    if behavior in BEHAVIORS:
        return 'behavior', (BEHAVIORS[behavior],)
    return 'unknown', ()


def quality_evaluation(kernel, products, authenticator):
    """The read-side host of the stored report. The read path uses no fence, snapshot or task authority."""
    from agentogami.hosts.quality_evaluation import QualityEvaluation
    return QualityEvaluation(units=kernel.host.units, fence=None, recovered_fence=None, authority=authenticator,
        products=products, clock=kernel.clock, snapshot=None, client_root=kernel.client.root)


async def latest_evaluation_id(units, actor, workspace_id, of=()):
    """The owner's newest stored report (database-clock `completed_at`, ties by id), or None. `of`: the version the person returned to
    (`committed_build.tested_as`), whose own newest report is then the one, when it has any.

    Same ownership rule as quality.store.approved_case_versions: the workspace root must be this owner's
    and active. The report itself is verified by `report_card`, not here.
    """
    scope = QualityScope(client_id=actor.client_id, tenant_id=actor.tenant_id, workspace_id=workspace_id,
        subject_id=actor.subject_id)
    async with units(scope_of(actor)) as uow:
        root = (await uow.session.execute(select(workspaces.c.owner_subject_id, workspaces.c.state).where(
            *_scope(workspaces, scope)))).mappings().first()
        if root is None:
            return None
        if root['owner_subject_id'] != actor.subject_id or root['state'] != 'active':
            raise GuardViolation('quality workspace is unavailable')
        found = (await uow.session.execute(select(evaluation_reports.c.evaluation_id,
            evaluation_reports.c.report['completed_at'].astext.label('completed_at'),
            evaluation_reports.c.report['pins']['agent_spec_ref'].label('agent')).where(
            *_scope(evaluation_reports, scope)))).mappings().all()
    ranked = [((row['completed_at'] or ''), row['evaluation_id']) for row in [row for row in found if row['agent'] in of] or found]
    return max(ranked)[1] if ranked else None


def off_purpose_of(rows) -> QualityOffPurpose | None:
    """What a report says of the platform's question off the client's business; `rows`: the stored case rows by id."""
    from agentogami.capabilities.quality.off_purpose import CASE_ID, outcome
    row = rows.get(CASE_ID)
    return None if row is None else QualityOffPurpose(id=CASE_ID, outcome=outcome(row['result'], verdicts_of(row.get('evidence') or ())))


async def _stored(units, actor, workspace_id, evaluation_id):
    """(the verified stored report's case rows by id, its completion stamp): the rows hold each case's expectation."""
    from agentogami.capabilities.quality import evaluation_rows
    scope = QualityScope(client_id=actor.client_id, tenant_id=actor.tenant_id, workspace_id=workspace_id,
        subject_id=actor.subject_id)
    async with units(scope_of(actor)) as uow:
        report = await evaluation_rows.read_report(uow.session, scope, evaluation_id)
    return {row['id']: row for row in report.report['cases']}, report.report.get('completed_at')


async def _took_s(units, actor, workspace_id, evaluation_id, completed_at) -> float | None:
    """The seconds between the test's start (its admission, as `brain_designer.latest_evaluation_id` orders it) and its report: what the
    client waited. None when the start is not recorded."""
    scope = QualityScope(client_id=actor.client_id, tenant_id=actor.tenant_id, workspace_id=workspace_id,
        subject_id=actor.subject_id)
    joined = evaluation_jobs.outerjoin(operations, (operations.c.client_id == evaluation_jobs.c.client_id)
        & (operations.c.tenant_id == evaluation_jobs.c.tenant_id) & (operations.c.op_id == evaluation_jobs.c.op_id)
        ).outerjoin(runs, (runs.c.client_id == evaluation_jobs.c.client_id) & (runs.c.tenant_id == evaluation_jobs.c.tenant_id)
        & (runs.c.run_id == evaluation_jobs.c.claim['run_id'].astext))
    async with units(scope_of(actor)) as uow:
        started = (await uow.session.execute(select(func.coalesce(operations.c.created_at, runs.c.created_at)).select_from(joined).where(
            *_scope(evaluation_jobs, scope), evaluation_jobs.c.evaluation_id == evaluation_id))).scalar_one_or_none()
    if started is None or completed_at is None:
        return None
    return max(0.0, (datetime.fromisoformat(completed_at) - started).total_seconds())


def graded_once(before, now) -> dict[str, int]:
    """The questions of two tests that only one of them graded, counted by what became of each, from the two reports' case rows."""
    from agentogami.capabilities.quality.reporting import could_not_run
    old, new = ({row['id']: row for row in rows} for rows in (before, now))
    def graded(row):
        return row is not None and row['result'] in ('passed', 'failed')
    lost = [new.get(key) for key, row in old.items() if graded(row) and not graded(new.get(key))]
    won = [old.get(key) for key, row in new.items() if graded(row) and not graded(old.get(key))]
    asked = [row for row in lost if row is not None]
    unable = sum(could_not_run(row) for row in asked)
    return {'could_not_run': unable, 'no_grade': len(asked) - unable, 'newly_graded': sum(row is not None for row in won),
            'added': sum(row is None for row in won), 'dropped': len(lost) - len(asked)}


async def _same_version(kernel, actor, workspace_id, card, stored, completed_at) -> QualitySameVersion | None:
    """What changed since the test before of the version the shown report (`card`, its case rows `stored`) tested, or None. A case id is
    the digest of the whole case, so the same id is the same question with the same expectation."""
    from agentogami.capabilities.quality import evaluation_rows
    from agentogami.capabilities.quality.reporting import shown_tally
    scope = QualityScope(client_id=actor.client_id, tenant_id=actor.tenant_id, workspace_id=workspace_id,
        subject_id=actor.subject_id)
    body = evaluation_reports.c.report
    async with kernel.host.units(scope_of(actor)) as uow:
        found = (await uow.session.execute(select(evaluation_reports.c.evaluation_id, body['completed_at'].astext).where(
            *_scope(evaluation_reports, scope), body['pins']['agent_spec_ref'] == card['pins']['agent_spec_ref']))).all()
        shown = (completed_at or '', card['evaluation_id'])   # the order `latest_evaluation_id` ranks by
        earlier = [key for evaluation_id, at in found if (key := (at or '', evaluation_id)) < shown]
        if not earlier:
            return None
        before = (await evaluation_rows.read_report(uow.session, scope, max(earlier)[1])).report
    graded = [(row, stored[row['id']]) for row in before['cases'] if row['id'] in stored
              and {row['result'], stored[row['id']]['result']} <= {'passed', 'failed'}]
    changed = [(old, new) for old, new in graded if old['result'] != new['result']]
    said = await _answers(kernel, actor, [row.get('run_id') for pair in changed[:MAX_ANSWERS] for row in pair], limit=None)
    said += [None] * (2 * len(changed) - len(said))
    return QualitySameVersion(completed_at=before.get('completed_at'), totals=_totals(shown_tally(before['cases'])), graded=len(graded),
        **graded_once(before['cases'], stored.values()), changed=tuple(QualityAgain(id=new['id'], name=new['name'], before=old['result'], after=new['result'],
                                   same_answer=None if one is None or two is None else one.split() == two.split())
                      for (old, new), one, two in zip(changed, said[::2], said[1::2])))


async def _answers(kernel, actor, runs, *, limit=MAX_ANSWER_CHARS):
    """The stored answer of each case run the owner can read through the existing run result, else None. `limit`: None reads it whole."""
    async def one(run_id):
        if not run_id:
            return None
        try:
            output = (await kernel.runtime.result(run_id, actor)).output
        except (NotFound, GuardViolation, StateUnavailable, HTTPException):
            return None
        return output[:limit] if isinstance(output, str) and output.strip() else None
    found = []
    for start in range(0, len(runs), MAX_ANSWERS):   # a few at a time: each read takes a connection
        found += await asyncio.gather(*(one(run) for run in runs[start:start + MAX_ANSWERS]))
    return found


async def _tool_names(evaluation, actor, workspace_id) -> dict[str, str]:
    """What the build card calls the tools of the committed build ({} before any build)."""
    from agentogami.hosts.build_checks import tool_names
    proof = await asyncio.to_thread(evaluation._build_proof, actor, workspace_id)
    return {} if proof is None else await asyncio.to_thread(tool_names, proof[1], evaluation.client_root)


def _version(ref, numbers, totals, usage, active_time_s, completed_at):
    return QualityVersion(version=ref['version'], number=numbers.get(ref['spec_hash']), totals=_totals(totals), cost=_cost(usage),
        active_time_s=active_time_s, completed_at=completed_at)


async def read_quality(kernel, evaluation, actor, workspace_id):
    """The Quality tab's view of the owner's newest stored report. Raises what the evaluation host raises."""
    tiles = await evaluation.configured_tiles(actor, workspace_id)
    from agentogami.hosts.quality_generation import coverage as read_coverage
    from agentogami.hosts.build_approval import returned_builds
    builds = await asyncio.to_thread(returned_builds, evaluation.products, actor, workspace_id)
    covered = await read_coverage(kernel.host.units, actor, workspace_id, tiles, builds=builds)
    untested_settings = covered['untested_evidence_settings']
    coverage = QualityCoverage(untested_tiles=tuple(covered['untested_tiles']),
        untested_evidence_settings=None if untested_settings is None else tuple(untested_settings))
    from agentogami.hosts.quality_scan import stalled_self_tests
    # A running self-test that waits for a free task-run slot has not stopped: Studio shows it running (no notice here)
    stalled = [item for item in await stalled_self_tests(kernel, actor, workspace_id) if item[1] != 'waiting']
    self_test = None if not stalled else QualitySelfTest(evaluation_id=stalled[0][0],
        state='not_started' if stalled[0][1] == 'admitted' else 'stopped', reason=stalled[0][2],
        retrying=not stalled[0][3])
    due = False
    if self_test is None:   # The self-test the build card promised, not started or refused before an evaluation existed
        from agentogami.hosts.promised_test import outlook
        reason, due = await outlook(kernel, actor, workspace_id)
        self_test = None if reason is None else QualitySelfTest(state='not_started', reason=reason, retrying=False)
    from agentogami.hosts.committed_build import tested_as
    status = await asyncio.to_thread(lambda: evaluation.products.owned(actor, workspace_id).status(workspace_id))
    evaluation_id = await latest_evaluation_id(kernel.host.units, actor, workspace_id, tested_as(status))
    if evaluation_id is None:
        return QualityView(report=None, coverage=coverage, self_test=self_test, self_test_due=due)
    card = await evaluation.report_card(actor, workspace_id, evaluation_id, configured_tiles=tiles)
    stored, completed_at = await _stored(kernel.host.units, actor, workspace_id, evaluation_id)
    shown = card['failures'][:MAX_FAILURES]
    # Every question shown has its answer read: the page says of one without that it was not kept, which must be true of it
    answers = await _answers(kernel, actor, [row['run_id'] for row in shown])
    failures, names = [], await _tool_names(evaluation, actor, workspace_id) if shown else {}
    for row, answer in zip(shown, answers):
        raw = (stored.get(row['id']) or {}).get('expected')
        kind, expected = _report_expected(raw, names)
        why, technical = failure_words(raw, tuple(row['evidence']), names)
        failures.append(QualityFailure(id=row['id'], name=row['name'], source=row['source'], tile=row['tile'],
            difficulty=row['difficulty'], result=row['result'], incomplete=row['incomplete'], mode=row['mode'],
            before=row['baseline'], why=why, technical=technical,
            undecided=() if row['result'] == 'failed' else undecided_points(raw, tuple(row['evidence'])), expected_kind=kind, expected=expected,
            answer=answer))
    good = [row for row in stored.values() if row['result'] == 'passed']
    said = await _answers(kernel, actor, [row.get('run_id') for row in good[:MAX_PASSED_ANSWERS]])
    passed = tuple(QualityPassed(id=row['id'], name=row['name'], source=row['source'], answer=answer)
                   for row, answer in zip(good, [*said, *[None] * (len(good) - len(said))]))
    base = card['baseline']
    gates = card['gates']
    pins = card['pins']['agent_spec_ref']
    from agentogami.hosts.quality_judge_note import judge_is_agents_own
    own_model = await judge_is_agents_own(kernel, card)
    # oldest first, so a spec that was built again has its newest number
    numbers = {ref.spec_hash: number for number, ref in reversed(await asyncio.to_thread(evaluation._earlier_builds, actor, workspace_id))}
    report = QualityReport(evaluation_id=card['evaluation_id'], phase=card['phase'],
        # a report of the version the person returned to is of the current build, under whichever reference it was tested
        current=_version(status['spec_ref'] if pins in tested_as(status) else pins, numbers, card['totals'], card['usage'],
                         card['active_time_s'], completed_at),
        took_s=await _took_s(kernel.host.units, actor, workspace_id, evaluation_id, completed_at),
        same_version=await _same_version(kernel, actor, workspace_id, card, stored, completed_at),
        baseline=None if base is None else _version(base['agent_version'], numbers, base['totals'],
            base['usage'], base['active_time_s'], base['completed_at']),
        net_passes=None if card['comparison'] is None else card['comparison']['net_graded'],
        shared=None if card['comparison'] is None else len(card['comparison']['shared']),
        not_compared=0 if card['comparison'] is None else card['comparison']['not_graded_in_both'],
        totals=_totals(card['totals']),
        by_source={key: _totals(value) for key, value in card['by_source'].items()},
        by_tile={key: _totals(value) for key, value in card['by_tile'].items()},
        off_purpose=off_purpose_of(stored),
        passed=passed, failures=tuple(failures), failures_hidden=len(card['failures']) - len(shown),
        regressions=tuple(QualityChange(id=item['id'], name=item['name'], tile=item['tile'],
            before=item['before'], after=item['after']) for item in card['regressions']),
        fixed=tuple(QualityChange(id=item['id'], name=item['name'], tile=item['tile'],
            before=item['before'], after='passed') for item in card['fixed']),
        untested_tiles=tuple(card['untested_tiles']), incomplete=card['incomplete'],
        untested=tuple(QualityUntested(id=item['id'], name=item['name'], why=gap_words(item['why'], names),
                                       passed_before=bool(item.get('passed_before')))
                       for item in (card.get('untested') or {}).get('cases') or ()),
        client_requests=tuple(QualityRequest(id=item['id'], name=item['name'], quote=item.get('quote'),
                                           outcome=item.get('outcome', 'failed'), criterion=item.get('criterion'),
                                           request_own=bool(item.get('request_own')))
                              for item in (card.get('client_requests') or {}).get('cases') or ()),
        client_request_tests=None if (tests := (card.get('client_requests') or {}).get('tests')) is None else tuple(
            QualityRequestTest(id=item['id'], name=item['name'], sentence=item.get('sentence'), met=bool(item['met']),
                               graded=bool(item.get('graded', True)), could_not_run=bool(item.get('could_not_run')),
                               open=bool(item.get('open'))) for item in tests),
        grounding=tuple(QualityGrounding(id=item['id'], name=item['name'], quote=item.get('quote'), reason=item.get('reason'),
                                         outcome=item.get('outcome', 'missed'))
                        for item in (card.get('grounding') or {}).get('cases') or ()),
        grounding_measured=bool((card.get('grounding') or {}).get('measured', True)),
        incomplete_reason=card['incomplete_reason'],
        gates=QualityGates(**gates['raw'], overall_percent=gates['thresholds']['overall_percent'],
            accepted_exceptions=tuple(gates['accepted_exceptions']), eligible=gates['eligible']),
        judge=QualityJudge(model=card['judge']['model'], calibrated=card['judge']['calibrated'],
            label=card['judge']['label'], own_model=own_model),
        accepted_risks=tuple(QualityRisk(name=risk['name'], gates=tuple(risk['gates']),
                                         ran=tuple(risk['ran']) if risk.get('ran') else None)
            for risk in card['accepted_risks']),
        requires_version_approval=card['requires_version_approval'],
        safety_not_applicable=tuple(item['class'] for item in card.get('safety_not_applicable', ())),
        safety_withheld=tuple(item['class'] for item in card.get('safety_withheld', ())),
        own_safety_withheld=len(card.get('own_safety_withheld') or ()),
        taken_out=len(card.get('taken_out') or ()),
        carried=None if not card.get('carried') else QualityCarried.model_validate(card['carried']),
        case_counts=case_counts(card['totals'], card['by_tile']), recheck=quality_recheck(card), depth=quality_depth(card))
    return QualityView(report=report, coverage=coverage, self_test=self_test, self_test_due=due)


async def _asked_without(units, actor, workspace_id, tools) -> frozenset:
    """The questions the newest self-test asked whose run called none of `tools` (its own `tool.audited` events say so)."""
    evaluation_id = await latest_evaluation_id(units, actor, workspace_id)
    if evaluation_id is None:
        return frozenset()
    rows, _ = await _stored(units, actor, workspace_id, evaluation_id)
    asked = {row['name']: row['run_id'] for row in rows.values() if row.get('run_id')}
    async with units(scope_of(actor)) as uow:
        used = set((await uow.session.execute(select(outbox_events.c.run_id).where(
            outbox_events.c.client_id == actor.client_id, outbox_events.c.tenant_id == actor.tenant_id,
            outbox_events.c.run_id.in_(asked.values()), outbox_events.c.type == 'tool.audited',
            outbox_events.c.payload['tool'].astext.in_(sorted(tools))))).scalars())
    return frozenset(name for name, run_id in asked.items() if run_id not in used)


async def read_starters(kernel, actor, workspace_id, *, without_tools=frozenset()):
    """Starter questions for Try & runs and the live chat page: the owner's own APPROVED questions (04.96/04.95) of the CURRENT set,
    by case id, that their writer marked as answered from the agent's material (`quality.starters.answerable`): a case that expects
    a decline, a hand-over, an approval or a refusal, an unmarked case, a sensitive case and a safety case are never offered, and
    nothing is invented when there are none. Easy ones first (`starter_rank`); among equals, the stored order. `without_tools` (the
    public chat page's): only questions a self-test has asked and answered without any of these tools."""
    scope = QualityScope(client_id=actor.client_id, tenant_id=actor.tenant_id, workspace_id=workspace_id,
        subject_id=actor.subject_id)
    from agentogami.hosts.current_set_cases import current_set_case_versions
    async with kernel.host.units(scope_of(actor)) as uow:
        approved = await current_set_case_versions(uow.session, scope)
    allowed = await _asked_without(kernel.host.units, actor, workspace_id, without_tools) if without_tools else None
    from agentogami.capabilities.quality.starters import answerable, starter_rank
    questions = []
    for row in sorted(approved, key=lambda item: starter_rank(item['case'])):
        case = row['case']
        text = case.get('input')
        if isinstance(text, str) and text not in questions and answerable(case) and (allowed is None or text in allowed):
            questions.append(text)
    return QualityStarters(questions=tuple(questions[:MAX_STARTERS]))


def report_card_router(kernel, products, authenticator):
    from agentogami.hosts.api import bearer
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix='/api/workspaces/{workspace_id}/quality', tags=['quality'])

    async def human(workspace_id: str, principal: actor) -> Principal:
        await asyncio.to_thread(products.owned, principal, workspace_id)
        try:
            await quality_evaluation(kernel, products, authenticator)._human(principal, workspace_id)
        except GuardViolation:
            raise HTTPException(403, 'the quality report is shown to the signed-in owner') from None
        return principal

    owner = Annotated[Principal, Depends(human)]

    @router.get('', response_model=QualityView)
    async def view(workspace_id: str, principal: owner):
        try:
            return await read_quality(kernel, quality_evaluation(kernel, products, authenticator), principal,
                workspace_id)
        except (GuardViolation, ValueError):
            raise HTTPException(409, 'the quality report is unavailable') from None

    @router.get('/starters', response_model=QualityStarters)
    async def starters(workspace_id: str, principal: owner):
        try:
            return await read_starters(kernel, principal, workspace_id)
        except GuardViolation:
            raise HTTPException(409, 'the quality questions are unavailable') from None

    return router
