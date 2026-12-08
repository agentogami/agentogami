"""Retrieval descriptor (spec 04 v1, 04.30; design sections 5 and 10.2).

The index is a logical name, never a provider, host or credential. Backend wiring
belongs to its typed deployment slice; an undeclared index fails closed.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping
from types import FunctionType, MappingProxyType
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
import httpx

from agentogami.capabilities.guidance import knowledge_guidance, stable
from agentogami.contracts import BuildContext, CapabilityParts, Retriever, SecretRef, ToolsetBinding

from .pinned import PINNED_DOCUMENTS
from .structure import check_structured


def _validate_retriever(backend: Retriever) -> None:
    # Hermes uses getattr_static to inspect stored members without running properties:
    # hermes-agent@0a374d167 hermes_cli/observability/shared_metrics_gateway.py:_status_code.
    # Support ordinary class-defined async instance/static/class methods only.
    for name in ("search", "fetch"):
        member = inspect.getattr_static(backend, name, None)
        declared = inspect.getattr_static(type(backend), name, None)
        if member is not declared:
            raise TypeError(f"Retriever.{name} must be an ordinary async method")
        if type(member) in (staticmethod, classmethod):
            function = member.__func__
        else:
            function = member
        if (type(function) is not FunctionType or not inspect.iscoroutinefunction(function)
                or "__signature__" in function.__dict__ or "__text_signature__" in function.__dict__):
            raise TypeError(f"Retriever.{name} must be an ordinary async method")
        receiver = () if type(member) is staticmethod else (
            type(backend) if type(member) is classmethod else backend,
        )
        kwargs = {"scope": None, "top_k": 1} if name == "search" else {"scope": None}
        try:
            # As in kernel/context/volatile.py:volatile, bind the real call shape
            # without calling the function. Do not follow wrapper signatures.
            inspect.signature(function, follow_wrapped=False).bind(*receiver, "", **kwargs)
        except (TypeError, ValueError):
            raise TypeError(f"Retriever.{name} cannot accept the retrieval adapter's scoped call") from None
    # R5: the optional structure methods (search_in, catalog, outline, mentions), all or none, checked the same way when present
    check_structured(backend)


def _with_sources(backend: Retriever, listed) -> Retriever:
    """Bind the spec's source list to a backend that scopes reads per agent, checked like the floor policy."""
    policy = inspect.getattr_static(backend, "with_sources", None)
    if policy is None:
        return backend
    if (policy is not inspect.getattr_static(type(backend), "with_sources", None)
            or type(policy) is not FunctionType or inspect.iscoroutinefunction(policy)
            or "__signature__" in policy.__dict__ or "__text_signature__" in policy.__dict__):
        raise TypeError("retriever source policy must be an ordinary method")
    scoped = policy(backend, listed)
    _validate_retriever(scoped)
    return scoped


def _with_keyword(backend: Retriever, keyword: str) -> Retriever:
    """R6: bind the keyword channel ('bm25') to a backend that has more than one, checked like the source and floor policies. A backend
    without the hook (a hosted index, the offline fakes) is returned as it is: it has one channel."""
    policy = inspect.getattr_static(backend, "with_keyword", None)
    if policy is None:
        return backend
    if (policy is not inspect.getattr_static(type(backend), "with_keyword", None)
            or type(policy) is not FunctionType or inspect.iscoroutinefunction(policy)
            or "__signature__" in policy.__dict__ or "__text_signature__" in policy.__dict__):
        raise TypeError("retriever keyword policy must be an ordinary method")
    try:
        inspect.signature(policy, follow_wrapped=False).bind(backend, keyword)
    except (TypeError, ValueError):
        raise TypeError("retriever keyword policy cannot bind the keyword channel") from None
    bound = policy(backend, keyword)
    _validate_retriever(bound)
    return bound


_SourceId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")]


class PinnedSource(BaseModel):
    """One source the agent carries whole in its prompt (`retrieval/pinned.py`), bound to the content the client approved: the
    store shows it only while its `content_sha256` is this one."""
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    source: _SourceId
    sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]

    @model_validator(mode="before")
    @classmethod
    def _mapping(cls, value):
        # AgentSpec stores capability config as nested read-only mappings (as `delegation.config.HelperConfig` reads them).
        return dict(value) if isinstance(value, Mapping) else value


class RetrievalConfig(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    index: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    # Spec 04 v1 04.30 fixes these defaults; top_k is the per-index result ceiling.
    top_k: int = Field(default=25, ge=1)
    floor: float = Field(default=0.1, ge=0, le=1, allow_inf_nan=False)
    # The knowledge sources (store source ids) this agent may search, inside the calling run's own workspace.
    # Absent: an internal agent searches its whole workspace and a customer-facing one reads nothing. Only a backend
    # with the `with_sources` hook applies it (the host's local store); a hosted index keeps its own scope.
    # Left out of a dump when absent, so a config without a list serializes exactly as before.
    sources: tuple[_SourceId, ...] | None = Field(default=None, max_length=1000, exclude_if=lambda value: value is None)
    # R6 (STUDY-2026-11 5, 9, 11): the tool set. Absent: today's two tools, `top_k` 25 and today's keyword search, exactly (a config
    # without the field serializes as before). "basic": search v2, fetch_passage and read_around. "full": all eight tools. Either sets the
    # keyword channel to BM25. Only a backend that has the structure methods (the host's local store) offers more than the two; a hosted
    # index keeps its two whatever this says. NOTE: an image rollback breaks a spec that sets it (`extra="forbid"`; STUDY 11).
    tools: Literal["basic", "full"] | None = Field(default=None, exclude_if=lambda value: value is None)
    # The sources of this agent placed whole in its prompt (the request tail's static instruction part), each by its content hash,
    # searched as well. Absent: none, and a config without the field serializes exactly as before. Each is one of `sources` when the
    # agent has a list. Only a host retrieval port with the `pinned` hook places them (the local store, a test world); a hosted index
    # places none. NOTE: like `tools`, an image older than this field refuses a spec that sets it (`extra="forbid"`).
    pinned: tuple[PinnedSource, ...] | None = Field(default=None, max_length=PINNED_DOCUMENTS, exclude_if=lambda value: value is None)
    # False when the agent carries every source it reads whole (`pinned` names each one of `sources`): it is given no knowledge
    # tool and no library card, only the pinned block. Absent (or True): the tools as today, so a config without the field serializes and
    # composes exactly as before. Set by the designer's add_knowledge (`brain_designer_ops`), never needed by hand. NOTE: like `pinned`,
    # an image older than this field refuses a spec that sets it (`extra="forbid"`).
    search: bool | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def _pins_are_listed(self):
        if self.search is False and (self.sources is None or not self.pinned
                                     or {pin.source for pin in self.pinned} != set(self.sources)):
            raise ValueError("search false needs every one of the agent's listed sources pinned")
        if self.pinned is None:
            return self
        held = [pin.source for pin in self.pinned]
        if len(set(held)) != len(held):
            raise ValueError("a source is pinned once")
        if self.sources is not None and not set(held) <= set(self.sources):
            raise ValueError("a pinned source must be one of the sources the agent reads")
        return self


def _guided(parts: CapabilityParts) -> CapabilityParts:
    """R7a (STUDY-2026-11 6.4): ONE layer-3 guidance block, only when the extended tools are really offered: `search_knowledge`
    version 2 is among the built specs, which only a local index with `tools` "basic" or "full" has. A spec without `tools` and a hosted
    index (two tools whatever `tools` says) get no block, so their prompts keep their bytes. The block names only the tools built."""
    specs = [spec for binding in parts.toolsets for spec in binding.specs]
    if not any(spec.name == "search_knowledge" and spec.version == "2" for spec in specs):
        return parts
    return parts.model_copy(update={"instructions": stable(knowledge_guidance(spec.name for spec in specs))})


class RetrievalDescriptor:
    """Trusted composition injects adapters by logical index, never by tenant.

    Export an instance, for example ``descriptor = RetrievalDescriptor(retrievers={
    "manuals": adapter})``, in a module named by the existing Composer catalog.
    No backend discovery, client port registry, or build-time identity is involved.
    Otherwise 04.33 resolves only the selected index from the deployment binding.
    """
    id = "retrieval"
    version = "1.0.0"
    provides = frozenset({"retrieval"})
    requires: frozenset[str] = frozenset()
    config_model = RetrievalConfig
    kernel_compat = ">=0.1.0,<2.0.0"

    def __init__(self, *, retrievers: Mapping[str, Retriever] | None = None,
                 http_client_factory: Callable[[], httpx.AsyncClient] = httpx.AsyncClient) -> None:
        supplied = dict(retrievers or {})
        for backend in supplied.values():
            _validate_retriever(backend)
        self._retrievers = MappingProxyType(supplied)
        self._http_client_factory = http_client_factory

    def build(self, ctx: BuildContext) -> CapabilityParts:
        return _guided(self._build(ctx))

    def _build(self, ctx: BuildContext) -> CapabilityParts:
        config = RetrievalConfig.model_validate(ctx.config)
        if config.search is False:
            # Everything it reads is carried whole (compose places the pinned block, or refuses the spec when the host cannot)
            return CapabilityParts()
        backend = self._retrievers.get(config.index)
        world = getattr(ctx, '_retrieval', None)
        if world is not None:
            # Private trusted host adapter; a missing pin never falls through
            # to live HTTP. Models receive only the ordinary retrieval tools.
            backend = world.for_index(config.index, embedder=ctx.models('embedding'))
            _validate_retriever(backend)
        if backend is not None:
            backend = _with_sources(backend, config.sources)
            if config.tools is not None:
                backend = _with_keyword(backend, "bm25")      # R6: the new tools search by BM25; a spec without `tools` keeps its channel
        from .adapter import make_retrieval_tools
        refs = getattr(ctx, '_knowledge_refs', None)  # 96-R: host-issued, quality-enabled specs only
        if backend is not None:
            policy = inspect.getattr_static(backend, "with_cosine_floor", None)
            if policy is not None:
                if (policy is not inspect.getattr_static(type(backend), "with_cosine_floor", None)
                        or type(policy) is not FunctionType or inspect.iscoroutinefunction(policy)
                        or "__signature__" in policy.__dict__ or "__text_signature__" in policy.__dict__):
                    raise TypeError("retriever cosine floor policy must be an ordinary method")
                try:
                    inspect.signature(policy, follow_wrapped=False).bind(backend, config.floor)
                except (TypeError, ValueError):
                    raise TypeError("retriever cosine floor policy cannot bind the configured floor") from None
                # Native hybrid scores are reciprocal ranks, not similarities.
                # Bind configuration to the cosine channel; never floor fusion.
                configured = policy(backend, config.floor)
                _validate_retriever(configured)
                return make_retrieval_tools(configured, top_k=config.top_k, floor=None,
                                            index=config.index, source_refs=refs, tier=config.tools)
            return make_retrieval_tools(backend, top_k=config.top_k, floor=config.floor,
                                        index=config.index, source_refs=refs, tier=config.tools)
        indexes = ctx.binding.get("indexes", {})
        binding = indexes.get(config.index) if isinstance(indexes, Mapping) else None
        if not isinstance(binding, Mapping):
            raise ValueError("retrieval index has no configured adapter")
        from agentogami.adapters.http.connector import DestinationContract
        from .http import HttpRetriever, HttpRetrievalToolset
        contract = DestinationContract(scheme=binding["scheme"], host=binding["host"],
                                       credential=SecretRef.model_validate(binding["credential"]), idempotency_header=None)
        backend = HttpRetriever(None, timeout_s=binding["timeout_s"])
        # No refs here: a hosted index's passages are not rows of the local knowledge store.
        parts = make_retrieval_tools(backend, top_k=config.top_k, floor=config.floor)
        [tools] = parts.toolsets
        managed = HttpRetrievalToolset(tuple(tools.toolset.tools.values()), backend=backend, contract=contract,
                                       secret=ctx.secret, env=ctx.env, client_factory=self._http_client_factory)
        return parts.model_copy(update={"toolsets": (ToolsetBinding(toolset=managed, specs=tools.specs),)})


# Preserve creation-time identity even if a trusted extension replaces the public
# export before the offline conformance fixtures are imported (04.33 F1).
_SHIPPED_DESCRIPTOR = RetrievalDescriptor()
descriptor = _SHIPPED_DESCRIPTOR
