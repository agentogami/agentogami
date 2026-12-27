"""A finished self-test is read, never re-run.

Reported: asked for the result of a finished self-test, the designer started a new one of the same build. A second
self-test of a build, set and test world that already has a final report only repeats the cost (about USD 1), so the
brain's `eval_run` is refused by name, with no effect (`QualityRefused`, the admission's unit rolls back), and the brain reads the
report instead (`read_agent_quality`).

A report is FINAL for a request when all of these hold (the newest stored report of the workspace that pins the same agent
build, set content and test world decides):
  1. its phase is `completed` (an `incomplete` report, cap reached, world lost, cancelled, transport, is not a result);
  2. none of its cases lacks a result (the P32 bucket `no_result`);
  3. it pins the same `agent_spec_ref`, `set_sha256`, `fixture_version_id` and `fixture_sha256` as the request.
A completed re-check is final for the brain: only the client's own Quality tab button runs the whole set again.

A FOCUSED re-check (`recheck.reason` instructions_changed: part of the set, never Go live eligible) is
not the build's finished full run, so it is NOT final: the brain's next `eval_run` of the same build, set and world is admitted (the
same admission, task, spend limit and cap) and runs the whole set, because the build is then tested (`quality_recheck.tested_build`).
Bound: once a finished whole-set report of the same pins exists, it decides as before, so the brain gets one full run per focused
re-check and a repeat is refused. Before, the focused report was final and the Next move's "run eval_run once more: it runs the
full set" was refused 13 times in one conversation.

(1), a narrow exception: a report whose every case that did not pass is a judge test problem (`invalid`, judge mode, the
one evidence line NO_JUDGE_VERDICT: `reporting.judge_test_problem`) says nothing about the agent, so it is NOT final for the
brain, ONCE: its `eval_run` of the same build, set and world is admitted (the same admission: the build's self-test task, its
spend limit and the cap). Bound: when that newest report was itself admitted under this exception, it is final again, and the
client's Quality tab button stays the way out. Read from the records alone: the newest report was a brain re-run when it was
not route-started (its job's `op_id` is not the route's, `quality_route.route_op_id`) and an earlier final report of the same
pins exists (with one, refused the brain any other start). A start that is not known to be the route's (a trigger
start, which reaches no self-test today, or a row with no start record) is treated the same: a re-run when such an earlier
report exists, else a first report that gets the brain its one re-run. Any failed, undecided, no-result or other invalid case keeps as it was.

(2), the other bound: an INCOMPLETE report (a case with no result, rule 2; or phase `incomplete`) stays not final, but the
brain's re-runs of it are counted from the records as 's are. When the newest report of the same pins is incomplete and was
itself a brain re-run (not route-started, and an earlier incomplete report of the same pins exists), the brain's `eval_run` is a
named refusal with no effect (owner, production 2026-11-05: "any update?" after 13 passed and 1 with no result started a whole
new paid self-test). The first re-run is the host's slack, never an invitation: the prompt says the brain never re-runs on its own.
The client's Quality tab start is route-started, so it is never counted as a brain re-run and never blocked.

Who may still start one is decided by the caller (`QualityEvaluation._admission`): the Quality tab's route, and a run a trigger
occurrence is bound to (the weekly check), which `bound_to_occurrence` reads from the occurrence row and never from input text.
No production trigger run reaches that exemption today: a trigger run has no workspace, so it never self-tests (review fix 2;
DECISION-NEEDED in hosts/trigger_scheduler.py `admission`; brain-first-studio §3.4 open item).

Benchmark: none for the guard itself: no reference refuses a repeat of unchanged work at admission. The nearest is our own
P116 rule (`quality_recheck`: the whole set runs when a record is unsure, Hermes detect-changes action). The guard is ours, from
the report; checks: tests/hosts/test_quality_unchanged_retest.py.
"""
from sqlalchemy import and_, select

from agentogami.kernel.state.repositories import in_scope
from agentogami.hosts.place_names import BUTTONS, place

_STAMP = lambda row: (row.report.get('completed_at') or '', row.evaluation_id)   # noqa: E731


def final_report(rows, *, spec_ref, set_sha256, fixture_version, fixture_sha256, depth='full'):
    """The newest stored report (of `rows`: objects with evaluation_id, phase, report) that pins this build, set content and
    test world, as {evaluation_id, passed, failed, of} when it is final (see the module text), else None. `spec_ref` is the build's
    SpecRef in its JSON form. `depth` is the request's; a finished short exam is not final for a full request while no
    finished full report of the same pins exists (as 's focused re-check), so the brain gets one full run after it."""
    from agentogami.hosts.brain import _case_buckets
    mine = [row for row in rows
            if (pins := row.report.get('pins') or {}).get('agent_spec_ref') == spec_ref
            and pins.get('set_sha256') == set_sha256 and pins.get('fixture_version_id') == fixture_version
            and pins.get('fixture_sha256') == fixture_sha256]
    if not mine:
        return None
    newest = max(mine, key=_STAMP)
    if not _finished(newest):
        # A gap stays open to one brain re-run; a gap that was itself a brain re-run of a gap is refused
        if not _brain_rerun(newest, mine, earlier=lambda row: not _finished(row)):
            return None
        totals = _case_buckets(newest.report.get('cases') or ())
        return {'evaluation_id': newest.evaluation_id, **_counts(totals),
                'no_result': totals['no_result'] or 1}
    if focused(newest) and not any(_finished(row) and not focused(row) for row in mine if row is not newest):
        return None   # A focused re-check is never the build's finished full run: the brain's eval_run runs it, once
    if depth == 'full' and short(newest) and not any(_finished(row) and not focused(row) and not short(row) for row in mine):
        return None   # A short exam is not the full one: the brain's request for full depth runs, once
    if only_test_problems(newest.report.get('cases') or ()) and not _brain_rerun(newest, mine):
        return None   # The checker's fault only, and not re-run yet: the brain may run it once more
    totals = _case_buckets(newest.report.get('cases') or ())
    return {'evaluation_id': newest.evaluation_id, **_counts(totals)}


def _counts(totals):
    """What `brain.graded.said` needs of a report's buckets."""
    return {key: totals[key] for key in ('passed', 'failed', 'of', 'could_not_run') if key in totals}


def _finished(row):
    """rules 1 and 2: completed, and every case has a result."""
    from agentogami.hosts.brain import _case_buckets
    if row.phase != 'completed':
        return False
    totals = _case_buckets(row.report.get('cases') or ())
    return bool(totals['of']) and not totals['no_result']


def focused(row):
    """Whether the stored report is a focused re-check after an instructions-only rebuild (part of the set)."""
    return ((row.report.get('recheck') or {}).get('reason')) == 'instructions_changed'


def short(row):
    """Whether the stored report is a short exam (each case once; its `depth`, written from the claim)."""
    return row.report.get('depth') == 'short'


def only_test_problems(cases):
    """At least one case did not pass, and every one that did not is a judge test problem."""
    from agentogami.capabilities.quality.reporting import judge_test_problem
    misses = [case for case in cases if case.get('result') != 'passed']
    return bool(misses) and all(judge_test_problem(case) for case in misses)


def _brain_rerun(newest, mine, earlier=None):
    """Whether `newest` was itself admitted under (1)'s exception (see the module text): not route-started, and an
    earlier final report of the same pins exists. A row with no start record (`op_id`) is not known to be route-started, so it
    is a re-run exactly when such an earlier report exists; a lone one gets the brain its one re-run, as any first report.
    (2) asks the same of an incomplete report with `earlier` = an earlier incomplete report of the same pins."""
    from agentogami.hosts.quality_route import route_op_id
    from agentogami.hosts.promised_test import promised_op_id
    from agentogami.hosts.quality_weekly_start import weekly_op_id
    earlier = _finished if earlier is None else earlier
    op_id, run_id = getattr(newest, 'op_id', None), getattr(newest, 'run_id', None)
    if op_id is not None and run_id is not None and op_id in (route_op_id(run_id), weekly_op_id(run_id), promised_op_id(run_id)):   # Nor weekly, nor the platform's
        return False
    return any(row is not newest and _STAMP(row) < _STAMP(newest) and earlier(row) for row in mine)


async def final_report_of(session, scope, *, spec_ref, set_sha256, fixture_version, fixture_sha256, depth='full'):
    """`final_report` over this workspace's stored reports (a scoped read on `session`). `spec_ref` is the build's SpecRef in
    its JSON form."""
    from agentogami.capabilities.quality.tables import evaluation_jobs, evaluation_reports
    reports, jobs = evaluation_reports, evaluation_jobs
    # Each report's start record (its job's op_id and source run) tells a route start from the brain's
    rows = (await session.execute(select(reports.c.evaluation_id, reports.c.phase, reports.c.report, jobs.c.op_id,
        jobs.c.claim['run_id'].astext.label('run_id')).select_from(reports.outerjoin(jobs, and_(
            jobs.c.client_id == reports.c.client_id, jobs.c.tenant_id == reports.c.tenant_id,
            jobs.c.evaluation_id == reports.c.evaluation_id))).where(reports.c.client_id == scope.client_id,
        reports.c.tenant_id == scope.tenant_id, reports.c.workspace_id == scope.workspace_id))).all()
    return final_report(rows, spec_ref=spec_ref, set_sha256=set_sha256, fixture_version=fixture_version,
                        fixture_sha256=fixture_sha256, depth=depth)


async def final_report_now(session, scope, *, spec_ref, builds=()):
    """`final_report_of` for the build `spec_ref` with the workspace's CURRENT set and test world: the pins an `eval_run` of the
    committed build names (its admission refuses any other, P10). None when either pin cannot be named exactly. The brain's
    read (`brain_home._new_self_test`, `read_agent_quality`) projects the admission's refusal through this, so the two cannot
    drift."""
    from agentogami.hosts.build_task import current_fixture_pin, current_set_pin
    pinned = await current_set_pin(session, scope, builds)
    world = await current_fixture_pin(session, scope, builds)
    if pinned is None or world is None:
        return None
    return await final_report_of(session, scope, spec_ref=spec_ref, set_sha256=pinned.sha256,
                                 fixture_version=world.version_id, fixture_sha256=world.sha256)


async def bound_to_occurrence(uow, run_id):
    """Whether a trigger occurrence is bound to this run: the weekly check (`trigger_scheduler.admitted` binds the occurrence to
    the run in the run's own admission). Read from the occurrence row, never from the run's input text."""
    from agentogami.hosts.trigger_schema import occurrences
    found = (await uow.session.execute(select(occurrences.c.occurrence_id).where(
        *in_scope(occurrences, uow.scope), occurrences.c.run_id == run_id).limit(1))).scalar_one_or_none()
    return found is not None


def refusal_text(found):
    """The named refusal: which evaluation, its result, and the ways forward (rules live in the text the model reads)."""
    from agentogami.hosts.brain import graded
    if found.get('no_result'):
        gaps = found['no_result']
        return (f"evaluation {found['evaluation_id']} of this build finished ({graded.said(found)}; {gaps} "
                f"case{' had' if gaps == 1 else 's had'} no result), and you already ran it again once with the same cases and "
                f"test world. Read it with read_agent_quality and report it; the client can press \"{BUTTONS['rerun'].words}\" "
                f"on {place('test_report')}.")
    return (f"evaluation {found['evaluation_id']} of this build already finished ({graded.said(found)}) "
            "with the same cases and test world. Read it with read_agent_quality and report it. A new self-test of the same "
            f"build starts after a change, or from {place('test_report')}.")
