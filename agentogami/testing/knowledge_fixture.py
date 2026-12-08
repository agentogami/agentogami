"""04.85: lazy, exact-callback inputs for the async native ingestion checker.

Like TaskLostResponseFixture, declaration performs no I/O or host imports.
Only the offline checker temporarily rebinds real runtime constructor ports.
"""
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

from agentogami.capabilities.knowledge.fixture import KnowledgeLostResponseFixture

__all__ = ["KnowledgeLostResponseFixture", "setup"]


@contextmanager
def setup(fixture: KnowledgeLostResponseFixture, *, engine, units, fence, authority, budget, http_client, fetcher, artifacts, registry):
    """The offline checker's harness for a `KnowledgeLostResponseFixture` (moved here from the declaration, review F4)."""
    from agentogami.hosts.knowledge import KnowledgeIngestion
    from agentogami.capabilities.knowledge.store import KnowledgeStore
    from agentogami.kernel.gateway.embeddings import GovernedEmbedder
    assert type(fixture.service) is KnowledgeIngestion and type(fixture.embedder) is GovernedEmbedder
    assert fixture.spec.name in {"ingest_pages", "ingest_document", "remove_source"}
    native = fixture.callback.__self__.tools[fixture.spec.name].function
    captured = [cell.cell_contents for cell in native.__closure__ or ()]
    assert any(value is fixture.service for value in captured)
    assert any(value is fixture.embedder for value in captured)
    with ExitStack() as stack:
        for name, value in dict(store=KnowledgeStore(engine), units=units, fence=fence,
                authority=authority, fetcher=fetcher, artifacts=artifacts, registry=registry).items():
            stack.enter_context(patch.object(fixture.service, name, value))
        for name, value in dict(_units=units, _budget=budget, _http_client=http_client).items():
            stack.enter_context(patch.object(fixture.embedder, name, value))
        yield
