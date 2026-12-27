"""RF-21 (review findings B2 and L6; owner decision 2026-11-13, amends ): the autopilot window.

The owner: "Yes, instruction-only fixes: up to 3 rounds inside the spend cap already shown on the build card. The client is
asked again for anything that adds data access, a tool, a write or more spend. Go live always stays a person's click."

What the window is, all of it derived from durable rows (nothing here is the model's word):

* **Bound by the build approval only.** The build card's manifest carries `autopilot: {rounds}` when the client left the
  window on (`buildspec_destination`); the manifest is in the `brain.build_agent` operation's preconditions, so the card's
  approval digest covers it. `bound_rounds` reads it from THAT operation (the one whose consumed approval is the self-test's
  approval), never from a file, a tool argument, a note or a brain turn. No other path opens, extends or reopens a window.
* **The host wakes the designer.** When a self-test of a build approved with the window ends (done or partial), the
  evaluation's terminal unit leaves a durable mark on the build's host-made self-test task (`WAKE_MARK` + evaluation id, in
  the same unit as the report: `self_test_task.end_self_test_task`). `wake_due` (the scanner's pass) reads the marks, decides
  from stored rows whether the window still allows a turn, starts ONE designer run in the conversation the self-test was
  started from, then clears the mark. The run's request key is `WAKE_KEY` + evaluation id, so a replay after a crash, or a
  second worker, admits nothing new (the request-key reservation is unique). Its origin is `unclassified`: never the
  `authenticated_human` label a person's message carries, so no approval, purpose confirmation, task creation or session grant
  can come from it.
* **Instruction-only candidates are retested without a card.** Inside an open window the build's own self-test task (its spend
  limit is the card's cap) admits an evaluation of a candidate of the committed build when the candidate is one of the
  improvement task's first `MAX_ROUNDS` candidates and is instructions only: every typed operation is an `InstructionsEdit` AND
  the candidate's compiled spec differs from the committed spec in its instructions (and its derived version) alone
  (`instruction_only`). Anything else is refused by name and the person is asked (a new build card).
* **With no window open the Brain only reports (D-893).** A self-test that ends with no open window (the card's switch is off, the
  default, or the window closed before) leaves `REPORT_MARK` + evaluation id instead, and the same pass starts ONE turn whose job is
  to say the result, what failed and what the Brain suggests. Its scope keeps `REPORT_TOOLS` alone, so a write, a build or a test
  asked for in it is refused by dispatch and recorded; its text is none of `improve_after_build.PLATFORM_INPUTS`, so it has no
  workbench exception either.
* **What closes it** (`row_reason`, plus the improvement loop's own stop): the client's stop (a woken turn cancelled, a window
  self-test cancelled or ended with its source run), a candidate that is not instructions only, the card's cap reached, a
  passing report, the same case failing on two candidates in a row, every round used and tested, and the hard bound on woken
  turns (`WAKE_LIMIT`). A closing evaluation still wakes the designer once (it reports and stops); nothing after it does.
* **The live agent never changes.** Candidates are evaluated, never committed (the committed build and Go live
  bind the client's own approval). A kept candidate comes back to the client as ONE new build card, which shows what changed.

Benchmark: hermes-agent@0a374d16 hermes_cli/goals.py:GoalManager.evaluate_after_turn (a continuation is an ordinary turn;
every turn, the person's and the continuation's, counts against `max_turns`; a blocked or budget-limited goal pauses) and
codex@a956835 codex-rs/ext/goal/src/runtime.rs:continue_if_idle (the goal is re-read under one permit right before the
continuation launches; a goal that is not active launches nothing). Changes: the stop is decided by host code from stored rows,
never by a model judge (Hermes' judge fails open; here an unreadable fact wakes nothing); the budget is the card's money cap
and the improvement loop's rounds, not turns or tokens; a window is never reset or resumed.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy import and_, or_, select

from agentogami.capabilities.quality.candidate import InstructionsEdit
from agentogami.capabilities.quality.improvement import MAX_ROUNDS, counted
from agentogami.capabilities.quality.tables import evaluation_jobs, evaluation_reports
from agentogami.kernel.state import tables
from agentogami.kernel.state.request_keys import request_key_digest

log = logging.getLogger(__name__)

BUILD_TOOL = 'brain.build_agent'
# The durable wake mark on an ended self-test task (its `waiting_reason`, which is otherwise empty in done and partial).
WAKE_MARK = 'wake_designer:'
# The woken run's request key: one per finished evaluation, so admission is idempotent across crashes and workers.
WAKE_KEY = 'autopilot:'
# D-893: the mark and the request key of the report after a self-test that no open window follows, one per finished evaluation.
REPORT_MARK = 'report_result:'
REPORT_KEY = 'report-after-test:'
REPORT_EVENT = 'self_test_report'   # the transcript's event part for the platform's text (hosts/workspace_transcripts.py)
# NET-NEW (docs/REFERENCE-PARAMETERS.md): all the report turn may call: the read of what the engine recorded, and the read of a
# task, a Work tool, so the turn stays a Work run and is not offered to "recommend Work" instead of answering (kernel/context/work.py).
REPORT_TOOLS = frozenset({'read_agent_quality', 'read_task'})
# NET-NEW (docs/REFERENCE-PARAMETERS.md): the woken turns one window may take besides one per round: the first self-test's
# turn and one re-run of a self-test whose judge could not grade a case. A brain that does nothing useful is woken at most
# MAX_ROUNDS + 2 times, then the window is closed.
WAKE_ALLOWANCE = 2
WAKE_LIMIT = MAX_ROUNDS + WAKE_ALLOWANCE
# What the woken run's input says. It is a platform event, not the client's words: the run's origin says so too.
WAKE_INPUT = ('[Platform event, not a message from the client] The self-test has finished. Read its result on the status '
              'line and with read_agent_quality. If the status line says the autopilot window is open, fix the agent\'s '
              'instructions and retest by yourself, as the improve-an-agent playbook says; otherwise report the result to '
              'the client in plain words and stop. Write to the client in the language of their own messages in this '
              'conversation.')

# What the report turn's input says: facts and the one job of the turn.
REPORT_INPUT = ('[Platform event, not a message from the client] The self-test has finished. The platform facts block states its '
                'result; read_agent_quality gives each case that did not pass and why. This turn is one message to the client: the '
                'result, what failed in plain words, and what you suggest (they go live now, or they let you fix it). It is a '
                'report: the client decides, and this turn changes nothing, so a write, a build or a test asked for in it is '
                'refused. Write to the client in the language of their own messages in this conversation.')

# Plain words for each reason the window is closed (the status line; the brain reads them and acts). Review finding 6: who
# stopped it is not said, since a self-test the platform closed (a passed deadline) ends the same way as one a person stopped.
REASONS = {
    'stopped': 'it was stopped',
    'client_message': 'the client sent a message or started a test, which ends fixing by itself',
    'needs_person': 'a change that is not instructions only needs the client\'s approval on a new build card',
    'spend': 'the testing budget on the build card is used up',
    'passed': 'the self-test passed',
    'repeat_failure': 'the same case failed twice in a row; ask the client whether the case or the rule is what they want',
    'rounds_used': 'all rounds were used',
    'wake_limit': 'the Brain was woken the most times one window allows',
    'loop_stopped': 'the improvement loop stopped',
    'wake_failed': 'the Brain could not be started by itself; the client continues it with a message',
}
_STOPPED = frozenset({'cancelled', 'source_ended'})
# A closure that wakes nothing, also for the evaluation that closed the window (the others wake once, so the designer reports).
SILENT = frozenset({'stopped', 'client_message', 'wake_limit', 'needs_person', 'wake_failed'})
GIVEN_UP_MARK = 'wake_given_up:'
# OBSERVED (hosts/quality_scan.py MAX_DRIVE_FAILURES): a mark whose wake keeps failing is retried this many times by one
# process, as an evaluation's drive is; then it is given up and the window closes with a reason the client sees.
from agentogami.hosts.quality_scan import MAX_DRIVE_FAILURES as MAX_WAKE_FAILURES   # noqa: E402
from agentogami.hosts.self_test_estimate import CASE_RUN_COST_LIGHT, RERUNS   # noqa: E402
# OBSERVED (hosts/self_test_estimate.py, P86): what one case needs at least, the cheapest measured case run, run twice
ONE_CASE = RERUNS * CASE_RUN_COST_LIGHT


def window_rounds(manifest) -> int | None:
    """The rounds a build manifest's window allows, or None when the card carried no window (turned off, or a card made before
    RF-21). Only the improvement loop's own maximum is accepted: a manifest naming another number binds no window."""
    window = (manifest or {}).get('autopilot') if isinstance(manifest, dict) else None
    if not isinstance(window, dict) or window.get('rounds') != MAX_ROUNDS:
        return None
    return MAX_ROUNDS


async def approved_preconditions(conn, client_id, tenant_id, approval_id) -> dict | None:
    """What the client's build approval `approval_id` bound: the preconditions of the succeeded `brain.build_agent` operation that
    approval consumed (what the approval digest covers), with their `build_manifest`, or None. A copy's click, a session
    grant, a restore (its receipt is no build operation) or any other approval binds none."""
    ops = tables.operations
    rows = (await conn.execute(select(ops.c.preconditions).where(ops.c.client_id == client_id,
        ops.c.tenant_id == tenant_id, ops.c.tool == BUILD_TOOL, ops.c.status == 'succeeded',
        ops.c.approval_id == approval_id, ops.c.grant_id.is_(None)))).scalars().all()
    found = [row for row in rows if isinstance((row or {}).get('build_manifest'), dict)]
    return found[0] if len(found) == 1 else None


async def approved_manifest(conn, client_id, tenant_id, approval_id) -> dict | None:
    """The build manifest of `approved_preconditions`, or None."""
    return (await approved_preconditions(conn, client_id, tenant_id, approval_id) or {}).get('build_manifest')


async def bound_manifest(conn, client_id, tenant_id, approval_id) -> dict | None:
    """`approved_manifest` when it was bound WITH a window, else None."""
    manifest = await approved_manifest(conn, client_id, tenant_id, approval_id)
    return manifest if window_rounds(manifest) is not None else None


async def bound_rounds(conn, client_id, tenant_id, approval_id) -> int | None:
    manifest = await bound_manifest(conn, client_id, tenant_id, approval_id)
    return None if manifest is None else window_rounds(manifest)


def cap_of(manifest) -> int | None:
    cap = (manifest or {}).get('self_test_cap')
    return cap['amount'] if isinstance(cap, dict) and type(cap.get('amount')) is int else None


def instruction_only(record, committed_spec: dict) -> bool:
    """Whether a stored candidate changes the committed build's instructions and nothing else: every typed operation is an
    InstructionsEdit, and its compiled spec equals the committed one but for `instructions` and the derived `version`. Decided
    from the typed record and the two specs, never from what the brain said about its change."""
    if not record.request.operations or any(type(op) is not InstructionsEdit for op in record.request.operations):
        return False
    candidate = record.spec.model_dump(mode='json')
    rest = {key: value for key, value in candidate.items() if key not in ('instructions', 'version')}
    committed = {key: value for key, value in (committed_spec or {}).items() if key not in ('instructions', 'version')}
    return bool(committed) and rest == committed


@dataclass(frozen=True)
class Evaluation:
    evaluation_id: str
    agent_version: dict
    report: dict | None
    case_spend: int | None = None
    repeated: int = 0   # How many of its cases are rule cases (the claim's `repeated`), each REPEATS runs


@dataclass(frozen=True)
class Facts:
    """The rows a window is decided from: its evaluations (the self-test task's, under this approval, finished ones in the
    order they finished, then open ones), the improvement task's candidates (oldest first), the woken runs' statuses, and:
    the card's cap and what the build's self-test and improvement tasks spent together (None while a run of them is going),
    whether a person spoke in the conversation after the latest wake, and the marks on the self-test task (a wake pending,
    or given up)."""
    rounds: int
    evaluations: tuple[Evaluation, ...]
    candidates: tuple
    woken: dict
    cap: int | None = None
    spent: int | None = None
    person_after_wake: bool = False
    pending: frozenset = frozenset()
    given_up: frozenset = frozenset()
    wake_runs: frozenset = frozenset()   # RF-23 review 3: the run ids of this window's wakes (the designer's Next move asks
                                         # whether a run is the platform's own wake)
    # The finished evaluations whose report card meets the Go live gate (`gate_met_ids`: the roll-up the status line and Go
    # live read, `QualityEvaluation.report_card`). The stored report's own `gates.eligible` has no baseline, so it never closes the
    # window as passed: a path that did not read the card (empty) never says "passed".
    gate_met: frozenset = frozenset()


async def _spent(uow, client_id, tenant_id, task_ids):
    """What the given host-made tasks spent together (settled plus held, the starter's own proof), or None while a run of
    theirs is still going or its accounting cannot be read."""
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.task_accounting import quiescent_usage
    from agentogami.hosts.task_start_schema import starts
    claims = (await uow.session.execute(select(starts.c.run_id).where(starts.c.client_id == client_id,
        starts.c.tenant_id == tenant_id, starts.c.task_id.in_(sorted(task_ids))))).mappings().all()
    try:
        return await quiescent_usage(uow, claims, lock=False, held_ok=True)
    except GuardViolation:
        return None


async def window_spent(uow, client_id, tenant_id, approval_id):
    """The one shared cap's use (review finding 2): the build's self-test task (the first self-test and every retest) and its
    improvement task (the critic) together; None while one of their runs is going."""
    from agentogami.hosts.improvement_task import improvement_task_id
    from agentogami.hosts.self_test_task import self_test_task_id
    return await _spent(uow, client_id, tenant_id, {self_test_task_id(client_id, tenant_id, approval_id),
                                                    improvement_task_id(client_id, tenant_id, approval_id)})


async def read_facts(uow, scope, approval_id, rounds, *, cap=None) -> Facts:
    """The window's rows, read on `uow` (a unit of work); `scope` is the workspace's QualityScope (its subject is the owner)."""
    from agentogami.hosts.improvement_task import improvement_task_id
    from agentogami.hosts.quality_improvement import task_candidates
    from agentogami.hosts.self_test_task import self_test_task_id
    from agentogami.hosts.task_schema import tasks
    conn = uow.session
    task = self_test_task_id(scope.client_id, scope.tenant_id, approval_id)
    jobs, reports = evaluation_jobs, evaluation_reports
    rows = (await conn.execute(select(jobs.c.evaluation_id, jobs.c.claim, reports.c.report).select_from(
        jobs.outerjoin(reports, and_(reports.c.client_id == jobs.c.client_id, reports.c.tenant_id == jobs.c.tenant_id,
                                     reports.c.op_id == jobs.c.op_id))).where(
        jobs.c.client_id == scope.client_id, jobs.c.tenant_id == scope.tenant_id, jobs.c.workspace_id == scope.workspace_id,
        jobs.c.claim['approval_id'].astext == approval_id, jobs.c.claim['request']['task'].astext == task))).mappings().all()

    def case_spend(claim):
        limits = (claim.get('request') or {}).get('case_limits') or {}
        return limits.get('spend') if type(limits.get('spend')) is int else None
    found = sorted((Evaluation(row['evaluation_id'], row['claim']['request']['agent_version'], row['report'],
                               case_spend(row['claim']), len(row['claim'].get('repeated') or ())) for row in rows),
                   key=lambda item: (item.report is None, (item.report or {}).get('completed_at') or '', item.evaluation_id))
    candidates = tuple(await task_candidates(conn, scope, improvement_task_id(scope.client_id, scope.tenant_id,
                                                                              approval_id)))
    keys = {request_key_digest(WAKE_KEY + item.evaluation_id): item.evaluation_id for item in found}
    requests, runs = tables.run_requests, tables.runs
    # review finding 7: a request key is unique per subject, so only the owner's own reservations are this window's
    wakes = (await conn.execute(select(requests.c.request_key, runs.c.status, runs.c.session_id, runs.c.created_at,
                                       runs.c.run_id).join(runs, and_(runs.c.client_id == requests.c.client_id,
        runs.c.tenant_id == requests.c.tenant_id, runs.c.run_id == requests.c.run_id)).where(
        requests.c.client_id == scope.client_id, requests.c.tenant_id == scope.tenant_id,
        requests.c.subject_id == scope.subject_id, requests.c.request_key.in_(sorted(keys))))).mappings().all() if keys else []
    woken = {keys[row['request_key']]: row['status'] for row in wakes}
    # review finding 4: once the first self-test of the window has finished, a person's own message in the design conversation
    # after the latest wake (or after that first report, before any wake) stops the window: the client has taken over
    person = False
    first = min((_instant(item.report.get('completed_at')) for item in found if item.report is not None), default=None)
    if first is not None:
        latest = max([first, *(_aware(row['created_at']) for row in wakes)])
        sessions = {row['session_id'] for row in wakes} | {f'brain:{scope.workspace_id}'}
        events = tables.outbox_events
        person = (await conn.execute(select(runs.c.run_id).join(events, and_(events.c.client_id == runs.c.client_id,
            events.c.tenant_id == runs.c.tenant_id, events.c.run_id == runs.c.run_id)).where(
            runs.c.client_id == scope.client_id, runs.c.tenant_id == scope.tenant_id, runs.c.session_id.in_(sorted(sessions)),
            runs.c.created_at > latest, runs.c.run_id.notin_([row['run_id'] for row in wakes] or ['-']),
            runs.c.principal['subject_id'].astext == scope.subject_id,
            events.c.type == 'run.admitted', events.c.payload['origin'].astext == 'authenticated_human').limit(1))).first() is not None
    mark = (await conn.execute(select(tasks.c.waiting_reason).where(tasks.c.client_id == scope.client_id,
        tasks.c.tenant_id == scope.tenant_id, tasks.c.task_id == task))).scalar() or ''
    pending = frozenset({mark[len(WAKE_MARK):]}) if mark.startswith(WAKE_MARK) else frozenset()
    given_up = frozenset({mark[len(GIVEN_UP_MARK):]}) if mark.startswith(GIVEN_UP_MARK) else frozenset()
    spent = None if cap is None else await window_spent(uow, scope.client_id, scope.tenant_id, approval_id)
    return Facts(rounds=rounds, evaluations=tuple(found), candidates=candidates, woken=woken, cap=cap, spent=spent,
                 wake_runs=frozenset(row['run_id'] for row in wakes),
                 person_after_wake=person, pending=pending, given_up=given_up)


def _aware(stamp):
    from datetime import timezone
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _instant(text):
    from datetime import datetime, timezone
    try:
        return datetime.fromisoformat(text).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)


def _failed(report):
    # A case only the grounded criterion held back is the client's to accept, never a failure the window keeps fixing
    from agentogami.capabilities.quality.reporting import gate_result
    return {case['id'] for case in (report or {}).get('cases') or () if gate_result(case) == 'failed'}


def _prefix_reason(facts: Facts, prefix, committed_ref) -> str | None:
    """Why the window closed when the evaluations of `prefix` (in the order they finished) had finished, judged on them alone;
    None when it was still open then. The newest of the prefix is the one being judged."""
    ids = [item.evaluation_id for item in prefix]
    last = prefix[-1]
    if any(facts.woken.get(key) == 'cancelled' for key in ids) or any(
            item.report.get('incomplete_reason') in _STOPPED for item in prefix):
        return 'stopped'
    if any(key in facts.given_up for key in ids):
        return 'wake_failed'
    if sum(key in facts.woken for key in ids[:-1]) >= WAKE_LIMIT:
        return 'wake_limit'
    if any(item.report.get('incomplete_reason') == 'cap_reached' for item in prefix):
        return 'spend'
    if not last.report.get('incomplete') and last.evaluation_id in facts.gate_met and not _failed(last.report):
        # A met gate with a failed case is no pass: the window stays open to fix it (its other bounds still close it)
        return 'passed'
    tried = [item for item in prefix if item.agent_version != committed_ref]
    if len(tried) >= 2 and _failed(tried[-1].report) & _failed(tried[-2].report):
        return 'repeat_failure'
    rounds = counted(facts.candidates)[:facts.rounds]
    tested = {_key(item.agent_version) for item in prefix}
    if len(rounds) >= facts.rounds and {_ref(record) for record in rounds} <= tested:
        return 'rounds_used'
    return None


def closure(facts: Facts, committed_spec: dict, committed_ref: dict, loop_stop_at=None):
    """(reason, the evaluation id that closed it) of a closed window, (reason, None) for a closure that belongs to no
    evaluation, or (None, None) while it is open. Review finding 3: closure is decided over each prefix of the finished
    evaluations, so a window, once closed, stays closed: a later evaluation (a passing one after a failing one, a rerun after the
    last round) never reopens it. `loop_stop_at(ids)` is the improvement loop's own stop on the evaluations `ids`, or None."""
    if any(not instruction_only(record, committed_spec) for record in facts.candidates):
        return 'needs_person', None
    finished = [item for item in facts.evaluations if item.report is not None]
    for index in range(len(finished)):
        prefix = finished[:index + 1]
        reason = _prefix_reason(facts, prefix, committed_ref)
        if reason is None and loop_stop_at is not None and loop_stop_at({item.evaluation_id for item in prefix}):
            reason = 'loop_stopped'
        if reason is not None:
            return reason, prefix[-1].evaluation_id
    if facts.person_after_wake:
        return 'client_message', None
    if facts.cap is not None and facts.spent is not None and _retest_short(facts, finished, committed_ref):
        # review finding 2: what is left of the one cap cannot hold another retest: the newest evaluation closed it
        return 'spend', finished[-1].evaluation_id if finished else None
    return None, None


def _retest_short(facts: Facts, finished, committed_ref) -> bool:
    """Review round 3, whether what is left of the one cap is less than a retest of the newest finished evaluation's cases
    needs, by the admission's own rule (`self_test_estimate.shortfall` with `retest_floor`: the measured cost of a case of the
    committed build's newest complete self-test on that set, else the fixed floor), so the window closes exactly when the
    admission would refuse the retest. With no finished evaluation, one case at the fixed floor (`ONE_CASE`), as before."""
    from agentogami.hosts.self_test_estimate import case_share, retest_floor
    left = facts.cap - facts.spent
    newest = finished[-1].report if finished else None
    if not isinstance(newest, dict):
        return left < ONE_CASE
    rows = newest.get('cases') or ()
    cases = max(len(rows), 1)
    floor = retest_floor(((item.agent_version, item.report) for item in finished), committed_ref,
                         (newest.get('pins') or {}).get('set_sha256'))
    # A rule case of that report is REPEATS planned runs, as the admission counts them
    return left <= 0 or case_share(left, cases, getattr(finished[-1], 'repeated', 0)) < floor


def row_reason(facts: Facts, committed_spec: dict, committed_ref: dict) -> str | None:
    """Why the window is closed (rows only, no improvement-loop stop), or None while it is open."""
    return closure(facts, committed_spec, committed_ref)[0]


def wake_allowed(facts, committed_spec, committed_ref, evaluation_id, *, loop_stop_at=None) -> bool:
    """Whether this finished evaluation wakes the designer: only when the window was still open without it, and it is open
    after it or this very evaluation closed it (the closing turn: the designer reports and stops). A stop, a change that needs
    the person, a given-up wake and the wake bound wake nothing; nothing after the closing evaluation wakes it."""
    finished = [item.evaluation_id for item in facts.evaluations if item.report is not None]
    if evaluation_id not in finished:
        return False
    reason, at = closure(facts, committed_spec, committed_ref, loop_stop_at)
    if reason is None:
        return True
    if reason in SILENT or at is None:
        return False
    return at == evaluation_id


def _ref(record):
    return (record.scope.client_id, record.spec.name, record.spec.version, record.spec_hash)


def _key(ref):
    return (ref.get('client_id'), ref.get('name'), ref.get('version'), ref.get('spec_hash'))


@dataclass(frozen=True)
class Window:
    """What the status line says: whether a window is open, the rounds used of those allowed, why it closed, and the wake of
    the newest finished evaluation (pending, woken, given up, or None)."""
    open: bool
    used: int
    allowed: int
    reason: str | None
    wake: str | None = None


def window_of(facts, committed_spec, committed_ref, loop_stop_at=None) -> Window:
    reason, _ = closure(facts, committed_spec, committed_ref, loop_stop_at)
    finished = [item.evaluation_id for item in facts.evaluations if item.report is not None]
    latest = finished[-1] if finished else None
    wake = (None if latest is None else 'woken' if latest in facts.woken else 'pending' if latest in facts.pending
            else 'given_up' if latest in facts.given_up else None)
    return Window(open=reason is None, used=min(len(counted(facts.candidates)), facts.rounds), allowed=facts.rounds,
                  reason=reason, wake=wake)


def window_text(window: Window | None) -> str | None:
    """The status-line sentence, or None when the committed build's approval bound no window."""
    if window is None:
        return None
    if window.open:
        return (f'Autopilot window: open; rounds used {window.used} of {window.allowed}. You get a turn by yourself when a '
                'self-test of this build ends.')
    return f'Autopilot window: closed ({REASONS[window.reason]}); rounds used {window.used} of {window.allowed}.'


# --- host side: the committed build's window, the candidate admission, the wake -----------------------------------------

def _quality_scope(principal, wid):
    from agentogami.capabilities.quality.models import QualityScope
    return QualityScope(client_id=principal.client_id, tenant_id=principal.tenant_id, workspace_id=wid,
                        subject_id=principal.subject_id)


async def loop_stops(units, evaluation, principal, wid, ref, candidates):
    """`loop_stop_at(ids)`: the improvement loop's own stop (04.99 `next_step`) judged on the candidates' report cards among the
    evaluations `ids` only, so it is decided per prefix like the rest. `evaluation` is the host's QualityEvaluation (its
    `report_card` is the person's own read, so `principal` must be the current human owner). None when there is no candidate
    yet or it cannot be read (an unreadable step closes nothing and opens nothing: the rows still decide)."""
    if not candidates:
        return None
    from agentogami.capabilities.quality.improvement import Round, next_step, pins_of
    from agentogami.contracts import SpecRef
    from agentogami.hosts.quality_improvement import latest_evaluation, ref_of
    from agentogami.kernel.policy import scope_of
    try:
        scope = _quality_scope(principal, wid)
        async with units(scope_of(principal)) as uow:
            baseline = await latest_evaluation(uow.session, scope, SpecRef.model_validate(ref))
            evaluated = [(record, await latest_evaluation(uow.session, scope, ref_of(record))) for record in candidates]
        if baseline is None:
            return None
        pins = pins_of(await evaluation.report_card(principal, wid, baseline))
        cards = [(record, eid, None if eid is None else await evaluation.report_card(principal, wid, eid))
                 for record, eid in evaluated]
    except Exception:   # noqa: BLE001 - a projection
        log.warning('autopilot: the improvement step could not be read', exc_info=True)
        return None

    def stop_at(ids):
        # the rounds as they stood then: only the candidates already retested among `ids` (one made later is not yet a round)
        rounds = [Round(candidate_id=record.candidate_id, operations=record.request.operations, card=card)
                  for record, eid, card in cards if eid in ids]
        step = next_step(rounds, pins)
        return step.stop if step.kind == 'stop' else None
    return stop_at


async def loop_ahead(units, evaluation, products, client_root, principal, wid):
    """`loop_stops` of the committed build's window, read BEFORE an admission's unit takes its locks (the rule of that
    `_tools_ahead` follows), so the admission can honour the loop's own stop; None when there is nothing to read."""
    import asyncio
    from agentogami.hosts.build_approval import build_approval, committed_build_keys
    from agentogami.hosts.improvement_task import improvement_task_id
    from agentogami.hosts.quality_improvement import task_candidates
    from agentogami.kernel.policy import scope_of
    try:
        found = await asyncio.to_thread(committed_build_keys, products, principal, wid, client_root=client_root)
        if found is None:
            return None
        async with units(scope_of(principal)) as uow:
            approval = await build_approval(uow, principal, wid, found[2], authority=evaluation.authority)
            manifest = await bound_manifest(uow.session, principal.client_id, principal.tenant_id, approval.approval_id)
            if manifest is None:
                return None
            candidates = await task_candidates(uow.session, _quality_scope(principal, wid),
                                               improvement_task_id(principal.client_id, principal.tenant_id, approval.approval_id))
    except Exception:   # noqa: BLE001 - the admission's own reads refuse by name
        return None
    return await loop_stops(units, evaluation, principal, wid, manifest['spec_ref'], candidates)


async def committed_window(kernel, products, principal, wid, *, strict=False):
    """(Window, approval id, the approval's manifest, Facts) of the owned committed build's window, or None when there is no
    committed build, its approval cannot be proven, or that approval bound no window. Nor for a version the person returned to: a return
    is their choice of that version, never an order to go on changing it. `strict` (the wake): a committed build that
    cannot be read now (a busy workspace writer) raises `WindowUnreadable` instead of reading as "no window"."""
    import asyncio
    from agentogami.hosts.build_approval import UNPROVEN, build_approval, committed_build_keys, is_return
    from agentogami.kernel.policy import scope_of
    from agentogami.capabilities.quality.service import QualityRefused
    try:
        found = await asyncio.to_thread(committed_build_keys, products, principal, wid, client_root=kernel.client.root)
        if found is None or is_return(found[2]):
            return None
        keys = found[2]
        async with kernel.host.units(scope_of(principal)) as uow:
            approval = await build_approval(uow, principal, wid, keys, authority=kernel.composer._authority)
            manifest = await bound_manifest(uow.session, principal.client_id, principal.tenant_id, approval.approval_id)
            if manifest is None:
                return None
            facts = await read_facts(uow, _quality_scope(principal, wid), approval.approval_id, window_rounds(manifest),
                                     cap=cap_of(manifest))
    except QualityRefused as refused:
        if strict and str(refused) == UNPROVEN:
            raise WindowUnreadable(str(refused)) from None
        return None
    spec, ref = manifest['spec'], manifest['spec_ref']
    from agentogami.hosts.brain_improvement import ImprovementHost
    try:
        evaluation = ImprovementHost(kernel, products, kernel.composer._authority).evaluation
    except Exception:   # noqa: BLE001 - a projection: the rows still decide
        evaluation = None
    stops = None if evaluation is None else await loop_stops(kernel.host.units, evaluation, principal, wid, ref, facts.candidates)
    if evaluation is not None:
        from dataclasses import replace
        facts = replace(facts, gate_met=await gate_met_ids(evaluation, principal, wid, facts.evaluations))
    return window_of(facts, spec, ref, stops), approval.approval_id, manifest, facts, stops


async def gate_met_ids(evaluation, principal, wid, evaluations) -> frozenset:
    """The ids of the finished evaluations whose report card meets the Go live gate, read from the one roll-up the status
    line and Go live read (`QualityEvaluation.report_card`: the build lineage's baseline and the client's accepted risks). A card
    that cannot be read is not met."""
    from agentogami.contracts import GuardViolation
    met = set()
    for item in evaluations:
        if item.report is None or item.report.get('incomplete'):
            continue
        try:
            card = await evaluation.report_card(principal, wid, item.evaluation_id)
        except (GuardViolation, ValueError, KeyError):
            continue
        if (card.get('gates') or {}).get('eligible'):
            met.add(item.evaluation_id)
    return frozenset(met)


class WindowUnreadable(Exception):
    """The committed build could not be read now (a busy writer): the wake is tried again, its mark stays."""


async def window_left(uow, scope, approval_id):
    """Review finding 2: while the build's approval bound a window, every evaluation of that build (the first self-test, a rerun,
    a retest) and the critic share the ONE cap the card shows. What is left of it (cap less what the build's self-test and
    improvement tasks spent), or None when the approval bound no window (nothing changes then). A test or critic run still
    going refuses: its spend is not known yet. Round-2 review (Critical): the caller applies it to the limits AFTER the left-out
    ones are filled in, and gives it to the defaults as their budget."""
    from agentogami.capabilities.quality.service import QualityRefused
    manifest = await bound_manifest(uow.session, scope.client_id, scope.tenant_id, approval_id)
    cap = cap_of(manifest)
    if manifest is None or cap is None:
        return None
    spent = await window_spent(uow, scope.client_id, scope.tenant_id, approval_id)
    if spent is None:
        raise QualityRefused('a test or critic run of this build is still going; its result will appear on the status line '
                             'when it finishes')
    return max(cap - spent, 0)


def short_window_text(cap, left, cases, floor=None, repeated=0):
    """Review round 3: the P86 refusal when the window, not the card's cap, is what is short. (live run int155d-uc22-sonnet
    turn 5): it says the numbers (what is left of which cap, what a self-test of these cases needs), what is used up, what is
    still possible and what is not. The cap lives on the build card the client approves, so the way to more budget is a
    new card; nothing here raises or bypasses it. (W1): `floor` is the share of a case run the admission demanded
    (`self_test_estimate.retest_floor`, the committed build's measured case cost), so the figure is RERUNS x cases x floor, the
    admission's own rule; None is the fixed floor (`ONE_CASE` a case), as for every other self-test. `repeated` of the cases
    are rule cases, each REPEATS case runs (`self_test_estimate.case_runs`)."""
    from agentogami.hosts.self_test_estimate import case_runs, runs_words
    currency = (cap or {}).get('currency') or ''
    amount = (cap or {}).get('amount')
    of = f' of {currency} {amount / 1_000_000:.2f}' if type(amount) is int else ''
    measured = type(floor) is int and floor > 0
    need = (RERUNS * floor if measured else ONE_CASE) * max(case_runs(cases, repeated), 1)
    basis = ("what a case of this build's own self-test cost, with a margin" if measured
             else 'the cheapest case run measured')
    return (f'evaluation: the testing budget on the build card has {currency} {left / 1_000_000:.2f} left{of} (the self-test, '
            f'the retests and the critic share it), and a self-test of these {runs_words(cases, repeated)} needs {currency} '
            f'{need / 1_000_000:.2f} ({basis}, twice for each case): the Brain\'s own retests under this '
            'card are over (budget used up). Nothing was started. Still possible: tell the client the result so far and what you '
            'would change; put the change on a new build card (brain.build_agent), which brings its own testing budget and which '
            'the client approves; or the client may accept the result as it is, where the status line says they can. Not possible: '
            'another retest under this card, or more budget without the client\'s approval.')


def over_window_text(cap, left):
    currency = (cap or {}).get('currency') or ''
    return (f'the testing budget on the build card has {currency} {left / 1_000_000:.2f} left (the self-test, the retests and '
            'the critic share it); set total_limits.spend at most that, or ask the client on a new build card')


async def admit_candidate(uow, scope, approval_id, manifest, target, *, loop_stop_at=None):
    """Eval admission of a candidate under the build's own self-test task (the card's cap): only inside the window the build
    approval bound, for one of the improvement task's counted rounds, and only an instructions-only change. Anything else is a
    named refusal with no effect: the client is asked (a new build card)."""
    from agentogami.capabilities.quality import candidate_rows
    from agentogami.capabilities.quality.service import QualityRefused
    from agentogami.hosts.improvement_task import improvement_task_id
    bound = await bound_manifest(uow.session, scope.client_id, scope.tenant_id, approval_id)
    if bound is None:
        raise QualityRefused(f"evaluation target {target.version} is a candidate, not the committed build (the client's "
                             "build approval did not allow the Brain to retest changes by itself: a changed agent goes "
                             "to the client on a new build card)")
    rounds = window_rounds(bound)
    record = await candidate_rows.by_ref(uow.session, scope, target)
    if record is None:
        # Live round 1, row 12 (p11 turn 5): the brain named its candidate with version = the candidate_id; the old sentence
        # ("not a candidate made under this build's improvement task") was false, and the brain gave the window up
        raise QualityRefused(f"evaluation target {target.version} names no candidate of this workspace: name the candidate by "
                             "the agent_version edit_candidate returned (its spec reference; the version is not the "
                             "candidate_id), or the committed build by its own spec_ref, then call eval_run again")
    if record.request.task != improvement_task_id(scope.client_id, scope.tenant_id, approval_id):
        raise QualityRefused("evaluation target is not a candidate made under this build's improvement task")
    facts = await read_facts(uow, scope, approval_id, rounds, cap=cap_of(bound))
    if record.candidate_id not in {item.candidate_id for item in counted(facts.candidates)[:rounds]}:
        raise QualityRefused(f'evaluation target is beyond the {rounds} rounds the autopilot window allows')
    if not instruction_only(record, bound['spec']):
        raise QualityRefused("evaluation target changes more than the agent's instructions; the autopilot window allows "
                             "instructions-only changes, so ask the client (a new build card)")
    reason, _ = closure(facts, bound['spec'], bound['spec_ref'], loop_stop_at)
    if reason is not None:
        # A window closed because its budget is used up is the same cause as the admission's own budget refusal
        raise QualityRefused(f'the autopilot window is closed ({REASONS[reason]}); no candidate is retested by itself',
                             code='fixing_budget_used' if reason == 'spend' else 'autopilot_window_closed')
    return record


async def self_test_holds_cap(uow, task_id) -> bool:
    """Whether `task_id` is the improvement task of an approval that bound a window and an evaluation of that build's self-test
    task is admitted or running (it holds its admitted total of the one cap)."""
    from agentogami.hosts.improvement_task import is_improvement_task
    from agentogami.hosts.self_test_task import self_test_task_id
    from agentogami.hosts.task_schema import tasks
    from agentogami.kernel.state.repositories import in_scope
    task = (await uow.session.execute(select(tasks).where(*in_scope(tasks, uow.scope), tasks.c.task_id == task_id))).mappings().first()
    if task is None or not is_improvement_task(task):
        return False
    approval_id = (task.get('source_message') or {}).get('approval_id')
    if not approval_id or await bound_manifest(uow.session, task['client_id'], task['tenant_id'], approval_id) is None:
        return False
    selftest = self_test_task_id(task['client_id'], task['tenant_id'], approval_id)
    jobs = evaluation_jobs
    return (await uow.session.execute(select(jobs.c.op_id).where(jobs.c.client_id == task['client_id'],
        jobs.c.tenant_id == task['tenant_id'], jobs.c.claim['approval_id'].astext == approval_id,
        jobs.c.claim['request']['task'].astext == selftest, jobs.c.phase.in_(('admitted', 'running'))).limit(1))).first() is not None


async def improvement_shared_spend(uow, task) -> int:
    """Review finding 2: what the build's self-test task spent, when `task` is the host-made improvement task of an approval
    that bound a window (the critic then has only what is left of the ONE cap); 0 for every other task."""
    from agentogami.hosts.improvement_task import is_improvement_task
    from agentogami.hosts.self_test_task import self_test_task_id
    if not is_improvement_task(task):
        return 0
    approval_id = (task.get('source_message') or {}).get('approval_id')
    if not approval_id or await bound_manifest(uow.session, task['client_id'], task['tenant_id'], approval_id) is None:
        return 0
    selftest = self_test_task_id(task['client_id'], task['tenant_id'], approval_id)
    # round-2 review (2): an evaluation admitted but not yet spending holds its whole admitted total: the critic waits for it,
    # as an evaluation waits for a running critic (`window_left`), so the two can never together pass the one cap
    jobs = evaluation_jobs
    open_ = (await uow.session.execute(select(jobs.c.op_id).where(jobs.c.client_id == task['client_id'],
        jobs.c.tenant_id == task['tenant_id'], jobs.c.claim['approval_id'].astext == approval_id,
        jobs.c.claim['request']['task'].astext == selftest, jobs.c.phase.in_(('admitted', 'running'))).limit(1))).first()
    spent = None if open_ is not None else await _spent(uow, task['client_id'], task['tenant_id'], {selftest})
    if spent is None:
        from agentogami.contracts import GuardViolation
        raise GuardViolation('task allowance ended')   # a self-test of the build is still going: the critic waits for it
    return spent


async def mark_wanted(uow, claim, report) -> bool:
    """Whether the end of this evaluation should leave the wake mark (in the report's own unit): only when its approval bound a
    window that this evaluation finds open, or closes (review finding 3: a window already closed is never marked again)."""
    manifest = await bound_manifest(uow.session, claim.scope.client_id, claim.scope.tenant_id, claim.approval_id)
    if manifest is None:
        return False
    facts = await read_facts(uow, claim.scope, claim.approval_id, window_rounds(manifest))
    return wake_allowed(facts, manifest['spec'], manifest['spec_ref'], report.evaluation_id)


async def retested_candidates(uow, principal, wid, keys, committed_ref):
    """Review finding 10: the committed build's window candidates that were retested, oldest first, each as {candidate_id,
    instructions, passed, failed, could_not_run, of} from its newest finished retest; [] when the committed build's approval bound no window."""
    from agentogami.capabilities.quality.reporting import could_not_run
    from agentogami.hosts.build_approval import BUILD_TOOL as _TOOL
    ops = tables.operations
    approvals = (await uow.session.execute(select(ops.c.approval_id).where(ops.c.client_id == principal.client_id,
        ops.c.tenant_id == principal.tenant_id, ops.c.tool == _TOOL, ops.c.status == 'succeeded',
        ops.c.resource_key == f'brain:workspace:{wid}', ops.c.idempotency_key.in_(keys or ('-',)),
        ops.c.approval_id.isnot(None), ops.c.grant_id.is_(None)))).scalars().all()
    for approval_id in approvals:
        manifest = await bound_manifest(uow.session, principal.client_id, principal.tenant_id, approval_id)
        if manifest is None or manifest.get('spec_ref') != committed_ref:
            continue
        facts = await read_facts(uow, _quality_scope(principal, wid), approval_id, window_rounds(manifest))
        found = []
        for record in counted(facts.candidates)[:facts.rounds]:
            tests = [item for item in facts.evaluations if item.report is not None
                     and _key(item.agent_version) == _ref(record)]
            if tests:
                report = tests[-1].report
                totals = report.get('totals') or {}
                found.append({'candidate_id': record.candidate_id, 'instructions': record.spec.instructions,
                              'passed': totals.get('passed'), 'failed': totals.get('failed'),
                              'could_not_run': sum(could_not_run(case) for case in report.get('cases') or ()),
                              'of': totals.get('of')})
        return found
    return []


def wake_mark(evaluation_id) -> str:
    return WAKE_MARK + evaluation_id


def report_mark(evaluation_id) -> str:
    return REPORT_MARK + evaluation_id


def _marked(mark) -> str:
    """The evaluation id a wake or report mark names."""
    return mark.removeprefix(WAKE_MARK).removeprefix(REPORT_MARK)


async def wake_due(kernel, products, failures=None):
    """One pass over the durable marks of this client (the scanner's): each finished window self-test wakes the designer
    at most once, and each other finished self-test starts its one report (D-893). A mark stays when the conversation or the
    build is busy (the next pass tries again); a mark that keeps failing is given up after MAX_WAKE_FAILURES tries in this
    process (`failures`, the scan's own memory), which closes the window with a reason the client sees; every other outcome
    clears it."""
    from agentogami.contracts import Scope
    from agentogami.hosts.task_schema import tasks
    failures = {} if failures is None else failures
    client = kernel.spec_ref.client_id
    async with kernel.host.units(Scope.system(client)) as uow:
        rows = (await uow.session.execute(select(tasks).where(tasks.c.client_id == client,
            tasks.c.state.in_(('done', 'partial')),
            or_(*(tasks.c.waiting_reason.startswith(mark, autoescape=True) for mark in (WAKE_MARK, REPORT_MARK))),
            tasks.c.source_message['origin'].astext == 'self-test'))).mappings().all()
    woken = []
    for row in rows:
        key = (row['task_id'], row['waiting_reason'])
        try:
            run_id = await _wake_one(kernel, products, dict(row))
        except Exception:   # noqa: BLE001 - one mark's failure never stops the pass; the mark stays for the next one
            failures[key] = failures.get(key, 0) + 1
            log.warning('autopilot: wake of task %s failed (%d of %d)', row['task_id'], failures[key], MAX_WAKE_FAILURES,
                        exc_info=True)
            if failures[key] >= MAX_WAKE_FAILURES:
                await _give_up(kernel, dict(row))
                failures.pop(key, None)
            continue
        failures.pop(key, None)
        if run_id is not None:
            woken.append(run_id)
    return woken


async def _wake_one(kernel, products, task):
    """Wake the designer for the evaluation a mark names, when the window allows it; then clear the mark (or give it up, so
    the client sees the window could not go on). Returns the run id."""
    from agentogami.contracts import Conflict, ConflictKind
    from agentogami.kernel.budget.hooks import StartRefused
    mark = task['waiting_reason']
    evaluation_id = _marked(mark)
    try:
        outcome = await _start_wake(kernel, products, task, evaluation_id)
    except WindowUnreadable:
        raise      # counted by the pass; the mark stays
    except Conflict as conflict:
        if conflict.kind is ConflictKind.SESSION_BUSY:
            return None      # a person's turn (or another) holds the conversation: tried again at the next pass
        log.warning('autopilot: wake of evaluation %s refused (%s)', evaluation_id, conflict.kind.value)
        outcome = _GIVE_UP
    except StartRefused:
        # The owner cannot start a new run now (credits): no turn, and the window says so
        log.info('autopilot: wake of evaluation %s refused by the start gate', evaluation_id)
        outcome = _GIVE_UP
    if outcome is _GIVE_UP:
        await _give_up(kernel, task)
        return None
    await _clear(kernel, task, mark)
    return outcome


_GIVE_UP = object()


async def _give_up(kernel, task):
    """Review finding 5: a wake that cannot happen is never lost silently. The mark becomes `GIVEN_UP_MARK` + evaluation id, which
    closes the window ('wake_failed', on the status line and in Studio) until a later evaluation of the build reopens its task."""
    from agentogami.capabilities.tasks.host_tasks import replace_host_task_mark
    from agentogami.contracts import Scope
    from agentogami.hosts.self_test_task import SCHEMA
    mark = task['waiting_reason']
    async with kernel.host.units(Scope.system(task['client_id'])) as uow:
        await replace_host_task_mark(uow.session, SCHEMA, client_id=task['client_id'], tenant_id=task['tenant_id'],
                                     task_id=task['task_id'], mark=mark, by=GIVEN_UP_MARK + _marked(mark))


async def _clear(kernel, task, mark):
    from agentogami.capabilities.tasks.host_tasks import clear_host_task_mark
    from agentogami.contracts import Scope
    from agentogami.hosts.self_test_task import SCHEMA
    async with kernel.host.units(Scope.system(task['client_id'])) as uow:
        await clear_host_task_mark(uow.session, SCHEMA, client_id=task['client_id'], tenant_id=task['tenant_id'],
                                   task_id=task['task_id'], mark=mark)


async def _start_wake(kernel, products, task, evaluation_id):
    """The started run's id: the wake when the window allows it, else the report (D-893); None when there is nothing to say (the
    build changed, this evaluation already woke the designer, someone already spoke);
    `_GIVE_UP` when it should wake but cannot (the owner's authority is gone, the conversation is in chat mode). Raises
    Conflict(session_busy) or WindowUnreadable to be tried again."""
    from agentogami.capabilities.quality import evaluation_rows
    from agentogami.contracts import PrincipalKind, Scope
    from agentogami.hosts.self_test_task import self_test_task_id
    from agentogami.hosts.session_mode import selected_session_mode
    from agentogami.hosts.task_schema import links
    from agentogami.hosts.workspace_sessions import owned_workspace
    authority = kernel.composer._authority
    current = await authority.current(task['client_id'], task['tenant_id'], task['owner_subject_id'])
    if current is None or current.principal.kind is not PrincipalKind.USER or 'workspace.build' not in current.principal.scopes:
        return _GIVE_UP
    principal = current.principal
    async with kernel.host.units(Scope.system(task['client_id'])) as uow:
        row = (await uow.session.execute(select(evaluation_jobs).where(evaluation_jobs.c.client_id == task['client_id'],
            evaluation_jobs.c.tenant_id == task['tenant_id'], evaluation_jobs.c.evaluation_id == evaluation_id))).mappings().first()
        session = (await uow.session.execute(select(links.c.target).where(links.c.client_id == task['client_id'],
            links.c.tenant_id == task['tenant_id'], links.c.task_id == task['task_id'],
            links.c.kind == 'conversation'))).scalars().first()
    if row is None or row['phase'] not in ('completed', 'incomplete') or session is None:
        return None
    job = evaluation_rows._job(row)
    wid, approval_id = job.claim.scope.workspace_id, job.claim.approval_id
    if (task['task_id'] != self_test_task_id(task['client_id'], task['tenant_id'], approval_id)
            or job.claim.request.task != task['task_id'] or job.claim.scope.subject_id != principal.subject_id):
        return None
    found = await committed_window(kernel, products, principal, wid, strict=True)
    # the mark decides first: a self-test that ended with its window closed (the client took over) is reported, never fixed, also
    # where the loop's own stop, read only here, names this evaluation as the one that closed the window
    report = found is None or task['waiting_reason'].startswith(REPORT_MARK)
    if found is not None:
        _, _, manifest, facts, stops = found
        if found[1] != approval_id or evaluation_id in facts.woken:
            return None      # the build changed since (a rebuild, a restore), or this very end already woke the designer
        report = report or not wake_allowed(facts, manifest['spec'], manifest['spec_ref'], evaluation_id, loop_stop_at=stops)
    else:
        from agentogami.hosts.quality_starter import evaluation_superseded
        async with kernel.host.units(Scope.system(task['client_id'])) as uow:
            if await evaluation_superseded(uow.session, products, principal, job.claim.scope, approval_id,
                                           client_root=kernel.client.root, target=job.claim.request.agent_version):
                return None      # the result of an earlier build
    if await _spoken_since(kernel, task, session, evaluation_id, principal.subject_id):
        return None      # the client (or a turn) already spoke after the self-test ended: that turn read it; no second one
    workspace = await owned_workspace(products, kernel.host.units, principal, session)
    if workspace is None:
        return None
    mode = await selected_session_mode(products, kernel.host.units, principal, wid, session)
    if mode is None or mode.get('selected_mode') != 'work':
        return _GIVE_UP      # the client put the conversation in chat mode: nothing can be done by itself there
    # Codex continue_if_idle: the window was re-read just above; the admission itself is one unit (request-key reservation)
    if report:
        return await kernel.runtime._start_host_continuation(principal, session, REPORT_INPUT, REPORT_KEY + evaluation_id,
                                                             workspace=workspace, narrow_tools=REPORT_TOOLS)
    return await kernel.runtime._start_host_continuation(principal, session, WAKE_INPUT, WAKE_KEY + evaluation_id,
                                                         workspace=workspace)


async def _spoken_since(kernel, task, session, evaluation_id, subject_id) -> bool:
    """Whether a run of the conversation was admitted after this evaluation's report was stored (Codex continue_if_idle: only
    an idle conversation is continued). The woken run itself is admitted by request key, so a replay of it does not count."""
    from datetime import datetime, timezone
    from sqlalchemy import func
    from agentogami.contracts import Scope
    requests, runs = tables.run_requests, tables.runs
    async with kernel.host.units(Scope.system(task['client_id'])) as uow:
        report = (await uow.session.execute(select(evaluation_reports.c.report).where(
            evaluation_reports.c.client_id == task['client_id'], evaluation_reports.c.tenant_id == task['tenant_id'],
            evaluation_reports.c.evaluation_id == evaluation_id))).scalar()
        own = (await uow.session.execute(select(requests.c.run_id).where(requests.c.client_id == task['client_id'],
            requests.c.tenant_id == task['tenant_id'], requests.c.subject_id == subject_id,
            requests.c.request_key == request_key_digest(WAKE_KEY + evaluation_id)))).scalars().all()
        latest = (await uow.session.execute(select(func.max(runs.c.created_at)).where(runs.c.client_id == task['client_id'],
            runs.c.tenant_id == task['tenant_id'], runs.c.session_id == session, runs.c.run_id.notin_(own or ['-'])))).scalar()
    try:
        ended = datetime.fromisoformat((report or {})['completed_at']).astimezone(timezone.utc)
    except (KeyError, TypeError, ValueError):
        return False
    if latest is None:
        return False
    latest = latest if latest.tzinfo else latest.replace(tzinfo=timezone.utc)
    return latest > ended


# --- what Studio reads ---------------------------------------------------------------------------------------------------

from pydantic import BaseModel, ConfigDict   # noqa: E402


class AutopilotView(BaseModel):
    """The committed build's autopilot window as Studio shows it: whether the client's build approval bound one, whether it is
    still open, the rounds used of those allowed and why it closed (a REASONS key). Read-only, derived like the status line."""
    model_config = ConfigDict(extra='forbid', frozen=True)
    bound: bool
    open: bool
    used: int
    allowed: int
    reason: str | None
    # review finding 5: the wake of the newest finished self-test: 'pending' (the designer will be started), 'woken' (it was),
    # 'given_up' (it could not be: the client continues), or None. D-893: 'report' while the Brain's report of a finished
    # self-test that no open window follows is about to start, whether or not a window was bound
    wake: str | None = None


async def _report_pending(kernel, principal, wid) -> bool:
    """D-893: whether a finished self-test of the workspace still waits for its report turn (its task's durable mark)."""
    from agentogami.hosts.task_schema import tasks
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state.repositories import in_scope
    jobs = evaluation_jobs
    async with kernel.host.units(scope_of(principal)) as uow:
        return (await uow.session.execute(select(tasks.c.task_id).join(jobs, and_(jobs.c.client_id == tasks.c.client_id,
            jobs.c.tenant_id == tasks.c.tenant_id, tasks.c.waiting_reason == REPORT_MARK + jobs.c.evaluation_id)).where(
            *in_scope(tasks, uow.scope), jobs.c.workspace_id == wid).limit(1))).first() is not None


def autopilot_router(kernel, products, authenticator):
    """`GET /api/workspaces/{ws_id}/designer/autopilot`: the owner's read of the window (no write: a window is opened only by
    the build approval, and stopped by the run's own Stop)."""
    import asyncio
    from fastapi import APIRouter, Depends
    from agentogami.hosts.api import bearer
    router = APIRouter(prefix='/api/workspaces/{ws_id}/designer', tags=['designer'])

    # the principal's annotation is left out on purpose: this module uses postponed annotations, and the dependency names it
    @router.get('/autopilot', response_model=AutopilotView)
    async def read(ws_id: str, principal=Depends(bearer(authenticator))):
        await asyncio.to_thread(products.owned, principal, ws_id)
        found = await committed_window(kernel, products, principal, ws_id)
        report = 'report' if await _report_pending(kernel, principal, ws_id) else None
        if found is None:
            return AutopilotView(bound=False, open=False, used=0, allowed=0, reason=None, wake=report)
        window = found[0]
        return AutopilotView(bound=True, open=window.open, used=window.used, allowed=window.allowed, reason=window.reason,
                             wake=report or window.wake)
    return router
