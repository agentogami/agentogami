"""T02.90, the price seams compose hands `build_model` (gateway-budget.md section 5 rows 02.53, the bound,
and 02.55, the cost; design section 7.2 steps 1 and 5, section 9.1 L919, section 9.2).

- `usage_cost(prices)`: the reported usage times the deploy file's prices, in integer micro-units per
  Mtok, rounded up to the micro-unit. Cache reads and writes are priced at their own rates; the
  uncached input is the input the provider reports less them (pydantic_ai's `input_tokens` counts
  them in). No usage reported is an unknown cost: `None`, so the hold stays.
- `request_bound(prices, max_output)`: the attempt's input tokens (the gateway's estimate of the request,
  Hermes's, plus a fixed allowance for the provider's own framing: 02.53) at the dearest input rate, and
  the full output limit at the output rate, rounded up.
"""

from __future__ import annotations

from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.usage import RequestUsage

from agentogami.contracts import Cost
from agentogami.kernel.events.estimate import estimate_request_tokens
from agentogami.kernel.gateway import BoundFn
from agentogami.kernel.gateway.pricing import Prices, request_bound, usage_cost

# The framing allowance (tokens) the bound adds to a request, pinned as the literal 1000 and not imported
# from the module: lowering the module's `FRAMING_TOKENS` must fail these tests.
FRAMING = 1000
PRICES = Prices(currency="USD", input=400_000, output=2_000_000, cache_read=40_000, cache_write=800_000)


def _response(**usage: int) -> ModelResponse:
    return ModelResponse(parts=[TextPart("ok")], usage=RequestUsage(**usage))


def test_cost_is_usage_times_prices_rounded_up() -> None:
    # 100 uncached input at 0.4, 30 cache reads at 0.04, 10 cache writes at 0.8 and 20 output at 2.0
    # micro-units a token: 40 + 1.2 + 8 + 40 = 89.2, rounded up to 90.
    response = _response(input_tokens=140, cache_read_tokens=30, cache_write_tokens=10, output_tokens=20)
    assert usage_cost(PRICES)(response) == Cost(amount=90, currency="USD")
    # One output token is 2 micro-units; one input token 0.4, which rounds up to 1.
    assert usage_cost(PRICES)(_response(output_tokens=1)) == Cost(amount=2, currency="USD")
    assert usage_cost(PRICES)(_response(input_tokens=1)) == Cost(amount=1, currency="USD")


def test_cost_unknown_when_no_usage_is_reported() -> None:
    assert usage_cost(PRICES)(_response()) is None


def _request(text: str) -> list[ModelRequest]:
    return [ModelRequest(parts=[UserPromptPart(text)], instructions="Count words.")]


def _held(bound: BoundFn, messages: list[ModelRequest], parameters: ModelRequestParameters | None = None) -> Cost:
    """The bound the gateway holds for `messages` (02.53, `GovernedModel._admitted`): priced from the request's
    estimate plus the framing allowance."""
    return bound(estimate_request_tokens(messages, parameters or ModelRequestParameters()) + FRAMING, None)


def test_bound_holds_the_full_output_at_the_dearest_input_rate() -> None:
    bound = request_bound(PRICES, max_output_tokens=1000)
    # 5,000 input tokens padded by a quarter (6,250: `INPUT_PAD`) at the cache-write rate (0.8 micro-units), the
    # dearest of the three input rates, and the whole output limit, 1,000 tokens at 2 micro-units.
    assert bound(5_000, None) == Cost(amount=6_250 * 8 // 10 + 1000 * 2, currency="USD")
    # A larger max_tokens asked for in the run's settings is held instead; a smaller one is not.
    assert bound(5_000, {"max_tokens": 4000}).amount == bound(5_000, None).amount + 3000 * 2
    assert bound(5_000, {"max_tokens": 10}) == bound(5_000, None)
    # Rounded up to the micro-unit: one input token (1.25 padded) at 0.8 holds 1; two (2.5) hold 2.
    assert request_bound(PRICES, max_output_tokens=0)(1, None).amount == 1
    assert request_bound(PRICES, max_output_tokens=0)(2, None).amount == 2


def test_the_bound_holds_a_cold_full_history_write_above_its_actual() -> None:
    """Review M2: the estimate can be under the real count (Persian and Greek text count more tokens than Hermes's
    quarter-token rule), and a cold request writes its whole history to the cache, all of it at the write price. At
    the gateway's 1.25x write price (gap 5), the quarter pad keeps the hold above that actual for a real count up to
    1.25 times the estimate, the whole output limit included."""
    brain = Prices(currency="USD", input=800_000, output=4_000_000, cache_read=80_000, cache_write=1_000_000)
    estimate, limit = 40_000, 8_192
    real = estimate * 5 // 4  # the estimate undercounts by a fifth of the real count
    bound = request_bound(brain, max_output_tokens=limit)(estimate, None)
    cold = usage_cost(brain)(ModelResponse(parts=[TextPart("ok")], usage=RequestUsage(
        input_tokens=real, cache_write_tokens=real, output_tokens=limit)))
    assert cold is not None and cold.amount <= bound.amount, (cold, bound)
    # Without the pad the same hold would sit under it: the margin the 2.0x write price used to give.
    unpadded = estimate * brain.cache_write // 1_000_000 + limit * brain.output // 1_000_000
    assert unpadded < cold.amount


def test_bound_grows_with_the_request_and_its_tools() -> None:
    """Priced from the gateway's estimate (Hermes's, 02.53): a quarter token an ASCII byte of the text and of
    each tool definition."""
    bound = request_bound(PRICES, max_output_tokens=10)
    small = _held(bound, _request("hi")).amount
    large = _held(bound, _request("hi " * 5000)).amount
    # 14,998 more bytes of text: a quarter token each, at 0.8 micro-units.
    assert large - small >= (len("hi " * 5000) - len("hi")) // 4 * 800_000 // 1_000_000
    tool = ToolDefinition(name="text.word_count", description="d" * 4000, parameters_json_schema={"type": "object"})
    with_tool = _held(bound, _request("hi"), ModelRequestParameters(function_tools=[tool])).amount
    assert with_tool - small >= 4000 // 4 * 800_000 // 1_000_000


def test_bound_covers_the_cost_of_any_reply_within_its_estimate() -> None:
    """The bound is at least the cost of a reply that reads as many tokens as the request's estimate plus
    the framing allowance, all of them cache writes, and writes the whole output limit."""
    messages = _request("the quick brown fox " * 50)
    tokens = estimate_request_tokens(messages, ModelRequestParameters()) + FRAMING
    held = request_bound(PRICES, max_output_tokens=500)(tokens, None)
    worst = usage_cost(PRICES)(_response(input_tokens=tokens, cache_write_tokens=tokens, output_tokens=500))
    assert worst is not None and held.amount >= worst.amount
