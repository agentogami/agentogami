"""WaterCrawl mapping over the fixed-origin HTTP kit (04.49).

HTTP evidence: reference@bc909070 backend/app/tools/web_search.py:execute and its
installed watercrawl-py0.9.2/api.py:BaseAPIClient/create_search_request/
monitor_search_request (X-API-Key, POST/query/result_limit, terminal SSE state).
No WaterCrawl SDK execution, arbitrary result downloads or POST replay.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from typing import Any, Dict, List
from urllib.parse import unquote_plus
from uuid import UUID

from agentogami.adapters.http.connector import DestinationContract, HttpConnector, NotSentReason
from agentogami.adapters.http.sanitize import redact_json, sanitize_error
from agentogami.adapters.http.web import checked_url, terminal_search_state
from agentogami.contracts import OutcomeKind, SecretErrorKind, SecretRef, SecretUnavailable


# Ported from hermes-agent@0a374d167 plugins/web/_common.py:search_ok/search_fail
# (L37-42), verbatim; FirecrawlWebSearchProvider.search is the mapping template.
def search_ok(web_results: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {"success": True, "data": {"web": web_results}}


def search_fail(error: str) -> Dict[str, Any]:
    return {"success": False, "error": error}


# W8 review: no usable WaterCrawl key is not a failed request. The model is told once, plainly, that search is not set up (so it
# does not retry), and the backend does not count the attempt against the run's cap (nothing was sent or paid).
SEARCH_NOT_SET_UP = ("Web search is not set up for this deployment, so it cannot be used. Read a page you know with "
                     "web_fetch, or answer without searching.")


def _check_search_credentials(state, credentials):
    """Refuse credential-bearing decoded data before results or URLs can escape."""
    
    # with changes: per-search resolved keys and URL decoding before citation.
    # Keep its 1M-character/10k-node/32-depth inspection bounds and key traversal;
    # inspect only, never rewrite identifiers or use the global secret registry.
    literals = tuple((value, json.dumps(value)[1:-1]) for value in credentials if value and value.strip())
    pending = [(state, 0)]
    remaining_chars, remaining_nodes = 1_000_000, 10_000
    while pending:
        value, depth = pending.pop()
        remaining_nodes -= 1
        if remaining_nodes < 0 or depth > 32:
            raise ValueError("Web search response exceeds inspection bounds")
        if isinstance(value, str):
            remaining_chars -= len(value)
            if remaining_chars < 0:
                raise ValueError("Web search response exceeds inspection bounds")
            if any(raw in value or escaped in value for raw, escaped in literals):
                raise ValueError("Web search response contains credential-valued data")
            decoded_url = unquote_plus(value)
            if decoded_url != value:
                pending.append((decoded_url, depth + 1))
            candidate = value.strip()
            if candidate[:1] in ('{', '[', '"'):
                try:
                    decoded = json.loads(candidate)
                except json.JSONDecodeError:
                    continue
                except RecursionError:
                    raise ValueError("Web search response exceeds inspection bounds") from None
                pending.append((decoded, depth + 1))
        elif isinstance(value, dict):
            if 2 * len(value) + len(pending) > remaining_nodes:
                raise ValueError("Web search response exceeds inspection bounds")
            for key, item in value.items():
                pending.extend(((key, depth + 1), (item, depth + 1)))
        elif isinstance(value, (list, tuple)):
            if len(value) + len(pending) > remaining_nodes:
                raise ValueError("Web search response exceeds inspection bounds")
            pending.extend((item, depth + 1) for item in value)


class _WaterCrawlConnector(HttpConnector):
    def _classify(self, response, secrets):
        # HTTP redaction may safely replace text, but must not rewrite a URL
        # into a different citation. Inspect the bounded original completion
        # using only this request's resolved credentials, before sanitization.
        if response.request.method == "GET" and 200 <= response.status_code < 300:
            state = terminal_search_state(response.text)
            if isinstance(state, dict) and isinstance(state.get("result"), list):
                urls = [item["url"] for item in state["result"]
                        if isinstance(item, dict) and isinstance(item.get("url"), str)]
                _check_search_credentials(urls, secrets)
            if state is not None:
                # Select once before redaction: rewriting protocol words or
                # JSON syntax must never make a later coalesced event win.
                status = state["status"]
                state = redact_json(state, secrets)
                state["status"] = status
            return replace(super()._classify(response, secrets), body=state)
        return super()._classify(response, secrets)


def scrape_page(text):
    """The page a WaterCrawl crawl request's status stream carried (its first `result` event with markdown), as
    {"title", "markdown"}, or None when the stream finished without one (W8).

    Evidence: reference-app backend/app/tools/browse_url.py:_scrape_url_robust (the SDK's own `scrape_url` returns None when
    the stream has no `result` event, so the events are read here): `type == "result"`, `data.result.markdown`,
    `data.result.metadata.title`."""
    for block in text.replace("\r\n", "\n").split("\n\n"):
        data = "\n".join(line[5:].lstrip() for line in block.splitlines() if line.startswith("data:"))
        try:
            event = json.loads(data)
        except (ValueError, RecursionError):
            continue
        data = event.get("data") if isinstance(event, dict) and event.get("type") == "result" else None
        result = data.get("result") if isinstance(data, dict) else None
        if isinstance(result, dict) and isinstance(result.get("markdown"), str):
            metadata = result.get("metadata")
            title = metadata.get("title") if isinstance(metadata, dict) else ""
            # The address the service says it read (`data.url`), when it says one; the knowledge reader holds it to the
            # client's choice, so text of another page (a link, a redirect) is never stored as the chosen one
            served = data.get("url") if isinstance(data.get("url"), str) else None
            return {"title": str(title or ""), "markdown": result["markdown"], "url": served}
    return None


class _ScrapeConnector(HttpConnector):
    def _classify(self, response, secrets):
        # Same discipline as search: inspect the bounded original completion with this request's resolved credentials
        # before redaction can rewrite it, and keep only the page.
        if response.request.method == "GET" and 200 <= response.status_code < 300:
            page = scrape_page(response.text)
            if page is not None:
                _check_search_credentials(page, secrets)
                page = redact_json(page, secrets)
            return replace(super()._classify(response, secrets), body=page)
        return super()._classify(response, secrets)


# The status reads ask for JSON and get the event stream: the service answers Accept: text/event-stream with 406 (live,
# 2026-10-27), and watercrawl-py 0.9.2 api.py:BaseAPIClient.init_session sends Accept: application/json on every call.
_STATUS_HEADERS = {"Accept": "application/json", "Accept-Encoding": "identity"}


class WaterCrawlProvider:
    """Hermes WebSearchProvider.search(query, limit), async for and one-page scraping for web_fetch's fallback."""
    def __init__(self, client, *, secret, env, api_key=None, base_url=None, timeout_s=30.0):
        self.client, self.secret, self.env = client, secret, env
        self.api_key = api_key or SecretRef(secret="WATERCRAWL_API_KEY")
        self.base_url = base_url or SecretRef(secret="WATERCRAWL_BASE_URL")
        self.timeout_s = timeout_s
        self.unsent = False  # set by `scrape` when nothing left the process because the key is not configured
        self.served_url = None  # Set by `scrape` to the address the service says it read, when it says one

    async def search(self, query: str, limit: int = 5):
        try:
            return await asyncio.wait_for(self._search(query, limit), self.timeout_s)
        except Exception:
            return search_fail("Web search request failed")

    async def _open(self, connector_class):
        """The connector for the provider's origin (the reference's default only when it is genuinely unset), and the
        list that collects every credential value resolved for it (a request's, kept for the response check)."""
        try:
            origin = (await self.secret(self.base_url)).reveal()
        except SecretUnavailable as error:
            if error.kind is not SecretErrorKind.NOT_CONFIGURED:
                raise
            origin = "https://app.watercrawl.dev"  # accepted default only
        url = checked_url(origin)
        if url.path not in ("", "/") or url.query or url.fragment:
            raise ValueError("WaterCrawl requires a reviewed provider origin")
        credentials = []

        async def secret(ref):
            # Observe the connector's existing per-request resolution. Retain
            # both values if the key rotates between POST and terminal GET.
            resolved = await self.secret(ref)
            credentials.append(resolved.reveal())
            return resolved

        connector = connector_class(self.client, DestinationContract(scheme=url.scheme, host=url.netloc.decode("ascii"),
            credential=self.api_key, credential_header="X-API-Key", credential_scheme="", idempotency_header=None),
            secret=secret, env=self.env)
        return connector, credentials

    async def scrape(self, url: str):
        """One page read by WaterCrawl: {"url", "title", "content", "via"}, or None when the key is not configured, the
        service failed, or it returned no page. The caller has already checked `url` is public (checked_url); this never
        raises for a provider outcome. One crawl request and one status read, never a replayed POST."""
        try:
            return await asyncio.wait_for(self._scrape(url), self.timeout_s)
        except Exception:
            return None

    async def _scrape(self, url):
        connector, _ = await self._open(_ScrapeConnector)
        created = await connector.send("POST", "/api/v1/core/crawl-requests/", timeout_s=self.timeout_s, json_body={
            "url": url, "options": {"spider_options": {}, "page_options": {"only_main_content": True}, "plugin_options": {}}},
            headers={"Accept": "application/json", "Accept-Encoding": "identity"})
        if not created.sent and created.refusal == NotSentReason.CREDENTIAL_UNAVAILABLE.value:
            self.unsent = True
        if created.kind is not OutcomeKind.SUCCESS or not isinstance(created.body, dict):
            return None
        identifier = str(UUID(created.body["uuid"]))  # server data cannot become path traversal
        completed = await connector.send("GET", f"/api/v1/core/crawl-requests/{identifier}/status/", timeout_s=self.timeout_s,
            params={"prefetched": "true"}, headers=_STATUS_HEADERS)
        page = completed.body if completed.kind is OutcomeKind.SUCCESS else None
        if not isinstance(page, dict) or not page["markdown"].strip():
            return None
        self.served_url = page.get("url")
        return {"url": url, "title": sanitize_error(page["title"])[:300], "content": sanitize_error(page["markdown"]),
                "via": "watercrawl"}

    async def _search(self, query, limit):
        if type(query) is not str or not query.strip() or len(query) > 1000 or type(limit) is not int or not 1 <= limit <= 20:
            return search_fail("Web search arguments are invalid")
        connector, credentials = await self._open(_WaterCrawlConnector)
        created = await connector.send("POST", "/api/v1/core/search/", timeout_s=self.timeout_s,
            json_body={"query": query, "search_options": {}, "result_limit": limit},
            headers={"Accept": "application/json", "Accept-Encoding": "identity"})
        if not created.sent and created.refusal == NotSentReason.CREDENTIAL_UNAVAILABLE.value:
            return search_fail(SEARCH_NOT_SET_UP)
        if created.kind is not OutcomeKind.SUCCESS or not isinstance(created.body, dict):
            return search_fail("Web search request failed")
        identifier = str(UUID(created.body["uuid"]))  # server data cannot become path traversal
        completed = await connector.send("GET", f"/api/v1/core/search/{identifier}/status/", timeout_s=self.timeout_s,
            params={"prefetched": "true"}, headers=_STATUS_HEADERS)
        if completed.kind is not OutcomeKind.SUCCESS:
            return search_fail("Web search request failed")
        state = completed.body
        # Terminal status is validated protocol control, not credential-bearing
        # payload; it stays authoritative even when a key is "finished".
        payload = {key: value for key, value in state.items() if key != "status"} if isinstance(state, dict) else state
        _check_search_credentials(payload, credentials)
        if state is None or state.get("status") != "finished" or not isinstance(state.get("result"), list):
            return search_fail("Web search did not complete")
        hits = []
        # reference WebSearchTool caps titles300/snippets1000, but never truncate a URL:
        # an altered identifier would point at a different source. Drop invalid rows.
        for item in state["result"][:limit]:
            if not isinstance(item, dict) or not isinstance(item.get("url"), str) or len(item["url"]) > 2048:
                continue
            try:
                target = checked_url(item["url"])
            except ValueError:
                continue
            hits.append({"url": str(target), "title": sanitize_error(str(item.get("title") or ""))[:300],
                         "description": sanitize_error(str(item.get("description") or ""))[:1000],
                         "position": len(hits)+1})
        result = search_ok(hits)
        # URL normalization and text formatting can introduce a credential that
        # was absent from raw state. Inspect the final envelope before citation.
        _check_search_credentials(result, credentials)
        return result
