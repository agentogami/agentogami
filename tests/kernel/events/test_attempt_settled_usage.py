"""Issue #160, request 8: `attempt.settled.usage.input_tokens` INCLUDES cache reads and cache writes, on both wires.

The uncached input is `input_tokens - cache_read_tokens - cache_write_tokens`. This pins the statement the event registry
(`EventType.ATTEMPT_SETTLED`) and gateway-budget.md section 4 make: the usage a settlement records
(`gateway/cache_metrics.py:settlement_usage`) holds an input at least as large as the two cache counts together, for
what pydantic_ai reports on the Anthropic wire and on the OpenAI wire. (The settled event's payload itself is pinned
by `tests/kernel/context/test_cache_measurement.py`; the OpenAI wire's cache write count, which the SDK does not map, by
`tests/kernel/gateway/test_provider_types.py`.)
"""

from __future__ import annotations

from typing import Any

from pydantic_ai.usage import RequestUsage

from agentogami.kernel.gateway.cache_metrics import settlement_usage


def _anthropic() -> RequestUsage:
    # Anthropic reports 100 fresh input tokens beside 20 written and 30 read; pydantic_ai adds all three into input_tokens.
    return RequestUsage.extract(
        dict(model="claude-sonnet-4-5", usage={
            "input_tokens": 100, "output_tokens": 50, "cache_creation_input_tokens": 20, "cache_read_input_tokens": 30}),
        provider="anthropic", provider_url="https://api.anthropic.com", provider_fallback="anthropic")


def _openai() -> RequestUsage:
    # OpenAI's prompt_tokens already holds the 30 cached tokens.
    return RequestUsage.extract(
        dict(model="gpt-5", usage={
            "prompt_tokens": 150, "completion_tokens": 50, "total_tokens": 200, "prompt_tokens_details": {"cached_tokens": 30}}),
        api_flavor="chat", provider="openai", provider_url="https://api.openai.com/v1/", provider_fallback="openai")


def test_a_settled_attempts_input_includes_its_cache_reads_and_writes_on_both_wires() -> None:
    for wire, usage, uncached in (("anthropic", _anthropic(), 100), ("openai", _openai(), 120)):
        counts: dict[str, Any] = settlement_usage(usage)
        assert counts["cache_read_tokens"] == 30, wire
        assert counts["input_tokens"] >= counts["cache_read_tokens"] + counts["cache_write_tokens"], wire
        assert counts["input_tokens"] - counts["cache_read_tokens"] - counts["cache_write_tokens"] == uncached, wire
