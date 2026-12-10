"""Fail-closed `extra_params` denylist & bounding (WP1 F5; docs/REFERENCE-PARAMETERS.md "Extra provider parameters").

Power users in Developer Inspector Mode may supply vendor-specific JSON knobs for Day-0 model releases (such as
`top_p`, `top_k`, `seed`, `presence_penalty`, `frequency_penalty`), but kernel-owned governance, routing, auth,
streaming, tool, thinking, and token-budget keys are always refused (never silently dropped).
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import Any

__all__ = [
    "EXTRA_PARAMS_DENYLIST",
    "EXTRA_PARAMS_MAX_BYTES",
    "EXTRA_PARAMS_MAX_DEPTH",
    "EXTRA_PARAMS_MAX_KEYS",
    "ExtraParamsRefused",
    "validate_extra_params",
]

EXTRA_PARAMS_MAX_BYTES = 2_048
EXTRA_PARAMS_MAX_KEYS = 16
EXTRA_PARAMS_MAX_DEPTH = 2

EXTRA_PARAMS_DENYLIST: frozenset[str] = frozenset({
    "model",
    "messages",
    "system",
    "input",
    "contents",
    "prompt",
    "tools",
    "tool_choice",
    "tool_config",
    "parallel_tool_calls",
    "stream",
    "stream_options",
    "max_tokens",
    "max_completion_tokens",
    "max_output_tokens",
    "thinking",
    "reasoning",
    "reasoning_effort",
    "anthropic_thinking",
    "anthropic_effort",
    "anthropic_cache_instructions",
    "anthropic_cache_messages",
    "openai_reasoning_effort",
    "google_thinking_config",
    "options",
    "num_ctx",
    "api_key",
    "headers",
    "extra_headers",
    "base_url",
    "timeout",
})


class ExtraParamsRefused(ValueError):
    """Raised when `extra_params` violates kernel governance bounds or attempts to override a kernel-owned key."""


def _check_value(value: Any, *, depth: int) -> Any:
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ExtraParamsRefused("extra_params numbers must be finite JSON values")
        return value
    if isinstance(value, (list, tuple)):
        if depth >= EXTRA_PARAMS_MAX_DEPTH:
            raise ExtraParamsRefused(f"extra_params exceeds maximum nesting depth ({EXTRA_PARAMS_MAX_DEPTH})")
        if len(value) > EXTRA_PARAMS_MAX_KEYS:
            raise ExtraParamsRefused(f"extra_params list exceeds {EXTRA_PARAMS_MAX_KEYS} items")
        return [_check_value(item, depth=depth + 1) for item in value]
    if isinstance(value, Mapping):
        if depth >= EXTRA_PARAMS_MAX_DEPTH:
            raise ExtraParamsRefused(f"extra_params exceeds maximum nesting depth ({EXTRA_PARAMS_MAX_DEPTH})")
        if len(value) > EXTRA_PARAMS_MAX_KEYS:
            raise ExtraParamsRefused(f"extra_params object exceeds {EXTRA_PARAMS_MAX_KEYS} keys")
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str) or not k.strip():
                raise ExtraParamsRefused("extra_params keys must be non-empty strings")
            key_norm = k.strip()
            if key_norm.lower() in EXTRA_PARAMS_DENYLIST:
                raise ExtraParamsRefused(
                    f"extra_params key {key_norm!r} is owned by the kernel gateway and cannot be overridden"
                )
            cleaned[key_norm] = _check_value(v, depth=depth + 1)
        return cleaned
    raise ExtraParamsRefused(f"extra_params contains unsupported type {type(value).__name__}")


def validate_extra_params(raw: Mapping[str, Any] | str | None) -> dict[str, Any]:
    """Validate and normalize `extra_params`, returning a clean shallow-copied dict (`{}` when None/empty) or raising
    `ExtraParamsRefused`."""
    if raw is None or raw == "" or raw == {}:
        return {}
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return {}
        if len(stripped.encode("utf-8")) > EXTRA_PARAMS_MAX_BYTES:
            raise ExtraParamsRefused(f"extra_params exceeds {EXTRA_PARAMS_MAX_BYTES} bytes")
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ExtraParamsRefused("extra_params must be valid JSON") from exc
    elif isinstance(raw, Mapping):
        parsed = dict(raw)
    else:
        raise ExtraParamsRefused("extra_params must be a JSON object")

    if not isinstance(parsed, Mapping):
        raise ExtraParamsRefused("extra_params must be a JSON object")
    if len(parsed) > EXTRA_PARAMS_MAX_KEYS:
        raise ExtraParamsRefused(f"extra_params may contain at most {EXTRA_PARAMS_MAX_KEYS} top-level keys")

    validated = _check_value(parsed, depth=0)
    encoded = json.dumps(validated, separators=(",", ":")).encode("utf-8")
    if len(encoded) > EXTRA_PARAMS_MAX_BYTES:
        raise ExtraParamsRefused(f"extra_params exceeds {EXTRA_PARAMS_MAX_BYTES} bytes")
    return dict(validated)
