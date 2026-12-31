"""04.83 embedding role (connections-knowledge 4-6; design 7.2/9).

The existing brake owns each batch's hold and cost. Ingest jobs use an owned
governed run too. No SDK retry, silent vector fitting or zero fallback: a
transient answer is retried by the gateway, each try a new attempt with its own
admission and id (I2, design 7.2 step 6).
"""
from __future__ import annotations

import asyncio
import math
import weakref
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from contextlib import contextmanager
from contextvars import ContextVar
from types import SimpleNamespace
from typing import Literal, Protocol
from uuid import uuid4

import httpx
from google.genai import types as genai_types
from google.genai.errors import APIError as GoogleGenAIAPIError
from openai import APIConnectionError, APIError, APIStatusError, AsyncOpenAI
from pydantic_ai.messages import ModelResponse
from pydantic_ai.usage import RequestUsage

from agentogami.contracts import (Cost, GovernanceBypass, KernelStop, LimitReached, LimitReason, NotFound,
                               ReservationPurpose, RunDeps, RunFence, StaleGeneration, StateUnavailable)
from agentogami.kernel.budget import Budget, Refused
from agentogami.kernel.events.estimate import estimate_tokens_rough
from agentogami.kernel.gateway.build import ProviderModel, _gemini_client
from agentogami.kernel.gateway.errors import Transient, classify
from agentogami.kernel.gateway.guard import embedding_run
from agentogami.kernel.gateway.model import ATTEMPT_HEADER, FRAMING_TOKENS, _bounded_timeout, _scope, _settled_zero_reason
from agentogami.kernel.gateway.pricing import Prices, request_bound, usage_cost
from agentogami.kernel.gateway.retry import jittered_backoff
from agentogami.kernel.state import SqlUnitOfWorkFactory


class EmbeddingRefused(RuntimeError):
    """Bounded error: provider bodies, input text and credentials stay private. `code` says whose it is, where that is known: `route`
    (the provider account refused, or could not be reached) or `budget` (the agent's own spending limit)."""

    def __init__(self, message: str, *, code: Literal["route", "budget"] | None = None) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class _RetryProfile:
    """docs/REFERENCE-PARAMETERS.md "Knowledge embedding requests": production's 8 parallel ingests drew OpenRouter 429s.
    `one_wait_s` bounds a single wait, `total_wait_s` every wait of one job, query or operator load: dispatch's bound of 600 s must
    not cut an ingest off and leave its write uncertain. All NET-NEW, each shaped after openclaw's index and query profiles."""
    tries: int
    base_s: float
    backoff_max_s: float
    one_wait_s: float
    total_wait_s: float


_INGEST_RETRIES = _RetryProfile(tries=5, base_s=1.0, backoff_max_s=16.0, one_wait_s=60.0, total_wait_s=180.0)
# A live search has no paid work to save and a person waiting; a tool bound of 30 s, so it gives up early (openclaw's `query` profile).
_QUERY_RETRIES = _RetryProfile(tries=3, base_s=0.5, backoff_max_s=8.0, one_wait_s=8.0, total_wait_s=8.0)
_EMBEDDING_CONCURRENCY = 3          # NET-NEW: embedding requests in flight per process (per event loop), so a burst of ingests queues
RATE_LIMITED = "rate_limited"
"""The `settled_zero` reason of an attempt the provider refused with HTTP 429."""
_SLOTS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_sleep = asyncio.sleep              # the tests record the backoff instead of waiting


def _request_slot() -> asyncio.Semaphore:
    """This event loop's embedding slots (Pattern: `kernel/dispatch/attachment_conversion._extraction_semaphore`)."""
    loop = asyncio.get_running_loop()
    slots = _SLOTS.get(loop)
    if slots is None:
        slots = _SLOTS[loop] = asyncio.Semaphore(_EMBEDDING_CONCURRENCY)
    return slots


def _retry_wait(typed: Transient, tries: int, waited_s: float, profile: _RetryProfile) -> float | None:
    """How long to wait before the next try, or None: no more. `tries` have been made and `waited_s` already waited out. The provider's
    Retry-After wins, else backoff with Hermes's jitter."""
    # Pattern from hermes-agent@0a374d16 agent/turn_recovery.py:compute_error_backoff, with changes: our tries, base and totals.
    if tries >= profile.tries:
        return None
    wait = typed.retry_after if typed.retry_after is not None else jittered_backoff(
        tries, base_delay=profile.base_s, max_delay=profile.backoff_max_s)
    return None if wait > profile.one_wait_s or waited_s + wait > profile.total_wait_s else wait


def _zero_settlement(error: APIError, unbilled: bool) -> tuple[bool, str | None]:
    """Whether this failed attempt settles at 0, and why. (1) with its two exceptions: a recorded provider source; a request that
    never connected; and 's HTTP 429, a refusal that was not served and reports no usage. Otherwise the hold stays."""
    if isinstance(error, APIStatusError):
        return (True, RATE_LIMITED) if error.status_code == 429 else (unbilled, None)
    reason = _settled_zero_reason(error)
    return reason is not None, reason


# Names a route may answer for an open-weights model that its hosts rename, compared without case. An explicit list, never a
# pattern: OpenRouter answers "parasail-bge-m3" for "baai/bge-m3" (observed live, 2026-11-08), the upstream host's own name; a
# fine-tune ("finetuned-bge-m3"), another vendor's ("evil/x-bge-m3") or a larger model ("bge-m3-large") is a different model.
# Only the routes named here take it; a closed model (openai/text-embedding-3-small) keeps the exact rule.
_ANSWERED_AS = {"baai/bge-m3": frozenset({"baai/bge-m3", "bge-m3", "parasail-bge-m3"})}


# One embedding request's longest wait. A local model server loads its model at the first request, which takes 5 to 20 s.
REQUEST_TIMEOUT_S = 120.0
_HTTPX_DEFAULT = httpx.Timeout(5.0)


def _request_timeout(client: httpx.AsyncClient | None) -> float | httpx.Timeout:
    """The client's timeout when it was given one, else `REQUEST_TIMEOUT_S`. The host's shared client has none on purpose
    (`hosts/wiring.py`: each SDK keeps its own), which httpx shows as its default of 5 s: too short to be meant."""
    return REQUEST_TIMEOUT_S if client is None or client.timeout == _HTTPX_DEFAULT else client.timeout


def answered_model_matches(configured: str, answered: object) -> bool:
    """Whether a response's `model` is the configured one. A gateway may answer with the un-prefixed name of a vendor-prefixed
    model (OpenRouter: configured "openai/text-embedding-3-small", answered "text-embedding-3-small"), so one leading
    "<vendor>/" is stripped from the configured name before comparing; any other name is a different model and is refused.

    An OpenRouter slug is lower case ("baai/bge-m3") while the host behind it may answer the Hugging Face spelling
    ("BAAI/bge-m3"), so the vendor part alone is compared without case. The model part is compared exactly, except for the explicit `_ANSWERED_AS`
    names of an open-weights model (which compare without case)."""
    if not isinstance(answered, str):
        return False
    if answered == configured or ("/" in configured and answered == configured.split("/", 1)[1]):
        return True
    if ":" in configured and answered == configured.split(":", 1)[0]:
        return True
    if ":" in answered and answered.split(":", 1)[0] == configured:
        return True
    if answered.casefold() in _ANSWERED_AS.get(configured.casefold(), ()):
        return True
    vendor, _, model = configured.partition("/")
    told_vendor, slash, told_model = answered.partition("/")
    return bool(model) and bool(slash) and told_model == model and told_vendor.casefold() == vendor.casefold()


@dataclass(frozen=True)
class EmbeddingVector:
    model_id: str
    dimensions: int
    vector: tuple[float, ...]


@dataclass(frozen=True)
class _EmbeddingAttempts:
    binding: object
    task: object
    on_attempt: object = None
    attempt_ids: tuple[str, ...] = ()
    active: bool = True
    waited_s: float = 0.0      # The job's retry waits so far, across its batches

    def check(self):
        if not self.active or embedding_run() is not self.binding or asyncio.current_task() is not self.task:
            raise GovernanceBypass("embedding receipt requires its active same-task binding")


_ATTEMPTS: ContextVar[_EmbeddingAttempts | None] = ContextVar("agentogami_embedding_attempts", default=None)


@contextmanager
def _collect_embedding_attempts(*, on_attempt=None):
    """04.85 private host accounting; gateway IDs, never caller-supplied usage.

    IDs survive error/cancellation. A proposed ID without a durable reservation
    did not reach provider I/O; an unsettled reservation remains unknown spend.
    No additional admission/writer path and no change to embed()'s return type.
    """
    binding = embedding_run()
    if binding is None or _ATTEMPTS.get() is not None:
        raise GovernanceBypass("embedding receipt requires an active binding and cannot be nested")
    receipt = _EmbeddingAttempts(binding, asyncio.current_task(), on_attempt)
    token = _ATTEMPTS.set(receipt)
    try:
        yield receipt
    finally:
        object.__setattr__(receipt, "active", False)
        _ATTEMPTS.reset(token)


def request_batches(inputs: tuple[str, ...], window: int | None) -> list[tuple[str, ...]]:
    """P64: split `inputs` into consecutive requests of at most 100 inputs whose estimate (plus `FRAMING_TOKENS`) fits `window`.

    Ported from openclaw@c074824a2 extensions/memory-core/src/memory/manager-embedding-policy.ts:buildMemoryEmbeddingBatches
    (greedy: the batch closes when the next input would pass the token budget), with changes: our token estimate and
    window less `FRAMING_TOKENS` instead of bytes and a fixed 8000, plus the 100-input cap. One input that cannot fit alone
    goes alone, and `_send`'s window check (the hard guard) refuses it.
    """
    budget = None if window is None else window - FRAMING_TOKENS
    batches, start, used = [], 0, 0
    for index, item in enumerate(inputs):
        cost = estimate_tokens_rough(item)
        if index > start and (index - start == 100 or (budget is not None and used + cost > budget)):
            batches.append(inputs[start:index])
            start, used = index, 0
        used += cost
    batches.append(inputs[start:])
    return batches


class GovernedEmbedder:
    role = "embedding"
    # The deployment's optional `GovernedReranker` for searches with this handle (compose sets it); it orders what they found.
    reranker: Any = None

    def __init__(self, provider: ProviderModel, *, budget: Budget, units: SqlUnitOfWorkFactory,
                 prices: Prices, http_client: httpx.AsyncClient | None, dimensions: int | None,
                 dimensions_supported: bool = False):
        if provider.wire not in ("openai", "gemini"):
            raise ValueError("embedding requires an OpenAI-compatible or Gemini provider")
        if dimensions is not None and (type(dimensions) is not int or dimensions < 1):
            raise ValueError("embedding dimensions must be positive")
        if type(dimensions_supported) is not bool:
            raise ValueError("embedding dimension support must be a bool")
        if provider.wire == "gemini":
            if dimensions is not None and dimensions not in (768, 1024, 1536):
                raise ValueError("Gemini embedding output_dimensionality must be 768, 1024 or 1536")
            if dimensions is None:
                dimensions = 1536
        else:
            if dimensions_supported and dimensions not in (None, 1536):
                raise ValueError("dimension-selectable embedding models must use 1536 dimensions")
            if dimensions_supported:
                dimensions = 1536  # Fixed migration-supported requested size.
        self._dimensions_supported = dimensions_supported
        self._provider, self._budget, self._units = provider, budget, units
        self._prices, self._dimensions, self._http_client = prices, dimensions, http_client

    @property
    def model_id(self) -> str:
        """The configured model name this embedder asks for (what its vectors are labelled with), so a host can refuse before paying."""
        return self._provider.model_name

    async def embed(self, texts: Sequence[str]) -> tuple[EmbeddingVector, ...]:
        receipt = _ATTEMPTS.get()
        if receipt is not None:
            receipt.check()
        binding = embedding_run()
        run = None if binding is None else binding.ctx
        if run is None or not isinstance(run.deps, RunDeps):
            raise GovernanceBypass("embedding requires an owned governed run")
        if isinstance(texts, (str, bytes)) or not isinstance(texts, Sequence) or any(
                type(item) is not str or not item.strip() for item in texts):
            raise EmbeddingRefused("Embedding inputs must be nonempty text")
        if not texts:
            return ()
        inputs, result, dimensions = tuple(texts), [], self._dimensions
        # An ingest's waits count for the whole job, on its receipt; a query (no receipt) has its own, shorter allowance
        waits, profile = (receipt, _INGEST_RETRIES) if receipt is not None else (SimpleNamespace(waited_s=0.0), _QUERY_RETRIES)
        
        # EmbeddingService.embed_batch (L129-143), with changes: one durable
        # admission per batch of <=100 inputs that also fits the provider window (P64);
        # no placeholders, logging or hidden retries.
        for batch in request_batches(inputs, self._provider.window):
            vectors = await self._batch(run, binding, receipt, batch, dimensions, waits, profile)
            dimensions = vectors[0].dimensions
            result.extend(vectors)
        return tuple(result)

    async def _batch(self, run, binding, receipt, batch, dimensions, waits, profile):
        """One batch, tried up to `profile.tries` times on a `Transient` answer (I2, design 7.2 step 6): each try reads
        the time left, gets a fresh attempt id and its own admission (`retry` after the first). The wait is outside `_send`, so a
        try backing off holds no request slot, and it is never taken past the run's time left."""
        # Pattern from `GovernedModel._after` (model.py, step 6) and hermes-agent@0a374d16
        # agent/turn_recovery.py:compute_error_backoff: Retry-After wins, else jittered backoff, with changes: our own tries and base.
        purpose, tries = ReservationPurpose.MAIN, 0
        while True:
            if embedding_run() is not binding:
                raise GovernanceBypass("embedding run context is no longer active")
            async with self._units(_scope(run.deps)) as uow:
                remaining = await self._budget.remaining(uow, run.deps.identity.run_id)
            attempt_id = uuid4().hex
            if receipt is not None:
                receipt.check()
                object.__setattr__(receipt, "attempt_ids", receipt.attempt_ids + (attempt_id,))
                if receipt.on_attempt is not None:
                    await receipt.on_attempt(receipt.attempt_ids)
                    receipt.check()
            tries += 1
            try:
                return await asyncio.wait_for(self._send(run, batch, dimensions, binding, attempt_id, purpose),
                                              remaining.time_left_s)
            except (GovernanceBypass, KernelStop, NotFound, StaleGeneration, StateUnavailable):
                raise
            except Transient as typed:
                wait = _retry_wait(typed, tries, waits.waited_s, profile)
                if wait is None:
                    raise EmbeddingRefused("Embedding request failed") from None
            except Exception:
                raise EmbeddingRefused("Embedding request failed") from None
            async with self._units(_scope(run.deps)) as uow:
                left = (await self._budget.remaining(uow, run.deps.identity.run_id)).time_left_s
            if wait >= left:
                raise EmbeddingRefused("Embedding request failed") from None
            object.__setattr__(waits, "waited_s", waits.waited_s + wait)
            await _sleep(wait)
            purpose = ReservationPurpose.RETRY

    async def _send(self, run, inputs, dimensions, binding, attempt_id, purpose=ReservationPurpose.MAIN):
        # The slot covers the admission and the request, so an attempt waiting for one holds no money and is bounded by
        # the caller's `wait_for`; the wait has yielded, so `_send_now` re-checks the authority first, as after an admission.
        async with _request_slot():
            return await self._send_now(run, inputs, dimensions, binding, attempt_id, purpose)

    async def _send_now(self, run, inputs, dimensions, binding, attempt_id, purpose):
        provider, deps = self._provider, run.deps
        if embedding_run() is not binding:
            raise GovernanceBypass("embedding run context is no longer active")
        key = provider.api_key if provider.key_source is None else await provider.key_source()
        if embedding_run() is not binding:
            raise GovernanceBypass("embedding run context is no longer active")
        estimated = sum(estimate_tokens_rough(item) for item in inputs) + FRAMING_TOKENS
        if provider.window is not None and estimated > provider.window:
            raise LimitReached(LimitReason.CONTEXT)
        bound = request_bound(self._prices, 0)(estimated, None)
        left = await self._admit(deps, attempt_id, bound, purpose)
        # Admission yields: authority must still be the one that began this send.
        if embedding_run() is not binding:
            raise GovernanceBypass("embedding run context is no longer active")
        if provider.wire == "gemini":
            return await self._send_gemini(run, inputs, dimensions, deps, attempt_id, bound, estimated, key)
        client = AsyncOpenAI(base_url=provider.base_url, api_key=key.reveal(), max_retries=0,
                             http_client=self._http_client)
        try:
            response = await client.embeddings.create(model=provider.model_name, input=list(inputs),
                **({'dimensions': 1536} if self._dimensions_supported else {}),
                encoding_format="float", extra_headers={ATTEMPT_HEADER: attempt_id},
                timeout=_bounded_timeout(_request_timeout(self._http_client), left))
        except (APIStatusError, APIConnectionError) as error:
            settles, reason = _zero_settlement(error, bool(provider.unbilled_errors_source))
            if settles:
                await asyncio.shield(self._settle(deps, attempt_id, Cost(amount=0, currency=bound.currency), settled_zero=reason))
            typed = classify(error, provider.model_name)
            if isinstance(typed, Transient):
                raise typed from None
            raise EmbeddingRefused("Embedding provider refused the request") from None
        finally:
            if self._http_client is None:
                await client.close()
        tokens = getattr(response.usage, "prompt_tokens", None)
        total = getattr(response.usage, "total_tokens", None)
        if type(tokens) is not int or tokens < 1 or type(total) is not int or total != tokens:
            raise EmbeddingRefused("Embedding usage is missing or invalid")
        actual = usage_cost(self._prices)(ModelResponse(parts=[], usage=RequestUsage(input_tokens=tokens)))
        await asyncio.shield(self._settle(deps, attempt_id, actual,
                                         usage={"input_tokens": tokens, "output_tokens": 0}))
        run.usage.input_tokens += tokens
        run.usage.requests += 1
        vectors = []
        if not answered_model_matches(provider.model_name, response.model) or len(response.data) != len(inputs):
            raise EmbeddingRefused("Embedding response does not match its model or inputs")
        for index, item in enumerate(sorted(response.data, key=lambda value: value.index)):
            values = item.embedding
            if item.index != index or not values or any(type(value) not in (int, float) or not math.isfinite(value)
                                                       for value in values):
                raise EmbeddingRefused("Embedding vector is invalid")
            dimension = dimensions or len(values)
            if len(values) != dimension:
                raise EmbeddingRefused("Embedding dimensions do not match")
            vectors.append(EmbeddingVector(provider.model_name, dimension, tuple(float(value) for value in values)))
            dimensions = dimension
        return tuple(vectors)

    async def _send_gemini(self, run, inputs, dimensions, deps, attempt_id, bound, estimated, key):
        provider = self._provider
        target_dim = dimensions or 1536
        gclient = _gemini_client(key, provider.base_url, self._http_client)
        try:
            response = await gclient.aio.models.embed_content(
                model=provider.model_name,
                contents=list(inputs),
                config=genai_types.EmbedContentConfig(
                    output_dimensionality=target_dim,
                    http_options=genai_types.HttpOptions(headers={ATTEMPT_HEADER: attempt_id}),
                ),
            )
        except (GoogleGenAIAPIError, httpx.HTTPError) as error:
            status = getattr(error, "code", None)
            if status == 429:
                await asyncio.shield(self._settle(deps, attempt_id, Cost(amount=0, currency=bound.currency), settled_zero=RATE_LIMITED))
            elif isinstance(error, httpx.TransportError) or bool(provider.unbilled_errors_source):
                reason = _settled_zero_reason(error)
                await asyncio.shield(self._settle(deps, attempt_id, Cost(amount=0, currency=bound.currency), settled_zero=reason))
            typed = classify(error, provider.model_name)
            if isinstance(typed, Transient):
                raise typed from None
            raise EmbeddingRefused("Embedding provider refused the request") from None
        raw_embeddings = response.embeddings or []
        if len(raw_embeddings) != len(inputs):
            raise EmbeddingRefused("Embedding response does not match its model or inputs")
        reported_tokens = 0
        has_reported = True
        for item in raw_embeddings:
            stat = getattr(item, "statistics", None)
            tc = getattr(stat, "token_count", None)
            if isinstance(tc, (int, float)) and not isinstance(tc, bool) and tc > 0:
                reported_tokens += int(tc)
            else:
                has_reported = False
        tokens = reported_tokens if (has_reported and reported_tokens >= 1) else max(1, estimated - FRAMING_TOKENS)
        actual = usage_cost(self._prices)(ModelResponse(parts=[], usage=RequestUsage(input_tokens=tokens)))
        await asyncio.shield(self._settle(deps, attempt_id, actual, usage={"input_tokens": tokens, "output_tokens": 0}))
        run.usage.input_tokens += tokens
        run.usage.requests += 1
        vectors = []
        for item in raw_embeddings:
            values = item.values
            if not values or any(type(v) not in (int, float) or not math.isfinite(v) for v in values):
                raise EmbeddingRefused("Embedding vector is invalid")
            if len(values) != target_dim:
                raise EmbeddingRefused("Embedding dimensions do not match")
            vectors.append(EmbeddingVector(provider.model_name, target_dim, tuple(float(v) for v in values)))
        return tuple(vectors)

    async def _admit(self, deps, attempt_id, bound, purpose):
        
        # itself reference agent_run_repo.py:create_model_attempt (L524).
        identity = deps.identity
        async with self._units(_scope(deps)) as uow:
            decision = await self._budget.admit(uow, attempt_id, self._budget.scope_keys(identity), bound,
                purpose, fence=RunFence(run_id=identity.run_id, generation=identity.generation),
                segment_id=identity.segment_id, role=self.role, model=self._provider.model_name,
                counts_request=False)   # W5 F3: paid and metered, but not a model request on the run's cap
            left = 0 if isinstance(decision, Refused) else (
                await self._budget.remaining(uow, identity.run_id)).time_left_s
        if isinstance(decision, Refused):
            raise decision.stop()
        return left

    async def _settle(self, deps, attempt_id, actual, *, usage=None, settled_zero=None):
        async with self._units(_scope(deps)) as uow:
            await self._budget.settle(uow, attempt_id, actual, usage=usage, settled_zero=settled_zero)


class AttemptLedger(Protocol):
    """Where an operator step's requests are admitted and recorded: `kernel.budget.operator.OperatorAttempts`. `admit` holds
    the bound and returns the attempt's id, or raises `LimitReached`; `settle` records the cost the usage came to."""

    async def admit(self, bound: Cost, *, model: str) -> str: ...

    async def settle(self, attempt_id: str, actual: Cost | None, *, usage: Mapping[str, int] | None = None,
                     settled_zero: str | None = None) -> None: ...


class OperatorEmbedder:
    """The embedding wire for an operator step that is not a run (`agentogami knowledge load`).

    The same OpenAI-compatible request as `GovernedEmbedder._send` (one vector per input, in order), and the same
    accounting: the request's bound is admitted through `ledger` (an operator budget scope, `kernel.budget.operator`) and
    recorded before it is sent, its attempt id rides on the request, and it settles with the usage the route reports
    (A2-07, (9); design I2). A refused admission sends nothing. An error status settles at 0 only when `unbilled_errors`
    says the provider does not bill one, or it is a 429; a request that never connected settles at 0;
    any other failure, and a route that reports no usage, keeps the hold. A `Transient` answer is tried again as a new attempt, on
    the ingest retry profile, with the same request slots; `_waited_s` spans this operator operation (one embedder is one load).
    Errors carry the HTTP status only, never a provider body, a key or a text. Ported from `GovernedEmbedder._send`.
    """

    def __init__(self, base_url: str, api_key: str, model_name: str, *, ledger: AttemptLedger, prices: Prices,
                 unbilled_errors: bool = False, http_client: httpx.AsyncClient | None = None,
                 wire: str = "openai"):
        self._model_name, self._ledger, self._prices, self._unbilled_errors = model_name, ledger, prices, unbilled_errors
        self._wire = wire
        self._base_url = base_url
        self._api_key = api_key
        self._http_client = http_client
        self._client = (None if wire == "gemini"
                        else AsyncOpenAI(base_url=base_url, api_key=api_key, max_retries=0, http_client=http_client))
        self._waited_s = 0.0

    async def _embed_gemini_operator(self, texts: Sequence[str], dimensions: int | None, bound: Cost, estimated: int) -> list[list[float]]:
        target_dim = dimensions or 1536
        tries = 0
        while True:
            tries += 1
            typed = failure = None
            async with _request_slot():
                try:
                    attempt_id = await self._ledger.admit(bound, model=self._model_name)
                except LimitReached as stop:
                    raise EmbeddingRefused(f"the budget refuses the embedding request ({stop.reason.value})", code="budget") from None
                gclient = _gemini_client(self._api_key, self._base_url, self._http_client)
                try:
                    response = await gclient.aio.models.embed_content(
                        model=self._model_name,
                        contents=list(texts),
                        config=genai_types.EmbedContentConfig(
                            output_dimensionality=target_dim,
                            http_options=genai_types.HttpOptions(headers={ATTEMPT_HEADER: attempt_id}),
                        ),
                    )
                except (GoogleGenAIAPIError, httpx.HTTPError) as error:
                    status = getattr(error, "code", None)
                    if status == 429:
                        await asyncio.shield(self._ledger.settle(attempt_id, Cost(amount=0, currency=bound.currency), settled_zero=RATE_LIMITED))
                    elif isinstance(error, httpx.TransportError) or self._unbilled_errors:
                        await asyncio.shield(self._ledger.settle(attempt_id, Cost(amount=0, currency=bound.currency), settled_zero=_settled_zero_reason(error)))
                    failure = (f"the embedding route refused the request (HTTP {status})" if isinstance(status, int)
                               else "the embedding route could not be reached")
                    typed = classify(error, self._model_name)
            if failure is None:
                break
            wait = None if not isinstance(typed, Transient) else _retry_wait(typed, tries, self._waited_s, _INGEST_RETRIES)
            if wait is None:
                raise EmbeddingRefused(failure, code="route") from None
            self._waited_s += wait
            await _sleep(wait)
        raw_embeddings = response.embeddings or []
        if len(raw_embeddings) != len(texts):
            raise EmbeddingRefused("the embedding route answered a different number of vectors than texts")
        tokens = max(1, estimated - FRAMING_TOKENS)
        actual = usage_cost(self._prices)(ModelResponse(parts=[], usage=RequestUsage(input_tokens=tokens)))
        await asyncio.shield(self._ledger.settle(attempt_id, actual, usage={"input_tokens": tokens, "output_tokens": 0}))
        return [list(item.values or ()) for item in raw_embeddings]

    async def embed(self, texts: Sequence[str], dimensions: int | None = None) -> list[list[float]]:
        estimated = sum(estimate_tokens_rough(item) for item in texts) + FRAMING_TOKENS
        bound = request_bound(self._prices, 0)(estimated, None)
        if self._wire == "gemini":
            return await self._embed_gemini_operator(texts, dimensions, bound, estimated)
        assert self._client is not None
        tries = 0
        while True:
            tries += 1
            typed = failure = None
            async with _request_slot():
                try:
                    attempt_id = await self._ledger.admit(bound, model=self._model_name)
                except LimitReached as stop:
                    raise EmbeddingRefused(f"the budget refuses the embedding request ({stop.reason.value})", code="budget") from None
                try:
                    response = await self._client.embeddings.create(
                        model=self._model_name, input=list(texts), encoding_format="float",
                        **({} if dimensions is None else {"dimensions": dimensions}), timeout=REQUEST_TIMEOUT_S,
                        extra_headers={ATTEMPT_HEADER: attempt_id})
                except (APIStatusError, APIConnectionError) as error:
                    settles, reason = _zero_settlement(error, self._unbilled_errors)
                    if settles:
                        await asyncio.shield(self._ledger.settle(attempt_id, Cost(amount=0, currency=bound.currency), settled_zero=reason))
                    # only the status: the body of a refusal can quote a (masked) key
                    failure = (f"the embedding route refused the request (HTTP {error.status_code})" if isinstance(error, APIStatusError)
                               else "the embedding route could not be reached")
                    typed = classify(error, self._model_name)
                except APIError:
                    raise EmbeddingRefused("the embedding route could not be reached", code="route") from None
            if failure is None:
                break
            wait = None if not isinstance(typed, Transient) else _retry_wait(typed, tries, self._waited_s, _INGEST_RETRIES)
            if wait is None:
                raise EmbeddingRefused(failure, code="route") from None
            self._waited_s += wait
            await _sleep(wait)
        tokens, total = getattr(response.usage, "prompt_tokens", None), getattr(response.usage, "total_tokens", None)
        if type(tokens) is int and tokens >= 1 and total == tokens:   # else the cost is unknown, never zero: the hold stays
            actual = usage_cost(self._prices)(ModelResponse(parts=[], usage=RequestUsage(input_tokens=tokens)))
            await asyncio.shield(self._ledger.settle(attempt_id, actual, usage={"input_tokens": tokens, "output_tokens": 0}))
        data = sorted(response.data, key=lambda item: item.index)
        if len(data) != len(texts) or [item.index for item in data] != list(range(len(texts))):
            raise EmbeddingRefused("the embedding route answered a different number of vectors than texts")
        return [list(item.embedding) for item in data]

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()


def build_embedder(provider: ProviderModel, *, budget: Budget, units: SqlUnitOfWorkFactory,
                   prices: Prices, http_client: httpx.AsyncClient | None = None,
                   dimensions: int | None = None, dimensions_supported: bool = False) -> GovernedEmbedder:
    """Select 1536 only on declared capable routes; dimensions otherwise only validates. phase 2 (spec section 9 Q3):
    Bedrock Mantle and Microsoft Foundry serve no embeddings, so a direct route's row is refused here, never sent to."""
    from agentogami.kernel.gateway import provider_routes
    if provider_routes.direct_route(provider.base_url) is not None:
        raise provider_routes.RouteRefused("a direct model route serves no embeddings", "host")
    return GovernedEmbedder(provider, budget=budget, units=units, prices=prices,
                            http_client=http_client, dimensions=dimensions, dimensions_supported=dimensions_supported)
