"""Issue #111 / (spec copy-agent §2, §4, §5): the copy routes behind the deployment switch.

This is the only module that imports `agent_copy` (import-linter, and an AST scan test). It calls only the public entries; the
two-principal core is unreachable from here (spec A1): the owner's own copy is one principal, and a copy across accounts starts only from
`accept_offer` by the signed-in recipient. `AGENTOGAMI_AGENT_COPY` unset or anything but `1` means these routes are not
mounted at all, so they answer the same 404 as any route that does not exist (spec §3, "Route reached with the switch off"); the
carried-report click, the readers and the admin Copies page stay available, so published copies are not stranded.

Refusals are named and never carry document text. A foreign or absent workspace or offer is the one 404. A request never names a principal:
the sender and the recipient come from the signed-in person and the deployment's own records.
"""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import Field

from agentogami.contracts import Principal
from agentogami.hosts import agent_copy
from agentogami.hosts.agent_copy_origins import SWITCH, copy_enabled
from agentogami.hosts.product_routes import ProductBody, read_body

Email = Annotated[str, Field(min_length=3, max_length=254)]


class PreviewBody(ProductBody):
    language: Literal["en", "fa"] = "en"
    email: Email | None = None


class CopyBody(ProductBody):
    request_key: Annotated[str, Field(min_length=1, max_length=200)]
    spec_hash: Annotated[str, Field(min_length=1, max_length=200)]
    sources_digest: Annotated[str, Field(min_length=1, max_length=200)]
    travel_digest: Annotated[str, Field(min_length=1, max_length=200)]
    consent_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    language: Literal["en", "fa"] = "en"
    email: Email | None = None
    rights_confirmed: bool = False


class AcceptBody(ProductBody):
    consent_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    language: Literal["en", "fa"] = "en"


class EraseBody(ProductBody):
    reason: Annotated[str, Field(pattern=agent_copy.ERASE_REASON)]


def ports_for(kernel, products, authenticator, *, retirement=None) -> agent_copy.Ports:
    """Everything the copy needs, from the kernel; a request never chooses any of it."""
    from agentogami.hosts.brain_designer_facts import designer_flow_for
    from agentogami.hosts.golive import golive_for
    flow = designer_flow_for(kernel, products, authenticator, golive_for(kernel, products, authenticator))
    return agent_copy.Ports(products=products, units=kernel.host.units, engine=kernel.host.engine, authority=authenticator,
        composer=kernel.composer, evaluation=flow.evaluation, currency=kernel.spec.budget.currency, client_root=kernel.client.root,
        client_id=kernel.host.settings.client_id, identity=getattr(getattr(authenticator, 'google', None), 'registry', None), retirement=retirement)


def _refused(reason: agent_copy.CopyRefused) -> JSONResponse:
    return JSONResponse({"code": reason.code, "where": reason.where}, status_code=409)


def copy_router(kernel, products, authenticator, *, retirement=None) -> APIRouter:
    from agentogami.hosts.api import bearer

    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix="/api", tags=["copies"])
    ports = ports_for(kernel, products, authenticator, retirement=retirement)

    @router.post("/workspaces/{ws_id}/copies/preview")
    async def preview(request: Request, ws_id: str, principal: actor):
        await agent_copy.check_owner(ports, principal, ws_id)
        body = await read_body(request, PreviewBody)
        if body.email is not None:
            return await agent_copy.preview_offer(ports, principal, ws_id, email=body.email, language=body.language)
        return await agent_copy.preview_own_agent(ports, principal, ws_id, language=body.language)

    @router.post("/workspaces/{ws_id}/copies")
    async def start(request: Request, ws_id: str, principal: actor):
        await agent_copy.check_owner(ports, principal, ws_id)
        body = await read_body(request, CopyBody)
        try:
            if body.email is not None:
                return await agent_copy.send_offer(ports, principal, ws_id, email=body.email, request_key=body.request_key, spec_hash=body.spec_hash,
                    sources_digest=body.sources_digest, travel_digest=body.travel_digest, consent_sha256=body.consent_sha256, language=body.language,
                    rights_confirmed=body.rights_confirmed)
            return await agent_copy.copy_own_agent(ports, principal, ws_id, request_key=body.request_key, spec_hash=body.spec_hash,
                sources_digest=body.sources_digest, travel_digest=body.travel_digest, consent_sha256=body.consent_sha256, language=body.language)
        except agent_copy.CopyRefused as reason:
            return _refused(reason)

    @router.get("/copy-offers")
    async def offers(principal: actor):
        return await agent_copy.my_offers(ports, principal)

    @router.get("/copy-offers/{offer_id}")
    async def offer(offer_id: str, principal: actor, language: Literal["en", "fa"] = "en"):
        return await agent_copy.view_offer(ports, principal, offer_id, language=language)

    @router.post("/copy-offers/{offer_id}/accept")
    async def accept(request: Request, offer_id: str, principal: actor):
        body = await read_body(request, AcceptBody)
        try:
            return await agent_copy.accept_offer(ports, principal, offer_id, consent_sha256=body.consent_sha256, language=body.language)
        except agent_copy.CopyRefused as reason:
            return _refused(reason)

    @router.post("/copy-offers/{offer_id}/decline")
    async def decline(offer_id: str, principal: actor):
        try:
            return await agent_copy.decline_offer(ports, principal, offer_id)
        except agent_copy.CopyRefused as reason:
            return _refused(reason)

    @router.post("/copy-offers/{offer_id}/revoke")
    async def revoke(offer_id: str, principal: actor):
        try:
            return await agent_copy.revoke_offer(ports, principal, offer_id)
        except agent_copy.CopyRefused as reason:
            return _refused(reason)

    return router


async def erase_copy_route(kernel, products, authenticator, principal, copy_id, reason, *, retirement) -> JSONResponse:
    """§4's operator erase, for `admin_routes` (behind `deployment_operator`): the reason on the audit row, the row names the exact target, the coordinator does the rest."""
    from agentogami.hosts.workspace_retirement import RetirementBusy, RetirementIncomplete, RetirementRefused, RetirementUnknown
    ports = ports_for(kernel, products, authenticator, retirement=retirement)
    try:
        return JSONResponse(await agent_copy.erase_copy(ports, principal, copy_id, reason=reason))
    except agent_copy.CopyRefused as refused:
        return _refused(refused)
    except RetirementBusy:
        return JSONResponse({"code": "erase_busy", "where": None}, status_code=409)
    except RetirementRefused as refused:
        return JSONResponse({"code": "erase_refused", "where": None, "stage": refused.stage}, status_code=409)
    except (RetirementIncomplete, RetirementUnknown):
        return JSONResponse({"code": "erase_incomplete", "where": None}, status_code=503)


async def close_offers_for_workspace(uow, workspace) -> None:
    """§4: the retirement's decide-step hook: open offers of this workspace close with it (only this module imports `agent_copy`)."""
    await agent_copy.close_offers_for_workspace(uow, workspace)


async def sweep_copies(kernel, products, authenticator) -> dict:
    """§8's start-up sweep, through the route module: nothing else may import `agent_copy`. Runs whatever the switch says, so a copy
    committed before the switch was turned off still publishes."""
    ports = ports_for(kernel, products, authenticator)
    summary = await agent_copy.sweep(ports)
    return {**summary, **await agent_copy.sweep_offers(ports)}


__all__ = ["AcceptBody", "CopyBody", "EraseBody", "PreviewBody", "copy_enabled", "close_offers_for_workspace", "copy_router", "erase_copy_route", "ports_for", "sweep_copies", "SWITCH"]
