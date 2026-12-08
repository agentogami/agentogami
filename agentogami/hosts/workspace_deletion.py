"""item 10 S10: the owner's workspace deletion, over HTTP.

Two routes, both owner-only (the bearer's principal is checked again by the coordinator against the deployment's CURRENT
authority; a service principal is refused):

- `GET /api/workspaces/{ws_id}/deletion`: the confirmation screen's facts, written nowhere (`WorkspaceRetirement.preview`):
  what each custodian would erase, the shared rows kept, the legacy rows custody cannot prove, and every
  reason the deletion cannot start now (busy runs, tasks, budget reservations, with their ids).
- `DELETE /api/workspaces/{ws_id}`: `WorkspaceRetirement.retire`. **200 only when the workspace is `erased`**, i.e. when
  `mark_erased` found a receipt for every custodian of the frozen manifest and for the physical purge. Anything short of
  that is never a success: 409 `deletion_refused` (nothing was decided; the reasons are listed), 503 `deletion_incomplete`
  (decided, a purge failed or a port proof now refuses: call DELETE again, it resumes; `state` is `retiring`), 409
  `deletion_running` (another call is deleting this workspace now), 503 `deletion_unknown` (the database cannot say; the workspace
  stays fenced), 503 `deletion_unavailable` (this deployment cannot prove its write ports, so it deletes nothing).

An erased run answers 404 like any unknown run. The notice every answer carries is the product's promise and its
limit: erased from agentogami; copies already exported or sent, and backups, are not; usage records (amounts only) are kept.

`workspace_retirement(...)` is the composition: it builds the coordinator from the kernel's own ports; nothing a request
carries (a model, a tool, a body) chooses a store, a probe or a custodian.
"""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from agentogami.contracts import Principal
from agentogami.hosts.workspace_retirement import (
    ERASED_NOTICE, QualityDeletion, QualityFeedback, RetirementBusy, RetirementIncomplete, RetirementRefused,
    RetirementUnknown,
    WorkspaceRetirement, receipt_view, refusal_view,
)

logger = logging.getLogger("agentogami.workspace_deletion")


def workspace_retirement(kernel, products, authenticator, *, attachment_writes=(), environ=None):
    """The coordinator of this composition, or `None` when the composition cannot support it (a stand-in kernel without
    the retirement ports, or a binding lock pool that is missing): the routes then answer `deletion_unavailable`."""
    ports = getattr(kernel, "_retirement_ports", None)
    host = getattr(kernel, "host", None)
    if ports is None or host is None or products is None:
        return None
    from agentogami.hosts.exec_erasure import DockerExecProbe, NoExecProbe
    probe = NoExecProbe() if ports.staging_root is None else DockerExecProbe(ports.staging_root)
    world = getattr(kernel, "_test_world", None)

    async def worlds(scope, ref):
        return world
    trial_worlds = None
    if getattr(kernel, "_products", None) is not None and world is None:
        # RF-18b (review round 1, C1): the brain host closes the workspace's trial worlds (hosts/draft_trial.py)
        from agentogami.hosts.draft_trial import close_trial_worlds

        async def trial_worlds(scope):
            return await close_trial_worlds(kernel, scope)
    quality = QualityDeletion(host.engine, worlds=None if world is None else worlds, trial_worlds=trial_worlds)
    from agentogami.hosts.agent_copy_routes import close_offers_for_workspace   # An offer carries the names it would show; they end with the workspace
    import os
    from pathlib import Path
    from agentogami.hosts.golive import GOLIVE_VAR
    from agentogami.hosts.golive_erasure import LiveAgentErasure
    spool = (os.environ if environ is None else environ).get(GOLIVE_VAR) or None
    live_agents = LiveAgentErasure(Path(spool) if spool else None)   # The served agent and downloads of the workspace
    try:
        return WorkspaceRetirement(
            units=host.units, products=products, authority=authenticator, kernel=kernel, probe=probe,
            staging_root=ports.staging_root, vault=getattr(products, "vault", None),
            spec_routes=getattr(kernel, "_spec_routes", None), quality=quality, extra=(QualityFeedback(),),
            attachment_writes=tuple(attachment_writes), sandbox_writes=tuple(ports.sandbox_writes),
            code_sandbox=getattr(kernel, "_code_sandbox", None), on_decided=(close_offers_for_workspace,),
            live_agents=live_agents)
    except RetirementRefused:
        logger.warning("workspace deletion is unavailable: the composition lacks the binding lock pool")
        return None


def _answer(status: int, body: dict, **headers) -> JSONResponse:
    return JSONResponse({**body, "notice": ERASED_NOTICE}, status_code=status, headers=headers or None)


def workspace_deletion_router(service, authenticator):
    from agentogami.hosts.api import bearer
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix="/api", tags=["workspaces"])
    unavailable = {"error": "deletion_unavailable", "state": "active",
                   "message": "this deployment cannot delete a workspace"}

    @router.get("/workspaces/{ws_id}/deletion")
    async def preview(ws_id: str, principal: actor) -> JSONResponse:
        if service is None:
            return _answer(503, unavailable)
        try:
            return JSONResponse(await service.preview(principal, ws_id))
        except RetirementRefused as refused:
            return _answer(403 if refused.stage == "authority" else 409,
                           {"error": "deletion_refused", "refusals": [refusal_view(refused.stage, refused)]})

    @router.delete("/workspaces/{ws_id}")
    async def delete(ws_id: str, principal: actor) -> JSONResponse:
        if service is None:
            return _answer(503, unavailable)
        try:
            receipt = await service.retire(principal, ws_id)
        except RetirementRefused as refused:
            return _answer(403 if refused.stage == "authority" else 409,
                           {"error": "deletion_refused", "state": "active",
                            "refusals": [refusal_view(refused.stage, refused)]})
        except RetirementBusy:
            return _answer(409, {"error": "deletion_running",
                                 "message": "a deletion of this agent is already running: wait a moment and repeat the request"})
        except RetirementIncomplete as incomplete:
            logger.warning("workspace deletion decided but the %s step did not finish (%s)", incomplete.step,
                           type(incomplete.cause).__name__)
            return _answer(503, {"error": "deletion_incomplete", "state": "retiring", "step": incomplete.step,
                                 "message": "the deletion was decided and is not finished: repeat the request"},
                           **{"Retry-After": "5"})
        except RetirementUnknown:
            return _answer(503, {"error": "deletion_unknown", "state": "unknown",
                                 "message": "the database could not confirm the deletion: repeat the request"},
                           **{"Retry-After": "5"})
        if receipt.state != "erased":  # never a success before every receipt exists
            return _answer(503, {"error": "deletion_incomplete", "state": receipt.state,
                                 "message": "the deletion is not finished: repeat the request"})
        return JSONResponse(receipt_view(receipt))

    return router


__all__ = ["workspace_deletion_router", "workspace_retirement"]
