"""The token estimate the gateway and dispatch share (work item 02.53; gateway-budget.md section 5 rows 02.53 and
02.75; design section 7.2 step 1 L594, section 9.2 checklist item 2, "Input is counted conservatively before
sending", which this estimate does not yet meet for every text: see "How well it counts"; (1), (4) and (5)).

- `estimate_tokens_rough(text)`: Hermes's rough request estimate, copied verbatim:
  CJK/Hangul/Kana characters plus remaining UTF-8 bytes over four, rounded up.
  Request-side sizing and calibration stay unchanged under .
- `result_text_bound(text)`: 's separate normalized UTF-8 byte bound for textual
  tool results. Dispatch includes each actual SDK text block, labels, reference/hash
  framing and reader pages. Images retain the existing allowance; this is not a
  universal provider-token or multimodal accounting claim.
- `estimate_request_tokens(messages, parameters)`: Hermes's estimate of a whole request, ported: the
  instructions once, each message, and each tool definition, sized with `estimate_tokens_rough`. The gateway
  fits each attempt in its model's window with it, and prices its bound from it (`gateway/model.py`,
  `gateway/pricing.py`, 02.53).

Why here: the gateway and dispatch are siblings in `.importlinter`'s `kernel-layers` and may not import each
other, so the estimate lives in a layer below both. Not in budget: importing any budget module runs
`budget/__init__.py`, which loads SQLAlchemy, and dispatch is what the client surface `agentogami.api` reaches,
which must load no database driver (`api-loads-no-driver-or-sdk`, `tests/test_api_surface.py`). This package's
`__init__` imports nothing, so a client that reaches this module loads only it (and pydantic_ai, which dispatch
loads already).

How a request is counted (`estimate_request_tokens`):
- the instructions the provider gets, once: the request parameters' `instruction_parts` when the agent set them,
  else the latest request's `instructions` (the SDK's own rule, `Model._get_instruction_parts`, read
  conservatively). The `instructions` every stored request carries are not counted again;
- each message as the SDK's JSON (`ModelMessagesTypeAdapter`, the form the run stores), less what no wire sends
  (timestamps, run and conversation IDs, metadata, the response's usage and provider bookkeeping) and less the
  opaque replay blobs (a thinking part's `signature`, a part's `provider_details`, where an encrypted reasoning
  item lives), which the provider prices by its own count, never by their bytes (Hermes);
- an image (an `image/*` `BinaryContent`, an `ImageUrl`, an image `FilePart`) at Hermes's flat `IMAGE_TOKENS`,
  never by its base64 length. Any other binary part (a document, audio or video sent inline) is counted by its
  base64 text, as the wire carries it: an upper bound, since no rule for its real price is known. A document,
  audio or video URL is counted by its JSON only: what the provider fetches is not known before sending, and the
  provider's own context error (02.52's `LimitReached(context)`) stays the backstop;
- each function and output tool by its name, description and JSON schema; a native structured output's schema
  too (the provider gets it in the request).

The estimate is rough on purpose: it never calls a tokenizer or the provider (`count_tokens` would reach the
provider outside admission, `GovernedModel.count_tokens`).

How well it counts (the 02.53 review's F1). It is Hermes's rough estimate, not a conservative one. Hermes's own
calibration of it (`estimate_tokens_rough`'s docstring, hermes-agent@0a374d167 agent/model_metadata.py:2384-2386,
estimate over real tokens against cl100k, o200k and Qwen2.5) puts Greek at 0.68, Hindi at 0.90 and Arabic at 0.96,
so for some non-Latin text it counts fewer tokens than the provider does; Claude's tokenizer is not in that set,
and was not measured. So section 9.2 checklist item 2 is not shown to hold for every text.
Spec question Q2 (a conservative input count for Persian and other non-Latin text, gateway-budget.md section 10)
stays open: it is answered only when the estimate is calibrated against recorded usage in the end-to-end live
run. Until then the provider's own context error (02.52, `gateway/errors.py:classify`, a `LimitReached(context)`)
is the backstop for a request the fit let through, and the bound is an estimate used for holds and alerts
(`gateway/pricing.py`).
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any, Final

from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter, ModelRequest
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.tools import ToolDefinition

__all__ = ["CHARS_PER_TOKEN", "IMAGE_TOKENS", "estimate_request_tokens", "estimate_tokens_rough", "message_tokens",
           "parameter_tokens",
           "normalize_result_text", "result_text_bound"]


def normalize_result_text(text: str) -> str:
    """Replace each invalid Unicode scalar before result storage and presentation.

    Python's UTF-8 ``errors='replace'`` writes '?' (one byte); the valid Unicode
    replacement character is U+FFFD (three bytes). Never measure one and send the other.
    Valid text and its artifact bytes are unchanged. Request-side is unchanged.
    """
    return re.sub(r"[\ud800-\udfff]", "\ufffd", text)


def result_text_bound(text: str) -> int:
    """textual result bound: one unit per normalized UTF-8 byte.

    An upper bound for text encoded by byte-tokenized models, not a tokenizer or
    a universal provider/image accounting claim. Callers must include the actual
    labels, frames and each SDK content block. The request estimate below stays rough.
    """
    return len(normalize_result_text(text).encode("utf-8"))

# Ported from hermes-agent@0a374d167 agent/model_metadata.py:estimate_tokens_rough (L2378-2395), with
# CHARS_PER_TOKEN (L2369) and _CJK_DENSE_RE (L2371), verbatim (the comments of L2365-2368 included). Moved here
# unchanged from agentogami kernel/dispatch/spill.py (02.75) by 02.53.
# CJK/Hangul/Kana codepoints (~1 token each), counted in one C-level regex pass: Hangul
# Jamo (+Ext-A), CJK radicals/ideographs (+compat), Hangul syllables, fullwidth/halfwidth.
# Rough chars-per-token ratio for ASCII text; the single source for every "N tokens ≈ N*4 chars"
# budget conversion (context files, tool-output budgets, whisper prompt cap, compressor metadata).
CHARS_PER_TOKEN = 4

_CJK_DENSE_RE = re.compile("[\u1100-\u11ff\u2e80-\u9fff\ua960-\ua97f\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]")


def estimate_tokens_rough(text: str) -> int:
    """Rough token estimate: CJK/Hangul/Kana codepoints ~1 token each; everything else ceil(UTF-8 bytes/4).
    Ceiling keeps short texts from estimating 0. Runs on every preflight walk, so all-ASCII stays O(1).

    Byte-counting (not chars) is the corrective for non-CJK, non-ASCII text: Cyrillic/Greek/Arabic are 2
    bytes/char so count ~chars/2, matching real BPE cost (~2-3 chars/token) where chars/4 under-counted
    ~2x and let sessions ride the provider ceiling below the compaction threshold. Calibrated vs
    cl100k/o200k/Qwen2.5 (estimate/real): Russian 0.67->1.24, Arabic 0.53->0.96, Hindi 0.34->0.90,
    Greek 0.37->0.68; accented Latin barely moves (French 1.02->1.03). errors="replace": lone surrogates
    (routine in tool output; see message_sanitization) must not turn an estimate into a raise."""
    if not text:
        return 0
    text = str(text)
    if text.isascii():  # flag check on CPython; ASCII cannot contain token-dense CJK
        return (len(text) + 3) // CHARS_PER_TOKEN
    stripped = _CJK_DENSE_RE.sub("", text)
    dense = len(text) - len(stripped)
    return dense + ((len(stripped.encode("utf-8", "replace")) + 3) // CHARS_PER_TOKEN)


IMAGE_TOKENS: Final = 1_500
"""What one image counts, whatever its size (OBSERVED: hermes-agent@0a374d167
agent/image_token_cost.py:DEFAULT_IMAGE_TOKEN_COST, L23, Hermes's flat default before it learns a model's
per-image price from usage; the learned table is not carried)."""

# The keys of a message, or of one of its parts, that no wire sends: the run's bookkeeping (Hermes keeps such
# fields out of its estimate: agent/message_metadata.py:PERSISTENCE_ONLY_MESSAGE_FIELDS, L40-46), the stored
# `instructions` (counted once, from the request), and the opaque replay blobs, which "contribute 0 here: only
# real usage ever prices them" (agent/model_metadata.py:_wire_message_shadow, L2552-2603, its docstring
# L2557-2564; `strip_opaque_replay_items`, L2540-2549). Only these levels are cleaned: a tool's result or a
# call's arguments are counted whole, whatever their keys.
_NOT_SENT: Final = frozenset({
    "timestamp", "run_id", "conversation_id", "metadata", "instructions",
    "usage", "model_name", "provider_name", "provider_url", "provider_response_id", "finish_reason", "state",
    "signature", "provider_details",
})
_IMAGE_URL_KIND: Final = "image-url"
_BINARY_KIND: Final = "binary"


def _json(value: Any) -> str:
    """`value` as compact JSON, its non-ASCII text kept as it is, so that CJK counts dense."""
    # Pattern from hermes-agent@0a374d167 agent/model_metadata.py:_estimate_tools_tokens_rough (L2658-2659:
    # "JSON is closer to wire size than repr()", `ensure_ascii=False, separators=(",", ":")`).
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _is_image(value: Any) -> bool:
    """Whether a dumped content item is an image: an `ImageUrl`, or a `BinaryContent` of an `image/*` type."""
    if not isinstance(value, dict):
        return False
    kind = value.get("kind")
    media_type = value.get("media_type")
    return kind == _IMAGE_URL_KIND or (
        kind == _BINARY_KIND and isinstance(media_type, str) and media_type.startswith("image/")
    )


def _without_images(content: Any) -> tuple[Any, int]:
    """A part's dumped `content` with each image replaced by a placeholder, and how many there were."""
    # Ported from hermes-agent@0a374d167 agent/model_metadata.py:_wire_message_shadow (L2580-2586: an image part
    # becomes `{"type": ..., "image": "[stripped]"}`) and `_count_image_tokens` (L2524-2537: each image is
    # charged flat), with changes: the SDK's content shapes (a user prompt's or a tool result's list of items, a
    # file part's single item) instead of the chat completions ones.
    if _is_image(content):
        return _stripped(content), 1
    if isinstance(content, list):
        images = sum(1 for item in content if _is_image(item))
        if images:
            return [_stripped(item) if _is_image(item) else item for item in content], images
    return content, 0


def _stripped(image: dict[str, Any]) -> dict[str, str]:
    """An image's placeholder: its kind, never its bytes or its URL."""
    return {"kind": image["kind"], "image": "[stripped]"}


def _message_tokens(message: dict[str, Any]) -> int:
    """One dumped message's tokens: its JSON less what no wire sends, its images at `IMAGE_TOKENS` each."""
    images = 0
    parts = []
    for part in message.get("parts", ()):
        shadow = {key: value for key, value in part.items() if key not in _NOT_SENT}
        if "content" in shadow:
            shadow["content"], found = _without_images(shadow["content"])
            images += found
        parts.append(shadow)
    shadow = {key: value for key, value in message.items() if key not in _NOT_SENT}
    shadow["parts"] = parts
    return estimate_tokens_rough(_json(shadow)) + images * IMAGE_TOKENS


def _instructions(messages: Sequence[ModelMessage], parameters: ModelRequestParameters) -> str:
    """The instructions the provider gets with this request (see the module docstring)."""
    # Pattern from pydantic_ai 1.107.1 models/__init__.py:Model._get_instruction_parts (L671-702: the request
    # parameters' parts when set, else the latest request's `instructions`, or the one before it when the latest
    # holds only tool returns), with changes: the latest request that has instructions is taken in every case,
    # which never counts less.
    if parameters.instruction_parts is not None:
        return "\n\n".join(part.content for part in parameters.instruction_parts)
    for message in reversed(messages):
        if isinstance(message, ModelRequest) and message.instructions is not None:
            return message.instructions
    return ""


def _tool_tokens(tool: ToolDefinition) -> int:
    """One tool definition's tokens: its name, its description and its JSON schema."""
    # Ported from hermes-agent@0a374d167 agent/model_metadata.py:_estimate_tools_tokens_rough (L2640-2665: the
    # name, the description and the parameters as compact JSON, summed), with changes: `estimate_tokens_rough`
    # instead of characters over four, so CJK in a description counts dense; no cache keyed by the list's id.
    return estimate_tokens_rough(tool.name + (tool.description or "") + _json(tool.parameters_json_schema))


def estimate_request_tokens(messages: Sequence[ModelMessage], parameters: ModelRequestParameters) -> int:
    """A rough token count of a whole request: the instructions, the messages and the tool definitions (see the
    module docstring, "How well it counts": it can under-count some non-Latin text). The gateway adds its framing
    allowance and the output limit (`gateway/model.py`)."""
    # Ported from hermes-agent@0a374d167 agent/model_metadata.py:estimate_request_tokens_rough (L2610-2622: the
    # system prompt, the messages and the tool schemas, each sized rough, summed), with changes: the SDK's
    # messages and request parameters instead of chat completions dicts (`_message_tokens`, `_instructions`,
    # `_tool_tokens`); a native output schema is counted too; stale thinking is always charged (Hermes's
    # default, `charge_stale_thinking=True`); no per-message memo, since a request is counted once per attempt.
    return message_tokens(messages) + parameter_tokens(messages, parameters)


def message_tokens(messages: Sequence[ModelMessage]) -> int:
    """`estimate_request_tokens`'s count of the messages alone (no instructions, no tool definitions)."""
    if not messages:
        return 0
    dumped = ModelMessagesTypeAdapter.dump_python(list(messages), mode="json")
    return sum(_message_tokens(message) for message in dumped)


def parameter_tokens(messages: Sequence[ModelMessage], parameters: ModelRequestParameters) -> int:
    """`estimate_request_tokens`'s count of the rest: the instructions (`parameters`' parts, else the latest request's), the
    tool definitions and a native output schema (the compaction keeps this share per conversation)."""
    total = estimate_tokens_rough(_instructions(messages, parameters))
    total += sum(_tool_tokens(tool) for tool in (*parameters.function_tools, *parameters.output_tools))
    if parameters.output_object is not None:
        total += estimate_tokens_rough(_json(parameters.output_object.json_schema))
    return total
