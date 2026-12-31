"""05.38: the production host's knowledge binding (04.84 store, 04.85 ingest), activated by the spec's own choice.

Explicit trusted-host wiring, never automatic: `open_kernel` builds each part only for a spec that selected
its capability: `knowledge` (ingest) or `retrieval` (search over the local pgvector store). The same retriever the
test world wraps, `PgvectorRetriever` over `KnowledgeStore`, serves the search, inside 's workspace and source-list
scope (`WorkspaceRetriever`, hosts/knowledge_scope). The embedding
goes through the spec's governed `embedding` role; nothing here names a provider.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from urllib.parse import urlsplit

from agentogami.capabilities.knowledge.ingest import PageDiscovery
from agentogami.contracts import SpecRejected
from agentogami.capabilities.knowledge.store import KEYWORD_LEGACY, KnowledgeStore, check_keyword
from agentogami.hosts.knowledge import KnowledgeIngestion
from agentogami.hosts.knowledge_scope import WorkspaceRetriever

# An estimate shown before the client ticks pages (the picker's cost line), never billed usage: about one
# 400-token chunk window per ~1000 tokens of page text. Named so a later measured value changes one place.
PAGE_TOKEN_ESTIMATE = 1000
# The one native size of an embedding model that has no dimension selection, by its deploy-file name, so the first selection
# of a new index can create it before any vector exists (the job row names the index). bge-m3 answers 1,024 (BAAI's model card;
# OpenRouter's listing, https://openrouter.ai/api/v1/embeddings/models, 2026-11-08; measured: q14-run.log, (3979, 1024)). A model
# neither here nor dimension-selectable keeps its index an operator step, as before.
# DECISION-NEEDED: carry this size in the deploy file's model row (an optional `embedding_dimensions` beside
# `embedding_dimensions_supported`) at the next contracts bump: DeployModelSpec is on the contract surface (spec 01 4.2), and a bump
# for one field brings a drain step.
FIXED_EMBEDDING_DIMENSIONS = {"baai/bge-m3": 1024}


RERANKER_URL_VAR = "AGENTOGAMI_RERANKER_URL"
RERANKER_MODEL = "baai/bge-reranker-v2-m3"


def reranker_at(environ):
    """The reranker this server's searches ask (`AGENTOGAMI_RERANKER_URL`, the address of an OpenAI-style server with a `/rerank`
    route that serves `RERANKER_MODEL`), or None (off). Only a plain http(s) address with a host and no user, query or fragment;
    anything else is refused (a ValueError), as for the OCR service. The operator's own server: no key and no price."""
    from agentogami.contracts import Secret
    from agentogami.hosts.model_portal import NO_KEY
    from agentogami.kernel.gateway.build import ProviderModel
    value = (environ.get(RERANKER_URL_VAR) or "").strip()
    if not value:
        return None
    parts = urlsplit(value)
    if (not value.isprintable() or parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password
            or parts.query or parts.fragment):
        raise ValueError(f"{RERANKER_URL_VAR} must be an http(s) address such as http://reranker:7997/v1")
    return ProviderModel(wire="openai", base_url=value.rstrip("/"), model_name=RERANKER_MODEL, api_key=Secret(NO_KEY),
                         max_output_tokens=1, server="vllm", unbilled_errors_source="the operator's own server")


def ocr_configured(environ):
    """Whether AGENTOGAMI_OCR_URL names a usable OCR service (hosts/knowledge_ocr.ocr_url; a malformed one counts as none, and
    `serve` says so in its log)."""
    from agentogami.hosts.knowledge_ocr import ocr_url
    try:
        return ocr_url(environ) is not None
    except ValueError:
        return False


def new_index_size(name, model):
    """(model id, dimensions) the first selection of an unknown index creates it with, or None (an operator step). a route
    that declares dimension selection is asked for 1536; a fixed-size model named above gets its own size."""
    if model.embedding_dimensions_supported:
        return (name, 1536)
    size = FIXED_EMBEDDING_DIMENSIONS.get(name)
    return None if size is None else (name, size)


def tenant_new_index(defaults_of, deploy):
    """async (tenant id) -> (model id, dimensions) a NEW knowledge index of that tenant is made with: the deploy row of the
    tenant's saved embedding default (Models & Providers), or None (the spec's own embedding model, as before). `defaults_of`
    is `AgentModelChoices.saved_embedding`. A default this deployment does not serve or cannot size gives None; the settings
    route refuses to save such a default, so that is only an old row."""
    from agentogami.kernel.compose.composer import served_model

    async def new_index_for(tenant):
        name = await defaults_of(tenant)
        found = None if not name else served_model(deploy, name)
        if found is None:
            return None
        provider, model = found
        return new_index_size(model, deploy.providers[provider].models[model])
    return new_index_for


class PackagedDocuments:
    """The text of a document a delivered agent carries whole, from the package it was started with (`knowledge/<index>` of its
    project). Two versions of an agent share one store while one takes over from the other, and a failed start can leave the store with
    the other version's text; each keeps carrying the text it was approved with. Read once, and only when the store holds another."""

    def __init__(self, root: Path):
        self._root, self._held = root, {}

    async def __call__(self, index, source_id, sha):
        key = (index, source_id, sha)
        if key not in self._held:
            self._held[key] = await asyncio.to_thread(self._read, *key)
        return self._held[key]

    def _read(self, index, source_id, sha):
        from agentogami.capabilities.knowledge.structured_read import exported_document
        from agentogami.hosts.knowledge_load import KnowledgeLoadError, read_export
        try:
            [exported] = read_export(self._root, index)
        except KnowledgeLoadError:
            return None
        return next((exported_document(source, source["pieces"]) for source in exported["sources"]
                     if (source["source_id"], source["content_sha256"]) == (source_id, sha)), None)


class LocalRetrieval:
    """The private retrieval port `RetrievalDescriptor.build` takes from a trusted host: this deployment's pgvector store.

    Compose binds the port to each assembled spec's own audience (`for_audience`), and the retriever it gives reads
    only the calling run's workspace and the spec's source list (hosts/knowledge_scope). Unbound, it is customer-facing:
    an agent without a list then reads nothing.

    R1: `keyword` picks the keyword channel of every retriever it gives ('legacy' unless the host binds 'bm25').
    `package`: a delivered agent's own project folder, whose text of a document it carries whole answers while the store holds another
    (`PackagedDocuments`). `approved`: on the platform, which contents of such a document its owner approved."""
    __slots__ = ("_engine", "_audience", "_keyword", "_package", "_approved")

    def __init__(self, engine, *, audience="customer", keyword=KEYWORD_LEGACY, package=None, approved=None):
        if audience not in ("customer", "internal"):
            raise ValueError("knowledge audience must be customer or internal")
        self._engine, self._audience, self._keyword = engine, audience, check_keyword(keyword)
        self._package = PackagedDocuments(package) if isinstance(package, Path) else package
        self._approved = approved

    def for_audience(self, audience):
        return type(self)(self._engine, audience=audience, keyword=self._keyword, package=self._package,
                          approved=self._approved)

    def for_index(self, index, *, embedder):
        return WorkspaceRetriever(self._engine, index=index, embedder=embedder, audience=self._audience,
                                  keyword=self._keyword)

    async def library(self, identity, *, index, sources):
        """The library card of the agent compose bound this port to (its audience) for the run `identity`: the documents of
        `index` it may read (`sources`, the spec's list, as the descriptor's `with_sources` applies it), rendered by
        `retrieval.library.render_library`; None when it can read none. Compose joins it to the built agent's layer-7 text."""
        from agentogami.capabilities.retrieval.library import render_library
        retriever = WorkspaceRetriever(self._engine, index=index, embedder=None, audience=self._audience,
                                       listed=sources, keyword=self._keyword)
        return render_library(await retriever.library_catalog(identity))

    async def pinned(self, identity, *, index, sources, pins):
        """The pinned block of the agent compose bound this port to, for the run `identity`: the sources of `pins` ((source id,
        content_sha256), ...) it may read (its workspace and list, as `library`), read whole while unchanged and rendered by
        `retrieval.pinned.render_pinned`; None when none is readable. Compose gives it to the request tail (`context/tail.py`)."""
        from agentogami.capabilities.retrieval.pinned import render_pinned
        retriever = WorkspaceRetriever(self._engine, index=index, embedder=None, audience=self._audience,
                                       listed=sources, keyword=self._keyword)
        return render_pinned(await retriever.pinned_documents(identity, pins, self._package, self._approved))


class WaterCrawlPages:
    """The page-rendering service a knowledge reading uses for a chosen page that has no text without JavaScript: the WaterCrawl
    scrape web_fetch already falls back to (capabilities/web/provider.WaterCrawlProvider.scrape), with the deployment's WaterCrawl key
    and address (`WATERCRAWL_API_KEY`, `WATERCRAWL_BASE_URL`) and its web timeout per page. No key: nothing is sent and the page keeps
    its reason. A new provider per page, so one page's state (`unsent`, `served_url`) is never another's."""
    __slots__ = ("_client", "_secret", "_env", "_api_key", "_base_url", "_timeout_s")

    def __init__(self, client, *, secret, env, api_key=None, base_url=None, timeout_s=30.0):
        self._client, self._secret, self._env = client, secret, env
        self._api_key, self._base_url, self._timeout_s = api_key, base_url, timeout_s

    async def scrape(self, url):
        from agentogami.capabilities.web.provider import WaterCrawlProvider
        provider = WaterCrawlProvider(self._client, secret=self._secret, env=self._env, api_key=self._api_key,
                                      base_url=self._base_url, timeout_s=self._timeout_s)
        page = await provider.scrape(url)
        if page is None:
            return not provider.unsent, None
        return True, {"title": page["title"], "content": page["content"], "url": provider.served_url}


def page_scraper(client, deploy, *, secret):
    """The knowledge reading's `WaterCrawlPages` over the reader's own guarded client, with the deploy file's web slice (its key
    and address references, its timeout) or that slice's defaults when the file has none."""
    from agentogami.kernel.compose.deploy import WebDeploySpec
    web = deploy.capabilities.get("web") or WebDeploySpec()
    return WaterCrawlPages(client, secret=secret, env=deploy.environment, api_key=web.api_key, base_url=web.base_url,
                           timeout_s=web.timeout_s)


class KnowledgeHost:
    """The private ingestion binding of the knowledge capability: the service and the page discovery."""
    __slots__ = ("service", "discovery")

    def __init__(self, *, service, discovery):
        self.service, self.discovery = service, discovery


def build_knowledge_host(host, spec, deploy, *, fence, authority, fetcher, scraper=None, package=None,
                         approved=None):
    """`(retrieval port, knowledge binding)` for `spec`; each is `None` unless the spec selected that capability.

    A retrieval index the deployment declares as hosted (HTTP) is not served locally: it keeps its own binding and
    needs no embedding role. `package`: the project folder of a delivered agent (`LocalRetrieval`), None on the platform;
    `approved`: the platform's `golive_documents.approved_pins`, bound to its workspaces."""
    capabilities = spec.capabilities
    hosted = deploy.capabilities.get("retrieval")
    searching = ("retrieval" in capabilities
                 and capabilities["retrieval"]["index"] not in (() if hosted is None else hosted.indexes))
    # R6 (STUDY-2026-11 section 9, R1 and R6): the port starts on today's keyword channel; the retrieval descriptor binds 'bm25' to the
    # retriever of a spec that sets `retrieval.tools` (descriptor._with_keyword, after the source list and before the floor), so a
    # spec without `tools` runs the old SQL exactly and one with it never meets a rebuild that forgot the flag (R1's scan).
    retrieval = LocalRetrieval(host.engine, keyword=KEYWORD_LEGACY, package=package, approved=approved) if searching else None
    if "knowledge" not in capabilities:
        return retrieval, None
    if spec.audience != "internal":
        # again at the mount (validate refuses it first): only staff/designer agents ingest.
        raise SpecRejected({"refusals": ["knowledge ingest requires an explicitly internal audience"]})
    if "embedding" not in spec.models:
        # No validate rule ties the capability to its role; the descriptor's build raises the usual typed refusal.
        return retrieval, None
    role = spec.models["embedding"]
    provider, _, name = role.model.partition(":")
    found = deploy.providers[provider].models[name]
    prices = found.prices
    service = KnowledgeIngestion(KnowledgeStore(host.engine), units=host.units, fetcher=fetcher, fence=fence,
        authority=authority, currency=prices.currency, artifacts=host.artifacts,
        # A route that declares dimension selection is asked for 1536, so the first selection of an index
        # can create it; a fixed-size model the host knows (bge-m3) gets its own size; any other is an operator step.
        new_index=new_index_size(name, found),
        # A PDF's OCR job is recorded either way; without the service it waits, pending with the reason `ocr-off`.
        ocr_enabled=ocr_configured(os.environ),
        # A chosen page with no text without JavaScript is read once by the WaterCrawl scrape; None keeps it `renderer-unavailable`
        page_scraper=scraper)
    discovery = PageDiscovery(fetcher, tokens_per_page=PAGE_TOKEN_ESTIMATE, price_per_million=prices.input,
        currency=prices.currency)
    return retrieval, KnowledgeHost(service=service, discovery=discovery)
