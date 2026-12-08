"""03.09 operator publication on the one host (spec 03 section 4.1; design section 7.4)."""

from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, ValidationError
from starlette.exceptions import HTTPException

from agentogami.contracts import PolicyControlSpec, Principal
from agentogami.hosts.auth import Authenticator
from agentogami.kernel.policy.revisions import PolicyPublication, PublicationDenied

if TYPE_CHECKING:
    from agentogami.hosts.wiring import Kernel


class ControlsBody(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    controls: tuple[PolicyControlSpec, ...]


def policy_router(kernel: "Kernel", authenticator: Authenticator) -> APIRouter:
    from agentogami.hosts.api import _json_body, bearer

    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix="/api")

    async def body(request: Request, _principal: actor) -> ControlsBody:
        try:
            data = _json_body(await request.body(), request.headers.get("content-type"))
        except ValueError:
            raise RequestValidationError([{"type": "json_invalid", "loc": ("body",), "msg": "JSON decode error"}]) from None
        try:
            return ControlsBody.model_validate(data)
        except ValidationError as refused:
            raise RequestValidationError([
                {**error, "loc": ("body", *error["loc"])}
                for error in refused.errors(include_url=False, include_input=False, include_context=False)
            ]) from None

    @router.post("/policy/revisions")
    async def publish(principal: actor, content: Annotated[ControlsBody, Depends(body)]) -> JSONResponse:
        service = PolicyPublication(kernel.host.units, authenticator,
                                    client_id=kernel.host.settings.client_id, clock=kernel.clock)
        try:
            revision = await service.publish_revision(content.controls, principal)
        except PublicationDenied:
            raise HTTPException(403, "policy publication requires deployment operator authority") from None
        return JSONResponse(revision.model_dump(mode="json"))

    return router
