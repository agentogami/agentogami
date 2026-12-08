"""Census helpers for the seam tests (work item 01.11; spec 01 §6 rows 1–2; design §12.5 "Census",
§13.2 A1–A2, I2–I3).

They compare what the probes recorded with what actually happened, and list each mismatch in
words, so a red seam test names its path. Equal totals are not enough (design §12.5): records are
matched one to one. An empty list means the census is clean. Specs 02 and 03 build the real census
in `agentogami/testing/census/` (02.50, 02.70); these helpers serve the probes until then.
"""

from __future__ import annotations

from collections.abc import Sequence

from pydantic_ai.messages import ModelMessage, ModelRequest, ToolReturnPart

from agentogami.testing.fakes.model import RecordedRequest
from agentogami.testing.seams.recorder import (
    CallableRun,
    GuardPass,
    GuardRefusal,
    HookPass,
    HookRefusal,
    ModelRefusal,
    ResponseRefusal,
    SeamRecorder,
)


def model_census(
    recorder: SeamRecorder, sent: Sequence[RecordedRequest], messages: Sequence[ModelMessage] = ()
) -> list[str]:
    """Mismatches on the model path:

    - the requests the model probe recorded and those the fake providers received (00.6's
      `.requests`), in order: each request a provider received must be the one the probe recorded at
      the same position, with the same messages, streamed or not (§6 row 1; I2's model census);
    - each request the model guard refused, since a governed run never asks for another model (G1),
      and each response the dispatch probe refused, since none is rewritten after the model
      returned it (G11); and when `messages`, those of finished runs, include that run, the run
      finished anyway (G10).
    """
    recorded = recorder.of(RecordedRequest)
    mismatches: list[str] = []
    if len(recorded) != len(sent):
        mismatches.append(
            f"the probe recorded {len(recorded)} requests and the provider received {len(sent)}"
        )
    for index, (ours, theirs) in enumerate(zip(recorded, sent)):
        if ours.streamed != theirs.streamed:
            mismatches.append(
                f"request {index}: streamed={ours.streamed} at the probe, {theirs.streamed} at the provider"
            )
        if ours.messages != theirs.messages:
            mismatches.append(
                f"request {index}: the provider received other messages than the probe recorded"
            )
    refusals = recorder.of(ModelRefusal)
    rewrites = recorder.of(ResponseRefusal)
    mismatches += [
        f"the model guard refused a request bound for {refusal.model_name} in run {refusal.run_id}"
        for refusal in refusals
    ]
    mismatches += [f"refused a response in run {rewrite.run_id}: {rewrite.reason}" for rewrite in rewrites]
    finished = _finished_runs(messages)
    mismatches += [
        f"run {refusal.run_id} finished after the model guard refused a request bound for"
        f" {refusal.model_name}"
        for refusal in refusals
        if refusal.run_id in finished
    ]
    mismatches += [
        f"run {rewrite.run_id} finished after a response was refused"
        for rewrite in rewrites
        if rewrite.run_id in finished
    ]
    return mismatches


def tool_census(recorder: SeamRecorder, messages: Sequence[ModelMessage] = ()) -> list[str]:
    """Mismatches on the tool path, in the recorder's order:

    - each callable run has exactly one earlier guard pass, for its own call when the run reported
      its `RunContext`, else for the same tool name; and that pass's token has an earlier hook
      record for the same call (spec 01 §6 row 2; I3's tool census; 01.13). The hook record, the
      guard pass and the run of one call name the same tool;
    - each refusal (`GuardRefusal`), since a governed run never reaches the guard without the
      hook's token; and when `messages`, those of finished runs, include that run, the run
      finished anyway (G10, G11);
    - each `ToolReturnPart` in `messages` has a hook record for its call: a pass, or a refusal when
      the result is a denial (`outcome == 'denied'`, `messages.py:1149`; a denial on resume
      answers a call the hook refused, while a capability answering it inline does not, G3); a
      refusal sent back as a `RetryPromptPart` is not a result. Results of the output tools the
      model probe saw offered are left out: output tools skip every tool hook (§6 row 2; G5, G9).
    """
    mismatches: list[str] = []
    minted: dict[str, HookPass] = {}
    unclaimed: list[GuardPass] = []
    for event in recorder.events:
        if isinstance(event, HookPass):
            minted[event.token] = event
        elif isinstance(event, GuardPass):
            hook = minted.get(event.token)
            if hook is None:
                mismatches.append(
                    f"the guard passed {event.tool_name} (call {event.tool_call_id})"
                    " on a token no hook minted"
                )
            elif hook.tool_name != event.tool_name:
                mismatches.append(
                    f"the guard passed {event.tool_name} (call {event.tool_call_id})"
                    f" on a token the hook minted for {hook.tool_name}"
                )
            elif (hook.run_id, hook.tool_call_id) != (event.run_id, event.tool_call_id):
                mismatches.append(
                    f"the guard passed {event.tool_name} (call {event.tool_call_id})"
                    f" on a token the hook minted for call {hook.tool_call_id} of run {hook.run_id}"
                )
            unclaimed.append(event)
        elif isinstance(event, CallableRun):
            guard = _claim(unclaimed, event)
            if guard is None:
                call = event.tool_call_id if event.tool_call_id is not None else "id unknown"
                mismatches.append(
                    f"{event.tool_name} ran with no earlier hook record and token (call {call})"
                )
            elif guard.tool_name != event.tool_name:
                mismatches.append(
                    f"{event.tool_name} ran for call {event.tool_call_id},"
                    f" which the guard passed as {guard.tool_name}"
                )
        elif isinstance(event, GuardRefusal):
            mismatches.append(f"refused {event.tool_name} (call {event.tool_call_id}): {event.reason}")

    finished = _finished_runs(messages)
    mismatches += [
        f"run {refusal.run_id} finished after {refusal.tool_name} (call {refusal.tool_call_id}) was refused"
        for refusal in recorder.of(GuardRefusal)
        if refusal.run_id in finished
    ]

    passed = {event.tool_call_id for event in recorder.of(HookPass)}
    refused = {event.tool_call_id for event in recorder.of(HookRefusal)}
    # The SDK refuses a function tool named like an output tool (`_output.py:643`), so a name is enough.
    output_tools = {
        tool.name for request in recorder.of(RecordedRequest) for tool in request.parameters.output_tools
    }
    for message in messages:
        if not isinstance(message, ModelRequest):
            continue
        for part in message.parts:
            if (
                not isinstance(part, ToolReturnPart)
                or part.tool_name in output_tools
                or part.tool_call_id in passed
            ):
                continue
            if part.tool_call_id not in refused:
                mismatches.append(
                    f"tool result for {part.tool_name} (call {part.tool_call_id}) has no hook record"
                )
            elif part.outcome != "denied":
                mismatches.append(
                    f"tool result for {part.tool_name} (call {part.tool_call_id}) answers a call the hook"
                    " refused, but is not a denial"
                )
    return mismatches


def _finished_runs(messages: Sequence[ModelMessage]) -> set[str]:
    """The runs whose messages these are: `messages` come from runs that finished."""
    return {message.run_id for message in messages if message.run_id is not None}


def _claim(unclaimed: list[GuardPass], run: CallableRun) -> GuardPass | None:
    """Take the earliest unclaimed guard pass that `run` belongs to, or None."""
    for index, guard in enumerate(unclaimed):
        if run.tool_call_id is not None:
            belongs = (guard.run_id, guard.tool_call_id) == (run.run_id, run.tool_call_id)
        else:
            belongs = guard.tool_name == run.tool_name
        if belongs:
            return unclaimed.pop(index)
    return None
