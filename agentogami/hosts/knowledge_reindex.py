"""Background zero-downtime Knowledge Re-Indexing orchestration & REST API (WP3 F11).

All `cap_knowledge.*` DML lives strictly inside `capabilities/knowledge/store.py` (`KnowledgeStore.read_chunks_for_reindex`
and `KnowledgeStore.swap_index_embeddings`, respecting `NAMESPACE_WRITERS`).

Endpoints:
- `POST /api/knowledge/{workspace_id}/reindex`
- `GET /api/knowledge/{workspace_id}/reindex-jobs/{job_id}`
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from agentogami.capabilities.knowledge.store import SUPPORTED_DIMENSIONS, KnowledgeStore
from agentogami.contracts import Cost, Principal, PrincipalKind, Scope, SecretUnavailable, TenantScope
from agentogami.hosts.tenant_providers import TenantProviderStore, assert_safe_provider_url
from agentogami.kernel.budget.operator import OperatorAttempts
from agentogami.kernel.budget.scopes import PeriodAllowances
from agentogami.kernel.events.estimate import estimate_tokens_rough
from agentogami.kernel.gateway.catalog import resolve_model
from agentogami.kernel.gateway.embeddings import OperatorEmbedder
from agentogami.kernel.gateway.pricing import Prices

__all__ = [
    "ReindexBody",
    "ReindexJobStatus",
    "ReindexManager",
    "build_reindex_embed_batch",
    "knowledge_reindex_router",
]

logger = logging.getLogger(__name__)

EmbedBatchFn = Callable[..., Awaitable[Sequence[Sequence[float]]]]


class ReindexBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_embedding_model: str = Field(min_length=1, max_length=200)
    target_dimensions: int = Field(default=1536)
    index_name: str = Field(default="default", min_length=1, max_length=128)


@dataclass
class ReindexJobStatus:
    job_id: str
    workspace_id: str
    index_name: str
    target_embedding_model: str
    target_dimensions: int
    status: str  # queued | running | swapping | completed | failed
    processed_chunks: int = 0
    total_chunks: int = 0
    estimated_cost_usd: float | None = None
    error: str | None = None
    created_at: str = ""
    finished_at: str | None = None

    def as_json(self) -> dict[str, Any]:
        return asdict(self)


def _validate_target_dimensions(model_spec: str, requested_dims: int) -> int:
    if requested_dims not in SUPPORTED_DIMENSIONS:
        raise ValueError(
            f"Unsupported embedding dimension {requested_dims}. Supported pgvector dimensions are 768, 1024, or 1536 "
            "(for 3072-dimension models like text-embedding-3-large or gemini-embedding-001, select 1536 Matryoshka)."
        )
    prov, _, mid = model_spec.partition(":")
    entry = resolve_model(prov or "openai", mid or model_spec)
    if not entry.custom and entry.kind == "embedding":
        allowed = set(entry.matryoshka_dims or ())
        if entry.dimensions:
            allowed.add(entry.dimensions)
        if allowed and requested_dims not in allowed:
            raise ValueError(
                f"{entry.display_name} supports dimensions {sorted(allowed)}, not {requested_dims}."
            )
    return requested_dims


class ReindexManager:
    """In-process background re-index coordinator; live search reads the active index uninterrupted until atomic swap."""

    def __init__(self, store: KnowledgeStore, embed_batch: EmbedBatchFn, *, batch_size: int = 32) -> None:
        self._store = store
        self._embed_batch = embed_batch
        self._batch_size = max(1, min(batch_size, 100))
        self._jobs: dict[tuple[str, str, str], ReindexJobStatus] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    def get_job(self, client_id: str, tenant_id: str, job_id: str) -> ReindexJobStatus | None:
        return self._jobs.get((client_id, tenant_id, job_id))

    async def start_reindex(
        self,
        *,
        scope: TenantScope,
        workspace_id: str,
        index_name: str,
        target_embedding_model: str,
        target_dimensions: int,
        run_inline: bool = False,
    ) -> ReindexJobStatus:
        validated_dims = _validate_target_dimensions(target_embedding_model, target_dimensions)
        idx_meta, chunks = await self._store.read_chunks_for_reindex(index_name, scope=scope)
        if idx_meta is None:
            raise LookupError(f"Knowledge index {index_name!r} was not found for this workspace.")

        prov, _, mid = target_embedding_model.partition(":")
        cat = resolve_model(prov or "openai", mid or target_embedding_model)
        est_tokens = sum(estimate_tokens_rough(str(c["text"])) for c in chunks)
        est_usd = (
            round((est_tokens / 1_000_000.0) * cat.input_usd_per_mtok, 6)
            if cat.input_usd_per_mtok is not None
            else None
        )

        job_id = f"reidx_{uuid4().hex[:12]}"
        job = ReindexJobStatus(
            job_id=job_id,
            workspace_id=workspace_id,
            index_name=index_name,
            target_embedding_model=target_embedding_model,
            target_dimensions=validated_dims,
            status="queued",
            processed_chunks=0,
            total_chunks=len(chunks),
            estimated_cost_usd=est_usd,
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        self._jobs[(scope.client_id, scope.tenant_id, job_id)] = job

        if run_inline:
            await self._execute(scope, job, chunks)
        else:
            task = asyncio.create_task(self._execute(scope, job, chunks))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return job

    async def _execute(self, scope: TenantScope, job: ReindexJobStatus, chunks: list[dict[str, Any]]) -> None:
        job.status = "running"
        try:
            accepts_scope = len(inspect.signature(self._embed_batch).parameters) >= 4
            reembedded: list[dict[str, Any]] = []
            for offset in range(0, len(chunks), self._batch_size):
                batch = chunks[offset : offset + self._batch_size]
                texts = [str(item["text"]) for item in batch]
                if accepts_scope:
                    vectors = await self._embed_batch(job.target_embedding_model, job.target_dimensions, texts, scope)
                else:
                    vectors = await self._embed_batch(job.target_embedding_model, job.target_dimensions, texts)
                if len(vectors) != len(batch):
                    raise RuntimeError("Embedding provider returned mismatched vector batch length.")
                for item, vec in zip(batch, vectors):
                    if len(vec) != job.target_dimensions or any(not math.isfinite(float(x)) for x in vec):
                        raise RuntimeError("Embedding provider returned invalid vector dimensions.")
                    reembedded.append({**item, "embedding": [float(x) for x in vec]})
                job.processed_chunks = len(reembedded)

            job.status = "swapping"
            await self._store.swap_index_embeddings(
                job.index_name,
                scope=scope,
                target_model_id=job.target_embedding_model,
                target_dimensions=job.target_dimensions,
                reembedded_rows=reembedded,
            )
            job.status = "completed"
            job.finished_at = datetime.now(timezone.utc).isoformat()
        except Exception as exc:  # noqa: BLE001 - preserve active index untouched on any failure
            logger.warning("knowledge reindex %s failed cleanly (live index untouched): %s", job.job_id, type(exc).__name__)
            job.status = "failed"
            job.error = str(exc)[:240] or "Re-indexing failed; active knowledge index was kept untouched."
            job.finished_at = datetime.now(timezone.utc).isoformat()


def build_reindex_embed_batch(
    kernel: Any,
    tenant_store: TenantProviderStore,
    *,
    environ: Mapping[str, str] | None = None,
    http_client: Any = None,
) -> EmbedBatchFn:
    """Governed background embedding callback routed through `OperatorAttempts` + `OperatorEmbedder` (zero direct SDK calls)."""
    env = os.environ if environ is None else environ
    client_id: str = kernel.host.settings.client_id

    async def _embed(
        model_spec: str,
        dimensions: int,
        texts: Sequence[str],
        scope: TenantScope,
    ) -> Sequence[Sequence[float]]:
        prov, _, mid = model_spec.partition(":")
        provider_id = (prov or "openai").strip().lower()
        entry = resolve_model(provider_id, mid or model_spec)
        mode = "cloud" if (env.get("AGENTOGAMI_DEPLOYMENT_MODE") == "cloud" or bool(env.get("AGENTOGAMI_BILLING_CONFIG"))) else "self_hosted"

        raw_key = ""
        wire = entry.wire
        base_url = ""
        async with kernel.host.units(Scope.system(client_id)) as uow:
            try:
                secret, wire, base_url = await tenant_store.resolve_key(
                    uow.session, client_id=client_id, tenant_id=scope.tenant_id, provider_id=provider_id
                )
                raw_key = secret.reveal()
            except SecretUnavailable:
                raw_key = ""

        if not raw_key:
            deploy_providers = getattr(getattr(getattr(kernel, "client", None), "deploy", None), "providers", None) or {}
            if provider_id in deploy_providers:
                dp = deploy_providers[provider_id]
                wire = dp.wire
                base_url = dp.base_url
                raw_key = (await kernel.host.secrets.resolve(dp.api_key)).reveal()
            elif provider_id in ("ollama", "infinity", "vllm") and mode == "self_hosted":
                _, base_url = assert_safe_provider_url(provider_id, None, deployment_mode="self_hosted")
                raw_key = "local"
            else:
                raise RuntimeError(f"No active embedding provider credential configured for {provider_id}.")

        operator = Principal(
            client_id=scope.client_id,
            tenant_id=scope.tenant_id,
            subject_id="knowledge-reindex",
            kind=PrincipalKind.SERVICE,
            scopes=frozenset(),
        )
        ledger = OperatorAttempts(
            kernel.host.units,
            operator,
            allowances=PeriodAllowances(),
            limit=Cost(amount=10_000_000, currency="USD"),
            step="knowledge-reindex",
        )
        in_rate = Decimal(str(entry.input_usd_per_mtok or 0.0))
        prices = Prices(input=in_rate, output=Decimal("0"))
        embedder = OperatorEmbedder(
            base_url,
            raw_key,
            entry.wire_model_id,
            ledger=ledger,
            prices=prices,
            http_client=http_client,
            wire=wire,
        )
        try:
            ask_dim = dimensions if (entry.matryoshka_dims or wire == "gemini") else None
            return await embedder.embed(texts, dimensions=ask_dim)
        finally:
            await embedder.close()

    return _embed


def knowledge_reindex_router(
    manager: ReindexManager,
    actor_dep: Any,
    products: Any = None,
) -> APIRouter:
    router = APIRouter(prefix="/api/knowledge", tags=["knowledge-reindex"])

    async def _owner_of(principal: Principal, workspace_id: str) -> None:
        # A person only, and only for a workspace they own: another subject's or tenant's id is the same 404 as an unknown one.
        if principal.kind is not PrincipalKind.USER or principal.tenant_id in ("", "*"):
            raise HTTPException(403, "Workspace owner sign-in required.")
        if products is not None:
            await asyncio.to_thread(products.owned, principal, workspace_id)

    @router.post("/{workspace_id}/reindex")
    async def trigger_reindex(
        workspace_id: str,
        body: ReindexBody,
        principal: Principal = Depends(actor_dep),
    ) -> JSONResponse:
        await _owner_of(principal, workspace_id)
        scope = TenantScope(client_id=principal.client_id, tenant_id=principal.tenant_id)
        try:
            job = await manager.start_reindex(
                scope=scope,
                workspace_id=workspace_id,
                index_name=body.index_name,
                target_embedding_model=body.target_embedding_model,
                target_dimensions=body.target_dimensions,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        return JSONResponse(job.as_json(), status_code=202, headers={"Cache-Control": "no-store"})

    @router.get("/{workspace_id}/reindex-jobs/{job_id}")
    async def get_reindex_job(
        workspace_id: str,
        job_id: str,
        principal: Principal = Depends(actor_dep),
    ) -> JSONResponse:
        await _owner_of(principal, workspace_id)
        job = manager.get_job(principal.client_id, principal.tenant_id, job_id)
        if job is None or job.workspace_id != workspace_id:
            raise HTTPException(404, "Re-index job not found.")
        return JSONResponse(job.as_json(), headers={"Cache-Control": "no-store"})

    return router
