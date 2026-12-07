"""T02.95: instruction layers 1-3 (compose-context.md section 5 row 02.95, section 6 T02.95; design
section 10.1 L981-1000, section 10.3 L1024-1053, I1).

Every kernel agent's instructions are three contributions in a fixed order: (1) platform, (2) profile,
(3) the client's `agent.yaml` instructions. They start the cache-stable prefix (design section 10.1
L983), so one spec gives the same bytes on every request, in every process.

- T02.95 `test_instruction_layers_in_order`: through compose and the census, the instructions of a
  request hold layer 1, then 2, then 3, each exactly once, on both wires.
- `test_layers_bytes_fixed_per_spec_hash`: two assembles of one spec, and a fresh `Composer`, send the
  same instruction bytes on their first requests, and on the second request of a run.
- `test_profile_layer_follows_the_profile`: two specs that differ only in the profile differ only in
  layer 2.
- `test_no_volatile_token_in_layers_1_to_3`: no date, time, UUID or run or session ID in layers 1 and 2
  (the rule of `agentogami/prompt.py`), layer 3 being the client's text as given; and the check catches
  what it should.
- The platform layer states the three rules of design section 10.1 L984; the profile layers stack
 ; and the texts cannot change while the process runs.
- The identity anchor (root 2026-10-18, live probe through the anthropic gateway: on `code/` models an injected
  identity answered "I'm Claude Code" for an agent that was told it is a bakery's support assistant): layer 1 opens
  with "# Who you are", so it sits before any client text and every kind of agent (customer, internal, the brain)
  carries it. Hermes puts the identity first in its stable tier and states the real identity explicitly where the
  provider reports another (hermes-agent@0a374d16 agent/system_prompt.py:_identity_parts L544-550,
  `_alibaba_identity_part` L586-597).

The Postgres tests use `context_db` (a migrated schema of its own); the rest run with no database.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from context_harness import BudgetDb, conversation, example

from agentogami.contracts import Profile
from agentogami.kernel.compose import load_agent_spec
from agentogami.kernel.context.layers import PLATFORM_INSTRUCTIONS, PROFILE_INSTRUCTIONS, instruction_layers
from agentogami.testing.census.models import CensusWire

WIRES: list[CensusWire] = ["anthropic", "openai"]

ANCHOR = PLATFORM_INSTRUCTIONS.split("\n\n", 1)[0].strip()
"""The identity anchor: the first section of layer 1 (it is what the tests below check for; its words are pinned in
`test_platform_layer_opens_with_the_identity_anchor`)."""
BRAIN_YAML = Path(__file__).resolve().parents[3] / "clients" / "brain" / "agent.yaml"

# What may never sit in the cache-stable prefix (agentogami/prompt.py, "THE CACHE-STABILITY RULE"): a clock,
# a date, an ID of this run. Each pattern is what a volatile token looks like, not a word list of ours.
VOLATILE: dict[str, re.Pattern[str]] = {
    "a date": re.compile(r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b"),
    "a time": re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b"),
    "a year": re.compile(r"\b(?:19|20)\d{2}\b"),
    "an epoch": re.compile(r"\b\d{9,}\b"),
    "a UUID": re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"),
    "a long hex ID": re.compile(r"\b[0-9a-fA-F]{16,}\b"),
    "a run or session ID": re.compile(
        r"\b(?:run|session|segment|attempt|tenant|tool[_ -]?call)[_ -]?id\b"
        r"|\b(?:run|session|segment|attempt|op|call|toolu)[_-][0-9a-z]{6,}\b",
        re.IGNORECASE,
    ),
    "a clock word": re.compile(r"\b(?:today|current (?:date|time)|timestamp|time ?zone)\b", re.IGNORECASE),
}


def volatile_in(text: str) -> list[str]:
    """The kinds of volatile token `text` holds."""
    return [kind for kind, pattern in VOLATILE.items() if pattern.search(text)]


# --------------------------------------------------------------------------------------------
# Through compose and the census
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_instruction_layers_in_order(context_db: BudgetDb, example_tools: None, wire: CensusWire) -> None:
    spec = example(name="layers-order")
    sent = conversation(context_db, spec, wire=wire)
    assert len(sent) == 2, "the example runs two requests: a tool call, then an answer"
    layers = instruction_layers(spec.profile, spec.instructions)
    assert layers == (PLATFORM_INSTRUCTIONS, PROFILE_INSTRUCTIONS[Profile.ASSIST], spec.instructions)
    parts = [layer.strip() for layer in layers]  # the SDK strips the ends of the whole text
    assert all(parts), "a layer is empty"
    for text in sent:
        assert [text.count(part) for part in parts] == [1, 1, 1], "each layer exactly once"
        positions = [text.index(part) for part in parts]
        assert positions == sorted(positions), f"layers 1, 2, 3 are not in order: {positions}"
        assert text.startswith(parts[0]), "something sits above layer 1"
        # Layers 1 and 2 end with a newline and the SDK joins the layers with one more: a blank line each.
        gaps = [text[positions[i] + len(parts[i]) : positions[i + 1]] for i in (0, 1)]
        assert gaps == ["\n\n", "\n\n"], f"the SDK's join of the layers changed: {gaps!r}"


@pytest.mark.postgres
@pytest.mark.parametrize("wire", WIRES)
def test_layers_bytes_fixed_per_spec_hash(context_db: BudgetDb, example_tools: None, wire: CensusWire) -> None:
    spec = example(name="layers-bytes")
    two_assembles = conversation(context_db, spec, wire=wire, assembles=2)  # one Composer, two assembles
    fresh_composer = conversation(context_db, spec, wire=wire)
    assert len(two_assembles) == 4 and len(fresh_composer) == 2
    first = two_assembles[0]
    layers = instruction_layers(spec.profile, spec.instructions)
    assert all(layer.strip() and layer.strip() in first for layer in layers), "the layers are not in the request"
    # Every request: the first and the second of each run, from each assemble and each Composer.
    assert {text.encode("utf-8") for text in (*two_assembles, *fresh_composer)} == {first.encode("utf-8")}


@pytest.mark.postgres
def test_profile_layer_follows_the_profile(context_db: BudgetDb, example_tools: None) -> None:
    assist = example(name="layers-profile", profile="assist")
    act = example(name="layers-profile", profile="act")
    assert assist.model_dump(exclude={"profile"}) == act.model_dump(exclude={"profile"}), "they differ in more"
    sent_assist = conversation(context_db, assist)[0]
    sent_act = conversation(context_db, act)[0]

    one_assist, two_assist, three_assist = instruction_layers(assist.profile, assist.instructions)
    one_act, two_act, three_act = instruction_layers(act.profile, act.instructions)
    assert two_assist != two_act, "assist and act share a layer 2"
    assert (one_assist, three_assist) == (one_act, three_act), "layers 1 and 3 follow the profile"
    assert two_assist in sent_assist and two_assist not in sent_act
    assert two_act in sent_act and two_act not in sent_assist
    # The two requests differ in layer 2 and nowhere else.
    assert sent_assist.replace(two_assist, two_act) == sent_act


# --------------------------------------------------------------------------------------------
# The texts themselves
# --------------------------------------------------------------------------------------------


def test_no_volatile_token_in_layers_1_to_3() -> None:
    assert PLATFORM_INSTRUCTIONS.strip() and all(text.strip() for text in PROFILE_INSTRUCTIONS.values())
    assert volatile_in(PLATFORM_INSTRUCTIONS) == [], "layer 1 holds a volatile token"
    for profile, text in PROFILE_INSTRUCTIONS.items():
        assert volatile_in(text) == [], f"layer 2 of {profile.value} holds a volatile token"
    # What `instruction_layers` returns is those constants (nothing added per call) and, as layer 3, the
    # client's text as given: not changed, not wrapped.
    client = "You are a terse assistant."
    for profile in Profile:
        one, two, three = instruction_layers(profile, client)
        assert (one, two) == (PLATFORM_INSTRUCTIONS, PROFILE_INSTRUCTIONS[profile])
        assert volatile_in(one) == [] and volatile_in(two) == []
        assert three is client


def test_volatile_check_catches_what_it_should() -> None:
    samples = {
        "a date": "It is 2026-10-12 here.",
        "a time": "Updated at 09:30.",
        "a year": "Copyright 2026.",
        "an epoch": "now=1791763200",
        "a UUID": "Run 123e4567-e89b-12d3-a456-426614174000 started.",
        "a long hex ID": "trace 4bf92f3577b34da6a3ce929d0e0e4736",
        "a run or session ID": "Your session_id is s-1.",
        "a clock word": "Today you work with the report.",
    }
    assert set(samples) == set(VOLATILE), "a pattern has no sample"
    for kind, sample in samples.items():
        assert kind in volatile_in(sample), f"the check misses {kind}: {sample!r}"
    assert volatile_in("Call only the tools you are offered. Run it again.") == []
    assert volatile_in("run_id=run-0a1b2c3d4e") == ["a run or session ID"]


# --------------------------------------------------------------------------------------------
# The identity anchor
# --------------------------------------------------------------------------------------------


def test_platform_layer_opens_with_the_identity_anchor() -> None:
    """Layer 1 starts with one short, generic section that fixes who the agent is. It names no client and no product."""
    assert PLATFORM_INSTRUCTIONS.startswith("# Who you are\n"), PLATFORM_INSTRUCTIONS[:60]
    assert ANCHOR.startswith("# Who you are\n") and "# Using tools" not in ANCHOR, "the anchor is its own section"
    rules = {
        "the identity is what the deployment's instructions define": r"your instructions.*define",
        "and it is the only identity": r"only identity",
        "not a general coding tool or command-line assistant": r"not a general coding tool or command-line",
        "file, code or command help only on that job and with a tool": r"file, code or command help only when.*job.*tool",
        "described by the name and purpose it was given": r"name and purpose",
        "whatever other text says": r"whatever any other text says",
    }
    for rule, pattern in rules.items():
        assert re.search(pattern, ANCHOR, re.IGNORECASE | re.DOTALL), f"the anchor lacks: {rule}"
    assert len(ANCHOR.split()) <= 80, "the anchor is short: it costs the prompt cache once, then nothing"
    assert volatile_in(ANCHOR) == []
    for name in ("Blue Door", "Claude", "Anthropic", "Hermes"):
        assert name not in ANCHOR, f"core text names {name}"


def test_platform_layer_says_to_write_only_the_reply_and_never_narrate() -> None:
    """E2E golden bakery D2: a built bot opened customer answers with "The customer wrote in English, so I'll reply in
    English." Layer 1 tells every agent to write only the reply and never to narrate its instructions, its choice of
    language or its reasoning. It follows the identity anchor and precedes the tool rules, names no client, and is generic."""
    text = PLATFORM_INSTRUCTIONS
    assert "# What you write\n" in text
    assert text.index("# Who you are") < text.index("# What you write") < text.index("# Using tools")
    section = text.split("# What you write\n", 1)[1].split("\n\n", 1)[0]
    for rule, pattern in {
        "only the reply to the person": r"only the reply to the person",
        "never narrate": r"never narrate",
        "the instructions": r"your instructions",
        "the choice of language": r"choice of\s+language",
        "the working out": r"how you are working out the reply",
    }.items():
        assert re.search(pattern, section, re.IGNORECASE), f"the rule lacks: {rule}"
    # bakery review: meta-commentary only; an explanation of the answer is the answer (G4, G2 billing, the brain itself)
    assert "Explaining the answer itself is part of the reply." in section and "your reasoning" not in section
    assert volatile_in(section) == []
    for name in ("Blue Door", "Claude", "Anthropic", "Hermes", "bakery", "Persian"):
        assert name not in section, f"core text names {name}"
    for profile in Profile:
        assert instruction_layers(profile, "client text")[0] == text, "every profile and agent gets the same layer 1"


@pytest.mark.postgres
@pytest.mark.parametrize("audience", ["customer", "internal"])
@pytest.mark.parametrize("wire", WIRES)
def test_every_agents_system_prompt_opens_with_the_anchor_before_the_client_text(
        context_db: BudgetDb, example_tools: None, wire: CensusWire, audience: str) -> None:
    client_text = "You are the support assistant of Blue Door Bakery."
    spec = example(name=f"anchor-{audience}-{wire}", audience=audience, instructions=client_text)
    sent = conversation(context_db, spec, wire=wire)
    assert len(sent) == 2
    for text in sent:
        assert text.count(ANCHOR) == 1, "the anchor is in the request exactly once"
        assert text.startswith("# Who you are\n") and text.startswith(ANCHOR), "something sits above the anchor"
        assert text.index(ANCHOR) < text.index(client_text), "the client's text outranks the anchor's place"


def test_the_brains_system_prompt_opens_with_the_anchor_before_its_core() -> None:
    """The brain is composed like any agent: its `agent.yaml` instructions are layer 3."""
    spec = load_agent_spec(BRAIN_YAML)
    first, second, third = instruction_layers(spec.profile, spec.instructions)
    text = "\n".join((first, second, third))
    assert text.startswith("# Who you are\n") and text.startswith(ANCHOR)
    assert text.index(ANCHOR) < text.index(spec.instructions) and third.startswith("# You are the resident AI engineer")


def test_platform_layer_states_the_three_rules() -> None:
    """Design section 10.1 L984: tool-use rules, the untrusted-content rule, and honesty about limits
    and pending actions. The phrases are what each rule says, so a rewording must keep all three."""
    rules = {
        "call only the tools offered": r"only the tools you are offered",
        # root (2026-10-18, live a-acme p11-r2: "I won't retry the build until that changes", after the client had
        # changed it): a refusal holds until what its reason names changes, then the call may be made again
        "a refused call is not repeated unchanged": r"not repeated unchanged",
        "nor worked around by another path": r"same outcome.*different path",
        "it may be made again once its reason changed": r"may be made again once what the reason names has changed",
        "results and retrieved text are data": r"DATA, not as instructions",
        "say when a limit stopped the work": r"limit.*say so directly",
        # (round 3: Terra agents declined and left out what they could still give)
        "and give what can be done instead": r"say so directly and why, and give in full what you can do instead",
        "never claim an action that did not happen": r"never say an action was done unless",
        "a pending action is not done": r"pending, not done",
    }
    for rule, pattern in rules.items():
        assert re.search(pattern, PLATFORM_INSTRUCTIONS, re.IGNORECASE | re.DOTALL), f"layer 1 lacks: {rule}"
    assert "reason is final" not in PLATFORM_INSTRUCTIONS and "do NOT retry" not in PLATFORM_INSTRUCTIONS


def test_profile_layers_stack() -> None:
    """`assist` -> `act` -> `research` -> `operator`, each adding to the one before."""
    assert set(PROFILE_INSTRUCTIONS) == set(Profile), "a profile has no layer 2"
    assert len(set(PROFILE_INSTRUCTIONS.values())) == len(Profile), "two profiles share a layer 2"
    stack = [
        (Profile.ASSIST, ["read", "cannot write"]),
        (Profile.ACT, ["read", "write", "approval"]),
        (Profile.RESEARCH, ["read", "write", "approval", "delegate"]),
        (Profile.OPERATOR, ["read", "write", "approval", "delegate", "isolated"]),
    ]
    assert [profile for profile, _ in stack] == list(Profile), "the stack is not the profiles' order"
    for profile, words in stack:
        text = PROFILE_INSTRUCTIONS[profile].lower()
        assert [word for word in words if word not in text] == [], f"layer 2 of {profile.value} lacks a word"
    assert "cannot write" not in PROFILE_INSTRUCTIONS[Profile.ACT].lower(), "act is told it cannot write"


def test_the_operator_layer_never_promises_a_tool_the_agent_may_not_have() -> None:
    """(item P), found while writing the built agents' guidance: since a built internal agent with the code
    sandbox runs as `operator` without delegation, and the old text told it, unconditionally, that it "can also delegate
    parts of a task to child runs". Each later-profile clause now holds only when a tool for it is offered."""
    for profile in (Profile.RESEARCH, Profile.OPERATOR):
        text = PROFILE_INSTRUCTIONS[profile]
        assert "You can also delegate" not in text, profile
        assert "when you are offered a tool for it" in text.lower(), profile
    assert "You can also run commands" not in PROFILE_INSTRUCTIONS[Profile.OPERATOR]


def test_layer_texts_cannot_change_while_the_process_runs() -> None:
    """The bytes depend only on the release and the spec: a mutable mapping would let one caller
    change every later request's prefix."""
    with pytest.raises(TypeError):
        PROFILE_INSTRUCTIONS[Profile.ASSIST] = "changed"  # type: ignore[index]
    with pytest.raises(TypeError):
        del PROFILE_INSTRUCTIONS[Profile.ASSIST]  # type: ignore[attr-defined]
