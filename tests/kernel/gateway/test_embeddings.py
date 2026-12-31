"""T04.83: real durable admission before each offline embedding request."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from gateway_harness import FAKE_KEY, gateway, run_deps
from budget_harness import RecordingEmit, make_budget
from pydantic_ai import RunContext
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models import ModelRequestContext, ModelRequestParameters
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.usage import RunUsage
from sqlalchemy import text

from agentogami.contracts import (Cancelled, Cost, GovernanceBypass, LimitReached, LimitReason, NotFound, Secret,
                                StaleGeneration)
from agentogami.kernel.gateway import ModelGuard, ProviderModel
from agentogami.kernel.gateway.pricing import Prices
from agentogami.kernel.state import SqlUnitOfWorkFactory


def embedding_api():
    import agentogami.kernel.gateway as api
    assert hasattr(api, "build_embedder"), "04.83 needs a gateway-owned, admitted embedding role"
    return api


async def guarded_embedding(gw, run, embedder, inputs, *, deps=None, as_tool=False):
    ctx = RunContext(deps=deps or run_deps(run), model=gw.model, usage=RunUsage(), run_id=run.run_id)
    result = []

    async def handler(_request):
        result.extend(await embedder.embed(inputs))
        return ModelResponse(parts=[TextPart("finished")])

    guard = ModelGuard(gw.ledger, gw.model)
    if as_tool:
        ctx.tool_name, ctx.tool_call_id = "search", "embedding-search"
        await guard.wrap_tool_execute(ctx, call=ToolCallPart("search", {}, ctx.tool_call_id),
            tool_def=ToolDefinition(name="search"), args={}, handler=handler)
    else:
        await guard.wrap_model_request(ctx, request_context=ModelRequestContext(
            model=gw.model, messages=[], model_settings=None, model_request_parameters=ModelRequestParameters()),
            handler=handler)
    return result, ctx.usage


@pytest.mark.postgres
@pytest.mark.parametrize("mode", ["success", "exhausted", "provider-error"])
def test_embedding_calls_governed_and_budgeted(gateway_db, mode):
    api = embedding_api()
    run = gateway_db.seed_run(spend=0 if mode == "exhausted" else 10_000_000)
    sends, held = [], []

    async def go(engine):
        async def answer(request):
            sends.append(request)
            async with engine.connect() as connection:
                rows = await connection.execute(text("SELECT attempt_id, status, held, actual, role, model "
                    "FROM reservations WHERE run_id=:run"), {"run": run.run_id})
                held.extend(dict(row._mapping) for row in rows)
            if mode == "provider-error":
                return httpx.Response(400, json={"error": {"message": FAKE_KEY}})   # Not transient, so one attempt
            return httpx.Response(200, json={"object": "list", "model": "embed-test", "data": [
                {"object": "embedding", "index": 0, "embedding": [0.1, 0.2, 0.3]}],
                "usage": {"prompt_tokens": 7, "total_tokens": 7}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            units = SqlUnitOfWorkFactory(engine)
            gw = gateway("openai", [], units)
            embedder = api.build_embedder(ProviderModel(wire="openai", base_url="https://embedding.test/v1",
                model_name="embed-test", api_key=Secret(FAKE_KEY), max_output_tokens=1, window=8192),
                budget=make_budget(RecordingEmit()), units=units,
                prices=Prices(currency="USD", input=2_000_000, output=0, cache_read=0, cache_write=0),
                http_client=client)
            if mode == "exhausted":
                with pytest.raises(LimitReached):
                    await guarded_embedding(gw, run, embedder, ["hello"])
            elif mode == "provider-error":
                with pytest.raises(api.EmbeddingRefused) as refused:
                    await guarded_embedding(gw, run, embedder, ["hello"])
                assert FAKE_KEY not in str(refused.value)
            else:
                vectors, usage = await guarded_embedding(gw, run, embedder, ["hello"])
                [vector] = vectors
                assert (vector.model_id, vector.dimensions, vector.vector) == (
                    "embed-test", 3, (0.1, 0.2, 0.3))
                assert usage.input_tokens == 7
                assert usage.output_tokens == 0
    gateway_db.run(go)
    rows = gateway_db.reservations(run)
    if mode == "exhausted":
        assert sends == rows == []
    else:
        [request], [before], [after] = sends, held, rows
        assert request.url.path == "/v1/embeddings"
        assert json.loads(request.content)["input"] == ["hello"]
        assert request.headers["x-agentogami-attempt-id"] == before["attempt_id"] == after["attempt_id"]
        assert before["status"] == "held" and before["held"] > 0 and before["actual"] is None
        assert (before["role"], before["model"]) == ("embedding", "embed-test")
        if mode == "success":
            assert (after["status"], after["held"], after["actual"]) == ("settled", 0, 14)
            assert gateway_db.root_row(run)["settled"] == 14
        else:
            assert (after["status"], after["actual"]) == ("held", None)
            assert after["held"] == before["held"]
        # W5 F3: an embedding spends money but is not a model request, so it leaves the run's request count alone.
        assert gateway_db.root_row(run)["model_requests"] == 0


def embedder_for(api, units, client, *, changes=None, dimensions=None, emit=None):
    provider = ProviderModel(**{**dict(wire="openai", base_url="https://embedding.test/v1",
        model_name="embed-test", api_key=Secret(FAKE_KEY), max_output_tokens=1, window=8192), **(changes or {})})
    return api.build_embedder(provider, budget=make_budget(emit or RecordingEmit()), units=units,
        prices=Prices(currency="USD", input=2_000_000, output=0, cache_read=0, cache_write=0),
        http_client=client, dimensions=dimensions)


def vector_reply(inputs, **changes):
    return {**{"object": "list", "model": "embed-test", "data": [
        {"object": "embedding", "index": index, "embedding": [float(text.split()[-1]), 0.2, 0.3]}
        for index, text in reversed(list(enumerate(inputs)))],
        "usage": {"prompt_tokens": len(inputs) * 7, "total_tokens": len(inputs) * 7}}, **changes}


@pytest.mark.postgres
@pytest.mark.parametrize("selectable", [True, False])
def test_embedding_declared_dimension_selection_payload_and_mismatch_refusal(gateway_db, selectable):
    api, requests = embedding_api(), []
    run = gateway_db.seed_run()

    async def go(engine):
        def answer(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={"object": "list", "model": "embed-test", "data": [
                {"object": "embedding", "index": 0, "embedding": [0.1] * 1024}],
                "usage": {"prompt_tokens": 7, "total_tokens": 7}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            units = SqlUnitOfWorkFactory(engine)
            provider = ProviderModel(wire="openai", base_url="https://embedding.test/v1",
                model_name="embed-test", api_key=Secret(FAKE_KEY), max_output_tokens=1)
            embedder = api.build_embedder(provider, budget=make_budget(RecordingEmit()), units=units,
                prices=Prices(currency="USD", input=2_000_000, output=0, cache_read=0, cache_write=0),
                http_client=client, dimensions=None if selectable else 768, dimensions_supported=selectable)
            with pytest.raises(api.EmbeddingRefused):
                await guarded_embedding(gateway("openai", [], units), run, embedder, ["chunk 1"])
            if selectable:
                with pytest.raises(ValueError, match="1536"):
                    api.build_embedder(provider, budget=make_budget(RecordingEmit()), units=units,
                        prices=Prices(currency="USD", input=0, output=0, cache_read=0, cache_write=0),
                        dimensions=768, dimensions_supported=True)
    gateway_db.run(go)
    assert len(requests) == 1
    if selectable:
        assert requests[0]["dimensions"] == 1536
    else:
        assert "dimensions" not in requests[0]
    assert gateway_db.reservations(run)[0]["actual"] == 14


@pytest.mark.postgres
def test_embeddings_do_not_use_the_runs_model_request_allowance_but_still_spend_its_money(gateway_db):
    """W5 F3 (the big site's ingest stopped after about 49 pages): every embedding batch was a `main` model request on the run's
    request cap (50 on the brain). A run allowed ONE model request embeds three batches; the money cap and the metering stay:
    each batch is still held, settled at its actual cost and counted in `settled`. Plant: the old `model_requests == 3`."""
    api, run = embedding_api(), gateway_db.seed_run(model_requests=1)

    async def go(engine):
        async def answer(request):
            return httpx.Response(200, json=vector_reply(json.loads(request.content)["input"]))
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            units = SqlUnitOfWorkFactory(engine)
            vectors, _ = await guarded_embedding(gateway("openai", [], units), run,
                                                 embedder_for(api, units, client), [f"chunk {i}" for i in range(201)])
            assert len(vectors) == 201
    gateway_db.run(go)
    root = gateway_db.root_row(run)
    assert (root["model_requests"], root["settled"], root["held"]) == (0, 201 * 14, 0)
    assert [(row["status"], row["purpose"]) for row in gateway_db.reservations(run)] == [("settled", "main")] * 3


@pytest.mark.postgres
def test_embedding_batch_limit_order_key_rotation_and_durable_usage(gateway_db):
    api, requests, keys = embedding_api(), [], []
    run = gateway_db.seed_run()

    async def go(engine):
        async def key():
            keys.append(len(keys))
            return Secret("synthetic-rotating-" + str(keys[-1]))

        async def answer(request):
            inputs = json.loads(request.content)["input"]
            assert len(inputs) <= 100, "every physical embedding request must be a batch of at most 100"
            requests.append(request)
            async with engine.connect() as connection:
                row = (await connection.execute(text("SELECT status FROM reservations WHERE attempt_id=:attempt"),
                    {"attempt": request.headers["x-agentogami-attempt-id"]})).scalar_one()
                assert row == "held"
            return httpx.Response(200, json=vector_reply(inputs))

        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            units = SqlUnitOfWorkFactory(engine)
            embedder = embedder_for(api, units, client, changes={"key_source": key})
            vectors, usage = await guarded_embedding(gateway("openai", [], units), run, embedder,
                                                     [f"chunk {index}" for index in range(201)])
            assert [vector.vector[0] for vector in vectors] == list(range(201))
            assert {(vector.model_id, vector.dimensions) for vector in vectors} == {("embed-test", 3)}
            assert (usage.input_tokens, usage.requests) == (201 * 7, 3)
            assert not client.is_closed
    gateway_db.run(go)
    assert [len(json.loads(request.content)["input"]) for request in requests] == [100, 100, 1]
    assert [request.headers["authorization"] for request in requests] == [
        f"Bearer synthetic-rotating-{index}" for index in range(3)]
    assert keys == [0, 1, 2]
    rows = gateway_db.reservations(run)
    assert len({row["attempt_id"] for row in rows}) == 3
    assert sum(row["actual"] for row in rows) == 201 * 14
    settled = [event for event in gateway_db.events(run) if event["type"] == "attempt.settled"]
    assert [event["payload"]["usage"] for event in settled] == [
        {"input_tokens": count * 7, "output_tokens": 0} for count in (100, 100, 1)]


@pytest.mark.postgres
def test_embedding_requests_are_split_so_none_exceeds_the_provider_window(gateway_db):
    """P64 (G6 run 1, shop.example.com): one long page is up to 100 chunks of ~400 tokens, which one request
    cannot carry in a 8192-token window. embed() splits the batch; every request fits, order is kept."""
    from agentogami.kernel.events.estimate import estimate_tokens_rough
    from agentogami.kernel.gateway.model import FRAMING_TOKENS
    api, requests = embedding_api(), []
    run = gateway_db.seed_run()
    texts = [f"{'سلام دنیا ' * 80}chunk {index}" for index in range(60)]    # ~1.6 KB of Persian each

    async def go(engine):
        def answer(request):
            requests.append(json.loads(request.content)["input"])
            return httpx.Response(200, json=vector_reply(requests[-1]))
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            units = SqlUnitOfWorkFactory(engine)
            embedder = embedder_for(api, units, client)
            vectors, _ = await guarded_embedding(gateway("openai", [], units), run, embedder, texts)
            assert [vector.vector[0] for vector in vectors] == list(range(60))
    gateway_db.run(go)
    assert len(requests) > 1 and [text for request in requests for text in request] == texts
    for request in requests:
        assert sum(estimate_tokens_rough(text) for text in request) + FRAMING_TOKENS <= 8192, len(request)
    assert len({row["attempt_id"] for row in gateway_db.reservations(run)}) == len(requests)


@pytest.mark.postgres
def test_embedding_one_input_above_the_window_is_still_refused_before_any_request(gateway_db):
    """The window check stays the hard guard: a single input no split can fit sends nothing."""
    api, requests = embedding_api(), []
    run = gateway_db.seed_run()

    async def go(engine):
        def answer(request):
            requests.append(request)
            return httpx.Response(200, json=vector_reply(json.loads(request.content)["input"]))
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            units = SqlUnitOfWorkFactory(engine)
            embedder = embedder_for(api, units, client, changes={"window": 1500})
            with pytest.raises(LimitReached) as refused:
                await guarded_embedding(gateway("openai", [], units), run, embedder, ["word " * 400 + "2"])
            assert refused.value.reason.value == "context"
    gateway_db.run(go)
    assert requests == []


@pytest.mark.postgres
@pytest.mark.parametrize("problem", ["missing-usage", "negative-usage", "bool-usage", "duplicate-index",
                                    "mixed-dimensions", "wrong-model", "nonfinite"])
def test_embedding_response_identity_and_usage_fail_closed(gateway_db, problem):
    api, requests = embedding_api(), []
    run = gateway_db.seed_run()

    async def go(engine):
        def answer(request):
            requests.append(request)
            body = vector_reply(["chunk 1", "chunk 2"])
            if problem == "missing-usage":
                body.pop("usage")
            elif problem in ("negative-usage", "bool-usage"):
                body["usage"] = {"prompt_tokens": -1 if problem == "negative-usage" else True, "total_tokens": 14}
            elif problem == "duplicate-index":
                body["data"][0]["index"] = 0
            elif problem == "mixed-dimensions":
                body["data"][0]["embedding"] = [0.1]
            elif problem == "wrong-model":
                body["model"] = "another-model"
            elif problem == "nonfinite":
                # Deliberately invalid wire JSON, bypass httpx's finite encoder.
                return httpx.Response(200, content=json.dumps(body).replace("0.2", "NaN"),
                                      headers={"content-type": "application/json"})
            return httpx.Response(200, json=body)
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            units = SqlUnitOfWorkFactory(engine)
            with pytest.raises(api.EmbeddingRefused):
                await guarded_embedding(gateway("openai", [], units), run,
                    embedder_for(api, units, client), ["chunk 1", "chunk 2"])
    gateway_db.run(go)
    assert len(requests) == 1
    [row] = gateway_db.reservations(run)
    if problem.endswith("usage"):
        assert row["status"] == "held" and row["held"] > 0 and row["actual"] is None
    else:
        assert row["status"] == "settled" and row["actual"] == 28


@pytest.mark.postgres
@pytest.mark.parametrize("fence", ["cancel", "generation", "tenant"])
def test_embedding_current_run_fence_refuses_before_transport(gateway_db, fence):
    api, requests = embedding_api(), []
    run = gateway_db.seed_run(cancel_requested=fence == "cancel")

    async def go(engine):
        def answer(request):
            requests.append(request)
            return httpx.Response(200, json=vector_reply(["chunk 1"]))
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            units = SqlUnitOfWorkFactory(engine)
            deps = run_deps(run, generation=2 if fence == "generation" else 1)
            if fence == "tenant":
                principal = deps.identity.principal.model_copy(update={"tenant_id": "another-tenant"})
                deps = deps.model_copy(update={"identity": deps.identity.model_copy(update={"principal": principal})})
            expected = {"cancel": Cancelled, "generation": StaleGeneration, "tenant": NotFound}[fence]
            with pytest.raises(expected):
                await guarded_embedding(gateway("openai", [], units), run,
                    embedder_for(api, units, client), ["chunk 1"], deps=deps)
    gateway_db.run(go)
    assert requests == gateway_db.reservations(run) == []


@pytest.mark.postgres
def test_embedding_tool_context_is_owned_and_revoked_after_handler(gateway_db):
    api, requests = embedding_api(), []
    run = gateway_db.seed_run()

    async def go(engine):
        def answer(request):
            requests.append(request)
            return httpx.Response(200, json=vector_reply(["chunk 1"]))
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            units = SqlUnitOfWorkFactory(engine)
            embedder = embedder_for(api, units, client)
            with pytest.raises(GovernanceBypass):
                await embedder.embed(["chunk 1"])
            vectors, _ = await guarded_embedding(gateway("openai", [], units), run, embedder,
                                                ["chunk 1"], as_tool=True)
            assert len(vectors) == 1
            with pytest.raises(GovernanceBypass):
                await embedder.embed(["chunk 1"])
    gateway_db.run(go)
    assert len(requests) == 1


@pytest.mark.postgres
def test_embedding_settlement_usage_is_atomic_and_recorded_once(gateway_db):
    api = embedding_api()
    run = gateway_db.seed_run()
    emit = RecordingEmit()

    async def go(engine):
        def answer(_request):
            emit.fail_flush = True
            return httpx.Response(200, json=vector_reply(["chunk 1"]))
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            units = SqlUnitOfWorkFactory(engine)
            embedder = embedder_for(api, units, client, emit=emit)
            with pytest.raises(api.EmbeddingRefused):
                await guarded_embedding(gateway("openai", [], units), run, embedder, ["chunk 1"])
    gateway_db.run(go)
    [before] = gateway_db.reservations(run)
    assert before["status"] == "held" and before["actual"] is None
    assert all(event["type"] != "attempt.settled" for event in gateway_db.events(run))
    emit.fail_flush = False
    budget = make_budget(emit)
    usage = {"input_tokens": 7, "output_tokens": 0}

    async def settle(uow):
        # Unknown cost never releases or creates a partial usage event.
        await budget.settle(uow, before["attempt_id"], None, usage=usage)
    gateway_db.in_uow(settle)
    assert gateway_db.reservations(run)[0]["status"] == "held"

    async def settle_twice(uow):
        await budget.settle(uow, before["attempt_id"], Cost(amount=14, currency="USD"), usage=usage)
        await budget.settle(uow, before["attempt_id"], Cost(amount=14, currency="USD"), usage=usage)
    gateway_db.in_uow(settle_twice)
    settled = [event for event in gateway_db.events(run) if event["type"] == "attempt.settled"]
    assert len(settled) == 1 and settled[0]["payload"]["usage"] == usage
    assert gateway_db.root_row(run)["settled"] == 14


@pytest.mark.postgres
@pytest.mark.parametrize("handler_exits", [False, True], ids=["alive", "expired"])
@pytest.mark.parametrize("as_tool", [False, True], ids=["model", "tool"])
def test_embedding_authority_lifetime_is_rechecked_after_blocked_admission(gateway_db, handler_exits, as_tool):
    """A copied task cannot send after its originating guard handler has returned."""
    api, requests = embedding_api(), []
    run = gateway_db.seed_run()

    async def go(engine):
        admitted, resume = asyncio.Event(), asyncio.Event()

        class PausingEmit(RecordingEmit):
            def __call__(self, uow, draft):
                super().__call__(uow, draft)
                if draft.type.value == "attempt.admitted":
                    async def pause():
                        admitted.set()
                        await resume.wait()
                    uow.before_commit(pause)

        def answer(request):
            requests.append(request)
            return httpx.Response(200, json=vector_reply(["chunk 1"]))

        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            units = SqlUnitOfWorkFactory(engine)
            gw = gateway("openai", [], units)
            embedder = embedder_for(api, units, client, emit=PausingEmit())
            ctx = RunContext(deps=run_deps(run), model=gw.model, usage=RunUsage(), run_id=run.run_id)
            pending = []

            async def handler(_request):
                pending.append(asyncio.create_task(embedder.embed(["chunk 1"])))
                await asyncio.wait_for(admitted.wait(), 5)
                if not handler_exits:
                    resume.set()
                    vectors = await asyncio.wait_for(pending[0], 15)
                    assert len(vectors) == 1
                return ModelResponse(parts=[TextPart("finished")])

            try:
                guard = ModelGuard(gw.ledger, gw.model)
                if as_tool:
                    await guard.wrap_tool_execute(ctx, call=ToolCallPart("search", {}, "lifetime"),
                        tool_def=ToolDefinition(name="search"), args={}, handler=handler)
                else:
                    await guard.wrap_model_request(ctx,
                        request_context=ModelRequestContext(model=gw.model, messages=[], model_settings=None,
                            model_request_parameters=ModelRequestParameters()), handler=handler)
                if handler_exits:
                    resume.set()
                    outcome = (await asyncio.wait_for(asyncio.gather(pending[0], return_exceptions=True), 15))[0]
                    assert requests == [], "expired copied authority must send zero HTTP requests"
                    assert isinstance(outcome, GovernanceBypass), outcome
            finally:
                resume.set()
                for task in pending:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)

    gateway_db.run(go)
    [reservation] = gateway_db.reservations(run)
    if handler_exits:
        assert reservation["status"] == "held" and reservation["actual"] is None
        assert [event["type"] for event in gateway_db.events(run)] == ["attempt.admitted"]
    else:
        assert len(requests) == 1
        assert reservation["status"] == "settled" and reservation["actual"] == 14


@pytest.mark.postgres
def test_embedding_received_response_settles_after_handler_authority_expires(gateway_db):
    """Revocation blocks unsent work; it must not erase a received response's cost."""
    api, requests = embedding_api(), []
    run = gateway_db.seed_run()

    async def go(engine):
        sent, respond = asyncio.Event(), asyncio.Event()

        async def answer(request):
            requests.append(request)
            sent.set()
            await respond.wait()
            return httpx.Response(200, json=vector_reply(["chunk 1"]))

        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            units = SqlUnitOfWorkFactory(engine)
            gw = gateway("openai", [], units)
            embedder = embedder_for(api, units, client)
            ctx = RunContext(deps=run_deps(run), model=gw.model, usage=RunUsage(), run_id=run.run_id)
            pending = []

            async def handler(_request):
                pending.append(asyncio.create_task(embedder.embed(["chunk 1"])))
                await asyncio.wait_for(sent.wait(), 5)
                return ModelResponse(parts=[TextPart("finished")])

            try:
                await ModelGuard(gw.ledger, gw.model).wrap_model_request(ctx,
                    request_context=ModelRequestContext(model=gw.model, messages=[], model_settings=None,
                        model_request_parameters=ModelRequestParameters()), handler=handler)
                respond.set()
                vectors = await asyncio.wait_for(pending[0], 15)
                assert len(vectors) == 1
                assert (ctx.usage.input_tokens, ctx.usage.requests) == (7, 1)
            finally:
                respond.set()
                for task in pending:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)

    gateway_db.run(go)
    assert len(requests) == 1
    [reservation] = gateway_db.reservations(run)
    assert (reservation["status"], reservation["actual"], reservation["held"]) == ("settled", 14, 0)
    settled = [event for event in gateway_db.events(run) if event["type"] == "attempt.settled"]
    assert len(settled) == 1 and settled[0]["payload"]["usage"] == {"input_tokens": 7, "output_tokens": 0}


# -- (P2): a gateway may answer a vendor-prefixed model with its un-prefixed name -------------------------------------

@pytest.mark.parametrize("configured, answered, accepted", [
    ("openai/text-embedding-3-small", "openai/text-embedding-3-small", True),
    ("openai/text-embedding-3-small", "text-embedding-3-small", True),       # OpenRouter's answer
    ("openai/text-embedding-3-small", "text-embedding-3-large", False),
    ("openai/text-embedding-3-small", "other/text-embedding-3-small", False),
    ("openai/text-embedding-3-small", "openai", False),
    ("openai/text-embedding-3-small", None, False),
    ("embed-test", "embed-test", True),
    ("embed-test", "test", False),
    ("a/b/c", "b/c", True), ("a/b/c", "c", False),                           # one leading vendor only
    # Baai/bge-m3 through OpenRouter. Observed live: OpenRouter answers "parasail-bge-m3" (the upstream host's name). The configured slug, the
    # un-prefixed name, the Hugging Face spelling (vendor in capitals) and a host-prefixed alias are the same model; anything else is not.
    ("baai/bge-m3", "baai/bge-m3", True),
    ("baai/bge-m3", "bge-m3", True),
    ("baai/bge-m3", "BAAI/bge-m3", True),
    ("baai/bge-m3", "BAAI/BGE-M3", True),                                    # the last segment is compared without case (review)
    ("baai/bge-m3", "baai/bge-m3-unsupervised", False),
    ("baai/bge-m3", "parasail-bge-m3", True),                                # observed live on OpenRouter (review)
    ("baai/bge-m3", "PARASAIL-BGE-M3", True),                                # the allowlist is case-insensitive
    ("baai/bge-m3", "finetuned-bge-m3", False), ("baai/bge-m3", "evil/x-bge-m3", False), ("baai/bge-m3", "-bge-m3", False),
    ("baai/bge-m3", "deepinfra-bge-m3", False), ("baai/bge-m3", "parasail/bge-m3", False),   # an explicit list, not a pattern
    ("baai/bge-m3", "bge-m3-large", False), ("baai/bge-m3", "bge-m2", False), ("baai/bge-m3", "xbge-m3", False),
    ("baai/bge-m3", "parasail-bge-m3x", False), ("baai/bge-m3", "text-embedding-3-small", False), ("baai/bge-m3", "", False),
    ("openai/text-embedding-3-small", "parasail-text-embedding-3-small", False),   # the closed model's rule is unchanged
    ("baai/bge-m3", "bge-large-en", False),
    ("openai/text-embedding-3-small", "OpenAI/text-embedding-3-large", False),
])
def test_the_answered_model_is_the_configured_one_or_its_unprefixed_alias(configured, answered, accepted):
    from agentogami.kernel.gateway.embeddings import answered_model_matches
    assert answered_model_matches(configured, answered) is accepted


@pytest.mark.postgres
@pytest.mark.parametrize("answered, accepted", [("text-embedding-3-small", True), ("text-embedding-3-large", False)])
def test_governed_embedder_accepts_the_unprefixed_alias_and_refuses_another_model(gateway_db, answered, accepted):
    api, run = embedding_api(), gateway_db.seed_run()

    async def go(engine):
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=vector_reply(json.loads(request.content)["input"], model=answered)))) as client:
            units = SqlUnitOfWorkFactory(engine)
            embedder = embedder_for(api, units, client, changes={"model_name": "openai/text-embedding-3-small"})
            if accepted:
                vectors, _ = await guarded_embedding(gateway("openai", [], units), run, embedder, ["chunk 1", "chunk 2"])
                assert {vector.model_id for vector in vectors} == {"openai/text-embedding-3-small"}, "the index keeps the configured name"
            else:
                with pytest.raises(api.EmbeddingRefused):
                    await guarded_embedding(gateway("openai", [], units), run, embedder, ["chunk 1", "chunk 2"])
    gateway_db.run(go)


@pytest.mark.postgres
@pytest.mark.parametrize("answered", ["baai/bge-m3", "bge-m3", "BAAI/bge-m3", "parasail-bge-m3"])
def test_bge_m3_is_asked_without_dimensions_metered_at_its_own_price_and_keeps_its_configured_name(gateway_db, answered):
    """Bge-m3 has one fixed size (1,024), so its route declares no dimension selection and the request carries no
    `dimensions`; its attempt is admitted, recorded and settled at its own price row (USD 0.01 per 1M input tokens, 10,000
    micro-units), and every vector carries the configured name the index is pinned to, whatever spelling the route answered."""
    api, run, requests = embedding_api(), gateway_db.seed_run(), []

    async def go(engine):
        def answer(request):
            body = json.loads(request.content)
            requests.append(body)
            return httpx.Response(200, json={"object": "list", "model": answered, "data": [
                {"object": "embedding", "index": n, "embedding": [0.5] * 1024} for n in range(len(body["input"]))],
                "usage": {"prompt_tokens": 100, "total_tokens": 100}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            units = SqlUnitOfWorkFactory(engine)
            provider = ProviderModel(wire="openai", base_url="https://openrouter.test/api/v1", model_name="baai/bge-m3",
                                     api_key=Secret(FAKE_KEY), max_output_tokens=1, window=8194)
            embedder = api.build_embedder(provider, budget=make_budget(RecordingEmit()), units=units,
                prices=Prices(currency="USD", input=10_000, output=0, cache_read=0, cache_write=0), http_client=client)
            vectors, _ = await guarded_embedding(gateway("openai", [], units), run, embedder, ["فصل اول", "chapter two"])
            assert [(vector.model_id, vector.dimensions) for vector in vectors] == [("baai/bge-m3", 1024)] * 2
    gateway_db.run(go)
    [request] = requests
    assert request["model"] == "baai/bge-m3" and "dimensions" not in request
    [reservation] = gateway_db.reservations(run)
    # 100 tokens at 10,000 micro-units per million is 1 micro-unit: settled, never left as a hold.
    assert (reservation["status"], reservation["actual"], reservation["held"]) == ("settled", 1, 0)
    assert reservation["model"] == "baai/bge-m3" and reservation["role"] == "embedding"
    settled = [event for event in gateway_db.events(run) if event["type"] == "attempt.settled"]
    assert len(settled) == 1 and settled[0]["payload"]["usage"] == {"input_tokens": 100, "output_tokens": 0}


# Eight parallel ingests, and one 429 from OpenRouter failed a whole
# document after its earlier batches were paid for, and left that attempt's hold for good. ------------------------------------
RATE_LIMITED = {"error": {"code": 429, "message": "Rate limit exceeded"}}


@pytest.fixture
def slept(monkeypatch):
    """The embedder's backoff, recorded; the tests never really wait."""
    from agentogami.kernel.gateway import embeddings
    waits = []

    async def wait(seconds):
        waits.append(seconds)
    monkeypatch.setattr(embeddings, "_sleep", wait)
    return waits


class AsIngest:
    """An embedder as a knowledge job calls it, under its attempt receipt (`hosts/knowledge.py`); without one, it is a search."""

    def __init__(self, embedder):
        self.embedder = embedder

    async def embed(self, texts):
        from agentogami.kernel.gateway.embeddings import _collect_embedding_attempts
        with _collect_embedding_attempts():
            return await self.embedder.embed(texts)


def embed_scripted(gateway_db, run, answers, *, changes=None, ingest=True, inputs=("text 1",)):
    """One embed against replies in order, each (status, headers) or an exception to raise. Returns (vectors or the refusal, the
    attempt ids sent). A knowledge job by default."""
    api, sends, out = embedding_api(), [], {}

    async def go(engine):
        replies = iter(answers)

        def answer(request):
            sends.append(request.headers["x-agentogami-attempt-id"])
            status, headers = next(replies)
            if isinstance(status, type) and issubclass(status, Exception):
                raise status("synthetic", request=request)
            if status == 200:
                return httpx.Response(200, json=vector_reply(json.loads(request.content)["input"]))
            return httpx.Response(status, headers=headers, json=RATE_LIMITED if status == 429 else {"error": {"message": "no"}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            units = SqlUnitOfWorkFactory(engine)
            gw = gateway("openai", [], units)
            embedder = embedder_for(api, units, client, changes=changes)
            try:
                out["vectors"], out["usage"] = await guarded_embedding(gw, run, AsIngest(embedder) if ingest else embedder, list(inputs))
            except api.EmbeddingRefused as refused:
                out["refused"] = refused
    gateway_db.run(go)
    return out, sends


def by_attempt(gateway_db, run, sends):
    rows = {row["attempt_id"]: row for row in gateway_db.reservations(run)}
    assert len(rows) == len(sends) == len(set(sends)), "each try is a new attempt with its own id and admission"
    return [rows[attempt] for attempt in sends]


@pytest.mark.postgres
def test_a_429_is_retried_as_new_attempts_and_no_hold_stays(gateway_db, slept):
    """I2, design 7.2 step 6: the same batch again, each try a new attempt admitted `retry` with a fresh id. A 429 is a refusal that
    was never served, so it settles at zero and only the answered try costs anything."""
    run = gateway_db.seed_run()
    out, sends = embed_scripted(gateway_db, run, [(429, {}), (429, {}), (200, {})])
    assert len(out["vectors"]) == 1 and out["usage"].input_tokens == 7
    rows = by_attempt(gateway_db, run, sends)
    assert [row["purpose"] for row in rows] == ["main", "retry", "retry"]
    assert [(row["status"], row["held"], row["actual"]) for row in rows] == [("settled", 0, 0), ("settled", 0, 0), ("settled", 0, 14)]
    reasons = {event["attempt_id"]: event["payload"].get("settled_zero") for event in gateway_db.events(run) if event["type"] == "attempt.settled"}
    assert [reasons[attempt] for attempt in sends] == ["rate_limited", "rate_limited", None], "review 3: the zero says why"
    assert gateway_db.root_row(run)["settled"] == 14
    assert gateway_db.root_row(run)["model_requests"] == 0, "a retried embedding is still not a model request"
    assert len(slept) == 2 and 1 <= slept[0] <= 1.5 and 2 <= slept[1] <= 3, slept


@pytest.mark.postgres
def test_a_429_that_never_clears_fails_after_five_tries_with_no_hold_left(gateway_db, slept):
    run = gateway_db.seed_run()
    out, sends = embed_scripted(gateway_db, run, [(429, {})] * 9)
    assert "Rate limit" not in str(out["refused"]) and "vectors" not in out
    rows = by_attempt(gateway_db, run, sends)
    assert len(rows) == 5, "the retries are bounded"
    assert {(row["status"], row["held"], row["actual"]) for row in rows} == {("settled", 0, 0)}, "no reservation stays held"
    assert len(slept) == 4


@pytest.mark.postgres
def test_the_providers_retry_after_is_the_wait(gateway_db, slept):
    run = gateway_db.seed_run()
    out, sends = embed_scripted(gateway_db, run, [(429, {"Retry-After": "3"}), (200, {})])
    assert len(sends) == 2 and len(out["vectors"]) == 1 and slept == [3.0]


@pytest.mark.postgres
def test_a_retry_after_longer_than_one_wait_may_be_is_not_waited_out(gateway_db, slept):
    """The tool's own bound would cut the wait: it ends now, saying what failed. The refusal is still settled."""
    run = gateway_db.seed_run()
    out, sends = embed_scripted(gateway_db, run, [(429, {"Retry-After": "120"}), (200, {})])
    assert "refused" in out and len(sends) == 1 and slept == []
    assert by_attempt(gateway_db, run, sends)[0]["held"] == 0


@pytest.mark.postgres
def test_the_job_may_not_wait_more_than_180_s_in_all_across_its_batches(gateway_db, slept):
    """Review 1: three batches with Retry-After 60 waited 720 s, and dispatch's 600 s bound then cancels and records an uncertain
    write. The second batch's first wait would pass 180 s, so the document fails the normal way, in time."""
    run = gateway_db.seed_run()
    limited = (429, {"Retry-After": "60"})
    out, sends = embed_scripted(gateway_db, run, [limited, limited, limited, (200, {}), limited, (200, {})],
                                inputs=tuple(f"text {n}" for n in range(101)))
    assert "refused" in out and len(sends) == 5, "batch 1: three waits; batch 2: refused before a fourth"
    assert slept == [60.0, 60.0, 60.0]
    assert sum(row["held"] for row in by_attempt(gateway_db, run, sends)) == 0, "a failed document leaves no hold"


@pytest.mark.postgres
def test_a_search_has_the_short_retry_profile(gateway_db, slept):
    """Review 2 (OpenClaw's `query` profile): a search has no paid batches to save and a 30 s tool bound: three tries, 0.5 s base, 8 s
    in all, so a rate limit fails a search fast rather than spending the bound idle."""
    run = gateway_db.seed_run()
    out, sends = embed_scripted(gateway_db, run, [(429, {})] * 9, ingest=False)
    assert "refused" in out and len(sends) == 3
    assert len(slept) == 2 and 0.5 <= slept[0] <= 0.75 and 1 <= slept[1] <= 1.5, slept


@pytest.mark.postgres
def test_a_searchs_retry_after_past_its_total_is_not_waited_out(gateway_db, slept):
    run = gateway_db.seed_run()
    out, sends = embed_scripted(gateway_db, run, [(429, {"Retry-After": "9"}), (200, {})], ingest=False)
    assert "refused" in out and len(sends) == 1 and slept == []


@pytest.mark.postgres
@pytest.mark.parametrize(("failure", "status", "reason"), [(httpx.ConnectError, "settled", "connect_failed"),
                                                           (httpx.ConnectTimeout, "settled", "connect_failed"),
                                                           (httpx.ReadTimeout, "held", None)])
def test_a_timeout_or_lost_connection_goes_through_the_classifier_and_is_retried(gateway_db, slept, failure, status, reason):
    """Review 5, only status answers were typed. A connection that never opened settles at 0; a read that timed out
    may have reached the model, so its hold stays."""
    run = gateway_db.seed_run()
    out, sends = embed_scripted(gateway_db, run, [(failure, {}), (200, {})])
    assert len(out["vectors"]) == 1 and len(slept) == 1
    first, second = by_attempt(gateway_db, run, sends)
    assert (first["status"], first["purpose"], second["purpose"]) == (status, "main", "retry")
    settled = {event["attempt_id"]: event["payload"] for event in gateway_db.events(run) if event["type"] == "attempt.settled"}
    assert second["attempt_id"] in settled and settled.get(first["attempt_id"], {}).get("settled_zero") == reason


@pytest.mark.postgres
@pytest.mark.parametrize(("client_timeout", "read"), [(None, 120.0), (httpx.Timeout(9.0), 9.0)])
def test_an_embedding_request_does_not_run_on_httpxs_own_five_seconds(gateway_db, client_timeout, read):
    """The host's one HTTP client has no timeout of its own, which httpx reads as 5 s. A model server that loads its model at the first
    request (Ollama: 5 to 20 s) was cut off at 5 s, dropped the load and was asked again, so no document was ever indexed."""
    run, api, asked = gateway_db.seed_run(), embedding_api(), []

    async def go(engine):
        def answer(request):
            asked.append(request.extensions["timeout"])
            return httpx.Response(200, json=vector_reply(json.loads(request.content)["input"]))

        own = {} if client_timeout is None else {"timeout": client_timeout}
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer), **own) as client:
            units = SqlUnitOfWorkFactory(engine)
            await guarded_embedding(gateway("openai", [], units), run, embedder_for(api, units, client), ["text 1"])
    gateway_db.run(go)
    assert [sent["read"] for sent in asked] == [read]


@pytest.mark.postgres
def test_a_wait_that_would_reach_the_runs_time_left_is_not_taken(gateway_db, slept, monkeypatch):
    from types import SimpleNamespace

    from agentogami.kernel.budget import Budget

    async def short(self, uow, run_id):
        return SimpleNamespace(time_left_s=2.0)
    monkeypatch.setattr(Budget, "remaining", short)
    run = gateway_db.seed_run()
    out, sends = embed_scripted(gateway_db, run, [(429, {"Retry-After": "3"}), (200, {})])
    assert "refused" in out and len(sends) == 1 and slept == []


@pytest.mark.postgres
@pytest.mark.parametrize(("source", "status"), [(None, "held"), ("planted unbilled source", "settled")])
def test_a_server_error_is_retried_and_keeps_its_hold_unless_the_provider_is_recorded_as_unbilled(gateway_db, slept, source, status):
    """(1) is unchanged for anything but a 429: a 5xx may have been served, so without a recorded source its hold stays."""
    run = gateway_db.seed_run()
    out, sends = embed_scripted(gateway_db, run, [(503, {}), (200, {})], changes={"unbilled_errors_source": source})
    assert len(out["vectors"]) == 1
    first, second = by_attempt(gateway_db, run, sends)
    assert first["status"] == status and (first["actual"] is None) == (source is None)
    assert second["status"] == "settled" and second["actual"] == 14


@pytest.mark.postgres
@pytest.mark.parametrize("status", [400, 401, 404])
def test_a_refusal_the_same_request_cannot_get_past_is_not_retried(gateway_db, slept, status):
    run = gateway_db.seed_run()
    out, sends = embed_scripted(gateway_db, run, [(status, {}), (200, {})])
    assert "refused" in out and len(sends) == 1 and slept == []


@pytest.mark.postgres
def test_parallel_ingests_never_send_more_than_the_limit_at_once(gateway_db):
    """Eight documents at once fired together and drew the 429s. Excess requests wait for a slot, so all eight still finish."""
    from agentogami.kernel.gateway import embeddings
    api, peak = embedding_api(), {"now": 0, "most": 0}
    run = gateway_db.seed_run()

    async def go(engine):
        async def answer(request):
            peak["now"] += 1
            peak["most"] = max(peak["most"], peak["now"])
            await asyncio.sleep(0.2)
            peak["now"] -= 1
            return httpx.Response(200, json=vector_reply(json.loads(request.content)["input"]))

        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            units = SqlUnitOfWorkFactory(engine)
            gw = gateway("openai", [], units)
            embedder = embedder_for(api, units, client)
            done = await asyncio.gather(*(guarded_embedding(gw, run, embedder, ["text 1"]) for _ in range(8)))
            assert len(done) == 8
    gateway_db.run(go)
    assert peak["most"] == embeddings._EMBEDDING_CONCURRENCY == 3


@pytest.mark.postgres
def test_a_request_waiting_out_a_retry_holds_no_slot(gateway_db, monkeypatch):
    """No deadlock with the retries: with one slot, a request backing off after a 429 lets another through during its wait."""
    from agentogami.kernel.gateway import embeddings
    monkeypatch.setattr(embeddings, "_EMBEDDING_CONCURRENCY", 1)
    api, order = embedding_api(), []
    run = gateway_db.seed_run()

    async def go(engine):
        other_done, tries = asyncio.Event(), {"a": 0}

        async def wait(_seconds):
            await other_done.wait()
        monkeypatch.setattr(embeddings, "_sleep", wait)

        def answer(request):
            inputs = json.loads(request.content)["input"]
            order.append(inputs[0])
            if inputs[0] == "a 1" and not tries["a"]:
                tries["a"] = 1
                return httpx.Response(429, json=RATE_LIMITED)
            return httpx.Response(200, json=vector_reply(inputs))

        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            units = SqlUnitOfWorkFactory(engine)
            gw = gateway("openai", [], units)
            embedder = embedder_for(api, units, client)

            async def other():
                while not order:
                    await asyncio.sleep(0)
                await guarded_embedding(gw, run, embedder, ["b 1"])
                other_done.set()

            await asyncio.wait_for(asyncio.gather(guarded_embedding(gw, run, embedder, ["a 1"]), other()), 15)
    gateway_db.run(go)
    assert order == ["a 1", "b 1", "a 1"]


@pytest.mark.postgres
def test_a_request_waiting_for_a_slot_respects_its_deadline_and_holds_nothing(gateway_db, monkeypatch):
    from types import SimpleNamespace

    from agentogami.kernel.budget import Budget
    from agentogami.kernel.gateway import embeddings
    monkeypatch.setattr(embeddings, "_EMBEDDING_CONCURRENCY", 1)
    api = embedding_api()
    run = gateway_db.seed_run()

    async def go(engine):
        blocked, release = asyncio.Event(), asyncio.Event()

        async def answer(request):
            blocked.set()
            await release.wait()
            return httpx.Response(200, json=vector_reply(json.loads(request.content)["input"]))

        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            units = SqlUnitOfWorkFactory(engine)
            gw = gateway("openai", [], units)
            embedder = embedder_for(api, units, client)
            first = asyncio.create_task(guarded_embedding(gw, run, embedder, ["a 1"]))
            await asyncio.wait_for(blocked.wait(), 10)

            async def short(self, uow, run_id):
                return SimpleNamespace(time_left_s=0.2)
            monkeypatch.setattr(Budget, "remaining", short)
            with pytest.raises(api.EmbeddingRefused):
                await asyncio.wait_for(guarded_embedding(gw, run, embedder, ["b 1"]), 10)
            monkeypatch.undo()
            monkeypatch.setattr(embeddings, "_EMBEDDING_CONCURRENCY", 1)
            release.set()
            await asyncio.wait_for(first, 10)
    gateway_db.run(go)
    assert len(gateway_db.reservations(run)) == 1, "the request that gave up waiting was never admitted"


class OperatorLedger:
    """The ledger an operator step's embedder admits and settles through: it records the order of the calls."""

    def __init__(self, calls, refuse=False):
        self.calls, self.refuse, self.reasons = calls, refuse, []

    async def admit(self, bound, *, model):
        self.calls.append(("admit", bound.amount, model))
        if self.refuse:
            raise LimitReached(LimitReason.BUDGET)
        return "attempt-op-1"

    async def settle(self, attempt_id, actual, *, usage=None, settled_zero=None):
        self.calls.append(("settle", attempt_id, None if actual is None else actual.amount, usage))
        self.reasons.append(settled_zero)


OPERATOR_PRICES = Prices(currency="USD", input=20_000, output=0, cache_read=0, cache_write=0)   # USD 0.02 a million tokens


def operator_embedder(transport, calls, *, refuse=False, unbilled=False, model="nomic-embed-text"):
    from agentogami.kernel.gateway.embeddings import OperatorEmbedder
    client = httpx.AsyncClient(transport=transport)
    return OperatorEmbedder("https://embedding.test/v1", "synthetic-key", model, http_client=client,
                            ledger=OperatorLedger(calls, refuse), prices=OPERATOR_PRICES, unbilled_errors=unbilled)


def scripted_route(script, requests):
    replies = iter(script)

    def answer(request):
        requests.append(request)
        status, headers = next(replies)
        if isinstance(status, type) and issubclass(status, Exception):
            raise status("synthetic", request=request)
        if status == 200:
            return httpx.Response(200, json=vector_reply(json.loads(request.content)["input"], usage={"prompt_tokens": 3, "total_tokens": 3}))
        return httpx.Response(status, headers=headers, json={"error": {"message": "x"}})
    return httpx.MockTransport(answer)


def test_operator_embedder_retries_a_429_as_new_attempts_and_settles_each_at_zero(slept):
    """Review 4: `agentogami knowledge load` shares the route's rate limit and the rules."""
    calls, requests = [], []
    embedder = operator_embedder(scripted_route([(429, {}), (429, {}), (200, {})], requests), calls)
    assert asyncio.run(embedder.embed(["text 1"])) == [[1.0, 0.2, 0.3]]
    assert [call[0] for call in calls] == ["admit", "settle", "admit", "settle", "admit", "settle"], "each try has its own admission"
    assert embedder._ledger.reasons == ["rate_limited", "rate_limited", None]
    assert len(requests) == 3 and len(slept) == 2


def test_operator_embedder_gives_up_after_five_tries_with_the_status_only(slept):
    from agentogami.kernel.gateway.embeddings import EmbeddingRefused
    calls, requests = [], []
    embedder = operator_embedder(scripted_route([(429, {})] * 9, requests), calls)
    with pytest.raises(EmbeddingRefused, match="HTTP 429"):
        asyncio.run(embedder.embed(["text 1"]))
    assert len(requests) == 5 and embedder._ledger.reasons == ["rate_limited"] * 5


def test_operator_embedder_retries_an_unreachable_route_then_says_so(slept):
    from agentogami.kernel.gateway.embeddings import EmbeddingRefused
    calls, requests = [], []
    embedder = operator_embedder(scripted_route([(httpx.ConnectError, {})] * 9, requests), calls)
    with pytest.raises(EmbeddingRefused, match="could not be reached"):
        asyncio.run(embedder.embed(["text 1"]))
    assert len(requests) == 5 and embedder._ledger.reasons == ["connect_failed"] * 5, ""


def test_operator_embedders_waits_are_limited_for_the_whole_operation(slept):
    """One load is one embedder: its waits add up over its requests, as one job's do."""
    from agentogami.kernel.gateway.embeddings import EmbeddingRefused
    limited = (429, {"Retry-After": "60"})
    calls, requests = [], []
    embedder = operator_embedder(scripted_route([limited, limited, limited, (200, {}), limited, (200, {})], requests), calls)

    async def go():
        assert (await embedder.embed(["text 1"])) == [[1.0, 0.2, 0.3]]
        with pytest.raises(EmbeddingRefused, match="HTTP 429"):
            await embedder.embed(["text 2"])
    asyncio.run(go())
    assert slept == [60.0, 60.0, 60.0] and len(requests) == 5


def test_operator_embedders_requests_share_the_slots(monkeypatch):
    from agentogami.kernel.gateway import embeddings
    monkeypatch.setattr(embeddings, "_EMBEDDING_CONCURRENCY", 2)
    peak = {"now": 0, "most": 0}

    async def go():
        async def answer(request):
            peak["now"] += 1
            peak["most"] = max(peak["most"], peak["now"])
            await asyncio.sleep(0.05)
            peak["now"] -= 1
            return httpx.Response(200, json=vector_reply(json.loads(request.content)["input"]))
        embedder = operator_embedder(httpx.MockTransport(answer), [])
        await asyncio.gather(*(embedder.embed(["text 1"]) for _ in range(6)))
    asyncio.run(go())
    assert peak["most"] == 2


def test_operator_embedder_keeps_loading_from_a_route_that_answers_another_model_name():
    """P2 is the run embedder's rule only: `agentogami knowledge load` against a route that answers a tagged or versioned name
    (`nomic-embed-text:latest`, `text-embedding-ada-002-v2`) or no name must keep working, as it did."""
    async def go(answered):
        body = vector_reply(["chunk 1"], model=answered)
        embedder = operator_embedder(httpx.MockTransport(lambda request: httpx.Response(200, json=body)), [])
        return (await embedder.embed(["chunk 1"]))[0][0]
    assert asyncio.run(go("nomic-embed-text:latest")) == 1.0


def test_operator_embedder_admits_before_it_sends_and_settles_the_measured_usage():
    """A2-07, the re-embedding of a load is a governed, recorded attempt: admitted (a hold of its bound) before the
    request, the attempt's id on the request, and settled with the cost of the usage the route reports (3 tokens a text at
    USD 0.02 a million is 0.0000012 USD, rounded up to 1 micro-unit)."""
    calls = []

    def answer(request):
        calls.append(("send", request.headers["x-agentogami-attempt-id"]))
        return httpx.Response(200, json=vector_reply(["chunk 1"], usage={"prompt_tokens": 3, "total_tokens": 3}))
    vectors = asyncio.run(operator_embedder(httpx.MockTransport(answer), calls).embed(["chunk 1"]))
    assert vectors == [[1.0, 0.2, 0.3]]
    assert [call[0] for call in calls] == ["admit", "send", "settle"], "the hold is made before the request is sent"
    assert calls[0][2] == "nomic-embed-text" and calls[0][1] > 1, "the bound covers the request's estimate, not the usage"
    assert calls[1:] == [("send", "attempt-op-1"), ("settle", "attempt-op-1", 1, {"input_tokens": 3, "output_tokens": 0})]


def test_operator_embedder_sends_nothing_when_the_budget_refuses():
    from agentogami.kernel.gateway.embeddings import EmbeddingRefused
    calls = []
    embedder = operator_embedder(httpx.MockTransport(lambda request: calls.append(("send",)) or httpx.Response(500)), calls, refuse=True)
    with pytest.raises(EmbeddingRefused, match="budget"):
        asyncio.run(embedder.embed(["chunk 1"]))
    assert [call[0] for call in calls] == ["admit"], "a refused attempt reaches no provider"


@pytest.mark.parametrize(("unbilled", "settles"), [(True, True), (False, False)])
def test_operator_embedder_settles_a_refusal_at_zero_only_where_the_provider_does_not_bill_one(unbilled, settles):
    """(1) as the run embedder has it: an error status settles at 0 only when the provider's file says its error
    responses are not billed; otherwise the usage is unknown and the hold stays."""
    from agentogami.kernel.gateway.embeddings import EmbeddingRefused
    calls = []
    embedder = operator_embedder(httpx.MockTransport(lambda request: httpx.Response(400, json={"error": "bad"})),
                                 calls, unbilled=unbilled)   # A 429 settles at zero everywhere (above); this is the gate for the rest
    with pytest.raises(EmbeddingRefused, match="HTTP 400"):
        asyncio.run(embedder.embed(["chunk 1"]))
    assert [call[0] for call in calls] == (["admit", "settle"] if settles else ["admit"])
    if settles:
        assert calls[1] == ("settle", "attempt-op-1", 0, None)


def test_operator_embedder_keeps_the_hold_and_the_vectors_when_the_route_reports_no_usage():
    """A local route may report no usage: the load goes on, and the cost is unknown (never zero), so the bound stays held."""
    calls = []
    body = {key: value for key, value in vector_reply(["chunk 1"]).items() if key != "usage"}
    vectors = asyncio.run(operator_embedder(httpx.MockTransport(lambda request: httpx.Response(200, json=body)), calls).embed(["chunk 1"]))
    assert vectors == [[1.0, 0.2, 0.3]]
    assert [call[0] for call in calls] == ["admit"]
