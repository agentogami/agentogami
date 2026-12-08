"""04.85 trusted host binding, like RetrievalDescriptor's injected retrievers.

The host supplies one scoped ingestion service and its guarded page discovery;
composition supplies only the governed embedding role. No provider is built here.
"""
from pydantic import BaseModel, ConfigDict


class KnowledgeConfig(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


class KnowledgeDescriptor:
    id = "knowledge"
    version = "1.0.0"
    provides = frozenset({"knowledge"})
    requires = frozenset()
    config_model = KnowledgeConfig
    kernel_compat = ">=0.1.0,<2.0.0"

    def __init__(self, *, service=None, discovery=None):
        self.service, self.discovery = service, discovery

    def build(self, ctx):
        KnowledgeConfig.model_validate(ctx.config)
        from .adapter import make_knowledge_tools
        # 05.38: the shipped catalog entry takes the trusted host's private binding (never an injected
        # service of a lookalike descriptor); a host-injected instance keeps its own service and discovery.
        host = getattr(ctx, "_knowledge", None)
        service, discovery = (self.service, self.discovery) if host is None else (host.service, host.discovery)
        if service is None:
            raise ValueError("knowledge requires the trusted host's ingestion service")
        return make_knowledge_tools(service, ctx.models("embedding"), discovery=discovery)


# Creation-time identity, as retrieval's: the host handle reaches only this exact descriptor (see build_parts).
_SHIPPED_DESCRIPTOR = KnowledgeDescriptor()
descriptor = _SHIPPED_DESCRIPTOR
