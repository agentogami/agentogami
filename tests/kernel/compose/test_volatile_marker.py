"""02.02 part b: a client's volatile function reaches the request tail through `agentogami.api` (spec 02 README row
02.02: "Prompt p9's per-turn part (stage, briefing, needs) is rendered in layer 7 from run state (02.97)";
compose-context.md section 5 row 02.97; design section 4.5 L353, clients import only `agentogami.api`;
design section 10.1 L981-1000).

A client marks one async function `@volatile` in one of its `tools.modules`; compose collects it as it collects the
`@tool` tools (`compose/tools.py:collect_volatile`) and hands it to the request tail (layer 7), so a host-started run
of any client gets it with no change to the host.

- `test_volatile_marker_declares_an_async_function_of_two_arguments`: `@volatile` refuses, when it is declared, a
  function that is not an `async def` or cannot take the run's identity and the messages.
- `test_client_volatile_marker_is_collected_and_reaches_the_tail`: a composer given no `volatile` collects the
  module's marker; every request of a run sends its text last, after the history, and nothing stores it.
- `test_two_volatile_markers_are_refused`: two markers in a composition are refused, naming both modules, at register
  (before any database); so is a marker beside a composer given its own `volatile`, at register and at assemble;
  the same marker imported into a second listed module is one marker.
- `test_validate_and_check_refuse_two_volatile_markers`: `validate`, so `agentogami check`, refuses two markers as one
  `tools-import` finding naming both (review of 7083f14, F2): `register` was the only one that did.
- `test_a_host_started_run_gets_the_clients_layer_7`: a copy of `examples/assist_minimal` whose `tools.py` adds a
  marker, served by `open_kernel` on Postgres with the census as the model: each request sends the client's text
  after the history, and the run's stored messages do not hold it.

Precautions: the probes are modules of their own (`compose_probe_volatile*.py`), imported by name as compose
imports a client's; the host-started run uses a schema of its own and `restored_imports`, so the next test imports
its own copy of the client's `tools`.
"""

from __future__ import annotations

from agentogami.kernel.context.tail import REPLACES  # A section stated again says it replaces its earlier statement
import json
from dataclasses import replace
import re
import sys
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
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
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

# The host tests' harness, for the host-started run (pytest puts a test folder on `sys.path` only while it
# collects that folder).
_HOST_TESTS = str(Path(__file__).resolve().parents[2] / "hosts")
if _HOST_TESTS not in sys.path:
    sys.path.insert(0, _HOST_TESTS)

from wiring_harness import (  # noqa: E402
    copy_client,
    key_secrets,
    new_id,
    principal,
    restored_imports,
    settings_for,
)

import agentogami.api as api  # noqa: E402
from agentogami.contracts import AgentSpec, RunStatus, SpecRejected  # noqa: E402
from agentogami.hosts.bootstrap import bootstrap  # noqa: E402
from agentogami.hosts.check import check_client  # noqa: E402
from agentogami.hosts.client import load_client, put_client_on_path  # noqa: E402
from agentogami.hosts.wiring import open_kernel  # noqa: E402
from agentogami.kernel.compose import Composer, load_agent_spec, load_deploy  # noqa: E402
from agentogami.kernel.compose.tools import collect_volatile  # noqa: E402
from agentogami.kernel.compose.validation import validate  # noqa: E402
from agentogami.kernel.context.tail import RequestTail  # noqa: E402
from agentogami.kernel.context.volatile import VolatileBinding  # noqa: E402
from agentogami.kernel.state import SqlUnitOfWorkFactory, make_engine, run_async  # noqa: E402
from agentogami.kernel.state.migrate import upgrade  # noqa: E402
from agentogami.testing.census.models import CensusTransport, Text, ToolCall  # noqa: E402
from agentogami.testing.db import PgSchema, isolated_schema  # noqa: E402

LIMITS = UsageLimits(count_tokens_before_request=False)
"""What runtime (02.32) passes at `iter()`."""
PROMPT = "Is there anything to read?"
UNREACHABLE = "postgresql+psycopg://agentogami:not-the-password@127.0.0.1:1/agentogami_test?connect_timeout=1"
"""A database nobody listens on: a refusal that comes before any database never reaches it."""
MARKED = "compose_probe_volatile"
SECOND = "compose_probe_volatile_two"
REEXPORT = "compose_probe_volatile_reexport"


def _spec(name: str, *modules: str) -> AgentSpec:
    """The assist example named `name`, its tools the `modules`."""
    raw = load_agent_spec(AGENT_YAML).model_dump(mode="json")
    raw.update(name=name, tools={"modules": list(modules)})
    return AgentSpec.model_validate(raw)


async def _given(identity: Any, messages: Any) -> str:
    """A volatile state given to the composer at construction, as `Composer(volatile=...)` takes it."""
    return "Layer 7 given to the composer."


def _composer_given_volatile(units: SqlUnitOfWorkFactory) -> Composer:
    """`compose_harness.composer`'s composer, with its own `volatile`."""
    return Composer(
        client_id=CLIENT_ID, deploy=load_deploy(DEV_YAML), units=units, budget=make_budget(RecordingEmit()),
        secrets=dev_secrets(), ceiling=fixed_ceiling(), volatile=_given,
    )


def _offline(fn: Callable[[SqlUnitOfWorkFactory], Awaitable[Any]]) -> Any:
    """`fn(units)` on a factory whose database nobody listens on."""

    async def go() -> Any:
        engine = make_engine(UNREACHABLE, pooled=False)
        try:
            return await fn(SqlUnitOfWorkFactory(engine))
        finally:
            await engine.dispose()

    return run_async(go())


def _refusals(error: pytest.ExceptionInfo[SpecRejected]) -> str:
    return " | ".join(str(item) for item in error.value.report["refusals"])  # type: ignore[index]


# --------------------------------------------------------------------------------------------
# The marker
# --------------------------------------------------------------------------------------------


def test_volatile_marker_declares_an_async_function_of_two_arguments() -> None:
    """Refused when it is declared, naming the function, not when the first request calls it (Hermes's
    `tools/registry.py:ToolRegistry.register` L666, its checks L678-685, as `@tool` does)."""

    async def state(identity: Any, messages: Any) -> str | None:
        return None

    marked = api.volatile(state)
    assert isinstance(marked, VolatileBinding) and marked.fn is state

    def not_async(identity: Any, messages: Any) -> str:
        return "x"

    async def one_argument(identity: Any) -> str:
        return "x"

    with pytest.raises(TypeError, match="not_async.*async def"):
        api.volatile(not_async)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="one_argument.*two arguments"):
        api.volatile(one_argument)  # type: ignore[arg-type]


@pytest.mark.postgres
def test_client_volatile_marker_is_collected_and_reaches_the_tail(compose_db: BudgetDb) -> None:
    compose_probe_volatile.SEEN.clear()
    run = compose_db.seed_run()
    census = ToolCallCensus("anthropic", [ToolUse("probe.layer7"), Text("done")])
    stored: list[bytes] = []

    async def go(engine: AsyncEngine) -> Any:
        made = composer(SqlUnitOfWorkFactory(engine), http_client=httpx.AsyncClient(transport=census),
                        ceiling=fixed_ceiling(["probe.layer7"]))
        assembled = await made.assemble(await made.register(_spec("volatile-marker", MARKED)))
        [tail] = [cap for cap in assembled.engine.root_capability.capabilities if isinstance(cap, RequestTail)]
        assert tail.volatile is compose_probe_volatile.layer7.fn, "the marker did not reach the request tail"
        result = await assembled.engine.run(
            PROMPT, deps=run_deps(run, assembled.ceiling, scopes=("probe.read",)), usage_limits=LIMITS
        )
        # the stored parts, without each request's record of what it stated (the record holds the statements)
        stored.append(ModelMessagesTypeAdapter.dump_json([replace(message, metadata=None) if isinstance(message, ModelRequest)
                                                          else message for message in result.all_messages()]))
        return result.output

    assert compose_db.run(go) == "done"
    assert compose_probe_volatile.SEEN == [(run.run_id, 1), (run.run_id, 3)], "not called before each request"
    assert len(census.requests) == 2
    for number, request in enumerate(census.requests, start=1):
        body = json.loads(request.body)
        last = body["messages"][-1]["content"][-1]
        # PROMPT is English, so the built agent's reply-language directive (C1) follows the client's text in the same block on
        # the first request; the second states only the client's changed text and keeps the first block where it was.
        directive = ("\n\nThe person writes in English. Unless your instructions or the person ask for another language, reply "
                     "in English.") if number == 1 else ""
        assert (last["type"], last["text"]) == (
            "text", ("" if number == 1 else REPLACES + "\n")
            + f"Layer 7 from the client: stage interview, after {2 * number - 1} messages." + directive
        ), f"request {number}: the client's text is not last"
        assert json.dumps(body).count("Layer 7") == number, f"request {number}: an earlier step's text is not where it was"
    assert b"Layer 7" not in stored[0], "the client's text was stored as a part"


@pytest.mark.postgres
def test_two_volatile_markers_are_refused(compose_db: BudgetDb) -> None:
    # Two markers, in two modules: refused at register, naming both, before any database.
    with pytest.raises(SpecRejected) as refused:
        _offline(lambda units: composer(units).register(_spec("volatile-two", MARKED, SECOND)))
    says = _refusals(refused)
    assert f"{MARKED}.layer7" in says and f"{SECOND}.other_layer7" in says, says
    assert "one @volatile function" in says, says

    # A marker beside a composer given its own `volatile`: refused rather than one silently winning, at register
    # (before any database) and at assemble (a snapshot another composer registered).
    with pytest.raises(SpecRejected) as refused:
        _offline(lambda units: _composer_given_volatile(units).register(_spec("volatile-given", MARKED)))
    says = _refusals(refused)
    assert f"{MARKED}.layer7" in says and "the composer was given" in says, says

    async def go(engine: AsyncEngine) -> str:
        ref = await composer(SqlUnitOfWorkFactory(engine)).register(_spec("volatile-given", MARKED))
        with pytest.raises(SpecRejected) as refused:
            await _composer_given_volatile(SqlUnitOfWorkFactory(engine)).assemble(ref)
        return _refusals(refused)

    says = compose_db.run(go)
    assert f"{MARKED}.layer7" in says and "the composer was given" in says, says

    # The same marker, imported into a second listed module, is one marker, taken once.
    assert collect_volatile([MARKED, REEXPORT]) is compose_probe_volatile.layer7.fn
    assert collect_volatile([REEXPORT, MARKED]) is compose_probe_volatile.layer7.fn
    assert collect_volatile(["compose_probe_tools"]) is None
    assert collect_volatile(["compose_probe_tools"], given=_given) is _given


TWO_MARKERS = '''

from agentogami.api import volatile


@volatile
async def layer7_first(identity, messages):
    return "The first."


@volatile
async def layer7_second(identity, messages):
    return "The second."
'''


def test_validate_and_check_refuse_two_volatile_markers(tmp_path: Path) -> None:
    """Review of 7083f14, F2: `agentogami check` runs `validate`, so a spec that `register` refuses for its two markers
    must not pass `validate`: the refusal is one `tools-import` finding, naming both functions by their modules, and
    a client folder with two markers is not ok. Precautions: one marker, and one imported into a second listed module
    (the same function, taken once), still validate. (A marker beside the composer's own `volatile` is about how the
    composer was built, not the spec: `register` and `assemble` refuse it, `test_two_volatile_markers_are_refused`.)"""
    deploy = load_deploy(DEV_YAML)
    found = [
        (refusal.rule, refusal.where, refusal.message)
        for refusal in validate(_spec("volatile-validate", MARKED, SECOND), deploy).refusals
    ]
    assert [(rule, where) for rule, where, _ in found] == [("tools-import", "tools.modules")], found
    assert f"{MARKED}.layer7" in found[0][2] and f"{SECOND}.other_layer7" in found[0][2], found
    for modules in ((MARKED,), (MARKED, REEXPORT), (REEXPORT, MARKED)):
        assert validate(_spec("volatile-one", *modules), deploy).ok, modules

    # A client folder whose one module marks two functions: `check_client`, which `agentogami check` prints, says no.
    root = copy_client(tmp_path)
    with (root / "tools.py").open("a", encoding="utf-8") as tools:
        tools.write(TWO_MARKERS)
    with restored_imports():
        report = check_client(root, "dev", key_secrets())
    assert not report.ok
    assert report.validation is not None
    assert [(refusal.rule, refusal.where) for refusal in report.validation.refusals] == [("tools-import", "tools.modules")]
    [refusal] = report.validation.refusals
    assert "tools.layer7_first" in refusal.message and "tools.layer7_second" in refusal.message, refusal.message


# --------------------------------------------------------------------------------------------
# A host-started run
# --------------------------------------------------------------------------------------------

LAYER_7 = '''

from agentogami.api import volatile

SEEN = []


@volatile
async def layer7(identity, messages):
    """The client's per-turn state, rendered from the run's messages (02.02 part b)."""
    SEEN.append(len(messages))
    return f"Layer 7 from the host's client: stage interview, after {len(messages)} messages."
'''


@pytest.fixture(scope="module")
def host_db(pg_schema: PgSchema) -> Iterator[PgSchema]:
    """A schema of its own for the host-started run, migrated to head (`tests/hosts/test_wiring.py:wiring_db`)."""
    with isolated_schema(pg_schema.url) as schema:

        async def migrate() -> None:
            engine = schema.engine()
            try:
                await upgrade(engine, contract=True)
            finally:
                await engine.dispose()

        run_async(migrate())
        yield schema


@pytest.mark.postgres
def test_a_host_started_run_gets_the_clients_layer_7(host_db: PgSchema, tmp_path: Path) -> None:
    """`open_kernel` is not changed: the composer it builds collects the client's marker. The model is the census,
    reached only through the `http_client`."""
    root = copy_client(tmp_path)
    with (root / "tools.py").open("a", encoding="utf-8") as tools:
        tools.write(LAYER_7)
    settings = settings_for(host_db, tmp_path, root)
    census = CensusTransport(
        "anthropic", [ToolCall("text.word_count", {"text": "one two three"}), Text("It has 3 words.")]
    )
    who = principal(settings.client_id)

    async def scenario() -> tuple[Any, list[Any]]:
        async with httpx.AsyncClient(transport=census) as http, bootstrap(settings, secrets=key_secrets()) as host:
            async with open_kernel(host, load_client(root, "dev"), http_client=http) as kernel:
                run_id = await kernel.runtime.start(
                    who, new_id("session"), "How many words: one two three?", new_id("request")
                )
                [lease] = await kernel.runtime.claim(new_id("worker"), 1)
                await kernel.runtime.execute(lease)
                result = await kernel.runtime.result(run_id, who)
            async with host.engine.connect() as connection:
                rows = await connection.execute(
                    text("SELECT payload FROM messages WHERE run_id = :r ORDER BY idx"), {"r": run_id}
                )
                payloads = [row.payload for row in rows]
            return result, payloads

    with restored_imports():
        put_client_on_path(root)
        result, payloads = run_async(scenario())
        seen = list(sys.modules["tools"].SEEN)

    assert result.status is RunStatus.COMPLETED and result.output == "It has 3 words."
    assert seen == [1, 3], "the client's function was not called before each request with the run's messages"
    assert len(census.requests) == 2
    for number, request in enumerate(census.requests, start=1):
        body = json.loads(request.body)
        last = body["messages"][-1]
        assert last["role"] == "user", f"request {number}: the last message is not the request"
        # "How many words: one two three?" is English (it opens with "How"), so the reply-language directive (C1) follows the
        # client's text in the same block. (item P): the serving host also dates a built agent, last in that block.
        assert last["content"][-1]["type"] == "text"
        # The first request states the client's text, the directive and the date in one block; the second only the
        # client's changed text, after the tool's result
        rest = (re.escape("\n\nThe person writes in English. Unless your instructions or the person ask for another language, "
                          "reply in English.") + r"\n\nToday is \d{4}-\d{2}-\d{2} \(UTC\)\.") if number == 1 else ""
        assert re.fullmatch(
            ("" if number == 1 else re.escape(REPLACES + "\n"))
            + re.escape(f"Layer 7 from the host's client: stage interview, after {2 * number - 1} messages.") + rest,
            last["content"][-1]["text"]
        ), f"request {number}: the client's text is not last"
        assert json.dumps(body).count("Layer 7") == number, f"request {number}: an earlier step's text is not where it was"
    second = json.loads(census.requests[1].body)["messages"]
    assert [message["role"] for message in second] == ["user", "assistant", "user"], "the history is not before it"
    assert [block["type"] for block in second[-1]["content"]] == ["tool_result", "text"], "not after the tool's result"
    assert payloads and "Layer 7" not in json.dumps([{**payload, "metadata": None} for payload in payloads]), \
        "the client's text was stored as a part"
