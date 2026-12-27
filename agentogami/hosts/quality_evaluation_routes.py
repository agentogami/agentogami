"""W1 / `POST /api/workspaces/{ws_id}/quality/evaluations`, start the committed build's self-test with no brain turn.

Body `{request_id}`; 202 `{evaluation_id}`. The signed-in workspace owner only (the same `human` authority as the other /quality
routes). What it admits, and why through a host-made run and not a tool call, is hosts/quality_route.py; the admission itself is
`QualityEvaluation._admission`, the one `eval_run` uses. Idempotent on `request_id`: a repeat answers the same evaluation (or the
same refusal); the id reused for another workspace is the runtime's 409 `request_key_reused`. A named refusal (no committed build,
no approved set or test world, a cap that cannot finish the set, an evaluation of this build already running, a policy or build
change) is a 409 `{detail}` with its sentence and no effect; not the owner or not allowed to evaluate is a 404 or 403.
"""
import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.exceptions import HTTPException

from agentogami.capabilities.quality.service import QualityRefused
from agentogami.contracts import GuardViolation, Principal
from agentogami.hosts.quality_route import MAX_REQUEST_ID, start_evaluation
from agentogami.hosts.self_test_estimate import usual_cost, weekly_cap


class StartBody(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, hide_input_in_errors=True)
    request_id: Annotated[str, StringConstraints(pattern=r'^\S+$', min_length=1, max_length=MAX_REQUEST_ID)]


class WeeklyBody(BaseModel):
    """The client's switch of the weekly check. Switching on carries the cap and currency the button SHOWED (review 1,
    invariant 3): `cap` is what one weekly self-test may spend, in integer micro-units of `currency`; the route records exactly
    them, or refuses them (another currency than the build card's, or above its self-test cap)."""
    model_config = ConfigDict(extra='forbid', frozen=True, hide_input_in_errors=True)
    request_id: Annotated[str, StringConstraints(pattern=r'^\S+$', min_length=1, max_length=MAX_REQUEST_ID)]
    on: bool
    cap: Annotated[int, Field(gt=0)] | None = None
    currency: Annotated[str, StringConstraints(pattern=r'^[A-Z]{3}$')] | None = None


def quality_evaluation_router(kernel, products, authenticator):
    from agentogami.hosts.api import bearer
    from agentogami.hosts.report_card_routes import quality_evaluation
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix='/api/workspaces/{workspace_id}/quality', tags=['quality'])

    async def human(workspace_id: str, principal: actor) -> Principal:
        await asyncio.to_thread(products.owned, principal, workspace_id)
        try:
            await quality_evaluation(kernel, products, authenticator)._human(principal, workspace_id)
        except GuardViolation:
            raise HTTPException(403, 'a self-test is started by the signed-in owner') from None
        return principal

    owner = Annotated[Principal, Depends(human)]

    @router.post('/evaluations', status_code=202)
    async def start(workspace_id: str, body: StartBody, principal: owner):
        try:
            evaluation_id = await start_evaluation(kernel, principal, workspace_id, body.request_id)
        except QualityRefused as refusal:
            raise HTTPException(409, str(refusal)) from None
        except GuardViolation as error:
            raise HTTPException(403, str(error)) from None   # the guard's own fixed sentence (the owner who may evaluate, no self-tests here, ...)
        return JSONResponse({'evaluation_id': evaluation_id}, status_code=202)

    @router.get('/weekly')
    async def weekly_state(workspace_id: str, principal: owner):
        """The weekly check's switch as stored ({on, cap, at}), the build card's self-test cap (`card_cap`, the most a
        switch may record) and, what switching it on would cap one weekly run at (`offer`)."""
        from agentogami.hosts.quality_weekly_start import approval_of
        store = await asyncio.to_thread(products.owned, principal, workspace_id)
        found = await asyncio.to_thread(approval_of, store, workspace_id)
        card, manifest = await _card(principal, workspace_id)
        # The button offers one evaluation of the approved set (`offer`, at most the card's cap), not the card's whole cap;
        # None with a card means no approved set yet. A switch already recorded keeps its recorded `cap`.
        counts = None if card is None else await _counts(principal, workspace_id)
        offer = None if card is None else weekly_cap(card, counts)
        cap = None if not found else found.get('cap')
        # What one weekly run usually costs, beside the cap it shows (the recorded one when on, else the offer); shown only
        shown = cap if found and found['on'] else offer
        usual = None if shown is None or counts is None else usual_cost(counts[0] + counts[1], counts[2] if len(counts) > 2 else 0,
            agent_model=(((manifest or {}).get('spec') or {}).get('models') or {}).get('main', {}).get('model'),
            judge_model=_judge(), cap=shown)
        return {'on': bool(found and found['on']), 'cap': cap, 'at': None if not found else found['at'], 'card_cap': card,
                'offer': offer, 'usual': usual}

    def _judge():
        from agentogami.hosts.quality_judge import deployment_judge
        try:
            return deployment_judge(kernel.client.deploy, kernel.client.spec)
        except Exception:   # shown only: an unreadable judge says nothing
            return None

    async def _counts(principal, workspace_id):
        from agentogami.hosts.build_approval import returned_builds
        from agentogami.hosts.build_retire import quality_scope
        from agentogami.hosts.build_task import current_set_pin
        from agentogami.hosts.self_test_estimate import latest_set_counts
        from agentogami.kernel.policy import scope_of
        builds = await asyncio.to_thread(returned_builds, products, principal, workspace_id)
        async with kernel.host.units(scope_of(principal)) as uow:
            own = await current_set_pin(uow.session, quality_scope(principal, workspace_id), builds) if builds else None
            return await latest_set_counts(uow.session, principal.client_id, principal.tenant_id, workspace_id,
                                           with_repeated=True, set_version=None if own is None else own.version_id)

    async def _card(principal, workspace_id):
        from agentogami.kernel.policy import scope_of
        evaluation = kernel._quality_evaluation
        if evaluation is None:
            return None, None
        try:
            async with kernel.host.units(scope_of(principal)) as uow:
                _, manifest = await evaluation.bind(None, kernel.spec_ref).build_approval(uow, principal, workspace_id,
                                                                                        with_manifest=True)
        except QualityRefused:
            return None, None
        cap = manifest.get('self_test_cap')
        return (cap if isinstance(cap, dict) and type(cap.get('amount')) is int else None), manifest

    async def _card_cap(principal, workspace_id):
        return (await _card(principal, workspace_id))[0]

    @router.put('/weekly')
    async def weekly_switch(workspace_id: str, body: WeeklyBody, principal: owner):
        """The one writer of the weekly check's approval: the signed-in owner who may evaluate switches it on (with its
        weekly cap, at most the build card's self-test cap) or off. Recorded once per request id; nothing starts here."""
        from agentogami.hosts import quality_weekly_start as weekly
        evaluation = kernel._quality_evaluation
        if evaluation is None:
            raise HTTPException(403, 'this deployment does not run self-tests')
        try:
            await evaluation.route_owner(principal, workspace_id)
        except GuardViolation as error:
            raise HTTPException(403, str(error)) from None
        cap = None
        if body.on:
            if body.cap is None or body.currency is None:
                raise HTTPException(409, 'switching the weekly check on names the cap and currency shown to the client')
            card = await _card_cap(principal, workspace_id)
            if card is None:
                raise HTTPException(409, 'the weekly check needs a committed build with a self-test cap on its card')
            if body.currency != card['currency'] or body.cap > card['amount']:
                raise HTTPException(409, "the weekly cap shown is not one the build card's self-test cap allows now; read it "
                                         "again and switch it on with the cap shown")
            cap = {'amount': body.cap, 'currency': body.currency}
        payload = {'request_id': body.request_id, 'on': body.on, 'cap': cap, 'by': principal.subject_id,
                   'at': kernel.clock().isoformat(), 'approval_sha256': weekly.approval_sha256(body.on, cap)}
        store = await asyncio.to_thread(products.owned, principal, workspace_id)
        try:
            await asyncio.to_thread(weekly.record_approval, store, workspace_id, payload)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        # review 1: the answer is the switch as it stands now (a replay of an older request id never reports its stale state)
        current = await asyncio.to_thread(weekly.approval_of, store, workspace_id)
        if not (current and current['on']):
            await weekly.stop_running(kernel, principal, workspace_id)   # Off stops a weekly check already running
        return {'on': bool(current and current['on']), 'cap': None if not current else current.get('cap'),
                'at': None if not current else current['at']}

    return router
