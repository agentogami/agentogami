"""04.83: configured embedding handles in actual guarded capability tools."""
from __future__ import annotations

import json
from datetime import date

import httpx
import pytest
from pydantic import BaseModel
from pydantic_ai import Tool
from pydantic_ai.toolsets import FunctionToolset
from pydantic_ai.usage import UsageLimits
from compose_harness import (DEV_YAML, EXAMPLE, FAKE_KEY, DictSecrets, ToolCallCensus, ToolUse,
                             composer, fixed_ceiling, run_deps)
from test_capability_assembly import PartsDescriptor, _catalog, _spec, _tool_spec

from agentogami.contracts import AgentSpec, CapabilityParts, GovernanceBypass, SecretRef, SpecRejected, ToolsetBinding
from agentogami.kernel.compose import DeploySpec, load_deploy, validate
from agentogami.kernel.compose.capabilities import CapabilityBuildContext
from agentogami.kernel.dispatch.native import authorized_for
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import Text


def embedding_composition():
    deploy = load_deploy(DEV_YAML).model_dump(mode="python")
    deploy["providers"]["embedding-test"] = {"wire": "openai", "base_url": "https://embedding.test/v1",
        "api_key": {"secret": "embedding/test-key"}, "models": {"embed-test": {
            "window": 8192, "max_output": 1, "prices": {"currency": "USD", "input": 2_000_000,
            "output": 0, "cache_read": 0, "cache_write": 0}, "price_source": "synthetic embedding fixture",
            "price_date": date(2026, 10, 14)}}}
    raw = _spec("embedding-probe").model_dump(mode="json")
    raw["models"]["embedding"] = {"model": "embedding-test:embed-test", "max_output_tokens": 1}
    return raw, deploy


@pytest.mark.postgres
@pytest.mark.parametrize("dimension_selection", [False, True])
def test_composed_embedding_role_is_owned_typed_and_works_inside_dispatch(compose_db, monkeypatch, dimension_selection):
    observed, calls = [], []
    declaration = _tool_spec()

    def parts(context):
        embedder = context.models("embedding")
        assert type(embedder).__name__ == "GovernedEmbedder", "embedding role must not be a chat model or raw client"

        async def lookup(ctx, **_args):
            authorized_for(declaration, ctx)
            vectors = await embedder.embed(["knowledge chunk"])
            observed.extend(vectors)
            return "found knowledge"
        tool = Tool.from_schema(lookup, name=declaration.name, description="Read knowledge",
                                json_schema=declaration.input_model.model_json_schema(), takes_ctx=True)
        return CapabilityParts(toolsets=(ToolsetBinding(toolset=FunctionToolset([tool]), specs=(declaration,)),))

    descriptor = PartsDescriptor("embedding-probe", parts)
    catalog = _catalog(monkeypatch, embedding=descriptor)
    raw, deploy = embedding_composition()
    deploy["providers"]["embedding-test"]["models"]["embed-test"]["embedding_dimensions_supported"] = dimension_selection
    dimensions = 1536 if dimension_selection else 768
    spec = AgentSpec.model_validate(raw)
    census = ToolCallCensus("anthropic", [ToolUse("cap.lookup"), Text("done")])
    run = compose_db.seed_run()

    async def go(engine):
        async def answer(request):
            calls.append(request)
            if request.url.path.endswith("/embeddings"):
                payload = json.loads(request.content)
                assert payload.get("dimensions") == (1536 if dimension_selection else None)
                return httpx.Response(200, json={"object": "list", "model": "embed-test", "data": [
                    {"object": "embedding", "index": 0, "embedding": [0.1] * dimensions}],
                    "usage": {"prompt_tokens": 7, "total_tokens": 7}})
            return await census.handle_async_request(request)
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            made = composer(SqlUnitOfWorkFactory(engine), deploy=DeploySpec.model_validate(deploy),
                secrets=DictSecrets({"assist-minimal/dev/anthropic": FAKE_KEY, "embedding/test-key": "synthetic-embedding-key"}),
                catalog=catalog, client_root=EXAMPLE, ceiling=fixed_ceiling(["cap.lookup"]), http_client=client)
            assembled = await made.assemble(await made.register(spec))
            result = await assembled.engine.run("find knowledge", deps=run_deps(run, assembled.ceiling, scopes=("probe.read",)),
                usage_limits=UsageLimits(count_tokens_before_request=False))
            assert result.output == "done"
            assert not client.is_closed
    compose_db.run(go)
    assert len(observed) == 1 and observed[0].model_id == "embed-test" and observed[0].dimensions == dimensions
    assert [request.url.path.split("/")[-1] for request in calls] == ["messages", "embeddings", "messages"]
    embeddings = [row for row in compose_db.reservations(run) if row["role"] == "embedding"]
    assert len(embeddings) == 1 and embeddings[0]["actual"] == 14


@pytest.mark.postgres
@pytest.mark.parametrize("address", [None, "http://reranker:7997/v1"])
def test_the_servers_reranker_comes_with_the_embedding_handle_and_orders_inside_dispatch(compose_db, monkeypatch, address):
    """`AGENTOGAMI_RERANKER_URL`: the handle a search embeds with carries the reranker, and its call is a recorded attempt of the run."""
    from agentogami.hosts.knowledge_wiring import reranker_at
    observed, calls = [], []
    declaration = _tool_spec()

    def parts(context):
        embedder = context.models("embedding")

        async def lookup(ctx, **_args):
            authorized_for(declaration, ctx)
            observed.append(None if embedder.reranker is None else await embedder.reranker.order("q", ["a", "b"], top_n=2))
            return "found knowledge"
        tool = Tool.from_schema(lookup, name=declaration.name, description="Read knowledge",
                                json_schema=declaration.input_model.model_json_schema(), takes_ctx=True)
        return CapabilityParts(toolsets=(ToolsetBinding(toolset=FunctionToolset([tool]), specs=(declaration,)),))

    catalog = _catalog(monkeypatch, embedding=PartsDescriptor("embedding-probe", parts))
    raw, deploy = embedding_composition()
    census = ToolCallCensus("anthropic", [ToolUse("cap.lookup"), Text("done")])
    run = compose_db.seed_run()

    async def go(engine):
        async def answer(request):
            if request.url.host == "reranker":
                calls.append(request.url.path)
                return httpx.Response(200, json={"results": [{"index": 1, "relevance_score": .9}, {"index": 0, "relevance_score": .1}],
                                                 "usage": {"total_tokens": 9}})
            return await census.handle_async_request(request)
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            made = composer(SqlUnitOfWorkFactory(engine), deploy=DeploySpec.model_validate(deploy),
                secrets=DictSecrets({"assist-minimal/dev/anthropic": FAKE_KEY, "embedding/test-key": "synthetic-embedding-key"}),
                catalog=catalog, client_root=EXAMPLE, ceiling=fixed_ceiling(["cap.lookup"]), http_client=client,
                reranker=reranker_at({} if address is None else {"AGENTOGAMI_RERANKER_URL": address}))
            assembled = await made.assemble(await made.register(AgentSpec.model_validate(raw)))
            await assembled.engine.run("find knowledge", deps=run_deps(run, assembled.ceiling, scopes=("probe.read",)),
                usage_limits=UsageLimits(count_tokens_before_request=False))
    compose_db.run(go)
    recorded = [row for row in compose_db.reservations(run) if row["role"] == "rerank"]
    if address is None:
        assert (observed, calls, recorded) == ([None], [], [])
    else:
        assert observed == [(1, 0)] and calls == ["/v1/rerank"] and len(recorded) == 1 and recorded[0]["actual"] == 0


@pytest.mark.parametrize("invalid", [1, "true", None])
def test_embedding_dimension_support_declaration_requires_strict_bool(invalid):
    from pydantic import ValidationError
    raw, deploy = embedding_composition()
    deploy["providers"]["embedding-test"]["models"]["embed-test"]["embedding_dimensions_supported"] = invalid
    with pytest.raises(ValidationError, match="embedding_dimensions_supported"):
        DeploySpec.model_validate(deploy)


@pytest.mark.parametrize("problem", ["anthropic", "fallback"])
def test_embedding_role_validation_rejects_unsupported_wires_and_fallbacks(problem):
    raw, deploy = embedding_composition()
    raw["capabilities"] = {}
    if problem == "anthropic":
        raw["models"]["embedding"]["model"] = "anthropic:claude-sonnet-4-6"
    else:
        raw["models"]["embedding"]["fallback"] = ["embedding-test:embed-test"]
    report = validate(AgentSpec.model_validate(raw), DeploySpec.model_validate(deploy))
    assert any(refusal.rule == "embedding-role" for refusal in report.refusals)


def test_embedding_build_context_refuses_raw_client_handles(tmp_path):
    class Config(BaseModel):
        pass
    with pytest.raises(GovernanceBypass):
        CapabilityBuildContext(config=Config(), binding={}, env="test", models={"embedding": object()},
            secrets=DictSecrets({}), root=tmp_path)
