"""Redaction of event payloads and streamed text (work item 02.20; state-events.md section 2 L22 and
section 3 L30; design section 7.8 L769: content capture is off by default and event payloads are redacted).

The rules are the legacy `StreamRedactor`'s, moved here unchanged from `agentogami/streaming.py` (the block
below, from `_SECRET_PATTERNS` to `StreamRedactor`): secret-shaped tokens, the values the vault registers
(`register_secret_value`) and the secret tags. (`agentogami.streaming`, which re-exported these names for the legacy loop, was
deleted in 05.74; the vault and `agentogami.api` import them from here.) The registry of
live values, `_RUNTIME_VALUES`, is one list in one place, process-wide as before.

`redact_payload` is the outbox's use of the same rules (02.20): an event payload is a complete JSON object,
not a stream, so every string in it, keys included, is scrubbed whole, with no hold-back. It first removes
every NUL (JSONB cannot hold one) and repeats the scrub until the string stops changing (removing a secret
tag can join the halves of a secret that the tag had split).

Standard library only: the legacy core, which has no runtime dependency, imports this module, and
`agentogami/kernel/events/__init__.py` imports nothing, so importing it loads neither pydantic nor SQLAlchemy.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

__all__ = [
    "StreamRedactor",
    "discard_secret_value",
    "looks_like_secret",
    "redact_payload",
    "redact_result",
    "redact_text",
    "redact_value",
    "register_secret_value",
    "sanitize_untrusted_text",
    "scrub_hidden",
]

# --------------------------------------------------------------------------- #
# Split-marker-safe redactor  (the leg nobody ships live)
# Moved from agentogami/streaming.py by work item 02.20, unchanged in behaviour.
# --------------------------------------------------------------------------- #

# Live secret patterns (idea-level; extend per deployment). Promoted to the
# user-facing delta path, not just an offline recorder (the field's gap).
_SECRET_PATTERNS = [
    re.compile(p)
    for p in (
        r"sk-ant-[A-Za-z0-9_\-]{20,}",          # Anthropic API key
        r"sk-[A-Za-z0-9]{20,}",                  # OpenAI-style key
        r"AKIA[0-9A-Z]{16}",                     # AWS access key id
        r"gh[pousr]_[A-Za-z0-9]{36}",            # GitHub tokens
        r"AIza[0-9A-Za-z_\-]{35}",               # Google API key
        r"xox[baprs]-[A-Za-z0-9\-]{10,}",        # Slack token
        r"-----BEGIN [A-Z ]+PRIVATE KEY-----",   # PEM header
        # The shapes people paste into a chat that the list above missed (pasted_keys.py finds them at admission too)
        r"(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}",                 # Stripe secret / restricted key
        r"(?<![A-Za-z0-9])c[ks]_[0-9a-f]{40}(?![0-9A-Za-z])",        # WooCommerce consumer key / secret
        r"github_pat_[A-Za-z0-9_]{22,}",                             # GitHub fine-grained token
    )
]

def looks_like_secret(text: str) -> bool:
    """Whether `text` holds a credential-shaped string (the static patterns above; registered runtime values are
    not consulted). Public so a product static check can refuse a literal without reading the private list."""
    return any(pattern.search(text) for pattern in _SECRET_PATTERNS)


# Control markers that must never leak (and must not survive a split across frames).
_MARKERS = ("<secret>", "</secret>", "<system-reminder>")

# Hold back >= the longest thing that could be the PREFIX of a straddling match.
# 64 covers a realistic secret-token tail; markers are shorter.
_HOLDBACK = max(max(len(m) for m in _MARKERS), 64)

# Runtime-registered secret VALUES (VAULT-AND-CONNECTORS §4: the vault
# registers its active refs' value fingerprints as defense-in-depth — a value
# reaching a stream is already a bug upstream; this is the belt over those
# suspenders). Literal matches, not regex: a credential is data, never a
# pattern. Process-wide by design — redaction is a global concern.
_RUNTIME_VALUES: list[str] = []
_RUNTIME_MIN_LEN = 8   # NET-NEW mechanism guard: shorter literals would shred
#                        ordinary prose; a <8-char credential is upstream's bug


# Bound the process-global fingerprint registry so a long-running server can't
# grow it without limit (two-agent review 2026-07-10). Values are high-entropy,
# so dropping the oldest cannot cause a realistic under-redaction; over-
# redaction is the accepted §4 posture and reaching the stream is already an
# upstream bug this only backstops. Callers wanting exact deregistration use
# discard_secret_value (e.g. on rotate/revoke).
_RUNTIME_MAX = 4096


def register_secret_value(value: str) -> None:
    """Register a live secret value for stream redaction (idempotent, bounded)."""
    if isinstance(value, str) and len(value) >= _RUNTIME_MIN_LEN \
            and value not in _RUNTIME_VALUES:
        _RUNTIME_VALUES.append(value)
        if len(_RUNTIME_VALUES) > _RUNTIME_MAX:
            del _RUNTIME_VALUES[:len(_RUNTIME_VALUES) - _RUNTIME_MAX]
        _RUNTIME_VALUES.sort(key=len, reverse=True)   # longest-first scrub


def discard_secret_value(value: str) -> None:
    """Drop a registered value (rotation replaces; tests clean up)."""
    try:
        _RUNTIME_VALUES.remove(value)
    except ValueError:
        pass


def _holdback() -> int:
    """Dynamic tail hold-back: a registered value LONGER than the static 64
    would otherwise have its head released before its tail arrived."""
    return max(_HOLDBACK,
               max((len(v) for v in _RUNTIME_VALUES), default=0))


_MAX_HOLD = 4096   # NET-NEW backstop: an adversarial never-ending token would
#                    otherwise pin the buffer forever; past this we over-redact
#                    the whole buffer and move on (over-redaction is acceptable,
#                    unbounded memory is not)


def redact_text(text: str) -> str:
    """Redact a COMPLETE text: every vault-registered value, then every
    secret-shaped token, becomes ``[REDACTED]``.

    Research conformance pass 3 (G2-sbx-C4 + G2-obs-C5; pack r18
    sandboxing_guardrails C4 / observability C5, HE scenarios
    ``sandboxing_guardrails_secret_out_of_context`` and
    ``observability_no_content_export_by_default``; snapshot
    ``0bd9fa3d5fa39031``). The one redaction a tool result passes is
    ``tools.dispatch_one``'s settle step; the telemetry exporter and the hosted
    run stream apply it again to what the model wrote (arguments, text).
    Registered values go first, longest first, so a credential that contains a
    secret-shaped run is replaced whole. Control markers are a stream concern
    and stay in :class:`StreamRedactor`. Over-redaction of a non-secret that
    looks like a key is the accepted VAULT-AND-CONNECTORS §4 posture.

    Streamed text must use :class:`StreamRedactor` instead — its hold-back keeps
    a secret split across two deltas whole (G2-strm-C2)."""
    if not isinstance(text, str) or not text:
        return text
    for value in _RUNTIME_VALUES:          # vault-registered live values (§4)
        if value in text:
            text = text.replace(value, "[REDACTED]")
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text


def redact_value(value):
    """:func:`redact_text` applied to every string inside a JSON-like value
    (dicts, lists, tuples); keys and non-string leaves are kept."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: redact_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_value(v) for v in value]
    if isinstance(value, tuple):
        return tuple(redact_value(v) for v in value)
    return value


# Moved from agentogami/kernel/dispatch/redaction.py (which imports it back): the run result's redaction (`redact_result`,
# below) needs the same invisible-character handling as the tool result's, and runtime cannot import dispatch. Ported from
# agentogami tools.py:_INVISIBLE_UNICODE and sanitize_untrusted_text (L575-590), unchanged: zero-width and bidi-control
# characters have no role in an error text the model must read.
_INVISIBLE_UNICODE = dict.fromkeys(
    [
        0x200B, 0x200C, 0x200D, 0x200E, 0x200F,          # zero-width + LRM/RLM
        0x202A, 0x202B, 0x202C, 0x202D, 0x202E,          # bidi embedding/override
        0x2060, 0x2061, 0x2062, 0x2063, 0x2064,          # word-joiner + invisibles
        0x2066, 0x2067, 0x2068, 0x2069,                   # bidi isolates
        0xFEFF,                                           # BOM / ZWNBSP
    ]
)


def sanitize_untrusted_text(text: str) -> str:
    """Strips invisible and steering Unicode from untrusted text."""
    return text.translate(_INVISIBLE_UNICODE)


# The bidi override, embedding and isolate controls (Trojan Source): no clean text needs them, so they are stripped from every
# string result, secret or not. U+200E/U+200F (the direction marks), U+200C (ZWNJ, mandatory in Persian) and U+200D (ZWJ) stay.
_BIDI_CONTROLS = dict.fromkeys([*range(0x202A, 0x202F), *range(0x2066, 0x206A)])


def scrub_hidden(text: str, scrub=redact_text) -> str:
    """`text` with every secret in it made `[REDACTED]` by `scrub`, the invisible-character-split ones too.

    A zero-width or bidi character inside a secret ("sk-...<ZWSP>...") stops its pattern or its registered literal from
    matching, yet the reader still reads the secret. So the text is redacted twice: as it is (`a`) and as
    `sanitize_untrusted_text` leaves it (`b`), the legacy adapter's order. Redacting first and stripping afterwards is not
    enough: a split after the pattern's minimum length leaves "[REDACTED]<ZWSP>tail" and the tail would survive. When the two
    agree (`b` is `a` stripped) no hidden secret was found and `a` is returned unchanged, because those characters are real
    text in some scripts (U+200C is mandatory in Persian orthography, U+200D joins emoji) and a text with no hidden secret
    must not lose them. When they differ, `b` is returned, with the invisible characters gone, as the legacy path returned it.
    The bidi override, embedding and isolate controls (`_BIDI_CONTROLS`) are the exception: they are always stripped."""
    text = text.translate(_BIDI_CONTROLS)
    a = scrub(text)
    b = scrub(sanitize_untrusted_text(text))
    return a if b == sanitize_untrusted_text(a) else b


def redact_result(value: Any) -> Any:
    """A run's result (a JSON value: the answer text, or a structured answer) as it is stored and shown: every NUL
    removed (JSONB cannot hold one), and every string, mapping keys included, scrubbed by the rules the run's stream
    uses (`StreamRedactor._scrub`: the vault's values, the secret-shaped tokens and the secret tags), with the
    invisible-character splitting handled (`scrub_hidden`), repeated until the string stops changing. The stream and
    the transcript of a run are redacted, so its result must be too (the full-stack run, H1: `GET /api/runs/{id}`,
    `/v1/chat/completions` and the widget returned a secret the stream had hidden). Unlike `redact_payload` it never
    raises: a run's end must commit, so a string that has not settled after `_MAX_SCRUB_PASSES` passes is replaced
    whole by ``[REDACTED]`` and two keys that become one are kept apart, never stored raw. Numbers, booleans and null
    are kept; the stored messages, which the model reads back as they were, are not touched by this."""
    if isinstance(value, str):
        return _settled(value.replace("\x00", ""))
    if isinstance(value, Mapping):
        out: dict[Any, Any] = {}
        for key, item in value.items():
            clean = _settled(key.replace("\x00", "")) if isinstance(key, str) else key
            while clean in out:
                clean = f"{clean}_"
            out[clean] = redact_result(item)
        return out
    if isinstance(value, (list, tuple)):
        return [redact_result(item) for item in value]
    return value


def _settled(text: str) -> str:
    """`text` scrubbed (`scrub_hidden` over `StreamRedactor._scrub`) until a pass changes nothing; ``[REDACTED]`` if
    `_MAX_SCRUB_PASSES` passes did not settle it."""
    for _ in range(_MAX_SCRUB_PASSES):
        scrubbed = scrub_hidden(text, StreamRedactor._scrub)
        if scrubbed == text:
            return text
        text = scrubbed
    return "[REDACTED]"


class StreamRedactor:
    """Stateful, split-marker-safe redaction of streamed text.

    ``feed(chunk)`` buffers, then releases text only up to a boundary that no
    secret/marker match — complete OR still arriving — crosses: a match that
    would straddle the release cut pulls the boundary back to its start, so a
    secret is always scrubbed whole or held whole, never split. ``flush()``
    drains and scrubs the held-back tail at end-of-turn so nothing is lost.

    (Regression notes, pinned by the vault §4 fingerprint tests: an earlier
    version scrubbed only the released prefix — a secret straddling the cut
    was split into two non-matching halves and BOTH passed through. A second
    attempt scrubbed the whole buffer — the greedy open-ended patterns then
    matched a still-ARRIVING token, replaced its head and leaked its tail.)

    The hold-back window is dynamic: >= the longest static pattern prefix
    (64) and >= the longest vault-registered value (VAULT-AND-CONNECTORS §4),
    no more — holding back the whole turn is just buffering with extra steps
    and adds tail latency.
    """

    __slots__ = ("_pending",)

    def __init__(self) -> None:
        self._pending = ""

    def feed(self, chunk: str) -> str:
        """Return the redaction-safe portion of the stream so far (may be empty)."""
        self._pending += chunk
        hb = _holdback()
        if len(self._pending) <= hb:
            return ""  # not enough buffered yet to guarantee no straddle
        text = self._pending
        boundary = len(text) - hb
        spans = [(m.start(), m.end())
                 for pattern in _SECRET_PATTERNS
                 for m in pattern.finditer(text)]
        for lit in (*_RUNTIME_VALUES, *_MARKERS):
            start = text.find(lit)
            while start != -1:
                spans.append((start, start + len(lit)))
                start = text.find(lit, start + 1)
        # Pull the boundary left until no span crosses it (a span crossing a
        # moved boundary can expose earlier spans to the new cut — iterate).
        moved = True
        while moved:
            moved = False
            for s, e in spans:
                if s < boundary < e:
                    boundary, moved = s, True
        if len(text) - boundary > hb + _MAX_HOLD:      # adversarial backstop
            out, self._pending = self._scrub(text), ""
            return out
        if boundary <= 0:
            return ""
        safe, self._pending = text[:boundary], text[boundary:]
        return self._scrub(safe)

    def flush(self) -> str:
        """Scrub and return the remaining held-back tail (call once at STOP)."""
        out, self._pending = self._scrub(self._pending), ""
        return out

    @staticmethod
    def _scrub(text: str) -> str:
        text = redact_text(text)           # values + patterns (one definition)
        for marker in _MARKERS:
            text = text.replace(marker, "")
        return text


# --------------------------------------------------------------------------- #
# Event payloads (02.20)
# --------------------------------------------------------------------------- #

def redact_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """A copy of the JSON object ``payload`` in which every string, at any depth and mapping keys
    included, is made safe to store. Each string goes through two steps, in this order:

    1. Every NUL (``"\\x00"``) is removed, because PostgreSQL JSONB cannot hold U+0000: a flush that
       carried one would fail on every retry and roll back the emitter's whole transaction. It goes
       first, so a NUL spliced into a secret cannot keep the patterns from matching it.
    2. `StreamRedactor._scrub` is applied until the string stops changing (`_scrub_until_stable`): each
       registered value and each secret-shaped token becomes ``[REDACTED]``, and the secret tags are
       removed. One pass is not enough, because removing a tag can join the halves of a secret that the
       tag had split: the patterns missed the broken token, and the joined one is only caught by the
       next pass. At most 8 passes; a string that still changes after the 8th raises ``ValueError``.

    Numbers, booleans and null are kept, tuples become lists, and the caller's object is not changed.

    Two keys that become the same key once cleaned raise ``ValueError``, because one value would
    silently replace the other. Like any other error here, it reaches `emit`'s caller and nothing is
    queued: a payload that cannot be redacted is never written raw (Hermes
    `agent/monitoring/redaction.py`: redaction "fails CLOSED so a broken redactor never emits the raw
    string"). No message repeats the payload.
    """
    return _redact_json(payload)


# NET-NEW (docs/REFERENCE-PARAMETERS.md has no redaction parameters): how many times
# `_scrub_until_stable` applies the scrub. Rationale: each pass peels one layer of nested secret tags,
# and nothing legitimate nests them at all, so 8 leaves room for a few accidental layers (6 deep still
# converges, with the pass that sees it is stable) and ends a hostile chain at a bounded cost.
_MAX_SCRUB_PASSES = 8


def _scrub_until_stable(text: str) -> str:
    """``StreamRedactor._scrub(text)`` repeated until a pass changes nothing, at most `_MAX_SCRUB_PASSES`
    passes. Raises ``ValueError`` (fail closed, the message without the text) when the 8th pass still
    changed it: a string that has not settled is never stored."""
    for _ in range(_MAX_SCRUB_PASSES):
        scrubbed = StreamRedactor._scrub(text)
        if scrubbed == text:
            return text
        text = scrubbed
    raise ValueError(
        f"a string in the event payload still changed after {_MAX_SCRUB_PASSES} redaction passes, so it "
        "cannot be shown to hold no secret; the payload is refused"
    )



# text cannot hold a NUL", so `text.replace("\x00", "")` before the text is saved); hermes-agent@0a374d167
# cron/lifecycle_guard.py (L1046-1047) strips NUL the same way from bytes it scans. With changes: it
# covers every string and key of a JSON payload, and runs before the scrub.
def _clean_text(text: str) -> str:
    return _scrub_until_stable(text.replace("\x00", ""))


def _redact_json(value: Any) -> Any:
    if isinstance(value, str):
        return _clean_text(value)
    if isinstance(value, Mapping):
        out: dict[Any, Any] = {}
        for key, item in value.items():
            clean = _clean_text(key) if isinstance(key, str) else key
            if clean in out:
                raise ValueError(
                    "two keys of the event payload become the same key once redacted; a value would be "
                    "lost, so the payload is refused"
                )
            out[clean] = _redact_json(item)
        return out
    if isinstance(value, (list, tuple)):
        return [_redact_json(item) for item in value]
    return value
