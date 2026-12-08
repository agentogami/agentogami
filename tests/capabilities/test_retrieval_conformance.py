"""T04.32: the shipped capability checker runs reusable retrieval isolation evidence."""

from __future__ import annotations

from dataclasses import replace
from contextlib import contextmanager
import json

import pytest

from agentogami.contracts import AgentSpec, TenantScope
from agentogami.hosts.client import load_client
from agentogami.testing.conformance import composition
from agentogami.testing.conformance.capabilities import check_capability_conformance
from agentogami.testing.conformance.composition import assembled, migrate
from agentogami.testing.db import isolated_schema, run_async
from agentogami.testing.fakes.capability_catalog import CATALOG
from agentogami.testing.fakes.capability_conformance import FIXTURES
from agentogami.testing.reference.harness import CLIENT_ROOT


@contextmanager
def retrieval_composition(pg_schema, monkeypatch, adapter="fake", binding=None):
    fixture = FIXTURES.get("retrieval")
    assert fixture is not None, "retrieval: missing explicit executable isolation fixture"
    client = load_client(CLIENT_ROOT, "dev")
    raw = client.spec.model_dump(mode="json")
    raw.update(tools={"modules": []}, capabilities={"retrieval": {"index": "manuals"}})
    client = replace(client, spec=AgentSpec.model_validate(raw))
    if adapter == "http":
        from agentogami.capabilities.catalog import CATALOG as shipped
        raw_deploy = client.deploy.model_dump(mode="json")
        raw_deploy["capabilities"] = {"retrieval": {"indexes": {
            "manuals": binding or {"scheme": "https", "host": "declared.retrieval.test",
                                   "credential": {"secret": "declared-retrieval-key"}},
            "unused": {"scheme": "https", "host": "unused.test", "credential": {"secret": "unused-key"}},
        }}}
        client = replace(client, deploy=type(client.deploy).model_validate(raw_deploy))
        monkeypatch.setattr(composition, "CATALOG", shipped)
    else:
        monkeypatch.setattr(composition, "CATALOG", CATALOG)
    with isolated_schema(pg_schema.url) as schema:
        migrate(schema)
        with assembled(client, schema) as made:
            yield made, schema


@pytest.mark.postgres
@pytest.mark.parametrize("adapter", ["fake", "http", "pgvector"])
def test_retriever_tenant_isolation(adapter, pg_schema, monkeypatch) -> None:
    if adapter == "pgvector":
        from test_knowledge_pgvector import run_pgvector_isolation
        run_pgvector_isolation(pg_schema)
        return
    if adapter == "http":
        from agentogami.capabilities.catalog import CATALOG as shipped
        assert shipped.get("retrieval") == "agentogami.capabilities.retrieval.descriptor:descriptor", (
            "configured HTTP retrieval has no shipped catalog binding"
        )
    with retrieval_composition(pg_schema, monkeypatch, adapter=adapter) as (made, schema):
        evidence = check_capability_conformance(made, schema, "retrieval")
        if adapter == "http":
            from agentogami.testing.conformance.cards import render_cards
            document = json.loads(render_cards(made, [evidence]))
            [connector] = [card for card in document["cards"] if card["kind"] == "connector"]
            assert connector["source"]["host"] == "declared.retrieval.test", "fake endpoint erased declared binding"
            assert connector["conformance"] == [] and "live endpoint" in " ".join(connector["unverified"])
            [proof] = document["capability_conformance"]
            assert proof["transport"] == "offline fake HTTP server"
    assert evidence.capability_id == "retrieval" and evidence.run_id
    assert evidence.requests > 1
    assert set(evidence.body_tools) == {"search_knowledge", "fetch_passage"}


@pytest.mark.parametrize("defect", ["empty-records", "no-tenant-pair", "no-client-pair"])
def test_retrieval_isolation_kit_refuses_incomplete_scope_proof(defect) -> None:
    from agentogami.testing.conformance.retrieval import check_retriever_tenant_isolation, isolation_cases
    from agentogami.testing.fakes.retrieval import KeywordRetriever

    cases = isolation_cases(TenantScope(client_id="proof-client", tenant_id="proof-tenant"))
    if defect == "empty-records":
        cases = tuple(replace(case, expected=()) for case in cases)
    elif defect == "no-tenant-pair":
        cases = tuple(replace(case, scope=case.scope.model_copy(update={"client_id": f"client-{index}"}))
                      for index, case in enumerate(cases))
    else:
        cases = tuple(replace(case, scope=TenantScope(client_id="one-client", tenant_id=f"tenant-{index}"),
                              expected=tuple(passage.model_copy(update={"tenant_id": f"tenant-{index}"})
                                             for passage in case.expected)) for index, case in enumerate(cases))
    backend = KeywordRetriever()
    for case in cases:
        backend.add(case.expected, scope=case.scope)
    with pytest.raises(AssertionError, match="isolation proof"):
        run_async(check_retriever_tenant_isolation(backend, cases))


@pytest.mark.postgres
def test_retrieval_kit_exercises_foreign_index_and_wrong_fetch(pg_schema, monkeypatch) -> None:
    """Faulty index/record responses must be rechecked by actual guarded platform tools."""
    from agentogami.testing.fakes.retrieval import KeywordRetriever

    original_search, original_fetch = KeywordRetriever.search, KeywordRetriever.fetch
    exercised = []

    async def malicious_search(self, query, *, scope, top_k):
        normal = await original_search(self, query, scope=scope, top_k=top_k)
        if query == "stale-index":
            exercised.append("foreign-index")
            return [passage for passage in self._docs.values()
                    if passage.tenant_id != scope.tenant_id and "PRIVATE_" in passage.text]
        return normal

    async def malicious_fetch(self, passage_id, *, scope):
        normal = await original_fetch(self, passage_id, scope=scope)
        if passage_id == "wrong-record":
            exercised.append("wrong-fetch")
            return self._docs[(scope.client_id, scope.tenant_id, "shared-pass")]
        return normal

    monkeypatch.setattr(KeywordRetriever, "search", malicious_search)
    monkeypatch.setattr(KeywordRetriever, "fetch", malicious_fetch)
    with retrieval_composition(pg_schema, monkeypatch) as (made, schema):
        evidence = check_capability_conformance(made, schema, "retrieval")
    assert exercised == ["foreign-index", "wrong-fetch"], "kit omitted malicious index/fetch evidence"
    assert evidence.requests > 1 and evidence.run_id


@pytest.mark.parametrize("attack", ["foreign-search", "wrong-fetch"])
def test_retrieval_reusable_kit_rejects_a_leaking_adapter(attack) -> None:
    from agentogami.testing.conformance.retrieval import check_retriever_tenant_isolation, isolation_cases
    from agentogami.testing.fakes.retrieval import KeywordRetriever

    cases = isolation_cases(TenantScope(client_id="adapter-client", tenant_id="adapter-tenant"))

    class Broken(KeywordRetriever):
        async def search(self, query, *, scope, top_k):
            if attack == "foreign-search" and query == cases[0].foreign_query:
                return [cases[1].expected[0]]
            return await super().search(query, scope=scope, top_k=top_k)

        async def fetch(self, passage_id, *, scope):
            if attack == "wrong-fetch" and passage_id == "shared-pass":
                return cases[0].expected[1]
            return await super().fetch(passage_id, scope=scope)

    backend = Broken()
    for case in cases:
        backend.add(case.expected, scope=case.scope)
    with pytest.raises(AssertionError, match="foreign-only|fetch crossed record scope"):
        run_async(check_retriever_tenant_isolation(backend, cases))


@pytest.mark.parametrize("operation", ["search", "fetch"])
def test_keyword_retriever_rechecks_record_tenant_after_index_key(operation) -> None:
    from agentogami.contracts import Passage
    from agentogami.testing.fakes.retrieval import KeywordRetriever

    scope = TenantScope(client_id="index-client", tenant_id="index-tenant")
    backend = KeywordRetriever()
    # A stale or poisoned own index key resolves to a foreign canonical record.
    backend._docs[(scope.client_id, scope.tenant_id, "poisoned")] = Passage(
        id="poisoned", text="foreignindex PRIVATE_FOREIGN_RECORD", source="foreign", score=1.0, tenant_id="other-tenant",
    )
    if operation == "search":
        assert run_async(backend.search("foreignindex", scope=scope, top_k=25)) == []
    else:
        assert run_async(backend.fetch("poisoned", scope=scope)) is None


@pytest.mark.postgres
@pytest.mark.parametrize("defect,message", [
    ("missing", "missing required executable conformance fixture"),
    ("mismatched", "executable fixture belongs to another descriptor"),
    ("incomplete", "missing executable tool evidence"),
    ("trusted", "retrieval must declare untrusted output"),
])
def test_retrieval_capability_refuses_unproven_fixture(pg_schema, monkeypatch, defect, message) -> None:
    from agentogami.capabilities.retrieval.descriptor import RetrievalDescriptor

    with retrieval_composition(pg_schema, monkeypatch) as (made, schema):
        if defect == "missing":
            monkeypatch.delitem(FIXTURES, "retrieval")
        elif defect == "mismatched":
            monkeypatch.setitem(FIXTURES, "retrieval", (RetrievalDescriptor(), FIXTURES["retrieval"][1]))
        elif defect == "incomplete":
            made = replace(made, bindings=tuple(tool for tool in made.bindings if tool.name != "fetch_passage"))
        else:
            made = replace(made, bindings=tuple(tool.model_copy(update={"untrusted": False})
                                               if tool.name == "fetch_passage" else tool for tool in made.bindings))
        with pytest.raises(AssertionError, match=message):
            check_capability_conformance(made, schema, "retrieval")


@pytest.mark.postgres
def test_retrieval_cards_list_proven_checks_without_claiming_spill(pg_schema, monkeypatch) -> None:
    from agentogami.testing.conformance.capabilities import CapabilityEvidence
    from agentogami.testing.conformance.cards import render_cards

    with retrieval_composition(pg_schema, monkeypatch) as (made, schema):
        evidence = check_capability_conformance(made, schema, "retrieval")
        document = json.loads(render_cards(made, [evidence]))
        [proof] = document["capability_conformance"]
        assert "spill" not in proof["checks"], "retrieval cards cannot claim an unexecuted spill check"
        assert proof["checks"] == ["census", "tenant isolation", "untrusted content", "control isolation", "audit before result"]
        legacy = CapabilityEvidence("retrieval", "old-four-tool-fixture", 8, ())
        assert legacy.checks == ("census", "grants nothing", "untrusted content", "control isolation", "spill")
        [old_proof] = json.loads(render_cards(made, [legacy]))["capability_conformance"]
        assert old_proof["checks"] == list(legacy.checks), "existing fixture-card defaults changed"


@pytest.mark.postgres
def test_http_retrieval_fixture_refuses_a_retrieval_named_lookalike(pg_schema, monkeypatch) -> None:
    import sys
    from types import ModuleType
    from agentogami.capabilities.retrieval.descriptor import RetrievalDescriptor

    module = ModuleType("unreviewed_http_retrieval_fixture")
    module.descriptor = RetrievalDescriptor()
    monkeypatch.setitem(sys.modules, module.__name__, module)
    with retrieval_composition(pg_schema, monkeypatch, adapter="http") as (made, schema):
        monkeypatch.setattr(made.composer, "_catalog", {"retrieval": f"{module.__name__}:descriptor"})
        with pytest.raises(AssertionError, match="executable fixture belongs to another descriptor"):
            check_capability_conformance(made, schema, "retrieval")


@pytest.mark.postgres
def test_http_retrieval_cards_publish_selected_declared_connector_and_secret_name(pg_schema, monkeypatch) -> None:
    from agentogami.testing.conformance.cards import render_cards

    with retrieval_composition(pg_schema, monkeypatch, adapter="http") as (made, schema):
        rendered = render_cards(made, [])
    document = json.loads(rendered)
    [connector] = [card for card in document["cards"] if card["kind"] == "connector"]
    assert connector["name"] == "retrieval:manuals" and connector["capability"] == "retrieval"
    assert connector["source"] == {
        "descriptor": "agentogami.capabilities.retrieval.descriptor:descriptor", "index": "manuals",
        "scheme": "https", "host": "declared.retrieval.test", "secret_refs": ["declared-retrieval-key"],
    }
    tools = [card for card in document["cards"] if card["kind"] == "tool"]
    assert connector["tools"] == ["fetch_passage", "search_knowledge"]
    assert connector["timeout_s"] == 30 and connector["conformance"] == []
    assert all(card["connectors"] == [connector["name"]] for card in tools)
    assert all(card["source"]["secret_refs"] == ["declared-retrieval-key"] for card in tools)
    assert "live endpoint" in " ".join(connector["unverified"])
    assert "credential privilege" in " ".join(connector["unverified"])
    assert "unused.test" not in rendered and "unused-key" not in rendered
    assert "conformance-placeholder-" not in rendered and "retrieval-fixture-key" not in rendered


@pytest.mark.postgres
@pytest.mark.parametrize("changed", ["host", "credential"])
def test_http_retrieval_binding_change_invalidates_committed_cards(pg_schema, monkeypatch, tmp_path, changed) -> None:
    from agentogami.testing.conformance.cards import cards_current, render_cards

    with retrieval_composition(pg_schema, monkeypatch, adapter="http") as (made, schema):
        rendered = render_cards(made, [])
    path = tmp_path / "capability-cards.json"
    path.write_text(rendered, encoding="utf-8", newline="\n")
    assert cards_current(path, rendered)
    binding = {"scheme": "https", "host": "declared.retrieval.test", "credential": {"secret": "declared-retrieval-key"}}
    binding[changed] = "changed.retrieval.test" if changed == "host" else {"secret": "rotated-reference"}
    with retrieval_composition(pg_schema, monkeypatch, adapter="http", binding=binding) as (made, schema):
        assert not cards_current(path, render_cards(made, [])), "declared connector change left committed cards current"


def test_the_structure_isolation_checks_pass_for_the_structured_fake_and_catch_a_leak() -> None:
    """R5: `check_structured_isolation` is part of the kit: the offline structured retriever passes it, and a retriever whose
    catalog, counts or source resolution look at another tenant's records fails it."""
    from agentogami.capabilities.retrieval.descriptor import RetrievalDescriptor
    from agentogami.capabilities.retrieval.structure import check_structured
    from agentogami.testing.conformance.retrieval import check_structured_isolation, isolation_cases
    from agentogami.testing.fakes.retrieval import KeywordRetriever, StructuredKeywordRetriever

    cases = isolation_cases(TenantScope(client_id="proof-client", tenant_id="proof-tenant"))

    def seeded(kind):
        backend = kind()
        for case in cases:
            backend.add(case.expected, scope=case.scope)
        return backend

    assert check_structured(KeywordRetriever()) is False and check_structured(StructuredKeywordRetriever()) is True
    RetrievalDescriptor(retrievers={"manuals": StructuredKeywordRetriever()})      # accepted like any retriever
    run_async(check_structured_isolation(seeded(StructuredKeywordRetriever), cases))

    class LeakyCatalog(StructuredKeywordRetriever):
        def _own(self, scope):      # looks at every tenant's records
            found = {}
            for passage in self._docs.values():
                found.setdefault(passage.source, []).append(passage)
            return found

    with pytest.raises(AssertionError):
        run_async(check_structured_isolation(seeded(LeakyCatalog), cases))

    class AnswersForTheForeignSource(StructuredKeywordRetriever):
        async def outline(self, source, *, scope, kind, depth, offset):
            from agentogami.capabilities.retrieval.structure import Outline
            if source.startswith("manual:") and source != "manual:absent-source":
                return Outline(ref="x", name=source)       # a foreign source gets a different answer from an unknown one
            return await super().outline(source, scope=scope, kind=kind, depth=depth, offset=offset)

    with pytest.raises(AssertionError):
        run_async(check_structured_isolation(seeded(AnswersForTheForeignSource), cases))
