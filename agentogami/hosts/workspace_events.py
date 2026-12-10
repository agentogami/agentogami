"""Retained workspace SSE (05.10; product-ux sections 4-6; design section 4.4).

Moved from ext/server.py:Handler._sse. WorkspaceStore's own producers publish
to its in-memory StreamHub ring; this is no kernel run stream and promises no
restart durability. A stale/ahead cursor tells Studio to refetch its snapshot.
Blocking hub reads run off-loop in bounded slices, retaining CONF-10's 15 s
heartbeat. Disconnect cancels only this relay; an in-flight thread finishes
within READ_TIMEOUT_S, without retiring the shared hub or stopping a producer.

Team builders: the viewer is re-authenticated at every heartbeat interval, events or not (`auth.still_signed_in`): a person
removed, made a member, or signed out (or whose account's owner the admin removed) stops receiving the workspace's events within one
interval, instead of keeping an open tab on the owner's workspace.
"""

import asyncio
import json
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from starlette.exceptions import HTTPException

from agentogami.contracts import Principal
from agentogami.hosts.admin_projection import admin_project_event as _admin_project_event
from agentogami.hosts.auth import Authenticator, still_signed_in
from agentogami.hosts.product import ProductServices
from agentogami.kernel.runtime.inspection import OPERATOR_SCOPE

HEARTBEAT_S = 15.0  # OBSERVED: CONF-10, ext/server.py:Handler._sse.
READ_TIMEOUT_S = 0.25  # NET-NEW: release readers well inside serve's 3 s API drain.


def workspace_events_router(services: ProductServices, authenticator: Authenticator, *,
                            stop: asyncio.Event | None = None) -> APIRouter:
    from agentogami.hosts.api import SSE_HEADERS, bearer

    viewer = Annotated[Principal, Depends(bearer(authenticator, allow_query_token=True))]
    # Ported from hermes-agent@0a374d167 hermes_cli/web_server.py:app (L1010-1039),
    # with changes: this router shares the host's authenticated retained store.
    router = APIRouter(prefix="/api")

    def response(request, store, ws_id, principal, *, admin=False):
        try:
            after = int(request.headers.get("Last-Event-ID") or 0)
        except ValueError:
            after = 0
        return StreamingResponse(
            _frames(store.hub, ws_id, after, stop=stop, admin=admin, store=store,
                    recheck=lambda: still_signed_in(authenticator, request, principal, allow_query_token=True)),
            media_type="text/event-stream", headers=SSE_HEADERS,
        )

    @router.get("/workspaces/{ws_id}/events")
    async def events(ws_id: str, request: Request, principal: viewer):
        store = await asyncio.to_thread(services.owned, principal, ws_id)
        return response(request, store, ws_id, principal)

    @router.get("/admin/workspaces/{ws_id}/events")
    async def admin_events(ws_id: str, request: Request, principal: viewer):
        if OPERATOR_SCOPE not in principal.scopes:
            raise HTTPException(404, "unknown workspace")
        store = await asyncio.to_thread(services.operator_owned, principal, ws_id)
        return response(request, store, ws_id, principal, admin=True)

    return router


def _live(store, ws_id) -> bool:
    """S7: False once the workspace is preparing or retiring, or its marker cannot be read."""
    try:
        return store is None or store.retirement_state(ws_id) is None
    except Exception:
        return False


async def _frames(hub, ws_id, after, *, stop, admin, store=None, recheck=None):
    """Keep _sse's cursor-before-projection rule: dropped events are consumed.

    S7: each slice (at most READ_TIMEOUT_S) rechecks the retirement markers BEFORE it reads or yields, and
    again before it yields what it read, so a stream open when a workspace is prepared for deletion ends without
    delivering another envelope (the store also retires the rings, which wakes a blocked reader)."""
    loop = asyncio.get_running_loop()
    heartbeat = loop.time() + HEARTBEAT_S
    recheck_at = loop.time() + HEARTBEAT_S   # its own clock: a busy stream (whose events push the heartbeat on) is re-checked too
    while stop is None or not stop.is_set():
        if not await asyncio.to_thread(_live, store, ws_id):
            return
        if recheck is not None and loop.time() >= recheck_at:
            if not recheck():
                return   # the viewer's session no longer admits this stream: it ends, without a frame
            recheck_at = loop.time() + HEARTBEAT_S
        events, stale = await asyncio.to_thread(
            hub.read, f"ws:{ws_id}", after,
            timeout=min(READ_TIMEOUT_S, max(0, heartbeat - loop.time())),
        )
        if stop is not None and stop.is_set():
            return
        if not await asyncio.to_thread(_live, store, ws_id):
            return
        if stale:
            yield b"event: stale\ndata: {}\n\n"
            after = 0
            heartbeat = loop.time() + HEARTBEAT_S
            continue
        for envelope in events:
            if stop is not None and stop.is_set():
                return
            after = envelope["seq"]
            projected = _admin_project_event(envelope, workspace_id=ws_id) if admin else envelope
            if projected is None:
                continue
            payload = json.dumps(projected)
            yield (f"id: {projected['seq']}\nevent: {projected['event']}\ndata: {payload}\n\n").encode("utf-8")
            heartbeat = loop.time() + HEARTBEAT_S
        if loop.time() >= heartbeat:
            yield b"event: ping\ndata: {}\n\n"
            heartbeat = loop.time() + HEARTBEAT_S
