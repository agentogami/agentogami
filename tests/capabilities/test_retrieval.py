"""T04.30: retrieval config and scope through the guarded capability path."""

from __future__ import annotations

import pytest

from agentogami import api, contracts
from agentogami.kernel.compose.capabilities import check_capabilities

CATALOG = {"retrieval": "agentogami.capabilities.retrieval.descriptor:descriptor"}


def test_retrieval_floor_policy_never_executes_backend_properties():
    from types import SimpleNamespace
    from agentogami.capabilities.retrieval.descriptor import RetrievalDescriptor
    effects = []

    class Backend:
        async def search(self, query, *, scope, top_k):
            return []

        async def fetch(self, passage_id, *, scope):
            return None

        @property
        def with_cosine_floor(self):
            effects.append('property')
            raise AssertionError('floor policy executed a backend property')

    descriptor = RetrievalDescriptor(retrievers={'manuals': Backend()})
    try:
        with pytest.raises(TypeError, match='cosine floor'):
            descriptor.build(SimpleNamespace(config={'index': 'manuals'}))
    finally:
        assert effects == [], 'optional floor discovery must be static'


@pytest.mark.parametrize("member_kind", ["sync", "noncallable", "dynamic", "property", "descriptor"])
@pytest.mark.parametrize("method_name", ["search", "fetch"])
def test_retrieval_descriptor_rejects_unsafe_members_without_backend_effects(member_kind, method_name) -> None:
    from agentogami.capabilities.retrieval.descriptor import RetrievalDescriptor

    effects = []

    class Backend:
        async def search(self, query, *, scope, top_k):
            effects.append("search")
            return []

        async def fetch(self, passage_id, *, scope):
            effects.append("fetch")
            return None

    def sync(*args, **kwargs):
        effects.append("sync")

    class Dynamic:
        def __getattr__(self, name):
            effects.append(name)
            return sync

    class Descriptor:
        def __get__(self, instance, owner):
            effects.append("descriptor")
            return sync

    def property_getter(self):
        effects.append("property")
        return sync

    if member_kind == "dynamic":
        backend = Dynamic()
    else:
        setattr(Backend, method_name, {"sync": sync, "noncallable": 42, "property": property(property_getter),
                                       "descriptor": Descriptor()}[member_kind])
        backend = Backend()
    try:
        with pytest.raises(TypeError, match="Retriever"):
            RetrievalDescriptor(retrievers={"manuals": backend})
    finally:
        assert effects == [], "constructor validation must never execute backend code"


@pytest.mark.parametrize("method_name,signature_kind", [
    (method, kind) for method in ("search", "fetch")
    for kind in ("missing_scope", "positional_scope", "keyword_value", "extra_required")
] + [("search", "missing_top_k"), ("search", "positional_top_k"), ("fetch", "required_top_k")])
def test_retrieval_descriptor_rejects_incompatible_async_call_shapes(method_name, signature_kind) -> None:
    from agentogami.capabilities.retrieval.descriptor import RetrievalDescriptor

    async def missing_scope(self, value, *, top_k=25):
        raise AssertionError("constructor invoked backend")

    async def positional_scope(self, value, scope, /, top_k=25):
        raise AssertionError("constructor invoked backend")

    async def keyword_value(self, *, value, scope, top_k=25):
        raise AssertionError("constructor invoked backend")

    async def extra_required(self, value, required, *, scope, top_k=25):
        raise AssertionError("constructor invoked backend")

    async def missing_top_k(self, value, *, scope):
        raise AssertionError("constructor invoked backend")

    async def positional_top_k(self, value, top_k, /, *, scope):
        raise AssertionError("constructor invoked backend")

    async def required_top_k(self, value, *, scope, top_k):
        raise AssertionError("constructor invoked backend")

    class Backend:
        async def search(self, query, *, scope, top_k):
            raise AssertionError("constructor invoked backend")

        async def fetch(self, passage_id, *, scope):
            raise AssertionError("constructor invoked backend")

    setattr(Backend, method_name, locals()[signature_kind])
    with pytest.raises(TypeError, match=f"Retriever.{method_name}"):
        RetrievalDescriptor(retrievers={"manuals": Backend()})


def test_retrieval_descriptor_never_executes_custom_signature_metadata() -> None:
    import inspect

    from agentogami.capabilities.retrieval.descriptor import RetrievalDescriptor

    effects = []

    class Signature(inspect.Signature):
        def bind(self, *args, **kwargs):
            effects.append("signature")
            return super().bind(*args, **kwargs)

    class Backend:
        async def search(self, query, *, scope, top_k):
            raise AssertionError("constructor invoked backend")

        async def fetch(self, passage_id, *, scope):
            raise AssertionError("constructor invoked backend")

    Backend.search.__signature__ = Signature.from_callable(Backend.search)
    try:
        with pytest.raises(TypeError, match="Retriever.search"):
            RetrievalDescriptor(retrievers={"manuals": Backend()})
    finally:
        assert effects == [], "signature metadata must not execute backend code"


def test_retrieval_descriptor_rejects_forged_text_signature_without_backend_execution() -> None:
    from agentogami.capabilities.retrieval.descriptor import RetrievalDescriptor

    effects = []

    class Backend:
        async def search(self):
            effects.append("search")
            return []

        async def fetch(self, passage_id, *, scope):
            effects.append("fetch")
            return None

    Backend.search.__text_signature__ = "(self, query, *, scope, top_k)"
    try:
        with pytest.raises(TypeError, match="Retriever.search"):
            RetrievalDescriptor(retrievers={"manuals": Backend()})
    finally:
        assert effects == [], "constructor validation must never execute backend code"


@pytest.mark.parametrize("method_form", ["instance", "inherited", "static", "class"])
def test_retrieval_descriptor_accepts_ordinary_async_methods_without_calling_them(method_form) -> None:
    from agentogami.capabilities.retrieval.descriptor import RetrievalDescriptor

    class Backend:
        async def search(self, value, /, *, scope, top_k, optional=None):
            raise AssertionError("constructor invoked backend")

        async def fetch(self, value, /, *, scope, optional=None):
            raise AssertionError("constructor invoked backend")

    class Inherited(Backend):
        pass

    if method_form == "inherited":
        backend = Inherited()
    else:
        if method_form == "static":
            async def search(value, /, *, scope, top_k):
                raise AssertionError("constructor invoked backend")

            async def fetch(value, /, *, scope):
                raise AssertionError("constructor invoked backend")

            Backend.search, Backend.fetch = staticmethod(search), staticmethod(fetch)
        elif method_form == "class":
            Backend.search, Backend.fetch = classmethod(Backend.search), classmethod(Backend.fetch)
        backend = Backend()
    descriptor = RetrievalDescriptor(retrievers={"manuals": backend})
    assert descriptor.id == "retrieval"


def test_retrieval_config_rejects_provider_string() -> None:
    checked, failed = check_capabilities(CATALOG, {"retrieval": {"index": "maintenance-docs"}})
    assert not failed and not checked["retrieval"].problems, "retrieval descriptor must accept its provider-free config"
    assert checked["retrieval"].config.model_dump() == {"index": "maintenance-docs", "top_k": 25, "floor": 0.1}
    for config in ({"index": "openai:text-embedding-3-small"},
                   {"index": "docs", "provider": "openai"},
                   {"index": "https://retrieval.invalid/docs"}):
        invalid, refused = check_capabilities(CATALOG, {"retrieval": config})
        assert "retrieval" in refused or invalid["retrieval"].problems


def test_retrieval_port_is_public_and_requires_explicit_scope() -> None:
    for name in ("Passage", "TenantScope", "Retriever"):
        assert hasattr(contracts, name), f"missing retrieval contract {name}"
        assert getattr(api, name) is getattr(contracts, name)
    assert set(contracts.TenantScope.model_fields) == {"client_id", "tenant_id"}
    # (contracts 9.1.0): `address` is added, optional with a default, so a passage without one is built as before
    assert set(contracts.Passage.model_fields) == {"id", "text", "source", "score", "tenant_id", "address"}
    scope = contracts.TenantScope(client_id="client", tenant_id="tenant")
    passage = contracts.Passage(id="p", text="text", source="manual", score=0.5, tenant_id="tenant")
    assert passage.address is None
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        scope.tenant_id = "other"
    with pytest.raises(ValidationError):
        passage.tenant_id = "other"
    with pytest.raises(ValidationError):
        contracts.Passage(id="p", text="text", source="manual", score=float("nan"), tenant_id="tenant")
    import inspect
    for method in (contracts.Retriever.search, contracts.Retriever.fetch):
        assert inspect.iscoroutinefunction(method)
        parameter = inspect.signature(method).parameters["scope"]
        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY and parameter.default is inspect.Parameter.empty


@pytest.mark.parametrize("config", [{"top_k": 0}, {"top_k": -1}, {"top_k": True}, {"top_k": "25"},
                                  {"floor": -0.1}, {"floor": 1.1}, {"floor": float("nan")},
                                  {"floor": float("inf")}, {"floor": "0.1"}, {"floor": True},
                                  {"index": ""}, {"tenant_id": "forged"}])
def test_retrieval_config_bounds_are_strict(config) -> None:
    checked, failed = check_capabilities(CATALOG, {"retrieval": {"index": "manuals", **config}})
    assert failed or checked["retrieval"].problems


@pytest.mark.parametrize("score", [-0.1, 1.1])
def test_retrieval_passage_requires_normalized_score(score) -> None:
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        contracts.Passage(id="p", text="text", source="manual", score=score, tenant_id="tenant")


@pytest.mark.postgres
def test_retrieval_runtime_a2_census_and_a7_forged_scope(pg_schema, monkeypatch):
    import json
    import sys
    from dataclasses import replace
    from types import ModuleType

    from agentogami.capabilities.retrieval.descriptor import RetrievalDescriptor
    from agentogami.contracts import AgentSpec, GuardViolation, Passage, RunStatus, TenantScope
    from agentogami.hosts.client import load_client
    from agentogami.kernel.dispatch.capability import authorized_action
    from agentogami.testing.reference.harness import CLIENT_ROOT, ReferenceKernel
    from pydantic_ai.messages import RetryPromptPart

    calls = []
    harness = None

    class Backend:
        async def search(self, query, *, scope, top_k):
            calls.append(("search", scope, top_k))
            harness.census.ran("search_knowledge", authorized_action())
            return [Passage(id="own", text="Owned manual data", source="manual", score=0.8, tenant_id=scope.tenant_id)]

        async def fetch(self, passage_id, *, scope):
            calls.append(("fetch", scope, passage_id))
            harness.census.ran("fetch_passage", authorized_action())
            return Passage(id=passage_id, text="Owned full text", source="manual", score=0.8, tenant_id=scope.tenant_id)

    module = ModuleType("runtime_retrieval_0430")
    module.descriptor = RetrievalDescriptor(retrievers={"manuals": Backend()})
    monkeypatch.setitem(sys.modules, module.__name__, module)
    client = load_client(CLIENT_ROOT, "dev")
    raw = client.spec.model_dump(mode="json")
    raw.update(tools={"modules": []}, capabilities={"retrieval": {"index": "manuals"}})
    client = replace(client, spec=AgentSpec.model_validate(raw))
    harness = ReferenceKernel(pg_schema, client=client, catalog={"retrieval": f"{module.__name__}:descriptor"})
    result = harness.run("read manuals", script=[
        ("search_knowledge", {"query": "manual"}), ("fetch_passage", {"passage_id": "own"}),
        ("search_knowledge", {"query": "manual", "tenant_id": "foreign"}),
        ("fetch_passage", {"passage_id": "own", "client_id": "foreign"}),
        ("search_knowledge", {"query": "manual", "top_k": 0}),
    ])
    assert result.status is RunStatus.COMPLETED
    scope = TenantScope(client_id=harness.client_id, tenant_id=harness.principal.tenant_id)
    assert calls == [("search", scope, 25), ("fetch", scope, "own")]
    view = harness.tool_census(result.run_id)
    assert view.mismatches() == []
    assert [call.tool for call in view.connector_invocations] == ["search_knowledge", "fetch_passage"]
    assert len(view.audits) == 2
    retries = [part for message in view.messages for part in message.parts if isinstance(part, RetryPromptPart)]
    assert len(retries) == 3
    errors = [error for part in retries for error in (json.loads(part.content) if isinstance(part.content, str) else part.content)]
    assert {error["type"] for error in errors} == {"extra_forbidden", "greater_than_equal"}
    assert {error["loc"][0] for error in errors} == {"tenant_id", "client_id", "top_k"}
    labelled = 0
    for request in harness._transports[result.run_id].requests[1:]:
        body = json.loads(request.body)
        for message in body["messages"]:
            for block in message["content"] if isinstance(message["content"], list) else []:
                if block["type"] == "tool_result" and "Owned" in str(block["content"]):
                    assert "<untrusted_tool_result" in str(block["content"])
                    labelled += 1
    assert labelled >= 2
    with pytest.raises(GuardViolation, match="no dispatch token"):
        harness.call_tool_without_token("search_knowledge", {"query": "manual"})
    assert len(calls) == 2
