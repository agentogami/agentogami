"""03.04 reviewer routes on the one host (design section 7.4).

Hermes api_server_runs.py:_handle_run_approval checks ownership before deciding,
strictly bounds choices and returns 409 for inactive approvals. We add durable
revision checks; session grants remain 03.30 and never mean approve-once.
"""

from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from starlette.exceptions import HTTPException

from agentogami.contracts import Approval, Principal, Scope
from agentogami.hosts.auth import Authenticator
from agentogami.kernel.policy.decisions import (ApprovalDecisions, DecisionConflict, DecisionEnded, DecisionRefused, MAX_APPROVAL_PAGE,
                                              MAX_NOTE_CHARS, SessionAllowRefused)

if TYPE_CHECKING:
    from agentogami.hosts.wiring import Kernel


async def waiting_resume_unavailable(run_id: str, scope: Scope) -> None:
    """Explicit bounded-item refusal until 03.05 supplies the waiting resume path."""
    raise RuntimeError("approval decision committed; waiting-approval resume requires 03.05")


class PendingApprovalView(Approval):
    """05.14 existing reviewer projection plus advisory current grant eligibility.

    Canonical args/resource are retained for wire compatibility; the card never
    renders or sends them. A true flag grants nothing: decide rechecks authority,
    revision and expiry, then issues only inside its existing transaction.
    """

    run_id: str
    tool: str
    description: str
    args: dict[str, Any]
    resource_key: str | None
    allow_for_session: bool = Field(strict=True)
    # The reader's own try-out of their own agent, for an action that changes something: Approve really sends it (the card says so)
    own_trial: bool = Field(default=False, strict=True)
    # Set on a card nobody can answer any more: the platform was updated while it waited, and this release cannot read what its run is
    # pinned to. A decision on it is a 409 that says so and ends the run; nothing of the card ever runs.
    ended: Literal["platform_updated"] | None = None


# The build card's tool, named here because build_approval imports the brain product and core must
# run without it (05.49 clean core); test_approval_card_decider pins it to build_approval.BUILD_TOOL.
BUILD_TOOL = 'brain.build_agent'


# Ported from hermes-agent@0a374d167 gateway/platforms/api_server_runs.py:
# _handle_run_approval (1168-1216), with changes: strict body, current role/subject
# eligibility, one tenant-scoped durable decision and event instead of memory.
def approval_service(kernel: "Kernel", authenticator: Authenticator) -> ApprovalDecisions:
    """05.28 shares the native reviewer's exact current eligibility service."""
    routes = getattr(kernel, "_spec_routes", None)
    return ApprovalDecisions(
        kernel.host.units, authenticator, tools=kernel.root_scope.tools, clock=kernel.clock,
        approvals_decided=getattr(kernel.runtime, "approvals_decided", waiting_resume_unavailable),
        # the run's own assembly: its tools and, the cards approved only by themselves (no session allow)
        _surface_for_run=getattr(routes, "_surface_for_run", None),
        _own_trial=getattr(routes, "_own_trial", None),   # Studio's host only: the workspace owner's try-out of their agent
        # A waiting run whose card nobody can answer: ended as its own person's stop would end it (no spec is read)
        _end_run=lambda run: kernel.runtime.cancel(run.run_id, run.principal),
        requester_decides=frozenset({BUILD_TOOL}),   # The build card
    )


def approval_router(kernel: "Kernel", authenticator: Authenticator) -> APIRouter:
    # Local import avoids a module cycle while reusing the host's exact body/auth rules.
    from agentogami.hosts.api import RunId, _json_body, _plain, bearer

    service = approval_service(kernel, authenticator)
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix="/api")

    class DecisionBody(BaseModel):
        model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
        decision: Literal["approve", "approve_for_session", "deny", "request_changes"]
        revision: int = Field(ge=0, strict=True)
        note: Annotated[str, StringConstraints(max_length=MAX_NOTE_CHARS), AfterValidator(_plain)] | None = None
        # RF-53: the digest of the action the reviewer was shown; another one is 409 and changes nothing.
        digest: Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")] | None = None

    async def body(request: Request, _principal: actor) -> DecisionBody:
        try:
            data = _json_body(await request.body(), request.headers.get("content-type"))
        except ValueError:
            raise RequestValidationError([{"type": "json_invalid", "loc": ("body",), "msg": "JSON decode error"}]) from None
        try:
            return DecisionBody.model_validate(data)
        except ValidationError as refused:
            raise RequestValidationError([
                {**error, "loc": ("body", *error["loc"])}
                for error in refused.errors(include_url=False, include_input=False, include_context=False)
            ]) from None

    @router.get("/approvals")
    async def pending(principal: actor, status: Literal["pending"] = "pending",
                      limit: Annotated[int, Query(ge=1, le=MAX_APPROVAL_PAGE)] = MAX_APPROVAL_PAGE,
                      offset: Annotated[int, Query(ge=0)] = 0) -> JSONResponse:
        approvals, next_offset = await service.list_pending(principal, limit=limit, offset=offset)
        headers = {} if next_offset is None else {
            "Link": f'</api/approvals?status={status}&limit={limit}&offset={next_offset}>; rel="next"'
        }
        return JSONResponse([PendingApprovalView.model_validate(row).model_dump(mode="json")
                             for row in approvals], headers=headers)

    @router.post("/approvals/{approval_id}")
    async def decide(approval_id: RunId, principal: actor, decision: Annotated[DecisionBody, Depends(body)]) -> JSONResponse:
        try:
            result = await service.decide(approval_id, principal, decision.decision, decision.revision, decision.note,
                                           digest=decision.digest)
        except SessionAllowRefused as refused:
            raise HTTPException(409, str(refused)) from None
        except DecisionEnded as ended:   # the code lets the card say it in the reader's language
            raise HTTPException(409, {"code": "platform_updated", "message": str(ended)}) from None
        except DecisionConflict:
            raise HTTPException(409, "approval decision conflicts with current state") from None
        except DecisionRefused as refused:
            raise HTTPException(403, str(refused)) from None
        return JSONResponse(result.model_dump(mode="json"))

    return router
