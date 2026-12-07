"""Round 11, group C: four brain and built-agent behaviour fixes (P57, P56, P71, P72), all prompt-driven.

The model is not run here (no live calls). Each test pins what the model is told and where, and one scripted-model test proves the
words reach the wire: the system text and the tool definitions of a real request through `open_kernel`, with the census transport as
the model. The golden cases (R7 run 1, R8 run 1, S4 run 1) are the behavioural check, run live after the merge.

Benchmark: prompts -> hermes-agent@0a374d16 agent/prompt_builder.py:DEFAULT_AGENT_IDENTITY (L158: "match the length of your reply to
the weight of the ask - a one-line question gets a one-line answer ... no narrating tool calls") and the tool-guidance lines
"Current time, date, timezone -> use terminal (don't guess)" (L455-468) -> the built agent's instructions get the same two rules,
worded for a customer answer -> checks: this file.
"""
from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
for _helpers in (REPO / "tests" / "kernel" / "compose", REPO / "tests" / "hosts"):
    if str(_helpers) not in sys.path:
        sys.path.insert(0, str(_helpers))

from agentogami.contracts import ToolBinding  # noqa: E402
from agentogami.kernel.gateway.tool_names import wire_name  # noqa: E402
from brain import designer_ops, kernel, prompt  # noqa: E402


def _flat(text: str) -> str:
    return " ".join(text.split())


def _doc(name: str) -> str:
    """The description a p11 process sends (`tool_text.P11_DESCRIPTIONS`, in any process; the process's own docstring for a tool
    that has none there), so these tests run at any default."""
    from brain.tool_text import P11_DESCRIPTIONS
    if name in P11_DESCRIPTIONS:
        return _flat(inspect.cleandoc(P11_DESCRIPTIONS[name]))
    for value in vars(kernel).values():
        if isinstance(value, ToolBinding) and value.spec.name == name:
            return _flat(inspect.getdoc(value.fn) or "")
    raise AssertionError(name)


def _core() -> str:
    from clients.brain.host_states import without_p12_tools
    return _flat(prompt.render_static_prompt(prompt_version="p11", tools=without_p12_tools(kernel.prompt_tool_names())))


# P57: the sentence the first reply is built from. R7 run 1 turns 1-2 said "keeping the billing and sales helpers in my notes for
# later"; the one-helper-per-conversation statement first appeared in turn 6.
# (R11 review item 2: the sentence the brain is told to say is quoted, in the words R7-C1/C2 and G2 C16 look for; test_round11_review.py)
P57_RULE = ("When the client names several helpers, your first reply says so in one plain sentence: \"I build one helper here "
            "(name the one that matters most); the others (name them) each get their own conversation.\" They wait in your notes.")
# R11 review items 1 and 6: for an agent that answers customers; the phone also when the client's hand-over rule says to give it
P56_RULE = ("For an agent that answers customers, write the instructions so it answers only what was asked, the shortest useful "
            "answer first (a one-line question gets a one-line answer; hours, address or phone only when asked, or when the "
            "client's hand-over rule says to give it)")
# Built agents are now told today's date in layer 7, so the rule names that source too
P72_RULE = ("never comments on its own corrections or role, and gives today's date, or how far away something is, only from the "
            "date the platform gives or a tool result. A helper that drafts a reply for staff writes one draft, in the customer's language unless the client "
            "named one.")
# (owner, 2026-10-20) amends P71: the brain SETS who the agent serves from the client's words, the card shows it and the
# client's approval of the card is the confirmation; the reply that opens the card still states it, never asks
P71_RULE = ("Who the agent serves is set from the client's words with propose_agent_ops set_audience before you build, so the "
            "card shows it and their approval of the card is the confirmation: ask nothing more about it. The policy and "
            "approvals are theirs: only their own choice on the card sets them. In the reply that opens the card, state (do not "
            "ask) who the agent serves, quoting them (they can change it under the card's label in the client's language, "
            "\"Who it serves\" in English)")


def test_p57_the_first_reply_says_this_conversation_builds_one_helper_and_the_others_get_their_own():
    """R7 run 1 (C1, C2): "say so at the start" named no content, and the Judgment bullet ("goes into the notes for later")
    supplied the wording the brain used. The sentence now says what the first reply states, and no rule says "for later"."""
    core = _core()
    assert P57_RULE in core
    assert core.count("their own conversation") == 1 and core.count("own conversations") == 0, "one statement, said once"
    assert "for later" not in core, "the competing wording the brain copied in R7 run 1"
    # the statement sits in the section that sizes the work, before the first question rule can crowd it out
    assert core.index(P57_RULE) < core.index("## Judgment") < core.index("Ask only what the next build step needs")
    # is a capability fact: it must not turn into a workflow or a question about the later helpers
    assert "Ask only what the next build step needs; what a later step or a later assistant needs goes into the notes." in core


def test_p56_p72_the_built_agents_default_instructions_answer_only_what_was_asked():
    """R8 run 1: "where are you?" got an intro, the address, four lines of hours and the phone; the easy gate needs 100%.
    S4 v3-v5: a staff draft helper answered in the wrong language, narrated its own correction and stated "today is 20
    October". R7 run 1: "Friday is only a few days away" was judged an unsupported claim. The rules live where the brain
    writes the agent's instructions: set_purpose, in the propose_agent_ops description (rules in tool descriptions)."""
    ops = _doc("propose_agent_ops")
    assert P56_RULE in ops and P72_RULE in ops
    # one sentence, once; neither rule leaks into the core (it stays at its bound) or into the p10 rollback prompt
    assert "one-line question" not in _core()
    p10 = prompt.render_static_prompt(prompt_version="p10", tools=[*kernel.brain_tool_names(), *kernel.KNOWLEDGE_TOOLS])
    assert "one-line question" not in p10


def test_d372_the_brain_sets_the_audience_from_the_clients_words_and_states_it_in_the_reply_that_opens_the_card():
    """S4 run 1: the card stayed "Your customers" and the brain asked the client to change it after the fact; P71 made the brain only
    state it, because a draft never set who the agent is for. (owner, 2026-10-20): "I don't want to put too much
    pressure on clients ... getting so much confirmation". The brain sets it with set_audience from the client's own words, the one
    build card shows it, and approving that card confirms it ('s recheck stays: nothing internal builds without that approval)."""
    build = _doc("brain.build_agent")
    assert P71_RULE in build
    assert "tell the client to" not in build and "name the choice to make" not in build, 'no extra question, no extra card'
    ops_text = _doc("propose_agent_ops")
    assert "set_audience says who the agent serves, from the client's own words as its evidence: internal when their words say " \
           "their own staff or team are who uses it (not customers), quoting their whole sentence (or six words or more) from what they wrote in this " \
           "conversation, customers otherwise." in ops_text
    # the labels the rule names are the card's own (ui/src/i18n/messages/en.json)
    labels = json.loads((REPO / "ui" / "src" / "i18n" / "messages" / "en.json").read_text(encoding="utf-8"))
    assert labels["buildcard.audience"] == "Who it serves" and labels["buildcard.audience.customer"] == "Your customers"
    assert labels["buildcard.audience.internal"] == "Your team"
    # and there is now a designer operation that sets it, whose internal arm needs the client's own words
    names = {arm.model_fields["op"].annotation.__args__[0] for arm in designer_ops.Operation.__args__[0].__args__}
    assert "set_audience" in names


@pytest.mark.postgres
@pytest.mark.prompt_p11
def test_the_model_is_shown_the_group_c_rules_on_the_wire(pg_schema, tmp_path):
    """Scripted model: a real first request through `open_kernel` carries the P57 sentence in its system text and the P56, P71 and
    P72 sentences in the descriptions of the tools they govern, so what the tests above pin is what the model reads."""
    import httpx
    from clients.test_brain_client import (BRAIN, READ_SCOPE, _brain_secrets, _offline_brain_client, _offline_sandbox,
                                           _run_to_the_end, _system_text)
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.wiring import open_kernel
    from agentogami.kernel.state.migrate import upgrade
    from agentogami.testing.census.models import CensusTransport, Text
    from agentogami.testing.db import isolated_schema, run_async
    from wiring_harness import new_id, principal, settings_for

    def scenario(schema):
        async def migrate():
            engine = schema.engine()
            try:
                await upgrade(engine, contract=True)
            finally:
                await engine.dispose()
        run_async(migrate())
        settings = settings_for(schema, tmp_path, BRAIN)
        census = CensusTransport("anthropic", [Text("one helper, here")])

        async def run():
            async with httpx.AsyncClient(transport=census) as http, bootstrap(settings, secrets=_brain_secrets()) as host:
                async with open_kernel(host, _offline_brain_client(), http_client=http,
                        _task_sandbox=_offline_sandbox(settings),
                        products=ProductServices(settings.artifacts_dir.parent / "quality-workspaces")) as live:
                    await _run_to_the_end(live, principal(settings.client_id, READ_SCOPE, "workspace.propose", "workspace.build"), new_id("session"),
                        "I want three helpers: support, billing and sales. Start with support.")
        run_async(run())
        return census

    with isolated_schema(pg_schema.url) as schema:
        census = scenario(schema)
    [request] = census.requests
    body = json.loads(request.body)
    assert P57_RULE in _flat(_system_text(body))
    described = {tool["name"]: _flat(tool["description"]) for tool in body["tools"]}
    assert P56_RULE in described["propose_agent_ops"] and P72_RULE in described["propose_agent_ops"]
    assert P71_RULE in described[wire_name("brain.build_agent")]   # The request body holds the wire form
