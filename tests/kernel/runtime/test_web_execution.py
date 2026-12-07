"""04.49 installed capability through Composer, real runtime/PG and fake sockets."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from urllib.parse import quote

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "capabilities"))
from test_web_tools import Secrets, StreamingNetwork, completed_stream, provider_module  # noqa: E402
from test_web_fetch import Network, resolver, response, web_module  # noqa: E402

from agentogami.capabilities.catalog import CATALOG
from agentogami.contracts import AgentSpec
from agentogami.kernel.compose import Composer
from agentogami.testing.census import Minted, Redeemed, ToolCensus
from execute_harness import Call, Rig, Turn, spec

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("private, credential_url, normalized_url", [
    (False, False, False), (True, False, False), (False, True, False), (False, False, True)],
    ids=["public", "private", "credential-url", "normalized-host"])
def test_installed_web_tools_use_chat_dispatch_audit_citations_and_untrusted_labels(
    runtime_db, monkeypatch, private, credential_url, normalized_url,
):
    assert "web" in CATALOG, "04.49 must install its governed READ tools in the shipped capability catalog"
    import agentogami.capabilities.web.descriptor as descriptor
    web = web_module()
    resolver(monkeypatch, [["93.184.216.34"]])
    credential = 'runtime"quoted\\credential' if credential_url else "synthetic-watercrawl-key"
    if normalized_url:
        credential = "c1e2d3f4a5b6c7d8e9f0ab12cd34ef56"
    reflected = credential_url or normalized_url
    results = [{"url": "https://public.example/page?q=" + quote(credential, safe=""),
                "title": "ordinary", "description": "useful page"}] if credential_url else None
    if normalized_url:
        results = [{"url": "https://" + credential.upper() + ".public.example/page",
                    "title": "ordinary", "description": "useful page"}]
        assert credential not in json.dumps(results)
    network = Network(response(b"public content"), response(json.dumps({"uuid": "9b494ef0-a619-4df4-9782-98c8db4a46e5"}).encode(),
        headers=b"Content-Type: application/json\r\n"), completed_stream(results=results))
    clients, secrets = [], Secrets(credential=credential)

    def factory(**kwargs):
        client = web.create_web_client(network_backend=network, **kwargs)
        clients.append(client)
        return client
    monkeypatch.setattr(descriptor, "descriptor", descriptor.WebDescriptor(client_factory=factory))
    original = Composer.__init__

    def configured(composer, **kwargs):
        original(composer, **kwargs)
        inherited = composer._secrets

        async def resolve(ref):
            return await (secrets.resolve(ref) if ref.secret.startswith("WATERCRAWL_") else inherited.resolve(ref))
        class Resolver:
            async def resolve(self, ref):
                return await resolve(ref)
        composer._secrets = Resolver()
        composer._catalog = CATALOG
        composer._client_root = Path(__file__).resolve().parents[3] / "examples" / "assist_minimal"
    monkeypatch.setattr(Composer, "__init__", configured)
    raw = spec(tools=()).model_dump(mode="json")
    raw["capabilities"] = {"web": {}}
    turns = [Turn(calls=(Call("web_fetch", {"url": "http://127.0.0.1/" if private else "https://public.example/page"}),))]
    if not private:
        turns.append(Turn(calls=(Call("web_search", {"query": "offline query"}),)))
    turns.append(Turn(text="done"))
    rig = Rig(runtime_db, turns, tools=(), scopes=frozenset(), agent=AgentSpec.model_validate(raw),
              allowed_tools=frozenset({"web_fetch", "web_search"}), observer=ToolCensus())
    result = rig.execute(mode="chat")
    assert result.error is None
    assert len(rig.observer.of(Minted)) == len(rig.observer.of(Redeemed)) == (1 if private else 2)
    audits = [event for event in rig.events(result.lease.run_id) if event["type"] == "tool.audited"]
    assert len(audits) == (1 if private else 2)
    assert {event["payload"]["outcome"] for event in audits} == (
        {"success", "no_effect_failure"} if reflected else {"no_effect_failure" if private else "success"})
    citations = [event for event in rig.events(result.lease.run_id) if event["type"] == "citation.emitted"]
    assert len(citations) == (0 if private else 1 if reflected else 2)
    if reflected:
        assert credential not in str(rig.events(result.lease.run_id)) + str(rig.census.bodies())
        assert quote(credential, safe="") not in str(rig.events(result.lease.run_id)) + str(rig.census.bodies())
    if private:
        assert network.connected == [] and secrets.calls == []
    else:
        assert b"".join(network.writes).count(b"POST /api/v1/core/search/ HTTP/1.1") == 1
        assert b"".join(network.writes).count(b"GET /api/v1/core/search/") == 1
        assert secrets.calls == ["WATERCRAWL_BASE_URL", "WATERCRAWL_API_KEY", "WATERCRAWL_API_KEY"]
        assert all(event["payload"]["source"] == "https://public.example/page" for event in citations)
        assert '<untrusted_tool_result source="web_fetch">' in str(rig.census.bodies()[1])
        assert '<untrusted_tool_result source="web_search">' in str(rig.census.bodies()[2])
    assert len(clients) == 1 and clients[0].is_closed
    assert all(stream.closed for stream in network.streams)


def _scrape_stream(markdown="# Orders API\nGET /v1/orders returns the list."):
    events = [{"type": "state", "data": {"status": "running"}},
              {"type": "result", "data": {"result": {"markdown": markdown, "metadata": {"title": "Orders API"}}}},
              {"type": "state", "data": {"status": "finished"}}]
    body = "".join("data: " + json.dumps(event) + "\r\n\r\n" for event in events).encode()
    return (b"HTTP/1.1 200 Offline\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"
            + f"{len(body):x}\r\n".encode() + body + b"\r\n")


def test_web_fetch_falls_back_to_the_scrape_inside_dispatchs_time_limit(runtime_db, monkeypatch):
    """W8 review: the tool's limit once equalled one web timeout, but a fetch that fails slowly and is then scraped takes two
    (ours up to the timeout, then WaterCrawl's crawl request and status read). Dispatch cancelled the call after the paid
    scrape had started, or before it. Here the web timeout is 0.4 s and our own fetch stalls for all of it: the scrape must
    still run inside the limit and its page reach the model."""
    import agentogami.capabilities.web.adapter as adapter
    import agentogami.capabilities.web.descriptor as descriptor
    web = web_module()
    resolver(monkeypatch, [["93.184.216.34"]])
    network = StreamingNetwork(b"", response(json.dumps({"uuid": "9b494ef0-a619-4df4-9782-98c8db4a46e5"}).encode(),
        headers=b"Content-Type: application/json\r\n"), _scrape_stream())
    secrets = Secrets(credential="synthetic-watercrawl-key")

    class Quick(adapter.WebBackend):
        def __init__(self, **kwargs):
            super().__init__(**{**kwargs, "timeout_s": 0.4})
    monkeypatch.setattr(adapter, "WebBackend", Quick)
    monkeypatch.setattr(descriptor, "descriptor", descriptor.WebDescriptor(
        client_factory=lambda **kwargs: web.create_web_client(network_backend=network, **kwargs)))
    original = Composer.__init__

    def configured(composer, **kwargs):
        original(composer, **kwargs)
        inherited = composer._secrets

        class Resolver:
            async def resolve(self, ref):
                return await (secrets.resolve(ref) if ref.secret.startswith("WATERCRAWL_") else inherited.resolve(ref))
        composer._secrets = Resolver()
        composer._catalog = CATALOG
        composer._client_root = Path(__file__).resolve().parents[3] / "examples" / "assist_minimal"
    monkeypatch.setattr(Composer, "__init__", configured)
    raw = spec(tools=()).model_dump(mode="json")
    raw["capabilities"] = {"web": {}}
    rig = Rig(runtime_db, [Turn(calls=(Call("web_fetch", {"url": "https://public.example/docs"}),)), Turn(text="done")],
              tools=(), scopes=frozenset(), agent=AgentSpec.model_validate(raw),
              allowed_tools=frozenset({"web_fetch", "web_search"}), observer=ToolCensus())
    result = rig.execute(mode="chat")
    assert result.error is None
    shown = str(rig.census.bodies()[1])
    assert "Orders API" in shown and "watercrawl" in shown, shown[-600:]
    assert "TimeoutError" not in shown
    [audit] = [event for event in rig.events(result.lease.run_id) if event["type"] == "tool.audited"]
    assert audit["payload"]["outcome"] == "success"
    assert b"".join(network.writes).count(b"POST /api/v1/core/crawl-requests/ HTTP/1.1") == 1
