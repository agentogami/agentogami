"""Owned workspace telemetry (spec 05.10/05.19; design section 4.4, I11).

The file store retains eval and feedback. Kernel runs currently have no
persisted workspace binding: caller-chosen session names cannot establish
one. Usage stays explicitly unavailable until that authority exists.
"""

from typing import Annotated

from fastapi import APIRouter, Depends

from agentogami.contracts import Principal
from agentogami.hosts.auth import Authenticator
from agentogami.hosts.product import ProductServices


def workspace_telemetry_router(services: ProductServices, authenticator: Authenticator) -> APIRouter:
    from agentogami.hosts.api import bearer

    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix="/api/workspaces", tags=["telemetry"])

    # Ported from hermes-agent@0a374d167 hermes_cli/web_routers/sessions.py:get_session_stats
    # (L505-523), with changes: FastAPI's sync handler runs file reads off-loop;
    # ProductServices proves client/tenant/subject ownership before the fixed
    # projection moved from ext/server.py:Handler._telemetry is read.
    @router.get("/{ws_id}/telemetry")
    def telemetry(ws_id: str, principal: actor) -> dict:
        store = services.owned(principal, ws_id)
        status = store.status(ws_id)
        feedback = store.feedback(ws_id)
        return {
            "workspace_id": ws_id,
            "client_agent_id": status.get("client_agent_id"),
            "spec_current": status.get("spec_current"),
            "usage": None,
            "usage_total": None,
            "availability": {
                "usage": False,
                "usage_total": False,
                "reason": "trusted_workspace_run_binding_unavailable",
            },
            "golden_cases": len(store.golden_set(ws_id).get("cases", [])),
            "feedback": {
                "total": len(feedback),
                "up": sum(item.get("rating") == "up" for item in feedback),
                "down": sum(item.get("rating") == "down" for item in feedback),
                "promoted": sum(bool(item.get("promoted")) for item in feedback),
            },
            "eval_reports": len(store.eval_reports(ws_id, repair=False)),
        }

    return router
