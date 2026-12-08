"""The price seams `build_model` takes (work items 02.90, 02.53 and 02.55; gateway-budget.md section 5 rows
02.53 and 02.55; design section 7.2 steps 1 and 5, section 9.1 L919, section 9.2).

Prices are the deploy file's: integer micro-units of the deployment's currency per million tokens
(gateway-budget.md section 4, provider config Q1), for input, output, cache reads and cache writes,
with their source and date (`compose.deploy.DeployModelSpec`, Hermes's `PricingEntry` adapted:
hermes-agent@0a374d167 agent/usage_pricing.py L104-122). The shipped `deploy/dev.yaml` holds the
owner's anthropic prices (02.55). They have no context tiers, request fee or billing route, so
Hermes's `request_cost`, `tier_threshold_tokens` and `BillingRoute` are not carried.

- `usage_cost(prices)` is the `CostFn`: the usage the response reports times the prices, rounded up
  to the micro-unit. pydantic_ai's `RequestUsage.input_tokens` counts cache reads and writes in (on
  the Anthropic wire it adds `cache_read_input_tokens` and `cache_creation_input_tokens` to
  `input_tokens`; on the OpenAI wire `prompt_tokens` already holds `cached_tokens`), so the uncached
  input is the input less both. A cache count below zero is a malformed reply, not a refund: it is priced as none
  (and the settlement does not fail on a negative `Cost`). A response that reports no usage at all has an unknown
  cost: `None`, and the whole bound stays held.
- `request_bound(prices, max_output_tokens)` is the `BoundFn` (02.53): the attempt's input tokens at the
  dearest input price, plus its full output limit at the output price, rounded up to the micro-unit. The
  input tokens come from `GovernedModel`, which counts each attempt once and fits it in the model's window
  with the same count: Hermes's rough estimate of the request (`events.estimate.estimate_request_tokens`)
  plus `FRAMING_TOKENS`. How it errs:
  - every input token is priced at the dearest of the input, cache-read and cache-write prices, so a
    cache hit only ever lowers the actual;
  - the input count is padded by a quarter (`INPUT_PAD`) before it is priced: the estimate can be under the real
    count (below), and a cold request that writes its whole history to the cache is all input at the write price.
    The pad keeps such a hold above its actual; it replaced the margin the 2.0x write price gave before cache
    writes were priced at the gateway's 1.25x (cache audit 2026-10-18, gap 5 and review M2);
  - the output is priced at the larger of the role's `max_output_tokens` and the run's `max_tokens`: the
    provider cannot write more;
  - the input count is Hermes's estimate, not a tokenizer's, and can be under the real count: Hermes's own
    calibration (`estimate_tokens_rough`'s docstring) has Greek at 0.68 and Hindi at 0.90 of it, and spec
    question Q2 stays open until it is calibrated against recorded usage (`events/estimate.py`). The
    bound is an estimate, used for holds and alerts (design section 9.2, brake mode): an actual above it is
    recorded truthfully and raises `budget.overrun` (`budget/brake.py`), never refused after the fact.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from pydantic_ai.messages import ModelResponse
from pydantic_ai.settings import ModelSettings

from agentogami.contracts import Cost
from agentogami.kernel.gateway.model import FRAMING_TOKENS, BoundFn, CostFn

__all__ = ["FRAMING_TOKENS", "INPUT_PAD", "PER_MTOK", "Prices", "request_bound", "usage_cost"]

PER_MTOK: Final = 1_000_000

INPUT_PAD: Final = (5, 4)
"""The bound's input count is the estimate times 5/4 (see the module docstring), as a ratio of integers."""


@dataclass(frozen=True)
class Prices:
    """One model's prices, in integer micro-units of `currency` per million tokens."""

    currency: str
    input: int
    output: int
    cache_read: int
    cache_write: int


def _micro_units(token_price_products: int) -> int:
    """Tokens times micro-units per Mtok, in micro-units, rounded up: a cost is never under-counted."""
    return -(-token_price_products // PER_MTOK)


def usage_cost(prices: Prices) -> CostFn:
    """The `CostFn` of `prices` (see the module docstring)."""

    # Pattern from hermes-agent@0a374d167 agent/usage_pricing.py:estimate_usage_cost (L697-712: each
    # bucket's tokens times its per-million rate, summed), with changes: integer micro-units rounded
    # up once at the end instead of `Decimal` dollars; the buckets come from pydantic_ai's
    # `RequestUsage`, whose `input_tokens` holds the cache tokens (Hermes's `CanonicalUsage.input_tokens`
    # does not, L66-77); no usage reported is an unknown cost, not a zero one; no tiers, request
    # fee or billing routes (the anthropic prices have none, 02.55).
    def cost(response: ModelResponse) -> Cost | None:
        usage = response.usage
        if usage.input_tokens == 0 and usage.output_tokens == 0:
            return None
        uncached = max(usage.input_tokens - usage.cache_read_tokens - usage.cache_write_tokens, 0)
        # A cache count below zero is a malformed reply (honesty meter: "a negative or missing write count adds
        # nothing"): the fresh input is what the provider's total leaves, and the count itself is priced as none.
        amount = (
            uncached * prices.input
            + max(usage.cache_read_tokens, 0) * prices.cache_read
            + max(usage.cache_write_tokens, 0) * prices.cache_write
            + usage.output_tokens * prices.output
        )
        return Cost(amount=_micro_units(amount), currency=prices.currency)

    return cost


def request_bound(prices: Prices, max_output_tokens: int) -> BoundFn:
    """The `BoundFn` of `prices` for a role whose output limit is `max_output_tokens` (see the module
    docstring)."""
    dearest_input = max(prices.input, prices.cache_read, prices.cache_write)

    # Pattern from hermes-agent@0a374d167 agent/usage_pricing.py:estimate_usage_cost (L697-712: each bucket's
    # tokens times its per-million rate, summed), with changes: the tokens are the attempt's estimate before
    # sending (all its input at the dearest input rate, the whole output limit at the output rate), not the
    # usage reported after; integer micro-units rounded up once instead of `Decimal` dollars.
    def bound(input_tokens: int, model_settings: ModelSettings | None) -> Cost:
        output_tokens = max(max_output_tokens, (model_settings or {}).get("max_tokens") or 0)
        pad, per = INPUT_PAD
        # Integer micro-units, rounded up once: (input x 5/4 x dearest + output x price) / Mtok.
        amount = input_tokens * dearest_input * pad + output_tokens * prices.output * per
        return Cost(amount=-(-amount // (per * PER_MTOK)), currency=prices.currency)

    return bound
