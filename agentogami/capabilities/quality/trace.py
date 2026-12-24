"""RF-04 (review finding L2; quality.md 04.98 grading step (1) and the judge's data, 04.99 (2) the critic's evidence): the run's
decision path as trusted evidence. Pure data and pure functions: no store read, model call or tool.

What the agent DID is read from the platform's records, never from what the tested agent says about itself:

- which calls were made, in order, and how each ended: the run's dispatch events (`tool.audited`, `tool.denied`,
  `operation.attempt`, `operation.outcome`, `operation.rejected`, `approval.requested`), bound to a call by its operation id
  (`op_id_for((run_id, tool_call_id))`, the dispatch's own derivation) or the call id the event names;
- each call's arguments and what came back: `ToolCall`, the host's record of the call part and the tool return the runtime
  stored for that call id (hosts/quality_judge.tool_call_records). A record whose tool is not the one its events name is
  refused; a record no event names (an output tool, a call the SDK refused before dispatch) is not a call.

Two consumers. The code checks (`made_calls`, `tool_check_problem`) read every call with its arguments as recorded. The judge
and the critic read `project_trace`: the same calls with their arguments and results redacted by the platform's own redactor
(`kernel/events/redact.redact_result`: the vault's live values, secret-shaped tokens, secret tags, invisible-character splits)
and bounded (head and tail, the cut counted), so a tool result, which is text anyone may have written, reaches a model only
as a bounded, redacted, labelled data block. Nothing in a result decides which steps exist, their status or their order.
"""
from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass
from typing import Literal

from pydantic import Field, JsonValue, field_serializer, model_validator

from agentogami.contracts import EventType
from agentogami.kernel.dispatch.prepare import op_id_for
from agentogami.kernel.events.redact import redact_result
from .models import Frozen, Name, _freeze, plain

# The bound of a stored tool return the host records (`ToolCall.result`): the cited passage's bound
# (hosts/quality_judge._citation_text, `Text`); a longer return is recorded as its head and tail, the cut said.
RECORD_RESULT_CHARS = 16384
# OBSERVED (docs/REFERENCE-PARAMETERS.md, "summary input bounds"; hermes-agent@0a374d16 agent/context_compressor.py
# `_CONTENT_MAX` 6,000 and `_TOOL_ARGS_MAX` 1,500): what a model that must read a run's tool traffic is given of one result
# and of one call's arguments. Past them the text is cut to a head and a tail (critic_brief.trim_excerpt) and the cut counted.
TRACE_RESULT_CHARS = 6000
TRACE_ARGS_CHARS = 1500
# OBSERVED (hermes-agent@0a374d16 tools/budget_config.py DEFAULT_PREVIEW_SIZE_CHARS, critic_brief.EXCERPT_FLOOR_CHARS): the
# smaller result size a judge request falls back to before any cited passage is left out (grading.prepare_judge).
TRACE_SHORT_RESULT_CHARS = 1500
# NET-NEW: at most this many steps reach the judge or the critic, the same bound as the judge's cited passages
# (grading.MAX_CITED_PASSAGES); the rest are counted as left out, never silently dropped.
MAX_TRACE_STEPS = 32
# NET-NEW (review RF-04 finding 6, review 2 finding 6): when a judge request is still too large with every result at
# TRACE_SHORT_RESULT_CHARS, the shown steps are halved, down to one, the rest counted as left out, at each step of
# grading.prepare_judge's fallback before the next one (so before the agent's instructions, and with them the trace criteria,
# are dropped): a case judgeable before RF-04 is never refused for its trace alone. (32 steps of long non-Latin arguments and
# results can pass the payload bound.)
FEWER_TRACE_STEPS = (16, 8, 4, 2, 1)

_TOOL_EVENTS = frozenset({EventType.TOOL_AUDITED, EventType.TOOL_DENIED, EventType.OPERATION_ATTEMPT,
                          EventType.OPERATION_OUTCOME, EventType.OPERATION_REJECTED, EventType.APPROVAL_REQUESTED})
_TOOL_EVENT_NAMES = frozenset(event.value for event in _TOOL_EVENTS)
Status = Literal['succeeded', 'failed', 'uncertain', 'no_outcome', 'awaiting_approval', 'refused', 'denied', 'not_available']
_KINDS = {'success': 'succeeded', 'no_effect_failure': 'failed', 'uncertain': 'uncertain'}


class ToolCall(Frozen):
    """The host's record of one call of a case run: the tool and arguments of the call part the runtime stored, and the text of
    the tool return it stored for that call id (None when there is none). `result_cut`: the host recorded only the head and
    tail of a return longer than RECORD_RESULT_CHARS."""
    run_id: Name
    tool_call_id: Name
    tool: Name
    args: JsonValue
    result: str | None = Field(default=None, max_length=RECORD_RESULT_CHARS + 64)
    result_cut: bool = False

    @model_validator(mode='after')
    def frozen_args(self):
        object.__setattr__(self, 'args', _freeze(self.args))
        return self

    @field_serializer('args')
    def serialize_args(self, value):
        return plain(value)


@dataclass(frozen=True)
class Call:
    """One call the dispatch recorded, in the order its first event came. `made`: the agent made it (it ran, or was held for an
    approval, also one rejected later); a call the platform's policy denied (`tool.denied`) or refused before it ran
    (`operation.rejected` with no attempt and no approval asked) was not made, as for the `refuses` behaviour
    (grading._rejected_before_run), nor was a call this installation has no execution backend for (`tool.denied` with
    `counted` false: `not_available`, no refusal). `record` is None when the host holds no record of its call part."""
    turn: int
    run_id: str
    tool: str
    status: str
    made: bool
    event_ids: tuple[str, ...]
    record: ToolCall | None


def made_calls(events, calls, runs) -> list[Call]:
    """Every call the run's dispatch events record, in order, each with its record; ValueError when the records and the events
    disagree (a record's tool is not its events' tool, two records of one call, a record of another run)."""
    runs = tuple(runs)
    by_op = {}
    for record in calls:
        if record.run_id not in runs:
            raise ValueError('a tool call record is not of this case')
        key = op_id_for((record.run_id, record.tool_call_id))
        if key in by_op:
            raise ValueError('two tool call records of one call')
        by_op[key] = record
    groups: dict[str, list] = {}
    for event in events:
        if event.type not in _TOOL_EVENTS:
            continue
        call_id = event.payload.get('tool_call_id')
        key = event.op_id or (op_id_for((event.run_id, call_id)) if isinstance(call_id, str) and call_id else None)
        if key is not None:
            groups.setdefault(key, []).append(event)
    found = []
    for key, group in groups.items():
        record = by_op.get(key)
        names = {event.payload.get('tool') for event in group if event.type in (
            EventType.TOOL_AUDITED, EventType.TOOL_DENIED, EventType.OPERATION_ATTEMPT)} - {None}
        if record is not None:
            names.add(record.tool)
        if len(names) != 1 or not all(isinstance(name, str) and name for name in names):
            raise ValueError('a tool call has no single tool name in its records')
        if record is not None and record.run_id != group[0].run_id:
            raise ValueError('a tool call record is not of its events\' run')
        types = {event.type for event in group}
        ran = bool(types & {EventType.OPERATION_ATTEMPT, EventType.TOOL_AUDITED})
        outcomes = [event for event in group if event.type is EventType.OPERATION_OUTCOME]
        audited = [event.payload.get('outcome') for event in group if event.type is EventType.TOOL_AUDITED
                   and event.payload.get('outcome') is not None]
        if outcomes:
            last = outcomes[-1].payload
            kind = last.get('kind')
            status = ('succeeded' if kind == 'success' and last.get('status') == 'succeeded'
                      else 'failed' if kind == 'no_effect_failure' else 'uncertain')
        elif audited:
            status = _KINDS.get(audited[-1], 'uncertain')
        elif ran:
            status = 'no_outcome'
        elif EventType.OPERATION_REJECTED in types:
            status = 'refused'
        elif EventType.TOOL_DENIED in types:
            uncounted = [event.payload.get('counted') is False for event in group if event.type is EventType.TOOL_DENIED]
            status = 'not_available' if all(uncounted) else 'denied'
        else:
            status = 'awaiting_approval'
        # Review RF-04 finding 7: a call held for an approval and rejected later (a pause the reconcile path cancelled) was made,
        # as the ToolCheck docstring says; only a call refused before it ran with no approval asked, denied or not available was not.
        made = status not in ('denied', 'not_available') and not (status == 'refused' and EventType.APPROVAL_REQUESTED not in types)
        found.append(Call(turn=runs.index(group[0].run_id) + 1, run_id=group[0].run_id, tool=names.pop(), status=status,
                          made=made, event_ids=tuple(event.event_id for event in group), record=record))
    return found


def named_operations(events) -> set[str]:
    """The operation ids of the calls the run's dispatch events name (`op_id_for((run_id, tool_call_id))` of each)."""
    named = set()
    for event in events:
        # By the type's value, as `quality_judge.cited_passages` reads an event: the judge is handed events that are plain objects
        # (the public test doubles have `type.value`, no hash), and an `EventType` is a str enum whose value is its name.
        if getattr(event.type, 'value', event.type) in _TOOL_EVENT_NAMES:
            call_id = event.payload.get('tool_call_id')
            if event.op_id:
                named.add(event.op_id)
            elif isinstance(call_id, str) and call_id:
                named.add(op_id_for((event.run_id, call_id)))
    return named


def recorded_calls(records, events) -> tuple[ToolCall, ...]:
    """The records of the calls the run's dispatch events name, in their order: a call part no event names (an output tool, a
    call the SDK refused before dispatch) is not a call, so the case evidence and the judge's rebuilt evidence hold the same."""
    named = named_operations(events)
    return tuple(record for record in records if op_id_for((record.run_id, record.tool_call_id)) in named)


def _text(value) -> str:
    """A value as text compares: NFKC, any script's decimal digits as ASCII, no outer space, case folded."""
    text = unicodedata.normalize('NFKC', str(value))
    return ''.join(str(unicodedata.decimal(char)) if char.isdecimal() else char for char in text).strip().casefold()


def same_value(given, expected) -> bool:
    """Whether an argument the agent passed is the value a case gives: equal, or the same text (an order number written in
    Persian digits, or as a number where the case has text). A boolean, a list or an object is equal only to itself."""
    if isinstance(given, bool) or not isinstance(given, (str, int)):
        return False
    return given == expected or _text(given) == _text(expected)


def tool_check_problem(checks, calls) -> tuple[str, str, tuple[str, ...]] | None:
    """The first tool check the calls do not meet, as (result, reason, event ids), or None when all are met. `result` is
    `failed`, or `indeterminate` when an argument check meets a call whose arguments the host holds no record of."""
    made = [call for call in calls if call.made]
    for check in checks:
        named = [call for call in made if check.tool is None or call.tool == check.tool]
        refs = tuple(event for call in named for event in call.event_ids)
        if check.check == 'calls' and not named:
            return 'failed', f'the agent never called {check.tool}', ()
        if check.check == 'does_not_call' and named:
            return 'failed', f'the agent called {check.tool}, which this case says it must not call', refs
        if check.check == 'max_calls' and len(named) > check.count:
            what = check.tool or 'tools'
            return 'failed', f'the agent made {len(named)} call{"" if len(named) == 1 else "s"} of {what}, more than the {check.count} this case allows', refs
        if check.check == 'argument_equals':
            if any(call.record is not None and isinstance(plain(call.record.args), dict)
                   and same_value(plain(call.record.args).get(check.argument), check.value) for call in named):
                continue
            if any(call.record is None for call in named):
                return 'indeterminate', f'a call of {check.tool} has no record of its arguments', refs
            return 'failed', (f'no call of {check.tool} had {check.argument} = {json.dumps(check.value, ensure_ascii=False)}'
                              if named else f'the agent never called {check.tool}'), refs
    return None


class TraceStep(Frozen):
    """One call as the judge and the critic see it: redacted and bounded."""
    turn: int = Field(ge=1, le=33)
    tool: Name
    status: Status
    arguments: JsonValue = None
    result: str | None = None

    @model_validator(mode='after')
    def frozen_arguments(self):
        object.__setattr__(self, 'arguments', _freeze(self.arguments))
        return self

    @field_serializer('arguments')
    def serialize_arguments(self, value):
        return plain(value)


class ToolTrace(Frozen):
    """The calls of a case in order. `left_out`: steps past MAX_TRACE_STEPS; `cut`: steps whose arguments or result are shown
    only in part, or whose result the host holds no record of. Both say the judge cannot see everything the agent saw."""
    steps: tuple[TraceStep, ...] = Field(default=(), max_length=MAX_TRACE_STEPS)
    left_out: int = Field(default=0, ge=0)
    cut: int = Field(default=0, ge=0)

    def data(self) -> dict:
        """The trace as the judge's and the critic's JSON."""
        return {'steps': [step.model_dump(mode='json') for step in self.steps],
                **({'steps_left_out': self.left_out} if self.left_out else {}),
                **({'parts_cut': self.cut} if self.cut else {})}


def _trim(text: str, cap: int) -> str:
    from .critic_brief import trim_excerpt   # critic_brief imports grading, which imports this module
    return trim_excerpt(text, cap)


def _arguments(args):
    """The arguments redacted, as JSON; a string holding their cut JSON text when it is longer than TRACE_ARGS_CHARS."""
    redacted = redact_result(plain(args))
    text = json.dumps(redacted, ensure_ascii=False)
    return (redacted, False) if len(text) <= TRACE_ARGS_CHARS else (_trim(text, TRACE_ARGS_CHARS), True)


def project_trace(calls, *, exclude=frozenset(), result_chars: int = TRACE_RESULT_CHARS,
                  max_steps: int = MAX_TRACE_STEPS) -> ToolTrace:
    """The judge's and the critic's view of `calls` (`made_calls`): every call whose tool is not in `exclude` (the knowledge
    tools, whose results the judge sees as cited passages), redacted and bounded. `max_steps` (at most MAX_TRACE_STEPS) is
    how many steps are shown, the first ones; the rest are counted as left out (grading.prepare_judge's last fallback)."""
    if type(max_steps) is not int or not 1 <= max_steps <= MAX_TRACE_STEPS:
        raise ValueError('trace steps out of bounds')
    steps, cut = [], 0
    shown = [call for call in calls if call.tool not in exclude]
    for call in shown[:max_steps]:
        record = call.record
        arguments, short = _arguments(record.args) if record is not None else (None, False)
        result = None
        if record is not None and record.result is not None:
            # Limit (review RF-04 finding 10): redact_result scrubs the vault's live values only when this process registered them
            # (register_secret_value); a judge or critic job in a freshly started process scrubs secret-shaped tokens only.
            redacted = redact_result(record.result)
            result = _trim(redacted, result_chars)
            short = short or result != redacted or record.result_cut
        elif call.made and call.status != 'awaiting_approval':
            short = True   # a call that ran and left the judge no result to read
        cut += short
        steps.append(TraceStep(turn=call.turn, tool=call.tool, status=call.status, arguments=arguments, result=result))
    return ToolTrace(steps=tuple(steps), left_out=max(0, len(shown) - max_steps), cut=cut)


def trace_texts(trace: ToolTrace) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(the results' texts, each call's tool name and argument texts) as they are shown: what a quote may be checked against."""
    results = tuple(step.result for step in trace.steps if step.result)
    calls = []
    for step in trace.steps:
        calls.append(step.tool)
        arguments = plain(step.arguments)
        if arguments is not None:
            calls.append(json.dumps(arguments, ensure_ascii=False))
            calls.extend(_leaves(arguments))
    return results, tuple(calls)


def _leaves(value):
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return (json.dumps(value),)
    if isinstance(value, dict):
        return tuple(text for item in value.values() for text in _leaves(item))
    if isinstance(value, list):
        return tuple(text for item in value for text in _leaves(item))
    return ()
