"""A build is refused when its per-answer cap is below two bounds of its own first request on its
main role, so the gateway's retry can be admitted once after a failure whose billing is unknown. The live agent had a
USD 0.05 cap against a USD 0.10 bound: a stalled call left no room for the retry.

Each test is the attack or its edge: a few-cents cap on a Sonnet main role is refused with the minimum named; exactly that minimum
passes and one cent below does not; a cheaper model has a lower floor; a bigger tool set a higher one.
"""
from __future__ import annotations

import re
from decimal import Decimal

import pytest
from test_validate import SONNET, _deploy, _model, _raw_deploy, _raw_spec, _spec, validate

from agentogami.kernel.compose.validation import RETRY_FLOOR_RULE, with_retry_floor

# Sonnet 5.5's list prices as the brain's own deploy files carry them (clients/brain/deploy/dev.yaml), and its 4,096 output
LIST = {"currency": "USD", "input": 2_000_000, "output": 10_000_000, "cache_read": 100_000, "cache_write": 4_000_000}
CHEAP = {"currency": "USD", "input": 100_000, "output": 500_000, "cache_read": 10_000, "cache_write": 125_000}
MINIMUM = re.compile(r"each answer needs a cap of at least USD (\d+\.\d\d): every model call reserves at least USD (\d+\.\d\d), "
                     r"more as the conversation grows, until the provider reports its cost")


def _report(per_run, *, prices=LIST, modules=("compose_probe_tools",), design=True):
    spec, deploy = _raw_spec(), _raw_deploy("test")
    spec["models"]["main"]["max_output_tokens"] = 4096
    spec["budget"] = {"mode": "brake", "currency": "USD", "per_run": per_run, "per_deployment_day": 50.0}
    spec["tools"] = {"modules": list(modules)}
    _model(deploy, SONNET).update(prices=dict(prices), max_output=4096)
    report = validate(_spec(spec), _deploy(deploy))
    return with_retry_floor(report) if design else report


def _floor(report):
    [refusal] = [item for item in report.refusals if item.rule == RETRY_FLOOR_RULE]
    found = MINIMUM.fullmatch(refusal.message)
    assert found and refusal.where == "budget.per_run", refusal
    assert found.group(1) in refusal.hint, "the hint names the minimum the brain proposes on the card"
    return Decimal(found.group(1)), Decimal(found.group(2))


@pytest.mark.parametrize("module", ["compose_probe_tools"])
def test_a_few_cents_cap_on_a_sonnet_main_role_is_refused_with_the_minimum_named(module):
    least, per_call = _floor(_report(0.05))
    # the output limit alone reserves 4,096 x USD 10 per million = USD 0.041; the agent's own request adds its input
    assert per_call >= Decimal("0.05") and least >= 2 * Decimal("0.041") and least > Decimal("0.05")
    assert least <= 2 * per_call, "two bounds, rounded up to the cent"


def test_exactly_the_minimum_passes_and_one_cent_below_does_not():
    least, _ = _floor(_report(0.05))
    assert RETRY_FLOOR_RULE not in {item.rule for item in _report(float(least)).refusals}
    _floor(_report(float(least - Decimal("0.01"))))


def test_a_cheaper_main_model_has_a_lower_floor():
    dear, _ = _floor(_report(0.0001))
    cheap, _ = _floor(_report(0.0001, prices=CHEAP))
    assert cheap < dear


def test_a_bigger_tool_set_gives_a_higher_floor():
    """The floor is the agent's own first request: each tool definition adds its name, description and schema (in micro-units,
    below the cent the sentence rounds to)."""
    from agentogami.kernel.compose.tools import gather_bindings
    from agentogami.kernel.compose.validation import _resolve, retry_floor
    spec, deploy = _raw_spec(), _raw_deploy("test")
    _model(deploy, SONNET).update(prices=dict(LIST), max_output=4096)
    main, _ = _resolve(f"anthropic:{SONNET}", _deploy(deploy), 4096)
    floors = []
    for modules in (("compose_probe_tools",), ("compose_probe_tools", "compose_probe_write", "compose_probe_asks")):
        bindings, problems = gather_bindings(list(modules))
        assert not problems
        floors.append(retry_floor(_spec(spec), main, bindings))
    (small, small_call), (big, big_call) = floors
    assert big_call > small_call and big >= small
    longer = _spec({**spec, "instructions": spec["instructions"] + " Answer in the client's own words." * 200})
    assert retry_floor(longer, main, bindings)[1] > big_call, "longer instructions, a higher floor too"


def test_serving_an_agent_already_built_below_the_floor_is_not_refused():
    """Compose's own report (what serving composes on) keeps the floor a warning; only the design and build paths refuse
    it (`with_retry_floor`): a live agent below the floor keeps running and gets 's honest failure on a stall."""
    served = _report(0.05, design=False)
    assert RETRY_FLOOR_RULE not in {item.rule for item in served.refusals}
    assert RETRY_FLOOR_RULE in {item.rule for item in served.warnings}
    assert not with_retry_floor(served).ok
