"""05.37 bounded Understand -> Learn prerequisite (product-ux).

WorkspaceStore remains the only confirmation producer and ledger writer. Adapt
the existing restore host's binding/current-human checks and lost-ACK receipt
order. This endpoint admits no run, build, ingestion, evaluation or mode change.
"""
import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.exceptions import HTTPException

from agentogami.contracts import Principal, PrincipalKind
from brain.records import purpose_of
from brain.ext.workspace import WorkspaceError, _MAX_FILE
from agentogami.hosts.product import principal_binding
from agentogami.hosts.product_routes import ProductBody, read_body
from agentogami.hosts.workspace_binding import binding_guard, finish_thread


class PurposeState(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    workspace_id: str
    understanding: str | None
    subject_ref: str | None
    confirmed: bool
    event_id: str | None


class PurposeDecision(ProductBody):
    subject_ref: Annotated[str, StringConstraints(strict=True, pattern=r'^sha256:[0-9a-f]{64}$')]
    request_id: Annotated[str, Field(strict=True, min_length=1, max_length=200)]


def _needs(store, wid):
    # read_file's universal-newline conversion cannot stand in for exact UTF-8.
    # Reuse the store's fixed-path/alias protection and existing narrative cap.
    # The confirmation is bound to the purpose statement alone (records.purpose_of), so new or changed other needs
    # never ask again; the card shows that statement.
    path = store._proposal_path(wid, 'needs/user-needs.md')
    try:
        with path.open('rb') as stream:
            raw = stream.read(_MAX_FILE + 1)
    except FileNotFoundError:
        return None, None
    if len(raw) > _MAX_FILE:
        raise WorkspaceError('needs document exceeds the workspace file cap')
    return purpose_of(raw)


def _latest(store, wid):
    events = [event for event in store._events(wid) if event.get('subject') == 'needs'
        and event.get('type') in ('user_confirmed', 'user_rejected')]
    return events[-1] if events else None


def _proof(store, wid, actor, ref):
    event = _latest(store, wid)
    if event is None or event.get('type') != 'user_confirmed':
        return None
    payload = event.get('payload') or {}
    kept = store.recall_result(wid, payload.get('request_id', ''))
    if (payload.get('subject_ref') == ref and kept and kept.get('_pending') is False
            and kept.get('subject') == 'needs' and kept.get('decision') == 'confirm'
            and kept.get('event_id') == event.get('event_id')
            and kept.get('_purpose') == {'owner': principal_binding(actor), 'subject_ref': ref}):
        return event['event_id']
    return None


class PurposeConfirmation:
    def __init__(self, kernel, products, authority):
        self.kernel, self.products, self.authority = kernel, products, authority

    async def human(self, actor, wid):
        await asyncio.to_thread(self.products.owned, actor, wid)
        current = await self.authority.current(actor.client_id, actor.tenant_id, actor.subject_id)
        if (actor.kind is not PrincipalKind.USER or current is None
                or current.principal.kind is not PrincipalKind.USER or current.principal != actor):
            raise HTTPException(403, 'Confirming the purpose requires the current human workspace owner.')

    def _read(self, actor, wid):
        store = self.products.owned(actor, wid)
        with store.writer(wid):
            self.products.owned(actor, wid)
            text, ref = _needs(store, wid)
            event_id = None if ref is None else _proof(store, wid, actor, ref)
            return PurposeState(workspace_id=wid, understanding=text, subject_ref=ref,
                confirmed=event_id is not None, event_id=event_id)

    async def read(self, actor, wid):
        await self.human(actor, wid)
        try:
            result = await asyncio.to_thread(self._read, actor, wid)
            await self.human(actor, wid)
            return result
        except (WorkspaceError, OSError, ValueError, KeyError, TypeError):
            raise HTTPException(409, 'The purpose is unavailable. Return to the Design conversation and try again.') from None

    def _decide(self, actor, wid, body):
        store = self.products.owned(actor, wid)
        with store.writer(wid):
            # The writer may have waited: owner and preparation/retirement fences
            # are checked here. identity is immutable until host restart.
            self.products.owned(actor, wid)
            text, ref = _needs(store, wid)
            if ref is None or ref != body.subject_ref:
                raise HTTPException(409, 'The understanding changed. Read the current question before confirming.')
            intent = {'owner': principal_binding(actor), 'subject_ref': ref}
            prior = store.recall_result(wid, body.request_id)
            events = [event for event in store._events(wid)
                if (event.get('payload') or {}).get('request_id') == body.request_id
                and event.get('type') in ('user_confirmed', 'user_rejected')]
            if prior is not None or events:
                if (prior is not None and (prior.get('subject') != 'needs'
                        or prior.get('decision') != 'confirm'
                        or (prior.get('_purpose') is not None and prior['_purpose'] != intent))
                        or any(event.get('subject') != 'needs' or event.get('type') != 'user_confirmed'
                            or event.get('payload', {}).get('subject_ref') != ref for event in events)
                        or (prior is not None and not events and prior.get('_purpose') != intent)):
                    raise HTTPException(409, 'This request already belongs to another confirmation.')
            event_id = _proof(store, wid, actor, ref)
            if event_id is None:
                # The sole producer recovers a durable event if its response or
                # pending-ledger write was lost, rather than appending again.
                result = store.record_user_confirmation(wid, subject='needs', subject_ref=ref,
                    decision='confirm', request_id=body.request_id)
                event_id = result['event_id']
                latest = _latest(store, wid)
                if latest is None or latest.get('event_id') != event_id or latest.get('type') != 'user_confirmed':
                    raise HTTPException(409, 'A later purpose decision exists. Read the current question.')
            state = PurposeState(workspace_id=wid, understanding=text, subject_ref=ref,
                confirmed=True, event_id=event_id)
            store.remember_result(wid, body.request_id, {**state.model_dump(), 'subject': 'needs',
                'decision': 'confirm', '_pending': False, '_purpose': intent})
            return state

    async def decide(self, actor, wid, body):
        await self.human(actor, wid)
        try:
            # Same DB -> filesystem order as restore/retirement. No filesystem
            # lock crosses an await; disconnection cannot release the guard early.
            async with binding_guard(self.kernel.host.units, actor, wid):
                await self.human(actor, wid)
                return await finish_thread(self._decide, actor, wid, body)
        except HTTPException:
            raise
        except (WorkspaceError, ValueError, KeyError, TypeError):
            raise HTTPException(409, 'The purpose could not be confirmed. Read the current question and retry.') from None
        except Exception:
            raise HTTPException(503, 'Confirmation is uncertain. Retry the same answer to recover its result.') from None


def purpose_confirmation_router(kernel, products, authenticator):
    from agentogami.hosts.api import bearer
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    service = PurposeConfirmation(kernel, products, authenticator)
    router = APIRouter(prefix='/api/workspaces/{ws_id}/purpose', tags=['purpose'])

    @router.get('', response_model=PurposeState)
    async def read(ws_id: str, principal: actor):
        return await service.read(principal, ws_id)

    async def body(request: Request, ws_id: str, principal: actor):
        await service.human(principal, ws_id)
        return await read_body(request, PurposeDecision)

    @router.post('', response_model=PurposeState)
    async def decide(ws_id: str, principal: actor, value: Annotated[PurposeDecision, Depends(body)]):
        return await service.decide(principal, ws_id, value)

    return router
