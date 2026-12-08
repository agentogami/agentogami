"""Prompt-cache measurement (cache audit 2026-10-18, gap 4; 02.97; gateway-budget.md section 4).

Two things the gateway did not tell anyone: what each model call read from and wrote to the provider's cache, and
where a request stopped sharing the prefix of the one before it.

(a) Usage. Every settled model call (`GovernedModel._settle`):
- carries its token buckets into its settlement (`settlement_usage`: input, output, cache read, cache write; the
  `attempt.settled` event's `usage`, `budget/brake.py:settle`), so each attempt's record holds what it cost as well
  as what it read and wrote, and a run's totals are the sum over its attempts (`budget.cache_usage`);
- logs one line (`log_settled`), Hermes's per-call line: the call's input, its uncached part, its cache reads and
  writes, its output and its hit rate (cache reads over input), with the run, the attempt, the role and the model as
  structured fields (`extra`, read by `observability.JsonLogFormatter`). No prompt text, no key.

(b) The break detector. Before each request is sent (`watch_prefix`), the request's fingerprint
(`events/fingerprint.py`: entry 0 the model, instructions and tools, then one hash per history message) is compared
with the previous request of the same conversation: the session's own (a child run's own run), the same model role,
in this worker. When it differs inside the previous request's length, the provider can read none of the cache past
that point, and one `cache.prefix_changed` line names where (`at`, the first changed entry; 0 is the tool list or the
instructions) and `previous_len`. A request the tail projected (compaction or shortening, on purpose) is recorded and
not reported; the step-limit summary (no tools, by design) is neither. Nothing is sent differently.

The fingerprints live in this worker's memory, bounded (`PREFIX_SESSIONS`, least recently seen dropped), as Hermes
keeps its session counters on the agent: a conversation whose next turn runs on another worker, or after a restart,
starts again with no previous request, so it can be missed, never reported falsely (a history that still holds is
still a prefix of the request it grew into). A log line, not an event: a new event type is a contract change (spec 01
section 4.2), for root to take if the line proves its worth.

Benchmark: hermes-agent@0a374d16 agent/turn_usage.py:record_response_usage (L191-209: `API call #n: model=...
in=... out=... cache=read/prompt (pct%) write=...` after every call; the session's read and write totals beside it,
L170-177) and
first_changed_index (L95-185; `history_prefix_changed_at` and `history_prev_message_count` on the model-attempt row,
`first_request_measures` L188-230), with changes: the counts also ride the attempt's settlement record, the break is a
log line with reference's two numbers, and every request is compared, not only a run's first.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from typing import Final

from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.usage import RequestUsage

from agentogami.contracts import RunDeps
from agentogami.kernel.budget import summarizing
from agentogami.kernel.events.fingerprint import first_changed_index, request_header, request_history
from agentogami.kernel.gateway.cache import conversation_of

__all__ = ["PREFIX_HASHES", "PREFIX_SESSIONS", "PrefixWatch", "log_settled", "prefixes", "settlement_usage", "watch_prefix"]

logger = logging.getLogger(__name__)

PREFIX_SESSIONS: Final = 4096
"""How many conversations' last fingerprints a worker keeps (see the module docstring)."""


def settlement_usage(usage: RequestUsage) -> dict[str, int]:
    """The token buckets a model attempt's settlement records (`Budget.settle(usage=...)`): the provider's input
    (cache reads and writes included, as the SDK counts it), its output, and its cache reads and writes; a count below
    zero is a malformed reply and is recorded as none, as `pricing.usage_cost` prices it."""
    return {
        "input_tokens": max(usage.input_tokens, 0),
        "output_tokens": max(usage.output_tokens, 0),
        "cache_read_tokens": max(usage.cache_read_tokens, 0),
        "cache_write_tokens": max(usage.cache_write_tokens, 0),
    }


def _pct(part: int, whole: int) -> float:
    return round(100 * part / whole, 1) if whole > 0 else 0.0


def log_settled(deps: RunDeps, attempt_id: str, role: str, model: str, usage: RequestUsage, part: int = 1) -> None:
    """One line for a settled model call (see the module docstring, (a)). Never raises: a paid call is not failed by
    its own measurement (only the error's class is logged). `part` is the call's place in a continued answer ((b)): the line ends
    with ` part=<n>` from the second part on, so a long answer's cost reads part by part."""
    try:
        _log_settled(deps, attempt_id, role, model, usage, part)
    except Exception as error:  # noqa: BLE001
        logger.warning("cache usage line skipped for attempt %s: %s", attempt_id, type(error).__name__)


def _log_settled(deps: RunDeps, attempt_id: str, role: str, model: str, usage: RequestUsage, part: int = 1) -> None:
    # Pattern from hermes-agent@0a374d16 agent/turn_usage.py:record_response_usage (L191-209): in, out, cache reads of
    # the prompt with their percentage, and the writes ("write= is the money").
    counts = settlement_usage(usage)
    uncached = max(counts["input_tokens"] - counts["cache_read_tokens"] - counts["cache_write_tokens"], 0)
    hit = _pct(counts["cache_read_tokens"], counts["input_tokens"])
    logger.info(
        "model call settled: run=%s attempt=%s role=%s model=%s in=%d uncached=%d cache_read=%d cache_write=%d "
        "out=%d hit=%.1f%%%s",
        deps.identity.run_id, attempt_id, role, model, counts["input_tokens"], uncached, counts["cache_read_tokens"],
        counts["cache_write_tokens"], counts["output_tokens"], hit, f" part={part}" if part > 1 else "",
        extra={"event": "cache.usage", "run_id": deps.identity.run_id, "attempt_id": attempt_id, "role": role,
               "model": model, "uncached_tokens": uncached, "hit_pct": hit, "part": part, **counts},
    )


PREFIX_HASHES: Final = 512
"""How many hashes a worker keeps of one conversation's last request: entry 0 (the header) and the newest 511 message
hashes (review M4). A change older than those is not seen; a history that long has rarely kept its prefix anyway."""


class PrefixWatch:
    """The last request fingerprint of each conversation, at most `size` of them, each cut to `hashes` entries (see
    the module docstring, (b))."""

    def __init__(self, size: int = PREFIX_SESSIONS, hashes: int = PREFIX_HASHES) -> None:
        self._size = size
        self._hashes = hashes
        # key -> (the request's length, the index of the first kept message hash, entry 0, the kept message hashes)
        self._last: OrderedDict[tuple[str, ...], tuple[int, int, str, tuple[str, ...]]] = OrderedDict()

    def observe(self, key: tuple[str, ...], current: tuple[str, ...], *, projected: bool) -> tuple[int, int] | None:
        """Record `current` as `key`'s last request; `(at, previous_len)` when it differs from the previous one inside
        that one's length and is not `projected`, else None. Only the kept part of the previous request is compared:
        entry 0, then its newest message hashes (`first_changed_index` over that window)."""
        previous = self._last.pop(key, None)
        start = max(1, len(current) - (self._hashes - 1))
        self._last[key] = (len(current), start, current[0] if current else "", current[start:])
        while len(self._last) > self._size:
            self._last.popitem(last=False)
        if previous is None or projected or not current:
            return None
        length, first, header, kept = previous
        if current[0] != header:
            return 0, length
        at = first_changed_index(list(kept), list(current[first:]))
        if at is None or first + at >= length:
            return None
        return first + at, length

    def clear(self) -> None:
        self._last.clear()


prefixes = PrefixWatch()
"""This worker's watch (see the module docstring, (b))."""


def watch_prefix(deps: RunDeps, role: str, model: str, parameters: ModelRequestParameters) -> None:
    """Compare the request about to be sent with the conversation's previous one and log a break (see the module
    docstring, (b)). A request with no tail's history view (a direct call of the model, outside an engine) and the
    step-limit summary are not watched. Never raises: the request is sent whatever the watch meets (only the error's
    class is logged)."""
    try:
        _watch_prefix(deps, role, model, parameters)
    except Exception as error:  # noqa: BLE001
        logger.warning("cache prefix watch skipped for this request: %s", type(error).__name__)


def _watch_prefix(deps: RunDeps, role: str, model: str, parameters: ModelRequestParameters) -> None:
    view = request_history.get()
    if view is None or summarizing() is not None:
        return
    identity = deps.identity
    principal = identity.principal
    key = (principal.client_id, principal.tenant_id, conversation_of(identity), role)
    changed = prefixes.observe(key, (request_header(model, parameters), *view.hashes), projected=view.projected)
    if changed is None:
        return
    at, previous_len = changed
    logger.info(
        "cache.prefix_changed: run=%s role=%s model=%s at=%d previous_len=%d",
        identity.run_id, role, model, at, previous_len,
        extra={"event": "cache.prefix_changed", "run_id": identity.run_id, "role": role, "model": model, "at": at,
               "previous_len": previous_len},
    )
