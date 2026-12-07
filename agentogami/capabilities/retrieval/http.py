"""Hosted retrieval on the connector kit (04.33; design 10.2/I4).

Search responses are index hints. Fetch canonical records under the same scope
before exposing their text; both owner fields live in Hosted's metadata envelope.

Hosted compatibility: POST /v1/retrieve keeps query/top_k/tenant and returns
{"passages": [...]}; POST /v1/fetch keeps id/tenant and returns {"passage": ...}.
Both requests additionally require client_id. Canonical passages retain Hosted's
id/text/source/score/metadata shape; metadata.client_id and metadata.tenant_id
must match the requested scope. Missing or mismatched ownership is not-found.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import httpx
from pydantic import ValidationError
from pydantic_ai import Tool
from pydantic_ai.toolsets import FunctionToolset

from agentogami.adapters.http.connector import DestinationContract, HttpConnector, SecretFn
from agentogami.contracts import OutcomeKind, Passage, TenantScope


class HttpRetriever:
    
    # connector-owned transport/credentials; required scope; canonical record checks.
    def __init__(self, connector: HttpConnector | None, *, timeout_s: float) -> None:
        self._connector = connector
        self._timeout_s = timeout_s

    async def _call(self, endpoint: str, payload: dict[str, Any], scope: TenantScope) -> Mapping[str, Any]:
        if not isinstance(scope, TenantScope):
            raise TypeError("retrieval requires a TenantScope")
        # Ported from hermes-agent@0a374d167 plugins/memory/retaindb/__init__.py:_Client._scoped,
        # with changes: the trusted principal's client+tenant on every Hosted request.
        body = {"tenant": scope.tenant_id, "client_id": scope.client_id, **payload}
        if self._connector is None:
            raise RuntimeError("Hosted retrieval toolset is not open")
        result = await self._connector.send("POST", endpoint, timeout_s=self._timeout_s, json_body=body)
        if result.kind is not OutcomeKind.SUCCESS or not isinstance(result.body, Mapping):
            # Never expose an exception, HTTP body or credential to the model/audit/card.
            raise RuntimeError("Hosted retrieval request failed") from None
        return result.body

    async def search(self, query: str, *, scope: TenantScope, top_k: int) -> list[Passage]:
        if type(top_k) is not int or top_k < 1:
            raise ValueError("top_k must be a positive integer")
        body = await self._call("/v1/retrieve", {"query": query, "top_k": top_k}, scope)
        candidates = body.get("passages")
        if not isinstance(candidates, list):
            raise RuntimeError("Invalid Hosted retrieval response")
        out = []
        seen = set()
        for candidate in candidates[:top_k]:
            if not isinstance(candidate, Mapping) or not isinstance(candidate.get("id"), str):
                continue
            passage_id = candidate["id"]
            if passage_id in seen:
                continue
            seen.add(passage_id)
            # Deep Agents@4394bcd history_vectors.py:_semantic rechecks vector keys
            # through its scoped archive. Index metadata/text never establishes ownership.
            passage = await self.fetch(passage_id, scope=scope)
            if passage is not None:
                try:
                    passage = Passage.model_validate({**passage.model_dump(), "score": candidate.get("score")})
                except ValidationError:
                    continue
                out.append(passage)
        return out

    async def fetch(self, passage_id: str, *, scope: TenantScope) -> Passage | None:
        body = await self._call("/v1/fetch", {"id": passage_id}, scope)
        record = body.get("passage")
        if not isinstance(record, Mapping) or record.get("id") != passage_id:
            return None
        metadata = record.get("metadata")
        # reference@bc909070 stored_content_service.py:get_owned checks both owners
        # before returning a handle; unknown and foreign records both return None.
        if not isinstance(metadata, Mapping) or (metadata.get("client_id"), metadata.get("tenant_id")) != (
            scope.client_id, scope.tenant_id,
        ):
            return None
        try:
            return Passage.model_validate({"id": passage_id, "text": record.get("text"),
                                           "source": record.get("source"), "score": record.get("score", 1.0),
                                           "tenant_id": metadata["tenant_id"]})
        except ValidationError:
            return None


class HttpRetrievalToolset(FunctionToolset):
    """One shared connector client per entered toolset, including nested SDK use.

    Compose and the SDK own toolset entry/exit. No HTTP or secret resolution occurs
    during build; direct adapters take an already-owned connector instead.
    """

    def __init__(self, tools: Sequence[Tool[Any]], *, backend: HttpRetriever, contract: DestinationContract,
                 secret: SecretFn | None, env: str, client_factory: Callable[[], httpx.AsyncClient] = httpx.AsyncClient) -> None:
        super().__init__(tools)
        self._backend = backend
        self._contract = contract
        self._secret = secret
        self._env = env
        self._client_factory = client_factory
        self._client: httpx.AsyncClient | None = None
        self._entries = 0
        self._cleanup_failed = False
        self._lifecycle = asyncio.Lock()

    async def __aenter__(self) -> HttpRetrievalToolset:
        async with self._lifecycle:
            if self._cleanup_failed:
                raise RuntimeError("Hosted retrieval client cleanup did not finish")
            if self._entries == 0:
                if self._client is not None:
                    raise RuntimeError("Hosted retrieval client cleanup did not finish")
                client = self._client_factory()
                self._client = client
                try:
                    await client.__aenter__()
                    connector = HttpConnector(client, self._contract, secret=self._secret, env=self._env)
                except BaseException:
                    try:
                        await self._close_client()
                    except BaseException:
                        # Preserve failed entry's original error/cancellation.
                        # A failed close retains the client for its owner.
                        pass
                    raise
                self._backend._connector = connector
            self._entries += 1
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        async with self._lifecycle:
            if self._entries > 0:
                self._entries -= 1
            if self._entries == 0:
                try:
                    await self._close_client()
                except BaseException:
                    if len(exc_info) > 1 and exc_info[1] is not None:
                        raise exc_info[1]
                    raise

    async def _close_client(self) -> None:
        if self._cleanup_failed:
            # httpx marks a client closed before transport cleanup completes;
            # another aclose() can be a no-op, never proof that cleanup finished.
            raise RuntimeError("Hosted retrieval client cleanup did not finish")
        client = self._client
        if client is None:
            return
        # Ported from hermes-agent@0a374d167 gateway/relay/adapter.py:disconnect, with changes:
        # and gateway/platforms/base.py:cancel_session_processing: shield bounded
        # teardown. Unlike their detached best-effort path, join it before
        # propagating cancellation, including repeated cancellation (04.33 F2).
        close = asyncio.create_task(asyncio.wait_for(client.aclose(), timeout=self._backend._timeout_s))
        cancelled = None
        while not close.done():
            try:
                await asyncio.shield(close)
            except asyncio.CancelledError as error:
                if cancelled is None:
                    cancelled = error
            except Exception:
                break  # Retrieve the failure below; keep the original cancel.
        try:
            close.result()
        except BaseException:
            # Failed/bounded cleanup keeps its owner and never masks cancellation.
            self._cleanup_failed = True
            self._backend._connector = None
            if cancelled is not None:
                raise cancelled from None
            raise
        self._client = None
        self._backend._connector = None
        if cancelled is not None:
            raise cancelled
