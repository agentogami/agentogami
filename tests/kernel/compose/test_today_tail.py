"""The date reaches a built agent in layer 7 only, so a new day leaves the stable prefix alone.

The same built agent and prompt on two days: the instructions (`system`), the tool definitions and the history are the same
bytes; only the last block of the last message, the layer-7 line, differs. The brain-like operator spec gets no date. The run's
stored messages never hold it (layer 7 is a copy of the request, context/tail.py).
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

import httpx
import pytest
from compose_harness import BudgetDb, ToolCallCensus, ToolUse, composer, fixed_ceiling, run_deps
from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import ExecLimits
from agentogami.kernel.dispatch.execution import _ExecutionBinding
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census.models import Text
from test_reply_language_tail import LIMITS, PLAIN, _NoBackend, _spec

DAY_ONE = datetime(2026, 10, 29, 9, 0, tzinfo=timezone.utc)
DAY_TWO = datetime(2026, 10, 30, 9, 0, tzinfo=timezone.utc)


def _run(db: BudgetDb, spec, day: datetime, *, operator: bool = False) -> tuple[list[dict[str, Any]], bytes]:
    run = db.seed_run()
    census = ToolCallCensus("anthropic", [ToolUse("probe.deps"), Text("done")])
    stored: list[bytes] = []

    async def go(engine: AsyncEngine) -> None:
        made = composer(SqlUnitOfWorkFactory(engine), http_client=httpx.AsyncClient(transport=census),
                        ceiling=fixed_ceiling(["probe.deps"]))
        made._clock, made._dated = (lambda: day), True   # as hosts/wiring.py sets it
        if operator:
            made._execution = _ExecutionBinding(_NoBackend(), "isolated", ExecLimits(
                cpus=1, memory_bytes=64, max_processes=1, wall_time_s=10, output_bytes=1024),
                {"probe.exec": lambda action: None}, "dev")
        assembled = await made.assemble(await made.register(spec))
        result = await assembled.engine.run("4412", deps=run_deps(run, assembled.ceiling, scopes=("probe.read",)),
                                            usage_limits=LIMITS)
        # the stored parts, without each request's record of what it stated (the record holds the statements)
        stored.append(ModelMessagesTypeAdapter.dump_json([replace(message, metadata=None) if isinstance(message, ModelRequest)
                                                          else message for message in result.all_messages()]))

    db.run(go)
    return [json.loads(request.body) for request in census.requests], stored[0]


@pytest.mark.postgres
def test_a_new_day_moves_only_layer_7_of_a_built_agent(compose_db: BudgetDb) -> None:
    spec = _spec("today-built", PLAIN)
    one, stored = _run(compose_db, spec, DAY_ONE)
    two, _ = _run(compose_db, spec, DAY_TWO)
    assert len(one) == len(two) == 2
    for number, (first, second) in enumerate(zip(one, two), start=1):
        assert first["system"] == second["system"], f"request {number}: the stable instructions changed with the day"
        assert first["tools"] == second["tools"], f"request {number}: the tool definitions changed with the day"
        # The date is stated after the person's message and kept there; nothing else moves with the day
        assert first["messages"][0]["content"][-1]["text"] == "Today is 2026-10-29 (UTC)."
        assert second["messages"][0]["content"][-1]["text"] == "Today is 2026-10-30 (UTC)."
        assert first["messages"][0]["content"][:-1] == second["messages"][0]["content"][:-1]
        assert first["messages"][1:] == second["messages"][1:], f"request {number}: the history changed with the day"
        assert "Today is" not in json.dumps(first["system"]), "the date is never in the stable part"
    assert b"Today is" not in stored, "the date was stored in the run's messages"


@pytest.mark.postgres
def test_a_composer_the_host_did_not_date_sends_no_date(compose_db: BudgetDb) -> None:
    """The date is the serving host's (its clock; hosts/wiring.py turns it on for every door, the try-out and the self-test)."""
    run = compose_db.seed_run()
    census = ToolCallCensus("anthropic", [Text("done")])

    async def go(engine: AsyncEngine) -> None:
        made = composer(SqlUnitOfWorkFactory(engine), http_client=httpx.AsyncClient(transport=census),
                        ceiling=fixed_ceiling([]))
        assembled = await made.assemble(await made.register(_spec("today-undated", PLAIN)))
        await assembled.engine.run("4412", deps=run_deps(run, assembled.ceiling), usage_limits=LIMITS)

    compose_db.run(go)
    assert "Today is" not in census.requests[0].body.decode()


@pytest.mark.postgres
def test_the_brain_like_operator_gets_no_date(compose_db: BudgetDb) -> None:
    bodies, _ = _run(compose_db, _spec("today-brain", PLAIN, profile="operator", audience="internal"), DAY_ONE,
                     operator=True)
    assert not any("Today is" in json.dumps(body) for body in bodies)


@pytest.mark.postgres
def test_the_date_follows_the_reply_language_line_in_the_same_block(compose_db: BudgetDb) -> None:
    """Hermes's volatile order ends with the timestamp: the client's text, the language line, then the date."""
    from test_reply_language_tail import ENGLISH, ENGLISH_PROMPT
    run = compose_db.seed_run()
    census = ToolCallCensus("anthropic", [Text("done")])

    async def go(engine: AsyncEngine) -> None:
        made = composer(SqlUnitOfWorkFactory(engine), http_client=httpx.AsyncClient(transport=census),
                        ceiling=fixed_ceiling([]))
        made._clock, made._dated = (lambda: DAY_ONE), True
        assembled = await made.assemble(await made.register(_spec("today-order", PLAIN)))
        await assembled.engine.run(ENGLISH_PROMPT, deps=run_deps(run, assembled.ceiling), usage_limits=LIMITS)

    compose_db.run(go)
    [request] = census.requests
    assert json.loads(request.body)["messages"][-1]["content"][-1]["text"] == ENGLISH + "\n\nToday is 2026-10-29 (UTC)."
