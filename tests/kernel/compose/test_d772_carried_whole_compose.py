"""An agent whose retrieval config says `search: false` carries all its documents whole and has no knowledge tools; a host that
cannot place those documents (no pinned hook on its retrieval port: a hosted index, a bare composer) refuses it before any model
request, because the agent would have neither its documents nor a way to search them."""
from __future__ import annotations

import httpx
import pytest
from compose_harness import EXAMPLE, ToolCallCensus, composer

from agentogami.contracts import SpecRejected
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import Text
from test_retrieval_capability import retrieval_spec

SOURCE = "ab" * 32


@pytest.mark.postgres
def test_a_host_that_cannot_place_the_documents_refuses_an_agent_that_searches_nothing(compose_db):
    wire = ToolCallCensus("anthropic", [Text("must not request")])

    async def go(engine):
        async with httpx.AsyncClient(transport=wire) as http:
            made = composer(SqlUnitOfWorkFactory(engine), client_root=EXAMPLE, http_client=http,
                            catalog={"retrieval": "agentogami.capabilities.retrieval.descriptor:descriptor"})
            reference = await made.register(retrieval_spec(sources=[SOURCE], search=False,
                                                           pinned=[{"source": SOURCE, "sha256": "1" * 64}]))
            with pytest.raises(SpecRejected, match="carries"):
                await made.assemble(reference)
            assert wire.requests == []

    compose_db.run(go)
