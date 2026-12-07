"""05.10 real human restore confirmation on the one authenticated host."""
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import Field

from agentogami.contracts import Principal, SpecRef
from agentogami.hosts.product_routes import ProductBody, read_body
from agentogami.hosts.rollback_service import ProductRollback


class RollbackBody(ProductBody):
    to: Annotated[int, Field(strict=True, ge=1)]
    request_id: Annotated[str, Field(strict=True, min_length=1, max_length=200)]


def rollback_router(kernel, products, authenticator):
    from agentogami.hosts.api import bearer
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    service = ProductRollback(kernel, products, authenticator)
    from agentogami.hosts.golive import golive_for
    golive = golive_for(kernel, products, authenticator)   # A serving workspace serves what it restored
    router = APIRouter(prefix='/api/workspaces/{ws_id}/spec', tags=['spec'])

    async def body(request: Request, ws_id: str, principal: actor):
        await service.human(principal, ws_id)
        return await read_body(request, RollbackBody)

    @router.post('/rollback')
    async def rollback(ws_id: str, principal: actor, value: Annotated[RollbackBody, Depends(body)]):
        result = await service.restore(principal, ws_id, value.to, value.request_id)
        await golive.after_restore(principal, ws_id, value.request_id, value.to, SpecRef.model_validate(result['spec_ref']))   # never fails the restore; repaired on the next read
        return result

    return router
