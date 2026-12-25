"""Bakery run 1 (D4, I1): the open self-tests of a build as facts, from rows the platform already has.

Two readers use it: the designer's status line (how long a self-test has been running and how many cases are done, so the
brain neither polls nor guesses) and the eval_run admission (a second evaluation of a build that already has one open is
refused by name). Nothing here is invented: the cases total is the claim's schedule, the cases done are the finished
case attempts (a case that still waits for its judge is not done), and the start is the created_at of the run that
admitted the evaluation. Read-only; it takes no lock.
"""
from __future__ import annotations

from sqlalchemy import select

from agentogami.capabilities.quality.tables import evaluation_attempt_states, evaluation_jobs
from agentogami.kernel.state import tables

OPEN_PHASES = ('admitted', 'running')
# The statuses of a run that has neither completed nor ended (contracts.RunStatus less TERMINAL_RUN_STATUSES)
_NOT_ENDED = ('admitted', 'running', 'waiting_approval', 'interrupted', 'needs_reconciliation')
WAITING_TURN = 'admitted; its cases start when the turn that started it ends'


def _needs_judge(outcome) -> bool:
    return (outcome.get('result') == 'indeterminate' and outcome.get('mode') == 'judge' and not outcome.get('incomplete'))


def _done(rows, repeated=frozenset(), *, runs=True) -> int:
    """How much of the self-test has its answer: a person reads this number, and it never goes down.

    A case's attempts run one after another: in each trial its answer, that answer's one rerun, its judge, the judge's one rerun (W2: a
    slot's retry is 2 x trial + rerun). So its finished attempts have one order, whatever order the rows come in, and a later read
    only adds to the end of it. The count of a case is the most any beginning of that order was worth (`_worth`): what was
    counted once stays counted while a rerun or a confirming trial goes on."""
    finished = {}
    for row in rows:
        if row.phase == 'finished':
            finished.setdefault(row.case_index, []).append(row)
    count = 0
    for index, tries in finished.items():
        tries.sort(key=lambda row: (row.retry // 2, row.role == 'judge', row.retry))
        count += max(_worth(tries[:end], index in repeated, runs) for end in range(1, len(tries) + 1))
    return count


def all_asked(rows, cases) -> bool:
    """Whether every question of the self-test has been asked at least once: what is left is the checking of the answers (and asking some
    of them again), whatever the count says."""
    return cases > 0 and len({row.case_index for row in rows if row.role == 'case' and row.phase == 'finished'}) >= cases


def _worth(tries, rule, runs) -> int:
    """What the finished attempts of one case (in their order) count for. A question: 1 once an attempt needs no judge (`_needs_judge`, as
    in evaluation_rows) or its judge finished. A rule case (of the claim's `repeated`): each decided run, and all REPEATS once no more will
    run; with `runs=False` it is one case, done when its runs are over. It runs again after a run that passed or missed only the
    fact check (`trials.needs_trial`), and a run whose first try gave no result is not decided while its rerun may still pass."""
    from agentogami.capabilities.quality.evaluation import REPEATS
    if not rule:
        return int(any(row.role == 'judge' or not _needs_judge(row.outcome or {}) for row in tries))
    last = {}
    for row in tries:
        last[row.retry // 2] = row   # the trial's newest: its judge once it has one
    decided = []
    for trial in range(REPEATS):
        outcome = (last[trial].outcome or {}) if trial in last else None
        if outcome is None or (last[trial].role != 'judge' and _needs_judge(outcome)) or (
                outcome.get('result') == 'invalid' and last[trial].retry % 2 == 0 and not outcome.get('could_not_run')):
            break
        decided.append(outcome.get('result') == 'passed' or outcome.get('fact_check') is not None)
    over = bool(decided) and (not decided[-1] or len(decided) >= REPEATS)
    return (REPEATS if over else len(decided)) if runs else int(over)


async def open_evaluations(conn, *, client_id, tenant_id, workspace_id, agent_version=None, now=None,
                           except_op=None) -> list[dict]:
    """The workspace's open (admitted or running) evaluations, oldest first:
    {evaluation_id, phase, done, total, started_s, started_at, cases_done, cases_total, all_asked[, runs][, waiting_turn]}; `started_s` and `started_at` (the
    admitting run's created_at) are None when that run cannot be read. `done` and `total` count case runs (a rule case is
    REPEATS of them; `runs` is True when the claim has one), `cases_done` and `cases_total` count cases; `all_asked`: `all_asked` above.
    `agent_version` (the SpecRef as a JSON dict) keeps only the evaluations of that build; `except_op` leaves out one
    job (the admission being replayed); `now` is the host clock's instant."""
    jobs = evaluation_jobs
    rows = (await conn.execute(select(jobs.c.evaluation_id, jobs.c.op_id, jobs.c.claim, jobs.c.phase).where(
        jobs.c.client_id == client_id, jobs.c.tenant_id == tenant_id, jobs.c.workspace_id == workspace_id,
        jobs.c.phase.in_(OPEN_PHASES)).order_by(jobs.c.evaluation_id))).all()
    found = []
    for evaluation_id, op_id, claim, phase in rows:
        if op_id == except_op or (agent_version is not None
                                  and (claim.get('request') or {}).get('agent_version') != agent_version):
            continue
        states = evaluation_attempt_states
        attempts = (await conn.execute(select(states.c.case_index, states.c.role, states.c.retry, states.c.phase,
            states.c.outcome).where(states.c.client_id == client_id, states.c.tenant_id == tenant_id,
            states.c.op_id == op_id))).all()
        admitting = (await conn.execute(select(tables.runs.c.created_at, tables.runs.c.status).where(
            tables.runs.c.client_id == client_id, tables.runs.c.tenant_id == tenant_id,
            tables.runs.c.run_id == claim.get('run_id')))).first()
        started = None if admitting is None else admitting.created_at
        # A self-test's cases start only once the run (the turn) that admitted it has completed (P48,
        # quality_starter.require_source_completed); while that turn goes on, the self-test has not begun
        waiting = admitting is not None and admitting.status in _NOT_ENDED
        seconds = None if started is None or now is None else max(0, int((now - started).total_seconds()))
        # With rule cases the counts are case runs, a rule case REPEATS of them
        from agentogami.hosts.self_test_estimate import case_runs
        repeated = frozenset(claim.get('repeated') or ())
        cases = len(claim.get('schedule') or ())
        found.append({'evaluation_id': evaluation_id, 'phase': phase, 'done': _done(attempts, repeated),
                      'total': case_runs(cases, len(repeated)), 'started_s': seconds, 'started_at': started,
                      'cases_done': _done(attempts, repeated, runs=False), 'cases_total': cases, 'all_asked': all_asked(attempts, cases),
                      **({'runs': True} if repeated else {}), **({'waiting_turn': True} if waiting else {})})
    return found


def minutes_ago(seconds) -> str:
    """'started about N minutes ago' without a false precision: under a minute is "under a minute"."""
    if seconds is None:
        return ''
    if seconds < 60:
        return 'started under a minute ago'
    minutes = round(seconds / 60)
    return f"started about {minutes} minute{'s' if minutes != 1 else ''} ago"


def progress_text(item: dict) -> str:
    """One open evaluation as a fact: 'started about 3 minutes ago, 12 of 23 cases done'."""
    # "started about 8 minutes ago, 0 of 16 done" counted from the turn's start while no case could run yet (live lean9
    # uc09: the designer slept and polled four times in that turn, which only delayed the start); the fact is said instead
    parts = ([WAITING_TURN] if item.get('waiting_turn') else
             [minutes_ago(item.get('started_s'))] if item.get('started_s') is not None else [])
    if item.get('total'):
        # With rule cases in the claim the counts are case runs (a rule case runs REPEATS times)
        parts.append(f"{item.get('done', 0)} of {item['total']} {'case runs' if item.get('runs') else 'cases'} done")
    return ', '.join(parts)
