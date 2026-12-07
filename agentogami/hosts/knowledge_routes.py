"""04.85 future 05.38 / 05.59 backend: authenticated client choices from the page-choice card and the documents card."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from agentogami.capabilities.knowledge.ingest import MAX_INTERNAL_COLUMNS
from agentogami.contracts import GuardViolation, NotFound, Principal
from agentogami.adapters.http.web import WebRequestRefused
from sqlalchemy.exc import NoResultFound


class PageSelection(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    index: str = Field(min_length=1, max_length=256)
    run_id: str = Field(min_length=1, max_length=256)
    urls: list[str] = Field(min_length=1, max_length=200)


class DocumentSelection(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    index: str = Field(min_length=1, max_length=256)
    run_id: str = Field(min_length=1, max_length=256)
    artifact_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    # P69: CSV columns the client marks internal on its upload card (a catalog's cost price, a supplier). They go inside the
    # persisted selection and are cut out of the file before it is chunked, embedded or searched.
    internal_columns: list[Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1,
        max_length=200)]] = Field(default_factory=list, max_length=MAX_INTERNAL_COLUMNS)
    # P70: the name or id of one of the client's own document sources that this upload replaces (a weekly refresh).
    replaces: str | None = Field(default=None, min_length=1, max_length=512)
    # This upload is the text the client typed in Studio to correct `replaces` (required): it is read as Markdown under that source's
    # name, and the source shows it was corrected and when. A person types it; no model writes it.
    correction: bool = False


class RemovalSelection(BaseModel):
    """P70: the client's approval to delete one of its own sources, by name or id, with all its chunks."""
    model_config = ConfigDict(strict=True, extra="forbid")
    index: str = Field(min_length=1, max_length=256)
    run_id: str = Field(min_length=1, max_length=256)
    source: str = Field(min_length=1, max_length=512)


def job_view(row):
    """05.26's accounting projection excludes the private authority snapshot."""
    return {name: row[name] for name in ("job_id", "index_name", "state", "pages_read", "pages_skipped", "chunks", "tokens", "cost")}


def knowledge_router(authenticator, service):
    from agentogami.hosts.api import bearer
    from agentogami.contracts import TenantScope
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix="/api/knowledge")

    @router.post("/selections/pages")
    async def pages(body: PageSelection, principal: actor):
        try:
            return {"job_id": await service.select_pages(principal, body.run_id, body.index, body.urls)}
        except (GuardViolation, WebRequestRefused, NoResultFound):
            raise HTTPException(403, "Knowledge selection is unavailable") from None

    @router.post("/selections/documents")
    async def document(body: DocumentSelection, principal: actor):
        try:
            return {"job_id": await service.select_document(principal, body.run_id, body.index, body.artifact_id,
                internal_columns=body.internal_columns, replaces=body.replaces, correction=body.correction)}
        except (GuardViolation, NoResultFound):
            raise HTTPException(403, "Knowledge selection is unavailable") from None

    @router.post("/selections/removals")
    async def removal(body: RemovalSelection, principal: actor):
        try:
            return {"job_id": await service.select_removal(principal, body.run_id, body.index, body.source)}
        except (GuardViolation, NoResultFound):
            raise HTTPException(403, "Knowledge selection is unavailable") from None

    @router.get("/jobs/{job_id}")
    async def result(job_id: str, run_id: str, principal: actor):
        await service._actor(principal)
        row = await service.store.job(job_id, scope=TenantScope(client_id=principal.client_id, tenant_id=principal.tenant_id),
            owner_subject_id=principal.subject_id, run_id=run_id)
        if row is None:
            raise NotFound("Knowledge job is unavailable")
        return job_view(row)
    return router
