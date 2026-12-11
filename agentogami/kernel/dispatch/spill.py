"""Present and spill: what a large tool result becomes for the model (work item 02.75; spec 02
dispatch-policy §5 row 02.75; design §7.3 step 8, §10.1 L1003; as amended by (7),
(4)–(5)).

- A result is measured as the model gets it (`presented`): a string as it is, any other value as the JSON
  the SDK sends (`ledger.result_json`, the settings of `messages.py:tool_return_ta`). Its size in tokens is
  's normalized UTF-8 byte bound: one unit per text byte, including actual SDK
  item boundaries, complete-list JSON and request-only labels. `kernel/events/estimate.py` keeps this
  separate from the unchanged rough request estimate. Images retain their
  existing allowance; this is not a universal provider/image-token claim.
- A result over its tool's `max_result_tokens` (10,000 by default) is spilled: its bytes go to
  the artifact store, then its `artifacts` row commits in a fenced unit of work of its own
  (`SpillWriter`, which `artifact_spill.ArtifactSpill` implements), and only then does the model get Hermes's
  `<persisted-output>` block (`persisted_block`): the start, the end, the reference, the content's sha256
  and the two tools that read it, `read_artifact` (`read_artifact.py`, 04.37) and `search_artifact` (04.39;
  neither is built here). The sha256 is what the no-progress guard fingerprints the block by:
  the artifact ID is new on every spill, the content's hash is not (`budget.progress.result_fingerprint`).
- The results of one step share `step_budget(window)` tokens: 30% of the agent model's window, clamped to
  4K–50K; the largest are spilled first until the step fits (the capability's
  `after_node_run`).
- A page `read_artifact` reads back is never spilled again (`PINNED_RESULT_LIMITS`, Hermes's `read_file=inf`):
  neither by its limit (`result_limit`) nor by the step's budget; the step fitter bounds its continuation
  page within the aggregate allowance, and its own 10K-token cap still applies.
- Without a spill writer, or when storing fails, the model gets Hermes's inline truncation instead
  (`truncated`): the start and the end, and no reference, since no row names the bytes.
- A result is spilled only when its fitted block is smaller than the result, a change from Hermes,
  which persists whatever it is asked to: a block larger than its result helps no window.

This module is pure: no I/O, no SQLAlchemy (`agentogami.api` imports dispatch, and what a client imports
loads no driver, `.importlinter` contract `api-loads-no-driver-or-sdk`).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic_ai.messages import ImageUrl, ToolReturnPart

from agentogami.contracts import LimitReached, RunDeps, ToolSpec
from agentogami.kernel.dispatch.ledger import result_json
from agentogami.kernel.events.estimate import IMAGE_TOKENS, estimate_tokens_rough, normalize_result_text, result_text_bound
from agentogami.kernel.events.untrusted import label_tool_result

# Ported from hermes-agent@0a374d167 tools/tool_result_storage.py (L21-22), verbatim.
PERSISTED_OUTPUT_TAG = "<persisted-output>"
PERSISTED_OUTPUT_CLOSING_TAG = "</persisted-output>"

# The kernel's own tool that reads a spilled result back (`read_artifact.py`, 04.37). Its name is reserved: a
# client tool of that name is refused at compose (`compose/tools.py:gather_bindings`).
READ_ARTIFACT = "read_artifact"
RESERVED_TOOL_NAMES: frozenset[str] = frozenset({READ_ARTIFACT, "search_artifact", "delegate", "deep_search"})

# Ported from hermes-agent@0a374d167 tools/budget_config.py:PINNED_THRESHOLDS (L9-10), with changes: our reader,
# `read_artifact`, in place of `read_file`, and the limit in tokens. Hermes's comment, verbatim:
# Never overridden; read_file=inf prevents infinite persist->read->persist loops.
PINNED_RESULT_LIMITS: dict[str, float] = {READ_ARTIFACT: float("inf"), "search_artifact": float("inf")}


# Pattern from hermes-agent@0a374d167 tools/budget_config.py:BudgetConfig.resolve_threshold (L55-66: "pinned"
# first), with changes: the tool's own `max_result_tokens` is the rest, and there are no overrides.
def result_limit(spec: ToolSpec) -> float:
    """The tokens `spec`'s one result may take before it is spilled: its pinned limit, if any, else its
    `max_result_tokens`."""
    return PINNED_RESULT_LIMITS.get(spec.name, spec.max_result_tokens)

# Ported from hermes-agent@0a374d167 tools/budget_config.py:DEFAULT_PREVIEW_SIZE_CHARS (L15), verbatim: the
# start's size, and the end's ((4) adds the end).
PREVIEW_SIZE_CHARS = 1_500

# (5), after hermes-agent@0a374d167 tools/budget_config.py: `_PER_TURN_WINDOW_FRACTION` 0.30 of the
# window (L86); the floor and cap are `_MIN_TURN_BUDGET_CHARS` 16,000 (L89) and `DEFAULT_TURN_BUDGET_CHARS`
# 200,000 (L14) at `_CHARS_PER_TOKEN` 4 (L82; agent/model_metadata.py:CHARS_PER_TOKEN, L2369).
STEP_WINDOW_FRACTION = 0.30
MIN_STEP_TOKENS = 4_000
MAX_STEP_TOKENS = 50_000


# Ported from hermes-agent@0a374d167 tools/budget_config.py:budget_for_context_window (L92-114), with
# changes: the per-step share alone (a result's limit is the tool's `max_result_tokens`, a fixed 10K by
# default, not 15% of the window: (4)), in tokens, and no MCP override.
def step_budget(window: int | None) -> int:
    """The tokens one step's results may take together: 30% of `window`, clamped to 4K–50K. With no
    window, 50K: Hermes's default budget for an unknown context length (`DEFAULT_BUDGET`, L104–106)."""
    if not window or window <= 0:
        return MAX_STEP_TOKENS
    return max(MIN_STEP_TOKENS, min(int(window * STEP_WINDOW_FRACTION), MAX_STEP_TOKENS))


@dataclass(frozen=True)
class Presented:
    """A result as the model gets it: `text`, and the bytes a spill stores with their media type."""

    text: str
    data: bytes
    media_type: str

    @property
    def tokens(self) -> int:
        """The byte bound of its normalized textual representation."""
        return result_text_bound(self.text)

    @property
    def sha256(self) -> str:
        """The hash of the bytes a spill stores: the artifact row's `sha256` (the store hashes the bytes it
        is given), which is what a block names the content by."""
        return hashlib.sha256(self.data).hexdigest()


def presented(result: Any) -> Presented | None:
    """`result` as the model gets it (`ToolReturnPart.model_response_str`, `messages.py` L1243–1253): a
    string as it is, else its JSON. None when it has no JSON form: the caller leaves it as it is, and
    the kernel's G11 check refuses it."""
    if isinstance(result, str):
        text = normalize_result_text(result)
        return Presented(text, text.encode("utf-8"), "text/plain")
    data = result_json(result)
    if data is None:
        return None
    return Presented(data.decode("utf-8", errors="replace"), data, "application/json")


# Ported from hermes-agent@0a374d167 tools/tool_result_storage.py:generate_preview (L174-179), verbatim.
def generate_preview(content: str, max_chars: int = PREVIEW_SIZE_CHARS) -> tuple[str, bool]:
    """Truncate at last newline within max_chars. Returns (preview, has_more)."""
    if len(content) <= max_chars:
        return content, False
    last_nl = content.rfind("\n", 0, max_chars)
    return content[:last_nl + 1 if last_nl > max_chars // 2 else max_chars], True


# Pattern from hermes-agent@0a374d167 tools/tool_result_storage.py:generate_preview (L174-179), mirrored for
# the end: the last `max_chars`, cut after the first newline in their first half.
def generate_tail(content: str, max_chars: int = PREVIEW_SIZE_CHARS) -> tuple[str, bool]:
    """The end of `content`, at most `max_chars`, from a line's start when one begins in the first half.
    Returns (tail, has_more)."""
    if len(content) <= max_chars:
        return content, False
    start = len(content) - max_chars
    first_nl = content.find("\n", start, start + max_chars // 2)
    return content[first_nl + 1 if first_nl != -1 else start:], True


# Ported from hermes-agent@0a374d167 tools/tool_result_storage.py:_build_persisted_message (L264-279), with
# changes: the reference is the artifact's ID, with the content's sha256 on a line of its own (what the
# no-progress guard fingerprints the block by), and the tools are ours, `read_artifact` and
# `search_artifact`; the end follows the start.
def persisted_block(text: str, ref: str, sha256: str, *, preview_chars: int = PREVIEW_SIZE_CHARS) -> str:
    """The `<persisted-output>` block the model gets for a spilled result: its size, the reference, the
    content's sha256, how to read it, its start and its end."""
    original_size = len(text)
    preview, has_more = generate_preview(text, preview_chars)
    tail, _ = generate_tail(text, preview_chars)
    size_kb = original_size / 1024
    size_str = f"{size_kb / 1024:.1f} MB" if size_kb >= 1024 else f"{size_kb:.1f} KB"
    return (
        f"{PERSISTED_OUTPUT_TAG}\n"
        f"This tool result was too large ({original_size:,} characters, {size_str}).\n"
        f"Full output saved to: artifact {ref}\n"
        f"sha256: {sha256}\n"
        f'Use the read_artifact tool with ref "{ref}" to access specific sections of this output, '
        "or search_artifact with that ref and your questions to search it.\n"
        "Recovery: page through the saved output with read_artifact or search it with "
        "search_artifact — do NOT re-request the same data from the remote API; the full result is "
        "already saved.\n\n"
        f"Preview (first {len(preview)} chars):\n"
        + preview + ("\n..." if has_more else "")
        + f"\n\nPreview (last {len(tail)} chars):\n"
        + tail
        + f"\n{PERSISTED_OUTPUT_CLOSING_TAG}")


_NOT_SAVED_NEXT_STEP = ("The middle of this result was left out and was not saved. Ask for less: call the tool again with a "
                        "narrower request (a smaller range, a filter, or fewer fields) to get the part you need.\n")


# Ported from hermes-agent@0a374d167 tools/tool_result_storage.py:maybe_persist_tool_result (L331-334: the
# inline truncation when no write location succeeds), with changes: the end follows the start,
# there is no sandbox to name, and the next step is said (there is no reference to read from).
def truncated(text: str, *, preview_chars: int = PREVIEW_SIZE_CHARS) -> str:
    """What the model gets when the result could not be stored: its start and its end, no reference, and the way
    on: a narrower request. The marker stays the last line (`events/result_insert.py` recognises it by its text)."""
    # the guidance takes its room from the two previews, so the whole text is no longer than it was without it
    # (a batch of these must still fit the aggregate budget of a small window)
    room = max(0, preview_chars - (len(_NOT_SAVED_NEXT_STEP) + 1) // 2)
    preview, _ = generate_preview(text, room)
    tail, _ = generate_tail(text, room)
    return (f"{preview}\n...\n{tail}\n\n{_NOT_SAVED_NEXT_STEP}"
            f"[Truncated: tool response was {len(text):,} chars. Full output could not be saved.]")


# An artifact ID's length (`artifacts.insert_artifact` makes it a `uuid4().hex`) and a sha256's.
_REF_PLACEHOLDER = "0" * 32
_SHA_PLACEHOLDER = "0" * 64


def shrinks(shown: Presented) -> bool:
    """Whether spilling `shown` makes it smaller for the model: its block, with a reference and a sha256 of
    their real lengths, takes fewer tokens than the result itself."""
    return result_text_bound(persisted_block(shown.text, _REF_PLACEHOLDER, _SHA_PLACEHOLDER)) < shown.tokens


def normalize_result(result: Any) -> Any:
    """Normalize textual SDK items only; invalid structured values still fail the JSON guard."""
    if isinstance(result, str):
        return normalize_result_text(result)
    if isinstance(result, list):
        items = [normalize_result_text(item) if isinstance(item, str) else item for item in result]
        return result if all(new is old for new, old in zip(items, result)) else items
    return result


def result_tokens(part: ToolReturnPart, *, untrusted: bool = False) -> int:
    """Bound both pinned SDK text renderings, with the request copy's external labels.

    Anthropic/Responses multimodal returns use separate text items; text-only
    OpenAI returns serialize the complete data list, including JSON punctuation,
    quotes and escapes (messages.py:model_response_str_and_user_content). Take
    the larger text bound, including that helper's file-reference labels.
    Images keep the existing 1,500 allowance: this is deliberately not a
    conservative image-token claim. Other serializable files retain their
    serialized representation; an unrepresentable value refuses the request.
    """
    rendered = label_tool_result(part, frozenset({part.tool_name}) if untrusted else frozenset())
    text_total = other_total = 0
    for item in rendered.content_items(mode="str"):
        if isinstance(item, str):
            text_total += result_text_bound(item)
        elif isinstance(item, ImageUrl) or getattr(item, "media_type", "").startswith("image/"):
            other_total += IMAGE_TOKENS
        else:
            shown = presented(item)
            if shown is None:
                raise LimitReached("context")
            other_total += shown.tokens
    complete_text, file_content = rendered.model_response_str_and_user_content()
    complete_total = result_text_bound(complete_text) + sum(
        result_text_bound(item) for item in file_content if isinstance(item, str)
    )
    return max(text_total, complete_total) + other_total


def bounded_excerpt(render: Callable[[int], str], limit: float, measure: Callable[[str], int]) -> str:
    """Fit the existing head/tail renderer, including all framing, labels and references.

    Binary search follows the existing artifact-page fitter; impossible framing
    refuses instead of returning text above the per-result bound.
    """
    best = render(0)
    if measure(best) > limit:
        raise LimitReached("context")
    low, high = 1, PREVIEW_SIZE_CHARS
    while low <= high:
        middle = (low + high) // 2
        candidate = render(middle)
        if measure(candidate) <= limit:
            best, low = candidate, middle + 1
        else:
            high = middle - 1
    return best


def fit_persisted_output(block: str, limit: int, measure: Callable[[str], int]) -> str:
    """Trim an existing saved-output preview, preserving its exact reference/hash metadata.

    Reuse the head/tail renderer without rereading, storing or executing anything.
    Declared character lengths delimit content, so embedded preview-like text
    cannot change framing. Malformed frames refuse the aggregate request.
    """
    if measure(block) <= limit:
        return block
    first = re.search(r"\nPreview \(first (\d+) chars\):\n", block)
    digits = len(str(len(block)))  # A preview cannot contain more characters than its complete block.
    if (not block.startswith(PERSISTED_OUTPUT_TAG + "\n") or first is None
            or len(first.group(1)) > digits):
        raise LimitReached("context")
    cursor = first.end() + int(first.group(1))
    following = re.match(r"(?P<more>\n\.\.\.)?\n\nPreview \(last (?P<size>\d+) chars\):\n", block[cursor:])
    if following is None or len(following.group("size")) > digits:
        raise LimitReached("context")
    tail_start = cursor + following.end()
    tail_end = tail_start + int(following.group("size"))
    if block[tail_end:] != "\n" + PERSISTED_OUTPUT_CLOSING_TAG:
        raise LimitReached("context")
    head, tail = block[first.end():cursor], block[tail_start:tail_end]
    prefix = block[:first.start()]

    def render(chars: int) -> str:
        preview, more = generate_preview(head, chars)
        ending, _ = generate_tail(tail, chars)
        return (prefix + f"\nPreview (first {len(preview)} chars):\n" + preview
                + ("\n..." if more or following.group("more") else "")
                + f"\n\nPreview (last {len(ending)} chars):\n" + ending
                + "\n" + PERSISTED_OUTPUT_CLOSING_TAG)

    return bounded_excerpt(render, limit, measure)


class SpillWriter(Protocol):
    """Stores a spilled result for the run `deps` names (`artifact_spill.ArtifactSpill`): the bytes first, then
    the `artifacts` row in a unit of work of its own that runtime's run fence opens (I9), and returns the
    row's artifact ID once it has committed (as amended by ). Raises when the row was
    not written; `StaleGeneration` when the run is no longer this worker's."""

    async def write(self, deps: RunDeps, *, tool_call_id: str, data: bytes, media_type: str) -> str: ...
