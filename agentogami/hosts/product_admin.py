"""05.10/05.21 admin detail on the one host (product-ux 5, design 4.4).

Reuse the fixed, disclosure-filtered projection from ext/server. It receives
no legacy AgentHost: usage comes from verified kernel root budgets; absent or
unreadable authority is unavailable. ProductServices supplies the exact
authenticated client/tenant boundary before retained or kernel reads.
"""

import asyncio
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from agentogami.contracts import Principal
from agentogami.hosts.auth import Authenticator
from agentogami.hosts.product import ProductServices


class _ReadModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AdminDocument(_ReadModel):
    path: str
    state: Literal["available", "missing", "unavailable"]
    content: str | None = None
    reason: str | None = None


class AdminReadSection(_ReadModel):
    state: Literal["available", "unavailable"]
    data: dict[str, Any] | None
    reason: str | None = None


class AdminWorkspaceDetail(_ReadModel):
    schema_version: Literal[1] = Field(alias="schema")
    workspace_id: str
    status: dict[str, Any]
    documents: list[AdminDocument]
    spec: AdminReadSection
    usage: AdminReadSection
    eval: AdminReadSection
    vault: AdminReadSection
    tools: AdminReadSection
    feedback: AdminReadSection


def product_admin_router(services: ProductServices, authenticator: Authenticator, *, kernel=None) -> APIRouter:
    from agentogami.hosts.api import admin_bearer
    from agentogami.hosts.admin_projection import (
        admin_unavailable as _admin_unavailable,
        admin_workspace_detail as _admin_workspace_detail,
    )

    actor = Annotated[Principal, Depends(admin_bearer(authenticator))]   # A Google admin is the operator under /api/admin
    # Router pattern reused from hermes-agent@0a374d167
    # hermes_cli/web_server.py:app L1010-1039; same app and bearer dependency.
    router = APIRouter(prefix="/api/admin/workspaces", tags=["admin"])

    @router.get("/{ws_id}/detail", response_model=AdminWorkspaceDetail, response_model_exclude_unset=True)
    async def detail(ws_id: str, principal: actor) -> AdminWorkspaceDetail:
        # reference@bc909070 backend/app/api/v1/org_console.py:org_dashboard
        # L112-127: privilege and authenticated scope precede each read.
        store = await asyncio.to_thread(services.operator_owned, principal, ws_id)
        result = await asyncio.to_thread(_admin_workspace_detail, None, store, ws_id, vault=services.vault)
        result["usage"] = {"state": "unavailable", "data": None,
            "reason": "trusted workspace usage is unavailable"}
        if kernel is not None:
            from agentogami.kernel.runtime.admin_reads import read_admin_workspace_usage
            try:
                status = await asyncio.to_thread(store.status, ws_id)
                usage = await read_admin_workspace_usage(kernel.host.units, principal, ws_id,
                    subject_id=status["principal"]["subject_id"])
                if usage is not None:
                    result["usage"] = {"state": "available", "data": usage.model_dump(mode="json")}
            except Exception as exc:  # isolate a damaged kernel section, as _admin_section does
                result["usage"] = _admin_unavailable(ws_id, "usage", exc)
        return AdminWorkspaceDetail.model_validate(result)

    return router
