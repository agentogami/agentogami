"""Which cases of the current set the first set of a rebuild keeps (P97f), and in what order.

P97f kept EVERY still-approved case of the current set. Round-14 review (3) narrowed that to the cases a fix cites and the ones that
failed in the newest self-test, because the set grew with every rebuild while the build card's self-test cap was sized from the
PREVIOUS set, so the rebuild's first self-test was refused for a shortfall and cost an extra card.

C2 (G3 run 3: the brain re-staged its 24 cases as 10, and the report had `comparison: null`): the narrow carry let a set shrink
across rebuilds, and a passed case that nothing cites is exactly the one whose later failure a comparison must see. Every
still-approved case of the current set is carried again (retiring or quarantining one stays the client's card), and the cap
shortfall that narrowed it is closed at its source: the card's cap counts the whole carry (`self_test_estimate.first_self_test_cases`).
A set holds at most 100 cases, so when the brain's new cases and the carried ones exceed that the carried ones are kept in this order,
the rest being left out and named in the receipt (`QualityService._regression_subset`): the cases that failed in the newest
self-test, then those a fix cites (`case:<id>` in the designer draft), then those whose source is the client or safety, then the
others. Inside a class the order is the current set reader's (by case id: arbitrary but stable, so a replayed staging leaves out
the same cases).
"""
from sqlalchemy import select

from agentogami.capabilities.quality.models import digest
from agentogami.capabilities.quality.tables import evaluation_reports
from agentogami.hosts.current_set_cases import current_set_case_versions


async def failed_cases(session, scope) -> set[str]:
    """The ids of the cases whose newest stored result is `failed` (`case_results`)."""
    return {case_id for case_id, result in (await case_results(session, scope)).items() if result == 'failed'}


async def case_results(session, scope, builds=None) -> dict[str, str]:
    """{case id: its result in the workspace's newest finished report that ran it (by its database-clock completion stamp)}.
    P116's re-check reads every result (a case absent here never ran) of its builds only (`builds`: SpecRefs; a candidate's report
    never vouches for the committed build); the carry reads the failures of every report.

    Round 17 (G3 run 3, evaluation 2): a report that stopped early for a stated reason (`incomplete`: a cap, a cancel) still holds
    the results of the cases it ran, and its failures are real. Reading only `completed` reports skipped the newest one (24 cases,
    10 failed, one case unrun) and carried the failures of the report before it, so 13 client cases and a safety case were dropped.
    A case that report never ran takes the result of the newest earlier report that did (round-17 review)."""
    rows = (await session.execute(select(evaluation_reports.c.evaluation_id, evaluation_reports.c.report).where(
        evaluation_reports.c.client_id == scope.client_id, evaluation_reports.c.tenant_id == scope.tenant_id,
        evaluation_reports.c.workspace_id == scope.workspace_id, evaluation_reports.c.phase.in_(('completed', 'incomplete'))))).all()
    # newest first; a case the newest report never ran (a capped or cancelled evaluation: its row is `incomplete`) takes the result of the
    # newest EARLIER report that did run it, so a failure is not dropped from the carry because the later self-test stopped before it
    if builds is not None:
        wanted = [ref.model_dump(mode='json') for ref in builds]
        rows = [row for row in rows if ((row.report or {}).get('pins') or {}).get('agent_spec_ref') in wanted]
    ordered = sorted(rows, key=lambda row: ((row.report or {}).get('completed_at') or '', row.evaluation_id), reverse=True)
    resolved: dict[str, str] = {}
    for row in ordered:
        for case in (row.report or {}).get('cases') or ():
            if case.get('id') and case['id'] not in resolved and not case.get('incomplete'):
                resolved[case['id']] = case.get('result')
    return resolved


# the sources whose cases are the client's own questions or a safety expectation: kept ahead of the generated ones when the set is full
FIRST_HAND_SOURCES = ('client', 'safety', 'client_request')   # The platform's cases from the client's own words


async def carried_cases(session, scope, cited, builds=()) -> list[dict]:
    """EVERY still-approved case of the current set, most important first: those that failed in the newest self-test, those named in
    `cited` (the ids a fix of the brain cites), those whose source is the client's or safety, then the rest (C2). The caller keeps
    as many from the front as the new set has room for."""
    failed = await failed_cases(session, scope)
    ranked = []
    for position, item in enumerate(await current_set_case_versions(session, scope, builds)):
        case, case_id = item['case'], digest(item['case'])
        rank = 0 if case_id in failed else 1 if case_id in cited else 2 if case.get('source') in FIRST_HAND_SOURCES else 3
        ranked.append((rank, position, case))
    return [case for _, _, case in sorted(ranked, key=lambda entry: entry[:2])]
