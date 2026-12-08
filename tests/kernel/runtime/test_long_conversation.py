"""W6 (H3-01, A2-08): a long conversation continues instead of dead-ending at `limit_reached(context)`.

- `test_a_long_conversation_at_the_brains_window_continues`: a spec that declares the governed `summarizer` role (the
  brain's, `clients/brain/agent.yaml`) is composed with compaction at its main model's window, with no trusted
  `_compaction_window` setting: the only production Composer (`hosts/wiring.py`) passes none. At a 200K window, answers
  of ~45K tokens: without compaction the fifth message no longer fits and every later one stops the same way.
- `test_a_conversation_stuck_at_the_context_limit_can_continue_fresh`: the stopgap for a conversation already stuck
  (review P2's H3-01 probe, `~/agentogami-temp/review-adv/p2/h3_01`): continue-fresh accepts a source that ended
  `limit_reached(context)` (was: 409 NOT_RESUMABLE, "source history is readable"), and the fresh run says why.
"""
from __future__ import annotations

import json

import httpx
import pytest
from pydantic_ai.messages import SystemPromptPart

from execute_harness import Rig, StreamCensus, Turn, spec
from runtime_harness import new_id

from agentogami.contracts import AgentSpec
from agentogami.testing.census.models import CensusTransport, Text

pytestmark = pytest.mark.postgres

HEADINGS = ("Goal", "Constraints & Preferences", "Completed Actions", "Active State", "Blocked",
            "Key Decisions", "Errors & Fixes", "Resolved Questions", "Relevant Files", "Critical Context")


def _summary(text: str) -> str:
    return "\n\n".join("## " + heading + "\n" + (text if i == 0 else "None.") for i, heading in enumerate(HEADINGS))


class _WithSummaries(StreamCensus):
    """The main role's requests (streamed) answer from the script; the summarizer's (not streamed) from `summaries`."""

    def __init__(self, turns, summaries: CensusTransport) -> None:
        super().__init__(turns)
        self.summaries = summaries

    async def handle_async_request(self, request):
        if json.loads(await request.aread()).get("stream") is not True:
            return await self.summaries.handle_async_request(request)
        return await super().handle_async_request(request)


def _send(rig, runtime, session_id, text):
    async def send():
        await runtime.start(rig.principal(), session_id, text, new_id("key"))
        [lease] = await runtime.claim("worker-a", 1)
        await runtime.execute(lease)
        result = await runtime.result(lease.run_id, rig.principal())
        return lease.run_id, result.status.value, getattr(result.limit_reason, "value", None)
    return send()


def _long_conversation(runtime_db, raw, **rig_options):
    """Seven ~45K-token answers at a 200K window, for the spec `raw`; (rig, summaries, statuses)."""
    summaries = CensusTransport("anthropic", [Text(_summary(f"SUMMARY-{number} of the design.")) for number in range(6)])
    rig = Rig(runtime_db, [], window=200_000, agent=AgentSpec.model_validate(raw), **rig_options)
    rig.census = _WithSummaries([Turn(text="a" * 180_000, chunk_chars=30_000) for _ in range(7)], summaries)
    statuses = []

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as http:
            runtime = await rig.wired(engine, http)
            for number in range(7):
                statuses.append((await _send(rig, runtime, rig.session_id, f"question {number}"))[1:])

    runtime_db.run(go)
    return rig, summaries, statuses


def _assert_compacted(rig, summaries, statuses, *, status_block):
    assert statuses == [("completed", None)] * 7, statuses
    # Question 4 (4 answers, 180K) summarizes questions 0-1; question 5 reuses it (summary + 3 answers, under 150K);
    # question 6 crosses the trigger again and folds the first summary into the second.
    assert len(summaries.requests) == 2, "one summary each time the projected request crossed the trigger"
    bodies = rig.census.bodies()
    assert "<untrusted_history_summary>" in json.dumps(bodies[-1]["messages"])
    assert "SUMMARY-0 of the design." in summaries.requests[1].body.decode(), "the previous summary was not folded in"
    # The resident brain (profile `operator`) shows its model the status block; a designed agent does not (W11a review):
    # no time, cost, request or tool-call lines, whatever the audience.
    assert all(("[status block:" in json.dumps(body["messages"])) is status_block for body in bodies)
    if not status_block:
        text = json.dumps(bodies)
        assert not any(word in text for word in ("status block", "- cost:", "- model requests:", "- tool calls:", "- time:"))
    projected = ["<untrusted_history_summary>" in json.dumps(body["messages"]) for body in bodies]
    assert projected == [False] * 4 + [True] * 3
    assert [("[protected context:" in json.dumps(body["messages"])) for body in bodies] == projected, (
        "the protected block repeats the latest input: only a projected request carries it")


def test_a_long_conversation_at_the_brains_window_continues(runtime_db):
    raw = spec().model_dump(mode="json")
    raw["models"]["summarizer"] = dict(raw["models"]["main"])  # the role the brain's agent.yaml declares
    # compose shows the brain the status block by its profile (`operator`); this fixture is the assist example, so the rig's
    # own switch stands for it
    _assert_compacted(*_long_conversation(runtime_db, raw, status_block=True), status_block=True)


def test_a_designed_agent_compacts_a_long_conversation_at_its_own_window(runtime_db):
    """W11a: the same conversation, for an agent the brain designs. Its spec is the designer's draft
    (`new_draft`, which declares the `summarizer` role by default), with nothing else added: composed by the same Composer
    every delivery door runs (`hosts/wiring.py`: Go live's served deployment, the appliance, the exported code), it compacts at
    its own main model's window. The summarizer asks for 10,000 output tokens on a row that gives 4,096: the row caps it."""
    from agentogami.hosts import brain_designer_ops as designer
    raw = spec().model_dump(mode="json")
    main = raw["models"]["main"]
    raw["models"] = designer.new_draft("runtime-probe", model=main["model"], max_output_tokens=main["max_output_tokens"]).spec["models"]
    assert raw["models"]["summarizer"]["max_output_tokens"] == 10_000, "fixture: the draft's own summarizer role"
    assert raw.get("audience", "customer") == "customer"   # a customer-facing agent: its requests carry no cost lines
    rig, summaries, statuses = _long_conversation(runtime_db, raw)
    _assert_compacted(rig, summaries, statuses, status_block=False)
    # The example's model row gives 4,096 output tokens, so the summary is asked for under that, not under the 10,000 a
    # roomy row gets: a summary cut at the limit lacks its last headings and is refused (W11a review; the target's own
    # four-fifths rule is in test_designed_compaction.py).
    assert all("never exceed 4096 tokens." in request.body.decode()
               for request in summaries.requests)


def test_an_agent_without_the_summarizer_role_does_not_compact(runtime_db):
    """The role is what switches compaction on: a spec without it (a version built before W11a) runs as before, and a
    conversation this long reaches the fuse instead of a summary."""
    raw = spec().model_dump(mode="json")
    assert "summarizer" not in raw["models"]
    rig, summaries, statuses = _long_conversation(runtime_db, raw)
    assert summaries.requests == []
    assert ("limit_reached", "context") in statuses
    assert not any("<untrusted_history_summary>" in json.dumps(body["messages"]) for body in rig.census.bodies())


def test_a_conversation_stuck_at_the_context_limit_can_continue_fresh(runtime_db):
    rig = Rig(runtime_db, [Turn(text="a" * 100_000, chunk_chars=4_000, output_tokens=25_000) for _ in range(3)]
              + [Turn(text="Picked up where we left off.")], window=64_000)
    seen = {}

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as http:
            runtime = await rig.wired(engine, http)
            runtime._continuation_note = runtime._assembler.continuation_note  # the host's binding (hosts/wiring.py)
            for number in range(4):
                stuck = await _send(rig, runtime, rig.session_id, f"question {number + 1}")
                if stuck[1] != "completed":
                    break
            assert stuck[1:] == ("limit_reached", "context"), stuck
            seen["again"] = await _send(rig, runtime, rig.session_id, "ok")
            fresh = await runtime._continue_fresh(stuck[0], rig.principal(), "Continue the design.", new_id("key"))
            [lease] = await runtime.claim("worker-a", 1)
            assert lease.run_id == fresh
            await runtime.execute(lease)
            seen["fresh"] = fresh, (await runtime.result(fresh, rig.principal())).status.value

    runtime_db.run(go)
    assert seen["again"][1:] == ("limit_reached", "context"), "fixture: the conversation is stuck"
    fresh, status = seen["fresh"]
    assert status == "completed"
    [first, *_] = rig.stored(fresh)
    [note] = [part.content for part in first.parts if isinstance(part, SystemPromptPart)]
    assert note.startswith("Fresh continuation. The earlier conversation reached the model's context limit")
    assert "a" * 1_000 not in json.dumps(rig.census.bodies()[-1]["messages"]), "the fresh run re-sent the old history"


def test_continue_fresh_still_refuses_a_readable_source_stopped_by_another_limit(runtime_db):
    """W6 review: the stopgap is for `limit_reached(context)` only. A readable conversation stopped by another limit
    (here the money brake, `budget`) continues ordinarily, so continue-fresh still answers 409 NOT_RESUMABLE."""
    from execute_harness import LIMITS, LOOK, Call
    from agentogami.contracts import Conflict, ConflictKind

    rig = Rig(runtime_db, [Turn(text="Step one is done.", calls=(Call(LOOK, {"key": "a"}),)), Turn(text="never")],
              limits=LIMITS.model_copy(update={"spend": 1}))  # the first request spends it all
    seen = {}

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as http:
            runtime = await rig.wired(engine, http)
            run_id, *stopped = await _send(rig, runtime, rig.session_id, "question")
            seen["stopped"] = tuple(stopped)
            with pytest.raises(Conflict) as refused:
                await runtime._continue_fresh(run_id, rig.principal(), "start over", new_id("key"))
            seen["refused"] = refused.value.kind, str(refused.value)

    runtime_db.run(go)
    assert seen["stopped"] == ("limit_reached", "budget"), "fixture: a readable run stopped by the money brake"
    assert seen["refused"][0] is ConflictKind.NOT_RESUMABLE and "history is readable" in seen["refused"][1]
