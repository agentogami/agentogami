"""H1-02: a provider refusal that carries partial text ends the run failed with the SDK's `ContentFilterError`.

classifies a refused run structurally (`ContentFilterError` on `run.failed`) and says the model's partial text is
never shown. The SDK raises that error only for an EMPTY refusal (pydantic_ai 1.107.1 `_agent_graph.py:CallToolsNode`,
L1117-1130): a response with text and `finish_reason == "content_filter"` (the openai wire's `content_filter`, the
anthropic wire's `refusal` stop reason) completed the run, with the refused words as its answer. The gateway now raises
the error itself, from the finish reason and whatever the response carries, after the attempt is settled from its usage
(the provider billed the answer it refused to finish). The text already streamed to live viewers cannot be taken back; what
changes is the run: it is not `completed`, so nothing reads the partial text as an answer or as history.

Both paths and both wires, on the census transport with 02.60's real brake on a migrated schema (`postgres`).
"""

from __future__ import annotations

from typing import Any

import pytest
from gateway_harness import WIRES, BudgetDb, gateway, run_deps
from pydantic_ai.exceptions import ContentFilterError
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.kernel.gateway import Wire
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import Text

PARTIAL = "Sure. The private details of customer 42 are"
COST = 120 * 2 + 30 * 5
"""What the harness's `price` makes of 120 input and 30 output tokens."""


def _refused(**kwargs: Any) -> Text:
    return Text(PARTIAL, input_tokens=120, output_tokens=30, chunk_chars=5, finish="content_filter", **kwargs)


@pytest.mark.postgres
@pytest.mark.parametrize("streamed", [True, False], ids=["streamed", "requested"])
@pytest.mark.parametrize("wire", WIRES)
def test_a_refusal_with_partial_text_fails_the_run_as_a_content_filter(
    gateway_db: BudgetDb, wire: Wire, streamed: bool
) -> None:
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_refused()], SqlUnitOfWorkFactory(engine))
        with pytest.raises(ContentFilterError) as caught:
            if streamed:
                async with gw.agent.run_stream_events("hi", deps=run_deps(run)) as events:
                    async for _event in events:
                        pass
            else:
                await gw.agent.run("hi", deps=run_deps(run))
        return gw, caught.value

    gw, error = gateway_db.run(go)
    assert PARTIAL not in str(error), "the error never carries the model's partial text"
    assert len(gw.transport.requests) == 1  # a refusal is never retried
    [reservation] = gateway_db.reservations(run)
    assert (reservation["status"], reservation["held"], reservation["actual"]) == ("settled", 0, COST)


@pytest.mark.postgres
def test_a_summary_is_left_to_the_sdk(gateway_db: BudgetDb) -> None:
    """The summarizer's and the judge's responses are read by the platform, not as an answer to a person or a run
    (`GovernedModel._answers_for_people`, the one condition for both): the gateway leaves their refusals to the SDK, which
    raises the error for an empty refusal only (H1-02 is for the answering roles). The judge needs its live request binding,
    so the summarizer stands for both."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway("anthropic", [_refused()], SqlUnitOfWorkFactory(engine))
        gw.model.role = "summarizer"
        return await gw.agent.run("hi", deps=run_deps(run))

    assert gateway_db.run(go).output == PARTIAL
