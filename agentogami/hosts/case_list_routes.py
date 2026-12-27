"""05.27 / 05.54 Advanced half: the Quality tab's full case list, read only.

Nothing here grades, edits, publishes or writes. The list is two stored things joined by case version id
(`digest(case)`, the id `build_report` and `QualityService.publish` both use):

* the owner's newest stored 04.98 report (its per-case result and evidence lines), and
* the owner's approved 04.95 case versions OF THE CURRENT SET (the full case, its provenance, whether it can be edited).

A case that was never tested has no result: `result` is None, never a guessed pass. The platform safety pack is
in the report but is not an approved client case, so it is listed and never editable (04.95: it cannot be removed).
An edit is not made here. The UI turns it into a brain request; the brain stages a draft and the client approves
`publish_quality_change` on its card (option T), which is `QualityService.publish` and makes a NEW immutable set
version (T05.54b).
"""
import asyncio
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, JsonValue
from starlette.exceptions import HTTPException

from agentogami.capabilities.quality.models import QualityScope, digest
from agentogami.contracts import GuardViolation, Principal
from agentogami.hosts.case_words import failure_words
from agentogami.hosts.current_set_cases import current_set, current_set_case_versions
from agentogami.hosts.committed_build import own_builds, tested_as
from agentogami.hosts.report_card_routes import _expected, latest_evaluation_id, quality_evaluation
from agentogami.kernel.policy import scope_of

MAX_CASES = 200            # NET-NEW display bound: a set holds at most 100 client cases plus the 9 platform cases
MAX_WHY = 10
MAX_WHY_CHARS = 500
PLATFORM = 'Platform safety pack'


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra='forbid')


class CaseRow(Frozen):
    id: str
    name: str
    kind: str | None
    source: str
    tile: str
    difficulty: str
    privacy: str | None
    provenance: str
    expected_kind: Literal['answer', 'criteria', 'behavior', 'unknown']
    expected: tuple[str, ...]
    result: Literal['passed', 'failed', 'indeterminate', 'invalid'] | None
    incomplete: bool
    why: tuple[str, ...]
    editable: bool
    # The approved case exactly as stored (None for a platform case): the UI builds the next set from these.
    case: dict[str, JsonValue] | None


class CaseList(Frozen):
    evaluation_id: str | None
    set_version: str | None
    # The tested set's settings, kept as they are when an edit makes the next set (None before any report).
    settings: dict[str, JsonValue] | None
    by_source: dict[str, int]
    cases: tuple[CaseRow, ...]
    cases_hidden: int


def _lines(raw):
    return tuple(str(line)[:MAX_WHY_CHARS] for line in (raw or ())[:MAX_WHY])


async def read_case_list(kernel, actor, workspace_id, of=(), builds=()) -> CaseList:
    """`of`: `report_card_routes.latest_evaluation_id`'s, so the list shows the results of the report the page is about.
    `builds`: `build_approval.returned_builds`', so it holds the questions a version the person returned to is tested with."""
    scope = QualityScope(client_id=actor.client_id, tenant_id=actor.tenant_id, workspace_id=workspace_id,
        subject_id=actor.subject_id)
    units = kernel.host.units
    # Only the CURRENT set's cases: a case a later set replaced or dropped is still an approved version, but it must
    # never come back as a row or into the editor's next set (see hosts/current_set_cases.py).
    async with units(scope_of(actor)) as uow:
        approved = await current_set_case_versions(uow.session, scope, builds)
        current = await current_set(uow.session, scope, builds)
    pool = {digest(item['case']): item['case'] for item in approved}
    set_version = None if current is None else current[0].version_id
    settings = None if current is None or not isinstance(current[1].get('settings'), dict) else current[1]['settings']
    evaluation_id = await latest_evaluation_id(units, actor, workspace_id, of)
    tested = {}
    if evaluation_id is not None:
        from agentogami.capabilities.quality import evaluation_rows
        async with units(scope_of(actor)) as uow:
            report = (await evaluation_rows.read_report(uow.session, scope, evaluation_id)).report
        # The latest report's results for the cases of the current set, and the platform cases (never in the pool).
        tested = {row['id']: row for row in report['cases'] if row['id'] in pool or row.get('source') == 'safety'}
    rows = []
    for case_id, row in tested.items():
        case = pool.get(case_id)
        kind, expected = _expected((case or row).get('expected'))
        safety = case is None and row.get('source') == 'safety'
        rows.append(CaseRow(id=case_id, name=row['name'], kind=None if case is None else case['kind'],
            source=row['source'], tile=row['tile'], difficulty=row['difficulty'],
            privacy=None if case is None else case['privacy'],
            provenance=PLATFORM if safety else (case['provenance'] if case else 'Not kept for this case'),
            expected_kind=kind, expected=expected, result=row['result'], incomplete=bool(row['incomplete']),
            why=failure_words(case, _lines(row.get('evidence')), {})[0], editable=case is not None and case['source'] != 'safety', case=case))
    for case_id in sorted(set(pool) - set(tested)):
        case = pool[case_id]
        kind, expected = _expected(case.get('expected'))
        rows.append(CaseRow(id=case_id, name=case['input'], kind=case['kind'], source=case['source'],
            tile=case['tile'], difficulty=case['difficulty'], privacy=case['privacy'], provenance=case['provenance'],
            expected_kind=kind, expected=expected, result=None, incomplete=False, why=(),
            editable=case['source'] != 'safety', case=case))
    by_source = {}
    for row in rows:
        by_source[row.source] = by_source.get(row.source, 0) + 1
    return CaseList(evaluation_id=evaluation_id, set_version=set_version, settings=settings, by_source=by_source,
        cases=tuple(rows[:MAX_CASES]), cases_hidden=max(0, len(rows) - MAX_CASES))


def case_list_router(kernel, products, authenticator):
    from agentogami.hosts.api import bearer
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix='/api/workspaces/{workspace_id}/quality', tags=['quality'])

    async def human(workspace_id: str, principal: actor) -> Principal:
        await asyncio.to_thread(products.owned, principal, workspace_id)
        try:
            await quality_evaluation(kernel, products, authenticator)._human(principal, workspace_id)
        except GuardViolation:
            raise HTTPException(403, 'the quality cases are shown to the signed-in owner') from None
        return principal

    owner = Annotated[Principal, Depends(human)]

    @router.get('/cases', response_model=CaseList)
    async def cases(workspace_id: str, principal: owner):
        try:
            status = await asyncio.to_thread(lambda: products.owned(principal, workspace_id).status(workspace_id))
            return await read_case_list(kernel, principal, workspace_id, tested_as(status),
                                        tuple(key for key, _ in own_builds(status)))
        except (GuardViolation, ValueError):
            raise HTTPException(409, 'the quality cases are unavailable') from None

    return router
