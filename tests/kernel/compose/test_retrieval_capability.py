"""T04.30: one assembled capability must use each call's actual principal."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import ModuleType
from xml.etree import ElementTree as ET

import httpx
import pytest
from compose_harness import (
    AGENT_YAML, DEV_YAML, EXAMPLE, RecordingEmit, ToolCallCensus, ToolUse, composer, dev_secrets,
    fixed_ceiling, make_budget, run_deps,
)
from pydantic_ai.messages import ModelRequest, ToolReturnPart
from pydantic_ai.usage import UsageLimits

from agentogami.capabilities.retrieval.descriptor import RetrievalDescriptor
from agentogami.contracts import AgentSpec, Passage, SpecRejected, TenantScope
from agentogami.kernel.compose import Composer, load_agent_spec, load_deploy
from agentogami.kernel.state import SqlUnitOfWorkFactory, artifact_names
from agentogami.adapters.artifacts import FilesystemArtifactStore
from agentogami.testing.census import Minted, Redeemed, Text, ToolCensus

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from runtime_harness import Ports, make_runtime  # noqa: E402


def durable_retrieval_composer(engine, artifact_root, **ports):
    """04.31: retrieval's citations need the production fence/artifact pair."""
    units = SqlUnitOfWorkFactory(engine)
    return Composer(client_id="c1", deploy=load_deploy(DEV_YAML), units=units,
                    budget=make_budget(RecordingEmit()), secrets=dev_secrets(),
                    artifacts=FilesystemArtifactStore(artifact_root, client_id="c1", referenced=artifact_names(units, "c1")),
                    fence=make_runtime(engine, Ports()).fence, **ports)


class Candidates:
    """An intentionally faulty index: it returns foreign candidates even when scoped.

    No fake context or authority: the production adapter supplies the observed scope.
    """

    def __init__(self):
        self.calls = []
        self.passages = [Passage(id="own-a", text="Tenant A manual data", source="manual", score=0.8, tenant_id="a"),
                         Passage(id="own-b", text="Tenant B private data", source="manual", score=0.9, tenant_id="b")]

    async def search(self, query, *, scope, top_k):
        self.calls.append(("search", scope, top_k))
        return self.passages

    async def fetch(self, passage_id, *, scope):
        self.calls.append(("fetch", scope, passage_id))
        if passage_id == "alias":
            return self.passages[0]  # index hit for an id that resolves to a different record
        return next((passage for passage in self.passages if passage.id == passage_id), None)


def configured_catalog(monkeypatch, retriever):
    module = ModuleType("configured_retrieval_0430")
    module.descriptor = RetrievalDescriptor(retrievers={"manuals": retriever})
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return {"retrieval": f"{module.__name__}:descriptor"}


def retrieval_spec(**config):
    raw = load_agent_spec(AGENT_YAML).model_dump(mode="json")
    raw.update(name="retrieval-probe", tools={"modules": []}, capabilities={"retrieval": {"index": "manuals", **config}})
    return AgentSpec.model_validate(raw)


def returned(result):
    return [part.content for message in result.all_messages() if isinstance(message, ModelRequest)
            for part in message.parts if isinstance(part, ToolReturnPart)]


@pytest.mark.postgres
def test_retrieval_scope_from_principal_not_args(compose_db, monkeypatch, tmp_path):
    backend, census = Candidates(), ToolCensus()
    catalog = configured_catalog(monkeypatch, backend)
    wire = ToolCallCensus("anthropic", [ToolUse("search_knowledge", {"query": "manual"}), Text("done"),
                                      ToolUse("search_knowledge", {"query": "manual"}), Text("done")])
    a, b = compose_db.seed_run(tenant_id="a"), compose_db.seed_run(tenant_id="b")

    async def go(engine):
        async with httpx.AsyncClient(transport=wire) as http:
            made = durable_retrieval_composer(engine, tmp_path, catalog=catalog, client_root=EXAMPLE, observer=census,
                            ceiling=fixed_ceiling(["search_knowledge", "fetch_passage"]), http_client=http)
            assembled = await made.assemble(await made.register(retrieval_spec()))
            results = []
            for run in (a, b):
                results.append(await assembled.engine.run("search", deps=run_deps(run, assembled.ceiling, scopes=()),
                                                         usage_limits=UsageLimits(count_tokens_before_request=False)))
            assert backend.calls == [("search", TenantScope(client_id="c1", tenant_id="a"), 25),
                                     ("search", TenantScope(client_id="c1", tenant_id="b"), 25)]
            assert "Tenant A manual data" in str(returned(results[0]))
            assert "Tenant B private data" not in str(returned(results[0]))
            assert "Tenant B private data" in str(returned(results[1]))
            assert "Tenant A manual data" not in str(returned(results[1]))
            assert len(census.of(Minted)) == len(census.of(Redeemed)) == 2
            for result in results:
                assert census.check(result.all_messages()) == []
        for request in (wire.requests[1], wire.requests[3]):
            body = json.loads(request.body)
            assert '<untrusted_tool_result source="search_knowledge">' in str(body)
        schema = next(tool["input_schema"] for tool in json.loads(wire.requests[0].body)["tools"]
                      if tool["name"] == "search_knowledge")
        assert set(schema["properties"]) == {"query", "top_k"}
        assert schema["additionalProperties"] is False

    compose_db.run(go)


@pytest.mark.postgres
def test_retrieval_unconfigured_index_refuses_before_model_request(compose_db):
    wire = ToolCallCensus("anthropic", [Text("must not request")])

    async def go(engine):
        async with httpx.AsyncClient(transport=wire) as http:
            made = composer(SqlUnitOfWorkFactory(engine), client_root=EXAMPLE, http_client=http,
                            catalog={"retrieval": "agentogami.capabilities.retrieval.descriptor:descriptor"})
            reference = await made.register(retrieval_spec())
            with pytest.raises(SpecRejected, match="capability retrieval: invalid build"):
                await made.assemble(reference)
            assert wire.requests == []

    compose_db.run(go)


@pytest.mark.postgres
def test_retrieval_fetch_hides_foreign_and_unknown_identically(compose_db, monkeypatch, tmp_path):
    backend = Candidates()
    catalog = configured_catalog(monkeypatch, backend)
    wire = ToolCallCensus("anthropic", [turn for key in ("own-a", "own-b", "missing", "alias")
                                      for turn in (ToolUse("fetch_passage", {"passage_id": key}), Text("done"))])
    run = compose_db.seed_run(tenant_id="a")

    async def go(engine):
        async with httpx.AsyncClient(transport=wire) as http:
            made = durable_retrieval_composer(engine, tmp_path, catalog=catalog, client_root=EXAMPLE,
                            ceiling=fixed_ceiling(["search_knowledge", "fetch_passage"]), http_client=http)
            assembled = await made.assemble(await made.register(retrieval_spec()))
            outputs = []
            for _ in range(4):
                result = await assembled.engine.run("fetch", deps=run_deps(run, assembled.ceiling, scopes=()),
                                                    usage_limits=UsageLimits(count_tokens_before_request=False))
                assert len(returned(result)) == 1, "fetch_passage must be an assembled READ tool"
                outputs.append(returned(result)[0])
            assert "Tenant A manual data" in outputs[0]
            assert outputs[1] == outputs[2] == outputs[3] == '{"error": "Passage not found."}'
            assert backend.calls == [("fetch", TenantScope(client_id="c1", tenant_id="a"), key)
                                     for key in ("own-a", "own-b", "missing", "alias")]
    compose_db.run(go)


@pytest.mark.postgres
def test_retrieval_search_applies_floor_and_both_top_k_limits(compose_db, monkeypatch, tmp_path):
    backend = Candidates()
    backend.passages = [Passage(id=key, text="manual", source="manual", score=score, tenant_id=tenant)
                        for key, score, tenant in (("foreign", 1.0, "b"), ("low", 0.49, "a"),
                                                   ("one", 0.5, "a"), ("two", 0.6, "a"), ("three", 0.9, "a"))]
    catalog = configured_catalog(monkeypatch, backend)
    wire = ToolCallCensus("anthropic", [turn for requested in (100, 1)
                                      for turn in (ToolUse("search_knowledge", {"query": "manual", "top_k": requested}), Text("done"))])
    run = compose_db.seed_run(tenant_id="a")

    async def go(engine):
        async with httpx.AsyncClient(transport=wire) as http:
            made = durable_retrieval_composer(engine, tmp_path, catalog=catalog, client_root=EXAMPLE,
                            ceiling=fixed_ceiling(["search_knowledge", "fetch_passage"]), http_client=http)
            assembled = await made.assemble(await made.register(retrieval_spec(top_k=2, floor=0.5)))
            for expected in (["one", "two"], ["one"]):
                result = await assembled.engine.run("search", deps=run_deps(run, assembled.ceiling, scopes=()),
                                                    usage_limits=UsageLimits(count_tokens_before_request=False))
                assert [p.attrib["id"] for p in ET.fromstring(returned(result)[0])] == expected
        assert [call[2] for call in backend.calls] == [2, 1]

    compose_db.run(go)
