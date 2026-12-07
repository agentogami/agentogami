"""Authenticated direct ZIP export, without a filesystem server (05.44)."""
import asyncio
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import Field
from fastapi.responses import Response
from starlette.exceptions import HTTPException

from agentogami.contracts import Principal
from agentogami.hosts.client_export import ClientExport, ExportRefused
from agentogami.hosts.new import NewError
from agentogami.hosts.product_routes import ProductBody, read_body


class ExportBody(ProductBody):
    client: str
    audience: Literal['customer', 'internal']
    channels: tuple[Literal['authenticated_api', 'cli', 'public_widget', 'anonymous_api', 'customer'], ...] = ('authenticated_api',)
    # 04.95 registrations' source files, internal exports only. Never swept up by listing. W7b: a custom tool the
    # spec lists ships as its generated module with every export and runs in the delivered agent; this is not that path.
    domain_tools: Annotated[tuple[Annotated[str, Field(pattern=r'^[a-z][a-z0-9_]{0,63}$')], ...], Field(max_length=16)] = ()


def client_export_router(kernel, products, authenticator, *, gate=None):
    """`gate`: on a deployment that self-tests its builds, the designer's `export_gate`: the export follows Go live's
    quality gate and packages exactly the build it read. None on a deployment without self-tests (a hand-written agent's
    05.44 code download, which has no gate to follow)."""
    from agentogami.hosts.api import bearer
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix='/api/workspaces')
    service = ClientExport(kernel, products)

    async def body(ws_id: str, request: Request, principal: actor):
        await asyncio.to_thread(products.owned, principal, ws_id)
        return await read_body(request, ExportBody)

    @router.post('/{ws_id}/export')
    async def export(ws_id: str, principal: actor, data: Annotated[ExportBody, Depends(body)]):
        expected, quality = (None, None) if gate is None else await gate(principal, ws_id)
        try:
            archive = await service.export(principal, ws_id, **data.model_dump(), expected=expected, quality=quality)
        except (ExportRefused, NewError) as refused:
            diagnostic = str(refused) if isinstance(refused, ExportRefused) else 'client: use a valid project name'
            raise HTTPException(409, diagnostic) from None
        return Response(archive, media_type='application/zip',
            headers={'Content-Disposition': f'attachment; filename="{data.client}.zip"',
                     'Cache-Control': 'no-store'})

    return router
