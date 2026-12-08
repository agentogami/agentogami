"""Provider usage reaches the model response intact: the `genai-prices` pin (work item 00.5 review fix).

pydantic-ai reads a provider's usage through `RequestUsage.extract`, which calls `genai-prices`
and, when extraction raises, swallows the error and returns zero usage (`pydantic_ai/usage.py`,
`RequestUsage.extract`). Budgets settle from that usage (design §9.3), so a zero bills a
paid call at nothing. `genai-prices` is a transitive dependency that floats (`>=0.0.62`), and
0.1.10 (what an unpinned install got on 2026-10-12) breaks on every OpenAI chat or Responses
payload: `RequestUsage(**…)` gets an `output_reasoning_tokens` argument it does not know, the
`TypeError` is swallowed, and the turn reports 0 in and 0 out. reference pinned 0.0.71 after the
same regression zeroed its billing.

The payloads below are built the way pydantic-ai builds them, offline and with no provider SDK:
`pydantic_ai/models/openai.py:_map_usage` (L4223) passes `dict(model=…, usage=<the usage object
dumped to a dict>)` with `api_flavor='chat'` or `'responses'`, and
`pydantic_ai/models/anthropic.py:_map_usage` (L2123) passes the token counts it flattens. The
`kernel` extra pins `genai-prices` (`tests/test_project_metadata.py` fails if the pin is dropped
or loosened); these tests prove that the pinned version extracts usage.
"""

from __future__ import annotations

from importlib import metadata
from typing import Any

import pytest

OPENAI_KWARGS: dict[str, Any] = {
    "provider": "openai",
    "provider_url": "https://api.openai.com/v1/",
    "provider_fallback": "openai",
}


@pytest.fixture(scope="module")
def extract():
    try:
        from pydantic_ai.usage import RequestUsage
    except ModuleNotFoundError:
        pytest.fail("pydantic-ai-slim is not importable: install the kernel extra: pip install -e '.[kernel]'")
    return RequestUsage.extract


def _installed_genai_prices() -> str:
    try:
        return metadata.version("genai-prices")
    except metadata.PackageNotFoundError:
        return "not installed"


def _assert_in_out(usage: Any, input_tokens: int, output_tokens: int) -> None:
    assert (usage.input_tokens, usage.output_tokens) == (input_tokens, output_tokens), (
        f"extracted usage is {usage!r}, want {input_tokens} in and {output_tokens} out. "
        "RequestUsage.extract returns zero usage when genai-prices raises; "
        f"genai-prices {_installed_genai_prices()} is installed, and the kernel extra must pin 0.0.71 "
        "(00.5 review fix)"
    )


def test_openai_chat_turn_with_reasoning_tokens_reports_its_usage(extract) -> None:
    # What ChatCompletion.usage.model_dump(exclude_none=True) yields for a reasoning model.
    usage_data = {
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "total_tokens": 150,
        "prompt_tokens_details": {"audio_tokens": 0, "cached_tokens": 0},
        "completion_tokens_details": {
            "accepted_prediction_tokens": 0,
            "audio_tokens": 0,
            "reasoning_tokens": 30,
            "rejected_prediction_tokens": 0,
        },
    }
    usage = extract(dict(model="gpt-5", usage=usage_data), api_flavor="chat", **OPENAI_KWARGS)
    _assert_in_out(usage, 100, 50)


def test_openai_chat_turn_with_zero_reasoning_tokens_reports_its_usage(extract) -> None:
    # OpenAI returns reasoning_tokens=0 even for ordinary models: zero is enough to trigger the bug.
    usage_data = {
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "total_tokens": 150,
        "prompt_tokens_details": {"audio_tokens": 0, "cached_tokens": 0},
        "completion_tokens_details": {
            "accepted_prediction_tokens": 0,
            "audio_tokens": 0,
            "reasoning_tokens": 0,
            "rejected_prediction_tokens": 0,
        },
    }
    usage = extract(dict(model="gpt-4o", usage=usage_data), api_flavor="chat", **OPENAI_KWARGS)
    _assert_in_out(usage, 100, 50)


def test_openai_responses_turn_reports_its_usage(extract) -> None:
    # What ResponseUsage.model_dump(exclude_none=True) yields.
    usage_data = {
        "input_tokens": 100,
        "output_tokens": 50,
        "total_tokens": 150,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens_details": {"reasoning_tokens": 30},
    }
    usage = extract(dict(model="gpt-5", usage=usage_data), api_flavor="responses", **OPENAI_KWARGS)
    _assert_in_out(usage, 100, 50)


def test_anthropic_turn_reports_input_output_and_cache_tokens(extract) -> None:
    # anthropic.py:_map_usage flattens the usage into these four counts. The cache counts come
    # back as cache_write_tokens and cache_read_tokens (its comment at L2155), and RequestUsage
    # counts them inside input_tokens too: 100 uncached + 20 written + 30 read = 150.
    usage_data = {
        "input_tokens": 100,
        "output_tokens": 50,
        "cache_creation_input_tokens": 20,
        "cache_read_input_tokens": 30,
    }
    usage = extract(
        dict(model="claude-sonnet-4-5", usage=usage_data),
        provider="anthropic",
        provider_url="https://api.anthropic.com",
        provider_fallback="anthropic",
    )
    _assert_in_out(usage, 150, 50)
    assert (usage.cache_write_tokens, usage.cache_read_tokens) == (20, 30)
