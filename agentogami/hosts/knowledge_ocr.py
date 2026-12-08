"""OCR of a knowledge PDF's weak pages, in the background (~/agentogami-temp/ocr-eval/REPORT.md sections 5 and 7).

The ingest stays as it is: the upload's conversion, `_document`, `_publish`, R2's pages, R3's anatomy and R4's chunks, from the
PDF's text layer, so an agent can use the document at once. In the same transaction `_publish` records the document's OCR job
(`KnowledgeStore.set_ocr_job`) when the gate (`capabilities/knowledge/ocr_gate.py`) chose pages: a scan, or a page whose Persian text
is mostly not words. This module is the worker that then improves those pages, one document at a time:

1. claim the oldest due job of this deployment (`claim_ocr_job`, SKIP LOCKED, under a lease renewed after every page);
2. read the original file's bytes (the artifact store) and its pages again (`knowledge_pages`, as R2 did); the text must still hash
   to the job's content hash, else the job is skipped;
3. send each gated page, worst first, to the OCR service (deploy/ocr: Tesseract 5.3.4 in its own container, which draws the page
   itself), in the language its layer suggests, and keep its text only when it is better (`ocr_gate.keep_ocr`); a page not kept is
   read once more with `fas+eng` (FALLBACK_LANGUAGE: a broken layer can hide a page's English);
4. rebuild the page list, the anatomy and the structure chunks (R3, R4) and their keyword terms (R1) off the loop, re-embed them
   through the governed operator path (`kernel/gateway/embeddings.py:OperatorEmbedder` under `OperatorAttempts`, as
   `hosts/knowledge_load.py` does) with the model the source's index is pinned to, and
5. replace the source's chunks in ONE transaction (`KnowledgeStore.replace_after_ocr`: the index lock, the source still there in the
   same workspace with the same content hash, `replace_source` with must_exist), recording in the anatomy (`ocr`) which pages were
   read by OCR and their quality before and after.

A page the service refuses (it cannot draw or read it, or runs out of its time) keeps that page's text layer and the document goes on.
A failure of the job (the service unreachable or busy, an embedding refused) keeps the text layer: the job waits and is tried again,
at most MAX_ATTEMPTS times, then ends `failed` with a fixed reason word; no embedding route for the index is final at once, found
before any page is read. A host stop gives the claim back at once, its try refunded. The re-embedding is the platform's cost, never
charged to the tenant (hosts/billing.UNCHARGED_STEPS). A source replaced or removed meanwhile is
skipped (its lease renewal or the final write sees it). Nothing of a document is logged. A live agent copies its knowledge at its
Start, so it gets the OCR'd text at its next Start.

Off unless configured (Hermes's precaution, read_extract.py:_hosted_ocr_config: OCR only when its route is set): the host starts the
worker only when AGENTOGAMI_OCR_URL names the service (`ocr_url`); without it the jobs stay pending with the reason `ocr-off`.
"""
from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import math
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx

from agentogami.capabilities.knowledge.anatomy import MAX_ANATOMY_BYTES
from agentogami.capabilities.knowledge.ingest import chunk_document, structured_document
from agentogami.capabilities.knowledge.lexical import lexical_literals
from agentogami.capabilities.knowledge.ocr_gate import (FALLBACK_LANGUAGE, LANGUAGES, clean_ocr_text, fa_quality, keep_ocr,
    scanned)
from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore
from agentogami.capabilities.knowledge.text_normal import KNOWLEDGE_TEXT_FORM, STRUCTURED_TEXT_FORM, chunk_id
from agentogami.contracts import BlobRef, TenantScope
from agentogami.kernel.dispatch.attachment_conversion import knowledge_pages
from agentogami.kernel.gateway.embeddings import EmbeddingVector, request_batches

logger = logging.getLogger(__name__)

OCR_URL_VAR = "AGENTOGAMI_OCR_URL"
OCR_POLL_S = 30.0          # NET-NEW: how often an idle worker looks for a job (a job waits at most this long after its ingest)
OCR_LEASE_S = 600.0        # NET-NEW: a claimed job's lease, renewed after every page (a page takes at most PAGE_TIMEOUT_S)
PAGE_TIMEOUT_S = 120.0     # NET-NEW: the service's own per-page limit (deploy/ocr/server.py), plus OCR_HTTP_MARGIN_S on the wire
OCR_HTTP_MARGIN_S = 30.0   # NET-NEW
MAX_ATTEMPTS = 3           # NET-NEW: tries of one job before it ends failed (the text layer stays)
RETRY_AFTER_S = 300.0      # NET-NEW: the wait before the next try, times the attempts made (5, then 10 minutes)
MAX_ANSWER_BYTES = 2 * 1024 * 1024   # NET-NEW: the largest answer read for one page (a dense A3 page is about 20 kB of text)
STEP = "knowledge-ocr"     # the operator step's name in its attempts' run id (kernel/budget/operator.py)
OCR_SUBJECT_ID = "ocr"     # NET-NEW: the operator principal's subject for this step's day scope


def ocr_url(environ: Mapping[str, str]) -> str | None:
    """The OCR service's base address from AGENTOGAMI_OCR_URL, or None (OCR off). Only a plain http(s) address with a host and no
    user, query or fragment; anything else is refused (a ValueError), never guessed."""
    value = (environ.get(OCR_URL_VAR) or "").strip()
    if not value:
        return None
    parts = urlsplit(value)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password or parts.query
            or parts.fragment):
        raise ValueError(f"{OCR_URL_VAR} must be an http(s) address such as http://ocr:8090")
    return value.rstrip("/")


class OcrUnavailable(Exception):
    """The service did not read the page (down, a timeout, a server error): the job is tried again later. A fixed word only."""


class OcrPageRefused(Exception):
    """The service refused THIS page (it cannot be drawn or read, took too long, or the request is too large): the page keeps its
    text layer and the document goes on."""


class OcrClient:
    """The app's side of the OCR service: one page per request, the PDF's bytes as the body. No proxy from the environment: the
    service is on the deployment's internal network."""

    def __init__(self, url: str, *, transport: httpx.AsyncBaseTransport | None = None, page_timeout_s: float = PAGE_TIMEOUT_S):
        self._client = httpx.AsyncClient(base_url=url, transport=transport, trust_env=False,
                                         timeout=httpx.Timeout(page_timeout_s + OCR_HTTP_MARGIN_S, connect=10.0))

    async def read_page(self, pdf: bytes, page: int, lang: str) -> str:
        try:
            response = await self._client.post("/ocr", params={"page": str(page), "lang": lang}, content=pdf,
                                               headers={"Content-Type": "application/pdf"})
        except httpx.HTTPError:
            raise OcrUnavailable("ocr-unreachable") from None
        if response.status_code in (400, 413, 422, 500, 504):
            # review I2: a page the service cannot draw (422), read (500) or finish in time (504) is THAT page's refusal: it keeps
            # its text layer and the document goes on. Only an unreachable or busy service (503) retries the job.
            raise OcrPageRefused(f"ocr-refused-{response.status_code}")
        if response.status_code != 200:
            raise OcrUnavailable(f"ocr-http-{response.status_code}")
        if len(response.content) > MAX_ANSWER_BYTES:
            raise OcrPageRefused("ocr-answer-too-large")
        try:
            text = response.json().get("text")
        except (ValueError, AttributeError):
            text = None
        if not isinstance(text, str) or "\0" in text:
            raise OcrUnavailable("ocr-bad-answer")
        return text

    async def close(self) -> None:
        await self._client.aclose()


class Embedder(Protocol):
    model_id: str

    async def embed(self, texts: list[str]) -> list[list[float]]: ...

    async def close(self) -> None: ...


# (tenant id, the index's model id, its dimensions) -> an embedder of that model, admitted and recorded as an operator step
EmbedderFactory = Callable[[str, str, int], Awaitable[Embedder]]


class EmbeddingUnavailable(Exception):
    """No governed route embeds with the index's model here (a fixed word): the job fails, the text layer stays."""


def deploy_embedders(*, units: Any, client: Any, secrets: Any, client_id: str, http_client: Any = None) -> EmbedderFactory:
    """The production factory: the deploy file's OpenAI-compatible route for the index's model (the spec's `embedding` role first,
    then any provider model of that name), its key resolved through the host's secrets, each request admitted through
    `OperatorAttempts` (the deployment's day, the operator's day and the step's own cap, the agent's `budget.per_run`), as
    `agentogami knowledge load` does (A2-07, (9); design I2).

    # DECISION-NEEDED: is the tenant charged for this re-embedding? The owner's billing rule charges AI reading from the tenant's
    # credits with an estimate first, and OCR itself is free CPU. Recommended: no charge (the client paid the first embedding of the
    # same document, and the re-embedding repairs its text layer); it is metered on the operator ledger only — see
    # docs/refactor/decisions.md .
    """
    from agentogami.contracts import Cost, Principal, PrincipalKind
    from agentogami.kernel.budget.operator import OperatorAttempts
    from agentogami.kernel.compose import period_allowances
    from agentogami.kernel.gateway.embeddings import OperatorEmbedder
    from agentogami.kernel.gateway.pricing import Prices

    spec, deploy = client.spec, client.deploy

    def route(model_id):
        role = spec.models.get("embedding")
        wanted = []
        if role is not None:
            provider, _, name = role.model.partition(":")
            if name == model_id:
                wanted.append(provider)
        wanted += [provider for provider, found in sorted(deploy.providers.items()) if model_id in found.models]
        for provider_name in wanted:
            provider = deploy.providers.get(provider_name)
            known = None if provider is None else provider.models.get(model_id)
            if known is not None and provider.wire == "openai":
                return provider, known
        return None

    async def make(tenant_id, model_id, dimensions):
        found = route(model_id)
        if found is None:
            raise EmbeddingUnavailable("no-embedding-route")
        provider, known = found
        per_run = spec.budget.per_run_micro
        if per_run is None:
            raise EmbeddingUnavailable("no-budget-cap")
        operator = Principal(client_id=client_id, tenant_id=tenant_id, subject_id=OCR_SUBJECT_ID, kind=PrincipalKind.SERVICE,
                             scopes=frozenset())
        ledger = OperatorAttempts(units, operator, allowances=period_allowances(spec, deploy),
                                  limit=Cost(amount=per_run, currency=spec.budget.currency), step=STEP)
        key = (await secrets.resolve(provider.api_key)).reveal()
        wire = OperatorEmbedder(provider.base_url, key, model_id, ledger=ledger, prices=Prices(**known.prices.model_dump()),
                                unbilled_errors=provider.unbilled_errors_source is not None, http_client=http_client)
        return _Routed(wire, model_id, dimensions if known.embedding_dimensions_supported else None, known.window)
    return make


class _Routed:
    """An `OperatorEmbedder` asked for the index's size (only on a route that selects one), named by its model; `window` is
    the deploy file's for that model, so the re-embedding's requests fit it."""

    def __init__(self, wire, model_id, asked, window=None):
        self._wire, self.model_id, self._asked, self.window = wire, model_id, asked, window

    async def embed(self, texts):
        return await self._wire.embed(texts, self._asked)

    async def close(self):
        await self._wire.close()


def _rebuild(title, found, new_pages, record):
    """One thread step: the document's chunks (R4's by section, else `chunk_document`'s), their keyword terms (R1), the
    form of their ids and the anatomy with the OCR record. `found` is R2's reading of the original; only `new_pages` differ."""
    rebuilt = dataclasses.replace(found, pages=tuple(new_pages))
    note = rebuilt.lead.strip()
    made = structured_document(title, rebuilt.pages, kind="pdf", bookmarks=rebuilt.bookmarks, nul_share=found.nul_share,
                               coverage_note=note)
    if made is not None:
        texts = [chunk.text for chunk in made.chunks]
        places = [(c.section_id, c.start_char, c.end_char, c.page_from, c.page_to) for c in made.chunks]
        anatomy = {**made.anatomy, "ocr": record}
        if len(json_bytes(anatomy)) > MAX_ANATOMY_BYTES:
            anatomy = {**made.anatomy, "ocr": {key: value for key, value in record.items() if key != "per_page"}}
        return texts, lexical_literals(texts), places, STRUCTURED_TEXT_FORM, anatomy
    texts = chunk_document(title, rebuilt.text)
    return texts, lexical_literals(texts), [None] * len(texts), KNOWLEDGE_TEXT_FORM, None


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


class KnowledgeOcr:
    """The OCR worker of one deployment (`client_id`): `run(stop)` until the host stops, one job at a time (module docstring)."""

    def __init__(self, *, store: KnowledgeStore, artifacts: Any, client_id: str, ocr: OcrClient, embedders: EmbedderFactory,
                 poll_s: float = OCR_POLL_S, lease_s: float = OCR_LEASE_S, max_attempts: int = MAX_ATTEMPTS,
                 retry_after_s: float = RETRY_AFTER_S):
        self.store, self.artifacts, self.client_id, self.ocr, self.embedders = store, artifacts, client_id, ocr, embedders
        self.poll_s, self.lease_s, self.max_attempts, self.retry_after_s = poll_s, lease_s, max_attempts, retry_after_s

    async def run(self, stop: asyncio.Event) -> None:
        # Pattern from hermes-agent@0a374d167 hermes_cli/kanban_db_dispatch.py:run_daemon (each tick in its own `try`, "Don't let
        # any single tick kill the daemon", then a wait on the stop event), as hosts/worker.py's claim loop.
        while not stop.is_set():
            worked = False
            try:
                worked = await self.run_once(stop) is not None
            except Exception as error:  # noqa: BLE001 - one bad pass never stops the worker
                logger.warning("knowledge OCR: a pass failed: %s", type(error).__name__)
            if not worked:
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=self.poll_s)

    async def close(self) -> None:
        await self.ocr.close()

    async def run_once(self, stop: asyncio.Event | None = None) -> dict | None:
        """Claim and work one due job; returns {"source_id", "state", "reason"} or None when there was none."""
        job = await self.store.claim_ocr_job(client_id=self.client_id, lease_s=self.lease_s)
        if job is None:
            return None
        scope = TenantScope(client_id=job["client_id"], tenant_id=job["tenant_id"])
        claim = dict(scope=scope, content_sha256=job["content_sha256"], attempts=job["attempts"])
        where = (job["index_name"], job["source_id"])

        async def end(state, reason, result=None, retry=False, wait_s=None):
            """`retry`: the text layer stays and the job waits for another try, or ends failed after MAX_ATTEMPTS."""
            if retry and job["attempts"] < self.max_attempts:
                state = "pending"
                wait_s = self.retry_after_s * job["attempts"] if wait_s is None else wait_s
            elif retry:
                state = "failed"
            await self.store.finish_ocr_job(*where, **claim, state=state, reason=reason, result=result,
                                            retry_after_s=wait_s if state == "pending" else None)
            logger.info("knowledge OCR: source %s %s%s", job["source_id"][:12], state, f" ({reason})" if reason else "")
            return {"source_id": job["source_id"], "state": state, "reason": reason}

        try:
            return await self._work(job, scope, claim, where, end, stop)
        except asyncio.CancelledError:
            # review M1: a host stop cancels this task. The claim is given back at once (shielded), pending, its attempt refunded,
            # so the job neither waits out its lease nor loses a try to a deploy.
            with suppress(Exception):
                await asyncio.shield(self.store.finish_ocr_job(*where, **claim, state="pending", reason="host-stopped",
                                                               retry_after_s=0.0, refund_attempt=True))
            raise
        except Exception as error:   # the text layer stays; the job is tried again, then fails
            return await end("failed", f"error-{type(error).__name__}", retry=True)

    async def _work(self, job, scope, claim, where, end, stop):
        if job["attempts"] > self.max_attempts:   # a job whose worker died with it more than MAX_ATTEMPTS times
            return await end("failed", "too-many-attempts")
        document, title = job["document"], job["document"].get("name")
        blob = document.get("blob")
        if not isinstance(blob, dict) or not isinstance(title, str):
            return await end("failed", "original-unknown")
        try:
            raw = await self.artifacts.open(BlobRef(name=blob["name"], sha256=blob["sha256"], size=blob["size"]))
        except Exception:  # noqa: BLE001 - a missing or changed blob: nothing to read
            return await end("failed", "original-unavailable")
        found = await knowledge_pages(raw, "original.pdf", background=True)   # its own slot: an ingest never waits on it
        if found is None or found.format != "pdf":
            return await end("failed", "original-not-pdf")
        total = sum(map(len, found.pages)) or 1
        found = dataclasses.replace(found, pages=tuple(page.replace("\0", " ") for page in found.pages),
                                    nul_share=sum(page.count("\0") for page in found.pages) / total)
        # The text this source was hashed over at ingest (`_publish`: title, a line break, the converted text with U+0000 as space).
        digest = hashlib.sha256((title + "\n" + found.text).encode("utf-8")).hexdigest()
        if digest != job["content_sha256"]:
            return await end("skipped", "text-layer-changed")
        gated = [item for item in job["pages"] if isinstance(item, dict) and type(item.get("page")) is int
                 and 1 <= item["page"] <= len(found.pages) and item.get("lang") in LANGUAGES]
        # review I2: the route and the cap are known BEFORE any page is read, so a job that could never be written costs no OCR.
        index = await self.store.index(job["index_name"], scope=scope)
        model_id, dimensions = index["model_id"], index["dimensions"]
        try:
            embedder = await self.embedders(job["tenant_id"], model_id, dimensions)
        except EmbeddingUnavailable as missing:
            return await end("failed", str(missing))          # final: another try would meet the same deploy file
        try:
            if getattr(embedder, "model_id", None) != model_id:    # Only the index's own model
                return await end("failed", "embedding-model-differs")
            return await self._read_and_write(job, scope, claim, where, end, stop, raw, found, title, gated, embedder, model_id,
                                              dimensions)
        finally:
            await embedder.close()

    async def _read_and_write(self, job, scope, claim, where, end, stop, raw, found, title, gated, embedder, model_id, dimensions):
        new_pages, per_page = list(found.pages), []
        for item in gated:
            if stop is not None and stop.is_set():
                await self.store.finish_ocr_job(*where, **claim, state="pending", reason="host-stopped", retry_after_s=0.0,
                                                refund_attempt=True)
                return {"source_id": job["source_id"], "state": "pending", "reason": "host-stopped"}
            if not await self.store.renew_ocr_lease(*where, **claim, lease_s=self.lease_s):
                return {"source_id": job["source_id"], "state": "skipped", "reason": "source-changed"}
            number, lang = item["page"], item["lang"]
            layer = found.pages[number - 1]
            before = round(0.0 if scanned(layer) else fa_quality(layer)[0], 3)
            second = False
            try:
                text = clean_ocr_text(await self.ocr.read_page(raw, number, lang))
                kept = keep_ocr(layer, text)
                if not kept and lang != FALLBACK_LANGUAGE:
                    # DECISION-NEEDED: the language comes from the text layer (owner's rule), but a BROKEN layer can hide a
                    # page's English: Paper_39 p30 (English references) has 0 Latin letters in its layer, so `fas` reads it
                    # (0.497, not kept) where `fas+eng` gives 0.90. A page whose first reading is not kept is read once more with
                    # `fas+eng`, the report's own first pass; the common case stays one pass. Recommended: keep — see
                    # docs/refactor/decisions.md .
                    again = clean_ocr_text(await self.ocr.read_page(raw, number, FALLBACK_LANGUAGE))
                    if keep_ocr(layer, again):
                        text, lang, kept, second = again, FALLBACK_LANGUAGE, True, True
            except OcrPageRefused as refused:
                per_page.append({"page": number, "lang": lang, "before": before, "after": None, "kept": False,
                                 "refused": str(refused)})
                continue
            except OcrUnavailable as down:
                return await end("pending", str(down), result={"per_page": per_page}, retry=True)
            per_page.append({"page": number, "lang": lang, "before": before, "after": round(fa_quality(text)[0], 3), "kept": kept,
                             **({"second": True} if second else {})})
            if kept:
                new_pages[number - 1] = text
        kept_pages = sorted(entry["page"] for entry in per_page if entry["kept"])
        record = {"pages": kept_pages, "checked": len(per_page), "engine": "tesseract-5.3.4 tessdata_best",
                  "per_page": sorted(per_page, key=lambda entry: entry["page"])}
        if per_page and all("refused" in entry for entry in per_page):
            # review N1: the service read nothing, so "nothing better was found" would be false, and `done` would end OCR for this
            # document for good (the same file uploaded again is unchanged). It is tried again, then fails with its reason.
            return await end("failed", "ocr-all-pages-refused", result=record, retry=True)
        if not kept_pages:
            return await end("done", None, result=record)
        texts, lexicals, places, form, anatomy = await asyncio.to_thread(_rebuild, title, found, new_pages, record)
        # Review (lease): one embedding request can outlast the lease (a 120 s timeout and 's retries), and a job whose lease ran out
        # is claimed again, so embedded and paid twice. The lease is renewed all through, and a claim that is lost stops the next batch.
        lost = asyncio.Event()

        async def keep_lease():
            while True:
                await asyncio.sleep(self.lease_s / 3)
                try:
                    if not await self.store.renew_ocr_lease(*where, **claim, lease_s=self.lease_s):
                        lost.set()
                        return
                except Exception as error:  # noqa: BLE001 - the next renewal tries again; the final write checks the claim
                    logger.warning("knowledge OCR: a lease renewal failed: %s", type(error).__name__)
        keeper = asyncio.create_task(keep_lease())
        vectors = []
        try:
            # Window-sized requests (P64, as an ingest and `agentogami knowledge load` send them), not a fixed 100 texts
            for batch in (request_batches(tuple(texts), getattr(embedder, "window", None)) if texts else ()):
                if lost.is_set():
                    break
                vectors.extend(await embedder.embed(list(batch)))
        finally:
            keeper.cancel()
            with suppress(asyncio.CancelledError):
                await keeper
        if lost.is_set():
            return {"source_id": job["source_id"], "state": "skipped", "reason": "source-changed"}
        if (len(vectors) != len(texts) or any(len(vector) != dimensions for vector in vectors)
                or any(not math.isfinite(value) for vector in vectors for value in vector)):
            return await end("failed", "embedding-answer-malformed", retry=True)
        source_id, digest = job["source_id"], job["content_sha256"]
        chunks = [KnowledgeChunk(chunk_id(source_id, digest, n, form), text,
                                 EmbeddingVector(model_id, dimensions, tuple(float(v) for v in vector)), literal, *(place or ()))
                  for n, (text, vector, literal, place) in enumerate(zip(texts, vectors, lexicals, places), 1)]
        outcome = await self.store.replace_after_ocr(*where, scope=scope, workspace_id=job["workspace_id"],
            content_sha256=digest, attempts=job["attempts"], title=title, chunks=chunks, anatomy=anatomy,
            result={**record, "chunks": len(chunks)})
        if outcome != "done":
            return await end("skipped", "source-changed")
        logger.info("knowledge OCR: source %s done: %d of %d checked page(s) kept, %d chunk(s)", source_id[:12],
                    len(kept_pages), len(per_page), len(chunks))
        return {"source_id": source_id, "state": "done", "reason": None}


def ocr_worker_for(kernel: Any, url: str, *, transport: httpx.AsyncBaseTransport | None = None) -> KnowledgeOcr:
    """The production worker of a built kernel (`hosts/__main__.py:serve` starts it when AGENTOGAMI_OCR_URL is set)."""
    host = kernel.host
    return KnowledgeOcr(store=KnowledgeStore(host.engine), artifacts=host.artifacts, client_id=host.settings.client_id,
                        ocr=OcrClient(url, transport=transport),
                        embedders=deploy_embedders(units=host.units, client=kernel.client, secrets=host.secrets,
                                                   client_id=host.settings.client_id))


async def note_ocr_off(store: KnowledgeStore, client_id: str) -> None:
    """Review I3: a host without the OCR address marks what still waits `ocr-off`, so no card promises an improvement that nothing
    here will make (a job recorded while the address was set has no such reason). A claim clears it once OCR is on again."""
    await store.mark_ocr_off(client_id=client_id)
