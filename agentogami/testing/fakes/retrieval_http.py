"""Explicit Hosted HTTP fixture for 04.33, on the production connector/descriptor.

Only the HTTP transport is fake. The platform descriptor, owned client lifecycle,
scope checks, canonical fetches, dispatch and audit writers are real.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

import httpx

from agentogami.adapters.http.connector import DestinationContract, HttpConnector
from agentogami.capabilities.retrieval.descriptor import descriptor
from agentogami.capabilities.retrieval.http import HttpRetriever
from agentogami.contracts import Passage, SecretRef, TenantScope
from agentogami.testing.conformance.composition import PlaceholderSecrets
from agentogami.testing.db import run_async
from agentogami.testing.fakes.retrieval import KeywordRetriever


class HostedRetrievalFixture:
    def __init__(self) -> None:
        self.records = KeywordRetriever()
        self.calls: list[tuple[str, TenantScope, str]] = []
        self.requests: list[httpx.Request] = []
        self.clients: list[httpx.AsyncClient] = []
        self._seen: set[tuple[str, str]] = set()
        self._direct_client = self.client_factory()
        self.retriever = HttpRetriever(HttpConnector(
            self._direct_client, DestinationContract(scheme="https", host="retrieval.test",
            credential=SecretRef(secret="retrieval-fixture-key"), idempotency_header=None),
            secret=PlaceholderSecrets().resolve, env="test"), timeout_s=30)

    def client_factory(self) -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))
        self.clients.append(client)
        return client

    def clear(self) -> None:
        self.records.clear()
        self.calls.clear()
        self.requests.clear()
        self._seen.clear()

    def add(self, passages: Any, *, scope: TenantScope) -> None:
        self.records.add(passages, scope=scope)

    @staticmethod
    def wire(passage: Passage, scope: TenantScope) -> dict[str, Any]:
        return {"id": passage.id, "text": passage.text, "source": passage.source, "score": passage.score,
                "metadata": {"client_id": scope.client_id, "tenant_id": passage.tenant_id}}

    async def handle(self, request: httpx.Request) -> httpx.Response:
        from agentogami.testing.fakes.capability_conformance import CENSUS
        from agentogami.kernel.dispatch.capability import authorized_action

        assert request.url.scheme == "https" and request.url.host == "retrieval.test"
        assert request.headers["Authorization"] == "Bearer conformance-placeholder-retrieval-fixture-key"
        payload = json.loads(request.content)
        scope = TenantScope(client_id=payload["client_id"], tenant_id=payload["tenant"])
        search = request.url.path == "/v1/retrieve"
        assert search or request.url.path == "/v1/fetch"
        self.requests.append(request)
        self.calls.append(("search" if search else "fetch", scope, payload["query" if search else "id"]))
        action, census = authorized_action(), CENSUS.get()
        if action is not None and census is not None and action.prepared.call_key not in self._seen:
            self._seen.add(action.prepared.call_key)
            census.ran(action.prepared.tool, action)

        # The fixture's keyword implementation is server storage, not another tool
        # body. Count the actual HTTP boundary once per authorized tool call above.
        token = CENSUS.set(None)
        try:
            foreign = next(((key, value) for key, value in self.records._docs.items()
                            if key[:2] != (scope.client_id, scope.tenant_id)), None)
            if search:
                if payload["query"] == "stale-index" and foreign:
                    hits = [{"id": "poisoned", "score": 1.0}]
                else:
                    passages = await self.records.search(payload["query"], scope=scope, top_k=payload["top_k"])
                    hits = [self.wire(passage, scope) for passage in passages]
                return httpx.Response(200, json={"passages": hits})
            if payload["id"] == "poisoned" and foreign:
                key, passage = foreign
                value = self.wire(passage.model_copy(update={"id": "poisoned"}),
                                  TenantScope(client_id=key[0], tenant_id=key[1]))
            else:
                wanted = "shared-pass" if payload["id"] == "wrong-record" else payload["id"]
                passage = await self.records.fetch(wanted, scope=scope)
                value = None if passage is None else self.wire(passage, scope)
            return httpx.Response(200, json={"passage": value})
        finally:
            CENSUS.reset(token)


@contextmanager
def hosted_retrieval_fixture(composition):
    """Replace only reviewed HTTP transport and its deploy endpoint for offline CI.

    Descriptor identity stays the shipped singleton; no alternate catalog entry or
    backend can acquire certification through this explicit fixture.
    """
    fixture = HostedRetrievalFixture()
    previous = descriptor._http_client_factory
    raw = composition.client.deploy.model_dump(mode="json")
    index = composition.client.spec.capabilities["retrieval"]["index"]
    raw["capabilities"] = {**raw.get("capabilities", {}), "retrieval": {"indexes": {index: {
        "scheme": "https", "host": "retrieval.test", "credential": {"secret": "retrieval-fixture-key"}, "timeout_s": 30,
    }}}}
    deploy = type(composition.client.deploy).model_validate(raw)
    client = replace(composition.client, deploy=deploy)
    descriptor._http_client_factory = fixture.client_factory
    try:
        yield replace(composition, client=client), fixture
    finally:
        descriptor._http_client_factory = previous
        run_async(fixture._direct_client.aclose())
        assert all(client.is_closed for client in fixture.clients), "retrieval fixture leaked a shared HTTP client"
