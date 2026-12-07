"""The bounded continuation of an answer cut at its output limit ((b), owner 2026-10-20; P89 and P87 for the built agents).

An answer a chat role's model stopped at its output limit with TEXT written (`finish_reason == 'length'`, no tool call) is
continued in further requests, at most `MAX_ANSWER_PARTS` parts in all, and the parts are merged into ONE answer: the
stored response, the run's output and the live stream all hold one answer, with the overlap at each seam trimmed. Each
part is a model request of its own, admitted and settled like any request (`model.py`: purpose `main`), so every limit
of the run counts it. When the last part is still cut, the answer ends with the platform note of `model.CUT_ANSWER_NOTE`,
as an answer cut at the output limit did before this module (P87).

This module holds the pure parts: the seam (`join_text`, `SeamTrim`), the guard that refuses to continue a repetition loop
(`is_repetition_dominated`), the request that asks for the next part (`continuation_messages`) and the merged response
(`merged_response`). `GovernedModel` decides when to continue and sends the requests (`_continued` for a request,
`_stream`'s `continuing` for a stream).

Benchmark (AGENTS.md, "Benchmark before you build"; hermes-agent@0a374d167, MIT, THIRD_PARTY_NOTICES.md), what it does and what we take:

- Text continuation: `agent/turn_truncation.py:_continue_text` (L305-370). A `length` stop with visible text appends the fragment and a
  continuation nudge and asks again, up to 4 truncated responses (`n < 4`: three nudges), then ends with the stitched partial.
  Taken: the nudge (`CONTINUE_PROMPT`, `agent/conversation_loop.py:_LENGTH_CONTINUATION_OUTPUT_LIMIT`, L925-928, verbatim), the bound
  (`MAX_ANSWER_PARTS` 4 parts: the first answer and three continuations), the stitch at the ceiling. Changed: each request is a
  governed attempt of ours (admission, settlement, the run's limits); the continuation sends the role's own output limit, where
  Hermes boosts it per continuation (`turn_iteration_prep.py` L529-533, `restart_with_length_continuation`) - a boost would multiply the bound each part holds on a
  budget, and the owner's rule is N parts of the role's limit; the text is replayed as ONE assistant turn followed by the nudge
  (Hermes appends a fragment row and a nudge row per part); nothing is persisted but the merged answer.
- The seam: `agent/conversation_loop.py:_continuation_overlap_length` (L264-289, verbatim) and `_join_truncated_parts` (L292-304). Hermes
  dedupes only the seam of an interrupted stream and joins every seam with a newline when neither side has whitespace there. Changed:
  every seam is deduped (the owner's rule: no duplicated seam; a model told to "continue exactly" often repeats its last lines), and
  no newline is added: an output-limit cut falls after any token, mid-identifier included, so "enableAllPerm" + "issions" must stay
  one word in a file. `SeamTrim` is the same rule applied while the continuation streams (nothing in Hermes does that: its continuation is
  not streamed to the reader as one answer).
- The repetition guard: `agent/repetition_guard.py:is_repetition_dominated` and its helpers (verbatim). Hermes runs it BEFORE the nudge
  ("a continuation would only re-enter the loop", `turn_truncation.py:_abort_reason`, L250-262) and discards the partial; here the
  answer is not continued and keeps the provider's text with the platform note (the behaviour before this module), because
  discarding what was paid for helps nobody.
- Not taken: `_prompt_filled_window` (L134-152), which stops when the prompt left under 512 tokens of room: `model.py` stops when the
  continuation request would not fit the model's window with its output limit (the same fit rule as every request, step 1);
  `_ephemeral_reasoning_off` (thinking-only truncation: P87's retry covers it, the thinking stays on); the content-filter fallback;
  the Codex incomplete continuation; the session rows (`_length_continuation_fragment`, `collapse_continuation_trail`), since the
  history keeps only the merged answer.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from typing import Final

from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.usage import RequestUsage

from agentogami.kernel.gateway.thinking import PREFIX_KEY

MAX_ANSWER_PARTS: Final = 4
"""Parts of one answer, the first included: the answer and at most three continuations (NET-NEW; Hermes
`agent/turn_truncation.py:_continue_text` L305-370 ends the turn at the 4th truncated response, `n < 4`)."""

# Ported from hermes-agent@0a374d167 agent/conversation_loop.py:_LENGTH_CONTINUATION_OUTPUT_LIMIT (L925-928), verbatim.
CONTINUE_PROMPT: Final = (
    "[System: Your previous response was truncated by the output length limit. Continue exactly "
    "where you left off. Do not restart or repeat prior text. Finish the answer directly.]"
)

# Ported from hermes-agent@0a374d167 agent/conversation_loop.py:_MIN_CONTINUATION_OVERLAP (L261), verbatim.
MIN_OVERLAP: Final = 32
"""An overlap shorter than this is not trimmed: short truncations trivially repeat a few characters."""


def text_of(response: ModelResponse) -> str:
    """The answer text of `response`: its text parts, in order, as one string."""
    return "".join(part.content for part in response.parts if isinstance(part, TextPart))


# --------------------------------------------------------------------------------------------
# The seam
# --------------------------------------------------------------------------------------------


# Ported from hermes-agent@0a374d167 agent/conversation_loop.py:_continuation_overlap_length (L264-289), verbatim but for the constant's name.
def _continuation_overlap_length(previous: str, continuation: str) -> int:
    """Return the longest continuation prefix that repeats the previous suffix."""
    if len(previous) < MIN_OVERLAP or len(continuation) < MIN_OVERLAP:
        return 0

    prefix_lengths = [0] * len(continuation)
    matched = 0
    for index in range(1, len(continuation)):
        while matched and continuation[index] != continuation[matched]:
            matched = prefix_lengths[matched - 1]
        if continuation[index] == continuation[matched]:
            matched += 1
            prefix_lengths[index] = matched

    matched = 0
    last_index = len(previous) - 1
    for index, char in enumerate(previous):
        while matched and char != continuation[matched]:
            matched = prefix_lengths[matched - 1]
        if char == continuation[matched]:
            matched += 1
            if matched == len(continuation):
                if index == last_index:
                    return matched
                matched = prefix_lengths[matched - 1]
    return matched if matched >= MIN_OVERLAP else 0


def join_text(previous: str, continuation: str) -> str:
    """`previous` and its continuation as one text, the continuation's overlap with the end of `previous` trimmed once."""
    # Ported from hermes-agent@0a374d167 agent/conversation_loop.py:_join_truncated_parts (L292-304) with changes: the seam of every
    # part is deduped, not only an interrupted stream's, and no newline is inserted between two parts (see the module docstring).
    if not previous or not continuation:
        return previous + continuation
    # Overlap can't exceed len(continuation): scan only that tail of ``previous``.
    return previous + continuation[_continuation_overlap_length(previous[-len(continuation):], continuation):]


class SeamTrim:
    """`join_text`'s trim, applied to a continuation as its text arrives (the live stream shows the answer as it will be stored).

    `feed` takes each piece of the continuation's text and returns what may be shown now; `finish` returns what is still held once the
    continuation ended. The start of the continuation is held back only while it could still turn out to be an overlap: while it
    is the beginning of a suffix of `previous` at least `MIN_OVERLAP` long that has more to match. At the first piece that no such suffix
    continues, the held text is released with its overlap (the same `_continuation_overlap_length`) cut off, and every later piece passes
    through. The text shown in all equals `join_text(previous, whole continuation)` minus `previous`."""

    def __init__(self, previous: str) -> None:
        self._previous = previous
        self._held = ""
        self._deciding = len(previous) >= MIN_OVERLAP

    def feed(self, piece: str) -> str:
        if not self._deciding or not piece:
            return piece if not self._deciding else ""
        self._held += piece
        return "" if self._could_overlap_more() else self._release()

    def finish(self) -> str:
        return self._release() if self._deciding else ""

    def _could_overlap_more(self) -> bool:
        # A suffix of `previous` that starts with the held text and is longer than it: more characters could still match.
        at = self._previous.find(self._held, 0, len(self._previous) - 1)
        return at != -1 and len(self._previous) - at >= MIN_OVERLAP

    def _release(self) -> str:
        held, self._held, self._deciding = self._held, "", False
        return held[_continuation_overlap_length(self._previous[-len(held):], held):]


# --------------------------------------------------------------------------------------------
# The guard
# --------------------------------------------------------------------------------------------

# Ported from hermes-agent@0a374d167 agent/repetition_guard.py (L17-35, L53-138, L157-160), verbatim: the content
# check that stops a `length` continuation from stitching a repetition loop into the answer ("one incident: a 60k-char turn
# delivered as 31 Discord messages"). Only LONG verbatim repeats (60+ chars) covering a majority of the fragment trip it.

# Below this length the check doesn't run: short truncations trivially
# contain repeated tokens and are legitimately continued.
MIN_FRAGMENT_LENGTH = 400
# Exact-repeat window; far beyond ordinary phrasing reuse (citations, headings, similar code).
_REPEAT_WINDOW = 60
# A window repeating at least this often is a signal even for short fragments.
_MIN_REPEAT_COUNT = 5
# "Repetition-dominated" = repeated windows cover at least this fraction.
_DOMINANCE_RATIO = 0.5
# Sampling bounds keep the general path linear in output size with a small,
# fixed multiplier. A dominant contiguous run necessarily crosses many of
# these evenly spaced anchors.
_MAX_ANCHOR_SAMPLES = 32
_MAX_ANCHOR_MATCHES = 8


def is_repetition_dominated(text: str) -> bool:
    """True when a contiguous run of at least five exact repetitions covers at least half
    of ``text`` — the signature of a model repetition loop (issue #86581). Coverage is measured
    with the true period, so long multi-line loop units count fully. Fail-open for short input.
    """
    if not isinstance(text, str):
        return False
    n = len(text)
    if n < MIN_FRAGMENT_LENGTH:
        return False

    # Fast path: one normalized line duplicated enough to cover half the fragment (the common echo shape).
    if _line_repetition_dominated(text, n):
        return True

    # Window-count scan (#86581) catches loops whose repeats differ by a counter or noise token;
    # the periodic scan catches long exact units whose 60-char windows each recur too rarely.
    return _window_count_dominated(text, n) or _periodic_run_dominated(text, n)


def _window_count_dominated(text: str, n: int) -> bool:
    """True when one 60-char window recurs often enough to cover half of ``text``."""
    window = _REPEAT_WINDOW
    needed = max(_MIN_REPEAT_COUNT, math.ceil(n * _DOMINANCE_RATIO / window))
    counts: dict[str, int] = {}
    for i in range(n - window + 1):
        key = text[i : i + window]
        c = counts.get(key, 0) + 1
        if c >= needed:
            return True
        counts[key] = c
    return False


def _periodic_run_dominated(text: str, n: int) -> bool:
    """Detect a dominant exact periodic run from evenly spaced anchors.

    Matching a 60-character anchor at a later position supplies a candidate
    period. Expanding the equality ``text[i] == text[i + period]`` in both
    directions recovers the full run, so coverage is measured using the true
    repeating unit rather than crediting every occurrence with only 60 chars.
    """
    window = _REPEAT_WINDOW
    max_start = n - window
    if max_start < 1:
        return False

    sample_step = max(
        1,
        (max_start + _MAX_ANCHOR_SAMPLES - 2) // (_MAX_ANCHOR_SAMPLES - 1),
    )
    sample_starts = list(range(0, max_start + 1, sample_step))
    if sample_starts[-1] != max_start:
        sample_starts.append(max_start)

    # Runs already expanded and rejected, as (left, right, period). A later anchor inside one of
    # them whose period is a multiple of that run's period would re-walk the same run.
    rejected: list[tuple[int, int, int]] = []
    for start in sample_starts:
        anchor = text[start : start + window]
        search_from = start + 1
        for _ in range(_MAX_ANCHOR_MATCHES):
            match = text.find(anchor, search_from)
            if match < 0:
                break
            period = match - start
            search_from = match + 1
            if any(lo <= start < hi and period % p == 0 for lo, hi, p in rejected):
                continue
            left, right = _expand_run(text, n, start, period, window)
            if right - left >= _MIN_REPEAT_COUNT * period and right - left >= n * _DOMINANCE_RATIO:
                return True
            rejected.append((left, right, period))
    return False


def _expand_run(text: str, n: int, start: int, period: int, matched: int) -> tuple[int, int]:
    """Expand one known equal window to the ``[left, right)`` bounds of its exact periodic run."""
    left = start
    while left > 0 and text[left - 1] == text[left - 1 + period]:
        left -= 1

    right = start + matched
    while right + period < n and text[right] == text[right + period]:
        right += 1
    return left, right + period


def _line_repetition_dominated(text: str, n: int) -> bool:
    """True when a single normalized line covers half the fragment via repeats."""
    counts = Counter(norm for norm in (line.strip() for line in text.splitlines()) if norm)
    return any(c >= _MIN_REPEAT_COUNT and c * len(line) >= n * _DOMINANCE_RATIO for line, c in counts.items())


# --------------------------------------------------------------------------------------------
# The request and the merged response
# --------------------------------------------------------------------------------------------


def continuation_messages(messages: Sequence[ModelMessage], text: str) -> list[ModelMessage]:
    """The request that asks for the next part: `messages`, the answer so far as the model's own turn, and the nudge as the next
    request. A copy for the provider only: the run's history never holds either (`merged_response` is its one answer). The
    nudge carries the instructions of the request it follows, for a model request made without the agent's own
    `instruction_parts` (the SDK reads them from the last request)."""
    last = next((message for message in reversed(messages) if isinstance(message, ModelRequest)), None)
    return [
        *messages,
        ModelResponse(parts=[TextPart(content=text)]),
        ModelRequest(parts=[UserPromptPart(content=CONTINUE_PROMPT)], instructions=None if last is None else last.instructions),
    ]


def merged_response(parts: Sequence[ModelResponse]) -> ModelResponse:
    """The answer of a continued request as ONE response: the last part's response (its finish reason, its tool calls, its
    model and timestamp) whose text is the parts' texts joined at their seams (`join_text`), and whose usage is the sum of
    every part's (the SDK counts what it is handed; each part was settled on its own). One part is returned as it is.

    With no thinking and no prefix digest (`thinking.PREFIX_KEY`). The last part's thinking was
    written after the continuation request (the first request, the partial answer, `CONTINUE_PROMPT`), and the stored answer
    follows the first request only, so a provider that checks the prefix would refuse it (Fable and Mythos 5.2) or drop it."""
    if len(parts) == 1:
        return parts[0]
    text = ""
    for part in parts:
        text = join_text(text, text_of(part))
    last = parts[-1]
    kept: list = []
    placed = False
    for part in last.parts:
        if isinstance(part, ThinkingPart):
            continue
        if isinstance(part, TextPart):
            if not placed:
                kept.append(replace(part, content=text))
                placed = True
            continue
        if isinstance(part, ToolCallPart) and not placed:
            kept.append(TextPart(content=text))      # the answer's text comes before the calls it ends with
            placed = True
        kept.append(part)
    if not placed:
        kept.append(TextPart(content=text))
    usage = RequestUsage()
    for part in parts:
        usage.incr(part.usage)
    metadata = {key: value for key, value in (last.metadata or {}).items() if key != PREFIX_KEY}
    return replace(last, parts=kept, usage=usage, metadata=metadata or None)
