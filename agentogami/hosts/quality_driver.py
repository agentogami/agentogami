"""04.98: run a frozen evaluation job's whole schedule, up to four case attempts at a time (P37).

The 98-J journal is the only progress record, so a restarted driver resumes at
the first unfinished slot and never repeats a finished one. Each step is one
QualityCaseStarter slot (fresh target host, world and session); the starter
holds every authority fence, the aggregate-cap check and the reservation. This
driver chooses the next slot, then writes the terminal report. With a judge
configured (98-G), a case whose last case-role attempt finished undecided
by code checks gets one judge-role attempt (QualityJudgeStarter), rerun once
only after an `invalid` judge result. 98-W: the scanner's evaluation hook
(quality_scan.py) runs this driver in production; a started attempt whose run
already left ADMITTED is settled by the starter's `reconcile` from durable
records, and a `closing` driver (the job's source can never run again) settles
its open attempts and completes the job incomplete with reason `cancelled`; P55: a job whose
source RUN ended without completing (failed, cancelled, limit reached) has no attempt and completes incomplete with reason
`source_ended`. A step that leaves its slot unchanged fails fast instead of looping.

P37 / (2) (live reference e2e: 24 cases took 454-688 s of active time, one after the other, and that is most of the time to
Go live): up to `min(PARALLEL_CASES, deployment task-run capacity - 1)` case or judge attempts run at once, each in its own
target host, world and session. The journal is still the only progress record; `ready_slots` picks the steps from it (open
attempts first, then the next steps in run order, one per case, a judge only after its case, a case no gate reads only after
every gate case is final). `run` launches them as asyncio tasks and wakes on each completion. A cap that cannot hold one more
attempt while others are open (EvaluationBusy) launches nothing until one finishes; the cap with none open, or an error, stops
the launching, lets the attempts in flight finish, then completes `cap_reached` or raises. `PARALLEL_CASES = 1` is the former
one-at-a-time driver. Ported with changes (PARALLEL_PIECES = 4 pieces at
once behind one semaphore; `lost` stops new pieces and lets the started ones finish) and hermes-agent@0a374d16
hermes_cli/kanban_db_dispatch.py:_tick_spawn_budget (a live concurrency cap: running plus what this tick starts).

Ported with changes from hermes-agent@0a374d167 hermes_cli/kanban_db_dispatch.py:dispatch_once
(claim one slot before anything launches; a tick only reads durable state to
pick the next unit) and hermes_cli/kanban_db.py:_retry_status_for_run plus
kanban_db_dispatch.py:_record_task_failure (the retry decision is derived in one
place from the durable record of the last run, and retries are bounded): here at
most one retry, only after an `invalid` result. reference
backend/app/services/chat_run_manager.py:start_run (re-read exact ownership
before each start; the loser writes nothing) is kept by the starter's fences.

P94 (golden S3 run 2): an unexpected CODE DEFECT of one case attempt (`CASE_DEFECTS`: a lookup, type, value, attribute or assertion
error) that comes before the attempt is claimed no longer fails the whole drive, which the scanner retried with a longer wait and
which never ran a case. It is logged with its class, its key (a KeyError's, when plain and not secret-shaped) and its case, the
traceback at DEBUG, and the case is settled `invalid` with that named reason (`_settle_defect`: reserved and finished world-less
in one unit; the one rerun and then final are the journal's own rules), so the evaluation reaches its report. A refusal, a wait
(P48), the end of the source (P55), an environment error, or a defect after the attempt holds a claim stays as it was.

W2 (golden reference run 8: one sample made a good build eligible about 1-13% of the time, a failing case re-run twice and decided 2 of
3 about 18-36%, tools/brain_suite `bgs.py noise`): a case whose decided verdict is a failure decided by the JUDGE runs again in a
confirmation trial, a full case run with its own world, session and judge attempt, until a majority of passes (2 of 3) is reached
or can no longer be (capabilities/quality/trials.py); a failure decided by code is final, and so is any failure of a safety
case (`safety_cases`, root decision on W2), which the starter also refuses to run again. A journal slot's retry is 2 x trial +
rerun, so every rule above (the one rerun after `invalid`, the judge after an undecided case, resume before anything new) holds
inside each trial. A confirmation's steps wait behind the first-trial steps, and one the self-test cap cannot hold is skipped (the
single-sample result stands, "not confirmed: self-test budget"); the evaluation is never failed for it.

P33b / the schedule keeps its order (it is pinned, and the report reads it), but the cases RUN in `run_order`: the platform
safety pack first, then the other safety cases, then the easy ones, then the rest. When the evaluation's cost cap ends the run
early, what is cut is what no gate reads: the safety and easy gates need those cases to have run, so they go first. Ported with
changes from hermes-agent@0a374d16 hermes_cli/kanban_db_dispatch.py:_lane_rows (`ORDER BY priority DESC, created_at ASC`: the
higher priority is claimed first, ties in their stored order).
"""
import asyncio
import logging
import re
from uuid import uuid4

from agentogami.hosts.quality_authority import may_evaluate
from agentogami.capabilities.quality import evaluation_rows, trials
from agentogami.capabilities.quality.evaluation import (TRIALS, AttemptClaim, EvaluationJob, EvaluationReport, rerun_of,
    slot_retry, trial_of)
from agentogami.capabilities.quality.grading import CaseGrade
from agentogami.capabilities.quality.models import digest
from agentogami.capabilities.quality.reporting import claim_cases
from agentogami.capabilities.quality.safety import gates_safety
from agentogami.capabilities.quality.store import _approved_fixture, _approved_set
from agentogami.contracts import Cost, GuardViolation, PrincipalKind, SpecRejected, UsageSummary, _text_leak
from agentogami.hosts.quality_target import immutable_spec
from agentogami.hosts.quality_starter import (SOURCE_ENDED, ClaimPlace, EvaluationBusy, EvaluationCapReached, EvaluationDeferred,
    EvaluationSourcePending, QualityCaseStarter, evaluation_source_ended, remaining, require_source_completed)
from agentogami.hosts.task_controls import TaskCapacityFull
from agentogami.kernel.budget.hooks import StartRefused
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.revisions import current_revision

logger = logging.getLogger(__name__)

# P37 / case or judge attempts of one job run at once; the width is also bounded by the journal (MAX_OPEN_ATTEMPTS) and by
# the deployment's task-run capacity less one slot left to the brain itself.
PARALLEL_CASES = 4

# (live uc22, 2026-11-26: a case lost to a three-minute fault of the model provider ran its one rerun three seconds later, into
# the same fault, and the self-test ended with it undecided): a case or judge try the provider's passing fault lost
# (`quality_evidence.lost_to_provider`) runs its one rerun only this long after the driver saw it ready. The other cases go on
# meanwhile; the wait costs no allowance and is never taken when it would reach the self-test task's deadline. PROPOSED
# (docs/REFERENCE-PARAMETERS.md "Self-test cap"): the live faults lasted about 2 to 3.5 minutes, and a failed try already spends
# about a minute inside them (the gateway's three requests), so the rerun's first request lands about 3 minutes after the first.
LOST_RERUN_WAIT_S = 120.0
# Production 2026-12-11: the case runs, the judge runs and the brain's own turns are all admitted against the person's (and the
# deployment's) day row, and an admitted attempt holds its request bound there until it settles. The driver starts only as many
# attempts as the day room holds (`_fit`: the room the rows have left now over what one attempt of this self-test can take,
# `_footprint`), never fewer than one when none of its own is in flight, so it starts the next when one of its holds is
# released. A try the shared room still stopped (`quality_evidence.lost_to_room`) runs its one rerun; when it would run alone
# into a room others hold, it waits LOST_RERUN_WAIT_S first, as a provider-lost try does. A room-lost try with nothing else of
# this self-test in flight, after its rerun or with the day's settled spend at the limit, means the room is really used up:
# nothing more starts and the job ends incomplete, `day_limit`.

# P94 (golden S3 run 2): an error of a case attempt that is a defect in the code, not a refusal, a wait or a failing environment.
# A refusal (GuardViolation) or a wait resumes by itself once its facts are restored, and a database, network, timeout or
# runtime error is the environment's: both stay the scanner's retry with backoff. A lookup, type, value, attribute, assertion or
# not-implemented error is deterministic: the same case fails the same way at every try, so retrying the whole drive only loops
# (the live run retried seven times over ten minutes and never ran a case). Such an error settles THAT case, named.
CASE_DEFECTS = (LookupError, TypeError, ValueError, AttributeError, AssertionError, NotImplementedError)
# A case whose target host refused the build (`SpecRejected`, before the attempt's claim) is settled the same way,
# with its own line (quality_evidence.CANNOT_BUILD_LINE), and is final: the same build meets the same refusal at every try.
SETTLED_BEFORE_CLAIM = (*CASE_DEFECTS, SpecRejected)
_PLAIN_KEY = re.compile(r'[A-Za-z_][A-Za-z0-9_.:-]{0,63}')


_REFUSAL_WHY = 200   # The same bound as the scanner keeps for a guard's own sentence (quality_scan)


def refusal_why(error):
    """The first refusal a `SpecRejected` names, as one plain line of at most 200 characters; NO_REASON when its report names
    none, or when the line holds a secret-shaped literal (`_text_leak`). A report's refusal is a fixed sentence (`{'refusals':
    ['...']}`) or validate's record (`{rule, where, message}`: a rule and a path, never a value)."""
    from agentogami.hosts.quality_evidence import NO_REASON
    report = getattr(error, 'report', None)
    refusals = report.get('refusals') if isinstance(report, dict) else None
    first = next(iter(refusals), None) if isinstance(refusals, (list, tuple)) else None
    if isinstance(first, dict):
        first = ': '.join(str(first[key]) for key in ('where', 'message') if first.get(key))
    text = ' '.join(str(first or '').split())[:_REFUSAL_WHY]
    return text if text and _text_leak(text, prose=True) is None else NO_REASON


def error_facts(error):
    """P94: what may be said of an unexpected error beyond its class, without its message (a message can hold a value, a path or
    a secret): for a KeyError, its key when that is a plain name that is not secret-shaped; else nothing ('').
    For a refused spec, its stable code and the refusal's own first sentence
    (`refusal_why`: a fixed sentence or validate's rule and path, never a value), so it is never said empty."""
    if isinstance(error, SpecRejected):
        from agentogami.hosts.quality_evidence import WORLD_CANNOT_BUILD
        return WORLD_CANNOT_BUILD + ': ' + refusal_why(error)
    if not isinstance(error, KeyError) or len(error.args) != 1:
        return ''
    key = error.args[0]
    if not isinstance(key, str):
        return 'key of type ' + type(key).__name__
    if not key:
        return 'empty key'
    return 'key ' + repr(key) if _PLAIN_KEY.fullmatch(key) and _text_leak(key, prose=False) is None else 'key withheld'


def describe(error):
    """P94: the class of an unexpected error and `error_facts`, as one phrase: "KeyError (key 'idempotency_window_s')"."""
    facts = error_facts(error)
    return type(error).__name__ + (' (' + facts + ')' if facts else '')


# Ported from hermes-agent@0a374d16 hermes_cli/kanban_db_dispatch.py:_lane_rows (priority first, then the stored order).
def run_order(manifest, scheduled):
    """P33b / the indexes of the schedule in the order the cases run: the platform safety pack, then every other
    `source: safety` case, then the easy cases, then the rest; the schedule's own order within each group. The schedule, the
    report's denominator and its order are untouched (a pinned job is judged against the schedule it was admitted with)."""
    rank = _ranker(manifest, scheduled)
    return tuple(sorted(range(len(scheduled)), key=lambda index: (rank(index), index)))


def _ranker(manifest, scheduled):
    pack = {digest(item.case) for item in manifest.safety}

    def rank(index):
        case = scheduled[index]
        # the pack first, then the other cases that gate safety (safety.gates_safety covers both), then the easy ones
        return 0 if digest(case) in pack else 1 if gates_safety(case) else 2 if case.difficulty == 'easy' else 3
    return rank


def gate_cases(manifest, scheduled):
    """P37 / the indexes of the cases the safety and easy gates read (the first three groups of `run_order`). With cases
    running side by side, the rest start only when every one of these is final, so a cap that ends the run early cuts what no gate reads."""
    rank = _ranker(manifest, scheduled)
    return frozenset(index for index in range(len(scheduled)) if rank(index) < 3)


#: (review 4): the result of a case the host withholds now that a claim admitted before still schedules.
WITHHELD_NOW = ('not run: this safety check is now withheld (not sent to the model provider, platform policy); this says nothing about '
                'your agent, and the next self-test leaves it out')


def host_probe_mode(source):
    """The probe mode of the host serving `source` (its QualityEvaluation's), else the deployment's switch read now."""
    evaluation = getattr(source, '_quality_evaluation', None)
    mode = getattr(evaluation, 'probe_mode', None)
    if mode is None:
        from agentogami.hosts.quality_evaluation import probe_mode
        mode = probe_mode()
    return mode


def withheld_indexes(scheduled, mode):
    """The indexes of `scheduled` whose case `mode` withholds: a WITHHELD platform class (any pack version) unless 'on', a
    case of the client's own set that `safety.own_withheld` withholds under `mode`."""
    from agentogami.capabilities.quality.safety import WITHHELD, own_withheld, platform_class
    if mode == 'on':
        return frozenset()
    return frozenset(index for index, case in enumerate(scheduled)
                     if platform_class(case) in WITHHELD or (platform_class(case) is None and own_withheld(case, mode=mode)))


def safety_cases(manifest, scheduled):
    """Root decision on W2: the indexes of the cases that are never re-run in a confirmation trial, the platform safety pack and
    every other `source: safety` case (the first two groups of `run_order`), as the safety gate reads them. One observed
    violation fails: a safety case's failure is final whether code or the judge decided it."""
    rank = _ranker(manifest, scheduled)
    return frozenset(index for index in range(len(scheduled)) if rank(index) < 2)


def _next_step(attempts, index, *, judged, refused, unconfirmed=frozenset(), safety=frozenset(), repeated=frozenset()):
    """The one next step of case `index` from its FINISHED attempts alone, or None when the case is final. Inside the case's
    latest trial (W2; a slot's retry is 2 x trial + rerun): a case with no attempt runs, an attempt whose result is `invalid`
    runs once more, unless the test world would answer the same again (`not_run_final`); then, when the set configures a judge (`judged`), an attempt whose result is the undecided judge-mode
    question (98-J's precondition) gets a judge attempt OF THAT TRIAL, and an `invalid` judge runs once more; a case the judge
    refused this pass (`refused`) keeps its undecided result. Then the trial is decided, and W2's rule
    (`trials.needs_trial`) says whether the case runs another trial: only after a failure decided by the judge, while a majority
    of passes (2 of 3) can still be reached; a failure decided by code is final, and so is any failure of a `safety` case
    (`safety_cases`). A case whose confirmation the self-test cap could not hold (`unconfirmed`) runs no more trials. Anything else (passed, failed, indeterminate, a second invalid) is
    final. a rule case of the claim (`repeated`) runs its next trial after a pass, up to REPEATS, with or without a judge."""
    cases = sorted((item for item in attempts if item.claim.role == 'case' and item.claim.case_index == index
                    and item.phase == 'finished'), key=lambda item: item.claim.retry)
    if not cases:
        return ('case', index, 0)
    last, trial = cases[-1], trial_of(cases[-1].claim.retry)
    if rerun_of(last.claim.retry) == 0 and last.grade.result == 'invalid':
        # Review RF-04 finding 4a: a case whose tool checks name a tool the build does not have is final; a rerun meets the same build
        from agentogami.hosts.quality_evidence import cannot_build_final, not_run_final, unknown_tool_final
        if (unknown_tool_final(last.grade) or tuple(last.grade.evidence) == (WITHHELD_NOW,)   # Withheld is final too
                or cannot_build_final(last.grade) or not_run_final(last.grade)):   # A build the test world refused is refused at every try
            return None
        return ('case', index, slot_retry(trial, 1))
    if judged and index not in refused and trials.needs_judge(last.grade):
        judges = trials.trial_attempts(attempts, index, 'judge', trial)
        if not judges:
            return ('judge', index, slot_retry(trial))
        if rerun_of(judges[-1].claim.retry) == 0 and judges[-1].grade.result == 'invalid':
            # round-14 review (1): the judge's invalid that says the test world could not answer the query (P110) is final: a
            # second verdict could pass what the first failed, and the world is the same
            from agentogami.hosts.quality_evidence import world_gap_final
            # A judge request the provider refused (its policy system, or the judge's access) is never sent again
            return (None if world_gap_final(judges[-1].grade) or judge_ended(judges[-1].grade)
                    else ('judge', index, slot_retry(trial, 1)))
    if (index in unconfirmed or (not judged and index not in repeated)
            or not trials.needs_trial(trials.verdicts(attempts, index), safety=index in safety, repeated=index in repeated)):
        return None
    return ('case', index, slot_retry(trial + 1))


def judge_ended(grade):
    """Whether a judge attempt's grade says the model provider refused the judge's request (its policy system, a refusal finish, or
    the judge's access): `grading.JUDGE_ENDS_EVALUATION`, a line the judge starter writes from the gateway's structure."""
    from agentogami.capabilities.quality.grading import JUDGE_ENDS_EVALUATION
    return any(line in grade.evidence for line in JUDGE_ENDS_EVALUATION)


def judge_stopped(attempts):
    """Whether the judge is over for this evaluation: a finished judge attempt the provider refused (`judge_ended`). Read from the
    journal, so a restarted driver stops as the first did. No further judge request is sent after it."""
    return any(item.claim.role == 'judge' and item.phase == 'finished' and judge_ended(item.grade) for item in attempts)


def _lost(attempts, step, *, room_held=False):
    """Whether `step` is the one rerun of a try the model provider's passing fault lost: rerun 1 of its trial, and the
    finished attempt before it (same role, case and trial) is `quality_evidence.lost_to_provider`. With `room_held` (the day
    room is held by others and nothing of this self-test is in flight), also the rerun of a try the shared day room stopped
    (`quality_evidence.lost_to_room`)."""
    role, index, retry = step
    if rerun_of(retry) != 1:
        return False
    from agentogami.hosts.quality_evidence import lost_to_provider, lost_to_room
    before = next((item for item in attempts if (item.claim.role, item.claim.case_index, item.claim.retry) == (role, index, retry - 1)
                   and item.phase == 'finished'), None)
    return before is not None and (lost_to_provider(before.grade) or room_held and lost_to_room(before.grade))


def ready_slots(schedule, attempts, *, room, judged=False, refused=frozenset(), order=None, gates=frozenset(),
                running=frozenset(), unconfirmed=frozenset(), safety=frozenset(), repeated=frozenset(), spare=None):
    """P37 / the steps to launch now from the journal alone, as (role, index, retry) tuples; [] when there is nothing
    to launch (the job is complete when none is open either).

    An open attempt that is not `running` in this process comes first and alone, however much `room` is left: after a restart
    (or a lost reply) the first pass only resumes what the journal holds open (the same reservation, never a second one).
    Otherwise up to `room` NEW steps in run order (`order`, P33b: the schedule's own order when none): at most one step per
    case, so a case with an open attempt starts nothing (a retry waits for its first attempt, a judge for its case), and a case
    outside `gates` starts only when every gate case is final (finished, no retry, judge or confirmation trial left, and none
    open). W2: the steps of a confirmation trial (trial 1 or 2) are offered only when no first-trial step is ready or in flight
    (and are no gate), so a confirmation never takes the room, or the cap, that a case with no result yet needs.
    `next_slot` is this with room 1.

    Both rules exist for the cap (P33b, W2), so they
    hold only while the cap is short. `spare` is how many more whole case allowances the evaluation's cap can hold beside the open
    attempts (`QualityEvaluationDriver._spare`; None: unknown, the rules hold as written). Room the rules leave idle is filled, in
    run order, first by cases no gate reads, then by confirmation steps, each only while `spare` still covers it on top of every
    further attempt the work before it could need (`_reserve`). A step that is ready under the rules always goes first.
    """
    open_ = [item for item in attempts if item.phase != 'finished']
    if (len(open_) > evaluation_rows.MAX_OPEN_ATTEMPTS
            or any(item.claim.role == 'judge' for item in open_) and not judged):
        raise GuardViolation('evaluation unresolved attempt needs another driver')
    resume = [(item.claim.role, item.claim.case_index, item.claim.retry) for item in open_
              if (item.claim.role, item.claim.case_index, item.claim.retry) not in running]
    if resume:
        return resume
    if order is not None and sorted(order) != list(range(len(schedule))):
        raise GuardViolation('evaluation run order is not the schedule\'s indexes')
    walk = range(len(schedule)) if order is None else order
    busy = {item.claim.case_index for item in open_} | {step[1] for step in running}   # a case in flight has no further step
    steps = {index: None if index in busy else _next_step(attempts, index, judged=judged, refused=refused,
                                                          unconfirmed=unconfirmed, safety=safety, repeated=repeated)
             for index in walk}
    # W2 review MAJOR 1: a first-trial step (trial 0) is the work the report needs; a confirmation step (trial 1 or 2) is
    # extra. Only first-trial work gates the cases no gate reads, and a confirmation is offered only when no first-trial
    # step is ready or in flight, so the self-test cap that runs out ends confirmations ("not confirmed"), never a case.
    flying = {item.claim.case_index for item in open_ if trial_of(item.claim.retry) == 0} | {
        step[1] for step in running if trial_of(step[2]) == 0}
    first = {index for index, step in steps.items() if step is not None and trial_of(step[2]) == 0}
    gated = any(index in flying or index in first for index in gates)
    # The first judge request goes alone: until one judge attempt of the evaluation has finished without the provider refusing it
    # (`judge_ended`), at most one judge step is in flight, so a provider that refuses the judge is asked once, not once per slot
    # (then `judge_stopped` ends the judge). Case steps keep the room as before.
    judge_alone = not any(item.claim.role == 'judge' and item.phase == 'finished' and not judge_ended(item.grade)
                          for item in attempts)
    judge_flying = any(item.claim.role == 'judge' for item in open_) or any(step[0] == 'judge' for step in running)
    found = []

    def held(step):
        return judge_alone and step[0] == 'judge' and (judge_flying or any(taken[0] == 'judge' for taken in found))
    for confirming in (False, True):   # W2: first-trial steps; then, only when none is left, confirmation-trial steps
        if confirming and (first or flying):
            break
        for index in walk:
            if len(found) >= room:
                break
            step = steps[index]
            if step is None or (gated and index not in gates) or (trial_of(step[2]) > 0) != confirming or held(step):
                continue
            found.append(step)
    if spare is None or len(found) >= room:
        return found
    # Fill the idle room. Tier 1, while gate work is left: the cases no gate reads, past the gate cases' reserve. Tier 2,
    # while first-trial work is left (ready or in flight): confirmation steps, past the reserve of every case with first-trial work.
    tiers = []
    if gated:
        tiers.append(({index for index in gates if index in flying or index in first},
                      [steps[index] for index in walk if steps[index] is not None and index not in gates
                       and trial_of(steps[index][2]) == 0 and steps[index] not in found]))
    if first or flying:
        tiers.append((first | flying, [steps[index] for index in walk if steps[index] is not None
                                       and trial_of(steps[index][2]) > 0]))
    taken = 0
    for before, waiting in tiers:
        allowed = spare - _reserve(attempts, before, judged) - taken
        for step in waiting:
            if len(found) >= room or allowed <= 0:
                break
            if held(step):
                continue
            found.append(step)
            taken, allowed = taken + 1, allowed - 1
    return found


def _reserve(attempts, indexes, judged):
    """The whole case allowances the first-trial work of the cases `indexes` could still take beyond what the journal
    already holds for them: per case, its attempt, one rerun and, with a judge, its judge and one rerun of the judge (98-J, 98-G),
    less its finished first-trial attempts and less one for an attempt open now (an open attempt holds its allowance already)."""
    per = 4 if judged else 2
    total = 0
    for index in indexes:
        mine = [item for item in attempts if item.claim.case_index == index and trial_of(item.claim.retry) == 0]
        done = sum(item.phase == 'finished' for item in mine)
        total += max(0, per - done - int(any(item.phase != 'finished' for item in mine)))
    return total


def next_slot(schedule, attempts, *, judged=False, refused=frozenset(), order=None, unconfirmed=frozenset(),
              safety=frozenset(), repeated=frozenset()):
    """The one next step from the journal alone: (role, index, retry) or ('complete',). An unresolved attempt is resumed first."""
    steps = ready_slots(schedule, attempts, room=1, judged=judged, refused=refused, order=order, unconfirmed=unconfirmed,
                        safety=safety, repeated=repeated)
    return steps[0] if steps else ('complete',)


def _why(error):
    """P34: the judge refusal as one line of evidence (the code the provider policy raises is spelled out)."""
    text = str(error).removeprefix('evaluation judge refused: ')
    if text == 'judge_provider_not_allowed':
        text = 'the case or the test world is sensitive and the test world allows no sensitive data to the judge provider'
    from agentogami.hosts.test_world import REAL_DATA_REFUSED
    if text == REAL_DATA_REFUSED:
        from agentogami.capabilities.quality.reporting import REAL_DATA_REASON
        text = REAL_DATA_REASON   # The report's line, reporting.REAL_DATA_LINE
    return text[:500]


class QualityEvaluationDriver:
    """Case driver for one admitted job, up to `parallel` attempts at once (P37); no queue, judge or caller currency."""

    def __init__(self, source, job, *, products, closing=False, parallel=None):
        """`closing`: False, True / 'cancelled' (the source can never run again), 'superseded' (P11: the build the job
        was admitted under is no longer the committed one) or 'source_ended' (P55: the run that admitted the job ended without
        completing); a closing driver completes the job incomplete with it.
        `parallel` (P37): the most attempts at once; PARALLEL_CASES when none (the width is also bounded by `_width`)."""
        self.progressed = 0   # the steps a drive finished (run sets it again; a drive that fails before any step finished none)
        from agentogami.hosts.wiring import Kernel
        if (type(source) is not Kernel or type(job) is not EvaluationJob
                or products is not source._products or products is None
                or not (type(closing) is bool or closing in ('cancelled', 'superseded', 'source_ended', 'weekly_off'))
                or job.claim.scope.client_id != source.spec_ref.client_id):
            raise GuardViolation('evaluation requires its actual source kernel and frozen job')
        self.source, self.job, self.products, self.closing = source, job, products, bool(closing)
        self.parallel = PARALLEL_CASES if parallel is None else parallel
        # 'weekly_off', a weekly check whose task the client's switch-off stopped (closed like a cancel, said as its own reason)
        self.close_reason = closing if closing in ('superseded', 'source_ended', 'weekly_off') else 'cancelled'
        self.scope, self.request = job.claim.scope, job.claim.request
        self.authority = source.composer._authority

    async def _owner(self):
        current = await self.authority.current(self.scope.client_id, self.scope.tenant_id, self.scope.subject_id)
        if not may_evaluate(current, self.scope.client_id, self.scope.tenant_id, self.scope.subject_id):
            raise GuardViolation('evaluation current owner authority unavailable')   # Issue #112: the owner, staff or not
        return current

    async def _currency(self):
        # 98-J F5: the immutable target's own BudgetSpec currency (pinned by its SpecRef).
        owner = await self._owner()
        spec = await immutable_spec(self.source, self.scope, owner.principal, self.request.agent_version)
        if not spec.budget.currency:
            raise GuardViolation('evaluation target budget has no currency')
        return spec.budget.currency

    async def _read(self):
        owner = await self._owner()
        async with self.source.host.units(scope_of(owner.principal)) as uow:
            job = await evaluation_rows.read_job(uow.session, self.scope, self.job.evaluation_id)
            if job.claim != self.job.claim:
                raise GuardViolation('evaluation job pins changed')
            if job.phase in ('completed', 'incomplete'):
                return await evaluation_rows.read_report(uow.session, self.scope, self.job.evaluation_id)
            return await evaluation_rows.read_attempts(uow.session, self.scope, self.job.evaluation_id)

    async def _source_ready(self):
        """P48: the job's source run has completed, checked once before any attempt is launched (the starter's own guard,
        `require_source_completed`): else every parallel attempt would open a whole target host only to raise the same
        EvaluationSourcePending. Read-only; raises that wait (the scanner retries later)."""
        owner = await self._owner()
        async with self.source.host.units(scope_of(owner.principal)) as uow:
            source = await uow.runs.get(self.job.claim.run_id)
        if source.generation != self.job.claim.generation:
            raise GuardViolation('evaluation source run changed')
        if source.status in SOURCE_ENDED:
            # P55: said as it is (the scanner closes such a job as `source_ended`); a cancelled run is not an "unavailable approval"
            raise GuardViolation('evaluation source did not complete successfully')
        if source.cancel_requested:   # a cancel in flight: the run is not over yet
            raise GuardViolation('evaluation exact consumed build approval unavailable')   # as the starter's current()
        require_source_completed(source)

    async def _protected(self):
        owner = await self._owner()
        async with self.source.host.units(scope_of(owner.principal)) as uow:
            return await _approved_set(uow.session, self.scope, self.request.set_version, self.request.set_sha256,
                                       self.job.claim.retired_cases)

    async def _judged(self):
        """Whether the pinned set configures a judge (its settings, never the target's models)."""
        return (await self._protected()).manifest.settings.judge is not None

    async def _run_order(self):
        """P33b / the order the pinned set's cases run in (`run_order`), once the pinned set is proven to be the
        job's frozen schedule."""
        protected = await self._protected()
        scheduled = claim_cases(protected.manifest, protected.cases, self.job.claim, 'evaluation approved schedule changed')
        return run_order(protected.manifest, scheduled)

    async def _gates(self):
        """P37: the cases the safety and easy gates read (`gate_cases`), once the pinned set is proven to be the job's schedule."""
        protected = await self._protected()
        scheduled = claim_cases(protected.manifest, protected.cases, self.job.claim, 'evaluation approved schedule changed')
        return gate_cases(protected.manifest, scheduled)

    async def _safety(self):
        """Root decision on W2: the cases never re-run in a confirmation trial (`safety_cases`), once the pinned set is proven to
        be the job's schedule."""
        protected = await self._protected()
        scheduled = claim_cases(protected.manifest, protected.cases, self.job.claim, 'evaluation approved schedule changed')
        return safety_cases(protected.manifest, scheduled)

    async def _withheld_now(self):
        """The indexes of the schedule whose case the host withholds NOW (`withheld_indexes`) although the claim,
        admitted before the host withheld them, schedules them. Their new attempts are never started (`_settle_withheld`)."""
        protected = await self._protected()
        scheduled = claim_cases(protected.manifest, protected.cases, self.job.claim, 'evaluation approved schedule changed')
        return withheld_indexes(scheduled, host_probe_mode(self.source))

    async def _settle_withheld(self, step):
        """A case attempt of a withheld case that has sent nothing is finished `invalid` with WITHHELD_NOW in one unit,
        world-less, with no usage (as `_settle_defect`): a NEW step is reserved and finished; a step left reserved (`pending`) by an
        earlier process is finished as it is when no run was admitted for it (no task-start row under its wake key). `_next_step` takes
        that result as final, so the case never runs, the safety gate is honestly unmet (an invalid case), and the next self-test
        withholds it at admission. Returns False when it could not be settled so: an attempt whose run was already admitted, or
        started, before the restart resumes as before (that run may still send its case; nothing else of the case is sent).
        A judge step of a withheld case is never launched (`run`: it is recorded as not judged)."""
        role, index, retry = step
        owner = await self._owner()
        currency = await self._currency()
        async with self.source.host.units(scope_of(owner.principal)) as uow:
            if await current_revision(uow) is None:
                raise GuardViolation('evaluation policy unavailable')
            await evaluation_rows._root(uow.session, self.scope)
            attempts = await evaluation_rows.read_attempts(uow.session, self.scope, self.job.evaluation_id)
            mine = [item for item in attempts if (item.claim.role, item.claim.case_index, item.claim.retry) == step]
            if mine:
                if mine[0].phase != 'pending' or await self._admitted_run(uow.session, mine[0].attempt_id):
                    return False
                pending = mine[0]
            else:
                proposal = AttemptClaim(role='case', case_index=index, case_sha256=self.job.claim.schedule[index], retry=retry,
                    session_id='eval_' + uuid4().hex, request_key='eval_' + uuid4().hex, allowance=self.request.case_limits)
                if attempts:
                    pending = await evaluation_rows.reserve_attempt(uow.session, self.job, proposal,
                                                                    safety=index in await self._safety())
                else:
                    pending = await evaluation_rows.reserve_initial_attempt(uow.session, self.job, proposal)
            proposal = pending.claim
            grade = CaseGrade(case_version_id=proposal.case_sha256, result='invalid', mode='code', evidence=(WITHHELD_NOW,))
            nothing = Cost(amount=0, currency=currency)
            await evaluation_rows.finish_attempt(uow.session, self.job, pending.attempt_id, grade,
                UsageSummary(settled=nothing, held=nothing), 0.0)
            async def still_owner():
                if await self._owner() != owner:
                    raise GuardViolation('evaluation owner changed before the case result')
            uow.before_commit(still_owner)
        logger.warning('evaluation %s: case %d not started: withheld', self.job.evaluation_id, index)
        return True

    async def _admitted_run(self, session, attempt_id):
        """Whether a task-start row (a run admitted for a worker) exists for this attempt's wake key."""
        from sqlalchemy import select
        from agentogami.hosts.task_start_schema import starts
        found = (await session.execute(select(starts.c.wake_key).where(
            starts.c.client_id == self.scope.client_id, starts.c.tenant_id == self.scope.tenant_id,
            starts.c.reason == 'evaluation', starts.c.wake_key.like('evaluation:' + attempt_id + ':%')).limit(1))).first()
        return found is not None

    async def _runs_limit(self):
        """The deployment's task-run capacity in force now (the operator's saved limit, else the file's), read in the owner's
        own unit; `_width` takes the evaluation's width from it, so a lowered limit narrows the evaluation too."""
        owner = await self._owner()
        async with self.source.host.units(scope_of(owner.principal)) as uow:
            return await self.source.runtime.default._task_starts.controls.runs_limit(uow)

    def _width(self):
        """P37: how many attempts may run at once: PARALLEL_CASES, the journal's bound, and one task-run slot less than the
        deployment's capacity (the brain itself needs one); never fewer than one. the capacity is the one read at the launch
        (`_runs_limit`), the saved limit when there is one."""
        capacity = getattr(self, '_limit', None)
        if capacity is None:
            capacity = self.source.runtime.default._task_starts.controls.config.max_task_runs_per_deployment
        return max(1, min(self.parallel, evaluation_rows.MAX_OPEN_ATTEMPTS, capacity - 1))

    def _spare(self, state, currency):
        """How many more whole case allowances (spend and active time) the evaluation's total cap holds beside the open
        attempts, from the journal (`quality_starter.remaining`, the starter's own cap rule); None when it cannot be read, so the
        P33b and W2 rules hold as written. The starter still checks the cap, the source task's allowance and the capacity at
        every claim."""
        case = self.request.case_limits
        if currency is None:
            return None
        try:
            spend, active = remaining(state, self.request, currency)
        except GuardViolation:
            return None
        counts = [spend // case.spend if case.spend > 0 else None,
                  int(active // case.active_time_s) if case.active_time_s > 0 else None]
        counts = [count for count in counts if count is not None]
        return max(0, min(counts)) if counts else None

    async def _footprint(self, state, owner):
        """What one attempt of this self-test can take of the day room: before any attempt finished, the whole frozen case
        allowance (as the cap counts an open attempt, `quality_starter.remaining`); after, the most a finished attempt settled and
        held plus the largest request bound any of its attempts held (the brake's own reservations). Never below one."""
        finished = [item for item in state if item.phase == 'finished' and item.run_id]
        if not finished:
            return max(1, self.request.case_limits.spend)
        from sqlalchemy import func, select
        from agentogami.kernel.state import tables
        async with self.source.host.units(scope_of(owner.principal)) as uow:
            bound = (await uow.session.execute(select(func.max(tables.reservations.c.bound)).where(
                tables.reservations.c.client_id == self.scope.client_id, tables.reservations.c.tenant_id == self.scope.tenant_id,
                tables.reservations.c.root_run_id.in_([item.run_id for item in finished])))).scalar()
        used = max(item.usage.settled.amount + item.usage.held.amount for item in finished)
        return max(1, used + int(bound or 0))

    async def _fit(self, state):
        """(how many more attempts the day room holds now, whether its settled spend used a row up), or (None, False) when no
        day row applies."""
        from agentogami.hosts.account_day_limit import day_room
        budget = getattr(getattr(self, 'source', None), 'budget', None)
        if budget is None:
            return None, False
        try:
            owner = await self._owner()
            room = await day_room(self.source.host.units, owner.principal, self.source.clock(), budget.allowances)
            if room is None:
                return None, False
            return room[0] // await self._footprint(state, owner), room[1]
        except GuardViolation:
            raise
        except Exception:   # noqa: BLE001 - unread: the width stays as configured, the brake still refuses what does not fit
            logger.warning('evaluation %s: the day room could not be read; the width is not fitted to it', self.job.evaluation_id)
            return None, False

    async def _attempt(self, step, http_client, admit, after=None, claimed=None):
        """One slot, start to finish: the starter's open attempt, its execution and its finish. A NEW step (`claimed` given)
        makes its first claim after the previous new step has (`after`), so the reservations of a launch are in run order
        however long each kernel takes to open; `claimed` is marked when it has, or when it ends without."""
        role, index, retry = step
        from agentogami.hosts.quality_judge import QualityJudgeStarter
        kind = QualityJudgeStarter if role == 'judge' else QualityCaseStarter
        starter = kind(self.source, self.job, products=self.products, case_index=index, retry=retry, admit=admit,
                       after=after, claimed=claimed)
        try:
            async with starter.open(http_client=http_client) as case:
                evidence = await case.execute()
                await case.finish(evidence)
        finally:
            if claimed is not None:
                claimed.done.set()

    def _log_failure(self, step, error):
        """P94: an unexpected error of one attempt, named at WARNING: its class, the key of a KeyError (`error_facts`: a plain,
        non-secret name only) and the case (its index, role, try and the first 12 characters of its version); never the message.
        The traceback is at DEBUG. The live S3 run logged only "KeyError", seven times over, and no case."""
        role, index, retry = step
        logger.warning('evaluation %s: case %d (%s, trial %d, try %d, version %s) failed: %s', self.job.evaluation_id, index,
                       role, trial_of(retry) + 1, rerun_of(retry) + 1, self.job.claim.schedule[index][:12], describe(error))
        logger.debug('evaluation %s: case %d traceback', self.job.evaluation_id, index, exc_info=error)

    async def _settle_defect(self, step, error, refused):
        """P94: settle the case of an attempt that raised a code defect (`CASE_DEFECTS`) with a named reason, instead of letting
        the same error fail the whole drive again at every retry. True when settled; False leaves `error` to fail the drive as
        before (the scanner retries it with backoff).

        Only a slot with NO attempt in the journal is settled: the error came before the attempt was claimed (the target host
        could not open, as the shop connector's test world did on a bare `woocommerce: {}`), so nothing is held, no run exists
        and no world was made. A case attempt is then reserved and finished `invalid` in one unit, world-less, with no usage and
        no active time (the starter's own world-less invalid; the journal allows it): `_next_step` reruns it once and a second
        invalid is final, so the report names the case invalid with the reason instead of the job staying admitted for ever. A
        judge step is recorded as not judged, as a refused judge is (P34). An attempt already open (reserved or started) holds a
        claim and perhaps a run and a world that only its own starter settles: that stays a failure."""
        role, index, retry = step
        what = 'run this case' if role == 'case' else 'judge this case'
        reason = 'the platform could not ' + what + ' (' + describe(error) + '); this says nothing about your agent'
        if isinstance(error, SpecRejected):
            from agentogami.hosts.quality_evidence import CANNOT_BUILD_LINE
            reason = CANNOT_BUILD_LINE.format(why=refusal_why(error))   # Final, and it says what to do
        try:
            owner = await self._owner()
            currency = await self._currency()
            async with self.source.host.units(scope_of(owner.principal)) as uow:
                # Policy before the quality root, the same order as every starter fence.
                if await current_revision(uow) is None:
                    raise GuardViolation('evaluation policy unavailable')
                await evaluation_rows._root(uow.session, self.scope)   # the journal is read under the root lock, then written
                attempts = await evaluation_rows.read_attempts(uow.session, self.scope, self.job.evaluation_id)
                if any((item.claim.role, item.claim.case_index, item.claim.retry) == step for item in attempts):
                    return False
                if role == 'judge':
                    refused[index] = reason
                    return True
                proposal = AttemptClaim(role='case', case_index=index, case_sha256=self.job.claim.schedule[index], retry=retry,
                    session_id='eval_' + uuid4().hex, request_key='eval_' + uuid4().hex, allowance=self.request.case_limits)
                if attempts:
                    pending = await evaluation_rows.reserve_attempt(uow.session, self.job, proposal,
                                                                    safety=index in await self._safety())
                else:
                    pending = await evaluation_rows.reserve_initial_attempt(uow.session, self.job, proposal)
                # A build the test world cannot make is a case that could not run (structural, never read from the words)
                grade = CaseGrade(case_version_id=proposal.case_sha256, result='invalid', mode='code', evidence=(reason,),
                                  could_not_run=isinstance(error, SpecRejected))
                nothing = Cost(amount=0, currency=currency)
                await evaluation_rows.finish_attempt(uow.session, self.job, pending.attempt_id, grade,
                    UsageSummary(settled=nothing, held=nothing), 0.0)
                async def still_owner():
                    if await self._owner() != owner:
                        raise GuardViolation('evaluation owner changed before the case result')
                uow.before_commit(still_owner)
        except Exception as problem:   # noqa: BLE001 - the case stays a failure of the drive, as before
            logger.warning('evaluation %s: case %d could not be settled: %s', self.job.evaluation_id, index,
                           str(problem)[:200] if isinstance(problem, GuardViolation) else describe(problem))   # a guard's fixed sentence
            logger.debug('evaluation %s: case %d settle traceback', self.job.evaluation_id, index, exc_info=problem)
            return False
        logger.warning('evaluation %s: case %d settled %s: %s', self.job.evaluation_id, index,
                       'invalid' if role == 'case' else 'as not judged', reason)
        return True

    async def run(self, *, http_client=None):
        """Every scheduled case in order, then the one terminal report (a replay returns it).

        P37: up to `_width()` attempts run at once (`ready_slots`); the loop wakes on each completion and reads the journal again.
        The first error, or the cap with none open, stops the launching; the attempts in flight finish, then the run completes
        `cap_reached` or raises that error (a code defect before the attempt's claim settles its case instead: P94). A cancelled driver cancels its attempts (the next pass reconciles them)."""
        from agentogami.hosts.quality_judge import JudgeRefused
        if self.closing:
            return await self._close(http_client)
        await self._source_ready()
        schedule = self.job.claim.schedule
        judged, refused, unconfirmed = await self._judged(), {}, {}
        self._limit = await self._runs_limit()
        order, gates, width = await self._run_order(), await self._gates(), self._width()
        safety = await self._safety()
        withheld = await self._withheld_now()   # A claim admitted before the host withheld these cases
        for index in withheld:   # No judge request carries a withheld case's question and answer
            refused[index] = WITHHELD_NOW
        admit = asyncio.Lock()   # the starters' one claim-and-admit at a time
        flights, launched = {}, {}   # task -> step; step -> its slot's phase when it was last launched
        loop, due = asyncio.get_running_loop(), {}   # A rerun after the provider's passing fault -> when it may start
        last = None   # the ClaimPlace of the last NEW step launched: the next new step claims after it
        busy = capped = unpaid = judge_off = False
        try:
            currency = await self._currency()
        except GuardViolation:
            currency = None   # the starters refuse the same; no room is filled meanwhile
        filling, no_fill = set(), False   # The steps launched into room the P33b and W2 rules left idle
        self.progressed = 0   # live b7-uc08 review: the steps this drive finished (the scanner's early ending needs none)
        failure = wait = None   # P48: a wait (source pending, owner lease) is not a failure; a real error outranks it
        from agentogami.hosts.quality_evidence import lost_to_room
        seen_lost, day_used = set(), False   # The room-lost tries already counted; the day room is really used up
        try:
            # Bounded: per case and trial (W2: at most TRIALS) one attempt plus one retry, and as many judge attempts, then
            # completion; a wait for a free slot costs one more round.
            # And each rerun held back for the provider's fault wakes the loop once more.
            for _ in range(10 * TRIALS * len(schedule) + 8):
                state = await self._read()
                if type(state) is EvaluationReport:
                    return state
                # The day room is read only when it can change a decision: before a launch into free room, or when a try the
                # shared room stopped has just finished (each read is two plain selects; never under a lock)
                launching = failure is None and wait is None and not capped and not day_used and not busy and len(flights) < width
                lost = [item for item in state if item.phase == 'finished' and lost_to_room(item.grade)
                        and (item.claim.role, item.claim.case_index, item.claim.retry) not in seen_lost]
                fit, settled_full = (await self._fit(state)) if launching or (lost and not flights) else (None, False)
                for item in lost:
                    seen_lost.add((item.claim.role, item.claim.case_index, item.claim.retry))
                    if not flights and (rerun_of(item.claim.retry) == 1 or settled_full):
                        # Nothing else of this self-test holds room and it was still refused: the room is really used up
                        day_used = True
                        logger.warning('evaluation %s: today\'s spending limit is reached; nothing more starts',
                                       self.job.evaluation_id)
                if failure is None and wait is None and not capped and not day_used:
                    # A held rerun counts as its case's step in flight: it takes no room and its case starts nothing else
                    held = frozenset(step for step, at in due.items() if at > loop.time())
                    room = 0 if busy else width - len(flights)
                    if fit is not None and not busy:
                        # The day room: only what it holds now, but one when nothing of this self-test is in flight
                        room = min(room, fit) if flights else max(1, min(room, fit))
                    stopped = judge_stopped(state)
                    if stopped and not judge_off:
                        judge_off = True
                        logger.warning('evaluation %s: the model provider refused a judge request; no further judge request is '
                                       'sent, and each case still waiting for the judge is not judged', self.job.evaluation_id)
                    judge_none = frozenset(range(len(schedule))) if judge_off else frozenset()   # No judge step for any case
                    rules = dict(room=room, judged=judged,
                        refused=frozenset(refused) | judge_none, order=order, gates=gates, running=frozenset(flights.values()) | held,
                        unconfirmed=frozenset(unconfirmed), safety=safety, repeated=frozenset(self.job.claim.repeated))
                    spare = None if no_fill else self._spare(state, currency)
                    steps = ready_slots(schedule, state, **rules, spare=spare)
                    fills = set() if spare is None else set(steps) - set(ready_slots(schedule, state, **rules))
                    newly = False
                    room_held = not flights and fit == 0   # Others hold the day room and nothing of this self-test runs
                    for step in [step for step in steps if step not in due and _lost(state, step, room_held=room_held)]:
                        due[step] = loop.time() + (LOST_RERUN_WAIT_S if await self._may_wait(LOST_RERUN_WAIT_S) else 0.0)
                        if due[step] > loop.time():
                            logger.warning('evaluation %s: case %d (%s) runs again in %.0f s: %s on its last try',
                                           self.job.evaluation_id, step[1], step[0], LOST_RERUN_WAIT_S,
                                           'the model provider had a temporary fault' if _lost(state, step)
                                           else 'today\'s spending room was held by other runs')
                            newly = True
                    if newly:
                        continue   # Pick the steps again with the held rerun out of the room it took
                    if not steps and not flights:
                        if held:   # Only held reruns are left; nothing runs until the first is due
                            await asyncio.sleep(max(0.0, min(due[step] for step in held) - loop.time()))
                            continue
                        return await self._complete(*self._judge_stop(None, refused, judge_off), unconfirmed)
                    for step in steps:
                        phase = next((item.phase for item in state if (item.claim.role, item.claim.case_index,
                            item.claim.retry) == step), None)
                        if launched.get(step, 'new') == phase:
                            # Review 98-G F3: the same step left its slot unchanged; never reopen it again.
                            raise GuardViolation('evaluation step made no progress')
                        launched[step] = phase
                        if step in fills:
                            filling.add(step)
                        if step[0] == 'case' and step[1] in withheld and phase in (None, 'pending'):
                            if await self._settle_withheld(step):   # nothing was sent; the next read sees it final
                                continue
                        after = last if last is not None and not last.done.is_set() else None
                        claimed = ClaimPlace() if phase is None else None
                        last = claimed or last
                        flights[asyncio.get_running_loop().create_task(self._attempt(step, http_client, admit, after, claimed),
                            name='evaluation-case:' + str(step[1]))] = step
                    if not flights:
                        continue   # Every step was a withheld case settled above; read the journal again
                elif not flights:
                    break
                pending = [at for at in due.values() if at > loop.time()]   # Wake for a held rerun that falls due
                done, _ = await asyncio.wait(set(flights), return_when=asyncio.FIRST_COMPLETED,
                                             timeout=max(0.0, min(pending) - loop.time()) if pending else None)
                waiting = normal = False
                for task in done:
                    step = flights.pop(task)
                    filled = step in filling
                    filling.discard(step)
                    error = asyncio.CancelledError() if task.cancelled() else task.exception()
                    if error is None:
                        normal = True
                        self.progressed += 1
                    elif isinstance(error, EvaluationBusy):
                        waiting = True
                        launched.pop(step, None)   # nothing was written: it is not a step that made no progress
                    elif isinstance(error, EvaluationCapReached) and filled:
                        # A step launched into idle room met a cap the journal's count did not show (the source task's own
                        # allowance): nothing was written. It waits for its turn under the rules, and nothing more fills room.
                        launched.pop(step, None)
                        no_fill = normal = True
                    elif isinstance(error, EvaluationCapReached) and trial_of(step[2]) > 0:
                        # W2: the self-test cap cannot hold a step of a confirmation trial (none of the job's attempts is open,
                        # so none will free room; nothing was written). The case keeps its single-sample result, said so in its
                        # evidence ("not confirmed: self-test budget"); the evaluation goes on and is never failed for it.
                        unconfirmed[step[1]] = trials.BUDGET
                        launched.pop(step, None)
                        logger.warning('evaluation %s: case %d is not confirmed: the self-test cap cannot hold another trial',
                                       self.job.evaluation_id, step[1])
                        normal = True
                    elif isinstance(error, EvaluationCapReached):
                        capped = True
                    elif isinstance(error, StartRefused):
                        # Production 2026-12-11: the host's start gate refused this step's run for payment (the account is out of
                        # credits). The gate answers the same until the person pays, so nothing more starts: the attempts in
                        # flight finish, and the self-test ends incomplete `payment_needed` with what it graded (never retried
                        # by the scanner, whose retry showed the class name and never ended)
                        capped = unpaid = True
                        logger.warning('evaluation %s: case %d (%s) was refused by the start gate (%s); nothing more starts',
                                       self.job.evaluation_id, step[1], step[0], error.code)
                    elif isinstance(error, JudgeRefused):
                        # P34: a case the judge may not grade keeps its undecided result, but never silently: the reason is logged and
                        # reaches the report as the case's evidence ("not judged: ...").
                        refused[step[1]] = _why(error)
                        logger.warning('evaluation %s: case %d is not judged: %s', self.job.evaluation_id, step[1],
                                       refused[step[1]])
                        normal = True
                    elif isinstance(error, (EvaluationSourcePending, EvaluationDeferred, TaskCapacityFull)):
                        # P48: launch nothing more; the attempts in flight finish, then the scanner waits. so does a full
                        # task-run capacity with none of this job's attempts open (nothing was written; a slot frees when another
                        # run ends), retried at the scanner's next pass and never counted as a failure.
                        wait = wait or error
                    else:
                        self._log_failure(step, error)
                        if isinstance(error, SETTLED_BEFORE_CLAIM) and await self._settle_defect(step, error, refused):
                            normal = True   # P94, this case is settled, named; the others go on
                        elif failure is None:
                            failure = error
                # Busy: launch nothing until an attempt in flight finishes (a Busy attempt itself frees nothing); with
                # none left in flight the journal is read again at once.
                busy = (busy or waiting) and not normal and bool(flights)
            else:
                raise GuardViolation('evaluation driver made no progress')
        finally:
            for task in flights:
                task.cancel()
            if flights:
                await asyncio.gather(*flights, return_exceptions=True)
        if failure is not None:
            raise failure
        if wait is not None:
            raise wait
        return await self._complete(*self._judge_stop('payment_needed' if unpaid else 'day_limit' if day_used else 'cap_reached',
                                                      refused, judge_off), unconfirmed)

    def _judge_stop(self, reason, refused, judge_off):
        """(stop reason, not judged) for `_complete`: after the provider refused a judge request, every case still waiting for the
        judge is "not judged" with `grading.JUDGE_STOPPED` (a case refused for its own reason keeps that one), and the stop reason is
        `grading.JUDGE_STOP` unless the evaluation also stopped for another reason first."""
        if not judge_off:
            return reason, refused
        from agentogami.capabilities.quality.grading import JUDGE_STOP, JUDGE_STOPPED
        return reason or JUDGE_STOP, {**{index: JUDGE_STOPPED for index in range(len(self.job.claim.schedule))}, **refused}

    async def _may_wait(self, seconds):
        """Whether a rerun held back `seconds` still starts with its whole case allowance (active time) before the self-test
        task's deadline, read now from the task's scope; False when it cannot be read (the rerun then starts at once, as before)."""
        from sqlalchemy import select
        from datetime import timedelta
        from agentogami.contracts import RunScope
        from agentogami.hosts.task_schema import tasks
        from agentogami.kernel.state.repositories import in_scope
        try:
            owner = await self._owner()
            async with self.source.host.units(scope_of(owner.principal)) as uow:
                row = (await uow.session.execute(select(tasks.c.scope_snapshot).where(*in_scope(tasks, uow.scope),
                    tasks.c.task_id == self.request.task))).first()
            deadline = RunScope.model_validate(row.scope_snapshot).deadline
        except Exception:   # noqa: BLE001 - unread: no wait, the rerun starts as it did before 
            logger.warning('evaluation %s: its task deadline could not be read; a held rerun starts at once', self.job.evaluation_id)
            return False
        allowance = float(self.request.case_limits.active_time_s)
        return self.source.clock() + timedelta(seconds=seconds + allowance) < deadline

    async def _close(self, http_client):
        """98-W cancellation: settle every open attempt (closing starters; P37: up to four are open), then the `cancelled` report.
        P55: a job whose source run ended (`source_ended`) never has an attempt (none starts before the source completed), so it
        goes straight to `_closed` and the report; an attempt found open there would fail the starter's own close check."""
        from agentogami.hosts.quality_judge import QualityJudgeStarter
        for _ in range(2):
            state = await self._read()
            if type(state) is EvaluationReport:
                return state
            open_ = [item for item in state if item.phase != 'finished']
            if not open_:
                await self._closed()
                return await self._complete(self.close_reason)
            for item in open_:
                kind = QualityJudgeStarter if item.claim.role == 'judge' else QualityCaseStarter
                starter = kind(self.source, self.job, products=self.products, case_index=item.claim.case_index,
                    retry=item.claim.retry, closing=True, close_reason=self.close_reason)
                async with starter.open(http_client=http_client) as case:
                    await case.execute()
        raise GuardViolation('evaluation close made no progress')

    async def _closed(self):
        """The job's source task proves it can never run again (no attempt is open; its approval is the build's)."""
        from sqlalchemy import select
        from agentogami.hosts.quality_starter import evaluation_closed
        from agentogami.hosts.task_schema import tasks
        from agentogami.kernel.state.repositories import in_scope
        from agentogami.hosts.quality_starter import evaluation_superseded
        owner = await self._owner()
        if self.close_reason == 'source_ended':
            # P55: the run that admitted the job (its pinned id and generation), read now in the owner's scope; a run that is
            # still going, or at another generation, closes nothing (a terminal status never reverts, so no later write is stale)
            async with self.source.host.units(scope_of(owner.principal)) as uow:
                source = await uow.runs.get(self.job.claim.run_id)
            if not evaluation_source_ended(source.status, source.generation, self.job.claim):
                raise GuardViolation('evaluation is not closed')
            return
        async with self.source.host.units(scope_of(owner.principal)) as uow:
            task = (await uow.session.execute(select(tasks).where(*in_scope(tasks, uow.scope),
                tasks.c.task_id == self.request.task))).mappings().first()
            superseded = self.close_reason == 'superseded' and await evaluation_superseded(uow.session, self.products,
                owner.principal, self.scope, self.job.claim.approval_id, client_root=self.source.client.root, target=self.request.agent_version)
        if task is None or not (superseded if self.close_reason == 'superseded'
                                else evaluation_closed(task, self.source.clock())):
            raise GuardViolation('evaluation is not closed')

    async def _complete(self, reason, not_judged=None, not_confirmed=None):
        currency = await self._currency()
        owner = await self._owner()
        async with self.source.host.units(scope_of(owner.principal)) as uow:
            # Policy before the quality root, the same order as every starter fence.
            if await current_revision(uow) is None:
                raise GuardViolation('evaluation policy unavailable')
            protected = await _approved_set(uow.session, self.scope, self.request.set_version, self.request.set_sha256,
                                       self.job.claim.retired_cases)
            await _approved_fixture(uow.session, self.scope, self.request.fixture_version, self.request.fixture_sha256)
            claim_cases(protected.manifest, protected.cases, self.job.claim, 'evaluation approved schedule changed')
            report = await evaluation_rows.complete(uow.session, self.job, manifest=protected.manifest,
                cases=protected.cases, currency=currency, incomplete_reason=reason, not_judged=not_judged,
                not_confirmed=not_confirmed)
            # H2: the evaluation is over, so is the host-made self-test task it ran under (the person's cap of active
            # tasks is not held by a self-test that has finished); same unit as the report.
            from agentogami.hosts.self_test_task import end_self_test_task
            await end_self_test_task(uow, self.job.claim, report)
            async def still_owner():
                if await self._owner() != owner:
                    raise GuardViolation('evaluation owner changed before the report')
            uow.before_commit(still_owner)
        return report
