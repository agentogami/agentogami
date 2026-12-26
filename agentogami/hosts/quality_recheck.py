"""P116 (owner request 2026-10-23; quality.md §4 "Proportionate self-test", T04.98k): whether the committed build's self-test is
a re-check, decided by the host from stored records at admission, never by the brain.

A re-check needs all of: standard rigour (the build card names no `self_test_rigour: thorough`), an earlier build this one
replaced whose newest completed report is eligible on its own roll-up (no accepted risk), and a committed spec that differs from
that build's only by ADDED knowledge sources (`recheck.added_sources`) and none of the sources both builds list has been written
again since that build's report completed (content can change under the same source id: a replacement, a page fetched again).
The cases are `recheck.select_recheck`'s. Anything
unsure (a record that cannot be read, a spec snapshot that is gone) runs the whole set: the same rule as Hermes'
detect-changes action, which runs every lane when it cannot compute the diff (hermes-agent@0a374d16
.github/actions/detect-changes/action.yml).
"""
import logging
from datetime import datetime

from sqlalchemy import select

from agentogami.capabilities.quality.models import digest
from agentogami.capabilities.quality.recheck import (MAX_CONSECUTIVE_RECHECKS, Recheck, added_sources, instructions_only,
                                                   listed_sources, select_focused, select_recheck)
from agentogami.contracts import AgentSpec, GuardViolation, NotFound, SpecRef, SpecRejected

_UNSURE = (KeyError, TypeError, ValueError, AttributeError, GuardViolation, NotFound, SpecRejected)


async def recheck_schedule(*, manifest, scheduled, set_manifest, earlier, snapshot, eligible_report, results, changed, streak,
                           complete_report=None, committed_tested=None, named=None, attempted=frozenset()):
    """(the cases the self-test schedules, the claim's `Recheck` or None). `manifest` is the committed build card's (its
    `spec_ref`, `spec`, `knowledge_sources` and optional `self_test_rigour`); `earlier` the workspace's builds as (number, SpecRef),
    newest first; `snapshot(ref)` an earlier build's AgentSpec; `eligible_report(ref)` the evaluation id of that build's newest
    completed report when its roll-up is eligible with no accepted risk, else None; `results()` each case digest's newest result;
    `changed(basis_evaluation_id, source_ids)` whether any of those sources was written after that report completed;
    `streak(basis_evaluation_id)` how many re-checks in a row end at that report (0: it ran the whole set).
    With `complete_report(ref)` (the evaluation id of that build's newest complete report, eligible or not),
    `committed_tested()` (whether the committed build already has a completed report) and `named()` (the case ids the edit's
    evidence names), a build that changes only its instructions gets a focused re-check (`recheck.select_focused`); without the
    hooks, or a build already tested once, the whole set runs. `attempted` holds the builds whose report the client chose
    "one more attempt" on; the build made right after one of them runs the whole set, never a focused re-check. the admission
    no longer passes it, and retired the stop and its click, so it is empty in every host call; kept for its pure tests."""
    whole = (list(scheduled), None)
    if manifest.get('self_test_rigour') == 'thorough':
        return whole
    try:
        committed = SpecRef.model_validate(manifest['spec_ref'])
        previous = next((ref for _, ref in earlier if ref != committed), None)
        if previous is None:
            return whole
        # both sides in the AgentSpec's own JSON form (the manifest holds `compiled.model_dump`, the snapshot is validated again)
        current = AgentSpec.model_validate(manifest['spec']).model_dump(mode='json')
        before = (await snapshot(previous)).model_dump(mode='json')
        if added_sources(before, current) is None:
            return await _focused(scheduled, set_manifest, previous, before, current, results, streak, complete_report,
                                  committed_tested, named, attempted) or whole
        basis = await eligible_report(previous)
        if basis is None:
            return whole
        if await streak(basis) >= MAX_CONSECUTIVE_RECHECKS:   # review of P116 (5): at most 2 re-checks in a row, then the whole set
            return whole
        added = added_sources(before, current)
        if not added:
            return await _focused(scheduled, set_manifest, previous, before, current, results, streak, complete_report,
                                  committed_tested, named, attempted) or whole
        if await changed(basis, listed_sources(before)):   # review of P116 (1): a kept document with new text is no 'no change'
            return whole
        names = {item['source_id']: item.get('name') or item['source_id'] for item in manifest.get('knowledge_sources') or ()}
        added_names = tuple(names.get(source, source) for source in added)
        chosen = select_recheck(scheduled, safety_ids={digest(item.case) for item in set_manifest.safety},
                                results=await results(), added_names=added_names, spec_hash=committed.spec_hash)
        if chosen is None:
            return whole
        return chosen, Recheck(basis_evaluation_id=basis, basis_spec_hash=previous.spec_hash, added_sources=added_names,
                               not_rerun=len(scheduled) - len(chosen))
    except _UNSURE as error:
        logging.getLogger(__name__).warning('self-test re-check not decided, the whole set runs (%s)', type(error).__name__)
        return whole


async def _focused(scheduled, set_manifest, previous, before, current, results, streak, complete_report, committed_tested, named,
                   attempted=frozenset()):
    """(the focused cases, the claim's note) for an instructions-only rebuild whose build before has a complete report, or
    None (the whole set runs): not an instructions-only change, no hooks, no complete report before it, the committed build already
    tested once (the full set then runs before Go live), MAX_CONSECUTIVE_RECHECKS re-checks in a row already, or the build
    before is one the client chose one more attempt on."""
    if previous in attempted:
        return None
    if complete_report is None or committed_tested is None or named is None or not instructions_only(before, current):
        return None
    basis = await complete_report(previous)
    if basis is None or await committed_tested() or await streak(basis) >= MAX_CONSECUTIVE_RECHECKS:
        return None
    chosen = select_focused(scheduled, safety_ids={digest(item.case) for item in set_manifest.safety}, results=await results(),
                            named=frozenset(await named()))
    if chosen is None:
        return None
    return chosen, Recheck(reason='instructions_changed', basis_evaluation_id=basis, basis_spec_hash=previous.spec_hash,
                           not_rerun=len(scheduled) - len(chosen))


def admission_runs(scheduled, recheck, depth='full'):
    """(how many cases, the schedule indexes of the repeated rule cases) the admission sizes and freezes: a focused
    re-check runs each case once ('s 3 runs are for the full set). a `short` exam repeats only the cases that gate
    safety (the gate that is never waived); every other case runs once."""
    from agentogami.capabilities.quality.safety import gates_safety
    from agentogami.capabilities.quality.trials import repeated_case
    if recheck is not None and recheck.focused:
        return len(scheduled), ()
    keep = gates_safety if depth == 'short' else repeated_case
    return len(scheduled), tuple(index for index, case in enumerate(scheduled) if keep(case))


async def complete_report(session, scope, ref):
    """The evaluation id of `ref`'s newest completed, complete report (eligible or not), else None."""
    from agentogami.capabilities.quality.tables import evaluation_reports
    wanted = ref.model_dump(mode='json')
    rows = (await session.execute(select(evaluation_reports.c.evaluation_id, evaluation_reports.c.report).where(
        evaluation_reports.c.client_id == scope.client_id, evaluation_reports.c.tenant_id == scope.tenant_id,
        evaluation_reports.c.workspace_id == scope.workspace_id, evaluation_reports.c.phase == 'completed'))).all()
    mine = sorted(((row.report or {}).get('completed_at') or '', row.evaluation_id) for row in rows
                  if ((row.report or {}).get('pins') or {}).get('agent_spec_ref') == wanted
                  and (row.report or {}).get('incomplete') is False)
    return mine[-1][1] if mine else None


async def tested_build(session, scope, *refs):
    """Whether one of `refs` (a build, as `committed_build.deployments_of` names it) has a completed report (whole or focused)."""
    from agentogami.capabilities.quality.tables import evaluation_reports
    wanted = [ref.model_dump(mode='json') for ref in refs]
    rows = (await session.execute(select(evaluation_reports.c.report).where(
        evaluation_reports.c.client_id == scope.client_id, evaluation_reports.c.tenant_id == scope.tenant_id,
        evaluation_reports.c.workspace_id == scope.workspace_id, evaluation_reports.c.phase.in_(('completed', 'incomplete'))
        ))).scalars().all()
    return any(((row or {}).get('pins') or {}).get('agent_spec_ref') in wanted for row in rows)


async def eligible_report(session, scope, ref, earlier):
    """The evaluation id of `ref`'s newest completed report when its roll-up (the review card's rule, compared with the earlier
    builds it shares cases with; no accepted risk) is eligible, else None."""
    from agentogami.capabilities.quality import evaluation_rows
    from agentogami.capabilities.quality.reporting import rollup
    from agentogami.capabilities.quality.tables import evaluation_reports
    from agentogami.hosts.quality_evaluation import shared_sources
    wanted = ref.model_dump(mode='json')
    rows = (await session.execute(select(evaluation_reports.c.evaluation_id, evaluation_reports.c.report).where(
        evaluation_reports.c.client_id == scope.client_id, evaluation_reports.c.tenant_id == scope.tenant_id,
        evaluation_reports.c.workspace_id == scope.workspace_id, evaluation_reports.c.phase == 'completed'))).all()
    mine = sorted(((row.report or {}).get('completed_at') or '', row.evaluation_id) for row in rows
                  if ((row.report or {}).get('pins') or {}).get('agent_spec_ref') == wanted)
    if not mine:
        return None
    evaluation_id = mine[-1][1]
    report, baseline = await evaluation_rows.read_rollup_inputs(session, scope, evaluation_id,
                                                                shared_from=shared_sources(earlier, ref))
    card = rollup(report, baseline, (), baseline_expected=False, allow_shared=True)
    if card.get('carried'):
        return None   # A carried report was not run here, so it never lets a re-check skip cases: the whole set runs
    return evaluation_id if card['gates']['eligible'] and not card['gates']['accepted_exceptions'] else None


async def report_body(session, scope, evaluation_id):
    """The stored report of `evaluation_id` in this workspace, or None."""
    from agentogami.capabilities.quality.tables import evaluation_reports
    return (await session.execute(select(evaluation_reports.c.report).where(
        evaluation_reports.c.client_id == scope.client_id, evaluation_reports.c.tenant_id == scope.tenant_id,
        evaluation_reports.c.workspace_id == scope.workspace_id,
        evaluation_reports.c.evaluation_id == evaluation_id))).scalar_one_or_none()


async def consecutive_rechecks(read, evaluation_id):
    """Review of P116 (5): how many re-checks in a row end at `evaluation_id` (0: that report ran the whole set), following each
    report's own `recheck.basis_evaluation_id` back to the last whole-set report. `read(id)` gives a stored report or None. The walk
    stops at MAX_CONSECUTIVE_RECHECKS (enough to decide); a report that cannot be read is unsure and counts as that many."""
    count = 0
    while count < MAX_CONSECUTIVE_RECHECKS:
        report = await read(evaluation_id)
        if not isinstance(report, dict):
            return MAX_CONSECUTIVE_RECHECKS
        note = report.get('recheck')
        if not note:
            return count
        count, evaluation_id = count + 1, note['basis_evaluation_id']
    return count


async def sources_changed(session, scope, evaluation_id, index, source_ids):
    """Review of P116 (1): whether any of `source_ids` of `index` was written after the report of `evaluation_id` completed (its
    `completed_at`, the database clock). A report without a stamp is unsure: True, so the whole set runs."""
    stamp = (await report_body(session, scope, evaluation_id) or {}).get('completed_at')
    return True if not stamp else await written_after(session, scope, index, source_ids, datetime.fromisoformat(stamp))


async def written_after(session, scope, index, source_ids, completed):
    """Whether any of `source_ids` has `sources.fetched_at` (the database clock; every replacement and every fetch again sets it)
    later than `completed`, or is no longer held by the store (unsure: True)."""
    from agentogami.capabilities.knowledge.store import sources
    wanted = set(source_ids)
    fetched = dict((await session.execute(select(sources.c.source_id, sources.c.fetched_at).where(
        sources.c.client_id == scope.client_id, sources.c.tenant_id == scope.tenant_id, sources.c.index_name == index,
        sources.c.source_id.in_(wanted)))).all())
    return set(fetched) != wanted or any(when > completed for when in fetched.values())
