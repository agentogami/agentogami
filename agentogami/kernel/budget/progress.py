"""The no-progress guard's rules (work item 02.62; 's clause; gateway-budget.md section 4
`budget.check_progress`; design section 7.1, the stopping rule, and section 7.6, `limit_reached(no_progress)`).

`Budget.check_progress`, `Budget.record_results` and `Budget.reset_progress` (brake.py) keep the history on
the root-run row and decide with these functions; this module holds no state and reads no store.

- The call fingerprint is the tool name and its args with keys sorted, nested keys included, as sha256 hex
  (`call_fingerprint`). The history keeps it, marked when the tool polls (`ProgressCall.key`), with the
  result fingerprint, `PENDING` until the call has run.
- The result fingerprint is the result as it is (`result_fingerprint`), except that a code-execution (EXECUTE)
  call's JSON result first loses Hermes's metadata, `duration_seconds` and `kernel.execution_count`, and
  our receipt's per-call ids, `op_id`, `journal_ref` and each scratch file's blob name (H1-04).
  A write that changed no bytes (`changed=False`) is one result whatever its text. A result dispatch spilled
  to an artifact (02.75) reaches the guard as the `<persisted-output>` block the model got, which names a new
  artifact on every spill: it is fingerprinted by the content's sha256 in its header alone, so the same raw
  result repeats and a different one does not.
- A repeat is the call, or the cycle of 2 to `MAX_CYCLE_PERIOD` calls, at the tail of the run's calls,
  counted in laps with the current call as the last. At `NOTICE_AT` laps the call gets ONE notice for the
  streak (on the calls alone; a broken streak re-arms it). At `STOP_AT` laps it is stopped before it runs,
  if the results of those laps repeated too (each position of the cycle had one result, none pending);
  the call never runs and gets `ProgressStop.result_text` instead. The stop tries every period that reached
  `STOP_AT` laps, not only the one the notice names, so X->r1, X->r2, X->r1, ... stops as a cycle of 2, as in
  Hermes, which pairs each call with its result. A repeat whose tail is made only of polling calls never
  counts.
- The history keeps the last `HISTORY` (20) pairs: a period-4 cycle needs 19 before its 5th lap's last call
  (the manager's cap for 02.62). `record_results` fills the pending entries; a write that changed bytes
  (`changed=True`) is progress and clears the history.

Left out of Hermes's controller, on purpose: its per-turn loop caps (web searches, subagents), its failure
counters (exact-args and same-tool failures), its byte-identical result stubs and persisted-result
references, its multimodal results, and its configuration (the guard is always on). Its notice also
waits for equal results; ours counts the calls alone (REFERENCE-PARAMETERS section 4), and only the
stop needs the results.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from agentogami.contracts import LimitReached, LimitReason

# The notice comes at the 3rd lap: hermes-agent@0a374d167 agent/tool_guardrails.py
# STALL_GUARD_IDENTICAL_CALL_THRESHOLD (L38), legacy agentogami/config.py NO_PROGRESS_NOTICE_AT (L145-154),
# opencode@aec0b9a packages/opencode/src/session/processor.ts DOOM_LOOP_THRESHOLD (L29);
# REFERENCE-PARAMETERS section 1, OBSERVED.
NOTICE_AT: Final = 3
# The stop comes at the 5th lap: hermes-agent@0a374d167 agent/tool_guardrails.py
# ToolCallGuardrailConfig.no_progress_block_after (L129), legacy NO_PROGRESS_TRIP_AT; REFERENCE-PARAMETERS
# section 1, OBSERVED.
STOP_AT: Final = 5
# The longest cycle counted: hermes-agent@0a374d167 agent/tool_guardrails.py _STALL_GUARD_MAX_CYCLE_PERIOD
# (L45); ("A<->B cycles of period 2-4").
MAX_CYCLE_PERIOD: Final = 4
# The pairs the root-run row keeps: a period-4 cycle to its 5th lap (the manager, 2026-10-12, for 02.62;
# gateway-budget.md section 4). Hermes keeps 64 (`_STALL_GUARD_CYCLE_HISTORY` L47), legacy agentogami 512.
HISTORY: Final = MAX_CYCLE_PERIOD * STOP_AT
# The result of a call that has not run yet (NET-NEW: the history lives in the row, between transactions).
PENDING: Final = "pending"
# The mark on the key of a call whose tool polls (`ToolSpec.polling`; NET-NEW: the row stores strings).
POLLING: Final = "polling:"


# Ported from hermes-agent@0a374d167 agent/tool_guardrails.py:_canonical_json (L207-208).
def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


# Ported from hermes-agent@0a374d167 agent/tool_guardrails.py:canonical_tool_args (L211-215).
def canonical_tool_args(args: Mapping[str, Any]) -> str:
    """Return sorted compact JSON for parsed tool arguments."""
    if not isinstance(args, Mapping):
        raise TypeError(f"tool args must be a mapping, got {type(args).__name__}")
    return _canonical_json(args)


# Ported from hermes-agent@0a374d167 agent/tool_guardrails.py:_sha256 (L657-660).
def _sha256(value: str) -> str:
    # surrogatepass: web-scraped results can carry unpaired UTF-16 surrogates; a
    # strict encode would raise and take down the conversation loop.
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


# The header of the block dispatch gives the model for a result it spilled to an artifact (`dispatch/spill.py:
# persisted_block`, 02.75; Hermes's `<persisted-output>`, tools/tool_result_storage.py L21-22 and L264-279): the
# tag, then a few lines, one of them `sha256: <hex>`, the stored content's hash. Budget sits below dispatch and
# cannot import it (`.importlinter` kernel-layers), so the format is restated here, and a test builds a real
# block to keep the two equal (tests/kernel/dispatch/test_spill.py).
# NET-NEW: Hermes fingerprints the raw result before it persists it (agent/tool_executor.py L1083-1086
# against L1113), which dispatch's presentation, run before runtime's checkpoint, takes from us.
_PERSISTED_OUTPUT = re.compile(r"\A<persisted-output>\n(?:[^\n]*\n){0,3}?sha256: ([0-9a-f]{64})$", re.MULTILINE)


# Ported from hermes-agent@0a374d167 utils.py:safe_json_loads (L589-594).
def safe_json_loads(text: str, default: Any = None) -> Any:
    """Parse JSON, returning *default* on any parse error."""
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError, ValueError):
        return default


def call_fingerprint(tool: str, args: Mapping[str, Any]) -> str:
    """The call's fingerprint: sha256 hex of the tool name and its canonical args (keys sorted,
    nested keys included). It shows no argument value."""
    # Pattern from hermes-agent@0a374d167 agent/tool_guardrails.py:ToolCallSignature.from_call (L173-174),
    # with changes: one string, not a (tool name, args hash) pair, because the row stores strings.
    return _sha256(_canonical_json([tool, canonical_tool_args(args)]))


# Ported from hermes-agent@0a374d167 agent/tool_guardrails.py:_without_execute_code_metadata (L604-617).
# execute_code reports per-call kernel bookkeeping — a running `kernel.execution_count` and wall-clock
# `duration_seconds` — that changes on every invocation even when the code did the same thing. Hashed
# as-is, every replay of an identical empty probe looks new and the identical-call streak never forms
# (a model re-ran one empty execute_code call 147 times unflagged). Only these known locations in
# execute_code's own result shape are dropped: for any other tool the same key names can be real output.
def _without_execute_code_metadata(parsed: Any) -> Any:
    if not isinstance(parsed, dict):
        return parsed
    # NET-NEW (H1-04): our sandbox receipt (`ExecResult`) carries ids that are new on every call, the admitted
    # `op_id`, the `journal_ref` and each scratch file's random blob name (`ref.name`), where Hermes's result carries
    # a clock and a counter. They are bookkeeping, as Hermes's two are: the same command with the same output must
    # hash the same, or the stop can never fire. The exit code, the output and a scratch file's path, bytes and size
    # stay in the hash.
    cleaned = {k: v for k, v in parsed.items() if k not in ("duration_seconds", "op_id", "journal_ref")}
    kernel = cleaned.get("kernel")
    if isinstance(kernel, dict):
        cleaned["kernel"] = {k: v for k, v in kernel.items() if k != "execution_count"}
    scratch = cleaned.get("scratch_files")
    if isinstance(scratch, list):
        cleaned["scratch_files"] = [_without_blob_name(item) for item in scratch]
    return cleaned


def _without_blob_name(item: Any) -> Any:
    ref = item.get("ref") if isinstance(item, dict) else None
    if not isinstance(ref, dict):
        return item
    return {**item, "ref": {k: v for k, v in ref.items() if k != "name"}}


def result_fingerprint(result: str | None, changed: bool | None = None, *, execute: bool = False) -> str:
    """The result's fingerprint, sha256 hex: a JSON result in canonical JSON, a code-execution
    call's (`execute`) without Hermes's metadata first; any other text as it is. A write that changed no
    bytes (`changed=False`) is the one fingerprint of "unchanged", whatever its text. A `<persisted-output>`
    block (a result dispatch spilled) is its content's sha256 from the block's header, and nothing else of it:
    not the artifact ID, new on every spill, nor the preview. It is the hash the same text has unspilled, when
    the text is not JSON. (A spilled code-execution result is therefore not cleaned: the block holds no
    content to clean.)"""
    if changed is False:
        # Ported from openclaw@c074824a2 src/agents/tool-loop-detection.ts:hashToolOutcome (L368-369) and
        # src/agents/tool-loop-write-outcome.ts:isWriteNoProgressOutcome (`details.changed === false`).
        return _sha256(_canonical_json({"status": "unchanged"}))
    spilled = _PERSISTED_OUTPUT.match(result or "")
    if spilled is not None:  # a spilled result, by its content (the module docstring)
        return spilled.group(1)
    # Ported from hermes-agent@0a374d167 agent/tool_guardrails.py:_result_hash (L620-626), with changes: a
    # code-execution call is told by its `execute` flag (the tool's effect class), not by the tool name
    # "execute_code".
    parsed = safe_json_loads(result or "")
    if parsed is None:
        return _sha256(result or "")
    if execute:
        parsed = _without_execute_code_metadata(parsed)
    return _sha256(_canonical_json(parsed))


@dataclass(frozen=True)
class ProgressCall:
    """A tool call the frontier is about to run: its tool's name, its parsed args (a mapping, kept as
    canonical JSON in its fingerprint), whether the tool polls (`ToolSpec.polling`) and whether it executes
    code (`execute`). The caller sets `execute` from `ToolSpec.effect is EffectClass.EXECUTE`, as it sets
    `polling` from `ToolSpec.polling`. A code-execution call's result is cleaned before the stop compares
    it; `execute` is no part of the call's key."""

    tool: str
    args: Mapping[str, Any]
    polling: bool = False
    execute: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.tool, str):
            raise TypeError(f"a call's tool is a name, not {self.tool!r}")
        if not self.tool.strip():
            raise ValueError("a call names its tool")
        canonical_tool_args(self.args)
        if not isinstance(self.polling, bool):
            raise TypeError(f"`polling` is a bool, not {self.polling!r}")
        if not isinstance(self.execute, bool):
            raise TypeError(f"`execute` is a bool, not {self.execute!r}")

    @property
    def args_hash(self) -> str:
        """sha256 hex of the canonical args (Hermes `ToolCallSignature.args_hash`)."""
        return _sha256(canonical_tool_args(self.args))

    @property
    def fingerprint(self) -> str:
        return call_fingerprint(self.tool, self.args)

    @property
    def key(self) -> str:
        """The call's entry in the history: its fingerprint, marked `POLLING` when its tool polls."""
        return f"{POLLING}{self.fingerprint}" if self.polling else self.fingerprint


@dataclass(frozen=True)
class ProgressResult:
    """A call that ran, its result as the model sees it, and, for a write, whether it changed bytes
    (`None` for a call that writes nothing)."""

    call: ProgressCall
    result: str | None
    changed: bool | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.call, ProgressCall):
            raise TypeError(f"a result is a ProgressCall's, not {self.call!r}")
        if self.changed is not None and not isinstance(self.changed, bool):
            raise TypeError(f"`changed` is a bool or None, not {self.changed!r}")

    @property
    def fingerprint(self) -> str:
        return result_fingerprint(self.result, self.changed, execute=self.call.execute)


@dataclass(frozen=True)
class ProgressOk:
    """The call runs; no notice is due."""


@dataclass(frozen=True)
class ProgressNotice:
    """The call runs, and the model gets this one notice for the streak (one status line, P-GB2): the
    tool, the cycle's period (1 for one call), the laps so far and the text."""

    tool: str
    period: int
    laps: int
    message: str


# Ported from hermes-agent@0a374d167 agent/tool_guardrails.py:_DECISION_MESSAGES (L246-284), the two halt
# codes of its stall guard; "{count}" is the laps that ran.
_DECISION_MESSAGES: Final[dict[str, str]] = {
    "identical_call_streak_halt": (
        "Stopped {tool_name}: the same call with identical arguments returned the same result "
        "{count} times in a row. Stop repeating it unchanged; use the result already provided or change strategy."
    ),
    "identical_cycle_halt": (
        "Stopped {tool_name}: the same repeating cycle of tool calls (period {period}) with identical "
        "arguments and identical results has run {count} times. Repeating the batch unchanged is not "
        "progress; use the results already provided or change strategy."
    ),
}

# Ported from hermes-agent@0a374d167 agent/tool_guardrails.py:_IDENTICAL_CALL_NOTICE and
# _IDENTICAL_CYCLE_NOTICE (L286-298), with changes: named a no-progress notice (legacy agentogami/budget.py
# L429), on the calls alone (no result claim), and saying what happens at the stop (REFERENCE-PARAMETERS
# section 4).
_CALL_NOTICE: Final = (
    "[no-progress notice: this is the {ordinal} consecutive identical call to {tool_name} with identical "
    "arguments. Do not repeat it — change arguments, use a different tool, or proceed with what you have. "
    "At {stop_at} repeats with the same result, the call is not run and the run stops.]"
)
_CYCLE_NOTICE: Final = (
    "[no-progress notice: the last {count} rounds repeated the same cycle of {period} tool calls (ending "
    "with {tool_name}) with identical arguments. Do not repeat the batch — change arguments, use a "
    "different tool, or proceed with what you have. At {stop_at} rounds with the same results, the call is "
    "not run and the run stops.]"
)


@dataclass(frozen=True)
class ProgressStop:
    """The call does not run: its 5th lap with repeated results. It gets `result_text` instead (Hermes's
    synthetic tool result), and the run ends `limit_reached(no_progress)` (`stop()`). `laps` counts this
    call; the text counts the laps that ran."""

    tool: str
    args_hash: str
    period: int
    laps: int

    @property
    def code(self) -> str:
        return "identical_call_streak_halt" if self.period == 1 else "identical_cycle_halt"

    @property
    def message(self) -> str:
        return _DECISION_MESSAGES[self.code].format(tool_name=self.tool, count=self.laps - 1, period=self.period)

    def to_metadata(self) -> dict[str, Any]:
        """Hermes `ToolGuardrailDecision.to_metadata` (L200-204) of a halt: the args only as a hash."""
        return {
            "action": "halt", "code": self.code, "message": self.message, "tool_name": self.tool,
            "count": self.laps - 1, "signature": {"tool_name": self.tool, "args_hash": self.args_hash},
        }

    @property
    def result_text(self) -> str:
        return synthetic_result(self)

    def stop(self) -> LimitReached:
        """The kernel stop the caller raises: the run ends `limit_reached(no_progress)` (design section 7.6)."""
        return LimitReached(LimitReason.NO_PROGRESS)


# Ported from hermes-agent@0a374d167 agent/tool_guardrails.py:toolguard_synthetic_result (L564-566).
def synthetic_result(decision: ProgressStop) -> str:
    """Build a synthetic role=tool content string for a blocked tool call."""
    return json.dumps({"error": decision.message, "guardrail": decision.to_metadata()}, ensure_ascii=False)


# Ported from hermes-agent@0a374d167 agent/tool_guardrails.py:_ordinal (L597-598).
def _ordinal(count: int) -> str:
    return f"{count}{'th' if 11 <= count % 100 <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(count % 10, 'th')}"


def repeats(keys: Sequence[str]) -> list[tuple[int, int]]:
    """`(period, laps)` of each call or cycle repeating at the tail of `keys` with at least `NOTICE_AT` laps,
    in period order. Periods 1 to `MAX_CYCLE_PERIOD`; a period whose tail is made only of polling calls is
    skipped."""
    # Ported from hermes-agent@0a374d167 agent/tool_guardrails.py:ToolCallGuardrailController.
    # _detect_identical_cycle (L491-523), with changes: period 1 is counted here too (Hermes counts it in its
    # consecutive streak); the laps compare the calls alone (the stop compares the results, `decide`); and
    # every period that repeats is returned, not the first (Hermes returns the smallest at once).
    found: list[tuple[int, int]] = []
    for period in range(1, MAX_CYCLE_PERIOD + 1):
        if len(keys) < period * NOTICE_AT:
            continue
        laps = 1
        # Count how many consecutive trailing laps equal the final lap.
        while True:
            base = len(keys) - period * (laps + 1)
            if base < 0:
                break
            lap_equal = all(keys[base + i] == keys[len(keys) - period + i] for i in range(period))
            if not lap_equal:
                break
            laps += 1
        if laps >= NOTICE_AT:
            tail = [keys[len(keys) - period + i] for i in range(period)]
            if all(key.startswith(POLLING) for key in tail):
                continue
            found.append((period, laps))
    return found


def _most_laps(found: Sequence[tuple[int, int]]) -> tuple[int, int] | None:
    """The `(period, laps)` with the most laps; a tie keeps the shorter period. Legacy
    agentogami/budget.py:repeat_count (L89-113) keeps the most laps, not Hermes's smallest period: a cycle
    B,A,A,A ends in a 3-lap run of A that would hide its 5th lap."""
    best: tuple[int, int] | None = None
    for period, laps in found:
        if best is None or laps > best[1]:
            best = (period, laps)
    return best


def repeat(keys: Sequence[str]) -> tuple[int, int] | None:
    """`(period, laps)` of the call or cycle repeating at the tail of `keys` with at least `NOTICE_AT`
    laps, else `None`: the period with the most laps, a tie keeping the shorter (`repeats`)."""
    return _most_laps(repeats(keys))


def _results_repeat(history: Sequence[tuple[str, str]], period: int) -> bool:
    """Whether the calls of the last `STOP_AT` laps that ran (all but the current call) had one result at
    each position of the cycle, none of them pending."""
    ran = period * STOP_AT - 1
    if len(history) < ran:
        return False
    span = [result for _, result in history[len(history) - ran:]]
    return all(PENDING not in span[i::period] and len(set(span[i::period])) == 1 for i in range(period))


def decide(history: Sequence[tuple[str, str]], call: ProgressCall) -> ProgressOk | ProgressNotice | ProgressStop:
    """The guard's decision on `call`, with the run's `history` of (call key, result fingerprint) pairs."""
    keys = [key for key, _ in history]
    found = repeats([*keys, call.key])
    # The stop looks at every period that reached `STOP_AT` laps with results repeating at that period, not
    # only at the winner: X->r1, X->r2, X->r1, ... is a 10-lap run of X whose results never repeat at distance
    # 1, and the cycle (X,r1), (X,r2) of period 2 that Hermes halts at its 5th lap (agent/tool_guardrails.py:
    # _detect_identical_cycle L491-523 pairs the signature with the result; the halt is L483-484).
    stopping = _most_laps([(period, laps) for period, laps in found
                           if laps >= STOP_AT and _results_repeat(history, period)])
    if stopping is not None:
        period, laps = stopping
        return ProgressStop(tool=call.tool, args_hash=call.args_hash, period=period, laps=laps)
    winner = _most_laps(found)
    if winner is None:
        return ProgressOk()
    period, laps = winner
    if repeat(keys) is None:  # the streak reached the notice with this call: one notice per streak
        if period == 1:
            message = _CALL_NOTICE.format(ordinal=_ordinal(laps), tool_name=call.tool, stop_at=STOP_AT)
        else:
            message = _CYCLE_NOTICE.format(count=laps, period=period, tool_name=call.tool, stop_at=STOP_AT)
        return ProgressNotice(tool=call.tool, period=period, laps=laps, message=message)
    return ProgressOk()


def appended(history: Sequence[tuple[str, str]], call: ProgressCall) -> list[tuple[str, str]]:
    """`history` with `call` pending at its end, the oldest dropped past `HISTORY`."""
    return [*history, (call.key, PENDING)][-HISTORY:]


def recorded(history: Sequence[tuple[str, str]], results: Sequence[ProgressResult]) -> list[tuple[str, str]]:
    """`history` with each result in order: a write that changed bytes clears it (progress);
    any other result fills the oldest pending entry of its call, and fills nothing when it has none."""
    entries = list(history)
    for result in results:
        if result.changed is True:
            entries = []
            continue
        # Pattern from openclaw@c074824a2 src/agents/tool-loop-detection.ts:recordToolCallOutcome (L736-754:
        # the entry with the same tool and args that has no outcome yet), with changes: oldest first. OpenClaw
        # walks newest first (L736) and tells identical calls apart by `toolCallId` (L744-746); the row keeps
        # no id, and a batch's results arrive in the order of its calls, so the oldest pending entry is the
        # call whose result this is.
        for index, (key, fingerprint) in enumerate(entries):
            if key == result.call.key and fingerprint == PENDING:
                entries[index] = (key, result.fingerprint)
                break
    return entries
