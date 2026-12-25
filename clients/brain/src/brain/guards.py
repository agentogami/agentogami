"""Lane G: the brain's per-turn guardians, in one wrapper around its declared tools.

Code holds guardians only (owner rule): each refuses or answers with a named reason and never says which step comes
next. A turn is one segment of a run (its run id is `action.prepared.call_key[0]`, the segment `action.generation`): a run that
waited on a card goes on, in the same run, when the person answers, and that answer opens a turn of its own as a typed message
does. Before, what they asked for with "Request changes" was refused because of the calls that had made the card. The state below
lives in this process for the turn only, and a lost process starts the turn over with nothing remembered, which is safe because
every rule here only refuses, never grants.

    G2  tool-call guard: a warning in the result of the 12th call; from the 25th the tools that only look are refused, and the tools
        that finish the work (`finishes`: a write, a try or test of a connection, without which no build is prepared) run up to the
        48th, so the limit ends the looking around and never leaves a design one call short of its card. A call the limit refused was
        not judged, so it is no repeat of the exact call later. The same refusal given twice carries the G4 note. This ends no run: a
        tool body cannot stop one, and the kernel's per-run `tool_calls` limit is also the ceiling every delivered agent is bounded
        by (`routes.bounded`), so lowering it for the brain would cap them too.
    G3  once per turn for tools that replace one thing: the second SUCCESSFUL apply returns `already_done`; a refused
        batch is not an apply, so it can be fixed and sent again.
    G4  refusal counter: the same (tool, reason) refused twice in one turn gets a `repeated` note: how often, and what would
        change the answer, as the cross-turn guard words it. Never a `stop`: a tool cannot stop a run, and a model that read
        one as an order ended its turn with nothing for the person.
    G5  changes-nothing skip: a write equal to the current value returns ok, writes nothing and raises no record.
    the attempts log (build list item 2): each outcome the guard returns is handed to the host's recorder when the run has
        one (`_emitted`): emit, not store. The counters above still forget at the end of the turn; the host's record does not.
    the exact call (build list item 3), the one guard that remembers across turns: a call whose exact identity (the tool and
        its canonical arguments, `brain.attempts.call_hash`) the host's record holds as refused `CALL_REPEATS - 1` times since the
        tool's last reset (a new build, new client material, a success of the tool) is refused before its body runs, with the
        named reason `REPEATED_CALL`, and the refusal is recorded. A write is refused so only when its destination has no record of
        it (as for the call budget). A new message of the client alone lifts nothing; a call with other arguments is its own.
    the exact call counts per stable reason code, a try that names its receipt counts too, the third send is refused
        (`CALL_REPEATS` 3), and a change on the client's connection cards lifts it (the host's `card_state`).
    a tool whose result depends on the workbench's files (`reads_workbench`) is keyed on what the workbench holds as well:
        a call is a repeat only when nothing it depends on changed (live run lean-uc09-p14-a-r1: load_agent has no arguments,
        so after two refusals every later load of an edited folder was refused as the same call, 18 times).

_refuse (the counter), ONCE_PER_TURN and _changes_nothing, with changes: a refusal here is a known no-effect outcome
(`ToolOutcome.no_effect_failure`, /D1: nothing was touched, so it is never an unknown outcome and never needs
reconciliation), the counters are per run id, and the guard wraps the declared tool bodies, not an SDK toolset: the kernel
refuses any other wrapper around tool execution (G15).

Hermes (first reference): hermes-agent@0a374d16 agent/iteration_budget.py:IterationBudget.consume (a counter that refuses at the
cap, not a stop) and normalize_budget_warning_ratio (a warning short of the cap); its loop guard, agent/tool_guardrails.py, is the
kernel's no-progress guard here (kernel/budget/progress.py).

Labels: 24 is OBSERVED; 48 is NET-NEW (twice it); 12 is NET-NEW (reference REFLECTION: a turn above
about 12 model calls is a smell); 5 is OBSERVED (the kernel's no-progress stop, kernel/budget/progress.py STOP_AT, from hermes-agent
agent/tool_guardrails.py ToolCallGuardrailConfig.no_progress_block_after).

Pre-intent and post-intent: a guard runs before the wrapped body, so a refusal here happens before any write intent exists
and is a known no-effect result. Whatever the body itself returns or raises is passed on unchanged: a post-intent error
stays unknown, as dispatch decides.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import sys
from collections import OrderedDict
from dataclasses import dataclass, field
from functools import wraps
from typing import Any, Callable

from agentogami.api import EffectClass, ToolBinding, ToolOutcome

# Product code imports only the client surface (.importlinter, "Product imports only agentogami.api"), which exports
# no OutcomeKind: an outcome's kind is compared by its value (contracts.OutcomeKind).
_SUCCESS, _NO_EFFECT_FAILURE = "success", "no_effect_failure"

_log = logging.getLogger(__name__)

CALLS_WARN = 12     # NET-NEW: reference REFLECTION, "a turn above about 12 model calls is a smell"
CALLS_REFUSE = 24   # OBSERVED: reference-connector-app settings.py copilot_max_tool_calls
CALLS_STOP = 2 * CALLS_REFUSE   # NET-NEW: a first design of one API with three actions took 23 or more counted calls to its card

# Owner rule: a guard gives a bare named reason and never says what to do next; the core prompt carries that judgment.
WARNING = f"{CALLS_WARN} tool calls used this turn"
BUDGET_REASON = (f"tool-call limit for this turn reached ({CALLS_REFUSE}) for tools that only read or check; tools that change the "
                 f"design, try or test a connection, or prepare the build still run in this turn")
STOP_REASON = f"tool-call limit for this turn reached ({CALLS_STOP})"
ALREADY = "already applied this turn"
REPEATED = "the same refusal was repeated"
LIMIT_CODE = "tool_call_limit"   # The stable code of BUDGET_REASON and STOP_REASON in the attempts log
# The third send of an exact call refused twice for
# the same reason is refused. OBSERVED: opencode session/processor.ts DOOM_LOOP_THRESHOLD 3 (= brain.attempts.REPEAT_TIMES); it was
# 5 (kernel/budget/progress.py STOP_AT) under .
CALL_REPEATS = 3
REPEATED_CALL = "repeated_call"  # The stable code of the exact-call refusal


def repeated_call_reason(name: str, times: int, workbench: bool = False) -> str:
    """The exact-call refusal, a named reason with the facts that lift it (never a step to take). for a tool that
    reads the workbench, the same call is the same arguments on the same files, and an edit of the files is one such fact."""
    same, edit = ("the same arguments, the workbench's files unchanged", "a change to the workbench's files, ") if workbench else (
        "the same arguments", "")
    return json.dumps({"ok": False, "error": REPEATED_CALL, "reason": (
        f"this exact call of {name} ({same}) was refused {times} times for the same reason since the last change, so it "
        f"is not sent again; it runs again after {edit}a new build, new client material (a document or a source), a change the "
        f"client makes on a connection card, or a success of {name}; a new message alone does not lift it, and a call with other "
        f"arguments is not refused")}, ensure_ascii=False)

# The conversation fold (records.brain_state) accepts a record or research result only byte for byte, so these results
# never carry a note.
_FOLDED = frozenset({"record_needs", "design_decision", "write_adr", "update_briefing", "research_read"})
_KEEP_TURNS = 256


@dataclass
class _Turn:
    generation: int = 0
    calls: int = 0
    warned: bool = False
    done: dict[str, str] = field(default_factory=dict)             # once-key -> operation key that applied it
    ran: set[str] = field(default_factory=set)                     # operation keys of the calls the body has started
    refused: dict[tuple[str, str], set] = field(default_factory=dict)   # W3: (tool, reason) -> the model responses that refused it
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_TURNS: "OrderedDict[str, _Turn]" = OrderedDict()


def _turn(run_id: str, generation: int = 0) -> _Turn:
    """One turn's counters, by run id (a uuid4, unique across tenants; some tools' deps carry no principal to key on). The runtime
    raises a run's generation when it takes the run up again, after a card's answer or a lost worker, and nothing a model calls does;
    a later one starts the counters over, as a lost process always did."""
    scope = run_id
    turn = _TURNS.get(scope)
    if turn is None or generation > turn.generation:
        turn = _TURNS[scope] = _Turn(generation=generation)
        _TURNS.move_to_end(scope)
        while len(_TURNS) > _KEEP_TURNS:
            _TURNS.popitem(last=False)
    else:
        _TURNS.move_to_end(scope)
    return turn


def _call_key(action: Any) -> tuple[str, str] | None:
    try:
        run_id, call_id = action.prepared.call_key[:2]
    except Exception:
        return None
    return (run_id, call_id) if isinstance(run_id, str) and isinstance(call_id, str) else None


def _json_dict(value: Any) -> dict | None:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.lstrip().startswith("{"):
        try:
            parsed = json.loads(value)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _with(outcome: ToolOutcome, key: str, text: str) -> ToolOutcome:
    """The outcome with `text` carried in its model result: as a key of a JSON object, else after the text."""
    result = outcome.model_result
    body = _json_dict(result)
    if body is not None:
        shown = {**body, key: text}
        return outcome.model_copy(update={"model_result": shown if isinstance(result, dict) else json.dumps(shown, ensure_ascii=False)})
    if isinstance(result, str):
        return outcome.model_copy(update={"model_result": f"{result}\n\n{key}: {text}"})
    return outcome


def refused_reason(outcome: ToolOutcome) -> str | None:
    """Why this outcome is a refusal, or None: a known no-effect failure, or a result that says ok: false (a refused batch)."""
    result = outcome.model_result
    if outcome.kind.value == _NO_EFFECT_FAILURE:
        return result if isinstance(result, str) else json.dumps(result, sort_keys=True, default=str)
    if outcome.kind.value == _SUCCESS:
        body = _json_dict(result)
        if body is not None and body.get("ok") is False:
            volatile = ("failed_cycles", "cycles_left", "refused_in_a_row", "repeated", "turn_note")
            return json.dumps({k: v for k, v in body.items() if k not in volatile}, sort_keys=True, default=str)
    return None


def _refusal(reason: str) -> ToolOutcome:
    return ToolOutcome.no_effect_failure(model_result=reason)


def guarded(binding: ToolBinding, *, once: Callable[[Any], str | None] | None = None,
            unchanged: Callable[[Any, Any], str | None] | None = None,
            replay: Callable[[Any, Any], bool] | None = None, reads_workbench: bool = False,
            finishes: bool | None = None) -> ToolBinding:
    """`binding` with the turn guards around its body.

    `finishes`: the tool is part of finishing the work, so it runs up to CALLS_STOP and not CALLS_REFUSE (G2). Left out, every
    write is; a read that a build waits for (the try of a connection) says so itself.

    `reads_workbench`: the tool's result depends on the files of the designer's workbench, not only on its arguments (load_agent
    reads the agent folder, try_agent and run_exam run it). its exact call is then keyed on what the workbench holds too
    (the host's `workbench` read), so an edit makes it a new call and an unchanged retry is still the same call.

    `once(action)` is the key of a replace-one-thing write, or None for a call that is not one (G3).
    `unchanged(action, ctx)` is the ok text when the write equals what is there now, else None; it only reads (G5).
    `replay(action, ctx)` says whether the destination already holds a record of this very operation (an intent or a
    receipt); it only reads.

    A call whose operation key already ran in this turn is a replay (a lost response sent again, a resume): it goes
    straight to the body, which answers it from its own receipt, so no guard can turn a write that landed into a
    refusal that says nothing happened. The same holds after a restart for a write tool: over the call budget it is
    refused only when `replay` says the destination has no record of it; a write tool without a `replay` probe is never
    refused for the budget (it is still counted)."""
    inner = binding.fn
    name = binding.spec.name
    is_write = binding.spec.effect is not EffectClass.READ
    limit = CALLS_STOP if (is_write if finishes is None else finishes) else CALLS_REFUSE

    @wraps(inner)
    async def fn(action, ctx):
        found = _call_key(action)
        if found is None:       # not a dispatched call (a test harness): nothing to count against
            return await inner(action, ctx)
        run_id, call_id = found
        operation = getattr(action, "idempotency_key", None)
        operation = operation if isinstance(operation, str) else call_id
        generation = getattr(action, "generation", None)
        turn = _turn(run_id, generation if type(generation) is int else 0)
        if operation in turn.ran:       # a replay answers from the body's own receipt: its outcome was recorded the first time
            return await inner(action, ctx)
        call = _identity(name, action, await _workbench(ctx) if reads_workbench else None)

        async def landed() -> bool:
            """Whether the destination holds a record of this write (a replay after a restart): a read tool never has one; a
            write tool without a `replay` probe, or whose state is unreadable, is taken to have one (the body answers)."""
            if not is_write:
                return False
            if replay is None:
                return True
            try:
                return bool(await asyncio.to_thread(replay, action, ctx))
            except Exception:       # unreadable state: the body answers
                return True
        before = await _refused_before(ctx, name, call)
        if before >= CALL_REPEATS - 1 and not await landed():
            reason = repeated_call_reason(name, before, reads_workbench)
            return await _emitted(ctx, name, _counted(turn, name, _refusal(reason), _step(ctx)), REPEATED_CALL, json.loads(reason)["reason"],
                                  call=call)
        if turn.calls >= limit:
            if not await landed():
                reason = STOP_REASON if turn.calls >= CALLS_STOP else BUDGET_REASON
                return await _emitted(ctx, name, _counted(turn, name, _refusal(reason), _step(ctx)), LIMIT_CODE, reason)   # no `call`: not judged
            turn.ran.add(operation)
            return await _emitted(ctx, name, await inner(action, ctx), call=call)
        key = None
        if once is not None:
            try:
                key = once(action)
            except Exception:
                _log.warning("once-per-turn key unavailable for %s", name, exc_info=True)
        if key is None:
            return await _emitted(ctx, name, await _call(turn, name, operation, None, inner, unchanged, action, ctx), call=call)
        async with turn.lock:   # two replace-one-thing writes of a turn never race past each other
            outcome = await _call(turn, name, operation, key, inner, unchanged, action, ctx)
        return await _emitted(ctx, name, outcome, call=call)

    updates: dict[str, Any] = {"fn": fn}
    if binding.fixtures:
        updates["fixtures"] = tuple(_rebound(f, inner, fn) for f in binding.fixtures)
    return binding.model_copy(update=updates)


def _rebound(fixture: Any, inner: Callable, fn: Callable) -> Any:
    """A lost-response fixture binds the exact registered callback: the wrapper is now that callback."""
    if dataclasses.is_dataclass(fixture) and getattr(fixture, "callback", None) is inner:
        return dataclasses.replace(fixture, callback=fn)
    return fixture


async def _call(turn: _Turn, name, operation, key, inner, unchanged, action, ctx) -> ToolOutcome:
    turn.calls += 1     # every call that reaches the body's door counts, whatever it answers
    n = turn.calls
    if key is not None and turn.done.get(key, operation) != operation:
        # not applied, and the result says so: a second write of this kind did not land
        outcome = _counted(turn, name, ToolOutcome.success(model_result=json.dumps({
            "applied": False, "already_done": True, "reason": f"{ALREADY}: {name}; this call was not applied"})), _step(ctx))
    else:
        same = None
        if unchanged is not None:
            try:
                same = await asyncio.to_thread(unchanged, action, ctx)
            except Exception:       # unreadable state is the body's to report
                same = None
        if same:
            outcome = ToolOutcome.success(model_result=same)
        else:
            turn.ran.add(operation)
            outcome = await inner(action, ctx)
            if not isinstance(outcome, ToolOutcome):
                return outcome
            if key is not None and outcome.kind.value == _SUCCESS and refused_reason(outcome) is None:
                turn.done[key] = operation
            outcome = _counted(turn, name, outcome, _step(ctx))
    if n >= CALLS_WARN and not turn.warned and name not in _FOLDED:
        warned = _with(outcome, "turn_note", WARNING)
        if warned is not outcome:       # only a result that could carry the note counts as warned
            turn.warned, outcome = True, warned
    return outcome


def _identity(name: str, action, workbench: str | None = None) -> str | None:
    """The exact call's identity (`brain.attempts.call_hash`), or None when its arguments cannot be read. with
    `workbench` (what the workbench holds, for a tool whose result depends on it) the identity is of the arguments and that."""
    from brain.attempts import call_hash
    try:
        args = action.prepared.args
        return call_hash(name, args if workbench is None else {"arguments": args, "workbench": workbench})
    except Exception:   # noqa: BLE001 - no identity: the call is never refused as a repeat
        return None


async def _workbench(ctx) -> str | None:
    """The host's digest of the designer's workbench now (`hosts/agent_folder_read.workbench_digest`), or None without a
    recorder that reads it or when the read fails; the identity is then the arguments' alone, as before."""
    read = getattr(getattr(getattr(ctx, "deps", None), "attempts", None), "workbench", None)
    if not callable(read):
        return None
    try:
        found = await read()
    except Exception:   # noqa: BLE001
        _log.warning("the workbench state was not read", exc_info=True)
        return None
    return found if isinstance(found, str) else None


async def _refused_before(ctx, name: str, call: str | None) -> int:
    """How often the host's record holds this exact call as refused since its tool's last reset; 0 without a recorder that
    counts (outside p12, a test harness) or when it cannot be read: this rule only ever refuses."""
    count = getattr(getattr(getattr(ctx, "deps", None), "attempts", None), "refused_before", None)
    if call is None or not callable(count):
        return 0
    try:
        found = await count(name, call)
    except Exception:   # noqa: BLE001
        _log.warning("repeats of %s not read", name, exc_info=True)
        return 0
    return found if type(found) is int else 0


async def _emitted(ctx, name: str, outcome, code: str | None = None, detail: str = STOP_REASON, *, call: str | None = None):
    """(build list item 2): `outcome`, after handing it to the host's attempts recorder when the run has one
    (`_BoundBrain.attempts`, bound at p12 to this run's own workspace; `agentogami/hosts/attempts.py` keeps the record). Emit, not
    store: the guard says what it saw (the tool, a refusal's stable code from the result's structure, `brain.attempts.
    refusal_parts`, and its words as the raw detail, or None for a success) and the host decides what is kept. A refusal whose
    result names its trial receipt is not handed on (the receipt is that try's record). Never changes the outcome."""
    record = getattr(getattr(ctx, "deps", None), "attempts", None)
    if not callable(record) or not isinstance(outcome, ToolOutcome):
        return outcome
    from brain.attempts import names_receipt, refusal_parts
    same = {} if call is None else {"call": call}   # The exact call's identity, so its repeats are counted across turns
    try:
        if code is not None:
            await record(name, code, detail, **same)
        elif refused_reason(outcome) is not None:
            if not names_receipt(outcome.model_result):
                await record(name, *refusal_parts(outcome.model_result), **same)
            elif call is not None:
                # A try's receipt is its attempt, but the exact call is still counted (the live uc08 loop: tries were never
                # counted, so the same refused try was sent round after round); the host keeps the row out of the groups
                await record(name, *refusal_parts(outcome.model_result), receipt=True, **same)
        elif outcome.kind.value == _SUCCESS:
            await record(name, None, **same)
    except Exception:   # noqa: BLE001 - a record of an outcome already decided: logged, never the call's answer
        _log.warning("attempt of %s not handed on", name, exc_info=True)
    return outcome


def _counted(turn: _Turn, name: str, outcome: ToolOutcome, step: int | None = None) -> ToolOutcome:
    """G4: the second time one tool is refused for one reason in a turn, the repeat is named with it. W3: the refusals of one model
    response (`step`, the host's numbering) are one, so parallel identical calls are never each other's repeat; with no step
    (a run the host does not number) each refusal counts, as before."""
    reason = refused_reason(outcome)
    if reason is None:
        return outcome
    steps = turn.refused.setdefault((name, reason), set())
    steps.add(step if type(step) is int else object())
    if len(steps) < 2:
        return outcome
    return _with(outcome, "repeated", (
        f"{REPEATED}: {name}: {reason[:300]}; refused more than once this turn for the same reason, so a call that leaves "
        f"what it names unchanged gets the same answer; the answer changes only when that changes: other arguments, a new "
        f"build, new client material (a document or a source), or a change the client makes on a connection card"))


def _step(ctx) -> int | None:
    """W3: the model response this call came from, as the host's recorder knows it (`hosts/attempts.step_of`), or None."""
    read = getattr(getattr(getattr(ctx, "deps", None), "attempts", None), "step", None)
    try:
        found = read() if callable(read) else None
    except Exception:   # noqa: BLE001 - unknown: counted as before
        return None
    return found if type(found) is int else None
