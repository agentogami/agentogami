"""part 1: the gateway records how long a person waits for the first word of each model request.

pilot_client's production lesson: no thinking setting was sent, the
provider's default wrote about 1,000 hidden thinking tokens before every answer, and the first word came after a median of
10 s, about 95% of the turn. Nobody saw it until someone measured time to first word. So every settled attempt's record
(`attempt.settled`, written by the brake, the reservations' one writer) now carries `timing`:

- a stream: `first_event_ms`, from sending to the first event of any kind the SDK gives (a thinking part's start counts);
  `first_word_ms`, from sending to the first content a person would see (text or a tool call, never thinking, never a ping
  or an empty delta), absent when none came; `total_ms`, from sending to the provider's last event;
- a request that is not streamed: `total_ms` only.

Time is read from the gateway's progress clock (`ProgressClock`), so a census `VirtualClock` plays the waits here in
no time and the expected values are the frames' own delays.
"""

from __future__ import annotations

from typing import Any

import pytest
from gateway_harness import WIRES, BudgetDb, gateway, run_deps
from sqlalchemy.ext.asyncio import AsyncEngine
from test_stream_progress import FOX, _closing, _delta, _event, _opening, _run

from agentogami.kernel.gateway import Wire
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census import Paced, Text, VirtualClock


def _thinking_then_text(wire: Wire, clock: VirtualClock) -> Paced:
    """The pilot_client shape: the provider answers after 0.25 s, thinks for about 10 s (two thinking deltas, 1 s and 2.75 s
    after it opened, then 6 s more), then the answer's text comes, and the stream ends 0.5 s later."""
    opening = _opening(wire, "thinking")
    frames: list[tuple[float, bytes]] = [(0.25, opening[0]), *[(0.0, frame) for frame in opening[1:]]]
    frames += [(1.0, _delta(wire, "thinking", "Let me think")), (1.75, _delta(wire, "thinking", " about this."))]
    if wire == "anthropic":
        frames += [
            (0.0, _event("content_block_stop", {"type": "content_block_stop", "index": 0})),
            (6.0, _event("content_block_start", {"type": "content_block_start", "index": 1,
                                                 "content_block": {"type": "text", "text": ""}})),
            (1.0, _event("content_block_delta", {"type": "content_block_delta", "index": 1,
                                                 "delta": {"type": "text_delta", "text": FOX}})),
        ]
    else:
        frames.append((7.0, _delta(wire, "text", FOX)))
    closing = _closing(wire)
    frames += [(0.5, closing[0]), *[(0.0, frame) for frame in closing[1:]]]
    return Paced(tuple(frames), clock)


def _timings(db: BudgetDb, run: Any) -> list[dict[str, Any]]:
    return [event["payload"].get("timing") for event in db.events(run) if event["type"] == "attempt.settled"]


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_a_stream_that_thinks_first_records_its_first_word_after_the_thinking(gateway_db: BudgetDb, wire: Wire) -> None:
    """The first word is the answer's text at 10 s, not the thinking that started first. The first event is the thinking
    part's start: on the anthropic wire its block start when the stream opened (0.25 s); on the openai wire, whose opening
    chunk carries no part, the first reasoning delta (1.25 s). The stream's last event is at 10.5 s."""
    run = gateway_db.seed_run()
    clock = VirtualClock()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [_thinking_then_text(wire, clock)], SqlUnitOfWorkFactory(engine), progress_clock=clock)
        _events, result = await _run(gw, run_deps(run))
        return result

    result = gateway_db.run(go)
    assert result.output == FOX
    first_event = {"anthropic": 250, "openai": 1250}[wire]
    assert _timings(gateway_db, run) == [{"first_event_ms": first_event, "first_word_ms": 10_000, "total_ms": 10_500}]


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_a_request_that_is_not_streamed_records_its_total_only(gateway_db: BudgetDb, wire: Wire) -> None:
    """A request read whole has no first word to measure: its record carries `total_ms` alone (0 on a clock that did not
    move)."""
    run = gateway_db.seed_run()

    async def go(engine: AsyncEngine) -> Any:
        gw = gateway(wire, [Text(FOX)], SqlUnitOfWorkFactory(engine), progress_clock=VirtualClock())
        return await gw.agent.run("hi", deps=run_deps(run))

    result = gateway_db.run(go)
    assert result.output == FOX
    assert _timings(gateway_db, run) == [{"total_ms": 0}]
