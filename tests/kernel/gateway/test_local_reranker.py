"""The knowledge search's optional reranker (`AGENTOGAMI_RERANKER_URL`, `deploy/compose.local-reranker.yml`): every search of every
agent on the deployment asks it for the order of the passages it found, and keeps its own order when the reranker does not answer.

Attack-asserting: a reranker that is down, slow, refuses or answers nonsense never fails a search, and an address with a user, a
password or another scheme is refused at the start."""
from __future__ import annotations

import contextlib
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml

from agentogami.contracts import Secret, TenantScope
from agentogami.capabilities.knowledge.store import PgvectorRetriever, Readable
from agentogami.hosts.golive_service import reranker_line
from agentogami.hosts.knowledge_wiring import RERANKER_MODEL, reranker_at
from agentogami.kernel.gateway.build import ProviderModel
from agentogami.kernel.gateway.guard import _embedding_guarding
from agentogami.kernel.gateway.rerank import GovernedReranker, RerankPrices

REPO = Path(__file__).resolve().parents[3]
SIDECAR = REPO / "deploy" / "compose.local-reranker.yml"
SCOPE = TenantScope(client_id="c1", tenant_id="t1")


class Budget:
    def __init__(self):
        self.settled = []

    def scope_keys(self, identity):
        return ("run:r1",)

    async def admit(self, uow, attempt_id, scopes, bound, purpose, **kw):
        return SimpleNamespace(ok=True)

    async def remaining(self, uow, run_id):
        return SimpleNamespace(time_left_s=30.0)

    async def settle(self, uow, attempt_id, actual, *, usage=None, settled_zero=None):
        self.settled.append((actual.amount, usage, settled_zero))


def units(scope):
    return contextlib.nullcontext(SimpleNamespace(session=None))


def _order(run_async, handler, texts, top_n):
    from gateway_harness import run_deps
    budget, sent = Budget(), []

    def seen(request):
        sent.append(json.loads(request.content))
        return handler(request)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(seen)) as client:
            reranker = GovernedReranker(reranker_at({"AGENTOGAMI_RERANKER_URL": "http://reranker:7997/v1"}), budget=budget,
                                        units=units, prices=RerankPrices(), http_client=client, fallback_on_timeout=True)
            with _embedding_guarding(SimpleNamespace(deps=run_deps(), usage=SimpleNamespace(input_tokens=0, requests=0))):
                return await reranker.order("warranty", texts, top_n=top_n)
    return run_async(go()), sent, budget


def _answers(*rows):
    return lambda request: httpx.Response(200, json={"results": [{"index": index, "relevance_score": score} for index, score in rows],
                                                     "usage": {"total_tokens": 40}})


def test_the_reranker_gives_the_order_and_its_call_is_recorded():
    from agentogami.testing.db import run_async
    order, sent, budget = _order(run_async, _answers((2, .9), (0, .4)), ["a", "b", "c"], 2)
    assert order == (2, 0)
    assert sent == [{"model": RERANKER_MODEL, "query": "warranty", "documents": ["a", "b", "c"], "top_n": 2}]
    assert budget.settled == [(0, {"input_tokens": 40, "output_tokens": 0, "unit_count": 1}, None)]


def _down(request):
    raise httpx.ConnectError("no such host")


def _slow(request):
    raise httpx.ReadTimeout("slow")


@pytest.mark.parametrize("handler", [_down, _slow, lambda r: httpx.Response(503), lambda r: httpx.Response(401, text="secret words"),
                                     lambda r: httpx.Response(200, text="not json"), _answers((9, .9)), _answers((0, .9), (0, .8))])
def test_a_reranker_that_does_not_answer_leaves_the_searchs_own_order(handler, caplog):
    from agentogami.testing.db import run_async
    with caplog.at_level(logging.WARNING):
        order, sent, _ = _order(run_async, handler, ["a", "b", "c"], 2)
    assert order == (0, 1) and len(sent) == 1, "asked once, never again within the search"
    assert "secret words" not in caplog.text and "warranty" not in caplog.text


def test_a_short_answer_is_filled_up_in_the_searchs_own_order():
    from agentogami.testing.db import run_async
    order, _, _ = _order(run_async, _answers((2, .9)), ["a", "b", "c"], 3)
    assert order == (2, 0, 1)


# ---- the search -----------------------------------------------------------------------------------------------------------------

def _retriever(monkeypatch, order, events):
    class Reranker:
        async def order(self, query, texts, *, top_n):
            events.append(("rerank", query, tuple(texts), top_n))
            return order

    class Embedder:
        reranker = Reranker() if order is not None else None

        async def embed(self, texts):
            return ("vector",)

    rows = [({"chunk_id": f"c{i}", "text": f"passage {i}"}, 1 / (i + 1)) for i in range(12)]

    class Connection:
        async def execute(self, statement):
            return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: {"model_id": "m", "dimensions": 768}))

    @contextlib.asynccontextmanager
    async def connect():
        events.append("open")
        yield Connection()
        events.append("closed")

    found = PgvectorRetriever(SimpleNamespace(engine=SimpleNamespace(connect=connect)), index="manuals", embedder=Embedder(),
                              readable=Readable("w1", None))

    async def ranked(conn, index, values, query, asked, scope, top_k, only=None, keep=None):
        return rows[:keep or top_k], {row["chunk_id"]: row for row, _ in rows}
    monkeypatch.setattr(found, "_ranked", ranked)
    monkeypatch.setattr("agentogami.capabilities.knowledge.store._checked_vector", lambda vector, *a: vector)
    monkeypatch.setattr(found, "_passage", lambda row, score, address: (row["chunk_id"], score))

    async def addresses(conn, scope, index, rows, paths=None):
        return {}
    monkeypatch.setattr("agentogami.capabilities.knowledge.structured_read.passage_addresses", addresses)

    async def in_search(conn, scope, index, retriever, ordered, candidates):
        return tuple(row["chunk_id"] for row, _ in ordered), ()
    monkeypatch.setattr("agentogami.capabilities.knowledge.structured_read.found_passages", in_search)
    return found


def test_a_search_asks_the_reranker_about_four_times_the_passages_and_keeps_their_scores(monkeypatch):
    from agentogami.testing.db import run_async
    events = []
    found = run_async(_retriever(monkeypatch, (7, 0, 3), events).search("the warranty", scope=SCOPE, top_k=3))
    assert found == [("c7", 1 / 8), ("c0", 1.0), ("c3", 1 / 4)]
    [asked] = [event for event in events if event[0] == "rerank"]
    assert asked == ("rerank", "the warranty", tuple(f"passage {i}" for i in range(12)), 3)
    assert events[events.index(asked) - 1] == "closed", "a database connection waits for the reranker"


def test_a_search_narrowed_to_sources_is_reranked_too(monkeypatch):
    from agentogami.testing.db import run_async
    events = []
    found = run_async(_retriever(monkeypatch, (5, 1), events).search_in("the warranty", scope=SCOPE, top_k=2, sources=None))
    assert found.passages == ("c5", "c1")


def test_without_a_reranker_a_search_is_as_before(monkeypatch):
    from agentogami.testing.db import run_async
    events = []
    found = run_async(_retriever(monkeypatch, None, events).search("the warranty", scope=SCOPE, top_k=2))
    assert found == [("c0", 1.0), ("c1", .5)] and events == ["open", "closed", "open", "closed"]


# ---- the setting ----------------------------------------------------------------------------------------------------------------

def test_no_address_means_no_reranker():
    assert reranker_at({}) is None and reranker_at({"AGENTOGAMI_RERANKER_URL": " "}) is None
    assert reranker_line({}) == ""


@pytest.mark.parametrize("address", ["reranker:7997", "ftp://reranker/v1", "http://me:secret@reranker/v1", "http://reranker/v1?k=1",
                                     "http://reranker/v1\nOTHER=1"])
def test_an_address_that_is_no_plain_one_is_refused(address):
    with pytest.raises(ValueError, match="AGENTOGAMI_RERANKER_URL") as refused:
        reranker_at({"AGENTOGAMI_RERANKER_URL": address})
    assert "secret" not in str(refused.value)
    with pytest.raises(ValueError):
        reranker_line({"AGENTOGAMI_RERANKER_URL": address})


def test_the_sidecar_file_switches_it_on_for_the_app_and_for_live_agents():
    services = yaml.safe_load(SIDECAR.read_text(encoding="utf-8"))["services"]
    given = {name: services[name]["environment"]["AGENTOGAMI_RERANKER_URL"] for name in ("app", "golive")}
    assert given["app"] == given["golive"]
    provider = reranker_at({"AGENTOGAMI_RERANKER_URL": given["app"]})
    assert isinstance(provider, ProviderModel) and isinstance(provider.api_key, Secret)
    assert provider.base_url == "http://reranker:7997/v1" and provider.model_name in services["reranker"]["command"]
    assert "models" in services["reranker"]["networks"] and not services["reranker"].get("ports")
    assert services["golive"]["environment"]["AGENTOGAMI_GOLIVE_NETWORK"] == "${COMPOSE_PROJECT_NAME}_models"
    assert reranker_line({"AGENTOGAMI_RERANKER_URL": given["golive"]}) == f"AGENTOGAMI_RERANKER_URL={given['golive']}\n"
