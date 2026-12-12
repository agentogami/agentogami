"""The token usage a provider reported in its own answer, read from the bytes as they pass (the own-key egress proxy's meter).

A live agent on its owner's own key reaches its provider through the platform's egress proxy (`hosts/byok_egress.py`), which
forwards the provider's answer as it comes. This module reads the usage the PROVIDER wrote into that answer, never a figure the
agent sent: a JSON answer's `usage` (the openai and anthropic wires) or `usageMetadata` (the gemini wire), and in a streamed
answer (server-sent events) the same objects of each event, of which the largest count is kept (each wire reports running
totals: anthropic's `message_start` holds the input and its `message_delta` the output so far, openai's last chunk and
`response.completed` the whole call, gemini each chunk's totals so far).

Which field means what is a provider's quirk, so it lives here, in the gateway (invariant 8); it reads fields by exact name only.
What the bytes hold is bounded: a JSON answer is read up to `MAX_JSON_BYTES`, an event line up to `MAX_EVENT_BYTES`; past that
the answer is forwarded unread and no usage is reported for it.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

__all__ = ["MAX_EVENT_BYTES", "MAX_JSON_BYTES", "WireTokens", "WireUsage"]

# NET-NEW (docs/REFERENCE-PARAMETERS.md "Own-key egress usage reader"): a model's whole JSON answer; a larger one is forwarded unread.
MAX_JSON_BYTES = 4 * 1024 * 1024
# NET-NEW (same row): one server-sent event's line; a longer one is forwarded unread and the rest of the stream still is read.
MAX_EVENT_BYTES = 1024 * 1024
_MAX_COUNT = 10**9                       # a count larger than this is not a token count
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,199}")

_INPUT = ("input_tokens", "prompt_tokens", "promptTokenCount")
_OUTPUT = ("output_tokens", "completion_tokens", "candidatesTokenCount")
_CACHE_WRITE = ("cache_creation_input_tokens",)


@dataclass(frozen=True)
class WireTokens:
    """What the provider reported for one call; `model` is the model the provider says answered, when it named a plain one."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    model: str | None = None


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= _MAX_COUNT else None


def _first(usage: dict, names: tuple[str, ...]) -> int | None:
    for name in names:
        found = _count(usage.get(name))
        if found is not None:
            return found
    return None


class WireUsage:
    """Feed it the answer's bytes in order (`feed`), then read what the provider reported (`tokens`: None when it reported none)."""

    def __init__(self, content_type: str | None) -> None:
        self._events = "text/event-stream" in (content_type or "").lower()
        self._buffer = bytearray()
        self._skipping = False        # an event line over the bound: dropped up to its end
        self._over = False            # a JSON answer over the bound: not read
        self._seen = False
        self._counts = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}
        self._model: str | None = None

    def feed(self, chunk: bytes) -> None:
        if self._events:
            self._feed_events(chunk)
        elif not self._over:
            if len(self._buffer) + len(chunk) > MAX_JSON_BYTES:
                self._over, self._buffer = True, bytearray()
            else:
                self._buffer.extend(chunk)

    def tokens(self) -> WireTokens | None:
        if self._events:
            self._feed_events(b"\n")      # a last event with no newline after it
        elif not self._over and self._buffer:
            self._absorb_text(bytes(self._buffer))
            self._buffer = bytearray()
        if not self._seen:
            return None
        return WireTokens(model=self._model, **self._counts)

    def _feed_events(self, chunk: bytes) -> None:
        self._buffer.extend(chunk)
        while True:
            end = self._buffer.find(b"\n")
            if end < 0:
                if len(self._buffer) > MAX_EVENT_BYTES:
                    self._skipping, self._buffer = True, bytearray()
                return
            line, self._buffer = bytes(self._buffer[:end]), self._buffer[end + 1:]
            if self._skipping:
                self._skipping = False
                continue
            if line.startswith(b"data:"):
                data = line[5:].strip()
                if data and data != b"[DONE]":
                    self._absorb_text(data)

    def _absorb_text(self, data: bytes) -> None:
        try:
            parsed = json.loads(data)
        except (ValueError, UnicodeDecodeError, RecursionError):
            return
        if isinstance(parsed, list):          # the gemini wire may answer a JSON array of its chunks
            for item in parsed[:1000]:
                if isinstance(item, dict):
                    self._absorb(item)
        elif isinstance(parsed, dict):
            self._absorb(parsed)

    def _absorb(self, event: dict) -> None:
        holders = [event, *(event[key] for key in ("message", "response") if isinstance(event.get(key), dict))]
        for holder in holders:
            model = holder.get("model") or holder.get("modelVersion")
            if self._model is None and isinstance(model, str) and _MODEL.fullmatch(model):
                self._model = model
            for key in ("usage", "usageMetadata"):
                usage = holder.get(key)
                if isinstance(usage, dict):
                    self._take(usage)

    def _take(self, usage: dict) -> None:
        details = next((usage[key] for key in ("prompt_tokens_details", "input_tokens_details") if isinstance(usage.get(key), dict)), {})
        output = _first(usage, _OUTPUT)
        thoughts = _count(usage.get("thoughtsTokenCount"))     # the gemini wire counts thinking apart from the answer; both are output
        if output is not None and thoughts is not None:
            output = min(output + thoughts, _MAX_COUNT)
        found = {
            "input_tokens": _first(usage, _INPUT),
            "output_tokens": output if output is not None else thoughts,
            "cache_read_tokens": _first(usage, ("cache_read_input_tokens", "cachedContentTokenCount")) or _count(details.get("cached_tokens")),
            "cache_write_tokens": _first(usage, _CACHE_WRITE),
        }
        for name, value in found.items():
            if value is not None:
                self._seen = True
                self._counts[name] = max(self._counts[name], value)
