"""W8 (B2 render): the model is offered the tools its run's mode can use, and no other.

This replaces 's one list for the whole session, which listed the union of both modes (70 tools, about 82 KB, in
Work and in Chat while Chat refused 17 of them) and named the unusable ones in a kernel note. The list is now one fixed
list per mode: the run's own `RunScope`, sorted by name, so a conversation that stays in one mode keeps its cached
prefix, and a switch costs one rewrite instead of carrying tools the mode cannot use on every request.

Through runtime on Postgres, with the host's mode-aware root scope (`RootScopeBinding`) and a capability whose tool Chat
drops (`mode_probe_tools.verification`: `mode.verify`, its owner `verification`, `scoping.CHAT_DROPS`):
- `test_each_mode_lists_only_the_tools_it_can_use`: a Work run and a Chat run in one session. Chat's list lacks the
  Work-only tool and offers `recommend_work`; Work's list has the tool and not `recommend_work`; both sorted; no kernel
  note about unusable tools; a second run in the same mode sends the same tool bytes.
- `test_a_work_only_tool_called_in_chat_is_refused_by_name`: dispatch refuses the call with policy's bare reason
  ("This tool is not available in this run."); the tool's body never runs; the denial is recorded.
- `test_the_exposure_*`: the exposure's rules without a database.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

_RUNTIME_TESTS = Path(__file__).resolve().parents[1] / "runtime"
if str(_RUNTIME_TESTS) not in sys.path:
    sys.path.insert(0, str(_RUNTIME_TESTS))

import mode_probe_tools  # noqa: E402 - compose imports the capability module by its catalog path
import runtime_probe_tools  # noqa: E402, F401
from compose_harness import SeededRun, run_deps  # noqa: E402
from execute_harness import LOOK, Call, Probe, Rig, Turn, spec  # noqa: E402
from pydantic_ai import RunContext  # noqa: E402
from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest, ModelResponse, TextPart, UserPromptPart  # noqa: E402
from pydantic_ai.models import ModelRequestContext, ModelRequestParameters  # noqa: E402
from pydantic_ai.models.test import TestModel  # noqa: E402
from pydantic_ai.tools import ToolDefinition  # noqa: E402
from pydantic_ai.usage import RunUsage  # noqa: E402
from runtime_harness import RuntimeDb, migrated_runtime_db  # noqa: E402

from agentogami.api import NEVER, EffectClass  # noqa: E402
from agentogami.contracts import AgentSpec, Limits, RunFence, RunScope, ToolSpec  # noqa: E402
from agentogami.kernel.compose import Composer  # noqa: E402
from agentogami.kernel.context.tools import ToolExposure  # noqa: E402
from agentogami.kernel.gateway.tool_names import wire_name  # noqa: E402
from agentogami.kernel.policy.root import RootScopeBinding  # noqa: E402
from agentogami.testing.census import ToolCensus  # noqa: E402
from agentogami.testing.db import PgSchema  # noqa: E402

VERIFY = "mode.verify"
NOT_AVAILABLE = "This tool is not available in this run."


@pytest.fixture(scope="module")
def runtime_db(pg_schema: PgSchema) -> Iterator[RuntimeDb]:
    yield from migrated_runtime_db(pg_schema)


@dataclass
class PinProbe(Probe):
    census: ToolCensus = field(default_factory=ToolCensus)


def _pin_rig(db: RuntimeDb, monkeypatch: pytest.MonkeyPatch, turns: list[Turn]) -> Rig:
    """The runtime rig, its agent the probes plus the fake `verification` capability, its root scope the host's own
    mode-aware binding (as `test_runtime_mode.mode_rig` builds it, without the execution backend)."""
    rig = Rig(db, turns)
    raw = spec().model_dump(mode="json")
    raw["capabilities"] = {"verification": {}}
    rig.agent = AgentSpec.model_validate(raw)
    rig.allowed_tools = frozenset({LOOK, "probe.retry", "probe.blocked", "probe.poll", "probe.defer", "read_artifact",
                                   "search_artifact", VERIFY})
    rig.probe = PinProbe()
    initialize, register = Composer.__init__, Composer.register

    def with_catalog(composer: Composer, **kwargs: Any) -> None:
        kwargs.update(catalog={"verification": mode_probe_tools.CATALOG["verification"]}, client_root=_RUNTIME_TESTS)
        initialize(composer, **kwargs)

    async def with_root(composer: Composer, agent: AgentSpec) -> Any:
        reference = await register(composer, agent)
        await composer.assemble(reference)
        tools, owners = composer._assembled_tools(reference)
        assert dict(owners) == {VERIFY: "verification"}
        if rig.root_scope is None:
            rig.root_scope = RootScopeBinding(agent.policy, tools, rig.limits, 3600.0, capability_of=owners)
        return reference

    monkeypatch.setattr(Composer, "__init__", with_catalog)
    monkeypatch.setattr(Composer, "register", with_root)
    return rig


def _blocks(message: dict[str, Any]) -> list[dict[str, Any]]:
    content = message["content"]
    return [{"type": "text", "text": content}] if isinstance(content, str) else content


def _no_markers(value: Any) -> Any:
    return json.loads(json.dumps(value), object_hook=lambda item: {k: v for k, v in item.items() if k != "cache_control"})


@pytest.mark.postgres
@pytest.mark.parametrize(("first", "second"), [("work", "chat"), ("chat", "work")])
def test_each_mode_lists_only_the_tools_it_can_use(
    runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch, first: str, second: str
) -> None:
    rig = _pin_rig(runtime_db, monkeypatch, [Turn(text="One."), Turn(text="Two."), Turn(text="Three.")])
    one = rig.execute("First question.", mode=first)
    two = rig.execute("Second question.", mode=second)
    three = rig.execute("Third question.", mode=first)
    assert one.error is None and two.error is None and three.error is None
    assert [runtime_db.run_row(run.lease.run_id)["mode"] for run in (one, two, three)] == [first, second, first]
    bodies = dict(zip(("one", "two", "three"), rig.census.bodies()))
    by_mode = {first: bodies["one"], second: bodies["two"]}

    names = {mode: [tool["name"] for tool in body.get("tools", [])] for mode, body in by_mode.items()}
    # The request body holds the wire form of a dotted name (`mode.verify` goes out as `mode_verify`)
    assert wire_name(VERIFY) in names["work"] and "recommend_work" not in names["work"], names["work"]
    assert wire_name(VERIFY) not in names["chat"] and "recommend_work" in names["chat"], names["chat"]
    for mode, listed in names.items():
        functions = [name for name in listed if name not in ("final_result", "recommend_work")]  # output tools follow
        assert functions == sorted(functions), f"{mode}: the list is sorted by name, one order on every request"
    chat_schema = next(tool for tool in by_mode["chat"]["tools"] if tool["name"] == "recommend_work")
    assert chat_schema["input_schema"]["properties"]["required_capability"]["enum"] == ["verification"]

    # The same mode twice sends the same tool bytes (the cached prefix), and the system text is one text for both modes.
    assert json.dumps(_no_markers(bodies["one"]["tools"])) == json.dumps(_no_markers(bodies["three"]["tools"]))
    assert json.dumps(_no_markers(bodies["one"]["system"])) == json.dumps(_no_markers(bodies["two"]["system"]))

    # No kernel note about listed-but-unusable tools: nothing unusable is listed.
    for body in bodies.values():
        assert "not usable in" not in json.dumps(body["messages"]), "a note about tools the mode cannot use"
    for run in (one, two, three):
        assert b"stay listed for this conversation" not in ModelMessagesTypeAdapter.dump_json(rig.stored(run.lease.run_id))


@pytest.mark.postgres
def test_a_work_only_tool_called_in_chat_is_refused_by_name(runtime_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _pin_rig(runtime_db, monkeypatch, [Turn(calls=(Call(VERIFY, {"key": "x"}),)), Turn(text="Done.")])
    outcome = rig.execute("Verify it.", mode="chat")
    assert outcome.error is None, outcome.error
    _, answer = rig.census.bodies()
    [result] = [block for message in answer["messages"] for block in _blocks(message) if block["type"] == "tool_result"]
    text = result["content"] if isinstance(result["content"], str) else "".join(
        block["text"] for block in result["content"] if block["type"] == "text")
    assert json.loads(text) == {"error": NOT_AVAILABLE}, text  # dispatch's denial, policy's bare reason
    assert "work" not in text.lower(), "the refusal says what to do next"
    assert not any(key == "verify" for _, key in rig.probe.looked), "the Work-only tool ran in Chat"
    denied = [event for event in rig.events(outcome.lease.run_id) if event["type"] == "tool.denied"]
    assert len(denied) == 1, denied


# --------------------------------------------------------------------------------------------
# The rules, without a database
# --------------------------------------------------------------------------------------------


def _deps(allowed: set[str]) -> Any:
    limits = Limits(model_requests=10, tool_calls=10, active_time_s=120.0, policy_denials=3, spend=500_000)
    scope = RunScope(allowed_tools=frozenset(allowed), limits=limits, depth=0, deadline=datetime(2030, 1, 1, tzinfo=timezone.utc))
    return run_deps(SeededRun(run_id="r1", segment_id="g1", fence=RunFence(run_id="r1", generation=1)), scope)


def _exposed(deps: Any) -> tuple[list[str], list[Any], list[Any]]:
    """What the exposure hands on: the function tools' names, the output tools and the last request's parts."""
    task = ToolSpec(name="mode.task", version="1", input_model=runtime_probe_tools.LookArgs, effect=EffectClass.READ,
                    scopes=frozenset(), approval=NEVER)
    defs = [ToolDefinition(name=name, parameters_json_schema={"type": "object"}) for name in ("z.read", "mode.task", "a.read")]
    exposure = ToolExposure([(task, "tasks")])
    recommend = ToolDefinition(name="recommend_work", kind="output", parameters_json_schema={
        "type": "object", "properties": {"required_capability": {"type": "string"}}})
    context = ModelRequestContext(model=TestModel(), messages=[ModelRequest(parts=[UserPromptPart("hi")])],
                                  model_settings=None, model_request_parameters=ModelRequestParameters(
                                      function_tools=defs, output_tools=[recommend]))
    seen: list[ModelRequestContext] = []

    async def handler(request: ModelRequestContext) -> ModelResponse:
        seen.append(request)
        return ModelResponse(parts=[TextPart("ok")])

    ctx = RunContext(deps=deps, model=TestModel(), usage=RunUsage())
    asyncio.run(exposure.wrap_model_request(ctx, request_context=context, handler=handler))
    [sent] = seen
    return ([tool.name for tool in sent.model_request_parameters.function_tools],
            sent.model_request_parameters.output_tools, list(sent.messages[-1].parts))


def test_the_exposure_lists_the_runs_own_scope_sorted_and_recommends_work_only_where_it_is_missing() -> None:
    work_tools, work_outputs, work_parts = _exposed(_deps({"z.read", "mode.task", "a.read"}))
    chat_tools, chat_outputs, chat_parts = _exposed(_deps({"z.read", "a.read"}))
    assert work_tools == ["a.read", "mode.task", "z.read"], "Work: its scope, sorted"
    assert chat_tools == ["a.read", "z.read"], "Chat: its scope, sorted, without the Work-only tool"
    assert work_outputs == [], "Work holds every Work capability: nothing to recommend"
    assert chat_outputs and chat_outputs[0].parameters_json_schema["properties"]["required_capability"]["enum"] == ["tasks"]
    assert len(work_parts) == len(chat_parts) == 1, "no kernel note about unusable tools is appended"
