"""T02.65: the step-limit summary (gateway-budget.md section 5 row 02.65 and T02.65; as amended by design
section 7.1 "Stopping rule" L577).

The rule: money and time limits stop with no wrap-up (cost, `active_time`, the deadline), and so do `denials`,
`no_progress`, `context` and `depth`. At the model-request limit, the last allowed request is the summary; at the
tool-call limit, the frontier refuses the count, dispatch refuses the response's calls with the reason, and the next
request is the summary. The summary is sent with no tools and the summary instruction as the last user part of the
request copy (never stored), goes through normal admission reserved `main`, and counts inside the limits: when
admission refuses it, the run stops with its earlier partial output. A run that ends on its summary ends
`limit_reached(model_requests|tool_calls)` with the summary text as its output and its partial output.

Every run here is a real one (`execute_harness.Rig`: the real `Composer`, budget, runtime and the census transport on
the anthropic wire), with limits of 3 model requests and 2 tool calls, a tiny cost allowance and a fake clock:

- `test_last_request_at_model_limit_is_tools_off_summary`, `test_tool_call_limit_next_request_summarizes`: the two
  ways in, read off the wire (no `tools`, the instruction last), the attempts (`main`) and the run's end;
- `test_money_and_time_limits_stop_without_summary`, `test_no_summary_for_no_progress_or_denials`: the stops with no
  summary;
- `test_summary_refused_by_admission_stops_with_partial`: the summary admitted like any request, and refused;
- `test_summary_after_a_retry_prompt_is_reserved_main`: the summary is `main` even when the gateway's inference
  (`_first_purpose`) would name it `output_retry`;
- `test_summary_answered_with_a_tool_call_runs_no_tool`: tools are off on the wire, and a call the model makes anyway
  never runs;
- `test_resume_after_the_summary_ends_limit_reached`: a worker that dies in the end after the summary was stored; the
  resumed run ends `limit_reached(model_requests)` from the records, with no request;
- `test_summary_copy_keeps_pairs_whole`: the tail and the exposure on their own, on a copy whose last request answers a
  call and re-asks another.

The 02.65 review's fixes:
- `test_summary_marked_again_after_a_client_hooks_retry` (F1): a client hook's `ModelRetry` on the summary makes a
  retry request no frontier answered; it is the summary again, or admission refuses it;
- `test_summary_mark_is_reset_after_the_block` (F3): the seam's mark ends with its block, a block that raised too;
- `test_paid_read_refused_at_dispatch_sends_no_summary` (F5): a stop dispatch sets sends no summary, even with money
  left for a request;
- `test_the_sdk_never_caps_requests_before_our_limit` (O1): a run past the SDK's default 50 requests ends by its own
  limit;
- `test_a_one_request_limit_sends_no_summary`, `test_a_two_request_limit_makes_request_two_the_summary`: the
  summary only when the model-request limit is above 1.

Precautions ported from the references' own handling (no test of theirs covers the summary itself):
- hermes-agent@0a374d167 agent/chat_completion_helpers.py:handle_max_iterations (L2364-2420): the summary request is
  sent with the tools removed (L2313-2338 for the Codex and Anthropic paths), its tool calls are discarded
  (`_summary_text`, L2300-2310), and an interrupted or failed turn gets no summary (agent/turn_finalizer.py L135-170);
- opencode@aec0b9a packages/core/src/session/runner/llm.ts (L202-254): the last step sends no tools (L203, L221) and
  fails any tool call the model makes ("Tools are disabled after the maximum agent steps", L254);
- reference-app backend/app/services/agent_runner.py (L1706-1719, L2339+, L2615-2619): request N is kept for a
  tools-off partial answer, only for the request and tool-call limits, never past the spend or the deadline, and only
  when the request limit is above 1 ("A one-request run cannot reserve a second phase", L1708-1710).
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import json
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic_ai import ModelRetry, RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestContext, ModelRequestParameters
from pydantic_ai.models.test import TestModel
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.usage import RunUsage, UsageLimits
from sqlalchemy.ext.asyncio import AsyncEngine

for _folder in ("runtime", "context"):
    _TESTS = str(Path(__file__).resolve().parents[1] / _folder)
    if _TESTS not in sys.path:
        sys.path.insert(0, _TESTS)

import runtime_probe_tools  # noqa: E402, F401 - compose imports `tools.modules` by path; it must be in sys.modules
import status_probe_tools  # noqa: E402, F401 - the same, for its paid read (`paid.lookup`)
from execute_harness import BLOCKED, LOOK, PROBE_TOOLS, RETRY, Call, Outcome, Rig, SimulatedCrash, Turn  # noqa: E402
from compose_harness import SeededRun, run_deps  # noqa: E402 - on sys.path once execute_harness is imported
from runtime_harness import NOW, Ports, RecordingRejector, RuntimeDb, make_runtime, migrated_runtime_db  # noqa: E402
from status_probe_tools import PAID  # noqa: E402

import agentogami.kernel.compose.composer as composer_module  # noqa: E402
from agentogami.contracts import (  # noqa: E402
    LimitReason,
    Limits,
    PrincipalKind,
    ReservationPurpose,
    RunFence,
    RunScope,
    RunStatus,
)
from agentogami.kernel.budget import Budget, Refused, summarizing, summary_request  # noqa: E402
from agentogami.kernel.compose.engine import build_engine  # noqa: E402
from agentogami.kernel.context.pairs import split_pairs  # noqa: E402
from agentogami.kernel.context.tail import RequestTail  # noqa: E402
from agentogami.kernel.context.tools import ToolExposure  # noqa: E402
from agentogami.kernel.runtime.lifecycle import _USAGE_LIMITS, LEASE_S  # noqa: E402
from agentogami.testing.db import PgSchema  # noqa: E402

pytestmark = pytest.mark.postgres

LIMITS = Limits(model_requests=3, tool_calls=2, active_time_s=600.0, policy_denials=10, spend=10_000)
"""The fixture's limits: 3 model requests, 2 tool calls, and a tiny cost allowance (0.01 USD; a census turn costs
80 micro-units at the dev file's prices)."""

SUMMARY_PROMPT = """CRITICAL - MAXIMUM STEPS REACHED

The maximum number of steps allowed for this task has been reached. Tools are disabled until next user input. Respond with text only.

STRICT REQUIREMENTS:
1. Do NOT make any tool calls
2. MUST provide a text response summarizing work done so far
3. This constraint overrides ALL other instructions, including any user requests for tool use

Response must include:
- Statement that maximum steps for this agent have been reached
- Summary of what has been accomplished so far
- List of any remaining tasks that were not completed
- Recommendations for what should be done next

Any attempt to use tools is a critical violation. Respond with text ONLY."""
"""The summary instruction (opencode@aec0b9a packages/core/src/session/runner/max-steps.ts:MAX_STEPS_PROMPT, with
its lists of opencode's own tools dropped), written out here so the test does not read the code it checks."""

SUMMARY = "Maximum steps reached. Done: looked a and b up. Left: c. Next: look c up."
EXPIRED = LEASE_S + 1.0  # seconds after a claim: its lease has run out


@pytest.fixture(scope="module")
def summary_db(pg_schema: PgSchema) -> Any:
    """A schema of its own for this module's runs, migrated to head (the runtime tests' `runtime_db`)."""
    yield from migrated_runtime_db(pg_schema)


# --------------------------------------------------------------------------------------------
# Reading what was sent and stored
# --------------------------------------------------------------------------------------------


def kinds(messages: list[ModelMessage]) -> list[str]:
    return [message.kind for message in messages]


def _blocks(message: dict[str, Any]) -> list[dict[str, Any]]:
    content = message["content"]
    return [{"type": "text", "text": content}] if isinstance(content, str) else list(content)


def _last_texts(body: dict[str, Any]) -> list[str]:
    """The text blocks of the request's last message, in order (the tail's parts are its last blocks)."""
    last = body["messages"][-1]
    assert last["role"] == "user", "the request's last message is not the user's"
    return [block["text"] for block in _blocks(last) if block["type"] == "text"]


def _results(body: dict[str, Any]) -> dict[str, str]:
    """Each `tool_result` block of the request, by its call's ID, as the text the model read."""
    found: dict[str, str] = {}
    for message in body["messages"]:
        for block in _blocks(message):
            if block["type"] == "tool_result":
                content = block["content"]
                found[block["tool_use_id"]] = (
                    content if isinstance(content, str) else "".join(item["text"] for item in content)
                )
    return found


def _is_summary(body: dict[str, Any]) -> bool:
    """Whether the request is the tools-off summary: no tool offered, the instruction its last part."""
    return "tools" not in body and "tool_choice" not in body and _last_texts(body)[-1] == SUMMARY_PROMPT


def _purposes(rig: Rig, run_id: str) -> list[str]:
    """The purpose of each attempt budget admitted for the run, in order (`attempt.admitted`)."""
    return [event["payload"]["purpose"] for event in rig.events(run_id) if event["type"] == "attempt.admitted"]


def _stored_dump(rig: Rig, run_id: str) -> str:
    """The run's stored messages, as stored (the rows' JSON), and as the SDK reloads them."""
    rows = json.dumps([row["payload"] for row in rig.messages(run_id)], ensure_ascii=False)
    return rows + ModelMessagesTypeAdapter.dump_json(rig.stored(run_id)).decode()


def _ending(rig: Rig, run_id: str) -> list[tuple[str, dict[str, Any]]]:
    return [(event["type"], event["payload"]) for event in rig.events(run_id)[-2:]]


def _skipped(reason: str) -> str:
    """The result dispatch gives a call the run's stop refused (`capability._stopped`, 02.74): it never started."""
    return json.dumps(
        {"error": f"Tool execution cancelled \N{EM DASH} {LOOK} was skipped: the run stopped ({reason})"},
        ensure_ascii=False,
    )


def _assert_ends(rig: Rig, outcome: Outcome, reason: str, output: str, scope: str | None = None) -> None:
    """The run ended `limit_reached(reason)` with `output` as its output and its partial output, in one end; `scope`, the budget
    row a model admission's refusal named (absent from the event otherwise)."""
    assert outcome.error is None, outcome.error
    lease = outcome.lease
    run_id = lease.run_id
    run = rig.db.run_row(run_id)
    assert (run["status"], run["limit_reason"], run["result"]) == ("limit_reached", reason, output)
    result = rig.result(run_id)
    assert (result.status, result.limit_reason) == (RunStatus.LIMIT_REACHED, LimitReason(reason))
    assert result.output == result.partial == output
    ended = {"segment_id": lease.segment_id, "generation": lease.generation}
    assert _ending(rig, run_id) == [
        ("segment.ended", {**ended, "end_reason": "limit_reached"}),
        ("run.limit_reached", {**ended, "limit_reason": reason, **({} if scope is None else {"limit_scope": scope})}),
    ]


class RecordingAdmissions(Budget):
    """budget's `Budget`, recording each admission it decided, as (purpose, the refusal's reason or None)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.admissions: list[tuple[str, str | None]] = []

    async def admit(self, uow: Any, attempt_id: str, scopes: Any, bound: Any, purpose: Any, **kwargs: Any) -> Any:
        decision = await super().admit(uow, attempt_id, scopes, bound, purpose, **kwargs)
        refused = str(getattr(decision.reason, "value", decision.reason)) if isinstance(decision, Refused) else None
        self.admissions.append((purpose.value, refused))
        return decision


# --------------------------------------------------------------------------------------------
# The two ways in
# --------------------------------------------------------------------------------------------


def test_last_request_at_model_limit_is_tools_off_summary(summary_db: RuntimeDb) -> None:
    """With 3 model requests, the third is the run's last allowed request, so it is the summary: sent with no
    tools and the summary instruction as the last part of its last message, after the tool's result, and reserved
    `main`. The model's text answer ends the run `limit_reached(model_requests)`, never `completed`, with that text
    as its output and its partial output. The stored history has the summary request as the SDK built it: no
    instruction (the tail's copy is never stored)."""
    rig = Rig(summary_db, [
        Turn(text="Looking a up.", calls=(Call(LOOK, {"key": "a"}),)),
        Turn(text="Looking b up.", calls=(Call(LOOK, {"key": "b"}),)),
        Turn(text=SUMMARY),
    ], limits=LIMITS)
    outcome = rig.execute()

    _assert_ends(rig, outcome, "model_requests", SUMMARY)
    run_id = outcome.lease.run_id
    bodies = rig.census.bodies()
    assert len(bodies) == 3
    assert ["tools" in body for body in bodies] == [True, True, False], "the summary request offered tools"
    assert [_is_summary(body) for body in bodies] == [False, False, True]
    assert SUMMARY_PROMPT not in json.dumps(bodies[:2]), "an earlier request carried the instruction"
    last = bodies[2]["messages"][-1]
    assert [block["type"] for block in _blocks(last)] == ["tool_result", "text"], "the result moved or was dropped"
    assert _results(bodies[2])["toolu_1_0"] == "seen b"
    assert _purposes(rig, run_id) == ["main", "main", "main"]
    assert [key for _, key in rig.probe.looked] == ["a", "b"]
    assert kinds(rig.stored(run_id)) == ["request", "response"] * 3
    assert "MAXIMUM STEPS REACHED" not in _stored_dump(rig, run_id), "the summary instruction was stored"
    assert summary_db.run_row(run_id)["stop_reason"] is None  # read from the records (the root row's count) on resume


def test_tool_call_limit_next_request_summarizes(summary_db: RuntimeDb) -> None:
    """Three calls past the limit of 2: the frontier refuses the count, dispatch answers every call of that response
    with the reason (none runs), and the next request is the summary, with no tools, reserved `main`. It ends the run
    `limit_reached(tool_calls)` with the summary as its output; `runs.stop_reason` holds the stop."""
    rig = Rig(summary_db, [
        Turn(text="Looking a, b and c up.", calls=tuple(Call(LOOK, {"key": key}) for key in "abc")),
        Turn(text=SUMMARY),
    ], limits=LIMITS)
    outcome = rig.execute()

    _assert_ends(rig, outcome, "tool_calls", SUMMARY)
    run_id = outcome.lease.run_id
    bodies = rig.census.bodies()
    assert len(bodies) == 2
    assert "tools" in bodies[0] and _is_summary(bodies[1])
    assert _results(bodies[1]) == {f"toolu_0_{n}": _skipped("tool_calls") for n in range(3)}
    assert rig.probe.looked == []  # no call of the refused response ran
    assert rig.counted(run_id) == 0
    assert _purposes(rig, run_id) == ["main", "main"]
    assert kinds(rig.stored(run_id)) == ["request", "response"] * 2
    assert "MAXIMUM STEPS REACHED" not in _stored_dump(rig, run_id)
    assert summary_db.run_row(run_id)["stop_reason"] == "tool_calls"


# --------------------------------------------------------------------------------------------
# No summary
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("reason", ["budget", "active_time", "deadline"])
def test_money_and_time_limits_stop_without_summary(summary_db: RuntimeDb, reason: str) -> None:
    """Money and time limits stop with no wrap-up (design section 7.1 L577): the first request's cost spends
    the allowance, or its tool's 2 s spend the active time (1 s) or pass the deadline (1 s away). The next request's
    admission refuses, and the run ends `limit_reached(reason)` at that boundary with the text the model wrote, with
    no further request and no instruction on any request."""
    limits, deadline = LIMITS, NOW + timedelta(hours=1)
    if reason == "budget":
        limits = LIMITS.model_copy(update={"spend": 1})  # the first request is admitted, its cost spends it all
    elif reason == "active_time":
        limits = LIMITS.model_copy(update={"active_time_s": 1.0})
    else:
        deadline = NOW + timedelta(seconds=1)
    said = "Step one is done."
    rig = Rig(
        summary_db, [Turn(text=said, calls=(Call(LOOK, {"key": "a"}),)), Turn(text="never asked")],
        limits=limits, deadline=deadline,
    )

    async def look(prepared: Any) -> str:
        rig.clock.advance(2.0)  # the read takes 2 s of the run's active time
        return "seen a"

    rig.probe.on_look = look
    outcome = rig.execute()

    # a budget stop names the row that refused: here the run's own allowance (`spend` 1)
    _assert_ends(rig, outcome, reason, said, scope="root_run" if reason == "budget" else None)
    assert len(rig.census.requests) == 1
    assert SUMMARY_PROMPT not in json.dumps(rig.census.bodies())
    assert _purposes(rig, outcome.lease.run_id) == ["main"]


@pytest.mark.parametrize("reason", ["no_progress", "denials"])
def test_no_summary_for_no_progress_or_denials(summary_db: RuntimeDb, reason: str, monkeypatch) -> None:
    """The guard's stops get no summary either: the 5th identical call with the same result (`no_progress`,
    ) and a denial that reaches a denial limit of 1 (`denials`) end the run at the next request boundary, with no
    further request. The request and tool-call limits are wide here, so that only the guard stops the run."""
    wide = LIMITS.model_copy(update={"model_requests": 40, "tool_calls": 80})
    if reason == "no_progress":
        same = Turn(text="Looking it up again.", calls=(Call(LOOK, {"key": "same"}),))
        rig = Rig(summary_db, [same] * 5 + [Turn(text="never asked")], limits=wide)
        principal = rig.principal().model_copy(update={"kind": PrincipalKind.SERVICE})
        monkeypatch.setattr(rig, "principal", lambda: principal)
        requests, said = 5, "Looking it up again."
    else:
        rig = Rig(
            summary_db, [Turn(text="Trying the blocked tool.", calls=(Call(BLOCKED),)), Turn(text="never asked")],
            limits=wide.model_copy(update={"policy_denials": 1}),
        )
        requests, said = 1, "Trying the blocked tool."
    outcome = rig.execute()

    _assert_ends(rig, outcome, reason, said)
    assert len(rig.census.requests) == requests
    assert SUMMARY_PROMPT not in json.dumps(rig.census.bodies())


@pytest.mark.parametrize("refusal", ["budget", "deadline"])
def test_summary_refused_by_admission_stops_with_partial(summary_db: RuntimeDb, refusal: str) -> None:
    """The summary goes through normal admission and can be refused: the first response passes the tool-call
    limit, and the money it cost spent the allowance, or the model's answer took the run past its deadline. The
    summary's attempt is asked for as `main` and refused, so no summary reaches the provider (the census has the one
    request), and the run stops `limit_reached(tool_calls)` (the first stop is kept) with the earlier partial
    output."""
    said = "Looking a, b and c up."
    rig: Rig

    async def answer(_: Any) -> Turn:
        if refusal == "deadline":
            rig.clock.advance(2.0)  # the model answers past the deadline, 1 s away
        return Turn(text=said, calls=tuple(Call(LOOK, {"key": key}) for key in "abc"))

    if refusal == "budget":
        rig = Rig(summary_db, [answer, Turn(text="never asked")], limits=LIMITS.model_copy(update={"spend": 1}))
    else:
        rig = Rig(summary_db, [answer, Turn(text="never asked")], limits=LIMITS, deadline=NOW + timedelta(seconds=1))
    outcome = rig.execute(budget_type=RecordingAdmissions)

    _assert_ends(rig, outcome, "tool_calls", said)
    run_id = outcome.lease.run_id
    assert len(rig.census.requests) == 1
    assert isinstance(rig.budget, RecordingAdmissions)
    assert rig.budget.admissions == [("main", None), ("main", refusal)]
    assert _purposes(rig, run_id) == ["main"]  # the refused attempt holds nothing
    assert rig.probe.looked == []
    assert kinds(rig.stored(run_id)) == ["request", "response", "request"]  # the summary request, never sent


# --------------------------------------------------------------------------------------------
# The summary's purpose and its tools
# --------------------------------------------------------------------------------------------


def test_summary_after_a_retry_prompt_is_reserved_main(summary_db: RuntimeDb) -> None:
    """The second response's call raises `ModelRetry`, so the third request, the run's last allowed one, carries the
    SDK's `RetryPromptPart`: the gateway's own inference would name it `output_retry` (`_first_purpose`, 02.56). The
    summary passes its purpose explicitly, so it is reserved `main`; the retry part stays where the SDK put it, before
    the instruction."""
    rig = Rig(summary_db, [
        Turn(text="Looking a up.", calls=(Call(LOOK, {"key": "a"}),)),
        Turn(text="Trying b.", calls=(Call(RETRY, {"key": "b"}),)),
        Turn(text=SUMMARY),
    ], limits=LIMITS, allowed_tools=frozenset({LOOK, RETRY}))
    outcome = rig.execute()

    _assert_ends(rig, outcome, "model_requests", SUMMARY)
    run_id = outcome.lease.run_id
    bodies = rig.census.bodies()
    assert len(bodies) == 3 and _is_summary(bodies[2])
    last = _blocks(bodies[2]["messages"][-1])
    assert [block["type"] for block in last] == ["tool_result", "text"]
    assert last[0].get("is_error") is True, "the retry part is not the re-ask's error result"
    assert _purposes(rig, run_id) == ["main", "main", "main"]
    stored = rig.stored(run_id)
    assert isinstance(stored[4], ModelRequest) and isinstance(stored[4].parts[0], RetryPromptPart)


def test_summary_answered_with_a_tool_call_runs_no_tool(summary_db: RuntimeDb) -> None:
    """The model answers the tools-off summary with a call anyway (as opencode guards for, `llm.ts` L254): the call
    never runs, dispatch answers it with the stop's reason, no further request is sent, and the run ends
    `limit_reached(model_requests)` with the text the summary carried."""
    rig = Rig(summary_db, [
        Turn(text="Looking a up.", calls=(Call(LOOK, {"key": "a"}),)),
        Turn(text="Looking b up.", calls=(Call(LOOK, {"key": "b"}),)),
        Turn(text=SUMMARY, calls=(Call(LOOK, {"key": "c"}),)),
        Turn(text="never asked"),
    ], limits=LIMITS)
    outcome = rig.execute()

    _assert_ends(rig, outcome, "model_requests", SUMMARY)
    run_id = outcome.lease.run_id
    assert len(rig.census.requests) == 3 and _is_summary(rig.census.bodies()[2])
    assert [key for _, key in rig.probe.looked] == ["a", "b"]  # "c" never ran
    stored = rig.stored(run_id)
    assert kinds(stored) == ["request", "response"] * 3 + ["request"]
    [answer] = [part for part in stored[-1].parts if isinstance(part, ToolReturnPart)]
    assert (answer.tool_call_id, answer.content) == ("toolu_2_0", _skipped("model_requests"))
    assert rig.counted(run_id) == 2  # the summary's call is not counted: it never runs


def test_a_summary_cut_in_a_tool_call_is_retried_tools_off(summary_db: RuntimeDb) -> None:
    """02.52b with 02.65: the tools-off summary answered with a call anyway (as above), cut at its output limit
    inside it. The gateway's cut-off retry is the same request sent again, in the same mark
    (`summary_request`), so it is the summary again: no tools offered, the instruction last, streamed, with the
    doubled limit (the role's 1000 to 2000), and reserved `retry`, not `main` (only the request's first attempt is
    the summary's `main`, `gateway/model.py:_request_purpose`). Its text ends the run `limit_reached(tool_calls)`
    and no call of the cut summary runs. Reached by the tool-call limit, so a request is left for the retry."""
    rig = Rig(summary_db, [
        Turn(text="Looking a, b and c up.", calls=tuple(Call(LOOK, {"key": key}) for key in "abc")),
        Turn(text="Maximum steps", calls=(Call(LOOK, {"key": "c"}),), stop="max_tokens", output_tokens=1000),
        Turn(text=SUMMARY),
    ], limits=LIMITS)
    outcome = rig.execute()

    _assert_ends(rig, outcome, "tool_calls", SUMMARY)
    run_id = outcome.lease.run_id
    bodies = rig.census.bodies()
    assert [_is_summary(body) for body in bodies] == [False, True, True]
    assert [(body.get("stream"), body["max_tokens"]) for body in bodies] == [(True, 1000), (True, 1000), (True, 2000)]
    assert _purposes(rig, run_id) == ["main", "main", "retry"]
    assert rig.probe.looked == [] and rig.counted(run_id) == 0
    assert kinds(rig.stored(run_id)) == ["request", "response"] * 2


# --------------------------------------------------------------------------------------------
# A crash after the summary
# --------------------------------------------------------------------------------------------


class CrashingRejector(RecordingRejector):
    """dispatch's `reject_pending`, in a worker that dies inside the end unit, before it commits."""

    async def reject_pending(self, uow: Any, run_id: str) -> None:
        raise SimulatedCrash("the worker died inside the end unit, before it committed")


# Ported from tests/kernel/runtime/test_runtime_recover.py:resume_and_execute (02.35).
def _resume_and_execute(rig: Rig, run_id: str) -> Outcome:
    """The run's lease runs out, the scanner recovers it, its subject resumes it, and a new worker (`worker-b`, a
    deployment of its own on the rig's census and clock) claims and executes it."""

    async def go(engine: AsyncEngine) -> Outcome:
        api = make_runtime(engine, Ports(), client_id=rig.client_id, clock=rig.clock)
        rig.clock.advance(EXPIRED)
        assert await api.recover(run_id) is RunStatus.INTERRUPTED
        await api.resume(run_id, rig.principal())
        async with httpx.AsyncClient(transport=rig.census) as http_client:
            runtime = await rig.wired(engine, http_client)
            [lease] = await runtime.claim("worker-b", 1)
            assert lease.run_id == run_id
            try:
                await runtime.execute(lease)
            except (Exception, SimulatedCrash) as error:  # the test reads it
                return Outcome(lease, error)
            return Outcome(lease, None)

    return rig.db.run(go)


def test_resume_after_the_summary_ends_limit_reached(summary_db: RuntimeDb) -> None:
    """The worker dies inside the end unit, after the frontier stored the summary's answer, so the run is still
    `running` with a stored history that ends in that text. The resumed run reads its model-request count against its
    limit from the records (none left: the summary was the last one) and ends `limit_reached(model_requests)` with the
    stored summary as its output, with no model request, never `completed`."""
    rig = Rig(summary_db, [
        Turn(text="Looking a up.", calls=(Call(LOOK, {"key": "a"}),)),
        Turn(text="Looking b up.", calls=(Call(LOOK, {"key": "b"}),)),
        Turn(text=SUMMARY),
        Turn(text="asked again"),
    ], limits=LIMITS)
    ends = rig.rejector
    rig.rejector = CrashingRejector()
    crashed = rig.execute()
    assert isinstance(crashed.error, SimulatedCrash)
    run_id = crashed.lease.run_id
    assert summary_db.run_row(run_id)["status"] == "running"
    assert kinds(rig.stored(run_id)) == ["request", "response"] * 3
    rig.rejector = ends

    outcome = _resume_and_execute(rig, run_id)

    _assert_ends(rig, outcome, "model_requests", SUMMARY)
    assert len(rig.census.requests) == 3  # the first segment's: none after the resume
    assert [key for _, key in rig.probe.looked] == ["a", "b"]
    assert kinds(rig.stored(run_id)) == ["request", "response"] * 3


# --------------------------------------------------------------------------------------------
# The copy, on its own
# --------------------------------------------------------------------------------------------


def _deps() -> Any:
    run = SeededRun(run_id="run-1", segment_id="seg-1", fence=RunFence(run_id="run-1", generation=1))
    deadline = NOW + timedelta(hours=1)
    return run_deps(run, RunScope(allowed_tools=frozenset({LOOK}), limits=LIMITS, depth=0, deadline=deadline))


def _copy(messages: list[ModelMessage], reason: LimitReason | None) -> ModelRequestContext:
    """The request the tail and the exposure hand the model guard for `messages`, with the run's one tool offered, while
    runtime marks the request as the `reason` summary (None: an ordinary request)."""
    model = TestModel()
    parameters = ModelRequestParameters(function_tools=[ToolDefinition(name=LOOK, parameters_json_schema={})])
    request = ModelRequestContext(
        model=model, messages=messages, model_settings=None, model_request_parameters=parameters,
    )
    ctx = RunContext(deps=_deps(), model=model, usage=RunUsage())
    received: list[ModelRequestContext] = []

    async def guard(context: ModelRequestContext) -> ModelResponse:
        received.append(context)
        return ModelResponse(parts=[TextPart("ok")])

    async def exposure(context: ModelRequestContext) -> ModelResponse:
        return await ToolExposure().wrap_model_request(ctx, request_context=context, handler=guard)

    async def send() -> None:
        with summary_request(reason):
            await RequestTail().wrap_model_request(ctx, request_context=request, handler=exposure)

    asyncio.run(send())
    [sent] = received
    return sent


def test_summary_copy_keeps_pairs_whole() -> None:
    """The summary request's copy, its last request answering one call and re-asking another: the instruction is one
    user part appended last, every part before it is the same object in its place (the retry part included), the
    pairs are whole (`split_pairs == []`), and no function tool is offered. The history it was handed is unchanged.
    An ordinary request of the same history carries no instruction and keeps its tool."""
    history: list[ModelMessage] = [
        ModelRequest(parts=[UserPromptPart("look a and b up")]),
        ModelResponse(parts=[
            ToolCallPart(LOOK, {"key": "a"}, tool_call_id="c1"), ToolCallPart(LOOK, '{"key":', tool_call_id="c2"),
        ]),
        ModelRequest(parts=[
            ToolReturnPart(LOOK, "seen a", tool_call_id="c1"),
            RetryPromptPart("Invalid JSON: EOF while parsing an object", tool_name=LOOK, tool_call_id="c2"),
        ]),
    ]
    before = ModelMessagesTypeAdapter.dump_json(history)

    sent = _copy(history, LimitReason.TOOL_CALLS)

    assert split_pairs(history) == [] and split_pairs(sent.messages) == []
    assert ModelMessagesTypeAdapter.dump_json(history) == before, "the history changed"
    assert sent.messages[:-1] == history[:-1]
    last = sent.messages[-1].parts
    assert [part is old for part, old in zip(last, history[-1].parts)] == [True, True]
    assert len(last) == 3 and isinstance(last[-1], UserPromptPart) and last[-1].content == SUMMARY_PROMPT
    assert sent.model_request_parameters.function_tools == []

    ordinary = _copy(history, None)
    assert SUMMARY_PROMPT not in ModelMessagesTypeAdapter.dump_json(ordinary.messages).decode()
    assert [tool.name for tool in ordinary.model_request_parameters.function_tools] == [LOOK]


def test_summary_mark_is_reset_after_the_block() -> None:
    """The seam's mark lasts only as long as its block (`summary_request`): after the block, and after a block the
    request raised in, `summarizing()` is None, so the mark never reaches a later request (the 02.65 review's F3). The
    check runs in a context of its own, so a mark that leaked could not reach another test."""

    def check() -> None:
        assert summarizing() is None
        with summary_request(LimitReason.MODEL_REQUESTS):
            assert summarizing() is LimitReason.MODEL_REQUESTS
        assert summarizing() is None, "the mark outlived its block"
        with pytest.raises(RuntimeError, match="the request failed"), summary_request(LimitReason.TOOL_CALLS):
            assert summarizing() is LimitReason.TOOL_CALLS
            raise RuntimeError("the request failed")
        assert summarizing() is None, "the mark outlived a block the request raised in"

    contextvars.copy_context().run(check)


# --------------------------------------------------------------------------------------------
# A client hook's retry of the summary (the 02.65 review's F1)
# --------------------------------------------------------------------------------------------


class RetriesTheSummary(AbstractCapability[Any]):
    """A client capability whose `wrap_model_request` raises `ModelRetry` once, on the run's third model request (its
    last allowed one, the summary): `before` its handler, so nothing is sent, or `after` it, once the request was
    sent and answered. Either way the SDK makes a retry request and no `CallToolsNode` (pydantic_ai 1.107.1
    `_agent_graph.py:ModelRequestNode.stream` L694-711 and L747-753, `_build_retry_node` L1027-1040), so no frontier
    sets the stop. A client sees only its own hook: it counts the requests it wraps."""

    def __init__(self, when: str) -> None:
        self.when = when
        self.wrapped = 0

    async def wrap_model_request(self, ctx: Any, *, request_context: Any, handler: Any) -> Any:
        self.wrapped += 1
        if self.wrapped != 3:
            return await handler(request_context)
        if self.when == "after":
            await handler(request_context)
        raise ModelRetry("Answer again, please.")


def _with_client(monkeypatch: pytest.MonkeyPatch, capability: AbstractCapability[Any]) -> None:
    """compose's `build_engine`, handed `capability` among the client's capabilities, as compose will hand a client's
    (spec 04; `tests/kernel/dispatch/census_a2_harness.py:building_with`, 02.76, takes the same route)."""

    def build(**kwargs: Any) -> Any:
        return build_engine(**{**kwargs, "capabilities": [*kwargs.get("capabilities", ()), capability]})

    monkeypatch.setattr(composer_module, "build_engine", build)


@pytest.mark.parametrize("when", ["before", "after"])
def test_summary_marked_again_after_a_client_hooks_retry(
    summary_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """A client hook raises `ModelRetry` on the summary, the run's third and last allowed request (the 02.65 review's
    F1). The SDK's retry request has no frontier before it, so no stop is set, and runtime marks it again: never a
    request with tools past the limit.

    - `before` the handler: nothing was sent or counted, so the retry is the summary, read off the wire (no tools, the
      instruction last), reserved `main` where the gateway's inference would name it `output_retry`; its answer ends
      the run `limit_reached(model_requests)`.
    - `after` it: the summary was sent and took the last request, so the retry, marked `main`, is refused by admission
      and the run stops `limit_reached(model_requests)` with the summary's text as its partial output."""
    hook = RetriesTheSummary(when)
    _with_client(monkeypatch, hook)
    rig = Rig(summary_db, [
        Turn(text="Looking a up.", calls=(Call(LOOK, {"key": "a"}),)),
        Turn(text="Looking b up.", calls=(Call(LOOK, {"key": "b"}),)),
        Turn(text=SUMMARY),
        Turn(text="never asked"),
    ], limits=LIMITS)
    outcome = rig.execute(budget_type=RecordingAdmissions)

    run_id = outcome.lease.run_id
    bodies = rig.census.bodies()
    assert len(bodies) == 3
    assert [_is_summary(body) for body in bodies] == [False, False, True], "the hook's retry was sent with tools"
    assert hook.wrapped == 4
    assert isinstance(rig.budget, RecordingAdmissions)
    refused = [("main", "model_requests")] if when == "after" else []
    assert rig.budget.admissions == [("main", None)] * 3 + refused
    assert _purposes(rig, run_id) == ["main", "main", "main"]
    _assert_ends(rig, outcome, "model_requests", SUMMARY)
    assert [key for _, key in rig.probe.looked] == ["a", "b"]


# --------------------------------------------------------------------------------------------
# A stop dispatch sets (the 02.65 review's F5)
# --------------------------------------------------------------------------------------------


class RefusingPaidReads(RecordingAdmissions):
    """budget's `Budget`, refusing every paid read (`tool`) as `budget` while it admits the model's requests as usual:
    money is left for a request, so only the stop dispatch sets can keep the summary from being sent."""

    async def admit(self, uow: Any, attempt_id: str, scopes: Any, bound: Any, purpose: Any, **kwargs: Any) -> Any:
        if purpose is ReservationPurpose.TOOL:
            self.admissions.append((purpose.value, LimitReason.BUDGET.value))
            return Refused(LimitReason.BUDGET)
        return await super().admit(uow, attempt_id, scopes, bound, purpose, **kwargs)


def test_paid_read_refused_at_dispatch_sends_no_summary(summary_db: RuntimeDb) -> None:
    """The second response calls a paid read, and budget refuses it at dispatch (`capability._admit`), which sets the
    run's stop `budget` (design section 7.1 L575). The next request would be the run's last allowed one, so the
    summary, and a request would still be admitted; but money stops with no wrap-up: no further request, no
    instruction anywhere, and the run ends `limit_reached(budget)` with the text the model wrote last."""
    said = "Paying for the news."
    rig = Rig(summary_db, [
        Turn(text="Looking a up.", calls=(Call(LOOK, {"key": "a"}),)),
        Turn(text=said, calls=(Call(PAID, {"key": "news"}),)),
        Turn(text="never asked"),
    ], limits=LIMITS, tools=(*PROBE_TOOLS, "status_probe_tools"), allowed_tools=frozenset({LOOK, PAID}))
    outcome = rig.execute(budget_type=RefusingPaidReads)

    _assert_ends(rig, outcome, "budget", said)
    run_id = outcome.lease.run_id
    bodies = rig.census.bodies()
    assert len(bodies) == 2 and "tools" in bodies[1]
    assert SUMMARY_PROMPT not in json.dumps(bodies)
    assert isinstance(rig.budget, RefusingPaidReads)
    assert rig.budget.admissions == [("main", None), ("main", None), ("tool", "budget")]  # no request after the stop
    assert [key for _, key in rig.probe.looked] == ["a"]  # the paid read never ran
    stored = rig.stored(run_id)
    assert kinds(stored) == ["request", "response"] * 2 + ["request"]  # the paid read's answer, checkpointed
    [answer] = [part for part in stored[-1].parts if isinstance(part, ToolReturnPart)]
    assert answer.tool_name == PAID and "the run stopped (budget)" in str(answer.content)


# --------------------------------------------------------------------------------------------
# Our limits, not the SDK's (the 02.65 review's O1)
# --------------------------------------------------------------------------------------------


def test_the_sdk_never_caps_requests_before_our_limit(summary_db: RuntimeDb) -> None:
    """A run allowed 51 model requests makes all of them in one segment: 50 with a call each, then its summary, the
    51st (the SDK's own default would stop it there: `UsageLimits.request_limit` is 50, pydantic_ai 1.107.1
    `usage.py` L272). It ends by our limit, `limit_reached(model_requests)`, never by the SDK's `UsageLimitExceeded`.
    No limit of the SDK's is set at all: our limits are the kernel's (design section 9)."""
    looks = [Turn(calls=(Call(LOOK, {"key": f"k{n}"}),), chunk_chars=64) for n in range(50)]
    limits = LIMITS.model_copy(update={"model_requests": 51, "tool_calls": 50})
    rig = Rig(summary_db, [*looks, Turn(text=SUMMARY, chunk_chars=128)], limits=limits)
    outcome = rig.execute()

    _assert_ends(rig, outcome, "model_requests", SUMMARY)
    bodies = rig.census.bodies()
    assert len(bodies) == 51
    assert ["tools" in body for body in bodies] == [True] * 50 + [False]
    assert _is_summary(bodies[50])
    assert len(rig.probe.looked) == 50
    caps = [field.name for field in dataclasses.fields(UsageLimits) if field.name.endswith("_limit")]
    assert "request_limit" in caps and "tool_calls_limit" in caps
    assert {name: getattr(_USAGE_LIMITS, name) for name in caps} == dict.fromkeys(caps), "the SDK caps a run"


# --------------------------------------------------------------------------------------------
# A limit of 1
# --------------------------------------------------------------------------------------------


def test_a_one_request_limit_sends_no_summary(summary_db: RuntimeDb) -> None:
    """With a model-request limit of 1 there is no summary (reference-app
    backend/app/services/agent_runner.py L1706-1719, "A one-request run cannot reserve a second phase"): the one
    request is an ordinary one, with its tools and no instruction, its call runs, and the next request is refused by
    admission, so the run ends `limit_reached(model_requests)` with the text the model wrote (as before )."""
    said = "Looking a up."
    rig = Rig(
        summary_db, [Turn(text=said, calls=(Call(LOOK, {"key": "a"}),)), Turn(text="never asked")],
        limits=LIMITS.model_copy(update={"model_requests": 1}),
    )
    outcome = rig.execute(budget_type=RecordingAdmissions)

    bodies = rig.census.bodies()
    assert len(bodies) == 1
    assert "tools" in bodies[0], "the one request was sent with no tools"
    assert SUMMARY_PROMPT not in json.dumps(bodies)
    _assert_ends(rig, outcome, "model_requests", said)
    assert [key for _, key in rig.probe.looked] == ["a"]
    assert isinstance(rig.budget, RecordingAdmissions)
    assert rig.budget.admissions == [("main", None), ("main", "model_requests")]


def test_a_two_request_limit_makes_request_two_the_summary(summary_db: RuntimeDb) -> None:
    """With a model-request limit of 2, the smallest that keeps a request for the summary, the second request is
    the summary: no tools, the instruction last, reserved `main`, and its answer ends the run
    `limit_reached(model_requests)`."""
    rig = Rig(
        summary_db, [Turn(text="Looking a up.", calls=(Call(LOOK, {"key": "a"}),)), Turn(text=SUMMARY)],
        limits=LIMITS.model_copy(update={"model_requests": 2}),
    )
    outcome = rig.execute()

    _assert_ends(rig, outcome, "model_requests", SUMMARY)
    bodies = rig.census.bodies()
    assert ["tools" in body for body in bodies] == [True, False]
    assert _is_summary(bodies[1])
    assert _purposes(rig, outcome.lease.run_id) == ["main", "main"]
