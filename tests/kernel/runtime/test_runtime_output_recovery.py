"""02.33b, a run's output never comes from an earlier run (runtime-hosts.md section 5 row 02.33; design section 7.1
"Ending a segment" L565-567 and section 8.6 L885-897; the 02.98 review's Info-6).

When the model answers with an empty (or thinking-only) response, pydantic_ai 1.107.1 recovers text from the history
before it asks again (`_agent_graph.py:CallToolsNode._run_stream` L1153-1164, `_recover_text_from_message_history`
L1300-1320), and its scan reads the WHOLE history: the session's earlier completed runs too (`lifecycle.py:_history`).
The kernel keeps that recovery inside the SDK run (`context/recovery.py`): text this SDK run wrote is still recovered
(the SDK's case, text sent beside tool calls), text of any other run is refused with a `ModelRetry`, and the SDK falls
through to its own re-ask of the empty response (L1166-1172), within the run's output retries.

Every test runs two runs in one session on the real `Composer` and the census transport (`execute_harness`): run 1
completes with "first done"; run 2 is the run under test.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
import runtime_probe_tools  # noqa: F401 - compose imports `tools.modules` by path; it must be in sys.modules
from execute_harness import LOOK, Call, CountingBudget, Outcome, Rig, SimulatedCrash, Turn
from pydantic_ai.exceptions import UnexpectedModelBehavior
from runtime_harness import Ports, RuntimeDb, make_runtime
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import AgentAssembler, AssembledAgent, GovernanceBypass, RunStatus, SpecRef
from agentogami.kernel.compose.engine import OUTPUT_RETRIES
from agentogami.kernel.context.recovery import RecoveryInRun
from agentogami.kernel.runtime.lifecycle import LEASE_S

pytestmark = pytest.mark.postgres

FIRST = "first done"
EMPTY = Turn()  # no thinking, no text, no call: the SDK's `ModelResponse(parts=[])`
THINKING_ONLY = Turn(thinking="Let me think about it.")  # a thinking block and nothing else: the SDK's other case
RECOVERY_REFUSAL = "capabilities: the recovery check is missing (design section 7.1 L565-567)"  # compose/engine.py


def requests_of(rig: Rig, before: int) -> int:
    """How many model requests the census received after the first `before`."""
    return len(rig.census.requests) - before


def resume_and_execute(rig: Rig, run_id: str) -> Outcome:
    """The run's lease runs out, the scanner recovers it, its subject resumes it, and a new worker claims and executes
    it (`test_runtime_recover.py:resume_and_execute`, 02.35)."""

    async def go(engine: AsyncEngine) -> Outcome:
        api = make_runtime(engine, Ports(), client_id=rig.client_id, clock=rig.clock)
        rig.clock.advance(LEASE_S + 1.0)
        assert await api.recover(run_id) is RunStatus.INTERRUPTED
        await api.resume(run_id, rig.principal())
        async with httpx.AsyncClient(transport=rig.census) as http_client:
            runtime = await rig.wired(engine, http_client)
            [lease] = await runtime.claim("worker-b", 1)
            assert lease.run_id == run_id
            try:
                await runtime.execute(lease)
            except Exception as error:  # the test reads it
                return Outcome(lease, error)
            return Outcome(lease, None)

    return rig.db.run(go)


def ended(runtime_db: RuntimeDb, run_id: str) -> tuple[Any, Any]:
    """The run's status and stored result."""
    run = runtime_db.run_row(run_id)
    return run["status"], run["result"]


@pytest.mark.parametrize("response", [EMPTY, THINKING_ONLY], ids=["empty", "thinking-only"])
def test_empty_response_never_returns_an_earlier_runs_answer(runtime_db: RuntimeDb, response: Turn) -> None:
    """Run 2 calls a tool with no text, gets its result, then answers with an empty response, or with a thinking-only
    one (the SDK recovers text in both cases, `_agent_graph.py` L1102-1105). The SDK's recovery finds only run 1's
    final answer, which the kernel refuses: the SDK asks again (one more request than the scripted turns before the
    empty response; for the thinking-only one, with its retry prompt), and run 2 completes with its own answer."""
    rig = Rig(runtime_db, [
        Turn(text=FIRST), Turn(calls=(Call(LOOK, {"key": "a"}),)), response, Turn(text="second done"),
    ])
    first = rig.execute("one")
    assert first.error is None and ended(runtime_db, first.lease.run_id) == ("completed", FIRST)
    before = len(rig.census.requests)

    second = rig.execute("two")

    assert second.error is None
    assert ended(runtime_db, second.lease.run_id) == ("completed", "second done")
    assert requests_of(rig, before) == 2 + 1  # the tool call, the empty response, then the re-ask


def test_empty_response_with_no_retry_left_never_completes_with_an_earlier_answer(runtime_db: RuntimeDb) -> None:
    """The same, and every re-ask is empty too: the output retries are spent (`max_output_retries`, compose's
    `OUTPUT_RETRIES`, 3), the SDK raises `UnexpectedModelBehavior`, and runtime's stopping rule ends the run `failed` with
    the error's class and the run's own partial output (none: it wrote no text), never run 1's answer."""
    rig = Rig(runtime_db, [Turn(text=FIRST), Turn(calls=(Call(LOOK, {"key": "a"}),)), *[EMPTY] * (OUTPUT_RETRIES + 1)])
    assert rig.execute("one").error is None
    before = len(rig.census.requests)

    second = rig.execute("two")

    assert isinstance(second.error, UnexpectedModelBehavior)
    run_id = second.lease.run_id
    assert ended(runtime_db, run_id) == ("failed", None)
    assert rig.events(run_id)[-1]["type"] == "run.failed"
    assert rig.events(run_id)[-1]["payload"]["error"] == "UnexpectedModelBehavior"
    assert requests_of(rig, before) == 5  # the tool call, the empty response, the three empty re-asks
    assert all(FIRST not in str(event["payload"]) for event in rig.events(run_id))


def test_one_empty_answer_after_each_of_two_tool_rounds_still_completes(runtime_db: RuntimeDb) -> None:
    """Owner bug 2026-11-04 (production run_e53317f7..., a quality case answered after successful `search_knowledge` calls,
    ended `run.failed {"error": "UnexpectedModelBehavior"}`). The SDK's output-retry budget is one count for the WHOLE run
    (pydantic_ai 1.107.1 `GraphAgentState.consume_output_retry`, never reset after progress), and compose had left it at
    the SDK's default of 1. A model that answers empty once after one tool round, recovers on the re-ask with another
    tool call, and answers empty once more after that one had spent it: the run failed although each empty answer was
    recovered. Hermes gives each streak of empty answers 3 retries (`empty_response_guard.DEFAULT_EMPTY_RETRY_BUDGET`);
    the run's budget is now `compose.engine.OUTPUT_RETRIES` (3), so this run completes with its own answer."""
    rig = Rig(runtime_db, [
        Turn(text=FIRST),
        Turn(calls=(Call(LOOK, {"key": "a"}),)), EMPTY,
        Turn(calls=(Call(LOOK, {"key": "b"}),)), EMPTY,
        Turn(text="second done"),
    ])
    assert rig.execute("one").error is None
    before = len(rig.census.requests)

    second = rig.execute("two")

    assert second.error is None, second.error
    assert ended(runtime_db, second.lease.run_id) == ("completed", "second done")
    assert requests_of(rig, before) == 5


def test_a_model_that_keeps_recommending_an_unoffered_work_capability_fails_after_the_bounded_re_asks(
    runtime_db: RuntimeDb,
) -> None:
    """The review's ratchet for `OUTPUT_RETRIES` (owner bug 2026-11-04): the budget also bounds the kernel's own output
    refusals. A model that answers with `recommend_work` for a capability this run does not offer is refused by the tool
    exposure every time (`context/tools.py` `ToolExposure.before_output_process`, a `ModelRetry`); the SDK asks again within
    the output tool's limit, which compose's budget sets (3), and then the run ends `failed` with the class only, never
    `completed`. Every request, the re-asks included, was admitted by the gateway first: one reservation per census request,
    the first `main` and each re-ask `output_retry` (design section 7.2 L591, section 7.6 L732)."""
    unoffered = Turn(calls=(Call("recommend_work", {"required_capability": "tasks"}),))
    rig = Rig(runtime_db, [*[unoffered] * (OUTPUT_RETRIES + 1), Turn(text="never asked")])

    outcome = rig.execute("one")

    assert isinstance(outcome.error, UnexpectedModelBehavior), outcome.error
    run_id = outcome.lease.run_id
    assert runtime_db.run_row(run_id)["status"] == "failed"
    assert rig.events(run_id)[-1]["type"] == "run.failed"
    assert rig.events(run_id)[-1]["payload"]["error"] == "UnexpectedModelBehavior"
    assert len(rig.census.requests) == OUTPUT_RETRIES + 1  # the first answer, then the three re-asks; never a fifth
    reservations = runtime_db.rows("reservations", "run_id = :r ORDER BY created_at", {"r": run_id})
    assert rig.census.check(row["attempt_id"] for row in reservations) == []
    by_id = {row["attempt_id"]: row for row in reservations}
    sent = [by_id[request.attempt_ids[0]]["purpose"] for request in rig.census.requests]
    assert sent == ["main", *["output_retry"] * OUTPUT_RETRIES]


@pytest.mark.parametrize(
    "beside_the_call", ["partial answer", FIRST], ids=["own-text", "text-equal-to-the-earlier-answer"]
)
def test_text_beside_a_tool_call_is_still_recovered(runtime_db: RuntimeDb, beside_the_call: str) -> None:
    """The SDK's own case stays: run 2's tool-call response carries text, which the SDK sets aside to run the tool;
    the empty response after the result recovers that text, written in this run, and run 2 completes with it, with no
    further request. The check matches by the SDK run's stamp, never by text: when run 2 wrote the very words of
    run 1's answer, they are still its own, and recovered."""
    rig = Rig(runtime_db, [
        Turn(text=FIRST), Turn(text=beside_the_call, calls=(Call(LOOK, {"key": "a"}),)), EMPTY,
    ])
    assert rig.execute("one").error is None
    before = len(rig.census.requests)

    second = rig.execute("two")

    assert second.error is None
    assert ended(runtime_db, second.lease.run_id) == ("completed", beside_the_call)
    assert requests_of(rig, before) == 2


class _RecoveryTampered:
    """The composer, with the assembled engine's recovery check dropped, or swapped for another instance, after
    assembly (the pairs test's `_AfterThePairs`, `test_pairs.py:test_validator_last_in_order_is_enforced`)."""

    def __init__(self, composer: AgentAssembler, how: str) -> None:
        self._composer = composer
        self._how = how

    async def assemble(self, spec_ref: SpecRef) -> AssembledAgent:
        assembled = await self._composer.assemble(spec_ref)
        engine: Any = assembled.engine
        top = engine.root_capability.capabilities
        [at] = [index for index, cap in enumerate(top) if isinstance(cap, RecoveryInRun)]
        if self._how == "dropped":
            del top[at]
        else:
            top[at] = RecoveryInRun()
        return assembled


@pytest.mark.parametrize("how", ["dropped", "swapped"])
def test_recovery_check_is_enforced_at_run_start(runtime_db: RuntimeDb, how: str) -> None:
    """The check is in the run or the run does not start (G12, design section 7.1 L565-567): an engine whose recovery
    check was dropped after assembly, or swapped for another `RecoveryInRun` (compose holds the one it built, by
    identity), is refused at run start by `Composer.check` (`GovernanceBypass`), with the refusal naming the
    recovery check alone, before any model request. Nothing is stored, and the deltas end. The control is the other
    tests in this file: the engine as assembled starts, and they run it."""
    rig = Rig(runtime_db, [Turn(text="never asked")])

    outcome = rig.execute(assembler=lambda composer: _RecoveryTampered(composer, how))

    assert isinstance(outcome.error, GovernanceBypass)
    assert str(outcome.error) == RECOVERY_REFUSAL, outcome.error
    assert rig.census.requests == []
    assert rig.messages(outcome.lease.run_id) == []
    assert rig.deltas.ended() == [outcome.lease.run_id]


@pytest.mark.parametrize("before_the_crash", ["", "partial answer"], ids=["no-text", "text-before-the-crash"])
def test_resumed_run_recovers_only_its_own_text(runtime_db: RuntimeDb, before_the_crash: str) -> None:
    """Run 2's worker dies right after the frontier stored its tool call (02.35); the resumed segment runs the call
    again and gets an empty response. Its recovery never yields run 1's answer: the SDK asks again and the run
    completes with its own. Text an earlier segment wrote beside the call is not recovered either: the recovery stays
    inside the SDK run (one segment; design section 7.1 L555), as Hermes's fallback stays inside the live turn, so the
    model is asked again."""
    rig = Rig(runtime_db, [
        Turn(text=FIRST),
        Turn(text=before_the_crash, calls=(Call(LOOK, {"key": "a"}),)),
        EMPTY,
        Turn(text="second done"),
    ])
    assert rig.execute("one").error is None
    crashed = rig.execute("two", budget_type=CountingBudget, crash_after_frontier=True)
    assert isinstance(crashed.error, SimulatedCrash)
    run_id = crashed.lease.run_id
    before = len(rig.census.requests)

    outcome = resume_and_execute(rig, run_id)

    assert outcome.error is None
    assert ended(runtime_db, run_id) == ("completed", "second done")
    assert requests_of(rig, before) == 2  # the empty response after the call ran again, then the re-ask
