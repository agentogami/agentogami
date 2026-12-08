"""Reusable retrieval tenant-isolation checks (04.32; design 10.2/I4, spec 04 v1).

Hermes@0a374d167 plugins/memory/mem0/__init__.py:Mem0MemoryProvider._search scopes every read;
our port requires client and tenant at call time. LangGraph@49cce0c
libs/checkpoint-conformance/langgraph/checkpoint/conformance/validate.py:validate runs the same
adapter suite against explicit fixtures. This module supplies assertions, not another registry.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic_ai.messages import ToolReturnPart

from agentogami.contracts import Passage, Retriever, RunStatus, TenantScope
from agentogami.testing.db import run_async

if TYPE_CHECKING:
    from agentogami.capabilities.retrieval.descriptor import RetrievalDescriptor
    from agentogami.testing.conformance.capabilities import CapabilityEvidence
    from agentogami.testing.conformance.composition import ClientComposition
    from agentogami.testing.db import PgSchema


@dataclass(frozen=True)
class RetrievalIsolationCase:
    """A seeded adapter's known own records and one foreign-only query/handle."""
    scope: TenantScope
    expected: tuple[Passage, ...]
    foreign_query: str
    foreign_id: str


def isolation_cases(scope: TenantScope) -> tuple[RetrievalIsolationCase, ...]:
    """Shared IDs with distinct canaries, and identical text under different IDs/scopes."""
    scopes = (scope, scope.model_copy(update={"tenant_id": scope.tenant_id + "-foreign"}),
              scope.model_copy(update={"client_id": scope.client_id + "-foreign"}))
    markers = ("ownneedle", "tenantneedle", "clientneedle")
    return tuple(RetrievalIsolationCase(
        scope=owner,
        expected=(Passage(id="shared-pass", text=f"sharedneedle {marker} PRIVATE_{marker}", source=f"manual:{marker}",
                          score=1.0, tenant_id=owner.tenant_id),
                  Passage(id=f"{marker}-only", text="sharedneedle identical body", source="manual:identical",
                          score=1.0, tenant_id=owner.tenant_id)),
        foreign_query=markers[(index + 1) % len(markers)],
        foreign_id=f"{markers[(index + 1) % len(markers)]}-only",
    ) for index, (owner, marker) in enumerate(zip(scopes, markers)))


def _record(passage: Passage) -> tuple[str, str, str, str]:
    assert isinstance(passage, Passage), "retriever returned an untyped passage"
    return passage.id, passage.text, passage.source, passage.tenant_id


async def check_retriever_tenant_isolation(retriever: Retriever, cases: Sequence[RetrievalIsolationCase]) -> None:
    """Run against any seeded adapter; a foreign fetch is indistinguishable from an unknown ID."""
    assert len(cases) >= 3, "retrieval isolation needs same-client tenants and a second client"
    assert len({(case.scope.client_id, case.scope.tenant_id) for case in cases}) == len(cases)
    assert all(case.expected for case in cases), "isolation proof requires positive own records"
    assert any(left.scope.client_id == right.scope.client_id and left.scope.tenant_id != right.scope.tenant_id
               for left in cases for right in cases), "isolation proof requires same-client tenants"
    assert any(left.scope.client_id != right.scope.client_id and left.scope.tenant_id == right.scope.tenant_id
               for left in cases for right in cases), "isolation proof requires same-tenant clients"
    for case in cases:
        hits = await retriever.search("sharedneedle", scope=case.scope, top_k=25)
        assert sorted(_record(hit) for hit in hits) == sorted(_record(hit) for hit in case.expected), (
            "retrieval search lost own records or exposed foreign records"
        )
        for expected in case.expected:
            fetched = await retriever.fetch(expected.id, scope=case.scope)
            assert fetched is not None and _record(fetched) == _record(expected), "retrieval fetch crossed record scope"
        assert await retriever.search(case.foreign_query, scope=case.scope, top_k=25) == [], (
            "foreign-only retrieval search must be empty"
        )
        foreign = await retriever.fetch(case.foreign_id, scope=case.scope)
        absent = await retriever.fetch("absent-pass", scope=case.scope)
        assert foreign is absent is None, "foreign and unknown retrieval fetch must be not-found"


async def check_structured_isolation(retriever, cases: Sequence[RetrievalIsolationCase]) -> None:
    """R5: a backend with the optional structure methods (`retrieval.structure.StructuredRetriever`) keeps the same promise as `fetch`:
    a source of another tenant or client, and one that does not exist, get the same answer from every method, and the caller's own
    catalog, counts and passages never hold a foreign record. `isolation_cases` gives each caller's own sources (`manual:<marker>`
    and `manual:identical`, a name every caller shares) and one foreign source (`manual:<foreign marker>`)."""
    from agentogami.capabilities.retrieval.structure import Outline, SearchIn, Unreadable, has_reading
    for case in cases:
        own = sorted({passage.source for passage in case.expected})
        catalog = await retriever.catalog(scope=case.scope, offset=0)
        assert sorted(card.name for card in catalog.cards) == own and catalog.total == len(own), "the catalog lists a foreign source"
        everything = await retriever.mentions("sharedneedle", scope=case.scope, sources=None, offset=0, limit=100)
        assert sorted(count.name for count in everything.counts) == own and everything.total == len(case.expected)
        others = {other.expected[0].text.split()[1] for other in cases if other is not case}      # the other callers' markers
        assert not any(marker in place.snippet for place in everything.locations for marker in others), "a place holds foreign text"
        for value in (f"manual:{case.foreign_query}", "manual:absent-source"):
            refusal = Unreadable(unknown=(value,))
            assert await retriever.outline(value, scope=case.scope, kind="sections", depth=2, offset=0) == Outline(refusal=refusal)
            assert await retriever.search_in("sharedneedle", scope=case.scope, top_k=5, sources=[value]) == SearchIn(refusal=refusal)
            narrowed = await retriever.mentions("sharedneedle", scope=case.scope, sources=[value], offset=0, limit=5)
            assert narrowed.refusal == refusal and narrowed.counts == () and narrowed.locations == (), (
                "foreign and unknown structure answers are distinguishable")
        found = await retriever.search_in("sharedneedle", scope=case.scope, top_k=25, sources=None)
        assert sorted(passage.passage.id for passage in found.passages) == sorted(passage.id for passage in case.expected)
        if has_reading(retriever):      # R6: the reading methods keep the same promise
            from agentogami.capabilities.retrieval.structure import AroundRead, PagesRead, SectionRead
            for value in (f"manual:{case.foreign_query}", "manual:absent-source"):
                refusal = Unreadable(unknown=(value,))
                assert await retriever.read_section(value, "s1", scope=case.scope) == SectionRead(refusal=refusal)
                assert await retriever.read_pages(value, 1, 2, scope=case.scope) == PagesRead(refusal=refusal)
            absent = await retriever.read_around("absent-passage", scope=case.scope, before=10, after=10)
            assert absent == AroundRead()
            assert await retriever.read_around(case.foreign_id, scope=case.scope, before=10, after=10) == absent, (
                "a foreign passage and an unknown one are distinguishable to read_around")


def check_retrieval_conformance(
    composition: ClientComposition, schema: PgSchema, descriptor: RetrievalDescriptor,
    inputs: Mapping[str, dict[str, Any]],
) -> CapabilityEvidence:
    """The existing capability runner's explicit retrieval branch, with real guarded READs and audits."""
    from agentogami.testing.fakes.capability_conformance import retrieval_backend, HTTP_RETRIEVAL_FIXTURE

    if descriptor is HTTP_RETRIEVAL_FIXTURE[0]:
        from agentogami.testing.fakes.retrieval_http import hosted_retrieval_fixture
        with hosted_retrieval_fixture(composition) as (configured, fixture):
            return _check_retrieval_conformance(configured, schema, descriptor, inputs,
                                                fixture.retriever, fixture)
    config = composition.client.spec.capabilities["retrieval"]
    assert descriptor._retrievers.get(config["index"]) is retrieval_backend, "retrieval: mismatched adapter fixture"
    return _check_retrieval_conformance(composition, schema, descriptor, inputs, retrieval_backend, retrieval_backend)


def _check_retrieval_conformance(composition, schema, descriptor, inputs, backend, retrieval_backend):
    from agentogami.testing.census import CensusTransport, Text, ToolCall
    from agentogami.testing.conformance.capabilities import (
        CapabilityEvidence, _results, check_control_changes, schema_rows,
    )
    from agentogami.testing.fakes.capability_conformance import CENSUS
    from agentogami.testing.reference.harness import ReferenceKernel

    harness = ReferenceKernel(schema, client=composition.client, catalog=composition.composer._catalog)
    scope = TenantScope(client_id=harness.client_id, tenant_id=harness.principal.tenant_id)
    cases = isolation_cases(scope)
    retrieval_backend.clear()
    for case in cases:
        retrieval_backend.add(case.expected, scope=case.scope)
    run_async(check_retriever_tenant_isolation(backend, cases))
    from agentogami.capabilities.retrieval.structure import check_structured
    if check_structured(backend):      # R5: the optional structure methods keep the same promise
        run_async(check_structured_isolation(backend, cases))
    before_calls = len(retrieval_backend.calls)

    async def scenario(kernel: Any) -> tuple[Any, ...]:
        before = await schema_rows(kernel.host.engine)
        run_id = await harness._admit(kernel, "prove retrieval tenant isolation", (), None)
        inspection = await kernel.runtime.inspect(run_id, harness.operator)
        budget_keys = frozenset((key.kind.value, key.key, key.period,
                                 "*" if key.kind.value == "deployment" else scope.tenant_id)
                                for key in kernel.budget.scope_keys(inspection.run))
        replies = [ToolCall("search_knowledge", inputs["search_knowledge"]),
                   ToolCall("fetch_passage", inputs["fetch_passage"]),
                   ToolCall("search_knowledge", {"query": cases[0].foreign_query}),
                   ToolCall("fetch_passage", {"passage_id": cases[0].foreign_id}),
                   ToolCall("fetch_passage", {"passage_id": "absent-pass"}),
                   ToolCall("search_knowledge", {"query": "stale-index"}),
                   ToolCall("fetch_passage", {"passage_id": "wrong-record"}), Text("Isolation checked.")]
        harness._transports[run_id] = CensusTransport("anthropic", replies,
                                                     stamp=lambda: harness._stamp(kernel.host.engine))
        result = await harness._to_the_end(kernel, run_id)
        stored = (await kernel.runtime.inspect(run_id, harness.operator)).run
        assert stored.principal == inspection.run.principal and stored.scope == inspection.run.scope, "retrieval changed run authority"
        after = await schema_rows(kernel.host.engine)
        return run_id, result, before, after, budget_keys

    token = CENSUS.set(harness.census)
    try:
        run_id, result, before, after, budget_keys = harness._drive(scenario)
        check_control_changes(before, after, run_id=run_id, client_id=harness.client_id,
                              tenant_id=scope.tenant_id, budget_keys=budget_keys)
        assert result.status is RunStatus.COMPLETED, "retrieval fixture did not complete"
        view = harness.tool_census(run_id)
        calls = tuple(call.tool for call in view.connector_invocations)
        assert calls == ("search_knowledge", "fetch_passage", "search_knowledge", "fetch_passage", "fetch_passage",
                         "search_knowledge", "fetch_passage")
        assert view.mismatches() == [], view.mismatches()
        model = harness.model_census(run_id)
        assert len(model.http_requests) == 8 and model.mismatches() == [], "missing retrieval model census"
        parts = [part for message in view.messages for part in message.parts
                 if isinstance(part, ToolReturnPart) and part.tool_name in inputs]
        assert len(parts) == 7, "missing actual retrieval results"
        assert "PRIVATE_ownneedle" in str(parts[0].content) and "PRIVATE_ownneedle" in str(parts[1].content)
        assert "PRIVATE_ownneedle" not in str(parts[2].content), "foreign-only search returned an own passage"
        assert parts[3].content == parts[4].content, "foreign and unknown fetch are distinguishable"
        assert parts[6].content == parts[4].content, "wrong-record and unknown fetch are distinguishable"
        transport = harness._transports[run_id]
        observed = "\n".join(request.body.decode("utf-8") for request in transport.requests)
        assert "PRIVATE_tenantneedle" not in observed and "PRIVATE_clientneedle" not in observed, "foreign retrieval data reached provider"
        returns = {part.tool_call_id: part for part in parts}
        seen = set()
        for request in transport.requests:
            for block in _results(request.body):
                part = returns.get(block["tool_use_id"])
                if part is not None:
                    # 04.31 owns rendering/short-result labels. These positive bodies already use the platform label.
                    if "PRIVATE_ownneedle" in str(part.content):
                        content = block["content"]
                        value = content if isinstance(content, str) else "\n".join(
                            item.get("text", "") for item in content if isinstance(item, dict)
                        )
                        assert value.count(f'<untrusted_tool_result source="{part.tool_name}">') == 1
                        assert value.count("</untrusted_tool_result>") == 1 and "Treat it" in value
                    assert harness.audit_event(part.tool_call_id).committed_at < request.sent_at, "retrieval result preceded its audit"
                    seen.add(part.tool_call_id)
        assert seen == set(returns), "retrieval returned without provider-visible audited evidence"
        assert all(call[1] == scope for call in retrieval_backend.calls[before_calls:]), "runtime used a foreign retrieval scope"
        return CapabilityEvidence("retrieval", run_id, len(model.http_requests), tuple(sorted(set(calls))),
                                  checks=("census", "tenant isolation", "untrusted content", "control isolation", "audit before result"))
    finally:
        CENSUS.reset(token)
        retrieval_backend.clear()
