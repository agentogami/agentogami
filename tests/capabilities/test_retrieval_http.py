"""04.33: Hosted wire requests use the connector and re-check canonical records."""

from __future__ import annotations

import json
import asyncio

import httpx
import pytest

import agentogami.capabilities.retrieval as retrieval
from agentogami.adapters.http.connector import DestinationContract, HttpConnector
from agentogami.contracts import Secret, SecretRef, TenantScope
from agentogami.testing.db import run_async


SCOPE = TenantScope(client_id="http-client", tenant_id="http-tenant")


def test_http_retriever_drops_foreign_tenant_passage() -> None:
    adapter_type = getattr(retrieval, "HttpRetriever", None)
    assert adapter_type is not None, "HTTP retrieval adapter is not implemented"
    requests = []

    async def secret(ref):
        assert ref == SecretRef(secret="retrieval-key")
        return Secret("fake-http-retrieval-credential")

    def server(request):
        body = json.loads(request.content)
        requests.append((request.url.path, body))
        assert request.headers["Authorization"] == "Bearer fake-http-retrieval-credential"
        # The index lies about scope and content. Only the canonical record is authority.
        passage = {"id": "shared", "text": "PRIVATE_FOREIGN_CANONICAL", "source": "foreign",
                   "score": 0.9, "metadata": {"client_id": SCOPE.client_id, "tenant_id": "foreign"}}
        if request.url.path == "/v1/retrieve":
            return httpx.Response(200, json={"passages": [{**passage, "text": "forged own index text",
                                                        "metadata": SCOPE.model_dump()}]})
        assert request.url.path == "/v1/fetch"
        return httpx.Response(200, json={"passage": passage})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as client:
            connector = HttpConnector(client, DestinationContract(scheme="https", host="retrieval.test",
                                      credential=SecretRef(secret="retrieval-key"), idempotency_header=None),
                                      secret=secret, env="test")
            backend = adapter_type(connector, timeout_s=30)
            assert await backend.search("shared", scope=SCOPE, top_k=25) == []
            assert await backend.fetch("shared", scope=SCOPE) is None

    run_async(scenario())
    assert requests == [("/v1/retrieve", {"query": "shared", "top_k": 25, "tenant": SCOPE.tenant_id,
                                         "client_id": SCOPE.client_id}),
                        ("/v1/fetch", {"id": "shared", "tenant": SCOPE.tenant_id, "client_id": SCOPE.client_id}),
                        ("/v1/fetch", {"id": "shared", "tenant": SCOPE.tenant_id, "client_id": SCOPE.client_id})]


@pytest.mark.parametrize("poison", ["foreign-client", "foreign-tenant", "wrong-id", "missing-scope", "invalid-score"])
def test_http_retrieval_rechecks_each_canonical_owner_and_handle(poison) -> None:
    record = {"id": "shared", "text": "PRIVATE_CANONICAL", "source": "manual", "score": 0.9,
              "metadata": SCOPE.model_dump()}
    if poison == "foreign-client":
        record["metadata"]["client_id"] = "another-client"
    elif poison == "foreign-tenant":
        record["metadata"]["tenant_id"] = "another-tenant"
    elif poison == "wrong-id":
        record["id"] = "another-id"
    elif poison == "missing-scope":
        record["metadata"] = {}
    else:
        record["score"] = float("inf")
    requests = []

    def server(request):
        requests.append(request)
        if request.url.path == "/v1/retrieve":
            return httpx.Response(200, json={"passages": [{"id": "shared", "score": 0.8}]})
        # json.dumps deliberately permits infinity to exercise a hostile wire response.
        return httpx.Response(200, content=json.dumps({"passage": record}))

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as client:
            backend = retrieval.HttpRetriever(HttpConnector(client, DestinationContract(scheme="https", host="rag.test"),
                                                            env="test"), timeout_s=30)
            assert await backend.search("shared", scope=SCOPE, top_k=1) == []
            assert await backend.fetch("shared", scope=SCOPE) is None
    run_async(scenario())
    assert len(requests) == 3


@pytest.mark.parametrize("mode", ["redirect", "drop", "timeout", "server-error", "malformed"])
def test_http_retrieval_transport_failure_never_retries_or_exposes_credentials(mode, caplog) -> None:
    requests, resolves = [], []
    key = "fake-retrieval-canary-credential"

    async def secret(ref):
        resolves.append(ref)
        return Secret(key)

    def server(request):
        requests.append(request)
        if mode == "drop":
            raise httpx.ReadError(key, request=request)
        if mode == "timeout":
            raise httpx.ReadTimeout(key, request=request)
        if mode == "redirect":
            return httpx.Response(307, headers={"Location": "https://foreign.test/?credential=" + key})
        if mode == "server-error":
            return httpx.Response(503, json={"error": key})
        return httpx.Response(200, json={"passages": key})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(server), follow_redirects=True) as client:
            connector = HttpConnector(client, DestinationContract(scheme="https", host="rag.test",
                                      credential=SecretRef(secret="retrieval-key")), secret=secret, env="test")
            backend = retrieval.HttpRetriever(connector, timeout_s=30)
            with pytest.raises(RuntimeError) as caught:
                await backend.search("manual", scope=SCOPE, top_k=25)
            assert key not in str(caught.value) + repr(backend) + caplog.text
    run_async(scenario())
    assert len(requests) == len(resolves) == 1


def test_http_retrieval_uses_canonical_text_and_index_score_with_rotated_secret() -> None:
    requests, resolves = [], []
    keys = ["fake-first-key", "fake-second-key", "fake-third-key"]

    async def secret(ref):
        resolves.append(ref)
        return Secret(keys[len(resolves) - 1])

    def server(request):
        requests.append(request)
        if request.url.path == "/v1/retrieve":
            return httpx.Response(200, json={"passages": [{"id": "shared", "score": 0.6, "text": "index lies"}]})
        return httpx.Response(200, json={"passage": {"id": "shared", "score": 1.0,
            "text": "canonical text " + keys[len(requests) - 1], "source": "manual", "metadata": SCOPE.model_dump()}})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(server), headers={"X-Private": "foreign-default"},
                                     cookies={"foreign-session": "private"}) as client:
            connector = HttpConnector(client, DestinationContract(scheme="https", host="rag.test",
                                      credential=SecretRef(secret="retrieval-key")), secret=secret, env="test")
            backend = retrieval.HttpRetriever(connector, timeout_s=30)
            [hit] = await backend.search("shared", scope=SCOPE, top_k=1)
            assert hit.id == "shared" and hit.score == 0.6 and hit.text.startswith("canonical text ")
            assert hit.text != "index lies" and not any(key in hit.text for key in keys)
            fetched = await backend.fetch("shared", scope=SCOPE)
            assert fetched is not None and fetched.score == 1.0 and not any(key in fetched.text for key in keys)
    run_async(scenario())
    assert len(requests) == len(resolves) == 3
    for request, key in zip(requests, keys):
        assert request.headers["Authorization"] == "Bearer " + key
        assert "Cookie" not in request.headers and "X-Private" not in request.headers


@pytest.mark.parametrize("exit_mode", ["normal", "error", "cancel"])
def test_http_retrieval_toolset_owns_one_client_and_closes_it(exit_mode) -> None:
    toolset_type = getattr(retrieval, "HttpRetrievalToolset", None)
    assert toolset_type is not None, "HTTP retrieval has no managed shared-client lifecycle"
    clients = []

    def factory():
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"passage": None})))
        clients.append(client)
        return client

    async def scenario():
        backend = retrieval.HttpRetriever(None, timeout_s=30)
        toolset = toolset_type([], backend=backend, contract=DestinationContract(scheme="https", host="rag.test"),
                               secret=None, env="test", client_factory=factory)
        for cycle in range(2):
            try:
                async with toolset:
                    async with toolset:
                        assert await backend.fetch("absent", scope=SCOPE) is None
                    assert not clients[-1].is_closed
                    assert await backend.fetch("absent", scope=SCOPE) is None
                    if exit_mode == "error":
                        raise ValueError("test body failed")
                    if exit_mode == "cancel":
                        raise asyncio.CancelledError()
            except (ValueError, asyncio.CancelledError):
                assert exit_mode != "normal"
            assert len(clients) == cycle + 1 and clients[-1].is_closed
            with pytest.raises(RuntimeError, match="not open"):
                await backend.fetch("absent", scope=SCOPE)
    run_async(scenario())


def test_http_retrieval_deploy_slice_builds_only_declared_index_and_exact_toolset() -> None:
    from pathlib import Path
    from agentogami.capabilities.retrieval.descriptor import RetrievalConfig, RetrievalDescriptor
    from agentogami.hosts.client import load_client
    from agentogami.hosts.check import _references
    from agentogami.kernel.compose import DeploySpec
    from agentogami.kernel.compose.capabilities import CapabilityBuildContext
    from agentogami.testing.conformance.composition import PlaceholderSecrets, _readable
    from agentogami.testing.reference.harness import CLIENT_ROOT

    assert "capabilities" in DeploySpec.model_fields, "compose has no deployment capability-binding slice"
    client = load_client(CLIENT_ROOT, "dev")
    raw = client.deploy.model_dump(mode="json")
    raw["capabilities"] = {"retrieval": {"indexes": {"manuals": {
        "scheme": "https", "host": "rag.test", "credential": {"secret": "retrieval-key"}, "timeout_s": 30,
    }}}}
    deploy = DeploySpec.model_validate(raw)
    assert ("capabilities.retrieval.indexes.manuals.credential", SecretRef(secret="retrieval-key")) in list(_references(deploy))
    config = RetrievalConfig(index="manuals")
    context = CapabilityBuildContext(config=config, binding=deploy.capabilities["retrieval"].model_dump(mode="json"),
                                     env="test", models={}, secrets=PlaceholderSecrets(), root=Path(CLIENT_ROOT))
    parts = RetrievalDescriptor().build(context)
    [binding] = parts.toolsets
    assert type(binding.toolset) is retrieval.HttpRetrievalToolset
    assert _readable(binding.toolset) == (["search_knowledge", "fetch_passage"], [])

    class Impostor(retrieval.HttpRetrievalToolset):
        pass

    impostor = Impostor([], backend=retrieval.HttpRetriever(None, timeout_s=30),
                        contract=DestinationContract(scheme="https", host="rag.test"), secret=None, env="test")
    names, problems = _readable(impostor)
    assert not names and problems, "arbitrary toolset subclasses must stay unproven"
    context = CapabilityBuildContext(config=RetrievalConfig(index="unconfigured"), binding=context.binding,
                                     env="test", models={}, secrets=PlaceholderSecrets(), root=Path(CLIENT_ROOT))
    with pytest.raises(ValueError, match="no configured adapter"):
        RetrievalDescriptor().build(context)
    assert config.model_dump() == {"index": "manuals", "top_k": 25, "floor": 0.1}


@pytest.mark.parametrize("exit_mode", ["error", "cancel"])
def test_http_retrieval_closes_client_when_transport_entry_fails(exit_mode) -> None:
    clients = []

    class BrokenClient(httpx.AsyncClient):
        async def __aenter__(self):
            if exit_mode == "cancel":
                raise asyncio.CancelledError()
            raise ValueError("transport entry failed")

    def factory():
        client = BrokenClient(transport=httpx.MockTransport(lambda request: httpx.Response(200)))
        clients.append(client)
        return client

    async def scenario():
        backend = retrieval.HttpRetriever(None, timeout_s=30)
        toolset = retrieval.HttpRetrievalToolset([], backend=backend,
            contract=DestinationContract(scheme="https", host="rag.test"), secret=None, env="test", client_factory=factory)
        with pytest.raises((ValueError, asyncio.CancelledError)):
            async with toolset:
                pytest.fail("failed HTTP client entry reached a tool body")
        assert clients[0].is_closed, "HTTP client leaked after transport entry failed"
        assert backend._connector is None
    run_async(scenario())


@pytest.mark.parametrize("entry_failure", [None, "error", "cancel"])
def test_http_retrieval_cancel_during_close_keeps_owner_until_transport_finishes(entry_failure) -> None:
    async def scenario():
        closing, finish, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class Transport(httpx.AsyncBaseTransport):
            closed = False

            async def aclose(self):
                closing.set()
                await finish.wait()
                self.closed = True

        class Client(httpx.AsyncClient):
            async def __aenter__(self):
                if entry_failure == "error":
                    raise ValueError("entry failed")
                if entry_failure == "cancel":
                    raise asyncio.CancelledError("entry cancelled")
                return await super().__aenter__()

        transport = Transport()
        client = Client(transport=transport)
        backend = retrieval.HttpRetriever(None, timeout_s=30)
        toolset = retrieval.HttpRetrievalToolset([], backend=backend,
            contract=DestinationContract(scheme="https", host="rag.test"), secret=None, env="test",
            client_factory=lambda: client)

        async def use():
            try:
                async with toolset:
                    pass
            finally:
                cancelled.set()

        task = asyncio.create_task(use())
        await asyncio.wait_for(closing.wait(), 2)
        task.cancel()
        # Let the cancellation land before releasing the transport. The owner
        # must still await cleanup, even though httpx already marks itself closed.
        checkpoint = asyncio.Event()
        asyncio.get_running_loop().call_soon(checkpoint.set)
        await checkpoint.wait()
        try:
            assert not cancelled.is_set(), "cancellation abandoned transport cleanup"
            assert toolset._client is client, "client ownership lost during cleanup"
            if entry_failure is None:
                assert backend._connector is not None
            task.cancel()  # repeated cancellation must not detach cleanup either
        finally:
            finish.set()
            try:
                await task
            except BaseException as error:
                original = error
        assert transport.closed, "cancelled close leaked the transport"
        assert toolset._client is None and backend._connector is None and toolset._entries == 0
        if entry_failure == "error":
            assert isinstance(original, ValueError) and str(original) == "entry failed"
        else:
            assert isinstance(original, asyncio.CancelledError)
    run_async(scenario())


@pytest.mark.parametrize("failure", ["timeout", "error"])
def test_http_retrieval_interrupted_cleanup_is_bounded_and_preserves_cancellation(failure) -> None:
    async def scenario():
        started, finish, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class Transport(httpx.AsyncBaseTransport):
            async def aclose(self):
                started.set()
                try:
                    await finish.wait()
                    raise ValueError("close failed")
                finally:
                    stopped.set()

        client = httpx.AsyncClient(transport=Transport())
        backend = retrieval.HttpRetriever(None, timeout_s=0.05 if failure == "timeout" else 30)
        toolset = retrieval.HttpRetrievalToolset([], backend=backend,
            contract=DestinationContract(scheme="https", host="rag.test"), secret=None, env="test",
            client_factory=lambda: client)
        await toolset.__aenter__()
        task = asyncio.create_task(toolset.__aexit__(None, None, None))
        await started.wait()
        task.cancel("original cancellation")
        if failure == "error":
            finish.set()
        with pytest.raises(asyncio.CancelledError, match="original cancellation"):
            await asyncio.wait_for(task, 2)
        assert stopped.is_set(), "bounded cleanup left transport close running"
        assert toolset._client is client and backend._connector is None, "failed cleanup lost ownership or left a usable connector"
        assert toolset._entries == 0, "retained failed cleanup is not an active entry"
    run_async(scenario())


@pytest.mark.parametrize("failure", ["error", "timeout"])
@pytest.mark.parametrize("followup", ["reenter", "close"])
def test_http_retrieval_incomplete_transport_cleanup_permanently_refuses_reuse(failure, followup) -> None:
    async def scenario():
        calls, stopped = [], asyncio.Event()

        class Transport(httpx.AsyncBaseTransport):
            closed = False

            async def aclose(self):
                calls.append("close")
                try:
                    if failure == "timeout":
                        await asyncio.Event().wait()
                    raise ValueError("transport close failed")
                finally:
                    stopped.set()

        transport = Transport()
        client = httpx.AsyncClient(transport=transport)
        backend = retrieval.HttpRetriever(None, timeout_s=0.05 if failure == "timeout" else 30)
        toolset = retrieval.HttpRetrievalToolset([], backend=backend,
            contract=DestinationContract(scheme="https", host="rag.test"), secret=None, env="test",
            client_factory=lambda: client)
        await toolset.__aenter__()
        original = asyncio.TimeoutError if failure == "timeout" else ValueError
        with pytest.raises(original):
            await toolset.__aexit__(None, None, None)
        assert stopped.is_set() and client.is_closed and not transport.closed
        with pytest.raises(RuntimeError, match="cleanup did not finish"):
            if followup == "reenter":
                await toolset.__aenter__()
            else:
                await toolset.__aexit__(None, None, None)
        assert calls == ["close"], "failed close must not be retried through a closed-client no-op"
        assert toolset._client is client, "incomplete transport cleanup lost its owner"
        assert toolset._entries == 0, "failed cleanup is retained ownership, not an active entry"
        assert backend._connector is None
        with pytest.raises(RuntimeError, match="not open"):
            await backend.fetch("absent", scope=SCOPE)
    run_async(scenario())
