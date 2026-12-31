"""Optional governed reranker (`POST {base_url}/v1/rerank`, WP1 F4; docs/REFERENCE-PARAMETERS.md "Knowledge reranker").

Default reranker in Agentogami is `None` (Agentic Hybrid SQL BM25 + pgvector RRF). The operator of a server switches one on for
every knowledge search with `AGENTOGAMI_RERANKER_URL` (`hosts/knowledge_wiring.reranker_at`; compose puts it on the embedding
handle, and the search asks `order`). When an operator explicitly enables an HTTP reranker (Cohere v2, Jina, OpenRouter, vLLM `--task score`, Infinity, or
`gateway.agentogami.com`), `GovernedReranker` governs every call with the exact discipline of `GovernedEmbedder`:
- Zero SDK/transport hidden retries (`follow_redirects=False`), bounded by `RERANK_TIMEOUT_S = 8.0` (capped to the
  run's remaining time).
- Pre-request durable budget admission (`admit`) and post-response exact settlement (`settle`) supporting BOTH
  per-1,000-searches pricing (Cohere) AND per-million-token pricing (Jina / OpenRouter), recording both
  `input_tokens` and `unit_count: 1` in the settlement usage payload.
- Fail-closed on authentication/permission refusals (`401`/`403` -> `RerankRefused`); optional explicit timeout/5xx
  degradation (`fallback_on_timeout=True`) preserves original RRF ordering and sets `skipped_reason`.
- Zero `fastembed`, `onnxruntime`, or `torch` imports in the core package.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import httpx

from agentogami.contracts import (
    Cost,
    GovernanceBypass,
    LimitReached,
    LimitReason,
    ReservationPurpose,
    RunDeps,
    RunFence,
)
from agentogami.kernel.budget import Budget, Refused
from agentogami.kernel.events.estimate import estimate_tokens_rough
from agentogami.kernel.gateway.build import ProviderModel
from agentogami.kernel.gateway.guard import embedding_run
from agentogami.kernel.gateway.model import ATTEMPT_HEADER, FRAMING_TOKENS, _scope
from agentogami.kernel.state import SqlUnitOfWorkFactory

__all__ = [
    "RERANK_MAX_DOCUMENTS",
    "RERANK_TIMEOUT_S",
    "GovernedReranker",
    "RerankOutcome",
    "RerankPrices",
    "RerankRefused",
    "RerankedDocument",
]

logger = logging.getLogger(__name__)

RERANK_TIMEOUT_S = 8.0
RERANK_MAX_DOCUMENTS = 100


class RerankRefused(RuntimeError):
    """Bounded reranker failure: never echoes provider response bodies, document text, or API keys."""


@dataclass(frozen=True)
class RerankPrices:
    """Dual pricing for `/v1/rerank`, in integer micro-units of `currency`:
    - `per_1k_searches`: micro-units per 1,000 rerank API calls (e.g. USD 2.00 -> `2_000_000`).
    - `per_mtok`: micro-units per 1,000,000 input tokens (e.g. USD 0.02 -> `20_000`).
    Both may be 0 on a local Infinity / vLLM server."""

    currency: str = "USD"
    per_1k_searches: int = 0
    per_mtok: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.currency, str) or len(self.currency) != 3 or not self.currency.isupper():
            raise ValueError("RerankPrices.currency must be a 3-letter uppercase ISO currency code")
        if (
            type(self.per_1k_searches) is not int
            or self.per_1k_searches < 0
            or type(self.per_mtok) is not int
            or self.per_mtok < 0
        ):
            raise ValueError("RerankPrices rates must be non-negative integer micro-units")

    def cost_for(self, *, tokens: int, searches: int = 1) -> Cost:
        search_micro = math.ceil((self.per_1k_searches * max(searches, 0)) / 1_000) if self.per_1k_searches else 0
        token_micro = math.ceil((self.per_mtok * max(tokens, 0)) / 1_000_000) if self.per_mtok else 0
        return Cost(amount=search_micro + token_micro, currency=self.currency)


@dataclass(frozen=True)
class RerankedDocument:
    index: int
    relevance_score: float


@dataclass(frozen=True)
class RerankOutcome:
    items: tuple[RerankedDocument, ...]
    skipped_reason: str | None = None


def _rerank_url(base_url: str) -> str:
    cleaned = base_url.strip().rstrip("/")
    if cleaned.endswith("/rerank"):
        return cleaned
    if cleaned.endswith(("/v1", "/v2")):
        return f"{cleaned}/rerank"
    return f"{cleaned}/v1/rerank"


def _extract_tokens(body: Mapping[str, Any], estimated: int) -> int:
    for key in ("usage", "meta"):
        sub = body.get(key)
        if isinstance(sub, Mapping):
            billed = sub.get("billed_units")
            if isinstance(billed, Mapping):
                st = billed.get("search_tokens") or billed.get("input_tokens")
                if isinstance(st, int) and not isinstance(st, bool) and st >= 0:
                    return st
            tok = sub.get("total_tokens") or sub.get("prompt_tokens") or sub.get("input_tokens")
            if isinstance(tok, int) and not isinstance(tok, bool) and tok >= 0:
                return tok
    return estimated


class GovernedReranker:
    role = "rerank"

    def __init__(
        self,
        provider: ProviderModel,
        *,
        budget: Budget,
        units: SqlUnitOfWorkFactory,
        prices: RerankPrices,
        http_client: httpx.AsyncClient | None = None,
        timeout_s: float = RERANK_TIMEOUT_S,
        fallback_on_timeout: bool = False,
    ) -> None:
        if timeout_s <= 0:
            raise ValueError("rerank timeout_s must be positive")
        self._provider = provider
        self._budget = budget
        self._units = units
        self._prices = prices
        self._http_client = http_client
        self._timeout_s = timeout_s
        self._fallback_on_timeout = fallback_on_timeout

    @property
    def model_id(self) -> str:
        return self._provider.model_name

    async def rerank(
        self,
        query: str,
        documents: Sequence[str],
        *,
        top_n: int | None = None,
    ) -> RerankOutcome:
        binding = embedding_run()
        run = None if binding is None else binding.ctx
        if run is None or not isinstance(run.deps, RunDeps):
            raise GovernanceBypass("rerank requires an owned governed run")
        if type(query) is not str or not query.strip():
            raise RerankRefused("Rerank query must be non-empty text")
        if isinstance(documents, (str, bytes)) or not isinstance(documents, Sequence):
            raise RerankRefused("Rerank documents must be a sequence of strings")
        docs = tuple(documents)
        if not docs:
            return RerankOutcome(items=())
        if len(docs) > RERANK_MAX_DOCUMENTS or any(type(d) is not str or not d.strip() for d in docs):
            raise RerankRefused(f"Rerank accepts 1 to {RERANK_MAX_DOCUMENTS} non-empty document strings")

        deps = run.deps
        estimated_tokens = estimate_tokens_rough(query) + sum(estimate_tokens_rough(d) for d in docs) + FRAMING_TOKENS
        if self._provider.window is not None and estimated_tokens > self._provider.window:
            raise LimitReached(LimitReason.CONTEXT)

        key = self._provider.api_key if self._provider.key_source is None else await self._provider.key_source()
        if embedding_run() is not binding:
            raise GovernanceBypass("rerank run context is no longer active")

        bound = self._prices.cost_for(tokens=estimated_tokens, searches=1)
        attempt_id = uuid4().hex
        left_s = await self._admit(deps, attempt_id, bound)
        if embedding_run() is not binding:
            raise GovernanceBypass("rerank run context is no longer active")

        effective_timeout = min(self._timeout_s, max(left_s, 0.1))
        limit_n = min(len(docs), top_n) if (isinstance(top_n, int) and top_n > 0) else len(docs)
        payload: dict[str, Any] = {
            "model": self._provider.model_name,
            "query": query,
            "documents": list(docs),
            "top_n": limit_n,
        }
        headers = {
            "Authorization": f"Bearer {key.reveal()}",
            "Content-Type": "application/json",
            ATTEMPT_HEADER: attempt_id,
        }

        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(follow_redirects=False)
        try:
            response = await client.post(
                _rerank_url(self._provider.base_url),
                json=payload,
                headers=headers,
                timeout=effective_timeout,
            )
        except httpx.TimeoutException:
            await asyncio.shield(
                self._settle(deps, attempt_id, Cost(amount=0, currency=bound.currency), settled_zero="timeout")
            )
            if self._fallback_on_timeout:
                return RerankOutcome(
                    items=tuple(RerankedDocument(index=i, relevance_score=0.0) for i in range(limit_n)),
                    skipped_reason="timeout",
                )
            raise RerankRefused("Rerank request timed out") from None
        except httpx.HTTPError:
            await asyncio.shield(
                self._settle(deps, attempt_id, Cost(amount=0, currency=bound.currency), settled_zero="unreachable")
            )
            if self._fallback_on_timeout:
                return RerankOutcome(
                    items=tuple(RerankedDocument(index=i, relevance_score=0.0) for i in range(limit_n)),
                    skipped_reason="unreachable",
                )
            raise RerankRefused("Rerank endpoint could not be reached") from None
        finally:
            if owns_client:
                await client.aclose()

        status = response.status_code
        if status in (401, 403):
            if self._provider.unbilled_errors_source:
                await asyncio.shield(
                    self._settle(deps, attempt_id, Cost(amount=0, currency=bound.currency), settled_zero="auth_refused")
                )
            raise RerankRefused(f"Rerank authentication refused (HTTP {status})")
        if status == 429:
            await asyncio.shield(
                self._settle(deps, attempt_id, Cost(amount=0, currency=bound.currency), settled_zero="rate_limited")
            )
            if self._fallback_on_timeout:
                return RerankOutcome(
                    items=tuple(RerankedDocument(index=i, relevance_score=0.0) for i in range(limit_n)),
                    skipped_reason="rate_limited",
                )
            raise RerankRefused("Rerank rate limited (HTTP 429)")
        if status >= 500:
            if self._provider.unbilled_errors_source:
                await asyncio.shield(
                    self._settle(deps, attempt_id, Cost(amount=0, currency=bound.currency), settled_zero="server_error")
                )
            if self._fallback_on_timeout:
                return RerankOutcome(
                    items=tuple(RerankedDocument(index=i, relevance_score=0.0) for i in range(limit_n)),
                    skipped_reason=f"http_{status}",
                )
            raise RerankRefused(f"Rerank provider error (HTTP {status})")
        if status != 200:
            if self._provider.unbilled_errors_source:
                await asyncio.shield(
                    self._settle(deps, attempt_id, Cost(amount=0, currency=bound.currency), settled_zero="bad_request")
                )
            raise RerankRefused(f"Rerank request refused (HTTP {status})")

        try:
            body = response.json()
        except ValueError:
            raise RerankRefused("Rerank response was not valid JSON") from None
        results = body.get("results") if isinstance(body, Mapping) else None
        if not isinstance(results, list):
            raise RerankRefused("Rerank response missing results array")

        parsed: list[RerankedDocument] = []
        seen_indices: set[int] = set()
        for entry in results:
            if not isinstance(entry, Mapping):
                raise RerankRefused("Rerank result entry is invalid")
            idx = entry.get("index")
            score = entry.get("relevance_score", entry.get("score"))
            if (
                type(idx) is not int
                or idx < 0
                or idx >= len(docs)
                or idx in seen_indices
                or type(score) not in (int, float)
                or not math.isfinite(score)
            ):
                raise RerankRefused("Rerank result index or score is invalid")
            seen_indices.add(idx)
            parsed.append(RerankedDocument(index=idx, relevance_score=float(score)))

        tokens = _extract_tokens(body, estimated_tokens)
        actual = self._prices.cost_for(tokens=tokens, searches=1)
        await asyncio.shield(
            self._settle(
                deps,
                attempt_id,
                actual,
                usage={"input_tokens": tokens, "output_tokens": 0, "unit_count": 1},
            )
        )
        run.usage.input_tokens += tokens
        return RerankOutcome(items=tuple(parsed[:limit_n]))

    async def order(self, query: str, texts: Sequence[str], *, top_n: int) -> tuple[int, ...]:
        """The places in `texts` of the `top_n` that answer `query` best, best first (what a knowledge search asks).

        A reranker that does not answer, refuses, or answers nonsense never fails the search: `texts` keeps its own order, and a
        warning says so (its kind only). A run stopped by its budget stops here as it does at any other call."""
        kept = tuple(range(min(top_n, len(texts))))
        try:
            outcome = await self.rerank(query, texts, top_n=top_n)
        except RerankRefused as refused:
            logger.warning("the reranker did not order this search, which keeps its own order: %s", refused)
            return kept
        if outcome.skipped_reason is not None:
            logger.warning("the reranker did not order this search, which keeps its own order: %s", outcome.skipped_reason)
            return kept
        best = tuple(item.index for item in outcome.items)
        return (*best, *(index for index in range(len(texts)) if index not in best))[:len(kept)]

    async def _admit(self, deps: RunDeps, attempt_id: str, bound: Cost) -> float:
        identity = deps.identity
        async with self._units(_scope(deps)) as uow:
            decision = await self._budget.admit(
                uow,
                attempt_id,
                self._budget.scope_keys(identity),
                bound,
                ReservationPurpose.MAIN,
                fence=RunFence(run_id=identity.run_id, generation=identity.generation),
                segment_id=identity.segment_id,
                role=self.role,
                model=self._provider.model_name,
                counts_request=False,
            )
            left = 0.0 if isinstance(decision, Refused) else (
                await self._budget.remaining(uow, identity.run_id)
            ).time_left_s
        if isinstance(decision, Refused):
            raise decision.stop()
        return left

    async def _settle(
        self,
        deps: RunDeps,
        attempt_id: str,
        actual: Cost,
        *,
        usage: Mapping[str, int] | None = None,
        settled_zero: str | None = None,
    ) -> None:
        async with self._units(_scope(deps)) as uow:
            await self._budget.settle(uow, attempt_id, actual, usage=usage, settled_zero=settled_zero)
