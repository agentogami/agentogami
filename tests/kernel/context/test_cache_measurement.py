"""Gap 4 of the cache audit (docs/refactor/caching/01-cache-audit-2026-10-18.md section 4; 02.97): the gateway
measures the prompt cache and detects prefix breaks.

(a) Usage, through runtime on Postgres (`test_each_settled_call_records_and_logs_its_cache_buckets`): every settled
model call's `attempt.settled` event carries its input, output, cache reads and cache writes; its actual is priced with
them; one `model call settled` line logs them with the hit rate; and `budget.cache_usage` sums a run tree's calls.

(b) The break detector (`gateway/cache_metrics.py:watch_prefix`, `events/fingerprint.py`):
- `test_an_unchanged_next_turn_reports_no_prefix_change`: a two-run session whose history holds: no line.
- `test_a_reordered_dict_result_reports_its_index`: with gap 3's canonical rendering planted away (the label pass of
  before), the JSONB reload reorders run 1's dict result, and run 2's first request reports the break at that
  message's entry, with run 1's last request's length.
- `test_a_tool_list_change_reports_entry_zero`: run 2 is offered one tool fewer: the break is at entry 0.
- `test_*watch*`, `test_*fingerprint*`, `test_the_tail_*`: the watch's rules (a projected request recorded and not
  reported, keys apart), the hashes' order sensitivity, and the tail's hand-off (`request_history`).

Ported from hermes-agent@0a374d16 agent/turn_usage.py (L191-209).
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

_RUNTIME_TESTS = str(Path(__file__).resolve().parents[1] / "runtime")
if _RUNTIME_TESTS not in sys.path:
    sys.path.insert(0, _RUNTIME_TESTS)

import runtime_probe_tools  # noqa: E402, F401 - compose imports `tools.modules` by path; it must be in sys.modules
from compose_harness import SeededRun, run_deps  # noqa: E402
from execute_harness import LOOK, POLL, Call, Rig, Turn, deploy_file  # noqa: E402
from pydantic_ai import RunContext  # noqa: E402
from pydantic_ai.messages import (  # noqa: E402
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestContext, ModelRequestParameters  # noqa: E402
from pydantic_ai.models.test import TestModel  # noqa: E402
from pydantic_ai.tools import ToolDefinition  # noqa: E402
from pydantic_ai.usage import RunUsage  # noqa: E402
from runtime_harness import RuntimeDb, migrated_runtime_db  # noqa: E402

import agentogami.kernel.context.tail as tail_module  # noqa: E402
from agentogami.contracts import LimitReason, Limits, RunFence, RunScope, Scope  # noqa: E402
from agentogami.kernel.budget import cache_usage, summary_request  # noqa: E402
from agentogami.kernel.context.tail import RequestTail  # noqa: E402
from agentogami.kernel.events.canonical import canonical_part  # noqa: E402
from agentogami.kernel.events.fingerprint import RequestHistory, message_hashes, request_header, request_history  # noqa: E402
from agentogami.kernel.events.untrusted import label_tool_result  # noqa: E402
from agentogami.kernel.gateway import cache_metrics  # noqa: E402
from agentogami.kernel.gateway.cache_metrics import PrefixWatch  # noqa: E402
from agentogami.kernel.state import SqlUnitOfWorkFactory  # noqa: E402
from agentogami.testing.db import PgSchema  # noqa: E402

RESULT = {"workspace_id": "ws_0123456789ab", "state": "draft", "sha256": "ab" * 32, "draft_id": "drf_1", "revision": 3}


@pytest.fixture(scope="module")
def runtime_db(pg_schema: PgSchema) -> Iterator[RuntimeDb]:
    yield from migrated_runtime_db(pg_schema)


class Lines(logging.Handler):
    """The cache lines the gateway logs, by their `event` field."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def of(self, event: str) -> list[logging.LogRecord]:
        return [record for record in self.records if getattr(record, "event", None) == event]


@pytest.fixture
def lines() -> Iterator[Lines]:
    """The gateway's cache lines, with this worker's fingerprints forgotten first (a test's sessions are its own)."""
    cache_metrics.prefixes.clear()
    handler = Lines()
    # The budget package's `cache_usage` (the reader) shadows its module's name, so the module's logger is named here.
    loggers = [logging.getLogger(name) for name in (cache_metrics.__name__, "agentogami.kernel.budget.cache_usage",
                                                     tail_module.__name__)]
    levels = [logger.level for logger in loggers]
    for logger in loggers:
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
    try:
        yield handler
    finally:
        for logger, level in zip(loggers, levels):
            logger.removeHandler(handler)
            logger.setLevel(level)


def _settled(rig: Rig, run_id: str) -> list[dict[str, Any]]:
    return [event["payload"] for event in rig.events(run_id) if event["type"] == "attempt.settled"]


# --------------------------------------------------------------------------------------------
# (a) usage
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
def test_each_settled_call_records_and_logs_its_cache_buckets(runtime_db: RuntimeDb, lines: Lines) -> None:
    rig = Rig(runtime_db, [
        Turn(calls=(Call(LOOK, {"key": "a"}),), input_tokens=40, cache_write_tokens=900, output_tokens=12),
        Turn(text="Done.", input_tokens=30, cache_read_tokens=900, cache_write_tokens=60, output_tokens=7),
    ])
    outcome = rig.execute("Look a up.")
    assert outcome.error is None, outcome.error
    run_id = outcome.lease.run_id

    settled = _settled(rig, run_id)
    assert [payload["usage"] for payload in settled] == [
        {"input_tokens": 940, "output_tokens": 12, "cache_read_tokens": 0, "cache_write_tokens": 900},
        {"input_tokens": 990, "output_tokens": 7, "cache_read_tokens": 900, "cache_write_tokens": 60},
    ], "a settlement does not carry the call's cache reads and writes"
    # The actual counts each bucket at the deploy file's own price (micro-units per Mtok), rounded up once: budgets
    # are exact with cache reads and writes in.
    [model] = [model for provider in deploy_file().providers.values() for model in provider.models.values()]
    prices = model.prices
    for payload in settled:
        usage = payload["usage"]
        uncached = usage["input_tokens"] - usage["cache_read_tokens"] - usage["cache_write_tokens"]
        amount = (uncached * prices.input + usage["cache_read_tokens"] * prices.cache_read
                  + usage["cache_write_tokens"] * prices.cache_write + usage["output_tokens"] * prices.output)
        assert payload["actual"] == -(-amount // 1_000_000), payload

    calls = lines.of("cache.usage")
    assert len(calls) == 2, "not one line per settled model call"
    second = calls[1]
    assert (second.run_id, second.role, second.cache_read_tokens, second.cache_write_tokens) == (run_id, "main", 900, 60)
    assert (second.input_tokens, second.uncached_tokens, second.output_tokens) == (990, 30, 7)
    assert second.hit_pct == round(100 * 900 / 990, 1)
    assert "hit=90.9%" in second.getMessage() and "cache_read=900" in second.getMessage()

    async def totals(engine: Any) -> Any:
        principal = rig.principal()
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id=principal.client_id, tenant_id=principal.tenant_id)) as uow:
            return await cache_usage(uow, run_id)

    total = runtime_db.run(totals)
    assert (total.calls, total.input_tokens, total.output_tokens) == (2, 1930, 19)
    # Review L3: one line when the run ends, its own totals, counts only.
    [ended] = lines.of("cache.run_usage")
    assert (ended.run_id, ended.calls, ended.input_tokens, ended.cache_read_tokens, ended.cache_write_tokens) == (
        run_id, 2, 1930, 900, 960)
    assert "Look a up" not in ended.getMessage()
    assert (total.cache_read_tokens, total.cache_write_tokens, total.uncached_tokens) == (900, 960, 70)
    assert total.hit_pct == round(100 * 900 / 1930, 1)


# --------------------------------------------------------------------------------------------
# (b) the break detector, through runtime
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
def test_an_unchanged_next_turn_reports_no_prefix_change(runtime_db: RuntimeDb, lines: Lines) -> None:
    steps: list[int] = []

    async def volatile(identity: Any, messages: Any) -> str:
        steps.append(len(steps))
        return f"Layer 7, step {len(steps)}: new on every request, never history."

    rig = Rig(runtime_db, [Turn(calls=(Call(LOOK, {"key": "a"}),)), Turn(text="One."), Turn(text="Two.")],
              volatile=volatile)

    async def on_look(prepared: Any) -> Any:
        return dict(RESULT)  # a dict JSONB reorders: gap 3 keeps it stable

    rig.probe.on_look = on_look
    assert rig.execute("First.").error is None
    assert rig.execute("Second.").error is None
    assert len(rig.census.bodies()) == 3 and len(steps) == 3, "a request without its layer-7 tail"
    assert lines.of("cache.prefix_changed") == [], [record.getMessage() for record in lines.records]


@pytest.mark.postgres
def test_a_reordered_dict_result_reports_its_index(
    runtime_db: RuntimeDb, lines: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The plant: the request copy of before gap 3, which labels results but renders a dict in its key order.
    def labels_only(message: ModelMessage, untrusted: frozenset[str]) -> ModelMessage:
        if not isinstance(message, ModelRequest):
            return message
        parts = [label_tool_result(part, untrusted) for part in message.parts]
        return message if all(new is old for new, old in zip(parts, message.parts)) else replace(message, parts=parts)

    monkeypatch.setattr(tail_module, "canonical_message", labels_only)
    rig = Rig(runtime_db, [Turn(calls=(Call(LOOK, {"key": "a"}),)), Turn(text="One."), Turn(text="Two.")])

    async def on_look(prepared: Any) -> Any:
        return dict(RESULT)

    rig.probe.on_look = on_look
    assert rig.execute("First.").error is None
    assert lines.of("cache.prefix_changed") == [], "a break inside run 1, whose dict was never reloaded"
    assert rig.execute("Second.").error is None
    [changed] = lines.of("cache.prefix_changed")
    # Entry 0 is the header; then the question (1), the call (2), and the request holding the reloaded result (3).
    # Run 1's last request was the header and those three messages.
    assert (changed.at, changed.previous_len, changed.role) == (3, 4, "main"), changed.getMessage()


@pytest.mark.postgres
def test_a_tool_list_change_reports_entry_zero(runtime_db: RuntimeDb, lines: Lines) -> None:
    rig = Rig(runtime_db, [Turn(text="One."), Turn(text="Two.")], allowed_tools=frozenset({LOOK, POLL}))
    assert rig.execute("First.").error is None
    rig.allowed_tools = frozenset({LOOK})  # the next run's scope offers one tool fewer
    assert rig.execute("Second.").error is None
    tools = [[tool["name"] for tool in body.get("tools", [])] for body in rig.census.bodies()]
    assert tools[0] != tools[1], "the plant did not change the tool list"
    [changed] = lines.of("cache.prefix_changed")
    assert (changed.at, changed.previous_len) == (0, 2), changed.getMessage()


# --------------------------------------------------------------------------------------------
# (b) the parts
# --------------------------------------------------------------------------------------------


def test_the_watch_reports_a_change_inside_the_previous_request_only() -> None:
    watch = PrefixWatch(size=2)
    key = ("c", "t", "s1", "main")
    assert watch.observe(key, ("h", "a", "b"), projected=False) is None, "no previous request"
    assert watch.observe(key, ("h", "a", "b", "c", "d"), projected=False) is None, "a grown history is a prefix"
    assert watch.observe(key, ("h", "a", "X", "c", "d", "e"), projected=False) == (2, 5)
    assert watch.observe(key, ("H", "a", "X"), projected=True) is None, "a projection is recorded, not reported"
    assert watch.observe(key, ("H", "a"), projected=False) == (2, 3), "a shorter history is a break at its end"
    other = ("c", "t", "s2", "main")
    assert watch.observe(other, ("z",), projected=False) is None, "another conversation compared with this one"
    watch.observe(("c", "t", "s3", "main"), ("y",), projected=False)
    assert watch.observe(key, ("Q",), projected=False) is None, "the least recently seen conversation was kept"


def test_fingerprint_sees_order_and_ignores_what_no_wire_sends() -> None:
    call = ModelResponse(parts=[ToolCallPart("t", {"b": 1, "a": 2}, tool_call_id="c1")], model_name="m1")
    swapped = ModelResponse(parts=[ToolCallPart("t", {"a": 2, "b": 1}, tool_call_id="c1")], model_name="m2")
    result = ModelRequest(parts=[ToolReturnPart("t", {"b": 1, "a": 2}, tool_call_id="c1")])
    reordered = ModelRequest(parts=[ToolReturnPart("t", {"a": 2, "b": 1}, tool_call_id="c1")], instructions="other")
    assert message_hashes([call]) != message_hashes([swapped]), "a reordered argument dict is a change on the wire"
    assert message_hashes([result]) != message_hashes([reordered]), "a reordered result dict is a change on the wire"
    canonical = [ModelRequest(parts=[canonical_part(part) for part in message.parts]) for message in (result, reordered)]
    assert message_hashes(canonical[:1]) == message_hashes(canonical[1:]), "the canonical copies differ"
    stamped = ModelRequest(parts=[UserPromptPart("hi", timestamp=datetime(2020, 1, 1, tzinfo=timezone.utc))])
    assert message_hashes([stamped]) == message_hashes([ModelRequest(parts=[UserPromptPart("hi")])]), "a timestamp"

    one = ToolDefinition(name="a.tool", description="A.", parameters_json_schema={"type": "object"})
    two = ToolDefinition(name="b.tool", description="B.", parameters_json_schema={"type": "object"})
    header = request_header("m", ModelRequestParameters(function_tools=[one, two]))
    assert header == request_header("m", ModelRequestParameters(function_tools=[one, two]))
    assert header != request_header("m", ModelRequestParameters(function_tools=[two, one])), "the tools' order"
    assert header != request_header("m", ModelRequestParameters(function_tools=[one])), "a tool fewer"
    assert header != request_header("other", ModelRequestParameters(function_tools=[one, two])), "the model"


def _deps() -> Any:
    run = SeededRun(run_id="run-1", segment_id="seg-1", fence=RunFence(run_id="run-1", generation=1))
    limits = Limits(model_requests=10, tool_calls=10, active_time_s=120.0, policy_denials=3, spend=500_000)
    return run_deps(run, RunScope(allowed_tools=frozenset({"t"}), limits=limits, depth=0,
                                  deadline=datetime(2030, 1, 1, tzinfo=timezone.utc)))


def _handed(stored: list[ModelMessage], sent: list[ModelMessage]) -> Any:
    """What the tail hands the gateway (`request_history`) for a request of `sent` in a run that stored `stored`."""
    model = TestModel()
    seen: list[Any] = []

    async def handler(context: ModelRequestContext) -> ModelResponse:
        seen.append(request_history.get())
        return ModelResponse(parts=[TextPart("ok")])

    async def state(_: Any, __: Any) -> str:
        return "Layer 7: stage interview."

    context = ModelRequestContext(model=model, messages=sent, model_settings=None,
                                  model_request_parameters=ModelRequestParameters())
    ctx = RunContext(deps=_deps(), model=model, usage=RunUsage(), messages=stored)
    asyncio.run(RequestTail(volatile=state).wrap_model_request(ctx, request_context=context, handler=handler))
    assert request_history.get() is None, "the view outlived its request"
    [view] = seen
    return view


def test_the_tail_hands_over_the_history_without_its_tail() -> None:
    history: list[ModelMessage] = [
        ModelRequest(parts=[UserPromptPart("look it up")]),
        ModelResponse(parts=[ToolCallPart("t", {"key": "x"}, tool_call_id="c1")]),
        ModelRequest(parts=[ToolReturnPart("t", dict(RESULT), tool_call_id="c1")]),
    ]
    view = _handed(history, list(history))
    canonical = [history[0], history[1], ModelRequest(parts=[canonical_part(history[2].parts[0])])]
    assert view.hashes == message_hashes(canonical), "not the canonical history, or the layer-7 text is in it"
    assert view.projected is False


def test_the_tail_marks_a_shortened_or_projected_request() -> None:
    history: list[ModelMessage] = [
        ModelRequest(parts=[UserPromptPart("look it up")]),
        ModelResponse(parts=[ToolCallPart("t", {"key": "x"}, tool_call_id="c1")]),
        ModelRequest(parts=[ToolReturnPart("t", "a long result " * 20, tool_call_id="c1")]),
    ]
    shortened = [*history[:2], ModelRequest(parts=[ToolReturnPart("t", "[shortened]", tool_call_id="c1")])]
    assert _handed(history, shortened).projected is True, "a shortened result (a new part) is not marked"


# --------------------------------------------------------------------------------------------
# Review M1, M4, M5: measurement never fails a request; bounded memory; the silent cases
# --------------------------------------------------------------------------------------------


class Unserializable:
    """A value no JSON renderer takes (the reviewer's probe: PydanticSerializationError)."""


def test_an_unhashable_history_still_sends_its_request(lines: Lines) -> None:
    history: list[ModelMessage] = [
        ModelRequest(parts=[UserPromptPart("look it up")]),
        ModelResponse(parts=[ToolCallPart("t", {"key": "x"}, tool_call_id="c1")]),
        ModelRequest(parts=[ToolReturnPart("t", Unserializable(), tool_call_id="c1")]),
    ]
    assert canonical_part(history[2].parts[0]) is history[2].parts[0], "rendering a value it cannot take failed"
    view = _handed(history, list(history))  # the handler ran: the request went on
    assert view is None, "a view of a history that could not be hashed"
    [skipped] = [record for record in lines.records if "fingerprint skipped" in record.getMessage()]
    assert skipped.getMessage().endswith("PydanticSerializationError") and "Unserializable" not in skipped.getMessage()


def test_the_watch_and_the_usage_line_never_raise(lines: Lines, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: Any) -> str:
        raise RuntimeError("secret text from the request")

    monkeypatch.setattr(cache_metrics, "request_header", broken)
    token = request_history.set(RequestHistory(("a",), False))
    try:
        cache_metrics.watch_prefix(_deps(), "main", "m", ModelRequestParameters())
    finally:
        request_history.reset(token)
    cache_metrics.log_settled(_deps(), "att-1", "main", "m", None)  # type: ignore[arg-type]
    texts = [record.getMessage() for record in lines.records]
    assert any(text.endswith("RuntimeError") and "prefix watch skipped" in text for text in texts), texts
    assert any(text.endswith("AttributeError") and "usage line skipped" in text for text in texts), texts
    assert not any("secret text" in text for text in texts), "an error's text reached the log"


def test_the_watch_keeps_a_bounded_window_per_conversation() -> None:
    watch = PrefixWatch(hashes=4)  # entry 0 and the newest three message hashes
    key = ("c", "t", "s1", "main")
    history = ("h", *(f"m{index}" for index in range(10)))
    watch.observe(key, history, projected=False)
    assert watch.observe(key, (*history, "m10"), projected=False) is None
    old_change = ("h", "X", *history[2:], "m10", "m11")
    assert watch.observe(key, old_change, projected=False) is None, "a change older than the window was compared"
    recent = (*old_change[:-2], "Y", "m11")
    assert watch.observe(key, recent, projected=False) == (11, 13), "a change inside the window, at its index"
    assert watch.observe(key, ("H", *recent[1:]), projected=False) == (0, 13), "entry 0 is always kept"


_TOOLS = ModelRequestParameters(function_tools=[ToolDefinition(name="t", parameters_json_schema={"type": "object"})])


def _watched(deps: Any, hashes: tuple[str, ...], *, projected: bool = False,
             parameters: ModelRequestParameters = _TOOLS) -> None:
    token = request_history.set(RequestHistory(hashes, projected))
    try:
        cache_metrics.watch_prefix(deps, "main", "m", parameters)
    finally:
        request_history.reset(token)


def test_a_compaction_request_is_recorded_and_not_reported(lines: Lines) -> None:
    deps = _deps()
    _watched(deps, ("q", "a", "r"))
    _watched(deps, ("summary", "r"), projected=True)  # a compaction's projection: a change by design
    assert lines.of("cache.prefix_changed") == []
    _watched(deps, ("summary", "r", "a2", "q2"))  # compared with the projection it followed: a prefix
    assert lines.of("cache.prefix_changed") == []


def test_a_step_limit_summary_request_is_not_watched(lines: Lines) -> None:
    deps = _deps()
    _watched(deps, ("q", "a", "r"))
    with summary_request(LimitReason.MODEL_REQUESTS):
        _watched(deps, ("q", "a", "r", "a2"), parameters=ModelRequestParameters())  # the summary has no tools
    _watched(deps, ("q", "a", "r", "a2", "q2"))
    assert lines.of("cache.prefix_changed") == [], "the summary was reported or became the previous request"


def test_a_child_run_is_its_own_conversation(lines: Lines) -> None:
    parent = _deps()
    child = parent.model_copy(update={"identity": parent.identity.model_copy(
        update={"run_id": "child-1", "parent_run_id": parent.identity.run_id})})
    _watched(parent, ("q", "a", "r"))
    _watched(child, ("task", "x"))  # the child's own instructions and history: not the parent's prefix
    assert lines.of("cache.prefix_changed") == [], "the child was compared with its parent's session"
    _watched(child, ("task", "Y"))
    [changed] = lines.of("cache.prefix_changed")
    assert (changed.run_id, changed.at, changed.previous_len) == ("child-1", 2, 3)  # entry 0 is the header
    _watched(parent, ("q", "a", "r", "a2"))
    assert len(lines.of("cache.prefix_changed")) == 1, "the child's request became the parent's previous one"
