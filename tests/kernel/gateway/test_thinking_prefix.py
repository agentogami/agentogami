"""The gateway sends a thinking block again only after the prefix it was written after (`gateway/thinking.py`).

The attack is a history whose earlier content changed (a compaction, a shortened result, an edited message, new tools): every
thinking block written before the change is left out of the request copy, deliberately and logged, and never sent for the
provider to drop or refuse. Blocks written before nothing changed, and blocks written after the change, are sent.
"""
from __future__ import annotations

import logging
from dataclasses import replace

from pydantic_ai.messages import (
    ModelRequest, ModelResponse, TextPart, ThinkingPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.tools import ToolDefinition

from agentogami.kernel.gateway.thinking import PREFIX_KEY, fresh_thinking, prefix_stamp, with_prefix

TOOLS = ModelRequestParameters(function_tools=[ToolDefinition(name="lookup", description="Look one thing up.")])


def answered(history, parameters, thinking, *, call=True):
    """`history` and the response a model wrote after it, with thinking, stamped as the gateway stamps it."""
    parts = [ThinkingPart(content=thinking, signature=f"sig-{thinking}")]
    parts.append(ToolCallPart("lookup", {"q": thinking}, tool_call_id=f"call-{thinking}") if call else TextPart("done"))
    return [*history, with_prefix(ModelResponse(parts=parts), prefix_stamp(parameters, history))]


def result(history, thinking):
    return [*history, ModelRequest(parts=[ToolReturnPart("lookup", "found", tool_call_id=f"call-{thinking}")])]


def thinking_of(messages):
    return [part.content for message in messages if isinstance(message, ModelResponse)
            for part in message.parts if isinstance(part, ThinkingPart)]


def conversation():
    history = [ModelRequest(parts=[UserPromptPart("Find the opening hours.")])]
    history = result(answered(history, TOOLS, "first"), "first")
    return result(answered(history, TOOLS, "second"), "second")


def test_an_unchanged_history_sends_every_thinking_block_as_it_was():
    history = conversation()
    sent = fresh_thinking(history, TOOLS)
    assert thinking_of(sent) == ["first", "second"]
    assert all(new is old for new, old in zip(sent, history)), "nothing is copied when nothing changed"


def test_an_edited_earlier_message_leaves_out_the_thinking_after_it_and_says_so(caplog):
    caplog.set_level(logging.INFO, logger="agentogami.kernel.gateway.thinking")
    history = conversation()
    edited = list(history)
    edited[2] = ModelRequest(parts=[ToolReturnPart("lookup", "[shortened]", tool_call_id="call-first")])  # after "first"
    sent = fresh_thinking(edited, TOOLS)
    assert thinking_of(sent) == ["first"], "the block after the edit is left out, the one before it is kept"
    assert [part.part_kind for part in sent[3].parts] == ["tool-call"], "the response keeps its call"
    assert thinking_of(history) == ["first", "second"], "the stored history is not changed"
    [line] = [record for record in caplog.records if "thinking left out" in record.getMessage()]
    assert line.thinking_left_out == 1 and line.from_message == 3


def test_a_block_written_after_the_change_is_kept_and_the_older_one_stays_out():
    history = conversation()
    edited = list(history)
    edited[0] = ModelRequest(parts=[UserPromptPart("Find the opening hours, please.")])
    sent = fresh_thinking(edited, TOOLS)
    assert thinking_of(sent) == []
    later = answered(sent, TOOLS, "third", call=False)            # the model wrote this after the changed prefix
    again = fresh_thinking([*edited, later[-1]], TOOLS)
    assert thinking_of(again) == ["third"], "the old blocks stay out, the new one is kept"


def test_new_tools_or_a_response_with_no_record_leave_the_thinking_out():
    history = conversation()
    other = ModelRequestParameters(function_tools=[ToolDefinition(name="lookup", description="Look one thing up again.")])
    assert thinking_of(fresh_thinking(history, other)) == [], "a changed tool description changes every block's prefix"
    unstamped = [replace(message, metadata=None) if isinstance(message, ModelResponse) else message for message in history]
    assert thinking_of(fresh_thinking(unstamped, TOOLS)) == [], "a block with no record of its prefix is not sent"
    assert all(PREFIX_KEY not in (message.metadata or {}) for message in unstamped if isinstance(message, ModelResponse))


# --------------------------------------------------------------------------------------------
# Through the governed model: every response is stamped, and a changed history is sent without the stale thinking
# --------------------------------------------------------------------------------------------

import json  # noqa: E402

import pytest  # noqa: E402
from pydantic_ai import Agent  # noqa: E402

from agentogami.kernel.gateway.guard import ModelGuard  # noqa: E402
from agentogami.kernel.state import SqlUnitOfWorkFactory  # noqa: E402
from agentogami.testing.census.models import Text, ToolCall  # noqa: E402
from gateway_harness import gateway, run_deps  # noqa: E402


def _sent_thinking(request):
    return [block.get("signature") for message in json.loads(request.body)["messages"] if message["role"] == "assistant"
            for block in message["content"] if isinstance(block, dict) and block.get("type") == "thinking"]


@pytest.mark.postgres
@pytest.mark.parametrize("stream", [False, True], ids=["request", "stream"])
def test_the_governed_model_stamps_each_response_and_leaves_out_thinking_whose_prefix_changed(gateway_db, stream):
    run = gateway_db.seed_run()
    seen = {}

    async def go(engine):
        gw = gateway("anthropic", [ToolCall("lookup", {"q": "hours"}, thinking="Look the hours up."), Text("Open at 9."),
                                   Text("Again: 9."), Text("Edited: 9.")], SqlUnitOfWorkFactory(engine))
        agent = Agent(gw.model, deps_type=type(run_deps(run)), capabilities=[ModelGuard(gw.ledger, gw.model)])

        @agent.tool_plain
        def lookup(q: str) -> str:
            return "Open 9 to 5."

        async def ask(prompt, history=None):
            if not stream:
                return (await agent.run(prompt, deps=run_deps(run), message_history=history)).all_messages()
            async with agent.run_stream(prompt, deps=run_deps(run), message_history=history) as result:
                await result.get_output()
            return result.all_messages()

        first = await ask("When do you open?")
        seen["stamped"] = [message.metadata.get(PREFIX_KEY) for message in first if isinstance(message, ModelResponse)]
        await ask("And tomorrow?", first)                       # the same history: the thinking goes back
        edited = [ModelRequest(parts=[UserPromptPart("When do you open on Monday?")]), *first[1:]]
        await ask("And tomorrow?", edited)                      # the first message changed: the thinking stays out
        seen["requests"] = gw.transport.requests
    gateway_db.run(go)
    assert all(seen["stamped"]), "every response the gateway handed back carries its prefix digest"
    first, second, same, edited = seen["requests"]
    assert _sent_thinking(second) == ["census-sig-0"], "within the run, the block goes back with its signature"
    assert _sent_thinking(same) == ["census-sig-0"], "on the next turn, with the same history, it goes back too"
    assert _sent_thinking(edited) == [], "after an edit before it, the block is not sent"


@pytest.mark.postgres
@pytest.mark.parametrize("stream", [False, True], ids=["request", "stream"])
def test_a_repaired_attempts_answer_is_stamped_with_what_that_attempt_sent(gateway_db, stream):
    """review 1 finding 6, with the one-shot signature repair (02.57, `model._after`): the repaired attempt sends the
    history without its signed blocks, so its answer was written after that prefix. The stamp says so: on the next request,
    where the stored history sends the older blocks again, the answer's own thinking is left out (it was written after a
    prefix without them), and the older block, whose prefix is unchanged, goes back as before."""
    from agentogami.testing.census.models import Error
    run = gateway_db.seed_run()
    seen = {}

    async def go(engine):
        rejected = Error(400, "messages.1.content.0: Invalid signature in thinking block", code="invalid_request_error")
        gw = gateway("anthropic", [ToolCall("lookup", {"q": "hours"}, thinking="Look the hours up."), Text("Open at 9."),
                                   rejected, ToolCall("lookup", {"q": "monday"}, thinking="Look Monday up."), Text("9 too.")],
                     SqlUnitOfWorkFactory(engine))
        agent = Agent(gw.model, deps_type=type(run_deps(run)), capabilities=[ModelGuard(gw.ledger, gw.model)])

        @agent.tool_plain
        def lookup(q: str) -> str:
            return "Open 9 to 5."

        async def ask(prompt, history=None):
            if not stream:
                return (await agent.run(prompt, deps=run_deps(run), message_history=history)).all_messages()
            async with agent.run_stream(prompt, deps=run_deps(run), message_history=history) as result:
                await result.get_output()
            return result.all_messages()

        first = await ask("When do you open?")
        seen["messages"] = await ask("And on Monday?", first)
        seen["requests"] = gw.transport.requests
    gateway_db.run(go)
    messages = seen["messages"]
    older, repaired = [[part.signature for part in message.parts if isinstance(part, ThinkingPart)]
                       for message in messages if isinstance(message, ModelResponse)
                       and any(isinstance(part, ThinkingPart) for part in message.parts)]
    _, _, rejected, repair, after = seen["requests"]
    assert _sent_thinking(rejected) == older and _sent_thinking(repair) == [], "fixture: the repair sent no signed block"
    assert _sent_thinking(after) == older, "the repaired answer's thinking is not sent after a prefix it never saw"


@pytest.mark.postgres
@pytest.mark.parametrize("wire", ["anthropic", "openai"])
def test_the_memory_index_is_the_last_system_part_on_both_wires_the_same_on_every_request_and_never_stored(gateway_db, wire):
    """The request tail sends the person's memory index as the last system part,
    after the shared instructions (dynamic, so the anthropic system marker stays on the shared part), the same bytes on every
    request of the conversation, so each later request extends the earlier one; no message the run keeps holds it."""
    from agentogami.kernel.context.tail import RequestTail
    from agentogami.kernel.events.estimate import estimate_tokens_rough
    run = gateway_db.seed_run()
    index = '<untrusted_tool_result source="memory_index">\nName: Sara. Prefers short answers.\n</untrusted_tool_result>'
    seen = {}

    async def memory(identity, messages):
        return index

    async def go(engine):
        # M3 (second review): the anthropic model's cache markers on, so the system marker's place is asserted
        changes = {"census-model": {"cache": "on"}} if wire == "anthropic" else None
        gw = gateway(wire, [ToolCall("lookup", {"q": "hours"}), Text("Open at 9.")], SqlUnitOfWorkFactory(engine),
                     provider_changes=changes)
        agent = Agent(gw.model, instructions="Answer the shop's questions.", deps_type=type(run_deps(run)),
                      capabilities=[ModelGuard(gw.ledger, gw.model), RequestTail(memory=memory)])

        @agent.tool_plain
        def lookup(q: str) -> str:
            return "Open 9 to 5."

        result = await agent.run("When do you open?", deps=run_deps(run))
        seen["bodies"] = [json.loads(request.body) for request in gw.transport.requests]
        seen["kept"] = json.dumps([message.model_dump(mode="json") if hasattr(message, "model_dump") else repr(message)
                                   for message in result.all_messages()], default=str)
    gateway_db.run(go)
    first, second = seen["bodies"]
    if wire == "anthropic":
        systems = [body["system"] for body in (first, second)]
        assert systems[0] == systems[1] and systems[0][-1]["text"] == index, "the last system block, the same on each"
        for system in systems:   # the system marker on the last shared block, never on the memory part
            assert [index for index, block in enumerate(system) if "cache_control" in block] == [len(system) - 2], system
        assert second["messages"][:len(first["messages"])] == first["messages"]
    else:
        heads = [[message for message in body["messages"] if message["role"] in ("system", "developer")] for body in (first, second)]
        assert heads[0] == heads[1] and heads[0][-1]["content"] == index, "the last system message, the same on each"
        assert "Answer the shop" in json.dumps(heads[0][:-1]), "after the shared instructions"
        rest = [[message for message in body["messages"] if message["role"] not in ("system", "developer")] for body in (first, second)]
        assert rest[1][:len(rest[0])] == rest[0]
    assert "Name: Sara" not in seen["kept"], "no message the run keeps holds the index"
    print(f"\n{wire}: memory part about {estimate_tokens_rough(index)} tokens on each request, none stated in the messages")
