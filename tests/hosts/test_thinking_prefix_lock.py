"""Between two consecutive requests of one conversation, nothing before a replayed thinking block changes.

Anthropic's preserved thinking ties each thinking block to everything before it (`system`, `tools` and every earlier message);
"Changing, inserting, moving, or deleting an earlier message counts, whatever its role"
(https://platform.claude.com/docs/en/build-with-claude/preserved-thinking/prefix-checks). Sonnet, Opus and Haiku 5.5 then drop
the block silently or answer 400; Fable and Mythos 5.2 answer 400. The live check of 2026-11-21 (docs/refactor/progress.md) showed
the drop: the request tail of each step was sent and then left out of the next request, so the brain lost its previous step's
reasoning on every tool call.

The lock, over real compose, the real gateway's request building and real Postgres (the census is the model), at the wire:

- every request's `system` and `tools` are the earlier request's, byte for byte;
- every request's messages begin with ALL of the earlier request's messages, byte for byte (cache markers aside): what was sent
  stays, and anything new comes after it (`extends`);
- every thinking block a response carried comes back, with its signature, in every later request of the conversation.

A failure names the first message and block that changed and the text around the change on both sides.

- The brain: a turn with a tool loop (a need recorded, then a refused call: the tail changes on each step), a second turn with its
  own tool call, and a third turn; each turn is a new run that loads the conversation from the store.
- A built agent with knowledge search: a turn with a tool loop, then a second turn after its library card changed.
"""
from __future__ import annotations

import json

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401
from test_api import api_db, no_network, on_the_host  # noqa: F401
from tests.clients.test_brain_client import brain_db  # noqa: F401
from tests.hosts.test_cache_prefix_lock import NEED, _brain, _plain, same_bytes
from wiring_harness import edit_yaml

from agentogami.testing.census.models import CensusTransport, Text, ToolCall

CONTEXT = 80


def _block(value) -> str:
    return json.dumps(_plain(value), ensure_ascii=False, separators=(",", ":"))


def extends(earlier, later, label):
    """`later`'s messages begin with every message of `earlier`, byte for byte (cache markers aside); else an AssertionError
    naming the first message and block that changed, with the text around the change."""
    same_bytes(earlier, later, "system", f"{label}: system")
    same_bytes(earlier, later, "tools", f"{label}: tools")
    old, new = earlier["messages"], later["messages"]
    assert len(new) > len(old), f"{label}: the later request has {len(new)} messages, the earlier {len(old)}"
    for index, (before, after) in enumerate(zip(old, new)):
        if _block(before) == _block(after):
            continue
        a, b = before.get("content"), after.get("content")
        a = a if isinstance(a, list) else [a]
        b = b if isinstance(b, list) else [b]
        at = next((n for n, (x, y) in enumerate(zip(a, b)) if _block(x) != _block(y)), min(len(a), len(b)))
        x = _block(a[at]) if at < len(a) else "<no block>"
        y = _block(b[at]) if at < len(b) else "<no block>"
        inner = next((n for n, (p, q) in enumerate(zip(x, y)) if p != q), min(len(x), len(y)))
        start = max(0, inner - CONTEXT)
        raise AssertionError(
            f"{label}: messages[{index}] ({before.get('role')}) changed at content[{at}] (it had {len(a)} blocks, now {len(b)}); "
            f"before: {x[start:inner + CONTEXT]!r}; now: {y[start:inner + CONTEXT]!r}")


def thinking_blocks(body):
    return [(index, block["signature"], block["thinking"]) for index, message in enumerate(body["messages"])
            if message["role"] == "assistant" and isinstance(message["content"], list)
            for block in message["content"] if isinstance(block, dict) and block.get("type") == "thinking"]


def keeps_thinking(conversation, written, label):
    """Every thinking block the responses wrote (`written`: signature -> (the index of the request it answered, its text))
    is in each later request, with its signature and its text."""
    for number, body in enumerate(conversation):
        sent = {signature: text for _, signature, text in thinking_blocks(body)}
        missing = [signature for signature, (made, text) in written.items() if made < number and sent.get(signature) != text]
        assert not missing, f"{label}: request {number + 1} leaves out the thinking of {missing}"


# ------------------------------------------------------------------------------------------------
# The brain
# ------------------------------------------------------------------------------------------------


STATUS = "[status block:"


def last_texts(body):
    """The text blocks of the request's last message, in order (what this request states comes last in it)."""
    content = body["messages"][-1]["content"]
    return [content] if isinstance(content, str) else [block.get("text", "") for block in content if block.get("type") == "text"]


QUESTION = {"questions": [{"question": "Which report do you want?", "choices": ["Short", "Detailed"], "multi_select": False}]}
FULL = ["tools.read", "tools.execute", "workspace.propose", "workspace.build", "workspace.notes", "workspace.evaluate",
        "tasks.read", "tasks.write", "credentials.write", "memory.read", "memory.write", "woocommerce.read", "woocommerce.write"]


def states_after_an_output_tool(turns, script, label, changed):
    """The checks of the two tests below: every request extends the one before it; each turn's first request states its new
    run's status block; the second turn states the section that changed since the first (`changed` is in it); every thinking
    block is kept."""
    conversation = [body for turn in turns for body in turn]
    for number, (earlier, later) in enumerate(zip(conversation, conversation[1:]), start=1):
        extends(earlier, later, f"{label} request {number + 1}")
    for number, turn in enumerate(turns, start=1):
        assert any(text.startswith(STATUS) for text in last_texts(turn[0])), f"{label} turn {number}: no status block"
    assert any(changed in text for text in last_texts(turns[1][0])), f"{label}: turn 2 does not state what changed"
    written = {f"census-sig-{index}": (index, call.thinking) for index, call in enumerate(script)
               if isinstance(call, ToolCall) and call.thinking}
    keeps_thinking(conversation, written, label)


@pytest.mark.postgres
def test_after_a_question_card_the_next_turn_still_states_what_changed(brain_api_db, brain_client, tmp_path):
    """Review 1 of finding 1: a turn that ends in an output tool (here the question card, `final_result`) leaves a stored
    tool-return request, which the SDK merges with the next run's request into a new request without metadata. What the next
    turn states must still be sent: its new run's status block, and a section that changed (the needs the first turn
    recorded). Presence, not only an unchanged prefix: an omission is byte-stable."""
    script = [ToolCall("record_needs", {"statements": NEED}, thinking="Record the need first."),
              ToolCall("final_result", QUESTION, thinking="Ask which report."),
              ToolCall("record_needs", {"statements": "Staff answer in under a minute"}, thinking="One more need."),
              Text("Here is the plan."), Text("Hello again.")]
    turns, _ = _brain(brain_api_db, brain_client, tmp_path, script,
                      [(0, "Help café staff answer customers."), (0, "Short."), (0, "What next?")])
    assert [len(turn) for turn in turns] == [2, 2, 1], [len(turn) for turn in turns]
    states_after_an_output_tool(turns, script, "question card", NEED)   # the needs the first turn recorded


@pytest.mark.postgres
def test_after_a_work_recommendation_the_next_turn_still_states_what_changed(brain_api_db, brain_client, tmp_path):
    """The same for Chat's other output tool, `recommend_work` (offered with the scopes that give Work more tools); the whole
    conversation is in Chat, so its tool list does not change."""
    import yaml
    path = brain_client / "deploy/dev.yaml"
    deploy = yaml.safe_load(path.read_text(encoding="utf-8"))
    deploy["identity"]["tokens"][0]["scopes"] = FULL
    path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
    script = [ToolCall("record_needs", {"statements": NEED}, thinking="Record the need first."),
              ToolCall("recommend_work", {"required_capability": "tasks"}, thinking="This needs Work."),
              ToolCall("record_needs", {"statements": "Staff answer in under a minute"}, thinking="One more need."),
              Text("Here is the plan."), Text("Hello again.")]
    turns, _ = _brain(brain_api_db, brain_client, tmp_path, script,
                      [(0, "Help café staff answer customers.", "chat"), (0, "Go on.", "chat"), (0, "What next?", "chat")])
    assert [len(turn) for turn in turns] == [2, 2, 1], [len(turn) for turn in turns]
    assert "Recommend only" not in json.dumps(turns[1][0]), "the recommendation was refused: not offered"
    # Chat records no needs (a Work-only write): what changed is the pointer line's count of the client's messages
    states_after_an_output_tool(turns, script, "work recommendation", "client said: 2 messages")


@pytest.mark.postgres
def test_the_brain_only_adds_to_its_conversation_and_keeps_every_thinking_block(brain_api_db, brain_client, tmp_path):
    script = [ToolCall("record_needs", {"statements": NEED}, thinking="The client gave a need; record it first."),
              ToolCall("propose_agent_ops", {"workspace_id": "ws_000000000000", "ops": []},
                       thinking="Try an empty change to see the draft's state."),          # refused: a failed attempt
              Text("Noted."),
              ToolCall("record_needs", {"statements": "Staff answer in under a minute"}, thinking="One more need."),
              Text("Here is the plan."),
              Text("Hello again.")]
    turns, _ = _brain(brain_api_db, brain_client, tmp_path, script,
                      [(0, "Help café staff answer customers."), (0, "Add: fast answers."), (0, "What next?")])
    assert [len(turn) for turn in turns] == [3, 2, 1], [len(turn) for turn in turns]
    conversation = [body for turn in turns for body in turn]
    for number, (earlier, later) in enumerate(zip(conversation, conversation[1:]), start=1):
        extends(earlier, later, f"brain request {number + 1}")
    written = {f"census-sig-{index}": (index, call.thinking) for index, call in enumerate(script)
               if isinstance(call, ToolCall) and call.thinking}
    keeps_thinking(conversation, written, "brain")


# ------------------------------------------------------------------------------------------------
# A built agent with knowledge search
# ------------------------------------------------------------------------------------------------


@pytest.mark.postgres
def test_a_built_agent_only_adds_to_its_conversation_across_a_tool_loop_and_a_second_turn(api_db, tmp_path):
    from agentogami.contracts import TenantScope
    from test_knowledge_production_wiring import execute, knowledge_rig, start_turn
    from test_library_card_host import put
    root, wid, serve, pages = knowledge_rig(api_db, tmp_path, capabilities=("retrieval",), audience="internal")

    def cache_on(raw):   # the deployment's markers: `cache: on` (its admin check recorded), one hour
        raw["cache_ttl"] = "1h"
        for provider in raw["providers"].values():
            if provider["wire"] == "anthropic":
                for model in provider["models"].values():
                    model.update(cache="on", cache_checked="2026-10-18")
    edit_yaml(root / "deploy/dev.yaml", cache_on)
    seen = {}
    script = [ToolCall("search_knowledge", {"query": "leave", "top_k": 5}, thinking="Search the library first."),
              Text("one"), Text("two")]

    async def scenario():
        model = CensusTransport("anthropic", script)
        async with serve(model) as (api, kernel, wire):
            scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id="t1")
            await put(kernel.host.engine, scope, wid, "Leave policy.md", create=True)
            await start_turn(api, wid, "think-1")
            await execute(kernel)
            await put(kernel.host.engine, scope, wid, "Opening hours.md")
            await start_turn(api, wid, "think-2")
            await execute(kernel)
        seen["bodies"] = [json.loads(request.body) for request in model.requests]
    on_the_host(root, scenario())
    conversation = seen["bodies"]
    assert len(conversation) == 3, len(conversation)
    for number, (earlier, later) in enumerate(zip(conversation, conversation[1:]), start=1):
        extends(earlier, later, f"built agent request {number + 1}")
    keeps_thinking(conversation, {"census-sig-0": (0, script[0].thinking)}, "built agent")
