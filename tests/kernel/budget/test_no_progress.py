"""T02.62: the no-progress guard (work item 02.62; gateway-budget.md section 4 `budget.check_progress`,
section 6 T02.62; Ring-0 L9).

`Budget.check_progress` runs in the frontier transaction before a tool call runs: it fences the run, locks
the root-run row and appends the call's fingerprint with its result pending. `Budget.record_results` fills
the pending entries at the checkpoint, and `Budget.reset_progress` clears the history (a new user message,
or "continue"). A repeat (one call, or a cycle of 2-4 calls, counted in laps) gets one notice at its 3rd
lap and is stopped at its 5th when its results repeated too; the stopped call never runs and gets the
synthetic result instead.

Each turn below is one unit of work, as the frontier transaction and the checkpoint would be: the check,
then the call's result, unless the check stopped it. Ported cases name their source test.
"""

from __future__ import annotations

import hashlib
import inspect
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from budget_harness import NOW, BudgetDb, RecordingEmit, SeededRun, fence_check, lockable
from pydantic import ValidationError

from agentogami import contracts as c
from agentogami.contracts import LimitReached, LimitReason, NotFound, RunFence, StaleGeneration
from agentogami.kernel.budget import (
    HISTORY,
    MAX_CYCLE_PERIOD,
    NOTICE_AT,
    PENDING,
    STOP_AT,
    Budget,
    ProgressCall,
    ProgressNotice,
    ProgressOk,
    ProgressResult,
    ProgressStop,
    call_fingerprint,
    result_fingerprint,
    synthetic_result,
)
from agentogami.kernel.state import SqlUnitOfWork

SAME = json.dumps({"rows": 3, "titles": ["a", "b", "c"]})
SURFACE = Path(__file__).resolve().parents[2] / "contracts" / "golden" / "surface.json"


def call(tool: str = "search", *, polling: bool = False, execute: bool = False, **args: Any) -> ProgressCall:
    return ProgressCall(tool=tool, args=args or {"q": "same"}, polling=polling, execute=execute)


def check(db: BudgetDb, budget: Budget, run: SeededRun, the_call: ProgressCall) -> Any:
    """The frontier's check of one call, in a unit of its own."""
    return db.in_uow(lambda uow: budget.check_progress(uow, run.fence, the_call, segment_id=run.segment_id),
                     scope=run.scope)


def turn(db: BudgetDb, budget: Budget, run: SeededRun, the_call: ProgressCall, result: str | None = SAME,
         *, changed: bool | None = None) -> Any:
    """One turn in one unit: the check, then, unless it stopped the call, the call's result."""

    async def go(uow: SqlUnitOfWork) -> Any:
        decision = await budget.check_progress(uow, run.fence, the_call, segment_id=run.segment_id)
        if not isinstance(decision, ProgressStop):
            await budget.record_results(uow, run.fence, [ProgressResult(call=the_call, result=result, changed=changed)])
        return decision

    return db.in_uow(go, scope=run.scope)


def kinds(decisions: Sequence[Any]) -> list[str]:
    names = {ProgressOk: "ok", ProgressNotice: "notice", ProgressStop: "stop"}
    return [names[type(decision)] for decision in decisions]


def history(db: BudgetDb, run: SeededRun) -> list[list[str]]:
    rows = db.execute(
        "SELECT recent_fingerprints FROM budget_scopes WHERE client_id = 'c1' AND kind = 'root_run' AND key = :k",
        {"k": run.run_id},
    )
    assert len(rows) == 1
    return rows[0][0]


def notices(db: BudgetDb, run: SeededRun) -> list[dict[str, Any]]:
    return [event["payload"] for event in db.events(run) if event["type"] == "progress.notice"]


def canonical_hash(args: dict[str, Any]) -> str:
    """Hermes `ToolCallSignature.from_call`'s args hash, computed here on its own."""
    text = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --- T02.62 ---------------------------------------------------------------------------------------


@pytest.mark.law("L9")
def test_doom_loop_notice_at_3_trips_at_5(budget_db: BudgetDb, budget: Budget, recorder: RecordingEmit) -> None:
    """Ring-0 L9 and the same call with the same result gets ONE notice at its 3rd repeat and is
    stopped at its 5th, `limit_reached(no_progress)` (5 of 5), with no switch to turn it on. Ported from
    tests/ring0/test_engine_laws.py::TestL9DoomLoopNoticeAt3TripsAt5::
    test_doom_loop_notice_at_3_trips_at_5_on_the_legacy_loop (L802) and
    tests/test_budget_pass2.py::TestGC4StuckLoopGuard::
    test_identical_calls_notice_at_the_third_and_trip_at_the_fifth (L329); hermes-agent@0a374d167
    tests/agent/test_stall_guards.py::test_fires_on_third_consecutive_identical_call_and_result (L38) and
    tests/agent/test_tool_guardrails.py::test_identical_call_streak_halts_any_tool_when_hard_stop_enabled
    (L192).

    05.71: this is the kernel test that carries law L9 (`@pytest.mark.law("L9")`). The limit is Hermes's, in
    `ToolCallGuardrailController` (`agent/tool_guardrails.py` L307): the notice threshold
    `STALL_GUARD_IDENTICAL_CALL_THRESHOLD = 3` (L38), the stop `no_progress_block_after = 5` (L129), the notice
    and halt on one repeating call (`observe_call` L438, the halt at L464-471) and the 2-4 call cycle
    (`_STALL_GUARD_MAX_CYCLE_PERIOD` L45, `_detect_identical_cycle` L491, its halt L478-484);
    hermes-agent@0a374d167."""
    run = budget_db.seed_run()
    decisions = [turn(budget_db, budget, run, call()) for _ in range(5)]

    assert kinds(decisions) == ["ok", "ok", "notice", "ok", "stop"]
    notice, stop = decisions[2], decisions[4]
    assert (notice.tool, notice.period, notice.laps) == ("search", 1, 3)
    assert "3rd" in notice.message and "search" in notice.message and f"At {STOP_AT}" in notice.message
    assert (stop.tool, stop.period, stop.laps) == ("search", 1, 5)
    limit = stop.stop()
    assert isinstance(limit, LimitReached) and limit.reason is LimitReason.NO_PROGRESS
    # The one notice is one `progress.notice` event, committed with the turn that reached it (P-GB2).
    assert recorder.types() == ["progress.notice"]
    assert notices(budget_db, run) == [{"tool": "search", "period": 1, "laps": 3, "message": notice.message}]


@pytest.mark.parametrize("period", [2, 3, 4])
@pytest.mark.law("L9")
def test_ab_cycle_across_turns_trips_too(budget_db: BudgetDb, budget: Budget, period: int) -> None:
    """A cycle of 2, 3 or 4 calls across single-call turns counts in laps: the notice on the last
    call of its 3rd lap, the stop on the last call of its 5th. Period 4 stops at the 20th call, with 19
    entries kept: a history of 16 could never stop it (the manager's cap of 20). Ported from
    tests/ring0/test_engine_laws.py::TestL9DoomLoopNoticeAt3TripsAt5::
    test_ab_cycle_across_turns_trips_too_on_the_legacy_loop (L825: 10 tool turns for A,B) and
    hermes-agent@0a374d167 agent/tool_guardrails.py:
    _detect_identical_cycle (L491, periods 2 to `_STALL_GUARD_MAX_CYCLE_PERIOD` 4)."""
    run = budget_db.seed_run()
    cycle = [call(f"tool_{n}", step=n) for n in range(period)]
    decisions = [turn(budget_db, budget, run, cycle[n % period], json.dumps({"out": n % period}))
                 for n in range(period * STOP_AT)]

    expected = ["ok"] * (period * STOP_AT)
    expected[period * NOTICE_AT - 1], expected[period * STOP_AT - 1] = "notice", "stop"
    assert kinds(decisions) == expected
    stop = decisions[-1]
    assert (stop.tool, stop.period, stop.laps) == (f"tool_{period - 1}", period, 5)
    assert len(history(budget_db, run)) == period * STOP_AT - 1


def test_stop_needs_repeated_cleaned_result(budget_db: BudgetDb, budget: Budget) -> None:
    """A stop needs the result to repeat, and only a code-execution (EXECUTE) call's result
    is cleaned before it is compared: Hermes's per-call bookkeeping, `duration_seconds` and
    `kernel.execution_count`, comes out. Results that differ only there repeat and stop at the 5th lap; a
    real difference never stops (the notice, on the calls alone, still comes once). Ported from
    hermes-agent@0a374d167 tests/agent/test_tool_guardrails.py::
    test_identical_streak_ignores_volatile_execution_metadata (L405) and
    test_identical_streak_still_resets_when_real_output_changes (L431), with changes: the call says it
    executes code (`execute`, from its tool's effect class), not by the tool name `execute_code`, and both
    cases use the stop at 5 (Hermes's second test configures 3)."""

    def result(n: int) -> str:  # Hermes L414-420
        return json.dumps({
            "status": "success", "output": "", "exit_code": 0, "tool_calls_made": 0,
            "duration_seconds": 1.0 + n / 100,
            "kernel": {"mode": "session", "reused": True, "execution_count": 100 + n, "state_reset": False},
            "stdout_truncated": False, "stdout_bytes_captured": 0,
        })

    assert len({result_fingerprint(result(n), execute=True) for n in range(5)}) == 1
    assert len({result_fingerprint(result(n)) for n in range(5)}) == 5
    assert (result_fingerprint(json.dumps({"rows": 1}), execute=True)
            != result_fingerprint(json.dumps({"rows": 2}), execute=True))

    probe = call("run_code", execute=True, code="print(1)")
    volatile = budget_db.seed_run()
    decisions = [turn(budget_db, budget, volatile, probe, result(n)) for n in range(5)]
    assert kinds(decisions) == ["ok", "ok", "notice", "ok", "stop"]
    # The flag is no part of the stored key: the row holds what a call without it would have held.
    assert {key for key, _ in history(budget_db, volatile)} == {call("run_code", code="print(1)").key}

    real = budget_db.seed_run()
    decisions = [turn(budget_db, budget, real, probe,
                      json.dumps({"status": "success", "output": f"line {n}", "duration_seconds": 1.0,
                                  "kernel": {"execution_count": n}}))
                 for n in range(8)]
    assert kinds(decisions) == ["ok", "ok", "notice"] + ["ok"] * 5


def test_other_tools_keep_volatile_looking_output(budget_db: BudgetDb, budget: Budget) -> None:
    """Every tool but a code-execution one is compared as it is. For them a duration, a timestamp or a
    PID can be the answer (a latency check's `took 120ms`, a scheduler's `next_run`, a process list), so
    results that differ only there are different results and never stop. Ported from hermes-agent@0a374d167
    tests/agent/test_tool_guardrails.py::test_other_tools_keep_duration_and_execution_count_as_real_output
    (L443), with changes: the old file's text pairs (the cleaning of ) are now real differences too."""
    status = call("mcp_ci_job_status", job="build-42")
    run = budget_db.seed_run()
    decisions = [turn(budget_db, budget, run, status,
                      json.dumps({"status": "done", "duration_seconds": 10 + n, "stats": {"execution_count": 100 + n}}))
                 for n in range(8)]
    assert kinds(decisions) == ["ok", "ok", "notice"] + ["ok"] * 5

    # Hermes's own two locations are execute_code's alone: for any other call they are real output.
    hermes_shape = [json.dumps({"status": "done", "duration_seconds": 1.0 + n, "kernel": {"execution_count": n}})
                    for n in range(2)]
    assert result_fingerprint(hermes_shape[0]) != result_fingerprint(hermes_shape[1])
    assert ProgressResult(call=status, result=hermes_shape[0]).fingerprint != \
        ProgressResult(call=status, result=hermes_shape[1]).fingerprint

    different = [("took 120ms", "took 340ms"), ("took 1.5s", "took 2.5s"), ("took 5 s", "took 9 s"),
                 ("took 3 seconds", "took 1 second"), ("took 12 minutes", "took 1 minute"),
                 ("took 2 hours", "took 7 hours"), ("250 ns", "9 ns"), ("5 us", "7 us"),
                 ("at 09:00:01", "at 10:12:59.5"), ("2026-10-12T09:00:00Z", "2026-10-13t10:30:15.123+02:00"),
                 ("2026-10-12 09:00:00", "2027-01-01 00:00:01"), ("PID=4000", "pid: 4001"), ("pid 4000", "PID #4001"),
                 ("5 US states in 120ms", "5 US states in 340ms"),
                 ("5 US states", "7 US states"), ("1990s", "1980s"), ("the 2000s", "the 1900s"),
                 ("3 states", "5 states"), ("5 USB ports", "7 USB ports")]
    for first, second in different:
        assert result_fingerprint(first) != result_fingerprint(second), (first, second)
        as_json = (json.dumps({"note": first}), json.dumps({"note": second}))
        assert result_fingerprint(as_json[0]) != result_fingerprint(as_json[1]), (first, second)

    for key, first, second in [("next_run", "2026-10-12T09:00:00Z", "2026-10-12T09:05:00Z"), ("pid", 4000, 4001),
                               ("ppid", 1, 2), ("timestamp", "2026-10-12T09:00:00Z", "2026-10-12T09:00:01Z"),
                               ("ts", 1760259600, 1760259601), ("sentAt", "09:00:00", "09:00:01")]:
        assert result_fingerprint(json.dumps({key: first})) != result_fingerprint(json.dumps({key: second})), key


def test_execute_cleans_only_hermes_metadata() -> None:
    """For a code-execution (EXECUTE) call only Hermes's two locations are dropped, the top-level
    `duration_seconds` and `kernel.execution_count`; every other key, at any depth, is real output, and a
    result that is not JSON is hashed as it is, with no text cleaning. Ported from hermes-agent@0a374d167
    agent/tool_guardrails.py:_without_execute_code_metadata (L604-617) and _result_hash (L620-626)."""
    base = {"status": "success", "output": "x", "duration_seconds": 1.0,
            "kernel": {"mode": "session", "execution_count": 1}}

    def fingerprint(value: Any) -> str:
        return result_fingerprint(json.dumps(value), execute=True)

    # The two locations come out, and only they: the result equals one that never had them.
    assert fingerprint(base) == fingerprint({**base, "duration_seconds": 9.5,
                                             "kernel": {"mode": "session", "execution_count": 2}})
    assert fingerprint(base) == fingerprint({"status": "success", "output": "x", "kernel": {"mode": "session"}})
    assert fingerprint({**base, "output": "y"}) != fingerprint(base)

    # Anything else that looks volatile is output: a timestamp, a PID, the same names elsewhere.
    for key, first, second in [("timestamp", "2026-10-12T09:00:00Z", "2026-10-12T09:00:01Z"), ("pid", 4000, 4001),
                               ("ppid", 1, 2), ("ts", 1760259600, 1760259601), ("execution_count", 1, 2)]:
        assert fingerprint({**base, key: first}) != fingerprint({**base, key: second}), key
    assert fingerprint({**base, "stats": {"duration_seconds": 1}}) != fingerprint({**base, "stats": {"duration_seconds": 2}})
    assert fingerprint({**base, "kernel": {**base["kernel"], "pid": 1}}) != \
        fingerprint({**base, "kernel": {**base["kernel"], "pid": 2}})
    assert fingerprint({**base, "kernel": "a"}) != fingerprint({**base, "kernel": "b"})  # not an object: kept
    assert fingerprint([1, 2]) != fingerprint([1, 3])  # not an object: kept
    assert fingerprint({**base, "log": "took 120ms"}) != fingerprint({**base, "log": "took 340ms"})

    # Not JSON: hashed as it is.
    text = "ok: 3 rows in 1.2s at 09:00:01, PID=4000, took 120ms"
    assert result_fingerprint(text, execute=True) == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert result_fingerprint(text, execute=True) != result_fingerprint(text.replace("120ms", "340ms"), execute=True)
    assert result_fingerprint(None, execute=True) == result_fingerprint("", execute=True)

    # The record's fingerprint follows its call's flag.
    run_code, other = call("run_code", execute=True, code="print(1)"), call("run_code", code="print(1)")
    stamped = json.dumps(base)
    assert ProgressResult(call=run_code, result=stamped).fingerprint == fingerprint(base)
    assert ProgressResult(call=other, result=stamped).fingerprint == result_fingerprint(stamped)
    assert fingerprint(base) != result_fingerprint(stamped)  # the drop changes the hash: it is not a no-op


def test_execute_receipt_ids_are_per_call_not_output() -> None:
    """H1-04: a sandbox call's receipt (`ExecResult`) carries ids that are new on every call, the admitted `op_id`, the
    `journal_ref` and each scratch file's random blob name, so the same command with the same output never hashed twice
    alike and the stop (which needs the results to repeat) could not fire. For an EXECUTE call those ids come out, like
    Hermes's wall-clock metadata (agent/tool_guardrails.py:_without_execute_code_metadata); everything the command
    actually produced still counts: the exit code, the output, a scratch file's path, bytes and size. Another tool's
    result with the same key names is real output and is left alone."""
    def receipt(n: int, **changes: Any) -> str:
        made: dict[str, Any] = {
            "op_id": f"op_{n:04d}", "exit_code": 1, "stdout_excerpt": "1 failed in 0.20s", "stderr_excerpt": "",
            "truncated": False, "timed_out": False, "journal_ref": f"journal_op_{n:04d}",
            "scratch_files": [{"path": "out.txt", "ref": {"name": f"blob-{n}", "sha256": "a" * 64, "size": 3}}],
        }
        return json.dumps({**made, **changes})

    def execute(text: str) -> str:
        return result_fingerprint(text, execute=True)

    assert execute(receipt(1)) == execute(receipt(2))
    for changed in ({"exit_code": 0}, {"stdout_excerpt": "2 failed"}, {"stderr_excerpt": "boom"}, {"truncated": True},
                    {"timed_out": True},
                    {"scratch_files": [{"path": "other.txt", "ref": {"name": "blob-1", "sha256": "a" * 64, "size": 3}}]},
                    {"scratch_files": [{"path": "out.txt", "ref": {"name": "blob-1", "sha256": "b" * 64, "size": 3}}]},
                    {"scratch_files": [{"path": "out.txt", "ref": {"name": "blob-1", "sha256": "a" * 64, "size": 4}}]}):
        assert execute(receipt(1, **changed)) != execute(receipt(1)), changed
    # Not an EXECUTE call's result: the ids are what they look like, output.
    assert result_fingerprint(receipt(1)) != result_fingerprint(receipt(2))
    assert result_fingerprint(json.dumps({"op_id": 1}), execute=False) != result_fingerprint(json.dumps({"op_id": 2}))


def test_progress_call_execute_is_a_bool_outside_its_key() -> None:
    """`execute` is the caller's mark of a code-execution call (`ToolSpec.effect is
    EffectClass.EXECUTE`, as `polling` is `ToolSpec.polling`): a bool, off by default, and not part of the
    call's fingerprint or its key, so a stored history does not change."""
    assert ProgressCall(tool="search", args={}).execute is False
    with pytest.raises(TypeError):
        ProgressCall(tool="search", args={}, execute="yes")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        ProgressCall(tool="search", args={}, execute=1)  # type: ignore[arg-type]
    assert call(execute=True).key == call().key and call(execute=True).fingerprint == call().fingerprint
    assert call(polling=True, execute=True).key == call(polling=True).key


def test_unchanged_write_is_not_progress(budget_db: BudgetDb, budget: Budget) -> None:
    """A write is progress only when it changed bytes. `changed=False` is one result
    whatever its text (it keeps counting, to the stop); `changed=True` clears the history, so the count
    starts again. Ported from openclaw@c074824a2 src/agents/tool-loop-write-outcome.ts:
    isWriteNoProgressOutcome and src/agents/tool-loop-detection.ts:hashToolOutcome (L368-369)."""
    write = call("write_file", path="notes.md", content="same text")

    unchanged = budget_db.seed_run()
    decisions = [turn(budget_db, budget, unchanged, write, f"no change to notes.md (request {n})", changed=False)
                 for n in range(5)]
    assert kinds(decisions) == ["ok", "ok", "notice", "ok", "stop"]

    progress = budget_db.seed_run()
    flags = [False, False, False, True, False, False, False, False, False]
    decisions = [turn(budget_db, budget, progress, write, "wrote notes.md", changed=flag) for flag in flags]
    assert kinds(decisions) == ["ok", "ok", "notice", "ok", "ok", "ok", "notice", "ok", "stop"]


def test_polling_tool_exempt(budget_db: BudgetDb, budget: Budget) -> None:
    """A polling tool (`ToolSpec.polling`) is exempt, alone and in a cycle made only of polling
    tools; one call that does not poll keeps the cycle counted. Ported from hermes-agent@0a374d167
    tests/agent/test_stall_guards.py::test_allowlisted_pollers_never_fire (L91) and
    test_cycle_guard_stays_silent_for_progressing_and_poller_cycles (L412), and
    agent/tool_guardrails.py:_detect_identical_cycle (L511-513), with changes: the tool's spec says it
    polls, not its name."""
    alone = budget_db.seed_run()
    poll = call("job_status", polling=True, job="j1")
    assert kinds([turn(budget_db, budget, alone, poll, "running") for _ in range(8)]) == ["ok"] * 8
    assert notices(budget_db, alone) == []

    pollers = budget_db.seed_run()
    pair = [call("job_status", polling=True, job="a"), call("job_status", polling=True, job="b")]
    assert kinds([turn(budget_db, budget, pollers, pair[n % 2], "running") for n in range(12)]) == ["ok"] * 12
    assert notices(budget_db, pollers) == []

    mixed = budget_db.seed_run()
    pair = [call("job_status", polling=True, job="a"), call("search")]
    decisions = [turn(budget_db, budget, mixed, pair[n % 2], "running") for n in range(10)]
    assert kinds(decisions) == ["ok"] * 5 + ["notice"] + ["ok"] * 3 + ["stop"]
    assert decisions[-1].period == 2


def test_repeated_call_gets_synthetic_result_and_never_runs(
    budget_db: BudgetDb, budget: Budget, recorder: RecordingEmit
) -> None:
    """The decision comes before the repeated call runs. The stopped call gets Hermes's synthetic
    tool result (`toolguard_synthetic_result` L564, the `identical_call_streak_halt` wording of
    `_DECISION_MESSAGES` L246, the metadata of `ToolGuardrailDecision.to_metadata` L200: the args only as a
    hash), and nothing about it is recorded as run: no history entry, no event, no tool-call count, and a
    result handed in for it fills nothing."""
    run = budget_db.seed_run()
    args = {"q": "same", "api_key": "secret-token-value"}
    repeated = ProgressCall(tool="search", args=args)
    for _ in range(4):
        turn(budget_db, budget, run, repeated)
    before = history(budget_db, run)
    counters = budget_db.root_row(run)

    stop = check(budget_db, budget, run, repeated)
    assert isinstance(stop, ProgressStop)
    message = ("Stopped search: the same call with identical arguments returned the same result 4 times in a "
               "row. Stop repeating it unchanged; use the result already provided or change strategy.")
    assert json.loads(stop.result_text) == {
        "error": message,
        "guardrail": {"action": "halt", "code": "identical_call_streak_halt", "message": message,
                      "tool_name": "search", "count": 4,
                      "signature": {"tool_name": "search", "args_hash": canonical_hash(args)}},
    }
    assert stop.result_text == synthetic_result(stop) and "secret-token-value" not in stop.result_text
    assert history(budget_db, run) == before and len(before) == 4 and PENDING not in {r for _, r in before}
    assert budget_db.root_row(run) == counters
    assert recorder.types() == ["progress.notice"]

    # A stopped call stays stopped, and a result for it (it never ran) fills nothing.
    budget_db.in_uow(lambda uow: budget.record_results(uow, run.fence, [ProgressResult(call=repeated, result=SAME)]),
                     scope=run.scope)
    assert check(budget_db, budget, run, repeated) == stop
    assert history(budget_db, run) == before


# --- ported: legacy L9 / G-C4 and Hermes --------------------------------------------------------


def test_progress_notice_once_per_streak_and_a_broken_streak_re_arms_it(budget_db: BudgetDb, budget: Budget) -> None:
    """One notice per streak; a different call breaks the streak and re-arms it. Ported from
    tests/test_budget_pass2.py::TestGC4StuckLoopGuard::test_a_broken_streak_re_arms_the_notice (L355) and
    hermes-agent@0a374d167 tests/agent/test_stall_guards.py::
    test_streak_resets_when_a_different_call_intervenes (L74)."""
    run = budget_db.seed_run()
    same, other = call(), call("read_file", path="/a")
    decisions = [turn(budget_db, budget, run, same) for _ in range(4)]
    decisions.append(turn(budget_db, budget, run, other, "data"))
    decisions += [turn(budget_db, budget, run, same) for _ in range(3)]
    assert kinds(decisions) == ["ok", "ok", "notice", "ok", "ok", "ok", "ok", "notice"]
    assert len(notices(budget_db, run)) == 2


def test_progress_different_args_never_notice_or_stop(budget_db: BudgetDb, budget: Budget) -> None:
    """Different args are different calls. Ported from tests/ring0/test_engine_laws.py::
    TestL9DoomLoopNoticeAt3TripsAt5::test_different_args_do_not_trip (L840), tests/test_budget_pass2.py::
    TestGC4StuckLoopGuard::test_different_args_never_trip (L366) and hermes-agent@0a374d167
    tests/agent/test_stall_guards.py::test_does_not_fire_when_arguments_differ (L56)."""
    run = budget_db.seed_run()
    decisions = [turn(budget_db, budget, run, call(q=f"step {n}")) for n in range(12)]
    assert kinds(decisions) == ["ok"] * 12
    assert notices(budget_db, run) == []


def test_progress_ab_cycle_notices_on_the_third_lap_only(budget_db: BudgetDb, budget: Budget) -> None:
    """An A,B cycle: per lap, a notice only in the 3rd ([F, F, T, F]), then the cycle stop with Hermes's
    `identical_cycle_halt` text. Ported from tests/test_budget_pass2.py::TestGC4StuckLoopGuard::
    test_an_ab_cycle_across_turns_is_a_repeat_too (L344) and hermes-agent@0a374d167
    tests/agent/test_stall_guards.py::test_repeating_two_call_cycle_fires_notice_and_halts_under_hard_stop
    (L386: the notice on call 6, `identical_cycle_halt`)."""
    run = budget_db.seed_run()
    pair = [(call("terminal", command="make build"), "error: X\n"),
            (call("terminal", command="tail -5 build.log"), "still broken\n")]
    laps = [[turn(budget_db, budget, run, the_call, result) for the_call, result in pair] for _ in range(5)]
    assert [any(isinstance(d, ProgressNotice) for d in lap) for lap in laps[:4]] == [False, False, True, False]
    assert isinstance(laps[2][1], ProgressNotice) and "cycle of 2 tool calls" in laps[2][1].message
    assert kinds(laps[4]) == ["ok", "stop"]
    stop = laps[4][1]
    guardrail = json.loads(stop.result_text)["guardrail"]
    assert (guardrail["code"], guardrail["count"], stop.period, stop.laps) == ("identical_cycle_halt", 4, 2, 5)
    assert "(period 2)" in guardrail["message"]


def test_reset_progress_clears_the_run_history(budget_db: BudgetDb, budget: Budget) -> None:
    """`reset_progress` (a new user message, or "continue") clears the history: the count starts again.
    Ported from tests/test_budget_pass2.py::TestGC4StuckLoopGuard::test_reset_clears_the_run_history (L433)
    and hermes-agent@0a374d167 tests/agent/test_stall_guards.py::test_resets_per_turn (L100)."""
    run = budget_db.seed_run()
    for _ in range(4):
        turn(budget_db, budget, run, call())
    budget_db.in_uow(lambda uow: budget.reset_progress(uow, run.fence), scope=run.scope)
    assert history(budget_db, run) == []
    decisions = [turn(budget_db, budget, run, call()) for _ in range(5)]
    assert kinds(decisions) == ["ok", "ok", "notice", "ok", "stop"]


def test_progress_fingerprint_sorts_nested_keys_and_hides_the_args(budget_db: BudgetDb, budget: Budget) -> None:
    """The fingerprint is the tool name and the args with keys sorted, nested keys included, so key
    order is the same call; the hash shows no argument value. Ported from hermes-agent@0a374d167
    tests/agent/test_tool_guardrails.py::
    test_tool_call_signature_hashes_canonical_nested_unicode_args_without_exposing_raw_args (L14) and
    tests/agent/test_stall_guards.py::test_arg_canonicalization_ignores_key_order (L83)."""
    args_a = {"z": [{"β": "☤", "a": 1}], "a": {"y": 2, "x": "secret-token-value"}}
    args_b = {"a": {"x": "secret-token-value", "y": 2}, "z": [{"a": 1, "β": "☤"}]}
    assert call_fingerprint("web_search", args_a) == call_fingerprint("web_search", args_b)
    assert call_fingerprint("web_search", args_a) != call_fingerprint("web_fetch", args_a)
    first, second = ProgressCall(tool="web_search", args=args_a), ProgressCall(tool="web_search", args=args_b)
    assert first.fingerprint == second.fingerprint and len(first.fingerprint) == 64
    assert first.args_hash == canonical_hash(args_a) == canonical_hash(args_b)
    assert "secret" not in first.key and "☤" not in first.key

    run = budget_db.seed_run()
    decisions = [turn(budget_db, budget, run, the_call) for the_call in (first, second, first)]
    assert kinds(decisions) == ["ok", "ok", "notice"]


def test_progress_changing_results_never_stop(budget_db: BudgetDb, budget: Budget) -> None:
    """The same call, or the same cycle, whose results change every lap is work, never stopped. Ported
    from hermes-agent@0a374d167 tests/agent/test_stall_guards.py::test_does_not_fire_when_results_differ
    (L65), test_cycle_guard_stays_silent_for_progressing_and_poller_cycles (L412, the progressing cycle)
    and tests/agent/test_tool_guardrails.py::
    test_identical_call_streak_never_halts_when_hard_stop_disabled_or_for_pollers (L214, a changed result),
    with changes: the notice is on the calls alone (REFERENCE-PARAMETERS section 4), so it still
    comes once; Hermes's notice waits for equal results."""
    single = budget_db.seed_run()
    decisions = [turn(budget_db, budget, single, call("terminal", command="date"), f"t{n}") for n in range(8)]
    assert "stop" not in kinds(decisions) and kinds(decisions).count("notice") == 1

    cycle = budget_db.seed_run()
    pair = [call("terminal", command="make"), call("terminal", command="tail log")]
    decisions = [turn(budget_db, budget, cycle, pair[n % 2], f"output {n // 2}") for n in range(14)]
    assert "stop" not in kinds(decisions) and kinds(decisions).count("notice") == 1


def test_a_cycle_with_a_repeat_inside_trips_on_its_fifth_lap(budget_db: BudgetDb, budget: Budget) -> None:
    """The lap count keeps the period with the most laps (legacy agentogami/budget.py:repeat_count L89-113),
    so a period-4 cycle B,A,A,A stops at its 20th call although its tail is also a 3-lap run of A.
    Hermes's smallest-period-first rule (`_detect_identical_cycle` L491) would report that run of A and
    stop the cycle one call later."""
    run = budget_db.seed_run()
    lap = [call("build"), call("check"), call("check"), call("check")]
    decisions = [turn(budget_db, budget, run, lap[n % 4]) for n in range(20)]
    assert kinds(decisions)[-1] == "stop" and "stop" not in kinds(decisions)[:-1]
    assert (decisions[-1].period, decisions[-1].laps) == (4, 5)


def test_a_batch_of_five_runs_and_the_next_repeat_stops(budget_db: BudgetDb, budget: Budget) -> None:
    """A stop needs the results of the earlier laps. A response that asks for the same call five times
    is checked in one unit, before any of them has run, so every result is still pending: all five run, the
    3rd with the notice. Once the five equal results are recorded (the checkpoint), the sixth identical call
    is stopped. (Hermes counts a call only when it has its result: `observe_call` runs after the call,
    agent/tool_guardrails.py:438-489.)"""
    run = budget_db.seed_run()
    same = call()

    async def batch(uow: SqlUnitOfWork) -> list[Any]:
        return [await budget.check_progress(uow, run.fence, same, segment_id=run.segment_id) for _ in range(5)]

    assert kinds(budget_db.in_uow(batch, scope=run.scope)) == ["ok", "ok", "notice", "ok", "ok"]
    assert history(budget_db, run) == [[same.key, PENDING]] * 5

    results = [ProgressResult(call=same, result=SAME)] * 5
    budget_db.in_uow(lambda uow: budget.record_results(uow, run.fence, results), scope=run.scope)
    assert history(budget_db, run) == [[same.key, result_fingerprint(SAME)]] * 5

    stop = check(budget_db, budget, run, same)
    assert isinstance(stop, ProgressStop) and (stop.period, stop.laps) == (1, 6)


def test_a_call_alternating_between_two_results_stops(budget_db: BudgetDb, budget: Budget) -> None:
    """and Hermes pair the call with its result: X->r1, X->r2, X->r1, ... is the cycle of period 2
    (X,r1), (X,r2), so it stops at its 5th lap, the 10th call, although the call alone is a 10-lap streak
    whose results never repeat at distance 1. The stop looks at every period, not only the one with the most
    laps, which names the notice: the one notice comes at the 3rd call (the calls alone, period 1). Hermes
    halts at the same call: its `_detect_identical_cycle` (agent/tool_guardrails.py:491-523) compares
    (signature, result) per position, and `observe_call` halts at `laps >= no_progress_block_after` (5), L483-484
    (there the 10th call has already run; here it is stopped before it runs, as every stop is). A call
    whose results never repeat, or repeat only after more than 4 calls, never stops."""
    run = budget_db.seed_run()
    fetch = call("fetch", url="/status")
    decisions = [turn(budget_db, budget, run, fetch, f"answer {'AB'[n % 2]}") for n in range(10)]
    assert kinds(decisions) == ["ok", "ok", "notice"] + ["ok"] * 6 + ["stop"]
    assert (decisions[2].period, decisions[2].laps) == (1, 3)
    stop = decisions[-1]
    assert (stop.tool, stop.period, stop.laps, stop.code) == ("fetch", 2, 5, "identical_cycle_halt")
    assert "(period 2)" in json.loads(stop.result_text)["error"]
    assert len(history(budget_db, run)) == 9

    changing = budget_db.seed_run()
    decisions = [turn(budget_db, budget, changing, fetch, f"answer {n}") for n in range(12)]
    assert "stop" not in kinds(decisions) and kinds(decisions).count("notice") == 1

    slow = budget_db.seed_run()  # the results repeat every 5 calls: longer than any cycle counted
    decisions = [turn(budget_db, budget, slow, fetch, f"answer {n % 5}") for n in range(15)]
    assert "stop" not in kinds(decisions) and kinds(decisions).count("notice") == 1


# --- the row, the locks and the contract ----------------------------------------------------------


def test_progress_history_keeps_the_last_twenty(budget_db: BudgetDb, budget: Budget) -> None:
    """The root-run row keeps the last `HISTORY` (20) pairs; the oldest is dropped (the manager's cap,
    `BudgetScope.recent_fingerprints`)."""
    run = budget_db.seed_run()
    calls = [call(q=f"q{n}") for n in range(22)]
    for n, the_call in enumerate(calls):
        turn(budget_db, budget, run, the_call, f"result {n}")
    kept = history(budget_db, run)
    assert [key for key, _ in kept] == [the_call.key for the_call in calls[2:]]
    assert [result for _, result in kept] == [result_fingerprint(f"result {n}") for n in range(2, 22)]


def test_progress_two_runs_never_share_a_history(budget_db: BudgetDb, budget: Budget) -> None:
    """The count is the run's (its root-run row), in its own tenant: another run's repeats never count."""
    first = budget_db.seed_run()
    second = budget_db.seed_run(tenant_id="t2", subject_id="u2")
    assert kinds([turn(budget_db, budget, first, call()) for _ in range(3)]) == ["ok", "ok", "notice"]
    assert kinds([turn(budget_db, budget, second, call()) for _ in range(2)]) == ["ok", "ok"]
    assert (len(history(budget_db, first)), len(history(budget_db, second))) == (3, 2)
    assert len(notices(budget_db, first)) == 1 and notices(budget_db, second) == []


def test_progress_checks_fence_first_then_lock_the_root_row(budget_db: BudgetDb, recorder: RecordingEmit) -> None:
    """The scope lock order (agentogami/kernel/state/lock_order.py): `runs` (the fence) first, then the
    root-run `budget_scopes` row, for each of the three methods. While the fence runs, the root row is still
    free; after the method, the unit holds both."""
    run = budget_db.seed_run()
    root = ("SELECT 1 FROM budget_scopes WHERE client_id = 'c1' AND kind = 'root_run' AND key = :k", {"k": run.run_id})
    runs = ("SELECT 1 FROM runs WHERE run_id = :r", {"r": run.run_id})
    seen: list[bool] = []

    async def fence_first(uow: SqlUnitOfWork, fence: RunFence) -> c.Run:
        seen.append(await lockable(budget_db, *root))
        return await fence_check(uow, fence)

    budget = Budget(emit=recorder, fence=fence_first, clock=lambda: NOW)
    methods = {
        "check_progress": lambda uow: budget.check_progress(uow, run.fence, call()),
        "record_results": lambda uow: budget.record_results(uow, run.fence, [ProgressResult(call=call(), result=SAME)]),
        "reset_progress": lambda uow: budget.reset_progress(uow, run.fence),
    }
    for name, method in methods.items():
        seen.clear()

        async def go(uow: SqlUnitOfWork, method: Any = method) -> tuple[bool, bool]:
            await method(uow)
            return await lockable(budget_db, *runs), await lockable(budget_db, *root)

        held = budget_db.in_uow(go, scope=run.scope)
        assert (seen, held) == ([True], (False, False)), name


def test_progress_notice_commits_with_its_history_entry(
    budget_db: BudgetDb, budget: Budget, recorder: RecordingEmit
) -> None:
    """The notice is one `progress.notice` event in the caller's unit: when the outbox flush fails, the
    history entry of that check is undone with it, and the retried check gives the notice again, once."""
    run = budget_db.seed_run()
    for _ in range(2):
        turn(budget_db, budget, run, call())
    recorder.fail_flush = True
    with pytest.raises(RuntimeError, match="the outbox flush failed"):
        check(budget_db, budget, run, call())
    assert len(history(budget_db, run)) == 2 and notices(budget_db, run) == []
    recorder.fail_flush = False
    assert isinstance(check(budget_db, budget, run, call()), ProgressNotice)
    assert len(notices(budget_db, run)) == 1 and history(budget_db, run)[-1][1] == PENDING


def test_progress_stale_fence_or_missing_row_writes_nothing(budget_db: BudgetDb, budget: Budget) -> None:
    """Each method fences first: a superseded worker (`StaleGeneration`, I9) changes nothing, and a run
    without its root-run row is `NotFound`."""
    run = budget_db.seed_run()
    turn(budget_db, budget, run, call())
    before = history(budget_db, run)
    stale = RunFence(run_id=run.run_id, generation=run.fence.generation + 1)
    for method in (
        lambda uow: budget.check_progress(uow, stale, call()),
        lambda uow: budget.record_results(uow, stale, [ProgressResult(call=call(), result=SAME, changed=True)]),
        lambda uow: budget.reset_progress(uow, stale),
    ):
        with pytest.raises(StaleGeneration):
            budget_db.in_uow(method, scope=run.scope)
    assert history(budget_db, run) == before

    budget_db.execute("DELETE FROM budget_scopes WHERE kind = 'root_run' AND key = :k", {"k": run.run_id})
    with pytest.raises(NotFound):
        check(budget_db, budget, run, call())


def test_record_results_fills_the_oldest_pending_entry(budget_db: BudgetDb, budget: Budget) -> None:
    """A result fills the oldest pending entry of its call; one with no pending entry fills nothing.
    OpenClaw's `recordToolCallOutcome` (openclaw@c074824a2 src/agents/tool-loop-detection.ts L736-754) fills
    the entry with the same tool and args that has no outcome yet, matching a `toolCallId` when it has one;
    the row keeps no id, and a batch's results arrive in call order, so the oldest comes first here."""
    run = budget_db.seed_run()
    same = call()

    async def go(uow: SqlUnitOfWork) -> None:
        await budget.check_progress(uow, run.fence, same)
        await budget.check_progress(uow, run.fence, same)
        await budget.record_results(uow, run.fence, [ProgressResult(call=same, result=SAME),
                                                     ProgressResult(call=call("other"), result=SAME)])

    budget_db.in_uow(go, scope=run.scope)
    assert history(budget_db, run) == [[same.key, result_fingerprint(SAME)], [same.key, PENDING]]


def test_batch_results_fill_in_call_order(budget_db: BudgetDb, budget: Budget) -> None:
    """The results of a batch are handed in in the order of its calls, and the row keeps no call id, so
    identical calls take their results oldest first: two identical calls with different results land in call
    order, also with another call between them. (OpenClaw tells them apart by `toolCallId`,
    src/agents/tool-loop-detection.ts L744-746.)"""
    run = budget_db.seed_run()
    same, other = call(), call("read_file", path="/a")

    async def go(uow: SqlUnitOfWork) -> None:
        for the_call in (same, same):
            await budget.check_progress(uow, run.fence, the_call)
        await budget.record_results(uow, run.fence, [ProgressResult(call=same, result="first"),
                                                     ProgressResult(call=same, result="second")])

    budget_db.in_uow(go, scope=run.scope)
    assert history(budget_db, run) == [[same.key, result_fingerprint("first")],
                                       [same.key, result_fingerprint("second")]]

    between = budget_db.seed_run()

    async def interleaved(uow: SqlUnitOfWork) -> None:
        for the_call in (same, other, same):
            await budget.check_progress(uow, between.fence, the_call)
        await budget.record_results(uow, between.fence, [ProgressResult(call=same, result="one"),
                                                         ProgressResult(call=other, result="two"),
                                                         ProgressResult(call=same, result="three")])

    budget_db.in_uow(interleaved, scope=between.scope)
    assert history(budget_db, between) == [[same.key, result_fingerprint("one")],
                                           [other.key, result_fingerprint("two")],
                                           [same.key, result_fingerprint("three")]]


def test_progress_call_is_checked() -> None:
    """A call names its tool, gives its args as a mapping and says whether it polls (a bool)."""
    for bad in ("", " ", None):
        with pytest.raises((ValueError, TypeError)):
            ProgressCall(tool=bad, args={})  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        ProgressCall(tool="search", args=["q"])  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        ProgressCall(tool="search", args={}, polling="yes")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        ProgressResult(call=call(), result=SAME, changed="no")  # type: ignore[arg-type]
    assert call(polling=True).key != call().key and call(polling=True).fingerprint == call().fingerprint


def test_progress_history_cap_is_twenty_from_contracts_0_4_0() -> None:
    """The manager's decision for 02.62: the history keeps 20 pairs (4 x 5: a period-4 cycle to its stop),
    in `BudgetScope.recent_fingerprints` (contracts 0.4.0, a MINOR bump) and the surface snapshot."""
    assert (NOTICE_AT, STOP_AT, MAX_CYCLE_PERIOD, HISTORY) == (3, 5, 4, 20) and HISTORY == MAX_CYCLE_PERIOD * STOP_AT
    major, minor, _ = (int(part) for part in c.CONTRACTS_VERSION.split("."))
    assert (major, minor) >= (0, 4)
    usd = c.Cost(amount=0, currency="USD")
    row = dict(client_id="c1", tenant_id="t1", created_at=NOW, kind="root_run", key="run-1", period="run",
               allowance=usd, settled=usd, held=usd, max_model_requests=None, max_tool_calls=None, model_requests=0,
               tool_calls=0)
    pairs = tuple((f"call-{n}", f"result-{n}") for n in range(HISTORY + 1))
    assert c.BudgetScope(**row, recent_fingerprints=pairs[:HISTORY]).recent_fingerprints == pairs[:HISTORY]
    with pytest.raises(ValidationError):
        c.BudgetScope(**row, recent_fingerprints=pairs)
    surface = json.loads(SURFACE.read_text(encoding="utf-8"))
    assert surface["contracts_version"] == c.CONTRACTS_VERSION
    assert surface["surface"]["BudgetScope"]["fields"]["recent_fingerprints"]["type"].endswith("max_length=20]")


def test_progress_guard_has_no_switch() -> None:
    """Always on: `Budget` takes no switch and no threshold, so nothing turns the guard off."""
    assert set(inspect.signature(Budget).parameters) == {"emit", "fence", "clock", "allowances"}
