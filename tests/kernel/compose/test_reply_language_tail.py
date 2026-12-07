"""C1: a built agent's reply language is set per turn by the runtime, in layer 7 (golden reference run 8: 4 of 11 self-test
failures were an English question answered in Persian, although the instructions say "Reply in the language the person
used"; the same in bakery P102 and S6; random, so no instruction edit fixes it, and the improvement loop only adds rules
to the instructions). `kernel/context/reply_language.py` reads the person's last message; `Composer.assemble` gives it to
the request tail as its `reply_language` port, and the tail joins the one-line directive after the client's layer-7 text
(`tail.py`: after the history, on a copy of the request, never stored, so the cache prefix is unchanged). The detector alone is
`tests/kernel/context/test_reply_language.py`; the port on the tail alone is `test_reply_language_port.py`.

- `test_a_built_agent_gets_the_directive_after_the_history_on_every_request` (English and Persian): every request of the
  run sends the directive as the last block; the run's stored messages do not hold it.
- `test_no_directive_when_the_language_cannot_be_told`: a number alone, with no earlier message: nothing is added.
- `test_the_directive_comes_after_the_clients_volatile_text`: the client's text is kept, the directive follows it in the
  same block (the tail joins; it never replaces).
- `test_the_language_is_a_port_of_the_tail_and_not_a_wrapper_of_the_clients_function` (review of the first version): a
  built agent with no client function has no `volatile` (so no copy of its history), one with a client function keeps
  exactly that function, and the brain-like operator spec has no port.
- `test_the_directive_is_read_from_the_request_as_it_came`: a client function that edits the person's message in its own
  copy (it is given a deep copy) cannot change the language the directive names.
- `test_the_cache_prefix_is_byte_identical_with_and_without_the_directive`: the instructions, the tool definitions and the
  history of a request are the same bytes; the directive is one more block at its end.
- `test_the_brain_is_not_given_the_directive`: the operator profile (the brain's, `brain.kernel.brain_agentspec`) sends the
  same request as before: its own prompt handles the language with the client.
- `test_the_directive_does_not_ask_the_agent_to_narrate`: the wording says what to reply in, and layer 1's rule "never narrate
  your choice of language" (`context/layers.py`) stays what the agent reads.
"""

from __future__ import annotations

from agentogami.kernel.context.tail import REPLACES  # A section stated again says it replaces its earlier statement
import json
from dataclasses import replace
from typing import Any

import compose_probe_volatile
import httpx
import pytest
from compose_harness import (
    AGENT_YAML,
    CLIENT_ID,
    DEV_YAML,
    BudgetDb,
    RecordingEmit,
    ToolCallCensus,
    ToolUse,
    composer,
    dev_secrets,
    fixed_ceiling,
    make_budget,
    run_deps,
)
from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest
from pydantic_ai.usage import UsageLimits
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import AgentSpec, ExecLimits
from agentogami.kernel.compose import Composer, load_deploy
from agentogami.kernel.compose import load_agent_spec
from agentogami.kernel.context import layers
from agentogami.kernel.context.tail import RequestTail
from agentogami.kernel.dispatch.execution import _ExecutionBinding
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.census.models import Text

LIMITS = UsageLimits(count_tokens_before_request=False)
ENGLISH = "The person writes in English. Unless your instructions or the person ask for another language, reply in English."
PERSIAN = "The person writes in Persian. Unless your instructions or the person ask for another language, reply in Persian."
ENGLISH_PROMPT = "How many words are in: the quick brown fox"
PERSIAN_PROMPT = "این جمله چند کلمه دارد؟"
PLAIN = "compose_probe_tools"  # a tool module with no volatile function
MARKED = "compose_probe_volatile"
MARK = "The person writes in"


def _spec(name: str, *modules: str, **changes: Any) -> AgentSpec:
    """The assist example named `name`, its tools the `modules`, with `changes` to its top-level keys."""
    raw = load_agent_spec(AGENT_YAML).model_dump(mode="json")
    raw.update(name=name, tools={"modules": list(modules)}, **changes)
    return AgentSpec.model_validate(raw)


class _NoBackend:
    async def run(self, request: Any, limits: Any) -> Any:
        raise AssertionError("assembly must not execute")

    async def result(self, op_id: Any) -> Any:
        raise AssertionError("assembly must not look up")


def _run(db: BudgetDb, spec: AgentSpec, prompt: str, *, tool: str, scopes: tuple[str, ...] = ("probe.read",),
         operator: bool = False) -> tuple[list[dict[str, Any]], bytes]:
    """`spec` assembled by a fresh composer and run on `prompt` through two requests (the model calls `tool`, then
    answers) on the census: the JSON bodies sent, and the run's stored messages."""
    run = db.seed_run()
    census = ToolCallCensus("anthropic", [ToolUse(tool), Text("done")])
    stored: list[bytes] = []

    async def go(engine: AsyncEngine) -> None:
        made = composer(SqlUnitOfWorkFactory(engine), http_client=httpx.AsyncClient(transport=census),
                        ceiling=fixed_ceiling([tool]))
        if operator:  # the profile that requires the trusted execution backend (the brain's), as `test_execution_audience` binds it
            made._execution = _ExecutionBinding(_NoBackend(), "isolated", ExecLimits(
                cpus=1, memory_bytes=64, max_processes=1, wall_time_s=10, output_bytes=1024), {"probe.exec": lambda action: None}, "dev")
        assembled = await made.assemble(await made.register(spec))
        result = await assembled.engine.run(prompt, deps=run_deps(run, assembled.ceiling, scopes=scopes), usage_limits=LIMITS)
        # the stored parts, without each request's record of what it stated (the record holds the statements)
        stored.append(ModelMessagesTypeAdapter.dump_json([replace(message, metadata=None) if isinstance(message, ModelRequest)
                                                          else message for message in result.all_messages()]))

    db.run(go)
    assert len(census.requests) == 2, "the run is two requests: the tool call, then the answer"
    return [json.loads(request.body) for request in census.requests], stored[0]


def _last_blocks(body: dict[str, Any]) -> list[dict[str, Any]]:
    return body["messages"][-1]["content"]


def _tail(db: BudgetDb, spec: AgentSpec, *, operator: bool = False) -> RequestTail:
    """The request tail of `spec` assembled by a fresh composer."""
    found: list[RequestTail] = []

    async def go(engine: AsyncEngine) -> None:
        made = composer(SqlUnitOfWorkFactory(engine), http_client=httpx.AsyncClient(transport=ToolCallCensus("anthropic", [Text("x")])),
                        ceiling=fixed_ceiling([]))
        if operator:
            made._execution = _ExecutionBinding(_NoBackend(), "isolated", ExecLimits(
                cpus=1, memory_bytes=64, max_processes=1, wall_time_s=10, output_bytes=1024), {"probe.exec": lambda action: None}, "dev")
        assembled = await made.assemble(await made.register(spec))
        found.extend(cap for cap in assembled.engine.root_capability.capabilities if isinstance(cap, RequestTail))

    db.run(go)
    [tail] = found
    return tail


@pytest.mark.postgres
def test_the_language_is_a_port_of_the_tail_and_not_a_wrapper_of_the_clients_function(compose_db: BudgetDb) -> None:
    """Review of the first version: a wrapper made `volatile` a function for every built agent, and the tail deep-copies the
    history for any `volatile`. The language is the tail's own read (`RequestTail.reply_language`), so an agent with
    no client function has none to copy for, and one with a client function keeps exactly that function."""
    plain = _tail(compose_db, _spec("reply-language-port-plain", PLAIN))
    assert plain.volatile is None and plain.reply_language is not None
    marked = _tail(compose_db, _spec("reply-language-port-marked", MARKED))
    assert marked.volatile is compose_probe_volatile.layer7.fn and marked.reply_language is plain.reply_language
    brain_like = _tail(compose_db, _spec("reply-language-port-brain", PLAIN, profile="operator", audience="internal"), operator=True)
    assert brain_like.volatile is None and brain_like.reply_language is None


@pytest.mark.postgres
@pytest.mark.parametrize(("prompt", "directive"), [(ENGLISH_PROMPT, ENGLISH), (PERSIAN_PROMPT, PERSIAN)], ids=["english", "persian"])
def test_a_built_agent_gets_the_directive_after_the_history_and_keeps_it_there(
    compose_db: BudgetDb, prompt: str, directive: str
) -> None:
    """The directive is stated after the person's message, on the first request, and every later request sends it
    there again; the second request states nothing new after the tool's result (the language did not change)."""
    bodies, stored = _run(compose_db, _spec("reply-language-built", PLAIN), prompt, tool="probe.deps")
    first = _last_blocks(bodies[0])[-1]
    assert (first["type"], first["text"]) == ("text", directive), "request 1: the directive is not last"
    for number, body in enumerate(bodies, start=1):
        assert json.dumps(body, ensure_ascii=False).count(MARK) == 1, f"request {number}: the directive is not sent exactly once"
    assert bodies[1]["messages"][0]["content"][-1]["text"] == directive, "request 2: the directive is not where it was sent"
    assert [block["type"] for block in _last_blocks(bodies[1])] == ["tool_result"], "request 2 stated the directive again"
    assert b"The person writes in" not in stored, "the directive was stored as a part of the run's messages"


@pytest.mark.postgres
def test_no_directive_when_the_language_cannot_be_told(compose_db: BudgetDb) -> None:
    bodies, stored = _run(compose_db, _spec("reply-language-silent", PLAIN), "4412", tool="probe.deps")
    for number, body in enumerate(bodies, start=1):
        assert MARK not in json.dumps(body, ensure_ascii=False), f"request {number}: a directive was sent for a number alone"
    assert [block["type"] for block in _last_blocks(bodies[1])] == ["tool_result"], "something follows the tool's result"
    assert b"The person writes in" not in stored


@pytest.mark.postgres
def test_the_directive_comes_after_the_clients_volatile_text(compose_db: BudgetDb) -> None:
    compose_probe_volatile.SEEN.clear()
    bodies, stored = _run(compose_db, _spec("reply-language-client", MARKED), ENGLISH_PROMPT, tool="probe.layer7")
    # The first request states the client's text, then the directive, in one block; the second states only the
    # client's changed text, after the tool's result, and sends the first block where it was
    for number, body in enumerate(bodies, start=1):
        blocks = _last_blocks(body)
        client = f"Layer 7 from the client: stage interview, after {2 * number - 1} messages."
        assert [block["type"] for block in blocks][-1] == "text"
        expected = client + "\n\n" + ENGLISH if number == 1 else REPLACES + "\n" + client
        assert blocks[-1]["text"] == expected, f"request {number}: the client's text and the directive"
        assert json.dumps(body).count("Layer 7") == number and json.dumps(body).count(MARK) == 1
    assert b"Layer 7" not in stored and b"The person writes in" not in stored
    # The client's function is given the request as it came: it never sees the directive of an earlier step.
    assert [count for _, count in compose_probe_volatile.SEEN] == [1, 3], "not called before each request, as it came"


@pytest.mark.postgres
def test_the_directive_is_read_from_the_request_as_it_came(compose_db: BudgetDb) -> None:
    """The client's function gets a deep copy and may edit it (its edits reach neither the request nor the rows). The
    directive is read from the request itself, which that copy cannot reach: a Spanish edit of the person's English message
    changes nothing the model is told."""

    async def edits_the_message(identity: Any, messages: Any) -> str:
        messages[-1].parts[-1].content = "Quiero saber a qué hora abre la tienda hoy, por favor"
        return "Client text."

    run = compose_db.seed_run()
    census = ToolCallCensus("anthropic", [Text("done")])

    async def go(engine: AsyncEngine) -> None:
        made = Composer(
            client_id=CLIENT_ID, deploy=load_deploy(DEV_YAML), units=SqlUnitOfWorkFactory(engine),
            budget=make_budget(RecordingEmit()), secrets=dev_secrets(), ceiling=fixed_ceiling([]),
            volatile=edits_the_message, http_client=httpx.AsyncClient(transport=census),
        )
        assembled = await made.assemble(await made.register(_spec("reply-language-edit", PLAIN)))
        await assembled.engine.run(ENGLISH_PROMPT, deps=run_deps(run, assembled.ceiling), usage_limits=LIMITS)

    compose_db.run(go)
    [request] = census.requests
    last = _last_blocks(json.loads(request.body))[-1]
    assert last["text"] == "Client text.\n\n" + ENGLISH
    assert "Quiero saber" not in request.body.decode(), "the client's edit was sent"


@pytest.mark.postgres
def test_the_cache_prefix_is_byte_identical_with_and_without_the_directive(
    compose_db: BudgetDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same agent and prompt twice: once as built, once with the detector returning nothing. Everything but the
    directive's block is the same bytes: the instructions (`system`), the tool definitions and every other block. the directive is stated after the person's message on the first request and kept there; it never moves the system
    prompt or the tool definitions."""
    spec = _spec("reply-language-prefix", PLAIN)
    with_directive, _ = _run(compose_db, spec, ENGLISH_PROMPT, tool="probe.deps")
    import agentogami.kernel.compose.composer as compose_module

    monkeypatch.setattr(compose_module, "reply_language_directive", lambda messages: None)
    without, _ = _run(compose_db, spec, ENGLISH_PROMPT, tool="probe.deps")
    for number, (with_one, without_one) in enumerate(zip(with_directive, without, strict=True), start=1):
        assert with_one["system"] == without_one["system"], f"request {number}: the instructions changed"
        assert with_one["tools"] == without_one["tools"], f"request {number}: the tool definitions changed"
        opening, plain = with_one["messages"][0]["content"], without_one["messages"][0]["content"]
        assert opening[:-1] == plain and opening[-1]["text"] == ENGLISH, f"request {number}: the first message changed"
        assert with_one["messages"][1:] == without_one["messages"][1:], f"request {number}: the history changed"
        assert {key: value for key, value in with_one.items() if key != "messages"} == {
            key: value for key, value in without_one.items() if key != "messages"
        }, f"request {number}: another field of the body changed"


@pytest.mark.postgres
def test_the_brain_is_not_given_the_directive(compose_db: BudgetDb) -> None:
    """The brain is the operator profile with an internal audience (`brain.kernel.brain_agentspec`); a built agent cannot be
    (`hosts/buildspec_destination.py:PROFILE_CHOICES`). An operator spec of this composition sends no directive,
    where the same prompt under assist does."""
    brain_like = _spec("reply-language-brain", PLAIN, profile="operator", audience="internal")
    bodies, stored = _run(compose_db, brain_like, ENGLISH_PROMPT, tool="probe.deps", operator=True)
    for number, body in enumerate(bodies, start=1):
        assert MARK not in json.dumps(body, ensure_ascii=False), f"request {number}: the brain was given the directive"
    assert [block["type"] for block in _last_blocks(bodies[1])] == ["tool_result"]
    assert b"The person writes in" not in stored


def test_the_directive_does_not_ask_the_agent_to_narrate() -> None:
    """Layer 1 keeps its rule (D2, e2e golden bakery: "The customer wrote in English, so I'll reply in English."), and
    the directive is an instruction about the reply, with no sentence the agent could repeat to the person."""
    assert 'no "I will reply in...", no "The customer wrote..."' in layers.PLATFORM_INSTRUCTIONS
    assert "never narrate" in layers.PLATFORM_INSTRUCTIONS.lower()
    for directive in (ENGLISH, PERSIAN):
        assert directive.startswith("The person writes in ")
        assert "Unless your instructions or the person ask for another language" in directive
        assert "I will" not in directive and "I'll" not in directive
